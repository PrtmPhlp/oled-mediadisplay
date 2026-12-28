"""Prepare song profiles before their first play.

precache.py SONGS.json                       on the Pi
precache.py SONGS.json dietpi@raspberrypi    on another machine, which hands every finished song to the Pi

SONGS.json holds [artist, title, seconds] rows. Pauses between downloads are deliberate:
YouTube starts to refuse anonymous access after many requests in a row.
"""
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import shlex
import sqlite3
import subprocess
import sys
import time

sys.path.append("/usr/local/bin")
from music_profile import ROOT, SourceError, acquire, create, song_key, store  # noqa: E402

PAUSE = tuple(map(float, os.environ.get("PRECACHE_PAUSE", "20 40").split()))     # "0 0" for none
CAREFUL = (90, 180)         # once YouTube has refused
BLOCKED_PAUSE = 1800
TRANSIENT = ("Bot", "429", "Netzwerk", "Zeitlimit", "HTTP 5")
# Both run on the Pi, next to the show.
KNOWN = """import os, sqlite3
db = sqlite3.connect(os.path.expanduser("~/.local/share/shairport-director/profiles.sqlite"), timeout=30)
print(*(row[0] for row in db.execute("SELECT id FROM profiles JOIN pictures USING (id)")))"""
TAKE = """import os, sqlite3, sys
new = sqlite3.connect(":memory:")
new.deserialize(sys.stdin.buffer.read())
with sqlite3.connect(os.path.expanduser("~/.local/share/shairport-director/profiles.sqlite"), timeout=30) as db:
    for table, marks in (("profiles", "?,?,?"), ("pictures", "?,?")):
        db.executemany(f"INSERT OR REPLACE INTO {table} VALUES ({marks})", new.execute(f"SELECT * FROM {table}"))"""


@contextmanager
def database():
    """Saves at the end and closes: sqlite3's own "with" leaves the file open, until none can be opened any more."""
    db = sqlite3.connect(ROOT / "profiles.sqlite", timeout=30)
    try:
        create(db)
        with db:
            yield db
    finally:
        db.close()


def keep(key, result):
    with database() as db:
        store(db, key, result[1], result[0], result[3])


def known(key):
    with database() as db:
        return db.execute("SELECT 1 FROM profiles JOIN pictures USING (id) WHERE id=?", (key,)).fetchone()


class Pi:
    def __init__(self, host):
        self.host = host
        self.has = set(self.run(KNOWN).decode().split())

    def run(self, code, data=b""):
        return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.host,
                               "nice python3 -c " + shlex.quote(code)],
                              input=data, capture_output=True, check=True, timeout=120).stdout

    def send(self):
        """Everything it does not have yet, so a song finished while it was away is not lost."""
        with database() as db:
            ready = [row[0] for row in db.execute("SELECT id FROM profiles JOIN pictures USING (id)")]
            todo = [key for key in ready if key not in self.has][:20]
            if not todo:
                return
            parcel = sqlite3.connect(":memory:")
            create(parcel)
            for table, marks in (("profiles", "?,?,?"), ("pictures", "?,?")):
                for key in todo:
                    parcel.execute(f"INSERT INTO {table} VALUES ({marks})",
                                   db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone())
            parcel.commit()
            data = parcel.serialize()
            parcel.close()
        try:
            self.run(TAKE, data)
            self.has.update(todo)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Vorrat: Pi nimmt gerade nichts an ({type(exc).__name__}), später noch einmal", flush=True)


def run(songs, report, sleep=time.sleep, pi=None):
    todo, done, missing, blocked, pause, tries = list(songs), 0, [], 0, PAUSE, Counter()
    while todo:
        artist, title, seconds = song = todo.pop(0)
        key = song_key(artist, title, seconds)
        if pi and key in pi.has or known(key):
            done += 1
            continue
        reason = "Keine passende Aufnahme"
        try:
            result = acquire(key, artist, title, seconds, True)
        except SourceError as exc:
            result, reason = None, str(exc)
        except Exception as exc:
            result, reason = None, type(exc).__name__
        refused = not result and ("Bot" in reason or "429" in reason)
        if result:
            keep(key, result)
            done, blocked = done + 1, 0
        elif refused or any(word in reason for word in TRANSIENT) and tries[key] < 2:
            blocked += 1
            tries[key] += 1
            todo.append(song)
        else:
            missing.append([artist, title, reason])
        if refused:
            pause = CAREFUL
        if pi:
            pi.send()
        report.write_text(json.dumps({"fertig": done, "offen": len(todo), "gesperrt": blocked,
                                      "fehlt": missing}, ensure_ascii=False, indent=1))
        # No titles in the journal.
        print(f"Vorrat: {done} fertig, {len(todo)} offen, {len(missing)} ohne Treffer"
              + (f" · {reason}" if not result else ""), flush=True)
        if blocked >= 6:
            print("Vorrat: YouTube sperrt weiterhin, Abbruch", flush=True)
            return
        if todo:
            sleep(BLOCKED_PAUSE if refused or blocked >= 3 else random.uniform(*pause))
    if pi:
        pi.send()


if __name__ == "__main__":
    run(json.loads(Path(sys.argv[1]).read_text()), ROOT / "precache-report.json",
        pi=Pi(sys.argv[2]) if len(sys.argv) > 2 else None)
