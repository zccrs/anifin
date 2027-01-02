"""Download history normalization helpers.

A download for one episode is one record whose status changes in place while
it moves through searching/queued/downloading/done/failed.  Older clients and
older code appended separate records for each attempt/state; this module
provides the canonical key + merge helpers and removes those legacy duplicates
from the displayed history.

It also owns work/series identity for history, tasks and follows: after a
multi-season work is split into single-season works the old work_id can still
point at the surviving season while records for the other season need to be
mapped to the sibling work.  Records are annotated with ``series_id`` /
``season_number`` so grouping stays stable even when work ids/paths change.
"""
import re
import unicodedata

import task_state as TS


_SEASON_CN_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百两]+)\s*[季部期]")
_SEASON_EN_RE = re.compile(r"(?:season\s*(\d+)|(?<![A-Za-z0-9])S(\d{1,2})(?!\d))", re.I)
_SEASON_SUFFIX_RE = re.compile(
    r"\s*(?:第\s*[0-9一二三四五六七八九十百两]+\s*[季部期]|"
    r"season\s*\d+|(?<![A-Za-z0-9])S\d{1,2})\s*$", re.I)
_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_RELEASE_TAIL_RE = re.compile(r"\s*-\s*S\d{1,2}E\d{1,3}.*$", re.I)
_SERIES_ID_KEYS = ("series_id", "seriesId", "seriesid")
_SEASON_NUMBER_KEYS = ("season_number", "seasonNumber", "seasonnumber")
_SEASON_LABEL_KEYS = ("season_label", "seasonLabel", "seasonlabel")


def task_hash(item):
    return str(item.get("hash") or item.get("cloud_hash") or "").strip().lower()


def episode_key(item):
    work, ep = item.get("work"), item.get("ep")
    if work in (None, "") or ep in (None, ""):
        return None
    return str(work), str(item.get("season") or 1), str(ep)


def record_key(item):
    """Canonical key for one downloadable file/record."""
    return episode_key(item)


def bili_download_type(item):
    """Return B站 provenance for a record, respecting its latest attempt."""
    dtype = str(item.get("download_type") or "").strip().lower()
    if dtype in ("bili_115", "bili_local"):
        return dtype
    if latest_attempt_family(item) not in ("", "bili"):
        return ""
    kind = str(item.get("bili_kind") or "").strip().lower()
    has_bili = bool(item.get("bili_job") or item.get("bili_ep") or
                    item.get("bili") is True or kind)
    if not has_bili:
        return ""
    return "bili_115" if kind == "115" else "bili_local"


def existing_bili_download_type(history, item):
    """Find B站 provenance for the same work, season and episode."""
    key = record_key(item)
    if key is None:
        return ""
    for old in reversed(list(history or [])):
        if isinstance(old, dict) and record_key(old) == key:
            # Like completed_view, the latest record for this episode is
            # authoritative, including when it records a generic attempt.
            return bili_download_type(old)
    return ""


_VOLATILE = (
    "error", "warning", "stage", "state", "progress", "progress_text",
    "task_state", "retries", "cooldown_until", "state_updated",
    "strm", "size_bytes", "download_type", "preexisting",
    "done_at", "finished_at", "started_at",
)
_BILI_ATTEMPT_KEYS = (
    "bili", "bili_job", "bili_ep", "bili_hash", "bili_kind", "bili_dest",
    "bili_dest_rel", "bili_uid", "bili_cid", "bili_mount_id", "bili_dir_parts",
    "bili_filename", "bili_remaster", "bili_variant", "bili_fid",
)
_GENERIC_ATTEMPT_KEYS = (
    "hash", "infohash", "magnet", "torrent", "torrent_url",
    "cloud_destination", "cloud_hash", "downloader_id", "destination",
    "match_name", "storage_role", "using_fallback",
)
_ATTEMPT_FLAG_KEYS = ("batch", "episode_range", "batch_episodes")


def attempt_family(entry):
    if entry.get("bili_job") or entry.get("bili_ep") or entry.get("bili") is True:
        return "bili"
    if (entry.get("hash") or entry.get("infohash") or entry.get("source_url")
            or entry.get("url") or entry.get("cloud_destination")
            or entry.get("downloader_id") or entry.get("destination")):
        return "generic"
    return ""


def latest_attempt_family(record):
    """Infer the latest attempt from legacy mixed history records by key order.

    merge_record updates keys in place and appends new ones; the family whose
    marker keys were added last is the most recent attempt.
    """
    last_bili = last_generic = -1
    for idx, key in enumerate(record.keys()):
        value = record.get(key)
        if key in _BILI_ATTEMPT_KEYS and value not in (None, "", [], {}):
            last_bili = idx
        elif key in _GENERIC_ATTEMPT_KEYS and value not in (None, "", [], {}):
            last_generic = idx
    if last_bili >= 0 and last_generic >= 0:
        return "bili" if last_bili > last_generic else "generic"
    if last_bili >= 0:
        return "bili"
    if last_generic >= 0:
        return "generic"
    return ""


def reset_stale_attempt_fields(target, entry):
    """Drop fields from a previous attempt family when recording a new attempt."""
    state = TS.state_from_status(entry.get("status"))
    family = attempt_family(entry)
    new_attempt = state in ("searching", "queued")
    if new_attempt:
        for key in _BILI_ATTEMPT_KEYS + _GENERIC_ATTEMPT_KEYS:
            if key not in entry:
                target.pop(key, None)
        if "source_url" not in entry and "url" not in entry:
            target.pop("source_url", None)
            target.pop("url", None)
        if target.get("source") == "bilibili" and "source" not in entry:
            target.pop("source", None)
        for key in _ATTEMPT_FLAG_KEYS:
            if key not in entry:
                target.pop(key, None)
    if family == "bili":
        for key in _GENERIC_ATTEMPT_KEYS:
            if key not in entry:
                target.pop(key, None)
    elif family == "generic":
        for key in _BILI_ATTEMPT_KEYS:
            if key not in entry:
                target.pop(key, None)
        if target.get("source") == "bilibili" and "source" not in entry:
            target.pop("source", None)
    if family:
        if "source_url" not in entry and "url" not in entry:
            target.pop("source_url", None)
            target.pop("url", None)
        if state in TS.STAGES:
            for key in _ATTEMPT_FLAG_KEYS:
                if key not in entry:
                    target.pop(key, None)


def merge_record(current, entry, now):
    """Update one history record in place with the latest state.

    The first ``added`` timestamp is retained, old transient fields are cleared
    unless supplied by the new state, and useful file metadata is kept when a
    later failure record does not carry it.
    """
    added = current.get("added")
    old_name = current.get("name")
    old_size = current.get("size_bytes", current.get("size"))
    old_title = current.get("title")
    new_status = str(entry.get("status") or "")
    for key in _VOLATILE:
        if key not in entry:
            current.pop(key, None)
    current.update(entry)
    if added not in (None, ""):
        current["added"] = added
    current["at"] = now
    current["updated"] = now
    if new_status == "done":
        if not current.get("name") and old_name:
            current["name"] = old_name
        if current.get("size_bytes") in (None, 0) and old_size not in (None, 0):
            current["size_bytes"] = old_size
        if not current.get("title") and old_title:
            current["title"] = old_title
    return current


ACTIVE_STATES = ("searching", "queued", "downloading", "pending")


def completed_view(history, tasks, keep_active=False):
    """Return (deduped_history, remaining_tasks).

    History is expected newest-first (the API reverses stored history before
    calling this).  Keeps one displayed entry per episode/file: the newest
    record normally wins.  An active record without a matching task is stale
    (e.g. process restarted mid-download); fall back to the previous terminal
    record for that episode, or surface it as interrupted instead of showing a
    forever-"preparing" row.
    """
    active_keys = set()
    for t in tasks or []:
        if isinstance(t, dict):
            k = episode_key(t)
            if k:
                active_keys.add(k)

    keys = {}
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        ep = episode_key(item)
        if ep:
            keys.setdefault(ep, []).append((idx, item))

    skip_indices = set()
    replacements = {}
    for ep, arr in keys.items():
        newest_idx, newest = arr[0]
        if str(newest.get("status") or "") not in ACTIVE_STATES or ep in active_keys:
            # duplicate older rows are dropped below
            for idx, _ in arr[1:]:
                skip_indices.add(idx)
            continue
        if keep_active:
            # Engine is between queueing and saving tasks; keep freshly seeded
            # search/queued rows visible instead of flashing "interrupted".
            for idx, _ in arr[1:]:
                skip_indices.add(idx)
            continue
        terminal = next(((i, it) for i, it in arr[1:]
                         if str(it.get("status") or "") not in ACTIVE_STATES), None)
        if terminal:
            # keep terminal selected; skip the stale newest + remaining dupes
            chosen_idx = terminal[0]
            for idx, _ in arr:
                if idx != chosen_idx:
                    skip_indices.add(idx)
        else:
            # no task and no older final state: show a clear interruption row
            copy = dict(newest)
            copy.update(status="failed", error="下载任务已中断，请重新触发下载",
                        task_state="failed", progress_text="下载任务已中断")
            replacements[newest_idx] = copy
            for idx, _ in arr[1:]:
                skip_indices.add(idx)

    records = []
    seen_episodes = set()
    seen_done_hashes = set()
    hashes, legacy_episodes = {}, set()
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            records.append(item)
            continue
        if idx in skip_indices:
            continue
        item = replacements.get(idx, item)
        status = item.get("status")
        h, ep = task_hash(item), episode_key(item)
        if status == "done":
            if h:
                hashes.setdefault(h, set()).add(ep)
            elif ep:
                legacy_episodes.add(ep)
        # unkeyed done duplicates are still collapsed by hash
        if not ep and status == "done" and h:
            if h in seen_done_hashes:
                continue
            seen_done_hashes.add(h)
        records.append(item)

    def stale(task):
        if not isinstance(task, dict):
            return False
        h, ep = task_hash(task), episode_key(task)
        known = hashes.get(h, set()) if h else set()
        return bool((known and (ep is None or None in known or ep in known))
                    or (ep and ep in legacy_episodes))
    return records, [t for t in tasks if not stale(t)]


# ---------------- work / series identity & grouping ----------------
def _int_or_none(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return None


def _first_str(obj, keys):
    if not isinstance(obj, dict):
        return ""
    for key in keys:
        value = obj.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _norm_path(value):
    path = str(value or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.strip("/")


def _norm_title(value):
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    text = _BRACKET_RE.sub(" ", text)
    text = _RELEASE_TAIL_RE.sub("", text)
    return re.sub(r"[\s\W_]+", "", text)


def base_title(title):
    """Strip trailing season markers (第N季 / Season N / Sxx) from a title."""
    text = str(title or "").strip()
    prev = None
    while text and text != prev:
        prev = text
        text = _SEASON_SUFFIX_RE.sub("", text).strip()
    return text or str(title or "").strip()


def _season_from_title(title):
    text = str(title or "")
    match = _SEASON_CN_RE.search(text)
    if match:
        raw = match.group(1)
        if raw.isdigit():
            return int(raw)
        digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                  "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
        if raw == "十":
            return 10
        if raw.startswith("十"):
            return 10 + digits.get(raw[1:], 0)
        if "十" in raw:
            left, _, right = raw.partition("十")
            return digits.get(left, 0) * 10 + (digits.get(right, 0) if right else 0)
        return digits.get(raw)
    match = _SEASON_EN_RE.search(text)
    if match:
        return int(match.group(1) or match.group(2))
    return None


def work_struct_seasons(work):
    nums = set()
    for season in (work or {}).get("seasons") or []:
        if not isinstance(season, dict):
            continue
        number = _int_or_none(season.get("season"))
        nums.add(1 if number is None else number)
    return sorted(nums)


def work_explicit_season(work):
    number = _int_or_none(_first_str(work, _SEASON_NUMBER_KEYS))
    return number if number and number > 0 else 0


def effective_season(item=None, work=None):
    """Season number used for grouping; record season wins over work metadata.

    Single-season split works may keep their original structural season
    (e.g. ``seasons=[{"season": 2}]``) while older catalog rows have
    ``season_number=1``.  Prefer the structural season when there is exactly
    one, otherwise fall back to the explicit field.
    """
    item = item if isinstance(item, dict) else {}
    work = work if isinstance(work, dict) else {}
    season = _int_or_none(item.get("season"))
    if season is not None and season >= 0:
        return season
    if str(item.get("library") or work.get("library") or "") == "电影":
        return 0
    struct = work_struct_seasons(work)
    if len(struct) == 1:
        return struct[0]
    explicit = work_explicit_season(work)
    if explicit:
        return explicit
    return 1


def work_series_fields(work, season=None):
    """Explicit series/season identity from work metadata (no title guessing)."""
    work = work if isinstance(work, dict) else {}
    series_id = _first_str(work, _SERIES_ID_KEYS)
    season_label = _first_str(work, _SEASON_LABEL_KEYS)
    number = _int_or_none(season)
    if number is None or number < 0:
        number = effective_season({}, work)
    series_title = str(work.get("series_title") or "").strip()
    if not series_title:
        series_title = base_title(str(work.get("title") or ""))
    return {"series_id": series_id, "season_number": number,
            "season_label": season_label, "series_title": series_title}


def identity_fields(work, season=None):
    """Canonical identity fields stored on history/task/follow records."""
    if not isinstance(work, dict):
        return {}
    out = {}
    wid = str(work.get("id") or "").strip()
    if wid:
        out["work"] = wid
    title = str(work.get("title") or "").strip()
    if title:
        out["work_name"] = title
    path = str(work.get("path") or "").strip()
    if path:
        out["work_path"] = path
    fields = work_series_fields(work, season)
    out.update(fields)
    return out


class WorkIndex:
    """Lookup index over current (post-split) works."""

    def __init__(self, works=None):
        self.works = [w for w in (works or []) if isinstance(w, dict)]
        self.by_id = {}
        self.by_path = {}
        self.by_series = {}
        self.by_title = {}
        self.by_series_title = {}
        self.by_base_title = {}
        for work in self.works:
            wid = str(work.get("id") or "").strip()
            if wid:
                self.by_id[wid] = work
            path = _norm_path(work.get("path"))
            if path:
                self.by_path[path] = work
            series_id = _first_str(work, _SERIES_ID_KEYS)
            if series_id:
                self.by_series.setdefault(series_id, []).append(work)
            for raw, mapping in (
                (work.get("title"), self.by_title),
                (work.get("series_title"), self.by_series_title),
                (base_title(work.get("title")), self.by_base_title),
            ):
                key = _norm_title(raw)
                if key:
                    mapping.setdefault(key, []).append(work)


def _as_index(index):
    if isinstance(index, WorkIndex):
        return index
    if isinstance(index, list):
        return WorkIndex(index)
    return WorkIndex([])


def _work_season_numbers(work):
    nums = set(work_struct_seasons(work))
    explicit = work_explicit_season(work)
    if explicit:
        nums.add(explicit)
    return nums


def work_matches_season(work, season):
    number = _int_or_none(season)
    if number is None or number <= 0:
        return True
    nums = _work_season_numbers(work)
    if not nums:
        return True
    return number in nums


def _pick_season_candidate(candidates, season):
    number = _int_or_none(season)
    if number is None:
        return None
    matched = [w for w in (candidates or []) if work_matches_season(w, number)]
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1:
        explicit = [w for w in matched if work_explicit_season(w) == number]
        if len(explicit) == 1:
            return explicit[0]
        structural = [w for w in matched if work_struct_seasons(w) == [number]]
        if len(structural) == 1:
            return structural[0]
    return None


def resolve_work(item, index):
    """Resolve a (possibly legacy) record to a current single-season work."""
    if not isinstance(item, dict):
        return None
    index = _as_index(index)
    season = _int_or_none(item.get("season"))
    wid = str(item.get("work") or item.get("id") or "").strip()
    if wid and wid in index.by_id:
        work = index.by_id[wid]
        if season is None or work_matches_season(work, season):
            return work
        # The old multi-season id survived on one season; map other seasons
        # to the sibling work that shares series_id and the requested season.
        series_id = _first_str(work, _SERIES_ID_KEYS) or _first_str(item, _SERIES_ID_KEYS)
        if series_id:
            picked = _pick_season_candidate(index.by_series.get(series_id) or [], season)
            if picked:
                return picked
        return None

    # Old work_id may have disappeared entirely: try path / series_id / title.
    for key in ("rel", "path", "work_path"):
        path = _norm_path(item.get(key))
        if not path or path not in index.by_path:
            continue
        work = index.by_path[path]
        if season is None or work_matches_season(work, season):
            return work
        series_id = _first_str(work, _SERIES_ID_KEYS)
        if series_id:
            picked = _pick_season_candidate(index.by_series.get(series_id) or [], season)
            if picked:
                return picked

    series_id = _first_str(item, _SERIES_ID_KEYS)
    if series_id and season is not None:
        picked = _pick_season_candidate(index.by_series.get(series_id) or [], season)
        if picked:
            return picked

    names = [str(item.get(k) or "").strip()
             for k in ("work_name", "series_title", "title", "name")
             if str(item.get(k) or "").strip()]
    for raw in names:
        for candidate_title in (raw, base_title(raw)):
            norm = _norm_title(candidate_title)
            if not norm:
                continue
            for mapping in (index.by_title, index.by_series_title, index.by_base_title):
                picked = _pick_season_candidate(mapping.get(norm) or [], season)
                if picked:
                    return picked
    if season is None:
        for raw in names:
            inferred = _season_from_title(raw)
            if inferred:
                probe = dict(item)
                probe["season"] = inferred
                return resolve_work(probe, index)
    return None


def group_key(item, work=None):
    """Stable history grouping key: series/season first, then work, then title."""
    item = item if isinstance(item, dict) else {}
    work = work if isinstance(work, dict) else {}
    library = str(item.get("library") or work.get("library") or "")
    season = _int_or_none(item.get("season"))
    if season is None:
        season = _int_or_none(item.get("season_number"))
    if season is None:
        season = effective_season(item, work)
    if library == "电影" or season == 0:
        season = 0
    series_id = _first_str(item, _SERIES_ID_KEYS) or _first_str(work, _SERIES_ID_KEYS)
    if series_id and season != 0:
        return f"series:{series_id}:S{season}"
    wid = str(item.get("work") or work.get("id") or "").strip()
    if wid:
        return f"work:{wid}:S{season}"
    title = str(item.get("series_title") or item.get("work_name")
                or item.get("title") or item.get("name") or "").strip()
    return f"title:{_norm_title(title) or 'unknown'}:S{season}"


def annotate_record(item, index):
    """Return a copy of a record with resolved work/series fields + group key."""
    if not isinstance(item, dict):
        return item
    index = _as_index(index)
    work = resolve_work(item, index)
    out = dict(item)
    if work is not None:
        season = _int_or_none(item.get("season"))
        if season is None:
            season = effective_season(item, work)
        out.update(identity_fields(work, season))
    out["group_key"] = group_key(out, work)
    return out


def annotate_history(records, index):
    index = _as_index(index)
    return [annotate_record(record, index) if isinstance(record, dict) else record
            for record in (records or [])]


def group_history(records, index=None):
    """Archive history into series/season (or work) groups, newest group first."""
    index = _as_index(index)
    groups = {}
    order = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        row = annotate_record(record, index)
        key = row.get("group_key") or group_key(row)
        group = groups.get(key)
        if group is None:
            group = {
                "key": key,
                "series_id": row.get("series_id") or "",
                "season_number": row.get("season_number"),
                "items": [],
                "latest": 0,
                "latest_item": None,
            }
            groups[key] = group
            order.append(key)
        group["items"].append(row)
        at = _int_or_none(row.get("at")) or 0
        if at >= group["latest"]:
            group["latest"] = at
            group["latest_item"] = row
    out = [groups[key] for key in order]
    out.sort(key=lambda group: group["latest"], reverse=True)
    return out
