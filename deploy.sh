#!/usr/bin/env bash
# Deploy only the runtime. Never copy recordings, profiles or local settings.
set -euo pipefail
cd "$(dirname "$0")"
if test -f .env; then source .env; fi
host="${1:-${SHOW_HOST:?SHOW_HOST=user@host in .env eintragen}}"
modules=(music_profile.py scores.py music_director.py room_show.py show_journal.py)
programs=(shairport-visualizer.py stats.py backup.py shairport-visualizer-runner)
files=("${modules[@]}" "${programs[@]}" shairport-visualizer.version shairport-stats.service shairport-backup.service shairport-backup.timer)
python3 -m py_compile "${modules[@]}" "${programs[@]:0:3}"
# The journal notes which version was running.
trap 'rm -f shairport-visualizer.version' EXIT
git describe --always --dirty > shairport-visualizer.version
stage=$(ssh "$host" 'mktemp -d /tmp/shairport-show.XXXXXXXX')
scp -q "${files[@]}" "$host:$stage/"
ssh "$host" bash -se -- "$stage" "${files[@]}" <<'REMOTE'
stage=$1
shift
cd "$stage"
python3 -B -c 'import music_director, room_show, stats, runpy; runpy.run_path("shairport-visualizer.py")'
backup="/var/backups/shairport-listening.$(date +%Y%m%d-%H%M%S)"
sudo -n mkdir "$backup"
echo "Backup $backup"
cd /usr/local/bin
for f in "$@"; do
    if test -f "$f"; then sudo -n cp -p "$f" "$backup/"; fi
done
rollback() {
    echo 'Fehler beim Einspielen, stelle Sicherung wieder her.'
    sudo -n cp -p "$backup/"* .
    sudo -n systemctl restart shairport-visualizer
}
trap rollback ERR
sudo -n install -m 0644 "$stage"/{music_profile,scores,music_director,room_show,show_journal}.py "$stage"/shairport-visualizer.version .
sudo -n install -m 0755 "$stage"/{stats.py,backup.py,shairport-visualizer.py,shairport-visualizer-runner} .
sudo -n systemctl restart shairport-visualizer
sleep 5
systemctl is-active shairport-visualizer
test "$(systemctl show shairport-visualizer -p NRestarts --value)" = 0
trap - ERR
# The page is independent of the show and may fail without a rollback.
sudo -n install -m 0644 "$stage"/shairport-{stats.service,backup.service,backup.timer} /etc/systemd/system/
sudo -n systemctl daemon-reload
sudo -n systemctl enable -q shairport-stats
sudo -n systemctl restart shairport-stats
sudo -n systemctl enable -q --now shairport-backup.timer
sleep 1
echo "Statistikseite: $(systemctl is-active shairport-stats || true)"
for f in "$@"; do rm "$stage/$f"; done
rmdir "$stage"
REMOTE
