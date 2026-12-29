#!/usr/bin/env python3
"""收集内置元数据中所有作品的下载来源（种子/磁力），并选出默认下载。

输出单一 JSON 文件：builtin_meta/download_sources.json
格式见 docs/download_sources_format.md。

用法:
  python3 tools/collect_download_sources.py --limit 5 --workers 2
  python3 tools/collect_download_sources.py --workers 10
"""
import argparse
import base64
import concurrent.futures
import datetime as dt
import difflib
import gzip
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
import engine  # noqa: E402
import vbili  # noqa: E402

META = ROOT / "builtin_meta"
CATALOG = META / "catalog.json.gz"
OUT = META / "download_sources.json"
SCHEMA_VERSION = 1

SOURCES = [
    {"id": "mikan_cn", "name": "蜜柑计划（国内）", "url": "https://mikanime.tv"},
    {"id": "dmhy", "name": "动漫花园 DMHY", "url": "https://www.dmhy.org"},
    {"id": "acg_rip", "name": "ACG.RIP", "url": "https://acg.rip"},
    {"id": "nyaa", "name": "Nyaa.si", "url": "https://nyaa.si"},
    {"id": "bilibili", "name": "哔哩哔哩", "url": "https://www.bilibili.com"},
]
SOURCE_BY_ID = {s["id"]: s for s in SOURCES}

TRUSTED_GROUPS = (
    "lolihouse", "喵萌", "豌豆", "桜都", "樱都", "nekomoe", "ani", "千夏", "幻樱",
    "极影", "dmg", "cass", "caso", "vcb", "dbd", "ai-raws", "shr", "诸神",
    "天月", "雪飘", "白月", "星空", "花语", "轻之国度", "漫猫", "爱恋", "kita",
    "北宇治", "sweetsub", "霜庭", "动漫国", "天使动漫", "haruhana", "mce",
    "记录", "loli", "7³acg", "xy-sub", "comicat", "sakurato", "subsplease",
)

BAD_TOKENS = (
    "预告", "pv", "cm ", "ncop", "nced", "menu", "ost", "ova", "oad",
    "特典", "sp", "剧场版", "劇場版", "广告", "广告片段",
)
BATCH_BAD_TOKENS = ("合集", "全集", "总集篇", "總集篇", "Fin")
REJECT_QUALITY = ("cam", "ts版", "枪版", "槍版", "广告", "watermark", "水印")
QUALITY_POLICY = {
    "preference": [
        "clean_4k_restoration",
        "anime_10bit",
        "chinese_subtitles",
        "trusted_group",
        "resolution",
        "bitrate",
    ],
    "reject": ["CAM/TS/枪版/广告/水印", "VOSTFR-only"],
    "notes": "4K 修复/重制优先且需干净；动漫优先 10bit；中文字幕优先；可信字幕组优先；再按分辨率、码率/大小排序。",
}


# 发布站点常用繁体/旧字形，catalog 标题通常为简体。
_T2S = str.maketrans({a: b for a, b in (
    ("牆", "墙"), ("墻", "墙"), ("葉", "叶"), ("國", "国"), ("騎", "骑"),
    ("樹", "树"), ("雙", "双"), ("語", "语"), ("簡", "简"), ("體", "体"),
    ("內", "内"), ("異", "异"), ("轉", "转"), ("聖", "圣"), ("隱", "隐"),
    ("瞞", "瞒"), ("稱", "称"), ("號", "号"), ("劍", "剑"), ("龍", "龙"),
    ("門", "门"), ("夢", "梦"), ("樂", "乐"), ("園", "园"), ("劇", "剧"),
    ("場", "场"), ("傷", "伤"), ("戰", "战"), ("記", "记"), ("錄", "录"),
    ("戀", "恋"), ("愛", "爱"), ("與", "与"), ("這", "这"), ("來", "来"),
    ("遠", "远"), ("裡", "里"), ("為", "为"), ("於", "于"), ("從", "从"),
    ("們", "们"), ("個", "个"), ("會", "会"), ("說", "说"), ("對", "对"),
    ("錯", "错"), ("過", "过"), ("還", "还"), ("無", "无"), ("敵", "敌"),
    ("殺", "杀"), ("擊", "击"), ("頭", "头"), ("髮", "发"), ("東", "东"),
    ("車", "车"), ("話", "话"), ("電", "电"), ("視", "视"), ("聽", "听"),
    ("聲", "声"), ("區", "区"), ("間", "间"), ("時", "时"), ("節", "节"),
    ("實", "实"), ("際", "际"), ("線", "线"), ("組", "组"), ("緣", "缘"),
    ("狀", "状"), ("現", "现"), ("萬", "万"), ("歲", "岁"), ("醫", "医"),
    ("藥", "药"), ("術", "术"), ("師", "师"), ("學", "学"), ("邊", "边"),
    ("達", "达"), ("進", "进"), ("運", "运"), ("選", "选"), ("連", "连"),
    ("遊", "游"), ("製", "制"), ("產", "产"), ("業", "业"), ("鳥", "鸟"),
    ("魚", "鱼"), ("風", "风"), ("雲", "云"), ("飛", "飞"), ("點", "点"),
    ("傳", "传"), ("統", "统"), ("續", "续"), ("終", "终"), ("結", "结"),
    ("純", "纯"), ("級", "级"), ("約", "约"), ("紅", "红"), ("綠", "绿"),
    ("藍", "蓝"), ("銀", "银"), ("鐵", "铁"), ("鋼", "钢"), ("鐘", "钟"),
    ("長", "长"), ("開", "开"), ("關", "关"), ("陰", "阴"), ("陽", "阳"),
    ("靈", "灵"), ("響", "响"), ("頁", "页"), ("顯", "显"), ("類", "类"),
    ("動", "动"), ("勞", "劳"), ("裝", "装"), ("補", "补"), ("觸", "触"),
    ("認", "认"), ("識", "识"), ("證", "证"), ("讚", "赞"), ("賞", "赏"),
    ("價", "价"), ("質", "质"), ("購", "购"), ("買", "买"), ("賣", "卖"),
    ("讀", "读"), ("寫", "写"), ("畫", "画"), ("貓", "猫"), ("豬", "猪"),
    ("馬", "马"), ("雞", "鸡"), ("鴨", "鸭"), ("蟲", "虫"), ("貝", "贝"),
    ("發", "发"), ("滅", "灭"), ("燒", "烧"), ("熱", "热"), ("燈", "灯"),
    ("營", "营"), ("爭", "争"), ("權", "权"), ("勝", "胜"), ("負", "负"),
    ("敗", "败"), ("鬥", "斗"), ("勢", "势"), ("勵", "励"), ("勸", "劝"),
    ("戲", "戏"), ("觀", "观"), ("覺", "觉"), ("親", "亲"), ("絕", "绝"),
    ("讓", "让"), ("樣", "样"),
)})


def norm_title(s):
    s = str(s or "").translate(_T2S).lower()
    s = s.replace("：", ":").replace("（", "(").replace("）", ")")
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", s)
    s = re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]+", "", s)
    return s


def norm_title_loose(s):
    """Normalize while keeping text inside brackets (doujin/donghua feeds wrap the show name)."""
    s = str(s or "").translate(_T2S).lower()
    s = s.replace("：", ":").replace("（", "(").replace("）", ")")
    s = re.sub(r"[\[\]【】()（）]", " ", s)
    s = re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]+", "", s)
    return s


def alias_titles(work, meta_root=None):
    out = []
    for x in (work.get("title"), work.get("originaltitle")):
        x = str(x or "").strip()
        if x and x not in out:
            out.append(x)
    p = Path(meta_root or META) / str(work.get("path") or "") / "tvshow.nfo"
    try:
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for tag in ("title", "originaltitle"):
            m = re.search(rf"<{tag}>(.*?)</{tag}>", txt, re.S)
            if m:
                val = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S).strip()
                if val and val not in out:
                    out.append(val)
    except OSError:
        pass
    # Release sites often index a sequel under the base title (e.g.
    # "完美世界" instead of "完美世界 第六季").
    for x in list(out):
        base = re.sub(
            r"\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|Season\s*\d+|S\d+).*$",
            "", str(x or ""), flags=re.I).strip()
        if base and base not in out:
            out.append(base)
    return out


def search_titles(work, meta_root=None):
    """Titles to query: catalog/nfo titles first, then the season-stripped base title."""
    return [x for x in alias_titles(work, meta_root=meta_root) if str(x or "").strip()][:4]


def release_variants(title):
    t = str(title or "")
    out = [t]
    # 取 "/" 分开的译名片段
    for part in re.split(r"\s*/\s*", t):
        if part.strip():
            out.append(part.strip())
    # 去掉开头的 [字幕组] 标记
    stripped = re.sub(r"^\s*(?:[\[【][^\]】]{1,24}[\]】]\s*)+", "", t)
    if stripped and stripped != t:
        out.append(stripped)
    return out


def season_of(title):
    t = str(title or "")
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*季", t)
    if m:
        s = m.group(1)
        zh = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10}
        return int(s) if s.isdigit() else zh.get(s)
    m = re.search(r"\bS(\d{1,2})E\d{1,3}\b", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:season|s)\s*(\d{1,2})\b", t, re.I)
    return int(m.group(1)) if m else None


def pub_year(pub):
    m = re.search(r"(20\d{2})", str(pub or ""))
    return int(m.group(1)) if m else None


def title_relevant(work, release_title, pub="", meta_root=None):
    rel = str(release_title or "")
    nrel = norm_title(rel)
    loose = norm_title_loose(rel)
    if not nrel and not loose:
        return False
    aliases = [norm_title(x) for x in alias_titles(work, meta_root=meta_root) if norm_title(x)]
    if not aliases:
        return False
    ws = season_of(work.get("title") or "")
    rs = season_of(rel)
    if ws is not None and rs is not None and ws != rs:
        return False
    wy = work.get("year")
    ry = pub_year(pub)
    if ws is not None and rs is None and ry and wy:
        try:
            # Season-less titles from an older year are usually the previous
            # season of a long-running show; never attach them to a sequel.
            min_year = int(wy) if int(ws) > 1 else int(wy) - 1
        except (TypeError, ValueError):
            min_year = int(wy) - 1
        if ry < min_year or ry > int(wy) + 1:
            return False
    if wy and wy.isdigit() and ry and ry < int(wy) - 1:
        return False
    best = 0.0
    for a in aliases:
        if nrel and (a in nrel or nrel in a):
            return True
        if loose and len(a) >= 2 and (a in loose or (len(loose) >= 4 and loose in a)):
            return True
        for v in release_variants(rel):
            nv = norm_title(v)
            if not nv:
                continue
            if a in nv or nv in a:
                return True
            best = max(best, difflib.SequenceMatcher(None, a, nv).ratio())
    return best >= 0.52


SEASONLESS_DATE_DAYS = 30
_CATALOG_CACHE = {}


def _catalog_works(root):
    path = Path(root) / "catalog.json.gz"
    try:
        key = (str(Path(root).resolve()), path.stat().st_mtime_ns, path.stat().st_size)
    except OSError:
        return []
    if key in _CATALOG_CACHE:
        return _CATALOG_CACHE[key]
    try:
        data = json.loads(gzip.decompress(path.read_bytes()))
        works = data.get("works") or []
    except (OSError, ValueError):
        works = []
    _CATALOG_CACHE[key] = works
    return works


def _parse_date(value):
    text = str(value or "").strip()
    if not text:
        return None
    match = re.search(r"(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}", text)
    if match:
        parts = re.split(r"[-/]", match.group(0))
        try:
            return dt.date(int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            return None
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S", "%d %b %Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _base_series_title(title):
    return norm_title(re.sub(
        r"\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|Season\s*\d+|S\d+|Part\s*\d+).*$",
        "", str(title or ""), flags=re.I).strip())


def _absolute_season(work):
    declared = season_of(work.get("title") or "")
    if declared:
        return declared
    rows = [s for s in (work.get("seasons") or []) if isinstance(s, dict)]
    if len(rows) == 1:
        try:
            return int(rows[0].get("season") or 1)
        except (TypeError, ValueError):
            return None
    return None


def _bgm_mapping(root, work, absolute):
    path = Path(root) / "bangumi_tmdb.json"
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    tmdb = str(work.get("tmdb") or "").strip()
    for bid, row in (data.items() if isinstance(data, dict) else ()):
        if not isinstance(row, dict):
            continue
        targets = row.get("targets") if isinstance(row.get("targets"), list) else []
        if not tmdb or not any(isinstance(t, dict) and str(t.get("id") or "") == tmdb
                               for t in targets):
            continue
        for rule in row.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            try:
                season = int(rule.get("season") or 0)
                start = int(rule.get("start") or 0)
                ep_start = int(rule.get("episodeStart") or 0)
            except (TypeError, ValueError):
                continue
            if season == absolute and start >= ep_start >= 1:
                return start - ep_start
    return 0


def episode_offset(root, work):
    absolute = _absolute_season(work)
    if not absolute or absolute <= 1:
        return 0
    tmdb = str(work.get("tmdb") or "").strip()
    base = _base_series_title(work.get("title"))
    counts = {}
    for other in _catalog_works(root):
        if not isinstance(other, dict):
            continue
        oid = str(other.get("id") or "")
        if oid and oid == str(work.get("id") or ""):
            continue
        other_tmdb = str(other.get("tmdb") or "").strip()
        if tmdb and other_tmdb:
            if other_tmdb != tmdb:
                continue
        elif base:
            if _base_series_title(other.get("title")) != base:
                continue
        else:
            continue
        other_abs = _absolute_season(other)
        if not other_abs or other_abs >= absolute:
            continue
        rows = [s for s in (other.get("seasons") or []) if isinstance(s, dict)]
        count = 0
        for row in rows:
            try:
                row_season = int(row.get("season") or 1)
            except (TypeError, ValueError):
                continue
            if len(rows) == 1 or row_season == other_abs:
                count = max(count, len(row.get("episodes") or []))
        if count:
            counts[other_abs] = max(counts.get(other_abs, 0), count)
    offset = sum(counts.get(s, 0) for s in range(1, absolute))
    if offset:
        return offset
    return _bgm_mapping(root, work, absolute)


def _season_episode_info(work, season):
    out = {}
    for row in work.get("seasons") or []:
        if not isinstance(row, dict):
            continue
        try:
            row_season = int(row.get("season") or 1)
        except (TypeError, ValueError):
            continue
        if row_season != int(season):
            continue
        for ep in row.get("episodes") or []:
            if not isinstance(ep, dict):
                continue
            try:
                number = int(ep.get("ep") or ep.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if number > 0:
                out[number] = _parse_date(ep.get("aired"))
    return out


def resolve_release(work, title, seasons, ep, pub=None, offset=0):
    rel_season = season_of(title)
    if rel_season is not None:
        season = rel_season
        if len(seasons) == 1:
            internal = next(iter(seasons))
            declared = season_of(work.get("title") or "")
            if declared and declared != internal:
                season = internal if rel_season == declared else rel_season
        if season not in seasons:
            return None
        return season, ep
    if len(seasons) != 1:
        return None
    internal = next(iter(seasons))
    declared = season_of(work.get("title") or "") or internal
    if declared > 1:
        info = _season_episode_info(work, internal)
        max_ep = max(info) if info else 300
        candidates = []
        if offset > 0:
            mapped = ep - offset
            if mapped >= 1 and (not info or mapped in info):
                candidates.append(mapped)
        if ep >= 1 and (not info or ep in info):
            candidates.append(ep)
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            return None
        pub_date = _parse_date(pub)
        if pub_date is not None and info:
            scored = []
            for candidate in candidates:
                aired = info.get(candidate)
                if aired is None:
                    continue
                scored.append((abs((pub_date - aired).days), candidate))
            if scored:
                scored.sort(key=lambda x: (x[0], x[1]))
                if scored[0][0] > SEASONLESS_DATE_DAYS:
                    return None
                return internal, scored[0][1]
        if offset > 0:
            if ep > max_ep:
                mapped = ep - offset
                if mapped >= 1 and (not info or mapped in info):
                    return internal, mapped
                return None
            if pub_date is None:
                return None
            return internal, candidates[0] if len(candidates) == 1 else None
        return None
    return internal, ep


def parse_range(title):
    t = str(title or "")
    # 「Season 2 - 33」「S2 - 12」里的季号-集号不是集数范围，先剔除避免误判为合集
    t_clean = re.sub(r"(?i)\b(?:season|s)\s*\d{1,2}\s*[-~]\s*\d{1,3}\b", " ", t)
    m = re.search(r"S\d+E(\d{1,3})\s*[-~]\s*E?(\d{1,3})", t_clean, re.I)
    if not m:
        m = re.search(r"(?<![0-9])(\d{1,3})\s*[-~]\s*(\d{1,3})(?![0-9])", t_clean)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a < b <= 300:
            return a, b
    if any(x in t for x in ("全集", "合集", "合集", "Fin", "完结")):
        return None
    return None


def is_batch(title):
    t = str(title or "")
    if parse_range(t):
        return True
    return any(x in t for x in BATCH_BAD_TOKENS)


def reject_release(title, batch=False):
    low = str(title or "").lower()
    t = str(title or "")
    if any(x in low for x in REJECT_QUALITY):
        return True
    for b in BAD_TOKENS:
        if b == "sp":
            if re.search(r"(?<![a-z])sp(?![a-z])", low):
                return True
        elif b in low:
            return True
    # batch markers stay in BAD_TOKENS only for the single-episode matcher;
    # callers pass batch=True so season packs are not rejected here.
    if "vostfr" in low and not any(x in t for x in ("简", "繁", "中字", "中文字幕", "内嵌", "内封", "双语")):
        return True
    return False


def quality_info(title):
    t = str(title or "")
    low = t.lower()
    sc = 0
    q = {}
    reasons = []
    if "2160p" in low or "4k" in low:
        sc += 1000
        q["resolution"] = "2160p"
        reasons.append("4K/2160p")
    elif "1080p" in low or "1080" in low:
        sc += 500
        q["resolution"] = "1080p"
        reasons.append("1080p")
    elif "720p" in low:
        sc += 150
        q["resolution"] = "720p"
        reasons.append("720p")
    elif "480p" in low:
        sc += 30
        q["resolution"] = "480p"
        reasons.append("480p")
    if any(x in low for x in ("10bit", "hi10", "ma10")):
        sc += 160
        q["bit_depth"] = 10
        reasons.append("10bit")
    elif "8bit" in low:
        q["bit_depth"] = 8
    if "hevc" in low or "x265" in low or "h.265" in low:
        sc += 25
        q["video_codec"] = "HEVC"
        reasons.append("HEVC")
    elif "avc" in low or "x264" in low or "h.264" in low:
        q["video_codec"] = "AVC"
    if "bdrip" in low or "bd-rip" in low or re.search(r"\bbd\b", low):
        sc += 80
        q["media"] = "BDRip"
        reasons.append("BDRip")
    elif "webrip" in low or "web-dl" in low or "webdl" in low or "web dl" in low:
        sc += 50
        q["media"] = "WEB-DL"
        reasons.append("WEB-DL")
    if any(x in t for x in ("简", "繁", "中字", "中文字幕", "简体", "繁体", "内嵌", "内封")):
        sc += 70
        q["subtitles"] = "中文"
        reasons.append("中文字幕")
    if any(x in t for x in ("双语", "双語", "简日", "繁日", "简繁", "繁简")):
        sc += 20
        reasons.append("双语/多语")
    if "4k" in low and any(x in t for x in ("修复", "修復", "重制", "重製", "remaster")):
        sc += 300
        reasons.append("4K修复/重制")
    grp = ""
    m = re.match(r"\s*[\[【]([^\]】]{1,32})[\]】]", t)
    if m:
        grp = m.group(1)
        q["group"] = grp
        if any(g in grp.lower() for g in TRUSTED_GROUPS):
            sc += 50
            reasons.append("可信字幕组")
    return sc, q, reasons


def candidate_from_item(source, item, ep, batch=False, ep_range=None, season=1):
    title = str(item.get("title") or "").strip()
    if not title or reject_release(title):
        return None
    torrent = str(item.get("torrent") or "").strip()
    infohash = str(item.get("infohash") or "").strip()
    magnet = torrent if torrent.startswith("magnet:") else ""
    if not magnet and infohash:
        dn = urllib.parse.quote(title[:80])
        magnet = f"magnet:?xt=urn:btih:{infohash}&dn={dn}"
    if not magnet and torrent and not torrent.startswith("http"):
        return None
    if not magnet and not (torrent.startswith("http://") or torrent.startswith("https://")):
        return None
    sc, q, reasons = quality_info(title)
    size = item.get("size")
    try:
        size = int(size) if size else None
    except Exception:
        size = None
    out = {
        "source": source["id"],
        "season": int(season or 1),
        "release_title": title,
        "magnet": magnet,
        "infohash": infohash,
        "torrent_url": "" if magnet else torrent,
        "size": size or 0,
        "pub": str(item.get("pub") or ""),
        "score": sc,
        "quality": q,
    }
    if batch:
        out["batch"] = True
        out["episode_range"] = list(ep_range) if ep_range else None
    else:
        out["episode"] = ep
    return out


def search_one(source, title, mikan_base_url="", timeout=None, retries=3):
    if source["id"] == "mikan_cn":
        return engine.mikan_search(title, log=lambda m: None,
                                   base_url=mikan_base_url or source["url"],
                                   timeout=timeout, retries=retries)
    if source["id"] == "dmhy":
        return engine.dmhy_search(title, log=lambda m: None, base_url=source["url"],
                                  timeout=timeout, retries=retries)
    if source["id"] == "acg_rip":
        return engine.acg_rip_search(title, log=lambda m: None, base_url=source["url"],
                                     timeout=timeout, retries=retries)
    if source["id"] == "nyaa":
        return engine.nyaa_search(title, log=lambda m: None, base_url=source["url"],
                                  timeout=timeout, retries=retries)
    return []


def collect_work(work, mikan_base_url="", timeout=None, retries=3, skip_sources=() ,
                 meta_root=None, bilibili_cookies=""):
    wid = str(work.get("id") or "")
    title = str(work.get("title") or "")
    episodes = {}
    batches = []
    errors = []
    source_stats = {}
    expected = {}
    for sn in (work.get("seasons") or []):
        try:
            expected[int(sn.get("season") or 1)] = len(sn.get("episodes") or [])
        except Exception:
            pass

    queries = search_titles(work, meta_root=meta_root)
    root = Path(meta_root or META)
    season_numbers = set(expected)
    offset = episode_offset(root, work)
    wanted_bili = set()
    for sn in (work.get("seasons") or []):
        if not isinstance(sn, dict):
            continue
        try:
            sn_num = int(sn.get("season") or 1)
        except (TypeError, ValueError):
            sn_num = 1
        for e in sn.get("episodes") or []:
            try:
                wanted_bili.add((sn_num, int(e.get("ep") or 0)))
            except (TypeError, ValueError):
                continue
    bili_active = (any(s.get("id") == "bilibili" for s in SOURCES)
                   and "bilibili" not in skip_sources)
    rss_sources = [s for s in SOURCES if s.get("id") != "bilibili"]

    def query_src(src):
        if src["id"] in skip_sources:
            return src, [], ""
        collected = []
        seen = set()
        errors = []
        for query in queries:
            try:
                got = search_one(src, query, mikan_base_url=mikan_base_url,
                                 timeout=timeout, retries=retries)
            except Exception as e:                  # noqa: BLE001
                errors.append(f"{src['id']}: {str(e)[:80]}")
                continue
            for item in got or []:
                key = (str(item.get("title") or ""), str(item.get("torrent") or ""),
                       str(item.get("link") or ""))
                if key in seen:
                    continue
                seen.add(key)
                collected.append(item)
        return src, collected, "; ".join(errors)

    def collect_bili():
        if not bili_active or not wanted_bili:
            return {}, ""
        try:
            got, errs = vbili.collect_for_work(
                work, aliases=queries, wanted=wanted_bili,
                cookies=bilibili_cookies or "", quality_fn=quality_info,
                log=lambda m: None)
            return got, "; ".join(errs)
        except Exception as exc:                      # noqa: BLE001
            return {}, f"bilibili: {str(exc)[:80]}"

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, len(rss_sources) + 1)) as qpool:
        rss_futs = [qpool.submit(query_src, src) for src in rss_sources]
        bili_fut = qpool.submit(collect_bili) if bili_active else None
        results = [fut.result() for fut in rss_futs]
        bili_found, bili_err = bili_fut.result() if bili_fut else ({}, "")
    for src, items, err in results:
        if err:
            errors.append(err)
        kept = 0
        for it in items:
            rt = str(it.get("title") or "")
            if not title_relevant(work, rt, it.get("pub") or "", meta_root=meta_root):
                continue
            batch_release = is_batch(rt)
            if reject_release(rt, batch=batch_release):
                continue
            if batch_release:
                rg = parse_range(rt)
                ws0 = season_of(title)
                rs0 = season_of(rt)
                season0 = ws0 if ws0 is not None else (rs0 if rs0 is not None else 1)
                c = candidate_from_item(src, it, None, batch=True, ep_range=rg, season=season0)
                if c:
                    batches.append(c)
                    kept += 1
                continue
            ep = engine.parse_ep(rt)
            if not ep or ep < 1 or ep > 300:
                continue
            resolved = resolve_release(work, rt, season_numbers, ep,
                                       pub=it.get("pub") or "", offset=offset)
            if resolved is None:
                continue
            season, ep = resolved
            if expected and season in expected and expected[season] and ep > expected[season]:
                continue
            c = candidate_from_item(src, it, ep, season=season)
            if not c:
                continue
            episodes.setdefault(str(season), {}).setdefault(str(ep), []).append(c)
            kept += 1
        source_stats[src["id"]] = kept
    if bili_err:
        errors.append(bili_err)
    kept_bili = 0
    for (b_sn, b_ep), cands in sorted((bili_found or {}).items()):
        for cand in cands or []:
            episodes.setdefault(str(b_sn), {}).setdefault(str(b_ep), []).append(cand)
            kept_bili += 1
    if bili_active:
        source_stats["bilibili"] = kept_bili

    def dedupe(lst, limit=3):
        seen = set()
        out = []
        for c in sorted(lst, key=lambda x: (x.get("score", 0), x.get("size") or 0), reverse=True):
            key = (c.get("source"), norm_title(c.get("release_title"))) or c.get("release_title")
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
            if len(out) >= limit:
                break
        return out

    out_seasons = {}
    for s_key, eps_map in episodes.items():
        out_eps = {}
        for ep, cands in eps_map.items():
            cands = dedupe(cands, limit=3)
            if not cands:
                continue
            out_eps[ep] = {"default_index": 0, "sources": cands}
        if out_eps:
            out_seasons[s_key] = {"episodes": out_eps}
    batches = dedupe(batches, limit=5)
    ep_count = sum(len(x.get("episodes") or {}) for x in out_seasons.values())
    return wid, {
        "title": title,
        "year": str(work.get("year") or ""),
        "tmdb": str(work.get("tmdb") or ""),
        "path": str(work.get("path") or ""),
        "seasons": out_seasons,
        "batches": batches,
        "stats": {"sources": source_stats, "season_count": len(out_seasons),
                  "episode_count": ep_count, "batch_count": len(batches), "errors": errors},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--bilibili-cookies",
                    default=(os.environ.get("ANIFIN_BILI_COOKIES")
                             or os.environ.get("BILIBILI_COOKIES") or ""),
                    help="optional Bilibili login cookies; anonymous buvid is used by default")
    args = ap.parse_args()
    cat = json.loads(gzip.open(CATALOG, "rb").read())["works"]
    if args.limit:
        cat = cat[:args.limit]
    out_path = Path(args.out)
    data = None
    if args.resume and out_path.exists():
        try:
            data = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if not data:
        data = {"schema": SCHEMA_VERSION, "generated_at": "", "quality_policy": QUALITY_POLICY, "works": {}}
    works = data.setdefault("works", {})
    done = set(works.keys()) if args.resume else set()
    todo = [w for w in cat if str(w.get("id") or "") not in done]
    print(f"works total={len(cat)} done={len(done)} todo={len(todo)} workers={args.workers}", flush=True)
    t0 = time.time()
    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(collect_work, w,
                            bilibili_cookies=args.bilibili_cookies): w for w in todo}
        for fut in concurrent.futures.as_completed(futs):
            w = futs[fut]
            try:
                wid, rec = fut.result()
            except Exception as e:                  # noqa: BLE001
                wid = str(w.get("id") or "")
                rec = {"title": str(w.get("title") or ""), "episodes": {}, "batches": [],
                       "stats": {"errors": [str(e)[:120]]}}
            works[wid] = rec
            completed += 1
            if completed % 20 == 0 or completed == len(todo):
                data["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                tmp = out_path.with_suffix(out_path.suffix + ".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, out_path)
                eps = sum(sum(len(se.get("episodes") or {}) for se in (v.get("seasons") or {}).values())
                          for v in works.values())
                bt = sum(len(v.get("batches") or []) for v in works.values())
                print(f"{completed}/{len(todo)} works={len(works)} eps={eps} batches={bt} "
                      f"{out_path.stat().st_size/1024/1024:.1f}MB elapsed={int(time.time()-t0)}s", flush=True)
    data["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    out_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    eps = sum(sum(len(se.get("episodes") or {}) for se in (v.get("seasons") or {}).values())
              for v in works.values())
    bt = sum(len(v.get("batches") or []) for v in works.values())
    print(f"DONE works={len(works)} eps={eps} batches={bt} size={out_path.stat().st_size/1024/1024:.1f}MB", flush=True)


if __name__ == "__main__":
    main()
