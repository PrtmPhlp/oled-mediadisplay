import io
import unittest
from types import SimpleNamespace
import numpy as np
from PIL import Image

from music_director import Director, Entry, Handover, album_colors
from music_profile import BURST, MEET, TONES, candidate, choruses, climax, compact, direction, entries, locate, match, nearby, outline
import room_show
from room_show import LightFrame


class DirectorTests(unittest.TestCase):
    def test_selects_same_artist_and_duration(self):
        rows = [dict(title="Song (Official Video)", channel="Singer", id="a"*11, duration=238),
                dict(title="Song", channel="Singer - Topic", id="b"*11, duration=230),
                dict(title="Song Live", channel="Singer", id="c"*11, duration=230)]
        self.assertEqual(candidate(rows, "Singer", "Song", 230), "b"*11)
        self.assertEqual(candidate(rows, "Singer", "Song", 238), "a"*11)
        self.assertIsNone(candidate(rows, "Other", "Song", 230))
        self.assertIsNone(candidate(rows, "Singer", "Song", 199))

    def test_rehab_alternate_channel_only_when_version_and_duration_match(self):
        def choose(rows, seconds=294.719):
            return candidate(rows, "Rihanna", "Rehab", seconds)
        video = dict(title="Rihanna - Rehab (Official Music Video)", channel="Rihanna", duration=279, id="a"*11)
        audio = dict(title="Rihanna - Rehab", channel="Song FM", duration=295, id="b"*11)
        self.assertEqual(choose([video, audio]), audio["id"])
        self.assertIsNone(choose([audio], 0))
        self.assertIsNone(choose([audio], 297))
        for suffix in (" cover", " live", " instrumental", " slowed", " remix"):
            self.assertIsNone(choose([dict(audio, title=audio["title"] + suffix)]))
        official = dict(audio, title="Rehab", channel="Rihanna - Topic", id="c"*11)
        self.assertEqual(choose([audio, official]), official["id"])

    def test_position_and_ambiguity(self):
        data = np.random.default_rng(42).random((4000,16))
        profile = compact(data)
        sample = compact(data[400:720])
        self.assertEqual(match(profile, sample), 179)
        self.assertIsNone(match(np.vstack([profile, profile]), sample))
        repeated = np.vstack([profile, profile])
        self.assertEqual(match(repeated, sample, expected=1179), 1179)
        self.assertIsNone(match(profile, np.zeros_like(sample), expected=179))
        self.assertIsNone(match(profile, np.zeros_like(sample)))

    def test_position_independent_of_window_alignment(self):
        data = np.random.default_rng(42).random((4000, 16))
        profile = compact(data)
        for offset in range(4):
            window = data[400+offset:722+offset]
            self.assertIn(locate(profile, window), (179, 180))
        self.assertIsNone(locate(profile, np.zeros((322, 16))))
        self.assertIsNone(locate(np.vstack([profile, profile]), data[400:722]))
        self.assertIsNone(locate(profile, data[:300]))

    def test_silence_and_climax(self):
        profile = np.zeros((300,4))
        profile[150:,3] = 1
        arc = direction(profile)
        self.assertGreater(arc[200], arc[40])
        self.assertLessEqual(max(arc), 1)
        self.assertLess(arc[136], arc[40])

    def test_original_passes_frame_unchanged(self):
        import queue
        obj = object.__new__(Director)
        obj.generation, obj.frames, obj.mode = 1, queue.Queue(1), "Original"
        frame = SimpleNamespace(master=.01)
        self.assertIs(obj.apply(100,frame,{}), frame)
        self.assertIsNone(obj.apply(101,None,{}))

    def test_gray_cover_preserves_color(self):
        data = io.BytesIO()
        Image.new("RGB",(48,48),"gray").save(data,"PNG")
        for color in album_colors(data.getvalue()):
            self.assertAlmostEqual(max(color), min(color))
        self.assertIsNone(album_colors(b"broken"))

    def test_color_patch_outweighs_white_background_but_not_tiny_logo(self):
        for width, colored in ((1, False), (3, True)):
            img = Image.new("RGB", (48,48), "white")
            img.paste((175,55,80), (0,0,width,48))
            data = io.BytesIO()
            img.save(data, "PNG")
            for color in album_colors(data.getvalue()):
                self.assertEqual(max(color)-min(color) > .1, colored)

    def test_small_accent_colors_a_grey_cover_but_a_logo_does_not(self):
        noise = np.random.default_rng(1).normal(0, 18, (600,600))
        grey = np.clip(np.linspace(10,245,600)[:,None]+noise, 0, 255).astype(np.uint8)
        for side, colored in ((0, False), (70, False), (115, True)):    # 0, 1.4 and 3.7 percent
            for quality in (50, 90):
                img = Image.fromarray(np.repeat(grey[...,None], 3, 2))
                img.paste((150,240,20), (450,250,450+side,250+side))
                data = io.BytesIO()
                img.save(data, "JPEG", quality=quality)
                for red, green, blue in album_colors(data.getvalue()):
                    if colored:
                        self.assertEqual(green, 1)
                        self.assertLess(blue, .75)
                        self.assertLess(blue, red-.1)
                    else:
                        self.assertLess(max(red,green,blue)-min(red,green,blue), .025)

    def test_strong_logo_does_not_replace_the_muted_cover_color(self):
        img = Image.new("RGB", (48,48), "gray")
        img.paste((70,110,75), (0,0,34,5))      # 7.4 percent muted green
        img.paste((220,20,30), (38,42,48,48))   # 2.6 percent red
        data = io.BytesIO()
        img.save(data, "PNG")
        red, green, blue = album_colors(data.getvalue())[0]
        self.assertGreater(green, max(red, blue)+.2)

    def test_stray_pixels_do_not_become_the_second_color_of_an_accent(self):
        img = Image.new("RGB", (48,48), "gray")
        img.paste((110,220,30), (0,0,12,6))
        img.paste((220,20,30), (30,30,32,31))
        data = io.BytesIO()
        img.save(data, "PNG")
        for red, green, blue in album_colors(data.getvalue()):
            self.assertGreater(green, red+.2)

    def test_guest_credit_and_official_audio(self):
        rows = [dict(title="Mark Ronson - Uptown Funk (Official Audio) ft. Bruno Mars",
                     channel="Mark Ronson", id="a"*11, duration=271)]
        self.assertEqual(candidate(rows, "Mark Ronson", "Uptown Funk (feat. Bruno Mars)", 269.6), "a"*11)
        self.assertIsNone(candidate(rows, "Mark Ronson", "Uptown Funk (feat. Someone Else)", 269.6))

    def test_remix_needs_matching_version_and_artists(self):
        def choose(name):
            row = dict(title=name, channel="Lyrics", id="a"*11, duration=192)
            return candidate([row], "The Weeknd", "Save Your Tears (feat. Ariana Grande) [Remix]", 191.5)
        song = "The Weeknd & Ariana Grande - Save Your Tears"
        self.assertEqual(choose(song+" (Remix) (Lyrics)"), "a"*11)
        self.assertIsNone(choose(song))
        self.assertIsNone(choose(song+" (Remix) (8D Audio)"))
        self.assertIsNone(choose("The Weeknd - Save Your Tears (Remix)"))

    def test_joint_songs_are_found_on_the_channel_of_any_artist(self):
        def choose(name, channel, seconds, artist="Sampagne, badchieff & CRO", title="tempo"):
            row = dict(title=name, channel=channel, id="a"*11, duration=seconds)
            return candidate([row], artist, title, 164.7)
        self.assertTrue(choose("tempo", "sampagne", 165))
        self.assertTrue(choose("tempo", "CRO", 165))
        self.assertTrue(choose("Sampagne x badchieff x CRO - tempo", "Lyrics", 165))
        self.assertIsNone(choose("tempo", "sampagne", 167))
        self.assertIsNone(choose("tempo 2", "sampagne", 165))
        self.assertIsNone(choose("tempo (Remix)", "sampagne", 165))
        self.assertIsNone(choose("tempo", "Somebody", 165))
        self.assertTrue(choose("Lil Nas X - Montero", "Lyrics", 165, "Lil Nas X", "Montero"))

    def test_accents_and_additions_of_apple_do_not_matter(self):
        def choose(name, channel, artist, title):
            return candidate([dict(title=name, channel=channel, id="a"*11, duration=200)], artist, title, 200)
        self.assertTrue(choose("Looking for Colors", "Salino - Topic", "Saliño", "Looking for Colors"))
        self.assertTrue(choose("Crève-coeur", "Adele Castillon", "Adèle Castillon", "Crève-cœur"))
        self.assertTrue(choose("Take on Me (2016 Remaster)", "a-ha", "a-ha", "Take On Me (2015 Remastered Version)"))
        self.assertTrue(choose("Sia - Together", "Sia", "Sia", 'Together (From the Motion Picture "Music")'))
        self.assertIsNone(choose("Love Story", "Taylor Swift", "Taylor Swift", "Love Story (Taylor\u2019s Version)"))

    def test_making_of_is_not_audio(self):
        row = dict(title="Billie Eilish - The Making Of Birds Of A Feather",
                   channel="Billie Eilish", id="a"*11, duration=210)
        self.assertIsNone(candidate([row], "Billie Eilish", "Birds of a Feather", 210))

    def test_all_four_alignments_and_wrong_chorus(self):
        data = np.random.default_rng(42).random((4000,16))
        profile = compact(data)
        for i in range(400,404):
            self.assertIn(locate(profile, data[i:i+323]), (179,180))
            self.assertIsNone(locate(profile, data[i:i+323], expected=700))

    def test_four_seconds_confirm_a_reported_position_but_not_another_song(self):
        data = np.random.default_rng(42).random((4000,16))
        profile = compact(data)
        for offset in range(4):
            for error in (-20, 0, 20):
                self.assertIn(nearby(profile, data[400+offset:563+offset], 140+error), (139,140))
        self.assertIsNone(nearby(profile, data[400:560], 140))
        self.assertIsNone(nearby(profile, data[400:563], 300))
        self.assertIsNone(nearby(profile, np.random.default_rng(1).random((323,16)), 140))
        self.assertIsNone(nearby(profile, np.zeros((323,16)), 140))
        self.assertIsNone(nearby(profile, data[400:563], 2000))

    def test_big_entries_are_found_on_the_hit(self):
        profile = np.zeros((900,4))
        profile[:,3] = .3
        profile[300:500,3] = .8
        profile[700:,3] = .8
        profile[[300,700],0] = 1
        self.assertEqual([place for place, _ in entries(profile)], [300,700])
        self.assertEqual(entries(np.full((900,4), .5)), [])
        self.assertEqual(entries(np.zeros((900,4))), [])
        self.assertEqual(entries(profile[:100]), [])

    def test_climax_of_an_already_loud_song_counts_but_not_its_intro(self):
        # Modelled on a song that is quiet at first, then loud, and at its peak from 2:39 on.
        profile = np.zeros((2300,4))
        for start, end, level, drums in ((0,70,.8,.2), (70,370,2.,.5), (370,1320,3.,.8), (1320,1460,3.8,1.2),
                                         (1460,1591,3.25,.8), (1591,1860,4.15,1.4), (1860,1930,1.,.3),
                                         (1930,2200,4.2,1.4), (2200,2300,.2,0.)):
            profile[start:end,3], profile[start:end,0] = level, drums
        profile[1000:1015,3] = 4.2      # a short burst is no passage
        found = dict(entries(profile))
        self.assertIn(1591, found)
        self.assertIn(1930, found)
        self.assertFalse([place for place in found if place < 300 or 900 < place < 1100])
        self.assertLessEqual(len(found), 5)
        top = climax(profile)
        self.assertTrue(top[1600:1850].all() and top[1940:2190].all())
        self.assertFalse(top[:1500].any() or top[1870:1920].any())
        self.assertEqual(climax(profile[:100]).sum(), 0)

    def test_chorus_is_what_returns_loud_and_all_over_the_song(self):
        # 200 s: a loud bridge sung twice in a row and a quiet hook must not win over the chorus.
        rng = np.random.default_rng(3)
        picture = rng.integers(60, 200, (1000,TONES)).astype(np.uint8)
        profile = np.ones((2000,4))
        profile[:,3] = 2
        hook, bridge, chorus = (rng.integers(60, 200, (100,TONES)) for _ in range(3))
        for places, words, level in (((0,250,520), hook, 1), ((600,700), bridge, 3.2), ((150,400,850), chorus, 3)):
            for start in places:
                picture[start:start+100] = words + rng.integers(-15, 15, words.shape)
                profile[2*start:2*start+200,3] = level
        found = choruses(profile, picture)
        self.assertEqual(len(found), 3)
        for (start, end), wanted in zip(found, (300,800,1700)):
            self.assertAlmostEqual(start, wanted, delta=12)
            self.assertAlmostEqual(end, wanted+200, delta=12)
        self.assertEqual(choruses(profile, None), [])
        self.assertEqual(choruses(profile, rng.integers(60, 200, (1000,TONES)).astype(np.uint8)), [])
        self.assertEqual(choruses(np.zeros((2000,4)), np.zeros((1000,TONES), dtype=np.uint8)), [])


    def test_outline_follows_the_choruses_and_the_loudness(self):
        profile = np.zeros((2000,4))
        for start, end, level in ((0,200,.5), (200,600,2.), (600,800,3.), (800,1100,2.), (1100,1800,3.), (1800,2000,.5)):
            profile[start:end,3], profile[start:end,0] = level, level/3
        parts = outline(profile, [(600,800), (1100,1800)])
        starts, patterns = zip(*parts)
        for wanted in (0, 200, 600, 800, 1100, 1800):
            self.assertLessEqual(min(abs(start-wanted) for start in starts), 5)
        self.assertEqual([p for s, p in parts if s in (600, 1100)], [BURST, BURST])
        self.assertEqual((patterns[0], patterns[-1]), (MEET, MEET))
        self.assertTrue(all(a != b for a, b in zip(patterns, patterns[1:])))
        self.assertEqual(outline(profile[:300], []), [])
        # A song without any change keeps to one part, silence does no harm.
        self.assertEqual(len(outline(np.ones((2000,4)), [])), 1)
        self.assertEqual(len(outline(np.zeros((2000,4)), [])), 1)


class HandoverTests(unittest.TestCase):
    def play(self, change=None, end=None, cover=None, music=lambda now: True, seconds=12):
        """Holds of a song that is over at `end`, with a new one announced at `change` and its cover at `cover`."""
        handover, holds = Handover(), {}
        frame = LightFrame(**EntryTests.base)
        for i in range(round(seconds*40)):
            now = 100+i/40
            new = change is not None and now >= change
            left = end if end and now < end and not new else None
            out = handover.apply(now, frame, change if new else 50., left, cover is not None and now >= cover, music(now))
            holds[round(now, 3)] = (out.hold, out.even, handover.start is not None)
        return holds

    def test_song_draws_together_before_its_end_and_opens_with_the_new_cover(self):
        holds = self.play(change=105.05, end=105, cover=105.4)
        self.assertEqual(holds[102.4][0], 0)
        self.assertAlmostEqual(holds[105.][0], Handover.POINT, delta=.01)
        self.assertAlmostEqual(holds[105.375][0], Handover.POINT, delta=.01)
        self.assertLess(holds[106.5][0], .3)
        self.assertEqual(holds[109.][:2], (0, 0))

    def test_skipped_song_closes_at_once_and_waits_for_the_music(self):
        holds = self.play(change=103, cover=103.3, music=lambda now: not 103 <= now < 105)
        self.assertEqual(holds[102.9][0], 0)
        self.assertAlmostEqual(holds[103.6][0], Handover.POINT, delta=.01)
        self.assertAlmostEqual(holds[104.9][0], Handover.POINT, delta=.01)
        self.assertLess(holds[106.5][0], .1)

    def test_missing_cover_or_wrong_end_never_keeps_the_room_dark(self):
        self.assertEqual(self.play(change=103)[109.][:2], (0, 0))
        self.assertEqual(self.play(end=105)[110.5][:2], (0, 0))
        self.assertEqual(max(hold for hold, *_ in self.play().values()), 0)

    def test_only_the_middle_of_the_rack_glows_where_the_music_stops(self):
        frame = LightFrame(**{**EntryTests.base, "hold": Handover.POINT, "glow": 1.})
        self.assertGreater(max(frame.color("middle", .5, 15)), .2)
        for pixel in room_show.SPEAKER_PIXELS:
            self.assertLess(max(frame.speaker_color(*pixel)), .01)
        self.assertLess(max(frame.color("hull", .5)), .01)

    def test_middle_of_the_rack_goes_and_comes_with_the_rest_between_two_songs(self):
        handover, plain, dark = Handover(), LightFrame(**EntryTests.base), 1.
        for i in range(12*40):
            now = 100+i/40
            change = now >= 103
            frame = handover.apply(now, plain, 103. if change else 50., None, now >= 103.4, True)
            share = [np.sum(frame.color(zone, x, 7))/np.sum(plain.color(zone, x, 7))
                     for zone, x in (("middle", .5), ("middle", 0.), ("top", .5), ("records", .5))]
            self.assertLess(max(share)-min(share), .02)
            dark = min(dark, *share)
        self.assertLess(dark, .1)
        self.assertEqual(share, [1.]*4)


class EntryTests(unittest.TestCase):
    base = dict.fromkeys(LightFrame.__dataclass_fields__, 0.)
    base.update(colors=((1.,.2,0.),(1.,.5,0.),(0.,.4,1.),(0.,.2,1.)), master=1., presence=.8, drive=.7, bass=.5,
                vocal=.5, treble=.4, bands=(.6,)*7, kick_age=3., groove=.5, pulse=.5, period=.5, accent=False,
                hat_side=0, beat_count=0, bar_beat=0, scene=0, tick=0, strobe=0, strobe_age=0)

    def play(self, moment, kick=None, seconds=3.):
        entry, frames = Entry(), []
        for i in range(round(seconds*40)):
            now = 100+i/40
            hit = kick is not None and abs(now-kick) < .01
            frame = LightFrame(**{**self.base, "kick": float(hit), "kick_age": 0. if hit else 3.})
            frames.append((now, entry.apply(now, frame, moment(now) if callable(moment) else moment)))
        return frames

    def light(self, frame):
        boxes = np.mean([frame.speaker_color(*pixel) for pixel in room_show.SPEAKER_PIXELS])
        boat = np.mean([frame.color("hull", x/6) for x in range(7)])
        middle = np.mean([frame.color("middle", .5, 15)])
        return boxes, boat, middle

    def test_room_gathers_before_the_entry_and_opens_on_the_hit(self):
        frames = self.play((103, .4), kick=103.05, seconds=4.)
        plain = self.light(LightFrame(**self.base))
        last = [f for now, f in frames if now < 103.04][-1]
        self.assertGreater(last.hold, .95)
        # Everything goes out, the middle of the rack last.
        for now_dark, before in zip(self.light(last), plain):
            self.assertLess(now_dark, .03*before)
        boxes, boat, middle = self.light(next(f for _, f in frames if f.hold > .5))
        self.assertGreater(middle, 3*max(boxes, boat))
        opened = next(f for now, f in frames if now > 103.04)
        self.assertEqual((opened.hold, opened.impact, opened.accent), (0, 1, True))
        # One bar at 120 bpm, not longer, and it never lets go before the hit.
        self.assertEqual(max(f.hold for now, f in frames if now < 101), 0)
        holds = [f.hold for now, f in frames if now < 103.04]
        self.assertEqual(holds, sorted(holds))
        self.assertGreater(next(f.hold for now, f in frames if now > 102), .3)

    def test_breath_is_shorter_when_the_entry_is_known_late(self):
        frames = self.play(lambda now: (102, .4) if now > 101 else None, kick=102)
        holds = [f.hold for now, f in frames if now < 101.99]
        self.assertGreater(holds[-1], .9)
        self.assertLess(max(b-a for a, b in zip(holds, holds[1:])), .1)

    def test_room_opens_without_a_hit_but_never_for_a_lost_or_late_position(self):
        frames = self.play((102, .4))
        self.assertAlmostEqual(next(now for now, f in frames if f.impact), 102.175, delta=.03)
        lost = self.play(lambda now: (102, .4) if now < 101.7 else None, seconds=4.)
        self.assertEqual(max(f.impact for _, f in lost), 0)
        self.assertEqual(lost[-1][1].hold, 0)
        late = self.play((100.1, .4))
        self.assertEqual(max(f.impact for _, f in late), 0)

    def test_light_never_gets_brighter_than_without_the_gathering(self):
        for hold in (.2, .5, .8, 1.):
            frame = LightFrame(**{**self.base, "hold": hold})
            plain = LightFrame(**self.base)
            for zone in ("top", "records", "hull", "sail"):
                for x in (0., .5, 1.):
                    self.assertLessEqual(max(frame.color(zone, x)), max(plain.color(zone, x))+1e-9)
            for pixel in room_show.SPEAKER_PIXELS[::9]:
                self.assertLessEqual(max(frame.speaker_color(*pixel)), max(plain.speaker_color(*pixel))+1e-9)

    def test_chorus_shows_both_colors_and_opens_farther_each_time(self):
        def boxes(**change):
            frame = LightFrame(**{**self.base, **change})
            return np.array([frame.speaker_color(*pixel) for pixel in room_show.SPEAKER_PIXELS])
        plain, touched = boxes(), []
        for reach in (.5, .82, 1.15):
            touched.append((np.abs(boxes(chorus=1., reach=reach, bar_beat=1)-plain).max(axis=1) > .02).mean())
        self.assertLess(touched[0], .75)
        self.assertLess(touched[0], touched[1])
        self.assertLess(touched[1], touched[2])
        full = boxes(chorus=1., reach=1.15, bar_beat=0, beat_age=.9)
        self.assertGreater((full[:,2] > full[:,0]).mean(), .1)
        self.assertGreater((full[:,2] < full[:,0]).mean(), .1)
        # The picture changes, not the amount of light, and black and white stays without color.
        beats = [dict(bar_beat=beat, beat_age=age) for beat in range(4) for age in (.1,.5,.9)]
        self.assertAlmostEqual(np.mean([boxes(chorus=1., reach=1.15, **b).max(axis=1).mean() for b in beats]) /
                               np.mean([boxes(**b).max(axis=1).mean() for b in beats]), 1, delta=.25)
        grey = boxes(colors=((1.,1.,1.),)*4, chorus=1.)
        self.assertLess((grey.max(axis=1)-grey.min(axis=1)).max(), .02)
        self.assertGreater(grey.max(axis=1).std(), .02)
        self.assertLessEqual(boxes(chorus=1., master=.1, impact=1., kick=1.).max(), .1+1e-9)
