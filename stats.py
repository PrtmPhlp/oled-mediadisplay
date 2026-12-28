"""A small page in the home network about the music that was heard. Only reads what the show writes."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
from statistics import median
from urllib.parse import parse_qs, urlsplit

from show_journal import COUNTS, PATH, genre_name, span

PERIODS = {"heute": ("Heute", 1), "woche": ("7 Tage", 7), "monat": ("30 Tage", 30), "jahr": ("Jahr", 365),
           "alles": ("Alles", None)}
DAYS = "Mo Di Mi Do Fr Sa So".split()
MONTHS = "Jan Feb Mär Apr Mai Jun Jul Aug Sep Okt Nov Dez".split()
STYLE = """
:root{color-scheme:light;--page:#f4f4f2;--card:#fff;--ink:#191919;--soft:#666;--line:#e4e4e1;--bar:#257de0}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#101010;--card:#191919;--ink:#efefef;--soft:#9c9c9c;
--line:#2c2c2c;--bar:#338ced}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:16px/1.45 system-ui,sans-serif}
main{max-width:1080px;margin:auto;padding:28px 16px 60px}h1{font-size:18px;margin:0}h2{font-size:15px;margin:0 0 14px}
nav{display:flex;gap:4px;flex-wrap:wrap}nav a{padding:8px 13px;border-radius:99px;color:var(--soft);text-decoration:none}
nav a[aria-current]{background:var(--ink);color:var(--page)}nav a:focus-visible{outline:2px solid var(--bar)}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.hero{margin:38px 0 6px;font-size:clamp(44px,9vw,84px);font-weight:650;letter-spacing:-.035em;line-height:1}
.lead{color:var(--soft);margin:0 0 24px;font-size:18px}.covers{display:flex;gap:6px;overflow:hidden;margin:0 0 28px}
.covers img{width:76px;height:76px;border-radius:8px;flex:none}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));gap:14px}
section{background:var(--card);border-radius:14px;padding:20px;min-width:0}.wide{grid-column:1/-1}
.cols{display:flex;align-items:flex-end;gap:2px;height:150px;border-bottom:1px solid var(--line)}
.cols div{flex:1;height:100%;display:flex;align-items:flex-end;justify-content:center;position:relative}
.cols div{flex-direction:column;align-items:center;justify-content:flex-end}
.cols small{color:var(--soft);font-size:12px;white-space:nowrap}.cols i{display:block;width:100%;max-width:24px;background:var(--bar);border-radius:4px 4px 0 0}
.ticks{display:flex;gap:2px;color:var(--soft);font-size:12px;margin-top:6px}
.ticks span{flex:1;min-width:0;text-align:center;white-space:nowrap}
[data-tip]:hover::after,[data-tip]:focus::after{content:attr(data-tip);position:absolute;bottom:100%;left:50%;
transform:translateX(-50%);background:var(--ink);color:var(--page);padding:4px 9px;border-radius:6px;font-size:13px;
white-space:nowrap;z-index:2;pointer-events:none}.cols div:first-child::after{left:0;transform:none}
.cols div:last-child::after{left:auto;right:0;transform:none}
.row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 12px;margin:0 0 11px}
.row b,.song b{font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row span,.song span,dt{color:var(--soft)}.row i{grid-column:1/-1;height:8px;background:var(--bar);border-radius:0 4px 4px 0}
.song{display:grid;grid-template-columns:40px minmax(0,1fr) auto;gap:0 12px;align-items:center;margin:0 0 9px}
.song img,.song em{width:40px;height:40px;border-radius:5px;background:var(--line);grid-row:1/3}
.song small{color:var(--soft);font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;grid-column:2;grid-row:2}
.song span{grid-column:3;grid-row:1/3;font-variant-numeric:tabular-nums}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:18px;margin:0}dd{margin:0;font-size:22px;font-weight:600}
dt{font-size:14px}.note{color:var(--soft);font-size:14px;margin:16px 0 0}
"""


def number(value, digits=1):
    return f"{value:.{digits}f}".replace(".", ",")


def plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


def load(db, since):
    db.row_factory = sqlite3.Row
    plays = [dict(row) for row in db.execute("""SELECT plays.*, covers.rowid AS cover FROM plays LEFT JOIN covers
        ON covers.artist = plays.artist AND covers.album = coalesce(plays.album, '')
        WHERE started >= ? ORDER BY started""", (since,))]
    known = {}
    for play in plays:
        play["day"] = datetime.fromtimestamp(play["started"])
        play["song"] = play["artist"], play["title"]
        if play["cover"]:
            known[play["song"]] = play["cover"]
    for play in plays:
        play["cover"] = known.get(play["song"])
    return (plays, db.execute("SELECT * FROM minutes WHERE time >= ?", (since,)).fetchall(),
            db.execute("SELECT * FROM events WHERE time >= ?", (since,)).fetchall())


def columns(title, values, labels, tips, wide=False):
    top = max(values, default=0) or 1
    peak = values.index(max(values))
    bars = "".join(f'<div tabindex="0" data-tip="{escape(tip)}">{f"<small>{span(value)}</small>" if i == peak else ""}'
                   f'<i style="height:{86*value/top:.1f}%"></i></div>'
                   for i, (value, tip) in enumerate(zip(values, tips)))
    ticks = "".join(f"<span>{escape(label)}</span>" for label in labels)
    return (f'<section{" class=wide" if wide else ""}><h2>{title}</h2><div class="cols">{bars}</div>'
            f'<div class="ticks">{ticks}</div></section>')


def ranking(title, seconds, limit=8):
    rows = sorted(seconds.items(), key=lambda item: -item[1])[:limit]
    top = rows[0][1] if rows else 1
    return f"<section><h2>{title}</h2>" + "".join(
        f'<div class="row"><b>{escape(name)}</b><span>{span(value)}</span>'
        f'<i style="width:{max(1, 100*value/top):.1f}%"></i></div>' for name, value in rows) + "</section>"


def song(play, right):
    image = f'<img src="cover/{play["cover"]}" alt="" loading="lazy">' if play["cover"] else "<em></em>"
    return (f'<div class="song">{image}<b>{escape(play["title"])}</b><small>{escape(play["artist"])}</small>'
            f"<span>{escape(right)}</span></div>")


def timeline(plays, first, today):
    """Days while they fit, months for longer periods."""
    seconds = defaultdict(float)
    if (today-first).days < 62:
        for play in plays:
            seconds[play["day"].date()] += play["heard"]
        slots = [first+timedelta(days=i) for i in range((today-first).days+1)]
        step = 1 if len(slots) <= 14 else 7
        labels = [(DAYS[d.weekday()] if len(slots) <= 7 else f"{d.day}.{d.month}.")
                  if (len(slots)-1-i) % step == 0 else "" for i, d in enumerate(slots)]
        names = [f"{DAYS[d.weekday()]}, {d.day}.{d.month}." for d in slots]
        title = "Hörzeit pro Tag"
    else:
        for play in plays:
            seconds[play["day"].year, play["day"].month] += play["heard"]
        count = (today.year-first.year)*12+today.month-first.month+1
        slots = [((first.month-1+i)//12+first.year, (first.month-1+i) % 12+1) for i in range(count)]
        labels = [MONTHS[month-1] if count <= 13 or month == 1 else "" for _, month in slots]
        names = [f"{MONTHS[month-1]} {year}" for year, month in slots]
        title = "Hörzeit pro Monat"
    return columns(title, [seconds[s] for s in slots], labels,
                   [f"{name}: {span(seconds[s])}" for name, s in zip(names, slots)], True)


def show(plays, minutes, events):
    """How well the lights knew the songs, for tuning."""
    automatic = sum(p["automatic"] or 0 for p in plays)
    first = [p["first_sync"] for p in plays if p["first_sync"] is not None]
    kinds = Counter(e["kind"] for e in events)
    entries = [abs(e["value"]) for e in events if e["kind"] == "Einsatz"]
    frames = sum(m["frames"] for m in minutes)
    facts = []
    if automatic:
        facts.append(("mit Songprofil", f"{sum(p['synced'] or 0 for p in plays)/automatic:.0%}".replace("%", " %")))
    if first:
        facts.append(("bis zum Abgleich", f"{number(median(first))} s"))
    if automatic:
        facts.append(("Position verloren", f"{kinds['Verloren']}×"))
        facts.append(("Luft angehalten", f"{len(entries)}×"))
    if entries:
        facts.append(("Einsatz daneben", f"{round(1000*median(entries))} ms"))
    if frames:
        facts += [("Rechenzeit pro Bild", f"{number(median(m['median'] for m in minutes))} ms"),
                  ("längstes Bild", f"{number(max(m['slowest'] for m in minutes))} ms"),
                  ("Bilder über 25 ms", f"{number(100*sum(m['late'] for m in minutes)/frames, 2)} %")]
        warm = [m["temperature"] for m in minutes if m["temperature"]]
        if warm:
            facts.append(("Pi höchstens", f"{round(max(warm))} °C"))
        facts.append(("Störungen", str(kinds["Störung"])))
    if not facts:
        return ""
    return ('<section class="wide"><h2>Lichtshow</h2><dl>' +
            "".join(f"<div><dd>{value}</dd><dt>{name}</dt></div>" for name, value in facts) + "</dl></section>")


def sessions(plays):
    """Music without a break of more than a quarter of an hour."""
    longest, start, end, heard = (0, None), None, 0, 0
    for play in plays:
        if start is None or play["started"]-end > 900:
            start, heard = play["day"], 0
        heard += play["heard"]
        end = max(end, play["ended"])
        longest = max(longest, (heard, start), key=lambda item: item[0])
    return longest


def saved():
    try:
        return datetime.fromtimestamp((PATH.parent/"backup").stat().st_mtime).strftime("Letzte Sicherung: %d.%m. um %H:%M Uhr.")
    except OSError:
        return "Noch keine Sicherung."


def page(db, period, now=None):
    now = now or datetime.now()
    days = PERIODS[period][1]
    first = now.date()-timedelta(days=days-1) if days else None
    plays, minutes, events = load(db, datetime.combine(first, datetime.min.time()).timestamp() if first else 0)
    nav = "".join(f'<a href="?zeit={key}"{" aria-current=page" if key == period else ""}>{name}</a>'
                  for key, (name, _) in PERIODS.items())
    parts = [f'<header><h1>Gehört</h1><nav aria-label="Zeitraum">{nav}</nav></header>']
    songs = [p for p in plays if p["heard"] >= COUNTS]
    if not songs:
        parts.append('<p class="hero">Stille</p><p class="lead">In diesem Zeitraum lief noch keine Musik.</p>')
    else:
        total = sum(p["heard"] for p in plays)
        titles = Counter(p["song"] for p in songs)
        latest = {p["song"]: p for p in songs}
        parts.append(f'<p class="hero">{span(total)}</p><p class="lead">{plural(len(songs), "Song", "Songs")}, '
                     f'{len(titles)} verschiedene, von {plural(len({p["artist"] for p in songs}), "Künstler", "Künstlern")}</p>')
        covers = list(dict.fromkeys(p["cover"] for p in reversed(songs) if p["cover"]))[:16]
        if len(covers) >= 4:
            parts.append('<div class="covers">' + "".join(f'<img src="cover/{c}" alt="">' for c in covers) + "</div>")
        parts.append('<div class="grid">')
        if period != "heute":
            # Bars start with the first music, not with empty days before it.
            parts.append(timeline(plays, max(first or date.min, plays[0]["day"].date()), now.date()))
        genres, artists, hours = defaultdict(float), defaultdict(float), [0.]*24
        for p in plays:
            genres[genre_name(p["genre"])] += p["heard"]
            artists[p["artist"]] += p["heard"]
            hours[p["day"].hour] += p["heard"]
        parts += [ranking("Genres", genres), ranking("Künstler", artists)]
        often = [(s, n) for s, n in titles.most_common(8) if n > 1]
        if often:
            parts.append("<section><h2>Am häufigsten</h2>" +
                         "".join(song(latest[s], f"{n}×") for s, n in often) + "</section>")
        parts.append("<section><h2>Zuletzt</h2>" + "".join(
            song(p, p["day"].strftime("%H:%M" if p["day"].date() == now.date() else "%d.%m. %H:%M"))
            for p in songs[:-9:-1]) + "</section>")
        parts.append(columns("Uhrzeit", hours, [str(h) if h % 6 == 0 else "" for h in range(24)],
                             [f"{h} bis {h+1} Uhr: {span(s)}" for h, s in enumerate(hours)], True))
        heard, start = sessions(plays)
        facts = [("längste Session", span(heard), start.strftime("%d.%m. ab %H:%M"))]
        if period != "heute":
            per_day = defaultdict(float)
            for p in plays:
                per_day[p["day"].date()] += p["heard"]
            best = max(per_day, key=per_day.get)
            facts.append(("meiste Musik", span(per_day[best]), best.strftime("%d.%m.")))
        timed = [p for p in plays if p["duration"]]
        if timed:
            skipped = sum(p["heard"] < p["duration"]/2 for p in timed)
            facts.append(("vor der Hälfte weiter", f"{skipped/len(timed):.0%}".replace("%", " %"),
                          f"{skipped} von {len(timed)}"))
        parts.append('<section class="wide"><h2>Rekorde</h2><dl>' + "".join(
            f"<div><dd>{value}</dd><dt>{name}<br>{extra}</dt></div>" for name, value, extra in facts) + "</dl></section>")
        parts.append(show(plays, minutes, events))
        parts.append("</div>")
        parts.append(f'<p class="note">Ein Song zählt ab {COUNTS} Sekunden. {saved()}</p>')
    return ('<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>Gehört</title><style>{STYLE}</style>'
            f'<main>{"".join(parts)}</main></html>')


class Handler(BaseHTTPRequestHandler):
    path_to_db = PATH

    def do_GET(self):
        url = urlsplit(self.path)
        status, kind, body = 404, "text/plain; charset=utf-8", "Nicht gefunden".encode()
        try:
            db = sqlite3.connect(f"file:{self.path_to_db}?mode=ro", uri=True)
            try:
                if url.path == "/":
                    period = parse_qs(url.query).get("zeit", ["woche"])[0]
                    body = page(db, period if period in PERIODS else "woche").encode()
                    status, kind = 200, "text/html; charset=utf-8"
                elif url.path.startswith("/cover/") and url.path[7:].isdecimal():
                    row = db.execute("SELECT image FROM covers WHERE rowid=?", (int(url.path[7:]),)).fetchone()
                    if row:
                        status, kind, body = 200, "image/jpeg", row[0]
            finally:
                db.close()
        except (sqlite3.Error, OverflowError):
            status, body = 503, "Noch keine Daten".encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if kind == "image/jpeg" else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8095)
    parser.add_argument("--db", default=PATH)
    args = parser.parse_args()
    Handler.path_to_db = args.db
    ThreadingHTTPServer(("", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
