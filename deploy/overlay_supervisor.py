"""Run Anifin and Jellyfin in one mount namespace over a persistent OverlayFS."""
import ctypes
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

MS_RDONLY, MS_REMOUNT, MS_BIND = 1, 32, 4096
libc = ctypes.CDLL(None, use_errno=True) if sys.platform == "linux" else None
if libc is not None:
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                           ctypes.c_ulong, ctypes.c_void_p]
    libc.umount.argtypes = [ctypes.c_char_p]


def mount(source, target, fs=None, flags=0, options=None):
    enc = lambda value: os.fsencode(value) if value is not None else None
    data = ctypes.c_char_p(enc(options)) if options else None
    if libc.mount(enc(source), enc(target), enc(fs), flags, data):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def unmount(path):
    if libc.umount(os.fsencode(path)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(path))


def mount_overlay(lower, upper, work, view):
    """Only the merged view is exposed to applications. Never mutate lower."""
    for path in (upper, work, view):
        Path(path).mkdir(parents=True, exist_ok=True)
    if os.stat(upper).st_dev != os.stat(work).st_dev:
        raise RuntimeError("OverlayFS upper and work must share a filesystem")
    mount(lower, lower, flags=MS_BIND)
    try:
        mount(None, lower, flags=MS_BIND | MS_REMOUNT | MS_RDONLY)
        opts = f"lowerdir={lower},upperdir={upper},workdir={work},redirect_dir=off,metacopy=off,index=off"
        mount("overlay", view, "overlay", options=opts)
    except BaseException:
        unmount(lower)
        raise


def wait_ready(path):
    while not Path(path).is_file():
        time.sleep(2)


def _read_server_id(path):
    try:
        value = path.read_text(encoding="utf-8-sig").strip()
        uuid.UUID(value)
        return value
    except (FileNotFoundError, ValueError, UnicodeError):
        return None


def _write_server_id(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(value)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def preserve_server_id(config_dir, data_dir):
    """Keep Jellyfin's installation identity across application image updates."""
    device = Path(config_dir) / "data" / "device.txt"
    backup = Path(data_dir) / ".jellyfin-server-id"
    current = _read_server_id(device)
    saved = _read_server_id(backup)
    identity = current or saved or uuid.uuid4().hex
    if not current:
        _write_server_id(device, identity)
    if saved != identity:
        _write_server_id(backup, identity)
    return identity


def main():
    data = Path("/data")
    key = os.environ["ANIFIN_CODE_KEY"]
    runtime = data / ".anifin-runtime" / key
    lower = Path(os.environ["ANIFIN_BUILTIN_ROOT"])
    wait_ready(runtime / ".ready")
    view = data / "meta-view"
    storage = data / ".anifin-overlay"
    mounted = False
    children = []
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    env = os.environ.copy()
    env["PYTHONHOME"] = str(runtime / "python")
    env["LD_LIBRARY_PATH"] = str(runtime / "python/lib")
    env["PYTHONUNBUFFERED"] = "1"
    try:
        children.append(subprocess.Popen(
            [str(runtime / "python/bin/python"), str(runtime / "app/main.py")], env=env))
        # Serve HTTP while the metadata image is being prepared.
        jf_runtime = data / ".anifin-jellyfin-runtime" / os.environ["ANIFIN_JF_KEY"]
        while not (jf_runtime / ".ready").is_file() or not (lower / "catalog.json.gz").is_file():
            if stopping or children[0].poll() is not None:
                return 1
            time.sleep(2)
        if stopping:
            return 0
        mount_overlay(lower, storage / "upper", storage / "work", view)
        mounted = True
        # Jellyfin runs in this namespace and reads the same mounted view.
        preserve_server_id("/config", data)
        jf_env = os.environ.copy()
        jf_env.pop("PYTHONHOME", None)
        jf_env.update(
            LD_LIBRARY_PATH=str(jf_runtime / "lib"),
            FONTCONFIG_FILE=str(jf_runtime / "fonts.conf"),
            JELLYFIN_DATA_DIR="/config",
            JELLYFIN_CACHE_DIR="/cache",
            JELLYFIN_CONFIG_DIR="/config/config",
            JELLYFIN_LOG_DIR="/config/log",
            JELLYFIN_WEB_DIR=str(jf_runtime / "jellyfin/jellyfin-web"),
            JELLYFIN_FFMPEG=str(jf_runtime / "ffmpeg/ffmpeg"),
        )
        children.append(subprocess.Popen([str(jf_runtime / "jellyfin/jellyfin")], env=jf_env))
        while not stopping and all(p.poll() is None for p in children):
            time.sleep(1)
        return 0 if stopping else 1
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for path in ((view, lower) if mounted else ()):
            try:
                unmount(path)
            except OSError as exc:
                print(f"Unmount {path}: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    sys.exit(main())
