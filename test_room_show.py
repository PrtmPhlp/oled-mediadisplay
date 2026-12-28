"""Tests for rack mapping, continuous beat-driven motion and independent Nanoleaf output."""

import cmath
import importlib.util
import io
import math
import struct
import room_show
from unittest.mock import MagicMock, patch
import queue
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from render_preview import FPS, demo_features
from room_show import DEFAULT_PALETTE, Delay, NanoleafWorker, RoomControls, RoomRenderer, cover_palette, rack_pixel

ZONES = {
    "middle": [x / 9 for x in range(10)], "top": [x / 9 for x in range(10)],
    "records": [x / 9 for x in range(10)], "hull": [x / 6 for x in range(7)], "sail": [0.0, 1.0],
}


def play(seconds, brightness=100):
    controls = RoomControls()
    controls.brightness = brightness
    renderer = RoomRenderer(controls)
    frames = []
    for index in range(int(seconds * FPS)):
        features = demo_features(index)
        frames.append(renderer.frame(100 + index / FPS, features is not None, features))
    return frames


def play_with_oled(seconds, listen=True):
    controls = RoomControls()
    controls.listen = listen
    controls.brightness = 100
    renderer = RoomRenderer(controls)
    frames, fields = [], []
    for index in range(int(seconds * FPS)):
        features = demo_features(index)
        now = 100 + index / FPS
        fields.append(renderer.oled_fields(now))
        frames.append(renderer.frame(now, features is not None, features))
    return frames, fields


def load_visualizer():
    try:
        import paho.mqtt.client  # noqa: F401
    except ImportError:
        # The sinks under test never touch MQTT.
        package = type(sys)("paho")
        package.mqtt = type(sys)("paho.mqtt")
        package.mqtt.client = type(sys)("paho.mqtt.client")
        sys.modules.update({"paho": package, "paho.mqtt": package.mqtt,
                            "paho.mqtt.client": package.mqtt.client})
    spec = importlib.util.spec_from_file_location(
        "visualizer", Path(__file__).with_name("shairport-visualizer.py"))
    visualizer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(visualizer)
    return visualizer


def zone_levels(frame, zone):
    return [max(frame.color(zone, x, n)) for n, x in enumerate(ZONES[zone])]


class RoomTests(unittest.TestCase):
    def test_oled_fields_count_kicks_and_leave_the_show_alone(self):
        frames, fields = play_with_oled(20)
        self.assertEqual([frame and frame.color("middle", 0.5, 5) for frame in frames],
                         [frame and frame.color("middle", 0.5, 5) for frame in play(20)])
        sent = [entry for entry in fields if entry]
        kicks = (sent[-1]["kc"] - sent[0]["kc"]) % 256
        # The demo has a bass drum every half second in verse (4-10 s) and chorus (14-24 s).
        self.assertGreaterEqual(kicks, 20)
        self.assertLessEqual(kicks, 34)
        self.assertGreater((sent[-1]["bc"] - sent[0]["bc"]) % 256, 20)
        for entry in sent:
            self.assertTrue(0 <= entry["bp"] < 200 and 0 <= entry["ks"] <= 63 and 0 <= entry["en"] <= 63)
            self.assertTrue(260 <= entry["bt"] <= 1100)
            self.assertTrue(all(0 <= entry[name] <= 63 for name in ("nt", "vo", "bu", "bs", "tr")))
        self.assertEqual(play_with_oled(3, listen=False)[1], [{}] * (3 * FPS))

    def test_cover_cleanup_and_palette(self):
        image = Image.new("RGB", (48, 48), "darkred")
        image.paste("lime", (32, 0, 48, 48))
        picture = io.BytesIO()
        image.save(picture, "PNG")
        red, green = cover_palette(picture.getvalue())
        self.assertGreater(red[0], red[1])
        self.assertGreater(green[1], green[0])
        self.assertEqual(cover_palette(b"invalid"), DEFAULT_PALETTE)

    def test_pale_covers_keep_room_color_even_on_kicks(self):
        base = replace(play(1)[-1], master=.6, kick=1., hat=1., peak=1., strobe=0)
        for tint in ((.61,.97,1.), (1.,.84,.85)):
            frame = replace(base, colors=(tint,)*4)
            for zone in ZONES:
                for i in range(30):
                    rgb = frame.color(zone, i/29, i)
                    self.assertLessEqual(max(rgb), frame.master)
                    self.assertLess(min(rgb), .88*max(rgb))
                    self.assertGreater(min(rgb), .25*max(rgb))
            self.assertLess(min(frame.wheel(0)), min(tint))
        gray = replace(base, colors=((1.,1.,1.),)*4)
        for zone in ZONES:
            rgb = gray.color(zone, .5)
            self.assertAlmostEqual(min(rgb), max(rgb))

    def test_speaker_corners_and_direction(self):
        pixels = room_show.SPEAKER_PIXELS
        self.assertEqual(len(pixels), 198)
        for start, end, part, side, first in (
                (0, 14, "outer", 0, 0), (15, 53, "lid", 0, 0),
                (54, 68, "inner", 0, 1), (69, 101, "bridge", 0, 0),
                (102, 117, "inner", 1, 0), (118, 155, "lid", 1, 1),
                (156, 167, "outer", 1, 1), (168, 197, "shelf", 1, 0)):
            self.assertEqual(pixels[start], (part, first, side))
            self.assertEqual(pixels[end], (part, 1-first, side))

    def test_speaker_accent_on_both_lids(self):
        frame = replace(play(1)[-1], colors=((1., .05, .05),)*4, strobe=0,
                        scene=2, beat_age=1., flow=0., hat=0., impact=0.)
        for side in (0, 1):
            edge = frame.speaker_color("lid", 0., side)
            center = frame.speaker_color("lid", .5, side)
            self.assertGreater(center[1]/max(center), edge[1]/max(edge)+.2)
            self.assertEqual(max(center), center[0])
        hue = room_show.colorsys.rgb_to_hsv(*frame.speaker_pair[1])[0]
        self.assertAlmostEqual(hue, .075*1.1)
        # With the slow drift held still, the accent moves with the bar.
        moving = replace(frame, groove=1., beat_age=0.)
        for side in (0, 1):
            def green(beat):
                rgb = replace(moving, bar_beat=beat).speaker_color("lid", .65, side)
                return rgb[1]/max(rgb)
            self.assertGreater(green(1), green(3))
        pair = replace(frame, scroll=0., colors=((1., 0., 0.),)*2 + ((0., 0., 1.),)*2)
        self.assertEqual(pair.speaker_pair, (pair.wheel(0.), pair.wheel(.5)))

    def test_boat_tracks_speaker_hues_through_all_scenes(self):
        base = replace(play(1)[-1], strobe=0, strobe_age=0, hat=1., impact=1.,
                       travel=.46, colors=((.5, .1, 1.), (.4, .2, 1.), (0., 1., .9), (0., .9, .8)))
        for scene in range(4):
            for step in range(12):
                frame = replace(base, scene=scene, scroll=step/12)
                for zone in ("hull", "sail"):
                    for pos in ZONES[zone]:
                        panel = frame.color(zone, pos)
                        side = int(pos >= .5)
                        lid = frame.speaker_color("lid", pos if zone == "hull" else .25+.5*side, side)
                        for a, b in zip(panel, lid):
                            self.assertAlmostEqual(a/max(panel), b/max(lid))

    def test_speakers_follow_music_and_master(self):
        base = replace(play(1)[-1], master=.6, strobe=0, kick=0, punch=0,
                       vocal=0, impact=0, colors=((1., 1., 1.),)*4)
        for part, u, side, event in (("outer", 0, 0, "kick"), ("inner", 0, 1, "kick"),
                                     ("bridge", .5, 0, "vocal"), ("lid", .5, 1, "build")):
            before = base.speaker_color(part, u, side)
            after = replace(base, **{event: 1.}).speaker_color(part, u, side)
            self.assertGreater(max(after), max(before))
        for strobe in (-1, 0, 1):
            frame = replace(base, strobe=strobe, master=.01)
            for pixel in room_show.SPEAKER_PIXELS:
                rgb = frame.speaker_color(*pixel)
                self.assertLessEqual(max(rgb), .01)
                if strobe:      # white and black together with the rack
                    self.assertEqual(rgb, frame.color("top", .5))
                else:
                    self.assertAlmostEqual(max(rgb), min(rgb))
        self.assertGreater(max(base.speaker_color("shelf", 0, 1)),
                           max(base.speaker_color("shelf", 1, 1)))

    def test_boxes_answer_deep_and_bright_hits_in_two_colors(self):
        base = replace(play(1)[-1], groove=1., beat_age=0., pulse=1., strobe=0, impact=0., kick=0.,
                       punch=0., hat=0., scroll=0., colors=((1., .4, .1),)*2 + ((.1, .5, 1.),)*2)
        deep, bright = replace(base, tone=-1.), replace(base, tone=1.)
        for part, louder, quieter in (("outer", deep, bright), ("shelf", deep, bright),
                                      ("inner", bright, deep)):
            self.assertGreater(max(louder.speaker_color(part, .5, 0)),
                               1.2*max(quieter.speaker_color(part, .5, 0)), part)
        def wall(frame):
            return [sum(c) for c in zip(*(frame.speaker_color(*p) for p in room_show.SPEAKER_PIXELS))]
        red, blue = wall(deep), wall(bright)
        self.assertGreater(red[0], red[2])
        self.assertGreater(blue[2], blue[0])
        # Rack and boat keep their own proven show.
        for zone in ZONES:
            self.assertEqual(zone_levels(deep, zone), zone_levels(bright, zone))

    def test_strip_between_the_boxes_dances_like_the_middle_of_the_rack(self):
        for beat in (0, 1, 2, 3):
            frame = replace(play(1)[-1], strobe=0, impact=0., hat=0., treble=0., kick=.3, punch=1., master=.5,
                            kick_age=.25, scene=beat, beat_count=beat)
            rack = [max(frame.color("middle", x/8, x)) for x in range(9)]
            strip = [max(frame.speaker_color("bridge", x/8, 0)) for x in range(9)]
            self.assertGreater(max(strip), 2*min(strip))
            for a, b in zip(rack, strip):
                self.assertAlmostEqual(b, a, delta=.03)

    def test_hits_are_told_apart_by_their_sound_at_any_volume(self):
        for volume in (.8, .2):
            r = RoomRenderer(RoomControls())
            heard = {"deep": [], "bright": []}
            for i in range(6*FPS):
                # Kick on one and three, snare on two and four, at 120 BPM.
                hit, kind = volume*math.exp(-(i % 20)/3), "deep" if i//20 % 2 == 0 else "bright"
                bins = [hit if (n < 3) == (kind == "deep") and (n < 3 or n >= 8) else 0. for n in range(16)]
                frame = r.frame(100 + i/FPS, True, {"energy": .5, "bins": bins})
                if i % 20 == 2 and i > 2*FPS:
                    heard[kind].append(frame.tone)
            self.assertLess(max(heard["deep"]), -.5)
            self.assertGreater(min(heard["bright"]), .5)

    def test_three_thirty_pixel_zones(self):
        self.assertEqual([rack_pixel(index, 90) for index in (0, 29, 30, 59, 60, 89)],
                         [("middle", 0), ("middle", 1), ("top", 0), ("top", 1),
                          ("records", 0), ("records", 1)])

    def test_enabled_and_brightness_commands(self):
        controls = RoomControls()
        controls.configure("test")
        published = {}
        client = SimpleNamespace(publish=lambda topic, value, **kw: published.update({topic: value}))
        def command(field, value, retain=False):
            return controls.on_message(client, SimpleNamespace(
                topic=f"test/room/{field}/set", payload=value, retain=retain))
        self.assertTrue(command("listen", b"OFF"))
        self.assertTrue(command("brightness", b"42.0"))
        self.assertEqual(published["test/room/listen/state"], "OFF")
        self.assertEqual(published["test/room/brightness/state"], "42")
        self.assertFalse(command("scene", b"Club"))
        self.assertFalse(command("listen", b"ON", retain=True))
        self.assertFalse(command("brightness", b"nan"))
        self.assertIsNone(RoomRenderer(controls).frame(100, True, {"energy": 1}))

    def test_display_gets_title_cover_and_only_fresh_events(self):
        controls = RoomControls()
        controls.configure("test")
        published = {}
        controls.client = SimpleNamespace(publish=lambda topic, value, **kw: published.update({topic: (value, kw)}))
        def message(field, value, retain=False):
            controls.on_message(controls.client, SimpleNamespace(topic=f"test/{field}", payload=value, retain=retain))
        message("title", b"Song", retain=True)
        message("play_start", b"--", retain=True)
        message("visualizer", b"{}")
        self.assertEqual(published, {"test-extension/title": (b"Song", {"retain": True})})
        message("play_start", b"--")
        self.assertIn("test-extension/play_start", published)

        # Left half white: in every row three bytes full, three empty.
        picture = Image.new("L", (96, 96))
        picture.paste(255, (0, 0, 48, 96))
        data = io.BytesIO()
        picture.save(data, "PNG")
        self.assertEqual(room_show.mono_cover(data.getvalue())[:6], b"\xff\xff\xff\0\0\0")
        dot = Image.new("L", (48, 48))
        dot.putpixel((1, 0), 255)
        data = io.BytesIO()
        dot.save(data, "PNG")
        self.assertEqual(room_show.mono_cover(data.getvalue())[0], 2)
        self.assertEqual(room_show.mono_cover(b"--"), b"--")
        message("cover", data.getvalue())
        until = time.monotonic() + 5
        while "test-extension/cover_mono" not in published and time.monotonic() < until:
            time.sleep(.01)
        self.assertEqual(len(published["test-extension/cover_mono"][0]), 288)

    def test_slider_scales_all_zones_including_flashes(self):
        full, half, dark = [play(6, value)[-1] for value in (100, 50, 0)]
        for strobe in (0, 1, -1):
            frames = [replace(f, strobe=strobe, strobe_age=abs(strobe)) for f in (full, half, dark)]
            for zone in ZONES:
                high, mid, low = [zone_levels(f, zone) for f in frames]
                if strobe != -1:
                    self.assertGreater(max(high), 0)
                self.assertEqual(mid, [v / 2 for v in high])
                self.assertEqual(max(low), 0)

    def test_one_percent_limits_the_next_frame_even_during_a_flash(self):
        controls = RoomControls()
        controls.brightness = 100
        r = RoomRenderer(controls)
        for i in range(120):
            r.frame(100 + i / FPS, True, demo_features(i))
        controls.brightness = 1
        frame = r.frame(103, True, demo_features(120))
        for zone in ZONES:
            self.assertLessEqual(max(zone_levels(frame, zone)), 0.01)
            flash = replace(frame, strobe=1, strobe_age=1)
            self.assertAlmostEqual(max(zone_levels(flash, zone)), 0.01)

    def test_every_zone_keeps_moving_through_the_whole_song(self):
        frames = play(30)
        for zone in ZONES:
            # Start after the two-second fade-in; check every one-second window.
            for start in range(2 * FPS, 30 * FPS - FPS, FPS // 2):
                window = [zone_levels(frame, zone) for frame in frames[start:start + FPS]]
                swing = max(max(column) - min(column) for column in zip(*window))
                self.assertGreater(swing, 0.08, f"{zone} stands still at {start / FPS:.1f} s")
                self.assertGreater(max(map(max, window)), 0.12, f"{zone} is dark at {start / FPS:.1f} s")

    def test_hull_pair_meets_on_third_beat_and_returns(self):
        base = replace(play(1)[-1], scene=3, impact=0, kick=0, strobe_age=0,
                       colors=((1., .3, .1),)*4, bands=(0.,)*7, master=1.)
        for beat, expected in ((0, 0), (.75, 1), (1.25, 2), (2, 3),
                               (2.75, 2), (3.25, 1), (4, 0)):
            frame = replace(base, bar_beat=int(beat)%4, beat_age=beat%1)
            levels = zone_levels(frame, "hull")
            self.assertEqual(levels.index(max(levels[:4])), expected)
            for i in range(3):
                self.assertAlmostEqual(levels[i], levels[6-i])

    def test_hull_chaser_steps_once_per_beat(self):
        frames = play(9)
        # Sample just before each kick, when the chaser has settled on its triangle.
        settled = frames[5 * FPS + 19:9 * FPS:20]
        heads = [round(frame.head, 2) for frame in settled]
        self.assertEqual([b - a for a, b in zip(heads, heads[1:])], [1.0] * (len(heads) - 1))

    @patch.object(room_show, "BEAT_LEAD", 0)
    def test_tempo_with_offbeats(self):
        for bpm in (90, 120, 128, 150):
            clock = room_show.BeatClock()
            period = 60 * FPS / bpm
            kicks = {round(j * period) for j in range(100)}
            beats = []
            for i in range(1200):
                now = 100 + i / FPS
                kick = i in kicks
                clock.feed(now, kick + 0.3 * ((i - round(period / 2)) in kicks), float(kick))
                if clock.tick(now, kick) and i >= 320:
                    beats.append(i)
            expected = sorted(i for i in kicks if 320 <= i < 1200)
            self.assertEqual(len(beats), len(expected), bpm)
            self.assertTrue(all(abs(i - j) <= 2 for i, j in zip(beats, expected)), bpm)

    def test_half_time_and_actual_tempo_change(self):
        clock = room_show.BeatClock()
        for i in range(1200):
            now = 100 + i / FPS
            kick = i % (40 if i < 600 else 16) == 0
            clock.feed(now, float(kick), float(kick))
            clock.tick(now, kick)
            if i == 599:
                self.assertAlmostEqual(60 / clock.period, 120, delta=1)
        self.assertAlmostEqual(60 / clock.period, 150, delta=1)

    def test_pause_clears_dance_history(self):
        r = RoomRenderer(RoomControls())
        for i in range(9 * FPS):
            r.frame(100 + i / FPS, True, demo_features(i))
        self.assertTrue(r.clock.locked)
        r.frame(111, True, {"energy": 0.1})
        self.assertFalse(r.clock.locked)
        self.assertEqual((r.floor, r.club, r.clock.count), (0, 0, 0))

    def test_regular_hits_and_quiet_returns_do_not_trigger_waves(self):
        r = RoomRenderer(RoomControls())
        for i in range(4 * FPS):
            r.frame(100 + i / FPS, True, {"energy": 0.3})
        r.club = 1
        for energy in (0.32, 0.24):
            frame = r.frame(r.last_frame + 0.025, True, {
                "drop_hit": True, "drop_intensity": 1, "energy": energy,
                "high": 0.25, "bass_beat": True})
            self.assertEqual(frame.impact, 0)

    def test_high_tones_do_not_look_like_a_kick(self):
        viz = load_visualizer()
        def bass(freq):
            pcm = b"".join(struct.pack("<i", int(2**28 * math.sin(2 * math.pi * freq * i / 48000))) * 2
                           for i in range(1200))
            samples, _, _ = viz.pcm_to_mono_s32le(pcm, 2, 4)
            return viz.probe_amplitude(viz.probe_powers(samples, 12000, [100])[0], len(samples))
        reference = bass(100)
        self.assertGreater(reference, 0.06)
        for freq in (11900, 12100):
            self.assertLess(bass(freq), 0.02 * reference)

    def test_audio_analysis_matches_a_plain_transform(self):
        # The last case ends in a partial stride, as at the end of a file.
        viz = load_visualizer()
        probes = [60, 100, 997, 5900]
        for frames in (1200, 1198):
            values = [round(2**29 * (math.sin(i*.013) + .5*math.sin(i*.9) + .3*math.cos(i*2.1)))
                      for i in range(frames*2)]
            samples, rms, peak = viz.pcm_to_mono_s32le(struct.pack(f"<{len(values)}i", *values), 2, 4)
            blocks = [values[i:i+8] for i in range(0, len(values), 8)]
            mono = [int(sum(block)/len(block)) for block in blocks]
            self.assertEqual(samples.tolist(), mono)
            self.assertEqual(peak, max(map(abs, values))/2**31)
            self.assertAlmostEqual(rms, math.sqrt(sum((v/2**31)**2 for v in mono)/len(mono)))
            for freq, power in zip(probes, viz.probe_powers(samples, 12000, probes)):
                turn = 2j*math.pi*int(.5 + len(mono)*freq/12000)/len(mono)
                expected = abs(sum(v/2**31*cmath.exp(-turn*i) for i, v in enumerate(mono)))**2
                self.assertAlmostEqual(power, expected)

    def test_wave_on_or_just_after_pattern_change_keeps_new_pattern(self):
        for delay in (0, 5, 24):
            r = RoomRenderer(RoomControls())
            r.last_signal = r.last_frame = 100
            r.session_start = 90
            r.clock.count = 16
            r.club = 1
            r.clock.tick = lambda now, kick: now == 100
            for index in range(delay + 1):
                frame = r.frame(100 + index / FPS, True, {
                    "drop_hit": index == delay, "drop_intensity": 1, "energy": 0.8, "high": 0.2})
            self.assertEqual(frame.scene, 1 if delay < 20 else 2)
            self.assertEqual(frame.impact, 1)
            self.assertEqual(frame.bar_beat, 0)
            self.assertEqual(r.frame(101, True, {}).scene, frame.scene)

    def test_pattern_follows_the_outline_on_the_beat_and_goes_on_when_it_is_lost(self):
        plan = {"until": 1e9}
        director = SimpleNamespace(cue=lambda now: None,
                                   pattern=lambda now: None if now > plan["until"] else 3 if now < 110.1 else 1)
        controls = RoomControls()
        controls.director = director
        r, plan["until"], seen = RoomRenderer(controls), 124, []
        for tick in range(30*FPS):
            now = 100+tick/FPS
            hit = tick % (FPS//2) == 0
            frame = r.frame(now, True, {"energy": .6, "bins": [.9*hit]*4+[.2]*12, "high": .2,
                                        "drop_hit": tick == 16*FPS, "drop_intensity": 1})
            seen.append((now, frame.scene, frame.beat_age))
        changes = [(now, new, age) for (_, old, _), (now, new, age) in zip(seen, seen[1:]) if old != new and now > 108]
        # One change with the music, none every 16 beats and none for a wave.
        self.assertEqual(changes[0][1], 1)
        self.assertAlmostEqual(changes[0][0], 110.1, delta=.3)
        self.assertLess(changes[0][2], .1)
        self.assertFalse([now for now, _, _ in changes[1:] if now < 124.1])

    def test_drop_wave_changes_pattern_and_silence_releases(self):
        frames = play(36)
        before, after = frames[14 * FPS - 1], frames[14 * FPS + 2]
        self.assertNotEqual(before.scene, after.scene)
        self.assertEqual(after.peak > 0.9, True)
        def peak(zone):
            # The wave's own share: the frame compared with the same frame without the wave.
            wave = frames[14 * FPS:14 * FPS + 60]
            return max(range(len(wave)), key=lambda index: max(zone_levels(wave[index], zone))
                       - max(zone_levels(replace(wave[index], impact=0.0), zone)))
        self.assertLess(peak("top"), peak("sail"))
        self.assertIsNone(frames[-1])

    def test_nanoleaf_uses_full_range_and_wled_keeps_its_ceiling(self):
        visualizer = load_visualizer()
        sent = {}
        wled = object.__new__(visualizer.WLEDRealtimeSink)
        wled.enabled, wled.led_count, wled.club_max_brightness = True, 90, 220
        wled.club_color_scales, wled.channel_order = (0.88, 0.82, 0.78), "rgb"
        wled._send_ddp_frame = lambda data: sent.setdefault("wled", []).append(max(data))
        wall = object.__new__(visualizer.NanoleafRealtimeSink)
        wall.next_send_at, wall.fps, wall.ip, wall.udp_port = 0.0, 1e9, "", 0
        wall.club_max_brightness, wall.club_color_scales = 180, (0.86, 0.82, 0.72)
        wall.panels = [{"zone": zone, "nx": x} for zone in ("hull", "sail") for x in ZONES[zone]]
        wall.socket = SimpleNamespace(sendto=lambda *a: None)
        wall._build_stream_frame_colors = lambda colors, transition=None: sent.setdefault("wall", []).append(
            max(max(color) for color in colors)) or b""
        for frame in play(24)[14 * FPS:]:
            wled.send_room_frame(frame)
            wall.send_room_frame(frame)
        self.assertLessEqual(max(sent["wled"]), 220)
        self.assertGreater(max(sent["wall"]), 200)
        # In a chorus the panels stay clearly visible between the hits as well.
        self.assertGreater(sorted(sent["wall"])[len(sent["wall"]) // 2], 120)

    def test_near_greys_keep_their_own_tone_instead_of_blue_and_pink(self):
        frame = play(16)[-1]
        warm = replace(frame, colors=((1., .97, .92),)*4)
        for red, green, blue in (*warm.room_palette, *warm.speaker_pair):
            self.assertLess(blue, min(red, green))
        # A fade from green to white passes through pale green only.
        for amount in (.1, .3, .5, .7, .8, .9, .95):
            colors = tuple(room_show.mix((.75, 1., .38), (1., 1., 1.), amount) for _ in range(4))
            for red, green, blue in replace(frame, colors=colors).room_palette:
                self.assertGreaterEqual(green, red)
                self.assertGreater(red, blue)

    def test_strips_deepen_pale_colors_but_keep_white_brightness_and_flashes(self):
        visualizer = load_visualizer()
        scales = (0.88, 0.82, 0.78)
        colors = [(0.7, 1.0, 0.4), (0.35, 0.5, 0.2), (1.0, 1.0, 1.0), (0.0, 0.0, 0.0)]
        plain = [visualizer.color_to_bytes(color, 220, scales) for color in colors]
        self.assertEqual(visualizer.strip_bytes(colors, 220, scales, gamma=1.0), b"".join(plain))
        data = visualizer.strip_bytes(colors, 220, scales, gamma=2.2)
        lime, dim, white, black = (data[start:start + 3] for start in range(0, 12, 3))
        self.assertEqual((lime[1], white, black), (plain[0][1], plain[2], plain[3]))
        self.assertLess(lime[2], plain[0][2] / 2)
        self.assertAlmostEqual(lime[2] / 2, dim[2], delta=1)     # same hue at every brightness
        self.assertEqual(visualizer.strip_bytes(colors[:1], 220, scales, "grb", 2.2),
                         bytes((lime[1], lime[0], lime[2])))

        sent = []
        wled = object.__new__(visualizer.WLEDRealtimeSink)
        wled.enabled, wled.led_count, wled.club_max_brightness = True, 90, 220
        wled.club_color_scales, wled.channel_order = scales, "rgb"
        wled._send_ddp_frame = sent.append
        frame = play(16)[-1]
        wled.send_room_frame(replace(frame, strobe=1))
        flash = tuple(channel * frame.master for channel in room_show.SPARK)
        self.assertEqual(sent[0], visualizer.color_to_bytes(flash, 220, scales) * 90)
        wled.send_speakers(replace(frame, strobe=1))
        self.assertEqual(sent.pop(), sent[0][:3] * 198 + b"\0\0\0")
        wled.send_speakers(frame)
        self.assertEqual((len(sent[1]), sent[1][-3:]), (199 * 3, b"\0\0\0"))
        # Both strips are corrected. Gamma 1, used for Original, sends the plain colors.
        rack = [frame.color(*rack_pixel(index, 90), index) for index in range(90)]
        boxes = [frame.speaker_color(*pixel) for pixel in room_show.SPEAKER_PIXELS]
        for send, colors in ((wled.send_room_frame, rack), (wled.send_speakers, boxes)):
            plain = b"".join(visualizer.color_to_bytes(color, 220, scales) for color in colors)
            for gamma, same in ((1.0, True), (2.2, False)):
                sent.clear()
                send(frame, gamma)
                self.assertEqual(sent[0][:len(plain)] == plain, same)

    def test_clock_finds_the_tempo_and_counts_through_a_passage_without_drums(self):
        controls = RoomControls()
        controls.brightness = 100
        renderer = RoomRenderer(controls)
        beats = []
        for index in range(24 * FPS):
            frame = renderer.frame(100 + index / FPS, True, demo_features(index))
            if frame.beat_count != (beats[-1][1] if beats else 0):
                beats.append((index / FPS, frame.beat_count))
        self.assertTrue(renderer.clock.locked)
        self.assertAlmostEqual(renderer.clock.period, 0.5, delta=0.01)
        # The demo song has a kick every 0.5 s, none from 10 to 14 s, and the drop at 14 s.
        steady = [moment for moment, _ in beats if moment >= 8]
        self.assertEqual(len(steady), 32)
        for moment in steady:
            late = (moment + 0.25) % 0.5 - 0.25
            self.assertLess(abs(late), 0.07, f"beat at {moment:.2f} s is off the grid")

    def test_main_light_pumps_on_the_beat(self):
        frames = [frame for frame in play(22)[16 * FPS:22 * FPS] if not frame.strobe]
        def mean(zone, chosen):
            levels = [sum(zone_levels(frame, zone)) / len(ZONES[zone]) for frame in frames if chosen(frame)]
            self.assertGreater(len(levels), 8)
            return sum(levels) / len(levels)
        for zone, factor in (("top", 1.8), ("middle", 1.6), ("records", 1.5), ("hull", 1.25)):
            on_beat = mean(zone, lambda frame: frame.beat_age < 0.08)
            before = mean(zone, lambda frame: 0.80 < frame.beat_age < 0.92)
            self.assertGreater(on_beat, factor * before, zone)
        records = [max(zone_levels(frame, "records")) for frame in frames]
        self.assertGreater(max(records) - min(records), 0.3)

    def test_hits_are_found_at_any_volume(self):
        def quiet(index):
            features = demo_features(index)
            return features and {**features, "high_hit": False, "bass_beat": False,
                                 "bins": [value * 0.12 for value in features["bins"]]}
        controls = RoomControls()
        controls.brightness = 100
        renderer = RoomRenderer(controls)
        frames = [renderer.frame(100 + index / FPS, True, quiet(index)) for index in range(9 * FPS)]
        verse = frames[5 * FPS:]
        self.assertGreaterEqual(sum(frame.hat > 0.9 for frame in verse), 6)
        self.assertGreaterEqual(sum(frame.kick > 0.9 * frame.punch > 0 for frame in verse), 6)

    def test_early_music_reaches_the_lights_when_it_is_heard(self):
        wait = Delay(0.125, 40)
        seen = [wait(tick) for tick in range(10)]
        self.assertEqual(seen[5:], [0, 1, 2, 3, 4])
        self.assertEqual(seen[:5], [0, 0, 0, 0, 0])
        self.assertEqual([Delay(-0.05, 40)(tick) for tick in range(3)], [0, 1, 2])

    def test_drop_in_club_music_strobes_white_and_black(self):
        frames = play(16)
        self.assertFalse(any(frame.strobe for frame in frames[:14 * FPS] if frame))
        flicker = [frame.strobe for frame in frames[14 * FPS:15 * FPS] if frame.strobe]
        self.assertEqual(flicker[:8], [1, 1, -1, -1, 1, 1, -1, -1])
        self.assertLessEqual(len(flicker), 24)
        on, off = frames[14 * FPS], frames[14 * FPS + 2]
        self.assertGreater(min(on.color("top", 0.3, 40)), 0.6)
        self.assertEqual(max(off.color("records", 0.5, 70)), 0)
        self.assertGreater(min(on.color("hull", 0.5, 3)), 0.6)
        self.assertNotEqual(frames[14 * FPS + 8].color("hull", 0.5, 3), frames[14 * FPS + 8].color("sail", 0.2, 7))
        self.assertFalse(any(frame.strobe for frame in play(22)[15 * FPS:]))

    def test_strobes_can_be_switched_off(self):
        controls = RoomControls()
        controls.strobes = False
        renderer = RoomRenderer(controls)
        frames = [renderer.frame(100 + index / FPS, True, demo_features(index)) for index in range(16 * FPS)]
        self.assertFalse(any(frame.strobe for frame in frames if frame))

    def test_bursts_of_early_music_are_handed_on_evenly(self):
        visualizer = load_visualizer()
        buffer, flowing, taken = bytearray(), False, []
        for tick in range(40):
            if tick % 2 == 0:
                buffer.extend(bytes([tick]) * 20)
            block = visualizer.next_pcm_block(buffer, 10, flowing)
            flowing = block is not None
            taken.append(block)
        self.assertEqual(taken[:2], [None, None])
        self.assertNotIn(None, taken[4:])
        self.assertLessEqual(len(buffer), 50)

    def test_nanoleaf_sends_beats_at_once_and_without_fade(self):
        visualizer = load_visualizer()
        clock = SimpleNamespace(now=0.0)
        original, visualizer.time = visualizer.time, SimpleNamespace(monotonic=lambda: clock.now)
        self.addCleanup(setattr, visualizer, "time", original)
        sent = []
        wall = object.__new__(visualizer.NanoleafRealtimeSink)
        wall.next_send_at, wall.fps, wall.ip, wall.udp_port = 0.0, 12.0, "", 0
        wall.club_color_scales, wall.panels = (1.0, 1.0, 1.0), [{"zone": "hull", "nx": 0.5}]
        wall.socket = SimpleNamespace(sendto=lambda *a: None)
        wall._build_stream_frame_colors = lambda colors, transition=None: sent.append(
            (clock.now, transition)) or b""
        for index, frame in enumerate(play(22)[16 * FPS:]):
            clock.now = index / FPS
            wall.send_room_frame(frame)
        times = [moment for moment, _ in sent]
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), 0.039)
        accents = [moment for moment, transition in sent if transition == 0]
        self.assertGreaterEqual(len(accents), 11)
        gaps = [round((b - a) * 2) / 2 for a, b in zip(accents, accents[1:])]
        self.assertGreaterEqual(gaps.count(0.5), 8)

    def test_show_clears_a_live_override_left_on_in_wled(self):
        visualizer = load_visualizer()
        strip = object.__new__(visualizer.WLEDRealtimeSink)
        strip.address = ("127.0.0.1", 4048)
        with patch.object(visualizer.urllib.request, "urlopen", side_effect=[OSError, MagicMock()]) as urlopen, \
                patch.object(visualizer.time, "sleep"):
            strip._clear_override()
        self.assertEqual(urlopen.call_count, 2)
        request = urlopen.call_args.args[0]
        self.assertEqual((request.full_url, request.data), ("http://127.0.0.1/json/state", b'{"lor":0}'))

    def test_nanoleaf_output_drops_stale_frames(self):
        started = threading.Event()
        unblock = threading.Event()
        sent = queue.Queue()

        class SlowSink:
            enabled = True
            socket = None

            def start_listening(self):
                started.set()
                unblock.wait(1)
                self.socket = True

            def send_room_frame(self, frame):
                sent.put(frame)

            def release_listening(self):
                self.socket = None

        worker = NanoleafWorker(SlowSink(), timeout=0.15)
        worker.submit("first")
        self.assertTrue(started.wait(1))
        worker.submit("obsolete")
        time.sleep(0.2)
        unblock.set()
        time.sleep(0.04)
        worker.submit("latest")
        self.assertEqual(sent.get(timeout=1), "latest")


if __name__ == "__main__":
    unittest.main()
