"""The nightly copy, with a stand-in for rclone."""
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import backup


class Backup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home, self.nas = Path(temp.name)/"home", Path(temp.name)/"nas"
        self.home.mkdir()
        self.nas.mkdir()
        self.open = []
        for name in ("listening", "profiles"):
            db = sqlite3.connect(self.home/f"{name}.sqlite")
            self.addCleanup(db.close)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE plays (title)")
            db.execute("INSERT INTO plays VALUES ('Song')")
            db.commit()             # still open and only in the log, as in the running show

    def run_backup(self):
        with patch.object(backup, "HOME", self.home), \
                patch.object(backup.subprocess, "run", side_effect=lambda command, **kw: shutil.copy(*command[-2:])):
            backup.main(str(self.nas))

    def test_copy_of_a_running_show_is_complete(self):
        self.run_backup()
        files = sorted(self.nas.iterdir())
        self.assertEqual([f.name.split("-")[0].split(".")[0] for f in files], ["listening", "profiles"])
        for file in files:
            db = sqlite3.connect(file)
            self.assertEqual(db.execute("SELECT title FROM plays").fetchone(), ("Song",))
            db.close()
        self.assertTrue((self.home/backup.DONE).exists())

    def test_empty_or_damaged_file_never_replaces_a_good_copy(self):
        self.run_backup()
        (self.home/backup.DONE).unlink()
        before = {f: f.read_bytes() for f in self.nas.iterdir()}
        for content in (b"", b"no database at all"*100):
            for file in self.home.glob("listening*"):
                file.unlink()
            (self.home/"listening.sqlite").write_bytes(content)
            with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                self.run_backup()
        self.assertEqual({f: f.read_bytes() for f in self.nas.iterdir()}, before)
        self.assertFalse((self.home/backup.DONE).exists())


if __name__ == "__main__":
    unittest.main()
