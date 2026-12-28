"""Render a simulated pop song for the offline room preview."""

import json
import math
import sys
import runpy
from pathlib import Path
from types import SimpleNamespace

from room_show import DEFAULT_PALETTE, RoomRenderer

FPS = 40
SONG_SECONDS = 30


def demo_features(index):
    """Intro without drums, verse, build, drop and chorus, breakdown, then silence."""
    time = index / FPS
    if time >= 30:
        return None
    intro, verse, build = time < 4, 4 <= time < 10, 10 <= time < 14
    chorus, breakdown = 14 <= time < 24, 24 <= time < 30
    drums = verse or chorus
    beat = drums and index % 20 == 0
    hat = (drums and index % 20 == 10) or (chorus and index % 10 == 5) or (build and index % 5 == 0)
    since_beat = (index % 20) / 20
    energy = (0.22 + 0.05 * math.sin(time * 2) if intro or breakdown else
              0.42 if verse else 0.30 + (time - 10) * 0.07 if build else 0.80)
    bass = (0.75 * math.exp(-since_beat * 4) if drums else 0.12) * (1.0 if chorus else 0.7)
    melody = 0.5 + 0.5 * math.sin(time * 2.8)
    bins = [0.0] * 16
    for band in range(16):
        tone = math.exp(-((band - (5 + 5 * melody)) / 2.2) ** 2) * (0.55 if not build else 0.35)
        low = bass if band < 4 else 0
        high = (0.6 if hat else 0.08) if band >= 12 else 0
        bins[band] = min(1.0, (low + tone + high) * (0.5 + energy * 0.7))
    return {
        "energy": energy + (0.1 if beat else 0), "bass": bass, "mid": 0.3 + 0.3 * melody, "high": bins[14],
        "bins": bins, "vocal_presence": 0.2 if build else 0.62, "high_hit": hat, "bass_beat": beat,
        "mid_onset": 0.12 if (intro or breakdown) and index % 30 == 0 else 0.0,
        "soft_groove_hit": (intro or breakdown) and index % 30 == 0,
        "soft_groove_pulse": 0.6 * math.exp(-(index % 30) / 12) if intro or breakdown else 0.0,
        "drop_hit": index == 14 * FPS, "drop_intensity": 0.85,
        "density_onset": 0.26 if build else 0, "beat_grid_confidence": 0.9 if drums else 0.2,
        "beat_interval": 0.5,
    }


def recorded(path):
    """Real music: frames saved on the Pi with `touch /run/shairport-visualizer/record`."""
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def audio_frames(path):
    viz = runpy.run_path(str(Path(__file__).with_name("shairport-visualizer.py")))
    args = viz["parse_args"](["--fps", str(FPS), "--club-test-audio", path,
                              "--club-hype-gain", "1.15", "--club-beat-sensitivity", "1.45",
                              "--club-groove-gain", "1.18"])
    analyzer = viz["ClubAudioAnalyzer"](args)
    for _, seconds, payload in viz["iter_audio_file_payloads"](args):
        now = 100 + seconds
        signal = viz["payload_has_audio"](payload)
        yield now, signal, analyzer.room_features(payload, args.bin_order, now) if signal else None


def main():
    controls = SimpleNamespace(listen=True, strobes=False, brightness=100, current_palette=lambda _: DEFAULT_PALETTE)
    renderer = RoomRenderer(controls)
    hull = [("hull", x / 6) for x in range(7)] + [("sail", 0.0), ("sail", 1.0)]
    pixels = [(zone, x / 9) for zone in ("middle", "top", "records") for x in range(10)] + hull
    song = [
        (index / FPS + 100, features is not None, features)
        for index, features in enumerate(map(demo_features, range(36 * FPS)))]
    if len(sys.argv) > 1:
        path = sys.argv[1]
        song = recorded(path) if path.endswith(".jsonl") else audio_frames(path)
    timeline, markers = [], []
    for index, (now, has_signal, features) in enumerate(song):
        frame = renderer.frame(now, has_signal, features)
        if renderer.last_impact == now:
            print(f"{index / FPS:.2f} s  {renderer.impact_reason}")
        if index % 2:
            continue
        markers.append(renderer.impact_reason if frame and frame.impact > 0 else "")
        colors = [frame.color(zone, x, n) for n, (zone, x) in enumerate(pixels)] if frame else [(0, 0, 0)] * len(pixels)
        timeline.append("".join(f"{round(channel * 255):02x}" for color in colors for channel in color))
    template = Path("preview.template.html").read_text().replace('max="719"', f'max="{len(timeline) - 1}"')
    if not timeline:
        raise ValueError("Keine Audiodaten")
    template = template.replace("__MARKERS__", json.dumps(markers))
    if len(sys.argv) > 1:
        template = template.replace("Testsignal", "Aufnahme")
        template = template[:template.index("<p>Intro")] + template[template.index("</main>"):]
    Path("vorschau.html").write_text(template.replace("__FRAMES__", json.dumps(timeline, separators=(",", ":"))))


if __name__ == "__main__":
    main()
