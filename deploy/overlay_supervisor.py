"""Run Anifin and Jellyfin in one mount namespace over a persistent OverlayFS."""
import ctypes
import errno
import json
import os
import shutil
import signal
import stat
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

MS_RDONLY, MS_REMOUNT, MS_BIND = 1, 32, 4096
MNT_DETACH = 2
libc = ctypes.CDLL(None, use_errno=True) if sys.platform == "linux" else None
if libc is not None:
    libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                           ctypes.c_ulong, ctypes.c_void_p]
    libc.umount.argtypes = [ctypes.c_char_p]
    libc.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]


def mount(source, target, fs=None, flags=0, options=None):
    enc = lambda value: os.fsencode(value) if value is not None else None
    data = ctypes.c_char_p(enc(options)) if options else None
    if libc.mount(enc(source), enc(target), enc(fs), flags, data):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def unmount(path, lazy=False):
    if lazy:
        if libc.umount2(os.fsencode(path), MNT_DETACH):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(path))
        return
    if libc.umount(os.fsencode(path)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(path))


_FUSE_PROCS = {}


def _fuse_requested(base_root):
    """Decide whether to wrap metadata lowers with the image-mapping FUSE."""
    mode = str(os.environ.get("ANIFIN_META_FUSE", "auto")).strip().lower()
    if mode in ("0", "false", "no", "off", "disabled"):
        return False
    if mode in ("1", "true", "yes", "on", "enabled"):
        return True
    try:
        return (Path(str(base_root)) / "catalog.json.gz").is_file()
    except (OSError, TypeError):
        return False


def _fuse_usable():
    try:
        if not os.path.exists("/dev/fuse"):
            return False
    except OSError:
        return False
    try:
        import importlib.util
        return importlib.util.find_spec("fuse") is not None
    except Exception:
        return False


def _fuse_script_path():
    here = Path(__file__).resolve()
    candidates = [here.parent.parent / "app" / "meta_fuse.py",
                  here.parent / "app" / "meta_fuse.py"]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return str(candidates[0])


def _state_for_official(official):
    if not official:
        return ""
    try:
        p = Path(str(official))
        if p.name in ("current", "worktree"):
            p = p.parent
        return str(p / "state.json")
    except (OSError, TypeError):
        return ""


def _mount_fuse_layer(src, mp, cache_dir="", state_path="",
                      lower_roots=None, upper="", visible_manifest="",
                      series_map="", read_only=False):
    script = _fuse_script_path()
    if not os.path.isfile(script):
        raise RuntimeError("meta_fuse.py 不存在: " + script)
    cmd = [sys.executable, script, "--src", str(src), "--mount", str(mp)]
    if state_path:
        cmd += ["--state", str(state_path)]
    if cache_dir:
        cmd += ["--cache", str(cache_dir)]
    for lower in (lower_roots or []):
        cmd += ["--lower", str(lower)]
    if upper:
        cmd += ["--upper", str(upper)]
    if visible_manifest:
        cmd += ["--visible-manifest", str(visible_manifest)]
    if series_map:
        cmd += ["--series-map", str(series_map)]
    if read_only:
        cmd.append("--read-only")
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    proc = subprocess.Popen(cmd, env=env)
    _FUSE_PROCS[str(mp)] = proc
    deadline = time.time() + 20
    try:
        while time.time() < deadline:
            rc = proc.poll()
            if rc is not None:
                raise RuntimeError(f"FUSE 挂载进程退出 ({rc}): {mp}")
            if os.path.ismount(str(mp)):
                return proc
            time.sleep(0.05)
        raise RuntimeError(f"FUSE 挂载超时: {mp}")
    except BaseException:
        _stop_fuse_layer(str(mp))
        raise


def _stop_fuse_layer(path, strict=False):
    proc = _FUSE_PROCS.get(str(path))
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        except OSError:
            if strict:
                raise
        if proc.poll() is None:
            if strict:
                raise RuntimeError(f"FUSE daemon did not exit: {path}")
            return
    _FUSE_PROCS.pop(str(path), None)


def _fuse_mount_failures():
    """Report dead FUSE daemons and mounts that no longer answer operations."""
    failures = []
    for mountpoint, proc in list(_FUSE_PROCS.items()):
        rc = proc.poll()
        if rc is not None:
            failures.append(f"{mountpoint}: daemon exited ({rc})")
            continue
        try:
            # Access the mounted root: ismount() alone remains true for a dead
            # FUSE connection and will not report ENOTCONN.
            with os.scandir(mountpoint) as entries:
                next(entries, None)
        except OSError as exc:
            if exc.errno not in (errno.ENOTCONN, errno.EIO, errno.ESTALE):
                continue
            failures.append(f"{mountpoint}: probe failed ({exc})")
    return failures


def _recover_fuse_mounts(failures, stop_jellyfin, reload_mounts,
                         start_jellyfin, log=print):
    """Rebuild all metadata views around a broken FUSE connection."""
    if not failures:
        return False
    reason = "; ".join(failures)
    log(f"[supervisor] FUSE unhealthy; rebuilding metadata mounts: {reason}")
    stop_jellyfin()
    try:
        # Stop and reap every old FUSE process before detach/remount. A live
        # daemon can otherwise retain the broken connection while the new
        # mount is being established.
        for mountpoint in list(_FUSE_PROCS):
            _stop_fuse_layer(mountpoint, strict=True)
        reload_mounts()
    except Exception as exc:
        log(f"[supervisor] FUSE recovery failed: {exc}")
        raise
    log("[supervisor] FUSE recovery completed")
    start_jellyfin("FUSE mount recovery")
    return True


def _restart_jellyfin_after_exit(returncode, start_jellyfin, is_stopping,
                                 sleep_fn=time.sleep, log=print):
    """Keep the app supervisor alive and relaunch an exited Jellyfin child."""
    log(f"[supervisor] Jellyfin exited ({returncode}); restarting")
    if is_stopping():
        return False
    sleep_fn(2)
    if is_stopping():
        return False
    start_jellyfin(f"previous process exited ({returncode})")
    return True


def _meta_priority():
    """Compatibility shim: read-only metadata sources have fixed precedence."""
    return "official"


def _layer_sources(base, local, official, priority):
    """Return the one Git lower, falling back to the embedded image tree."""
    for candidate in (official, base):
        try:
            path = Path(candidate) if candidate else None
            if path and path.is_dir():
                return [("git", os.path.realpath(path))]
        except OSError:
            pass
    return [("git", os.path.realpath(str(base)))]


def mount_overlay(lower, upper, work, view, official=None, local=None, priority=None, fuse=None):
    """Only the merged view is exposed to applications. Never mutate lower.

    Layers: writable upper over one read-only Git worktree lower.
    With FUSE enabled, the merged view hides ``*.anifin-stat`` sidecars and
    maps them to on-demand images while writing changes directly to upper.
    Returns the list of lower mountpoints for later detach.
    """
    upper, work, view = str(upper), str(work), str(view)
    for path in (upper, work, view):
        Path(path).mkdir(parents=True, exist_ok=True)
    if os.stat(upper).st_dev != os.stat(work).st_dev:
        raise RuntimeError("OverlayFS upper and work must share a filesystem")
    if priority is None:
        priority = _meta_priority()
    sources = _layer_sources(lower, None, official, priority)
    if fuse is None:
        fuse = _fuse_requested(lower) and _fuse_usable()
    state_path = _state_for_official(official) if fuse else ""
    cache_dir = os.environ.get("ANIFIN_META_IMAGE_CACHE", "")
    if fuse:
        # A kernel OverlayFS over FUSE lowers is denied by the target sysbox/kernel.
        # Let the FUSE filesystem merge all layers and own the public mountpoint.
        try:
            if os.path.ismount(view):
                unmount(view, lazy=True)
            for child in Path(view).iterdir():
                if child.is_dir() and not child.is_symlink(): shutil.rmtree(child)
                else: child.unlink()
        except FileNotFoundError:
            pass
        _mount_fuse_layer(sources[0][1], view, cache_dir, state_path,
                          [src for _name, src in sources], upper,
                          read_only=True)
        return [view]
    layer_root = Path(work).parent / "lower-layers" / f"{time.time_ns()}-{uuid.uuid4().hex[:6]}"
    boundary = []
    mountpoints = []
    try:
        for i, (name, src) in enumerate(sources):
            mp = layer_root / f"{i}-{name}"
            mp.mkdir(parents=True, exist_ok=True)
            if fuse:
                _mount_fuse_layer(src, mp, cache_dir, state_path)
            else:
                mount(src, str(mp), flags=MS_BIND)
                mount(None, str(mp), flags=MS_BIND | MS_REMOUNT | MS_RDONLY)
            boundary.append(mp)
            mountpoints.append(str(mp))
        opts = (f"lowerdir={':'.join(mountpoints)},upperdir={upper},workdir={work},"
                "redirect_dir=off,metacopy=off,index=off")
        mount("overlay", view, "overlay", options=opts)
    except BaseException as exc:
        for path in reversed(boundary):
            try:
                unmount(str(path), lazy=True)
            except OSError:
                pass
            _stop_fuse_layer(str(path))
        shutil.rmtree(layer_root, ignore_errors=True)
        raise
    return mountpoints


USER_LIB = Path("/data/user-library")
USER_LIB_MANIFEST = Path("/data/.anifin-overlay/user-mounts.json")
USER_LIB_SERIES = Path("/data/.anifin-overlay/user-series.json")
_USER_LIB_MOUNTED = False
QUARTER_LIB = Path("/data/quarter-library")
QUARTER_SERIES = Path("/data/.anifin-overlay/quarter-series.json")
_QUARTER_LIB_MOUNTED = False


def unmount_all_user_mounts():
    """Compatibility no-op; user-library is one FUSE path projection."""
    global _USER_LIB_MOUNTED
    if _USER_LIB_MOUNTED:
        try:
            unmount(str(USER_LIB), lazy=True)
        except OSError:
            pass
        _stop_fuse_layer(str(USER_LIB))
        _USER_LIB_MOUNTED = False


def unmount_all_quarter_mounts():
    global _QUARTER_LIB_MOUNTED
    if _QUARTER_LIB_MOUNTED:
        try:
            unmount(str(QUARTER_LIB), lazy=True)
        except OSError:
            pass
        _stop_fuse_layer(str(QUARTER_LIB))
        _QUARTER_LIB_MOUNTED = False


def sync_quarter_mounts(lower=None, official=None, upper=None):
    """Expose quarterly anime libraries through a series-aggregated FUSE view."""
    global _QUARTER_LIB_MOUNTED
    QUARTER_LIB.mkdir(parents=True, exist_ok=True)
    if _QUARTER_LIB_MOUNTED or not _fuse_usable():
        return
    lower = str(lower or os.environ.get("ANIFIN_BUILTIN_ROOT", "/app/builtin_meta"))
    upper = str(upper or "/data/.anifin-overlay/upper")
    official_root = official or os.environ.get(
        "ANIFIN_OFFICIAL_META_ROOT", "/data/meta-git/worktree")
    sources = _layer_sources(lower, None, official_root, "official")
    _mount_fuse_layer(sources[-1][1], str(QUARTER_LIB),
                      os.environ.get("ANIFIN_META_IMAGE_CACHE", ""),
                      _state_for_official(official_root),
                      [src for _name, src in sources], upper,
                      "", str(QUARTER_SERIES), read_only=True)
    _QUARTER_LIB_MOUNTED = True


def sync_user_mounts(lower=None, official=None, upper=None):
    """Expose followed paths through one filtered FUSE view of the same two layers."""
    global _USER_LIB_MOUNTED
    USER_LIB.mkdir(parents=True, exist_ok=True)
    if _USER_LIB_MOUNTED or not _fuse_usable():
        return
    lower = str(lower or os.environ.get("ANIFIN_BUILTIN_ROOT", "/app/builtin_meta"))
    upper = str(upper or "/data/.anifin-overlay/upper")
    sources = _layer_sources(lower, None, official or os.environ.get(
        "ANIFIN_OFFICIAL_META_ROOT", "/data/meta-git/worktree"), "official")
    _mount_fuse_layer(sources[-1][1], str(USER_LIB),
                      os.environ.get("ANIFIN_META_IMAGE_CACHE", ""),
                      _state_for_official(official or os.environ.get(
                          "ANIFIN_OFFICIAL_META_ROOT", "/data/meta-git/worktree")),
                      [src for _name, src in sources], upper,
                      str(USER_LIB_MANIFEST), str(USER_LIB_SERIES),
                      read_only=True)
    _USER_LIB_MOUNTED = True


def import_legacy_writable_data(upper, storage="/data/.anifin-overlay"):
    """Copy old local/user-library data into upper once, preserving existing upper files."""
    upper = Path(upper)
    marker = Path(storage) / ".legacy-metadata-imported"
    if marker.exists():
        return
    roots = [Path(os.environ.get("ANIFIN_META_LOCAL_ROOT", "/data/meta-local")),
             Path(os.environ.get("ANIFIN_USER_LIBRARY_UPPER_ROOT", "/data/user-library-upper"))]
    roots = [p for p in roots if p.is_dir() and p.resolve() != upper.resolve()]
    upper.mkdir(parents=True, exist_ok=True)
    original = set()
    for root, _dirs, files in os.walk(upper, followlinks=False):
        for name in files:
            original.add(os.path.relpath(os.path.join(root, name), upper))
    upper_real = os.path.realpath(upper)
    for legacy in roots:
        for root, dirs, files in os.walk(legacy, followlinks=False):
            rel_dir = os.path.relpath(root, legacy)
            dest_dir = upper / ("" if rel_dir == "." else rel_dir)
            try:
                if os.path.commonpath((os.path.realpath(dest_dir), upper_real)) != upper_real:
                    dirs[:] = []
                    continue
            except ValueError:
                dirs[:] = []
                continue
            dest_dir.mkdir(parents=True, exist_ok=True)
            for name in dirs:
                src = Path(root) / name
                if src.is_symlink():
                    dst = dest_dir / name
                    if not dst.exists() and not dst.is_symlink():
                        dst.symlink_to(os.readlink(src))
            for name in files:
                src, dst = Path(root) / name, dest_dir / name
                rel = os.path.relpath(dst, upper)
                if rel in original:
                    continue
                try:
                    st = src.lstat()
                except OSError:
                    continue
                if stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0:
                    portable = dst.with_name(".wh." + dst.name)
                    portable.touch(exist_ok=True)
                elif stat.S_ISLNK(st.st_mode):
                    if dst.exists() or dst.is_symlink():
                        dst.unlink()
                    dst.symlink_to(os.readlink(src))
                elif stat.S_ISREG(st.st_mode):
                    shutil.copy2(src, dst)
                else:
                    continue
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("imported", encoding="utf-8")


def _file_mtime(path):
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return None


def _write_mount_marker(path, official, base, priority=None, local=None):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if official and Path(official).is_dir():
            value = os.path.basename(os.path.realpath(official))
        else:
            value = "base"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(value, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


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


def restore_quarter_whiteout(upper, name):
    """Remove only a quarter whiteout while the overlay is detached."""
    if not re.fullmatch(r"\d{4}年-(冬季番|春季番|夏季番|秋季番)", name or ""):
        raise ValueError("季度目录名不合法")
    path = Path(upper) / "动漫" / name
    portable = Path(upper) / "动漫" / (".wh." + name)
    try:
        info = path.lstat()
        valid = (stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == 0
                 and os.minor(info.st_rdev) == 0)
    except FileNotFoundError:
        valid = False
    if not valid and not portable.is_file():
        raise ValueError("季度路径不是 OverlayFS 删除标记")
    if valid:
        path.unlink()
    else:
        portable.unlink()


def main():
    data = Path("/data")
    key = os.environ["ANIFIN_CODE_KEY"]
    runtime = data / ".anifin-runtime" / key
    lower = Path(os.environ["ANIFIN_BUILTIN_ROOT"])
    official = os.environ.get("ANIFIN_OFFICIAL_META_ROOT", "/data/meta-git/worktree")
    reload_file = Path(os.environ.get("ANIFIN_META_RELOAD_FILE", "/data/.anifin-overlay/reload"))
    mount_marker = Path(os.environ.get("ANIFIN_META_MOUNT_MARKER", "/data/.anifin-overlay/mounted_version"))
    wait_ready(runtime / ".ready")
    view = data / "meta-view"
    storage = data / ".anifin-overlay"
    mounted = False
    mounted_lowers = []
    last_reload_mtime = None
    children = []
    stopping = False
    if _fuse_requested(lower) and not _fuse_usable():
        print("元数据 FUSE 不可用（缺少 /dev/fuse 或 fusepy），回退原始元数据层；新布局下图片不可见",
              file=sys.stderr, flush=True)

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    def do_mount():
        nonlocal mounted, mounted_lowers, last_reload_mtime
        priority = "official"
        import_legacy_writable_data(storage / "upper", storage)
        mounted_lowers = mount_overlay(lower, storage / "upper", storage / "work", view,
                                       official=official, priority=priority)
        mounted = True
        sync_user_mounts(lower, official, storage / "upper")
        sync_quarter_mounts(lower, official, storage / "upper")
        last_reload_mtime = _file_mtime(reload_file)
        _write_mount_marker(mount_marker, official, lower)

    def do_reload(before_mount=None):
        """Recompose the read-only Git/base layers."""
        nonlocal mounted, mounted_lowers
        unmount_all_user_mounts()
        unmount_all_quarter_mounts()
        old_lowers = list(mounted_lowers)
        try:
            unmount(view, lazy=True)
        except OSError as exc:
            raise RuntimeError(f"Overlay reload: detach view: {exc}") from exc
        for path in old_lowers:
            try:
                unmount(path, lazy=True)
            except OSError as exc:
                print(f"Overlay reload: detach lower {path}: {exc}", file=sys.stderr, flush=True)
            _stop_fuse_layer(path)
            try:
                Path(path).parent.rmdir()
            except OSError:
                pass
        mounted_lowers = []
        mounted = False
        try:
            if before_mount:
                before_mount()
        finally:
            do_mount()
        print("Metadata view reloaded: official=%s base=%s" % (
            os.path.realpath(official) if Path(official).is_dir() else "base",
            os.path.realpath(lower)), flush=True)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    env = os.environ.copy()
    env["PYTHONHOME"] = str(runtime / "python")
    env["LD_LIBRARY_PATH"] = str(runtime / "python/lib")
    env["PYTHONUNBUFFERED"] = "1"
    meta_git_root = runtime / "meta_git"
    if not (meta_git_root / "base.git").is_dir():
        nested = sorted(meta_git_root.glob("**/base.git"), key=lambda p: len(p.parts))
        if nested:
            meta_git_root = nested[0].parent
    if (meta_git_root / "base.git").is_dir():
        env["ANIFIN_META_GIT_BASE"] = str(meta_git_root)
    env["ANIFIN_META_ROOT_DIR"] = str(data / "meta-git")
    env["ANIFIN_OFFICIAL_META_ROOT"] = str(data / "meta-git" / "worktree")
    try:
        init_code = "import sys; sys.path.insert(0, %r); import meta_git; r=meta_git.ensure_image_base(log=print); print(r); raise SystemExit(0 if r.get('ok') else 1)" % str(runtime / "app")
        initialized = subprocess.run([str(runtime / "python/bin/python"), "-c", init_code],
                                     env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, timeout=300)
        print(initialized.stdout, end="", flush=True)
        if initialized.returncode:
            print("Git 元数据 lower 初始化失败，将使用镜像 base", file=sys.stderr, flush=True)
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
        do_mount()
        # Jellyfin runs in this namespace and reads the same mounted view.
        preserve_server_id("/config", data)
        # The plugin files live in Jellyfin's persistent data volume, not in the
        # staged executable runtime under /data/.anifin-jellyfin-runtime.
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
        try:
            import jf_libraries
            jf_libraries.prepare_user_library_early(log=print)
        except Exception as exc:                # noqa: BLE001
            print("启动前用户库投影刷新失败：%s" % str(exc)[:160],
                  file=sys.stderr, flush=True)
        danmu_restart_file = data / ".anifin-overlay" / "danmu-restart"
        try:
            import danmu_plugin
            result = danmu_plugin.sync_from_config(os.environ.get("CHASEANIME_CFG", "/data/config.json"), "/config")
            if result.get("installed") or result.get("changed"):
                print("Danmu 插件已同步到 Jellyfin 数据目录", flush=True)
        except Exception as exc:
            print("Danmu 插件同步失败：%s" % str(exc)[:160], file=sys.stderr, flush=True)
        last_danmu_restart = _file_mtime(danmu_restart_file)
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
        jellyfin_cmd = [str(jf_runtime / "jellyfin/jellyfin")]
        def start_jellyfin(reason):
            nonlocal jellyfin_child
            jellyfin_child = subprocess.Popen(jellyfin_cmd, env=jf_env)
            print(f"[supervisor] Jellyfin started pid={jellyfin_child.pid}; reason={reason}",
                  flush=True)

        def stop_jellyfin():
            if jellyfin_child.poll() is None:
                jellyfin_child.terminate()
                try:
                    jellyfin_child.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    jellyfin_child.kill()
                    jellyfin_child.wait()

        start_jellyfin("initial start")
        last_fuse_probe = 0.0
        while not stopping and children[0].poll() is None:
            now = time.monotonic()
            if now - last_fuse_probe >= 5:
                last_fuse_probe = now
                failures = _fuse_mount_failures()
                if failures:
                    try:
                        _recover_fuse_mounts(
                            failures, stop_jellyfin, do_reload,
                            lambda reason: start_jellyfin(reason) if not stopping else None,
                            log=lambda message: print(message, file=sys.stderr, flush=True))
                    except Exception as exc:
                        return 1
                    continue
            if jellyfin_child.poll() is not None:
                rc = jellyfin_child.returncode
                _restart_jellyfin_after_exit(
                    rc, start_jellyfin, lambda: stopping, sleep_fn=time.sleep,
                    log=lambda message: print(message, file=sys.stderr, flush=True))
                continue
            dm = _file_mtime(danmu_restart_file)
            if dm is not None and dm != last_danmu_restart:
                last_danmu_restart = dm
                stop_jellyfin()
                if stopping:
                    break
                start_jellyfin("Danmu plugin configuration changed")
                print("Jellyfin 已重启以加载 Danmu 插件配置", flush=True)
            # Restore requests are handled only while the overlay is detached.
            for request in sorted(storage.glob("restore-*.request")):
                result = request.with_suffix(".result")
                try:
                    name = json.loads(request.read_text(encoding="utf-8"))["quarter"]
                    do_reload(lambda: restore_quarter_whiteout(storage / "upper", name))
                    response = {"ok": True}
                except Exception as exc:
                    response = {"ok": False, "error": str(exc)[:160]}
                try:
                    temp = result.with_suffix(".tmp")
                    temp.write_text(json.dumps(response), encoding="utf-8")
                    os.replace(temp, result)
                    request.unlink(missing_ok=True)
                except OSError as exc:
                    print(f"Overlay restore response: {exc}", file=sys.stderr, flush=True)
            rm = _file_mtime(reload_file)
            if rm is not None and rm != last_reload_mtime:
                last_reload_mtime = rm
                try:
                    do_reload()
                except Exception as exc:  # noqa: BLE001
                    print(f"Overlay reload failed: {exc}", file=sys.stderr, flush=True)
                    stopping = True
                    for child in children:
                        if child.poll() is None:
                            child.terminate()
                    return 1
            time.sleep(1)
        return 0 if stopping else 1
    finally:
        jellyfin_child = locals().get("jellyfin_child")
        if jellyfin_child is not None and jellyfin_child.poll() is None:
            jellyfin_child.terminate()
            try:
                jellyfin_child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                jellyfin_child.kill()
                jellyfin_child.wait()
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        paths = ([view] + list(mounted_lowers)) if mounted else []
        unmount_all_user_mounts()
        unmount_all_quarter_mounts()
        for path in paths:
            try:
                unmount(path, lazy=True)
            except OSError as exc:
                print(f"Unmount {path}: {exc}", file=sys.stderr, flush=True)
            _stop_fuse_layer(path)


if __name__ == "__main__":
    sys.exit(main())
