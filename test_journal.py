"""The listening journal and its page, without hardware."""
from datetime import datetime
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

import show_journal as sj
import stats


class JournalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/"listening.sqlite"
        self.journal = sj.Journal(self.path)
        self.addCleanup(lambda: self.journal.db and self.journal.db.close())
        self.now = 1000.

    def play(self, title, seconds, position=None, duration=100, automatic=True, locked=False, **facts):
        for i in range(int(seconds*2)):
            self.now += .5
            at = None if position is None else position+i/2
            self.journal.listen(self.now, .5, "Artist", title, duration, at, automatic, locked, "Cache · YouTube",
                                "Automatisch", dict(facts))
            self.journal.tick(self.now, True, 50, 100)

    def rows(self, query):
        self.journal.flush()
        return self.journal.db.execute(query).fetchall()

    def test_songs_repeats_pauses_and_fragments(self):
        self.play("One", 80, 0)
        self.play("Skipped", 2)
        self.play("Two", 60, 0)
        self.now += 60      # a short pause continues the song
        self.play("Two", 30, 60)
        self.play("Two", 40, 0)
        self.assertEqual(self.rows("SELECT title, heard FROM plays ORDER BY id"),
                         [("One", 80), ("Two", 90), ("Two", 40)])

    def test_placeholders_do_not_count(self):
        self.play("--", 40)
        self.play("", 40)
        self.assertEqual(self.rows("SELECT * FROM plays"), [])

    def test_facts_are_taken_while_the_song_is_new(self):
        self.play("One", 20, genre="Pop")
        self.play("One", 20, genre="next song")
        self.assertEqual(self.rows("SELECT genre FROM plays"), [("Pop",)])

    def test_cover_becomes_one_small_thumbnail(self):
        data = io.BytesIO()
        Image.new("RGB", (600, 600), "red").save(data, "JPEG")
        self.play("One", 20, album="A", cover=data.getvalue())
        self.play("Two", 20, album="A", cover=data.getvalue())
        self.play("Three", 20, album="B", cover=b"broken")
        rows = self.rows("SELECT album, image FROM covers")
        self.assertEqual([r[0] for r in rows], ["A"])
        self.assertLess(len(rows[0][1]), 5000)
        self.assertEqual(Image.open(io.BytesIO(rows[0][1])).size, (96, 96))

    def test_minutes_measure_frames_and_volume(self):
        for ms in [10]*97+[30]*3:
            self.journal.frame(ms)
        self.play("One", 61)
        frames, median, slowest, late, volume, heard = self.rows(
            "SELECT frames, median, slowest, late, volume, heard FROM minutes")[0]
        self.assertEqual((frames, median, slowest, late, volume), (100, 10, 30, 3, 50))
        self.assertAlmostEqual(heard, 60, delta=1)

    def test_broken_file_keeps_the_show_running(self):
        self.path.write_bytes(b"no database, but long enough to be looked at" * 20)
        with self.assertLogs("show-journal", "ERROR"):
            self.play("One", 40)
        self.assertEqual(self.journal.report(), ("Noch keine Messung", "Noch nichts"))
        self.path.unlink()
        self.journal.retry = 0
        self.assertEqual(self.rows("SELECT heard FROM plays"), [(40,)])

    def test_report_covers_the_last_fifty_songs(self):
        for i in range(51):
            self.play(f"Song {i}", 5)
        self.play("Known", 95, locked=True)
        self.journal.event("Abruf", 2, note="YouTube")
        self.journal.flush()
        usage, today = self.journal.report()
        self.assertIn("50/50 · Profil 28% · erster Abgleich Ø 0 s · YouTube 1/1", usage)
        self.assertRegex(today, r"^\d+ Min · 1 Song · meist Unbekannt$")

    def test_page_shows_escaped_songs_for_every_period(self):
        with patch.object(sj.time, "time", return_value=time.mktime((2026, 12, 20, 21, 0, 0, 0, 0, -1))):
            for _ in range(2):
                self.play("<b>One", 90, 0, locked=True, genre="Hip Hop/Rap")
            self.journal.event("Einsatz", -.05, .4, "Schlag")
            self.journal.flush()
        db = self.journal.db
        for period in stats.PERIODS:
            html = stats.page(db, period, datetime(2026, 12, 21, 12))
            self.assertNotIn("<b><b>", html)
            self.assertEqual("&lt;b&gt;One" in html, period != "heute")
        self.assertIn("3 Min", html)
        self.assertIn("2 Songs", html)
        self.assertIn("Hip-Hop", html)
        self.assertIn("50 ms", html)
        self.assertIn("Hörzeit pro Monat", stats.page(db, "alles", datetime(2027, 6, 1)))


if __name__ == "__main__":
    unittest.main()
