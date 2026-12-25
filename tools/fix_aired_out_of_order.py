#!/usr/bin/env python3
"""用权威来源的**整季日期序列对齐**修复 catalog 里顺序错乱的分集 ``aired``。

背景（2026-12-25 第六十九轮实测）：第六十八轮把「比作品年份早 1 年以上」的串季日期
清掉后，``sync_episode_nfo_plots`` 的 ``skipped_year`` 从 1,193 降到 58；剩下的
「年份差 1 年」串季日期（同系列另一季的年月日被抄进本季，表现为**整季日期非单调**）
一直挂在待核实清单里。全库实测 **15 部作品 / 115 集** 存在「后一集日期反而更早」，
但其中 6 部（55 集）与 TMDB 分集 ``air_date`` **逐集完全一致**（``疾风劲射`` 一天放 8 集、
``胶囊计划`` 同一天多集…）—— 那是 TMDB 自己的数据，不能改；真正错的是**串了同系列
另一季**的那批（如 ``药屋少女的呢喃 第二季`` 第 13-24 集写着 2024 年第一季的日期、
``我独自升级`` 第二季第 13 集写着 2025-01-04、``世界尽头的圣骑士 铁锈之山的君王``
第 12 集写着 2022-01-03）。

口径（来源对齐 + 宁缺毋滥 + 可回滚）：
1. 只扫「存在日期倒挂」的季（后一集的合法日期早于前面某集）；
2. 候选来源 = TMDB 该作品各季分集 ``air_date`` 序列、media-index（AniList）分集
   ``air_date`` 序列；每个来源季按**偏移** k 与 catalog 本季逐集对齐（续季常被上游
   合进同一季：``我独自升级`` 25 集一季、``药屋少女的呢喃`` 72 集一季）；
3. 对齐被接受需同时满足：命中集数 ≥ max(3, ⌈非空日期数/2⌉)、来源窗口逐集日期合法、
   年份落在作品年份 ±1 内、不写未来日期（> ``--today``）、来源窗口自身非降序、
   需要改写的集数 ≤ 整季一半；多个偏移/来源同时满足且改写集合不同 → 视为歧义跳过；
4. 按同一个对齐窗口改写「日期与窗口不同」的集，并顺带补齐同季**空 aired** 的集
   （值只取本轮对齐认可的来源窗口，不猜；空值补齐也计入改写数上限）；
5. 默认 dry-run，``--apply`` 才写 catalog，写前自动备份 catalog 到
   ``<meta_root>/../fix-aired-out-of-order-backup-<时间戳>/``，并把每次改写写入
   ``provenance/aired_out_of_order_fixes.json``（``--restore`` 可原样写回）；
6. 分集 NFO 的 ``<aired>`` 由 ``tools/sync_episode_nfo_plots.py --apply`` 同步。

API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` → ``--config`` /
``ANIFIN_CONFIG`` / ``/data/config.json``），不在日志或文件里输出 key。

用法：
  python3 tools/fix_aired_out_of_order.py [--root builtin_meta] \\
      [--config /path/config.json] [--media-index DIR] [--apply] [--json]
  python3 tools/fix_aired_out_of_order.py --restore [--root builtin_meta]
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
import sys
import time
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from sync_episode_nfo_plots import (  # noqa: E402
    AIRED_TAG_RE, find_episode_nfo, read_nfo_aired,
)

DEFAULT_ROOT = HERE.parent / "builtin_meta"
DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
PROVENANCE = "provenance/aired_out_of_order_fixes.json"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------- 基础判定

def is_valid_date(text) -> bool:
    """合法 YYYY-MM-DD 且是真实存在的日历日期。"""
    s = str(text or "").strip()
    if not DATE_RE.match(s):
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def season_pairs(season) -> list[tuple[int, str]]:
    """catalog 季 → [(ep, aired)]（按集号升序，aired 可能为空串）。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        out.append((no, str(ep.get("aired") or "").strip()))
    out.sort(key=lambda x: x[0])
    return out


def has_inversion(pairs) -> bool:
    """序列里是否存在「后一集的合法日期早于前面某集」（串季/串时间的直接征兆）。"""
    prev_max = None
    for _ep, aired in pairs:
        if not is_valid_date(aired):
            continue
        if prev_max is not None and aired < prev_max:
            return True
        prev_max = aired if prev_max is None else max(prev_max, aired)
    return False


def matches_verbatim(dates, pairs) -> bool:
    """来源的某个偏移窗口是否与本季**逐集完全一致**（非空日期全等）。

    用于区分「来源自己本来就是这种日期（TMDB 一天多集、档期不规则）」和「本季的日期
    串了别的季」：前者不能改。
    """
    n = len(pairs)
    if n == 0 or len(dates) < n:
        return False
    nonempty = [i for i, (_ep, a) in enumerate(pairs) if is_valid_date(a)]
    if not nonempty:
        return False
    for k in range(0, len(dates) - n + 1):
        if all(str(dates[k + i] or "").strip() == pairs[i][1] for i in nonempty):
            return True
    return False


def _window_ok(win, wy_i, today) -> bool:
    """来源窗口能否被采用：逐集合法日期、年份在作品年份 ±1、不写未来日期、非降序。"""
    if not all(is_valid_date(w) for w in win):
        return False
    if any(abs(int(w[:4]) - wy_i) > 1 for w in win):
        return False
    if any(w > today for w in win):
        return False
    return all(win[i] <= win[i + 1] for i in range(len(win) - 1))


def franchise_key(work):
    """同系列分组键：有 tmdb id 用 tmdb，否则用去掉季号的作品标题。"""
    from backfill_aired_tmdb import normalize_title, strip_season_suffix

    tmdb = str(work.get("tmdb") or "").strip()
    if tmdb:
        return ("tmdb", tmdb)
    base = normalize_title(strip_season_suffix(work.get("title") or ""))
    return ("title", base) if base else None


def date_signature(pairs):
    """季的非空日期序列（判断「整季与同系列另一作品逐集一致」）。"""
    return tuple(a for _e, a in pairs if is_valid_date(a))


def copy_sibling_of(work, pairs, franchise):
    """本季日期是否整季照抄同系列另一作品，且日期年份与本作年份相差 >1。

    2026-12-25 第六十九轮实测：``公主大人“拷问”的时间到了 第一季``（2024）整季 12 集
    写着 ``第二季``（2026）的日期 —— 同系列、同 tmdb id，两季不可能同一天开播。
    返回 ``(sibling_work, sibling_pairs)`` 或 ``None``。
    """
    sig = date_signature(pairs)
    if len(sig) < 3:
        return None
    wy = str(work.get("year") or "").strip()
    if not wy.isdigit():
        return None
    if abs(int(sig[0][:4]) - int(wy)) <= 1:
        return None
    for other in franchise or []:
        if str(other.get("id") or "") == str(work.get("id") or ""):
            continue
        for s in other.get("seasons") or []:
            op = season_pairs(s)
            if date_signature(op) == sig:
                return other, op
    return None


def sibling_window(pairs, sibling_pairs, series, sibling_series, work_year, sibling_year,
                   today):
    """「整季照抄兄弟」时用兄弟的已校验对齐反推本季窗口。

    条件都成立才返回 ``{"label", "offset", "replacements"}``：
    1. 兄弟季与来源某一季**逐集一致**（``align`` 命中且无改写），偏移 k_s；
    2. 兄弟集数 + 本季集数 == 来源该季集数（同一季被拆成两季作品）；
    3. 相邻窗口（兄弟之后 / 之前）里**恰有一个**通过全部守卫；
    4. 该窗口与本季现行日期逐集不同（确实是照抄来的错值）。
    """
    n = len(pairs)
    n_s = len(sibling_pairs)
    if n <= 0 or n_s <= 0:
        return None
    wy_sib = str(sibling_year or "").strip()
    wy_own = str(work_year or "").strip()
    if not wy_sib.isdigit() or not wy_own.isdigit():
        return None
    sib = {label: dates for label, dates in (sibling_series or [])}
    for label, dates in series or []:
        sd = sib.get(label)
        if not sd:
            continue
        sib_got = align(sd, sibling_pairs, wy_sib, today)
        if sib_got is None or sib_got["replacements"]:
            continue
        if n_s + n != len(dates):
            continue
        k_s = sib_got["offset"]
        wins = []
        for k in (k_s + n_s, k_s - n):
            if k < 0 or k + n > len(dates):
                continue
            win = [str(d or "").strip() for d in dates[k:k + n]]
            if _window_ok(win, int(wy_own), today):
                wins.append((k, win))
        if len(wins) != 1:
            continue
        k, win = wins[0]
        repl = [(pairs[i][0], pairs[i][1], win[i]) for i in range(n) if pairs[i][1] != win[i]]
        if not repl:
            continue
        return {"label": label, "offset": k, "replacements": repl}
    return None


def align(dates, pairs, work_year, today, min_matches=None):
    """把一个来源季的日期序列 ``dates`` 按偏移对齐到 catalog 的 ``pairs``。

    返回 ``{"offset", "matches", "replacements": [(ep, old, new)]}`` 或 ``None``
    （无满足全部守卫的偏移）。多个偏移都可接受时取命中最多者；命中数并列且改写集合
    不同则返回 ``None``（歧义，宁可不改）。
    """
    n = len(pairs)
    if n == 0 or len(dates) < n:
        return None
    if [ep for ep, _a in pairs] != list(range(1, n + 1)):
        return None
    wy = str(work_year or "").strip()
    if not wy.isdigit():
        return None
    wy_i = int(wy)
    nonempty = sum(1 for _ep, a in pairs if is_valid_date(a))
    need = min_matches if min_matches is not None else max(3, (nonempty + 1) // 2)

    cands = []
    for k in range(0, len(dates) - n + 1):
        win = [str(d or "").strip() for d in dates[k:k + n]]
        if not _window_ok(win, wy_i, today):
            continue
        matches = 0
        repl = []
        for i, (ep, aired) in enumerate(pairs):
            if is_valid_date(aired) and aired == win[i]:
                matches += 1
            elif aired != win[i]:
                repl.append((ep, aired, win[i]))
        if matches < need:
            continue
        if len(repl) * 2 > n:
            continue
        cands.append({"offset": k, "matches": matches, "replacements": repl})
    if not cands:
        return None
    cands.sort(key=lambda c: (-c["matches"], c["offset"]))
    best = cands[0]
    for other in cands[1:]:
        if other["matches"] == best["matches"] and \
                [r[2] for r in other["replacements"]] != [r[2] for r in best["replacements"]]:
            return None
    return best


# ---------------------------------------------------------------- 来源序列

def _contiguous_dates(pairs) -> list[str] | None:
    """[(ep, date)] → 日期列表，要求集号严格 1..n 且日期全是合法日期。"""
    pairs = sorted(pairs, key=lambda x: x[0])
    if [e for e, _d in pairs] != list(range(1, len(pairs) + 1)):
        return None
    out = [str(d or "").strip() for _e, d in pairs]
    if not all(is_valid_date(d) for d in out):
        return None
    return out


def tmdb_series(tmdb_id, key, fetch_detail, fetch_season) -> list[tuple[str, list[str]]]:
    """TMDB 该条目全部季的日期序列 → [(``tmdb:S<n>``, dates)]。"""
    out = []
    detail = fetch_detail(tmdb_id, key)
    for s in (detail or {}).get("seasons") or []:
        try:
            no = int(s.get("season_number"))
        except (TypeError, ValueError):
            continue
        try:
            payload = fetch_season(tmdb_id, no, key)
        except Exception:
            continue
        pairs = []
        for ep in (payload or {}).get("episodes") or []:
            try:
                ep_no = int(ep.get("episode_number"))
            except (TypeError, ValueError):
                continue
            pairs.append((ep_no, ep.get("air_date")))
        dates = _contiguous_dates(pairs)
        if dates:
            out.append(("tmdb:S%d" % no, dates))
    return out


def media_index_series(work, media_index, index_cache=None) -> list[tuple[str, list[str]]]:
    """media-index（AniList）该作品候选条目的日期序列 → [(``mi:<aid>``, dates)]。"""
    import backfill_aired_media_index as MI

    media_index = Path(media_index)
    cache = index_cache if index_cache is not None else {}
    if "id_map" not in cache:
        cache["id_map"] = MI.load_id_map(media_index)
        cache["by_tmdb"] = {}
        for aid, rec in (cache["id_map"] or {}).items():
            if not str(aid).isdigit() or not isinstance(rec, dict):
                continue
            t = str(rec.get("tmdb") or "").strip()
            if t:
                cache["by_tmdb"].setdefault(t, []).append(int(aid))
    if "title_index" not in cache:
        cache["title_index"] = MI.load_title_index(media_index)

    aids: list[int] = []
    tmdb = str(work.get("tmdb") or "").strip()
    if tmdb:
        aids += cache["by_tmdb"].get(tmdb, [])
    key = MI.match_key(work.get("title") or "")
    if key:
        aids += sorted(cache["title_index"].get(key) or [])
    out = []
    for aid in dict.fromkeys(aids):
        ix, eps = MI.load_anime_entry(media_index, aid)
        if not isinstance(ix, dict):
            continue
        dates = MI.episode_dates(eps)
        cnt = ix.get("episodes")
        try:
            cnt = int(cnt)
        except (TypeError, ValueError):
            continue
        if cnt <= 0 or set(dates) != set(range(1, cnt + 1)):
            continue
        out.append(("mi:%d" % aid, [dates[i] for i in range(1, cnt + 1)]))
    return out


def default_provider(build_key=None, media_index=DEFAULT_MEDIA_INDEX):
    """构造默认来源提供者：TMDB 各季 + media-index 候选条目。"""
    from backfill_cast_tmdb import tmdb_api_key
    from backfill_episode_thumbs_tmdb import fetch_detail, fetch_season

    key = build_key() if callable(build_key) else tmdb_api_key()
    cache: dict = {}

    def provider(work):
        out = []
        tmdb = str(work.get("tmdb") or "").strip()
        if tmdb and key:
            try:
                out += tmdb_series(tmdb, key, fetch_detail, fetch_season)
            except Exception:
                pass
        if media_index:
            try:
                out += media_index_series(work, media_index, cache)
            except Exception:
                pass
        return out

    return provider


# ---------------------------------------------------------------- 扫描 / 写入

def collect(meta_root, catalog=None, today=None, provider=None, limit=0) -> dict:
    """扫描 catalog，返回待修复条目（不写盘）。

    候选季 = ①日期倒挂（``has_inversion``）或 ②整季照抄同系列兄弟作品（``copy_sibling_of``）。
    修复路径 = ①整季来源窗口对齐（``align``，有锚点）或 ②兄弟已校验对齐反推相邻窗口
    （``sibling_window``，无锚点但结构可证）。
    """
    meta_root = Path(meta_root)
    catalog = catalog if catalog is not None else load_catalog(meta_root)
    provider = provider or default_provider()
    today = str(today or date.today().isoformat())
    items = []
    skipped_no_source = 0
    skipped_ambiguous = 0
    skipped_faithful = 0
    works = set()
    all_works = catalog.get("works") or []
    if limit and int(limit) > 0:
        all_works = all_works[:int(limit)]
    franchises: dict = {}
    for w in catalog.get("works") or []:
        key = franchise_key(w)
        if key:
            franchises.setdefault(key, []).append(w)
    series_cache: dict = {}

    def series_of(work):
        wid = str(work.get("id") or "")
        if wid not in series_cache:
            try:
                series_cache[wid] = provider(work) or []
            except Exception:
                series_cache[wid] = []
        return series_cache[wid]

    for work in all_works:
        probe_seasons = []
        for season in work.get("seasons") or []:
            pairs = season_pairs(season)
            if not pairs:
                continue
            sib = None
            if not has_inversion(pairs):
                key = franchise_key(work)
                sib = copy_sibling_of(work, pairs, franchises.get(key, [])) if key else None
                if sib is None:
                    continue
            probe_seasons.append((season, pairs, sib))
        if not probe_seasons:
            continue
        series = series_of(work)
        for season, pairs, sib in probe_seasons:
            try:
                sn = int(season.get("season"))
            except (TypeError, ValueError):
                sn = 0
            multi = []
            for label, dates in series:
                got = align(dates, pairs, work.get("year"), today)
                if got is None:
                    continue
                multi.append((label, got))
            chosen = None
            anchor = "align"
            if multi:
                multi.sort(key=lambda x: (-x[1]["matches"], x[1]["offset"]))
                top = multi[0]
                tied = [x for x in multi if x[1]["matches"] == top[1]["matches"]
                        and [r[2] for r in x[1]["replacements"]]
                        != [r[2] for r in top[1]["replacements"]]]
                if tied:
                    skipped_ambiguous += 1
                    continue
                chosen = {"label": top[0], "offset": top[1]["offset"],
                          "matches": top[1]["matches"],
                          "replacements": top[1]["replacements"]}
            elif sib is not None:
                sibling_work, sibling_pairs = sib
                sib_got = sibling_window(pairs, sibling_pairs, series, series_of(sibling_work),
                                         work.get("year"), sibling_work.get("year"), today)
                if sib_got is not None:
                    chosen = {"label": sib_got["label"], "offset": sib_got["offset"],
                              "matches": 0, "replacements": sib_got["replacements"]}
                    anchor = "sibling"
            if chosen is None:
                if any(matches_verbatim(dates, pairs) for _l, dates in series):
                    skipped_faithful += 1
                else:
                    skipped_no_source += 1
                continue
            if not chosen["replacements"]:
                continue
            for ep, old, new in chosen["replacements"]:
                items.append({
                    "id": str(work.get("id") or ""),
                    "path": str(work.get("path") or ""),
                    "title": str(work.get("title") or ""),
                    "work_year": str(work.get("year") or ""),
                    "season": sn,
                    "episode": ep,
                    "old": old,
                    "new": new,
                    "source": chosen["label"],
                    "anchor": anchor,
                    "offset": chosen["offset"],
                    "matches": chosen["matches"],
                })
            works.add(str(work.get("id") or ""))
    return {
        "items": items,
        "count": len(items),
        "works": len(works),
        "skipped_no_source": skipped_no_source,
        "skipped_faithful": skipped_faithful,
        "skipped_ambiguous": skipped_ambiguous,
    }


def _catalog_episode(catalog: dict, work_id: str, season_no: int, episode: int):
    for work in catalog.get("works") or []:
        if str(work.get("id") or "") != str(work_id):
            continue
        for season in work.get("seasons") or []:
            try:
                sn = int(season.get("season"))
            except (TypeError, ValueError):
                continue
            if sn != int(season_no):
                continue
            for ep in season.get("episodes") or []:
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                if ep_no == int(episode):
                    return ep
    return None


def write_nfo_aired(meta_root, path, season, episode, aired) -> str:
    """把分集 NFO 的 ``<aired>`` 写成 ``aired``（**会覆盖旧值**，与 sync 工具只补空不同）。

    返回 ``updated`` / ``nochange`` / ``no_nfo``。
    """
    work_dir = Path(meta_root) / str(path or "")
    try:
        nfo = find_episode_nfo(work_dir, int(season), int(episode))
    except (TypeError, ValueError):
        nfo = None
    if nfo is None:
        return "no_nfo"
    try:
        text = nfo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "no_nfo"
    has_tag, current = read_nfo_aired(text)
    if has_tag and current.strip() == aired:
        return "nochange"
    if has_tag:
        new = AIRED_TAG_RE.sub(lambda _m: "<aired>%s</aired>" % aired, text, count=1)
    elif "</episodedetails>" in text:
        new = text.replace("</episodedetails>",
                           "  <aired>%s</aired>\n</episodedetails>" % aired, 1)
    else:
        return "no_nfo"
    if new == text:
        return "nochange"
    nfo.write_text(new, encoding="utf-8")
    return "updated"


def backup_catalog(meta_root, stamp=None) -> Path:
    meta_root = Path(meta_root)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    dest = meta_root.parent / ("fix-aired-out-of-order-backup-" + stamp)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(meta_root / "catalog.json.gz", dest / "catalog.json.gz")
    return dest


def load_provenance(meta_root) -> list:
    p = Path(meta_root) / PROVENANCE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def save_provenance(meta_root, rows) -> None:
    p = Path(meta_root) / PROVENANCE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(p)


def apply(meta_root, catalog, items, stamp=None, update_nfo=True) -> dict:
    """把 items 里的 new 写进 catalog，先备份并记 provenance（只改 old→new 对得上的集）。

    ``update_nfo``（默认开）：同时改写分集 NFO 的 ``<aired>``（这里会覆盖已经写错的旧值，
    因为 ``sync_episode_nfo_plots`` 只补空值、不覆盖）。
    """
    meta_root = Path(meta_root)
    backup = backup_catalog(meta_root, stamp)
    rows = load_provenance(meta_root)
    seen = {(r.get("path"), r.get("season"), r.get("episode")) for r in rows}
    changed = 0
    nfo_updated = 0
    nfo_no_nfo = 0
    for item in items:
        ep = _catalog_episode(catalog, item["id"], item["season"], item["episode"])
        if ep is None:
            continue
        if str(ep.get("aired") or "").strip() != item["old"]:
            continue
        ep["aired"] = item["new"]
        changed += 1
        if update_nfo:
            verdict = write_nfo_aired(meta_root, item.get("path"), item["season"],
                                      item["episode"], item["new"])
            if verdict == "updated":
                nfo_updated += 1
            elif verdict == "no_nfo":
                nfo_no_nfo += 1
        key = (item["path"], item["season"], item["episode"])
        if key not in seen:
            rows.append({
                "id": item["id"], "path": item["path"], "title": item["title"],
                "work_year": item["work_year"], "season": item["season"],
                "episode": item["episode"], "old": item["old"], "new": item["new"],
                "source": item["source"], "anchor": item.get("anchor", "align"),
                "offset": item["offset"], "matches": item["matches"],
            })
            seen.add(key)
    if changed:
        save_catalog(meta_root, catalog)
        save_provenance(meta_root, rows)
    return {"changed": changed, "backup": str(backup), "provenance_rows": len(rows),
            "nfo_updated": nfo_updated, "nfo_no_nfo": nfo_no_nfo}


def restore(meta_root, catalog=None) -> dict:
    """按 provenance 把改写过的日期写回旧值（只写当前 == new 的集；NFO 同步写回）。"""
    meta_root = Path(meta_root)
    catalog = catalog if catalog is not None else load_catalog(meta_root)
    rows = load_provenance(meta_root)
    restored = 0
    nfo_restored = 0
    for row in rows:
        ep = _catalog_episode(catalog, row.get("id"), row.get("season"), row.get("episode"))
        if ep is None:
            continue
        if str(ep.get("aired") or "").strip() != str(row.get("new") or "").strip():
            continue
        ep["aired"] = str(row.get("old") or "")
        restored += 1
        old = str(row.get("old") or "").strip()
        if old and write_nfo_aired(meta_root, row.get("path"), row.get("season"),
                                   row.get("episode"), old) == "updated":
            nfo_restored += 1
    if restored:
        save_catalog(meta_root, catalog)
    return {"restored": restored, "nfo_restored": nfo_restored, "provenance_rows": len(rows)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="按来源整季日期对齐修复错序的分集 aired（默认 dry-run）")
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--config", default=None, help="Anifin 应用配置（读 tmdb.api_key）")
    ap.add_argument("--media-index", default=DEFAULT_MEDIA_INDEX)
    ap.add_argument("--today", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-nfo", action="store_true", help="只改 catalog，不动分集 NFO 的 <aired>")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.restore:
        res = restore(args.root)
        print(json.dumps(res, ensure_ascii=False) if args.json
              else "已还原 %d 集 aired（provenance %d 条）" % (res["restored"], res["provenance_rows"]))
        return 0

    from backfill_cast_tmdb import tmdb_api_key

    provider = default_provider(lambda: tmdb_api_key(args.config), args.media_index)
    res = collect(args.root, today=args.today, provider=provider, limit=args.limit)
    if args.json:
        out = {k: v for k, v in res.items() if k != "items"}
        out["items"] = res["items"][:60]
        if args.apply:
            out["apply"] = apply(args.root, load_catalog(args.root), res["items"],
                                 update_nfo=not args.no_nfo)
        print(json.dumps(out, ensure_ascii=False))
        return 0

    print("待修复错序 aired：%d 集 / %d 部作品（来源自身逐集一致不动 %d 季、无来源 %d 季、歧义 %d 季）"
          % (res["count"], res["works"], res["skipped_faithful"],
             res["skipped_no_source"], res["skipped_ambiguous"]))
    by_work = {}
    for it in res["items"]:
        by_work.setdefault((it["title"], it["season"]), []).append(it)
    for (title, sn), rows in sorted(by_work.items(), key=lambda kv: -len(kv[1])):
        src = rows[0]["source"]
        off = rows[0]["offset"]
        print("  %-28s S%-2s %3d 集  [%s offset=%d matches=%d]  例: ep%s %s -> %s"
              % (title[:28], sn, len(rows), src, off, rows[0]["matches"],
                 rows[0]["episode"], rows[0]["old"] or "(空)", rows[0]["new"]))
    if args.apply:
        info = apply(args.root, load_catalog(args.root), res["items"],
                     update_nfo=not args.no_nfo)
        print("已改写 %d 集 aired（NFO 同步 %d 集、无 NFO %d 集）；备份 %s；provenance %d 条"
              % (info["changed"], info["nfo_updated"], info["nfo_no_nfo"],
                 info["backup"], info["provenance_rows"]))
    else:
        print("（dry-run，加 --apply 才写盘）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
