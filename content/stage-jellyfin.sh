#!/bin/sh
set -eu
case "$ANIFIN_JF_KEY" in *[!a-zA-Z0-9]*|'') echo "Invalid Jellyfin key" >&2; exit 1;; esac
base=/data/.anifin-jellyfin-runtime
dest="$base/$ANIFIN_JF_KEY"
mkdir -p "$base"
if [ ! -f "$dest/.ready" ]; then
    tmp="$dest.tmp"
    rm -rf "$tmp"
    mkdir -p "$tmp/lib"
    cp -a /jellyfin "$tmp/jellyfin"
    cp -a /usr/lib/jellyfin-ffmpeg "$tmp/ffmpeg"
    if [ -d /usr/share/fonts ]; then
        cp -a /usr/share/fonts "$tmp/fonts"
    else
        mkdir -p "$tmp/fonts"
    fi
    cat > "$tmp/fonts.conf" <<EOF
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <dir>$dest/fonts</dir>
  <cachedir>/config/cache/fontconfig</cachedir>
</fontconfig>
EOF
    # Copy the native libraries used by the Jellyfin and FFmpeg executables.
    find /jellyfin /usr/lib/jellyfin-ffmpeg /usr/lib/jellyfin -type f \
        \( -name '*.so*' -o -name jellyfin -o -name ffmpeg -o -name ffprobe \) \
        -exec sh -c 'for f do ldd "$f" 2>/dev/null || true; done' sh {} + |
        awk '$2 == "=>" && $3 ~ /^\// {print $3}' | sort -u > "$tmp/libs"
    ldconfig -p | awk '/libicu|libfontconfig|libfreetype|libssl|libcrypto|libsqlite3|libgssapi_krb5|libjemalloc/ {print $NF}' >> "$tmp/libs"
    printf '%s\n' /usr/lib/jellyfin/libjemalloc.so.2 >> "$tmp/libs"
    while IFS= read -r lib; do
        [ -f "$lib" ] || continue
        case "$(basename "$lib")" in
            libc.so.*|libm.so.*|libpthread.so.*|libdl.so.*|librt.so.*|ld-linux*) continue;;
        esac
        cp -L "$lib" "$tmp/lib/$(basename "$lib")"
    done < "$tmp/libs"
    rm "$tmp/libs"
    touch "$tmp/.ready"
    [ ! -e "$dest" ] || { echo "Incomplete Jellyfin runtime exists" >&2; exit 1; }
    mv "$tmp" "$dest"
fi
for old in "$base"/*; do
    [ -e "$old" ] || continue
    [ "$old" = "$dest" ] && continue
    rm -rf "$old" 2>/dev/null || true
done
while true; do sleep 3600; done
