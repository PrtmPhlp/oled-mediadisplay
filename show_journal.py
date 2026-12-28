"""What was heard and how the show did, in one small SQLite file on the Pi.

One row per song, one per minute of music, one per show event and a thumbnail per album.
Trouble with the file never reaches the lights.
"""
from collections import deque
import io
import logging
import os
from pathlib import Path
import sqlite3
import time

PATH = Path(os.environ.get("ROOM_PROFILE_DIR", "~/.local/share/shairport-director")).expanduser() / "listening.sqlite"
COUNTS = 30         # seconds until a song counts as heard
LATE = 25           # milliseconds of work per frame that keep up with 40 frames per second
LOG = logging.getLogger("show-journal")
PLAY = ("started", "ended", "artist", "title", "album", "genre", "duration", "heard", "automatic", "synced",
        "first_sync", "source", "mode", "device", "colors", "version")
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS plays (id INTEGER PRIMARY KEY, {", ".join(PLAY)});
CREATE INDEX IF NOT EXISTS plays_started ON plays(started);
CREATE TABLE IF NOT EXISTS minutes (time, play, heard, frames, median, p95, slowest, late,
                                    volume, brightness, temperature);
CREATE TABLE IF NOT EXISTS events (time, play, kind, value, extra, note);
CREATE TABLE IF NOT EXISTS covers (artist, album, image, PRIMARY KEY(artist, album));
"""


def connect(path):
    db = sqlite3.connect(path)
    # Few and small writes for the SD card, and readers never block the show.
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


def genre_name(text):
    """Apple spells some genres in several ways."""
    text = (text or "").strip()
    return "Hip-Hop" if text.lower().replace("-", " ").startswith("hip hop") else text or "Unbekannt"


def span(seconds):
    minutes = round(seconds/60)
    return f"{minutes//60} Std {minutes%60} Min" if minutes >= 60 else f"{minutes} Min"


def thumbnail(data):
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.draft("RGB", (96, 96))
            img = img.convert("RGB")
            img.thumbnail((96, 96))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=70)
        return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def temperature():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text())/1000
    except (OSError, ValueError):
        return None


class Journal:
    """event() and frame() may be called from any thread, everything else from one."""
    def __init__(self, path=PATH):
        self.path = path
        self.db = self.play = None
        self.events = deque(maxlen=1000)
        self.loads = deque(maxlen=6000)
        self.rows = []
        self.heard = 0.
        self.last = self.saved = self.minute = self.retry = 0.
        self.dirty = False
        self.due = True
        self.day = None
        try:
            self.version = Path(__file__).with_name("shairport-visualizer.version").read_text().strip()
        except OSError:
            self.version = None
        self.event("Start", note=self.version)

    def event(self, kind, value=None, extra=None, note=None):
        self.events.append((time.time(), self.play, kind, value, extra, note))

    def frame(self, milliseconds):
        self.loads.append(milliseconds)

    def listen(self, now, elapsed, artist, title, duration, position, automatic, locked, source, mode, facts):
        """Count music that is playing right now. Facts belong to the song only while it is new."""
        if not artist or not title or "--" in (artist, title):
            return
        play = self.play
        again = play and position is not None and position < 15 and duration and play["heard"] > duration/2
        if not play or again or (play["artist"], play["title"]) != (artist, title) or now-self.last > 600:
            self.flush()
            play = self.play = dict.fromkeys(PLAY)
            play.update(id=None, started=time.time()-elapsed, artist=artist, title=title,
                        heard=0., automatic=0., synced=0., version=self.version)
        self.last = now
        self.heard += elapsed
        if automatic:
            if locked:
                if play["first_sync"] is None:
                    play["first_sync"] = play["automatic"]
                play["synced"] += elapsed
            play["automatic"] += elapsed
        if play["heard"] < 10:
            cover = facts.pop("cover", None)
            play.update(facts)
            if play["heard"]+elapsed >= 10 and cover:
                self.rows.append((play, cover))
        play["heard"] += elapsed
        play.update(ended=time.time(), duration=duration or None, source=source, mode=mode)
        self.dirty = True

    def tick(self, now, playing, volume=None, brightness=None):
        """Write every half minute and when the music stops."""
        self.minute = self.minute or now
        if self.loads and (now-self.minute >= 60 or not playing):
            loads = sorted(self.loads.popleft() for _ in range(len(self.loads)))
            pick = [round(loads[int(share*(len(loads)-1))], 1) for share in (.5, .95, 1)]
            if self.heard >= 1:
                self.event("Minute", note=(round(self.heard, 1), len(loads), *pick, sum(v > LATE for v in loads),
                                           volume, brightness, temperature()))
            self.heard = 0.
            self.minute = now
        if not playing:
            self.minute = now
        if self.day != time.localtime().tm_yday:
            self.day, self.due = time.localtime().tm_yday, True
        if (self.dirty or self.events) and (now-self.saved >= 30 or self.dirty and not playing):
            self.saved = now
            self.flush()

    def flush(self):
        if time.monotonic() < self.retry:
            return
        try:
            if self.db is None:
                self.db = connect(self.path)
            with self.db:
                play = self.play
                if play and play["heard"] >= 3:
                    names = ("id",)+PLAY
                    values = [round(v, 2) if isinstance(v, float) else v for v in map(play.get, names)]
                    play["id"] = self.db.execute(
                        f"INSERT OR REPLACE INTO plays ({','.join(names)}) VALUES ({','.join('?'*len(names))})",
                        values).lastrowid
                while self.rows:
                    song, cover = self.rows.pop()
                    key = song["artist"], song["album"] or ""
                    if not self.db.execute("SELECT 1 FROM covers WHERE artist=? AND album=?", key).fetchone():
                        image = thumbnail(cover)
                        if image:
                            self.db.execute("INSERT INTO covers VALUES (?,?,?)", (*key, image))
                for _ in range(len(self.events)):
                    stamp, song, kind, value, extra, note = self.events.popleft()
                    head = round(stamp, 2), song and song["id"]
                    if kind == "Minute":
                        self.db.execute("INSERT INTO minutes VALUES (?,?,?,?,?,?,?,?,?,?,?)", head+note)
                    else:
                        self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (*head, kind, value, extra, note))
            self.dirty = False
            self.due = True
        except Exception as exc:    # a full card or a damaged file must not stop the show
            LOG.error("Statistik nicht gespeichert: %s", type(exc).__name__)
            self.db = None
            self.retry = time.monotonic()+60

    def report(self):
        """Quality of the last 50 songs and today's listening, both as short texts."""
        self.due = False
        if self.db is None:
            return "Noch keine Messung", "Noch nichts"
        last = "(SELECT * FROM plays WHERE automatic > 0 ORDER BY id DESC LIMIT 50)"
        n, total, synced, first, youtube = self.db.execute(
            f"SELECT count(*), sum(automatic), sum(synced), avg(first_sync),"
            f" sum(CASE WHEN source LIKE '%YouTube' THEN synced END) FROM {last}").fetchone()
        usage = "Noch keine Messung"
        if n:
            asked, found = self.db.execute("SELECT count(*), sum(note='YouTube') FROM events WHERE kind='Abruf'"
                                           f" AND play IN (SELECT id FROM {last})").fetchone()
            usage = (f"{n}/50 · Profil {synced/total:.0%} · erster Abgleich Ø "
                     f"{'–' if first is None else f'{first:.0f} s'} · YouTube {found or 0}/{asked} · "
                     f"inkl. Cache {(youtube or 0)/total:.0%} der Zeit")
        midnight = time.mktime(time.localtime()[:3]+(0,)*5+(-1,))
        rows = self.db.execute("SELECT heard, genre FROM plays WHERE started >= ?", (midnight,)).fetchall()
        genres = {}
        for heard, genre in rows:
            genres[genre_name(genre)] = genres.get(genre_name(genre), 0)+heard
        songs = sum(heard >= COUNTS for heard, _ in rows)
        today = (f"{span(sum(genres.values()))} · {songs} {'Song' if songs == 1 else 'Songs'} · "
                 f"meist {max(genres, key=genres.get)}") if songs else "Noch nichts"
        return usage, today
