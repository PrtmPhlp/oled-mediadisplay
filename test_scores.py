"""The handwritten scores and how the show follows them."""
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

import music_director as md
import music_profile as mp
import room_show as rs
from scores import SCORES, SOFT, WAVE, cue_at, score_for


class Scores(unittest.TestCase):
    def test_scores_fit_their_songs(self):
        for (artist, title, seconds), score in SCORES.items():
            bars = [part.bar for part in score.parts]
            self.assertEqual(bars, sorted(set(bars)))
            self.assertLess(score.time(score.parts[-1]), seconds)
            for part in score.parts:
                self.assertTrue(0 <= part.light <= 1 and part.pattern in range(4))
            # The light needs time to recover between two big moments.
            big = [score.time(p) for p in score.parts if p.start != SOFT]
            self.assertTrue(all(b-a > 7 for a, b in zip(big, big[1:])))
            self.assertIs(score_for(artist.upper(), title.upper(), seconds+.4), score)
            self.assertIsNone(score_for(artist, title+" (acoustic)", seconds))
            self.assertIsNone(score_for(artist, title, seconds+20))

    def test_cue_knows_the_part_and_the_next_big_moment(self):
        score = SCORES["Josie Edwards", "Chemical Light", 226]
        self.assertIsNone(cue_at(score, .1))
        cue = cue_at(score, 158.)
        self.assertEqual((cue.part.name, cue.part.light, cue.ahead[0].light), ("Refrain 3", .62, 1.))
        self.assertAlmostEqual(cue.ahead[1], 1.1, delta=.05)
        self.assertTrue(cue_at(score, 193.).flash)
        self.assertFalse(cue_at(score, 194.).flash)

    def test_show_counts_along_with_the_score(self):
        score = SCORES["Josie Edwards", "good girls", 150]
        controls = SimpleNamespace(listen=True, strobes=True, brightness=100, current_palette=lambda _: rs.DEFAULT_PALETTE,
                                   director=SimpleNamespace(cue=lambda now: cue_at(score, now-100)))
        renderer = rs.RoomRenderer(controls)
        for tick in range(1200):
            now = 101+tick/40
            # Drums in another tempo must not lead the show astray.
            frame = renderer.frame(now, True, {"energy": .5, "bins": [.8*(tick % 17 == 0)]*16})
            beats = (now+rs.BEAT_LEAD-100-score.first)/score.period
            self.assertAlmostEqual(frame.beat_age, beats % 1, places=6)
            self.assertEqual(frame.bar_beat, math.floor(beats) % 4)
            self.assertFalse(frame.strobe or frame.impact)

    def test_every_wave_opens_however_unevenly_the_frames_arrive(self):
        for (_, _, seconds), score in SCORES.items():
            controls = SimpleNamespace(track_at=0, cover_at=0, brightness=100)
            with tempfile.TemporaryDirectory() as folder, patch.object(md, "ROOT", Path(folder)), \
                    patch.object(md.threading.Thread, "start"):
                director = md.Director(controls)
            director.mode = "Automatisch"
            director.journal = Mock()
            renderer = rs.RoomRenderer(SimpleNamespace(listen=True, strobes=False, brightness=100, director=director,
                                                       current_palette=lambda _: rs.DEFAULT_PALETTE))
            random, now, dark, dimmed, running = np.random.default_rng(1), 101., [], [], []
            while now < 100+seconds:
                # The position itself wavers, too.
                director.place = (0, now+15, 100+random.uniform(-.02, .02), score)
                features = {"energy": .5, "bins": [.4]*16}
                frame = director.apply(now, renderer.frame(now, True, features), features)
                if frame.hold > .9:
                    dark.append(now-100)
                if frame.dim > .6:
                    far, near = frame.gathered((1., 1., 1.), .9)[0], frame.gathered((1., 1., 1.), 0)[0]
                    (dimmed if near < .5 else running if far < .5 else []).append(now-100)
                now += random.choice([.025, .025, .05, .12])
            opened = [c.args for c in director.journal.event.call_args_list if c.args[0] == "Einsatz"]
            parts = [p for p in score.parts[1:] if p.start != SOFT]
            self.assertEqual(len(opened), len(parts))
            for part in parts:
                time = score.time(part)
                before, after = (lambda ts: any(time-.6 < t < time for t in ts)), (lambda ts: any(time+.1 < t < time+1 for t in ts))
                # A wave only dims and then runs outwards, a big entry goes dark and opens at once.
                self.assertEqual((before(dark), before(dimmed), after(running)),
                                 (part.start != WAVE, part.start == WAVE, part.start == WAVE), part)
                self.assertFalse(after(dark) or after(dimmed), part)

    def test_position_is_finer_than_the_profile(self):
        random = np.random.default_rng(4)
        bins = np.repeat(random.random((900, 16)), 3, axis=0).astype("f")
        profile = mp.compact(bins)
        for last in (1200, 1201, 1202, 1203):
            history = bins[last-322:last+1]
            hit = (last+1)//4-1
            self.assertAlmostEqual(mp.finer(profile, history, hit), last/40, delta=.013)


if __name__ == "__main__":
    unittest.main()
