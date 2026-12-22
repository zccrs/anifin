"""Runtime resolver for external anime mappings.

This module is a *read-only* lookup layer.  It never mutates metadata and it
never picks a mapping for an ambiguous or low-confidence record; callers get a
machine-readable ``status`` and can decide to leave data untouched.

Two external datasets are consulted:

``builtin_meta/fribb_map.json`` (schema ``fribb_map.v1``)
    Fribb/anime-lists projected by ``tools/import_fribb.py`` and keyed by TMDB
    id in separate ``tv`` / ``movie`` namespaces.  Each row carries cross-site
    ids (``anidb_id`` / ``anilist_id`` / ``mal_id`` / ``tvdb_id``), the
    ``season`` mapping (``tmdb`` / ``tvdb``) and ``episode_offset``
    (``tmdb`` / ``tvdb``; number of episodes in that season before the entry's
    first, so ``tmdb_episode = source_episode + offset``).

``open-ani/bangumi-tmdb`` data (per-subject ``<bangumiId>.json`` files, or a
    projected index produced by ``tools/import_bangumi_tmdb.py``)
    Subject files have ``targets`` (TMDB tv/movie + optional season/episode
    range), ``rules`` (Bangumi sort range -> TMDB season/episode range,
    ``tmdb_episode = episodeStart + sort - start``) and ``overrides`` (per
    Bangumi episode id explicit targets, taking priority over rules).

Public API
----------
``MetaResolver(fribb_path=None, bangumi_path=None).resolve(tmdb_id, season,
episode=None, media="tv")`` and the module-level ``resolve(...)`` convenience
wrapper.  The result is a plain JSON-serialisable dict:

``status``
    ``ok``             one unambiguous mapping; suggestion fields populated.
    ``ambiguous``      multiple distinct candidates, conflicting sources, etc.
    ``low_confidence`` only a weak match (season-agnostic row, season/work-only
                       Bangumi target, ``seed`` provenance, ...).
    ``unmapped``       nothing matched (or the query was invalid).
``ids`` / ``season`` / ``episode_offset`` / ``episode_offsets`` /
``source_episode`` / ``bangumi_subject`` / ``bangumi_episode``
    Populated only for ``status == "ok"``; empty/``None`` otherwise.
``candidates`` / ``sources``
    Always populated for inspection (including ambiguous and low-confidence
    candidates), each candidate tagged with ``source`` and ``confidence``.

Integration notes: call this from the metadata/follow planning layer right
after a TMDB id + season/episode is known, and use ``ids`` to fill missing
cross-site ids or ``episode_offset`` to translate source episode numbers.
Only act on ``status == "ok"``; leave ambiguous/low-confidence results alone
and surface them for manual review instead.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TV = "tv"
MOVIE = "movie"
_MEDIA = (TV, MOVIE)

# Source statuses
OK = "ok"
AMBIGUOUS = "ambiguous"
LOW = "low_confidence"
UNMAPPED = "unmapped"
UNAVAILABLE = "unavailable"

_FRIBB_CACHE: dict = {}
_BANGUMI_CACHE: dict = {}
_RESOLVER_CACHE: dict = {}


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def _as_int(value):
    """Parse an int (or signed digit string); booleans are rejected."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdigit() or (s[0] in "+-" and s[1:].isdigit())):
            return int(s)
    return None


def _positive_id(value):
    n = _as_int(value)
    return n if n is not None and n > 0 else None


def _season_no(value):
    n = _as_int(value)
    return n if n is not None and n >= 0 else None


def _nonneg(value):
    n = _as_int(value)
    return n if n is not None and n >= 0 else None


def _episode_no(value):
    n = _as_int(value)
    return n if n is not None and n >= 1 else None


def _offset_no(value):
    n = _as_int(value)
    return n if n is not None else None


# ---------------------------------------------------------------------------
# Default path discovery
# ---------------------------------------------------------------------------

def _builtin_roots():
    roots = []
    env = os.environ.get("ANIFIN_BUILTIN_ROOT", "").strip()
    if env:
        roots.append(Path(env))
    roots.append(Path("/data/builtin_meta"))
    roots.append(ROOT / "builtin_meta")
    return roots


def default_fribb_path() -> Path:
    env = os.environ.get("ANIFIN_FRIBB_MAP", "").strip()
    if env:
        return Path(env)
    for root in _builtin_roots():
        p = root / "fribb_map.json"
        if p.is_file():
            return p
    return _builtin_roots()[-1] / "fribb_map.json"


def _normalize_bangumi_path(path) -> Path:
    p = Path(path)
    if p.is_dir():
        sub = p / "data"
        if sub.is_dir() and any(sub.glob("*.json")):
            return sub
    return p


def default_bangumi_path() -> Path:
    for env_name in ("ANIFIN_BANGUMI_TMDB_DIR", "ANIFIN_BANGUMI_TMDB_PATH",
                     "BANGUMI_TMDB_DIR"):
        env = os.environ.get(env_name, "").strip()
        if env:
            return _normalize_bangumi_path(env)
    candidates = []
    for root in _builtin_roots():
        candidates.extend([root / "bangumi_tmdb.json",
                           root / "bangumi_tmdb", root / "bangumi-tmdb"])
    candidates.extend([
        ROOT.parent / "datasets" / "bangumi-tmdb",
        ROOT / "builtin_meta" / "bangumi_tmdb.json",
        ROOT / "builtin_meta" / "bangumi_tmdb",
        Path("/data/bangumi-tmdb"),
    ])
    for c in candidates:
        p = _normalize_bangumi_path(c)
        if p.is_dir() or p.is_file():
            return p
    return _normalize_bangumi_path(candidates[0])


# ---------------------------------------------------------------------------
# Fribb index loading
# ---------------------------------------------------------------------------

def load_fribb_map(path=None):
    """Load ``fribb_map.json``; return ``None`` when unavailable/invalid."""
    p = Path(path) if path is not None else default_fribb_path()
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    cached = _FRIBB_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tv = data.get("tv")
    movie = data.get("movie")
    if not isinstance(tv, dict) or not isinstance(movie, dict):
        return None
    index = {"tv": tv, "movie": movie, "meta": data.get("meta") or {}}
    for old in [k for k in _FRIBB_CACHE if k[0] == key[0]]:
        _FRIBB_CACHE.pop(old, None)
    _FRIBB_CACHE[key] = index
    return index


# ---------------------------------------------------------------------------
# Bangumi-TMDB index loading / projection
# ---------------------------------------------------------------------------

def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _subject_items(path: Path):
    """Yield raw subject dicts from a data directory, index file or mapping."""
    if path.is_dir():
        for f in sorted(path.glob("*.json")):
            data = _read_json(f)
            if isinstance(data, dict) and data.get("bangumiId") and \
                    isinstance(data.get("targets"), list):
                yield data
        return
    if not path.is_file():
        return
    data = _read_json(path)
    yield from _items_from_object(data)


def _items_from_object(data):
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                yield item
        return
    if not isinstance(data, dict):
        return
    if isinstance(data.get("subjects"), list):  # release subjects.json
        for item in data["subjects"]:
            if isinstance(item, dict):
                yield item
        return
    if data.get("bangumiId") and "targets" in data:
        yield data
        return
    # import_bangumi_tmdb.build() output: {bangumi_id: subject}
    for key, item in data.items():
        if isinstance(item, dict) and ("targets" in item or "rules" in item):
            item = dict(item)
            item.setdefault("bangumiId", key)
            yield item


def _project_target(target):
    if not isinstance(target, dict):
        return None
    typ = target.get("type")
    tid = _positive_id(target.get("id"))
    if typ not in _MEDIA or tid is None:
        return None
    out = {"type": typ, "id": tid}
    if typ == TV:
        season = _season_no(target.get("season"))
        if season is not None:
            out["season"] = season
        episode = _episode_no(target.get("episode"))
        if episode is not None:
            out["episode"] = episode
            end = _episode_no(target.get("episodeEnd"))
            if end is not None and end >= episode:
                out["episodeEnd"] = end
    return out


def _project_subject(raw):
    bid = _positive_id(raw.get("bangumiId"))
    if bid is None:
        return None
    targets = []
    for t in raw.get("targets") or []:
        pt = _project_target(t)
        if pt is not None:
            targets.append(pt)
    if not targets:
        return None

    rules = []
    for r in raw.get("rules") or []:
        if not isinstance(r, dict):
            continue
        tmdb_id = _positive_id(r.get("tmdbId"))
        season = _season_no(r.get("season"))
        start = _nonneg(r.get("start"))
        end = _nonneg(r.get("end"))
        episode_start = _episode_no(r.get("episodeStart"))
        bangumi_type = _nonneg(r.get("bangumiType"))
        if bangumi_type is None:
            bangumi_type = 0
        if None in (tmdb_id, season, start, end, episode_start):
            continue
        if start is None or end is None or end < start:
            continue
        rules.append({
            "bangumiType": bangumi_type,
            "start": start,
            "end": end,
            "episodeStart": episode_start,
            "season": season,
            "tmdbId": tmdb_id,
        })

    episodes = []
    episode_types = {}
    for e in raw.get("episodes") or []:
        if not isinstance(e, dict):
            continue
        eid = _positive_id(e.get("id"))
        if eid is None:
            continue
        sort = _nonneg(e.get("sort"))
        typ = _nonneg(e.get("type"))
        sort = 0 if sort is None else sort
        typ = 0 if typ is None else typ
        episodes.append((typ, sort, eid))
        episode_types[eid] = (typ, sort)

    overrides = []
    override_ids = set()
    for ov in raw.get("overrides") or []:
        if not isinstance(ov, dict):
            continue
        eid = _positive_id(ov.get("bangumiEpisodeId"))
        if eid is None:
            continue
        override_ids.add(eid)
        tgs = []
        for t in ov.get("targets") or []:
            pt = _project_target(t)
            if pt is None or pt["type"] != TV:
                continue
            if "season" not in pt or "episode" not in pt:
                continue
            tgs.append(pt)
        typ, sort = episode_types.get(eid, (None, None))
        overrides.append({
            "episode_id": eid,
            "type": typ,
            "sort": sort,
            "targets": tgs,
        })

    prov = raw.get("provenance")
    method = prov.get("method") if isinstance(prov, dict) else None
    return {
        "bangumi_id": bid,
        "anidb_id": _positive_id(raw.get("anidbId")),
        "method": method or "unknown",
        "locked": bool(raw.get("locked")),
        "targets": targets,
        "rules": rules,
        "episodes": episodes,
        "overrides": overrides,
        "override_ids": override_ids,
    }


def _build_bangumi_index(path: Path):
    if not path.exists():
        return None
    by_tmdb: dict = {}
    seen: dict = {}
    subjects = 0
    for raw in _subject_items(path):
        if not isinstance(raw, dict):
            continue
        entry = _project_subject(raw)
        if entry is None:
            continue
        subjects += 1
        keys = set()
        for t in entry["targets"]:
            keys.add((t["type"], t["id"]))
        for r in entry["rules"]:
            keys.add((TV, r["tmdbId"]))
        for ov in entry["overrides"]:
            for t in ov["targets"]:
                keys.add((t["type"], t["id"]))
        for key in keys:
            ids = seen.setdefault(key, set())
            if entry["bangumi_id"] in ids:
                continue
            ids.add(entry["bangumi_id"])
            by_tmdb.setdefault(key, []).append(entry)
    for lst in by_tmdb.values():
        lst.sort(key=lambda e: e["bangumi_id"])
    return {"by_tmdb": by_tmdb, "subjects": subjects, "path": str(path)}


def load_bangumi_index(path=None):
    """Load the reverse Bangumi-TMDB index; ``None`` when unavailable."""
    p = Path(path) if path is not None else default_bangumi_path()
    p = _normalize_bangumi_path(p)
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p.resolve()), st.st_mtime_ns, st.st_size, p.is_dir())
    cached = _BANGUMI_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        index = _build_bangumi_index(p)
    except OSError:
        return None
    if index is None:
        return None
    for old in [k for k in _BANGUMI_CACHE if k[0] == key[0]]:
        _BANGUMI_CACHE.pop(old, None)
    _BANGUMI_CACHE[key] = index
    return index


# ---------------------------------------------------------------------------
# Candidate helpers
# ---------------------------------------------------------------------------

def _dedupe_candidates(candidates):
    """Drop exact duplicates; keep the highest-confidence version."""
    rank = {"low": 0, "high": 1}
    out = []
    positions = {}
    for cand in candidates:
        content = {k: v for k, v in cand.items() if k != "confidence"}
        key = json.dumps(content, sort_keys=True, ensure_ascii=False)
        if key in positions:
            i = positions[key]
            if rank.get(cand.get("confidence"), 0) > rank.get(out[i].get("confidence"), 0):
                out[i] = cand
            continue
        positions[key] = len(out)
        out.append(cand)
    return out


def _fribb_candidate(row, confidence):
    ids = {"tmdb": _positive_id(row.get("themoviedb_id"))}
    for name, field in (("tvdb", "tvdb_id"), ("anidb", "anidb_id"),
                        ("anilist", "anilist_id"), ("mal", "mal_id")):
        n = _positive_id(row.get(field))
        if n is not None:
            ids[name] = n
    season = {}
    src_season = row.get("season") if isinstance(row.get("season"), dict) else {}
    for name in ("tmdb", "tvdb"):
        n = _season_no(src_season.get(name))
        if n is not None:
            season[name] = n
    src_off = row.get("episode_offset") if isinstance(row.get("episode_offset"), dict) else {}
    offsets = {
        "tmdb": _offset_no(src_off.get("tmdb")) or 0,
        "tvdb": _offset_no(src_off.get("tvdb")) or 0,
    }
    return {
        "source": "fribb",
        "confidence": confidence,
        "type": row.get("type"),
        "ids": ids,
        "season": season,
        "episode_offset": offsets,
    }


def _bangumi_candidate(entry, *, tmdb_id, media, season=None, offset=None,
                       episode=None, confidence="high", rule=None,
                       override=False):
    ids = {"tmdb": tmdb_id, "bangumi": entry["bangumi_id"]}
    if entry.get("anidb_id"):
        ids["anidb"] = entry["anidb_id"]
    cand = {
        "source": "bangumi_tmdb",
        "confidence": confidence,
        "type": media,
        "subject_id": entry["bangumi_id"],
        "ids": ids,
        "season": {"tmdb": season} if season is not None else {},
        "episode_offset": {"tmdb": offset} if offset is not None else {},
        "method": entry.get("method"),
        "override": bool(override),
    }
    if episode is not None:
        cand["episode"] = dict(episode)
    if rule is not None:
        cand["rule"] = dict(rule)
    return cand


def _row_tmdb_season(row):
    season = row.get("season") if isinstance(row.get("season"), dict) else {}
    return _season_no(season.get("tmdb"))


def _target_covers_episode(target, episode):
    if episode is None:
        return True
    start = target.get("episode")
    if start is None:
        return True
    end = target.get("episodeEnd", start)
    return start <= episode <= end


# ---------------------------------------------------------------------------
# Fribb resolution
# ---------------------------------------------------------------------------

def _resolve_fribb(index, tmdb_id, season, episode, media):
    if index is None:
        return {"source": "fribb", "status": UNAVAILABLE,
                "reason": "fribb_map_unavailable", "candidates": []}
    rows = (index.get(media) or {}).get(str(tmdb_id)) or []
    if not rows:
        return {"source": "fribb", "status": UNMAPPED,
                "reason": "no_fribb_row", "candidates": []}

    if media == MOVIE:
        cands = _dedupe_candidates(
            [_fribb_candidate(r, "high") for r in rows]
        )
        if len(cands) == 1:
            return {"source": "fribb", "status": OK,
                    "reason": "unique_movie_match", "candidates": cands}
        return {"source": "fribb", "status": AMBIGUOUS,
                "reason": "multiple_fribb_candidates", "candidates": cands}

    if season is not None:
        exact = [r for r in rows if _row_tmdb_season(r) == season]
        if exact:
            cands = _dedupe_candidates(
                [_fribb_candidate(r, "high") for r in exact]
            )
            if len(cands) == 1:
                return {"source": "fribb", "status": OK,
                        "reason": "unique_season_match", "candidates": cands}
            return {"source": "fribb", "status": AMBIGUOUS,
                    "reason": "multiple_fribb_candidates", "candidates": cands}
        # A single row without any TMDB season declaration is a weak fallback.
        if len(rows) == 1 and _row_tmdb_season(rows[0]) is None:
            cand = _fribb_candidate(rows[0], "low")
            return {"source": "fribb", "status": LOW,
                    "reason": "season_unknown_in_fribb", "candidates": [cand]}
        return {"source": "fribb", "status": UNMAPPED,
                "reason": "season_mismatch", "candidates": []}

    # No season supplied: a single row is usable, several distinct rows are
    # ambiguous even though one of them might look like the "main" series.
    cands = []
    for r in rows:
        conf = "high" if _row_tmdb_season(r) is not None else "low"
        cands.append(_fribb_candidate(r, conf))
    cands = _dedupe_candidates(cands)
    if len(cands) == 1:
        cand = cands[0]
        if cand["confidence"] == "high":
            return {"source": "fribb", "status": OK,
                    "reason": "unique_tmdb_match", "candidates": cands}
        return {"source": "fribb", "status": LOW,
                "reason": "season_unknown_in_fribb", "candidates": cands}
    return {"source": "fribb", "status": AMBIGUOUS,
            "reason": "multiple_fribb_candidates", "candidates": cands}


# ---------------------------------------------------------------------------
# Bangumi-TMDB resolution
# ---------------------------------------------------------------------------

def _match_bangumi_entry(entry, tmdb_id, season, episode, media):
    """Return candidate dicts for one Bangumi subject (empty if none match)."""
    explicit_high = entry.get("method") != "seed"
    venue_conf = "high" if explicit_high else "low"

    targets = [t for t in entry["targets"]
               if t["type"] == media and t["id"] == tmdb_id]
    if not targets:
        return []

    if media == MOVIE:
        if not any(t["type"] == MOVIE for t in targets):
            return []
        return [_bangumi_candidate(entry, tmdb_id=tmdb_id, media=MOVIE,
                                   season=None, offset=None,
                                   confidence=venue_conf)]

    # ---- TV: pick targets matching the requested season ------------------
    season_exact = False
    if season is None:
        sel = list(targets)
    else:
        exact = [t for t in targets if t.get("season") == season]
        if exact:
            sel = exact
            season_exact = True
        else:
            loose = [t for t in targets if t.get("season") is None]
            if not loose:
                return []
            sel = loose
    if episode is not None:
        sel = [t for t in sel if _target_covers_episode(t, episode)]
        if not sel:
            return []

    # ---- Episode-level query --------------------------------------------
    if episode is not None:
        hits = []

        # 1) Explicit overrides win over rules (upstream contract).
        for ov in entry.get("overrides") or []:
            for tg in ov.get("targets") or []:
                if tg["type"] != TV or tg["id"] != tmdb_id:
                    continue
                tg_season = tg.get("season")
                if season is not None and tg_season != season:
                    continue
                if tg.get("episode") != episode:
                    continue
                sort = ov.get("sort")
                offset = (episode - sort) if (sort is not None and sort >= 1) else None
                hits.append(_bangumi_candidate(
                    entry, tmdb_id=tmdb_id, media=TV, season=tg_season,
                    offset=offset,
                    episode={"id": ov["episode_id"], "sort": sort},
                    confidence=venue_conf, override=True,
                ))

        # 2) Interval rules: tmdb_episode = episodeStart + sort - start.
        has_season_rules = False
        for rule in entry.get("rules") or []:
            if rule["tmdbId"] != tmdb_id:
                continue
            rs = rule["season"]
            if season is not None and rs != season:
                continue
            has_season_rules = True
            ep_start = rule["episodeStart"]
            ep_end = ep_start + (rule["end"] - rule["start"])
            if not (ep_start <= episode <= ep_end):
                continue
            sort = rule["start"] + (episode - ep_start)
            refs = [eid for (etype, esort, eid) in entry.get("episodes") or []
                    if etype == rule["bangumiType"] and esort == sort]
            # An override (even an empty exclusion) supersedes the rule for
            # that Bangumi episode.
            if any(eid in entry.get("override_ids", set()) for eid in refs):
                continue
            eid = refs[0] if len(refs) == 1 else None
            hits.append(_bangumi_candidate(
                entry, tmdb_id=tmdb_id, media=TV, season=rs,
                offset=ep_start - rule["start"],
                episode={"id": eid, "sort": sort},
                confidence=venue_conf, rule=rule,
            ))

        if hits:
            return _dedupe_candidates(hits)

        has_season_overrides = any(
            tg["type"] == TV and tg["id"] == tmdb_id
            and (season is None or tg.get("season") == season)
            for ov in entry.get("overrides") or []
            for tg in ov.get("targets") or []
        )
        if has_season_rules or has_season_overrides:
            # Subject maps this season but explicitly not this episode.
            return []

        # Season/work-only mapping without any per-episode data: weak.
        # Only keep a season suggestion when the target/rule declared it.
        ts = sel[0].get("season") if season is not None and not season_exact else season
        return [_bangumi_candidate(
            entry, tmdb_id=tmdb_id, media=TV, season=ts, offset=None,
            confidence="low",
        )]

    # ---- Season-level query (episode is None) ---------------------------
    season_rules = [r for r in entry.get("rules") or []
                    if r["tmdbId"] == tmdb_id
                    and (season is None or r["season"] == season)]
    season_overrides = any(
        tg["type"] == TV and tg["id"] == tmdb_id
        and (season is None or tg.get("season") == season)
        for ov in entry.get("overrides") or []
        for tg in ov.get("targets") or []
    )

    known_from_target = season_exact
    if season is None:
        # Resolve tmdb id only: return one candidate per distinct season.
        seasons = set()
        for t in sel:
            if t.get("season") is not None:
                seasons.add(t["season"])
        for r in season_rules:
            seasons.add(r["season"])
        for ov in entry.get("overrides") or []:
            for tg in ov.get("targets") or []:
                if tg["type"] == TV and tg["id"] == tmdb_id and tg.get("season") is not None:
                    seasons.add(tg["season"])
        if len(seasons) > 1:
            cands = []
            for sn in sorted(seasons):
                rules_for = [r for r in season_rules if r["season"] == sn]
                off = _single_rule_offset(rules_for)
                cands.append(_bangumi_candidate(
                    entry, tmdb_id=tmdb_id, media=TV, season=sn,
                    offset=off, confidence=venue_conf,
                ))
            return _dedupe_candidates(cands)
        if len(seasons) == 0:
            return [_bangumi_candidate(
                entry, tmdb_id=tmdb_id, media=TV, season=None, offset=None,
                confidence="low",
            )]
        season = next(iter(seasons))
        known_from_target = True

    off = _single_rule_offset(season_rules)
    if season_rules or season_overrides:
        confidence = venue_conf
    elif known_from_target:
        # Explicit season target but no episode mapping: season-only coverage.
        confidence = "low"
    else:
        confidence = "low"

    cand_season = season if (known_from_target or season_rules or season_overrides) else None
    return [_bangumi_candidate(
        entry, tmdb_id=tmdb_id, media=TV, season=cand_season, offset=off,
        confidence=confidence,
    )]


def _single_rule_offset(rules):
    if len(rules) != 1:
        return None
    r = rules[0]
    return r["episodeStart"] - r["start"]


def _resolve_bangumi(index, tmdb_id, season, episode, media):
    if index is None:
        return {"source": "bangumi_tmdb", "status": UNAVAILABLE,
                "reason": "bangumi_tmdb_unavailable", "candidates": []}
    entries = (index.get("by_tmdb") or {}).get((media, tmdb_id)) or []
    if not entries:
        return {"source": "bangumi_tmdb", "status": UNMAPPED,
                "reason": "no_bangumi_subject", "candidates": []}

    cands = []
    for entry in entries:
        cands.extend(_match_bangumi_entry(entry, tmdb_id, season, episode, media))
    cands = _dedupe_candidates(cands)
    if not cands:
        return {"source": "bangumi_tmdb", "status": UNMAPPED,
                "reason": "no_matching_subject", "candidates": []}
    if len(cands) > 1:
        return {"source": "bangumi_tmdb", "status": AMBIGUOUS,
                "reason": "multiple_bangumi_candidates", "candidates": cands}
    cand = cands[0]
    if cand["confidence"] == "high":
        return {"source": "bangumi_tmdb", "status": OK,
                "reason": "unique_bangumi_match", "candidates": cands}
    return {"source": "bangumi_tmdb", "status": LOW,
            "reason": "season_only_bangumi_match", "candidates": cands}


# ---------------------------------------------------------------------------
# Cross-source merge
# ---------------------------------------------------------------------------

def _cross_source_conflict(fribb_c, bangumi_c, media):
    if not fribb_c or not bangumi_c:
        return None
    for key in ("anidb", "tvdb", "anilist", "mal"):
        fv = fribb_c["ids"].get(key)
        bv = bangumi_c["ids"].get(key)
        if fv is not None and bv is not None and fv != bv:
            return f"id_conflict:{key}"
    fs = fribb_c["season"].get("tmdb")
    bs = bangumi_c["season"].get("tmdb")
    if fs is not None and bs is not None and fs != bs:
        return "season_conflict"
    if media == TV:
        fo = fribb_c["episode_offset"].get("tmdb", 0)
        bo = bangumi_c["episode_offset"].get("tmdb")
        if bo is not None and fo != bo:
            return "offset_conflict"
    return None


def _source_view(src):
    return {
        "status": src["status"],
        "reason": src.get("reason"),
        "candidates": src.get("candidates") or [],
    }


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------

class MetaResolver:
    """Read-only resolver over Fribb and Bangumi-TMDB mapping data."""

    def __init__(self, fribb_path=None, bangumi_path=None):
        self.fribb_path = Path(fribb_path) if fribb_path is not None else default_fribb_path()
        if bangumi_path is not None:
            self.bangumi_path = _normalize_bangumi_path(bangumi_path)
        else:
            self.bangumi_path = default_bangumi_path()

    def resolve(self, tmdb_id, season=None, episode=None, media=TV):
        tid = _positive_id(tmdb_id)
        med = media if media in _MEDIA else None
        season_given = season is not None
        episode_given = episode is not None
        sn = _season_no(season) if season_given else None
        en = _episode_no(episode) if episode_given else None

        invalid = None
        if tid is None:
            invalid = "invalid_tmdb_id"
        elif med is None:
            invalid = "invalid_media"
        elif season_given and sn is None:
            invalid = "invalid_season"
        elif episode_given and en is None:
            invalid = "invalid_episode"

        query = {
            "tmdb_id": tid,
            "media": med or (media if isinstance(media, str) else None),
            "season": sn,
            "episode": en,
        }
        if invalid is not None:
            return self._shell(query, UNMAPPED, invalid, [], {
                "fribb": {"source": "fribb", "status": UNMAPPED,
                          "reason": "invalid_query", "candidates": []},
                "bangumi_tmdb": {"source": "bangumi_tmdb", "status": UNMAPPED,
                                 "reason": "invalid_query", "candidates": []},
            })

        if med == MOVIE:
            sn = None
            en = None
            query["season"] = None
            query["episode"] = None

        fribb_index = load_fribb_map(self.fribb_path)
        bangumi_index = load_bangumi_index(self.bangumi_path)
        fribb_src = _resolve_fribb(fribb_index, tid, sn, en, med)
        bangumi_src = _resolve_bangumi(bangumi_index, tid, sn, en, med)

        sources = {"fribb": fribb_src, "bangumi_tmdb": bangumi_src}
        candidates = _dedupe_candidates(
            list(fribb_src["candidates"]) + list(bangumi_src["candidates"])
        )

        active = [s for s in (fribb_src, bangumi_src)
                  if s["status"] != UNAVAILABLE]
        statuses = [s["status"] for s in active]

        if AMBIGUOUS in statuses:
            src = next(s for s in active if s["status"] == AMBIGUOUS)
            return self._shell(query, AMBIGUOUS, src.get("reason") or "multiple_candidates",
                               candidates, sources)
        if LOW in statuses:
            src = next(s for s in active if s["status"] == LOW)
            return self._shell(query, LOW, src.get("reason") or "low_confidence_match",
                               candidates, sources)

        ok_sources = [s for s in active if s["status"] == OK]
        if not ok_sources:
            first = active[0] if active else None
            reason = (first or {}).get("reason") or "no_mapping"
            return self._shell(query, UNMAPPED, reason, candidates, sources)

        fribb_c = fribb_src["candidates"][0] if fribb_src["status"] == OK else None
        bangumi_c = bangumi_src["candidates"][0] if bangumi_src["status"] == OK else None
        conflict = _cross_source_conflict(fribb_c, bangumi_c, med)
        if conflict:
            return self._shell(query, AMBIGUOUS, conflict, candidates, sources)

        reason = "sources_agree" if (fribb_c and bangumi_c) else "unique_match"
        result = self._shell(query, OK, reason, candidates, sources)
        self._fill_suggestion(result, fribb_c, bangumi_c, med, sn, en)
        return result

    @staticmethod
    def _shell(query, status, reason, candidates, sources):
        return {
            "ok": status == OK,
            "status": status,
            "reason": reason,
            "ambiguous": status == AMBIGUOUS,
            "query": query,
            "ids": {},
            "season": None,
            "episode_offset": None,
            "episode_offsets": None,
            "source_episode": None,
            "bangumi_subject": None,
            "bangumi_episode": None,
            "candidates": candidates,
            "sources": {
                "fribb": _source_view(sources["fribb"]),
                "bangumi_tmdb": _source_view(sources["bangumi_tmdb"]),
            },
        }

    @staticmethod
    def _fill_suggestion(result, fribb_c, bangumi_c, media, season, episode):
        ids = {}
        season_map = {}
        offsets = {}
        for cand in (fribb_c, bangumi_c):
            if not cand:
                continue
            for key, value in cand["ids"].items():
                if value is not None:
                    ids[key] = value
            for key, value in cand["season"].items():
                if value is not None:
                    season_map[key] = value
            for key, value in cand["episode_offset"].items():
                if value is not None:
                    offsets[key] = value

        if media == TV and season is not None:
            season_map.setdefault("tmdb", season)
        if media == MOVIE:
            season_map = {}
            offsets = {}

        result["ids"] = ids
        result["season"] = season_map or None
        if offsets:
            result["episode_offsets"] = offsets
            result["episode_offset"] = offsets.get("tmdb")
        else:
            result["episode_offset"] = None

        bangumi_episode = None
        if bangumi_c:
            result["bangumi_subject"] = bangumi_c["ids"].get("bangumi")
            ep = bangumi_c.get("episode")
            if ep:
                bangumi_episode = {"id": ep.get("id"), "sort": ep.get("sort")}
                result["bangumi_episode"] = bangumi_episode

        if media == TV and episode is not None:
            if bangumi_episode and bangumi_episode.get("sort") is not None:
                result["source_episode"] = bangumi_episode["sort"]
            elif result["episode_offset"] is not None:
                value = episode - result["episode_offset"]
                if value >= 1:
                    result["source_episode"] = value

    # Convenience per-source entry points for diagnostics/tests.
    def resolve_fribb(self, tmdb_id, season=None, episode=None, media=TV):
        tid = _positive_id(tmdb_id)
        med = media if media in _MEDIA else None
        sn = _season_no(season) if season is not None else None
        en = _episode_no(episode) if episode is not None else None
        if tid is None or med is None:
            return {"source": "fribb", "status": UNMAPPED,
                    "reason": "invalid_query", "candidates": []}
        if med == MOVIE:
            sn = en = None
        return _resolve_fribb(load_fribb_map(self.fribb_path), tid, sn, en, med)

    def resolve_bangumi(self, tmdb_id, season=None, episode=None, media=TV):
        tid = _positive_id(tmdb_id)
        med = media if media in _MEDIA else None
        sn = _season_no(season) if season is not None else None
        en = _episode_no(episode) if episode is not None else None
        if tid is None or med is None:
            return {"source": "bangumi_tmdb", "status": UNMAPPED,
                    "reason": "invalid_query", "candidates": []}
        if med == MOVIE:
            sn = en = None
        return _resolve_bangumi(load_bangumi_index(self.bangumi_path),
                                tid, sn, en, med)


def _default_resolver(fribb_path=None, bangumi_path=None) -> MetaResolver:
    key = (str(fribb_path) if fribb_path is not None else None,
           str(bangumi_path) if bangumi_path is not None else None)
    cached = _RESOLVER_CACHE.get(key)
    if cached is not None:
        return cached
    resolver = MetaResolver(fribb_path=fribb_path, bangumi_path=bangumi_path)
    _RESOLVER_CACHE[key] = resolver
    return resolver


def resolve(tmdb_id, season=None, episode=None, media=TV, *,
            fribb_path=None, bangumi_path=None):
    """Resolve a TMDB id/season/episode against the local external mappings.

    Returns a JSON-serialisable dict; only act on it when ``status == "ok"``.
    """
    return _default_resolver(fribb_path, bangumi_path).resolve(
        tmdb_id, season=season, episode=episode, media=media
    )
