"""媒体元数据目录布局：

- 镜像 builtin 层只读（按年度/季度分层）。
- meta-view 是 OverlayFS 合并视图：
    lower = 官方 Git 增量层 : 镜像 builtin 年度层
    upper = 用户可写层（追番、下载 strm、自动补充/手动修改、删除 whiteout）
- <meta_dir> 默认就是合并视图 META_ROOT（不再另设 user_meta / meta 双目录）
  三级目录统一为 动漫 / 电视剧 / 电影
"""
import timing
import hashlib
import os
import shutil
import time

META_ROOT = os.environ.get("ANIFIN_META_ROOT", "/data/meta")
# OverlayFS 的 upper（用户可写层）真实路径：追番、已下载 strm、手动修改都在这层
USER_LAYER_ROOT = os.environ.get("ANIFIN_META_UPPER_ROOT", "/data/.anifin-overlay/upper")
BUILTIN_ROOT = os.environ.get("ANIFIN_BUILTIN_ROOT", "/data/builtin_meta")
DEFAULT_USER_ROOT = META_ROOT
# 本地自更新层（自动补集、本地刷新、小龙猫修改）与官方 Git 增量层
LOCAL_ROOT = os.environ.get("ANIFIN_META_LOCAL_ROOT", "/data/meta-local")
OFFICIAL_ROOT = os.environ.get("ANIFIN_OFFICIAL_META_ROOT", "/data/meta-official/current")
RELOAD_FILE = os.environ.get("ANIFIN_META_RELOAD_FILE", "/data/.anifin-overlay/reload")
MOUNT_MARKER = os.environ.get("ANIFIN_META_MOUNT_MARKER", "/data/.anifin-overlay/mounted_version")
CATS = ("动漫", "电视剧", "电影")
LEGACY_CATS = {"新番点播": "动漫"}


def local_root():
    return LOCAL_ROOT


def local_work_root(rel, create=False):
    """本地自更新层的作品目录（直接写 backing 目录，绕开合并视图）。"""
    p = os.path.join(local_root(), str(rel or "").strip("/"))
    if create:
        os.makedirs(p, exist_ok=True)
    return p


def local_layer_path(rel=""):
    return os.path.join(local_root(), str(rel or "").strip("/"))


def request_view_reload(wait=False, timeout=15, log=None):
    """通知 overlay_supervisor 按当前配置重新挂载 meta-view。"""
    import time
    try:
        reload_file = RELOAD_FILE
        parent = os.path.dirname(reload_file) or "."
        if not os.path.isdir(parent):
            return False
        with open(reload_file, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError as exc:
        if log:
            try:
                log(f"请求 OverlayFS 重挂载失败: {exc}")
            except Exception:
                pass
        return False
    if not wait:
        return True
    marker = MOUNT_MARKER
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if os.path.isfile(marker) and os.path.getmtime(marker) >= os.path.getmtime(reload_file) - 2:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    if log:
        try:
            log("等待 OverlayFS 重挂载超时")
        except Exception:
            pass
    return False



def restore_quarter_whiteout(name, timeout=30):
    """Ask the mount supervisor to remove a deleted quarter's whiteout."""
    import json
    import stat
    import re
    import uuid
    if not re.fullmatch(r"\d{4}年-(冬季番|春季番|夏季番|秋季番)", name or ""):
        raise ValueError("季度目录名不合法")
    path = os.path.join(USER_LAYER_ROOT, "动漫", name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not (stat.S_ISCHR(info.st_mode) and os.major(info.st_rdev) == 0
            and os.minor(info.st_rdev) == 0):
        return False
    parent = os.path.dirname(RELOAD_FILE)
    token = os.path.join(parent, "restore-" + uuid.uuid4().hex)
    req, result = token + ".request", token + ".result"
    temp = token + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump({"quarter": name}, f)
    os.replace(temp, req)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(result, encoding="utf-8") as f:
                response = json.load(f)
            os.unlink(result)
            if not response.get("ok"):
                raise RuntimeError(response.get("error") or "恢复季度失败")
            return True
        except FileNotFoundError:
            time.sleep(0.3)
    raise RuntimeError("等待季度恢复超时，请稍后检查目录")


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


def is_managed_path(path):
    """Reject user destinations that overlap the built-in or overlay storage."""
    if not path:
        return False
    candidate = os.path.realpath(os.path.expanduser(str(path)))
    protected = (META_ROOT, BUILTIN_ROOT, LOCAL_ROOT, OFFICIAL_ROOT,
                 "/data/meta-official", "/data/.anifin-overlay",
                 "/data/.anifin-runtime", "/data/meta", "/data/builtin_meta")
    for root in protected:
        root = os.path.realpath(root)
        try:
            if os.path.commonpath((candidate, root)) in (candidate, root):
                return True
        except ValueError:
            continue
    return False


def ensure_layout(cfg=None, log=None):
    """检查 OverlayFS 挂载并创建用户元数据目录。"""
    log = log or _log_default
    cfg = cfg or {}
    user_root = (cfg.get("meta_dir") or "").strip() or DEFAULT_USER_ROOT
    if user_root == "/data/user_meta":
        user_root = DEFAULT_USER_ROOT
    info = {"user_root": user_root}
    try:
        os.makedirs(LOCAL_ROOT, exist_ok=True)
    except OSError as e:
        log(f"创建本地自更新层失败 {LOCAL_ROOT}: {str(e)[:80]}")
    try:
        if os.environ.get("ANIFIN_OVERLAY_REQUIRED") == "1":
            info["builtin"] = {"ok": os.path.isfile(os.path.join(BUILTIN_ROOT, "catalog.json.gz"))}
        else:
            info["builtin"] = sync_builtin_root(log)
    except Exception as e:                          # noqa: BLE001
        info["builtin"] = {"ok": False, "error": str(e)[:160]}
        log(f"内置元数据同步失败: {str(e)[:160]}")
    if info["builtin"].get("ok"):
        standalone = os.environ.get("ANIFIN_STANDALONE") == "1"
        if not os.path.ismount(META_ROOT):
            if not standalone:
                info["meta_error"] = "OverlayFS 未挂载"
                return info
            # Standalone Docker mode: use a normal writable metadata directory.
            if os.path.realpath(META_ROOT) != os.path.realpath(BUILTIN_ROOT):
                if not os.path.isfile(os.path.join(META_ROOT, "catalog.json.gz")):
                    try:
                        os.makedirs(META_ROOT, exist_ok=True)
                        shutil.copytree(BUILTIN_ROOT, META_ROOT, dirs_exist_ok=True)
                        log(f"独立模式：已复制内置元数据到 {META_ROOT}")
                    except Exception as e:              # noqa: BLE001
                        info["meta_error"] = str(e)[:160]
                        return info
        try:
            for cat in CATS:
                os.makedirs(os.path.join(META_ROOT, cat), exist_ok=True)
        except OSError as e:
            info["meta_error"] = str(e)[:160]
            return info
    for base in (user_root,):
        if os.path.realpath(base) == os.path.realpath(META_ROOT):
            continue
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
