"""Offline acquisition and compact profiles. No network or decoding on the render thread."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unicodedata
import zlib

import numpy as np

ROOT = Path(os.environ.get("ROOM_PROFILE_DIR", "~/.local/share/shairport-director")).expanduser()
BIN = ROOT / "venv/bin"
RATE = 10
PICTURE_RATE = 5
TONES = 88          # semitones from 65 Hz to 10 kHz


def norm(text):
    return " ".join(re.findall(r"\w+", text.casefold()))


def song_key(artist, title, duration):
    """Finds a prepared profile without Apple's track ID, which is unknown before the first play."""
    return hashlib.sha256(json.dumps([norm(artist), norm(title), round(duration)]).encode()).hexdigest()


def plain(text):
    """For comparing with YouTube, where accents are often missing."""
    return norm("".join(c for c in unicodedata.normalize("NFKD", re.sub("œ", "oe", text, flags=re.I)) if not unicodedata.combining(c)))


# Apple's additions that do not name another recording.
EXTRA = re.compile(r"[\[(]\s*(?:(?:from the |musik aus |the official |(?:\d{4} )?remaster)[^\])]*"
                   r"|single(?: version)?\s*)[\])]", re.I)
# Words on YouTube that do not name another recording either.
FILLER = re.compile(r"\b(?:official audio|official lyric video|lyrics|audio|feat|ft|featuring|x)\b")


def credits(artist, title):
    # Apple often puts guests in the title, YouTube next to the main artist.
    feature = re.compile(r"[\[(]\s*(?:feat(?:uring)?|ft)\.?\s+([^\])]+)[\])]", re.I)
    guests = feature.findall(title)
    title = feature.sub(" ", title)
    return plain(EXTRA.sub(" ", title)) or plain(title), [plain(name) for name in [artist, *guests]]


def candidate(rows, artist, title, duration):
    title, names = credits(artist, title)
    if not names[0] or not title:
        return None
    people = [plain(name) for name in re.split(r"\s+(?:&|x)\s+|,\s+", artist)]
    versions = {"cover", "live", "remix", "sped", "slowed", "karaoke", "instrumental",
                "acoustic", "nightcore", "8d", "mashup", "reverb"}
    alone = FILLER.sub(" ", title).split()
    wanted = sorted(FILLER.sub(" ", " ".join([*names, title])).split())
    matches = []
    for row in rows:
        name = plain(EXTRA.sub(" ", row.get("title") or ""))
        channel = plain(row.get("channel") or "")
        seconds = row.get("duration") or 0
        if not (20 <= seconds <= 900) or (duration and abs(seconds-duration) > 3):
            continue
        if not re.fullmatch(r"[\w-]{11}", row.get("id") or "", re.ASCII):
            continue
        if f" {title} " not in f" {name} ":
            continue
        if (set(name.split()) & versions) != (set(title.split()) & versions):
            continue
        if any(tag in name and tag not in title for tag in
               ("making of", "behind the scenes", "reaction", "tutorial", "interview")):
            continue
        clean = FILLER.sub(" ", name).split()
        exact = bool(duration) and abs(seconds-duration) <= 1.5
        owner = channel.removesuffix(" topic").removesuffix(" official").removesuffix("vevo").strip()
        artist_channel = owner in (names[0], *people)
        if artist_channel:
            unnamed = [who for who in [*people, *names[1:]] if who != owner and f" {who} " not in f" {name} "]
            # An artist's own upload may leave out the others, but then nothing else may differ.
            if unnamed and not (exact and clean == alone):
                continue
        elif not exact or sorted(clean) != wanted:
            # Require all words including guests, without unrelated additions.
            continue
        score = (4 if "topic" in channel.split() else 0) + (3 if "audio" in name else 0)
        score -= 2 if "video" in name.split() else 0
        matches.append((artist_channel, score, -abs(seconds-duration) if duration else 0, row["id"]))
    return max(matches)[-1] if matches else None


class SourceError(RuntimeError):
    """Only sanitized diagnostics may be passed to MQTT and the journal."""


def run_source(stage, command, timeout):
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        try:
            return subprocess.run(command, capture_output=True, check=True,
                                  timeout=max(1, deadline-time.monotonic())).stdout
        except subprocess.TimeoutExpired:
            raise SourceError(f"{stage}: Zeitlimit") from None
        except FileNotFoundError:
            raise SourceError(f"{stage}: yt-dlp fehlt") from None
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode(errors="replace").lower()
            http = re.search(r"http error (\d{3})", detail)
            reason = f"Exit {exc.returncode}"
            retry = False
            if http:
                reason = "HTTP " + http[1]
                retry = http[1] in ("500", "502", "503", "504")
            elif any(s in detail for s in ("timed out", "connection reset", "temporary failure", "remote end closed")):
                reason = "Netzwerkfehler"
                retry = True
            elif "requested format" in detail:
                reason = "Audioformat fehlt"
            elif "not a bot" in detail:
                reason = "YouTube-Bot-Prüfung"
            elif "sign in" in detail:
                reason = "Anmeldung erforderlich"
            elif "unavailable" in detail:
                reason = "Nicht verfügbar"
            if attempt or not retry or deadline-time.monotonic() < 5:
                raise SourceError(f"{stage}: {reason}") from None
            print(f"Regiequelle {stage}: {reason}, zweiter Versuch", flush=True)
            time.sleep(1)


def youtube(artist, title, duration, directory):
    base = [str(BIN / "yt-dlp"), "--ignore-config", "--no-playlist", "--no-warnings",
            "--socket-timeout", "6", "--retries", "1", "--extractor-retries", "1",
            "--js-runtimes", "node"]
    song, names = credits(artist, title)
    for query in (f"{artist} {title} official audio", f"{names[0]} {song} topic", f"{artist} {title}"):
        rows = run_source("Suche", base + ["--flat-playlist", "-j", f"ytsearch12:{query}"], 20)
        try:
            video = candidate([json.loads(line) for line in rows.splitlines()], artist, title, duration)
        except (ValueError, TypeError, AttributeError):
            raise SourceError("Suche: Ungültige Antwort") from None
        if video:
            break
    else:
        return None
    target = directory / "audio"
    # Anonymous default clients are often bot-checked. The embedded player still
    # answers then, but only with muxed video, so take its smallest stream.
    run_source("Download", base + ["--quiet", "--max-filesize", "40M",
               "--extractor-args", "youtube:player_client=default,web_embedded",
               "-f", "bestaudio/worst", "-o", str(target),
               "https://www.youtube.com/watch?v=" + video], 50)
    if not target.is_file() or not target.stat().st_size:
        raise SourceError("Download: Keine Audiodaten")
    return target


def envelope(bins):
    rises = np.maximum(0, np.diff(bins, axis=0, prepend=bins[:1]))
    return np.stack([rises[:, :4].mean(1), rises[:, 4:10].mean(1), rises[:, 10:].mean(1)], axis=1)


def tone_filter(window):
    """Weights that turn a spectrum into semitones."""
    pitch = 12*np.log2(np.maximum(np.arange(window//2+1)*24000/window, 1e-3)/65.406)
    # Deep semitones are narrower than one line of the spectrum.
    width = np.maximum(1, 2*np.gradient(pitch))
    weights = np.maximum(0, 1-np.abs(pitch-np.arange(TONES)[:, None])/width)
    return (weights/weights.sum(axis=1, keepdims=True)).T.astype("f")


def decode(path):
    """The profile for finding the position, and the picture: loudness of every semitone, 5 times a second."""
    ffmpeg = os.environ.get("ROOM_FFMPEG") or next(
        (str(p) for p in ROOT.glob("venv/lib/python*/site-packages/imageio_ffmpeg/binaries/ffmpeg-*")
         if os.access(p, os.X_OK)), "ffmpeg")
    edges = (np.geomspace(60, 5900, 17) * 1024 / 24000).astype(int)
    chunks, rows = [], []
    window, hop = 8192, 24000//PICTURE_RATE
    tones, shade = tone_filter(window), np.hanning(window).astype("f")
    # Each row of the picture looks at the middle of its fifth of a second.
    rest = np.zeros((window-hop)//2, dtype="f")

    def paint(samples):
        count = (len(samples)-window)//hop+1
        if count > 0:
            frames = np.lib.stride_tricks.sliding_window_view(samples, window)[::hop][:count]
            power = np.abs(np.fft.rfft(frames*shade))**2 @ tones
            # Half decibels, 255 is a loud single tone.
            rows.append(np.clip(20*np.log10(power+1e-9)+110, 0, 255).astype(np.uint8))
        return samples[max(0, count)*hop:]

    with subprocess.Popen([ffmpeg, "-nostdin", "-v", "error", "-threads", "1", "-i", str(path),
                           "-t", "901", "-ac", "1", "-ar", "24000", "-f", "f32le", "-"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        while data := proc.stdout.read(600 * 4 * 200):
            samples = np.frombuffer(data[:len(data)//4*4], dtype="<f4")
            frames = samples[:len(samples)//600*600].reshape(-1, 600)
            fft = np.abs(np.fft.rfft(frames * np.hanning(600), n=1024))
            chunks.append(np.log1p(np.add.reduceat(fft, edges, axis=1)[:, :16]))
            rest = paint(np.r_[rest, samples])
    if proc.returncode or not chunks:
        raise ValueError("Audioformat")
    bins = np.vstack(chunks).astype("f")
    if not 800 <= len(bins) <= 36000:
        raise ValueError("Länge")
    profile = compact(bins)
    paint(np.r_[rest, np.zeros(2*window, dtype="f")])
    return profile, np.vstack(rows)[:(len(profile)+1)//2]


def compact(bins):
    bins = np.asarray(bins, dtype="f")[:len(bins)//4*4]
    return np.column_stack((envelope(bins).reshape(-1, 4, 3).sum(1),
                            bins.mean(1).reshape(-1, 4).mean(1)))


def _scored_match(profile, sample, expected=None):
    """Match eight seconds, rejecting silence and ambiguous repeated passages."""
    if len(sample) < 80 or len(profile) < len(sample):
        return None
    # Rolling sums avoid materialising every overlapping 8 s window on the Pi.
    n = len(sample)
    scores = np.zeros(len(profile)-n+1)
    # Include the volume contour so similar drum grooves alone cannot win.
    for signal, query in zip(profile.T, sample.T):
        signal = signal.astype(float)
        query = query.astype(float)
        query -= query.mean()
        sums = np.r_[0., signal.cumsum()]
        squares = np.r_[0., (signal*signal).cumsum()]
        variance = squares[n:] - squares[:-n] - (sums[n:]-sums[:-n])**2/n
        norm = np.sqrt(np.maximum(0, variance))*np.linalg.norm(query)
        scores += np.correlate(signal, query) / np.maximum(norm, 1e-8)
    scores /= 4
    # After two independent matches, allow a recurring chorus at its expected
    # position. Never follow the clock alone if the audio no longer agrees.
    if expected is not None:
        start = round(expected) - len(sample) + 1
        lo, hi = max(0, start-2), min(len(scores), start+3)
        if lo < hi:
            local = lo + int(scores[lo:hi].argmax())
            if scores[local] >= 0.26 and scores[local] >= scores.max() - 0.07:
                return local + len(sample) - 1, scores[local]
    best = int(scores.argmax())
    score = scores[best]
    scores[max(0, best-5):best+6] = -1
    if score < 0.35 or score - scores.max() < 0.06:
        return None
    return best + len(sample) - 1, score


def match(profile, sample, expected=None):
    result = _scored_match(profile, sample, expected)
    return result[0] if result else None


def locate(profile, history, expected=None):
    """Check all four 25 ms alignments of the 10 Hz reference."""
    frames = np.asarray(history, dtype="f")
    if len(frames) < 322:
        return None
    hits = []
    for end in range(len(frames), max(319, len(frames)-4), -1):
        sample = compact(frames[end-320:end])
        hit = _scored_match(profile, sample, expected)
        if hit and (expected is None or abs(hit[0]-expected) <= 4):
            hits.append((hit, sample))
    if not hits:
        return None
    current, latest = max(hits, key=lambda pair: pair[0][1])
    if any(abs(hit[0]-current[0]) > 2 and current[1]-hit[1] < .1 for hit, _ in hits):
        return None
    # An old song can still dominate the 8 s window after a crossfade.
    # Require evidence from the last two seconds before using its dynamics.
    end = current[0] + 1
    a = latest[-20:, :3]
    b = profile[end-20:end, :3]
    a = a - a.mean(axis=0)
    b = b - b.mean(axis=0)
    norm = np.linalg.norm(a) * np.linalg.norm(b)
    # For a weak first lock require a distinct recent volume contour as well.
    weak = expected is None and current[1] < .45
    minimum = .04 if current[1] >= .60 else .20
    if not weak and norm >= 1e-8 and (a*b).sum() >= minimum*norm:
        return current[0]
    # Quiet sustained vocals can have few transients but a clear volume contour.
    live = latest[-30:, 3]
    ref = profile[end-30:end, 3]
    live = live - live.mean()
    ref = ref - ref.mean()
    norm = np.linalg.norm(live) * np.linalg.norm(ref)
    if norm >= 1e-8 and live @ ref >= (.65 if weak else .45)*norm:
        return current[0]
    return None


def finer(profile, history, hit):
    """The second of the song the last frame belongs to, more precise than one step of the profile."""
    frames = np.asarray(history, dtype="f")
    size = min(320, (len(frames)-3)//4*4)
    n = size//4
    scores = {}
    for late in range(4):       # frames since the step ended
        end = len(frames)-late
        sample = compact(frames[end-size:end])
        sample = sample-sample.mean(axis=0)
        for step in range(max(n-1, hit-1), min(len(profile), hit+2)):
            part = profile[step-n+1:step+1]
            part = part-part.mean(axis=0)
            norms = np.linalg.norm(part, axis=0)*np.linalg.norm(sample, axis=0)
            scores[4*step+3+late] = float(((part*sample).sum(axis=0)/np.maximum(norms, 1e-8)).mean())
    if not scores:
        return (4*hit+3)/40
    best = max(scores, key=scores.get)
    left, right = scores.get(best-1), scores.get(best+1)
    bend = 0. if left is None or right is None else left-2*scores[best]+right
    return (best + (.5*(left-right)/bend if bend < -1e-9 else 0.))/40


def nearby(profile, history, guess, reach=30):
    """Confirm a position AirPlay reports: four seconds are enough when only its surroundings compete."""
    frames = np.asarray(history, dtype="f")
    size = min(320, (len(frames)-3)//4*4)
    if size < 160:
        return None
    n = size//4
    low, high = max(0, guess-reach-n+1), min(len(profile), guess+reach+1)
    if high-low < n+4:
        return None
    windows = np.lib.stride_tricks.sliding_window_view(profile[low:high].astype(float), n, axis=0)
    windows = windows - windows.mean(axis=2, keepdims=True)
    norms = np.linalg.norm(windows, axis=2)
    found, best = None, 0.
    for end in range(len(frames), len(frames)-4, -1):
        sample = compact(frames[end-size:end])
        sample = (sample-sample.mean(axis=0)).T
        scores = ((windows*sample).sum(axis=2) /
                  np.maximum(norms*np.linalg.norm(sample, axis=1), 1e-8)).mean(axis=1)
        place = int(scores.argmax())
        score = scores[place]
        scores[max(0, place-3):place+4] = -1
        if score > best:
            best = score
            found = low+place+n-1 if score >= .5 and score-scores.max() >= .1 else None
    return found


def direction(profile):
    """A slow relative energy arc, with restrained verses and room for the finale."""
    energy = profile[:, 3]
    smooth = np.convolve(np.pad(energy, 10, mode="edge"), np.ones(21)/21, mode="valid")
    low, high = np.percentile(smooth, [10, 95])
    scale = np.clip((smooth-low) / max(high-low, 1e-5), 0, 1)
    future = np.r_[scale[15:], scale[-15:]]
    return np.clip(0.52 + 0.48 * scale - 0.20 * np.maximum(future-scale, 0), 0.32, 1)


def passages(values, most):
    """Mean over the next frames, for any start. The end of the song is held."""
    total = np.r_[0., np.r_[values, np.full(most, values[-1])].astype(float).cumsum()]
    return lambda start, frames: (total[start+frames]-total[start]) / frames


def loudness(profile):
    """Mean level from any point on, and the song's own range from quiet to loud."""
    level = passages(profile[:, 3], 80)
    low, high = np.percentile(level(np.arange(len(profile)-29), 30), [10, 95])
    # A song without dynamics has no big moments, only small differences.
    return level, high, max(high-low, .35*high, 1e-5)


def entries(profile):
    """Up to five moments when a clearly bigger passage starts, as (index, strength)."""
    if len(profile) < 160:
        return []
    level, high, span = loudness(profile)
    drums = passages(profile[:, 0], 80)
    middle = np.arange(50, len(profile)-50)

    def rise(mean):
        # The new passage has to last, a short burst does not count.
        return np.minimum(mean(middle, 30), mean(middle, 80)) - mean(middle-30, 30)

    louder = rise(level) / span
    busiest = max(float(np.percentile(drums(np.arange(len(profile)-29), 30), 95)), 1e-5)
    # Returning drums make an entry bigger. What counts is how close it gets to the loudest part.
    strength = louder + .3*np.clip(rise(drums)/busiest, 0, 1)*(louder > 0)
    strength *= np.clip(1 - (high-level(middle, 80))/span, 0, 1)
    found = []
    for i in np.argsort(-strength):
        if strength[i] < .30 or len(found) == 5:
            break
        if all(abs(middle[i]-other) >= 150 for other, _ in found):
            found.append((int(middle[i]), float(strength[i])))
    # The passage begins on the hit nearby.
    energy = profile[:, 3].astype(float)
    hits = energy + .5*profile[:, 0]
    return sorted((max(range(i-5, i+6), key=lambda k: hits[k:k+3].mean() - energy[k-3:k].mean()), strength)
                  for i, strength in found)


def climax(profile):
    """Where the song is at its loudest for a while, measured against the whole song."""
    if len(profile) < 160:
        return np.zeros(len(profile), dtype=bool)
    level, high, span = loudness(profile)
    starts = np.arange(len(profile)-79)
    top = np.zeros(len(profile)+1, dtype=int)
    for start in starts[level(starts, 80) >= high-.12*span]:
        top[start] += 1
        top[start+80] -= 1
    return top.cumsum()[:-1] > 0


LOUD, SPREAD, SAME, QUIET = .35, .5, .5, .55


def choruses(profile, picture):
    """The passage that returns most faithfully and loudest, as [(start, end), ...] in profile steps.

    Verses share their harmonies. Only a chorus also repeats its words and melody, so whole
    passages of the picture are compared with each other."""
    if picture is None or not 300 <= len(picture) <= 3000:
        return []
    # The range of the voice, 260 Hz to 4 kHz: the band around it changes from chorus to chorus.
    tones = picture[:, 24:72].astype("f")/2
    tones = np.maximum(tones, np.percentile(tones, 95)-60)
    tones[1:-1] = .25*tones[:-2] + .5*tones[1:-1] + .25*tones[2:]
    tones -= tones.mean(axis=0)
    tones -= .7*tones.mean(axis=1, keepdims=True)
    tones /= np.maximum(np.linalg.norm(tones, axis=1, keepdims=True), 1e-6)
    # Sums along the diagonals give the likeness of any two passages at once.
    total = np.zeros((len(tones)+1,)*2, dtype="f")
    for i, row in enumerate(tones @ tones.T):
        total[i+1, 1:] = total[i, :-1] + row
    level, high, span = loudness(profile)
    quiet = high-span
    mean = np.r_[0., profile[:, 3].astype(float).cumsum()]
    best, found = 0., []
    for length in range(10*PICTURE_RATE, 36*PICTURE_RATE+1, 2*PICTURE_RATE):
        starts = np.arange(len(tones)-length+1)
        loud = np.clip(((mean[2*(starts+length)-1]-mean[2*starts])/(2*length-1)-quiet)/span, 0, 1.2)
        likeness = (total[length:, length:]-total[:-length, :-length])/length
        starts = starts[::PICTURE_RATE]
        starts = starts[loud[starts] >= QUIET]
        if not len(starts):
            continue
        rows = likeness[starts]     # one row for every candidate
        rows[:, loud < QUIET] = -1
        near = np.arange(rows.shape[1])
        places, worth, returns = [starts], np.zeros(len(starts)), np.ones(len(starts))
        sound = loud[starts].copy()
        for _ in range(5):
            rows[np.abs(near-places[-1][:, None]) < length] = -1
            place = rows.argmax(axis=1)
            value = rows[np.arange(len(rows)), place]
            again = value >= SAME
            if not again.any():
                break
            worth += np.where(again, value-SAME+.1, 0)
            sound += np.where(again, loud[place], 0)
            returns += again
            places.append(np.where(again, place, places[-1]))
        # A chorus is loud and comes back all over the song. A bridge sung twice in a row does not.
        apart = np.max(places, axis=0)-np.min(places, axis=0)
        worth *= length*(LOUD+sound/returns)*np.minimum(1, apart/(SPREAD*len(tones)))
        first = int(worth.argmax())
        if worth[first] > best:
            best = worth[first]
            found = [(2*place, 2*(place+length)) for place in sorted({int(p[first]) for p in places})]
    if not found:
        return []
    # All of them begin on the same hit nearby, and two in a row are one long chorus.
    energy = profile[:, 3].astype(float)
    hits = energy + .5*profile[:, 0]
    shift = max(range(-7, 8), key=lambda by: sum(
        hits[a+by:a+by+3].mean()-energy[a+by-3:a+by].mean() for a, _ in found if a >= 10))
    blocks = []
    for start, end in found:
        start, end = max(0, start+shift), min(len(profile), end+shift)
        if blocks and start-blocks[-1][1] < 40:
            blocks[-1] = (blocks[-1][0], end)
        else:
            blocks.append((start, end))
    return blocks if len(blocks) > 1 else []


# The patterns of room_show: the hull and the direction of the kick waves in the middle.
CHASE, SPECTRUM, BURST, MEET = range(4)
SHORT, LONG = 80, 350                       # a part of a song lasts 8 to 35 seconds


def outline(profile, refrains):
    """The parts of a song as [(start, pattern), ...] in profile steps: every chorus and, between them, wherever the
    music changes most. A chorus always bursts, the rest goes by its loudness, as in the scores written by hand."""
    if len(profile) < 4*SHORT:
        return []
    level, high, span = loudness(profile)
    scale = profile / np.maximum(np.percentile(profile, 95, axis=0), 1e-5)
    scale[:, 3] = (profile[:, 3]-high)/span
    total = np.vstack((np.zeros(4), scale.astype(float).cumsum(axis=0)))
    middle = np.arange(SHORT, len(profile)-SHORT)
    change = np.zeros(len(profile))
    change[middle] = np.abs(total[middle+SHORT]+total[middle-SHORT]-2*total[middle]).sum(axis=1)/SHORT
    energy = profile[:, 3].astype(float)
    hits = energy + .5*profile[:, 0]
    parts, fixed = [], [0, *(i for passage in refrains for i in passage), len(profile)]

    def split(start, end, chorus=False):
        """Cuts at the biggest change until no part is too long or changes much within."""
        if end-start >= 2*SHORT and (end-start > LONG or not chorus):
            inside = change[start+SHORT:end-SHORT+1]
            cut = start+SHORT+int(inside.argmax())
            if inside.max() >= (.35 if end-start > LONG else .7):
                # The new part begins on the hit nearby.
                cut = max(range(cut-5, cut+6), key=lambda k: hits[k:k+3].mean()-energy[k-3:k].mean())
                return split(start, cut, chorus) + split(cut, end, chorus)
        return [(start, end)]

    for start, end in zip(fixed, fixed[1:]):
        if (start, end) in refrains:
            # Several choruses in a row change to the chase and back.
            parts += [(a, CHASE if i % 2 else BURST) for i, (a, _) in enumerate(split(start, end, True))]
            continue
        if end-start < SHORT-20:             # a few notes between two parts belong to the one before
            continue
        for a, b in split(start, end):
            loud = (energy[a:b].mean()-high)/span
            pattern = MEET if loud < -.75 else SPECTRUM if loud < -.3 else CHASE
            if parts and parts[-1][1] == pattern:
                pattern = {MEET: SPECTRUM, SPECTRUM: CHASE if loud > -.5 else MEET, CHASE: SPECTRUM}[pattern]
            parts.append((a, pattern))
    return parts


def create(db):
    db.execute("CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY, source TEXT, data BLOB)")
    db.execute("CREATE TABLE IF NOT EXISTS pictures (id TEXT PRIMARY KEY, data BLOB)")


def store(db, key, source, profile, picture=None):
    """A song's profile and, if the whole recording was at hand, its picture. Both come from the same recording."""
    db.execute("INSERT OR REPLACE INTO profiles VALUES (?,?,?)", (key, source, profile.astype("<f4").tobytes()))
    if picture is not None:
        db.execute("INSERT OR REPLACE INTO pictures VALUES (?,?)", (key, zlib.compress(picture.tobytes())))


def picture_of(db, key, profile):
    row = db.execute("SELECT data FROM pictures WHERE id=?", (key,)).fetchone()
    picture = row and np.frombuffer(zlib.decompress(row[0]), dtype=np.uint8).reshape(-1, TONES)
    # Another length means another recording.
    return picture if row and len(picture) == (len(profile)+1)//2 else None


def acquire(key, artist, title, duration, online):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="room-audio-") as temp:
        path = ROOT / "music" / (key + ".mp3")
        source = "Datei"
        if not path.is_file():
            if not online or not artist or not title:
                return None
            source = "YouTube"
            path = youtube(artist, title, duration, Path(temp))
            if not path:
                return None
        try:
            profile, picture = decode(path)
        except FileNotFoundError:
            raise SourceError("Analyse: FFmpeg fehlt") from None
        except ValueError:
            raise SourceError("Analyse: Ungültiges Audio") from None
        if duration and abs(len(profile)/RATE-duration) > 3:
            return None
        return profile, source, time.monotonic()-started, picture


def live_direction(levels):
    """Half-second energy samples, up to 45 seconds. Never amplify above the user limit."""
    if len(levels) < 6:
        return 1., "Live"
    low, high = np.percentile(levels, [10, 90])
    span = max(high-low, .04)
    recent = np.mean(levels[-3:])
    before = np.mean(levels[-10:-3])
    strength = float(np.clip(.5 + (recent-(high+low)/2)/span, 0, 1))
    change = (recent-before)/span
    if recent < .015:
        return .40, "Pause"
    if change > .55 and strength > .85:
        return 1., "Akzent"
    if change > .25:
        return .70 + .22*strength, "Aufbau"
    if change < -.35:
        return .60 + .30*strength, "Rücknahme"
    phase = "Ruhig" if strength < .3 else "Höhepunkt" if strength > .8 else "Bewegung"
    return .60 + .40*strength, phase


def repeated_motif(profile, position):
    """Compare the last 12 s to earlier, non-overlapping passages at half-second resolution."""
    end = position + 1
    if end < 300:
        return False
    # Compare energy and transients together. Flat passages are not motifs.
    rows = profile[end % 5:end].reshape(-1, 5, 4).mean(axis=1)
    query = rows[-24:]
    earlier = np.lib.stride_tricks.sliding_window_view(rows[:-36], 24, axis=0)
    query = query.T - query.mean(axis=0)[:, None]
    earlier = earlier - earlier.mean(axis=2, keepdims=True)
    norms = np.linalg.norm(earlier, axis=2) * np.linalg.norm(query, axis=1)
    scores = (earlier*query).sum(axis=2) / np.maximum(norms, 1e-8)
    return bool(scores.mean(axis=1).max() >= .72)
