#!/usr/bin/env python3
import argparse
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import lru_cache

import numpy as np
import paho.mqtt.client as mqtt

from room_show import Delay, NanoleafWorker, RoomControls, RoomRenderer, SPEAKER_PIXELS, rack_pixel


SCRIPT_VERSION = "shairport-listening-session-2026-12-19-1"
VISUALIZER_MAX_VALUE = 63
VISUALIZER_NOISE_FLOOR = 2
DDP_PORT = 4048
NANOLEAF_REST_PORT = 16021
NANOLEAF_STREAM_PORT = 60222
DDP_HEADER_BYTES = 10
DDP_MAX_DATA_BYTES = 1440
DDP_FLAGS_PUSH = 0x41
DDP_DATA_TYPE_RGB24 = 0x0A
DDP_DESTINATION_DISPLAY = 0x01
# Color correction of the WLED strips in the room show. 1 switches it off.
STRIP_GAMMA = float(os.environ.get("ROOM_STRIP_GAMMA", "2.2"))


def parse_shairport_mqtt_config(path):
    try:
        text = open(path, "r", encoding="utf-8").read()
    except OSError:
        return {}

    match = re.search(r"mqtt\s*=\s*\{(?P<body>.*?)\};", text, re.S)
    if not match:
        return {}

    values = {}
    for key, raw in re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?);", match.group("body"), re.M):
        value = raw.split("//", 1)[0].strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        elif value.upper() == "NULL":
            value = ""
        values[key] = value
    return values


def ensure_fifo(path):
    if os.path.exists(path):
        mode = os.stat(path).st_mode
        if not stat.S_ISFIFO(mode):
            raise RuntimeError(f"{path} exists but is not a FIFO")
        return
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
        os.mkfifo(path, 0o666)
    except PermissionError as exc:
        raise RuntimeError(
            f"Cannot create FIFO at {path}. Create {directory} with write access for this user, "
            "or pass --fifo with a writable path that Shairport Sync also writes to."
        ) from exc
    os.chmod(path, 0o666)


def mqtt_client(args, controls):
    config = parse_shairport_mqtt_config(args.config)
    host = args.mqtt_host or config.get("hostname") or "localhost"
    port = int(args.mqtt_port or config.get("port") or 1883)
    username = args.mqtt_username if args.mqtt_username is not None else config.get("username")
    password = args.mqtt_password if args.mqtt_password is not None else config.get("password")
    base_topic = args.mqtt_topic or config.get("topic") or "shairport-sync"

    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=args.client_id)
    except AttributeError:
        client = mqtt.Client(client_id=args.client_id)

    base_topic = base_topic.rstrip("/")
    controls.configure(base_topic, os.environ.get("VISUALIZER_DISPLAY_TOPIC"))
    client.will_set(f"{controls.base}/availability", "offline", qos=1, retain=True)

    if username:
        client.username_pw_set(username, password or None)
    if hasattr(client, "max_queued_messages_set"):
        client.max_queued_messages_set(2)
    if hasattr(client, "max_inflight_messages_set"):
        client.max_inflight_messages_set(1)
    def on_connect(client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            return
        controls.on_connect(client)

    def on_message(client, userdata, message):
        controls.on_message(client, message)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(host, port, keepalive=30)
    client.loop_start()
    return client, base_topic


def band_centers_for_rate(rate, count):
    low = 60.0
    high = min(12000.0, rate / 2.0 - 100.0)
    return [low * ((high / low) ** (i / max(1, count - 1))) for i in range(count)]


def band_probes_for_rate(rate, count, probes_per_band):
    low = 60.0
    high = min(12000.0, rate / 2.0 - 100.0)
    edges = [low * ((high / low) ** (i / count)) for i in range(count + 1)]
    bands = []
    for index in range(count):
        band_low = edges[index]
        band_high = edges[index + 1]
        band = []
        for probe in range(probes_per_band):
            pos = (probe + 0.5) / probes_per_band
            band.append(band_low * ((band_high / band_low) ** pos))
        bands.append(band)
    return bands


@lru_cache(maxsize=8)
def probe_waves(sample_count, rate, freqs):
    """One cosine and one sine row per probe, on the nearest whole number of waves."""
    waves = np.array([int(0.5 + sample_count * freq / rate) for freq in freqs])
    turns = 2.0 * np.pi * np.outer(waves, np.arange(sample_count)) / sample_count
    return np.concatenate((np.cos(turns), np.sin(turns))) / 2147483648.0


def probe_powers(samples, rate, freqs):
    # einsum stays on this thread; a BLAS product may wake a pool on every frame.
    parts = np.einsum("ij,j->i", probe_waves(len(samples), rate, tuple(freqs)), samples)
    return (parts.reshape(2, -1) ** 2).sum(axis=0).tolist()


def pcm_to_mono_s32le(data, channels, stride):
    values = np.frombuffer(data, dtype="<i4")
    values = values[:len(values) - len(values) % channels].astype(np.int64)
    if not len(values):
        return np.zeros(0), 0.0, 0.0
    # Average each stride before decimation. Taking just the first sample
    # folds e.g. an 11.9 kHz tone directly into the 100 Hz kick band.
    starts = np.arange(0, len(values), channels * stride)
    mono = np.trunc(np.add.reduceat(values, starts) / np.diff(starts, append=len(values)))
    rms = math.sqrt(float(np.mean((mono / 2147483648.0) ** 2)))
    return mono, rms, int(np.abs(values).max()) / 2147483648.0


def compress_level(value, gain):
    value = max(0.0, value)
    return max(0, min(VISUALIZER_MAX_VALUE, int(round(math.log1p(value * gain) / math.log1p(gain) * VISUALIZER_MAX_VALUE))))


def clamp(value, low, high):
    return max(low, min(high, value))


def mix_rgb(first, second, amount):
    amount = clamp(amount, 0.0, 1.0)
    return tuple(first[index] * (1.0 - amount) + second[index] * amount for index in range(3))


def add_scaled_rgb(base, color, amount):
    return tuple(base[index] + color[index] * amount for index in range(3))


def scale_rgb(color, amount):
    return tuple(channel * amount for channel in color)


def hsv_to_rgb(hue, saturation, value):
    hue = hue % 1.0
    saturation = clamp(saturation, 0.0, 1.0)
    value = clamp(value, 0.0, 1.0)
    sector = hue * 6.0
    index = int(math.floor(sector))
    fraction = sector - index
    p = value * (1.0 - saturation)
    q = value * (1.0 - saturation * fraction)
    t = value * (1.0 - saturation * (1.0 - fraction))
    index %= 6
    if index == 0:
        return value, t, p
    if index == 1:
        return q, value, p
    if index == 2:
        return p, value, t
    if index == 3:
        return p, q, value
    if index == 4:
        return t, p, value
    return value, p, q


def color_to_bytes(color, max_brightness, color_scales=(1.0, 1.0, 1.0), channel_order="rgb"):
    corrected_rgb = [
        int(round(clamp(channel, 0.0, 1.0) * max_brightness * scale))
        for channel, scale in zip(color, color_scales)
    ]
    channels = {"r": corrected_rgb[0], "g": corrected_rgb[1], "b": corrected_rgb[2]}
    return bytes(channels[channel] for channel in channel_order)


def strip_bytes(colors, max_brightness, color_scales, channel_order="rgb", gamma=STRIP_GAMMA):
    """One strip at once. WLED shows live RGB without gamma, so a half-strong channel looks almost
    full and pale colors turn white. Bend each channel relative to the strongest one of its pixel:
    that keeps the leading channel, white and black."""
    rgb = np.clip(np.array(colors), 0.0, 1.0)
    peak = np.maximum(rgb.max(axis=1, keepdims=True), 1e-9)
    rgb = np.rint(peak * (rgb / peak) ** gamma * max_brightness * np.array(color_scales))
    return rgb[:, ["rgb".index(channel) for channel in channel_order]].astype(np.uint8).tobytes()


def ordered_bins_low_to_high(payload, bin_order):
    bins = list(payload.get("bins") or [])
    if bin_order == "high-to-low":
        bins.reverse()
    return bins


def light_payload_energy(payload, bin_order):
    rms = clamp(payload.get("rms", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
    peak = clamp(payload.get("peak", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
    bins = payload.get("bins") or []
    bass = 0.0
    density = 0.0
    if bins:
        bass_count = max(1, min(5, len(bins)))
        bass_bins = bins[-bass_count:] if bin_order == "high-to-low" else bins[:bass_count]
        bass = clamp(sum(bass_bins) / len(bass_bins) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
        density = clamp(sum(bins) / len(bins) / VISUALIZER_MAX_VALUE, 0.0, 1.0)

    return clamp((0.28 * rms) + (0.34 * peak) + (0.18 * bass) + (0.20 * density), 0.0, 1.0)


def realtime_target_level(payload, state, bin_order, base_brightness, max_brightness, curve, intensity,
                          steady_gain, transient_gain, fullness_gain):
    energy = light_payload_energy(payload, bin_order)
    if state.energy_average is None:
        state.energy_average = energy

    average_response = 0.012 if energy > state.energy_average else 0.08
    state.energy_average += (energy - state.energy_average) * average_response

    transient = max(0.0, energy - state.energy_average)
    fullness = max(0.0, energy - (state.energy_average * 0.55))
    visual_energy = clamp(
        (energy * steady_gain) +
        (fullness * fullness_gain) +
        (transient * transient_gain * intensity),
        0.0,
        1.0,
    )
    shaped = visual_energy ** curve
    return base_brightness + (max_brightness - base_brightness) * shaped


class BeatGridState:
    def __init__(self, sensitivity):
        self.sensitivity = sensitivity
        self.interval = None
        self.confidence = 0.0
        self.last_observed_at = -999.0
        self.last_grid_at = -999.0
        self.beat_index = 0

    def update(self, now, observed_beat, hype):
        sensitivity = max(0.1, self.sensitivity)
        predicted = False
        downbeat = False
        if observed_beat:
            interval = now - self.last_observed_at
            if 0.26 <= interval <= 1.05:
                if self.interval is None:
                    self.interval = interval
                else:
                    trust = 0.18 + 0.12 * clamp(self.confidence, 0.0, 1.0)
                    self.interval += (interval - self.interval) * trust
                self.confidence = clamp(self.confidence + 0.22 * sensitivity, 0.0, 1.0)
            else:
                self.confidence = clamp(self.confidence * 0.72, 0.0, 1.0)
            self.last_observed_at = now
            self.last_grid_at = now
            self.beat_index += 1
            downbeat = self.beat_index % 4 == 1
        elif self.interval is not None and self.confidence > (0.34 / sensitivity) and hype > (0.25 / sensitivity):
            if (now - self.last_grid_at) >= self.interval:
                while (now - self.last_grid_at) >= self.interval:
                    self.last_grid_at += self.interval
                    self.beat_index += 1
                predicted = True
                downbeat = self.beat_index % 4 == 1
                self.confidence = clamp(self.confidence - 0.012 / sensitivity, 0.0, 1.0)
        else:
            self.confidence = clamp(self.confidence - 0.004 / sensitivity, 0.0, 1.0)

        groove_age = now - self.last_grid_at
        groove_phase = 0.0
        if self.interval:
            groove_phase = clamp(groove_age / max(0.001, self.interval), 0.0, 1.0)
        return {
            "predicted": predicted,
            "downbeat": downbeat,
            "beat_index": self.beat_index,
            "confidence": self.confidence,
            "interval": self.interval or 0.0,
            "groove_age": groove_age,
            "groove_phase": groove_phase,
        }


class DropDetector:
    def __init__(self, gain):
        self.gain = gain
        self.short_energy = None
        self.long_energy = None
        self.last_drop_at = -999.0
        self.drop_flash = 0.0

    def update(self, now, energy, density, bass_onset, high_onset, hype, bass_beat, high_hit):
        if self.short_energy is None:
            self.short_energy = energy
            self.long_energy = energy

        previous_short = self.short_energy
        previous_long = self.long_energy
        lift = max(0.0, energy - previous_short)
        contrast = max(0.0, energy - previous_long)
        transient = max(bass_onset * 1.65, high_onset * 1.12)
        drop_intensity = clamp(
            (
                contrast * 1.55 +
                lift * 1.20 +
                transient +
                max(0.0, density - previous_long) * 0.85 +
                hype * 0.28
            ) * self.gain,
            0.0,
            1.0,
        )
        drop_hit = (
            drop_intensity > 0.66 and
            energy > 0.34 and
            (bass_beat or high_hit or bass_onset > 0.13) and
            (now - self.last_drop_at) >= 1.10
        )
        if drop_hit:
            self.last_drop_at = now
            self.drop_flash = 1.0

        self.short_energy += (energy - self.short_energy) * (0.20 if energy > self.short_energy else 0.10)
        self.long_energy += (energy - self.long_energy) * (0.012 if energy > self.long_energy else 0.035)
        flash = self.drop_flash
        self.drop_flash *= 0.42
        return drop_hit, drop_intensity, flash


class ClubAudioAnalyzer:
    def __init__(self, args):
        self.hype_gain = args.club_hype_gain
        self.spark_gain = args.club_spark_gain
        self.wave_speed = args.club_wave_speed
        self.color_gain = args.club_color_gain
        self.strobe_gain = args.club_strobe_gain
        self.beat_sensitivity = args.club_beat_sensitivity
        self.groove_gain = args.club_groove_gain
        self.palette_shift = args.club_palette_shift
        self.color_rotation_speed = args.club_color_rotation_speed
        self.color_rotation_gain = args.club_color_rotation_gain
        self.color_spread = args.club_color_spread
        self.hard_flash_gain = args.club_hard_flash_gain
        self.hard_flash_frames = args.club_hard_flash_frames
        self.hard_flash_cooldown = args.club_hard_flash_cooldown
        self.hard_flash_blackout_enabled = args.club_hard_flash_blackout.upper() == "ON"
        self.adaptive_pop_gain = args.adaptive_pop_gain
        self.adaptive_mid_groove_gain = args.adaptive_mid_groove_gain
        self.adaptive_min_show_energy = args.adaptive_min_show_energy
        self.party_override_gain = args.party_override_gain
        self.party_override_flash_gain = args.party_override_flash_gain
        self.bass_average = None
        self.mid_average = None
        self.high_average = None
        self.energy_average = None
        self.density_average = None
        self.beat_grid = BeatGridState(args.beat_grid_sensitivity)
        self.drop_detector = DropDetector(args.drop_detector_gain)
        self.hype = 0.0
        self.phase = 0.0
        self.bass_flash = 0.0
        self.high_flash = 0.0
        self.groove_flash = 0.0
        self.soft_groove_flash = 0.0
        self.vocal_wave_flash = 0.0
        self.laser_flash = 0.0
        self.confetti_flash = 0.0
        self.drop_punch = 0.0
        self.strobe_flash = 0.0
        self.last_bass_beat_at = -999.0
        self.last_soft_groove_at = -999.0
        self.last_groove_at = -999.0
        self.last_high_hit_at = -999.0
        self.last_strobe_at = -999.0
        self.last_hard_flash_at = -999.0
        self.hard_flash_remaining = 0
        self.hard_flash_total = 0
        self.beat_count = 0
        self.frame = 0

    def room_features(self, payload, bin_order, now):
        features = self.update(payload, bin_order, now, False, False)
        features["bins"] = [
            clamp(value / VISUALIZER_MAX_VALUE, 0.0, 1.0)
            for value in ordered_bins_low_to_high(payload, bin_order)
        ]
        return features

    def update(self, payload, bin_order, now, party_override=False, strobes_enabled=True):
        bins = ordered_bins_low_to_high(payload, bin_order)
        levels = [clamp(value / VISUALIZER_MAX_VALUE, 0.0, 1.0) for value in bins]
        rms = clamp(payload.get("rms", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
        peak = clamp(payload.get("peak", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)

        if levels:
            bass = sum(levels[: max(1, min(5, len(levels)))]) / max(1, min(5, len(levels)))
            mid_start = max(1, min(5, len(levels)))
            mid_end = max(mid_start + 1, min(len(levels), 11))
            mid = sum(levels[mid_start:mid_end]) / max(1, mid_end - mid_start)
            high_start = max(0, len(levels) - 5)
            high = sum(levels[high_start:]) / max(1, len(levels) - high_start)
            density = sum(levels) / len(levels)
        else:
            bass = mid = high = density = 0.0

        if self.bass_average is None:
            self.bass_average = bass
            self.mid_average = mid
            self.high_average = high
            self.energy_average = density
            self.density_average = density

        energy = clamp((0.25 * rms) + (0.25 * peak) + (0.20 * bass) + (0.18 * mid) + (0.12 * density), 0.0, 1.0)

        bass_onset = max(0.0, bass - self.bass_average)
        mid_onset = max(0.0, mid - self.mid_average)
        high_onset = max(0.0, high - self.high_average)
        energy_onset = max(0.0, energy - self.energy_average)
        density_onset = max(0.0, density - self.density_average)
        relative_energy = clamp((energy - self.energy_average * 0.55) / max(0.10, self.energy_average * 0.80 + 0.10), 0.0, 1.0)
        relative_bass = clamp((bass - self.bass_average * 0.55) / max(0.10, self.bass_average * 0.80 + 0.10), 0.0, 1.0)
        relative_mid = clamp((mid - self.mid_average * 0.55) / max(0.10, self.mid_average * 0.80 + 0.10), 0.0, 1.0)
        relative_high = clamp((high - self.high_average * 0.55) / max(0.08, self.high_average * 0.80 + 0.08), 0.0, 1.0)
        relative_density = clamp((density - self.density_average * 0.55) / max(0.10, self.density_average * 0.80 + 0.10), 0.0, 1.0)
        vocal_presence = clamp(
            (mid * 0.72) +
            (relative_mid * 0.30) +
            (high * 0.12) +
            (density * 0.18) -
            (bass * 0.16),
            0.0,
            1.0,
        )
        adaptive_hype = clamp(
            (
                (relative_energy * 0.30) +
                (relative_mid * 0.24) +
                (relative_density * 0.20) +
                (vocal_presence * 0.18) +
                (relative_high * 0.08)
            ) * self.adaptive_pop_gain,
            0.0,
            1.0,
        )
        party_gain = self.party_override_gain if party_override else 1.0
        party_flash_gain = self.party_override_flash_gain if party_override else 1.0
        beat_threshold = max(0.030, 0.080 / max(0.1, self.beat_sensitivity))
        bass_beat = (
            bass > 0.18 and
            (
                bass_onset > beat_threshold or
                (bass > 0.42 and energy_onset > beat_threshold * 0.72)
            ) and
            (now - self.last_bass_beat_at) >= 0.14
        )
        high_hit = high > 0.22 and high_onset > 0.06 and (now - self.last_high_hit_at) >= 0.08

        if bass_beat:
            self.last_bass_beat_at = now
            self.bass_flash = 1.0
            self.groove_flash = 1.0
            self.beat_count += 1
        if high_hit:
            self.last_high_hit_at = now
            self.high_flash = 1.0
            self.laser_flash = 1.0
            self.confetti_flash = max(self.confetti_flash, 0.82)

        soft_groove_signal = clamp(
            (
                (relative_mid * 0.28) +
                (relative_energy * 0.24) +
                (relative_density * 0.16) +
                (mid_onset * 2.2) +
                (energy_onset * 1.8) +
                (vocal_presence * 0.16)
            ) * self.adaptive_mid_groove_gain * party_gain,
            0.0,
            1.0,
        )
        soft_groove_hit = (
            not bass_beat and
            energy > 0.045 and
            soft_groove_signal > (0.42 if not party_override else 0.32) and
            (now - self.last_soft_groove_at) >= (0.24 if not party_override else 0.18)
        )
        if soft_groove_hit:
            self.last_soft_groove_at = now
            self.soft_groove_flash = max(self.soft_groove_flash, 0.46 + 0.42 * soft_groove_signal)
            self.vocal_wave_flash = max(self.vocal_wave_flash, 0.58 + 0.34 * vocal_presence)

        quiet_pop_floor = self.adaptive_min_show_energy if energy > 0.045 else 0.0
        hook_target = clamp(
            max(
                ((0.38 * energy) + (0.24 * density) + (0.20 * peak) + (0.18 * mid)) * self.hype_gain,
                (adaptive_hype * (0.34 + 0.30 * density + 0.20 * vocal_presence)) + quiet_pop_floor * adaptive_hype,
            ) * party_gain,
            0.0,
            1.0,
        )
        self.hype += (hook_target - self.hype) * (0.16 if hook_target > self.hype else 0.025)
        beat_grid = self.beat_grid.update(now, bass_beat, self.hype)
        predicted_groove = beat_grid["predicted"]
        if predicted_groove:
            self.groove_flash = max(self.groove_flash, 0.48 + 0.28 * self.hype)
            self.beat_count += 1
        self.last_groove_at = self.beat_grid.last_grid_at
        self.phase = (self.phase + (0.012 + 0.030 * self.hype) * self.wave_speed) % 1.0
        self.bass_average += (bass - self.bass_average) * (0.025 if bass > self.bass_average else 0.10)
        self.mid_average += (mid - self.mid_average) * (0.018 if mid > self.mid_average else 0.07)
        self.high_average += (high - self.high_average) * (0.035 if high > self.high_average else 0.14)
        self.energy_average += (energy - self.energy_average) * (0.018 if energy > self.energy_average else 0.08)
        self.density_average += (density - self.density_average) * (0.018 if density > self.density_average else 0.08)
        drop_hit, drop_intensity, drop_flash = self.drop_detector.update(
            now,
            energy,
            density,
            bass_onset,
            high_onset,
            self.hype,
            bass_beat,
            high_hit,
        )
        if drop_hit:
            self.drop_punch = 1.0
            self.confetti_flash = 1.0
        if not strobes_enabled:
            self.strobe_flash = 0.0
            self.hard_flash_remaining = 0
            self.hard_flash_total = 0
        extreme_hit = (
            strobes_enabled and
            self.strobe_gain > 0.0 and
            (peak > (0.82 if not party_override else 0.72) or drop_hit) and
            self.hype > (0.62 if not party_override else 0.54) and
            (hook_target > (0.70 if not party_override else 0.58) or drop_intensity > (0.70 if not party_override else 0.58)) and
            (
                (bass_beat and bass_onset > 0.18) or
                (high_hit and high_onset > 0.08) or
                (party_override and soft_groove_hit and soft_groove_signal > 0.68) or
                drop_hit
            ) and
            (now - self.last_strobe_at) >= 0.36
        )
        if extreme_hit:
            self.last_strobe_at = now
            self.strobe_flash = 1.0
        hard_flash_score = max(
            drop_intensity if drop_hit else 0.0,
            1.0 if extreme_hit else 0.0,
            peak * self.hype if drop_hit else 0.0,
        ) * self.hard_flash_gain * party_flash_gain
        hard_flash_trigger = (
            strobes_enabled and
            self.hard_flash_frames > 0 and
            hard_flash_score >= 0.65 and
            (now - self.last_hard_flash_at) >= self.hard_flash_cooldown
        )
        if hard_flash_trigger:
            self.last_hard_flash_at = now
            self.hard_flash_remaining = self.hard_flash_frames
            self.hard_flash_total = self.hard_flash_frames

        beat_age = now - self.last_bass_beat_at
        groove_age = beat_grid["groove_age"]
        high_age = now - self.last_high_hit_at
        strobe_age = now - self.last_strobe_at
        groove_phase = beat_grid["groove_phase"]
        groove_curve = max(0.0, 1.0 - groove_phase) ** 1.7
        soft_groove_pulse = clamp(
            (self.soft_groove_flash * 0.62) +
            (soft_groove_signal * 0.30) +
            (adaptive_hype * 0.18),
            0.0,
            1.0,
        )
        if relative_bass >= relative_mid and relative_bass >= relative_high:
            signal_leader = "bass"
        elif relative_mid >= relative_high:
            signal_leader = "mid"
        else:
            signal_leader = "high"
        hard_flash = self.hard_flash_remaining > 0
        hard_flash_count = self.hard_flash_total - self.hard_flash_remaining if hard_flash else 0
        hard_flash_blackout = (
            hard_flash and
            self.hard_flash_blackout_enabled and
            hard_flash_count % 2 == 1
        )
        features = {
            "rms": rms,
            "peak": peak,
            "bass": bass,
            "mid": mid,
            "high": high,
            "density": density,
            "energy": energy,
            "bass_onset": bass_onset,
            "mid_onset": mid_onset,
            "high_onset": high_onset,
            "energy_onset": energy_onset,
            "density_onset": density_onset,
            "relative_energy": relative_energy,
            "relative_bass": relative_bass,
            "relative_mid": relative_mid,
            "relative_high": relative_high,
            "relative_density": relative_density,
            "vocal_presence": vocal_presence,
            "adaptive_hype": adaptive_hype,
            "hype": self.hype,
            "phase": self.phase,
            "color_phase": (
                self.phase * self.color_rotation_speed +
                groove_phase * 0.18 +
                self.frame * 0.0025 * self.color_rotation_speed
            ) % 1.0,
            "bass_flash": self.bass_flash,
            "high_flash": self.high_flash,
            "groove_flash": self.groove_flash,
            "soft_groove_flash": self.soft_groove_flash,
            "groove_pulse": clamp(
                (groove_curve * 0.75 + self.groove_flash * 0.25 + soft_groove_pulse * 0.22) *
                self.groove_gain,
                0.0,
                1.0,
            ),
            "soft_groove_pulse": soft_groove_pulse,
            "soft_groove_hit": soft_groove_hit,
            "vocal_wave_flash": self.vocal_wave_flash,
            "laser_flash": self.laser_flash,
            "confetti_flash": self.confetti_flash,
            "drop_punch": self.drop_punch,
            "groove_phase": groove_phase,
            "beat_interval": beat_grid["interval"],
            "beat_grid_confidence": beat_grid["confidence"],
            "downbeat": beat_grid["downbeat"],
            "beat_index": beat_grid["beat_index"],
            "strobe_flash": self.strobe_flash,
            "drop_flash": drop_flash,
            "drop_hit": drop_hit,
            "drop_intensity": drop_intensity,
            "hard_flash": hard_flash,
            "hard_flash_blackout": hard_flash_blackout,
            "hard_flash_count": hard_flash_count,
            "beat_age": beat_age,
            "groove_age": groove_age,
            "high_age": high_age,
            "strobe_age": strobe_age,
            "bass_beat": bass_beat,
            "predicted_groove": predicted_groove,
            "high_hit": high_hit,
            "extreme_hit": extreme_hit,
            "strobes_enabled": strobes_enabled,
            "party_override": party_override,
            "signal_leader": signal_leader,
            "beat_variant": self.beat_count % 2,
            "frame": self.frame,
            "spark_gain": self.spark_gain * (1.22 if party_override else 1.0),
            "wave_speed": self.wave_speed,
            "color_gain": self.color_gain * (1.08 if party_override else 1.0),
            "strobe_gain": self.strobe_gain * (1.16 if party_override else 1.0),
            "palette_shift": self.palette_shift,
            "color_rotation_gain": self.color_rotation_gain * (1.18 if party_override else 1.0),
            "color_spread": self.color_spread * (1.12 if party_override else 1.0),
        }
        self.bass_flash *= 0.58
        self.high_flash *= 0.46
        self.groove_flash *= 0.64
        self.soft_groove_flash *= 0.70
        self.vocal_wave_flash *= 0.86
        self.laser_flash *= 0.54
        self.confetti_flash *= 0.68
        self.drop_punch *= 0.48
        self.strobe_flash *= 0.34
        if self.hard_flash_remaining > 0:
            self.hard_flash_remaining -= 1
        self.frame += 1
        return features


def circular_distance(a, b):
    distance = abs(a - b) % 1.0
    return min(distance, 1.0 - distance)


def club_effect_masks(position, features):
    beat_age = features.get("beat_age", 999.0)
    if beat_age > 0.75:
        beat_pulse = 0.0
    else:
        radius = beat_age * (1.75 + 0.80 * features["hype"]) * features["wave_speed"]
        width = 0.12 + 0.10 * features["hype"]
        if features.get("beat_variant", 0) == 0:
            distance = abs((abs(position - 0.5) * 2.0) - radius)
        else:
            distance = abs(position - radius)
        beat_pulse = max(0.0, 1.0 - (distance / width)) * max(0.0, 1.0 - beat_age / 0.75)

    groove_phase = features.get("groove_phase", 0.0)
    groove_sweep = (math.sin((position * 1.35 - groove_phase) * math.tau) + 1.0) * 0.5
    groove_band = features.get("groove_pulse", 0.0) * (0.22 + 0.78 * groove_sweep)

    vocal_center = (0.18 + features["phase"] * 0.72) % 1.0
    vocal_distance = circular_distance(position, vocal_center)
    vocal_ribbon = max(0.0, 1.0 - vocal_distance / 0.22) ** 1.7
    vocal_ribbon *= features.get("vocal_wave_flash", 0.0)

    laser_center = (features["phase"] * 4.6 + features.get("high_age", 0.0) * 1.8) % 1.0
    laser_distance = circular_distance(position, laser_center)
    laser = max(0.0, 1.0 - laser_distance / 0.075) ** 3.0
    laser *= features.get("laser_flash", 0.0)

    drop_distance = abs(position - 0.5) * 2.0
    drop_ring = max(0.0, 1.0 - abs(drop_distance - (1.0 - features.get("drop_punch", 0.0))) / 0.24)
    drop_ring *= features.get("drop_punch", 0.0)
    return {
        "bass_wave": beat_pulse,
        "groove_band": groove_band,
        "vocal_ribbon": vocal_ribbon,
        "laser": laser,
        "drop_ring": drop_ring,
    }


def wave_pulse_at_position(position, features):
    masks = club_effect_masks(position, features)
    return clamp(
        masks["bass_wave"] +
        masks["groove_band"] * 0.58 +
        masks["vocal_ribbon"] * 0.42 +
        masks["drop_ring"] * 0.72,
        0.0,
        1.0,
    )


def deterministic_spark(index, frame):
    value = math.sin(index * 12.9898 + frame * 78.233) * 43758.5453
    return value - math.floor(value)


def sample_palette(colors, position):
    if not colors:
        return (0.0, 0.0, 0.0)
    scaled = (position % 1.0) * len(colors)
    index = int(math.floor(scaled)) % len(colors)
    return mix_rgb(colors[index], colors[(index + 1) % len(colors)], scaled - math.floor(scaled))


def club_color_for_position(position, index, features, output_profile="wled"):
    nanoleaf_profile = output_profile == "nanoleaf"
    amber = (1.0, 0.52, 0.08)
    pink = (1.0, 0.08, 0.62)
    violet = (0.46, 0.08, 1.0)
    indigo = (0.16, 0.08, 0.86)
    electric_blue = (0.02, 0.28, 1.0)
    cyan = (0.00, 0.92, 1.0)
    mint = (0.12, 1.0, 0.66)
    laser_green = (0.02, 1.0, 0.30)
    ice_white = (0.78, 0.94, 1.0)
    white_gold = (1.0, 0.90, 0.68)
    palettes = (
        (electric_blue, cyan, violet, indigo),
        (violet, pink, electric_blue, cyan),
        (indigo, mint, cyan, electric_blue),
    )
    adaptive_hype = features.get("adaptive_hype", features["hype"])
    soft_groove = features.get("soft_groove_pulse", 0.0)
    vocal_presence = features.get("vocal_presence", 0.0)
    party_override = features.get("party_override", False)
    show_energy = max(features["hype"], adaptive_hype * 0.82, features["energy"] * 0.70)

    palette_phase = features.get("color_phase", features["phase"]) * features.get("palette_shift", 1.0)
    rotation_gain = features.get("color_rotation_gain", 1.0)
    palette_travel = palette_phase * (0.42 if nanoleaf_profile else 0.62) * rotation_gain
    palette_index = int(math.floor(palette_travel * len(palettes))) % len(palettes)
    next_palette_index = (palette_index + 1) % len(palettes)
    palette_blend = (palette_travel * len(palettes)) % 1.0
    palette_blend = clamp((palette_blend - 0.28) / 0.44, 0.0, 1.0)
    spatial_phase = position * (0.52 if nanoleaf_profile else 0.86) * features.get("color_spread", 1.0)
    primary = sample_palette(palettes[palette_index], spatial_phase + palette_phase * 0.10)
    secondary = sample_palette(palettes[next_palette_index], spatial_phase + palette_phase * 0.10)
    body_color = mix_rgb(primary, secondary, palette_blend)
    body_color = mix_rgb(body_color, electric_blue, 0.16 if nanoleaf_profile else 0.10)
    if vocal_presence > 0.12:
        vocal_color = mix_rgb(pink, ice_white, clamp(0.12 + vocal_presence * 0.24, 0.0, 0.38))
        body_color = mix_rgb(body_color, vocal_color, clamp(vocal_presence * 0.20 + soft_groove * 0.08, 0.0, 0.28))
    if features["high"] > 0.10:
        high_color = mix_rgb(cyan, laser_green, clamp(features["high"] * 1.4, 0.0, 1.0))
        if nanoleaf_profile:
            high_color = mix_rgb(cyan, ice_white, 0.26)
        body_color = mix_rgb(body_color, high_color, clamp(features["high"] * 0.72, 0.0, 0.55))
    body_level = (
        0.10 +
        (0.22 * features["density"]) +
        (0.34 * features["hype"]) +
        (0.18 * adaptive_hype) +
        (0.16 * features["mid"]) +
        (0.18 * features.get("groove_pulse", 0.0)) +
        (0.10 * soft_groove)
    )
    if nanoleaf_profile:
        body_level = (
            0.11 +
            (0.16 * features["density"]) +
            (0.22 * features["hype"]) +
            (0.14 * adaptive_hype) +
            (0.12 * features["mid"]) +
            (0.14 * features.get("groove_pulse", 0.0)) +
            (0.08 * soft_groove)
        )
    if party_override:
        body_level += 0.06 + 0.10 * adaptive_hype
    color = scale_rgb(body_color, body_level)

    masks = club_effect_masks(position, features)
    color = add_scaled_rgb(color, amber, features["bass_flash"] * 0.10)
    groove_color = mix_rgb(violet, electric_blue, clamp(0.22 + features["hype"] * 0.42, 0.0, 0.75))
    if nanoleaf_profile:
        groove_color = mix_rgb(violet, cyan, 0.38)
    color = add_scaled_rgb(color, groove_color, masks["groove_band"] * (0.24 + 0.34 * features["hype"]))
    color = add_scaled_rgb(color, mix_rgb(pink, ice_white, 0.32), masks["vocal_ribbon"] * (0.34 + 0.38 * vocal_presence))
    color = add_scaled_rgb(color, amber, masks["bass_wave"] * (0.46 + 0.42 * features["bass"]))
    color = add_scaled_rgb(color, laser_green if not nanoleaf_profile else cyan, masks["laser"] * 0.92)
    color = add_scaled_rgb(color, ice_white, masks["drop_ring"] * (0.58 + 0.30 * features.get("drop_intensity", 0.0)))

    sparkle_threshold = 0.76 - (0.28 * features["hype"]) - (0.18 * features["density"]) - (0.22 * features["high_flash"])
    if nanoleaf_profile:
        sparkle_threshold += 0.08
    if party_override:
        sparkle_threshold -= 0.08
    sparkle = 1.0 if deterministic_spark(index, features["frame"]) > sparkle_threshold else 0.0
    sparkle *= (
        features["high_flash"] +
        features["high_onset"] * 2.4 +
        features.get("confetti_flash", 0.0) * 0.72 +
        features["density"] * 0.10 +
        soft_groove * (0.16 if party_override else 0.08)
    ) * features["spark_gain"]
    sparkle_palette = (index + features["frame"]) % 4
    if sparkle_palette == 0:
        sparkle_color = cyan
    elif sparkle_palette == 1:
        sparkle_color = mint if nanoleaf_profile else laser_green
    elif sparkle_palette == 2:
        sparkle_color = pink
    else:
        sparkle_color = white_gold
    color = add_scaled_rgb(color, sparkle_color, sparkle * (0.52 if nanoleaf_profile else 0.70))
    energy_chase_center = (features["phase"] * 2.2) % 1.0
    energy_chase = max(0.0, 1.0 - circular_distance(position, energy_chase_center) / 0.16)
    color = add_scaled_rgb(color, cyan, max(0.0, features["energy_onset"] - 0.045) * 2.2 * energy_chase * features["spark_gain"])

    flash = min(1.0, features["high_flash"] * (0.06 + 0.16 * features["hype"]))
    color = add_scaled_rgb(color, white_gold, flash)
    color = add_scaled_rgb(color, white_gold, features.get("drop_flash", 0.0) * (0.58 + 0.38 * features.get("drop_intensity", 0.0)))
    strobe = 0.0
    if features.get("strobes_enabled", True):
        strobe = min(1.0, max(features["strobe_flash"], features.get("drop_flash", 0.0) * 0.78) * features["strobe_gain"])
    if strobe > 0.0:
        strobe_color = mix_rgb(white_gold, cyan, 0.22)
        color = add_scaled_rgb(color, strobe_color, strobe * (0.58 + 0.24 * features["hype"]))
    color_gain_multiplier = features["color_gain"] * (0.92 if nanoleaf_profile else 1.0)
    color = scale_rgb(color, color_gain_multiplier)
    if nanoleaf_profile:
        color = mix_rgb(color, ice_white, 0.06)
    return tuple(clamp(channel, 0.0, 1.0) for channel in color)


def write_latency_log(args, line):
    if args.latency_log_lines:
        print(line, flush=True)
        return False

    sys.stdout.write("\r" + line.ljust(args.latency_log_width))
    sys.stdout.flush()
    return True


def finish_inline_latency_log(active):
    if active:
        sys.stdout.write("\n")
        sys.stdout.flush()
    return False


def parse_rgb(value):
    parts = value.split(",")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("expected R,G,B")
    try:
        return tuple(clamp(int(part.strip()), 0, 255) for part in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected numeric R,G,B values") from exc


def parse_channel_order(value):
    value = value.lower()
    if sorted(value) != ["b", "g", "r"] or len(value) != 3:
        raise argparse.ArgumentTypeError("expected a permutation of rgb, e.g. rgb, grb, bgr")
    return value


def parse_u8_auto(value):
    try:
        parsed = int(value, 0)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer, e.g. 10 or 0x0A") from exc
    if parsed < 0 or parsed > 255:
        raise argparse.ArgumentTypeError("expected a value between 0 and 255")
    return parsed


class WLEDRealtimeSink:
    def __init__(self, args):
        self.enabled = bool(args.wled_ip)
        self.address = (args.wled_ip, args.wled_port)
        self.led_count = args.wled_led_count
        self.color = args.wled_color
        self.color_scales = (args.wled_red_scale, args.wled_green_scale, args.wled_blue_scale)
        self.club_color_scales = (
            min(args.wled_red_scale, 0.88),
            max(args.wled_green_scale, 0.82),
            max(args.wled_blue_scale, 0.78),
        )
        self.channel_order = args.wled_channel_order
        self.ddp_data_type = args.wled_ddp_data_type
        self.base_brightness = args.wled_base_brightness
        self.max_brightness = args.wled_max_brightness
        self.attack = args.wled_attack
        self.release = args.wled_release
        self.curve = args.wled_curve
        self.intensity = args.wled_intensity
        self.steady_gain = args.wled_steady_gain
        self.transient_gain = args.wled_transient_gain
        self.fullness_gain = args.wled_fullness_gain
        self.club_max_brightness = args.wled_club_max_brightness
        self.bin_order = args.bin_order
        self.socket = None
        self.sequence = 0
        self.level = 0.0
        self.energy_average = None
        self.last_brightness = 0

        if not self.enabled:
            return
        if self.led_count <= 0:
            raise RuntimeError("--wled-led-count must be greater than 0 when --wled-ip is set")
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        print(
            f"WLED DDP output enabled: {args.wled_ip}:{args.wled_port}, "
            f"leds={self.led_count}, color={self.color}, "
            f"scales={self.color_scales}, order={self.channel_order}, "
            f"ddp_type=0x{self.ddp_data_type:02x}",
            flush=True,
        )

    def take_over(self):
        """A live override left on in WLED would hide the whole show. Clear it when the show starts."""
        if self.enabled:
            threading.Thread(target=self._clear_override, daemon=True, name="wled-override").start()

    def _clear_override(self):
        request = urllib.request.Request(f"http://{self.address[0]}/json/state", data=b'{"lor":0}',
                                         headers={"Content-Type": "application/json"}, method="POST")
        for _ in range(3):
            try:
                urllib.request.urlopen(request, timeout=3).close()
                return
            except OSError:
                time.sleep(2)
        print(f"WLED {self.address[0]}: live override not checked", flush=True)

    def send_payload(self, payload, club_features=None):
        if not self.enabled:
            return

        if club_features is not None:
            self.send_club_frame(club_features)
            return

        target_level = self._target_level(payload)
        response = self.attack if target_level > self.level else self.release
        self.level += (target_level - self.level) * response

        self.send_level(self.level)

    def tick(self):
        if not self.enabled:
            return
        self.level += (self.base_brightness - self.level) * self.release
        self.send_level(self.level)

    def send_level(self, level):
        if not self.enabled:
            return

        brightness = int(round(clamp(level, 0, 255)))
        self.last_brightness = brightness
        corrected_rgb = [
            int(round(channel * scale * brightness / 255.0))
            for channel, scale in zip(self.color, self.color_scales)
        ]
        channels = {"r": corrected_rgb[0], "g": corrected_rgb[1], "b": corrected_rgb[2]}
        color_data = bytes(channels[channel] for channel in self.channel_order)
        frame = color_data * self.led_count
        self._send_ddp_frame(frame)

    def send_club_frame(self, features):
        if not self.enabled:
            return

        if features.get("hard_flash"):
            channel_value = 0 if features.get("hard_flash_blackout") else self.club_max_brightness
            channels = {"r": channel_value, "g": channel_value, "b": channel_value}
            color_data = bytes(channels[channel] for channel in self.channel_order)
            self.last_brightness = channel_value
            self._send_ddp_frame(color_data * self.led_count)
            return

        frame = bytearray()
        max_channel = 0
        denominator = max(1, self.led_count - 1)
        for index in range(self.led_count):
            position = index / denominator
            color = club_color_for_position(position, index, features)
            color_data = color_to_bytes(
                color,
                self.club_max_brightness,
                self.club_color_scales,
                self.channel_order,
            )
            max_channel = max(max_channel, max(color_data, default=0))
            frame.extend(color_data)
        self.last_brightness = max_channel
        self._send_ddp_frame(bytes(frame))

    def send_room_frame(self, frame, gamma=STRIP_GAMMA):
        if not self.enabled or frame is None:
            return
        colors = [frame.color(*rack_pixel(index, self.led_count), index) for index in range(self.led_count)]
        # Flashes keep their warm white.
        data = strip_bytes(colors, self.club_max_brightness, self.club_color_scales, self.channel_order,
                           1.0 if frame.strobe else gamma)
        self.last_brightness = max(data, default=0)
        self._send_ddp_frame(data)

    def send_speakers(self, frame, gamma=STRIP_GAMMA):
        colors = [frame.speaker_color(*pixel) for pixel in SPEAKER_PIXELS]
        data = strip_bytes(colors, self.club_max_brightness, self.club_color_scales,
                           gamma=1.0 if frame.strobe else gamma)
        # Controller currently has 199 slots. Keep diagnostic pixel 198 dark.
        self._send_ddp_frame(data + b"\0\0\0")

    def _target_level(self, payload):
        return realtime_target_level(
            payload,
            self,
            self.bin_order,
            self.base_brightness,
            self.max_brightness,
            self.curve,
            self.intensity,
            self.steady_gain,
            self.transient_gain,
            self.fullness_gain,
        )

    def _send_ddp_frame(self, frame):
        offset = 0
        while offset < len(frame):
            chunk = frame[offset: offset + DDP_MAX_DATA_BYTES]
            header = bytearray(DDP_HEADER_BYTES)
            header[0] = DDP_FLAGS_PUSH
            header[1] = self.sequence & 0x0F
            header[2] = self.ddp_data_type
            header[3] = DDP_DESTINATION_DISPLAY
            header[4:8] = offset.to_bytes(4, "big")
            header[8:10] = len(chunk).to_bytes(2, "big")
            self.socket.sendto(header + chunk, self.address)
            offset += len(chunk)
        self.sequence = (self.sequence + 1) & 0x0F


class NanoleafRealtimeSink:
    def __init__(self, args, deferred=False):
        self.enabled = bool(args.nanoleaf_ip)
        self.ip = args.nanoleaf_ip
        self.rest_port = args.nanoleaf_rest_port
        self.udp_port = args.nanoleaf_udp_port
        self.token = args.nanoleaf_token or os.environ.get("NANOLEAF_TOKEN")
        self.color = args.nanoleaf_color
        self.color_scales = (
            args.nanoleaf_red_scale,
            args.nanoleaf_green_scale,
            args.nanoleaf_blue_scale,
        )
        self.club_color_scales = (
            min(args.nanoleaf_red_scale, 0.86),
            max(args.nanoleaf_green_scale, 0.82),
            max(args.nanoleaf_blue_scale, 0.72),
        )
        self.base_brightness = args.nanoleaf_base_brightness
        self.max_brightness = args.nanoleaf_max_brightness
        self.attack = args.nanoleaf_attack
        self.release = args.nanoleaf_release
        self.curve = args.nanoleaf_curve
        self.intensity = args.nanoleaf_intensity
        self.steady_gain = args.nanoleaf_steady_gain
        self.transient_gain = args.nanoleaf_transient_gain
        self.fullness_gain = args.nanoleaf_fullness_gain
        self.bin_order = args.bin_order
        self.fps = args.nanoleaf_fps
        self.transition = args.nanoleaf_transition
        self.reconnect_on_view_change = args.nanoleaf_reconnect_on_view_change
        self.club_max_brightness = args.nanoleaf_club_max_brightness
        self.socket = None
        self.panels = []
        self.panel_ids = []
        self.previous_state = None
        self.level = 0.0
        self.energy_average = None
        self.last_brightness = 0
        self.next_send_at = 0.0
        self.realtime_active = True
        self.last_view_serial = -1

        if not self.enabled:
            return
        if not self.token:
            raise RuntimeError("--nanoleaf-token or NANOLEAF_TOKEN is required when --nanoleaf-ip is set")

        if not deferred:
            self.prepare_room_stream()
            print(f"Nanoleaf output enabled: {len(self.panel_ids)} panels at {self.fps:.1f} fps", flush=True)

    def prepare_room_stream(self):
        self.panels = self._get_panels()
        self.panel_ids = [panel["id"] for panel in self.panels]
        if not self.panels:
            raise RuntimeError("Nanoleaf API did not return any panel IDs")
        self._open_stream("ready")

    def start_listening(self):
        status = self._request_json("GET", self._api_path())
        state = status["state"]
        effect = status["effects"]["select"]
        # When upgrading from a perpetual stream, there is no native effect to restore.
        if effect != "*ExtControl*":
            self.previous_state = (state, effect)
        elif self.previous_state is None:
            self.previous_state = (None, None)
        self._full_brightness(state)
        self.prepare_room_stream()
        if not state["on"]["value"]:
            self._request_json("PUT", self._api_path("/state"), {"on": {"value": True}}, tolerate_empty=True)

    def _full_brightness(self, state):
        """The room slider already limits every color. A scene's own 40 % would dim the panels once more."""
        if state["brightness"]["value"] != 100:
            self._request_json("PUT", self._api_path("/state"), {"brightness": {"value": 100}}, tolerate_empty=True)

    def keep_listening(self):
        """False when somebody else took the panels over."""
        status = self._request_json("GET", self._api_path())
        if status["effects"]["select"] != "*ExtControl*" or not status["state"]["on"]["value"]:
            return False
        self._full_brightness(status["state"])
        return True

    def listening_active(self):
        status = self._request_json("GET", self._api_path())
        return (status["effects"]["select"] == "*ExtControl*" and status["state"]["on"]["value"])

    def release_listening(self):
        self._close_stream("Listening Session ended")
        if self.previous_state is None:
            return
        if not self.listening_active():
            self.previous_state = None
            return
        state, effect = self.previous_state
        if effect and not effect.startswith("*"):
            self._request_json("PUT", self._api_path("/effects"), {"select": effect}, tolerate_empty=True)
        if state is None:
            changes = {"on": {"value": False}}
        else:
            changes = {"on": state["on"], "brightness": {"value": state["brightness"]["value"]}}
            for key in {"hs": ("hue", "sat"), "ct": ("ct",)}.get(state["colorMode"], ()):
                changes[key] = {"value": state[key]["value"]}
        self._request_json("PUT", self._api_path("/state"), changes, tolerate_empty=True)
        self.previous_state = None

    def send_room_frame(self, frame):
        now = time.monotonic()
        # A beat or kick jumps the queue and arrives without fade, so the panels hit on time.
        urgent = frame.accent and now >= self.next_send_at - 1.0 / self.fps + 0.04
        if now < self.next_send_at and not urgent:
            return
        colors = []
        # The room show uses the panels' full range; the dashboard slider stays the only limit.
        ceiling = int(os.environ.get("NANOLEAF_ROOM_MAX_BRIGHTNESS", "255"))
        for index, panel in enumerate(self.panels):
            color = frame.color(panel["zone"], panel["nx"], index)
            colors.append(color_to_bytes(color, ceiling, self.club_color_scales))
        self.last_brightness = max((max(color) for color in colors), default=0)
        packet = self._build_stream_frame_colors(colors, transition=0 if frame.accent else None)
        self.socket.sendto(packet, (self.ip, self.udp_port))
        self.next_send_at = now + 1.0 / self.fps

    def send_payload(self, payload, club_features=None):
        if not self.enabled:
            return

        if club_features is not None:
            self.send_club_frame(club_features)
            return

        target_level = self._target_level(payload)
        response = self.attack if target_level > self.level else self.release
        self.level += (target_level - self.level) * response

        self.send_level(self.level)

    def tick(self):
        if not self.enabled:
            return
        self.level += (self.base_brightness - self.level) * self.release
        self.send_level(self.level)

    def send_level(self, level, force=False):
        if not self.enabled:
            return
        if self.socket is None:
            self._open_stream("lazy reopen")

        now = time.monotonic()
        if not force and now < self.next_send_at:
            return
        self.next_send_at = now + (1.0 / max(1.0, self.fps))

        brightness = int(round(clamp(level, 0, 255)))
        self.last_brightness = brightness
        corrected_rgb = [
            int(round(channel * scale * brightness / 255.0))
            for channel, scale in zip(self.color, self.color_scales)
        ]
        frame = self._build_stream_frame(corrected_rgb)
        self.socket.sendto(frame, (self.ip, self.udp_port))

    def send_club_frame(self, features, force=False):
        if not self.enabled:
            return
        if self.socket is None:
            self._open_stream("lazy reopen")

        now = time.monotonic()
        if not force and now < self.next_send_at:
            return
        self.next_send_at = now + (1.0 / max(1.0, self.fps))

        if features.get("hard_flash"):
            channel_value = 0 if features.get("hard_flash_blackout") else self.club_max_brightness
            colors = [[channel_value, channel_value, channel_value] for _panel in self.panels]
            self.last_brightness = channel_value
            self.socket.sendto(
                self._build_stream_frame_colors(colors, transition=0),
                (self.ip, self.udp_port),
            )
            return

        colors = []
        max_channel = 0
        for index, panel in enumerate(self.panels):
            color = club_color_for_position(panel["nx"], index, features, output_profile="nanoleaf")
            corrected_rgb = [
                int(round(clamp(channel, 0.0, 1.0) * self.club_max_brightness * scale))
                for channel, scale in zip(color, self.club_color_scales)
            ]
            max_channel = max(max_channel, max(corrected_rgb, default=0))
            colors.append(corrected_rgb)
        self.last_brightness = max_channel
        self.socket.sendto(self._build_stream_frame_colors(colors), (self.ip, self.udp_port))

    def sync_realtime_state(self, active, view_serial):
        if not self.enabled or not self.reconnect_on_view_change:
            return
        if active == self.realtime_active and view_serial == self.last_view_serial:
            return

        previous_active = self.realtime_active
        self.realtime_active = active
        self.last_view_serial = view_serial

        if active:
            self.level = float(self.base_brightness)
            self.energy_average = None
            reason = "visualizer activated" if not previous_active else "view command"
            self._open_stream(reason)
            self.send_level(self.base_brightness, force=True)
        elif previous_active:
            self._close_stream("visualizer inactive")

    def _target_level(self, payload):
        return realtime_target_level(
            payload,
            self,
            self.bin_order,
            self.base_brightness,
            self.max_brightness,
            self.curve,
            self.intensity,
            self.steady_gain,
            self.transient_gain,
            self.fullness_gain,
        )

    def _api_path(self, suffix=""):
        return f"/api/v1/{self.token}{suffix}"

    def _request_json(self, method, path, payload=None, tolerate_empty=False):
        url = f"http://{self.ip}:{self.rest_port}{path}"
        body = None
        headers = {}
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5.0) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"{method} {path} failed with HTTP {exc.code}{suffix}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"{method} {url} failed: {exc.reason}") from exc

        if not raw:
            if tolerate_empty:
                return None
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{method} {path} returned non-JSON response: {raw!r}") from exc

    def _get_panels(self):
        layout = self._request_json("GET", self._api_path("/panelLayout/layout"))
        position_data = layout.get("positionData") or []
        panels = []
        for panel in position_data:
            panel_id = panel.get("panelId")
            if panel_id is None or panel.get("shapeType") == 12:
                continue
            try:
                parsed = {"id": int(panel_id), "x": float(panel.get("x", 0)), "y": float(panel.get("y", 0))}
            except (TypeError, ValueError):
                continue
            panels.append(parsed)

        if not panels:
            return []
        order = os.environ.get("NANOLEAF_PANEL_ORDER", "").split(",")
        x_range = max(panel["x"] for panel in panels) - min(panel["x"] for panel in panels)
        y_range = max(panel["y"] for panel in panels) - min(panel["y"] for panel in panels)
        axis = "x" if x_range >= y_range else "y"
        low = min(panel[axis] for panel in panels)
        span = max(x_range, y_range)
        rows = sorted({panel["y"] for panel in panels})
        # The two sails form their own highest row, above seven hull triangles.
        top_row_is_sails = len(panels) == 9 and len(rows) == 3 and sum(
            panel["y"] == rows[-1] for panel in panels
        ) == 2
        explicit = len(order) == len(panels) and set(order) == {str(panel["id"]) for panel in panels}
        if explicit:
            panels.sort(key=lambda panel: order.index(str(panel["id"])))
        for index, panel in enumerate(panels):
            panel["zone"] = "sail" if top_row_is_sails and panel["y"] == rows[-1] else "hull"
            if explicit or not span:
                panel["nx"] = index / (len(panels) - 1) if len(panels) > 1 else 0.5
            else:
                panel["nx"] = (panel[axis] - low) / span
            if os.environ.get("NANOLEAF_REVERSE_DIRECTION") == "1":
                panel["nx"] = 1 - panel["nx"]
        # Hi-hats alternate between the two sails, so they need distinct sides.
        sails = sorted((panel for panel in panels if panel["zone"] == "sail"), key=lambda panel: panel["nx"])
        for index, panel in enumerate(sails):
            panel["nx"] = index / max(1, len(sails) - 1)
        return panels

    def _enable_external_control(self):
        payloads = [
            {
                "write": {
                    "command": "display",
                    "version": "2.0",
                    "animType": "extControl",
                    "extControlVersion": "v2",
                    "colorType": "HSB",
                    "palette": [],
                    "animData": "",
                    "loop": False,
                }
            },
            {
                "write": {
                    "command": "display",
                    "version": "1.0",
                    "animType": "extControl",
                    "colorType": "HSB",
                    "palette": [],
                    "animData": "",
                    "loop": False,
                }
            },
            {"select": "*ExtControl*"},
        ]

        errors = []
        for payload in payloads:
            try:
                self._request_json("PUT", self._api_path("/effects"), payload, tolerate_empty=True)
                return
            except RuntimeError as exc:
                errors.append(str(exc))
        raise RuntimeError("could not enable Nanoleaf external-control mode:\n  " + "\n  ".join(errors))

    def _open_stream(self, reason):
        self._close_stream(None)
        self._enable_external_control()
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.next_send_at = 0.0
        print(f"Nanoleaf external-control restarted: {reason}, panels={len(self.panel_ids)}", flush=True)

    def _close_stream(self, reason):
        if self.socket is None:
            return
        self.socket.close()
        self.socket = None
        if reason:
            print(f"Nanoleaf UDP stream closed: {reason}", flush=True)

    def _build_stream_frame(self, color):
        frame = bytearray(len(self.panel_ids).to_bytes(2, "big"))
        red, green, blue = color
        for panel_id in self.panel_ids:
            frame.extend(panel_id.to_bytes(2, "big"))
            frame.extend(bytes((red, green, blue, 0)))
            frame.extend(int(self.transition).to_bytes(2, "big"))
        return bytes(frame)

    def _build_stream_frame_colors(self, colors, transition=None):
        frame = bytearray(len(self.panel_ids).to_bytes(2, "big"))
        transition_value = self.transition if transition is None else transition
        for panel_id, color in zip(self.panel_ids, colors):
            red, green, blue = color
            frame.extend(panel_id.to_bytes(2, "big"))
            frame.extend(bytes((red, green, blue, 0)))
            frame.extend(int(transition_value).to_bytes(2, "big"))
        return bytes(frame)


def run_wled_test(args):
    wled = WLEDRealtimeSink(args)
    if not wled.enabled:
        raise RuntimeError("--wled-test requires --wled-ip")

    print(
        "Sending WLED test pulse. If the strip stays unchanged, check WLED Sync Interfaces: "
        "UDP realtime/DDP input must be enabled.",
        flush=True,
    )

    start = time.monotonic()
    frame_period = 1.0 / max(1, args.fps)
    while time.monotonic() - start < args.wled_test_duration:
        elapsed = time.monotonic() - start
        phase = (math.sin(elapsed * math.pi * 2.0) + 1.0) * 0.5
        level = args.wled_base_brightness + (args.wled_max_brightness - args.wled_base_brightness) * phase
        wled.send_level(level)
        time.sleep(frame_period)

    wled.send_level(0)
    print("WLED test pulse finished.", flush=True)


def run_nanoleaf_test(args):
    nanoleaf = NanoleafRealtimeSink(args)
    if not nanoleaf.enabled:
        raise RuntimeError("--nanoleaf-test requires --nanoleaf-ip")

    print(
        "Sending Nanoleaf test pulse. If the panels stay unchanged, check the token, "
        "local network reachability, and UDP port 60222.",
        flush=True,
    )

    start = time.monotonic()
    frame_period = 1.0 / max(1.0, args.nanoleaf_fps)
    while time.monotonic() - start < args.nanoleaf_test_duration:
        elapsed = time.monotonic() - start
        phase = (math.sin(elapsed * math.pi * 2.0) + 1.0) * 0.5
        level = args.nanoleaf_base_brightness + (
            args.nanoleaf_max_brightness - args.nanoleaf_base_brightness
        ) * phase
        nanoleaf.send_level(level, force=True)
        time.sleep(frame_period)

    nanoleaf.send_level(args.nanoleaf_base_brightness, force=True)
    print("Nanoleaf test pulse finished.", flush=True)


def probe_amplitude(power, sample_count):
    if sample_count <= 0 or power <= 0:
        return 0.0
    return min(1.0, (2.0 * math.sqrt(power)) / sample_count)


def combine_probe_amplitudes(amplitudes, mode):
    if not amplitudes:
        return 0.0
    if mode == "max":
        return max(amplitudes)
    if mode == "mean":
        return sum(amplitudes) / len(amplitudes)
    return math.sqrt(sum(value * value for value in amplitudes) / len(amplitudes))


def band_weight(index, count):
    if count <= 1:
        return 1.0
    pos = index / (count - 1)
    return 1.25 - 0.35 * pos


def mix_neighbor_bins(bins, amount):
    if amount <= 0.0 or len(bins) <= 1:
        return bins
    mixed = []
    for index, value in enumerate(bins):
        neighbors = []
        if index > 0:
            neighbors.append(bins[index - 1])
        if index + 1 < len(bins):
            neighbors.append(bins[index + 1])
        neighbor_average = sum(neighbors) / len(neighbors) if neighbors else value
        mixed.append(int(round(value * (1.0 - amount) + neighbor_average * amount)))
    return mixed


def order_bins_for_display(bins, order):
    if order == "high-to-low":
        return list(reversed(bins))
    return bins


def zero_payload(args, seq):
    return {
        "rms": 0,
        "peak": 0,
        "bins": [0] * args.bands,
        "rate": args.fps,
        "seq": seq,
        "ts": time.time(),
    }


def payload_has_audio(payload):
    if payload.get("rms", 0) > VISUALIZER_NOISE_FLOOR or payload.get("peak", 0) > VISUALIZER_NOISE_FLOOR:
        return True
    return any(value > VISUALIZER_NOISE_FLOOR for value in payload.get("bins") or [])


def held_payload(payload, held, seq):
    copy = dict(held)
    copy["seq"] = seq
    copy["ts"] = time.time()
    copy["rate"] = payload.get("rate", copy.get("rate", 25))
    return copy


def publish_payload(client, topic, payload):
    return client.publish(topic, json.dumps(payload, separators=(",", ":")), qos=0, retain=False)


def open_fifo_reader(path):
    return os.open(path, os.O_RDONLY | os.O_NONBLOCK)


def drain_fifo(fd, pcm_buffer, max_buffer_bytes, read_chunk):
    total = 0
    saw_eof = False

    while True:
        try:
            chunk = os.read(fd, read_chunk)
        except BlockingIOError:
            break
        except InterruptedError:
            continue

        if not chunk:
            saw_eof = True
            break

        total += len(chunk)
        pcm_buffer.extend(chunk)
        if len(pcm_buffer) > max_buffer_bytes:
            del pcm_buffer[: len(pcm_buffer) - max_buffer_bytes]

    return total, saw_eof


def next_pcm_block(pcm_buffer, block_bytes, flowing):
    """Early music arrives in bursts. Hand it on evenly, one block per tick, from a small reserve."""
    blocks = len(pcm_buffer) // block_bytes
    if blocks < (1 if flowing else 3):
        return None
    if blocks > 5:
        del pcm_buffer[: (blocks - 3) * block_bytes]
    data = bytes(pcm_buffer[:block_bytes])
    del pcm_buffer[:block_bytes]
    return data


def latest_pcm_window(pcm_buffer, target_bytes, bytes_per_frame, min_bytes):
    usable = len(pcm_buffer) - (len(pcm_buffer) % bytes_per_frame)
    if usable < min_bytes:
        return None

    window_bytes = min(target_bytes, usable)
    window_bytes -= window_bytes % bytes_per_frame
    if window_bytes < min_bytes:
        return None

    start = usable - window_bytes
    return bytes(pcm_buffer[start:usable])


def visualizer_payload(args, mono, rms, peak, band_probes, analysis_rate, seq):
    if rms < args.rms_gate and peak < args.peak_gate:
        return zero_payload(args, seq)

    sample_count = len(mono)
    powers = iter(probe_powers(mono, analysis_rate, [freq for probes in band_probes for freq in probes]))
    bins = []
    for index, probes in enumerate(band_probes):
        amplitudes = [probe_amplitude(next(powers), sample_count) for _ in probes]
        amplitude = combine_probe_amplitudes(amplitudes, args.band_probe_mode) * band_weight(index, len(band_probes))
        bins.append(compress_level(amplitude, args.band_gain))
    bins = mix_neighbor_bins(bins, args.band_neighbor_mix)

    return {
        "rms": compress_level(rms, args.rms_gain),
        "peak": compress_level(peak, args.peak_gain),
        "bins": order_bins_for_display(bins, args.bin_order),
        "rate": args.fps,
        "seq": seq,
        "ts": time.time(),
    }


def iter_audio_file_payloads(args):
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        args.club_test_audio,
        "-f",
        "s32le",
        "-acodec",
        "pcm_s32le",
        "-ac",
        str(args.channels),
        "-ar",
        str(args.rate),
        "-",
    ]
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE)
    except OSError as exc:
        raise RuntimeError("ffmpeg is required for --club-test-audio") from exc

    bytes_per_frame = args.channels * 4
    raw_frame_bytes = int(args.rate / args.fps) * bytes_per_frame
    analysis_rate = args.rate / args.stride
    band_probes = band_probes_for_rate(analysis_rate, args.bands, args.band_probes)
    seq = 0
    try:
        while True:
            data = process.stdout.read(raw_frame_bytes)
            if not data:
                break
            usable = len(data) - (len(data) % bytes_per_frame)
            if usable <= 0:
                continue
            data = data[:usable]
            mono, rms, peak = pcm_to_mono_s32le(data, args.channels, args.stride)
            if len(mono) < 32:
                continue
            seq += 1
            yield seq, seq / float(args.fps), visualizer_payload(args, mono, rms, peak, band_probes, analysis_rate, seq)
    finally:
        if process.stdout:
            process.stdout.close()
        status = process.wait()
        if status:
            raise RuntimeError(f"ffmpeg exited with status {status}")


def run_club_audio_test(args):
    analyzer = ClubAudioAnalyzer(args)
    quiet = hook = beat = predicted = high = strobe = drop = downbeat = hard_flash = soft_groove = 0
    max_hype = 0.0
    max_adaptive_hype = 0.0
    max_vocal_presence = 0.0
    max_hype_at = 0.0
    max_strobe_at = 0.0
    sample_count = 0
    summary_rows = []
    last_features = None

    print(f"Club audio test: {args.club_test_audio}", flush=True)
    print(f"Party override: {'ON' if args.club_test_party_override else 'OFF'}", flush=True)
    for seq, timestamp, payload in iter_audio_file_payloads(args):
        features = analyzer.update(payload, args.bin_order, timestamp, args.club_test_party_override)
        last_features = features
        sample_count += 1
        if not payload_has_audio(payload):
            quiet += 1
        if features["hype"] >= 0.55:
            hook += 1
        if features["bass_beat"]:
            beat += 1
        if features["predicted_groove"]:
            predicted += 1
        if features["soft_groove_hit"]:
            soft_groove += 1
        if features["high_hit"]:
            high += 1
        if features["drop_hit"]:
            drop += 1
        if features["downbeat"]:
            downbeat += 1
        if features["extreme_hit"]:
            strobe += 1
            max_strobe_at = timestamp
        if features["hard_flash"]:
            hard_flash += 1
        if features["hype"] > max_hype:
            max_hype = features["hype"]
            max_hype_at = timestamp
        max_adaptive_hype = max(max_adaptive_hype, features["adaptive_hype"])
        max_vocal_presence = max(max_vocal_presence, features["vocal_presence"])

        if args.club_test_log_interval > 0 and seq % args.club_test_log_interval == 0:
            line = (
                f"t={timestamp:6.2f}s rms={payload['rms']:02d} peak={payload['peak']:02d} "
                f"hype={features['hype']:.2f} ah={features['adaptive_hype']:.2f} "
                f"bass={features['bass']:.2f} mid={features['mid']:.2f} high={features['high']:.2f} "
                f"rel_e={features['relative_energy']:.2f} rel_m={features['relative_mid']:.2f} "
                f"vp={features['vocal_presence']:.2f} bo={features['bass_onset']:.2f} "
                f"mo={features['mid_onset']:.2f} ho={features['high_onset']:.2f} "
                f"groove={features['groove_pulse']:.2f} soft={features['soft_groove_pulse']:.2f} "
                f"vwave={features['vocal_wave_flash']:.2f} laser={features['laser_flash']:.2f} "
                f"confetti={features['confetti_flash']:.2f} punch={features['drop_punch']:.2f} "
                f"beat_i={(features['beat_interval'] or 0.0):.2f} beat_conf={features['beat_grid_confidence']:.2f} "
                f"drop={features['drop_intensity']:.2f} strobe={features['strobe_flash']:.2f} "
                f"hard={1 if features['hard_flash'] else 0} black={1 if features['hard_flash_blackout'] else 0} "
                f"beat={1 if features['bass_beat'] else 0} pred={1 if features['predicted_groove'] else 0} "
                f"soft_hit={1 if features['soft_groove_hit'] else 0} "
                f"down={1 if features['downbeat'] else 0} drop_hit={1 if features['drop_hit'] else 0} "
                f"hit={1 if features['extreme_hit'] else 0} leader={features['signal_leader']}"
            )
            print(line, flush=True)
        if features["hype"] >= 0.62 or features["extreme_hit"]:
            summary_rows.append((
                features["hype"],
                timestamp,
                features["bass"],
                features["mid"],
                features["high"],
                features["drop_intensity"],
                features["strobe_flash"],
            ))

    if sample_count == 0:
        raise RuntimeError("No audio frames decoded from --club-test-audio")

    duration = sample_count / float(args.fps)
    diversity = 0
    if last_features is not None:
        sample_colors = [
            color_to_bytes(club_color_for_position(index / 15.0, index, last_features), 255)
            for index in range(16)
        ]
        diversity = len(set(sample_colors))
    print(
        f"summary frames={sample_count} duration={duration:.1f}s quiet={quiet} "
        f"hook_frames={hook} bass_beats={beat} predicted_grooves={predicted} soft_grooves={soft_groove} "
        f"downbeats={downbeat} "
        f"high_hits={high} drops={drop} strobes={strobe} hard_flashes={hard_flash} "
        f"max_hype={max_hype:.2f}@{max_hype_at:.2f}s max_adaptive_hype={max_adaptive_hype:.2f} "
        f"max_vocal_presence={max_vocal_presence:.2f} "
        f"last_strobe={max_strobe_at:.2f}s color_diversity={diversity}/16",
        flush=True,
    )
    for hype, timestamp, bass, mid, high_value, drop_value, strobe_value in sorted(summary_rows, reverse=True)[:8]:
        print(
            f"hotspot t={timestamp:6.2f}s hype={hype:.2f} bass={bass:.2f} mid={mid:.2f} high={high_value:.2f} "
            f"drop={drop_value:.2f} strobe={strobe_value:.2f}",
            flush=True,
        )


def run(args):
    ensure_fifo(args.fifo)
    controls = RoomControls()
    renderer = RoomRenderer(controls)
    try:
        from music_director import Director
        controls.director = Director(controls)
    except (ImportError, OSError) as exc:
        print("Original ohne Musikregie:", type(exc).__name__, flush=True)
    client, base_topic = mqtt_client(args, controls)
    wled = WLEDRealtimeSink(args)
    nanoleaf = NanoleafRealtimeSink(args, deferred=True)
    # Both WLED outputs and the boat use the same RGB balance in room mode.
    if wled.enabled or os.environ.get("ROOM_SPEAKER_IP"):
        nanoleaf.club_color_scales = wled.club_color_scales
    troubled = {}

    def trouble(name, error):
        print(f"{name} output unavailable ({type(error).__name__}); retrying in 5 s", flush=True)
        # A device that stays away is worth one entry, not one every five seconds.
        if controls.director and time.monotonic()-troubled.get(name, -600) >= 600:
            troubled[name] = time.monotonic()
            controls.director.journal.event("Störung", note=f"{name}: {type(error).__name__}")

    wall = NanoleafWorker(nanoleaf, trouble=trouble)
    speakers = None
    if os.environ.get("ROOM_SPEAKER_IP"):
        speaker_args = argparse.Namespace(**vars(args))
        speaker_args.wled_ip = os.environ["ROOM_SPEAKER_IP"]
        speaker_args.wled_led_count = len(SPEAKER_PIXELS) + 1
        speaker_args.wled_port = int(os.environ.get("ROOM_SPEAKER_PORT", DDP_PORT))
        speakers = WLEDRealtimeSink(speaker_args)
    next_wled_retry = next_speaker_retry = 0.0
    showing = False
    # With the early tap the analysis hears the music ROOM_AHEAD_MS before the room does. Each
    # output then waits until the sound arrives, minus the time it needs to become light.
    ahead = float(os.environ.get("ROOM_AHEAD_MS", "0"))

    def on_time(name, latency):
        return Delay((ahead - float(os.environ.get(name, latency))) / 1000, args.fps)

    strip_on_time = on_time("ROOM_STRIP_LATENCY_MS", "45")
    wall_on_time = on_time("ROOM_WALL_LATENCY_MS", "95")
    spectrum_on_time = on_time("ROOM_STRIP_LATENCY_MS", "45")

    def render(now, has_signal, features):
        nonlocal next_wled_retry, next_speaker_retry, showing
        frame = renderer.frame(now, has_signal, features)
        if controls.director:
            frame = controls.director.apply(now, frame, features)
        if frame is not None and not showing:
            for strip in filter(None, (wled, speakers)):
                strip.take_over()
        showing = frame is not None
        wall.submit(wall_on_time(frame))
        frame = strip_on_time(frame)
        # Original stays the unchanged reference.
        original = not controls.director or controls.director.mode == "Original"
        gamma = 1.0 if original else STRIP_GAMMA
        if now >= next_wled_retry:
            try:
                wled.send_room_frame(frame, gamma)
            except OSError as error:
                trouble("WLED", error)
                next_wled_retry = now + 5.0
        if speakers and frame is not None and now >= next_speaker_retry:
            try:
                speakers.send_speakers(frame, gamma)
            except OSError as error:
                trouble("Speaker WLED", error)
                next_speaker_retry = now + 5.0

    club_analyzer = ClubAudioAnalyzer(args)
    topic = f"{base_topic}/{args.topic_suffix}"

    bytes_per_frame = args.channels * 4
    raw_frame_bytes = int(args.rate / args.fps) * bytes_per_frame
    min_analysis_bytes = bytes_per_frame * args.stride * 32
    max_buffer_bytes = max(raw_frame_bytes * args.keep_frames, raw_frame_bytes + args.read_chunk)
    if ahead:
        max_buffer_bytes = raw_frame_bytes * 8
    flowing = False
    analysis_rate = args.rate / args.stride
    band_probes = band_probes_for_rate(analysis_rate, args.bands, args.band_probes)
    frame_period = 1.0 / args.fps
    mqtt_period = 1.0 / args.mqtt_fps
    fifo_fd = open_fifo_reader(args.fifo)
    pcm_buffer = bytearray()
    seq = 0
    next_frame = time.monotonic()
    next_mqtt_publish = 0.0
    last_audio_byte_at = 0.0
    last_zero_at = 0.0
    last_wait_log_at = 0.0
    last_audio_payload = None
    last_audio_payload_at = 0.0
    status = None
    next_status_publish = 0.0
    inline_latency_log_active = False

    print(
        "Visualizer timing: "
        f"fps={args.fps}, frame={frame_period * 1000:.1f}ms, "
        f"mqtt_fps={args.mqtt_fps:.1f}, "
        f"analysis_window={raw_frame_bytes / bytes_per_frame / args.rate * 1000:.1f}ms, "
        f"max_local_buffer={max_buffer_bytes / bytes_per_frame / args.rate * 1000:.1f}ms",
        flush=True,
    )

    while True:
        now = time.monotonic()
        if now < next_frame:
            time.sleep(min(0.01, next_frame - now))
            continue
        if now - next_frame > frame_period:
            next_frame = now
        next_frame += frame_period
        frame_started = now

        bytes_read, saw_eof = drain_fifo(fifo_fd, pcm_buffer, max_buffer_bytes, args.read_chunk)
        now = time.monotonic()
        if bytes_read:
            last_audio_byte_at = now
            last_zero_at = 0.0
            last_wait_log_at = 0.0

        idle_for = now - last_audio_byte_at if last_audio_byte_at else float("inf")
        new_status = "online" if idle_for < args.stop_timeout else "waiting"
        if status != new_status or now >= next_status_publish:
            client.publish(f"{topic}/status", new_status, retain=True)
            status = new_status
            next_status_publish = now + 5.0
        if idle_for < args.stop_timeout:
            if ahead:
                data = next_pcm_block(pcm_buffer, raw_frame_bytes, flowing)
                flowing = data is not None
            else:
                data = latest_pcm_window(pcm_buffer, raw_frame_bytes, bytes_per_frame, min_analysis_bytes)
            if data is not None:
                analysis_started = time.monotonic()
                mono, rms, peak = pcm_to_mono_s32le(data, args.channels, args.stride)
                if len(mono) >= 32:
                    seq += 1
                    payload = visualizer_payload(args, mono, rms, peak, band_probes, analysis_rate, seq)
                    if payload_has_audio(payload):
                        last_audio_payload = dict(payload)
                        last_audio_payload_at = now
                        publish_payload_value = payload
                    elif (
                        last_audio_payload is not None
                        and (now - last_audio_payload_at) <= args.payload_zero_hold
                    ):
                        publish_payload_value = held_payload(payload, last_audio_payload, seq)
                    else:
                        publish_payload_value = payload
                    analysis_ms = (time.monotonic() - analysis_started) * 1000.0
                    buffer_ms = len(pcm_buffer) / bytes_per_frame / args.rate * 1000.0
                    bytes_read_ms = bytes_read / bytes_per_frame / args.rate * 1000.0
                    window_ms = len(data) / bytes_per_frame / args.rate * 1000.0
                    if args.include_debug_fields:
                        publish_payload_value.update(
                            {
                                "analysis_ms": round(analysis_ms, 2),
                                "buffer_ms": round(buffer_ms, 2),
                                "bytes_read_ms": round(bytes_read_ms, 2),
                                "window_ms": round(window_ms, 2),
                            }
                        )
                    oled_fields = renderer.oled_fields(now)
                    if oled_fields:
                        publish_payload_value = dict(publish_payload_value, **oled_fields)
                    publish_payload_value = spectrum_on_time(publish_payload_value)
                    mqtt_sent = False
                    if now >= next_mqtt_publish:
                        publish_payload(client, topic, publish_payload_value)
                        mqtt_sent = True
                        if next_mqtt_publish == 0.0 or next_mqtt_publish < now - mqtt_period:
                            next_mqtt_publish = now + mqtt_period
                        else:
                            next_mqtt_publish += mqtt_period
                    has_signal = payload_has_audio(payload) and (bytes_read > 0 or ahead > 0)
                    club_features = club_analyzer.room_features(payload, args.bin_order, now) if has_signal else None
                    render(now, has_signal, club_features)
                    if controls.director:
                        controls.director.journal.frame((time.monotonic()-frame_started)*1000)
                    if args.debug_latency and seq % args.latency_log_interval == 0:
                        wled_value = wled.last_brightness if wled.enabled else -1
                        nanoleaf_value = nanoleaf.last_brightness if nanoleaf.enabled else -1
                        held_value = 1 if publish_payload_value is not payload else 0
                        club_debug = ""
                        if club_features is not None:
                            club_debug = (
                                f" hype={club_features['hype']:.2f}"
                                f" ah={club_features['adaptive_hype']:.2f}"
                                f" b={club_features['bass']:.2f}"
                                f" m={club_features['mid']:.2f}"
                                f" h={club_features['high']:.2f}"
                                f" vp={club_features['vocal_presence']:.2f}"
                                f" bo={club_features['bass_onset']:.2f}"
                                f" mo={club_features['mid_onset']:.2f}"
                                f" ho={club_features['high_onset']:.2f}"
                                f" gp={club_features['groove_pulse']:.2f}"
                                f" sg={club_features['soft_groove_pulse']:.2f}"
                                f" vw={club_features['vocal_wave_flash']:.2f}"
                                f" laser={club_features['laser_flash']:.2f}"
                                f" conf={club_features['confetti_flash']:.2f}"
                                f" punch={club_features['drop_punch']:.2f}"
                                f" bi={(club_features['beat_interval'] or 0.0):.2f}"
                                f" bc={club_features['beat_grid_confidence']:.2f}"
                                f" drop={club_features['drop_intensity']:.2f}"
                                f" stro={club_features['strobe_flash']:.2f}"
                                f" hard={1 if club_features['hard_flash'] else 0}"
                                f" strobes={1 if club_features['strobes_enabled'] else 0}"
                                f" black={1 if club_features['hard_flash_blackout'] else 0}"
                                f" beat={1 if club_features['bass_beat'] else 0}"
                                f" pred={1 if club_features['predicted_groove'] else 0}"
                                f" down={1 if club_features['downbeat'] else 0}"
                                f" drop_hit={1 if club_features['drop_hit'] else 0}"
                                f" hit={1 if club_features['extreme_hit'] else 0}"
                            )
                        inline_latency_log_active = write_latency_log(
                            args,
                            f"seq={seq:06d} "
                            f"read={bytes_read_ms:6.1f}ms "
                            f"buffer={buffer_ms:6.1f}ms "
                            f"window={window_ms:6.1f}ms "
                            f"analysis={analysis_ms:5.1f}ms "
                            f"peak={payload['peak']:02d} "
                            f"rms={payload['rms']:02d} "
                            f"| wled={wled_value:03d} "
                            f"nanoleaf={nanoleaf_value:03d} "
                            f"listen={1 if controls.listen else 0} "
                            f"mqtt={1 if mqtt_sent else 0} "
                            f"held={held_value}"
                            f"{club_debug}"
                        )
                    continue

        render(now, False, None)

        if args.debug_latency and not bytes_read and last_audio_byte_at == 0.0 and (
            last_wait_log_at == 0.0 or (now - last_wait_log_at) >= args.no_audio_log_interval
        ):
            inline_latency_log_active = finish_inline_latency_log(inline_latency_log_active)
            print(
                f"waiting for PCM bytes on {args.fifo}; "
                "if another visualizer process is running, stop it because FIFO readers compete",
                flush=True,
            )
            last_wait_log_at = now

        if saw_eof or idle_for >= args.stop_timeout:
            pcm_buffer.clear()
            if last_zero_at == 0.0 or (now - last_zero_at) >= args.idle_zero_interval:
                seq += 1
                publish_payload(client, topic, zero_payload(args, seq))
                last_zero_at = now


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Publish Shairport Sync PCM visualizer values to MQTT.")
    parser.add_argument("--fifo", default="/run/shairport-visualizer/audio.pcm")
    parser.add_argument("--config", default="/etc/shairport-sync.conf")
    parser.add_argument("--rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=2)
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--mqtt-fps", type=float, default=20.0)
    parser.add_argument("--bands", type=int, default=16)
    parser.add_argument("--band-probes", type=int, default=5)
    parser.add_argument("--stride", type=int, default=4)
    parser.add_argument("--rms-gate", type=float, default=0.0015)
    parser.add_argument("--peak-gate", type=float, default=0.006)
    parser.add_argument("--band-gain", type=float, default=95.0)
    parser.add_argument("--rms-gain", type=float, default=35.0)
    parser.add_argument("--peak-gain", type=float, default=18.0)
    parser.add_argument("--bin-order", choices=["high-to-low", "low-to-high"], default="high-to-low")
    parser.add_argument("--band-probe-mode", choices=["rms", "mean", "max"], default="rms")
    parser.add_argument("--band-neighbor-mix", type=float, default=0.18)
    parser.add_argument("--read-chunk", type=int, default=65536)
    parser.add_argument("--keep-frames", type=int, default=2)
    parser.add_argument("--stop-timeout", type=float, default=0.8)
    parser.add_argument("--idle-zero-interval", type=float, default=1.0)
    parser.add_argument("--payload-zero-hold", type=float, default=0.25)
    parser.add_argument("--debug-latency", action="store_true")
    parser.add_argument("--include-debug-fields", action="store_true")
    parser.add_argument("--latency-log-interval", type=int, default=25)
    parser.add_argument("--latency-log-lines", action="store_true")
    parser.add_argument("--latency-log-width", type=int, default=180)
    parser.add_argument("--no-audio-log-interval", type=float, default=2.0)
    parser.add_argument("--topic-suffix", default="visualizer")
    parser.add_argument("--client-id", default="shairport-visualizer")
    parser.add_argument("--mqtt-host")
    parser.add_argument("--mqtt-port", type=int)
    parser.add_argument("--mqtt-username")
    parser.add_argument("--mqtt-password")
    parser.add_argument("--mqtt-topic")
    parser.add_argument("--club-mode-default", choices=["ON", "OFF"], default="OFF")
    parser.add_argument("--club-mode-topic", help="MQTT topic base for Club Mode, defaults to <base_topic>/club_mode.")
    parser.add_argument("--party-override-default", choices=["ON", "OFF"], default="OFF")
    parser.add_argument("--party-override-topic", help="MQTT topic base for Party Override, defaults to <base_topic>/party_override.")
    parser.add_argument("--strobes-default", choices=["ON", "OFF"], default="OFF")
    parser.add_argument("--strobes-topic", help="MQTT topic base for Strobes, defaults to <base_topic>/strobes.")
    parser.add_argument("--club-hype-gain", type=float, default=1.15)
    parser.add_argument("--club-spark-gain", type=float, default=0.85)
    parser.add_argument("--club-wave-speed", type=float, default=1.0)
    parser.add_argument("--club-color-gain", type=float, default=1.28)
    parser.add_argument("--club-strobe-gain", type=float, default=0.62)
    parser.add_argument("--club-beat-sensitivity", type=float, default=1.45)
    parser.add_argument("--club-groove-gain", type=float, default=1.18)
    parser.add_argument("--club-palette-shift", type=float, default=1.0)
    parser.add_argument("--club-color-rotation-speed", type=float, default=1.0)
    parser.add_argument("--club-color-rotation-gain", type=float, default=1.0)
    parser.add_argument("--club-color-spread", type=float, default=1.0)
    parser.add_argument("--club-hard-flash-gain", type=float, default=1.0)
    parser.add_argument("--club-hard-flash-frames", type=int, default=3)
    parser.add_argument("--club-hard-flash-cooldown", type=float, default=1.2)
    parser.add_argument("--club-hard-flash-blackout", choices=["ON", "OFF"], default="ON")
    parser.add_argument("--adaptive-pop-gain", type=float, default=1.0)
    parser.add_argument("--adaptive-mid-groove-gain", type=float, default=1.0)
    parser.add_argument("--adaptive-min-show-energy", type=float, default=0.18)
    parser.add_argument("--party-override-gain", type=float, default=1.35)
    parser.add_argument("--party-override-flash-gain", type=float, default=1.15)
    parser.add_argument("--beat-grid-sensitivity", type=float, default=1.0)
    parser.add_argument("--drop-detector-gain", type=float, default=1.0)
    parser.add_argument("--club-test-audio", help="Decode an audio file with ffmpeg and print Club Mode analysis without MQTT/devices.")
    parser.add_argument("--club-test-log-interval", type=int, default=40)
    parser.add_argument("--club-test-party-override", action="store_true")
    parser.add_argument("--wled-ip", help="Enable WLED realtime DDP output to this host/IP.")
    parser.add_argument("--wled-view-topic", help="MQTT topic that carries VISUALIZER/MEDIA view state for WLED gating.")
    parser.add_argument("--wled-require-visualizer-view", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--wled-port", type=int, default=DDP_PORT)
    parser.add_argument("--wled-led-count", type=int, default=90)
    parser.add_argument("--wled-color", type=parse_rgb, default=parse_rgb("255,158,61"), help="Warm white RGB as R,G,B.")
    parser.add_argument("--wled-channel-order", type=parse_channel_order, default="rgb")
    parser.add_argument("--wled-ddp-data-type", type=parse_u8_auto, default=DDP_DATA_TYPE_RGB24)
    parser.add_argument("--wled-red-scale", type=float, default=1.0)
    parser.add_argument("--wled-green-scale", type=float, default=0.62)
    parser.add_argument("--wled-blue-scale", type=float, default=0.28)
    parser.add_argument("--wled-base-brightness", type=int, default=8)
    parser.add_argument("--wled-max-brightness", type=int, default=150)
    parser.add_argument("--wled-attack", type=float, default=0.45)
    parser.add_argument("--wled-release", type=float, default=0.18)
    parser.add_argument("--wled-curve", type=float, default=1.05)
    parser.add_argument("--wled-intensity", type=float, default=1.0)
    parser.add_argument("--wled-steady-gain", type=float, default=0.10)
    parser.add_argument("--wled-transient-gain", type=float, default=2.4)
    parser.add_argument("--wled-fullness-gain", type=float, default=0.55)
    parser.add_argument("--wled-club-max-brightness", type=int, default=220)
    parser.add_argument("--wled-test", action="store_true", help="Send a standalone WLED pulse without MQTT or Shairport FIFO.")
    parser.add_argument("--wled-test-duration", type=float, default=10.0)
    parser.add_argument("--nanoleaf-ip", help="Enable Nanoleaf Shapes external-control UDP output to this host/IP.")
    parser.add_argument("--nanoleaf-token", help="Nanoleaf local API token. Can also be set via NANOLEAF_TOKEN.")
    parser.add_argument("--nanoleaf-rest-port", type=int, default=NANOLEAF_REST_PORT)
    parser.add_argument("--nanoleaf-udp-port", type=int, default=NANOLEAF_STREAM_PORT)
    parser.add_argument("--nanoleaf-fps", type=float, default=12.0)
    parser.add_argument("--nanoleaf-transition", type=int, default=1)
    parser.add_argument("--nanoleaf-reconnect-on-view-change", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--nanoleaf-color", type=parse_rgb, default=parse_rgb("255,158,61"), help="Warm white RGB as R,G,B.")
    parser.add_argument("--nanoleaf-red-scale", type=float, default=1.0)
    parser.add_argument("--nanoleaf-green-scale", type=float, default=0.62)
    parser.add_argument("--nanoleaf-blue-scale", type=float, default=0.28)
    parser.add_argument("--nanoleaf-base-brightness", type=int, default=8)
    parser.add_argument("--nanoleaf-max-brightness", type=int, default=150)
    parser.add_argument("--nanoleaf-attack", type=float, default=0.45)
    parser.add_argument("--nanoleaf-release", type=float, default=0.18)
    parser.add_argument("--nanoleaf-curve", type=float, default=1.05)
    parser.add_argument("--nanoleaf-intensity", type=float, default=1.0)
    parser.add_argument("--nanoleaf-steady-gain", type=float, default=0.10)
    parser.add_argument("--nanoleaf-transient-gain", type=float, default=2.4)
    parser.add_argument("--nanoleaf-fullness-gain", type=float, default=0.55)
    parser.add_argument("--nanoleaf-club-max-brightness", type=int, default=180)
    parser.add_argument("--nanoleaf-test", action="store_true", help="Send a standalone Nanoleaf pulse without MQTT or Shairport FIFO.")
    parser.add_argument("--nanoleaf-test-duration", type=float, default=10.0)
    args = parser.parse_args(argv)
    args.wled_base_brightness = clamp(args.wled_base_brightness, 0, 255)
    args.wled_max_brightness = clamp(args.wled_max_brightness, args.wled_base_brightness, 255)
    args.wled_attack = clamp(args.wled_attack, 0.0, 1.0)
    args.wled_release = clamp(args.wled_release, 0.0, 1.0)
    args.wled_curve = max(0.1, args.wled_curve)
    args.wled_intensity = max(0.1, args.wled_intensity)
    args.wled_steady_gain = max(0.0, args.wled_steady_gain)
    args.wled_transient_gain = max(0.0, args.wled_transient_gain)
    args.wled_fullness_gain = max(0.0, args.wled_fullness_gain)
    args.wled_club_max_brightness = clamp(args.wled_club_max_brightness, 0, 255)
    args.club_hype_gain = max(0.0, args.club_hype_gain)
    args.club_spark_gain = max(0.0, args.club_spark_gain)
    args.club_wave_speed = max(0.0, args.club_wave_speed)
    args.club_color_gain = max(0.0, args.club_color_gain)
    args.club_strobe_gain = max(0.0, args.club_strobe_gain)
    args.club_beat_sensitivity = max(0.1, args.club_beat_sensitivity)
    args.club_groove_gain = max(0.0, args.club_groove_gain)
    args.club_palette_shift = max(0.0, args.club_palette_shift)
    args.club_color_rotation_speed = max(0.0, args.club_color_rotation_speed)
    args.club_color_rotation_gain = max(0.0, args.club_color_rotation_gain)
    args.club_color_spread = max(0.0, args.club_color_spread)
    args.club_hard_flash_gain = max(0.0, args.club_hard_flash_gain)
    args.club_hard_flash_frames = max(0, min(8, args.club_hard_flash_frames))
    args.club_hard_flash_cooldown = max(0.0, args.club_hard_flash_cooldown)
    args.adaptive_pop_gain = max(0.0, args.adaptive_pop_gain)
    args.adaptive_mid_groove_gain = max(0.0, args.adaptive_mid_groove_gain)
    args.adaptive_min_show_energy = clamp(args.adaptive_min_show_energy, 0.0, 0.6)
    args.party_override_gain = max(0.0, args.party_override_gain)
    args.party_override_flash_gain = max(0.0, args.party_override_flash_gain)
    args.beat_grid_sensitivity = max(0.1, args.beat_grid_sensitivity)
    args.drop_detector_gain = max(0.0, args.drop_detector_gain)
    args.club_test_log_interval = max(0, args.club_test_log_interval)
    args.band_neighbor_mix = clamp(args.band_neighbor_mix, 0.0, 0.5)
    args.mqtt_fps = clamp(args.mqtt_fps, 1.0, float(args.fps))
    args.wled_red_scale = clamp(args.wled_red_scale, 0.0, 1.0)
    args.wled_green_scale = clamp(args.wled_green_scale, 0.0, 1.0)
    args.wled_blue_scale = clamp(args.wled_blue_scale, 0.0, 1.0)
    args.nanoleaf_base_brightness = clamp(args.nanoleaf_base_brightness, 0, 255)
    args.nanoleaf_max_brightness = clamp(args.nanoleaf_max_brightness, args.nanoleaf_base_brightness, 255)
    args.nanoleaf_attack = clamp(args.nanoleaf_attack, 0.0, 1.0)
    args.nanoleaf_release = clamp(args.nanoleaf_release, 0.0, 1.0)
    args.nanoleaf_curve = max(0.1, args.nanoleaf_curve)
    args.nanoleaf_intensity = max(0.1, args.nanoleaf_intensity)
    args.nanoleaf_steady_gain = max(0.0, args.nanoleaf_steady_gain)
    args.nanoleaf_transient_gain = max(0.0, args.nanoleaf_transient_gain)
    args.nanoleaf_fullness_gain = max(0.0, args.nanoleaf_fullness_gain)
    args.nanoleaf_club_max_brightness = clamp(args.nanoleaf_club_max_brightness, 0, 255)
    args.nanoleaf_red_scale = clamp(args.nanoleaf_red_scale, 0.0, 1.0)
    args.nanoleaf_green_scale = clamp(args.nanoleaf_green_scale, 0.0, 1.0)
    args.nanoleaf_blue_scale = clamp(args.nanoleaf_blue_scale, 0.0, 1.0)
    args.nanoleaf_fps = clamp(args.nanoleaf_fps, 1.0, float(args.fps))
    args.nanoleaf_transition = max(0, min(65535, args.nanoleaf_transition))
    return args


def main():
    print(SCRIPT_VERSION, flush=True)
    args = parse_args()
    if args.wled_test:
        run_wled_test(args)
        return
    if args.nanoleaf_test:
        run_nanoleaf_test(args)
        return
    if args.club_test_audio:
        run_club_audio_test(args)
        return
    run(args)


if __name__ == "__main__":
    main()
