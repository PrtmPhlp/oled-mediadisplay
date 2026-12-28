#!/usr/bin/env bash
# Run the current checkout on the Pi without touching the service or its profiles.
set -euo pipefail
cd "$(dirname "$0")"
if test -f .env; then source .env; fi
: "${SHOW_HOST:?SHOW_HOST=user@host in .env eintragen}"
args=$(python3 -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' "$@")
tar -cf - music_profile.py scores.py music_director.py room_show.py show_journal.py stats.py backup.py shairport-visualizer.py precache.py \
    render_preview.py run_tests.py test_*.py |
    ssh -o ControlPath=~/.ssh/cm-room-%C "$SHOW_HOST" '
        set -eu
        folder=$(mktemp -d /tmp/room-tests.XXXXXXXX)
        trap '\''rm -rf "$folder"'\'' EXIT
        cd "$folder"
        tar -xf -
        nice -n 10 python3 -B run_tests.py --no-broker '"$args"
