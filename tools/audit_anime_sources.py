#!/usr/bin/env python3
"""Read-only audit of per-episode anime ``.sources.json`` coverage.

By default this checks only the local files and whether each candidate has a
usable locator. ``--check-links`` additionally probes torrent URLs (magnet and
infohash candidates are validated locally). A remote URL is called invalid
only for an explicit 404/410; transient, blocked, or unsupported responses are
reported as unknown so they are not mistaken for expired releases.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import re
import ssl
import urllib.error
import urllib.request
from pathlib import Path

REASON_ORDER = ("无来源", "来源失效", "文件缺失", "解析失败")
EP_RE = re.compile(r"(?i)S(\d{1,2})E(\d{1,3})")
HASH_RE = re.compile(r"(?i)^[0-9a-f]{40}$")


def _anime(work: dict) -> bool:
    return (str(work.get("library") or work.get("cat") or "") in ("动漫", "动画")
            or str(work.get("path") or "").startswith(("动漫/", "动画/")))


def _episode_key(obj: dict, name: str = ""):
    try:
        season = int(obj.get("season") or 0)
        episode = int(obj.get("episode") or obj.get("ep") or 0)
    except (TypeError, ValueError):
        season = episode = 0
    m = EP_RE.search(name)
    if (season < 1 or episode < 1) and m:
        season, episode = int(m.group(1)), int(m.group(2))
    return (season, episode) if season > 0 and episode > 0 else None


def _candidate_locator(candidate: dict) -> tuple[str, str]:
    """Return (kind, value) for a candidate with a locally usable locator."""
    magnet = str(candidate.get("magnet") or "").strip()
    if magnet.lower().startswith("magnet:?xt=urn:btih:"):
        return "magnet", magnet
    infohash = str(candidate.get("infohash") or "").strip()
    if HASH_RE.fullmatch(infohash):
        return "infohash", infohash
    url = str(candidate.get("torrent_url") or "").strip()
    if url.lower().startswith(("http://", "https://")):
        return "url", url
    return "", ""


def _probe_url(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "anifin-source-audit/1"})
    try:
        context = ssl.create_default_context()
        if not context.cert_store_stats().get("x509_ca"):
            candidates = [ssl.get_default_verify_paths().cafile,
                          "/etc/ssl/certs/ca-certificates.crt"]
            cafile = next((p for p in candidates if p and Path(p).is_file()), None)
            if cafile:
                context = ssl.create_default_context(cafile=cafile)
        with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
            return "valid" if response.status < 400 else "unknown"
    except urllib.error.HTTPError as exc:
        return "invalid" if exc.code in (404, 410) else "unknown"
    except (OSError, ValueError):
        return "unknown"


def audit(meta_root: str | Path, catalog_path: str | Path | None = None,
          check_links: bool = False, timeout: float = 8.0, workers: int = 12) -> dict:
    root = Path(meta_root)
    cp = Path(catalog_path) if catalog_path else root / "catalog.json.gz"
    with gzip.open(cp, "rt", encoding="utf-8") as f:
        catalog = json.load(f)
    works = [w for w in catalog.get("works", []) if isinstance(w, dict) and _anime(w)]

    # Index all parseable sidecars once. Keep malformed files separately so a
    # malformed sidecar can be attributed from its filename when possible.
    sidecars: dict[str, dict[tuple[int, int], list[Path]]] = {}
    malformed: dict[str, dict[tuple[int, int], list[Path]]] = {}
    for work in works:
        wid = str(work.get("id") or "")
        wd = root / str(work.get("path") or "")
        sidecars[wid], malformed[wid] = {}, {}
        if not wd.is_dir():
            continue
        for path in wd.rglob("*.sources.json"):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("sidecar root is not an object")
                key = _episode_key(obj, path.name)
                if key:
                    sidecars[wid].setdefault(key, []).append(path)
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                key = _episode_key({}, path.name)
                if key:
                    malformed[wid].setdefault(key, []).append(path)

    rows = []
    url_set = set()
    for work in works:
        wid, title = str(work.get("id") or ""), str(work.get("title") or "")
        for season_row in work.get("seasons") or []:
            try:
                season = int(season_row.get("season") or 1)
            except (TypeError, ValueError):
                continue
            for ep_row in season_row.get("episodes") or []:
                try:
                    ep = int(ep_row.get("ep") or ep_row.get("episode") or 0)
                except (TypeError, ValueError):
                    continue
                if ep < 1:
                    continue
                key = (season, ep)
                files = sidecars.get(wid, {}).get(key, [])
                bad_files = malformed.get(wid, {}).get(key, [])
                row = {"work_id": wid, "title": title, "path": str(work.get("path") or ""),
                       "season": season, "episode": ep, "sidecars": [str(p) for p in files + bad_files]}
                if not files:
                    row["reason"] = "解析失败" if bad_files else "文件缺失"
                    rows.append(row)
                    continue
                candidates = []
                parse_error = False
                for path in files:
                    try:
                        obj = json.loads(path.read_text(encoding="utf-8"))
                        srcs = obj.get("sources")
                        if not isinstance(srcs, list):
                            raise ValueError("sources is not a list")
                        candidates.extend(x for x in srcs if isinstance(x, dict))
                    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                        bad_files.append(path)
                        parse_error = True
                if not candidates:
                    row["reason"] = "解析失败" if parse_error else "无来源"
                    rows.append(row)
                    continue
                locators = [_candidate_locator(c) for c in candidates]
                urls = [v for kind, v in locators if kind == "url"]
                if not any(kind for kind, _ in locators):
                    row["reason"] = "来源失效"
                    row["candidate_count"] = len(candidates)
                    rows.append(row)
                    continue
                url_set.update(urls)
                row["candidate_count"] = len(candidates)
                row["urls"] = urls
                row["reason"] = "有效候选"
                rows.append(row)

    url_state = {}
    if check_links and url_set:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            jobs = {pool.submit(_probe_url, url, timeout): url for url in sorted(url_set)}
            for future in concurrent.futures.as_completed(jobs):
                url_state[jobs[future]] = future.result()
        for row in rows:
            if row.get("reason") != "有效候选":
                continue
            states = [url_state.get(u, "unknown") for u in row["urls"]]
            # Local magnet/infohash candidates are not affected by URL results.
            wid = row["work_id"]
            key = (row["season"], row["episode"])
            has_local_locator = False
            for path in sidecars.get(wid, {}).get(key, []):
                try:
                    obj = json.loads(path.read_text(encoding="utf-8"))
                    has_local_locator |= any(_candidate_locator(c)[0] in ("magnet", "infohash")
                                             for c in obj.get("sources") or [] if isinstance(c, dict))
                except (OSError, ValueError):
                    pass
            if not has_local_locator and states and all(s == "invalid" for s in states):
                row["reason"] = "来源失效"
            elif not has_local_locator and states and all(s == "unknown" for s in states):
                row["reason"] = "来源待确认"

    reason_counts = {reason: sum(r.get("reason") == reason for r in rows) for reason in REASON_ORDER}
    problem_rows = [r for r in rows if r.get("reason") in REASON_ORDER]
    per_work = {}
    for work in works:
        wid = str(work.get("id") or "")
        subset = [r for r in rows if r["work_id"] == wid]
        problems = [r for r in subset if r.get("reason") in REASON_ORDER]
        if problems:
            per_work[wid] = {"title": str(work.get("title") or ""), "path": str(work.get("path") or ""),
                             "episodes": len(subset), "missing": len(problems),
                             "reasons": {x: sum(r.get("reason") == x for r in problems) for x in REASON_ORDER}}
    return {"meta_root": str(root), "works": len(works), "episodes": len(rows),
            "missing": len(problem_rows), "reason_counts": reason_counts,
            "works_with_missing": len(per_work), "work_details": per_work,
            "episodes_detail": problem_rows, "link_check": bool(check_links),
            "url_states": url_state}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    parser.add_argument("--catalog", type=Path, help="defaults to <meta-root>/catalog.json.gz")
    parser.add_argument("--check-links", action="store_true", help="probe HTTP torrent URLs (read-only)")
    parser.add_argument("--timeout", type=float, default=8.0)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--json", action="store_true", help="print full JSON report")
    parser.add_argument("--out", type=Path, help="write full report JSON to this path")
    args = parser.parse_args()
    report = audit(args.meta_root, args.catalog, args.check_links, args.timeout, args.workers)
    if args.out:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"works={report['works']} episodes={report['episodes']} missing={report['missing']} "
              f"works_with_missing={report['works_with_missing']}")
        print("reasons=" + ", ".join(f"{k}={v}" for k, v in report["reason_counts"].items()))
        if report["url_states"]:
            print("url_states=" + json.dumps({s: list(report["url_states"].values()).count(s)
                                                  for s in sorted(set(report["url_states"].values()))}, ensure_ascii=False))
        for row in report["work_details"].values():
            print(f"{row['title']} ({row['path']}): missing={row['missing']}/{row['episodes']} "
                  + ", ".join(f"{k}={v}" for k, v in row["reasons"].items() if v))


if __name__ == "__main__":
    main()
