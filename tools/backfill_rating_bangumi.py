#!/usr/bin/env python3
"""用已绑定 Bangumi subject 的整部评分补 catalog 缺失的 ``rating``（默认 dry-run）。

背景：``automation/sync_bangumi.py`` 只在新建作品时把 Bangumi 整部评分写进
``rating``，此前通过其它链路（media-index / TMDB / AniList / 手工导入）建立、
后来才在 ``automation/bangumi-state.json`` 绑定了 subject 的作品评分仍为空。

严格口径（任一不满足即跳过，宁缺毋滥）：
1. 只处理 catalog 中 ``rating`` 为空（或仅空白）的整部作品，已有评分绝不覆盖；
2. 只处理 ``automation/bangumi-state.json`` 的 ``subjects.<subject>.work_id``
   已绑定到该作品的 subject（不再自行猜 subject）；
3. ``GET https://api.bgm.tv/v0/subjects/<id>`` 返回的 ``rating.score`` 必须是
   合法数字且 0 < score <= 10；``rating.total`` 必须 >= ``--min-votes``
   （默认 5，1~3 票的评分噪声太大，不采用）；
4. 标题兼容守卫（``title_compatible``）：作品标题与 subject 的 ``name`` /
   ``name_cn`` 至少满足「规范化后相等 / 互相包含 / token 相等 / 最长公共
   子串 >= 6」（规范化含全角转半角、去零宽与标点、中文数字转阿拉伯数字），
   防止绑定错 subject（例如「给我来个小和尚」绑到「给我来个小狐狸」）。

写入（仅 ``--apply``）：
- ``catalog.json.gz`` 的 ``rating``（字符串，``%g`` 格式：6 / 4.7）；
- 作品 ``tvshow.nfo`` / ``movie.nfo`` 中空的 ``<rating></rating>``（已有非空
  评分的不改；NFO 无 rating 标签时插在 ``</plot>`` 之后）；
- ``provenance/bangumi_ratings.json``（按 work_id + subject 去重）。

用法：
  python3 tools/backfill_rating_bangumi.py [--root builtin_meta] [--min-votes 5]
      [--limit N] [--refresh] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_bangumi_episodes import polite_get_json  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
SUBJECT_URL = "https://api.bgm.tv/v0/subjects/%s"
PROVENANCE = "provenance/bangumi_ratings.json"
SOURCE = "bangumi"
DEFAULT_MIN_VOTES = 5
CACHE_SUBDIR = ".bgm-cache"

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_PUNCT = re.compile(
    r"[\s\u3000·・:：\-—–_~!！?？,，.。'\"“”‘’()（）\[\]【】<>《》/\\|+&@#*]+")
_CN_NUM = re.compile(r"[0-9零〇一二三四五六七八九十百]+")
_TITLE_SPLIT = re.compile(r"[\s\u3000/／·・:：\-—–_~]+")


def normalize_title(text) -> str:
    """标题规范化：NFKC + 去零宽 + 去空白标点 + 中文数字转阿拉伯数字 + 小写。"""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _ZERO_WIDTH.sub("", t).casefold()

    def _num(m):
        s = m.group(0)
        if s.isdigit():
            return s
        value = _cn_to_int(s)
        return str(value) if value is not None else s

    t = _CN_NUM.sub(_num, t)
    return _PUNCT.sub("", t)


def _cn_to_int(s) -> int | None:
    """把简单的中文数字（零~九十九）转成整数，无法解析返回 None。"""
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    if not s:
        return None
    if "百" in s:
        return None
    if "十" in s:
        left, _, right = s.partition("十")
        tens = digits.get(left, None) if left else 1
        ones = digits.get(right, None) if right else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(s) == 1:
        return digits.get(s)
    return None


def _lcs_len(a: str, b: str) -> int:
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            if ca == cb:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def title_compatible(work_title, subject_names) -> bool:
    """作品标题与 subject 的 name/name_cn 是否指向同一部（宁缺毋滥）。"""
    raw_work = _ZERO_WIDTH.sub("", str(work_title or ""))
    a = normalize_title(raw_work)
    if len(a) < 2:
        return False
    tokens = [normalize_title(t) for t in _TITLE_SPLIT.split(raw_work) if t.strip()]
    tokens = [t for t in tokens if len(t) >= 2]
    for name in subject_names or []:
        raw_sub = _ZERO_WIDTH.sub("", str(name or ""))
        b = normalize_title(raw_sub)
        if len(b) < 2:
            continue
        if a == b:
            return True
        if a in b or b in a:
            return True
        if any(tok and tok in b for tok in tokens):
            return True
        if _lcs_len(a, b) >= 6:
            return True
    return False


def load_bindings(root: Path) -> dict:
    """work_id -> subject id（字符串），来自 Bangumi 同步状态表。"""
    p = root / "automation" / "bangumi-state.json"
    if not p.is_file():
        return {}
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for sid, v in (state.get("subjects") or {}).items():
        if not isinstance(v, dict):
            continue
        wid = str(v.get("work_id") or "")
        if wid and str(sid).isdigit():
            out[wid] = str(sid)
    return out


def fetch_subject(subject, cache_dir=None, refresh=False, get_json=None):
    """读 subject 详情（默认先读本地缓存，再走 Bangumi 限速请求）。"""
    cache = Path(cache_dir) / ("subject-%s.json" % subject) if cache_dir else None
    if cache is not None and not refresh and cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                return data
        except (OSError, ValueError):
            pass
    get_json = get_json or polite_get_json
    data = get_json(SUBJECT_URL % subject)
    if not isinstance(data, dict):
        raise ValueError("invalid Bangumi subject payload")
    if cache is not None and data.get("id"):
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(cache.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache)
    return data


def valid_score(value) -> float | None:
    """评分为 0 < score <= 10 的数字，否则 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num <= 0 or num > 10:
        return None
    return num


def format_score(num) -> str:
    return ("%g" % float(num))


def plan(root: Path, *, min_votes=DEFAULT_MIN_VOTES, limit=0, refresh=False,
         get_json=None, workers=3):
    """返回 (candidates, stats)。candidates 项含 work/subject/score/total。"""
    catalog = load_catalog(root)
    bindings = load_bindings(root)
    cache_dir = root / CACHE_SUBDIR
    stats = {
        "scan_works": 0, "no_rating": 0, "bound_subject": 0,
        "accepted": 0, "fetch_error": 0, "no_score": 0,
        "below_min_votes": 0, "title_mismatch": 0,
    }
    todo = []
    for w in catalog.get("works") or []:
        stats["scan_works"] += 1
        if str(w.get("rating") or "").strip():
            continue
        stats["no_rating"] += 1
        sid = bindings.get(str(w.get("id")))
        if not sid:
            continue
        stats["bound_subject"] += 1
        todo.append((w, sid))
    if limit and limit > 0:
        todo = todo[:limit]

    def _fetch(item):
        w, sid = item
        try:
            data = fetch_subject(sid, cache_dir, refresh, get_json)
            return (w, sid, data, None)
        except Exception as exc:  # noqa: BLE001 - 记录后跳过，不中断整批
            return (w, sid, None, "%s: %s" % (type(exc).__name__, str(exc)[:120]))

    candidates = []
    if todo:
        with cf.ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
            for w, sid, data, err in ex.map(_fetch, todo):
                if err:
                    stats["fetch_error"] += 1
                    continue
                r = data.get("rating") if isinstance(data.get("rating"), dict) else {}
                score = valid_score(r.get("score"))
                if score is None:
                    stats["no_score"] += 1
                    continue
                try:
                    total = int(r.get("total") or 0)
                except (TypeError, ValueError):
                    total = 0
                if total < int(min_votes):
                    stats["below_min_votes"] += 1
                    continue
                names = [data.get("name"), data.get("name_cn")]
                if not title_compatible(w.get("title"), names):
                    stats["title_mismatch"] += 1
                    continue
                candidates.append({
                    "work_id": str(w.get("id")),
                    "title": str(w.get("title") or ""),
                    "path": str(w.get("path") or ""),
                    "subject": int(sid),
                    "subject_name": str(data.get("name") or ""),
                    "subject_name_cn": str(data.get("name_cn") or ""),
                    "score": score,
                    "rating": format_score(score),
                    "total": total,
                })
    stats["accepted"] = len(candidates)
    return candidates, stats, catalog


_RATING_TAG = re.compile(r"<rating\s*/>|<rating>(.*?)</rating>", re.S)


def set_nfo_rating(path: Path, value: str):
    """把 NFO 里空的 ``<rating>`` 写成 value；返回 (changed, reason)。"""
    if not path.is_file():
        return False, "no_nfo"
    text = path.read_text(encoding="utf-8")
    m = _RATING_TAG.search(text)
    if m:
        inner = (m.group(1) or "").strip()
        if inner:
            return False, "nfo_has_rating"
        new = text[:m.start()] + "<rating>%s</rating>" % value + text[m.end():]
    else:
        tag = "\n  <rating>%s</rating>" % value
        idx = text.find("</plot>")
        if idx >= 0:
            end = idx + len("</plot>")
            new = text[:end] + tag + text[end:]
        else:
            close = next((c for c in ("</episodedetails>", "</tv>") if c in text), None)
            if not close:
                return False, "no_anchor"
            new = text.replace(close, "  <rating>%s</rating>\n%s" % (value, close), 1)
    if new == text:
        return False, "unchanged"
    path.write_text(new, encoding="utf-8")
    return True, "written"


def nfo_for_work(root: Path, work_path: str) -> Path | None:
    if not work_path:
        return None
    d = root / work_path
    for name in ("tvshow.nfo", "movie.nfo"):
        p = d / name
        if p.is_file():
            return p
    return None


def merge_provenance(root: Path, entries) -> int:
    p = root / PROVENANCE
    existing = []
    if p.is_file():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = loaded
        except (OSError, ValueError):
            existing = []
    seen = {(str(e.get("work_id")), str(e.get("subject"))) for e in existing
            if isinstance(e, dict)}
    added = 0
    for e in entries:
        key = (str(e.get("work_id")), str(e.get("subject")))
        if key in seen:
            continue
        existing.append(e)
        seen.add(key)
        added += 1
    existing.sort(key=lambda e: (str(e.get("path") or ""), str(e.get("work_id") or "")))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(p)
    return added


def apply_plan(root: Path, candidates, catalog) -> dict:
    """写 catalog rating + NFO + provenance；只补空缺。"""
    by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
    out = {"catalog_updated": 0, "nfo_written": 0, "nfo_skipped": {}, "provenance_added": 0}
    prov = []
    for item in candidates:
        w = by_id.get(item["work_id"])
        if w is None or str(w.get("rating") or "").strip():
            continue
        w["rating"] = item["rating"]
        out["catalog_updated"] += 1
        nfo = nfo_for_work(root, item["path"])
        changed, reason = set_nfo_rating(nfo, item["rating"]) if nfo else (False, "no_nfo")
        if changed:
            out["nfo_written"] += 1
        else:
            out["nfo_skipped"][reason] = out["nfo_skipped"].get(reason, 0) + 1
        prov.append({
            "path": item["path"],
            "work_id": item["work_id"],
            "title": item["title"],
            "subject": item["subject"],
            "subject_name": item["subject_name"],
            "subject_name_cn": item["subject_name_cn"],
            "field": "rating",
            "value": item["rating"],
            "votes": item["total"],
            "source": SOURCE,
        })
    if out["catalog_updated"]:
        save_catalog(root, catalog)
    if prov:
        out["provenance_added"] = merge_provenance(root, prov)
    return out


def main():
    ap = argparse.ArgumentParser(description="用绑定的 Bangumi subject 评分补 catalog 缺失 rating")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--min-votes", type=int, default=DEFAULT_MIN_VOTES)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--refresh", action="store_true", help="忽略 .bgm-cache 里的 subject 缓存")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    root = Path(args.root).resolve()
    candidates, stats, catalog = plan(
        root, min_votes=args.min_votes, limit=args.limit,
        refresh=args.refresh, workers=args.workers)
    out = {"stats": stats, "candidates": candidates}
    if args.apply:
        out["apply"] = apply_plan(root, candidates, catalog)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    print("扫描作品 %d，无评分 %d，绑定 subject %d" % (
        stats["scan_works"], stats["no_rating"], stats["bound_subject"]))
    print("候选 %d（跳过：无评分 %d / 票数不足 %d / 标题不符 %d / 请求错误 %d）" % (
        stats["accepted"], stats["no_score"], stats["below_min_votes"],
        stats["title_mismatch"], stats["fetch_error"]))
    for c in candidates:
        print("  %s [%s] <- subject %s「%s」score=%s votes=%d" % (
            c["title"], c["work_id"], c["subject"],
            c["subject_name_cn"] or c["subject_name"], c["rating"], c["total"]))
    if args.apply:
        print("已写入:", json.dumps(out.get("apply"), ensure_ascii=False))
    else:
        print("dry-run only; pass --apply to modify files")


if __name__ == "__main__":
    main()
