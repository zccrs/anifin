#!/bin/sh
set -eu
# Jellyfin's media paths and Anifin's data paths must resolve to the same mount.
mkdir -p /media
if [ ! -e /media/anif ] && [ ! -L /media/anif ]; then
    ln -s /data /media/anif
fi
[ "$(readlink -f /data)" = "$(readlink -f /media/anif)" ] || {
    echo "Unexpected /media/anif mapping" >&2
    exit 1
}
runtime="/data/.anifin-runtime/$ANIFIN_CODE_KEY"
while [ ! -f "$runtime/.ready" ]; do
    sleep 2
done
export PYTHONHOME="$runtime/python"
export LD_LIBRARY_PATH="$runtime/python/lib"
exec "$runtime/python/bin/python" "$runtime/deploy/overlay_supervisor.py"
