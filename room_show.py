"""AirPlay Listening Session renderer and MQTT controls."""

import colorsys
import io
import json
import math
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from functools import cached_property

from PIL import Image, ImageOps

try:
    import numpy as np
except ImportError:  # Without numpy the show still runs, it then follows the kicks only.
    np = None

# The lights start each beat this much early, which hides analysis and network latency.
BEAT_LEAD = float(os.environ.get("ROOM_BEAT_LEAD_MS", "45")) / 1000
STROBES = os.environ.get("ROOM_STROBES", "1") != "0"
STROBES_OFF = os.path.expanduser("~/.shairport-strobes-off")

DEFAULT_PALETTE = ((0.06, 0.24, 1.0), (1.0, 0.10, 0.55))
RACK_ZONES = ("middle", "top", "records")
RETIRED_ENTITIES = (
    "select/shairport_room_scene", "select/shairport_room_view",
    "switch/shairport_visualizer_club_mode", "switch/shairport_visualizer_party_override",
    "switch/shairport_visualizer_strobes",
)


# What the OLED display shows. It reads all of it below its own topic, next to its settings.
DISPLAY_STATES = ("artist", "title", "playing", "core/astm", "ssnc/prgr")
DISPLAY_EVENTS = ("play_start", "play_resume", "play_end")


def mono_cover(data):
    """The cover as 48x48 dots for the OLED display, lowest bit first. "--" stands for no cover."""
    try:
        if len(data) > 2_000_000:
            return b"--"
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 8_000_000:
                return b"--"
            return ImageOps.fit(image.convert("L"), (48, 48), Image.Resampling.LANCZOS).convert("1").tobytes("raw", "1;R")
    except Exception:
        return b"--"


def cover_palette(data):
    if not data or data == b"--" or len(data) > 2_000_000:
        return DEFAULT_PALETTE
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 8_000_000:
                return DEFAULT_PALETTE
            image = ImageOps.exif_transpose(image)
            image.thumbnail((48, 48))
            colors = image.convert("RGB").quantize(colors=10)
            palette = colors.getpalette()
            candidates = []
            for count, index in colors.getcolors():
                hue, saturation, brightness = colorsys.rgb_to_hsv(
                    *(channel / 255 for channel in palette[index * 3:index * 3 + 3])
                )
                if brightness >= 0.15 and saturation >= 0.22:
                    candidates.append((count * saturation, hue, saturation))
    except (OSError, ValueError, Image.DecompressionBombError):
        return DEFAULT_PALETTE
    if not candidates:
        return DEFAULT_PALETTE

    _, hue, saturation = max(candidates)
    accent_hue = (hue + 0.33) % 1
    for _, candidate_hue, _ in sorted(candidates, reverse=True):
        if abs((candidate_hue - hue + 0.5) % 1 - 0.5) >= 0.11:
            accent_hue = candidate_hue
            break
    return (colorsys.hsv_to_rgb(hue, max(0.55, saturation), 0.85),
            colorsys.hsv_to_rgb(accent_hue, 0.82, 1.0))


def mix(first, second, amount):
    # Runs some thousand times per second and pixel, so no loop here.
    a, b, c = first
    x, y, z = second
    return a + (x - a) * amount, b + (y - b) * amount, c + (z - c) * amount


def bounded(value):
    return min(1.0, max(0.0, value))


def approach(value, target, step, seconds):
    return value + (target - value) * (1 - math.exp(-step / seconds))


def smooth_gain(current, target, step):
    return approach(current, target, step, 0.27 if target > current else 0.45)


def shape(distance, width):
    return math.exp(-(distance / width) ** 2)


def ease(value):
    value = bounded(value)
    return value * value * (3 - 2 * value)


def shifted(color, hue_offset):
    hue, saturation, value = colorsys.rgb_to_hsv(*color)
    return colorsys.hsv_to_rgb((hue + hue_offset) % 1, max(0.78, saturation), max(0.9, value))


def show_palette(pair):
    """Two cover colors become a four-color wheel, so neighbours always differ."""
    first, second = pair
    return (first, shifted(first, 0.09), second, shifted(second, -0.09))


def rack_pixel(index, count):
    length = max(1, count // len(RACK_ZONES))
    zone = min(index // length, len(RACK_ZONES) - 1)
    start = zone * length
    end = count if zone == len(RACK_ZONES) - 1 else start + length
    return RACK_ZONES[zone], (index - start) / max(1, end - start - 1)


def twinkle(index, tick):
    value = math.sin(index * 12.9898 + tick * 78.233) * 43758.5453
    return value - math.floor(value)


class Onset:
    """Fires when a band jumps clearly above its own recent movement, at any volume."""

    def __init__(self, gap, floor):
        self.gap, self.floor = gap, floor
        self.before = self.previous = self.mean = self.spread = 0.0
        self.peak = floor * 3
        self.last = -1e9

    def update(self, now, level, step):
        # A hit can straddle two analysis windows, so compare with the lower of the last two.
        flux = max(0.0, level - min(self.previous, self.before))
        rising = level > self.previous
        self.before, self.previous = self.previous, level
        threshold = self.mean + 1.8 * self.spread + self.floor
        self.peak = max(flux, self.peak * math.exp(-step / 5), self.floor * 3)
        strength = 0.0
        if rising and flux > threshold and now - self.last >= self.gap:
            self.last = now
            strength = bounded(0.3 + 0.7 * flux / self.peak)
        self.mean = approach(self.mean, flux, step, 1.2)
        self.spread = approach(self.spread, abs(flux - self.mean), step, 1.2)
        return strength


class BeatClock:
    """Finds tempo and beat phase in the onset envelope, then counts along like a metronome."""
    RATE, SPAN = 40, 240

    def __init__(self):
        self.period, self.beat_time, self.count = 0.5, -1e9, 0
        self.guided = None      # the beat of the score played last
        self.reset()

    def reset(self):
        self.envelope = deque([0.0] * self.SPAN, maxlen=self.SPAN)
        self.lows = deque([0.0] * self.SPAN, maxlen=self.SPAN)
        self.filled = self.rival_hits = self.shift_hits = self.misses = 0
        self.slot = self.measured_at = None
        self.rival = self.shift = self.typical = 0.0
        self.locked = False

    def feed(self, now, onset, low):
        """Takes the overall onset strength (for tempo) and the low-band one (kicks, for phase)."""
        slot = round(now * self.RATE)
        gap = 1 if self.slot is None else slot - self.slot
        if gap <= 0:
            self.envelope[-1] = max(self.envelope[-1], onset)
            self.lows[-1] = max(self.lows[-1], low)
            return
        padding = [0.0] * (min(gap, self.SPAN) - 1)
        self.envelope.extend(padding + [onset])
        self.lows.extend(padding + [low])
        self.slot = slot
        self.filled = min(self.SPAN, self.filled + gap)
        if np is not None and self.filled >= 100 and slot - (self.measured_at or 0) >= 10:
            self.measured_at = slot
            self._follow(slot / self.RATE, *self._measure())

    def _measure(self):
        """Tempo by autocorrelation, phase by folding the kicks onto one beat."""
        size = self.filled
        envelope = np.fromiter(self.envelope, float, self.SPAN)[-size:]
        centred = envelope - envelope.mean()
        power = float(centred @ centred)
        if power < 1e-9:
            return 0.0, 0.0, 0.0, 0.0
        correlation = np.correlate(centred, centred, "full")[size - 1:]
        correlation /= np.arange(size, 0, -1) * (power / size)
        periods = self.RATE * 60 / np.arange(80, 160, 0.5)
        lags = np.arange(size)
        # One octave of candidates; the same pulse must also show two and four beats later.
        multiples = [m for m in (1, 2, 4) if 30 * m <= size * 0.6]
        score = sum(np.interp(periods * m, lags, correlation) for m in multiples) / len(multiples)
        # A real beat has no pulse on its thirds; this rules out dotted-note tempi.
        score -= 0.5 * sum(np.interp(periods * m, lags, correlation) for m in (1 / 3, 2 / 3))
        if self.locked:
            # Stay with the running tempo while it explains the music nearly as well.
            score += 0.05 * np.exp(-(np.log2(periods / (self.period * self.RATE)) / 0.03) ** 2)
        best = int(np.argmax(score))
        period = float(periods[best])

        ages = np.arange(size - 1, -1, -1)
        fade = np.exp(-ages / (self.RATE * 3.0))
        weights = np.fromiter(self.lows, float, self.SPAN)[-size:] * fade
        kicks = weights.sum() >= 0.25 * (envelope * fade).sum()
        if not kicks:
            weights = envelope * fade  # no bass drum to hold on to
        turns = (ages / period) % 1
        folded = np.bincount((turns * 16).astype(int) % 16, weights, 16)
        folded = folded + 0.5 * (np.roll(folded, 1) + np.roll(folded, -1))
        centre = (int(np.argmax(folded)) + 0.5) / 16
        near = (turns - centre + 0.5) % 1 - 0.5
        mask = np.abs(near) < 0.1
        evidence = float(weights[mask].sum())
        offset = (centre + float((near[mask] * weights[mask]).sum()) / max(evidence, 1e-9)) % 1
        return period / self.RATE, offset, float(score[best]), evidence if kicks else 0.0

    def _follow(self, now, period, offset, quality, evidence):
        if quality < 0.16:
            self.rival_hits = 0
            self.misses += 1
            if self.misses >= 12:
                self.locked = False
            return
        self.misses = 0
        if self.locked and abs(period / self.period - 1) > 0.04:
            # A different tempo has to persist before the clock follows it.
            self.rival_hits = self.rival_hits + 1 if abs(period / (self.rival or 1) - 1) < 0.03 else 1
            self.rival = period
            # Require longer evidence for a large jump, e.g. half-time in a break.
            required = 8 if abs(period / self.period - 1) > 0.12 else 4
            if self.rival_hits < required:
                return
            self.locked = False
        self.rival_hits = 0
        error = ((now - offset * period - self.beat_time) / period + 0.5) % 1 - 0.5
        if not self.locked:
            self.period, self.typical, self.locked = period, evidence, True
            self.beat_time += error * period
            return
        self.typical = max(evidence, self.typical * 0.99)
        # Without drums the clock coasts; it only listens while the kicks speak clearly.
        trust = bounded(evidence / (0.4 * self.typical)) if self.typical else 0.3
        self.period += 0.35 * trust * (period - self.period)
        if abs(error) > 0.2:
            # A jump by a large part of a beat needs a second of agreeing evidence.
            self.shift_hits = self.shift_hits + 1 if abs(error - self.shift) < 0.1 else 1
            self.shift = error
            if self.shift_hits < 4 or trust < 0.5:
                return
            self.beat_time += error * self.period
        else:
            self.beat_time += 0.35 * trust * error * self.period
        self.shift_hits = 0

    def tick(self, now, kick):
        """True on the frame a new beat starts."""
        if not self.locked:
            if kick and now - self.beat_time >= max(0.26, 0.6 * self.period):
                self.beat_time = now
                self.count += 1
                return True
            return False
        if kick:
            # Kicks close to the grid pull it tight between two measurements.
            error = ((now - self.beat_time) / self.period + 0.5) % 1 - 0.5
            if abs(error) < 0.15:
                self.beat_time += 0.2 * error * self.period
        beats = int((now + BEAT_LEAD - self.beat_time) / self.period)
        if beats < 1:
            return False
        self.beat_time += beats * self.period
        self.count += 1
        return True

    def follow(self, now, beat, period):
        """Counts along with a score instead of listening. True on the frame a new beat starts."""
        number = math.floor(beat + BEAT_LEAD/period)
        self.beat_time = now - (beat-number)*period
        self.period, self.locked = period, True
        fresh, self.guided = number != self.guided, number
        self.count += fresh
        return fresh

    def age(self, now):
        """Beats since the last beat; the lights run slightly ahead to hide their latency."""
        return (now + (BEAT_LEAD if self.locked else 0.0) - self.beat_time) / self.period


# The second WLED. Both speakers use the same local coordinates:
# sides run bottom to top, lids from the outside towards the gap.
SPEAKER_EDGES = (0, 15, 54, 69, 102, 118, 156, 168, 198)
SPEAKER_PIXELS = tuple(
    (part, (end-1-i if reverse else i-start)/(end-start-1), side)
    for (part, side, reverse), start, end in zip(
        (("outer", 0, False), ("lid", 0, False), ("inner", 0, True),
         ("bridge", 0, False), ("inner", 1, False), ("lid", 1, True),
         ("outer", 1, True), ("shelf", 1, False)), SPEAKER_EDGES, SPEAKER_EDGES[1:])
    for i in range(start, end)
)

# Which drum lights which part of the boxes: -1 kick, 1 snare.
BRIGHT_SIDE = {"outer": -1., "shelf": -1., "lid": 0., "inner": .5, "bridge": 0.}


WAVE_START = {"records": 0.0, "middle": 0.10, "top": 0.23, "hull": 0.48, "sail": 0.84}
WAVE_SPAN = {"records": 0.0, "middle": 0.11, "top": 0.23, "hull": 0.36, "sail": 0.12}
# How far each zone is from the middle of the rack, where the light gathers before a big entry.
GATHER = {"middle": 0.0, "top": 0.5, "records": 0.5, "hull": 0.8, "sail": 0.95}
# The way of the chorus over the boxes: out of the gap, up between them, over the lids, down the outer edges.
BLOOM = {"bridge": (0.0, 0.10), "inner": (0.10, 0.36), "lid": (0.72, 0.36), "outer": (1.0, 0.72), "shelf": (1.0, 1.0)}
SPARK = (1.0, 0.86, 0.70)


@dataclass(frozen=True)
class LightFrame:
    """One moment of the show. Every zone has its own job, all on one beat clock."""
    colors: tuple       # four-color wheel from the cover
    master: float
    presence: float     # slow loudness: verse versus chorus
    drive: float        # fast loudness
    bass: float         # sustained low end, levelled to its own recent peak
    kick: float         # flash right on a bass drum hit, as hard as the hit
    punch: float        # strength of that hit, held for its shockwave
    kick_age: float     # beats since that hit
    beat_age: float     # beats since the clock's last beat
    pulse: float        # 1 on the beat, decays until the next one
    groove: float       # how clearly the drums mark the beat: depth of the pumping
    hat: float          # hi-hat and snare transients
    hat_side: int
    treble: float
    vocal: float
    bands: tuple        # seven spectrum bands, each levelled to its own recent peak
    head: float         # chaser position in steps, moves on every beat
    beat_count: int
    bar_beat: int       # 0 on the first beat of a bar
    scroll: float       # palette rotation, steps forward on each beat
    flow: float         # free-running phase, speed follows loudness
    scene: int
    build: float
    impact: float
    travel: float
    peak: float         # afterglow of a drop
    breath: float       # melody pulse for passages without drums
    accent: bool        # a beat or kick starts in this frame: send it without delay
    tick: int
    strobe: int = 0     # 1: white flash, -1: the dark gap between two flashes
    strobe_age: int = 0  # ticks since the strobe began, counting from 1
    tone: float = 0.0   # sound of the last hit: -1 deep like a kick, 1 bright like a snare
    period: float = 0.5  # seconds per beat
    hold: float = 0.0   # holding the breath before a big entry: 1 is dark
    chorus: float = 0.0  # the picture of the chorus, from 0 to fully there
    reach: float = 1.0  # how far it opens: it grows with every return
    dim: float = 0.0    # the light steps back before a wave: 1 is dark
    front: float = -1.0  # how far that wave has brought it back, as a distance from the middle of the rack
    glow: float = 0.0   # where the music stops: the least light of whatever is not dark
    even: float = 0.0   # between two songs the middle of the rack goes and comes with the rest of it

    @property
    def pump(self):
        return max(self.groove * self.pulse, self.breath)

    def duck(self, depth):
        """Between two beats the light steps back, so every beat lands on a darker room."""
        return 1 - depth * self.groove * (1 - self.pulse)

    def gathered(self, color, distance, way=None):
        """Before a big entry the light draws together and goes out, last in the middle of the rack (distance 0).
        Before a wave it only steps back and returns from there, on the boxes along their own way."""
        if not self.hold and not self.dim:
            return color
        left = 1 - ease((self.hold - .55*(1-distance)) / .4) if self.hold else 1.
        if self.dim:
            left *= 1 - self.dim*(1 - ease((self.front - (distance if way is None else way)) / .25))
        return tuple(channel * left for channel in color)

    def wheel(self, position):
        palette = self.room_palette
        scaled = (position % 1.0) * 4
        index = int(scaled) % 4
        return mix(palette[index], palette[(index + 1) % 4], scaled - int(scaled))

    @cached_property
    def monochrome(self):
        return all(max(c)-min(c) < .025 for c in self.colors)

    @cached_property
    def room_palette(self):
        if self.monochrome:
            return self.colors
        # Use the same chroma on the strips and panels. Near greys keep their own
        # faint tone, so tiny RGB differences are not magnified.
        stops = []
        for color in self.colors:
            hue, saturation, value = colorsys.rgb_to_hsv(*color)
            vivid = colorsys.hsv_to_rgb(hue, max(.92, saturation), value)
            stops.append(mix(color, vivid, .42*ease((saturation-.04)/.12)))
        return stops

    def band(self, position):
        scaled = bounded(position) * 6
        index = min(5, int(scaled))
        return self.bands[index] + (self.bands[index + 1] - self.bands[index]) * (scaled - index)

    @cached_property
    def speaker_pair(self):
        # Sample the rack's top and middle once per frame.
        return self._pair(self.scroll)

    @cached_property
    def chorus_pair(self):
        # The wheel stands still, so every chorus of a song shows the same two colors.
        return self._pair(0.)

    @cached_property
    def _opening(self):
        """Every half bar the other color opens from the middle. For 33 distances from there:
        how much of the picture is seen, its color, and what happens to the level."""
        halves = (self.bar_beat + bounded(self.beat_age)) / 2
        front = (self.reach + .3)*ease(.1 + halves % 1)
        steps = []
        for i in range(33):
            distance = i/32
            amount = self.chorus * (1 - ease((distance - self.reach)/.2 + .5))
            inside = ease((front - distance)/.2)
            share = 1 - inside if int(halves) % 2 else inside
            # Black and white covers open in light and shade.
            shade = 1 - .5*amount*share if self.monochrome else 1.
            steps.append((amount, mix(*self.chorus_pair, share), shade*(1 - .10*amount),
                          shade*.40*amount*(1 - halves % 1)*shape(distance - front, .20)))
        return steps

    def blooming(self, color, level, distance):
        """In the verse every zone has its own job. In the chorus all of them do the same thing at once."""
        amount, bloom, keep, ring = self._opening[int(distance*32 + .5)]
        return mix(color, bloom, amount) if amount else color, level*keep + ring

    def _pair(self, turn):
        # When the hues converge, gently tint the accent by up to 27 degrees.
        base = self.wheel(turn)
        accent = self.wheel(turn + .5)
        if not self.monochrome:
            h, s, v = colorsys.rgb_to_hsv(*base)
            other = colorsys.rgb_to_hsv(*accent)[0]
            gap = abs((other-h+.5) % 1 - .5)
            tint = colorsys.hsv_to_rgb((h+.075) % 1, s, v)
            accent = mix(tint, accent, ease(gap/.10))
            # Widen nearby hues by 10%, leaving strong contrasts (120°+) alone.
            hue, sat, value = colorsys.rgb_to_hsv(*accent)
            delta = (hue-h+.5) % 1 - .5
            spread = .10*delta*ease((1/3-abs(delta))*12)
            if spread:
                accent = colorsys.hsv_to_rgb((hue+spread) % 1, sat, value)
        return base, accent

    def _lid(self, x, side):
        # A broad pool of light follows the same four phrases as the hull.
        if self.scene == 0:
            lap = self.head % 12
            focus = shape(x - (lap if lap <= 6 else 12-lap)/6, .32)
        elif self.scene == 1:
            focus = self.band(.15 + .85*x)
        elif self.scene == 2:
            focus = shape(1-x - self.beat_age*1.5, .34)
        else:
            radius = .5 + .5*math.cos((self.bar_beat+bounded(self.beat_age))*math.pi/2)
            focus = shape(x-radius, .34)
        hat = self.hat * (1 if side == self.hat_side else .25) * shape(x-.2, .34)
        # A broad colored core on each box follows the existing highlight.
        # A mirrored sway over one bar takes over as the groove settles.
        beat = (self.bar_beat + bounded(self.beat_age))*math.pi/2
        center = .5 + .16*math.sin(self.flow*1.3) + .09*self.groove*math.sin(beat)
        accent = bounded(.86*shape(x-center, .26) + .36*focus)
        white = .28*hat + .36*self.impact*shape(self.travel-.46, .16)
        return mix(*self.speaker_pair, accent), white, focus, hat, accent

    @cached_property
    def lead(self):
        # Both colors at equal strength turn the wall grey. So one of them always
        # leads on the boxes: -1 the first, 1 the second, which a bright hit calls in.
        return max(-1., min(1., 1.4*self.tone*self.groove - .4))

    def speaker_color(self, part, u, side):
        # The boxes play the drums as two voices. A deep hit glows in the leading
        # color from the shelf, the outer edges and the ends of the lids. A bright
        # hit answers in the other color from the middle of the lids.
        if self.strobe:     # the same white and black as the rack, or the boxes look dark beside it
            return tuple(channel * max(0, self.strobe) * self.master for channel in SPARK)
        impact = self.impact * shape(self.travel - .46, .16)
        white = 0.
        high = BRIGHT_SIDE[part]
        if part == "lid":
            color, white, focus, hat, accent = self._lid(u, side)
            high = 2*accent - 1     # the lids carry both colors, shared with the boat
            level = ((.12 + .16*self.drive + .16*self.band(u))*self.duck(.5)
                     + .33*self.pump + .34*focus*(.32+.68*self.groove)
                     + .25*hat + .18*self.build + .50*impact)
        elif part == "bridge":
            # Between the boxes the strip dances like the middle of the rack.
            level, color, white = self._kick_zone(u, round(32*u))
        elif part == "shelf":
            # Dim bass reflection that falls off down the cabinet.
            level = (1-.8*u)*(.09 + .24*self.bass + .14*self.breath
                               + .12*self.pump + .18*self.peak)
            accent = .35*(1-u)
        else:
            # Short kick echoes on the vertical edges. More bass outside,
            # more voice and build-up in the gap between the speakers.
            inner = part == "inner"
            body = .23*self.vocal + .18*self.build if inner else .33*self.bass
            wave = self.punch * shape(u-self.kick_age*1.7, .32)
            ring = wave*math.exp(-self.kick_age/.55)
            level = ((.10 + body*(1-.45*u) + .12*self.drive)*self.duck(.45)
                     + .23*self.pump + .31*self.kick*(1-u) + .42*ring + .44*impact)
            # Carry the color farther up each edge as the kick fades.
            trail = wave*math.exp(-self.kick_age/.85)
            accent = bounded(.42*(1-u) + .9*trail)
            white = .22*self.kick + .28*impact
        if part != "bridge":
            level *= 1 + .60*high*(self.lead if part == "lid" else self.tone*self.groove)
        if part not in ("lid", "bridge"):
            color = mix(*self.speaker_pair, ease(accent + .65*self.lead))
        start, end = BLOOM[part]
        way = start + (end-start)*(abs(2*u-1) if part == "bridge" else u)
        if self.chorus:
            color, level = self.blooming(color, level, way)
        # Give the much longer strip less weight, but let the middle keep up with the rack.
        weight = 1. if part == "bridge" else .74
        return self.gathered(self._finish(color, weight*max(level, .5*self.glow), white), .65 + .15*side, .2 + .75*way)

    def _kick_zone(self, position, index):
        """Middle of the rack and the strip between the boxes: a shockwave per bass drum hit,
        direction changes with the scene."""
        centre = abs(position - 0.5) * 2
        impact = self.impact * shape(WAVE_START["middle"] + position * WAVE_SPAN["middle"] - self.travel, 0.12)
        pump = self.pump
        even_beat = self.beat_count % 2 == 0
        distance = centre if self.scene % 2 == 0 else (position if even_beat else 1 - position)
        ring = self.punch * shape(distance - self.kick_age * 1.7, 0.22) * math.exp(-self.kick_age / 0.55)
        core = self.kick * shape(distance, 0.38)
        glitter = 0.0
        if twinkle(index, self.tick // 3) > 0.84:
            glitter = 0.75 * self.hat + 0.22 * self.treble
        voice = self.vocal * shape(position - (0.5 - 0.35 * math.sin(self.flow * 1.3)), 0.25)
        level = ((0.06 + 0.10 * self.drive + 0.22 * voice) * self.duck(0.5) + 0.90 * ring + 0.60 * core
                 + 0.28 * pump + glitter + 0.30 * impact)
        color = self.wheel(self.scroll + 0.5 + distance * 0.2)
        white = 0.70 * core + 0.30 * ring * self.peak + glitter
        return level, color, white

    def color(self, zone, position, index=0):
        centre = abs(position - 0.5) * 2
        impact = self.impact * shape(WAVE_START[zone] + position * WAVE_SPAN[zone] - self.travel,
                                     0.16 if zone in ("top", "hull") else 0.12)
        pump = self.pump
        white = 0.0

        if zone == "top":
            # Main light: the whole wall pumps on the beat, the spectrum spreads from the centre.
            hat_side = position if self.hat_side else 1 - position
            hat = self.hat * bounded(0.5 + (hat_side - 0.5) * 3)
            voice = self.vocal * shape(position - (0.5 + 0.32 * math.sin(self.flow * 1.3)), 0.30)
            shimmer = self.build * (0.5 + 0.5 * math.sin(position * 14 - self.flow * 9))
            body = 0.14 + 0.20 * self.drive + 0.28 * self.band(centre) + 0.20 * voice + 0.20 * shimmer
            bloom = 0.55 + 0.45 * shape(centre, 0.75)
            thump = self.kick * shape(centre, 0.55)
            level = (body * self.duck(0.6) + 0.50 * pump * bloom * (0.55 + 0.45 * self.drive)
                     + 0.26 * thump + 0.24 * hat + 0.60 * impact)
            color = self.wheel(position * 0.55 + self.scroll)
            white = 0.45 * hat + 0.25 * thump + 0.60 * impact + 0.22 * self.peak * pump
        elif zone == "middle":
            level, color, white = self._kick_zone(position, index)
        elif zone == "records":
            # Bass foundation: glows with the bass line, thumps with every kick.
            swell = 0.5 + 0.5 * math.sin(position * 3.1 - self.flow * 1.1)
            level = min(0.85, 0.04 + 0.46 * self.bass * (0.6 + 0.4 * swell) + 0.32 * pump
                        + 0.36 * self.kick * shape(centre, 0.8)
                        + 0.30 * swell * (0.45 + 0.55 * self.drive) * (1 - 0.6 * self.groove) + 0.15 * impact)
            color = self.wheel(self.scroll * 0.5 + 0.25 * swell)
        elif zone == "hull":
            band = self.band(position)
            if self.scene == 0:
                # Chaser: one step per beat, back and forth across the hull.
                lap = self.head % 12
                glow = shape(position - (lap if lap <= 6 else 12 - lap) / 6, 0.20)
                level = 0.08 + 0.20 * band + 0.80 * glow * (0.55 + 0.45 * pump)
            elif self.scene == 1:
                # Spectrum: bass on the left, treble on the right, all of it pumping.
                level = 0.06 + 0.86 * band ** 1.2 * self.duck(0.2) + 0.16 * pump
            elif self.scene == 2:
                # Burst: each beat opens from the middle to the ends.
                ring = shape(centre - self.beat_age * 1.4, 0.30) * math.exp(-self.beat_age / 0.7)
                level = 0.08 + 0.80 * ring * max(self.groove, 0.4) + 0.20 * band + 0.14 * pump
            else:
                # Two lights meet on beat three, then glide back to the ends.
                phase = (self.bar_beat + bounded(self.beat_age)) * math.pi / 2
                radius = 0.5 + 0.5 * math.cos(phase)
                glow = shape(centre - radius, 0.30)
                level = 0.08 + 0.15 * band + 0.78 * glow * (0.72 + 0.28 * pump)
            # Every pattern breathes with the beat, and every bass drum hit shakes the whole boat.
            level = level * self.duck(0.35) + 0.08 * self.drive + 0.30 * self.kick + 0.70 * impact
        else:
            # Sails: dance in eighth notes with the hi-hats, the first beat of a bar lights both.
            side = 0 if position < 0.5 else 1
            hit = self.hat * (1.0 if side == self.hat_side else 0.3)
            eighths = self.beat_age * 2
            dance = self.groove * self.treble * math.exp(-(eighths % 1) / 0.4)
            if int(eighths) % 2 != side:
                dance *= 0.15
            downbeat = pump if self.bar_beat == 0 else 0.0
            level = (0.05 + 0.18 * self.treble + 0.55 * dance + 0.75 * hit + 0.45 * downbeat
                     + 0.35 * self.breath + 0.20 * self.vocal + 0.85 * impact)

        if zone in ("hull", "sail"):
            # The panels are too slow to flicker: they answer a strobe with one short white flash.
            if 0 < self.strobe_age <= 6:
                return tuple(channel * self.master for channel in SPARK)
            # Keep the boat's own motion, but sample the same color and
            # warm highlights as the speaker lids at this instant.
            side = int(position >= .5)
            x = position if zone == "hull" else (.25 if not side else .75)
            color, white, *_ = self._lid(x, side)
        elif self.strobe:
            return tuple(channel * max(0, self.strobe) * self.master for channel in SPARK)
        if self.chorus:
            color, level = self.blooming(color, level, centre if zone != "sail" else .9)
        distance = GATHER[zone] + (.15*position if zone == "hull" else .4*centre if zone == "middle" else 0)
        if zone == "middle":
            distance += (GATHER["top"]-distance)*self.even
        return self.gathered(self._finish(color, max(level, .5*self.glow), white, zone in ("hull", "sail")), distance)

    def _finish(self, color, level, white, panel=False):
        a, b, c = color
        peak = max(a, b, c) or 1.0
        color = a, b, c = a + (a/peak - a)*0.7, b + (b/peak - b)*0.7, c + (c/peak - c)*0.7
        # Small transients keep their hue. Only stronger accents add warm white.
        white = 0. if self.monochrome else bounded((white - .12) / .88)
        if not self.monochrome:
            # Keep the cover hue through kicks and glints, even between opposite stops.
            low, high = min(a, b, c), max(a, b, c)
            # Limit the boost near neutral to avoid flicker at hue crossings.
            scale = min(2., .48 * high / max(high-low, 1e-6))
            if scale > 1:
                color = high - (high-a)*scale, high - (high-b)*scale, high - (high-c)*scale
            white *= .55
        if white:
            color = mix(color, SPARK, white)
        intensity = bounded(level * (0.62 + 0.38 * self.presence))
        if panel:
            # The panels look dim at low drive values, so lift their lower half.
            intensity **= 0.72
        a, b, c = color
        return a*intensity*self.master, b*intensity*self.master, c*intensity*self.master


def replace_latest(mailbox, item):
    try:
        mailbox.get_nowait()
    except queue.Empty:
        pass
    mailbox.put_nowait(item)


class RoomControls:
    def __init__(self):
        self.base = ""
        self.display = ""
        self.client = None
        self.listen = True
        self.brightness = 55
        # Kept in a file, so that strobes switched off stay off across restarts.
        self.strobes = not os.path.exists(STROBES_OFF)
        self.director = None
        self.cover = None
        self.track = b""
        self.track_at = 0.0
        self.cover_at = 0.0
        self.palette = DEFAULT_PALETTE
        self.cover_queue = queue.Queue(maxsize=1)
        self.lock = threading.Lock()
        threading.Thread(target=self._decode_covers, daemon=True).start()

    def configure(self, base, display=None):
        self.base = f"{base}/room"
        self.raw_cover = f"{base}/cover"
        self.track_id = f"{base}/track_id"
        self.display = display or f"{base}-extension"
        self.for_display = {f"{base}/{field}": f"{self.display}/{field}" for field in DISPLAY_STATES + DISPLAY_EVENTS}

    def _decode_covers(self):
        while True:
            stamp, data = self.cover_queue.get()
            if self.client:
                self.client.publish(f"{self.display}/cover_mono", mono_cover(data), retain=True)
            palette = cover_palette(data)
            if self.director:
                from music_director import album_colors
                self.director.style = album_colors(data)
                self.cover = data
            with self.lock:
                if stamp >= self.cover_at:
                    self.cover_at = stamp
                    self.palette = palette

    def current_palette(self, now):
        with self.lock:
            if self.cover_at + 1.0 < self.track_at and now - self.track_at > 1.5:
                return DEFAULT_PALETTE
            return self.palette

    def on_connect(self, client):
        self.client = client
        if self.director:
            self.director.connect(client)
        for topic in (f"{self.base}/listen/set", f"{self.base}/brightness/set", f"{self.base}/strobes/set",
                      self.raw_cover, self.track_id, *self.for_display):
            client.subscribe(topic, qos=1)
        client.publish(f"{self.base}/availability", "online", qos=1, retain=True)
        for entity in RETIRED_ENTITIES:
            client.publish(f"homeassistant/{entity}/config", b"", retain=True)
        for kind, field, name, extra in (
            ("switch", "listen", "Listening Session", {"icon": "mdi:headphones"}),
            ("switch", "strobes", "Strobes", {"icon": "mdi:flash"}),

            ("number", "brightness", "Raumhelligkeit",
             {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"}),
        ):
            identifier = f"shairport_room_{field}"
            config = {
                "name": name, "unique_id": identifier, "default_entity_id": f"{kind}.{identifier}",
                "command_topic": f"{self.base}/{field}/set",
                "state_topic": f"{self.base}/{field}/state",
                "availability_topic": f"{self.base}/availability",
                "device": {"identifiers": ["shairport_visualizer"], "name": "Shairport Visualizer"},
                **extra,
            }
            client.publish(f"homeassistant/{kind}/{identifier}/config", json.dumps(config), retain=True)
            self.publish(client, field)

    def publish(self, client, field):
        value = str(self.brightness) if field == "brightness" else "ON" if getattr(self, field) else "OFF"
        client.publish(f"{self.base}/{field}/state", value, retain=True)

    def on_message(self, client, message):
        if self.director:
            self.director.message(message)
        target = self.for_display.get(message.topic)
        if target:
            # After a restart the broker repeats the last event, which is long over.
            if not (message.retain and target.endswith(DISPLAY_EVENTS)):
                client.publish(target, message.payload, retain=True)
            return True
        if message.topic == self.raw_cover:
            replace_latest(self.cover_queue, (time.monotonic(), message.payload))
            return True
        if message.topic == self.track_id:
            with self.lock:
                if message.payload != self.track:
                    self.track = message.payload
                    self.track_at = time.monotonic()
            return True
        if not message.topic.startswith(self.base + "/") or message.retain:
            return False

        field = message.topic.split("/")[-2]
        value = message.payload.decode("utf-8", "replace")
        if field == "listen" and value in ("ON", "OFF"):
            self.listen = value == "ON"
        elif field == "strobes" and value in ("ON", "OFF"):
            self.strobes = value == "ON"
            try:
                os.remove(STROBES_OFF) if self.strobes else open(STROBES_OFF, "w").close()
            except OSError:
                pass
        elif field == "brightness" and len(value) <= 8:
            try:
                brightness = float(value)
            except ValueError:
                return False
            if not math.isfinite(brightness) or not 0 <= brightness <= 100:
                return False
            self.brightness = round(brightness)
        else:
            return False
        self.publish(client, field)
        return True


class Recorder:
    """`touch /run/shairport-visualizer/record` saves two minutes of analysis for offline tuning."""
    TRIGGER = os.environ.get("ROOM_RECORD_TRIGGER", "/run/shairport-visualizer/record")
    FRAMES = 4800

    def __init__(self):
        self.file = None
        self.left = 0

    def note(self, tick, now, has_signal, features):
        if self.file is None:
            if tick % 40 or not os.path.exists(self.TRIGGER):
                return
            try:
                os.remove(self.TRIGGER)
                self.file = open(time.strftime("/tmp/room-trace-%Y%m%d-%H%M%S.jsonl"), "w", buffering=1)
            except OSError:
                return
            self.left = self.FRAMES
        try:
            self.file.write(json.dumps([round(now, 4), has_signal, features], separators=(",", ":")) + "\n")
            self.left -= 1
            if self.left <= 0:
                self.file.close()
                self.file = None
        except (OSError, TypeError, ValueError):
            self.file = None


class Delay:
    """Holds each value back for a while: the analysis may hear the music early, the room must not see it early."""

    def __init__(self, seconds, rate):
        self.line = deque(maxlen=round(max(0.0, seconds) * rate) + 1)

    def __call__(self, value):
        self.line.append(value)
        return self.line[0]


class RoomRenderer:
    def __init__(self, controls):
        self.controls = controls
        self.palette = DEFAULT_PALETTE
        self.clock = BeatClock()
        self.kicks, self.snaps, self.hats = Onset(0.14, 0.03), Onset(0.12, 0.02), Onset(0.08, 0.008)
        self.recorder = Recorder()
        self.last_frame = 0.0
        self.last_signal = -1e9
        self.session_start = -1e9
        self.last_impact = self.strobe_end = self.last_hard = -1e9
        self.strobe_start = 0
        self.club = self.floor = 0.0
        self.beat_kick = False
        self.last_kick = self.last_step = self.last_bass = -1e9
        self.impact = 0.0
        self.travel_duration = 0.95
        self.loudest = 0.18
        self.energy = self.body = self.drive = self.presence = self.bass = 0.0
        self.kick = self.punch = self.hat = self.treble = self.vocal = self.build = self.peak = 0.0
        self.groove = self.sway = self.hit = self.note = self.previous_low = 0.0
        self.previous_bins = None
        self.tone = 0.0
        self.hits, self.hit_peaks = [0.0, 0.0], [0.03, 0.03]
        self.judged = True
        self.accents = [0.0] * 4
        self.band_peaks = [0.08] * 7
        self.bands = [0.0] * 7
        self.master = self.flow = self.drift = 0.0
        self.impact_reason = ""
        self.last_scene_change = -1e9
        self.plan = None        # the pattern the outline of the song asks for
        self.origin = self.step_count = self.hat_side = self.scene_offset = self.tick = 0
        self.sent_kick = self.sent_impact = -1e9
        self.kick_count = self.impact_count = 0
        self.kick_strength = 0.0

    def oled_fields(self, now):
        """Beat, kicks and energy for the OLED particle view. Reads the show's state, never changes it.

        Kicks and impacts are sent as counters, so the display notices one even when a frame is lost.
        """
        if not self.controls.listen or now - self.last_signal >= 5:
            return {}
        if self.last_kick != self.sent_kick:
            self.sent_kick = self.last_kick
            if self.last_kick > 0:
                self.kick_count = (self.kick_count + 1) % 256
                self.kick_strength = self.punch
        if self.last_impact != self.sent_impact:
            self.sent_impact = self.last_impact
            if self.last_impact > 0:
                self.impact_count = (self.impact_count + 1) % 256
        clock = self.clock

        def level(value):
            return round(bounded(value) * 63)

        return {
            "bc": clock.count % 256, "bp": int(min(1.99, max(0.0, (now - clock.beat_time) / clock.period)) * 100),
            "bt": round(clock.period * 1000), "bl": int(clock.locked),
            "kc": self.kick_count, "ks": level(self.kick_strength), "ic": self.impact_count,
            "ht": level(self.hat), "en": level(self.energy), "dv": level(self.drive),
            "nt": level(self.note), "vo": level(self.vocal), "bu": level(self.build),
            "bs": level(self.bass), "tr": level(self.treble),
        }

    def _bands(self, features, step):
        bins = features.get("bins")
        if bins:
            count = len(bins)
            raw = []
            for index in range(7):
                low = index * count // 7
                high = max(low + 1, (index + 1) * count // 7)
                raw.append(sum(bins[low:high]) / (high - low))
        else:
            bass, mid = features.get("bass", 0), features.get("mid", 0)
            high = features.get("high", 0)
            raw = [bass, bass, (bass + mid) / 2, mid, mid, (mid + high) / 2, high]
        for index, value in enumerate(raw):
            # Each band is measured against its own recent maximum, so quiet songs still fill the range.
            self.band_peaks[index] = max(value, self.band_peaks[index] * math.exp(-step / 8), 0.08)
            target = bounded(value / self.band_peaks[index]) ** 1.4
            self.bands[index] = approach(self.bands[index], target, step,
                                         0.035 if target > self.bands[index] else 0.20)

    def _onsets(self, now, features, step):
        """Bass drum, snare and hi-hat hits, each judged against its own band's recent movement."""
        bins = features.get("bins")
        if not bins:
            kick = 1.0 if features.get("bass_beat") else 0.0
            self.clock.feed(now, kick, kick)
            return kick, 0.0, 1.0 if features.get("high_hit") else 0.0
        count = len(bins)
        low = sum(bins[:max(1, count * 3 // 16)]) / max(1, count * 3 // 16)
        mid = sum(bins[count * 5 // 16:count * 11 // 16]) / max(1, count * 11 // 16 - count * 5 // 16)
        high = sum(bins[-max(1, count * 5 // 16):]) / max(1, count * 5 // 16)
        previous = self.previous_bins or bins
        rise = sum(max(0.0, new - old) for new, old in zip(bins, previous)) / count
        thud = max(0.0, low - self.previous_low) if self.previous_bins else 0.0
        self._listen_to_hit(bins, previous, step)
        self.previous_bins, self.previous_low = bins, low
        self.clock.feed(now, 1.5 * thud + 2 * rise, thud)
        return (self.kicks.update(now, low, step), self.snaps.update(now, mid, step),
                self.hats.update(now, high, step))

    def _listen_to_hit(self, bins, previous, step):
        """Was the drum just heard deep or bright? Each half is judged against its own recent peak."""
        count = len(bins)
        heard = []
        for index, (low, high) in enumerate(((0, max(1, count*3 // 16)), (count // 2, count))):
            rise = sum(max(0.0, bins[i] - previous[i]) for i in range(low, high)) / (high - low)
            # A hit can straddle two analysis windows, so hold it briefly.
            self.hits[index] = max(rise, self.hits[index] * math.exp(-step / 0.03))
            self.hit_peaks[index] = max(rise, self.hit_peaks[index] * math.exp(-step / 6), 0.03)
            heard.append(self.hits[index] / self.hit_peaks[index])
        deep, bright = heard
        if max(heard) < 0.6:
            self.tone *= math.exp(-step / 0.45)
        else:
            # Fast enough for the beat, but two hits in a row must not flicker.
            target = min(1.0, max(-1.0, 1.5 * (bright - deep)))
            self.tone = approach(self.tone, target, step, 0.02)

    def frame(self, now, has_signal, features):
        step = min(0.1, max(0, now - self.last_frame))
        self.last_frame = now
        if has_signal:
            if now - self.last_signal > 1.2:
                # After a pause comes a new song: find its beat from scratch.
                self.clock = BeatClock()
                self.origin = self.scene_offset = 0
                self.accents = [0.0] * 4
                self.club = self.floor = self.groove = self.sway = self.hit = 0.0
                self.beat_kick = False
                self.last_hard = self.last_impact = self.last_scene_change = -1e9
                self.last_bass = self.session_start = now
                self.body = self.build = self.peak = self.tone = 0.0
                self.hits, self.hit_peaks = [0.0, 0.0], [0.03, 0.03]
                self.previous_bins = None
            self.last_signal = now
        silence = now - self.last_signal
        self.recorder.note(self.tick, now, has_signal, features)
        if not self.controls.listen or silence >= 5:
            self.master = 0
            self.tick += 1
            return None

        features = features or {}
        self.tick += 1
        energy = bounded(features.get("energy", 0))
        self.loudest = max(energy, self.loudest * math.exp(-step / 6), 0.18)
        drive = bounded(energy / self.loudest) ** 1.3
        self.drive = approach(self.drive, drive, step, 0.08 if drive > self.drive else 0.40)
        self.presence = approach(self.presence, drive, step, 1.2)
        self._bands(features, step)

        clock = self.clock
        kick, snap, hat = self._onsets(now, features, step)
        # A score written by hand knows the beat, the bar and the big moments better than the ear.
        director = getattr(self.controls, "director", None)
        cue = director.cue(now) if director else None
        beat = clock.follow(now, cue.beat, cue.period) if cue else clock.tick(now, kick > 0)
        interval = features.get("beat_interval") or 0
        if not clock.locked and 0.26 <= interval <= 1.05:
            clock.period = interval
        beat_age = clock.age(now)
        on_grid = beat_age < 0.25 or beat_age > 0.85
        if beat:
            self.step_count += 1
            self.last_step = now
            self.drift = 0.0
            self.judged = False
            # Club music puts a bass drum on nearly every beat; a ballad on one beat in four.
            self.floor += 0.12 * ((1.0 if self.beat_kick and clock.locked else 0.0) - self.floor)
            self.beat_kick = False
            self.accents = [accent * 0.9 for accent in self.accents]
            if (clock.count - self.origin) % 16 == 0:
                self.last_scene_change = now
                # Bars start on the beat that carries the most bass drum hits.
                strongest = max(range(4), key=self.accents.__getitem__)
                if self.accents[strongest] > 1.3 * self.accents[0] + 0.2:
                    self.origin -= 4 - strongest
            if cue:
                self.origin = clock.count - clock.guided
        elif (not clock.locked and features.get("soft_groove_hit")
              and now - self.last_step > 0.6 * clock.period):
            # Without a kick, the chaser follows accents in voice and melody.
            self.step_count += 1
            self.last_step = now
        step_age = (now - self.last_step) / clock.period
        if step_age > 1.3:
            # No rhythmic cue: keep gliding, the speed follows the loudness.
            self.drift += step * (0.5 + 1.6 * self.drive) * (1 if has_signal else 0.3)

        if kick:
            self.beat_kick = True
            self.kick = self.punch = kick
            self.last_kick = now
        else:
            self.kick *= math.exp(-step / 0.11)
        if clock.locked:
            # The pumping is as deep as the drums on the last beats were clear.
            if on_grid:
                self.hit = max(self.hit, kick, 0.7 * snap)
                self.groove = max(self.groove, 0.85 * kick)
                if kick:
                    late = 1 if beat_age > 0.85 else 0
                    self.accents[(clock.count + late - self.origin) % 4] += kick
            elif not self.judged and beat_age >= 0.3:
                self.groove += 0.5 * (self.hit - self.groove)
                self.hit = 0.0
                self.judged = True
        elif beat:
            self.groove = max(0.6 * self.groove, kick)
        elif beat_age > 2:
            self.groove *= math.exp(-step / 0.6)
        # A found tempo keeps swaying gently through passages without drums.
        self.sway = approach(self.sway, 0.3 if clock.locked else 0.0, step, 0.8)
        pulse = math.exp(-beat_age / 0.38) if 0 <= beat_age < 4 else 0.0
        # Passages without drums breathe with the melody instead: every new note or syllable lifts the room.
        self.note = max(self.note * math.exp(-step / 0.30), snap, 0.6 * hat)
        breath = max(0.55 * bounded(features.get("soft_groove_pulse", 0)), 0.75 * self.note) * (1 - self.groove)
        if beat_age <= 1.5 and not clock.locked:
            breath = 0.0

        if hat or features.get("high_hit"):
            self.hat = max(self.hat, hat, 0.6)
            self.hat_side ^= 1
        else:
            self.hat = max(self.hat * math.exp(-step / 0.20), 0.8 * snap)
        self.treble = approach(self.treble, max(self.bands[5], self.bands[6]), step, 0.10)
        bass = max(self.bands[0], self.bands[1])
        self.bass = approach(self.bass, bass, step, 0.04 if bass > self.bass else 0.22)
        vocal = bounded(0.64 * features.get("vocal_presence", 0) + 0.36 * features.get("mid", 0))
        self.vocal = approach(self.vocal, vocal, step, 0.25)

        rise = energy - self.body
        self.body = approach(self.body, energy, step, 2.5)
        self.energy = approach(self.energy, energy, step, 0.22 if energy > self.energy else 0.75)
        build_target = bounded(rise * 2.8 + features.get("density_onset", 0) * 0.48)
        self.build = approach(self.build, build_target, step, 0.43 if build_target > self.build else 1.1)

        drop = features.get("drop_hit", False) and features.get("drop_intensity", 0) >= 0.30
        # A transient alone also describes an ordinary snare or a vocal consonant.
        full = features.get("density", 0) >= 0.33
        arrival = kick and energy >= 0.55 and rise >= 0.18 and self.build >= 0.20
        # The bass coming back after a break is the moment everybody waits for.
        bass_back = kick >= 0.5 and now - self.last_bass >= 1.6
        if kick or self.bass > 0.3:
            self.last_bass = now
        # Once a song has shown that beat, it stays club music through its breaks and build-ups.
        self.club = max(self.floor, self.club * math.exp(-step / 20))
        club = self.club >= 0.6
        # A regular low pulse alone can also be a plucked guitar.
        dance_hit = club and features.get("high", 0) >= 0.08
        reason = ""
        if bass_back and energy >= 0.40 and rise > 0:
            reason = "Bassrückkehr"
        elif arrival and (dance_hit or full):
            reason = "Energieanstieg"
        elif drop and rise >= 0.20 and (dance_hit or (full and energy >= 0.60)):
            reason = "Drop"
        scene = ((clock.count - self.origin) // 16 + self.scene_offset) % 4
        # A known song changes the pattern with its parts, on the beat nearest to them.
        plan = director.pattern(now + 0.3 * clock.period) if director and not cue else None
        if plan is None:
            self.plan = None
        elif beat or not clock.locked:
            self.plan = plan
        if cue:
            reason, scene = "", cue.part.pattern
        started = False
        if (has_signal and now - self.session_start >= 1.4 and now - self.last_impact >= (4 if dance_hit else 14)
                and reason):
            # A drop sends a wave through the room, starts a new bar and switches the pattern.
            self.last_impact = now
            self.impact_reason = reason
            self.impact = self.peak = 1.0
            self.origin = clock.count
            # A regular change on this beat already introduced the new pattern.
            if self.plan is None and now - self.last_scene_change >= clock.period:
                scene = (scene + 1) % 4
                self.last_scene_change = now
            self.scene_offset = scene
            self.accents = [0.0] * 4
            self.travel_duration = min(1.35, max(0.78, clock.period * 2.15))
            started = True
        if self.plan is not None:
            # Should the position get lost, the regular changes go on from here.
            scene = self.plan
            self.scene_offset = scene - (clock.count - self.origin) // 16
        # A real drop: the bass drum comes back after the bass or the drums were gone for a while.
        back = kick >= 0.5 and (bass_back or now - self.last_hard >= max(1.6, 4 * clock.period))
        if kick >= 0.5:
            self.last_hard = now
        drums_back = cue.flash if cue else back and club and now - self.session_start >= 1.4
        if (STROBES and self.controls.strobes and has_signal and drums_back
                and now - self.strobe_end >= 4):
            # It flickers for a whole beat.
            self.strobe_start = self.tick
            self.strobe_end = now + min(0.6, clock.period)
            started = True
        strobe = 0
        if now < self.strobe_end:
            strobe = 1 if (self.tick - self.strobe_start) // 2 % 2 == 0 else -1  # 10 flashes a second
        self.peak *= math.exp(-step / 5)
        travel = (now - self.last_impact) / self.travel_duration
        impact = self.impact * bounded((1.35 - travel) / 0.24) if travel < 1.35 else 0.0

        self.flow += step * (0.5 + 1.8 * self.drive + 0.8 * self.build)
        head = self.step_count + ease(step_age / 0.7) - 1 + self.drift
        scroll = (clock.count + ease(beat_age / 0.6)) * 0.125 + self.drift * 0.06

        fade = bounded((4.8 - silence) / 2.5)
        # A lower setting caps the next frame, including flashes. Fade up smoothly.
        limit = self.controls.brightness / 100
        self.master = min(limit, smooth_gain(self.master, limit * fade, step))
        target = self.controls.current_palette(now)
        self.palette = tuple(mix(current, color, 1 - math.exp(-step / 0.95))
                             for current, color in zip(self.palette, target))
        return LightFrame(
            colors=show_palette(self.palette), master=self.master,
            presence=self.presence, drive=self.drive,
            bass=self.bass, kick=self.kick, punch=self.punch, kick_age=(now - self.last_kick) / clock.period,
            beat_age=beat_age, pulse=pulse, groove=max(self.groove, self.sway), hat=self.hat, hat_side=self.hat_side,
            treble=self.treble, vocal=self.vocal, bands=tuple(self.bands), head=head,
            beat_count=clock.count, bar_beat=(clock.count - self.origin) % 4, scroll=scroll, flow=self.flow,
            scene=scene, build=self.build, impact=impact, travel=travel, peak=self.peak, breath=breath,
            accent=bool(beat or kick >= 0.5 or started or strobe), tick=self.tick, strobe=strobe,
            strobe_age=self.tick - self.strobe_start + 1 if strobe else 0, tone=self.tone, period=clock.period)


class NanoleafWorker:
    def __init__(self, sink, timeout=1.5, trouble=lambda name, error: None):
        self.sink = sink
        self.trouble = trouble
        self.timeout = timeout
        self.pending = queue.Queue(maxsize=1)
        if sink.enabled:
            threading.Thread(target=self._run, daemon=True, name="nanoleaf-output").start()

    def submit(self, frame):
        if self.sink.enabled:
            replace_latest(self.pending, (time.monotonic(), frame))

    def _run(self):
        retry_at = verify_at = 0.0
        manually_released = False
        while True:
            try:
                issued, frame = self.pending.get(timeout=self.timeout)
            except queue.Empty:
                issued, frame = time.monotonic(), None
            now = time.monotonic()
            if now - issued >= self.timeout or now < retry_at:
                continue
            try:
                if frame is None:
                    self.sink.release_listening()
                    manually_released = False
                    continue
                if manually_released:
                    continue
                if self.sink.socket is None:
                    self.sink.start_listening()
                    verify_at = time.monotonic() + 10
                    # A frame can grow stale while negotiating the stream.
                    continue
                if now >= verify_at:
                    verify_at = now + 10
                    if not self.sink.keep_listening():
                        self.sink.release_listening()
                        manually_released = True
                    continue
                self.sink.send_room_frame(frame)
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                self.sink._close_stream(None)
                self.trouble("Nanoleaf", error)
                retry_at = time.monotonic() + 5.0
