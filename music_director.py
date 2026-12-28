"""One lighting output, optional album palette and verified song dynamics."""
from bisect import bisect_right
from collections import deque
from dataclasses import replace
import hashlib
import io
import json
import logging
import math
import os
import queue
import sqlite3
import threading
import time
import traceback

from PIL import Image, ImageOps
import numpy as np

from music_profile import (ROOT, RATE, SourceError, acquire, choruses, climax, compact, create, direction, entries, finer, locate, live_direction,
                           nearby, outline, picture_of, repeated_motif, song_key, store)
from room_show import BEAT_LEAD, approach, bounded, ease
from scores import SOFT, WAVE, cue_at, score_for
from show_journal import Journal

MODES = ("Original", "Live", "Automatisch")
FIELDS = {"usage": "Profilnutzung", "today": "Heute gehört", "output": "Aktive Lichtregie", "analysis": "Musikanalyse", "source": "Profilquelle",
          "sync": "Profilabgleich", "progress": "Profilabdeckung", "library": "Profilbibliothek",
          "section": "Lichtphase", "event": "Letztes Regieereignis", "runtime": "Analysedauer"}
LOG = logging.getLogger("music-director")


def volume_percent(text):
    """AirPlay reports -30 to 0 dB, and -144 when muted."""
    try:
        return round(100*bounded(1+float((text or "").split(",")[0])/30))
    except ValueError:
        return None


def without_grey(img):
    """Settle small colored areas on grey covers before the quantizer blends them into the greys:
    a strong accent sets the colors alone, a tiny logo is left out. Also returns the share a color
    needs to count, so that stray pixels do not become the second color of a small accent."""
    pixels = np.asarray(img).reshape(-1, 3)
    high = pixels.max(axis=1).astype(int)
    chroma = high - pixels.min(axis=1)
    colored = (high > 22) & (chroma >= np.maximum(10, .16*high))
    vivid = chroma >= 60
    # Muted colors that outweigh the strong ones belong to the cover, too.
    if colored.mean() >= .10 or vivid.sum() < colored.sum() / 2:
        return img, 0
    if vivid.mean() >= .025:
        return Image.fromarray(pixels[vivid][None]), .1
    return Image.fromarray(pixels[~vivid][None]), 0


def album_colors(data):
    if not data or len(data) > 2_000_000:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.width * img.height > 8_000_000:
                return None
            img.thumbnail((48, 48))
            img, least = without_grey(ImageOps.exif_transpose(img).convert("RGB"))
            colors = img.quantize(8).convert("RGB")
            swatches = sorted(colors.getcolors(), reverse=True)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    # Ignore tiny logos and compression noise on otherwise monochrome covers.
    colored = [(n, rgb) for n, rgb in swatches
               if max(rgb) > 22 and max(rgb)-min(rgb) >= max(10, .16*max(rgb))]
    threshold = .05 * colors.width * colors.height
    if sum(n for n, _ in colored) >= threshold:
        swatches = colored
    elif sum(n for n, rgb in swatches if max(rgb)-min(rgb) > 6) < threshold:
        return ((1., 1., 1.),)*4
    visible = [np.array(rgb, dtype=float) / max(rgb) for n, rgb in swatches
               if max(rgb) > 22 and n >= least*colors.width*colors.height]
    if not visible:
        return None
    base = visible[0]
    accent = max(visible, key=lambda x: np.linalg.norm(x-base))
    return (base, .7*base+.3*accent, accent, .75*accent+.25)


class Entry:
    """Draws the light together before a big entry known from the profile and opens it on the hit."""
    def __init__(self):
        self.hold = 0.
        self.start = None
        self.opened = self.last = -1e9

    def open(self, now):
        self.opened, self.hold, self.start = now, 0., None

    def apply(self, now, frame, moment, slack=.15):
        """Moment is the expected time and the strength of the next entry, or None. slack is how exact that is."""
        step, self.last = now-self.last, now
        if step > .5:
            self.hold = 0.
            self.start = None
        if not moment and not self.hold and now-self.opened > 5:
            return frame
        wanted = 0.
        if moment and now-self.opened > 5:
            at, _ = moment
            # One bar before the entry. Known later, the breath is shorter, and below 1.2 beats
            # there is none rather than a sudden dip.
            if self.start is None and 1.2*frame.period <= at-now < 4*frame.period:
                self.start = now
            if self.start is not None and now <= at+slack:
                wanted = ease((now-self.start)/(.8*max(.1, at-self.start)))
            # The profile announces the entry, the hit in the live music opens the room.
            hit = now >= at-slack and frame.kick >= .5 and frame.kick_age == 0
            if self.hold > .4 and (hit or now > at+slack):
                self.open(now)
        if not moment or now <= self.opened or now > moment[0]+slack:
            self.start = None
        if now > self.opened:
            self.hold = approach(self.hold, wanted, step, .05 if wanted > self.hold else .25)
            if self.hold < .005:
                self.hold = 0.
        # The same wave as for a drop found live, but only one of them.
        age = now-self.opened
        travel = age/min(1.35, max(.78, 2.15*frame.period))
        if travel < 1.35:
            return replace(frame, hold=self.hold, travel=travel, impact=bounded((1.35-travel)/.24),
                           peak=max(frame.peak, math.exp(-age/5)), accent=frame.accent or not age)
        return replace(frame, hold=self.hold, impact=frame.impact*(1-self.hold)) if self.hold else frame


class Handover:
    """Between two songs the light goes out in the old colors and opens again in those of the new cover."""
    POINT = .62         # the hold that leaves the middle of the rack at most
    CLOSE, OPEN = 2.5, 1.6

    def __init__(self):
        self.hold = self.level = 0.
        self.start = self.closed = self.track = self.before = None
        self.opened = self.last = -1e9

    def apply(self, now, frame, track, end, cover, music):
        """track is when the current song was announced, end when it is over, or None.
        cover: its cover is known. music: something can be heard."""
        away, self.last = now-self.last > .5, now
        if away or self.track is None:      # the music only just begins
            self.track, self.start, self.hold = track, None, 0.
        changed = track != self.track
        if self.start is None:
            if changed or end is not None and 0 < end-now <= self.CLOSE and now-self.opened > 5:
                # A skipped song closes quickly, a finished one within its last notes.
                self.start, self.level, self.before = now, self.hold, self.track
                self.closed = now + (.5 if changed else end-now)
        if self.start is not None:
            self.track = track
            self.hold = self.level + (self.POINT-self.level)*ease((now-self.start)/max(.1, self.closed-self.start))
            # Without a cover the light does not wait forever, and neither for a song that never came.
            due = cover or now-track > 2.5 if track != self.before else now-self.closed > 2
            if music and due and now >= self.closed:
                self.opened, self.start = now, None
        elif self.hold:
            self.hold = self.POINT*(1-ease((now-self.opened)/self.OPEN))
        if not self.hold:
            return frame
        return replace(frame, hold=max(frame.hold, self.hold), even=min(1., 2.5*self.hold/self.POINT), impact=frame.impact*(1-self.hold/self.POINT))


class Director:
    def __init__(self, controls):
        self.controls = controls
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.mode_file = ROOT / "mode"
        saved = self.mode_file.read_text().strip() if self.mode_file.exists() else ""
        self.mode = saved if saved in MODES else "Automatisch"
        self.meta = {}
        self.facts = {}
        self.journal = Journal(ROOT/"listening.sqlite")
        self.generation = 0
        self.clock = self.span = None
        self.client = None
        self.frames = queue.Queue(160)
        self.results = queue.Queue()
        self.pending = queue.Queue(1)
        self.style = None
        self.colors = None
        self.target = (0, 0, 1.)
        self.live_target = (0, 0, 1.)
        self.phase = (0, 0, "", False)
        self.shimmer = self.highlight = 0.
        self.gain = 1.
        self.entry = Entry()
        self.moment = (-1, 0, 0., 1.)
        self.handover = Handover()
        self.doubt = -1         # the song whose reported position does not fit the music
        self.passage = (-1, 0, 0, 0, 0.)
        self.chorus = self.reach = 0.
        self.place = (-1, 0, 0., None)      # song, valid until, when its first second played, its score
        self.parts = (-1, 0, 0., ())        # song, valid until, when its first second played, its outline
        self.part = None
        self.hush = self.dim = 0.
        self.wave = -1e9        # when the last wave of a score began
        self.state = {}
        self.last_event = "Start"
        self.active = False
        for worker in (self._run, self._fetch):
            threading.Thread(target=worker, daemon=True, name=worker.__name__).start()

    def connect(self, client):
        self.client = client
        self.base = self.controls.base
        self.music = self.base.removesuffix("/room")
        client.subscribe(self.base+"/version/set", qos=1)
        for field in ("artist", "title", "track_id", "album", "genre", "client_name", "volume", "core/astm", "ssnc/prgr", "ssnc/pffr", "ssnc/pfls", "ssnc/pend"):
            client.subscribe(self.music+"/"+field)
        for field, name in {"version": "Lichtregie-Version", **FIELDS}.items():
            uid = "shairport_room_"+field
            kind = "select" if field == "version" else "sensor"
            config = dict(name=name, unique_id=uid, default_entity_id=kind+"."+uid,
                          state_topic=self.base+"/"+field+"/state",
                          availability_topic=self.base+"/availability",
                          device={"identifiers":["shairport_visualizer"], "name":"Shairport Visualizer"})
            if kind == "select":
                config.update(options=MODES, command_topic=self.base+"/version/set")
            client.publish(f"homeassistant/{kind}/{uid}/config", json.dumps(config), retain=True)
        self.state.clear()
        self.publish("version", self.mode)

    def publish(self, field, value):
        if self.client and self.state.get(field) != value:
            self.client.publish(self.base+"/"+field+"/state", value, retain=True)
            self.state[field] = value

    def message(self, msg):
        if msg.topic == self.base+"/version/set":
            mode = msg.payload.decode(errors="ignore")
            if not msg.retain and mode in MODES:
                try:
                    self.mode_file.write_text(mode)
                except OSError:
                    LOG.exception("Version nicht gespeichert")
                self.mode = mode
                self.journal.event("Modus", note=mode)
                self.publish("version", mode)
            return
        if not msg.topic.startswith(self.music+"/"):
            return
        field = msg.topic[len(self.music)+1:]
        try:
            if field == "ssnc/pffr":        # first audio frame / the moment it plays in nanoseconds
                self.clock = tuple(map(int, msg.payload.split(b"/")))
            elif field == "ssnc/prgr":      # first / current / last audio frame of the song
                start, _, end = map(int, msg.payload.split(b"/"))
                self.span = start, (end-start) % 2**32
        except ValueError:
            pass
        if field in ("album", "genre", "client_name", "volume"):
            text = msg.payload[:240].decode(errors="replace").strip()
            self.facts = {**self.facts, field: None if text == "--" else text}
        elif field in ("artist", "title", "track_id", "core/astm"):
            value = (int.from_bytes(msg.payload, "big")/1000 if field == "core/astm" and len(msg.payload)==4
                     else msg.payload[:240].decode(errors="replace").strip())
            if field == "core/astm" and not isinstance(value, float):
                return
            if self.meta.get(field) != value:
                self.anchor = None
                self.meta = {**self.meta, field:value}
                self.generation += 1
        elif not msg.retain and field in ("ssnc/pfls", "ssnc/pend"):
            self.clock = None       # the next first frame starts a new clock
            self.generation += 1
            self.anchor = None
        elif not msg.retain and field == "ssnc/prgr":
            try:
                start, current, end = map(int, msg.payload.split(b"/"))
                duration = self.meta.get("core/astm", 0)
                length = (end-start) % 2**32
                if length and duration:
                    pos = duration*((current-start) % 2**32)/length
                    now = time.monotonic()
                    if getattr(self, "anchor", None):
                        stamp, old = self.anchor
                        if abs(pos-old-(now-stamp)) > 2:
                            self.generation += 1
                    self.anchor = (now, pos)
            except ValueError:
                pass

    def reported(self, now, duration):
        """Position in the song according to AirPlay in seconds, or None. Always confirm it by ear."""
        if not self.clock or not self.span or not self.span[1] or not duration:
            return None
        frame, moment = self.clock
        start, length = self.span
        passed = (start-frame + 2**31) % 2**32 - 2**31
        position = now - moment/1e9 - passed*duration/length
        return position if 0 <= position <= duration else None

    def cue(self, now):
        """What the score of this song asks for, or None."""
        generation, until, zero, score = self.place
        if score is None or self.mode != "Automatisch" or generation != self.generation or now > until:
            return None
        return cue_at(score, now-zero)

    def pattern(self, now):
        """The pattern for this part of the song according to its outline, or None."""
        generation, until, zero, parts = self.parts
        if not parts or self.mode != "Automatisch" or generation != self.generation or now > until:
            return None
        index = bisect_right(parts, (now-zero)*RATE, key=lambda part: part[0]) - 1
        return parts[max(0, index)][1]

    def apply(self, now, frame, features):
        self.active = frame is not None
        try:
            self.frames.put_nowait((self.generation, now, features.get("bins") if features else None))
        except queue.Full:
            pass
        if frame is None or self.mode == "Original":
            self.colors = None
            self.gain = 1.
            self.shimmer = self.highlight = self.chorus = self.hush = self.dim = 0.
            self.part = None
            return frame
        # The light starts its waves as early as its beats.
        cue = self.cue(now+BEAT_LEAD)
        generation, until, gain = self.target
        if self.mode == "Live" or generation != self.generation or until < now:
            generation, until, gain = self.live_target
            if generation != self.generation or until < now:
                gain = 1.
        if cue:
            gain = cue.part.light or .8
        self.gain += (gain-self.gain)*.035
        generation, at, strength, after = self.moment
        known = self.mode == "Automatisch" and generation == self.generation and features is not None
        slack, dim = .15, 0.
        if cue:
            known, slack = cue.ahead is not None, 0.
            if known:
                part, seconds = cue.ahead
                at = now+seconds
                if part.start == WAVE:      # no breath, the light only steps back for two beats
                    known, dim = False, .8*ease((2-seconds/cue.period)/1.6)
            # The part itself opens the light, however unevenly the frames arrive.
            if cue.part.start != SOFT and self.part not in (None, cue.part) and now-self.entry.opened > 2:
                self.entry.open(now)
                if cue.part.start == WAVE:
                    self.wave = now
                at, strength, after = now, .5 if cue.part.start == WAVE else 1., cue.part.light
        frame = self.entry.apply(now, frame, (at, strength) if known else None, slack)
        # On the beat the wave brings the light back, from the middle of the rack to the far ends of the room.
        if cue or self.dim:
            front = .25 + 1.2*(now-self.wave)/(1.6*frame.period)
            if front >= 1.25:
                front = -1.
                self.dim = approach(self.dim, dim, .025, .05) if dim or self.dim > .01 else 0.
            if self.dim:
                frame = replace(frame, dim=self.dim, front=front)
        if self.entry.opened == now:
            self.gain = max(self.gain, after)    # open at full strength instead of fading up
            self.journal.event("Einsatz", round(now-at, 3), round(strength, 2), "Partitur" if cue else "Zeit" if now > at+.15 else "Schlag")
        palette = self.style if self.controls.cover_at+1 >= self.controls.track_at else None
        if self.colors is None:
            self.colors = np.array(frame.colors, dtype=float)
        duration = self.meta.get("core/astm", 0)
        told = self.reported(now, duration)
        # Titles and an empty cover may flicker for a moment when the song changes.
        cover = palette is not None and now-self.controls.track_at >= .3
        end = now+duration-told if told and self.doubt != self.generation else None
        frame = self.handover.apply(now, frame, self.controls.track_at, end, cover, features is not None)
        # Keep fading even if the new cover arrives after the track metadata.
        desired = np.asarray(frame.colors if palette is None else palette)
        if palette is not None:
            desired = desired[0] + (desired-desired[0])*self.gain
        if self.handover.start is None:     # the light still goes out in the old colors
            fresh = palette is not None and now-self.handover.opened < .5
            self.colors += (.2 if fresh else .015)*(desired-self.colors)
        gen, deadline, phase, motif = self.phase
        if gen != self.generation or deadline < now:
            phase, motif = "", False
        # Bring out the existing shimmer and beat accents without creating flashes.
        self.shimmer += .06*((.55 if phase == "Aufbau" else 0.)-self.shimmer)
        peak = .55 if phase in ("Akzent", "Höhepunkt") else 0.
        if self.mode == "Automatisch" and (motif or phase == "Höhepunkt"):
            peak = max(peak, .70)
        if cue:
            peak = .70 if cue.part.chorus else .55 if cue.part.light == 1 else 0.
        self.highlight += .06*(peak-self.highlight)
        generation, until, start, end, reach = self.passage
        chorus = self.mode == "Automatisch" and generation == self.generation and now < until and start <= now < end
        if cue:
            chorus, reach, end, start = cue.part.chorus > 0, cue.part.chorus, 0, 0
        if chorus and self.chorus < .01:
            self.reach = reach
            self.journal.event("Refrain", round(reach, 2), round(end-start) or None)
        elif chorus:
            self.reach += .05*(reach-self.reach)
        self.chorus += (.2 if chorus else .04)*(chorus-self.chorus)
        if self.chorus < .005:
            self.chorus = 0.
        # Where the music stops, one glow stays in the middle of the rack.
        self.hush = max(0., min(1., self.hush + (.04 if cue and not cue.part.light else -.04)))
        if self.entry.opened == now:
            self.hush = 0.
        if self.hush:
            frame = replace(frame, hold=max(frame.hold, Handover.POINT*ease(self.hush)), glow=max(frame.glow, .7*self.hush))
        self.part = cue.part if cue else None
        return replace(frame, build=max(frame.build, self.shimmer), peak=max(frame.peak, self.highlight),
                       chorus=self.chorus, reach=self.reach,
                       colors=tuple(map(tuple, self.colors.tolist())),
                       master=frame.master*self.gain, drive=frame.drive*self.gain)

    def song_facts(self):
        """What the journal keeps about a song besides its name."""
        facts = dict(album=self.facts.get("album"), genre=self.facts.get("genre"), device=self.facts.get("client_name"))
        if self.style is not None and self.controls.cover_at+1 >= self.controls.track_at:
            facts["cover"] = getattr(self.controls, "cover", None)
            if self.colors is not None:
                facts["colors"] = " ".join("#%02x%02x%02x" % tuple(round(255*bounded(v)) for v in color)
                                           for color in self.colors)
        return facts

    def _fetch(self):
        while True:
            gen, key, artist, title, duration = self.pending.get()
            if gen != self.generation:
                continue
            if self.mode != "Automatisch" or not self.active:
                self.results.put((gen, None, "Pausiert"))
                continue
            try:
                result = acquire(key, artist, title, duration, os.getenv("ROOM_YOUTUBE","0") == "1")
                self.results.put((gen, result, "Kein Treffer"))
            except SourceError as exc:
                self.results.put((gen, None, str(exc)))
            except Exception as exc:
                self.results.put((gen, None, "Quelle fehlgeschlagen: "+type(exc).__name__))

    def _run(self):
        while True:
            try:
                with sqlite3.connect(ROOT/"profiles.sqlite") as db:
                    create(db)
                    self.loop(db)
            except Exception:
                LOG.exception("Regiefehler, Live bleibt aktiv")
                self.journal.event("Störung", note="Regie: "+traceback.format_exc()[-300:])
                self.target = (0, 0, 1.)
                self.publish("analysis", "Fehler – Live")
                time.sleep(3)

    def loop(self, db):
        journal = self.journal
        generation = -1
        last_report = last_signal = last_tick = 0
        count = db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
        while True:
            try:
                gen, now, bins = self.frames.get(timeout=.5)
            except queue.Empty:
                gen, now, bins = self.generation, time.monotonic(), None
            if gen != self.generation:
                continue
            if gen != generation:
                generation = gen
                levels = deque(maxlen=90)
                chunk = []
                requested = False
                motif = False
                history = deque(maxlen=323)
                learned = []
                meta = self.meta
                title, artist = meta.get("title",""), meta.get("artist","")
                duration = meta.get("core/astm",0)
                identity = [meta.get("track_id",""), artist, title, round(duration)]
                key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                profile = picture = arc = position = None
                refrains, parts, home = [], [], key
                score, zeros = None, deque(maxlen=7)
                loaded = verified = False
                analysis, source, runtime = "Wartet", "Stream", "–"
                last_match = last_signal = 0
                saved = 0
                previous_hit = None
                trusted = None
                settled = False
                elsewhere, jumps = None, 0
                start = now
                self.target = (gen, 0, 1.)
            if bins:
                if last_signal and now-last_signal > 2:
                    # Silence between two songs keeps the clock. After a pause AirPlay sends a new one.
                    if now-last_signal > 10 and self.clock and self.clock[1]/1e9 < last_signal:
                        self.clock = None
                    history.clear()
                    levels.clear()
                    chunk.clear()
                    learned = []
                    saved = 0
                    position = previous_hit = trusted = None
                    settled = False
                    self.target = (gen, 0, 1.)
                last_signal = now
            if last_tick and now-last_tick > .2:
                history.clear()
                levels.clear()
                chunk.clear()
                learned = []
                saved = 0
                position = previous_hit = trusted = None
                settled = False
                self.target = (gen, 0, 1.)
            last_tick = now
            if last_signal and now-last_signal <= 2:
                history.append(bins or [0.]*16)
                chunk.append(sum(bins)/len(bins) if bins else 0.)
                if len(learned) < 36000:
                    learned.append(bins or [0.]*16)
            if now-last_report < .5:
                continue
            elapsed = min(.6, now-last_report) if last_report else 0.
            last_report = now
            playing = bool(last_signal and now-last_signal <= 2)
            if chunk:
                levels.append(sum(chunk)/len(chunk))
                chunk.clear()
            live_gain, live_phase = live_direction(list(levels))
            self.live_target = (gen, now+1., live_gain) if playing else (gen, 0, 1.)
            if playing and not loaded and title and artist and now-start >= 1:
                loaded = True
                score = score_for(artist, title, duration)
                print(f"Regieprofil {key[:10]}: Start, Länge {duration:.1f} s", flush=True)
                # A complete profile wins over a fragment, whichever key it is stored under.
                row = db.execute("""SELECT source,profiles.data,id FROM profiles LEFT JOIN pictures USING (id)
                    WHERE id IN (?,?) ORDER BY pictures.id IS NULL, source='Teilprofil', id=? DESC LIMIT 1""",
                    (key, song_key(artist, title, duration), key)).fetchone()
                if row:
                    home = row[2]
                    profile = np.frombuffer(row[1],dtype="<f4").reshape(-1,4)
                    source = "Cache · "+row[0]
                    picture = picture_of(db, row[2], profile)
                    arc, moments, top = direction(profile), entries(profile), climax(profile)
                    refrains = choruses(profile, picture)
                    parts = [] if row[0] == "Teilprofil" else outline(profile, refrains)
                    verified = True
                    analysis = "Abgleich"
                else:
                    analysis = "Lernt"
            automatic = self.active and self.mode == "Automatisch"
            if playing and loaded and automatic and not requested and (
                    profile is None or picture is None):
                requested = True
                if self.pending.full():
                    try:
                        self.pending.get_nowait()
                    except queue.Empty:
                        pass
                self.pending.put_nowait((gen,key,artist,title,duration))
                if profile is None:
                    analysis = "Suche und Analyse"
            while not self.results.empty():
                job, result, status = self.results.get()
                if job != gen:
                    continue
                if status != "Pausiert":
                    journal.event("Abruf", result and round(result[2], 1), note=result[1] if result else status)
                if result is None:
                    if status == "Pausiert":
                        requested = False
                    analysis = status+" · lernt"
                elif profile is not None and result[0].shape == profile.shape and np.allclose(result[0], profile, atol=.01):
                    # The known recording, only its picture is new.
                    picture = result[3]
                    refrains = choruses(profile, picture)
                    parts = outline(profile, refrains)
                    store(db, home, result[1], profile, picture)
                    db.commit()
                else:
                    profile, source, seconds, picture = result
                    runtime = f"{seconds:.1f} s"
                    print(f"Regieprofil {key[:10]}: {source}, Abruf und Analyse {runtime}", flush=True)
                    arc, moments, top = direction(profile), entries(profile), climax(profile)
                    refrains = choruses(profile, picture)
                    parts = outline(profile, refrains)
                    position = previous_hit = trusted = None
                    settled = False
                    verified = False
                    analysis = "Abgleich"
            # A repeating chorus can look like a different verse after a dropout.
            # Use the clock only to doubt jumps, never to drive the lights.
            expected = trusted[1] + (now-trusted[0])*RATE if trusted and now-trusted[0] <= 10 else None
            told = self.reported(now, duration)
            guess = expected if expected is not None else told*RATE if told is not None else None
            full = len(history) == history.maxlen
            if playing and profile is not None and now-last_match >= 1 and (
                    full or guess is not None and len(history) >= 163):
                hit = locate(profile, history, expected if settled else None) if full else None
                if settled:
                    if expected is not None and hit is not None and abs(hit-expected) > 4:
                        hit = None
                    # AirPlay does not report every seek. Another place that is heard three times in a row wins.
                    other = locate(profile, history) if hit is None and expected is not None and full else None
                    jumps = (jumps+1 if other is not None and elsewhere is not None
                             and abs(other-elsewhere-(now-last_match)*RATE) <= 3 else 0)
                    if jumps >= 2:
                        hit, previous_hit = other, elsewhere
                    elsewhere = other
                elif guess is not None:
                    # The reported position is only a guess until a search of the whole song agrees.
                    near = nearby(profile, history, round(guess))
                    agreed = hit is not None and near is not None and abs(hit-near) <= 4
                    hit = near if hit is None else hit if near is None or agreed else None
                consistent = (hit is not None and previous_hit is not None and
                              abs(hit - previous_hit - (now-last_match)*RATE) <= 3)
                previous_hit, last_match = hit, now
                if not consistent:
                    if position is not None:
                        cause = "kein eindeutiger Treffer" if hit is None else "Positionssprung"
                        print(f"Regieprofil {key[:10]}: {cause} nach {position/RATE:.1f} s", flush=True)
                        journal.event("Verloren", position/RATE, note=cause)
                    position = None
                    self.target = (gen, 0, 1.)
                else:
                    if position is None:
                        # Seconds until found, and how far AirPlay's own position is off.
                        journal.event("Gefunden", round(now-start, 1), None if told is None else round(told-hit/RATE, 2))
                    position = hit
                    trusted = (now, hit)
                    self.parts = (gen, now+15, now-(hit+.9)/RATE, parts)
                    if score and source != "Cache · Teilprofil":
                        zero = now-finer(profile, history, hit)
                        if zeros and abs(zero-zeros[-1]) > .3:
                            zeros.clear()
                        zeros.append(zero)
                        # The beat goes on through silence. A pause or a jump starts a new generation.
                        self.place = (gen, now+15, float(np.median(zeros)), score)
                    settled = settled or guess is None or agreed
                    # Let the live mix take over near either edge or after a late entry.
                    edge = min(now-start, (len(arc)-1-hit)/RATE, hit/RATE)
                    weight = min(1., max(0., (edge-2)/10))
                    if told is not None and abs(told-hit/RATE) > 2.5:
                        self.doubt = gen
                    number = next((i for i, (_, end) in enumerate(refrains) if hit < end), None)
                    if number is None:
                        self.passage = (gen, 0, 0, 0, 0.)
                    else:
                        begin, end = (now+(i-hit-.9)/RATE for i in refrains[number])
                        # Each return opens farther, the last one fills the room.
                        reach = .5+.65*number/(len(refrains)-1) if len(refrains) > 1 else .8
                        self.passage = (gen, now+3, begin, end, reach)
                    chorus = number is not None and refrains[number][0] <= hit
                    motif = chorus if refrains else repeated_motif(profile, hit)
                    profile_gain = min(1., float(arc[hit]) + (.08 if motif else 0.))
                    gain = live_gain + weight*(profile_gain-live_gain)
                    self.target = (gen, now+1.6, gain)
                    ahead = next(((i, s) for i, s in moments if hit-3 < i < hit+60), None)
                    if ahead:
                        # The matched tenth of a second has just ended, so the hit is that much closer.
                        self.moment = (gen, now+(ahead[0]-hit-.9)/RATE, ahead[1], float(arc[min(ahead[0]+10, len(arc)-1)]))
                    if not verified and full:
                        store(db, key, source, profile, picture)
                        db.commit()
                        count = db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
                        verified = True
                    analysis = "Profil bereit"
            save_due = len(learned)-saved >= 200 or (not playing and saved < len(learned))
            if loaded and (not verified or "Teilprofil" in source) and len(learned) >= 800 and save_due:
                saved = len(learned)
                data = compact(learned).astype("<f4").tobytes()
                kind = "Stream" if duration and abs(len(learned)/40-duration)<3 else "Teilprofil"
                db.execute("""INSERT INTO profiles VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET
                    source=excluded.source,data=excluded.data WHERE profiles.source='Teilprofil'
                    AND length(profiles.data)<length(excluded.data)""",(key,kind,data))
                db.commit()
                count = db.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
            locked = position is not None and now <= self.target[1] and playing
            using_profile = automatic and locked and weight > 0
            if using_profile:
                # The last 45 seconds only know the loudest part so far, the profile knows the whole song.
                peak = top[min(position, len(top)-1)]
                live_phase = "Höhepunkt" if peak else "Bewegung" if live_phase == "Höhepunkt" else live_phase
            self.phase = (gen, now+1., live_phase, bool(locked and motif and weight > 0))
            if playing:
                journal.listen(now, elapsed, meta.get("artist"), meta.get("title"), duration, told, automatic,
                               using_profile, source, self.mode if self.active else "Aus", self.song_facts())
            journal.tick(now, playing, volume_percent(self.facts.get("volume")),
                         getattr(self.controls, "brightness", None))
            if journal.due or "usage" not in self.state:
                for field, value in zip(("usage", "today"), journal.report()):
                    self.publish(field, value)
            output = ("Aus" if not self.active else "Original" if self.mode=="Original" else
                      "Profilregie" if using_profile else "Live mit Albumstil" if self.style is not None else "Live")
            status = analysis if playing else "Wartet"
            if playing and not loaded:
                status = "Warte auf Titel"
            elif playing and not locked and analysis == "Profil bereit":
                status = "Abgleich"
            section = live_phase if playing and self.active and self.mode != "Original" else "–"
            if locked and automatic:
                future = arc[min(position+20, len(arc)-1)]
                if future-arc[position] > .16:
                    section = "Aufbau"
                elif arc[position]-future > .16:
                    section = "Rücknahme"
                else:
                    section = "Ruhig" if arc[position] < .67 else "Bewegung"
                if motif:
                    section = "Wiederkehrendes Motiv"
                if top[min(position, len(top)-1)]:
                    section = "Höhepunkt"
                if weight < 1:
                    section = "Übergang"
                if refrains and motif:
                    section = f"Refrain {number+1} von {len(refrains)}"
            if playing and automatic and self.part:
                section = self.part.name
            sync = f"Synchron · {position/RATE:.1f} s" if locked else "Nicht bestätigt"
            seconds = max(len(profile)/RATE if verified else 0, len(learned)/40)
            progress = f"{seconds:.0f} s" + (f" / {duration:.0f} s" if duration else "")
            event = f"{self.mode} · {output} · {status}"
            if event != self.last_event:
                print("Regie:",event,flush=True)
                self.last_event = event
                self.publish("event",time.strftime("%H:%M:%S ")+event)
            for field,value in dict(section=section,output=output,analysis=status,source=source,sync=sync,
                                    progress=progress,library=str(count),runtime=runtime).items():
                self.publish(field,value)
