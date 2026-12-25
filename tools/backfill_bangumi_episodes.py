#!/usr/bin/env python3
"""用 Bangumi 分集接口补 catalog 缺失的分集简介（``desc``）与播出日期（``airdate``）。

- 只处理 ``automation/bangumi-state.json`` 里已绑定 Bangumi subject 的作品；
- 结构校验（对齐）：作品全部季的分集号必须唯一且都落在 Bangumi 分集号内；
  catalog 分集号是 Bangumi 的严格子集时（例如长番只收录了前若干集），还要求
  已有播出日期与 Bangumi 逐集完全一致（至少 1 条可比对且零冲突）才放行，
  否则整部跳过（避免季号/集号错位把简介写到别的集上）；
- 简介：只补空缺 ``plot``；``desc`` 需 ≥10 字且非占位文案。中文简介直接写入；
  日文/其它语言用 ``translate_util.Translator``（Hermes 托管网关 + 持久缓存
  ``translation_cache.json``）译成中文，译文不合格（含假名/过短/非中文）不写；
- 播出日期：只补空缺 ``aired``；需要同一作品里已有播出日期与 Bangumi 逐集完全一致
  （至少 1 条可比对且零冲突），且日期年份与作品年份相差 ≤1 年；
- 默认 dry-run；``--apply`` 原子写回 catalog.json.gz 并追加
  ``provenance/bangumi_episodes.json``（按 path/season/episode/field 去重）；
  分集 NFO 的 ``<plot>``/``<aired>`` 由 ``tools/sync_episode_nfo_plots.py --apply`` 同步。

用法：
  python3 tools/backfill_bangumi_episodes.py [--root builtin_meta] [--apply]
      [--limit N] [--zh-only] [--delay 0.55] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from cleanup_placeholder_plots import is_placeholder  # noqa: E402
import tmdb_http  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
API_URL = "https://api.bgm.tv/v0/episodes"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
KANA = re.compile(r"[\u3040-\u30ff]")
HANGUL = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MIN_PLOT_LEN = 10
PROVENANCE = "provenance/bangumi_episodes.json"
PAGE_LIMIT = 100


def is_chinese(text) -> bool:
    t = str(text or "").strip()
    return bool(CJK.search(t)) and not KANA.search(t) and not HANGUL.search(t)


LATIN = re.compile(r"[A-Za-z]")
CAST_PREFIX = re.compile(r"^(?:CAST|CV|配音|出演|声优|声優)\b")
CREDIT_PREFIX = re.compile(
    r"^(?:剧本|脚本|导演|监督|監修|分镜|演出|配音|声优|声優|原作|制作|出品|美术|摄影|音响|音乐|角色|总作画|系列构成)[：:]")
CREDIT_TAIL = re.compile(
    r"【(?:制作人员|配音阵容|配音|CAST|STAFF|製作|制作团队|演员表)】"
    r"|制作人员"
    r"|(?:脚本|分镜|演出|作画监督|总作画监督|美术监督|摄影监督|音响监督|系列构成|角色设计|总编剧"
    r"|配音监督|配音|声优|监修|原作|音乐|出品)\s*[：:]")


def strip_credits(text) -> str:
    """去掉 Bangumi desc 末尾附带的制作/配音名单，只留剧情摘要部分。"""
    t = str(text or "").strip()
    if not t:
        return t
    positions = [len(t)]
    for regex in (CREDIT_TAIL,):
        m = regex.search(t)
        if m:
            positions.append(m.start())
    cut = min(positions)
    return t[:cut].strip()


def is_credits(text) -> bool:
    """Bangumi 有些分集 desc 本身就是制作/配音名单，不是剧情简介，不能当 plot。"""
    t = str(text or "").strip()
    if not t:
        return False
    if CREDIT_PREFIX.match(t):
        return True
    if t.count("：") >= 20:
        return True
    if t.count("：") >= 4 and not t.endswith(("。", "！", "？", "…", "」", "』", "）", ")")):
        return True
    if CAST_PREFIX.match(t) and "。" not in t:
        return True
    return False


def cjk_dominant(text) -> bool:
    """中文为主：汉字 ≥6 个且不输给拉丁字母（英日混排的原文不算中文简介）。"""
    t = str(text or "")
    cjk = len(CJK.findall(t))
    return cjk >= 6 and cjk >= len(LATIN.findall(t))


def acceptable_plot(text) -> bool:
    """Bangumi 原始 desc 可直接采用：中文为主（不含假名/谚文）且不是制作名单。"""
    t = str(text or "").strip()
    if len(t) < MIN_PLOT_LEN or is_placeholder(t) or is_credits(t):
        return False
    return is_chinese(t) and cjk_dominant(t)


def acceptable_translation(text) -> bool:
    """译文可接受：中文为主，可保留假名人名（如 まめこ/あいるん），但不能是日文原文或谚文。"""
    t = str(text or "").strip()
    if len(t) < 6 or is_placeholder(t) or HANGUL.search(t) or is_credits(t):
        return False
    cjk = len(CJK.findall(t))
    kana = len(KANA.findall(t))
    return cjk >= 5 and kana <= cjk and cjk >= len(LATIN.findall(t))


def normalize_desc(text) -> str:
    """折成单行（翻译器按单行批量处理；简介本身只是短段落）。"""
    t = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(line.strip() for line in t.split("\n") if line.strip()).strip()


RETRY_STATUS = (429, 500, 502, 503, 504)


def _get_json(url, timeout=25, sleep=time.sleep):
    """Bangumi JSON：走 tmdb_http.get_json（http.client 传输），额外保留 429/5xx 重试。"""
    for attempt in range(3):
        try:
            return tmdb_http.get_json(url, timeout=timeout, attempts=1, ua=UA,
                                      label="Bangumi")
        except RuntimeError as exc:
            msg = str(exc)
            code = None
            prefix = "Bangumi HTTP "
            if msg.startswith(prefix):
                try:
                    code = int(msg[len(prefix):])
                except ValueError:
                    code = None
            retryable = code in RETRY_STATUS or code is None
            if not retryable or attempt == 2:
                raise
        sleep(2 * (attempt + 1))
    raise RuntimeError("Bangumi request failed")


_RATE_LOCK = threading.Lock()
_RATE_LAST = [0.0]


def polite_get_json(url, min_interval=0.55, sleep=time.sleep):
    """全局最小间隔限速后再请求 Bangumi（多线程共用同一节流）。"""
    with _RATE_LOCK:
        wait = float(min_interval) - (time.monotonic() - _RATE_LAST[0])
        if wait > 0:
            sleep(wait)
        _RATE_LAST[0] = time.monotonic()
    return _get_json(url)


def cache_path(cache_dir, subject):
    return Path(cache_dir) / ("%d.json" % int(subject))


def read_cached(cache_dir, subject):
    if not cache_dir:
        return None
    p = cache_path(cache_dir, subject)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def write_cached(cache_dir, subject, episodes):
    if not cache_dir:
        return
    p = cache_path(cache_dir, subject)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(episodes, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def fetch_episodes(subject, get_json=None, limit=PAGE_LIMIT, delay=0.55, sleep=time.sleep):
    get_json = get_json or polite_get_json
    out, offset = [], 0
    while True:
        url = "%s?subject_id=%s&type=0&limit=%d&offset=%d" % (API_URL, int(subject), limit, offset)
        page = get_json(url)
        data = page.get("data") if isinstance(page, dict) else None
        total = page.get("total") if isinstance(page, dict) else None
        if not isinstance(data, list) or not isinstance(total, int):
            raise ValueError("invalid Bangumi episodes page")
        out.extend(data)
        offset += len(data)
        if offset >= total or not data:
            break
        sleep(delay)
    return out


def episode_map(raws):
    """Bangumi 分集 → ({集号: {"air", "desc"}}, conflict)。重复或非法集号记 conflict。"""
    out, conflict = {}, False
    for raw in raws or []:
        if not isinstance(raw, dict):
            continue
        num = raw.get("ep") if raw.get("ep") is not None else raw.get("sort")
        try:
            n = int(num)
        except (TypeError, ValueError):
            continue
        if n < 1 or n > 9999 or n in out:
            conflict = True
            continue
        out[n] = {"air": str(raw.get("airdate") or "").strip()[:10],
                  "desc": strip_credits(normalize_desc(raw.get("desc")))}
    return out, conflict


def work_season_numbers(work):
    """作品各季分集号列表；编号重复/非法返回 None（结构不唯一，不能对齐）。"""
    seasons = []
    seen = set()
    for season in work.get("seasons") or []:
        try:
            sn = int(season.get("season") or 1)
        except (TypeError, ValueError):
            return None
        eps = []
        for ep in season.get("episodes") or []:
            try:
                n = int(ep.get("ep"))
            except (TypeError, ValueError):
                return None
            if n < 1 or n in seen:
                return None
            seen.add(n)
            eps.append((sn, n, ep))
        seasons.append((sn, eps))
    return seasons


def collect_candidates(catalog, state):
    """返回 (candidates, invalid)。只读，不发请求；subject 由调用方另取。

    invalid 是绑定过 subject、但分集号重复/非法而无法对齐的作品数。
    """
    by_work = {}
    for sid, info in (state.get("subjects") or {}).items():
        wid = str((info or {}).get("work_id") or "")
        if wid:
            by_work[wid] = str(sid)
    out = []
    invalid = 0
    for work in catalog.get("works") or []:
        wid = str(work.get("id") or "")
        if wid not in by_work:
            continue
        seasons = work_season_numbers(work)
        if not seasons:
            invalid += 1
            continue
        for sn, eps in seasons:
            for _sn, ep_no, ep in eps:
                if not str(ep.get("plot") or "").strip():
                    out.append({"work_id": wid, "title": work.get("title") or "",
                                "path": work.get("path") or "", "season": sn,
                                "episode": ep_no, "field": "plot", "subject": by_work[wid]})
                if not str(ep.get("aired") or "").strip():
                    out.append({"work_id": wid, "title": work.get("title") or "",
                                "path": work.get("path") or "", "season": sn,
                                "episode": ep_no, "field": "aired", "subject": by_work[wid]})
    return out, invalid


def subset_align_ok(seasons, bgm):
    """严格子集对齐：catalog 分集号全部落在 Bangumi 编号内，且已有播出日期逐集一致。

    只用于 catalog 只列了部分分集（例如长番只收录前 k 集）的作品。要求至少
    1 条可比对的 aired 且零冲突，避免编号偏移把简介写到别的集上。
    """
    compared = agreed = 0
    for _sn, eps in seasons:
        for _s, n, ep in eps:
            cur = str(ep.get("aired") or "").strip()
            other = (bgm.get(n) or {}).get("air") or ""
            if cur and DATE_RE.match(other):
                compared += 1
                if cur == other:
                    agreed += 1
    return compared > 0 and agreed == compared


def build_plan(catalog, state, fetch_subject, sleep=time.sleep, delay=0.55, workers=4,
               cache_dir=None):
    """抓取 Bangumi 分集并按对齐/日期/年份守卫产出候选（不带译文）。"""
    pending, invalid = collect_candidates(catalog, state)
    subjects = sorted({c["subject"] for c in pending})
    episodes = {}
    todo = []
    for sid in subjects:
        cached = read_cached(cache_dir, sid)
        if cached is None:
            todo.append(sid)
        else:
            episodes[sid] = episode_map(cached)
    subjects = todo

    def one(sid):
        try:
            raws = fetch_subject(sid)
            write_cached(cache_dir, sid, raws)
            return sid, episode_map(raws)
        except (RuntimeError, ValueError):
            return sid, ({}, True)

    workers = max(1, int(workers or 1))
    if workers == 1 or len(subjects) <= 1:
        for sid in subjects:
            key, val = one(sid)
            episodes[key] = val
            if delay:
                sleep(delay)
    else:
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            for key, val in ex.map(one, subjects):
                episodes[key] = val
    by_id = {str(w.get("id") or ""): w for w in catalog.get("works") or []}
    plan, skipped = [], {"align": invalid, "no_source": 0, "aired_guard": 0}
    cache = {}
    for cand in pending:
        wid = cand["work_id"]
        key = (wid, cand["subject"])
        if key not in cache:
            work = by_id.get(wid) or {}
            seasons = work_season_numbers(work) or []
            numbers = [n for _sn, eps in seasons for _s, n, _e in eps]
            bgm, conflict = episodes.get(cand["subject"], ({}, True))
            cache[key] = (seasons, numbers, bgm, conflict)
        seasons, numbers, bgm, conflict = cache[key]
        if conflict or not numbers or not set(numbers) <= set(bgm):
            skipped["align"] += 1
            continue
        if set(numbers) != set(bgm) and not subset_align_ok(seasons, bgm):
            skipped["align"] += 1
            continue
        b = bgm.get(cand["episode"]) or {}
        if cand["field"] == "plot":
            desc = strip_credits(b.get("desc") or "")
            if len(desc) < MIN_PLOT_LEN or is_placeholder(desc) or is_credits(desc):
                skipped["no_source"] += 1
                continue
            zh_direct = is_chinese(desc) and cjk_dominant(desc)
            if is_chinese(desc) and not zh_direct:
                # 夹带大量英文/制作名单的「中文」原文不可信，也不拿去翻译
                skipped["no_source"] += 1
                continue
            item = dict(cand, value=desc, source="bangumi",
                        needs_translation=not zh_direct)
            plan.append(item)
        else:
            air = b.get("air") or ""
            if not DATE_RE.match(air):
                skipped["no_source"] += 1
                continue
            work = by_id.get(wid) or {}
            year = str(work.get("year") or "").strip()
            if year.isdigit() and abs(int(air[:4]) - int(year)) > 1:
                skipped["aired_guard"] += 1
                continue
            compared = agreed = 0
            for _sn, eps in seasons:
                for _s, n, ep in eps:
                    cur = str(ep.get("aired") or "").strip()
                    other = (bgm.get(n) or {}).get("air") or ""
                    if cur and other:
                        compared += 1
                        agreed += 1 if cur[:10] == other else 0
            if compared < 1 or agreed != compared:
                skipped["aired_guard"] += 1
                continue
            plan.append(dict(cand, value=air, source="bangumi", needs_translation=False))
    return plan, skipped


def translate_plan(plan, translator):
    """把需要翻译的简介译成中文；不合格或失败的候选剔除（返回新列表）。"""
    texts = list(dict.fromkeys(c["value"] for c in plan if c.get("needs_translation")))
    got = translator.translate_many(texts) if texts else {}
    out, failed = [], 0
    for item in plan:
        if item.get("needs_translation"):
            zh = got.get(item["value"])
            if not acceptable_translation(zh):
                failed += 1
                continue
            item = dict(item, value=str(zh).strip(), translated=True)
        out.append(item)
    return out, failed


def apply_plan(root, catalog, plan):
    """写 catalog 与 provenance；返回实际写入条数。只填空缺字段。"""
    by_id = {str(w.get("id") or ""): w for w in catalog.get("works") or []}
    written = []
    for item in plan:
        work = by_id.get(item["work_id"])
        if not work:
            continue
        for season in work.get("seasons") or []:
            if int(season.get("season") or 1) != item["season"]:
                continue
            for ep in season.get("episodes") or []:
                if int(ep.get("ep")) != item["episode"]:
                    continue
                if str(ep.get(item["field"]) or "").strip():
                    continue
                ep[item["field"]] = item["value"]
                written.append(item)
                break
            break
    if not written:
        return written
    save_catalog(root, catalog)
    prov_path = root / PROVENANCE
    prov = []
    if prov_path.is_file():
        try:
            data = json.loads(prov_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                prov = data
        except (OSError, ValueError):
            prov = []
    seen = {(r.get("path"), r.get("season"), r.get("episode"), r.get("field"))
            for r in prov if isinstance(r, dict)}
    for item in written:
        key = (item["path"], item["season"], item["episode"], item["field"])
        if key in seen:
            continue
        seen.add(key)
        rec = {"path": item["path"], "work_id": item["work_id"], "title": item["title"],
               "subject": int(item["subject"]), "season": item["season"],
               "episode": item["episode"], "field": item["field"],
               "value": item["value"], "source": "bangumi"}
        if item.get("translated"):
            rec["translated"] = True
        prov.append(rec)
    prov_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = prov_path.with_name(prov_path.name + ".tmp")
    tmp.write_text(json.dumps(prov, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(prov_path)
    return written


def load_state(root):
    path = Path(root) / "automation" / "bangumi-state.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def summarize(plan, skipped, translated_failed=0):
    plots = [c for c in plan if c["field"] == "plot"]
    return {
        "candidates": len(plan),
        "plot": len(plots),
        "plot_zh_direct": sum(1 for c in plots if not c.get("needs_translation") and not c.get("translated")),
        "plot_translated": sum(1 for c in plots if c.get("translated")),
        "plot_needs_translation": sum(1 for c in plots if c.get("needs_translation") and not c.get("translated")),
        "aired": sum(1 for c in plan if c["field"] == "aired"),
        "works": len({c["work_id"] for c in plan}),
        "skipped": skipped,
        "translated_failed": translated_failed,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条候选（调试用）")
    ap.add_argument("--zh-only", action="store_true", help="不翻译，只写中文简介与播出日期")
    ap.add_argument("--delay", type=float, default=0.55, help="Bangumi 请求最小间隔（秒）")
    ap.add_argument("--workers", type=int, default=4, help="并发请求数（共用 --delay 限速）")
    ap.add_argument("--cache-dir", default="", help="分集响应缓存目录（默认 <root>/.bgm-cache/episodes）")
    ap.add_argument("--refresh", action="store_true", help="忽略已有缓存重新抓取")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    catalog = load_catalog(root)
    state = load_state(root)
    cache_dir = args.cache_dir or str(root / ".bgm-cache" / "episodes")
    if args.refresh:
        cache_dir = None
    plan, skipped = build_plan(
        catalog, state,
        lambda sid: fetch_episodes(sid, get_json=lambda url: polite_get_json(url, args.delay),
                                   delay=0),
        workers=args.workers, cache_dir=cache_dir)
    if args.limit and args.limit > 0:
        plan = plan[:args.limit]
    failed = 0
    translator = None
    if args.apply and not args.zh_only:
        from translate_util import Translator
        translator = Translator(cache_path=root / "translation_cache.json")
    if args.zh_only:
        plan = [c for c in plan if not c.get("needs_translation")]
    elif args.apply:
        plan, failed = translate_plan(plan, translator)
    written = apply_plan(root, catalog, plan) if args.apply else []
    summary = summarize(plan, skipped, failed)
    summary["applied"] = len(written)
    summary["dry_run"] = not args.apply
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("候选 %d 条（简介 %d＝中文直写 %d + 已译 %d + 待译 %d；播出日期 %d；%d 部作品）；"
              "跳过 对齐 %d / 无来源 %d / 日期守卫 %d；翻译失败 %d；%s" % (
                  summary["candidates"], summary["plot"], summary["plot_zh_direct"],
                  summary["plot_translated"], summary["plot_needs_translation"],
                  summary["aired"], summary["works"], skipped["align"],
                  skipped["no_source"], skipped["aired_guard"], failed,
                  ("已写入 %d 条" % len(written)) if args.apply else "dry-run 未写入"))
        for sample in plan[:5]:
            print("  %s S%02dE%02d %s <- %s" % (
                sample["title"], sample["season"], sample["episode"], sample["field"],
                str(sample["value"]).replace("\n", " ")[:60]))


if __name__ == "__main__":
    main()
