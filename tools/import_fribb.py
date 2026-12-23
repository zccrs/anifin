#!/usr/bin/env python3
"""Project Fribb/anime-lists into a compact cross-site lookup index.

Upstream: https://github.com/Fribb/anime-lists (see its LICENSE/NOTICE for
attribution terms for the merged data sources).  ``anime-list-full.json`` is
a flat JSON array of ~40k records mixing TV, OVA, specials and movies.  Only
records carrying a TMDB id can be matched against our catalog, so the index
is keyed by TMDB id in two separate namespaces (``tv`` / ``movie``; numeric
ids overlap between the two upstream).  Each row keeps only matching fields:

    type, anidb_id, anilist_id, mal_id, tvdb_id, themoviedb_id,
    season{tvdb,tmdb}, episode_offset{tvdb,tmdb}

Notes / limitations:
- Rows with only anidb/anilist/mal/tvdb ids (no TMDB id) are skipped.
- Zero episode offsets are omitted (callers default to 0); season 0
  (specials) is kept because it changes episode numbering.
- Several Fribb rows can share one TMDB id (e.g. the main series plus its
  specials).  ``match_season()`` picks the row whose ``season.tmdb`` equals
  the catalog season; ambiguity is deterministic (TV first, then lowest
  anidb id) and reported separately by ``catalog_stats()``.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
DEFAULT_SOURCE = Path(tempfile.gettempdir()) / "fribb" / "anime-list-full.json"
DEFAULT_OUT = ROOT / "builtin_meta" / "fribb_map.json"
DEFAULT_CATALOG = ROOT / "builtin_meta" / "catalog.json.gz"
SCHEMA = "fribb_map.v1"

ID_FIELDS = ("anidb_id", "anilist_id", "mal_id", "tvdb_id")
_BIG = 10**9


# ---------------------------------------------------------------------------
# Normalization / projection
# ---------------------------------------------------------------------------

def as_id(value) -> int | None:
    """Normalize a positive site id (int or digit string), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def as_season(value) -> int | None:
    """Normalize a season number (>= 0); season 0 means specials."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s)
    return None


def as_offset(value) -> int | None:
    """Normalize a non-zero episode offset; 0/None collapses to None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value != 0 else None
    if isinstance(value, str):
        s = value.strip()
        if s.lstrip("+-").isdigit():
            n = int(s)
            return n if n != 0 else None
    return None


def _season_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in ("tvdb", "tmdb"):
        n = as_season(value.get(key))
        if n is not None:
            out[key] = n
    return out


def _offset_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in ("tvdb", "tmdb"):
        n = as_offset(value.get(key))
        if n is not None:
            out[key] = n
    return out


def tmdb_targets(record: dict) -> list[tuple[str, int]]:
    """Return ``[(media, tmdb_id)]`` for a Fribb record (tv first, movie list)."""
    tm = record.get("themoviedb_id")
    if not isinstance(tm, dict):
        return []
    out = []
    tv = as_id(tm.get("tv"))
    if tv is not None:
        out.append(("tv", tv))
    movies = tm.get("movie")
    if not isinstance(movies, (list, tuple)):
        movies = [movies]
    seen = set()
    for m in movies:
        mid = as_id(m)
        if mid is not None and mid not in seen:
            seen.add(mid)
            out.append(("movie", mid))
    return out


def project_entry(record: dict, tmdb_id: int) -> dict:
    """Project one Fribb record to the compact row stored under ``tmdb_id``."""
    row: dict = {}
    typ = record.get("type")
    if isinstance(typ, str) and typ.strip():
        row["type"] = typ.strip()
    for key in ID_FIELDS:
        n = as_id(record.get(key))
        if n is not None:
            row[key] = n
    if tmdb_id is not None:
        row["themoviedb_id"] = int(tmdb_id)
    season = _season_map(record.get("season"))
    if season:
        row["season"] = season
    offset = _offset_map(record.get("episode_offset"))
    if offset:
        row["episode_offset"] = offset
    return row


def _row_sort_key(row: dict):
    season = row.get("season") or {}
    return (
        season.get("tmdb") if isinstance(season.get("tmdb"), int) else -1,
        season.get("tvdb") if isinstance(season.get("tvdb"), int) else -1,
        0 if row.get("type") == "TV" else 1,
        row.get("anidb_id") or _BIG,
        row.get("anilist_id") or _BIG,
        row.get("tvdb_id") or _BIG,
        json.dumps(row, sort_keys=True, ensure_ascii=False),
    )


def _match_key(row: dict):
    """Deterministic preference when several rows match the same season.

    The base entry (offset 0) wins over split-cour/part entries that start
    later in the same TMDB season; TV entries win over specials/OVAs.
    """
    off = row.get("episode_offset") or {}
    t_off = abs(int(off.get("tmdb") or 0))
    return (
        0 if t_off == 0 else 1,
        0 if row.get("type") == "TV" else 1,
        t_off,
        row.get("anidb_id") or _BIG,
        row.get("anilist_id") or _BIG,
        row.get("tvdb_id") or _BIG,
        json.dumps(row, sort_keys=True, ensure_ascii=False),
    )


def _sorted_bucket(bucket: dict) -> dict:
    def key(k: str):
        return (0, int(k)) if k.isdigit() else (1, k)

    return {k: bucket[k] for k in sorted(bucket, key=key)}


def build(records, meta: dict | None = None) -> dict:
    """Build the compact index from Fribb records."""
    if isinstance(records, dict) and isinstance(records.get("anime"), list):
        records = records["anime"]
    if not isinstance(records, list):
        raise TypeError("Fribb source must be a JSON array of records")

    tv: dict[str, list] = {}
    movie: dict[str, list] = {}
    rows = skipped = duplicates = stored = 0
    seen = {"tv": set(), "movie": set()}
    for record in records:
        if not isinstance(record, dict):
            skipped += 1
            continue
        targets = tmdb_targets(record)
        if not targets:
            skipped += 1
            continue
        rows += 1
        for media, tid in targets:
            row = project_entry(record, tid)
            key = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            if key in seen[media]:
                duplicates += 1
                continue
            seen[media].add(key)
            bucket = tv if media == "tv" else movie
            bucket.setdefault(str(tid), []).append(row)
            stored += 1

    for bucket in (tv, movie):
        for lst in bucket.values():
            lst.sort(key=_row_sort_key)

    meta_out: dict = {"schema": SCHEMA}
    if meta:
        meta_out.update(meta)
    meta_out.update({
        "upstream_rows": len(records),
        "rows": rows,
        "stored_rows": stored,
        "skipped_no_tmdb": skipped,
        "duplicates_removed": duplicates,
        "tv_ids": len(tv),
        "movie_ids": len(movie),
    })
    return {"meta": meta_out, "tv": _sorted_bucket(tv), "movie": _sorted_bucket(movie)}


# ---------------------------------------------------------------------------
# Lookup / matching
# ---------------------------------------------------------------------------

def lookup(index: dict, tmdb_id, media: str = "tv") -> list[dict]:
    """Rows for one TMDB id in the ``tv`` or ``movie`` namespace."""
    tid = as_id(tmdb_id)
    if tid is None:
        return []
    bucket = index.get(media) or {}
    return list(bucket.get(str(tid)) or [])


def episode_offset(row: dict | None, source: str = "tmdb") -> int:
    """Episode offset for ``source`` (``tmdb``/``tvdb``); default 0."""
    if not row:
        return 0
    off = row.get("episode_offset") or {}
    try:
        return int(off.get(source) or 0)
    except (TypeError, ValueError):
        return 0


def season_candidates(rows: list[dict], season_no) -> list[dict]:
    """Rows matching a catalog season number.

    Exact ``season.tmdb == season_no`` matches win.  When no row declares a
    tmdb season and only a single row exists for the TMDB id, that row is
    used as a season-agnostic fallback.  Everything else is unmatched.
    """
    sn = as_season(season_no)
    if sn is None:
        return []
    exact = [r for r in rows if (r.get("season") or {}).get("tmdb") == sn]
    if exact:
        return exact
    if len(rows) == 1 and "tmdb" not in (rows[0].get("season") or {}):
        return list(rows)
    return []


def match_season(rows: list[dict], season_no) -> dict | None:
    """Pick the best row for a season, or None."""
    cands = season_candidates(rows, season_no)
    if not cands:
        return None
    return min(cands, key=_match_key)


def _sorted_counts(counts: dict) -> dict:
    def key(k: str):
        return (0, int(k)) if k.isdigit() else (1, k)

    return {k: counts[k] for k in sorted(counts, key=key)}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def offset_stats(index: dict) -> dict:
    """Episode-offset coverage of the projected index.

    ``multi_season_offset_rows`` counts rows with a non-zero TMDB offset on
    TMDB season >= 2 (later-season / cross-season numbering); season-0
    specials offsets are counted separately.
    """
    rows_with_tmdb_offset = rows_with_tvdb_offset = rows_with_any_offset = 0
    multi_season_offset_rows = season_0_offset_rows = 0
    by_tmdb_season: dict[str, int] = {}
    by_tvdb_season: dict[str, int] = {}
    series_offset_seasons: dict[str, set] = {}
    for media in ("tv", "movie"):
        for tid, rows in (index.get(media) or {}).items():
            for row in rows:
                off = row.get("episode_offset") or {}
                season = row.get("season") or {}
                t_off = int(off.get("tmdb") or 0)
                v_off = int(off.get("tvdb") or 0)
                if t_off:
                    rows_with_tmdb_offset += 1
                    sn = season.get("tmdb")
                    key = str(sn) if sn is not None else "unknown"
                    by_tmdb_season[key] = by_tmdb_season.get(key, 0) + 1
                    if isinstance(sn, int) and sn >= 2:
                        multi_season_offset_rows += 1
                    if sn == 0:
                        season_0_offset_rows += 1
                    if media == "tv":
                        series_offset_seasons.setdefault(tid, set()).add(sn)
                if v_off:
                    rows_with_tvdb_offset += 1
                    sn = season.get("tvdb")
                    key = str(sn) if sn is not None else "unknown"
                    by_tvdb_season[key] = by_tvdb_season.get(key, 0) + 1
                if t_off or v_off:
                    rows_with_any_offset += 1
    return {
        "rows_with_tmdb_offset": rows_with_tmdb_offset,
        "rows_with_tvdb_offset": rows_with_tvdb_offset,
        "rows_with_any_offset": rows_with_any_offset,
        "multi_season_offset_rows": multi_season_offset_rows,
        "season_0_tmdb_offset_rows": season_0_offset_rows,
        "tv_series_with_multi_season_offsets": sum(
            1 for seasons in series_offset_seasons.values() if len(seasons) >= 2
        ),
        "by_tmdb_season": _sorted_counts(by_tmdb_season),
        "by_tvdb_season": _sorted_counts(by_tvdb_season),
    }


def catalog_stats(index: dict, catalog: dict) -> dict:
    """Match the projected index against catalog works by TMDB id + season."""
    works = (catalog or {}).get("works") or []
    tv_bucket = index.get("tv") or {}
    movie_bucket = index.get("movie") or {}
    stats = {
        "works_total": len(works),
        "works_with_tmdb": 0,
        "tmdb_matched_works": 0,
        "tmdb_matched_tv": 0,
        "tmdb_matched_movie": 0,
        "tmdb_unmatched_works": 0,
        "seasons_total": 0,
        "seasons_matched_exact_unique": 0,
        "seasons_matched_ambiguous": 0,
        "seasons_matched_fallback": 0,
        "seasons_unmatched": 0,
        "seasons_matched_rows_total": 0,
        "seasons_with_tmdb_offset": 0,
        "seasons_with_tvdb_offset": 0,
        "works_with_tmdb_offset": 0,
    }
    for work in works:
        if not isinstance(work, dict):
            continue
        tid = as_id(work.get("tmdb"))
        rows: list[dict] = []
        in_tv = in_movie = False
        if tid is not None:
            stats["works_with_tmdb"] += 1
            key = str(tid)
            if key in tv_bucket:
                in_tv = True
                rows = tv_bucket[key]
            if key in movie_bucket:
                in_movie = True
                if not rows:
                    rows = movie_bucket[key]
        if in_tv:
            stats["tmdb_matched_tv"] += 1
        if in_movie:
            stats["tmdb_matched_movie"] += 1
        if in_tv or in_movie:
            stats["tmdb_matched_works"] += 1
        else:
            stats["tmdb_unmatched_works"] += 1

        work_has_offset = False
        for season in work.get("seasons") or []:
            stats["seasons_total"] += 1
            sn = as_season(season.get("season"))
            cands = season_candidates(rows, sn) if rows else []
            if not cands:
                stats["seasons_unmatched"] += 1
                continue
            if len(cands) == 1:
                if (cands[0].get("season") or {}).get("tmdb") == sn:
                    stats["seasons_matched_exact_unique"] += 1
                else:
                    stats["seasons_matched_fallback"] += 1
            else:
                stats["seasons_matched_ambiguous"] += 1
            stats["seasons_matched_rows_total"] += len(cands)
            # A catalog season can span several Fribb rows (split cours);
            # count the season when any candidate carries an offset.
            if any(episode_offset(c, "tmdb") for c in cands):
                stats["seasons_with_tmdb_offset"] += 1
                work_has_offset = True
            if any(episode_offset(c, "tvdb") for c in cands):
                stats["seasons_with_tvdb_offset"] += 1
        if work_has_offset:
            stats["works_with_tmdb_offset"] += 1
    return stats


def build_report(index: dict, catalog: dict | None = None) -> dict:
    report = {"index": dict(index.get("meta") or {}), "offset": offset_stats(index)}
    if catalog is not None:
        report["catalog"] = catalog_stats(index, catalog)
    return report


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_source(path: Path, url: str = SOURCE_URL, refresh: bool = False) -> Path:
    """Download the Fribb list to ``path`` unless a local copy already exists."""
    path = Path(path)
    if path.is_file() and path.stat().st_size > 0 and not refresh:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    req = urllib.request.Request(url, headers={"User-Agent": "anifin-import-fribb/1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(path)
    return path


def load_records(path: Path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("anime"), list):
        return data["anime"]
    if not isinstance(data, list):
        raise ValueError(f"unexpected Fribb JSON shape in {path}: {type(data).__name__}")
    return data


def load_catalog(path: Path):
    path = Path(path)
    if not path.is_file():
        return None
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_index(index: dict, out: Path) -> Path:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(
        json.dumps(index, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    tmp.replace(out)
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Project Fribb/anime-lists into builtin_meta/fribb_map.json"
    )
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                    help=f"local anime-list-full.json (downloaded if missing; default {DEFAULT_SOURCE})")
    ap.add_argument("--url", default=SOURCE_URL, help="download URL for the Fribb list")
    ap.add_argument("--refresh", action="store_true", help="re-download even if --source exists")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="projected index output path")
    ap.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG,
                    help="catalog.json.gz used for the TMDB match report")
    ap.add_argument("--apply", action="store_true", help="write the projected index to --out")
    ap.add_argument("--report", action="store_true",
                    help="print the full JSON report (index, offsets, catalog match counts)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    src = ensure_source(args.source, args.url, args.refresh)
    records = load_records(src)
    meta = {
        "source": "Fribb/anime-lists",
        "source_url": args.url,
        "license": "upstream licenses (see builtin_meta/NOTICE.md)",
        "source_sha256": sha256_file(src),
        "source_bytes": src.stat().st_size,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    index = build(records, meta)
    catalog = load_catalog(args.catalog)
    report = build_report(index, catalog)

    if args.apply:
        write_index(index, args.out)
        print(f"wrote {index['meta']['stored_rows']} rows -> {args.out}", file=sys.stderr)

    if args.report:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        summary = {
            "rows": index["meta"]["rows"],
            "stored_rows": index["meta"]["stored_rows"],
            "tv_ids": index["meta"]["tv_ids"],
            "movie_ids": index["meta"]["movie_ids"],
            "rows_with_tmdb_offset": report["offset"]["rows_with_tmdb_offset"],
            "multi_season_offset_rows": report["offset"]["multi_season_offset_rows"],
            "applied": bool(args.apply),
        }
        if catalog is not None:
            summary["tmdb_matched_works"] = report["catalog"]["tmdb_matched_works"]
            summary["seasons_total"] = report["catalog"]["seasons_total"]
        if args.apply:
            summary["out"] = str(args.out)
        print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
