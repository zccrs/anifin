"""Resolve synced per-year media pairing from ``state.json`` and build raw URLs.

The split metadata layout keeps image binaries in per-year ``anifin-media-*``
repositories. Sidecars do not record the repository owner or commit, so
runtime URLs come from the synced year state (``meta_commit`` / ``media_commit``
read from the repositories' submodule gitlinks) plus the configured root
repository owner (fork-friendly).
"""
from __future__ import annotations

import gzip
import json
import os
import re
import threading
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

_STATE_CACHE = {"key": None, "data": None}
_CATALOG_CACHE = {"key": None, "data": None}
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


def _state_file_from_env():
    explicit = os.environ.get("ANIFIN_META_STATE", "").strip()
    if explicit:
        return explicit
    root = (os.environ.get("ANIFIN_META_ROOT_DIR", "") or
            os.environ.get("ANIFIN_META_OFFICIAL_ROOT", "") or
            os.environ.get("ANIFIN_OFFICIAL_META_ROOT", "")).strip()
    if root:
        p = os.path.abspath(os.path.expanduser(root))
        if os.path.basename(p) in ("current", "worktree"):
            p = os.path.dirname(p)
        return os.path.join(p, "state.json")
    return "/data/meta-git/state.json"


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
    out = dict(data)
    out.pop("manifest_history", None)
    out["years"] = years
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


def _year_key_for_path(path_for_entry, catalog_roots=()):
    try:
        text = _norm_rel(path_for_entry)
    except ValueError:
        return ""
    year = year_for_path(text, catalog_roots=catalog_roots)
    if year == "common" or (year and year.isdigit()):
        return year
    return ""


def resolve_media_entry(path_for_entry, state=None, catalog_roots=(), media_repo=""):
    """Return the paired media repo/commit recorded in state.json for a path."""
    media_repo = str(media_repo or "").strip()
    repo_key = media_repo.removeprefix("anifin-media-") if media_repo.startswith("anifin-media-") else ""
    if repo_key and (repo_key == "common" or repo_key.isdigit()):
        key = repo_key
    else:
        key = _year_key_for_path(path_for_entry, catalog_roots=catalog_roots)
    if not key:
        return None
    synced = ((state or {}).get("years") or {}).get(key) if isinstance(state, dict) else None
    if not isinstance(synced, dict):
        return None
    meta_commit = str(synced.get("meta_commit") or "").strip()
    media_commit = str(synced.get("media_commit") or "").strip()
    if not media_commit:
        return None
    out = {
        "meta_repo": str(synced.get("meta_repo") or "").strip(),
        "meta_commit": meta_commit,
        "media_repo": str(synced.get("media_repo") or "").strip(),
        "media_commit": media_commit,
    }
    if not out["media_repo"]:
        out["media_repo"] = ("anifin-media-common" if key == "common"
                             else f"{DEFAULT_MEDIA_REPO_PREFIX}-{key}")
    return out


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
    """Map a repository-relative metadata path to its year key or 'common'.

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
    """Owner used for GitHub URLs/API: env wins, then config, fallback."""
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


def raw_urls(rel, owner=None, mirror="github", mirror_url="", stat_path=None,
             state=None, state_path=None, official_root=None, catalog_roots=()):
    """Return ordered raw URL candidates for a media file path."""
    path_for_entry = stat_path or rel
    path_repo = ""
    try:
        import meta_stat as MS
        path_repo, path_for_entry = MS.split_repo_path(path_for_entry)
    except ValueError:
        return []
    try:
        media_rel = _norm_rel(path_for_entry)
    except ValueError:
        return []
    if state is None and (state_path or official_root):
        state = load_state(state_path, official_root)
    entry = resolve_media_entry(path_for_entry, state, catalog_roots=catalog_roots,
                                media_repo=path_repo)
    if not entry:
        return []
    repo = path_repo or str(entry.get("media_repo") or "").strip()
    commit = str(entry.get("media_commit") or "").strip()
    if not repo or not commit:
        return []
    owner = str(owner or configured_owner() or DEFAULT_OWNER).strip()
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


def raw_url(rel, owner=None, mirror="github", mirror_url="", stat_path=None,
            state=None, state_path=None, official_root=None, catalog_roots=()):
    urls = raw_urls(rel, owner=owner, mirror=mirror, mirror_url=mirror_url,
                    stat_path=stat_path, state=state, state_path=state_path,
                    official_root=official_root, catalog_roots=catalog_roots)
    return urls[0] if urls else ""
