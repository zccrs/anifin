"""Blobless Git metadata synchronization into one atomic, read-only lower tree.

The image bare base seeds persistent repositories under ``/data/meta-git/repos``.
Root and annual Git trees are checked out into a generation, then
``/data/meta-git/worktree`` is atomically switched. FUSE merges that lower
with the persistent writable upper.
"""
import fcntl
import hashlib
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
META_ROOT = os.environ.get("ANIFIN_META_ROOT_DIR", "/data/meta-git")
OFFICIAL_ROOT = META_ROOT  # compatibility name for legacy state readers
WORKTREE_ROOT = os.environ.get("ANIFIN_OFFICIAL_META_ROOT", os.path.join(META_ROOT, "worktree"))
RELOAD_FILE = os.environ.get("ANIFIN_META_RELOAD_FILE", "/data/.anifin-overlay/reload")
MOUNT_MARKER = os.environ.get("ANIFIN_META_MOUNT_MARKER", "/data/.anifin-overlay/mounted_version")
STATE_FILE = "state.json"
GENERATION_FILE = "generation.json"
GENERATION_SCHEMA = 2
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


def _legacy_state():
    """Read the retired snapshot store's state only during migration."""
    try:
        data = json.loads((Path("/data/meta-official") / STATE_FILE).read_text(encoding="utf-8"))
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


def _generation_path(official_root):
    return Path(official_root) / GENERATION_FILE


def _published_generation(official_root):
    """Commits actually materialized by the current worktree symlink.

    ``state.json`` can advance ahead of the published tree (for example when
    the image base changes on restart). Using it as the previous generation for
    incremental checkouts silently skips years whose files were never written.
    """
    try:
        data = json.loads(_generation_path(official_root).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("years"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _generation_trusted(generation):
    return bool(generation) and generation.get("schema") == GENERATION_SCHEMA


def _year_commits(commits):
    out = {}
    for key, entry in (commits or {}).items():
        sha = str(entry.get("meta_commit") or "") if isinstance(entry, dict) else str(entry or "")
        if sha:
            out[str(key)] = sha
    return out


def _write_generation(official_root, data):
    payload = dict(data)
    payload["schema"] = GENERATION_SCHEMA
    _write_json(_generation_path(official_root), payload)


def _archive_legacy_root(meta_root, log):
    """Move the retired snapshot store aside after the new lower is durable."""
    legacy = Path("/data/meta-official")
    meta_root = Path(meta_root)
    if os.path.realpath(legacy) == os.path.realpath(meta_root) or not legacy.is_dir():
        return ""
    if not any((legacy / name).exists() for name in ("repo.git", "versions", "current", STATE_FILE)):
        return ""
    archive_root = Path("/data/.anifin-rollback")
    archive = archive_root / ("meta-official-" + time.strftime("%Y%m%d-%H%M%S"))
    try:
        archive_root.mkdir(parents=True, exist_ok=True)
        while archive.exists():
            archive = archive.with_name(archive.name + "-" + uuid.uuid4().hex[:4])
        os.replace(legacy, archive)
    except OSError as exc:
        log(f"旧 meta-official 归档失败，原目录保留: {exc}")
        return ""
    log(f"旧 meta-official 已归档到 {archive}；确认新版本稳定后可删除，回滚时恢复到 /data/meta-official")
    return str(archive)


def ensure_image_base(base_root=None, official_root=None, log=None):
    """Initialize the persistent Git lower from the image base if needed."""
    log = log or (lambda *_: None)
    try:
        base = base_commit(base_root)
        official_root = Path(official_root or OFFICIAL_ROOT)
        before = _load_state(official_root).get("base_commit")
        _refresh_state_for_base(
            official_root, base, log, base_root=base_root,
            builtin_root=os.environ.get("ANIFIN_BUILTIN_ROOT") or ML.BUILTIN_ROOT)
        changed = before != base
        if changed and os.path.isdir("/data/.anifin-overlay"):
            ML.request_view_reload(wait=False, log=log)
        return {"ok": True, "base_commit": base, "reset": changed}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


def _link_or_copy(src, dst):
    """Hard-link inside /data, falling back to a copy across filesystems."""
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst, follow_symlinks=False)


def _copy_tree(src, dst, *, reuse_links=False):
    """Copy a metadata tree into a generation.

    Reusing a previous generation on the same filesystem hard-links files;
    seeding from the image tree copies them once. ``cp -a`` avoids Python's
    per-file overhead for the large image tree.
    """
    src, dst = Path(src), Path(dst)
    if reuse_links:
        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True,
                        copy_function=_link_or_copy)
        return
    cp = shutil.which("cp")
    if cp:
        proc = subprocess.run([cp, "-a", "--reflink=auto", str(src) + "/.", str(dst)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0:
            return
    shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)


def _merge_git_objects(source, dest):
    """Copy objects available in a packaged bare repo into a persistent repo.

    ``git fetch --filter=blob:none`` fails when the local upload-pack does not
    advertise filtering, which is the case for the bare clones prepared by the
    image build. Object files are content-addressed, so copying packs/loose
    objects is safe and keeps any commits already fetched into ``dest``.
    """
    source, dest = Path(source), Path(dest)
    src_objects = source / "objects"
    dst_objects = dest / "objects"
    if not src_objects.is_dir():
        return
    for pack in sorted((src_objects / "pack").glob("*")) if (src_objects / "pack").is_dir() else []:
        target_dir = dst_objects / "pack"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / pack.name
        if not target.exists():
            try:
                shutil.copy2(pack, target)
            except OSError:
                pass
    for entry in src_objects.iterdir():
        if len(entry.name) != 2 or not entry.is_dir():
            continue
        target_dir = dst_objects / entry.name
        target_dir.mkdir(parents=True, exist_ok=True)
        for item in entry.iterdir():
            target = target_dir / item.name
            if not target.exists():
                try:
                    shutil.copy2(item, target)
                except OSError:
                    pass


def _merge_packaged_year_repos(base_root, repos):
    packaged = Path(base_root or BASE_ROOT) / "years"
    if not packaged.is_dir():
        return
    repos = Path(repos)
    repos.mkdir(parents=True, exist_ok=True)
    for source in packaged.glob("*.git"):
        dest = repos / source.name
        if not dest.exists():
            shutil.copytree(source, dest, symlinks=True)
        else:
            _merge_git_objects(source, dest)


def _fill_year_media_commits(entries, meta_root, log, legacy_years=None):
    """Fill media repo/commit for year entries from local gitlinks only."""
    changed = False
    legacy_years = legacy_years or {}
    for key, entry in (entries or {}).items():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("media_commit") or "").strip():
            continue
        old = legacy_years.get(key) if isinstance(legacy_years, dict) else None
        if (isinstance(old, dict)
                and str(old.get("meta_commit") or "") == str(entry.get("meta_commit") or "")
                and str(old.get("media_commit") or "")):
            entry["media_repo"] = str(old.get("media_repo") or entry.get("media_repo") or "")
            entry["media_commit"] = str(old.get("media_commit") or "")
            changed = True
            continue
        if not meta_root:
            continue
        commit = str(entry.get("meta_commit") or "").strip()
        if not commit:
            continue
        y_repo = _year_repo(meta_root, key)
        if not _has_commit(y_repo, commit):
            continue
        try:
            y_entries = _target_entries(y_repo, commit)
            media_repo, media_commit = _media_pair_from_meta_repo(
                y_repo, commit, y_entries, key, log, fetch=False)
            if media_commit:
                entry["media_repo"] = media_repo or entry.get("media_repo") or ""
                entry["media_commit"] = media_commit
                changed = True
        except Exception as exc:  # noqa: BLE001
            log(f"读取基座年度 {key} media gitlink 失败: {str(exc)[:120]}")
    return changed


def _point_worktree(meta_root, target, log):
    """Atomically point the single lower symlink at a complete tree."""
    meta_root = Path(meta_root)
    link = meta_root / "worktree"
    target = Path(target)
    if link.is_symlink() and os.path.realpath(link) == os.path.realpath(target):
        return
    if link.exists() and not link.is_symlink():
        legacy = meta_root / ("legacy-worktree-" + uuid.uuid4().hex[:8])
        os.replace(link, legacy)
    temp = meta_root / (".worktree-" + uuid.uuid4().hex[:8])
    temp.symlink_to(str(target))
    os.replace(temp, link)
    log(f"Git 元数据 lower 指向 {target}")


def _refresh_state_for_base(official_root, base, log, base_root=None, builtin_root=None):
    official_root = Path(official_root)
    root_repo = official_root / "repos" / "root.git"
    state_file = _state_path(official_root)
    state = _load_state(official_root)
    worktree = official_root / "worktree"
    initialized = (state_file.is_file()
                   and state.get("base_commit") == base
                   and root_repo.is_dir()
                   and _has_commit(root_repo, base)
                   and worktree.is_dir())
    if initialized:
        _merge_packaged_year_repos(base_root, official_root / "repos")
        if _fill_year_media_commits(state.get("years") or {}, official_root, log):
            _write_json(state_file, state)
        return state
    log(f"元数据 git 基座初始化 commit={base[:12]}")
    official_root.mkdir(parents=True, exist_ok=True)
    repos = official_root / "repos"
    repos.mkdir(parents=True, exist_ok=True)
    base_repo, _ = _base_paths(base_root or BASE_ROOT)
    legacy_root = Path("/data/meta-official")
    old_repo = legacy_root / "repo.git"
    legacy_state = _legacy_state()
    if root_repo.exists() and not _has_commit(root_repo, base):
        shutil.rmtree(root_repo)
    if not root_repo.exists():
        seed = old_repo if old_repo.is_dir() and _has_commit(old_repo, base) else base_repo
        shutil.copytree(seed, root_repo, symlinks=True)
    old_year_repos = legacy_root / "repos"
    if old_year_repos.is_dir():
        for source in old_year_repos.glob("*.git"):
            dest = repos / source.name
            if not dest.exists():
                shutil.copytree(source, dest, symlinks=True)
    _merge_packaged_year_repos(base_root, repos)
    state = {"base_commit": base, "active_commit": base,
             "version": base[:12], "updated_at": int(time.time()),
             "layout": "git-worktree"}
    _seed_state_from_base_submodules(state, base, root_repo,
                                     legacy_state=legacy_state,
                                     meta_root=official_root, log=log)
    builtin_root = builtin_root or os.environ.get("ANIFIN_BUILTIN_ROOT") or ML.BUILTIN_ROOT
    builtin_path = Path(builtin_root) if builtin_root else None
    if builtin_path and builtin_path.is_dir() and any(builtin_path.iterdir()):
        # The image tree already is the base commit's worktree. Point the one
        # lower at it immediately; the first online sync materializes a real
        # generation from this tree plus the Git diff.
        _point_worktree(official_root, builtin_path.resolve(), log)
        _write_generation(official_root, {})
        _write_json(state_file, state)
    else:
        _publish_generation(official_root, root_repo, base, state, log,
                            trigger_reload=False, builtin_root=builtin_root,
                            year_entries=state.get("years") or {})
        _write_json(state_file, state)
    _archive_legacy_root(official_root, log)
    return state


def _skipped_meta_path(rel, *, skip_images=False, skip_meta=False, skip_catalog=False):
    if skip_meta and rel.startswith("meta/"):
        return True
    if skip_images and rel.lower().endswith(IMAGE_SUFFIXES):
        return True
    if skip_catalog and rel == "catalog.json.gz":
        return True
    return False


def _prune_empty_parents(base, target):
    base = Path(base)
    parent = Path(target).parent
    while parent != base and base in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _blob_matches(path, sha):
    try:
        if os.path.islink(path):
            data = os.readlink(path).encode("utf-8", "surrogateescape")
        else:
            data = Path(path).read_bytes()
    except OSError:
        return False
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == sha


def _checkout_tree(repo, commit, path, log, *, previous="", skip_images=False,
                   skip_meta=False, skip_catalog=False, verify_blobs=False,
                   entries=None):
    """Apply only changed Git paths to a generation worktree.

    The image tree intentionally omits repo-only files (dotfiles, CI, tools),
    so a full ``git checkout --force`` would try to restore unchanged missing
    blobs from the promisor remote. Updating just the diff keeps the image
    lower usable offline and preserves Git's file/directory deletions.
    """
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if entries is None:
        entries = _target_entries(repo, commit)
    if previous and _has_commit(repo, previous):
        changed = _git(repo, ["diff", "--name-only", "--no-renames", "-z",
                              previous, commit]).stdout.split(b"\x00")
        wanted = {item.decode("utf-8", "surrogateescape") for item in changed if item}
    else:
        wanted = set(entries)
    if verify_blobs:
        for rel, entry in entries.items():
            if rel in wanted or entry[1] != "blob" or entry[0] == "160000":
                continue
            if _skipped_meta_path(rel, skip_images=skip_images, skip_meta=skip_meta,
                                  skip_catalog=skip_catalog):
                continue
            if not _blob_matches(path.joinpath(*rel.split("/")), entry[2]):
                wanted.add(rel)
    writes = []
    deletes = []
    for rel in sorted(wanted):
        if _skipped_meta_path(rel, skip_images=skip_images, skip_meta=skip_meta,
                              skip_catalog=skip_catalog):
            continue
        entry = entries.get(rel)
        if entry and entry[1] == "blob" and entry[0] != "160000":
            writes.append((rel, entry))
        elif entry is None:
            deletes.append(rel)
    blobs = [entry[2] for _rel, entry in writes]
    _prefetch_blobs(repo, blobs, log, target=commit)
    for rel in deletes:
        target = path.joinpath(*rel.split("/"))
        if os.path.lexists(target):
            _remove_path(target)
            _prune_empty_parents(path, target)
    with _blob_reader(repo) as read_blob:
        for rel, (mode, _typ, sha) in writes:
            data = read_blob(sha)
            target = path.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(target):
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.unlink(target)
            if mode == "120000":
                os.symlink(data.decode("utf-8", "surrogateescape"), target)
            else:
                with open(target, "wb") as fh:
                    fh.write(data)
                os.chmod(target, 0o755 if mode == "100755" else 0o644)
    log(f"Git 工作树就绪 {commit[:12]}: {path}")


def _prune_stale_year_paths(final, known, log, skip_prefixes=()):
    """Remove lower files left behind by a worktree whose commit was out of sync.

    ``known`` is the union of target blob paths across root and all year repos.
    Walk roots include both target season prefixes and existing season
    directories so removed seasons are cleaned too. ``skip_prefixes`` protects
    year repositories whose target commit was not available locally.
    """
    prefixes = set()
    for rel in known:
        parts = rel.split("/")
        if len(parts) >= 2:
            prefixes.add("/".join(parts[:2]) if len(parts) > 2 else parts[0])
    for cat in ML.CATS:
        cat_dir = final / cat
        if cat_dir.is_dir() and not cat_dir.is_symlink():
            try:
                for name in os.listdir(cat_dir):
                    if (cat_dir / name).is_dir():
                        prefixes.add(f"{cat}/{name}")
            except OSError:
                pass
    prefixes = {p for p in prefixes if not any(p.startswith(s) for s in skip_prefixes)}
    removed = 0

    def _drop(fp):
        nonlocal removed
        _remove_path(fp)
        _prune_empty_parents(final, fp)
        removed += 1

    for prefix in sorted(prefixes):
        base = final.joinpath(*prefix.split("/"))
        if base.is_symlink():
            if prefix not in known:
                _drop(base)
            continue
        if not base.is_dir():
            continue
        for parent, dirs, files in os.walk(base, topdown=False):
            parent = Path(parent)
            for name in list(files):
                fp = parent / name
                rel = fp.relative_to(final).as_posix()
                if rel in known or rel.lower().endswith(IMAGE_SUFFIXES) or rel == "catalog.json.gz":
                    continue
                _drop(fp)
            for name in list(dirs):
                fp = parent / name
                if os.path.islink(fp) and fp.relative_to(final).as_posix() not in known:
                    _drop(fp)
    try:
        top = list(final.iterdir())
    except OSError:
        top = []
    for fp in top:
        if fp.is_dir() and not fp.is_symlink():
            continue
        rel = fp.name
        if rel in known or rel == "catalog.json.gz" or rel.lower().endswith(IMAGE_SUFFIXES):
            continue
        _drop(fp)
    if removed:
        log(f"清理旧工作树残留文件 {removed} 个")



def _publish_generation(meta_root, root_repo, target, state, log,
                        *, trigger_reload=True, wait_reload=True,
                        builtin_root=None, year_entries=None, catalog_updates=None):
    """Prepare a complete root/year tree, then atomically publish one symlink."""
    meta_root = Path(meta_root)
    worktrees = meta_root / "worktrees"
    worktrees.mkdir(parents=True, exist_ok=True)
    final = worktrees / (str(target)[:16] + "-" + uuid.uuid4().hex[:8])
    if final.exists():
        shutil.rmtree(final)
    final.mkdir(parents=True)
    published = False
    generation_file = _generation_path(meta_root)
    previous_generation = _published_generation(meta_root)
    trusted_generation = _generation_trusted(previous_generation)
    previous_manifest = None
    if generation_file.is_file():
        try:
            previous_manifest = generation_file.read_bytes()
        except OSError:
            previous_manifest = None
    try:
        previous_state = _load_state(meta_root)
        current_link = meta_root / "worktree"
        can_reuse = (current_link.is_dir()
                     and _has_commit(root_repo, str(previous_state.get("active_commit") or "")))
        if can_reuse:
            old_tree = Path(os.path.realpath(current_link))
            try:
                same_fs = os.stat(old_tree).st_dev == os.stat(final).st_dev
            except OSError:
                same_fs = False
            _copy_tree(old_tree, final, reuse_links=same_fs)
        else:
            previous_state = {}
            if builtin_root and Path(builtin_root).is_dir():
                _copy_tree(builtin_root, final)
        root_entries = _target_entries(root_repo, target)
        repair_legacy = can_reuse and not trusted_generation
        published_root = str(previous_generation.get("active_commit") or "") if can_reuse else ""
        root_previous = published_root or (str(previous_state.get("active_commit") or "")
                                           if can_reuse else "")
        _checkout_tree(root_repo, target, final, log,
                       previous=root_previous, skip_meta=True,
                       verify_blobs=repair_legacy, entries=root_entries)
        live_years = set((year_entries or {}).keys())
        for old_key, old_commit in (_year_commits(previous_generation.get("years")).items()
                                    if can_reuse else ()):
            if old_key not in live_years:
                old_repo = _year_repo(meta_root, old_key)
                if old_commit and _has_commit(old_repo, old_commit):
                    for rel in _target_entries(old_repo, old_commit):
                        target_path = final / os.path.normpath(rel)
                        _remove_path(target_path)
        published_years = (_year_commits(previous_generation.get("years"))
                           if can_reuse and trusted_generation else {})
        state_years = _year_commits(previous_state.get("years"))
        year_trees = {}
        skipped_years = set()
        known = {rel for rel, entry in root_entries.items()
                 if entry[1] == "blob" and entry[0] != "160000"}
        for key, entry in sorted((year_entries or {}).items()):
            commit = str(entry.get("meta_commit") or "").strip()
            if not commit:
                continue
            y_repo = _year_repo(meta_root, key)
            if not _has_commit(y_repo, commit):
                log(f"镜像未内置年度 {key} Git 对象，保留当前 base 文件并等待在线同步")
                skipped_years.add(key)
                continue
            y_entries = _target_entries(y_repo, commit)
            known.update(rel for rel, item in y_entries.items()
                         if item[1] == "blob" and item[0] != "160000")
            published_commit = str(published_years.get(key) or "")
            if published_commit == commit and can_reuse and trusted_generation:
                continue
            year_trees[key] = (commit, y_entries)
        unlisted_years = {key for key in year_trees if not published_years.get(key)}
        if repair_legacy or (can_reuse and unlisted_years):
            skip_prefixes = tuple(f"{cat}/{key}年-" for key in skipped_years for cat in ML.CATS)
            if "common" in skipped_years:
                skip_prefixes += ("cast", "provenance")
            _prune_stale_year_paths(final, known, log, skip_prefixes=skip_prefixes)
        for key, (commit, y_entries) in year_trees.items():
            published_commit = str(published_years.get(key) or "")
            previous = published_commit
            if not previous and repair_legacy:
                previous = str(state_years.get(key) or "")
            _checkout_tree(_year_repo(meta_root, key), commit, final, log,
                           previous=previous, skip_images=True, skip_catalog=True,
                           verify_blobs=repair_legacy, entries=y_entries)
        if catalog_updates:
            previous_works = _find_previous_catalog(meta_root, builtin_root)
            if previous_works is not None:
                merged = _merge_catalogs(previous_works, catalog_updates)
                catalog_tmp = final / (".catalog-" + uuid.uuid4().hex[:8])
                catalog_tmp.write_bytes(merged)
                os.replace(catalog_tmp, final / "catalog.json.gz")
        old_link = meta_root / "worktree"
        old_target = os.readlink(old_link) if old_link.is_symlink() else ""
        temp_link = meta_root / (".worktree-" + uuid.uuid4().hex[:8])
        temp_link.symlink_to(os.path.relpath(final, meta_root))
        if old_link.exists() and not old_link.is_symlink():
            legacy = meta_root / ("legacy-worktree-" + uuid.uuid4().hex[:8])
            os.replace(old_link, legacy)
        os.replace(temp_link, old_link)
        published = True
        manifest_years = {}
        for key, entry in (year_entries or {}).items():
            commit = str(entry.get("meta_commit") or "")
            if key in skipped_years:
                commit = str(published_years.get(key) or "")
            if commit:
                manifest_years[str(key)] = commit
        _write_generation(meta_root, {"active_commit": str(target), "years": manifest_years})
        if trigger_reload and Path("/data/.anifin-overlay").is_dir():
            reloaded = _reload_overlay(log) if wait_reload else _reload_overlay(log, wait=2)
            if not reloaded:
                rollback = meta_root / (".worktree-rollback-" + uuid.uuid4().hex[:8])
                if old_target:
                    rollback.symlink_to(old_target)
                    os.replace(rollback, old_link)
                else:
                    old_link.unlink(missing_ok=True)
                if previous_manifest is not None:
                    generation_file.write_bytes(previous_manifest)
                else:
                    generation_file.unlink(missing_ok=True)
                _reload_overlay(log) if wait_reload else _reload_overlay(log, wait=2)
                raise GitError("FUSE 未确认重挂载，已回滚到上一棵 Git 工作树")
            if old_target:
                old_path = Path(old_target)
                if not old_path.is_absolute():
                    old_path = meta_root / old_path
                old_generation = old_path.resolve()
                if worktrees.resolve() in old_generation.parents and old_generation != final:
                    shutil.rmtree(old_generation, ignore_errors=True)
        return final
    except BaseException:
        if not published:
            shutil.rmtree(final, ignore_errors=True)
        raise


def _seed_state_from_base_submodules(state, base, root_repo, legacy_state=None,
                                     meta_root=None, log=None):
    """Seed year keys and media commits from the base commit's gitlinks."""
    log = log or (lambda *_: None)
    legacy_years = ((legacy_state or {}).get("years") or {})
    try:
        root_entries = _target_entries(root_repo, base)
        entries = _root_year_entries(root_repo, base, root_entries, log,
                                     read_gitmodules=True, fetch=False)
    except Exception as exc:  # noqa: BLE001
        entries = {}
        state["last_error"] = "读取基座元数据 submodule 失败: " + str(exc)[:160]
    _fill_year_media_commits(entries, meta_root, log, legacy_years=legacy_years)
    if entries:
        state["years"] = entries
        state["layout"] = "git-worktree"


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


def _blob_text(repo_git, entries, rel, log, target=None, fetch=True):
    entry = entries.get(rel)
    if not entry or entry[1] != "blob" or entry[0] == "160000":
        return ""
    if fetch:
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


def _root_year_entries(root_repo, commit, root_entries, log, read_gitmodules=True,
                       fetch=True):
    """Year entries from root meta/* submodule gitlinks only."""
    gitmodules = {}
    if read_gitmodules:
        try:
            gitmodules = _parse_gitmodules(
                _blob_text(root_repo, root_entries, ".gitmodules", log,
                           target=commit, fetch=fetch))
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


def _media_pair_from_meta_repo(repo_git, commit, entries, key, log, fetch=True):
    """Return (media_repo, media_commit) from a year repo's media submodule."""
    media_entry = entries.get("media")
    if not media_entry or media_entry[0] != "160000":
        return "", ""
    media_commit = str(media_entry[2] or "").strip()
    media_repo = "anifin-media-common" if key == "common" else f"anifin-media-{key}"
    try:
        gitmodules = _parse_gitmodules(
            _blob_text(repo_git, entries, ".gitmodules", log, target=commit,
                       fetch=fetch))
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


def _remove_path(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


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
    for p in (Path(official_root) / "worktree" / "catalog.json.gz",
              Path(official_root) / "current" / "catalog.json.gz",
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


def check_once(cfg=None, log=print, *, base_root=None, official_root=None,
               wait_reload=True, trigger_reload=True, builtin_root=None):
    """Fetch Git commits and atomically publish one root/year worktree."""
    cfg = cfg or C.load()
    s = settings(cfg)
    base_root = base_root or BASE_ROOT
    meta_root = Path(official_root or OFFICIAL_ROOT)
    if not _lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有同步任务在运行"}
    _running.set()
    result = {"ok": False, "checked_at": int(time.time())}
    state = {}
    try:
        builtin_root = builtin_root or os.environ.get("ANIFIN_BUILTIN_ROOT") or ML.BUILTIN_ROOT
        base = base_commit(base_root)
        state = _refresh_state_for_base(meta_root, base, log, base_root=base_root,
                                        builtin_root=builtin_root)
        root_repo = meta_root / "repos" / "root.git"
        candidates = repo_urls(s["repo"], s.get("token") or "", s.get("mirror") or "github", s.get("mirror_url") or "")
        target = None
        used_source = ""
        used_url = ""
        errors = []
        for _pid, label, url in candidates:
            _set_remote(root_repo, url)
            try:
                target = _fetch_target(root_repo, s["branch"])
                used_source, used_url = label, _redact(url)
                break
            except GitError as exc:
                errors.append(f"{label}: {_redact(exc)}")
        if target is None:
            raise GitError("所有元数据 git 来源均失败：" + "；".join(errors))
        entries = _target_entries(root_repo, target)
        years = _root_year_entries(root_repo, target, entries, log)
        old_years = state.get("years") or {}
        published = _published_generation(meta_root)
        trusted_generation = _generation_trusted(published)
        published_years = (_year_commits(published.get("years")) if trusted_generation else {})
        drift = (not trusted_generation
                 or str(published.get("active_commit") or "") != str(state.get("active_commit") or "")
                 or published_years != _year_commits(old_years))
        year_changed = False
        for key, entry in years.items():
            old = old_years.get(key) or {}
            meta_commit = str(entry.get("meta_commit") or "")
            if not meta_commit:
                continue
            repo_name = str(entry.get("meta_repo") or "") or ("anifin-meta-common" if key == "common" else f"anifin-meta-{key}")
            entry["meta_repo"] = repo_name
            year_candidates = _year_candidates(s, key, repo_name)
            y_repo = _year_repo(meta_root, key)
            _fetch_commit(y_repo, year_candidates, meta_commit, log)
            previous_commit = str(old.get("meta_commit") or "").strip()
            if previous_commit and previous_commit != meta_commit and not _has_commit(y_repo, previous_commit):
                _fetch_commit(y_repo, year_candidates, previous_commit, log)
            y_entries = _target_entries(y_repo, meta_commit)
            media_repo, media_commit = _media_pair_from_meta_repo(y_repo, meta_commit, y_entries, key, log)
            if not media_commit:
                raise GitError(f"年度 {key} 元数据仓库 {meta_commit[:12]} 缺少 media submodule")
            entry["media_repo"], entry["media_commit"] = media_repo, media_commit
            year_changed = (year_changed or old.get("meta_commit") != meta_commit
                            or old.get("media_commit") != media_commit)
        catalog_updates = {}
        for key, entry in years.items():
            old = old_years.get(key) or {}
            if (old.get("meta_commit") == entry.get("meta_commit")
                    and published_years.get(key) == entry.get("meta_commit")):
                continue
            y_repo = _year_repo(meta_root, key)
            y_entries = _target_entries(y_repo, entry["meta_commit"])
            cat_entry = y_entries.get("catalog.json.gz")
            if cat_entry and cat_entry[1] == "blob":
                _prefetch_blobs(y_repo, [cat_entry[2]], log, target=entry["meta_commit"])
                catalog_updates[key] = _read_entry_blob(y_repo, y_entries, "catalog.json.gz")
            else:
                catalog_updates[key] = None
        root_changed = target != str(published.get("active_commit") or "") or not trusted_generation
        if not root_changed and not year_changed and not drift:
            state.update(last_check=int(time.time()), last_error="", target_commit=target,
                         source=used_source, source_url=used_url)
            _write_json(_state_path(meta_root), state)
            result.update(ok=True, up_to_date=True, version=target[:12], source=used_source,
                          layout="git-worktree")
            return result
        _publish_generation(meta_root, root_repo, target, state, log,
                            trigger_reload=trigger_reload, wait_reload=wait_reload,
                            builtin_root=builtin_root, year_entries=years,
                            catalog_updates=catalog_updates)
        state.update(base_commit=base, active_commit=target, target_commit=target,
                     version=target[:12], years={k: dict(v) for k, v in years.items()},
                     layout="git-worktree", last_check=int(time.time()), last_error="",
                     updated_at=int(time.time()), source=used_source, source_url=used_url)
        _write_json(_state_path(meta_root), state)
        archived = _archive_legacy_root(meta_root, log)
        result.update(ok=True, updated=True, version=target[:12], source=used_source,
                      layout="git-worktree", reloaded=bool(trigger_reload),
                      legacy_archived=archived)
        return result
    except Exception as exc:  # noqa: BLE001
        msg = _redact(exc)
        result.update(ok=False, error=msg)
        try:
            state = state or _load_state(meta_root)
            state.update(last_check=int(time.time()), last_error=msg)
            _write_json(_state_path(meta_root), state)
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
        "layout": state.get("layout") or "git-worktree",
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
