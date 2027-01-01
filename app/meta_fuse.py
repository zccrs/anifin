"""Read-only FUSE view over metadata layers with on-demand image mapping.

A metadata layer contains text files plus ``<image>.anifin-stat`` sidecars and
no image binaries. This filesystem hides sidecars and exposes each sidecar as
the virtual image file described by it:

- ``getattr``/``readdir`` use the sidecar's size/mtime/mode without downloading
- ``open``/``read`` resolve the synced state media raw URL, download and cache

The FUSE mount can merge read-only lower roots with a persistent writable
upper. The same backing upper is shared by the metadata view and user-library
path projection.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import queue
import threading
import time
import urllib.request
import uuid
import ctypes

try:  # fusepy is optional for unit tests and non-FUSE environments.
    from fuse import FuseOSError as _FuseOSError
except Exception:  # pragma: no cover - exercised only without fusepy
    class _FuseOSError(OSError):
        def __init__(self, err):
            super().__init__(err)
            self.errno = err

import meta_manifest as MM
import meta_stat as MS

FuseOSError = _FuseOSError
DEFAULT_CACHE_DIR = "/data/.anifin-image-cache"
DEFAULT_TIMEOUT = 30.0
WORK_CATEGORIES = ("动漫", "电视剧", "电影")
# Derived episode NFOs are virtual files; keep their mtime newer than any
# previously scanned item so Jellyfin re-reads season/episode after upgrades.
VIRTUAL_EPISODE_NFO_MTIME = 1798694400  # 2026-12-31 13:20 +0800
EPISODE_MEDIA_EXTS = (".strm", ".mkv", ".mp4", ".avi", ".m4v", ".mov",
                      ".webm", ".ts", ".m2ts", ".flv", ".wmv")
_SEASON_EP_RE = re.compile(r"S(\d+)E(\d+)", re.I)


class FuseNotifier:
    """Best-effort FUSE cache invalidations via fusepy's loaded libfuse.

    libfuse's notify calls must not run synchronously inside a filesystem
    callback. Callers enqueue work here; a small daemon worker performs the
    actual libfuse calls after the callback has returned. When fusepy or a
    required libfuse symbol is unavailable the notifier degrades to a no-op and
    logs once, never raising into the FUSE operation.
    """
    _REQUIRED = (
        "fuse_get_context",
        "fuse_get_session",
        "fuse_session_next_chan",
        "fuse_lowlevel_notify_inval_inode",
        "fuse_lowlevel_notify_inval_entry",
        "fuse_lowlevel_notify_delete",
    )

    def __init__(self, log=None, mountpoint=None, delay=0.02):
        self._log_fn = log or (lambda _msg: None)
        self.mountpoint = os.path.abspath(str(mountpoint)) if mountpoint else ""
        self.delay = max(0.0, float(delay or 0))
        self.lib = None
        self.session = None
        self.channel = None
        self.disabled = False
        self._logged = False
        self._closed = False
        self._queue = queue.Queue()
        self._worker = None
        self._worker_lock = threading.Lock()
        self._ino_lock = threading.Lock()
        self._ino_cache = {}

    def _log_once(self, message):
        if self._logged:
            return
        self._logged = True
        try:
            self._log_fn(message)
        except Exception:
            pass

    def _disable(self, message):
        # Missing fusepy/libfuse context is expected outside a live FUSE
        # callback (and on builds without the optional notify symbols). Keep
        # this best-effort path quiet; it must never turn a successful file
        # operation into a startup warning.
        self.disabled = True
        self.channel = None
        self.session = None

    @staticmethod
    def _ptr_int(value):
        if isinstance(value, ctypes.c_void_p):
            return value.value or 0
        if hasattr(value, "value") and not isinstance(value, int):
            value = value.value
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _fuse_ptr(ctx):
        if ctx is None:
            return None
        contents = getattr(ctx, "contents", None)
        value = (getattr(contents, "fuse", None) if contents is not None
                 else getattr(ctx, "fuse", None))
        if value is None:
            value = ctx
        if isinstance(value, ctypes.c_void_p):
            value = value.value
        elif hasattr(value, "value") and not isinstance(value, int):
            value = value.value
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        return value or None

    def _configure(self):
        import fuse  # local import: fuse is optional for unit tests
        lib = getattr(fuse, "_libfuse", None)
        if lib is None:
            raise RuntimeError("fuse._libfuse unavailable")
        missing = [name for name in self._REQUIRED if not hasattr(lib, name)]
        if missing:
            raise RuntimeError("libfuse missing: " + ", ".join(missing))
        ctx_fn = lib.fuse_get_context
        if hasattr(ctx_fn, "argtypes"):
            ctx_fn.argtypes = []
        if hasattr(ctx_fn, "restype") and not ctx_fn.restype:
            ctx_fn.restype = ctypes.c_void_p
        lib.fuse_get_session.argtypes = [ctypes.c_void_p]
        lib.fuse_get_session.restype = ctypes.c_void_p
        lib.fuse_session_next_chan.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.fuse_session_next_chan.restype = ctypes.c_void_p
        lib.fuse_lowlevel_notify_inval_inode.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long, ctypes.c_long]
        lib.fuse_lowlevel_notify_inval_inode.restype = ctypes.c_int
        lib.fuse_lowlevel_notify_inval_entry.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_size_t]
        lib.fuse_lowlevel_notify_inval_entry.restype = ctypes.c_int
        lib.fuse_lowlevel_notify_delete.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_char_p, ctypes.c_size_t]
        lib.fuse_lowlevel_notify_delete.restype = ctypes.c_int
        return lib

    def capture(self):
        """Capture the live libfuse channel; call only from an FUSE callback."""
        if self._closed or self.disabled:
            return False
        if self.channel is not None:
            return True
        try:
            lib = self._configure()
            ctx = lib.fuse_get_context()
            fuse_ptr = self._fuse_ptr(ctx)
            if not fuse_ptr:
                raise RuntimeError("fuse_get_context returned empty context")
            session = lib.fuse_get_session(ctypes.c_void_p(fuse_ptr))
            if not session:
                raise RuntimeError("fuse_get_session returned NULL")
            channel = lib.fuse_session_next_chan(ctypes.c_void_p(session), None)
            if not channel:
                raise RuntimeError("fuse_session_next_chan returned NULL")
            self.lib = lib
            self.session = self._ptr_int(session)
            self.channel = self._ptr_int(channel)
            if not self.session or not self.channel:
                raise RuntimeError("libfuse returned empty session/channel")
            self._ensure_worker()
            return True
        except Exception as exc:
            self._disable("FUSE notify unavailable: " + str(exc)[:160])
            return False

    def _ensure_worker(self):
        if self._worker is not None and self._worker.is_alive():
            return
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._loop, name="fuse-notifier", daemon=True)
            self._worker.start()

    def _submit(self, kind, *args):
        if self.disabled or self._closed or self.channel is None:
            return False
        self._ensure_worker()
        self._queue.put((kind, args))
        return True

    def inval_inode(self, ino, off=0, length=0):
        """Invalidate an inode (numeric or path resolved after callback returns)."""
        return self._submit("inode", ino, off, length)

    def inval_entry(self, parent, name):
        """Invalidate parent attrs and dentry (parent may be path or inode)."""
        return self._submit("entry", parent, name)

    def inval_delete(self, parent, child, name):
        """Delete dentry when child matches (path or inode arguments)."""
        return self._submit("delete", parent, child, name)

    # Preserve names/helpers from the initial skeleton.
    delete = inval_delete

    def _get_channel(self):
        return self.channel if self.capture() else None

    def _resolve_ino(self, value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value or None
        if isinstance(value, ctypes.c_void_p):
            return value.value or None
        text = str(value or "").lstrip("/")
        with self._ino_lock:
            cached = self._ino_cache.get(text)
        if not self.mountpoint:
            return cached
        target = (self.mountpoint if not text else
                  os.path.join(self.mountpoint, *text.split("/")))
        try:
            st = os.lstat(target)
        except OSError:
            return cached
        ino = int(st.st_ino)
        if ino:
            with self._ino_lock:
                if len(self._ino_cache) > 4000:
                    self._ino_cache.clear()
                self._ino_cache[text] = ino
        return ino or None

    @staticmethod
    def _name_bytes(name):
        if isinstance(name, bytes):
            return name
        return os.fsencode(str(name))

    def _call(self, fn_name, *args):
        if self.disabled or self.channel is None or self.lib is None:
            return None
        try:
            rc = getattr(self.lib, fn_name)(ctypes.c_void_p(self.channel), *args)
            if isinstance(rc, int) and rc < 0 and rc not in (
                    -errno.ENOENT, -errno.ENOSYS, -errno.ENODEV, -errno.EBADF):
                self._log_once(f"FUSE {fn_name} failed: {rc}")
            return rc
        except Exception as exc:
            self._disable("FUSE notify error: " + str(exc)[:160])
            return None

    def _dispatch(self, kind, args):
        if self.disabled or self.channel is None:
            return
        if kind == "inode":
            target, off, length = args
            ino = self._resolve_ino(target)
            if ino:
                self._call("fuse_lowlevel_notify_inval_inode",
                           ctypes.c_ulong(ino), ctypes.c_long(int(off)),
                           ctypes.c_long(int(length)))
        elif kind == "entry":
            parent, name = args
            parent_ino = self._resolve_ino(parent)
            if parent_ino:
                raw = self._name_bytes(name)
                self._call("fuse_lowlevel_notify_inval_entry",
                           ctypes.c_ulong(parent_ino), ctypes.c_char_p(raw),
                           ctypes.c_size_t(len(raw)))
        elif kind == "delete":
            parent, child, name = args
            parent_ino = self._resolve_ino(parent)
            if not parent_ino:
                return
            child_ino = self._resolve_ino(child) or 0
            raw = self._name_bytes(name)
            self._call("fuse_lowlevel_notify_delete",
                       ctypes.c_ulong(parent_ino), ctypes.c_ulong(child_ino),
                       ctypes.c_char_p(raw), ctypes.c_size_t(len(raw)))

    def _loop(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                if self.delay:
                    time.sleep(self.delay)
                if self.disabled or self._closed or self.channel is None:
                    continue
                kind, args = item
                try:
                    self._dispatch(kind, args)
                except Exception as exc:
                    self._disable("FUSE notify error: " + str(exc)[:160])
            finally:
                self._queue.task_done()

    def flush(self, timeout=1.0):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.005)
        return self._queue.unfinished_tasks == 0

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.channel = None
        self.session = None
        worker = self._worker
        if worker is not None and worker.is_alive():
            self._queue.put(None)
        self._worker = None


class ImageFilesystem:
    """Minimal FUSE operations backed by a metadata directory."""

    def __init__(self, root, owner=None, cache_dir=None,
                 mirror="github", mirror_url="", timeout=DEFAULT_TIMEOUT,
                 fetch=None, log=None, config_path=None, state_path=None,
                 lower_roots=None, upper=None, visible_manifest=None,
                 series_map=None, mountpoint="", notifier=None, read_only=False,
                 mapping_poll_interval=0.5):
        self.root = os.path.abspath(str(root))
        self.lower_roots = [os.path.abspath(str(p)) for p in (lower_roots or [root])]
        self.upper = os.path.abspath(str(upper)) if upper else ""
        self.read_only = bool(read_only)
        self.visible_manifest = str(visible_manifest or "")
        self.mountpoint = os.path.abspath(str(mountpoint)) if mountpoint else ""
        self._notify_logged = False
        self._visible_cache_key = object()
        self._visible_paths = None
        if self.upper:
            os.makedirs(self.upper, exist_ok=True)
        self.state_path = str(state_path or "")
        self.config_path = config_path or os.environ.get("CHASEANIME_CFG", "/data/config.json")
        self.owner = str(owner or "").strip()
        if not mirror or mirror == "github":
            cfg_mirror, cfg_url = MM.configured_network(config_path=self.config_path)
            mirror = mirror or cfg_mirror
            mirror_url = mirror_url or cfg_url
        self.mirror = mirror or "github"
        self.mirror_url = mirror_url or ""
        self.cache_dir = os.path.abspath(cache_dir or os.environ.get("ANIFIN_META_IMAGE_CACHE", DEFAULT_CACHE_DIR))
        self._cache_sweep_lock = threading.Lock()
        self._cache_last_sweep = 0.0
        self._cache_sweep_interval = 6 * 60 * 60
        self.timeout = timeout
        self._fetch = fetch
        self._log = log or (lambda _msg: None)
        self._stat_cache = {}
        self._stat_lock = threading.Lock()
        self._locks = {}
        self._locks_guard = threading.Lock()
        self._fhs = {}
        self._fh_next = 1
        self._fh_lock = threading.Lock()
        self._validated = set()
        self._validated_lock = threading.Lock()
        self._verify_lock = threading.Lock()
        self._verify_pending = set()
        self._verify_queue = queue.Queue()
        self._verify_worker = None
        self.notifier = (notifier if notifier is not None else
                         FuseNotifier(log=self._log, mountpoint=self.mountpoint))
        self.series_map_path = str(series_map or "")
        self._mapping_state_key = None
        self._mapping_snapshot = None
        self._series_by_dir = {}
        self._series_nfo_overrides = set()
        self._episode_map_cache = {}
        self._hidden_paths = ()
        self._mapping_stop = None
        self._mapping_thread = None
        self._mapping_poll_interval = max(0.05, float(mapping_poll_interval or 0.5))
        self._refresh_mappings(notify=False)
        if self.visible_manifest or self.series_map_path:
            self._start_mapping_watcher()

    # -- path resolution ---------------------------------------------------
    def _rel(self, path):
        raw = str(path or "/")
        if not raw.startswith("/"):
            raw = "/" + raw
        parts = []
        for part in raw.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise FuseOSError(errno.EINVAL)
            parts.append(part)
        return "/".join(parts)

    def _abs(self, rel):
        return os.path.join(self.root, *rel.split("/")) if rel else self.root

    def _upper_abs(self, rel):
        return os.path.join(self.upper, *rel.split("/")) if rel else self.upper

    def _whiteout(self, rel):
        parent, name = rel.rsplit("/", 1) if "/" in rel else ("", rel)
        return os.path.join(self._upper_abs(parent), ".wh." + name)

    def _legacy_whiteout(self, rel):
        """Read marker files written by the first FUSE prototype."""
        return self._upper_abs(".wh." + rel)

    def _work_dir_rel(self, rel):
        """Return the work directory (category/quarter/work) containing rel."""
        rel = self._rel(rel)
        parts = rel.split("/") if rel else []
        if len(parts) >= 3 and parts[0] in WORK_CATEGORIES:
            return "/".join(parts[:3])
        return ""

    def _upper_path_exists(self, rel):
        if not self.upper or not rel:
            return False
        try:
            return os.path.lexists(self._upper_abs(rel))
        except OSError:
            return False

    def _lower_dir_exists(self, rel):
        for root in self.lower_roots:
            candidate = os.path.join(root, *rel.split("/")) if rel else root
            try:
                if self._is_whiteout_device(candidate):
                    continue
                if os.path.isdir(candidate):
                    return True
            except OSError:
                continue
        return False

    def _work_dir_visible(self, rel):
        """Upper content is exposed only when the work dir exists in lower.

        A work deleted from the Git lower must not reappear from stale upper
        files. Upper data itself is never removed. Parent category/quarter
        directories are not gated here.
        """
        work = self._work_dir_rel(rel)
        if not work:
            return True
        if self._lower_dir_exists(work):
            return True
        return not self._upper_path_exists(work)

    def _series_root_visible(self, entry):
        root = str(entry.get("root_path") or "")
        if str(entry.get("kind") or "") == "movie":
            return self._work_dir_visible(root) and (
                self._lower_dir_exists(root) or self._upper_path_exists(root))
        if self._lower_dir_exists(root):
            return True
        if self._upper_path_exists(root) or self._upper_path_exists(entry.get("dir") or ""):
            return False
        return True

    def _copy_up(self, rel, res, deep_dir=False):
        """Materialize an upper copy before writing content or metadata."""
        dest = self._upper_abs(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if not os.path.lexists(dest):
            kind = res.get("kind") if res else None
            if kind == "virtual":
                shutil.copyfile(self.ensure_cached(rel, res["doc"]), dest)
            elif kind == "dir":
                if deep_dir:
                    shutil.copytree(res["abs"], dest, dirs_exist_ok=True)
                else:
                    os.makedirs(dest, exist_ok=True)
            elif kind == "link":
                os.symlink(os.readlink(res["abs"]), dest)
            else:
                shutil.copy2(res["abs"], dest, follow_symlinks=False)
        try:
            os.unlink(self._whiteout(rel))
        except FileNotFoundError:
            pass
        return dest

    @staticmethod
    def _is_whiteout_device(path):
        try:
            st = os.lstat(path)
            return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0
        except OSError:
            return False

    def _read_stat(self, rel):
        try:
            rel = MS.normalize_rel(rel)
        except ValueError:
            return None
        sidecar = ""
        for root in self.lower_roots:
            candidate = os.path.join(root, *rel.split("/")) + MS.STAT_SUFFIX
            if os.path.isfile(candidate):
                sidecar = candidate
                break
        if not sidecar:
            return None
        try: st = os.stat(sidecar)
        except OSError: return None
        key = (sidecar, st.st_mtime_ns, st.st_size)
        with self._stat_lock:
            hit = key in self._stat_cache
            cached = self._stat_cache.get(key)
        if hit:
            return cached
        else:
            doc = MS.parse_stat_file(sidecar)
            if doc is None:
                with self._stat_lock:
                    self._stat_cache[key] = None
                return None
            if doc.get("media_path") != rel:
                self._log(f"忽略路径不一致的 sidecar: {sidecar}")
                with self._stat_lock:
                    self._stat_cache[key] = None
                return None
            with self._stat_lock:
                if len(self._stat_cache) > 4000:
                    self._stat_cache.clear()
                self._stat_cache[key] = doc
        return doc

    def _resolve_real(self, rel):
        rel = self._rel(rel)
        if not rel:
            try:
                st = os.stat(self.root)
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO)
            return {"kind": "dir", "rel": "", "real_rel": "", "abs": self.root, "stat": st}
        name = rel.rsplit("/", 1)[-1]
        if MS.is_stat_name(name):
            return None
        if not self._work_dir_visible(rel):
            return None
        if self.upper:
            up = self._upper_abs(rel)
            if os.path.lexists(self._whiteout(rel)) or os.path.lexists(self._legacy_whiteout(rel)):
                return None
            if os.path.lexists(up):
                if self._is_whiteout_device(up):
                    return None
                st = os.lstat(up)
                kind = "dir" if stat.S_ISDIR(st.st_mode) else "link" if stat.S_ISLNK(st.st_mode) else "real"
                return {"kind": kind, "rel": rel, "real_rel": rel, "abs": up, "stat": st}
        abs_path = ""
        for root in self.lower_roots:
            candidate = os.path.join(root, *rel.split("/"))
            if os.path.lexists(candidate):
                # Git materialization can encode deletions as 0,0 device
                # whiteouts in a lower layer. They hide the path just like
                # upper-layer whiteouts; never expose them as real files.
                if self._is_whiteout_device(candidate):
                    return None
                abs_path = candidate
                break
        if not abs_path:
            abs_path = self._abs(rel)
        try:
            st = os.lstat(abs_path)
        except FileNotFoundError:
            st = None
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                st = None
            else:
                raise FuseOSError(exc.errno or errno.EIO)
        if st is not None:
            if stat.S_ISDIR(st.st_mode):
                return {"kind": "dir", "rel": rel, "real_rel": rel, "abs": abs_path, "stat": st}
            if stat.S_ISLNK(st.st_mode):
                return {"kind": "link", "rel": rel, "real_rel": rel, "abs": abs_path, "stat": st}
            return {"kind": "real", "rel": rel, "real_rel": rel, "abs": abs_path, "stat": st}
        doc = self._read_stat(rel)
        if doc:
            return {"kind": "virtual", "rel": rel, "real_rel": rel, "abs": abs_path, "doc": doc}
        return None

    def _series_entry_for(self, rel):
        best = None
        for d, entry in self._series_by_dir.items():
            if rel == d or rel.startswith(d + "/"):
                if best is None or len(d) > len(best[0]):
                    best = (d, entry)
        return best[1] if best else None

    def _series_nfo_hidden(self, entry):
        target = entry["root_path"] + "/tvshow.nfo"
        if os.path.lexists(self._whiteout(target)):
            return True
        return bool(self.upper and self._is_whiteout_device(self._upper_abs(target)))

    def _series_nfo_res(self, rel, entry):
        content = str(entry.get("nfo") or "").encode("utf-8")
        try:
            mtime = int(os.stat(self.series_map_path).st_mtime)
        except OSError:
            mtime = int(entry.get("mtime") or time.time())
        return {
            "kind": "series_nfo", "rel": rel,
            "real_rel": entry["root_path"] + "/tvshow.nfo",
            "series": entry, "content": content,
            "stat": {
                "st_mode": stat.S_IFREG | 0o644,
                "st_nlink": 1,
                "st_uid": os.getuid(),
                "st_gid": os.getgid(),
                "st_size": len(content),
                "st_atime": mtime,
                "st_mtime": mtime,
                "st_ctime": mtime,
            },
        }

    @staticmethod
    def _set_nfo_tag(text, tag, value):
        pat = re.compile(rf"<{tag}(?:\s[^>]*)?>.*?</{tag}>", re.I | re.S)
        line = f"<{tag}>{value}</{tag}>"
        if pat.search(text):
            return pat.sub(lambda _m: line, text, count=1)
        m = re.search(r"(</episodedetails>\s*)$", text, re.I | re.S)
        if m:
            return text[:m.start()] + f"  {line}\n" + text[m.start():]
        return text.rstrip() + "\n" + line + "\n"

    def _episode_cache_signature(self, targets):
        """Signature over every layer's target dir and episode files."""
        layers = ([("upper", self.upper)] if self.upper else [])
        layers.extend(("lower%d" % i, root) for i, root in enumerate(self.lower_roots))
        sig = []
        for target in targets:
            dir_sig = []
            for tag, root in layers:
                abs_dir = os.path.join(root, *target.split("/")) if target else root
                try:
                    st = os.stat(abs_dir)
                except OSError:
                    dir_sig.append((tag, None, None, None))
                else:
                    dir_sig.append((tag, st.st_mtime_ns, st.st_ino, st.st_size))
            file_sig = []
            for name in sorted(self._dir_names(target, apply_visible=False)):
                low = name.lower()
                if not (low.endswith(".nfo") or low.endswith(EPISODE_MEDIA_EXTS)):
                    continue
                if low in ("tvshow.nfo", "season.nfo"):
                    continue
                real = self._resolve_real(target + "/" + name)
                st = real.get("stat") if real and real.get("kind") != "dir" else None
                file_sig.append((name,
                                 getattr(st, "st_mtime_ns", None),
                                 getattr(st, "st_size", None)))
            sig.append((target, tuple(dir_sig), tuple(file_sig)))
        return tuple(sig)

    def _episode_key(self, name, target=None):
        low = str(name or "").lower()
        fm = re.search(r"S\d+E(\d+)", low, re.I)
        if fm:
            return ("n", int(fm.group(1)))
        if target and low.endswith(".nfo"):
            real = self._resolve_real(target + "/" + name)
            text = ""
            if real and real.get("kind") != "dir":
                try:
                    with open(real["abs"], "rb") as fh:
                        text = fh.read(256 * 1024).decode("utf-8", errors="ignore")
                except OSError:
                    text = ""
            em = re.search(r"<episode(?:\s[^>]*)?>\s*(\d+)\s*</episode>",
                           text, re.I | re.S)
            if em:
                return ("n", int(em.group(1)))
        stem = os.path.splitext(os.path.basename(str(name or "")))[0]
        return ("f", stem)

    def _episode_map_for(self, vname, targets, force=False):
        """Map (target, original episode key) to a collision-free virtual episode."""
        m = re.fullmatch(r"(?i)Season\s+0*(\d+)", str(vname or ""))
        if not m:
            return None, {}
        vsn = int(m.group(1))
        key = (tuple(targets), str(vname))
        sig = self._episode_cache_signature(targets)
        cached = self._episode_map_cache.get(key)
        if not force and cached and cached[0] == sig:
            return vsn, cached[1]
        target_maps = {}
        offset = 0
        for target in targets:
            names = self._dir_names(target, apply_visible=False)
            keys = {}
            for name in sorted(names):
                low = name.lower()
                if low in ("tvshow.nfo", "season.nfo"):
                    continue
                if not (low.endswith(".nfo") or low.endswith(EPISODE_MEDIA_EXTS)):
                    continue
                keys[name] = self._episode_key(name, target)
            distinct = sorted(
                set(keys.values()),
                key=lambda k: (0, k[1], "") if k[0] == "n" else (1, 0, k[1]))
            pos = {k: i + 1 for i, k in enumerate(distinct)}
            target_maps[target] = {k: offset + p for k, p in pos.items()}
            offset += len(distinct)
        self._episode_map_cache[key] = (sig, target_maps)
        return vsn, target_maps

    def _episode_virtual_name(self, name, vsn, target_maps, target):
        if not vsn:
            return name
        m = _SEASON_EP_RE.search(name)
        if not m:
            return name
        v_ep = (target_maps.get(target) or {}).get(("n", int(m.group(2))))
        if v_ep is None:
            return name
        return _SEASON_EP_RE.sub(f"S{int(vsn):02d}E{int(v_ep):02d}", name, count=1)

    def _season_virtual_entries(self, entry, vname, targets):
        """(virtual_name, target, real_name) including synthetic episode NFOs."""
        vsn, target_maps = self._episode_map_for(vname, targets)
        entries = []
        for target in targets:
            names = self._dir_names(target, apply_visible=False)
            real_to_virtual = {}
            for name in names:
                vn = self._episode_virtual_name(name, vsn, target_maps, target)
                real_to_virtual[name] = vn
                entries.append((vn, target, name))
            nfo_stems = {n[:-4].lower() for n in names if n.lower().endswith(".nfo")}
            vnfo_stems = {v[:-4].lower() for v in real_to_virtual.values()
                          if v.lower().endswith(".nfo")}
            for name, vn in real_to_virtual.items():
                if not name.lower().endswith(EPISODE_MEDIA_EXTS):
                    continue
                if (os.path.splitext(name)[0].lower() in nfo_stems
                        or os.path.splitext(vn)[0].lower() in vnfo_stems):
                    continue
                entries.append((os.path.splitext(vn)[0] + ".nfo", target, None))
        return entries

    def _resolve_virtual_tail(self, entry, vname, targets, tail):
        """Map a virtual season filename to (target, real_name, media_real)."""
        tail_low = str(tail or "").lower()
        for attempt in (0, 1):
            vsn, target_maps = self._episode_map_for(
                vname, targets, force=bool(attempt))
            for target in targets:
                for name in self._dir_names(target, apply_visible=False):
                    vn = self._episode_virtual_name(name, vsn, target_maps, target)
                    if vn == tail or name == tail:
                        return target, name, name
            if tail_low.endswith(".nfo"):
                stem = tail_low[:-4]
                for target in targets:
                    for name in self._dir_names(target, apply_visible=False):
                        if not name.lower().endswith(EPISODE_MEDIA_EXTS):
                            continue
                        vn = self._episode_virtual_name(name, vsn, target_maps, target)
                        if os.path.splitext(vn)[0].lower() == stem:
                            return target, None, name
        return None

    def _series_episode_nfo_res(self, rel, entry, vname, targets, target, tail,
                                real_tail=None, media_real=None):
        real_rel = target + "/" + real_tail if real_tail else target + "/" + (media_real or tail)
        real = self._resolve_real(real_rel) if real_tail else None
        raw = b""
        if real and real.get("kind") != "dir":
            try:
                with open(real["abs"], "rb") as fh:
                    raw = fh.read(1024 * 1024)
            except OSError:
                raw = b""
        elif not real_tail:
            if not media_real:
                return None
            media_real_res = self._resolve_real(target + "/" + media_real)
            if not media_real_res or media_real_res.get("kind") == "dir":
                return None
            real = media_real_res
        else:
            real = None
        vsn, target_maps = self._episode_map_for(vname, targets)
        if vsn is None:
            return None
        key_source = real_tail or media_real or tail
        ep_key = self._episode_key(key_source, target)
        target_map = target_maps.get(target) or {}
        v_ep = target_map.get(ep_key)
        if v_ep is None:
            vsn, target_maps = self._episode_map_for(vname, targets, force=True)
            v_ep = (target_maps.get(target) or {}).get(ep_key)
        if v_ep is None:
            return None
        if not raw.strip():
            # Synthesized NFO for a media variant without a sibling NFO:
            # reuse the canonical NFO of the same episode when present.
            for name in self._dir_names(target, apply_visible=False):
                low = name.lower()
                if (not low.endswith(".nfo") or low in ("tvshow.nfo", "season.nfo")
                        or name == real_tail or name == tail):
                    continue
                if self._episode_key(name, target) != ep_key:
                    continue
                cand = self._resolve_real(target + "/" + name)
                if cand and cand.get("kind") != "dir":
                    try:
                        with open(cand["abs"], "rb") as fh:
                            raw = fh.read(1024 * 1024)
                    except OSError:
                        raw = b""
                if raw.strip():
                    break
        text = raw.decode("utf-8", errors="ignore")
        if not text.strip():
            text = ('<?xml version="1.0" encoding="utf-8"?>\n<episodedetails>\n'
                    f"  <season>{vsn}</season>\n  <episode>{v_ep}</episode>\n"
                    "</episodedetails>\n")
        else:
            text = self._set_nfo_tag(text, "season", vsn)
            text = self._set_nfo_tag(text, "episode", v_ep)
        content = text.encode("utf-8")
        st = real.get("stat") if real else None
        mtime = self._virtual_episode_mtime(st)
        return {
            "kind": "series_episode_nfo", "rel": rel, "real_rel": real_rel,
            "series": entry, "content": content,
            "stat": {
                "st_mode": stat.S_IFREG | 0o644,
                "st_nlink": 1,
                "st_uid": os.getuid(),
                "st_gid": os.getgid(),
                "st_size": len(content),
                "st_atime": mtime,
                "st_mtime": mtime,
                "st_ctime": mtime,
            },
        }

    def _virtual_episode_mtime(self, st):
        mtime = int(getattr(st, "st_mtime", 0)) if st is not None else 0
        if self.series_map_path:
            try:
                mtime = max(mtime, int(os.stat(self.series_map_path).st_mtime))
            except OSError:
                pass
        return max(mtime, VIRTUAL_EPISODE_NFO_MTIME)

    def _map_series_virtual(self, rel):
        entry = self._series_entry_for(rel)
        if not entry:
            return None
        d = entry["dir"]
        is_movie = str(entry.get("kind") or "") == "movie"
        if rel == d:
            return ("movie_root" if is_movie else "root", entry, None)
        rest = rel[len(d) + 1:]
        if is_movie:
            return ("map", entry, entry["root_path"] + "/" + rest)
        if rest == "tvshow.nfo":
            return ("nfo", entry, None)
        first, _sep, tail = rest.partition("/")
        m = re.fullmatch(r"(?i)Season\s+0*(\d+)", first)
        if m:
            vname = f"Season {int(m.group(1)):02d}"
            targets = entry["seasons"].get(vname)
            if not targets:
                return ("blocked", entry, None)
            if not tail:
                if len(targets) > 1:
                    return ("merged_season", entry, targets)
                return ("map", entry, targets[0])
            name = tail.rsplit("/", 1)[-1].lower()
            resolved = self._resolve_virtual_tail(entry, vname, targets, tail)
            if resolved:
                chosen, real_tail, media_real = resolved
                if "/" not in tail and tail.lower().endswith(".nfo") \
                        and name not in ("tvshow.nfo", "season.nfo"):
                    return ("episode_nfo", entry,
                            (vname, targets, chosen, tail, real_tail, media_real))
                if "/" not in tail and tail.lower().endswith(EPISODE_MEDIA_EXTS):
                    return ("episode_media", entry,
                            (vname, targets, chosen, tail, real_tail or media_real))
                if real_tail:
                    return ("map", entry, chosen + "/" + real_tail)
            if "/" not in tail and tail.lower().endswith(".nfo") \
                    and name not in ("tvshow.nfo", "season.nfo"):
                return ("episode_nfo", entry,
                        (vname, targets, targets[0], tail, None, None))
            return ("map", entry, targets[0] + "/" + tail)
        if first.lower().startswith("season"):
            return ("blocked", entry, None)
        return ("map", entry, entry["root_path"] + "/" + rest)

    def _read_visible_paths(self):
        if not self.visible_manifest:
            return None
        try:
            with open(self.visible_manifest, encoding="utf-8") as fh:
                rows = json.load(fh)
        except Exception:
            return ()
        if not isinstance(rows, list):
            return ()
        out = set()
        for value in rows:
            rel = self._norm_mapping_rel(value)
            if rel:
                out.add(rel)
        return tuple(sorted(out))

    def _read_series_map(self):
        data = {}
        if self.series_map_path:
            try:
                with open(self.series_map_path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = {}
        series = {}
        hidden = set()
        for row in data.get("series") or []:
            if not isinstance(row, dict):
                continue
            d = self._norm_mapping_rel(row.get("dir"))
            root = self._norm_mapping_rel(row.get("root_path"))
            if not d or not root:
                continue
            is_movie = str(row.get("kind") or "").strip().lower() == "movie"
            seasons = {}
            if not is_movie:
                for k, v in (row.get("seasons") or {}).items():
                    m = re.fullmatch(r"(?i)season\s+0*(\d+)", str(k).strip())
                    values = v if isinstance(v, list) else [v]
                    targets = tuple(vr for vr in (self._norm_mapping_rel(x) for x in values) if vr)
                    if not m or not targets:
                        continue
                    seasons[f"Season {int(m.group(1)):02d}"] = targets
                if not seasons:
                    continue
            hide_paths = []
            for h in row.get("hide_paths") or []:
                hr = self._norm_mapping_rel(h)
                if hr:
                    hide_paths.append(hr)
                    hidden.add(hr)
            series[d] = {
                "dir": d, "root_path": root,
                "kind": "movie" if is_movie else "series",
                "seasons": dict(sorted(
                    seasons.items(), key=lambda kv: int(kv[0].split()[-1]))),
                "hide_paths": hide_paths,
                "nfo": str(row.get("nfo") or ""),
            }
        for h in data.get("hide") or []:
            hr = self._norm_mapping_rel(h)
            if hr:
                hidden.add(hr)
        # Virtual projection roots stay visible even when the same rel is in hide.
        hidden.difference_update(series.keys())
        return series, hidden

    def _mapping_stat_key(self):
        key = []
        for path in (self.visible_manifest, self.series_map_path):
            if not path:
                key.append(("", None, None, None))
                continue
            try:
                st = os.stat(path)
                key.append((path, st.st_ino, st.st_mtime_ns, st.st_size))
            except OSError:
                key.append((path, None, None, None))
        return tuple(key)

    def _mapping_notify_snapshot(self):
        return {
            "visible": tuple(self._visible_paths) if self.visible_manifest else None,
            "hidden": tuple(self._hidden_paths or ()),
            "series": tuple(
                (d, e["root_path"], tuple(e["seasons"].items()), e["nfo"])
                for d, e in sorted(self._series_by_dir.items())),
        }

    def _notify_mapping_diff(self, old, new):
        old = old or {}
        new = new or {}
        changed = set()
        old_vis = set(old.get("visible") or ())
        new_vis = set(new.get("visible") or ())
        changed |= old_vis ^ new_vis
        changed |= set(old.get("hidden") or ()) ^ set(new.get("hidden") or ())
        if old.get("series") != new.get("series"):
            old_rows = {row[0]: row for row in old.get("series") or ()}
            new_rows = {row[0]: row for row in new.get("series") or ()}
            for d in set(old_rows) | set(new_rows):
                changed.add(d)
                for row in (old_rows.get(d), new_rows.get(d)):
                    if not row or not row[2]:
                        continue
                    changed.add(d + "/tvshow.nfo")
                    for season_name, _target in row[2]:
                        changed.add(d + "/" + season_name)
        if not changed:
            return
        dirs = set()
        entries = set()
        for path in changed:
            parts = path.split("/")
            if not parts or not parts[0]:
                continue
            entries.add(("", parts[0]))
            entries.add(("/".join(parts[:-1]), parts[-1]))
            dirs.add(path)
            for i in range(1, len(parts)):
                dirs.add("/".join(parts[:i]))
            if len(parts) > 1:
                dirs.add("/".join(parts[:-1]))
        for parent, name in sorted(entries):
            self._notify("inval_entry", parent, name)
        for d in sorted(dirs):
            if d:
                self._notify("inval_inode", d)

    def _refresh_mappings(self, force=False, notify=True):
        key = self._mapping_stat_key()
        if not force and key == self._mapping_state_key:
            return False
        visible = self._read_visible_paths()
        series, hidden = self._read_series_map()
        old_series = self._series_by_dir
        for d in list(self._series_nfo_overrides):
            if d not in series or old_series.get(d, {}).get("nfo") != series[d].get("nfo"):
                self._series_nfo_overrides.discard(d)
        old_snapshot = self._mapping_snapshot if self._mapping_snapshot is not None else None
        if visible is not None:
            effective = [p for p in visible
                         if not any(p == h or p.startswith(h + "/") for h in hidden)]
            effective.extend(series.keys())
            self._visible_paths = tuple(sorted(set(effective)))
        else:
            self._visible_paths = None
        self._series_by_dir = series
        self._episode_map_cache = {}
        self._hidden_paths = tuple(sorted(hidden))
        self._mapping_state_key = key
        new_snapshot = self._mapping_notify_snapshot()
        if notify and old_snapshot is not None and old_snapshot != new_snapshot:
            self._notify_mapping_diff(old_snapshot, new_snapshot)
        self._mapping_snapshot = new_snapshot
        return True

    def _norm_mapping_rel(self, value):
        try:
            return self._rel("/" + str(value or "")) or None
        except Exception:
            return None

    def _start_mapping_watcher(self):
        if self._mapping_thread is not None and self._mapping_thread.is_alive():
            return
        self._mapping_stop = threading.Event()
        stop = self._mapping_stop
        interval = self._mapping_poll_interval

        def _loop():
            while not stop.wait(interval):
                try:
                    self._refresh_mappings(notify=True)
                except Exception as exc:                    # noqa: BLE001
                    self._notify_log_once("FUSE mapping watch failed: " + str(exc)[:120])

        self._mapping_thread = threading.Thread(
            target=_loop, name="fuse-mapping-watch", daemon=True)
        self._mapping_thread.start()

    def _stop_mapping_watcher(self):
        stop = self._mapping_stop
        if stop is not None:
            stop.set()
        thread = self._mapping_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        self._mapping_thread = None
        self._mapping_stop = None

    def _resolve(self, path):
        rel = self._rel(path)
        if not self._is_visible(rel):
            return None
        if not rel:
            return self._resolve_real("")
        mapped = self._map_series_virtual(rel)
        if mapped:
            kind, entry, target = mapped
            if kind == "blocked":
                return None
            if kind in ("root", "movie_root"):
                if not self._series_root_visible(entry):
                    return None
                real = self._resolve_real(entry["root_path"])
                if real and real["kind"] == "dir":
                    st, abs_path = real["stat"], real["abs"]
                else:
                    try:
                        st = os.stat(self.root)
                    except OSError:
                        st = None
                    abs_path = self._abs(entry["root_path"])
                if st is None:
                    return None
                return {"kind": "movie_root" if kind == "movie_root" else "series_root",
                        "rel": rel, "real_rel": entry["root_path"],
                        "abs": abs_path, "stat": st, "series": entry}
            if kind == "episode_nfo":
                if not self._series_root_visible(entry):
                    return None
                vname, targets, chosen, tail, real_tail, media_real = target
                res = self._series_episode_nfo_res(
                    rel, entry, vname, targets, chosen, tail, real_tail, media_real)
                if not res:
                    return None
                return res
            if kind == "episode_media":
                if not self._series_root_visible(entry):
                    return None
                _vname, _targets, chosen, _tail, real_tail = target
                res = self._resolve_real(chosen + "/" + (real_tail or _tail))
                if not res or res.get("kind") == "dir":
                    return None
                out = dict(res)
                out["rel"] = rel
                out["real_rel"] = chosen + "/" + (real_tail or _tail)
                out["mapped"] = True
                out["series"] = entry
                out["forced_mtime"] = self._virtual_episode_mtime(res.get("stat"))
                return out
            if kind == "nfo":
                if not self._series_root_visible(entry):
                    return None
                if self._series_nfo_hidden(entry):
                    return None
                if entry["dir"] in self._series_nfo_overrides:
                    target_rel = entry["root_path"] + "/tvshow.nfo"
                    real = self._resolve_real(target_rel)
                    if real and real["kind"] != "dir":
                        out = dict(real)
                        out["rel"] = rel
                        out["real_rel"] = target_rel
                        out["mapped"] = True
                        out["series"] = entry
                        return out
                return self._series_nfo_res(rel, entry)
            if kind == "merged_season":
                if not self._series_root_visible(entry):
                    return None
                real = self._resolve_real(target[0])
                if real and real["kind"] == "dir":
                    st, abs_path = real["stat"], real["abs"]
                else:
                    try:
                        st = os.stat(self.root)
                    except OSError:
                        st = None
                    abs_path = self._abs(target[0])
                if st is None:
                    return None
                return {"kind": "merged_season", "rel": rel,
                        "real_rel": target[0], "targets": target,
                        "abs": abs_path, "stat": st, "series": entry}
            res = self._resolve_real(target)
            if not res:
                return None
            out = dict(res)
            out["rel"] = rel
            out["real_rel"] = target
            out["mapped"] = True
            out["series"] = entry
            return out
        return self._resolve_real(rel)

    def _notify_log_once(self, message):
        if self._notify_logged:
            return
        self._notify_logged = True
        try:
            self._log(message)
        except Exception:
            pass

    def _notify(self, method, *args):
        notifier = getattr(self, "notifier", None)
        if notifier is None:
            return
        try:
            fn = getattr(notifier, method, None)
            if fn is not None:
                fn(*args)
        except Exception as exc:
            self._notify_log_once(f"FUSE notify hook {method} skipped: {str(exc)[:120]}")

    def _notify_inode(self, rel):
        try:
            rel = self._rel("/" + str(rel or ""))
        except Exception:
            return
        if rel:
            self._notify("inval_inode", rel)

    def _notify_parent_name(self, rel):
        try:
            rel = self._rel("/" + str(rel or ""))
        except Exception:
            return None, None, ""
        if not rel:
            return None, None, ""
        if "/" in rel:
            parent, name = rel.rsplit("/", 1)
        else:
            parent, name = "", rel
        return parent, rel, name

    def _notify_entry(self, rel):
        parent, _full, name = self._notify_parent_name(rel)
        if parent is not None:
            self._notify("inval_entry", parent, name)

    def _notify_delete(self, rel):
        parent, full, name = self._notify_parent_name(rel)
        if parent is None:
            return
        notifier = getattr(self, "notifier", None)
        if notifier is None:
            return
        method = getattr(notifier, "inval_delete", None)
        if method is None:
            method = getattr(notifier, "delete", None)
        if method is None:
            return
        try:
            method(parent, full, name)
        except Exception as exc:
            self._notify_log_once(f"FUSE notify hook delete skipped: {str(exc)[:120]}")

    def _capture_notifier(self):
        try:
            fn = getattr(getattr(self, "notifier", None), "capture", None)
            if fn is not None:
                fn()
        except Exception as exc:
            self._notify_log_once(f"FUSE notify capture skipped: {str(exc)[:120]}")

    def _close_notifier(self):
        try:
            fn = getattr(getattr(self, "notifier", None), "close", None)
            if fn is not None:
                fn()
        except Exception as exc:
            self._notify_log_once(f"FUSE notify close skipped: {str(exc)[:120]}")

    def _is_visible(self, rel):
        """Expose visible work paths, virtual series paths, and their ancestors."""
        try:
            rel = self._rel(rel)
        except Exception:
            return False
        try:
            self._refresh_mappings(notify=True)
        except Exception:
            pass
        if not rel:
            return True
        if self._hidden_paths:
            for hidden in self._hidden_paths:
                if rel == hidden or rel.startswith(hidden + "/"):
                    return False
        if self._visible_paths is None:
            return True
        return any(p == rel or p.startswith(rel + "/") or rel.startswith(p + "/")
                   for p in self._visible_paths)

    # -- FUSE operations ---------------------------------------------------
    def getattr(self, path, fh=None):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        if res["kind"] in ("series_nfo", "series_episode_nfo"):
            return dict(res["stat"])
        st = res.get("stat")
        if res["kind"] in ("dir", "series_root", "movie_root", "merged_season") and st is None:
            try:
                st = os.stat(res["abs"])
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO)
        if res["kind"] in ("series_root", "movie_root", "merged_season"):
            return {
                "st_mode": st.st_mode,
                "st_nlink": st.st_nlink,
                "st_uid": st.st_uid,
                "st_gid": st.st_gid,
                "st_size": st.st_size,
                "st_atime": st.st_atime,
                "st_mtime": st.st_mtime,
                "st_ctime": st.st_ctime,
            }
        if res["kind"] == "virtual":
            doc = res["doc"]
            mode = doc["mode"]
            if stat.S_IFMT(mode):
                st_mode = mode
            else:
                st_mode = stat.S_IFREG | (mode & 0o7777)
            mtime = doc["mtime"]
            return {
                "st_mode": st_mode,
                "st_nlink": 1,
                "st_uid": os.getuid(),
                "st_gid": os.getgid(),
                "st_size": int(doc["size"]),
                "st_atime": mtime,
                "st_mtime": mtime,
                "st_ctime": mtime,
            }
        forced = res.get("forced_mtime")
        if forced is not None:
            return {
                "st_mode": st.st_mode,
                "st_nlink": st.st_nlink,
                "st_uid": st.st_uid,
                "st_gid": st.st_gid,
                "st_size": st.st_size,
                "st_atime": forced,
                "st_mtime": forced,
                "st_ctime": forced,
            }
        return {
            "st_mode": st.st_mode,
            "st_nlink": st.st_nlink,
            "st_uid": st.st_uid,
            "st_gid": st.st_gid,
            "st_size": st.st_size,
            "st_atime": st.st_atime,
            "st_mtime": st.st_mtime,
            "st_ctime": st.st_ctime,
        }

    def _dir_names(self, base_rel, apply_visible=True):
        if base_rel and not self._work_dir_visible(base_rel):
            return []
        names = set()
        for root in self.lower_roots:
            directory = os.path.join(root, *base_rel.split("/")) if base_rel else root
            try:
                names.update(os.listdir(directory))
            except OSError:
                pass
        real = set()
        virtual = {}
        if self.upper:
            try:
                names = set(names) | set(os.listdir(self._upper_abs(base_rel)))
            except OSError:
                pass
        hidden = set()
        for name in names:
            if name.startswith(".wh."):
                hidden.add(name[4:])
                continue
            if self.upper and self._is_whiteout_device(
                    self._upper_abs((base_rel + "/" + name).strip("/"))):
                hidden.add(name)
                continue
            rel = (base_rel + "/" + name).strip("/")
            if any(self._is_whiteout_device(os.path.join(root, *rel.split("/")))
                   for root in self.lower_roots):
                hidden.add(name)
                continue
            if not self._work_dir_visible(rel):
                hidden.add(name)
                continue
            if MS.is_stat_name(name):
                vname = MS.virtual_name(name)
                if not vname or vname in names:
                    continue
                vrel = (base_rel + "/" + vname).strip("/")
                doc = self._read_stat(vrel)
                if doc:
                    virtual[vname] = doc
            else:
                real.add(name)
        real.difference_update(hidden)
        out = sorted(real)
        for name in sorted(virtual):
            if name not in real and name not in hidden:
                out.append(name)
        if apply_visible:
            if self._visible_paths is not None:
                prefix = base_rel + "/" if base_rel else ""
                if not any(base_rel == p or base_rel.startswith(p + "/")
                           for p in self._visible_paths):
                    out = sorted({p[len(prefix):].split("/", 1)[0]
                                  for p in self._visible_paths
                                  if p.startswith(prefix) and p[len(prefix):]})
            if self._hidden_paths and self._visible_paths is None:
                for hidden_path in self._hidden_paths:
                    if "/" in hidden_path:
                        parent, name = hidden_path.rsplit("/", 1)
                    else:
                        parent, name = "", hidden_path
                    if base_rel == parent and name in out:
                        out.remove(name)
        for series_dir, series_entry in self._series_by_dir.items():
            if "/" in series_dir:
                parent, name = series_dir.rsplit("/", 1)
            else:
                parent, name = "", series_dir
            if parent != base_rel:
                continue
            if not self._series_root_visible(series_entry):
                continue
            if apply_visible and self._visible_paths is not None and not any(
                    p == series_dir or p.startswith(series_dir + "/")
                    for p in self._visible_paths):
                continue
            if name not in out:
                out.append(name)
        return sorted(set(out))

    def readdir(self, path, fh=None):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        if res["kind"] not in ("dir", "series_root", "movie_root", "merged_season"):
            raise FuseOSError(errno.ENOTDIR)
        if res["kind"] == "movie_root":
            entry = res["series"]
            names = self._dir_names(entry["root_path"], apply_visible=False)
            return [".", ".."] + sorted(names)
        if res["kind"] in ("series_root", "merged_season"):
            entry = res["series"]
            out = set()
            if res["kind"] == "series_root":
                names = self._dir_names(entry["root_path"], apply_visible=False)
                out = {name for name in names
                       if name not in (".", "..", "tvshow.nfo")
                       and not re.fullmatch(r"(?i)season\s+\d+", name)}
                for season_name, targets in entry["seasons"].items():
                    for target in targets:
                        real = self._resolve_real(target)
                        if real and real["kind"] == "dir":
                            out.add(season_name)
                            break
                if entry.get("nfo") and not self._series_nfo_hidden(entry):
                    out.add("tvshow.nfo")
            else:
                vname = res["rel"].rsplit("/", 1)[-1]
                out = {n for n, _t, _r in
                       self._season_virtual_entries(entry, vname, res["targets"])}
            return [".", ".."] + sorted(out)
        base_rel = res.get("real_rel", res["rel"])
        out = self._dir_names(base_rel, apply_visible=not res.get("mapped"))
        if res.get("mapped") and res.get("series"):
            entry = res["series"]
            vname = res["rel"].rsplit("/", 1)[-1]
            targets = entry["seasons"].get(vname)
            if targets:
                names = [n for n, _t, _r in
                         self._season_virtual_entries(entry, vname, targets)]
                return [".", ".."] + sorted(set(n for n in names if n not in (".", "..")))
        cache = {}
        visible = [name for name in out
                   if self._has_visible_entries((res["rel"] + "/" + name).strip("/"),
                                                cache=cache)]
        return [".", ".."] + visible

    def _has_visible_entries(self, rel, *, cache=None, visiting=None):
        """Whether a directory contains a visible file anywhere below it.

        Git does not track directories, and a lower directory can outlive all
        of its files after whiteouts are applied. Filter those empty subtrees
        while listing the merged view so stale directories do not reach API or
        media-library scanners.
        """
        cache = cache if cache is not None else {}
        visiting = visiting if visiting is not None else set()
        rel = self._rel(rel)
        if rel in cache:
            return cache[rel]
        if not self._work_dir_visible(rel):
            cache[rel] = False
            return False
        series_entry = self._series_by_dir.get(rel)
        if series_entry is not None and not self._series_root_visible(series_entry):
            cache[rel] = False
            return False
        if self._visible_paths is not None and any(
                path == rel or path.startswith(rel + "/")
                for path in self._visible_paths):
            cache[rel] = True
            return True
        if rel in visiting:
            return False
        res = self._resolve("/" + rel if rel else "/")
        if not res:
            cache[rel] = False
            return False
        if res["kind"] not in ("dir", "series_root", "movie_root", "merged_season"):
            cache[rel] = True
            return True
        if res["kind"] == "movie_root":
            entry = res["series"]
            if not self._series_root_visible(entry):
                cache[rel] = False
                return False
            names = self._dir_names(entry["root_path"], apply_visible=False)
            visiting.add(rel)
            result = any(self._has_visible_entries(
                (rel + "/" + name).strip("/"), cache=cache, visiting=visiting)
                for name in names)
            visiting.discard(rel)
            cache[rel] = result
            return result
        if res["kind"] in ("series_root", "merged_season"):
            entry = res["series"]
            if not self._series_root_visible(entry):
                cache[rel] = False
                return False
            if res["kind"] == "series_root" and entry.get("nfo") and not self._series_nfo_hidden(entry):
                cache[rel] = True
                return True
            if res["kind"] == "merged_season":
                targets = res["targets"]
            else:
                targets = [t for group in entry.get("seasons", {}).values() for t in group]
            visiting.add(rel)
            result = any(self._has_visible_entries(target, cache=cache,
                                                   visiting=visiting)
                         for target in targets)
            visiting.discard(rel)
            cache[rel] = result
            return result
        base_rel = res.get("real_rel", res["rel"])
        names = self._dir_names(base_rel, apply_visible=not res.get("mapped"))
        visiting.add(rel)
        result = any(self._has_visible_entries(
            (rel + "/" + name).strip("/"), cache=cache, visiting=visiting)
            for name in names)
        visiting.discard(rel)
        cache[rel] = result
        return result

    def _series_write_target(self, rel, create=False):
        entry = self._series_entry_for(rel)
        if not entry:
            return rel
        d = entry["dir"]
        if rel == d:
            raise FuseOSError(errno.EEXIST if create else errno.EISDIR)
        rest = rel[len(d) + 1:]
        if str(entry.get("kind") or "") == "movie":
            return entry["root_path"] + "/" + rest
        if rest == "tvshow.nfo":
            return entry["root_path"] + "/tvshow.nfo"
        first, _sep, tail = rest.partition("/")
        m = re.fullmatch(r"(?i)Season\s+0*(\d+)", first)
        if m:
            vname = f"Season {int(m.group(1)):02d}"
            targets = entry["seasons"].get(vname)
            if not targets:
                raise FuseOSError(errno.ENOENT)
            resolved = self._resolve_virtual_tail(entry, vname, targets, tail) if tail else None
            if resolved and resolved[1]:
                return resolved[0] + "/" + resolved[1]
            if tail and len(targets) > 1:
                for target in targets:
                    if self._resolve_real(target + "/" + tail):
                        return target + "/" + tail
            return targets[0] + ("/" + tail if tail else "")
        if first.lower().startswith("season"):
            raise FuseOSError(errno.ENOENT)
        return entry["root_path"] + "/" + rest

    def _ensure_upper_file(self, rel, content=b""):
        dest = self._upper_abs(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if self._is_whiteout_device(dest):
            os.unlink(dest)
        try:
            os.unlink(self._whiteout(rel))
        except FileNotFoundError:
            pass
        tmp = f"{dest}.tmp-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"
        with open(tmp, "wb") as fh:
            fh.write(content)
        os.replace(tmp, dest)
        return dest

    def _synthetic_file(self, rel, content):
        base = os.path.join(self.cache_dir, ".series-nfo")
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, hashlib.sha256(str(rel).encode("utf-8")).hexdigest() + ".nfo")
        lock = self._lock_for(path)
        with lock:
            try:
                with open(path, "rb") as fh:
                    if fh.read() == content:
                        return path
            except OSError:
                pass
            tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"
            with open(tmp, "wb") as fh:
                fh.write(content)
            os.replace(tmp, path)
        return path

    def _materialize_series_nfo(self, rel, entry):
        target = entry["root_path"] + "/tvshow.nfo"
        if entry["dir"] in self._series_nfo_overrides:
            real = self._resolve_real(target)
            if real and real["kind"] != "dir":
                return real
        content = self._series_nfo_res(rel, entry)["content"]
        self._ensure_upper_file(target, content)
        self._series_nfo_overrides.add(entry["dir"])
        return self._resolve_real(target)

    def _mark_series_nfo_override(self, vir_rel):
        mapped = self._map_series_virtual(vir_rel)
        if mapped and mapped[0] == "nfo":
            self._series_nfo_overrides.add(mapped[1]["dir"])

    def _clear_series_nfo_override(self, vir_rel):
        mapped = self._map_series_virtual(vir_rel)
        if mapped and mapped[0] == "nfo":
            self._series_nfo_overrides.discard(mapped[1]["dir"])

    def open(self, path, flags):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        writing = flags & os.O_ACCMODE != os.O_RDONLY or flags & (os.O_TRUNC | os.O_APPEND)
        if writing and (self.read_only or not self.upper): raise FuseOSError(errno.EROFS)
        if res["kind"] in ("dir", "series_root", "movie_root", "merged_season"):
            raise FuseOSError(errno.EISDIR)
        vir_rel = self._rel(path)
        if res["kind"] in ("series_nfo", "series_episode_nfo"):
            real_rel = res["real_rel"]
            if writing:
                if res["kind"] == "series_nfo":
                    real_res = self._materialize_series_nfo(vir_rel, res["series"])
                else:
                    real_res = self._resolve_real(real_rel)
                    if not real_res:
                        raise FuseOSError(errno.ENOENT)
                dest = self._copy_up(real_rel, real_res)
                fd = os.open(dest, flags)
                if res["kind"] == "series_nfo":
                    self._series_nfo_overrides.add(res["series"]["dir"])
            else:
                cached = self._synthetic_file(vir_rel, res["content"])
                fd = os.open(cached, os.O_RDONLY)
        elif writing:
            real_rel = res.get("real_rel", res["rel"])
            real_res = (self._resolve_real(real_rel)
                        if res.get("mapped") else res)
            if not real_res:
                raise FuseOSError(errno.ENOENT)
            dest = self._copy_up(real_rel, real_res)
            fd = os.open(dest, flags)
        elif res["kind"] == "virtual":
            real_rel = res.get("real_rel", res["rel"])
            cached = self.ensure_cached(
                real_rel, res["doc"],
                notify_rel=res["rel"] if res.get("mapped") else None)
            fd = os.open(cached, os.O_RDONLY)
        else:
            try:
                fd = os.open(res["abs"], os.O_RDONLY)
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO)
        with self._fh_lock:
            fh = self._fh_next
            self._fh_next += 1
            self._fhs[fh] = fd
        return fh

    def read(self, path, size, offset, fh=None):
        if fh is None:
            raise FuseOSError(errno.EBADF)
        with self._fh_lock:
            fd = self._fhs.get(fh)
        if fd is None:
            raise FuseOSError(errno.EBADF)
        if size <= 0:
            return b""
        try:
            return os.pread(fd, size, offset)
        except OSError as exc:
            raise FuseOSError(exc.errno or errno.EIO)

    def release(self, path, fh):
        with self._fh_lock:
            fd = self._fhs.pop(fh, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        return 0

    def access(self, path, mode):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        return 0

    def readlink(self, path):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        if res["kind"] != "link":
            raise FuseOSError(errno.EINVAL)
        try:
            return os.readlink(res["abs"])
        except OSError as exc:
            raise FuseOSError(exc.errno or errno.EIO)

    def statfs(self, path):
        try:
            stv = os.statvfs(self.root)
        except OSError as exc:
            raise FuseOSError(exc.errno or errno.EIO)
        return {
            "f_bsize": stv.f_bsize,
            "f_frsize": stv.f_frsize,
            "f_blocks": stv.f_blocks,
            "f_bfree": stv.f_bfree,
            "f_bavail": stv.f_bavail,
            "f_files": stv.f_files,
            "f_ffree": stv.f_ffree,
            "f_favail": stv.f_favail,
            "f_fsid": stv.f_fsid,
            "f_flag": stv.f_flag,
            "f_namemax": stv.f_namemax,
        }

    def getxattr(self, path, name, position=0):
        raise FuseOSError(getattr(errno, "ENODATA", 61))

    def listxattr(self, path):
        return []

    def write(self, path, data, offset, fh):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        vir_rel = self._rel(path)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        fd = self._fhs.get(fh)
        if fd is None: raise FuseOSError(errno.EBADF)
        target_rel = self._series_write_target(vir_rel)
        os.makedirs(os.path.dirname(self._upper_abs(target_rel)), exist_ok=True)
        written = os.pwrite(fd, data, offset)
        self._notify_inode(vir_rel)
        return written

    def create(self, path, mode, fi=None):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        vir_rel = self._rel(path)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel = self._series_write_target(vir_rel, create=True)
        dest = self._upper_abs(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if self._is_whiteout_device(dest): os.unlink(dest)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        fd = os.open(dest, os.O_CREAT | os.O_TRUNC | os.O_RDWR, mode)
        with self._fh_lock:
            fh = self._fh_next; self._fh_next += 1; self._fhs[fh] = fd
        self._mark_series_nfo_override(vir_rel)
        self._notify_entry(vir_rel)
        return fh

    def unlink(self, path):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        vir_rel = self._rel(path); rel = self._series_write_target(vir_rel)
        up = self._upper_abs(rel)
        mapped = self._map_series_virtual(vir_rel)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        lower_exists = any(os.path.lexists(os.path.join(r, *rel.split("/")))
                           for r in self.lower_roots)
        if os.path.lexists(up): os.unlink(up)
        os.makedirs(os.path.dirname(up), exist_ok=True)
        if (lower_exists or self._read_stat(rel)
                or (mapped and mapped[0] == "nfo")):
            open(self._whiteout(rel), "ab").close()
        if mapped and mapped[0] == "nfo":
            self._clear_series_nfo_override(vir_rel)
        self._notify_delete(vir_rel)
        return 0

    def mkdir(self, path, mode):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        vir_rel = self._rel(path)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel = self._series_write_target(vir_rel, create=True)
        dest = self._upper_abs(rel)
        if self._is_whiteout_device(dest): os.unlink(dest)
        os.makedirs(dest, mode=mode, exist_ok=True)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        self._notify_entry(vir_rel)
        return 0

    def rmdir(self, path):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        vir_rel = self._rel(path)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel = self._series_write_target(vir_rel)
        up = self._upper_abs(rel)
        if os.path.isdir(up): shutil.rmtree(up)
        os.makedirs(os.path.dirname(up), exist_ok=True)
        open(self._whiteout(rel), "ab").close()
        self._notify_delete(vir_rel)
        return 0

    def rename(self, old, new):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        a_v, b_v = self._rel(old), self._rel(new)
        if not self._is_visible(a_v) or not self._is_visible(b_v):
            raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        a = self._series_write_target(a_v)
        b = self._series_write_target(b_v, create=True)
        mapped_a = self._map_series_virtual(a_v)
        res = self._resolve_real(a)
        if mapped_a and mapped_a[0] == "nfo":
            res = self._materialize_series_nfo(a_v, mapped_a[1])
        if not res: raise FuseOSError(errno.ENOENT)
        dst = self._upper_abs(b)
        src = self._copy_up(a, res, deep_dir=True)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if self._is_whiteout_device(dst): os.unlink(dst)
        try: os.unlink(self._whiteout(b))
        except FileNotFoundError: pass
        try: os.replace(src, dst)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        os.makedirs(os.path.dirname(self._whiteout(a)), exist_ok=True)
        open(self._whiteout(a), "ab").close()
        if mapped_a and mapped_a[0] == "nfo":
            self._clear_series_nfo_override(a_v)
        self._mark_series_nfo_override(b_v)
        self._notify_delete(a_v)
        self._notify_entry(b_v)
        return 0

    def truncate(self, path, length, fh=None):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel, dest = self._metadata_target(path)
        try: os.truncate(dest, length)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def _metadata_target(self, path):
        vir_rel = self._rel(path)
        if not self._is_visible(vir_rel): raise FuseOSError(errno.ENOENT)
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel = self._series_write_target(vir_rel)
        mapped = self._map_series_virtual(vir_rel)
        if mapped and mapped[0] == "nfo":
            res = self._materialize_series_nfo(vir_rel, mapped[1])
            if not res: raise FuseOSError(errno.ENOENT)
            return vir_rel, res["abs"]
        res = self._resolve_real(rel)
        if not res: raise FuseOSError(errno.ENOENT)
        return vir_rel, self._copy_up(rel, res)

    def chmod(self, path, mode):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel, dest = self._metadata_target(path)
        try: os.chmod(dest, stat.S_IMODE(mode))
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def chown(self, path, uid, gid):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel, dest = self._metadata_target(path)
        try: os.chown(dest, uid, gid)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def utimens(self, path, times=None):
        if self.read_only or not self.upper: raise FuseOSError(errno.EROFS)
        rel, dest = self._metadata_target(path)
        try: os.utime(dest, times)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    # -- download cache ----------------------------------------------------
    def _catalog_roots(self):
        return tuple(self.lower_roots)

    def _cache_key(self, rel):
        try:
            normalized = MS.normalize_rel(rel)
        except ValueError as exc:
            raise FuseOSError(errno.EINVAL) from exc
        return os.path.join(self.cache_dir, *normalized.split("/"))

    def _load_state(self):
        if self.state_path:
            return MM.load_state(self.state_path)
        return MM.load_state()

    def _validated_key(self, path, doc):
        return (path, int(doc.get("size") or 0), str(doc.get("sha256") or ""))

    def _sha256_file(self, path):
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()

    def _mark_validated(self, key):
        with self._validated_lock:
            if len(self._validated) > 4000:
                self._validated.clear()
            self._validated.add(key)

    def _cache_size_ok(self, path, doc):
        try:
            st = os.stat(path)
        except OSError:
            return False
        return st.st_size == int(doc.get("size") or 0)

    def _ensure_verify_worker(self):
        worker = self._verify_worker
        if worker is not None and worker.is_alive():
            return
        with self._verify_lock:
            if self._verify_worker is not None and self._verify_worker.is_alive():
                return
            self._verify_worker = threading.Thread(
                target=self._verify_cache_worker_loop,
                name="image-cache-verify", daemon=True)
            self._verify_worker.start()

    def _schedule_cache_verify(self, dest, rel, doc, urls):
        key = self._validated_key(dest, doc)
        with self._validated_lock:
            if key in self._validated:
                return
        with self._verify_lock:
            if dest in self._verify_pending:
                return
            self._verify_pending.add(dest)
        self._ensure_verify_worker()
        self._verify_queue.put((dest, rel, doc, list(urls or ())))

    def _verify_cache_worker_loop(self):
        while True:
            item = self._verify_queue.get()
            try:
                if item is None:
                    return
                dest, rel, doc, urls = item
                try:
                    self._verify_cache_file(dest, rel, doc, urls)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"图片缓存后台校验失败 {rel or dest}: {str(exc)[:120]}")
            finally:
                if item is not None:
                    with self._verify_lock:
                        self._verify_pending.discard(item[0])
                self._verify_queue.task_done()

    def _verify_cache_file(self, dest, rel, doc, urls):
        key = self._validated_key(dest, doc)
        with self._validated_lock:
            if key in self._validated:
                return
        expected_size = int(doc.get("size") or 0)
        expected_sha = str(doc.get("sha256") or "").strip().lower()
        try:
            st = os.stat(dest)
        except OSError:
            st = None
        mismatch = st is None or st.st_size != expected_size
        if not mismatch and not expected_sha:
            self._mark_validated(key)
            return
        if not mismatch:
            try:
                if self._sha256_file(dest) == expected_sha:
                    self._mark_validated(key)
                    return
            except OSError:
                pass
            mismatch = True
        if not mismatch:
            return
        if not urls:
            self._log(f"图片缓存校验不匹配且缺少下载地址: {rel or dest}")
            return
        with self._lock_for(dest):
            try:
                st = os.stat(dest)
            except OSError:
                st = None
            if st is not None and st.st_size == expected_size:
                if not expected_sha:
                    self._mark_validated(key)
                    return
                try:
                    if self._sha256_file(dest) == expected_sha:
                        self._mark_validated(key)
                        return
                except OSError:
                    pass
            self._download_cached(dest, doc, urls, rel=rel)

    def _verify_flush(self, timeout=2.0):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if self._verify_queue.unfinished_tasks == 0:
                return True
            time.sleep(0.005)
        return self._verify_queue.unfinished_tasks == 0

    def _close_verify_worker(self):
        with self._verify_lock:
            worker = self._verify_worker
            self._verify_worker = None
        if worker is not None and worker.is_alive():
            self._verify_queue.put(None)
            worker.join(timeout=1.0)

    def _download(self, url, dest):
        if self._fetch is not None:
            self._fetch(url, dest)
            return
        req = urllib.request.Request(url, headers={"User-Agent": "anifin-fuse/1.0"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp, open(dest, "wb") as fh:
            shutil.copyfileobj(resp, fh, 1 << 16)

    def _lock_for(self, path):
        with self._locks_guard:
            lock = self._locks.get(path)
            if lock is None:
                lock = threading.Lock()
                self._locks[path] = lock
            return lock

    def _note_image_cache_change(self):
        try:
            import meta_storage
            meta_storage.touch_image_cache_revision(self.cache_dir)
        except Exception:                           # noqa: BLE001
            pass

    def _download_cached(self, dest, doc, urls, rel="", notify_rel=""):
        parent = os.path.dirname(dest)
        os.makedirs(parent, exist_ok=True)
        errors = []
        expected_size = int(doc.get("size") or 0)
        expected_sha = str(doc.get("sha256") or "").strip().lower()
        for url in urls:
            tmp = f"{dest}.tmp-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"
            try:
                self._download(url, tmp)
                st = os.stat(tmp)
                if st.st_size != expected_size:
                    raise ValueError(f"size {st.st_size} != {expected_size}")
                if expected_sha and self._sha256_file(tmp) != expected_sha:
                    raise ValueError("sha256 mismatch")
                os.replace(tmp, dest)
                self._note_image_cache_change()
                self._mark_validated(self._validated_key(dest, doc))
                self._notify_inode(notify_rel or rel or doc.get("path") or "")
                return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{url}: {str(exc)[:100]}")
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                self._log(f"图片下载失败 {url}: {str(exc)[:120]}")
        raise FuseOSError(errno.EIO)

    def ensure_cached(self, rel, doc, notify_rel=None):
        state = self._load_state()
        stat_path = doc.get("path")
        catalog_roots = self._catalog_roots()
        owner = self.owner or MM.configured_owner(config_path=self.config_path)
        urls = MM.raw_urls(rel, owner=owner, mirror=self.mirror,
                           mirror_url=self.mirror_url, stat_path=stat_path,
                           state=state, catalog_roots=catalog_roots)
        dest = self._cache_key(rel)
        self._maybe_clean_image_cache()
        if self._cache_size_ok(dest, doc):
            try:
                st = os.stat(dest)
                os.utime(dest, (time.time(), st.st_mtime))
            except OSError:
                pass
            self._schedule_cache_verify(dest, rel, doc, urls)
            return dest
        if not urls:
            self._log(f"state 中无匹配媒体仓库映射: {rel}")
            raise FuseOSError(errno.EIO)
        lock = self._lock_for(dest)
        with lock:
            if self._cache_size_ok(dest, doc):
                try:
                    st = os.stat(dest)
                    os.utime(dest, (time.time(), st.st_mtime))
                except OSError:
                    pass
                self._schedule_cache_verify(dest, rel, doc, urls)
                return dest
            self._download_cached(dest, doc, urls, rel=rel,
                                 notify_rel=notify_rel or "")
        return dest

    def _image_cache_ttl_days(self):
        try:
            with open(self.config_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
            value = cfg.get("image_cache_ttl_days", 90)
            if value is None or str(value).strip().lower() in ("never", "none", "0", "-1"):
                return None
            return max(0, int(value)) or None
        except Exception:
            return 90

    def _maybe_clean_image_cache(self, force=False):
        now = time.time()
        if not self._cache_sweep_lock.acquire(blocking=False):
            return
        changed = False
        try:
            if not force and now - self._cache_last_sweep < self._cache_sweep_interval:
                return
            self._cache_last_sweep = now
            ttl_days = self._image_cache_ttl_days()
            if ttl_days is None:
                return
            cutoff = now - ttl_days * 86400
            root = os.path.realpath(self.cache_dir)
            if not os.path.isdir(root):
                return
            for directory, dirs, files in os.walk(root, topdown=True, followlinks=False):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]
                for name in files:
                    path = os.path.join(directory, name)
                    if ".tmp-" in name or ".tmp." in name or os.path.islink(path):
                        continue
                    try:
                        if os.path.commonpath((root, os.path.realpath(path))) != root:
                            continue
                        if os.stat(path).st_atime < cutoff:
                            os.unlink(path)
                            changed = True
                    except OSError:
                        continue
            for directory, dirs, _files in os.walk(root, topdown=False, followlinks=False):
                if directory == root:
                    continue
                try:
                    if not os.path.islink(directory):
                        os.rmdir(directory)
                        changed = True
                except OSError:
                    continue
        finally:
            if changed:
                self._note_image_cache_change()
            self._cache_sweep_lock.release()

    def close_all(self):
        self._stop_mapping_watcher()
        self._close_notifier()
        self._close_verify_worker()
        with self._fh_lock:
            fds = list(self._fhs.values())
            self._fhs.clear()
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def serve(mountpoint, root, owner=None, cache_dir=None,
          mirror="github", mirror_url="", timeout=DEFAULT_TIMEOUT, log=None,
          state_path=None, lower_roots=None, upper=None, visible_manifest=None,
          series_map=None, read_only=False):
    try:
        from fuse import FUSE, Operations
    except Exception as exc:  # pragma: no cover - runtime dependency
        raise RuntimeError("fusepy 不可用，无法挂载元数据图片 FUSE 层") from exc
    fs = ImageFilesystem(root, owner=owner,
                         cache_dir=cache_dir, mirror=mirror, mirror_url=mirror_url,
                         timeout=timeout, log=log, state_path=state_path,
                         lower_roots=lower_roots, upper=upper,
                         visible_manifest=visible_manifest,
                         series_map=series_map,
                         mountpoint=mountpoint, read_only=read_only)

    class Ops(Operations):
        def init(self, path):
            fs._capture_notifier()
            return 0

        def destroy(self, path):
            fs._close_notifier()
            return 0

        def getattr(self, path, fh=None):
            return fs.getattr(path, fh)

        def readdir(self, path, fh):
            return fs.readdir(path, fh)

        def open(self, path, flags):
            return fs.open(path, flags)

        def read(self, path, size, offset, fh):
            return fs.read(path, size, offset, fh)

        def release(self, path, fh):
            return fs.release(path, fh)

        def access(self, path, mode):
            return fs.access(path, mode)

        def readlink(self, path):
            return fs.readlink(path)

        def statfs(self, path):
            return fs.statfs(path)

        def getxattr(self, path, name, position=0):
            return fs.getxattr(path, name, position)

        def listxattr(self, path):
            return fs.listxattr(path)

        def write(self, path, data, offset, fh):
            return fs.write(path, data, offset, fh)

        def create(self, path, mode, fi=None):
            return fs.create(path, mode, fi)

        def unlink(self, path):
            return fs.unlink(path)

        def mkdir(self, path, mode):
            return fs.mkdir(path, mode)

        def rmdir(self, path):
            return fs.rmdir(path)

        def rename(self, old, new):
            return fs.rename(old, new)

        def truncate(self, path, length, fh=None):
            return fs.truncate(path, length, fh)

        def chmod(self, path, mode):
            return fs.chmod(path, mode)

        def chown(self, path, uid, gid):
            return fs.chown(path, uid, gid)

        def utimens(self, path, times=None):
            return fs.utimens(path, times)

    try:
        os.makedirs(mountpoint, exist_ok=True)
        FUSE(Ops(), mountpoint, foreground=True, fsname="anifin-meta",
             allow_other=True, ro=fs.read_only)
    finally:
        fs.close_all()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Anifin metadata image FUSE view")
    ap.add_argument("--src", required=True)
    ap.add_argument("--lower", action="append", default=[])
    ap.add_argument("--upper", default="")
    ap.add_argument("--read-only", action="store_true")
    ap.add_argument("--visible-manifest", default="")
    ap.add_argument("--series-map", default="")
    ap.add_argument("--mount", required=True)
    ap.add_argument("--state", default="")
    ap.add_argument("--owner", default="")
    ap.add_argument("--cache", default="")
    ap.add_argument("--mirror", default="github")
    ap.add_argument("--mirror-url", default="")
    ap.add_argument("--config", default="")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = ap.parse_args(argv)
    owner = args.owner or MM.configured_owner(config_path=args.config or None, default="") or ""
    mirror, mirror_url = args.mirror, args.mirror_url
    if mirror == "github" and not mirror_url:
        cfg_mirror, cfg_url = MM.configured_network(config_path=args.config or None)
        if cfg_mirror != "github" or cfg_url:
            mirror, mirror_url = cfg_mirror, cfg_url
    log = lambda msg: print(f"[meta_fuse] {msg}", file=sys.stderr, flush=True)
    serve(args.mount, args.src, owner=owner,
          cache_dir=args.cache or None, mirror=mirror, mirror_url=mirror_url,
          timeout=args.timeout, log=log, state_path=args.state or None,
          lower_roots=args.lower or None, upper=args.upper or None,
          visible_manifest=args.visible_manifest or None,
          series_map=args.series_map or None, read_only=args.read_only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
