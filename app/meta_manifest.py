"""Read anifin-meta's ``manifest.json`` and build media raw URLs.

The split metadata layout keeps image binaries in per-year ``anifin-media-*``
repositories while the meta repositories only carry text files and
``<image>.anifin-stat`` sidecars. Sidecars do not record the repository owner
or commit, so runtime URLs come from the manifest plus the configured root
repository owner (fork-friendly).
"""
from __future__ import annotations

import gzip
import json
import os
import re
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote

DEFAULT_STAT_SUFFIX = ".anifin-stat"
DEFAULT_OWNER = "anifin"
DEFAULT_CODE_REPO_NAME = "anifin"
DEFAULT_META_REPO_NAME = "anifin-meta"
DEFAULT_MEDIA_REPO_PREFIX = "anifin-media"
OWNER_ENV = "ANIFIN_GITHUB_OWNER"
CODE_REPO_ENV = "ANIFIN_GITHUB_REPO"
META_REPO_ENV = "ANIFIN_META_REPO"
MIRROR_IDS = ("github", "ghproxy", "ghfast", "kkgithub", "ghproxynet", "custom")

_CACHE = {"key": None, "data": None}
_STATE_CACHE = {"key": None, "data": None}
_CATALOG_CACHE = {"key": None, "data": None}
_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_CATALOG_LOCK = threading.Lock()


def _norm_rel(rel):
    text = str(rel or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.strip("/")
    if not text:
        return ""
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("invalid relative path")
        parts.append(part)
    return "/".join(parts)


def normalize_manifest(data):
    """Return a normalized copy of a manifest dict, or None when invalid."""
    if not isinstance(data, dict):
        return None
    years_raw = data.get("years")
    if not isinstance(years_raw, dict) or not years_raw:
        return None

    def _entry(raw, repo_key=""):
        if not isinstance(raw, dict):
            return None
        out = {}
        for key in ("meta_repo", "meta_commit", "media_repo", "media_commit"):
            value = raw.get(key)
            out[key] = str(value or "").strip()
        if not (out["media_repo"] or out["meta_repo"]):
            if repo_key:
                out["meta_repo"] = f"{DEFAULT_META_REPO_NAME}-{repo_key}"
                out["media_repo"] = f"{DEFAULT_MEDIA_REPO_PREFIX}-{repo_key}"
            else:
                return None
        if not out["media_repo"]:
            if out["meta_repo"].startswith(DEFAULT_META_REPO_NAME + "-"):
                suffix_repo = out["meta_repo"][len(DEFAULT_META_REPO_NAME + "-"):]
                out["media_repo"] = DEFAULT_MEDIA_REPO_PREFIX + "-" + suffix_repo
            elif repo_key:
                out["media_repo"] = f"{DEFAULT_MEDIA_REPO_PREFIX}-{repo_key}"
        if not out["meta_repo"] and out["media_repo"].startswith(DEFAULT_MEDIA_REPO_PREFIX + "-"):
            suffix_repo = out["media_repo"][len(DEFAULT_MEDIA_REPO_PREFIX + "-"):]
            out["meta_repo"] = DEFAULT_META_REPO_NAME + "-" + suffix_repo
        return out

    years = {}
    for year in sorted(str(y) for y in years_raw):
        entry = _entry(years_raw.get(year), str(year))
        if entry:
            years[year] = entry
    common = _entry(data.get("common"), "common")
    suffix = data.get("stat_suffix")
    suffix = suffix if isinstance(suffix, str) and suffix.startswith(".") and len(suffix) > 1 else DEFAULT_STAT_SUFFIX
    media_root = data.get("media_path_root") or ""
    try:
        media_root = _norm_rel(media_root)
    except ValueError:
        media_root = ""
    return {
        "schema": data.get("schema") or 1,
        "owner": str(data.get("owner") or data.get("github_owner") or "").strip(),
        "stat_suffix": suffix,
        "meta_layout": str(data.get("meta_layout") or "meta/<year>"),
        "media_path_root": media_root,
        "years": years,
        "common": common,
    }


def find_manifest(root=None):
    """Locate manifest.json from an explicit root/path or common app locations."""
    if root:
        p = os.path.abspath(str(root))
        if os.path.isdir(p):
            p = os.path.join(p, "manifest.json")
        if os.path.isfile(p):
            return p
        return ""
    env = os.environ.get("ANIFIN_MANIFEST_PATH", "").strip()
    if env and os.path.isfile(env):
        return os.path.abspath(env)
    candidates = []
    builtin_env = os.environ.get("ANIFIN_BUILTIN_ROOT", "").strip()
    if builtin_env:
        candidates.append(os.path.join(builtin_env, "manifest.json"))
    meta_root = os.environ.get("ANIFIN_META_ROOT", "").strip()
    if meta_root:
        candidates.append(os.path.join(meta_root, "manifest.json"))
    candidates.extend([
        "/data/meta-view/manifest.json",
        "/data/builtin_meta/manifest.json",
        "/app/builtin_meta/manifest.json",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "builtin_meta", "manifest.json"),
    ])
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand)
    return ""


def load_manifest(root=None, refresh=False):
    """Load manifest.json (cached by path/mtime/size). Returns dict or None."""
    path = find_manifest(root)
    if not path:
        return None
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if not refresh:
        with _LOCK:
            if _CACHE.get("key") == key and _CACHE.get("data") is not None:
                return _CACHE["data"]
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    data = normalize_manifest(raw)
    if data is None:
        return None
    with _LOCK:
        _CACHE.update(key=key, data=data)
    return data


def _state_file_from_env():
    explicit = os.environ.get("ANIFIN_META_STATE", "").strip()
    if explicit:
        return explicit
    root = (os.environ.get("ANIFIN_META_OFFICIAL_ROOT", "") or
            os.environ.get("ANIFIN_OFFICIAL_META_ROOT", "")).strip()
    if root:
        p = os.path.abspath(os.path.expanduser(root))
        if os.path.basename(p) == "current":
            p = os.path.dirname(p)
        return os.path.join(p, "state.json")
    return "/data/meta-official/state.json"


def normalize_state(data):
    """Normalize meta_git state.json; tolerates missing/legacy fields."""
    if not isinstance(data, dict):
        return {}
    years = {}
    raw_years = data.get("years")
    if isinstance(raw_years, dict):
        for key, raw in raw_years.items():
            if not isinstance(raw, dict):
                continue
            entry = {}
            for field in ("meta_commit", "media_commit", "meta_repo", "media_repo",
                          "root_commit"):
                entry[field] = str(raw.get(field) or "").strip()
            if entry["meta_commit"] or entry["media_commit"]:
                years[str(key)] = entry
    history = []
    raw_history = data.get("manifest_history")
    if isinstance(raw_history, list):
        for item in raw_history[-40:]:
            if not isinstance(item, dict):
                continue
            man = item.get("manifest")
            norm = normalize_manifest(man) if isinstance(man, dict) else None
            if norm:
                history.append({"root_commit": str(item.get("root_commit") or "").strip(),
                                "manifest": norm})
    out = dict(data)
    out["years"] = years
    out["manifest_history"] = history
    return out


def load_state(state_path=None, official_root=None):
    """Load official_root/state.json with mtime/size caching."""
    if state_path:
        path = os.path.abspath(str(state_path))
    elif official_root:
        p = os.path.abspath(str(official_root))
        if os.path.basename(p) == "current":
            p = os.path.dirname(p)
        path = os.path.join(p, "state.json")
    else:
        path = _state_file_from_env()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    with _STATE_LOCK:
        if _STATE_CACHE.get("key") == key and _STATE_CACHE.get("data") is not None:
            return _STATE_CACHE["data"]
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    data = normalize_state(raw)
    with _STATE_LOCK:
        _STATE_CACHE.update(key=key, data=data)
    return data


def _entry_from_manifest(man, key):
    if not isinstance(man, dict):
        return None
    if key == "common":
        entry = man.get("common")
    else:
        entry = (man.get("years") or {}).get(key)
    return entry if isinstance(entry, dict) else None


def _git_show_manifest(git_dir, commit):
    if not git_dir or not commit or not os.path.isdir(str(git_dir)):
        return None
    path = Path(str(git_dir))
    if not (path / "HEAD").is_file() and (path / ".git").is_dir():
        path = path / ".git"
    env = os.environ.copy()
    env.update({"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    try:
        proc = subprocess.run(
            ["git", "-c", "safe.directory=*", "--git-dir", str(path),
             "show", f"{commit}:manifest.json"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        return normalize_manifest(json.loads(proc.stdout.decode("utf-8")))
    except (ValueError, UnicodeError):
        return None


def resolve_media_entry(path_for_entry, manifest, state=None, git_dirs=(),
                        catalog_roots=(), media_repo=""):
    """Pick the media repo/commit paired with the locally synced meta commit.

    The manifest may already describe a newer metadata release than the text
    that is actually synced. For a year/common entry the local commit comes
    from state.json; the matching media_commit is looked up in the current
    manifest, then manifest history/state pair, then local Git history.
    ``catalog_roots`` supplies metadata roots whose catalog.json.gz maps a
    work path to its real year (directory names can carry a different year).
    """
    media_repo = str(media_repo or "").strip()
    repo_key = media_repo.removeprefix("anifin-media-") if media_repo.startswith("anifin-media-") else ""
    if repo_key and (repo_key == "common" or repo_key.isdigit()):
        key = repo_key
        manifest_entry = _entry_from_manifest(manifest, key)
    else:
        year = year_for_path(path_for_entry, catalog_roots=catalog_roots)
        if year == "common" or year.isdigit():
            key = year
            manifest_entry = _entry_from_manifest(manifest, key)
        else:
            key, manifest_entry = entry_for_path(path_for_entry, manifest,
                                                 catalog_roots=catalog_roots)
    synced = ((state or {}).get("years") or {}).get(key) if key else None
    local_meta = str((synced or {}).get("meta_commit") or "").strip() if isinstance(synced, dict) else ""
    if not local_meta:
        return dict(manifest_entry) if manifest_entry else None

    candidates = []
    if manifest_entry and manifest_entry.get("meta_commit") == local_meta:
        candidates.append(manifest_entry)
    if isinstance(state, dict):
        for item in reversed(state.get("manifest_history") or []):
            entry = _entry_from_manifest(item.get("manifest"), key)
            if entry and entry.get("meta_commit") == local_meta:
                candidates.append(entry)
                break
    if isinstance(synced, dict) and synced.get("media_commit"):
        candidates.append({"meta_repo": synced.get("meta_repo") or "",
                           "meta_commit": local_meta,
                           "media_repo": synced.get("media_repo") or "",
                           "media_commit": synced.get("media_commit")})
    root_commit = (synced or {}).get("root_commit") if isinstance(synced, dict) else ""
    if git_dirs and root_commit:
        for git_dir in git_dirs:
            man = _git_show_manifest(git_dir, root_commit)
            entry = _entry_from_manifest(man, key) if man else None
            if entry and entry.get("meta_commit") == local_meta:
                candidates.append(entry)
                break
    for entry in candidates:
        if not entry or not entry.get("media_commit"):
            continue
        out = dict(entry)
        if not out.get("media_repo"):
            out["media_repo"] = (str((manifest_entry or {}).get("media_repo") or "") or
                                 str((synced or {}).get("media_repo") or ""))
        out["media_commit"] = str(out.get("media_commit") or "").strip()
        out["media_repo"] = str(out.get("media_repo") or "").strip()
        if out["media_repo"] and out["media_commit"]:
            return out
    return None


def stat_suffix(manifest=None):
    data = manifest if isinstance(manifest, dict) else load_manifest()
    suffix = (data or {}).get("stat_suffix")
    return suffix if isinstance(suffix, str) and suffix.startswith(".") and len(suffix) > 1 else DEFAULT_STAT_SUFFIX


def _catalog_files_for_roots(catalog_roots):
    files = []
    seen = set()
    for root in catalog_roots or ():
        if not root:
            continue
        path = os.path.abspath(os.path.expanduser(str(root)))
        if os.path.isfile(path):
            candidates = [path]
        else:
            candidates = [os.path.join(path, "catalog.json.gz")]
            meta_dir = os.path.join(path, "meta")
            try:
                meta_names = sorted(os.listdir(meta_dir))
            except OSError:
                meta_names = []
            for name in meta_names:
                candidates.append(os.path.join(meta_dir, name, "catalog.json.gz"))
        for cand in candidates:
            if cand in seen or not os.path.isfile(cand):
                continue
            seen.add(cand)
            files.append(cand)
    return files


def _catalog_prefix_map(catalog_roots):
    """Load work.path -> work.year mappings from layer catalogs, cached by mtime."""
    files = _catalog_files_for_roots(catalog_roots)
    if not files:
        return {}
    signature = []
    for path in files:
        try:
            st = os.stat(path)
        except OSError:
            continue
        signature.append((path, st.st_mtime_ns, st.st_size))
    key = tuple(signature)
    with _CATALOG_LOCK:
        if _CATALOG_CACHE.get("key") == key and _CATALOG_CACHE.get("data") is not None:
            return _CATALOG_CACHE["data"]
    prefixes = {}
    for path in files:
        try:
            with open(path, "rb") as fh:
                data = json.loads(gzip.decompress(fh.read()).decode("utf-8"))
        except (OSError, ValueError, UnicodeError, EOFError):
            continue
        works = data.get("works") if isinstance(data, dict) else None
        if not isinstance(works, list):
            continue
        for work in works:
            if not isinstance(work, dict):
                continue
            work_path = work.get("path")
            year = str(work.get("year") or "").strip()
            if not work_path or not (year.isdigit() or year == "common"):
                continue
            try:
                rel_path = _norm_rel(work_path)
            except ValueError:
                continue
            if rel_path:
                prefixes.setdefault(rel_path, year)
    with _CATALOG_LOCK:
        _CATALOG_CACHE.update(key=key, data=prefixes)
    return prefixes


def _catalog_year_for_path(text, prefixes):
    if not text or not prefixes:
        return ""
    parts = text.split("/")
    for count in range(len(parts), 0, -1):
        year = prefixes.get("/".join(parts[:count]))
        if year:
            return year
    return ""


def year_for_path(rel, catalog_roots=()):
    """Map a repository-relative metadata path to its manifest year or 'common'.

    Catalog work.path -> work.year wins over directory-name years, because a
    few works live in a season directory named after an earlier year.
    """
    try:
        text = _norm_rel(rel)
    except ValueError:
        return ""
    if not text:
        return ""
    m = re.match(r"^meta/([^/]+)/(.+)$", text)
    meta_key = m.group(1) if m else ""
    catalog_text = m.group(2) if m else text
    if not m and (text == "cast" or text.startswith("cast/")):
        return "common"
    if catalog_roots:
        year = _catalog_year_for_path(catalog_text, _catalog_prefix_map(catalog_roots))
        if year:
            return year
    if meta_key:
        # Fall back to the explicit meta/<year>/ path when catalog has no match.
        return meta_key
    m = re.match(r"^(?:动漫|电视剧|电影)/(\d{4})年-", text)
    if m:
        return m.group(1)
    m = re.search(r"(?:^|/)(\d{4})年-", text)
    return m.group(1) if m else ""


def entry_for_path(rel, manifest=None, catalog_roots=()):
    """Return (year_key, entry) for a media path, or (None, None)."""
    data = manifest if isinstance(manifest, dict) else load_manifest()
    if not data:
        return None, None
    year = year_for_path(rel, catalog_roots=catalog_roots)
    if year == "common":
        entry = data.get("common")
        return ("common", entry) if isinstance(entry, dict) else (None, None)
    if year and year in data.get("years", {}):
        return year, data["years"][year]
    return None, None


def owner_from_repo(repo, default=""):
    """Extract the GitHub owner from owner/repo, https URL or git@ URL."""
    raw = str(repo or "").strip().rstrip("/")
    if not raw:
        return default
    m = re.match(r"^(?:https?://|ssh://)?(?:[^@/]+@)?github\.com[:/]+([^/]+)/[^/]+", raw)
    if m:
        return m.group(1)
    if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$", raw):
        return raw.split("/", 1)[0]
    return default


def _owner_from_env_value(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if "/" not in text and "://" not in text and not text.startswith("git@"):
        return text
    return owner_from_repo(text, "")


def _env_github_owner():
    for key in (OWNER_ENV, "ANIFIN_META_OWNER"):
        owner = _owner_from_env_value(os.environ.get(key, ""))
        if owner:
            return owner
    owner_env = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    if owner_env:
        return owner_env
    for key in (CODE_REPO_ENV, META_REPO_ENV, "GITHUB_REPOSITORY"):
        owner = owner_from_repo(os.environ.get(key, ""), "")
        if owner:
            return owner
    return ""


def github_repo_slug(repo):
    """Normalize an owner/repo or GitHub URL into a GitHub owner/repo slug."""
    raw = str(repo or "").strip().rstrip("/")
    if not raw:
        return ""
    m = re.match(
        r"^(?:https?://|ssh://)?(?:[^@/]+@)?github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?$",
        raw, re.I)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    if "://" in raw or raw.startswith(("git@", "/")):
        return raw
    return raw[:-4] if raw.endswith(".git") else raw


def github_html_url(repo):
    slug = github_repo_slug(repo)
    if not slug:
        return ""
    if "://" in slug or slug.startswith(("git@", "/")):
        return slug
    return "https://github.com/" + slug


def configured_owner(cfg=None, config_path=None, default=None):
    """Owner used for GitHub URLs/API: env wins, then config, manifest, fallback."""
    env_owner = _env_github_owner()
    if env_owner:
        return env_owner
    if cfg is None:
        path = config_path or os.environ.get("CHASEANIME_CFG", "/data/config.json")
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError):
            cfg = {}
    repo = ((cfg or {}).get("meta_sync") or {}).get("repo") or ""
    owner = owner_from_repo(repo)
    if owner:
        return owner
    try:
        manifest_owner = (load_manifest() or {}).get("owner") or ""
    except Exception:  # noqa: BLE001
        manifest_owner = ""
    manifest_owner = str(manifest_owner).strip()
    if manifest_owner:
        return manifest_owner
    return DEFAULT_OWNER if default is None else default


def configured_meta_repo(cfg=None, config_path=None):
    """Configured metadata repository spec; default name stays anifin-meta."""
    raw = os.environ.get(META_REPO_ENV, "").strip()
    owner = configured_owner(cfg=cfg, config_path=config_path)
    if raw:
        if "/" in raw or "://" in raw or raw.startswith("git@"):
            return raw
        return f"{owner}/{raw}" if owner else raw
    return f"{owner}/{DEFAULT_META_REPO_NAME}" if owner else DEFAULT_META_REPO_NAME


def configured_code_repo(cfg=None, config_path=None):
    """Configured code repository spec; default name stays anifin."""
    raw = os.environ.get(CODE_REPO_ENV, "").strip()
    owner = configured_owner(cfg=cfg, config_path=config_path)
    if raw:
        if "/" in raw or "://" in raw or raw.startswith("git@"):
            return raw
        return f"{owner}/{raw}" if owner else raw
    if not os.environ.get(OWNER_ENV, "").strip():
        github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        if "/" in github_repo:
            return github_repo
    return f"{owner}/{DEFAULT_CODE_REPO_NAME}" if owner else DEFAULT_CODE_REPO_NAME


def configured_network(cfg=None, config_path=None):
    if cfg is None:
        path = config_path or os.environ.get("CHASEANIME_CFG", "/data/config.json")
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError):
            cfg = {}
    raw = (cfg or {}).get("meta_sync") or {}
    mirror = str(raw.get("mirror") or "github").strip().lower()
    if mirror not in MIRROR_IDS:
        mirror = "github"
    return mirror, str(raw.get("mirror_url") or "").strip()


def _media_rel(rel, manifest):
    path = _norm_rel(rel)
    if not path:
        raise ValueError("empty media path")
    root = (manifest or {}).get("media_path_root") or ""
    if root:
        path = f"{root}/{path}"
    return path


def raw_urls(rel, manifest=None, owner=None, mirror="github", mirror_url="", stat_path=None,
             state=None, state_path=None, official_root=None, git_dirs=(),
             catalog_roots=()):
    """Return ordered raw URL candidates for a media file path."""
    data = manifest if isinstance(manifest, dict) else load_manifest()
    if state is None and (state_path or official_root):
        state = load_state(state_path, official_root)
    if not data:
        if isinstance(state, dict) and (state.get("years") or {}):
            data = {"schema": 1, "owner": "", "stat_suffix": DEFAULT_STAT_SUFFIX,
                    "meta_layout": "meta/<year>", "media_path_root": "",
                    "years": {}, "common": None}
        else:
            return []
    path_for_entry = stat_path or rel
    path_repo = ""
    try:
        import meta_stat as MS
        path_repo, path_for_entry = MS.split_repo_path(path_for_entry)
    except ValueError:
        return []
    try:
        media_rel = _media_rel(path_for_entry, data)
    except ValueError:
        return []
    if state is not None:
        entry = resolve_media_entry(path_for_entry, data, state, git_dirs=git_dirs,
                                    catalog_roots=catalog_roots, media_repo=path_repo)
    else:
        _year, entry = (_entry_from_manifest(data, path_repo.removeprefix("anifin-media-") or "common"), None) if path_repo else entry_for_path(path_for_entry, data, catalog_roots=catalog_roots)
        if path_repo:
            entry = _year
    if not entry:
        return []
    repo = path_repo or str(entry.get("media_repo") or "").strip()
    commit = str(entry.get("media_commit") or "").strip()
    if not repo or not commit:
        return []
    owner = str(owner or data.get("owner") or configured_owner() or DEFAULT_OWNER).strip()
    if not owner or "/" in owner:
        return []
    base = f"https://raw.githubusercontent.com/{owner}/{repo}/{commit}/{quote(media_rel, safe='/')}"
    mirror = str(mirror or "github").strip().lower()
    if mirror not in MIRROR_IDS:
        mirror = "github"
    if mirror == "custom" and not mirror_url:
        return [base]
    order = [mirror] + [m for m in MIRROR_IDS if m != mirror and m != "custom"]
    out, seen = [], set()
    for preset in order:
        if preset == "custom":
            if mirror_url:
                if "{url}" in mirror_url:
                    url = mirror_url.replace("{url}", base)
                else:
                    url = mirror_url.rstrip("/") + "/" + base
            else:
                continue
        elif preset == "github":
            url = base
        elif preset == "ghproxy":
            url = "https://gh-proxy.com/" + base
        elif preset == "ghfast":
            url = "https://ghfast.top/" + base
        elif preset == "ghproxynet":
            url = "https://ghproxy.net/" + base
        elif preset == "kkgithub":
            url = "https://raw.kkgithub.com/" + base[len("https://raw.githubusercontent.com/"):]
        else:
            continue
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def raw_url(rel, manifest=None, owner=None, mirror="github", mirror_url="", stat_path=None,
            state=None, state_path=None, official_root=None, catalog_roots=()):
    urls = raw_urls(rel, manifest=manifest, owner=owner, mirror=mirror,
                    mirror_url=mirror_url, stat_path=stat_path, state=state,
                    state_path=state_path, official_root=official_root,
                    catalog_roots=catalog_roots)
    return urls[0] if urls else ""
