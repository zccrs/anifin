"""增量元数据同步：单 commit blobless Git 基座 + 官方中间只读层。

镜像里的 ``/app/meta_git/base.git`` 只包含当前元数据发布 commit 的
commit/tree 对象（不带 blob，体积很小）。运行时把它复制到可写的
``/data/meta-official/repo.git``，按需从配置的 Git 仓库抓取新 commit/
tree，计算与基座 commit 的文件差异，只把有变化的文件写入
``/data/meta-official/versions/<commit>/``。OverlayFS 再用

    lowerdir = 官方中间层 : 镜像内置年度数据层

把三层叠加成同一个 ``/data/meta-view``（最上层是用户可写层）。用户自己
的追番/下载/手动修改始终落在用户层，不会与仓库更新冲突。
"""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import config as C
import meta_layout as ML
import meta_manifest as MM

DEFAULT_SETTINGS = {
    "mode": "git",                   # 元数据只通过官方 Git 仓库更新
    "enabled": True,
    "repo": "anifin-meta",           # 仓库名默认不变；owner 由环境/配置决定
    "branch": "master",
    "interval_minutes": 60,
    "priority": "official",
    "mirror": "github",
    "mirror_url": "",
}

MIRROR_PRESETS = [
    {"id": "github", "label": "GitHub 官方"},
    {"id": "ghproxy", "label": "gh-proxy.com 加速"},
    {"id": "ghfast", "label": "ghfast.top 加速"},
    {"id": "kkgithub", "label": "kkgithub 镜像"},
    {"id": "ghproxynet", "label": "ghproxy.net 加速"},
    {"id": "custom", "label": "自定义镜像地址"},
]
MIRROR_IDS = {x["id"] for x in MIRROR_PRESETS}


def mirror_options():
    return [dict(x) for x in MIRROR_PRESETS]

BASE_ROOT = os.environ.get("ANIFIN_META_GIT_BASE", "/app/meta_git")
OFFICIAL_ROOT = os.environ.get("ANIFIN_META_OFFICIAL_ROOT", "/data/meta-official")
RELOAD_FILE = os.environ.get("ANIFIN_META_RELOAD_FILE", "/data/.anifin-overlay/reload")
MOUNT_MARKER = os.environ.get("ANIFIN_META_MOUNT_MARKER", "/data/.anifin-overlay/mounted_version")
STATE_FILE = "state.json"
IMAGE_SUFFIXES = (".webp", ".jpg", ".jpeg", ".png", ".avif")

_lock = threading.Lock()
_running = threading.Event()


class GitError(RuntimeError):
    pass


def settings(cfg):
    """Return normalized meta_sync settings from the app config dict."""
    raw = (cfg or {}).get("meta_sync") or {}
    out = dict(DEFAULT_SETTINGS)
    for key in DEFAULT_SETTINGS:
        if key in raw and raw[key] is not None:
            out[key] = raw[key]
    out["mode"] = "git"
    out["repo"] = MM.configured_meta_repo()
    out["branch"] = str(out.get("branch") or DEFAULT_SETTINGS["branch"]).strip()
    try:
        out["interval_minutes"] = max(1, int(out.get("interval_minutes") or DEFAULT_SETTINGS["interval_minutes"]))
    except (TypeError, ValueError):
        out["interval_minutes"] = DEFAULT_SETTINGS["interval_minutes"]
    out["enabled"] = bool(out.get("enabled", True))
    out["priority"] = "official"
    out["mirror"] = str(out.get("mirror") or "github").strip().lower()
    if out["mirror"] not in MIRROR_IDS:
        out["mirror"] = "github"
    out["mirror_url"] = str(out.get("mirror_url") or "").strip()
    if out["mirror"] == "custom" and not out["mirror_url"]:
        out["mirror"] = "github"
    return out


def _git(git_dir, args, *, input_bytes=None, timeout=900, check=True, env_extra=None):
    cmd = ["git", "-c", "safe.directory=*", "-c", "http.version=HTTP/1.1",
           "-c", "gc.auto=0", "-c", "maintenance.auto=false",
           "--git-dir", str(git_dir)] + list(args)
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env["LC_ALL"] = "C"
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout, env=env)
    except FileNotFoundError:
        raise GitError("系统缺少 git 命令（镜像应内置 git）")
    except subprocess.TimeoutExpired:
        raise GitError("git 操作超时：" + " ".join(str(x) for x in args[:3]))
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError((err[-1] if err else f"git exit {proc.returncode}")[:300])
    return proc


def _missing_blobs(root_repo, shas):
    if not shas:
        return []
    probe = _git(root_repo, ["cat-file", "--batch-check"],
                 input_bytes=("\n".join(shas) + "\n").encode("ascii"),
                 check=False, env_extra={"GIT_NO_LAZY_FETCH": "1"})
    if probe.returncode != 0:
        # Older Git may try to contact the promisor remote despite
        # GIT_NO_LAZY_FETCH; treat all requested objects as missing so the
        # caller falls back to the explicit fetch path.
        return list(shas)
    rows = probe.stdout.decode("ascii").splitlines()
    if len(rows) != len(shas):
        raise GitError("无法检查元数据 git 对象")
    return [row.split()[0] for row in rows if len(row.split()) >= 2 and row.split()[1] == "missing"]


def _prefetch_blobs(root_repo, shas, log, target=None):
    """Fetch missing objects, using a filtered pack for large base differences."""
    missing = _missing_blobs(root_repo, list(dict.fromkeys(s for s in shas if s)))
    if not missing:
        return
    if len(missing) > 1000 and target:
        log(f"元数据基座较旧，批量获取目标提交的小文件（缺失 {len(missing)} 个）")
        proc = _git(root_repo, ["fetch", "--refetch", "--no-tags",
                               "--no-write-fetch-head", "--filter=blob:limit=1m",
                               "origin", target], check=False, timeout=1800)
        if proc.returncode:
            raise GitError("批量获取元数据失败，请稍后重试或升级内建元数据镜像")
        missing = _missing_blobs(root_repo, missing)
        if len(missing) > 1000:
            raise GitError("大量大文件仍缺失，请升级内建元数据镜像")
    if missing:
        log(f"按需获取缺失的元数据文件 {len(missing)} 个")
    # ``git cat-file --batch`` triggers one promisor fetch per missing blob,
    # which turns a few hundred changed files into hundreds of serial HTTP
    # requests (slow and easy to break on a single transient network error).
    # Ask the promisor remote for a whole chunk of blob IDs in one request.
    for i in range(0, len(missing), 100):
        chunk = missing[i:i + 100]
        payload = ("\n".join(chunk) + "\n").encode("ascii")
        proc = None
        for attempt in range(3):
            proc = _git(root_repo, [
                "-c", "fetch.negotiationAlgorithm=noop",
                "fetch", "origin", "--no-tags", "--no-write-fetch-head",
                "--recurse-submodules=no", "--filter=blob:none", "--stdin",
            ], input_bytes=payload, check=False, timeout=1800)
            if proc.returncode == 0:
                break
            if attempt < 2:
                time.sleep(1 + attempt)
        if proc is not None and proc.returncode:
            raise GitError("按需拉取元数据失败")
    if _missing_blobs(root_repo, missing):
        raise GitError("部分元数据文件获取失败")



@contextmanager
def _blob_reader(root_repo):
    """Read many local blobs through one Git process."""
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    proc = subprocess.Popen(
        ["git", "-c", "safe.directory=*", "--git-dir", str(root_repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)

    def read(sha):
        proc.stdin.write((sha + "\n").encode("ascii"))
        proc.stdin.flush()
        header = proc.stdout.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise GitError("无法读取元数据 git 对象")
        size = int(header[2])
        data = proc.stdout.read(size)
        if len(data) != size or proc.stdout.read(1) != b"\n":
            raise GitError("元数据 git 对象读取不完整")
        return data

    try:
        yield read
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=30)


def _repo_raw_url(repo):
    repo = str(repo or "").strip()
    if not repo:
        raise GitError("未配置元数据 git 仓库")
    if "://" in repo or repo.startswith("git@") or repo.startswith("/"):
        return repo
    if repo.count("/") == 1:
        return f"https://github.com/{repo}.git"
    raise GitError("仓库格式应为 owner/repo 或完整 URL")


def _add_token(url, token=""):
    if token and url.startswith(("https://", "http://")):
        if "@" not in url.split("://", 1)[1].split("/", 1)[0]:
            prefix, rest = url.split("://", 1)
            url = f"{prefix}://x-access-token:{token}@{rest}"
    return url


def repo_url(repo, token=""):
    return _add_token(_repo_raw_url(repo), token)


def _mirror_url(raw, preset, mirror_url=""):
    if preset == "custom":
        if mirror_url:
            if "{url}" in mirror_url:
                return mirror_url.replace("{url}", raw)
            return mirror_url.rstrip("/") + "/" + raw
        return raw
    if preset == "github":
        return raw
    if preset == "ghproxy":
        return "https://gh-proxy.com/" + raw
    if preset == "ghfast":
        return "https://ghfast.top/" + raw
    if preset == "ghproxynet":
        return "https://ghproxy.net/" + raw
    if preset == "kkgithub":
        if raw.startswith("https://github.com/"):
            return "https://kkgithub.com/" + raw[len("https://github.com/"):]
        return raw
    return raw


def repo_urls(repo, token="", primary="github", mirror_url=""):
    """Return ordered (preset_id, label, url) candidates.

    GitHub URLs get built-in domestic acceleration fallbacks. The selected
    primary preset is first; all other presets follow. Tokens are only sent
    to github.com (never leaked to third-party mirrors).
    """
    raw = _repo_raw_url(repo)
    primary = str(primary or "github").strip().lower()
    if primary not in MIRROR_IDS:
        primary = "github"
    is_github = raw.startswith(("https://github.com/", "http://github.com/"))
    if not is_github:
        return [("custom", "自定义仓库", _add_token(raw, token))]
    order = [primary] + [x["id"] for x in MIRROR_PRESETS if x["id"] != primary and x["id"] != "custom"]
    out = []
    seen = set()
    labels = {x["id"]: x["label"] for x in MIRROR_PRESETS}
    for pid in order:
        url = _mirror_url(raw, pid, mirror_url if pid == "custom" else "")
        if url in seen:
            continue
        seen.add(url)
        if pid == "github":
            url = _add_token(url, token)
        out.append((pid, labels[pid], url))
    return out


def list_branches(repo, branch="", token="", primary="github", mirror_url="", timeout=25):
    """List remote branch names for the configured metadata repository."""
    raw_repo = _repo_raw_url(repo)
    candidates = repo_urls(raw_repo, token or "", primary or "github", mirror_url or "")
    errors = []
    for _pid, label, url in candidates:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["LC_ALL"] = "C"
        try:
            proc = subprocess.run(
                ["git", "-c", "http.version=HTTP/1.1", "ls-remote", "--heads", url],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
        except FileNotFoundError:
            raise GitError("系统缺少 git 命令")
        except subprocess.TimeoutExpired:
            errors.append(label + ": 超时")
            continue
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            errors.append(label + ": " + _redact(err[-1] if err else f"exit {proc.returncode}"))
            continue
        branches = set()
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            if "\trefs/heads/" in line:
                name = line.split("\trefs/heads/", 1)[1].strip()
                if name:
                    branches.add(name)
        out = sorted(branches)
        cur = str(branch or "").strip()
        if cur and cur not in out:
            out.insert(0, cur)
        return {"ok": True, "branches": out, "source": label}
    raise GitError("获取分支列表失败：" + "；".join(errors or ["无可用仓库地址"]))


def probe_mirrors(repo="", timeout=6):
    """Probe built-in acceleration mirrors in parallel via git ls-remote."""
    raw_repo = _repo_raw_url(repo or MM.configured_meta_repo())
    presets = [p for p in MIRROR_PRESETS if p["id"] != "custom"]
    timeout = max(1.0, float(timeout))

    def probe_one(preset):
        pid = preset["id"]
        label = preset["label"]
        url = _mirror_url(raw_repo, pid)
        started = time.monotonic()
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["LC_ALL"] = "C"
        ok = False
        error = ""
        try:
            proc = subprocess.run(
                ["git", "-c", "http.version=HTTP/1.1", "ls-remote", "--heads", url],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
        except FileNotFoundError:
            error = "系统缺少 git 命令"
        except subprocess.TimeoutExpired:
            error = "超时"
        else:
            if proc.returncode == 0:
                ok = True
            else:
                err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
                error = _redact(err[-1] if err else f"exit {proc.returncode}")
        ms = int(round((time.monotonic() - started) * 1000))
        return {"id": pid, "label": label, "ok": ok, "ms": ms,
                "latency_ms": ms, "error": error}

    with ThreadPoolExecutor(max_workers=len(presets)) as pool:
        results = list(pool.map(probe_one, presets))
    ok_results = [r for r in results if r["ok"]]
    recommended = ""
    if ok_results:
        recommended = min(ok_results, key=lambda r: (r["ms"], 0 if r["id"] == "github" else 1))["id"]
    return {"ok": True, "repo": raw_repo, "results": results, "recommended": recommended}


def _redact(text):
    text = str(text or "")
    # Avoid leaking a configured token into status/errors/logs.
    for token in _TOKEN_CACHE:
        if token and len(token) >= 4:
            text = text.replace(token, "***")
    return text


_TOKEN_CACHE = []


def _base_paths(base_root):
    root = Path(base_root)
    if not (root / "base.git").is_dir():
        # Accept old package layouts that nested the whole directory.
        candidates = sorted(root.glob("**/base.git"), key=lambda p: len(p.parts))
        if candidates:
            root = candidates[0].parent
    return root / "base.git", root / "BASE_COMMIT"


def base_commit(base_root=None):
    """Return commit hash described by the image's blobless git base."""
    base_repo, commit_file = _base_paths(base_root or BASE_ROOT)
    if not base_repo.is_dir():
        raise GitError("当前应用镜像不含 git 元数据基座（/app/meta_git/base.git）")
    if commit_file.is_file():
        value = commit_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    proc = _git(base_repo, ["rev-parse", "HEAD"])
    return proc.stdout.decode().strip()


def _load_state(official_root):
    p = Path(official_root) / STATE_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex[:8])
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _state_path(official_root):
    return Path(official_root) / STATE_FILE


def ensure_image_base(base_root=None, official_root=None, log=None):
    """Validate/reset official layer against the image's embedded git base.

    Needed after app image upgrades: old official delta belongs to the old base
    commit and must not override the newly embedded annual metadata.
    """
    log = log or (lambda *_: None)
    try:
        base = base_commit(base_root)
        official_root = Path(official_root or OFFICIAL_ROOT)
        before = _load_state(official_root).get("base_commit")
        _refresh_state_for_base(official_root, base, log, base_root=base_root)
        changed = before != base
        if changed and os.path.isdir("/data/.anifin-overlay"):
            ML.request_view_reload(wait=False, log=log)
        return {"ok": True, "base_commit": base, "reset": changed}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


def _refresh_state_for_base(official_root, base, log, base_root=None):
    official_root = Path(official_root)
    root_repo = official_root / "repo.git"
    state = _load_state(official_root)
    if state.get("base_commit") != base or not root_repo.is_dir():
        log(f"元数据 git 基座初始化 commit={base[:12]}")
        if root_repo.exists():
            shutil.rmtree(root_repo)
        official_root.mkdir(parents=True, exist_ok=True)
        base_repo, _ = _base_paths(base_root or BASE_ROOT)
        shutil.copytree(base_repo, root_repo, symlinks=True)
        versions = official_root / "versions"
        if versions.exists():
            shutil.rmtree(versions)
        versions.mkdir(parents=True, exist_ok=True)
        cur = official_root / "current"
        if cur.is_symlink() or cur.exists():
            if cur.is_dir() and not cur.is_symlink():
                shutil.rmtree(cur)
            else:
                cur.unlink()
        repos = official_root / "repos"
        if repos.exists():
            shutil.rmtree(repos)
        state = {"base_commit": base, "active_commit": base,
                 "version": base[:12], "updated_at": int(time.time())}
        _seed_state_from_base_submodules(state, base, root_repo)
        _write_json(_state_path(official_root), state)
    return state


def _seed_state_from_base_submodules(state, base, root_repo):
    """Seed year keys from the base root commit's meta/* submodule gitlinks."""
    try:
        root_entries = _target_entries(root_repo, base)
        entries = _root_year_entries(root_repo, base, root_entries,
                                     lambda *_: None, read_gitmodules=False)
    except Exception as exc:  # noqa: BLE001
        entries = {}
        state["last_error"] = "读取基座元数据 submodule 失败: " + str(exc)[:160]
    if entries:
        state["years"] = entries
        state["layout"] = "split"


def _set_remote(root_repo, url):
    proc = _git(root_repo, ["remote", "get-url", "origin"], check=False)
    if proc.returncode == 0:
        _git(root_repo, ["remote", "set-url", "origin", url])
    else:
        _git(root_repo, ["remote", "add", "origin", url])


def _fetch_target(root_repo, branch):
    ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
    # blob:none + depth=1 只拉目标 commit 和 tree，不拉历史与文件 blob。
    proc = _git(root_repo, ["fetch", "--filter=blob:none", "--depth=1", "--no-tags",
                            "origin", ref], check=False, timeout=300)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError("拉取仓库失败：" + ((err[-1] if err else f"exit {proc.returncode}")[:220]))
    return _git(root_repo, ["rev-parse", "FETCH_HEAD"]).stdout.decode().strip()


def _parse_diff(raw):
    parts = raw.split(b"\x00")
    out = []
    i = 0
    while i + 1 < len(parts):
        status = parts[i].decode("ascii", "replace").strip()
        path = parts[i + 1]
        i += 2
        if not status:
            i -= 1
            continue
        if not path:
            continue
        out.append((status, path.decode("utf-8", "surrogateescape")))
    return out


def _target_entries(root_repo, commit):
    proc = _git(root_repo, ["ls-tree", "-r", "-z", commit])
    entries = {}
    for chunk in proc.stdout.split(b"\x00"):
        if not chunk:
            continue
        try:
            meta, raw_path = chunk.split(b"\t", 1)
            mode, typ, sha = meta.decode("ascii").split(" ", 2)
        except ValueError:
            continue
        entries[raw_path.decode("utf-8", "surrogateescape")] = (mode, typ, sha)
    return entries


def _make_whiteout(path, log):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mknod(path, stat.S_IFCHR | 0o000, os.makedev(0, 0))
        return True
    except OSError as exc:
        # 非特权环境的兜底：记录待删路径，虽然底层文件仍在，但至少不崩。
        log(f"创建 OverlayFS whiteout 失败 {path.name}: {exc}")
        return False


def _is_whiteout(path):
    try:
        st = Path(path).lstat()
        return (stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0
                and os.minor(st.st_rdev) == 0)
    except OSError:
        return False


def _prune_whiteout_only_dirs(root, log):
    """Collapse historical directories whose entire contents are whiteouts."""
    root = Path(root)
    if not root.is_dir():
        return 0
    removed = 0

    def visit(directory):
        nonlocal removed
        try:
            children = list(directory.iterdir())
        except OSError:
            return False
        hidden = bool(children)
        for child in children:
            if _is_whiteout(child):
                continue
            if child.is_dir() and not child.is_symlink() and visit(child):
                continue
            hidden = False
        if not hidden or directory == root:
            return False
        _remove_path(directory)
        if _make_whiteout(directory, log):
            removed += 1
            return True
        return False

    try:
        for child in list(root.iterdir()):
            if child.is_dir() and not child.is_symlink():
                visit(child)
    except OSError as exc:
        log(f"清理仅含 whiteout 的旧目录失败 {root}: {exc}")
    return removed


def _dir_size(path):
    total = 0
    try:
        for root, dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _cleanup_old_versions(official_root, keep):
    versions = Path(official_root) / "versions"
    out = {"versions_removed": 0, "versions_freed_bytes": 0, "freed_bytes": 0}
    if not versions.is_dir():
        return out
    for child in versions.iterdir():
        if child.name.startswith(".tmp-") or child.name == keep:
            continue
        try:
            size = _dir_size(child) if child.is_dir() and not child.is_symlink() else (child.lstat().st_size if child.exists() else 0)
            if child.is_symlink() or child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child)
            out["versions_removed"] += 1
            out["versions_freed_bytes"] += size
            out["freed_bytes"] += size
        except OSError:
            pass
    return out


def _prune_git_objects(root_repo, log, *, reset_from=None, clear_all=False):
    """Drop fetched history/blobs already materialized into versions or covered by image base.

    The embedded base.git only needs its single base commit/tree for future
    diff calculations. Restoring ``base.git`` (or clearing a temporary yearly
    repo) guarantees fetched shallow/promisor packs, FETCH_HEAD and history do
    not accumulate across metadata releases. Callers without a snapshot keep
    the reflog-expire + GC fallback.
    """
    out = {"ok": False, "git_freed_bytes": 0, "freed_bytes": 0}
    root_repo = Path(root_repo)
    tmp = None
    try:
        before = _dir_size(root_repo)
        if reset_from or clear_all:
            tmp = root_repo.with_name(root_repo.name + ".prune-" + uuid.uuid4().hex[:8])
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
            if reset_from:
                snapshot = Path(reset_from) / "base.git"
                if not snapshot.is_dir():
                    raise GitError(f"git 基座快照不存在: {snapshot}")
                shutil.copytree(snapshot, tmp, symlinks=True)
            else:
                proc = subprocess.run(["git", "init", "--bare", str(tmp)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if proc.returncode != 0:
                    raise GitError("重置元数据对象库失败: " +
                                   proc.stderr.decode("utf-8", "replace")[:160])
            if root_repo.is_symlink() or root_repo.is_file():
                root_repo.unlink()
            elif root_repo.is_dir():
                shutil.rmtree(root_repo)
            os.replace(tmp, root_repo)
            tmp = None
            after = _dir_size(root_repo)
            out["git_freed_bytes"] = max(0, before - after)
            out["freed_bytes"] = out["git_freed_bytes"]
            out["ok"] = True
            return out

        _git(root_repo, ["reflog", "expire", "--expire=now", "--all"], check=False, timeout=120)
        for name in ("FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD"):
            p = root_repo / name
            try:
                if p.exists() or p.is_symlink():
                    p.unlink()
            except OSError:
                pass
        # Fetched commits are shallow boundaries; drop unreachable entries so GC can prune them.
        shallow = root_repo / "shallow"
        if shallow.is_file():
            try:
                vals = [x.strip() for x in shallow.read_text(encoding="utf-8").splitlines() if x.strip()]
                reachable = set(_git(root_repo, ["rev-list", "--all"], check=False).stdout.decode("ascii", "replace").split())
                keep = [sha for sha in vals if sha in reachable]
                if keep:
                    shallow.write_text("\n".join(keep) + "\n", encoding="utf-8")
                else:
                    shallow.unlink()
            except OSError:
                pass
        proc = _git(root_repo, ["gc", "--prune=now"], check=False, timeout=300)
        after = _dir_size(root_repo)
        out["git_freed_bytes"] = max(0, before - after)
        out["freed_bytes"] = out["git_freed_bytes"]
        out["ok"] = proc.returncode == 0
        if proc.returncode != 0:
            log("元数据 git 清理未完成: " + (proc.stderr.decode("utf-8", "replace").strip()[:160]))
    except Exception as exc:      # noqa: BLE001
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        log("元数据 git 清理异常: " + str(exc)[:160])
    return out


def _reload_overlay(log, wait=15):
    reload_file = Path(RELOAD_FILE)
    try:
        reload_file.parent.mkdir(parents=True, exist_ok=True)
        reload_file.write_text(str(time.time()), encoding="utf-8")
    except OSError as exc:
        log(f"请求 OverlayFS 重挂载失败: {exc}")
        return False
    marker = Path(MOUNT_MARKER)
    if not Path("/data/.anifin-overlay").is_dir():
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            if marker.is_file() and marker.stat().st_mtime >= reload_file.stat().st_mtime - 2:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    log("等待 OverlayFS 重挂载超时，元数据将在下次重启后生效")
    return False


def _has_git_component(rel):
    return any(part == ".git" for part in str(rel or "").split("/"))


def _is_image_path(rel):
    return str(rel or "").lower().endswith(IMAGE_SUFFIXES)


def _root_split_skip(rel):
    text = str(rel or "")
    if text in ("catalog.json.gz", ".gitmodules") or text.startswith("meta/"):
        return True
    return _is_image_path(text) or _has_git_component(text)


def _year_split_skip(rel):
    text = str(rel or "")
    if text in ("catalog.json.gz", ".gitmodules"):
        return True
    return _is_image_path(text) or _has_git_component(text)


def _blob_text(repo_git, entries, rel, log, target=None):
    entry = entries.get(rel)
    if not entry or entry[1] != "blob" or entry[0] == "160000":
        return ""
    _prefetch_blobs(repo_git, [entry[2]], log, target=target)
    with _blob_reader(repo_git) as read_blob:
        return read_blob(entry[2]).decode("utf-8", "replace")


def _parse_gitmodules(text):
    """Return {path: {"name", "path", "url"}} from .gitmodules content."""
    sections = []
    current = None
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            if line.lower().startswith("[submodule"):
                inner = line[len("[submodule"):].rstrip("]").strip().strip('"')
                current = {"name": inner, "path": "", "url": ""}
                sections.append(current)
            else:
                current = None
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().lower()
        value = value.strip().strip('"')
        if key in ("path", "url"):
            current[key] = value
    out = {}
    for section in sections:
        path = section.get("path") or section.get("name") or ""
        if path:
            out[path] = section
    return out


def _repo_name_from_url(url, default=""):
    text = str(url or "").strip().rstrip("/")
    if not text:
        return default
    name = text.rsplit("/", 1)[-1]
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name or default


def _root_year_entries(root_repo, commit, root_entries, log, read_gitmodules=True):
    """Year entries from root meta/* submodule gitlinks only."""
    gitmodules = {}
    if read_gitmodules:
        try:
            gitmodules = _parse_gitmodules(
                _blob_text(root_repo, root_entries, ".gitmodules", log, target=commit))
        except Exception as exc:  # noqa: BLE001
            log("无法读取根仓库 .gitmodules，按仓库名约定处理: " + str(exc)[:120])
    out = {}
    for path, entry in sorted(root_entries.items()):
        mode, _typ, sha = entry
        if mode != "160000" or not path.startswith("meta/"):
            continue
        key = path[len("meta/"):]
        if not key or "/" in key:
            continue
        section = gitmodules.get(path) or {}
        meta_repo = _repo_name_from_url(section.get("url"), "")
        if not meta_repo:
            meta_repo = "anifin-meta-common" if key == "common" else f"anifin-meta-{key}"
        media_repo = "anifin-media-common" if key == "common" else f"anifin-media-{key}"
        out[key] = _state_entry({
            "meta_repo": meta_repo, "meta_commit": sha,
            "media_repo": media_repo, "media_commit": "",
        }, commit)
    return out


def _media_pair_from_meta_repo(repo_git, commit, entries, key, log):
    """Return (media_repo, media_commit) from a year repo's media submodule."""
    media_entry = entries.get("media")
    if not media_entry or media_entry[0] != "160000":
        return "", ""
    media_commit = str(media_entry[2] or "").strip()
    media_repo = "anifin-media-common" if key == "common" else f"anifin-media-{key}"
    try:
        gitmodules = _parse_gitmodules(
            _blob_text(repo_git, entries, ".gitmodules", log, target=commit))
        section = gitmodules.get("media") or {}
        media_repo = _repo_name_from_url(section.get("url"), media_repo)
    except Exception as exc:  # noqa: BLE001
        log(f"年度 {key} 的 .gitmodules 无法读取，按约定使用 {media_repo}: {str(exc)[:120]}")
    return media_repo, media_commit


def _year_candidates(s, key, meta_repo):
    repo_spec = _year_repo_spec(s["repo"], meta_repo)
    candidates = repo_urls(repo_spec, s.get("token") or "",
                           s.get("mirror") or "github", s.get("mirror_url") or "")
    if not candidates:
        raise GitError(f"无法解析年度元数据仓库地址: {meta_repo}")
    return candidates


def _fetch_year_media_entry(s, log, official_root, key, entry):
    """Fetch year meta commit and fill entry with its media submodule pair."""
    meta_repo = str(entry.get("meta_repo") or "").strip()
    if not meta_repo:
        meta_repo = "anifin-meta-common" if key == "common" else f"anifin-meta-{key}"
    candidates = _year_candidates(s, key, meta_repo)
    y_repo = _year_repo(official_root, key)
    target_meta = str(entry.get("meta_commit") or "").strip()
    y_label, _url = _fetch_commit(y_repo, candidates, target_meta, log)
    entries = _target_entries(y_repo, target_meta)
    media_repo, media_commit = _media_pair_from_meta_repo(
        y_repo, target_meta, entries, key, log)
    if not media_commit:
        raise GitError(
            f"年度 {key} 元数据仓库 {target_meta[:12]} 缺少 media submodule")
    entry["meta_repo"] = meta_repo
    entry["media_repo"] = media_repo
    entry["media_commit"] = media_commit
    return y_label, y_repo


def _year_repo_spec(configured_repo, meta_repo):
    meta_repo = str(meta_repo or "").strip()
    if not meta_repo:
        return ""
    if "://" in meta_repo or meta_repo.startswith("git@") or meta_repo.startswith("/") or "/" in meta_repo:
        return meta_repo
    raw = str(configured_repo or "").strip()
    if not raw:
        return meta_repo
    if "://" not in raw and not raw.startswith("git@"):
        if raw.startswith("/") or raw.startswith("./") or raw.startswith("../"):
            base = os.path.basename(raw.rstrip("/"))
            suffix = ".git" if base.endswith(".git") else ""
            return os.path.join(os.path.dirname(raw.rstrip("/")), meta_repo + suffix)
        if raw.count("/") == 1:
            owner = raw.split("/", 1)[0]
            return f"{owner}/{meta_repo}"
        return meta_repo
    if raw.startswith("git@"):
        prefix, path = raw.split(":", 1)
        parent, base = path.rsplit("/", 1) if "/" in path else ("", path)
        suffix = ".git" if base.endswith(".git") else ""
        new_path = (parent + "/" if parent else "") + meta_repo + suffix
        return f"{prefix}:{new_path}"
    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    parent, base = path.rsplit("/", 1) if "/" in path else ("", path)
    suffix = ".git" if base.endswith(".git") else ""
    new_path = (parent + "/" if parent else ("/" if path.startswith("/") else "")) + meta_repo + suffix
    return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))


def _init_bare_repo(path):
    path = Path(path)
    if path.is_dir():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["git", "init", "--bare", str(path)],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise GitError("无法初始化年度元数据对象库: " + proc.stderr.decode("utf-8", "replace")[:160])
    return path


def _has_commit(repo_git, commit):
    if not commit:
        return False
    proc = _git(repo_git, ["cat-file", "-e", f"{commit}^{{commit}}"],
                check=False, env_extra={"GIT_NO_LAZY_FETCH": "1"})
    return proc.returncode == 0


def _fetch_commit(repo_git, candidates, commit, log):
    """Fetch one exact commit into a bare repo, trying configured mirrors."""
    if _has_commit(repo_git, commit):
        if candidates:
            _set_remote(repo_git, candidates[0][2])
        return candidates[0][1] if candidates else "cached", candidates[0][2] if candidates else ""
    errors = []
    for _pid, label, url in candidates:
        _set_remote(repo_git, url)
        safe_url = _redact(url)
        proc = _git(repo_git, ["fetch", "--filter=blob:none", "--depth=1",
                               "--no-tags", "origin", commit],
                    check=False, timeout=300)
        if proc.returncode == 0 and _has_commit(repo_git, commit):
            return label, safe_url
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        msg = _redact(err[-1] if err else f"exit {proc.returncode}")
        errors.append(f"{label}: {msg[:180]}")
        if len(candidates) > 1:
            log(f"年度元数据 git 拉取失败（{label}），尝试回退下一个来源：{msg[:160]}")
    raise GitError("拉取年度元数据 commit 失败：" + "；".join(errors or ["无可用仓库地址"]))


def _year_repo(official_root, key):
    return _init_bare_repo(Path(official_root) / "repos" / (str(key) + ".git"))


def _copy_entry(src, dst, log):
    try:
        st = os.lstat(src)
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode):
        os.makedirs(dst, exist_ok=True)
        try:
            names = os.listdir(src)
        except OSError:
            return
        for name in names:
            _copy_entry(os.path.join(src, name), os.path.join(dst, name), log)
    elif stat.S_ISLNK(st.st_mode):
        try:
            os.symlink(os.readlink(src), dst)
        except OSError as exc:
            log(f"复制元数据层符号链接失败 {dst}: {exc}")
    elif stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
        try:
            os.mknod(dst, stat.S_IFMT(st.st_mode) | stat.S_IMODE(st.st_mode), st.st_rdev)
        except OSError as exc:
            log(f"复制元数据层 whiteout 失败 {dst}: {exc}")
    elif stat.S_ISREG(st.st_mode):
        try:
            os.link(src, dst)
        except OSError:
            try:
                shutil.copy2(src, dst)
            except OSError as exc:
                log(f"复制元数据层文件失败 {dst}: {exc}")


def _carry_previous_layer(official_root, tmp, log):
    cur = Path(official_root) / "current"
    if not cur.is_dir():
        return
    try:
        src = os.path.realpath(cur)
    except OSError:
        return
    if not os.path.isdir(src):
        return
    tmp = Path(tmp)
    for name in os.listdir(src):
        _copy_entry(os.path.join(src, name), str(tmp / name), log)


def _repair_demon_slayer_whiteouts(official_root, builtin_root, log):
    """Remove stale whiteouts that mask built-in files in the affected series.

    A previous metadata deletion accidentally materialized device whiteouts in
    the official lower layer for episode files that still exist in the image's
    built-in layer. Only unlink a 0,0 character device when the exact built-in
    counterpart is a regular file, within the two affected series.
    """
    if not builtin_root:
        return 0
    repaired = 0
    rel_roots = (
        Path("动漫/2023年-春季番/鬼灭之刃 刀匠村篇 (2023)"),
        Path("动漫/2024年-春季番/鬼灭之刃 柱训练篇 (2024)"),
    )
    for rel_root in rel_roots:
        official = Path(official_root) / "current" / rel_root
        builtin = Path(builtin_root) / rel_root
        if not official.is_dir() or not builtin.is_dir():
            continue
        for root, _dirs, files in os.walk(official):
            rel_dir = Path(root).relative_to(official)
            base_dir = builtin / rel_dir
            for name in files:
                if not re.fullmatch(r".* - S\d{2}E\d{2}\.(?:nfo|strm)", name):
                    continue
                path = Path(root) / name
                counterpart = base_dir / name
                try:
                    st = path.lstat()
                    base_st = counterpart.stat()
                    if (stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0
                            and os.minor(st.st_rdev) == 0 and stat.S_ISREG(base_st.st_mode)):
                        path.unlink()
                        repaired += 1
                except OSError as exc:
                    log(f"清理鬼灭 lower whiteout 失败 {path}: {exc}")
    if repaired:
        log(f"清理鬼灭 lower whiteout {repaired} 个，恢复对应内置普通文件")
    return repaired


def _remove_path(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _materialize_changes(repo_git, changes, entries, tmp, log, *, target=None,
                         skip=None, prefetch=True):
    tmp = Path(tmp)
    selected = []
    for status, rel in changes:
        norm = os.path.normpath(rel)
        if norm.startswith("..") or os.path.isabs(norm):
            continue
        if skip is not None and skip(rel):
            continue
        selected.append((status, rel))
    if prefetch:
        shas = [entries[rel][2] for st, rel in selected
                if not st.startswith("D") and rel in entries
                and entries[rel][1] == "blob" and entries[rel][0] != "160000"]
        _prefetch_blobs(repo_git, shas, log, target=target)
    files_written = 0
    failed_whiteouts = 0
    deleted_dirs = set()
    with _blob_reader(repo_git) as read_blob:
        for status, rel in selected:
            norm = os.path.normpath(rel)
            dst = tmp / norm
            dst.parent.mkdir(parents=True, exist_ok=True)
            if status.startswith("D"):
                _remove_path(dst)
                if not _make_whiteout(dst, log):
                    failed_whiteouts += 1
                parent = Path(norm).parent
                while str(parent) not in (".", ""):
                    deleted_dirs.add(parent.as_posix())
                    parent = parent.parent
                continue
            entry = entries.get(rel)
            if not entry:
                continue
            mode, typ, sha = entry
            if typ != "blob" or mode == "160000":
                continue
            content = read_blob(sha)
            _remove_path(dst)
            if mode == "120000":
                os.symlink(os.fsdecode(content), dst)
            else:
                with open(dst, "wb") as fh:
                    fh.write(content)
                if mode.endswith("755"):
                    os.chmod(dst, 0o755)
            files_written += 1

    # Git does not track directories. A lower-only directory therefore stays
    # visible after its last tracked file is deleted unless the directory
    # itself is whiteouted. Use the complete target tree to find the outermost
    # now-empty subtrees; this preserves ancestors that still contain entries.
    target_paths = tuple(entries)
    empty_roots = []
    for directory in sorted(deleted_dirs, key=lambda item: (item.count("/"), item)):
        if any(path.startswith(directory + "/") for path in target_paths):
            continue
        if any(directory == root or directory.startswith(root + "/")
               for root in empty_roots):
            continue
        empty_roots.append(directory)
    for directory in empty_roots:
        dst = tmp / directory
        _remove_path(dst)
        if not _make_whiteout(dst, log):
            failed_whiteouts += 1
    return files_written, failed_whiteouts


def _state_entry(entry, root_commit=""):
    return {
        "meta_repo": str(entry.get("meta_repo") or "").strip(),
        "meta_commit": str(entry.get("meta_commit") or "").strip(),
        "media_repo": str(entry.get("media_repo") or "").strip(),
        "media_commit": str(entry.get("media_commit") or "").strip(),
        "root_commit": str(root_commit or "").strip(),
    }




def _catalog_work_year(work):
    year = str(work.get("year") or "").strip()
    if year.isdigit():
        return year
    path = str(work.get("path") or "")
    match = re.match(r"^(?:动漫|电视剧|电影)/(\d{4})年-", path)
    return match.group(1) if match else ""


def _find_previous_catalog(official_root, builtin_root=None):
    for p in (Path(official_root) / "current" / "catalog.json.gz",
              Path(builtin_root) / "catalog.json.gz" if builtin_root else None,
              Path(os.environ.get("ANIFIN_BUILTIN_ROOT", "")) / "catalog.json.gz"
              if os.environ.get("ANIFIN_BUILTIN_ROOT") else None,
              Path(ML.BUILTIN_ROOT) / "catalog.json.gz",
              Path("/data/builtin_meta/catalog.json.gz"),
              Path("/app/builtin_meta/catalog.json.gz"),
              Path(__file__).resolve().parent.parent / "builtin_meta" / "catalog.json.gz"):
        if p is None:
            continue
        try:
            if p.is_file():
                data = json.loads(gzip.decompress(p.read_bytes()))
                works = data.get("works")
                if isinstance(works, list):
                    return works
        except (OSError, ValueError, gzip.BadGzipFile):
            continue
    return None


def _read_entry_blob(repo_git, entries, rel):
    entry = entries.get(rel)
    if not entry or entry[1] != "blob" or entry[0] == "160000":
        return None
    with _blob_reader(repo_git) as read_blob:
        return read_blob(entry[2])


def _merge_catalogs(previous_works, replacements):
    changed = {str(y) for y in replacements if str(y).isdigit()}
    kept = [w for w in previous_works if _catalog_work_year(w) not in changed]
    for year in sorted(changed):
        blob = replacements.get(year)
        if blob is None:
            continue
        try:
            data = json.loads(gzip.decompress(blob))
        except (ValueError, OSError, EOFError, gzip.BadGzipFile):
            continue
        works = data.get("works")
        if isinstance(works, list):
            kept.extend(works)
    raw = json.dumps({"count": len(kept), "works": kept},
                     ensure_ascii=False, separators=(",", ":")).encode()
    return gzip.compress(raw, mtime=0)


def _split_sync(s, log, root_repo, official_root, base, target,
                root_entries, state, result, used_source, used_url,
                wait_reload, trigger_reload, builtin_root=None, base_root=None,
                root_year_entries=None):
    official_root = Path(official_root)
    result["layout"] = "split"
    if root_year_entries is None:
        root_year_entries = _root_year_entries(root_repo, target, root_entries, log)
    year_entries = root_year_entries
    if not year_entries:
        raise GitError("根仓库缺少 meta/* submodule 指针")
    prev_state_years = dict(state.get("years") or {})
    if target == state.get("active_commit"):
        fetched_repos = []
        for key, entry in year_entries.items():
            prev = prev_state_years.get(key) or {}
            if prev.get("meta_commit") == entry.get("meta_commit"):
                for field in ("meta_repo", "media_repo", "media_commit"):
                    if prev.get(field) and not entry.get(field):
                        entry[field] = prev[field]
        for key, entry in year_entries.items():
            if entry.get("meta_commit") and not entry.get("media_commit"):
                _label, y_repo = _fetch_year_media_entry(
                    s, log, official_root, key, entry)
                fetched_repos.append(y_repo)
        state.update(years={k: dict(v) for k, v in year_entries.items()},
                     layout="split", last_check=int(time.time()), last_error="",
                     target_commit=target, source=used_source, source_url=used_url)
        _write_json(_state_path(official_root), state)
        result.update(ok=True, up_to_date=True, version=target[:12],
                      source=used_source, layout="split")
        cleanup = _cleanup_old_versions(official_root, target[:16])
        prune = _prune_git_objects(root_repo, log, reset_from=base_root)
        git_freed = int(prune.get("git_freed_bytes", 0))
        for y_repo in fetched_repos:
            y_prune = _prune_git_objects(y_repo, log, clear_all=True)
            git_freed += int(y_prune.get("git_freed_bytes", 0))
        cleaned = dict(cleanup)
        cleaned["git_freed_bytes"] = git_freed
        cleaned["freed_bytes"] = int(cleanup.get("freed_bytes", 0)) + git_freed
        cleaned["ok"] = bool(prune.get("ok"))
        if cleaned.get("freed_bytes"):
            result["cleaned"] = cleaned
        return result

    base_entries = {}
    if base != target:
        try:
            base_root_entries = _target_entries(root_repo, base)
            base_entries = _root_year_entries(
                root_repo, base, base_root_entries, log, read_gitmodules=False)
        except Exception as exc:  # noqa: BLE001
            log(f"无法读取基座 meta submodule 指针: {str(exc)[:160]}")
    for key, entry in year_entries.items():
        prev = prev_state_years.get(key) or base_entries.get(key) or {}
        if prev.get("meta_commit") == entry.get("meta_commit"):
            for field in ("meta_repo", "media_repo", "media_commit"):
                if prev.get(field) and not entry.get(field):
                    entry[field] = prev[field]

    year_jobs = []
    for key, entry in year_entries.items():
        target_meta = str(entry.get("meta_commit") or "").strip()
        if not target_meta:
            continue
        prev = prev_state_years.get(key) or base_entries.get(key) or {}
        prev_meta = str(prev.get("meta_commit") or "").strip()
        if prev_meta != target_meta:
            year_jobs.append((key, prev_meta or None, entry, bool(prev_state_years.get(key))))
    job_keys = {item[0] for item in year_jobs}
    media_jobs = [(key, entry) for key, entry in year_entries.items()
                  if key not in job_keys and entry.get("meta_commit")
                  and not entry.get("media_commit")]

    root_changes = _parse_diff(_git(root_repo, ["diff", "--name-status", "--no-renames", "-z",
                                                base, target]).stdout)
    versions = official_root / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    name = target[:16]
    final = versions / name
    tmp = versions / (".tmp-" + name + "-" + uuid.uuid4().hex[:6])
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    files_written = 0
    failed_whiteouts = 0
    synced_years = []
    year_sources = {}
    new_catalogs = {}
    pruned_year_repos = []
    try:
        _carry_previous_layer(official_root, tmp, log)
        writes, failed = _materialize_changes(
            root_repo, root_changes, root_entries, tmp, log, target=target,
            skip=_root_split_skip)
        files_written += writes
        failed_whiteouts += failed
        for key, prev_commit, entry, had_state in year_jobs:
            meta_repo = str(entry.get("meta_repo") or "").strip()
            if not meta_repo:
                meta_repo = "anifin-meta-common" if key == "common" else f"anifin-meta-{key}"
            candidates = _year_candidates(s, key, meta_repo)
            y_repo = _year_repo(official_root, key)
            target_meta = str(entry.get("meta_commit") or "").strip()
            y_label, _y_url = _fetch_commit(y_repo, candidates, target_meta, log)
            year_sources[key] = y_label
            prev_ok = False
            if prev_commit and prev_commit != target_meta:
                try:
                    _fetch_commit(y_repo, candidates, prev_commit, log)
                    prev_ok = True
                except GitError as exc:
                    if had_state:
                        raise GitError(
                            f"年度 {key} 上一同步 commit {prev_commit[:12]} 不可获取，拒绝丢失增量: {str(exc)[:160]}")
                    log(f"年度 {key} 旧 commit {prev_commit[:12]} 不可获取，回退同步目标完整树")
            entries = _target_entries(y_repo, target_meta)
            media_repo, media_commit = _media_pair_from_meta_repo(
                y_repo, target_meta, entries, key, log)
            if not media_commit:
                raise GitError(
                    f"年度 {key} 元数据仓库 {target_meta[:12]} 缺少 media submodule")
            entry["meta_repo"] = meta_repo
            entry["media_repo"] = media_repo
            entry["media_commit"] = media_commit
            if prev_commit and prev_ok and prev_commit != target_meta:
                changes = _parse_diff(_git(y_repo, ["diff", "--name-status", "--no-renames", "-z",
                                                    prev_commit, target_meta]).stdout)
            else:
                changes = [("A", rel) for rel in entries.keys()]
            catalog_changed = any(rel == "catalog.json.gz" for _st, rel in changes)
            if catalog_changed and key != "common":
                cat_entry = entries.get("catalog.json.gz")
                if cat_entry and cat_entry[1] == "blob":
                    _prefetch_blobs(y_repo, [cat_entry[2]], log, target=target_meta)
                    blob_sha = cat_entry[2]
                    with _blob_reader(y_repo) as rb:
                        new_catalogs[key] = rb(blob_sha)
                else:
                    new_catalogs[key] = None
            writes, failed = _materialize_changes(
                y_repo, changes, entries, tmp, log, target=target_meta,
                skip=_year_split_skip)
            files_written += writes
            failed_whiteouts += failed
            synced_years.append(key)
            pruned_year_repos.append(y_repo)

        for key, entry in media_jobs:
            y_label, y_repo = _fetch_year_media_entry(
                s, log, official_root, key, entry)
            year_sources[key] = y_label
            pruned_year_repos.append(y_repo)

        if new_catalogs:
            previous_works = _find_previous_catalog(official_root, builtin_root)
            if previous_works is None:
                log("缺少既有 catalog.json.gz，跳过合并 catalog 更新")
            else:
                merged = _merge_catalogs(previous_works, new_catalogs)
                dst_cat = tmp / "catalog.json.gz"
                _remove_path(dst_cat)
                dst_cat.write_bytes(merged)
                files_written += 1

        if final.exists() or final.is_symlink():
            _remove_path(final)
        os.replace(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    cur = official_root / "current"
    tmp_link = official_root / (".current-" + uuid.uuid4().hex[:6])
    os.symlink(os.path.join("versions", name), tmp_link)
    os.replace(tmp_link, cur)

    new_years = {key: dict(entry) for key, entry in year_entries.items()}
    state.update(years=new_years, layout="split", active_commit=target,
                 target_commit=target, version=target[:12],
                 last_check=int(time.time()), last_error="",
                 files=files_written, whiteouts_failed=failed_whiteouts,
                 updated_at=int(time.time()), source=used_source, source_url=used_url)
    _write_json(_state_path(official_root), state)
    cleanup = _cleanup_old_versions(official_root, name)
    prune = _prune_git_objects(root_repo, log, reset_from=base_root)
    git_freed = int(prune.get("git_freed_bytes", 0))
    for y_repo in pruned_year_repos:
        y_prune = _prune_git_objects(y_repo, log, clear_all=True)
        git_freed += int(y_prune.get("git_freed_bytes", 0))
    cleaned = dict(cleanup)
    cleaned["git_freed_bytes"] = git_freed
    cleaned["freed_bytes"] = int(cleanup.get("freed_bytes", 0)) + git_freed
    cleaned["ok"] = bool(prune.get("ok"))
    reloaded = True
    if trigger_reload:
        reloaded = _reload_overlay(log) if wait_reload else _reload_overlay(log, wait=2)
    result.update(ok=True, updated=True, version=target[:12],
                  files=files_written, whiteouts_failed=failed_whiteouts,
                  reloaded=reloaded, changes=len(root_changes), source=used_source,
                  layout="split", years_synced=synced_years,
                  year_sources=year_sources)
    if cleaned.get("freed_bytes"):
        result["cleaned"] = cleaned
    return result


def check_once(cfg=None, log=print, *, base_root=None, official_root=None,
               wait_reload=True, trigger_reload=True, builtin_root=None):
    """Fetch metadata repo and materialize changed files into official layer.

    Returns a small status dict; never raises for normal network/git failures.
    """
    cfg = cfg or C.load()
    s = settings(cfg)
    if s.get("token"):
        _TOKEN_CACHE[:] = [s["token"]]
    base_root = base_root or BASE_ROOT
    official_root = Path(official_root or OFFICIAL_ROOT)
    if not _lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有同步任务在运行"}
    _running.set()
    result = {"ok": False, "checked_at": int(time.time())}
    state = {}
    try:
        builtin_root = builtin_root or os.environ.get("ANIFIN_BUILTIN_ROOT") or ML.BUILTIN_ROOT
        repaired_whiteouts = _repair_demon_slayer_whiteouts(
            official_root, builtin_root, log)
        result["repaired_whiteouts"] = repaired_whiteouts
        base = base_commit(base_root)
        state = _refresh_state_for_base(official_root, base, log, base_root=base_root)
        pruned_dirs = _prune_whiteout_only_dirs(official_root / "current", log)
        result["pruned_whiteout_dirs"] = pruned_dirs
        root_repo = official_root / "repo.git"
        candidates = repo_urls(s["repo"], s.get("token") or "", s.get("mirror") or "github", s.get("mirror_url") or "")
        target = None
        used_source = ""
        used_url = ""
        fetch_errors = []
        for _pid, _label, _url in candidates:
            # 只给 github.com 官方地址注入 token；镜像站不带凭据。
            _safe_url = _redact(_url)
            _set_remote(root_repo, _url)
            try:
                target = _fetch_target(root_repo, s["branch"])
                used_source = _label
                used_url = _safe_url
                break
            except GitError as exc:
                msg = _redact(str(exc))
                fetch_errors.append(f"{_label}: {msg}")
                if len(candidates) > 1:
                    log(f"元数据 git 拉取失败（{_label}），尝试回退下一个来源：{msg}")
        if target is None:
            raise GitError("所有元数据 git 来源均失败：" + "；".join(fetch_errors))
        result["target"] = target[:12]
        result["source"] = used_source
        root_entries = _target_entries(root_repo, target)
        root_year_entries = _root_year_entries(root_repo, target, root_entries, log)
        if root_year_entries:
            return _split_sync(s, log, root_repo, official_root, base, target,
                               root_entries, state, result, used_source, used_url,
                               wait_reload, trigger_reload,
                               builtin_root=builtin_root, base_root=base_root,
                               root_year_entries=root_year_entries)
        if target == state.get("active_commit"):
            result.update(ok=True, up_to_date=True, version=target[:12], source=used_source,
                          repaired_whiteouts=repaired_whiteouts)
            cleanup = _cleanup_old_versions(official_root, target[:16])
            prune = _prune_git_objects(root_repo, log, reset_from=base_root)
            cleaned = dict(cleanup)
            cleaned["git_freed_bytes"] = prune.get("git_freed_bytes", 0)
            cleaned["freed_bytes"] = int(cleanup.get("freed_bytes", 0)) + int(prune.get("git_freed_bytes", 0))
            cleaned["ok"] = bool(prune.get("ok"))
            state.update(last_check=int(time.time()), last_error="", target_commit=target,
                         source=used_source, source_url=used_url)
            _write_json(_state_path(official_root), state)
            if cleaned.get("freed_bytes"):
                result["cleaned"] = cleaned
            return result

        # 以镜像基座 commit 为基准做树差异；不要求自定义仓库与官方有共同祖先。
        diff_raw = _git(root_repo, ["diff", "--name-status", "--no-renames", "-z",
                                    base, target]).stdout
        changes = _parse_diff(diff_raw)
        entries = _target_entries(root_repo, target)
        _prefetch_blobs(root_repo, [entries[rel][2] for st, rel in changes
                                    if not st.startswith("D") and rel in entries
                                    and entries[rel][1] == "blob"], log, target=target)
        versions = official_root / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        name = target[:16]
        final = versions / name
        tmp = versions / (".tmp-" + name + "-" + uuid.uuid4().hex[:6])
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        failed_whiteouts = 0
        files_written = 0
        try:
            with _blob_reader(root_repo) as read_blob:
                for status, rel in changes:
                    # Git 路径不允许绝对路径/越界，这里再防御一次。
                    norm = os.path.normpath(rel)
                    if norm.startswith("..") or os.path.isabs(norm):
                        continue
                    dst = tmp / norm
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if status.startswith("D"):
                        if dst.exists():
                            if dst.is_dir():
                                shutil.rmtree(dst)
                            else:
                                dst.unlink()
                        if not _make_whiteout(dst, log):
                            failed_whiteouts += 1
                        continue
                    entry = entries.get(rel)
                    if not entry:
                        continue
                    mode, typ, sha = entry
                    if typ != "blob" or mode == "160000":
                        continue
                    content = read_blob(sha)
                    if os.path.lexists(dst):
                        if dst.is_dir() and not dst.is_symlink():
                            shutil.rmtree(dst)
                        else:
                            dst.unlink()
                    if mode == "120000":
                        os.symlink(os.fsdecode(content), dst)
                    else:
                        with open(dst, "wb") as fh:
                            fh.write(content)
                        if mode.endswith("755"):
                            os.chmod(dst, 0o755)
                    files_written += 1
            if final.exists() or final.is_symlink():
                if final.is_dir() and not final.is_symlink():
                    shutil.rmtree(final)
                else:
                    final.unlink()
            os.replace(tmp, final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

        cur = official_root / "current"
        tmp_link = official_root / (".current-" + uuid.uuid4().hex[:6])
        os.symlink(os.path.join("versions", name), tmp_link)
        os.replace(tmp_link, cur)
        state.update(active_commit=target, target_commit=target, version=target[:12],
                     last_check=int(time.time()), last_error="",
                     files=files_written, whiteouts_failed=failed_whiteouts,
                     updated_at=int(time.time()), source=used_source, source_url=used_url)
        _write_json(_state_path(official_root), state)
        cleanup = _cleanup_old_versions(official_root, name)
        prune = _prune_git_objects(root_repo, log, reset_from=base_root)
        cleaned = dict(cleanup)
        cleaned["git_freed_bytes"] = prune.get("git_freed_bytes", 0)
        cleaned["freed_bytes"] = int(cleanup.get("freed_bytes", 0)) + int(prune.get("git_freed_bytes", 0))
        cleaned["ok"] = bool(prune.get("ok"))
        reloaded = True
        if trigger_reload:
            reloaded = _reload_overlay(log) if wait_reload else _reload_overlay(log, wait=2)
        result.update(ok=True, updated=True, version=target[:12],
                      files=files_written, whiteouts_failed=failed_whiteouts,
                      reloaded=reloaded, changes=len(changes), source=used_source)
        if cleaned.get("freed_bytes"):
            result["cleaned"] = cleaned
        return result
    except Exception as exc:  # noqa: BLE001
        msg = _redact(exc)
        result.update(ok=False, error=msg)
        try:
            state = state or _load_state(official_root)
            state.update(last_check=int(time.time()), last_error=msg)
            _write_json(_state_path(official_root), state)
        except Exception:
            pass
        log("元数据 git 检查失败：" + msg)
        return result
    finally:
        _running.clear()
        _lock.release()


def status(cfg=None):
    cfg = cfg or C.load()
    s = settings(cfg)
    official_root = Path(OFFICIAL_ROOT)
    state = _load_state(official_root)
    base_repo, _ = _base_paths(BASE_ROOT)
    repo_ok = base_repo.is_dir()
    return {
        "ok": True,
        "settings": {k: s.get(k) for k in ("mode", "enabled", "branch", "interval_minutes", "priority",
                                            "mirror", "mirror_url")},
        "has_token": False,
        "is_running": _running.is_set(),
        "has_git_base": repo_ok,
        "base_commit": (state.get("base_commit") or "")[:12],
        "active_commit": (state.get("active_commit") or "")[:12],
        "version": state.get("version") or "",
        "source": state.get("source") or "",
        "source_url": _redact(state.get("source_url") or ""),
        "mirror": s.get("mirror") or "github",
        "mirror_url": s.get("mirror_url") or "",
        "mirrors": mirror_options(),
        "last_check": state.get("last_check") or 0,
        "updated_at": state.get("updated_at") or 0,
        "last_error": state.get("last_error") or "",
        "files": state.get("files") or 0,
        "whiteouts_failed": state.get("whiteouts_failed") or 0,
        "layout": state.get("layout") or "legacy-full",
        "years": {k: {"meta_commit": str(v.get("meta_commit") or "")[:12],
                      "media_commit": str(v.get("media_commit") or "")[:12]}
                  for k, v in (state.get("years") or {}).items() if isinstance(v, dict)},
    }


def loop(stop_event=None, log=print, on_updated=None):
    """Background loop; only active in git mode, configured interval."""
    stop_event = stop_event or threading.Event()
    while not stop_event.is_set():
        try:
            cfg = C.load()
            s = settings(cfg)
            if s["enabled"] and s["mode"] == "git":
                state = _load_state(Path(OFFICIAL_ROOT))
                last = int(state.get("last_check") or 0)
                if not last or time.time() - last >= s["interval_minutes"] * 60:
                    res = check_once(cfg, log)
                    if res.get("ok"):
                        if res.get("updated"):
                            log(f"元数据已更新到 {res.get('version')}（{res.get('files', 0)} 个文件，来源 {res.get('source', '')}）")
                        if on_updated:
                            try:
                                on_updated(res)
                            except Exception as exc:  # noqa: BLE001
                                log("元数据更新后刷新失败：" + str(exc)[:160])
            interval = 60
        except Exception as exc:  # noqa: BLE001
            log("元数据 git 定时任务异常：" + type(exc).__name__ + ": " + str(exc)[:160])
            interval = 300
        stop_event.wait(interval)
