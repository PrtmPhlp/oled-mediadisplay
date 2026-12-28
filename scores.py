"""Songs whose show is written by hand. Everything else about the picture still follows the live music."""
from bisect import bisect_right
from dataclasses import dataclass

from music_profile import BURST, CHASE, MEET, SPECTRUM, norm

# How a part begins.
# Welle: the light steps back for two beats and returns as a wave. Luft: dark for a bar, then all at once. Blitz: Luft and a strobe for one beat.
SOFT, WAVE, BREATH, FLASH = "", "Welle", "Luft", "Blitz"


@dataclass(frozen=True)
class Part:
    bar: float          # counted from the first beat of the song, in fours
    name: str
    light: float        # 1 is full, 0 leaves only a glow in the middle of the rack
    pattern: int
    chorus: float = 0.  # how far the picture of the chorus opens, 0 is no chorus
    start: str = SOFT


@dataclass(frozen=True)
class Score:
    bpm: float
    first: float        # seconds until the first beat of bar 0
    parts: tuple

    @property
    def period(self):
        return 60 / self.bpm

    def time(self, part):
        return self.first + 4*self.period*part.bar

    def index(self, position):
        """The part playing at this second, -1 before the first one."""
        return bisect_right(self.parts, (position-self.first)/(4*self.period), key=lambda part: part.bar) - 1


SCORES = {
    ("Josie Edwards", "Chemical Light", 226): Score(142, .222, (
        Part(0, "Intro", .40, MEET),
        Part(4, "Strophe 1", .55, SPECTRUM),                        # 0:07 voice alone
        Part(22, "Refrain 1", .80, BURST, .45, BREATH),             # 0:37 the bass sets in after a silent bar
        Part(30, "Refrain 1", .88, BURST, .60, WAVE),               # 0:51
        Part(38, "Nachspiel", .75, CHASE),                          # 1:04
        Part(42, "Strophe 2", .60, SPECTRUM),                       # 1:11
        Part(50, "Aufbau", .75, MEET),                              # 1:25 the bass returns
        Part(54, "Refrain 2", .92, BURST, .70, BREATH),             # 1:31
        Part(62, "Refrain 2", 1., BURST, .85, WAVE),                # 1:45
        Part(70, "Bruch", .50, MEET),                               # 1:59 no bass, only the voice
        Part(78, "Zwischenspiel", 1., CHASE, 0., BREATH),           # 2:12
        Part(86, "Refrain 3", .62, SPECTRUM, .40),                  # 2:26 held back
        Part(94, "Refrain 3", 1., BURST, .95, BREATH),              # 2:39
        Part(102, "Refrain 3", 1., BURST, 1.05, WAVE),              # 2:53
        Part(109.75, "Stille", 0., MEET),                           # 3:06 everything stops
        Part(114, "Finale", 1., BURST, 1.15, FLASH),                # 3:13
        Part(122, "Finale", 1., BURST, 1.15, WAVE),                 # 3:26
        Part(130, "Ende", 0., MEET),                                # 3:40
    )),
    ("Josie Edwards", "good girls", 150): Score(99, .59, (
        Part(0, "Intro", .45, MEET),
        Part(2, "Strophe 1", .68, SPECTRUM, 0., WAVE),              # 0:05
        Part(10, "Refrain 1", .88, BURST, .50, BREATH),             # 0:25 first deep bass
        Part(14, "Strophe 2", .70, SPECTRUM),                       # 0:35 the bass is gone
        Part(18, "Strophe 2", .85, CHASE, 0., WAVE),                # 0:44 and comes back
        Part(22, "Refrain 2", .95, BURST, .75, WAVE),               # 0:54
        Part(26, "Bridge", .50, MEET),                              # 1:04 no drums
        Part(32, "Bridge", .60, MEET),                              # 1:18
        Part(36, "Refrain 3", .60, SPECTRUM, .40),                  # 1:28 only light drums
        Part(39.5, "Strophe 3", 1., CHASE, 0., BREATH),             # 1:36 the bass returns
        Part(48, "Refrain 4", 1., BURST, .95, WAVE),                # 1:57
        Part(52, "Refrain 4", 1., BURST, 1.15, WAVE),               # 2:07
        Part(56, "Ausklang", .55, MEET),                            # 2:16 no bass until the end
        Part(60, "Ende", 0., MEET),                                 # 2:26
    )),
}
BOOK = {(norm(artist), norm(title)): (seconds, score) for (artist, title, seconds), score in SCORES.items()}


def score_for(artist, title, duration):
    seconds, score = BOOK.get((norm(artist), norm(title)), (0, None))
    return score if score and abs(seconds-duration) <= 2 else None


@dataclass(frozen=True)
class Cue:
    """Where the show is in a score at one moment."""
    beat: float         # beats since the first one
    period: float
    part: Part
    ahead: tuple        # the next part that begins with a wave and the seconds until then, or None
    flash: bool         # the first beat of a part with a strobe


def cue_at(score, position):
    index = score.index(position)
    if index < 0:
        return None
    part = score.parts[index]
    ahead = next(((p, score.time(p)-position) for p in score.parts[index+1:] if p.start != SOFT), None)
    return Cue((position-score.first)/score.period, score.period, part, ahead,
               part.start == FLASH and position-score.time(part) < score.period)
