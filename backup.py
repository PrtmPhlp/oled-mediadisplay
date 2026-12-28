"""Every night: a copy of the listening diary and the song profiles on the NAS, one diary per weekday.

Runs on the Pi as shairport-backup.timer. The login is in /etc/shairport-backup.conf, only for root.
"""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

HOME = Path(os.environ.get("ROOM_PROFILE_DIR", "~/.local/share/shairport-director")).expanduser()
TARGET = os.environ.get("ROOM_BACKUP_TARGET")        # where rclone puts them, like nas:share/folder
DONE = "backup"         # its time is that of the last complete backup, for the statistics page


def copy(source, target):
    """A consistent copy while the show goes on writing. A damaged file must not replace a good backup."""
    old, new = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30), sqlite3.connect(target)
    try:
        old.backup(new)
        new.execute("PRAGMA journal_mode=DELETE")
        state = new.execute("PRAGMA quick_check").fetchone()[0]
        if state != "ok" or not new.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
            raise ValueError(f"{source.name} ist beschädigt: {state[:200]}")
    finally:
        old.close()
        new.close()


def main(target=TARGET):
    if not target:
        sys.exit("ROOM_BACKUP_TARGET fehlt in /etc/default/shairport-visualizer")
    with tempfile.TemporaryDirectory(dir="/var/tmp") as folder:
        for name, kept in (("listening", f"listening-{time.localtime().tm_wday+1}"), ("profiles", "profiles")):
            path = Path(folder)/f"{name}.sqlite"
            copy(HOME/path.name, path)
            # rclone compares the size and replaces the old copy only once the new one is complete.
            subprocess.run(["rclone", "copyto", "--ignore-times", "--retries", "3", "--timeout", "2m",
                            str(path), f"{target}/{kept}.sqlite"], check=True, timeout=1800)
    (HOME/DONE).touch()
    print("Sicherung fertig")


if __name__ == "__main__":
    main(*sys.argv[1:])
