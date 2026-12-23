#!/usr/bin/env python3
"""校验「按季号唯一」的 Bangumi 候选并写入 curated 映射（默认只读）。

背景：`builtin_meta/automation/subject_map.py` 的兜底映射要求同一 TMDB id 只对应
唯一 Bangumi subject，导致「同一 TMDB 剧集下有多个 Bangumi 条目（每季一条）」的
作品全部无法映射。直接按 catalog 季号过滤虽然能唯一化，但实测仍有约四分之一是
「同名不同季/不同年份」的误配（例：2025 年的《画江湖之不良人》被匹到 2014 年第一季）。

因此本工具只在**多重证据同时成立**时才接受候选，并写入
`automation/bangumi-state.json`（curated 映射，优先级最高），不做任何自动放宽逻辑：

1. catalog 季号与 Bangumi 目标季号严格相等，且过滤后只剩一个 subject；
2. Bangumi subject 的播出年份与作品年份相差不超过 1 年；
3. 标题规范化后互相包含，或相似度不低于阈值；
4. 集数不出现数量级矛盾（相差不超过 2 倍且不超过 10 集）。

默认 dry-run，仅打印判定；`--apply` 才写入 state（跳过已被其他作品占用的 subject）。
"""
from __future__ import annotations

import argparse
import difflib
import gzip
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from xml.etree import ElementTree as ET

UA = "AnifinMetadataValidate/1.0 (+https://github.com/zccrs/anifin-meta)"
API = "https://api.bgm.tv"
STATE_REL = "automation/bangumi-state.json"

_SEASON_WORDS = re.compile(
    r"(第\s*[0-9一二三四五六七八九十百]+\s*[季期部]|season\s*\d+|the\s*final\s*season"
    r"|\d+(?:st|nd|rd|th)\s*season|第\s*[0-9一二三四五六七八九十]+\s*クール)", re.I)
_PUNCT = re.compile(r"[\s\u3000·・:：\-—–_~!！?？,，.。'\"“”‘’()（）\[\]【】<>《》/\\|+&@#*]+")


def normalize_title(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    text = _SEASON_WORDS.sub(" ", text)
    return _PUNCT.sub("", text)


def title_ratio(a: str, b: str) -> float:
    a, b = normalize_title(a), normalize_title(b)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def load_catalog(root: Path):
    return json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))


def load_index(root: Path):
    """bangumi_tmdb.json 反向索引：{(type, tmdb_id): {(bangumi_id, season)}}"""
    path = root / "bangumi_tmdb.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    reverse: dict = {}
    if not isinstance(data, dict):
        return reverse
    for bid, row in data.items():
        if not str(bid).isdigit() or not isinstance(row, dict):
            continue
        for target in row.get("targets") or []:
            if not isinstance(target, dict):
                continue
            media, tid = target.get("type"), target.get("id")
            if media not in ("tv", "movie") or tid is None:
                continue
            season = target.get("season")
            if isinstance(season, bool):
                continue
            try:
                season = int(season) if season is not None else None
            except (TypeError, ValueError):
                season = None
            reverse.setdefault((media, str(tid)), set()).add((str(bid), season))
    return reverse


def work_tmdb(work: dict, tmdb_ids: dict) -> str:
    tmdb = work.get("tmdb")
    if not tmdb:
        row = tmdb_ids.get(work.get("id")) if isinstance(tmdb_ids, dict) else None
        if isinstance(row, dict):
            tmdb = row.get("tmdb")
    tmdb = str(tmdb or "").strip()
    return tmdb if tmdb.isdigit() else ""


def _claimed(root: Path, catalog: dict):
    """(已映射的作品 id 集合, 已被占用的 subject id 集合)。

    subject 既可能被 state 里的 curated 映射占用，也可能被 tvshow.nfo 里的
    bangumiid 占用；两种都算「已占用」，否则候选里会出现「接受但写不进去」的
    幽灵结果（同一 subject 已被兄弟作品拿走，apply() 只能跳过）。
    """
    mapped = set()
    claimed = set()
    state_path = root / STATE_REL
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        for sid, row in (state.get("subjects") or {}).items():
            if str(sid).isdigit() and isinstance(row, dict) and row.get("work_id"):
                mapped.add(row["work_id"])
                claimed.add(str(sid))
    for work in catalog.get("works") or []:
        nfo = root / work["path"] / "tvshow.nfo"
        try:
            node = ET.parse(nfo).getroot()
        except (OSError, ET.ParseError):
            continue
        sid = (node.findtext("bangumiid") or "").strip()
        if not sid:
            sid = next(((n.text or "").strip() for n in node.findall("uniqueid")
                        if (n.get("type") or "").lower() == "bangumi"), "")
        if sid.isdigit():
            mapped.add(work["id"])
            claimed.add(sid)
    return mapped, claimed


def curated_ids(root: Path, catalog: dict) -> set:
    """已有 curated 映射的作品（state 或 tvshow.nfo 里的 bangumiid）。"""
    return _claimed(root, catalog)[0]


def candidates(root: Path, catalog: dict, reverse: dict, tmdb_ids: dict):
    """单季、未映射、按季号过滤后只剩唯一 subject 的作品候选。

    已被其他作品占用的 subject 不再作为候选（apply() 会跳过它们）。
    """
    mapped, claimed = _claimed(root, catalog)
    out = []
    for work in catalog.get("works") or []:
        if work.get("id") in mapped:
            continue
        seasons = [s for s in (work.get("seasons") or []) if isinstance(s, dict)]
        if len(seasons) != 1:
            continue
        try:
            season = int(seasons[0].get("season"))
        except (TypeError, ValueError):
            continue
        tid = work_tmdb(work, tmdb_ids)
        if not tid:
            continue
        pool = reverse.get(("tv", tid), set()) | reverse.get(("movie", tid), set())
        exact = {bid for bid, s in pool if s == season}
        if len(exact) != 1:
            continue
        sid = next(iter(exact))
        if str(sid) in claimed:
            continue
        out.append((work, sid))
    out.sort(key=lambda item: (str(item[0].get("year") or ""), item[0]["id"]))
    return out


def fetch_subject(sid: str, cache_dir: Path, timeout: float = 25.0):
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{sid}.json"
    if cached.is_file():
        try:
            return json.loads(cached.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    req = urllib.request.Request(f"{API}/v0/subjects/{sid}",
                                 headers={"User-Agent": UA, "Accept": "*/*"})
    data = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read(4 * 1024 * 1024))
            break
        except (TimeoutError, urllib.error.URLError, OSError):
            if attempt:
                raise
            time.sleep(1.0)
    cached.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def subject_year(subject: dict):
    date = str(subject.get("date") or "")
    return int(date[:4]) if date[:4].isdigit() else None


def judge(work: dict, subject: dict, min_ratio: float = 0.6):
    """返回 (accepted, reason)。reason 为 reject 原因或 'ok'。"""
    wyear = str(work.get("year") or "").strip()
    byear = subject_year(subject)
    if not byear:
        return False, "no_date"
    if wyear.isdigit() and abs(int(wyear) - byear) > 1:
        return False, f"year({wyear}!={byear})"
    names = [subject.get("name_cn"), subject.get("name")]
    ratio = max([title_ratio(work.get("title") or "", n) for n in names if n] or [0.0])
    if ratio < min_ratio:
        return False, f"title({ratio:.2f})"
    weps = work.get("episodes")
    beps = subject.get("eps")
    if isinstance(weps, int) and isinstance(beps, int) and weps > 0 and beps > 0:
        if abs(weps - beps) > 10 and max(weps, beps) > 2 * min(weps, beps):
            return False, f"eps({weps}!={beps})"
    return True, "ok"


def plan(root: Path, cache_dir: Path, limit: int = 0, min_ratio: float = 0.6,
         fetch=None):
    catalog = load_catalog(root)
    reverse = load_index(root)
    tmdb_path = root / "tmdb_ids.json"
    tmdb_ids = {}
    if tmdb_path.is_file():
        try:
            tmdb_ids = json.loads(tmdb_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tmdb_ids = {}
    fetch = fetch or (lambda sid: fetch_subject(sid, cache_dir))
    cands = candidates(root, catalog, reverse, tmdb_ids)
    if limit:
        cands = cands[:limit]
    accepted, rejected = [], []
    for work, sid in cands:
        try:
            subject = fetch(sid)
        except Exception as exc:  # noqa: BLE001 - 网络异常只跳过不写入
            rejected.append((work, sid, f"fetch({type(exc).__name__})"))
            continue
        ok, reason = judge(work, subject, min_ratio)
        (accepted if ok else rejected).append((work, sid, reason))
    return accepted, rejected


def apply(root: Path, accepted) -> int:
    root = Path(root).resolve()
    state_path = root / STATE_REL
    state = {"subjects": {}}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    subjects = state.setdefault("subjects", {})
    used = {str(row.get("work_id")) for row in subjects.values() if isinstance(row, dict)}
    added = 0
    for work, sid, _reason in accepted:
        if sid in subjects or work["id"] in used:
            continue
        subjects[sid] = {"work_id": work["id"]}
        used.add(work["id"])
        added += 1
    if added:
        tmp = state_path.with_name(state_path.name + ".anifin-tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, state_path)
    return added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-ratio", type=float, default=0.6)
    ap.add_argument("--cache", default=os.environ.get("ANIFIN_BGM_CACHE", ""))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    root = Path(a.root)
    cache = Path(a.cache) if a.cache else (root / ".bgm-cache")
    accepted, rejected = plan(root, cache, a.limit, a.min_ratio)
    for work, sid, reason in accepted:
        print(f"[接受] {work.get('title')} ({work.get('year')}) -> {sid}")
    for work, sid, reason in rejected:
        print(f"[跳过] {work.get('title')} ({work.get('year')}) -> {sid} {reason}")
    print(f"候选 {len(accepted) + len(rejected)}，接受 {len(accepted)}，跳过 {len(rejected)}")
    if a.apply:
        print(f"写入 state：{apply(root, accepted)} 条")


if __name__ == "__main__":
    main()
