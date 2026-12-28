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
                 mountpoint="", notifier=None):
        self.root = os.path.abspath(str(root))
        self.lower_roots = [os.path.abspath(str(p)) for p in (lower_roots or [root])]
        self.upper = os.path.abspath(str(upper)) if upper else ""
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

    def _resolve(self, path):
        rel = self._rel(path)
        if not self._is_visible(rel):
            return None
        if not rel:
            try:
                st = os.stat(self.root)
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO)
            return {"kind": "dir", "rel": "", "abs": self.root, "stat": st}
        name = rel.rsplit("/", 1)[-1]
        if MS.is_stat_name(name):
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
                return {"kind": kind, "rel": rel, "abs": up, "stat": st}
        abs_path = ""
        for root in self.lower_roots:
            candidate = os.path.join(root, *rel.split("/"))
            if os.path.lexists(candidate):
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
                return {"kind": "dir", "rel": rel, "abs": abs_path, "stat": st}
            if stat.S_ISLNK(st.st_mode):
                return {"kind": "link", "rel": rel, "abs": abs_path, "stat": st}
            return {"kind": "real", "rel": rel, "abs": abs_path, "stat": st}
        doc = self._read_stat(rel)
        if doc:
            return {"kind": "virtual", "rel": rel, "abs": abs_path, "doc": doc}
        return None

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
        """Optionally expose only selected work paths and their ancestors."""
        if not self.visible_manifest:
            return True
        try:
            st = os.stat(self.visible_manifest)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key != self._visible_cache_key:
            try:
                with open(self.visible_manifest, encoding="utf-8") as fh:
                    rows = json.load(fh)
                paths = rows if isinstance(rows, list) else []
                self._visible_paths = tuple(sorted({self._rel(p) for p in paths if self._rel(p)}))
            except Exception:
                self._visible_paths = ()
            self._visible_cache_key = key
        return not rel or any(p == rel or p.startswith(rel + "/") or rel.startswith(p + "/")
                              for p in (self._visible_paths or ()))

    # -- FUSE operations ---------------------------------------------------
    def getattr(self, path, fh=None):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        st = res.get("stat")
        if res["kind"] == "dir" and st is None:
            try:
                st = os.stat(res["abs"])
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO)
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

    def readdir(self, path, fh=None):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        if res["kind"] != "dir":
            raise FuseOSError(errno.ENOTDIR)
        names = set()
        for root in self.lower_roots:
            directory = os.path.join(root, *res["rel"].split("/")) if res["rel"] else root
            try: names.update(os.listdir(directory))
            except OSError: pass
        real = set()
        virtual = {}
        base_rel = res["rel"]
        if self.upper:
            try: names = set(names) | set(os.listdir(self._upper_abs(base_rel)))
            except OSError: pass
        hidden = set()
        for name in names:
            if name.startswith(".wh."):
                hidden.add(name[4:]); continue
            if self.upper and self._is_whiteout_device(self._upper_abs((base_rel + "/" + name).strip("/"))):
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
        if self.visible_manifest:
            prefix = base_rel + "/" if base_rel else ""
            out = sorted({p[len(prefix):].split("/", 1)[0]
                          for p in (self._visible_paths or ())
                          if p.startswith(prefix) and p[len(prefix):]}) if not any(
                              base_rel == p or base_rel.startswith(p + "/")
                              for p in (self._visible_paths or ())) else out
        return [".", ".."] + out

    def open(self, path, flags):
        res = self._resolve(path)
        if not res:
            raise FuseOSError(errno.ENOENT)
        writing = flags & os.O_ACCMODE != os.O_RDONLY or flags & (os.O_TRUNC | os.O_APPEND)
        if writing and not self.upper: raise FuseOSError(errno.EROFS)
        if res["kind"] == "dir":
            raise FuseOSError(errno.EISDIR)
        if writing:
            rel = self._rel(path)
            dest = self._copy_up(rel, res)
            fd = os.open(dest, flags)
        elif res["kind"] == "virtual":
            cached = self.ensure_cached(res["rel"], res["doc"])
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
        if not self._is_visible(self._rel(path)): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        fd = self._fhs.get(fh)
        if fd is None: raise FuseOSError(errno.EBADF)
        rel = self._rel(path)
        os.makedirs(os.path.dirname(self._upper_abs(rel)), exist_ok=True)
        written = os.pwrite(fd, data, offset)
        self._notify_inode(rel)
        return written

    def create(self, path, mode, fi=None):
        if not self._is_visible(self._rel(path)): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        rel=self._rel(path); dest=self._upper_abs(rel); os.makedirs(os.path.dirname(dest),exist_ok=True)
        if self._is_whiteout_device(dest): os.unlink(dest)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        fd=os.open(dest,os.O_CREAT|os.O_TRUNC|os.O_RDWR,mode)
        with self._fh_lock: fh=self._fh_next; self._fh_next+=1; self._fhs[fh]=fd
        self._notify_entry(rel)
        return fh

    def unlink(self, path):
        rel=self._rel(path); up=self._upper_abs(rel)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if os.path.lexists(up): os.unlink(up)
        os.makedirs(os.path.dirname(up),exist_ok=True)
        if (any(os.path.lexists(os.path.join(r,*rel.split("/"))) for r in self.lower_roots)
                or self._read_stat(rel)):
            open(self._whiteout(rel),"ab").close()
        self._notify_delete(rel)
        return 0

    def mkdir(self, path, mode):
        if not self._is_visible(self._rel(path)): raise FuseOSError(errno.ENOENT)
        rel=self._rel(path); dest=self._upper_abs(rel)
        if self._is_whiteout_device(dest): os.unlink(dest)
        os.makedirs(dest,mode=mode,exist_ok=True)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        self._notify_entry(rel)
        return 0

    def rmdir(self, path):
        rel=self._rel(path); up=self._upper_abs(rel)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if os.path.isdir(up): shutil.rmtree(up)
        os.makedirs(os.path.dirname(up),exist_ok=True); open(self._whiteout(rel),"ab").close()
        self._notify_delete(rel)
        return 0

    def rename(self, old, new):
        a,b=self._rel(old),self._rel(new); dst=self._upper_abs(b)
        if not self._is_visible(a) or not self._is_visible(b): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        res=self._resolve("/"+a)
        if not res: raise FuseOSError(errno.ENOENT)
        src=self._copy_up(a, res, deep_dir=True)
        os.makedirs(os.path.dirname(dst),exist_ok=True)
        try: os.replace(src,dst)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        os.makedirs(os.path.dirname(self._whiteout(a)),exist_ok=True); open(self._whiteout(a),"ab").close()
        self._notify_delete(a)
        self._notify_entry(b)
        return 0

    def truncate(self, path, length, fh=None):
        rel = self._rel(path)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        res=self._resolve("/"+rel)
        if not res: raise FuseOSError(errno.ENOENT)
        dest=self._copy_up(rel, res)
        try: os.truncate(dest,length)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def _metadata_target(self, path):
        rel = self._rel(path)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        res = self._resolve("/" + rel)
        if not res: raise FuseOSError(errno.ENOENT)
        return rel, self._copy_up(rel, res)

    def chmod(self, path, mode):
        rel, dest = self._metadata_target(path)
        try: os.chmod(dest, stat.S_IMODE(mode))
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def chown(self, path, uid, gid):
        rel, dest = self._metadata_target(path)
        try: os.chown(dest, uid, gid)
        except OSError as exc: raise FuseOSError(exc.errno or errno.EIO)
        self._notify_inode(rel)
        return 0

    def utimens(self, path, times=None):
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

    def _download_cached(self, dest, doc, urls, rel=""):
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
                self._mark_validated(self._validated_key(dest, doc))
                self._notify_inode(rel or doc.get("path") or "")
                return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{url}: {str(exc)[:100]}")
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                self._log(f"图片下载失败 {url}: {str(exc)[:120]}")
        raise FuseOSError(errno.EIO)

    def ensure_cached(self, rel, doc):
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
                os.utime(dest, None)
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
                    os.utime(dest, None)
                except OSError:
                    pass
                self._schedule_cache_verify(dest, rel, doc, urls)
                return dest
            self._download_cached(dest, doc, urls, rel=rel)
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
                        if os.stat(path).st_mtime < cutoff:
                            os.unlink(path)
                    except OSError:
                        continue
            for directory, dirs, _files in os.walk(root, topdown=False, followlinks=False):
                if directory == root:
                    continue
                try:
                    if not os.path.islink(directory):
                        os.rmdir(directory)
                except OSError:
                    continue
        finally:
            self._cache_sweep_lock.release()

    def close_all(self):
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
          state_path=None, lower_roots=None, upper=None, visible_manifest=None):
    try:
        from fuse import FUSE, Operations
    except Exception as exc:  # pragma: no cover - runtime dependency
        raise RuntimeError("fusepy 不可用，无法挂载元数据图片 FUSE 层") from exc
    fs = ImageFilesystem(root, owner=owner,
                         cache_dir=cache_dir, mirror=mirror, mirror_url=mirror_url,
                         timeout=timeout, log=log, state_path=state_path,
                         lower_roots=lower_roots, upper=upper,
                         visible_manifest=visible_manifest,
                         mountpoint=mountpoint)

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
             allow_other=True)
    finally:
        fs.close_all()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Anifin metadata image FUSE view")
    ap.add_argument("--src", required=True)
    ap.add_argument("--lower", action="append", default=[])
    ap.add_argument("--upper", default="")
    ap.add_argument("--visible-manifest", default="")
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
          visible_manifest=args.visible_manifest or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
