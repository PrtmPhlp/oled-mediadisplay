"""Offline regression suite. Network acquisition requires an explicit --online."""
import argparse
import os
from pathlib import Path
import socket
import site
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent


def integration():
    with tempfile.TemporaryDirectory() as folder:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with subprocess.Popen(["mosquitto", "-p", str(port)], cwd=folder,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as broker:
            try:
                for _ in range(50):
                    if broker.poll() is not None:
                        raise RuntimeError("Privater MQTT-Broker konnte nicht starten")
                    try:
                        with socket.create_connection(("127.0.0.1",port),timeout=.1):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError("MQTT-Broker antwortet nicht")
                env = dict(os.environ, TEST_MQTT_PORT=str(port), HOME=folder)
                subprocess.run([sys.executable, HERE / "check_integration.py"],
                               cwd=folder, env=env, check=True, timeout=60)
            finally:
                broker.terminate()


def replay(path):
    import numpy as np
    from music_profile import decode, locate
    from render_preview import audio_frames
    profile, _ = decode(path)
    bins = np.array([f["bins"] if signal else [0]*16 for _,signal,f in audio_frames(str(path))])
    for offset in range(4):
        hits = wrong = total = 0
        trusted = last = None
        for i in range(offset, len(bins)-322, 40):
            expected = None
            if trusted and i-trusted[0] <= 400:
                expected = trusted[1] + (i-trusted[0])/4
            found = locate(profile, bins[i:i+323], expected)
            consistent = found is not None and last is not None and abs(found-last-10)<=3
            last = found
            total += 1
            if consistent:
                trusted = i, found
                hits += 1
                wrong += abs(found-(i+3)/4-79)>1
        print(f"{offset*25} ms: {hits}/{total} bestätigt, {wrong} über 100 ms daneben",flush=True)
        if not total or hits < .95*total or wrong:
            raise RuntimeError(f"Positionsprüfung fehlgeschlagen bei {offset*25} ms")


def airplay(path, prefix):
    """Check independent 8 s AirPlay windows against one real YouTube reference."""
    import sqlite3
    import numpy as np
    from music_profile import ROOT, locate
    from render_preview import recorded
    if len(prefix) < 10 or any(c not in "0123456789abcdef" for c in prefix):
        raise ValueError("Mindestens zehn Hex-Zeichen der Profil-ID angeben")
    with sqlite3.connect(f"file:{ROOT}/profiles.sqlite?mode=ro", uri=True) as db:
        rows = db.execute("SELECT data FROM profiles WHERE source='YouTube' AND id LIKE ?",
                          (prefix+"%",)).fetchall()
    if len(rows) != 1:
        raise ValueError("Kein eindeutiges YouTube-Profil")
    profile = np.frombuffer(rows[0][0], dtype="<f4").reshape(-1,4)
    frames = recorded(path)
    offsets = []
    windows = 0
    for i in range(0, len(frames)-322, 323):
        sample = frames[i:i+323]
        if abs(sample[-1][0]-sample[0][0]-322/40) > .2:
            continue
        windows += 1
        hit = locate(profile, [f["bins"] if signal else [0.]*16 for _,signal,f in sample])
        if hit is not None:
            offsets.append(hit/10 - (sample[-1][0]-frames[0][0]))
    centre = float(np.median(offsets)) if offsets else 0
    valid = sum(abs(v-centre) <= .3 for v in offsets)
    print(f"AirPlay: {valid}/{windows} unabhängige Fenster zeitlich konsistent, "
          f"{len(offsets)-valid} abweichend, {windows-len(offsets)} ohne Treffer")
    # Also replay the running tracker, which may use an earlier confirmed position.
    trusted = previous = None
    tracked = total = 0
    for i in range(0, len(frames)-322, 40):
        sample = frames[i:i+323]
        stamp = sample[-1][0]
        if abs(stamp-sample[0][0]-322/40) > .2:
            trusted = previous = None
            continue
        total += 1
        expected = None
        if trusted and stamp-trusted[0] <= 10:
            expected = trusted[1] + (stamp-trusted[0])*10
        hit = locate(profile, [f["bins"] if signal else [0.]*16 for _,signal,f in sample], expected)
        if hit is not None and previous and abs(hit-previous[1]-(stamp-previous[0])*10) <= 3:
            trusted = stamp, hit
            tracked += 1
        previous = (stamp, hit) if hit is not None else None
    print(f"Fortlaufender Abgleich: {tracked}/{total} Positionen bestätigt")
    if valid < 2 or valid <= windows/2:
        raise RuntimeError("Kein belastbarer Abgleich mit dieser Aufnahme")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--airplay", nargs=2, metavar=("TRACE","PROFILE_ID"))
    parser.add_argument("--online", nargs=3, metavar=("ARTIST","TITLE","SECONDS"))
    parser.add_argument("--replay", type=Path, nargs="+", default=[])
    parser.add_argument("--no-broker", action="store_true")
    args = parser.parse_args()
    paths = [path.resolve() for path in args.replay]
    trace = Path(args.airplay[0]).resolve() if args.airplay else None
    os.chdir(HERE)
    os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
    with tempfile.TemporaryDirectory() as home:
        os.environ["ROOM_RECORD_TRIGGER"] = str(Path(home) / "record")
        subprocess.run([sys.executable,"-m","unittest","-q"],check=True,
                       env=dict(os.environ, HOME=home, ROOM_YOUTUBE="0", ROOM_PROFILE_DIR=home))
        if not args.no_broker:
            integration()
        for path in paths:
            print(path.name, flush=True)
            replay(path)
        if trace:
            airplay(trace, args.airplay[1])
        if args.online:
            from music_profile import acquire
            artist,title,duration = args.online
            profile = acquire("online-smoke-test",artist,title,float(duration),True)
            if not profile or profile[1] != "YouTube":
                raise RuntimeError("Keine passende Online-Aufnahme")
            data,source,elapsed,_ = profile
            print(f"{source}: {len(data)/10:.1f} s Audio in {elapsed:.1f} s analysiert")
    print("Alle gewählten Prüfungen bestanden.")


if __name__ == "__main__":
    main()
