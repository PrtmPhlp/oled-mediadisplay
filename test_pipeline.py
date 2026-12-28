"""Reproduce acquisition failures and drive the actual director without hardware."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import music_director as md
import music_profile as mp


class SourceTests(unittest.TestCase):
    rows = json.dumps(dict(id="a"*11, title="Rihanna - Rehab", channel="Song FM", duration=295)).encode()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        p = patch.object(mp, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)

    def acquire(self, online=True):
        return mp.acquire("test", "Rihanna", "Rehab", 294.8, online)

    @patch("music_profile.subprocess.run")
    def test_offline_and_missing_candidate(self, run):
        self.assertIsNone(self.acquire(False))
        run.assert_not_called()
        run.return_value.stdout = b""
        self.assertIsNone(self.acquire())
        run.return_value.stdout = b"bad response"
        with self.assertRaisesRegex(mp.SourceError, "Suche: Ungültige Antwort"):
            self.acquire()

    @patch("music_profile.subprocess.run")
    def test_source_errors_are_sanitized_and_not_retried_on_denial(self, run):
        for error, label in [(b"HTTP Error 403", "HTTP 403"), (b"HTTP Error 429", "HTTP 429"),
                             (b"unknown", "Exit 1"), (b"sign in", "Anmeldung erforderlich"),
                             (b"Sign in to confirm you're not a bot", "YouTube-Bot-Pr\u00fcfung")]:
            run.reset_mock()
            run.side_effect = [SimpleNamespace(stdout=self.rows),
                               subprocess.CalledProcessError(1, [], stderr=error+b" private-url")]
            with self.assertRaises(mp.SourceError) as caught:
                self.acquire()
            self.assertEqual(str(caught.exception), "Download: "+label)
            self.assertEqual(run.call_count, 2)

    @patch("music_profile.subprocess.run")
    def test_timeout_and_empty_download(self, run):
        run.side_effect = subprocess.TimeoutExpired([], 20)
        with self.assertRaisesRegex(mp.SourceError, "Suche: Zeitlimit"):
            self.acquire()
        run.side_effect = [SimpleNamespace(stdout=self.rows), SimpleNamespace(stdout=b"")]
        with self.assertRaisesRegex(mp.SourceError, "Download: Keine Audiodaten"):
            self.acquire()

    @patch("music_profile.time.sleep")
    @patch("music_profile.subprocess.run")
    def test_one_retry_only(self, run, sleep):
        run.side_effect = subprocess.CalledProcessError(1, [], stderr=b"HTTP Error 503")
        with self.assertRaisesRegex(mp.SourceError, "Suche: HTTP 503"):
            self.acquire()
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once()

    @patch("music_profile.time.sleep")
    @patch("music_profile.subprocess.run")
    def test_retry_success_and_cleanup(self, run, sleep):
        files = []
        def download(command, **kw):
            if "-j" in command:
                return SimpleNamespace(stdout=self.rows)
            target = Path(command[command.index("-o")+1])
            files.append(target)
            if len(files)==1:
                raise subprocess.CalledProcessError(1, command, stderr=b"Connection reset")
            target.write_bytes(b"test")
            return SimpleNamespace(stdout=b"")
        run.side_effect = download
        with patch.object(mp, "decode", return_value=(np.ones((2948,4)), None)):
            self.assertEqual(self.acquire()[1], "YouTube")
        self.assertEqual(len(files), 2)
        self.assertFalse(files[0].parent.exists())

    def test_local_file_and_wrong_duration(self):
        (self.root/"music").mkdir()
        (self.root/"music/test.mp3").touch()
        with patch.object(mp, "decode", return_value=(np.ones((2780,4)), None)):
            self.assertIsNone(self.acquire(False))
        with patch.object(mp, "decode", side_effect=ValueError):
            with self.assertRaisesRegex(mp.SourceError, "Analyse: Ungültiges Audio"):
                self.acquire(False)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(md, "ROOT", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        mp.create(self.db)
        self.audio = np.random.default_rng(42).random((1200,16)).tolist()
        self.profile = mp.compact(self.audio)
        self.picture = np.zeros((150,mp.TONES), dtype=np.uint8)
        self.director = self.fresh()

    def fresh(self):
        with patch.object(md.threading.Thread, "start"):
            d = md.Director(SimpleNamespace(track_at=0, cover_at=0))
        self.addCleanup(lambda: d.journal.db and d.journal.db.close())
        d.base, d.music = "test/room", "test"
        d.meta = {"artist":"Artist", "title":"Title", "core/astm":30}
        d.active = True
        d.client = Mock()
        return d

    def replay(self, data, result=None):
        d = self.director
        frames = iter(enumerate(data))
        def get(timeout):
            i, bins = next(frames)
            if i == 80 and result:
                d.results.put(result)
            return d.generation, 100+i/40, bins
        d.frames.get = get
        with self.assertRaises(StopIteration):
            d.loop(self.db)

    def test_confirmation_cache_reload_and_seek(self):
        self.replay(self.audio[:600], (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.director = self.fresh()
        self.replay(self.audio[400:1000])
        self.assertEqual(self.director.state["source"], "Cache · YouTube")
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.assertTrue(self.director.pending.empty())
        gen = self.director.generation
        self.director.message(SimpleNamespace(topic="test/ssnc/pfls", payload=b"", retain=False))
        self.assertNotEqual(gen, self.director.generation)
        self.replay(self.audio[:120])
        self.assertNotEqual(self.director.state["output"], "Profilregie")

    def test_prepared_profile_is_found_and_beats_a_fragment(self):
        d = self.director
        d.meta["track_id"] = "unknown before the first play"
        identity = [d.meta["track_id"], "Artist", "Title", 30]
        own = md.hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        for key, source, data in ((own, "Teilprofil", self.profile[:80]),
                                  (mp.song_key("artist", "Title!", 30.2), "YouTube", self.profile)):
            mp.store(self.db, key, source, data, self.picture if source == "YouTube" else None)
        self.replay(self.audio[400:1000])
        self.assertEqual(d.state["source"], "Cache · YouTube")
        self.assertEqual(d.state["output"], "Profilregie")
        self.assertTrue(d.pending.empty())

    def test_preparing_songs_skips_known_ones_and_waits_when_blocked(self):
        import precache
        with tempfile.TemporaryDirectory() as folder:
            root, waits = Path(folder), []
            with sqlite3.connect(root/"profiles.sqlite") as db:
                mp.create(db)
                mp.store(db, mp.song_key("A", "Known", 30), "YouTube", self.profile, self.picture)
            answers = [mp.SourceError("Download: YouTube-Bot-Prüfung"), None, (self.profile, "YouTube", 1, self.picture)]
            with patch.object(precache, "ROOT", root), patch.object(precache, "acquire", side_effect=answers):
                precache.run([["A", "Known", 30], ["B", "Blocked", 30], ["C", "Missing", 30]],
                             root/"report.json", waits.append)
                self.assertTrue(precache.known(mp.song_key("B", "Blocked", 30)))
            report = json.loads((root/"report.json").read_text())
        self.assertEqual((report["fertig"], report["offen"]), (2, 0))
        self.assertEqual(report["fehlt"], [["C", "Missing", "Keine passende Aufnahme"]])
        self.assertEqual(waits[0], precache.BLOCKED_PAUSE)

    def test_loader_closes_its_database_every_time(self):
        import precache
        with tempfile.TemporaryDirectory() as folder, patch.object(precache, "ROOT", Path(folder)):
            with precache.database() as db:
                mp.store(db, "a", "YouTube", self.profile, self.picture)
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
            self.assertTrue(precache.known("a"))

    def test_loader_hands_songs_to_the_pi_even_after_it_was_away(self):
        import precache
        with tempfile.TemporaryDirectory() as folder:
            root, home = Path(folder)/"loader", Path(folder)/"pi"
            there = home/".local/share/shairport-director"
            root.mkdir()
            there.mkdir(parents=True)
            with sqlite3.connect(there/"profiles.sqlite") as db:
                mp.create(db)
                mp.store(db, mp.song_key("A", "Known", 30), "YouTube", self.profile, self.picture)
            db.close()
            calls = []
            real = subprocess.run
            def ssh(command, **kw):
                calls.append(command)
                if len(calls) == 2:
                    raise subprocess.CalledProcessError(255, command)
                return real(["sh", "-c", command[-1].replace("python3", sys.executable, 1)],
                            env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, **kw)
            found = (self.profile, "YouTube", 1, self.picture)
            with patch.object(precache, "ROOT", root), patch.object(precache.subprocess, "run", ssh), \
                    patch.object(precache, "acquire", side_effect=[found, found]) as acquire:
                precache.run([["A", "Known", 30], ["B", "First", 30], ["C", "Second", 30]],
                             root/"report.json", lambda _: None, precache.Pi("pi"))
            self.assertEqual(acquire.call_count, 2)
            with sqlite3.connect(there/"profiles.sqlite") as db:
                ids = {row[0] for row in db.execute("SELECT id FROM profiles JOIN pictures USING (id)")}
            db.close()
        self.assertEqual(ids, {mp.song_key(*song, 30) for song in (("A","Known"), ("B","First"), ("C","Second"))})

    def test_late_result_from_previous_song_ignored(self):
        self.replay(self.audio[:600], (-1,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["output"], "Live")
        self.assertEqual(self.director.state["library"], "0")

    def test_different_recording_does_not_lock(self):
        self.replay(self.audio[:600], (0,(self.profile[::-1], "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["sync"], "Nicht bestätigt")
        self.assertEqual(self.director.state["library"], "0")

    def test_known_song_gets_its_picture_without_losing_the_position(self):
        mp.store(self.db, mp.song_key("Artist", "Title", 30), "YouTube", self.profile)
        self.replay(self.audio[:900], (0, (self.profile, "YouTube", 2, self.picture), ""))
        self.assertFalse(self.director.pending.empty())
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.assertEqual(self.db.execute("SELECT count(*) FROM pictures").fetchone()[0], 1)
        # It stays where the song was found instead of being stored a second time.
        self.assertEqual(self.db.execute("SELECT count(*) FROM profiles").fetchone()[0], 1)
        self.director = self.fresh()
        self.replay(self.audio[:300])
        self.assertTrue(self.director.pending.empty())

    def test_chorus_of_the_profile_reaches_the_light(self):
        with patch.object(md, "choruses", return_value=[(50,100), (120,200), (220,280)]):
            self.replay(self.audio[:640], (0, (self.profile, "YouTube", 2, self.picture), ""))
        d = self.director
        _, until, start, end, reach = d.passage
        self.assertAlmostEqual(start, 112, delta=.2)
        self.assertAlmostEqual(end, 120, delta=.2)
        self.assertAlmostEqual(reach, .825)
        self.assertEqual(d.state["section"], "Refrain 2 von 3")

    def test_song_learned_from_the_stream_is_replaced_by_a_recording(self):
        mp.store(self.db, mp.song_key("Artist", "Title", 30), "Stream", self.profile+.5)
        self.replay(self.audio[:900], (0, (self.profile, "YouTube", 2, self.picture), ""))
        self.assertFalse(self.director.pending.empty())
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.director = self.fresh()
        self.replay(self.audio[:300])
        self.assertEqual(self.director.state["source"], "Cache · YouTube")

    def test_outline_gives_the_pattern_for_the_heard_part(self):
        with patch.object(md, "outline", return_value=[(5,3), (100,1), (200,2)]):
            self.replay(self.audio[:640], (0, (self.profile, "YouTube", 2, self.picture), ""))
        d = self.director
        self.assertEqual([d.pattern(now) for now in (100.2, 109.8, 110.2, 119.8, 120.2)], [3, 3, 1, 1, 2])
        self.assertIsNone(d.pattern(140))
        for mode in ("Live", "Original"):
            d.mode = mode
            self.assertIsNone(d.pattern(116))
        d.mode = "Automatisch"
        d.generation += 1
        self.assertIsNone(d.pattern(116))

    def test_seek_that_airplay_does_not_report_is_heard(self):
        mp.store(self.db, mp.song_key("Artist", "Title", 30), "YouTube", self.profile, self.picture)
        for start, target in ((600, 100), (400, 700)):
            self.director = self.fresh()
            self.replay(self.audio[start-400:start]+self.audio[target:target+380])
            self.assertEqual(self.director.state["output"], "Profilregie")
            self.assertAlmostEqual(float(self.director.state["sync"].split()[2]), (target+380)/40, delta=1.2)

    def test_download_failure_keeps_learning(self):
        d = self.director
        d.pending.get = Mock(side_effect=[(0,"test","A","B",30), StopIteration])
        with patch.object(md, "acquire", side_effect=mp.SourceError("Download: HTTP 503")):
            with self.assertRaises(StopIteration):
                d._fetch()
        self.replay(self.audio[:900], d.results.get_nowait())
        self.assertEqual(d.state["analysis"], "Download: HTTP 503 · lernt")
        self.assertEqual(d.state["output"], "Live")
        self.assertEqual(self.db.execute("select source from profiles").fetchone()[0], "Teilprofil")

    def test_crossfade_into_trimmed_intro(self):
        # The incoming track starts five seconds in, under another song.
        incoming = np.asarray(self.audio[200:1000])
        outgoing = np.random.default_rng(21).random(incoming.shape)
        weight = np.clip(np.arange(len(incoming))[:, None]/320, 0, 1)
        mix = outgoing*(1-weight) + incoming*weight
        self.replay(mix.tolist(), (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.assertAlmostEqual(self.director.target[1]-100-1.6+5,
                               float(self.director.state["sync"].split()[2]), delta=.15)

    def test_early_outro_loses_lock_even_with_old_audio_in_history(self):
        other = np.random.default_rng(11).random((160,16))
        fade = np.clip(np.arange(160)[:,None]/60, 0, 1)
        mixed = (1-fade)*self.audio[600:760]+fade*other
        self.replay(self.audio[:600]+mixed.tolist(), (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["output"], "Live")
        self.assertEqual(self.director.target[2], 1.)

    def test_end_returns_to_live_gain(self):
        self.replay(self.audio, (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["section"], "Übergang")
        self.assertEqual(self.director.target[2], self.director.live_target[2])

    def test_repeated_chorus_cannot_pull_position_back_after_dropout(self):
        # A single other place is an echo of the chorus. The search with a known place stays strict.
        def heard(profile, history, expected=None):
            calls.append(expected)
            return {1: 180, 2: 190, 4: 100}.get(len(calls))
        calls = []
        with patch.object(md, "locate", side_effect=heard):
            self.replay(self.audio[:550], (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertGreater(len(calls), 5)
        self.assertEqual(self.director.state["output"], "Live")

    def airplay(self, position, at=100):
        """Song of 30 s at 48 kHz. Its first frame plays so that `position` is reached at `at`."""
        d = self.director
        for field, payload in (("ssnc/prgr", "1000/1000/1441000"), ("ssnc/pffr", f"1000/{int((at-position)*1e9)}")):
            d.message(SimpleNamespace(topic="test/"+field, payload=payload.encode(), retain=False))

    def test_airplay_position_locks_twice_as_fast(self):
        for told, seconds, output in ((True, 6, "Profilregie"), (False, 6, "Live")):
            self.director = self.fresh()
            if told:
                self.airplay(10)
            self.replay(self.audio[400:400+seconds*40], (0,(self.profile, "YouTube", 2, self.picture), ""))
            self.assertEqual(self.director.state["output"], output)
        self.assertEqual(self.db.execute("SELECT count(*) FROM profiles WHERE source='YouTube'").fetchone()[0], 0)

    def test_wrong_airplay_position_does_not_mislead(self):
        self.airplay(2)
        self.replay(self.audio[400:900], (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.assertEqual(self.director.state["output"], "Profilregie")
        self.assertAlmostEqual(float(self.director.state["sync"].split()[2]), 10+500/40, delta=1.2)

    def test_pause_and_seek_discard_the_airplay_position(self):
        d = self.director
        self.airplay(10)
        self.assertAlmostEqual(d.reported(101, 30), 11, places=3)
        self.assertIsNone(d.reported(125, 30))
        d.message(SimpleNamespace(topic="test/ssnc/pfls", payload=b"5", retain=False))
        self.assertIsNone(d.reported(101, 30))
        d.message(SimpleNamespace(topic="test/ssnc/pffr", payload=b"broken", retain=False))
        self.assertIsNone(d.reported(101, 30))
        for silence, known in ((3, True), (11, False)):
            self.director = self.fresh()
            self.airplay(0)
            self.replay(self.audio[:200]+[None]*40*silence+self.audio[200:300], (0,(self.profile, "YouTube", 2, self.picture), ""))
            self.assertEqual(self.director.clock is not None, known)

    def test_first_progress_of_new_track_is_not_a_seek(self):
        d = self.director
        d.anchor = (0, 28)
        d.message(SimpleNamespace(topic="test/title", payload=b"Next", retain=False))
        gen = d.generation
        d.message(SimpleNamespace(topic="test/ssnc/prgr", payload=b"0/40/300", retain=False))
        self.assertEqual(gen, d.generation)

    def test_delayed_cover_fades_instead_of_flashing(self):
        from dataclasses import make_dataclass
        frame = make_dataclass("Frame", ["colors", "master", "drive", "build", "peak", "chorus", "reach"])(((0,0,1),)*4, 1., 1., 0., 0., 0., 1.)
        d = self.director
        d.controls.track_at, d.controls.cover_at = 10, 5
        d.colors = np.array([[1.,0.,0.]]*4)
        d.style = ((0,1,0),)*4
        first = d.apply(10, frame, {})
        self.assertGreater(first.colors[0][0], .98)
        d.controls.cover_at = 11
        second = d.apply(11, frame, {})
        self.assertGreater(second.colors[0][0], .96)
        self.assertGreater(second.colors[0][1], 0)

    def test_live_and_original_do_not_request_or_count_online(self):
        for mode in ("Live", "Original"):
            self.director = self.fresh()
            self.director.mode = mode
            self.replay(self.audio[:600])
            self.assertTrue(self.director.pending.empty())
            self.assertEqual(self.director.state["usage"], "Noch keine Messung")

    def test_live_mode_ignores_matched_cache(self):
        self.replay(self.audio[:680], (0,(self.profile, "YouTube", 2, self.picture), ""))
        self.director.journal.flush()
        self.director = self.fresh()
        self.director.mode = "Live"
        self.replay(self.audio[:600])
        self.assertEqual(self.director.state["output"], "Live")
        self.assertIn("Synchron", self.director.state["sync"])
        self.assertIn("1/50", self.director.state["usage"])

    def test_switch_uses_same_palette_and_respects_brightness_limit(self):
        from dataclasses import make_dataclass
        frame = make_dataclass("Frame", ["colors", "master", "drive", "build", "peak", "chorus", "reach"])(
            ((1.,0.,0.),)*4, .01, .7, 0., 0., 0., 1.)
        d = self.director
        d.controls.track_at = d.controls.cover_at = 1
        d.target, d.live_target = (0, 20, .5), (0, 20, 1.)
        d.phase = (0, 20, "Aufbau", True)
        automatic = d.apply(10, frame, {})
        d.mode = "Live"
        live = d.apply(11, frame, {})
        self.assertEqual(automatic.colors, live.colors)
        self.assertLess(automatic.master, live.master)
        self.assertLessEqual(live.master, frame.master)
        self.assertGreater(live.build, 0)
        self.assertLess(live.peak, automatic.peak)
        d.mode = "Original"
        self.assertIs(d.apply(12, frame, {}), frame)

    def test_journal_follows_the_show(self):
        d = self.director
        d.facts = {"album": "Album", "genre": "Hip Hop/Rap", "client_name": "Mac", "volume": "-15.0,-20,-96,0"}
        self.replay(self.audio[:600], (0, (self.profile, "YouTube", 2, self.picture), ""))
        d.journal.flush()
        *facts, heard, synced, first = d.journal.db.execute(
            "SELECT artist,title,album,genre,device,source,mode,heard,synced,first_sync FROM plays").fetchone()
        kinds = dict(d.journal.db.execute("SELECT kind,note FROM events"))
        self.assertEqual(facts, ["Artist", "Title", "Album", "Hip Hop/Rap", "Mac", "YouTube", "Automatisch"])
        self.assertAlmostEqual(heard, 14, delta=1)
        self.assertGreater(synced, 1)
        self.assertGreater(first, 5)
        self.assertEqual(kinds["Abruf"], "YouTube")
        self.assertIn("Gefunden", kinds)

    def test_live_arc_and_recurring_passage(self):
        quiet = [.1]*15
        loud = [.7]*15
        self.assertEqual(mp.live_direction(quiet+loud[:3])[1], "Akzent")
        self.assertEqual(mp.live_direction(loud+quiet[:3])[1], "Rücknahme")
        self.assertEqual(mp.live_direction([0.]*10)[1], "Pause")
        self.assertTrue(mp.repeated_motif(np.vstack([self.profile]*2), 599))
        self.assertFalse(mp.repeated_motif(self.profile, 299))
        self.assertFalse(mp.repeated_motif(np.ones((500,4)), 499))


class SearchFallbackTests(unittest.TestCase):
    @patch("music_profile.run_source")
    def test_topic_search_only_after_miss(self, run):
        run.side_effect = [b"", SourceTests.rows, mp.SourceError("Download: HTTP 403")]
        with self.assertRaisesRegex(mp.SourceError, "HTTP 403"):
            mp.youtube("Rihanna", "Rehab", 294.8, Path("."))
        self.assertIn("topic", run.call_args_list[1].args[1][-1])
        self.assertEqual(run.call_count, 3)
        download = run.call_args_list[2].args[1]
        self.assertIn("youtube:player_client=default,web_embedded", download)
        self.assertIn("bestaudio/worst", download)
