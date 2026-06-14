#!/usr/bin/env python3
import argparse
import array
import json
import math
import os
import re
import socket
import stat
import sys
import time

import paho.mqtt.client as mqtt


SCRIPT_VERSION = "shairport-visualizer-wled-2026-06-14-5"
VISUALIZER_MAX_VALUE = 63
VISUALIZER_NOISE_FLOOR = 2
DDP_PORT = 4048
DDP_HEADER_BYTES = 10
DDP_MAX_DATA_BYTES = 1440
DDP_FLAGS_PUSH = 0x41
DDP_DATA_TYPE_RGB24 = 0x1A
DDP_DESTINATION_DISPLAY = 0x01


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
        os.chmod(path, 0o666)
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


def mqtt_client(args):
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

    if username:
        client.username_pw_set(username, password or None)
    if hasattr(client, "max_queued_messages_set"):
        client.max_queued_messages_set(2)
    if hasattr(client, "max_inflight_messages_set"):
        client.max_inflight_messages_set(1)
    client.connect(host, port, keepalive=30)
    client.loop_start()
    return client, base_topic.rstrip("/")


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


def goertzel_power(samples, rate, freq):
    n = len(samples)
    if n == 0:
        return 0.0
    k = int(0.5 + (n * freq / rate))
    omega = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(omega)
    q0 = q1 = q2 = 0.0
    scale = 1.0 / 2147483648.0
    for sample in samples:
        q0 = coeff * q1 - q2 + sample * scale
        q2 = q1
        q1 = q0
    return max(0.0, q1 * q1 + q2 * q2 - q1 * q2 * coeff)


def pcm_to_mono_s32le(data, channels, stride):
    values = array.array("i")
    if values.itemsize != 4:
        raise RuntimeError("Python array('i') is not 32-bit on this platform")
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()

    mono = []
    peak = 0
    total = 0.0
    count = 0
    frame_width = channels
    step = frame_width * stride
    for offset in range(0, len(values) - frame_width + 1, step):
        acc = 0
        for channel in range(channels):
            sample = values[offset + channel]
            acc += sample
            abs_sample = abs(sample)
            if abs_sample > peak:
                peak = abs_sample
        mixed = int(acc / channels)
        mono.append(mixed)
        total += (mixed / 2147483648.0) ** 2
        count += 1

    rms = math.sqrt(total / count) if count else 0.0
    return mono, rms, peak / 2147483648.0


def compress_level(value, gain):
    value = max(0.0, value)
    return max(0, min(VISUALIZER_MAX_VALUE, int(round(math.log1p(value * gain) / math.log1p(gain) * VISUALIZER_MAX_VALUE))))


def clamp(value, low, high):
    return max(low, min(high, value))


def parse_rgb(value):
    parts = value.split(",")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("expected R,G,B")
    try:
        return tuple(clamp(int(part.strip()), 0, 255) for part in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected numeric R,G,B values") from exc


class WLEDRealtimeSink:
    def __init__(self, args):
        self.enabled = bool(args.wled_ip)
        self.address = (args.wled_ip, args.wled_port)
        self.led_count = args.wled_led_count
        self.color = args.wled_color
        self.base_brightness = args.wled_base_brightness
        self.max_brightness = args.wled_max_brightness
        self.attack = args.wled_attack
        self.release = args.wled_release
        self.curve = args.wled_curve
        self.intensity = args.wled_intensity
        self.steady_gain = args.wled_steady_gain
        self.transient_gain = args.wled_transient_gain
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
            f"leds={self.led_count}, color={self.color}",
            flush=True,
        )

    def send_payload(self, payload):
        if not self.enabled:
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
        color_data = bytes(
            int(round(channel * brightness / 255.0))
            for channel in self.color
        )
        frame = color_data * self.led_count
        self._send_ddp_frame(frame)

    def _target_level(self, payload):
        rms = clamp(payload.get("rms", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
        peak = clamp(payload.get("peak", 0) / VISUALIZER_MAX_VALUE, 0.0, 1.0)
        bins = payload.get("bins") or []
        bass = 0.0
        if bins:
            bass_count = max(1, min(5, len(bins)))
            bass_bins = bins[-bass_count:] if self.bin_order == "high-to-low" else bins[:bass_count]
            bass = clamp(sum(bass_bins) / len(bass_bins) / VISUALIZER_MAX_VALUE, 0.0, 1.0)

        energy = clamp((0.30 * rms) + (0.50 * peak) + (0.20 * bass), 0.0, 1.0)
        if self.energy_average is None:
            self.energy_average = energy
        average_response = 0.015 if energy > self.energy_average else 0.08
        self.energy_average += (energy - self.energy_average) * average_response

        transient = max(0.0, energy - self.energy_average)
        visual_energy = clamp(
            (energy * self.steady_gain) + (transient * self.transient_gain * self.intensity),
            0.0,
            1.0,
        )
        shaped = visual_energy ** self.curve
        return self.base_brightness + (self.max_brightness - self.base_brightness) * shaped

    def _send_ddp_frame(self, frame):
        offset = 0
        while offset < len(frame):
            chunk = frame[offset: offset + DDP_MAX_DATA_BYTES]
            header = bytearray(DDP_HEADER_BYTES)
            header[0] = DDP_FLAGS_PUSH
            header[1] = self.sequence & 0x0F
            header[2] = DDP_DATA_TYPE_RGB24
            header[3] = DDP_DESTINATION_DISPLAY
            header[4:8] = offset.to_bytes(4, "big")
            header[8:10] = len(chunk).to_bytes(2, "big")
            self.socket.sendto(header + chunk, self.address)
            offset += len(chunk)
        self.sequence = (self.sequence + 1) & 0x0F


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


def goertzel_amplitude(power, sample_count):
    if sample_count <= 0 or power <= 0:
        return 0.0
    return min(1.0, (2.0 * math.sqrt(power)) / sample_count)


def band_weight(index, count):
    if count <= 1:
        return 1.0
    pos = index / (count - 1)
    return 1.25 - 0.35 * pos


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
    bins = []
    for index, probes in enumerate(band_probes):
        amplitudes = [
            goertzel_amplitude(goertzel_power(mono, analysis_rate, freq), sample_count)
            for freq in probes
        ]
        amplitude = max(amplitudes, default=0.0) * band_weight(index, len(band_probes))
        bins.append(compress_level(amplitude, args.band_gain))

    return {
        "rms": compress_level(rms, args.rms_gain),
        "peak": compress_level(peak, args.peak_gain),
        "bins": order_bins_for_display(bins, args.bin_order),
        "rate": args.fps,
        "seq": seq,
        "ts": time.time(),
    }


def run(args):
    ensure_fifo(args.fifo)
    client, base_topic = mqtt_client(args)
    wled = WLEDRealtimeSink(args)
    topic = f"{base_topic}/{args.topic_suffix}"

    bytes_per_frame = args.channels * 4
    raw_frame_bytes = int(args.rate / args.fps) * bytes_per_frame
    min_analysis_bytes = bytes_per_frame * args.stride * 32
    max_buffer_bytes = max(raw_frame_bytes * args.keep_frames, raw_frame_bytes + args.read_chunk)
    analysis_rate = args.rate / args.stride
    band_probes = band_probes_for_rate(analysis_rate, args.bands, args.band_probes)
    frame_period = 1.0 / args.fps
    fifo_fd = open_fifo_reader(args.fifo)
    pcm_buffer = bytearray()
    seq = 0
    next_frame = time.monotonic()
    last_audio_byte_at = 0.0
    last_zero_at = 0.0
    last_wait_log_at = 0.0
    last_audio_payload = None
    last_audio_payload_at = 0.0
    status = None

    print(
        "Visualizer timing: "
        f"fps={args.fps}, frame={frame_period * 1000:.1f}ms, "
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
        wled_sent = False

        bytes_read, saw_eof = drain_fifo(fifo_fd, pcm_buffer, max_buffer_bytes, args.read_chunk)
        now = time.monotonic()
        if bytes_read:
            last_audio_byte_at = now
            last_zero_at = 0.0
            last_wait_log_at = 0.0
            if status != "online":
                client.publish(f"{topic}/status", "online", retain=True)
                status = "online"

        if bytes_read:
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
                    publish_payload(client, topic, publish_payload_value)
                    wled.send_payload(payload)
                    wled_sent = True
                    if args.debug_latency and seq % args.latency_log_interval == 0:
                        wled_debug = f" wled={wled.last_brightness}" if wled.enabled else ""
                        held_debug = " held=1" if publish_payload_value is not payload else ""
                        print(
                            f"seq={seq} read={bytes_read_ms:.1f}ms "
                            f"buffer={buffer_ms:.1f}ms window={window_ms:.1f}ms "
                            f"analysis={analysis_ms:.1f}ms peak={payload['peak']} rms={payload['rms']}"
                            f"{wled_debug}{held_debug}",
                            flush=True,
                        )
                    continue

        idle_for = now - last_audio_byte_at if last_audio_byte_at else float("inf")
        if not wled_sent and wled.enabled and idle_for < args.stop_timeout:
            wled.tick()

        if args.debug_latency and not bytes_read and last_audio_byte_at == 0.0 and (
            last_wait_log_at == 0.0 or (now - last_wait_log_at) >= args.no_audio_log_interval
        ):
            print(
                f"waiting for PCM bytes on {args.fifo}; "
                "if another visualizer process is running, stop it because FIFO readers compete",
                flush=True,
            )
            last_wait_log_at = now

        if saw_eof or idle_for >= args.stop_timeout:
            pcm_buffer.clear()
            if status != "waiting":
                client.publish(f"{topic}/status", "waiting", retain=True)
                status = "waiting"
            if last_zero_at == 0.0 or (now - last_zero_at) >= args.idle_zero_interval:
                seq += 1
                publish_payload(client, topic, zero_payload(args, seq))
                last_zero_at = now


def main():
    print(SCRIPT_VERSION, flush=True)
    parser = argparse.ArgumentParser(description="Publish Shairport Sync PCM visualizer values to MQTT.")
    parser.add_argument("--fifo", default="/run/shairport-visualizer/audio.pcm")
    parser.add_argument("--config", default="/etc/shairport-sync.conf")
    parser.add_argument("--rate", type=int, default=48000)
    parser.add_argument("--channels", type=int, default=2)
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--bands", type=int, default=16)
    parser.add_argument("--band-probes", type=int, default=9)
    parser.add_argument("--stride", type=int, default=4)
    parser.add_argument("--rms-gate", type=float, default=0.0015)
    parser.add_argument("--peak-gate", type=float, default=0.006)
    parser.add_argument("--band-gain", type=float, default=95.0)
    parser.add_argument("--rms-gain", type=float, default=35.0)
    parser.add_argument("--peak-gain", type=float, default=18.0)
    parser.add_argument("--bin-order", choices=["high-to-low", "low-to-high"], default="high-to-low")
    parser.add_argument("--read-chunk", type=int, default=65536)
    parser.add_argument("--keep-frames", type=int, default=2)
    parser.add_argument("--stop-timeout", type=float, default=0.8)
    parser.add_argument("--idle-zero-interval", type=float, default=1.0)
    parser.add_argument("--payload-zero-hold", type=float, default=1.2)
    parser.add_argument("--debug-latency", action="store_true")
    parser.add_argument("--include-debug-fields", action="store_true")
    parser.add_argument("--latency-log-interval", type=int, default=25)
    parser.add_argument("--no-audio-log-interval", type=float, default=2.0)
    parser.add_argument("--topic-suffix", default="visualizer")
    parser.add_argument("--client-id", default="shairport-visualizer")
    parser.add_argument("--mqtt-host")
    parser.add_argument("--mqtt-port", type=int)
    parser.add_argument("--mqtt-username")
    parser.add_argument("--mqtt-password")
    parser.add_argument("--mqtt-topic")
    parser.add_argument("--wled-ip", help="Enable WLED realtime DDP output to this host/IP.")
    parser.add_argument("--wled-port", type=int, default=DDP_PORT)
    parser.add_argument("--wled-led-count", type=int, default=90)
    parser.add_argument("--wled-color", type=parse_rgb, default=parse_rgb("255,180,95"), help="Warm white RGB as R,G,B.")
    parser.add_argument("--wled-base-brightness", type=int, default=10)
    parser.add_argument("--wled-max-brightness", type=int, default=180)
    parser.add_argument("--wled-attack", type=float, default=0.90)
    parser.add_argument("--wled-release", type=float, default=0.10)
    parser.add_argument("--wled-curve", type=float, default=0.70)
    parser.add_argument("--wled-intensity", type=float, default=1.0)
    parser.add_argument("--wled-steady-gain", type=float, default=0.22)
    parser.add_argument("--wled-transient-gain", type=float, default=5.0)
    parser.add_argument("--wled-test", action="store_true", help="Send a standalone WLED pulse without MQTT or Shairport FIFO.")
    parser.add_argument("--wled-test-duration", type=float, default=10.0)
    args = parser.parse_args()
    args.wled_base_brightness = clamp(args.wled_base_brightness, 0, 255)
    args.wled_max_brightness = clamp(args.wled_max_brightness, args.wled_base_brightness, 255)
    args.wled_attack = clamp(args.wled_attack, 0.0, 1.0)
    args.wled_release = clamp(args.wled_release, 0.0, 1.0)
    args.wled_curve = max(0.1, args.wled_curve)
    args.wled_intensity = max(0.1, args.wled_intensity)
    args.wled_steady_gain = max(0.0, args.wled_steady_gain)
    args.wled_transient_gain = max(0.0, args.wled_transient_gain)
    if args.wled_test:
        run_wled_test(args)
        return
    run(args)


if __name__ == "__main__":
    main()
