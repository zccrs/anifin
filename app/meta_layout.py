"""媒体元数据目录布局：

- /data/builtin_meta            内建只读元数据（镜像 /app/builtin_meta 复制到共享卷，JF 容器才能沿软链读取）
- /data/meta/<动漫|电视剧|电影>/<季度|年份分组>   元数据目录：默认是指向 builtin 的相对软链；
                                  用户刷新/删除/新增季度后由应用写入真实目录
- <meta_dir>（默认 /data/user_meta）  用户元数据：追番复制过来的元数据、小龙猫放的作品、以及下载后的 strm
  三级目录统一为 动漫 / 电视剧 / 电影
"""
import timing
import hashlib
import os
import shutil
import time

META_ROOT = "/data/meta"
BUILTIN_ROOT = "/data/builtin_meta"
DEFAULT_USER_ROOT = "/data/user_meta"
CATS = ("动漫", "电视剧", "电影")
LEGACY_CATS = {"新番点播": "动漫"}


def _log_default(msg):
    print(f"[meta_layout] {msg}", flush=True)


def _image_builtin():
    p = os.environ.get("CHASEANIME_IMAGE_BUILTIN", "").strip()
    if p and os.path.isdir(p):
        return p
    if os.path.isdir("/app/builtin_meta"):
        return "/app/builtin_meta"
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cand = os.path.join(here, "builtin_meta")
    return cand if os.path.isdir(cand) else ""


EXTERNAL_META_MARKER = ".anifin_meta_ready"


def _wait_external_builtin(log, timeout=600):
    """LPK 模式下代码镜像不含元数据，等待同应用 meta 服务把元数据写入共享卷。"""
    marker = os.path.join(BUILTIN_ROOT, EXTERNAL_META_MARKER)
    catalog = os.path.join(BUILTIN_ROOT, "catalog.json.gz")
    t0 = time.time()
    last_log = 0
    while True:
        if os.path.isfile(marker) and os.path.isfile(catalog):
            return {"ok": True, "external": True, "reused": True}
        elapsed = time.time() - t0
        if elapsed >= timeout:
            return {"ok": False, "error": f"等待元数据服务超时({int(timeout)}s): {BUILTIN_ROOT}"}
        if elapsed - last_log >= 15:
            log("等待元数据服务写入内置元数据 ...")
            last_log = elapsed
        time.sleep(1)


def _catalog_hash(root):
    p = os.path.join(root, "catalog.json.gz")
    if not os.path.isfile(p):
        return ""
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _remove_path(p):
    if os.path.islink(p) or os.path.isfile(p):
        os.unlink(p)
    elif os.path.isdir(p):
        shutil.rmtree(p)


def sync_builtin_root(log=None):
    """把镜像内内置元数据同步成 /data/builtin_meta 真实目录（JF 容器共享 /media/anif 才能访问）。"""
    log = log or _log_default
    src = _image_builtin()
    if not src or not os.path.isdir(src):
        # 代码镜像默认不内嵌元数据：由 LPK 中的 meta 服务从镜像仓库拉取元数据镜像并写入共享卷
        timeout = float(os.environ.get("CHASEANIME_EXTERNAL_META_TIMEOUT") or timing.seconds("startup_seconds"))
        return _wait_external_builtin(log, timeout)
    want = _catalog_hash(src)
    if not want:
        return {"ok": False, "error": "镜像内置 catalog 缺失"}
    if os.path.islink(BUILTIN_ROOT):
        _remove_path(BUILTIN_ROOT)
    marker = os.path.join(BUILTIN_ROOT, ".catalog_hash")
    if os.path.isdir(BUILTIN_ROOT) and os.path.isfile(marker):
        try:
            if open(marker, encoding="utf-8").read().strip() == want:
                return {"ok": True, "reused": True}
        except OSError:
            pass
    t0 = time.time()
    log(f"同步内置元数据到共享卷 {src} -> {BUILTIN_ROOT}")
    tmp = BUILTIN_ROOT + ".tmp"
    _remove_path(tmp)
    shutil.copytree(src, tmp, symlinks=True)
    _remove_path(BUILTIN_ROOT)
    os.replace(tmp, BUILTIN_ROOT)
    try:
        open(marker, "w", encoding="utf-8").write(want)
    except OSError:
        pass
    log(f"内置元数据同步完成 {int(time.time() - t0)}s")
    return {"ok": True, "copied": True, "seconds": int(time.time() - t0)}


def _migrate_legacy_meta(user_root, log):
    """旧版本把用户元数据放在 /data/meta 下（真实目录）；首次建新布局时搬到 user meta。"""
    if os.path.exists(os.path.join(META_ROOT, ".seeded")):
        return
    for legacy, cat in LEGACY_CATS.items():
        legacy = "新番点播" if legacy == "新番点播" else legacy
    for src_name in ("新番点播", "动漫", "电视剧", "电影"):
        src = os.path.join(META_ROOT, src_name)
        if not (os.path.isdir(src) and not os.path.islink(src)):
            continue
        cat = LEGACY_CATS.get(src_name, src_name)
        dst = os.path.join(user_root, cat)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(dst):
                shutil.move(src, dst)
                log(f"迁移旧元数据目录 {src} -> {dst}")
            else:
                for x in os.listdir(src):
                    sp = os.path.join(src, x)
                    dp = os.path.join(dst, x)
                    if not os.path.exists(dp):
                        shutil.move(sp, dp)
                _remove_path(src)
                log(f"合并旧元数据目录 {src} -> {dst}")
        except Exception as e:                      # noqa: BLE001
            log(f"迁移旧元数据目录失败 {src}: {str(e)[:100]}")


def _seed_meta_symlinks(log):
    os.makedirs(META_ROOT, exist_ok=True)
    seeded = os.path.exists(os.path.join(META_ROOT, ".seeded"))
    for cat in CATS:
        catdir = os.path.join(META_ROOT, cat)
        os.makedirs(catdir, exist_ok=True)
        if seeded:
            continue
        bcat = os.path.join(BUILTIN_ROOT, cat)
        if not os.path.isdir(bcat):
            continue
        for name in sorted(os.listdir(bcat)):
            bp = os.path.join(bcat, name)
            if not os.path.isdir(bp) or name.startswith("."):
                continue
            lp = os.path.join(catdir, name)
            if os.path.lexists(lp):
                continue
            rel = os.path.relpath(bp, catdir)
            try:
                os.symlink(rel, lp)
            except OSError as e:
                log(f"创建元数据软链失败 {lp}: {str(e)[:80]}")
    if not seeded:
        try:
            open(os.path.join(META_ROOT, ".seeded"), "w", encoding="utf-8").write(str(int(time.time())))
        except OSError:
            pass


def ensure_layout(cfg=None, log=None):
    """启动时调用：内建同步共享卷、建立 meta 软链农场、建立 user meta 三级目录。"""
    log = log or _log_default
    cfg = cfg or {}
    user_root = (cfg.get("meta_dir") or "").strip() or DEFAULT_USER_ROOT
    if user_root == META_ROOT:
        user_root = DEFAULT_USER_ROOT
    info = {"user_root": user_root}
    try:
        info["builtin"] = sync_builtin_root(log)
    except Exception as e:                          # noqa: BLE001
        info["builtin"] = {"ok": False, "error": str(e)[:160]}
        log(f"内置元数据同步失败: {str(e)[:160]}")
    if info["builtin"].get("ok"):
        try:
            _migrate_legacy_meta(user_root, log)
            _seed_meta_symlinks(log)
        except Exception as e:                          # noqa: BLE001
            info["meta_error"] = str(e)[:160]
            log(f"元数据目录初始化失败: {str(e)[:160]}")
    for base in (user_root,):
        for cat in CATS:
            try:
                os.makedirs(os.path.join(base, cat), exist_ok=True)
            except Exception as e:                  # noqa: BLE001
                log(f"创建用户元数据目录失败 {base}/{cat}: {str(e)[:80]}")
    return info


def work_dir_for(user_root, rel):
    """返回某个作品当前真实所在根（user meta 优先，其次 /data/meta）。"""
    p = os.path.join(user_root, rel)
    if os.path.isdir(p):
        return user_root, p
    p2 = os.path.join(META_ROOT, rel)
    if os.path.isdir(p2):
        return META_ROOT, p2
    return None, None


def normalize_cat(name):
    return LEGACY_CATS.get(name, name)


def meta_quarters(cat="动漫"):
    base = os.path.join(META_ROOT, cat)
    if not os.path.isdir(base):
        return []
    return sorted(x for x in os.listdir(base)
                  if os.path.isdir(os.path.join(base, x)) and not x.startswith("."))


def meta_category_dirs(cat):
    """给 Jellyfin 的元数据媒体库路径（JF 容器视角）: 每个季度/年份分组一条。"""
    base = os.path.join(META_ROOT, cat)
    if not os.path.isdir(base):
        return []
    paths = [os.path.join(base, x) for x in meta_quarters(cat)]
    return paths or [base]


def user_category_dirs(user_root, cat):
    base = os.path.join(user_root, cat)
    if not os.path.isdir(base):
        return []
    paths = [os.path.join(base, x) for x in sorted(os.listdir(base))
             if os.path.isdir(os.path.join(base, x)) and not x.startswith(".")]
    return paths or [base]


def jf_visible_path(p):
    """宿主机 /data/... 路径转成内嵌 JF 容器里看到的 /media/anif/... 路径。"""
    p = os.path.normpath(str(p or ""))
    if p == "/data":
        return "/media/anif"
    if p.startswith("/data/"):
        return "/media/anif/" + p[len("/data/"):]
    return p
