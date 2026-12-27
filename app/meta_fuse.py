"""Read-only FUSE view over metadata layers with on-demand image mapping.

A metadata layer contains text files plus ``<image>.anifin-stat`` sidecars and
no image binaries. This filesystem hides sidecars and exposes each sidecar as
the virtual image file described by it:

- ``getattr``/``readdir`` use the sidecar's size/mtime/mode without downloading
- ``open``/``read`` resolve the manifest media raw URL, download and cache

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
import threading
import time
import urllib.request
import uuid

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


class ImageFilesystem:
    """Minimal FUSE operations backed by a metadata directory."""

    def __init__(self, root, manifest_path=None, owner=None, cache_dir=None,
                 mirror="github", mirror_url="", timeout=DEFAULT_TIMEOUT,
                 fetch=None, log=None, config_path=None, state_path=None,
                 lower_roots=None, upper=None, visible_manifest=None):
        self.root = os.path.abspath(str(root))
        self.lower_roots = [os.path.abspath(str(p)) for p in (lower_roots or [root])]
        self.upper = os.path.abspath(str(upper)) if upper else ""
        self.visible_manifest = str(visible_manifest or "")
        self._visible_cache_key = object()
        self._visible_paths = None
        if self.upper:
            os.makedirs(self.upper, exist_ok=True)
        self.manifest_path = str(manifest_path or "")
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
            if doc.get("path") != rel:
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
            rel=self._rel(path); dest=self._upper_abs(rel); os.makedirs(os.path.dirname(dest),exist_ok=True)
            if not os.path.exists(dest):
                if res["kind"]=="virtual": shutil.copyfile(self.ensure_cached(rel,res["doc"]),dest)
                else: shutil.copy2(res["abs"],dest,follow_symlinks=False)
            try: os.unlink(self._whiteout(rel))
            except FileNotFoundError: pass
            fd=os.open(dest,flags)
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
        os.makedirs(os.path.dirname(self._upper_abs(self._rel(path))), exist_ok=True)
        return os.pwrite(fd, data, offset)

    def create(self, path, mode, fi=None):
        if not self._is_visible(self._rel(path)): raise FuseOSError(errno.ENOENT)
        if not self.upper: raise FuseOSError(errno.EROFS)
        rel=self._rel(path); dest=self._upper_abs(rel); os.makedirs(os.path.dirname(dest),exist_ok=True)
        if self._is_whiteout_device(dest): os.unlink(dest)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        fd=os.open(dest,os.O_CREAT|os.O_TRUNC|os.O_RDWR,mode)
        with self._fh_lock: fh=self._fh_next; self._fh_next+=1; self._fhs[fh]=fd
        return fh

    def unlink(self, path):
        rel=self._rel(path); up=self._upper_abs(rel)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if os.path.lexists(up): os.unlink(up)
        os.makedirs(os.path.dirname(up),exist_ok=True)
        if (any(os.path.lexists(os.path.join(r,*rel.split("/"))) for r in self.lower_roots)
                or self._read_stat(rel)):
            open(self._whiteout(rel),"ab").close()
        return 0

    def mkdir(self, path, mode):
        if not self._is_visible(self._rel(path)): raise FuseOSError(errno.ENOENT)
        rel=self._rel(path); dest=self._upper_abs(rel)
        if self._is_whiteout_device(dest): os.unlink(dest)
        os.makedirs(dest,mode=mode,exist_ok=True)
        try: os.unlink(self._whiteout(rel))
        except FileNotFoundError: pass
        return 0

    def rmdir(self, path):
        rel=self._rel(path); up=self._upper_abs(rel)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if os.path.isdir(up): shutil.rmtree(up)
        os.makedirs(os.path.dirname(up),exist_ok=True); open(self._whiteout(rel),"ab").close(); return 0

    def rename(self, old, new):
        a,b=self._rel(old),self._rel(new); src=self._upper_abs(a); dst=self._upper_abs(b)
        if not self._is_visible(a) or not self._is_visible(b): raise FuseOSError(errno.ENOENT)
        if not os.path.lexists(src):
            res=self._resolve("/"+a)
            if not res: raise FuseOSError(errno.ENOENT)
            os.makedirs(os.path.dirname(src),exist_ok=True)
            if res["kind"]=="virtual": shutil.copyfile(self.ensure_cached(a,res["doc"]),src)
            elif res["kind"]=="dir": shutil.copytree(res["abs"],src,dirs_exist_ok=True)
            else: shutil.copy2(res["abs"],src,follow_symlinks=False)
        os.makedirs(os.path.dirname(dst),exist_ok=True); os.replace(src,dst)
        os.makedirs(os.path.dirname(self._whiteout(a)),exist_ok=True); open(self._whiteout(a),"ab").close(); return 0

    def truncate(self, path, length, fh=None):
        rel=self._rel(path); dest=self._upper_abs(rel)
        if not self._is_visible(rel): raise FuseOSError(errno.ENOENT)
        if not os.path.lexists(dest):
            res=self._resolve("/"+rel)
            if not res: raise FuseOSError(errno.ENOENT)
            os.makedirs(os.path.dirname(dest),exist_ok=True)
            if res["kind"]=="virtual": shutil.copyfile(self.ensure_cached(rel,res["doc"]),dest)
            else: shutil.copy2(res["abs"],dest,follow_symlinks=False)
        os.truncate(dest,length); return 0

    # -- download cache ----------------------------------------------------
    def _catalog_roots(self):
        roots = [self.root]
        if self.manifest_path:
            root = os.path.dirname(os.path.abspath(self.manifest_path))
            if root and root not in roots:
                roots.append(root)
        return tuple(roots)

    def _cache_key(self, rel, doc, manifest, state=None, catalog_roots=None):
        sha = str(doc.get("sha256") or "").strip().lower()
        if MS.is_sha256(sha):
            return os.path.join(self.cache_dir, sha[:2], sha)
        if catalog_roots is None:
            catalog_roots = self._catalog_roots()
        lookup = doc.get("path") or rel
        entry = (MM.resolve_media_entry(lookup, manifest, state,
                                         catalog_roots=catalog_roots)
                 if state is not None
                 else MM.entry_for_path(lookup, manifest,
                                        catalog_roots=catalog_roots)[1])
        repo = str((entry or {}).get("media_repo") or "unknown")
        commit = str((entry or {}).get("media_commit") or "unknown")
        digest = hashlib.sha256(f"{repo}@{commit}/{rel}".encode("utf-8", "surrogateescape")).hexdigest()
        return os.path.join(self.cache_dir, digest[:2], digest)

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

    def _cache_ok(self, path, doc):
        key = self._validated_key(path, doc)
        with self._validated_lock:
            if key in self._validated:
                return True
        try:
            st = os.stat(path)
        except OSError:
            return False
        if st.st_size != int(doc.get("size") or 0):
            return False
        sha = str(doc.get("sha256") or "").strip().lower()
        if sha:
            try:
                if self._sha256_file(path) != sha:
                    return False
            except OSError:
                return False
        with self._validated_lock:
            if len(self._validated) > 4000:
                self._validated.clear()
            self._validated.add(key)
        return True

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

    def _download_cached(self, dest, doc, urls):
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
                with self._validated_lock:
                    self._validated.add(self._validated_key(dest, doc))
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
        manifest = MM.load_manifest(self.manifest_path or self.root)
        if not manifest:
            self._log("缺少 manifest.json，无法解析图片 raw URL")
            raise FuseOSError(errno.EIO)
        state = self._load_state()
        stat_path = doc.get("path")
        dirs = []
        if self.state_path:
            root = os.path.dirname(os.path.abspath(self.state_path))
            dirs = [os.path.join(root, "repo.git"), os.path.join(root, "base.git")]
        catalog_roots = self._catalog_roots()
        owner = self.owner
        if not owner and not manifest.get("owner"):
            owner = MM.configured_owner(config_path=self.config_path)
        urls = MM.raw_urls(rel, manifest=manifest, owner=owner,
                           mirror=self.mirror, mirror_url=self.mirror_url,
                           stat_path=stat_path, state=state, git_dirs=dirs,
                           catalog_roots=catalog_roots)
        if not urls:
            self._log(f"manifest/state 中无匹配媒体仓库映射: {rel}")
            raise FuseOSError(errno.EIO)
        dest = self._cache_key(rel, doc, manifest, state, catalog_roots=catalog_roots)
        if self._cache_ok(dest, doc):
            return dest
        lock = self._lock_for(dest)
        with lock:
            if self._cache_ok(dest, doc):
                return dest
            self._download_cached(dest, doc, urls)
        return dest

    def close_all(self):
        with self._fh_lock:
            fds = list(self._fhs.values())
            self._fhs.clear()
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass


def serve(mountpoint, root, manifest_path=None, owner=None, cache_dir=None,
          mirror="github", mirror_url="", timeout=DEFAULT_TIMEOUT, log=None,
          state_path=None, lower_roots=None, upper=None, visible_manifest=None):
    try:
        from fuse import FUSE, Operations
    except Exception as exc:  # pragma: no cover - runtime dependency
        raise RuntimeError("fusepy 不可用，无法挂载元数据图片 FUSE 层") from exc
    fs = ImageFilesystem(root, manifest_path=manifest_path, owner=owner,
                         cache_dir=cache_dir, mirror=mirror, mirror_url=mirror_url,
                         timeout=timeout, log=log, state_path=state_path,
                         lower_roots=lower_roots, upper=upper,
                         visible_manifest=visible_manifest)

    class Ops(Operations):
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
    ap.add_argument("--manifest", default="")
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
    serve(args.mount, args.src, manifest_path=args.manifest or None, owner=owner,
          cache_dir=args.cache or None, mirror=mirror, mirror_url=mirror_url,
          timeout=args.timeout, log=log, state_path=args.state or None,
          lower_roots=args.lower or None, upper=args.upper or None,
          visible_manifest=args.visible_manifest or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
