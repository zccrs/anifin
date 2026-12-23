"""追番下载引擎：找源（蜜柑 / Nyaa）→ 懒猫下载器或 115 离线下载 → 生成 strm → 刷 Jellyfin"""
import timing
import config as C
import base64, hashlib, json, os, re, threading, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import library
import source_sites
import download_sources as DS
import video_store
import lazy_drive
import videolayout as VL
import vbili
import meta_layout as ML
import task_state as TS
import download_history

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ChaseAnime/1.0"
VIDEO_EXT = (".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")

STATE = {"running": False, "last_run": 0, "last_result": None, "log": []}
RUN_LOCK = threading.RLock()


def _byte_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _log(msg):
    line = f"[{time.strftime('%F %T')}] {msg}"
    STATE["log"].append(line)
    del STATE["log"][:-100]
    print(line, flush=True)


def _done_notify_title(work, task):
    wt = str((work or {}).get("title") or (task or {}).get("title") or "")
    lib = str((work or {}).get("library") or (task or {}).get("library") or "")
    if lib == "电影":
        title = f"《{wt}》下载完成"
    else:
        try:
            sn = int((task or {}).get("season") or 1)
        except (TypeError, ValueError):
            sn = 1
        title = f"《{wt}》第{sn}季 第{(task or {}).get('ep') or '?'}集 下载完成"
    if (task or {}).get("trial"):
        title += "（单集点播）"
    return title


def _get(url, timeout=None, headers=None, retries=3):
    """带重试：蜜柑/nyaa 偶发 SSL EOF / 连接重置，不重试会误判“没找到发布源”"""
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = None
    for i in range(retries):
        try:
            rq = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()
        except Exception as e:                      # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise last


# ---------------- 种子 / infohash ----------------
def _bdecode(data, i=0):
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out, i = {}, i + 1
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError("bad bencode")


def infohash_of_torrent(raw: bytes) -> str:
    """从 .torrent 字节算 btih（sha1 of bencoded info dict）"""
    try:
        # 找到 info 字典的原始字节范围
        i = raw.index(b"4:info") + 6
        depth, j = 0, i
        if raw[j:j + 1] == b"d":
            depth, j = 1, j + 1
            while depth > 0:
                ch = raw[j:j + 1]
                if ch == b"d" or ch == b"l":
                    depth += 1
                    j += 1
                elif ch == b"e":
                    depth -= 1
                    j += 1
                elif ch == b"i":
                    j = raw.index(b"e", j) + 1
                elif ch.isdigit():
                    k = raw.index(b":", j)
                    n = int(raw[j:k])
                    j = k + 1 + n
                else:
                    return ""
        info_bytes = raw[i:j]
        return hashlib.sha1(info_bytes).hexdigest()
    except Exception:
        try:
            d, _ = _bdecode(raw)
            info = d.get(b"info")
            if isinstance(info, dict):
                return hashlib.sha1(b"d" + b"".join(
                    _bencode(k) + _bencode(v) for k, v in sorted(info.items())) + b"e").hexdigest()
        except Exception:
            pass
        return ""


def _bencode(v):
    if isinstance(v, int):
        return b"i" + str(v).encode() + b"e"
    if isinstance(v, bytes):
        return str(len(v)).encode() + b":" + v
    if isinstance(v, str):
        b = v.encode()
        return str(len(b)).encode() + b":" + b
    if isinstance(v, list):
        return b"l" + b"".join(_bencode(x) for x in v) + b"e"
    if isinstance(v, dict):
        return b"d" + b"".join(_bencode(k) + _bencode(x) for k, x in sorted(v.items())) + b"e"
    return b""


# ---------------- 解析标题 ----------------
BAD_TOKENS = ("剧场版", "總集篇", "总集篇", "OVA", "OAD", "SP", "特典", "Movie", "映画", "合集", "全集")


def parse_ep(title: str):
    """从发布标题里猜集号"""
    if any(b.lower() in title.lower() for b in BAD_TOKENS):
        return None
    m = re.search(r"S\d+E(\d+)", title, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*(\d{1,4})\s*[话集話]", title)
    if m:
        return int(m.group(1))
    m = re.search(r"[-–—]\s*(\d{1,4})\s*(?:[\[\(（]|$)", title)
    if m:
        return int(m.group(1))
    # 蜜柑常见多语言标题：`番名 05|ロメリア... 05❘Romelia... 05(1080P)`
    m = re.search(r"(?:^|[\s\]】])(\d{1,4})(?=\s*[|｜❘])", title)
    if m:
        return int(m.group(1))
    # 常见 `番名 12 [1080P]` / `番名 12 (1080P)` / `番名 12`
    m = re.search(r"\s(\d{1,4})\s*(?=[\[\(（【]|$)", title)
    if m:
        return int(m.group(1))
    ms = re.findall(r"[\[\(（【](\d{1,4})[\]\)）】]", title)
    for x in reversed(ms):
        n = int(x)
        if 1 <= n <= 400:
            return n
    return None


QUAL_ORDER = ["2160p", "4K", "1080p", "1080P", "720p", "BDRip", "WebRip", "WEB-DL",
              "Hi10", "10bit", "HEVC", "x265", "AVC", "x264", "FLAC", "AAC"]


def score(title: str):
    """质量打分：分辨率 >> 10bit/编码 > 字幕等"""
    low = title.lower()
    sc = 0
    if "2160p" in low or "4k" in low:
        sc += 100
    if "1080p" in low:
        sc += 60
    if "720p" in low:
        sc += 10
    if "10bit" in low or "hi10" in low or "ma10" in low:
        sc += 15
    if "hevc" in low or "x265" in low:
        sc += 8
    if "bdrip" in low:
        sc += 20
    elif "webrip" in low or "web-dl" in low or "webdl" in low:
        sc += 12
    if "简" in title or "繁" in title or "中字" in title or "内嵌" in title or "内封" in title:
        sc += 10
    if "双语" in title or "简日" in title or "简繁" in title:
        sc += 4
    return sc


def _item_episode(it):
    ep = it.get("ep")
    if ep is None:
        ep = parse_ep(str(it.get("title") or it.get("release_title") or ""))
    try:
        return int(ep) if ep is not None else None
    except (TypeError, ValueError):
        return None


def _item_group(it) -> str:
    q = it.get("quality")
    g = q.get("group") if isinstance(q, dict) else ""
    if not g:
        t = str(it.get("release_title") or it.get("title") or "")
        m = re.match(r"[\[【]([^\]】]{1,64})[\]】]", t)
        if m:
            g = m.group(1)
        elif "/" in t:
            g = t.split("/", 1)[0].strip()[:64]
    if not g:
        g = "source:" + str(it.get("source") or "unknown")
    return re.sub(r"\s+", " ", str(g)).strip() or "source:unknown"


def _item_score(it) -> float:
    sc = it.get("score")
    if sc is None:
        sc = score(str(it.get("release_title") or it.get("title") or ""))
    try:
        return float(sc)
    except (TypeError, ValueError):
        return 0.0


def _season_expected_eps(work, season):
    """已播出集号集合：已完结番=整季；连载中=只算已经播出的集，未播的不扣分。"""
    all_eps = []
    released = []
    undated = []
    future = False
    today = time.strftime("%F")
    for sn in (work.get("seasons") or []):
        try:
            if int(sn.get("season") or 1) != int(season):
                continue
        except (TypeError, ValueError):
            continue
        for e in (sn.get("episodes") or sn.get("eps") or []):
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            all_eps.append(ep)
            aired = str(e.get("aired") or "")[:10]
            if not aired:
                undated.append(ep)
            elif aired > today:
                future = True
            else:
                released.append(ep)
    if future:
        return set(released)
    if released or undated:
        return set(released) | set(undated)
    return set(all_eps)


def choose_series_source(items, preferred="", expected_eps=None):
    """按整季候选覆盖率选一个统一来源；不完整的零散高清资源降权。"""
    groups = {}
    exp = set(int(x) for x in (expected_eps or []) if str(x).strip())
    all_eps = set(exp)
    for it in items:
        ep = _item_episode(it)
        if not ep:
            continue
        all_eps.add(ep)
        g = _item_group(it)
        sc = _item_score(it)
        b = groups.setdefault(g, {})
        if ep not in b or sc > b[ep][0]:
            b[ep] = (sc, it)
    if not groups:
        return "", {"groups": 0, "total": 0, "coverage": 0, "avg": 0.0, "full": False}
    total = len(all_eps)
    pref = str(preferred or "").strip().lower()
    rows = []
    for g, eps in groups.items():
        cov = len([e for e in eps if e in all_eps])
        avg = sum(v[0] for v in eps.values()) / max(1, len(eps))
        full = cov == total
        prefer_full = bool(pref) and g.strip().lower() == pref and full
        rows.append(((1 if prefer_full else 0, 1 if full else 0,
                      (cov / total if total else 0.0), avg), g, cov, avg, full))
    rows.sort(key=lambda x: x[0], reverse=True)
    _, g, cov, avg, full = rows[0]
    return g, {"groups": len(groups), "total": total, "coverage": cov,
               "avg": avg, "full": full}


def _normalize_season_items(items, work, season):
    """把绝对集号（多季作品总集编号）换算为本季集号，并丢弃超出本季的条目。"""
    seasons = work.get("seasons") or []
    before = 0
    total = 0
    for sn in seasons:
        try:
            n = int(sn.get("season") or 1)
        except (TypeError, ValueError):
            continue
        cnt = len(sn.get("episodes") or sn.get("eps") or [])
        if n < int(season):
            before += cnt
        elif n == int(season):
            total = cnt
    out = []
    for it in items or []:
        ep = _item_episode(it)
        if not ep:
            continue
        if total and ep > total:
            mapped = ep - before
            if 1 <= mapped <= total:
                it = dict(it)
                it["ep"] = mapped
            else:
                continue
        out.append(it)
    return out


def _items_from_sidecars(side, season_filter=None):
    out = []
    for src in list(side or []):
        if not isinstance(src, dict):
            continue
        sn = src.get("season")
        if season_filter is not None and sn is not None:
            try:
                if int(sn) != int(season_filter):
                    continue
            except (TypeError, ValueError):
                pass
        ep = src.get("episode") if src.get("episode") is not None else src.get("ep")
        if ep is None:
            ep = parse_ep(str(src.get("release_title") or src.get("title") or ""))
        if ep is None:
            continue
        out.append({
            "title": src.get("release_title") or src.get("title") or "",
            "torrent": src.get("magnet") or src.get("torrent_url") or src.get("torrent") or "",
            "torrent_url": src.get("torrent_url") or "",
            "torrent_b64": src.get("torrent_b64") or "",
            "magnet": src.get("magnet") or "",
            "infohash": src.get("infohash") or "",
            "size": src.get("size") or 0,
            "ep": int(ep),
            "season": sn,
            "source": src.get("source") or "",
            "quality": src.get("quality"),
            "score": src.get("score"),
        })
    return out


def group_of(title: str) -> str:
    m = re.match(r"[\[【]([^\]】]{1,24})[\]】]", title)
    if m:
        return m.group(1)
    if "/" in title:
        return title.split("/")[0][:24].strip()
    return ""


# ---------------- 源 ----------------
def _magnet_infohash(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""))
    if not m:
        return ""
    h = m.group(1)
    if len(h) == 32:
        try:
            h = base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return h.lower() if len(h) == 40 and re.fullmatch(r"[0-9a-fA-F]{40}", h) else ""


def _rss_items(xml_bytes):
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        t = (it.findtext("title") or "").strip()
        enc = it.find("enclosure")
        torrent = enc.get("url") if enc is not None else ""
        infohash = ""
        for child in it:
            if child.tag.endswith("infoHash") and child.text:
                infohash = child.text.strip()
        if torrent.startswith("magnet:") and not infohash:
            infohash = _magnet_infohash(torrent)
        link = (it.findtext("link") or "").strip()
        if link.endswith(".torrent") and not torrent:
            torrent = link
        if torrent.startswith("magnet:") and not infohash:
            infohash = _magnet_infohash(torrent)
        pub = (it.findtext("pubDate") or "").strip()
        if not pub:
            chp = next((c for c in it.iter() if c.tag.endswith("pubDate") and c.text), None)
            if chp is not None:
                pub = chp.text.strip()
        size = 0
        if enc is not None:
            try:
                size = int(str(enc.get("length") or "0").strip() or 0)
            except Exception:
                size = 0
        for c in it.iter():
            if c.tag.endswith("contentLength") and c.text and not size:
                try:
                    size = int(c.text.strip())
                except Exception:
                    pass
        out.append({"title": t, "torrent": torrent, "infohash": infohash, "pub": pub, "size": size})
    # Atom 使用命名空间、entry 和带 href 的 link。
    for entry in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "entry"):
        fields = {e.tag.rsplit("}", 1)[-1]: (e.text or "").strip() for e in entry}
        links = [e for e in entry if e.tag.rsplit("}", 1)[-1] == "link"]
        torrent = ""
        for link in links:
            href = link.get("href") or ""
            if link.get("rel") == "enclosure" or href.startswith("magnet:") or href.endswith(".torrent"):
                torrent = href
                break
        ih = fields.get("infoHash") or fields.get("infohash") or _magnet_infohash(torrent)
        out.append({"title": fields.get("title", ""), "torrent": torrent, "infohash": ih,
                    "pub": fields.get("published") or fields.get("updated") or "", "size": 0})
    return out


def _source_cfg(cfg, key):
    src = (cfg.get("sources") or {}).get(key) or {}
    return src if isinstance(src, dict) else {}


def source_base(cfg, key, default):
    v = _source_cfg(cfg, key)
    base = str(v.get("base_url") or "").strip().rstrip("/")
    return base or default


def source_enabled(cfg, key, default=True):
    v = _source_cfg(cfg, key)
    return bool(v.get("enabled", default))


def mikan_search(name, log=_log, base_url="https://mikanime.tv"):
    base = (base_url or "https://mikanime.tv").rstrip("/")
    url = base + "/RSS/Search?searchstr=" + urllib.parse.quote(name)
    try:
        return _rss_items(_get(url, timeout=timing.seconds("search_seconds")))
    except Exception as e:                          # noqa: BLE001
        log(f"蜜柑搜索失败 {name}: {str(e)[:60]}")
        return []


def nyaa_search(name, log=_log, base_url="https://nyaa.si"):
    base = (base_url or "https://nyaa.si").rstrip("/")
    url = base + "/?page=rss&q=" + urllib.parse.quote(name) + "&c=1_2"
    try:
        return _rss_items(_get(url, timeout=timing.seconds("search_seconds")))
    except Exception as e:                          # noqa: BLE001
        log(f"Nyaa 搜索失败 {name}: {str(e)[:60]}")
        return []


def dmhy_search(name, log=_log, base_url="https://www.dmhy.org"):
    base = (base_url or "https://www.dmhy.org").rstrip("/")
    url = base + "/topics/rss/rss.xml?keyword=" + urllib.parse.quote(name)
    try:
        return _rss_items(_get(url, timeout=timing.seconds("search_seconds")))
    except Exception as e:                          # noqa: BLE001
        log(f"动漫花园搜索失败 {name}: {str(e)[:60]}")
        return []


def acg_rip_search(name, log=_log, base_url="https://acg.rip"):
    base = (base_url or "https://acg.rip").rstrip("/")
    url = base + "/.xml?term=" + urllib.parse.quote(name)
    try:
        return _rss_items(_get(url, timeout=timing.seconds("search_seconds")))
    except Exception as e:                          # noqa: BLE001
        log(f"ACG.RIP 搜索失败 {name}: {str(e)[:60]}")
        return []


def rss_search(name, url_tpl, log=_log, label="自定义 RSS"):
    """通用 RSS/Atom 搜索源：url_tpl 用 {query} 占位；没有占位则自动追加 q= 参数。"""
    q = urllib.parse.quote(name)
    tpl = str(url_tpl or "").strip()
    if not tpl:
        return []
    if "{query}" in tpl:
        url = tpl.replace("{query}", q)
    else:
        url = tpl + ("&" if "?" in tpl else "?") + "q=" + q
    try:
        return _rss_items(_get(url, timeout=timing.seconds("search_seconds")))
    except Exception as e:                          # noqa: BLE001
        log(f"{label} 搜索失败 {name}: {str(e)[:60]}")
        return []


def search_site(cfg, sid, name, log=_log):
    site = source_sites.by_id(sid)
    if not site:
        return []
    base = source_base(cfg, sid, site["url"])
    kind = site.get("kind")
    if kind == "mikan":
        return mikan_search(name, log=log, base_url=base)
    if kind == "dmhy":
        return dmhy_search(name, log=log, base_url=base)
    if kind == "acg_rip":
        return acg_rip_search(name, log=log, base_url=base)
    if kind == "nyaa":
        return nyaa_search(name, log=log, base_url=base)
    return []


def collect_sources(cfg, name, chans, log=_log):
    """按用户渠道选择并发查询内置来源与自定义 RSS 来源。"""
    chans = list(chans or [])
    all_sources = not chans
    mounts = any(str(c).startswith("mount:") for c in chans)
    jobs = []
    for site in source_sites.BUILTIN_SOURCES:
        sid = site["id"]
        if not source_enabled(cfg, sid):
            continue
        include = (all_sources or sid in chans or
                   (sid in ("mikan_cn", "mikan") and
                    ("mikan" in chans or "bilibili" in chans or mounts)))
        if include:
            jobs.append((site["name"], lambda _sid=sid: search_site(cfg, _sid, name, log=log)))
    for cs in ((cfg.get("sources") or {}).get("custom") or []):
        if not isinstance(cs, dict) or cs.get("enabled") is False:
            continue
        cid = str(cs.get("id") or cs.get("name") or "").strip()
        tpl = str(cs.get("url") or "").strip()
        if not cid or not tpl:
            continue
        if all_sources or ("src:" + cid) in chans or cid in chans:
            label = "自定义源 " + str(cs.get("name") or cid)[:20]
            jobs.append((label, lambda _tpl=tpl, _label=label: rss_search(name, _tpl, log=log, label=_label)))
    if not jobs:
        return []
    out = []
    with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as pool:
        futures = [pool.submit(fn) for _, fn in jobs]
        for (label, _), fut in zip(jobs, futures):
            try:
                got = fut.result()
            except Exception as e:                  # noqa: BLE001
                log(f"{label} 搜索异常: {str(e)[:60]}")
                got = []
            if got:
                log(f"来源 {label}: {len(got)} 条")
            out.extend(got)
    return out


# ---------------- 115 离线 ----------------
def _client(cookies):
    import v115
    return v115.client(cookies)


def _magnet(infohash, name):
    dn = urllib.parse.quote(name)
    return f"magnet:?xt=urn:btih:{infohash}&dn={dn}"


def _resolve_infohash(item):
    """解析条目 infohash：优先直接用，其次磁力，再下 .torrent 或解 base64 种子。"""
    if item.get("infohash"):
        return str(item["infohash"]).lower()
    if item.get("magnet"):
        ih = _magnet_infohash(item.get("magnet"))
        if ih:
            return ih
    if item.get("torrent_b64"):
        try:
            raw = base64.b64decode(item["torrent_b64"])
            ih = infohash_of_torrent(raw)
            if ih:
                return ih
        except Exception:
            pass
    torrent = item.get("torrent") or item.get("torrent_url") or ""
    if torrent.startswith("magnet:"):
        return _magnet_infohash(torrent)
    if torrent:
        try:
            raw = _get(torrent, timeout=timing.seconds("search_seconds"))
            return infohash_of_torrent(raw)
        except Exception:
            return ""
    return ""


def offline_add(cookies, name, infohash, log=_log):
    c = _client(cookies)
    r = c.clouddownload_task_add_url({"url": _magnet(infohash, name)})
    ok = isinstance(r, dict) and (r.get("state") or r.get("errno") == 0 or r.get("data"))
    if not ok:
        log(f"离线添加失败 {name[:40]}: {str(r)[:120]}")
    else:
        log(f"已加入 115 离线：{name[:60]}")
    return bool(ok)


def offline_add_url(cookies, name, url, log=_log):
    """把任意 115 离线支持的链接（magnet/ed2k/HTTP）加入离线下载"""
    try:
        c = _client(cookies)
        r = c.clouddownload_task_add_url({"url": url})
        ok = isinstance(r, dict) and (r.get("state") or r.get("errno") == 0 or r.get("data"))
        if not ok:
            log(f"离线添加失败 {name[:40]}: {str(r)[:120]}")
        else:
            log(f"已加入 115 离线：{name[:60]}")
        return bool(ok)
    except Exception as e:                        # noqa: BLE001
        log(f"离线添加异常 {name[:30]}: {str(e)[:120]}")
        return False


def infohash_of_url(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""))
    if not m:
        return ""
    h = m.group(1)
    if len(h) == 40 and re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return h.lower()
    if len(h) == 32:
        try:
            import base64
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return ""


def offline_tasks(cookies):
    try:
        c = _client(cookies)
        r = c.clouddownload_task_list({"page": 1, "page_size": 50}) or {}
        return r.get("tasks") or []
    except Exception:
        return []


def offline_dir_cid(cookies):
    try:
        c = _client(cookies)
        r = c.clouddownload_downpath() or {}
        dirs = (r.get("data") or {})
        if isinstance(dirs, dict):
            dirs = dirs.get("list") or dirs.get("paths") or []
        for d in dirs or []:
            if str(d.get("is_selected")) == "1":
                return str(d.get("file_id") or d.get("cid") or "")
    except Exception:
        pass
    return ""


def _find_file_fid(cookies, dir_cid, name_hint, depth=0):
    """在离线下载目录里递归找名字相似的视频文件"""
    import v115
    try:
        items = v115.list_dir(cookies, dir_cid)
    except Exception:
        return None
    key = re.sub(r"\W+", "", name_hint.lower())[:24]
    for it in items:
        n = it.get("n") or ""
        if it.get("fid") and n.lower().endswith(VIDEO_EXT):
            if key and re.sub(r"\W+", "", n.lower())[:24] == key:
                return {"fid": str(it["fid"]), "name": n, "size": it.get("s")}
    if depth < 2:
        for it in items:
            if it.get("cid") and not it.get("fid"):
                got = _find_file_fid(cookies, str(it["cid"]), name_hint, depth + 1)
                if got:
                    return got
    return None


def locate_downloaded(cookies, task, expected=None):
    """离线任务完成后定位实际视频文件：任务 file_id 就是本次下载目录。

    115 每个离线任务都有唯一的 file_id；完成后目录里只要出现视频文件就直接
    取用，不再按发布文件名猜集号（发布名格式千变万化，匹配会误失败）。
    只有目录里出现多个视频时才尝试用集号挑唯一匹配。
    """
    import placeholder
    tid = str(task.get("file_id") or task.get("delete_file_id") or "")
    if tid:
        for depth in range(2):
            try:
                items = __import__("v115").list_dir(cookies, tid)
            except Exception:
                break
            # 115 对已失效/已移动的 file_id 可能回根目录；不要把根目录当任务目录
            if depth == 0 and any(str(it.get("n") or "") in ("云下载", "最近接收") for it in items):
                break
            vids = [it for it in items if it.get("fid") and str(it.get("n", "")).lower().endswith(VIDEO_EXT)]
            if vids:
                ep = (expected or {}).get("ep")
                season = (expected or {}).get("season") or 1
                movie = (expected or {}).get("library") == "电影"
                if len(vids) == 1 or movie:
                    v = vids[0]
                else:
                    matches = [v for v in vids if ep is not None and
                               placeholder.episode_from_name(v.get("n"), season) == int(ep)]
                    if len(matches) != 1:
                        return None
                    v = matches[0]
                return {"fid": str(v["fid"]), "pc": str(v.get("pc") or ""), "name": v.get("n") or "",
                        "size": v.get("s")}
            subs = [it for it in items if it.get("cid") and not it.get("fid")]
            if not subs:
                break
            tid = str(subs[0]["cid"])
    # 文件已被移动到视频目录（或离线目录失效）时，看目标目录已有视频
    return None


def _cookies_for(cfg, chans, default_cookies):
    """渠道里有 mount:<id> 且该挂载是 115 → 用它的 cookies；否则用默认 115"""
    for c in chans:
        c = str(c)
        if c.startswith("mount:"):
            mid = c.split(":", 1)[1]
            for m in (cfg.get("mounts") or []):
                if m.get("id") == mid and m.get("type") == "115" and m.get("cookies"):
                    return m["cookies"]
    return default_cookies


# ---------------- 主流程 ----------------
def _have_episodes(meta_dir, wid):
    w = library.get(meta_dir, wid)
    if not w:
        return set(), None
    eps = set()
    for s in w.get("seasons") or []:
        for e in s.get("episodes") or []:
            # 只有真实存在 strm 的分集才算已拥有（内置目录合并进来的分集没有 file）
            if not e.get("file"):
                continue
            try:
                eps.add(int(e["ep"]))
            except Exception:
                pass
    return eps, w


def _have_by_season(meta_dir, wid):
    """按季统计已下载到本地/网盘的集号，避免第2季E01被误当成第1季E01。"""
    w = library.get(meta_dir, wid) or library.catalog_entry(wid)
    if not w:
        return {}, None
    out = {}
    for si, s in enumerate(w.get("seasons") or []):
        try:
            sn = int(s.get("season") if s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        eps = set()
        for e in s.get("episodes") or []:
            if not e.get("file"):
                continue
            try:
                eps.add(int(e["ep"]))
            except Exception:
                pass
        out[sn] = eps
    return out, w


def follow_baseline_ep(work, now=None, threshold=30):
    """默认追番基线：短番（总集数小于阈值，默认 30）直接下载历史；达到阈值的番只下载加入追番之后的集。
    有分集播出日期时以当前日期截断；没有日期时以元数据里已知的最后一集为基线。"""
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        threshold = 30
    if threshold < 1:
        threshold = 1
    today = time.strftime("%Y-%m-%d", time.localtime(now)) if now else time.strftime("%Y-%m-%d")
    dated = []
    all_eps = []
    total_keys = set()
    for si, s in enumerate((work or {}).get("seasons") or []):
        sn = s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1
        for e in (s.get("episodes") or []) if isinstance(s, dict) else []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or e.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            all_eps.append(ep)
            try:
                total_keys.add((int(sn), ep))
            except (TypeError, ValueError):
                total_keys.add((si + 1, ep))
            aired = str(e.get("aired") or e.get("airdate") or e.get("air_date") or "")[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", aired):
                dated.append((aired, ep))
    total_eps = len(total_keys)
    if 0 < total_eps < threshold:
        # 短番（总集数小于阈值）默认把已有历史一起下载
        return 0
    if dated:
        aired_now = [ep for d, ep in dated if d <= today]
        return max(aired_now) if aired_now else 0
    return max(all_eps) if all_eps else 0


def follow_baseline_seasons(work, now=None, threshold=30):
    """按季返回追番基线：短番全季从 0 开始；达到阈值的番各季只下载已播之后的新集。"""
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        threshold = 30
    if threshold < 1:
        threshold = 1
    today = time.strftime("%Y-%m-%d", time.localtime(now)) if now else time.strftime("%Y-%m-%d")
    seasons = {}
    total_keys = set()
    for si, s in enumerate((work or {}).get("seasons") or []):
        try:
            sn = int(s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        info = seasons.setdefault(sn, {"eps": [], "dated": []})
        for e in (s.get("episodes") or []) if isinstance(s, dict) else []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or e.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            info["eps"].append(ep)
            total_keys.add((sn, ep))
            aired = str(e.get("aired") or e.get("airdate") or e.get("air_date") or "")[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", aired):
                info["dated"].append((aired, ep))
    total_eps = len(total_keys)
    if 0 < total_eps < threshold:
        return {sn: 0 for sn in seasons}
    out = {}
    for sn, info in seasons.items():
        dated = info["dated"]
        if dated:
            aired_now = [ep for d, ep in dated if d <= today]
            out[sn] = max(aired_now) if aired_now else 0
        else:
            out[sn] = max(info["eps"]) if info["eps"] else 0
    return out


def _stream_base(cfg):
    return C.stream_base(cfg)


def user_meta_roots(cfg):
    """用户元数据（已下载视频的 .strm）所在的真实可写目录。"""
    roots = []
    seen = set()

    def add(path):
        if not path:
            return
        rp = os.path.realpath(str(path))
        if rp not in seen and os.path.isdir(rp):
            seen.add(rp)
            roots.append(rp)

    add(getattr(ML, "USER_LAYER_ROOT", ""))
    try:
        import jf_libraries
        add(getattr(jf_libraries, "USER_LIBRARY_UPPER", ""))
    except Exception:
        pass
    # 独立部署（无 OverlayFS）或非 mount 模式：真实已下载 .strm 就在 meta_dir 里
    if os.environ.get("ANIFIN_STANDALONE") == "1" or not os.path.ismount(ML.META_ROOT):
        add(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)
    return roots


def update_user_meta_host(cfg, log=_log, roots=None):
    """用户修改「用户元数据 Host」后，重写用户元数据里已下载视频的 .strm。

    只处理真实视频 URL（115/quark/local/signed），不碰占位 /v/placeholder/ URL，
    也不会在启动时自动运行（没有启动检查/迁移）。
    """
    import tempfile
    import urllib.parse as _up

    new = (_stream_base(cfg) or "").rstrip("/")
    if not new:
        return 0
    try:
        target = _up.urlsplit(new)
    except ValueError:
        return 0
    if not target.netloc:
        return 0
    video_prefixes = ("/v/115/", "/v/quark/", "/v/local/", "/v/signed/")
    scan_roots = roots if roots is not None else user_meta_roots(cfg)
    count = 0
    done_resolved = set()
    for root in scan_roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for fn in filenames:
                if not fn.lower().endswith(".strm"):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    real = os.path.realpath(path)
                    if real in done_resolved:
                        continue
                    done_resolved.add(real)
                    with open(path, "r", encoding="utf-8") as f:
                        content = f.read(8193)
                    text = content.strip()
                    if len(content) > 8192 or not text or "\n" in text:
                        continue
                    u = _up.urlsplit(text)
                    if u.scheme not in ("http", "https") or u.query or u.fragment:
                        continue
                    if not any(u.path.startswith(p) for p in video_prefixes):
                        continue
                    if u.netloc.lower() == target.netloc.lower() and u.scheme.lower() == target.scheme.lower():
                        continue
                    mode = os.stat(path, follow_symlinks=False).st_mode & 0o777
                    tmp = None
                    try:
                        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                                         dir=dirpath, delete=False) as fh:
                            tmp = fh.name
                            fh.write(new + u.path)
                        os.chmod(tmp, mode)
                        os.replace(tmp, path)
                        count += 1
                    except OSError as e:
                        log(f"用户元数据 Host 更新失败 {str(e)[:100]}")
                    finally:
                        if tmp and os.path.exists(tmp):
                            try:
                                os.unlink(tmp)
                            except OSError:
                                pass
                except (OSError, UnicodeError) as e:
                    log(f"用户元数据 Host 更新失败 {str(e)[:100]}")
    if count:
        log(f"已更新 {count} 个用户元数据 .strm 地址 -> {target.netloc}")
    return count


def _norm_variant_tag(value):
    return re.sub(r"[\s._\-–—]+", " ", str(value or "")).strip().lower()


def _strm_variant_from_fname(fname, movie=False, base_std=""):
    """从最终视频文件名提取版本后缀（如 [Group] - 1080p / 2160p）。"""
    stem = os.path.splitext(os.path.basename(str(fname or "")))[0].strip()
    if not stem:
        return ""
    tag = ""
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        if m:
            tag = m.group(1).strip(" ._-–—")
    elif base_std and stem.lower().startswith(base_std.lower()):
        rest = stem[len(base_std):]
        m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
        if m:
            tag = m.group(1).strip(" ._-–—")
    if not tag:
        try:
            import videolayout as _VL
            tag = _VL.version_from_title(stem)
        except Exception:
            tag = ""
    return re.sub(r'[\\/:*?"<>|]', "_", str(tag or "")).strip(" ._-–—")[:80]


def _strm_item_variant(name, movie=False, base_std=""):
    """解析已有 .strm 文件名的版本后缀。"""
    stem = os.path.splitext(str(name or ""))[0]
    if not movie:
        m = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
        return m.group(1).strip(" ._-–—") if m else ""
    if base_std:
        if stem.lower() == base_std.lower():
            return ""
        if stem.lower().startswith(base_std.lower()):
            rest = stem[len(base_std):]
            m = re.match(r"^(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", rest)
            if m:
                return m.group(1).strip(" ._-–—")
    return ""


def _write_strm(cfg, work, title, fid, fname="", provider="115", season_number=None, episode=None):
    """把新下的集写成 strm；同集多版本各自独立 .strm（带版本后缀，不互相覆盖）。"""
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    base = _stream_base(cfg)
    if not base:
        return None
    wid = str(work.get("id") or "")
    followed = bool(wid) and any(str(f.get("id") or "") == wid for f in (cfg.get("follow") or []))
    _user_view = False
    if followed:
        try:
            import jf_libraries
            root = os.path.join(jf_libraries.USER_LIBRARY_UPPER, work["path"])
            _user_view = True
        except Exception:
            root = os.path.join(meta_dir, work["path"])
    else:
        root = os.path.join(meta_dir, work["path"])
    movie = str(work.get("library") or "") == "电影"
    if movie:
        sdir = root
        VL.ensure_work_dir(cfg, work, None, log=_log)
    else:
        seasons = sorted(s["season"] for s in (work.get("seasons") or [])) or [1]
        season = int(season_number or seasons[-1])
        sdir = os.path.join(root, f"Season {int(season):02d}")
        os.makedirs(sdir, exist_ok=True)
        VL.ensure_work_dir(cfg, work, season, log=_log)
    base_name = os.path.splitext(fname)[0] if fname else title
    safe = re.sub(r'[\\/:*?"<>|]', "_", base_name).strip()[:150]
    try:
        import placeholder as _PH
    except Exception:
        _PH = None
    if _PH is not None and episode is None and not movie:
        episode = _PH.episode_from_name(fname or title, season_number)
    wtitle = str(work.get("title") or title or "").strip()
    if movie:
        base_std = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:150]
    else:
        try:
            ep_num = int(episode) if episode is not None else None
        except (TypeError, ValueError):
            ep_num = None
        try:
            sn_num = int(season_number or (sorted(s["season"] for s in (work.get("seasons") or [])) or [1])[-1])
        except (TypeError, ValueError):
            sn_num = 1
        safe_wtitle = re.sub(r'[\\/:*?"<>|]', "_", wtitle or title).strip()[:120]
        base_std = (f"{safe_wtitle} - S{sn_num:02d}E{ep_num:02d}") if ep_num else safe
    version = _strm_variant_from_fname(fname or title, movie, base_std)

    def _read_strm(path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                return fh.read(4096).strip()
        except OSError:
            return ""

    entries = []
    try:
        names = sorted(os.listdir(sdir))
    except OSError:
        names = []
    for name in names:
        if not name.lower().endswith(".strm"):
            continue
        fp = os.path.join(sdir, name)
        txt = _read_strm(fp)
        if not txt:
            continue
        if movie:
            ep_ok = True
        else:
            if _PH is None or ep_num is None:
                continue
            try:
                ep_ok = int(_PH.episode_from_name(name, season_number) or 0) == int(ep_num)
            except Exception:
                ep_ok = False
        if not ep_ok:
            continue
        entries.append({"path": fp, "name": name,
                        "tag": _strm_item_variant(name, movie, base_std),
                        "placeholder": bool(_PH is not None and _PH.is_placeholder_url(txt)),
                        "text": txt})
    url = f"{base}/v/{provider}/{fid}/{urllib.parse.quote(fname or (safe + '.mkv'))}"
    version_norm = _norm_variant_tag(version)
    same_real = next((e for e in entries if not e["placeholder"] and
                      _norm_variant_tag(e["tag"]) == version_norm), None)
    same_ph = next((e for e in entries if e["placeholder"] and
                    _norm_variant_tag(e["tag"]) == version_norm), None)
    consume = None
    if same_real:
        dst = same_real["path"]
    elif same_ph:
        dst = same_ph["path"]
    else:
        cand_stem = base_std + (f" - {version}" if version else "")
        dst = os.path.join(sdir, cand_stem + ".strm")
        old_txt = _read_strm(dst)
        if old_txt and not (_PH is not None and _PH.is_placeholder_url(old_txt)) and old_txt != url:
            n = 2
            while True:
                alt_tag = (f"{version} v{n}" if version else f"v{n}")
                alt = os.path.join(sdir, f"{base_std} - {alt_tag}.strm")
                alt_txt = _read_strm(alt)
                if not alt_txt or alt_txt == url or (_PH is not None and _PH.is_placeholder_url(alt_txt)):
                    dst = alt
                    break
                n += 1
            consume = None
        if version:
            consume = next((e["path"] for e in entries
                            if e["placeholder"] and not e["tag"] and e["path"] != dst), None)
    was_placeholder = False
    try:
        old_txt = _read_strm(dst)
        was_placeholder = bool(old_txt and _PH is not None and _PH.is_placeholder_url(old_txt))
    except Exception:
        was_placeholder = False
    if consume:
        was_placeholder = True
    mode_tmp = dst + ".tmp-writing"
    with open(mode_tmp, "w", encoding="utf-8") as fh:
        fh.write(url)
    os.replace(mode_tmp, dst)
    if consume:
        try:
            os.remove(consume)
        except OSError:
            pass
    try:
        import video_events
        video_events.playback_ready(wid, season_number, episode)
        video_events.notify()
    except Exception:
        pass
    if _user_view:
        try:
            import jf_libraries
            jf_libraries.sync_user_work(work.get("path") or "")
        except Exception:
            pass
    if was_placeholder:
        try:
            import threading as _threading
            import played_guard as _played_guard
            _threading.Thread(target=_played_guard.clear_local_path, args=(dst,), kwargs={"log": _log}, daemon=True).start()
        except Exception:
            pass
    try:
        library.invalidate()        # 新集写入 → 让本地库缓存失效（事件驱动重扫）
    except Exception:
        pass
    return dst



def _bili_local_target(cfg):
    """B站直下只需本地可写视频目录（懒猫网盘）。"""
    for role, target in _video_targets(cfg):
        if not target.get("mount_id") and target.get("uid") and target.get("path"):
            return role, target
    return "", None


def _bili_dest_path(target, work, season, ep):
    import lazy_drive
    import videolayout as VL
    root = lazy_drive.resolve(target["uid"], target["path"])
    layout = {k: work.get(k) for k in ("title", "year", "tmdb", "library")}
    path = VL.target_path({"video_dir": str(root)}, layout, season, ep, ".mp4")
    rel = os.path.relpath(path, root)
    return path, rel


def _bili_storage_target(cfg):
    """B站直下支持本地视频目录（懒猫网盘）与 115 挂载目录。"""
    for role, target in _video_targets(cfg):
        if not target.get("mount_id") and target.get("uid") and target.get("path"):
            return role, target, "local"
        if target.get("mount_id"):
            typ = target.get("type") or video_store.mount_type(cfg, target["mount_id"])
            if typ == "115" and target.get("cid"):
                return role, target, "115"
    return "", None, ""


def _bili_115_plan(work, season, ep):
    import videolayout as VL
    layout = {k: work.get(k) for k in ("title", "year", "tmdb", "library")}
    path = VL.target_path({"video_dir": "/virtual"}, layout, season, ep, ".mp4")
    rel = os.path.relpath(path, "/virtual").replace(os.sep, "/")
    parts = rel.split("/")
    return parts[:-1], parts[-1]


def _bili_temp_path(job_id):
    import tempfile
    base = "/data/.anifin-bili-tmp" if os.path.isdir("/data") else tempfile.gettempdir()
    return os.path.join(base, str(job_id) + ".mp4")


def _bili_upload_115(cfg, mount_id, root_cid, parts, local_path, filename, log=_log):
    import v115
    cookie = video_store.cookies(cfg, mount_id)
    client = v115.client(cookie)
    cid = str(root_cid)
    for part in parts or []:
        children = v115.list_dir(cookie, cid)
        child = next((x for x in children
                      if (x.get("n") or x.get("name")) == part and not x.get("fid")), None)
        if child:
            cid = str(child.get("cid") or child.get("fid") or "")
        else:
            made = client.fs_mkdir(part, pid=cid)
            if not made.get("state") or not made.get("cid"):
                raise ValueError("115 创建目录失败：" + str(part))
            cid = str(made.get("cid") or "")
        if not cid.isdigit() or cid == "0":
            raise ValueError("115 目录无效")
    r = client.upload_file(local_path, pid=cid, filename=filename, partsize=-1)
    data = (r.get("data") or {}) if isinstance(r, dict) else {}
    fid = str(data.get("file_id") or data.get("fid") or data.get("id") or "")
    if not (isinstance(r, dict) and r.get("state")) or not fid:
        raise ValueError("115 上传失败：" + str((r or {}).get("message") if isinstance(r, dict) else r)[:80])
    if log:
        log(f"B站直下已上传 115：{filename}")
    return fid


def _bili_start_job(cfg, tk, cookies, log=_log):
    jid = tk.get("bili_job") or ""
    epinfo = tk.get("bili_ep")
    dest = tk.get("bili_dest") or ""
    if not jid or not epinfo or not dest or not cookies:
        return
    kind = tk.get("bili_kind") or "local"
    if kind == "115":
        def _upload(path, _tk=tk):
            return _bili_upload_115(cfg, _tk["bili_mount_id"], _tk["bili_cid"],
                                    _tk.get("bili_dir_parts") or [], path,
                                    _tk.get("bili_filename") or os.path.basename(str(_tk.get("bili_dest") or "")),
                                    log=log)
        vbili.start_job(jid, cookies, epinfo, dest, log=log, upload=_upload)
    else:
        vbili.start_job(jid, cookies, epinfo, dest, log=log)


def _video_targets(cfg):
    out = []
    for role, key in (("primary", "video_target"), ("fallback", "video_fallback_target")):
        target = cfg.get(key)
        if isinstance(target, dict) and target:
            out.append((role, video_store.resolve_target(cfg, target)))
    return out


def _submit_target(cfg, target, url):
    return video_store.submit(cfg, target, url) if target.get("mount_id") else lazy_drive.submit(target, url)


def _submit_video_target(cfg, url, log=_log):
    """Submit to the primary storage target, then fall back to the backup target."""
    targets = _video_targets(cfg)
    if not targets:
        raise ValueError("请配置视频存储目录")
    errors = []
    for role, target in targets:
        try:
            local = _submit_target(cfg, target, url)
            local["storage_role"] = role
            if role == "fallback":
                log("主用视频存储目录不可用，已改用备用视频存储目录")
            return local
        except Exception as exc:                  # noqa: BLE001
            errors.append(str(exc)[:120])
            if role == "primary":
                log("主用视频存储目录提交失败：" + str(exc)[:140])
    raise ValueError("视频存储目录不可用：" + (errors[0] if errors else "提交失败"))


def _task_source_url(task):
    url = str(task.get("source_url") or task.get("url") or "").strip()
    if url:
        return url
    ih = str(task.get("hash") or "").strip()
    return "magnet:?xt=urn:btih:" + ih if ih else ""


def _submit_video_fallback(cfg, task, log=_log):
    """Retry a failed primary task on the configured backup target once."""
    if task.get("storage_role") == "fallback" or task.get("using_fallback"):
        return ""
    backup = cfg.get("video_fallback_target")
    if not isinstance(backup, dict) or not backup or backup == cfg.get("video_target"):
        return ""
    url = _task_source_url(task)
    if not url:
        return ""
    try:
        local = _submit_target(cfg, backup, url)
    except Exception as exc:                      # noqa: BLE001
        log("备用视频存储目录提交失败：" + str(exc)[:140])
        task["fallback_error"] = str(exc)[:120]
        return ""
    for key in ("cloud_destination", "cloud_hash", "downloader_id", "destination",
                "submitted_ns", "status", "progress", "progress_text", "retrieved", "_transfers",
                "_staged_items", "_legacy_staged", "_normalizing", "_115_check_at",
                "_115_ready_since", "_quark_check_at", "_quark_ready_since",
                "error", "fallback_error"):
        task.pop(key, None)
    task.update(local)
    task["storage_role"] = "fallback"
    task["using_fallback"] = True
    if not task.get("layout"):
        try:
            task["layout"] = VL.work_for(task.get("title", ""), task.get("library", "电影"),
                                          task.get("year", ""), task.get("tmdb", ""))
        except Exception:
            pass
    log("主用视频存储目录下载失败，已切换到备用目录：" + str(task.get("title", ""))[:50])
    return "cloud" if local.get("cloud_destination") else "local"


def cleanup_stale_tmp(base=None, max_age_seconds=86400):
    """Delete orphaned Bilibili temp downloads older than max_age_seconds."""
    import time as _time
    base = base or "/data/.anifin-bili-tmp"
    if not os.path.isdir(base):
        return 0
    now = _time.time()
    removed = 0
    for name in os.listdir(base):
        path = os.path.join(base, name)
        try:
            st = os.stat(path)
            if now - st.st_mtime > max_age_seconds:
                if os.path.isfile(path) or os.path.islink(path):
                    os.unlink(path)
                else:
                    import shutil
                    shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _task_dedupe_match(cfg, ih, url, wid, season, ep):
    """Return an existing queued/done task matching a new download request."""
    key_url = (url or "").strip()
    for t in (cfg.get("tasks") or []):
        if ih and t.get("hash") == ih:
            return t
        if key_url and (t.get("source_url") or "").strip() == key_url:
            return t
    for h in reversed(cfg.get("history") or []):
        # 历史里的 queued/searching/downloading 只是旧尝试记录，任务不在 tasks 中就不代表还在下载；
        # 不能让这些陈旧记录拦截用户重新发起下载。
        if str(h.get("status") or "") != "done":
            continue
        if ih and h.get("hash") == ih:
            return h
        if (key_url and (h.get("source_url") or "").strip() == key_url and
                str(h.get("work") or "") == str(wid or "") and
                str(h.get("season") or "") == str(season or "") and
                str(h.get("ep") or "") == str(ep or "")):
            return h
    return None


def add_video_download(cfg, args, log=_log):
    """通用视频下载（电影/电视剧/动漫/其他）：按视频目录选择下载器，完成后自动写 strm 入库。"""
    import hashlib
    title = str((args or {}).get("title") or "").strip()
    url = str((args or {}).get("url") or (args or {}).get("link") or "").strip()
    if not title or not url:
        return {"ok": False, "error": "需要 title 和 url（magnet / ed2k / HTTP 链接）"}
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme.lower() not in ("magnet", "ed2k", "http", "https") or
                (parsed.scheme.lower() in ("http", "https") and not parsed.hostname) or
                len(url) > 16384 or any(ord(c) < 32 for c in url)):
            raise ValueError()
    except ValueError:
        return {"ok": False, "error": "下载链接无效，请使用 magnet、ed2k 或 HTTP(S) 链接"}
    problem = video_store.target_error(cfg, live=True)
    if problem:
        return {"ok": False, "error": problem}
    kind = str((args or {}).get("kind") or "video").lower()
    lib = str((args or {}).get("library") or
              {"movie": "电影", "tv": "电视剧", "anime": "动漫", "video": "电影"}.get(kind, "电影"))
    if lib not in ("电影", "电视剧", "动漫"):
        return {"ok": False, "error": "library 只支持 电影/电视剧/动漫"}
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    year = str((args or {}).get("year") or "").strip()
    if (title in (".", "..") or len(title) > 200 or any(ord(c) < 32 for c in title) or
            "/" in title or "\\" in title or (year and not re.fullmatch(r"\d{4}", year))):
        return {"ok": False, "error": "标题或年份无效"}
    try:
        season = int((args or {}).get("season", 1))
        episode = int((args or {}).get("episode", 1))
        if not 1 <= season <= 999 or not 1 <= episode <= 9999:
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        return {"ok": False, "error": "季数或集数无效"}
    norm = lambda x: re.sub(r"\W+", "", str(x or "").lower())
    found = None
    want_wid = str((args or {}).get("work_id") or "").strip()
    want_rel = str((args or {}).get("rel") or "").strip()
    if want_wid and want_rel:
        found = {"id": want_wid, "path": want_rel, "title": title, "library": lib,
                 "year": year, "tmdb": str((args or {}).get("tmdb") or "")}
    try:
        if not found:
            for w in (library.scan(meta_dir) or []):
                if want_wid and str(w.get("id")) == want_wid:
                    found = w; break
                if norm(w.get("title")) == norm(title) and str(w.get("library") or "") == lib:
                    found = w; break
    except Exception:
        pass
    if (cfg.get("video_target") or cfg.get("video_fallback_target")) and not bool((args or {}).get("allow_multi_version")):
        layout_work = found or VL.work_for(title, lib, year, str((args or {}).get("tmdb") or ""))
        try:
            if video_store.has_video(cfg, layout_work, season, episode):
                try:
                    rec = {"work": str((found or {}).get("id") or want_wid), "season": season,
                           "ep": episode, "title": title, "status": "done", "preexisting": True,
                           "stage": "目标目录已有视频", "added": int(time.time())}
                    cur = C.load()
                    hist = list(cur.get("history") or [])
                    if not any(str(h.get("work") or "") == rec["work"] and
                               str(h.get("season") or "") == str(season) and
                               str(h.get("ep") or "") == str(episode) and
                               h.get("preexisting") for h in hist if isinstance(h, dict)):
                        hist.append(rec)
                        C.patch({"history": hist[-300:]})
                except Exception:
                    pass
                return {"ok": True, "duplicate": True, "message": "目标目录已有视频，已跳过下载"}
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "error": "检查视频目录失败：" + str(exc)}
    if found:
        wid, rel = found["id"], found["path"]
    else:
        grp = year if lib == "电影" else (f"{year}年-春季番" if year else "其他")
        if not grp:
            grp = "其他"
        folder = f"{title} ({year})" if year else title
        rel = f"{lib}/{grp}/{folder}"
        root = os.path.join(meta_dir, rel)
        os.makedirs(root, exist_ok=True)
        if lib != "电影":
            os.makedirs(os.path.join(root, f"Season {season:02d}"), exist_ok=True)
        nfo_path = os.path.join(root, "movie.nfo" if lib == "电影" else "tvshow.nfo")
        if not os.path.exists(nfo_path):
            tmdb = str((args or {}).get("tmdb") or "")
            plot = str((args or {}).get("plot") or "")
            from xml.sax.saxutils import escape as _esc
            tag = "movie" if lib == "电影" else "tv"
            body = (f"<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<{tag}>\n"
                    f"  <title>{_esc(title)}</title>\n  <year>{_esc(year)}</year>\n"
                    f"  <plot>{_esc(plot)}</plot>\n"
                    + (f"  <uniqueid type=\"tmdb\" default=\"true\">{_esc(tmdb)}</uniqueid>\n  <tmdbid>{_esc(tmdb)}</tmdbid>\n" if tmdb else "")
                    + f"</{tag}>\n")
            with open(nfo_path, "w", encoding="utf-8") as output:
                output.write(body)
        wid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
        try:
            VL.ensure_work_dir(cfg, VL.work_for(title, lib, year,
                                str((args or {}).get("tmdb") or "")),
                               None if lib == "电影" else season, log=_log)
        except Exception:
            pass
        try:
            library.invalidate()
        except Exception:
            pass
    cookies = ((cfg.get("storage") or {}).get("115") or {}).get("cookies") or ""
    targets = _video_targets(cfg)
    if not targets and not cookies:
        return {"ok": False, "error": "请配置懒猫网盘视频目录或登录 115"}
    ih = infohash_of_url(url)
    tasks = cfg.get("tasks") or []
    dup = _task_dedupe_match(cfg, ih, url, wid, season, episode)
    if dup:
        return {"ok": True, "duplicate": True, "task": dup}
    local = {}
    if targets:
        try:
            local = _submit_video_target(cfg, url, log=log)
        except (ValueError, OSError, RuntimeError) as e:
            return {"ok": False, "error": str(e)}
    elif not offline_add_url(cookies, title, url, log=log):
        return {"ok": False, "error": "115 离线添加失败（检查链接/115 登录）"}
    name = str((args or {}).get("name") or title)
    tk = {"hash": ih, "title": name, "work": wid, "rel": rel, "library": lib,
          "ep": episode if lib != "电影" else 1, "season": season, "kind": kind,
          "generic": True, "added": int(time.time()), "source_url": url,
          "trial": bool(args.get("trial"))}
    tk["layout"] = {k: (found or VL.work_for(title, lib, year,
                       str((args or {}).get("tmdb") or ""))).get(k)
                    for k in ("title", "year", "tmdb", "library")}
    tk.update(local)
    if not ih:
        tk["match_name"] = name
    TS.init_record(tk, "queued", now=tk.get("added"))
    tasks.append(tk)
    cfg["tasks"] = tasks
    log(f"通用视频下载已加入：{title[:50]} → {lib}")
    return {"ok": True, "task": tk, "work": wid, "rel": rel, "library": lib, "infohash": ih}



def download_source_season(cfg, wid, season=1, source="", group="", log=_log):
    """按指定来源/字幕组把一季可用集加入下载队列（允许与现有版本并存）。"""
    import config as C
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        season = int(season)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的季号"}
    work = library.get(meta_dir, str(wid)) or library.catalog_entry(str(wid))
    if not work:
        return {"ok": False, "error": "找不到作品"}
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "作品缺少元数据路径"}
    if lib != "电影":
        user_abs = os.path.join(meta_dir, rel)
        if not os.path.isdir(user_abs):
            import follow_ops
            r = follow_ops.copy_meta_to_user(meta_dir, str(wid), title=title)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "复制元数据失败"}
    side_all = DS.sources_for_work(str(wid), meta_dir=meta_dir, rel_path=rel)
    items = _items_from_sidecars(side_all, season_filter=season)
    if not items:
        fchs = next((f.get("channels") for f in (cfg.get("follow") or [])
                     if str(f.get("id")) == str(wid)), None) or []
        items = collect_sources(cfg, title, fchs, log=log) or []
        for it in items:
            it.setdefault("season", season)
    items = _normalize_season_items(items, work, season)
    pool = [it for it in items
            if (not source or str(it.get("source") or "") == str(source))
            and (not group or _item_group(it) == str(group))]
    by_ep = {}
    for it in pool:
        ep = _item_episode(it)
        ih = _resolve_infohash(it)
        if not ep or not ih:
            continue
        sc = _item_score(it)
        tag = str(it.get("title") or it.get("release_title") or "")
        if ep not in by_ep or sc > by_ep[ep][0]:
            by_ep[ep] = (sc, ih, tag)
    if not by_ep:
        return {"ok": False, "error": "该来源没有可用片源"}
    added = []
    errors = []
    for ep in sorted(by_ep):
        _sc, ih, tag = by_ep[ep]
        args = {"title": title, "url": _magnet(ih, tag or title), "library": lib,
                "year": str(work.get("year") or ""), "tmdb": str(work.get("tmdb") or ""),
                "season": season, "episode": ep, "work_id": str(wid), "rel": rel,
                "allow_multi_version": True}
        r = add_video_download(cfg, args, log=log)
        if r.get("ok"):
            added.append(ep)
        else:
            errors.append(f"E{ep}:{r.get('error') or '失败'}")
    if added:
        try:
            C.save(cfg)
        except Exception:
            pass
    return {"ok": bool(added), "added": len(added), "episodes": added,
            "errors": errors[:5], "source": source, "group": group,
            "error": "" if added else "未能加入任何集"}

def enqueue_trial_episode(cfg, wid, season=1, episode=1, log=_log, trial=True):
    """Queue one episode for a single-episode playback trial without following the series."""
    import config as C
    import follow_ops
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        return {"ok": False, "error": "无效的集号"}
    if season < 0 or episode < 1:
        return {"ok": False, "error": "无效的集号"}
    work = library.catalog_entry(wid) or library.get(meta_dir, wid)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    try:
        import placeholder as _PH
        _real_url = _PH._find_real_url(cfg, work, season, episode, movie=(work.get("library") == "电影"))
        if _real_url:
            _exists = False
            for _t in (cfg.get("video_target"), cfg.get("video_fallback_target")):
                if not isinstance(_t, dict) or not _t:
                    continue
                try:
                    if video_store.find_existing_video(cfg, _t, work, season, episode):
                        _exists = True
                        break
                except Exception:
                    pass
            if _exists:
                return {"ok": True, "already": True}
            # .strm 指向的真实地址在网盘不存在：回退为占位地址，继续走下载。
            _ph_url = _PH.make_url(cfg, wid, season, episode, movie=(work.get("library") == "电影"))
            if _ph_url:
                for _r in (cfg.get("meta_dir") or "", "/data/user-library", "/data/user-library-upper",
                           ML.META_ROOT, library.builtin_dir()):
                    if not _r:
                        continue
                    _wd = os.path.join(str(_r), str(work.get("path") or ""))
                    _dirs = ([_wd] if work.get("library") == "电影" else
                             [os.path.join(_wd, "Season %02d" % season)])
                    for _d in _dirs:
                        try:
                            for _fn in os.listdir(_d):
                                if not _fn.lower().endswith(".strm"):
                                    continue
                                if work.get("library") != "电影" and _PH.episode_from_name(_fn, season) != int(episode):
                                    continue
                                _fp = os.path.join(_d, _fn)
                                try:
                                    if not _PH.is_placeholder_url(open(_fp, encoding="utf-8").read(4096)):
                                        open(_fp, "w", encoding="utf-8").write(_ph_url)
                                except OSError:
                                    pass
                        except OSError:
                            pass
    except Exception:
        pass
    title = work.get("title") or ""
    lib = work.get("library") or "动漫"
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "作品缺少元数据路径"}
    user_abs = os.path.join(meta_dir, rel)
    if not os.path.isdir(user_abs):
        r = follow_ops.copy_meta_to_user(meta_dir, wid, title=title)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "复制元数据失败"}
        # ensure placeholder strm files exist in the copied work for JF discovery
        try:
            c = C.load()
            c.setdefault("meta_dir", meta_dir)
        except Exception:
            pass
    side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=rel)
    items = _items_from_sidecars(side_all, season_filter=season)
    if not items:
        fchs = next((f.get("channels") for f in (cfg.get("follow") or []) if str(f.get("id")) == str(wid)), None) or []
        items = collect_sources(cfg, title, fchs, log=log)
        for it in items:
            it.setdefault("season", season)
    items = _normalize_season_items(items, work, season)
    expected = _season_expected_eps(work, season)
    chosen_group, _ginfo = choose_series_source(items, expected_eps=expected)
    pool = [it for it in items if _item_episode(it) == episode
            and (not chosen_group or _item_group(it) == chosen_group)]
    if not pool:
        pool = [it for it in items if _item_episode(it) == episode]
    best = None
    for it in pool:
        ih = _resolve_infohash(it)
        if not ih:
            continue
        sc = _item_score(it)
        if best is None or sc > best[0]:
            best = (sc, ih, it.get("title", ""))
    url = _magnet(best[1], best[2] or title) if best else ""
    if not url:
        return {"ok": False, "error": "未找到这一集的片源"}
    args = {"title": title, "url": url, "library": lib, "year": str(work.get("year") or ""),
            "tmdb": str(work.get("tmdb") or ""), "season": season, "episode": episode,
            "work_id": str(wid), "rel": rel, "trial": bool(trial)}
    result = add_video_download(cfg, args, log=log)
    if not result.get("ok"):
        return result
    try:
        cur = C.load()
        cur_tasks = list(cur.get("tasks") or [])
        tk = result.get("task") or {}
        key = (str(tk.get("work") or ""), str(tk.get("season") or ""), str(tk.get("ep") or ""),
               str(tk.get("hash") or tk.get("cloud_hash") or ""))
        if tk and not any((str(t.get("work") or ""), str(t.get("season") or ""), str(t.get("ep") or ""),
                           str(t.get("hash") or t.get("cloud_hash") or "")) == key for t in cur_tasks):
            cur_tasks.append(tk)
        C.patch({"tasks": cur_tasks})
        import video_events
        video_events.wake()
        log(f"试看任务已保存，当前任务数 {len(cur_tasks)}")
    except Exception:
        pass
    log(f"单集{'试看' if trial else '下载'}已排队：{title} S{season:02d}E{episode:02d}")
    return result

def save_engine_changes(before, after):
    """Merge engine changes back into current config without clobbering unrelated edits."""
    cur = C.load()
    changed = {k: v for k, v in after.items()
               if k not in ("follow", "tasks", "history") and before.get(k) != v}
    if before.get("follow") != after.get("follow"):
        cur["follow"] = after.get("follow")
    def _tkey(t):
        return (str(t.get("work") or ""), str(t.get("season") or ""), str(t.get("ep") or ""),
                str(t.get("hash") or t.get("cloud_hash") or t.get("downloader_id") or ""))
    if before.get("tasks") != after.get("tasks"):
        after_tasks = list(after.get("tasks") or [])
        seen = {_tkey(t) for t in after_tasks}
        before_keys = {_tkey(t) for t in (before.get("tasks") or [])}
        # 保留引擎运行期间由点播/试看并发加入的新任务，不能被本轮快照覆盖
        for t in (cur.get("tasks") or []):
            k = _tkey(t)
            if k not in before_keys and k not in seen:
                after_tasks.append(t)
                seen.add(k)
        cur["tasks"] = after_tasks
    if before.get("history") != after.get("history"):
        after_hist = list(after.get("history") or [])
        sset = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in after_hist}
        bset = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in (before.get("history") or [])}
        for x in (cur.get("history") or []):
            sx = json.dumps(x, sort_keys=True, ensure_ascii=False)
            if sx not in bset and sx not in sset:
                after_hist.append(x); sset.add(sx)
        cur["history"] = after_hist[-300:]
    cur.update(changed)
    C.save(cur)


def run_and_save(log=_log, jf_refresh=None, force=False, follow_check=True, playback_only=False,
                 only_work=None, only_season=None):
    with RUN_LOCK:
        return _run_and_save(log, jf_refresh, force, follow_check, playback_only,
                             only_work=only_work, only_season=only_season)


def _run_and_save(log, jf_refresh, force, follow_check, playback_only,
                  only_work=None, only_season=None):
    cfg0 = C.load()
    before = json.loads(json.dumps(cfg0))
    r = run(cfg0, log=log, jf_refresh=jf_refresh, force=force, follow_check=follow_check,
            playback_only=playback_only, only_work=only_work, only_season=only_season)
    try:
        save_engine_changes(before, cfg0)
    except Exception as exc:
        try:
            log(f"引擎结果保存失败：{str(exc)[:120]}")
        except Exception:
            pass
    return r


def run(cfg, log=_log, jf_refresh=None, force=False, follow_check=True, playback_only=False,
        only_work=None, only_season=None):
    """执行一轮：1) 收尾已完成的离线任务 2) 给追番找缺集并下离线
    force=False 时按每个追番自己的 interval_minutes 判定是否到期（到期才查）"""
    if STATE["running"]:
        return {"ok": False, "error": "引擎已在运行"}
    STATE["running"] = True
    try:
        video_store.rebind_targets(cfg)
        try:
            cleanup_stale_tmp()
        except Exception:
            pass
        try:
            TS.load(cfg)
        except Exception:
            pass
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        cookies = ((cfg.get("storage") or {}).get("115") or {}).get("cookies") or ""
        tasks = cfg.get("tasks") or []
        deferred = []
        if playback_only:
            import video_events
            deferred = [t for t in tasks if not video_events.requested(t)]
            tasks = [t for t in tasks if video_events.requested(t)]
            if not tasks:
                return {"ok": True, "queued": 0, "done": 0, "works": 0, "failed": 0}
        hist = cfg.get("history")
        if not isinstance(hist, list):
            hist = []
        result = {"queued": 0, "done": 0, "works": 0, "failed": 0}

        def _record(entry):
            now = int(time.time())
            entry["at"] = now
            st = TS.state_from_status(entry.get("status"))
            sync_status = str(entry.get("status") or "") in TS.STAGES
            # 一个作品的一集只保留一条历史记录，状态原地更新到最新。
            key = download_history.record_key(entry)
            if key:
                target = None
                for h in reversed(hist):
                    if isinstance(h, dict) and download_history.record_key(h) == key:
                        target = h
                        break
                if target is not None:
                    download_history.merge_record(target, entry, now)
                    if st:
                        target["task_state"] = st
                    return
            # 同一集重复完成/失败（并发触发或重复点播）只保留一条记录
            k = (str(entry.get("work") or ""), str(entry.get("season") or ""),
                 str(entry.get("ep") or ""), str(entry.get("status") or ""),
                 str(entry.get("strm") or entry.get("error") or ""))
            for h in hist[-80:]:
                hk = (str(h.get("work") or ""), str(h.get("season") or ""),
                      str(h.get("ep") or ""), str(h.get("status") or ""),
                      str(h.get("strm") or h.get("error") or ""))
                if hk == k and abs(int(h.get("at") or 0) - now) < 1800:
                    return
            if st:
                try:
                    TS.record_transition(entry, st, now=now, strict=False,
                                         sync_status=sync_status, error=entry.get("error"))
                except Exception:
                    pass
            hist.append(entry)
            del hist[:-300]

        def _fail_searching(wid, season, err):
            changed = False
            for h in hist[-200:]:
                if (str(h.get("work") or "") == str(wid)
                        and str(h.get("season") or "1") == str(season)
                        and str(h.get("status") or "") == "searching"):
                    try:
                        TS.record_transition(h, "failed", now=int(time.time()), strict=False,
                                             sync_status=False, error=err)
                    except Exception:
                        pass
                    h.update({"status": "failed", "error": err, "at": int(time.time()),
                              "stage": err})
                    changed = True
            return changed

        # ---- 1) 收尾 ----
        cloud_tasks = [t for t in tasks if t.get("cloud_destination")]
        tasks = [t for t in tasks if not t.get("cloud_destination")]
        cloud_pending = []
        for task in cloud_tasks:
            try:
                items = video_store.completed(cfg, task)
                task.pop("error", None)
                work = library.get(meta_dir, task.get("work"))
                if not work and task.get("rel"):
                    root = os.path.join(meta_dir, task["rel"])
                    work = library._scan_work(root, task["rel"], episode_detail=True)
                    if work:
                        work["library"] = task.get("library", "")
                if items and work:
                    provider = (task["cloud_destination"].get("type") or
                                video_store.mount_type(cfg, task["cloud_destination"]["mount_id"]) or "115")
                    if provider == "115" and not video_store.ensure_115_ready(
                            task, video_store.cookies(cfg, task["cloud_destination"]["mount_id"]),
                            [str(x.get("pc") or x["fid"]) for x in items]):
                        cloud_pending.append(task)
                        continue
                    if provider == "quark" and not video_store.ensure_quark_ready(
                            task, cfg, task["cloud_destination"]["mount_id"],
                            [str(x["fid"]) for x in items]):
                        cloud_pending.append(task)
                        continue
                    import cloud_layout
                    # Keep the original IDs across retries after a partial move.
                    task["_staged_items"] = items
                    task["progress_text"] = "正在整理视频目录和文件名"
                    items = cloud_layout.normalize_cloud(cfg, task, work, items, provider)
                    dest = task["cloud_destination"]
                    mid = dest["mount_id"]
                    provider = dest.get("type") or video_store.mount_type(cfg, mid) or "115"
                    size_bytes = 0
                    last_name = ""
                    for item in items:
                        fid = mid + "~" + str(item.get("pc") or item["fid"])
                        fname = item.get("n") or item.get("name") or ""
                        if fname:
                            last_name = fname
                        try:
                            size_bytes += int(item.get("s") or item.get("size") or 0)
                        except (TypeError, ValueError):
                            pass
                        dst = _write_strm(cfg, work, task["title"], fid, fname, provider,
                                          item["season"], item["ep"])
                        if not dst:
                            raise ValueError("无法生成播放地址")
                    task.pop("_staged_items", None)
                    try:
                        video_store.cleanup_cloud_temp(cfg, task)
                    except Exception:
                        pass
                    result["done"] += 1
                    _record(dict(task, status="done", strm=dst, size_bytes=size_bytes,
                                 name=last_name, download_type=("quark" if provider == "quark" else "115")))
                    try:
                        import notify
                        notify.push(_done_notify_title(work, task),
                                    f"来源：{str(task.get('title') or '')[:100]}",
                                    kind="download",
                                    extra={"work": work.get("id"), "season": task.get("season"),
                                           "ep": task.get("ep")})
                    except Exception:
                        pass
                    continue
            except video_store.CloudTaskFailed as exc:
                kind = _submit_video_fallback(cfg, task, log=log)
                if kind == "cloud":
                    cloud_pending.append(task)
                    continue
                if kind == "local":
                    tasks.append(task)
                    continue
                result["failed"] += 1
                _record(dict(task, status="failed", error=str(exc)))
                continue
            except Exception as exc:
                task["error"] = str(exc)[:120]
                if task.get("_staged_items"):
                    task["progress_text"] = "视频整理失败，等待重试"
            cloud_pending.append(task)
        direct_tasks = [t for t in tasks if t.get("bili")]
        tasks = [t for t in tasks if not t.get("bili")]
        direct_pending = []
        for tk in direct_tasks:
            jid = tk.get("bili_job") or ""
            dest = tk.get("bili_dest") or ""
            kind = tk.get("bili_kind") or "local"
            st = vbili.job_state(jid)
            if st.get("state") == "running":
                tk["progress"] = int(st.get("progress") or 0)
                tk["progress_text"] = "B站直下 %d%%" % tk["progress"]
                direct_pending.append(tk)
                continue
            if st.get("state") == "not_found":
                bb2 = ((cfg.get("sources") or {}).get("bilibili") or {})
                if kind == "115" and dest and os.path.isfile(dest):
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
                if tk.get("bili_ep") and bb2.get("cookies") and dest:
                    try:
                        _bili_start_job(cfg, tk, bb2["cookies"], log=log)
                    except Exception:
                        pass
                    direct_pending.append(tk)
                    continue
                tk["bili_error"] = "B站直下任务丢失"
            if st.get("state") == "done":
                try:
                    work = library.get(meta_dir, tk.get("work"))
                    if not work and tk.get("rel"):
                        work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"], episode_detail=True)
                        if work:
                            work["library"] = tk.get("library") or ""
                    if not work:
                        raise ValueError("找不到作品")
                    if kind == "115":
                        fid = str(st.get("fid") or tk.get("bili_fid") or "")
                        if not fid:
                            raise ValueError("B站上传后未返回文件 id")
                        fname = tk.get("bili_filename") or os.path.basename(dest)
                        try:
                            import cloud_layout
                            target = {"mount_id": tk["bili_mount_id"], "cid": tk["bili_cid"]}
                            adapter = cloud_layout.CloudLayout(cfg, target, "115")
                            item = cloud_layout.normalize(adapter, target["cid"], work, tk,
                                                          [{"fid": fid, "n": fname}])[0]
                            if not video_store.ensure_115_ready(tk, adapter.cookie, [fid]):
                                direct_pending.append(tk)
                                continue
                            fname = item["n"]
                        except Exception as exc:
                            tk["error"] = str(exc)[:120]
                            tk["progress_text"] = "视频整理失败，等待重试"
                            direct_pending.append(tk)
                            continue
                        dst = _write_strm(cfg, work, tk.get("title", ""),
                                          target["mount_id"] + "~" + fid, fname, "115",
                                          tk.get("season"), tk.get("ep"))
                    else:
                        import secrets
                        if not dest or not os.path.isfile(dest) or not os.path.getsize(dest):
                            raise ValueError("B站视频尚未保存完成")
                        actual = lazy_drive.resolve(tk["bili_uid"], tk["bili_dest_rel"], False)
                        if not os.path.samefile(dest, actual):
                            raise ValueError("B站视频不在标准目录")
                        key = secrets.token_hex(24)
                        lazy_drive.save_private(key, [tk["bili_uid"], tk["bili_dest_rel"]])
                        fname = os.path.basename(tk["bili_dest_rel"])
                        dst = _write_strm(cfg, work, tk.get("title", ""), key, fname, "local",
                                          tk.get("season"), tk.get("ep"))
                    if not dst:
                        raise ValueError("无法生成播放地址")
                    result["done"] += 1
                    sz = 0
                    try:
                        sz = int(st.get("size") or tk.get("size") or 0)
                        if not sz and kind == "local" and os.path.isfile(dest):
                            sz = os.path.getsize(dest)
                    except Exception:
                        sz = 0
                    _record(dict(tk, status="done", strm=dst, size_bytes=sz,
                                 name=fname, download_type=("bili_115" if kind == "115" else "bili_local")))
                    try:
                        import notify
                        notify.push(_done_notify_title(work, tk),
                                    f"来源：{str(tk.get('title') or '')[:100]}", kind="download",
                                    extra={"work": work.get("id"), "season": tk.get("season"),
                                           "ep": tk.get("ep")})
                    except Exception:
                        pass
                except Exception as exc:
                    tk["error"] = str(exc)[:140]
                    tk["progress_text"] = "视频整理失败，等待重试"
                    direct_pending.append(tk)
                continue
            # failed
            log(f"B站直下失败 {tk.get('title','')[:40]}: {st.get('error') or tk.get('bili_error') or ''}")
            result["failed"] += 1
            _record(dict(tk, status="failed", error=st.get("error") or tk.get("bili_error") or ""))
        tasks.extend(direct_pending)
        local_tasks = [t for t in tasks if t.get("downloader_id")]
        tasks = [t for t in tasks if not t.get("downloader_id")]
        for task in list(local_tasks):
            try:
                work = library.get(meta_dir, task.get("work"))
                if work:
                    task["layout"] = {k: work.get(k) for k in ("title", "year", "tmdb", "library")}
                videos = lazy_drive.completed(task, cfg)
                if task.get("status") != "error":
                    task.pop("error", None)
                if task.get("status") == "error":
                    kind = _submit_video_fallback(cfg, task, log=log)
                    if kind == "cloud":
                        local_tasks.remove(task)
                        cloud_pending.append(task)
                        continue
                    if kind == "local":
                        continue
                    result["failed"] += 1
                    _record(dict(task, status="failed"))
                    local_tasks.remove(task)
                    continue
                if not videos:
                    continue
                work = work or dict(task.get("layout") or {}, id=task.get("work"),
                                    path=task["rel"], library=task["library"])
                task["_normalizing"] = True
                plan = VL.episode_plan(work, task, [fname for fname, _ in videos])
                last_local_name = ""
                for (fname, key), (season, ep) in zip(videos, plan):
                    last_local_name = fname
                    dst = _write_strm(cfg, work, task["title"], key, fname, "local", season, ep)
                    if not dst:
                        raise ValueError("无法生成播放地址")
                result["done"] += 1
                task.pop("retrieved", None)
                lazy_drive.finish_transfer(task)
                task.pop("_normalizing", None)
                _record(dict(task, status="done", strm=dst,
                             size_bytes=_byte_count(task.get("size") or task.get("size_bytes")),
                             name=last_local_name, download_type="local"))
                local_tasks.remove(task)
                import notify
                notify.push(_done_notify_title({}, task),
                            f"来源：{str(task.get('title') or '')[:100]} {task.get('warning', '')}".strip(),
                            kind="download", extra={"work": task.get("work"), "ep": task.get("ep")})
            except Exception as exc:
                if task.get("_normalizing"):
                    task.pop("_transfers", None)
                    task["error"] = str(exc)[:140]
                    task["progress_text"] = "视频整理失败，等待重试"
                    continue
                task.pop("_transfers", None)
                task["error"] = str(exc)[:140]
                log("懒猫下载器：" + task["error"])
                kind = _submit_video_fallback(cfg, task, log=log)
                if kind == "cloud":
                    local_tasks.remove(task)
                    cloud_pending.append(task)
                elif kind != "local":
                    pass
        if cookies and tasks:
            otlist = offline_tasks(cookies)
            otasks = {t.get("info_hash"): t for t in otlist}
            dl_cid = offline_dir_cid(cookies)
            pending = []
            for tk in tasks:
                ih = tk.get("hash")
                ot = otasks.get(ih) if ih else None
                if not ot and tk.get("match_name"):
                    mn = str(tk.get("match_name"))
                    ot = next((x for x in otlist if str(x.get("name") or "") == mn), None) \
                        or next((x for x in otlist if mn and mn[:16] in str(x.get("name") or "")), None)
                if ot:
                    try:
                        tk["progress"] = max(0, min(100, int(ot.get("percentDone") or 0)))
                    except (TypeError, ValueError):
                        tk["progress"] = 0
                    tk["progress_text"] = "115 离线下载 %d%%" % tk["progress"]
                    tk["cloud_status"] = str(ot.get("status"))
                if ot and (ot.get("percentDone") == 100 or str(ot.get("status")) == "2"
                           or "完成" in str(ot.get("status_text", ""))):
                    fid_info = tk.get("_legacy_staged") or locate_downloaded(cookies, ot, tk)
                    if not fid_info:
                        try:
                            _w = library.get(meta_dir, tk.get("work"))
                            for _tname in ("video_target", "video_fallback_target"):
                                _tgt = cfg.get(_tname)
                                if not isinstance(_tgt, dict) or not _tgt:
                                    continue
                                _hit = video_store.find_existing_video(
                                    cfg, _tgt, _w, tk.get("season") or 1, tk.get("ep") or 1) if _w else None
                                if _hit:
                                    # 115 已完成且文件其实已被整理进视频目录：按已有视频收尾
                                    fid_info = {**_hit, "name": _hit.get("name") or "",
                                                "pc": _hit.get("pc") or _hit.get("fid") or ""}
                                    break
                        except Exception:
                            fid_info = None
                    if fid_info:
                        try:
                            ready = video_store.ensure_115_ready(tk, cookies, [fid_info.get("pc") or fid_info["fid"]])
                        except video_store.CloudTaskFailed as exc:
                            result["failed"] += 1
                            _record(dict(tk, status="failed", error=str(exc)))
                            continue
                        if not ready:
                            pending.append(tk)
                            continue
                        work = library.get(meta_dir, tk.get("work"))
                        if not work and tk.get("rel"):
                            try:
                                work = library._scan_work(os.path.join(meta_dir, tk["rel"]), tk["rel"], episode_detail=True)
                                if work:
                                    work["library"] = tk.get("library") or ""
                            except Exception:
                                work = None
                        if work:
                            try:
                                import cloud_layout
                                tk["_legacy_staged"] = fid_info
                                adapter = cloud_layout.CloudLayout(cfg, {}, "115")
                                adapter.cookie = cookies
                                adapter.client = __import__("v115").client(cookies)
                                root = offline_dir_cid(cookies)
                                if not root:
                                    raise ValueError("无法确认 115 视频存储目录")
                                item = cloud_layout.normalize(adapter, root, work, tk, [{
                                    "fid": fid_info["fid"], "pc": fid_info.get("pc") or "",
                                    "n": fid_info.get("name") or ""}])[0]
                                fid_info = dict(fid_info, name=item["n"])
                            except Exception as exc:
                                tk["error"] = str(exc)[:120]
                                tk["progress_text"] = "视频整理失败，等待重试"
                                pending.append(tk)
                                continue
                            dst = _write_strm(cfg, work, tk.get("title", ""),
                                              fid_info.get("pc") or fid_info["fid"], fid_info.get("name", ""), "115",
                                              tk.get("season"), tk.get("ep"))
                            log(f"已收尾 {str(tk.get('title',''))[:50]} → {'strm ok' if dst else 'strm fail'}")
                            result["done" if dst else "failed"] += 1
                            if dst:
                                try:
                                    import notify
                                    _done_title = _done_notify_title(work, tk)
                                    notify.push(
                                        _done_title,
                                        f"来源：{str(tk.get('title') or '')[:90]}",
                                        kind="download",
                                        extra={"work": work.get("id"), "season": tk.get("season"),
                                               "ep": tk.get("ep")})
                                except Exception:
                                    pass
                            if dst and (cfg.get("assistant") or {}).get("post_verify"):
                                try:
                                    ats = list(cfg.get("assistant_tasks") or [])
                                    ats.insert(0, {"id": "at_" + str(int(time.time()*1000)), "type": "verify_download",
                                                   "title": f"检查《{work.get('title') or ''}》第{tk.get('ep') or '?'}集下载结果",
                                                   "body": "已收尾写入 strm，请核对来源质量/字幕/文件是否正常并汇报。",
                                                   "status": "pending", "created": int(time.time()),
                                                   "work_id": work.get("id"), "ep": tk.get("ep"),
                                                   "strm": dst or ""})
                                    cfg["assistant_tasks"] = ats[:100]
                                except Exception:
                                    pass
                            _record({"status": "done" if dst else "strm_fail",
                                     "title": tk.get("title", ""), "ep": tk.get("ep"),
                                     "work": tk.get("work"), "work_name": work.get("title", ""),
                                     "name": fid_info.get("name", ""), "strm": dst or "",
                                     "size_bytes": _byte_count(fid_info.get("size")),
                                     "download_type": "115"})
                            continue
                    tk["progress"] = 99
                    tk["progress_text"] = "115 离线已完成，等待定位视频"
                    now = time.time()
                    tk.setdefault("_115_ready_since", now)
                    if now - float(tk["_115_ready_since"]) >= 1800:
                        result["failed"] += 1
                        _record(dict(tk, status="failed",
                                     error="115 离线任务已完成，但 30 分钟内未在下载目录找到匹配视频（可能文件被移动/删除或文件名无法识别）"))
                    else:
                        pending.append(tk)
                elif ot and str(ot.get("status")) == "-1":
                    log(f"离线任务失败 {tk.get('title','')[:40]}")
                    result["failed"] += 1
                    _detail = str(ot.get("status_text") or "").strip()
                    _record({"status": "failed", "title": tk.get("title", ""),
                             "ep": tk.get("ep"), "work": tk.get("work"),
                             "cloud_status": "-1",
                             "error": "115 离线任务失败" + (("：" + _detail) if _detail else "")})
                else:
                    pending.append(tk)          # 还在下
            tasks = pending

        tasks.extend(local_tasks)
        tasks.extend(cloud_pending)
        # ---- 2) 找缺集 ----
        destination_error = video_store.target_error(cfg, live=True) if follow_check and cfg.get("follow") else ""
        if destination_error:
            log("跳过本轮新视频下载：" + destination_error)
        now = int(time.time())
        gdef = int(((cfg.get("engine") or {}).get("interval_minutes") or 120))
        for f in (cfg.get("follow") or []) if follow_check and not destination_error else []:
            wid = str(f.get("id") or "")
            name = f.get("name") or ""
            if not wid or not name:
                continue
            if only_work and wid != str(only_work):
                continue
            iv = int(f.get("interval_minutes") or gdef) * 60
            last = int(f.get("last_check") or 0)
            if not force and last and (now - last) < iv:
                continue
            f["last_check"] = now
            have_map, work = _have_by_season(meta_dir, wid)
            if work is None:
                log(f"追番 {name}: 媒体库里找不到该作品，跳过")
                continue
            result["works"] += 1
            chans = f.get("channels") or []
            bb = ((cfg.get("sources") or {}).get("bilibili") or {})
            if chans and "bilibili" in chans and not bb.get("cookies"):
                log(f"追番 {name}: 未登录哔哩哔哩，改用蜜柑源")
            season_nums = []
            for si, s in enumerate(work.get("seasons") or []):
                try:
                    sn = int(s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1)
                except (TypeError, ValueError):
                    sn = si + 1
                if sn not in season_nums:
                    season_nums.append(sn)
            if not season_nums:
                season_nums = [1]
            season_main = max(season_nums)
            _thr = int((cfg.get("engine") or {}).get("follow_history_threshold") or 30)
            try:
                baselines = follow_baseline_seasons(work, threshold=_thr)
            except Exception as _be:
                log(f"追番 {name}: 计算历史基线失败：{str(_be)[:100]}")
                baselines = {sn: 0 for sn in season_nums}
            if len(season_nums) == 1 and "baseline_ep" in f:
                try:
                    baselines[season_nums[0]] = int(f.get("baseline_ep") or 0)
                except (TypeError, ValueError):
                    pass
            side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=work.get("path"))
            _mode = str((cfg.get("engine") or {}).get("favorite_download_mode") or "latest").lower()
            _fseasons = f.get("seasons")
            if _mode == "all":
                active_seasons = list(season_nums)
            elif isinstance(_fseasons, list) and _fseasons:
                active_seasons = []
                for _x in _fseasons:
                    try:
                        _sn = int(_x)
                    except (TypeError, ValueError):
                        continue
                    if _sn in season_nums and _sn not in active_seasons:
                        active_seasons.append(_sn)
                if season_main not in active_seasons:
                    active_seasons.append(season_main)
            else:
                active_seasons = [season_main]
            if only_season is not None:
                try:
                    _only_sn = int(only_season)
                    active_seasons = [x for x in active_seasons if int(x) == _only_sn] or [_only_sn]
                except (TypeError, ValueError):
                    pass
            _season_baselines = f.get("season_baselines") or {}
            for season in active_seasons:
                have = have_map.get(season, set())
                try:
                    if str(season) in _season_baselines:
                        base_ep = int(_season_baselines.get(str(season)) or 0)
                    else:
                        base_ep = int(baselines.get(season, 0) or 0)
                except (TypeError, ValueError):
                    base_ep = 0
                items = _items_from_sidecars(side_all, season_filter=season)
                # 元数据 sidecar 缺失/不完整时不能只依赖它，运行时也自行搜索补齐
                _side_eps = set()
                for _it in (items or []):
                    try:
                        _ep0 = _item_episode(_it)
                        if _ep0:
                            _side_eps.add(int(_ep0))
                    except Exception:
                        pass
                try:
                    _exp_eps = set(int(x) for x in _season_expected_eps(work, season))
                except Exception:
                    _exp_eps = set()
                _need_missing = [x for x in _exp_eps if x not in _side_eps and x not in have and x > base_ep]
                if items:
                    log(f"追番 {name}: 使用元数据候选源（{len(items)} 条，{season} 季）")
                if not items or _need_missing:
                    try:
                        _extra = collect_sources(cfg, name, chans, log=log) or []
                    except Exception as _ce:
                        log(f"追番 {name}: 运行时补搜来源失败：{str(_ce)[:100]}")
                        _extra = []
                    if _extra:
                        log(f"追番 {name}: 运行时补搜到 {len(_extra)} 条（元数据缺 {len(_need_missing)} 集）")
                        items = list(items or []) + list(_extra)
                    elif not items:
                        items = []
                items = list(items or [])
                if chans and "bilibili" in chans and bb.get("cookies") and season == season_main:
                    try:
                        bili_eps, _biseason = vbili.find_work_episodes(bb["cookies"], work, log=log)
                    except Exception as exc:
                        log(f"追番 {name}: B站直下探测失败：{str(exc)[:120]}")
                        bili_eps = {}
                    # 网盘离线优先；本地目录时 B 站官方源可提高优先级
                    _brole, _btarget, _bkind = _bili_storage_target(cfg)
                    _bili_primary = (_bkind == "local")
                    _remaster = {}
                    if bili_eps:
                        try:
                            _durs = {int(k): int(v.get("duration_ms") or 0)
                                     for k, v in bili_eps.items() if int(k) not in have}
                            _remaster = vbili.find_remaster_videos(bb["cookies"], name, _durs, log=log)
                        except Exception as exc:
                            log(f"追番 {name}: B站4K重制探测失败：{str(exc)[:100]}")
                    if not _bili_primary and not _remaster and bili_eps:
                        log(f"追番 {name}: B站官方源仅作备选（网盘离线优先）")
                    for _bep, _binfo in _remaster.items():
                        if _bep in have:
                            continue
                        items.append({"title": f"{name} 4K - S{season:02d}E{int(_bep):02d}", "ep": _bep,
                                      "season": season, "direct": True, "bili_ep": _binfo, "score": 20000,
                                      "remaster": True, "source": "bilibili"})
                    for _bep, _binfo in (bili_eps or {}).items():
                        if _bep in have or _bep in _remaster:
                            continue
                        items.append({"title": f"{name} - S{season:02d}E{int(_bep):02d}", "ep": _bep,
                                      "season": season, "direct": True, "bili_ep": _binfo,
                                      "score": 500 if _bili_primary else -1,
                                      "remaster": False, "source": "bilibili"})
                if not items:
                    log(f"追番 {name}: 第{season}季没找到发布源")
                    _fail_searching(wid, season, "未找到片源")
                    continue
                items = _normalize_season_items(items, work, season)
                expected = _season_expected_eps(work, season)
                pref = ""
                if isinstance(f.get("source_groups"), dict):
                    pref = str(f["source_groups"].get(str(season)) or "")
                if not pref and len(season_nums) == 1:
                    pref = str(f.get("source_group") or "")
                if not pref:
                    _wp = (cfg.get("source_prefs") or {}).get(wid) or {}
                    _pv = _wp.get(str(season)) or {}
                    pref = str((_pv.get("group") if isinstance(_pv, dict) else "") or "")
                chosen_group, _ginfo = choose_series_source(items, pref, expected_eps=expected)
                if chosen_group:
                    if len(season_nums) == 1:
                        f["source_group"] = chosen_group
                    if isinstance(f.get("source_groups"), dict):
                        f["source_groups"][str(season)] = chosen_group
                    else:
                        f["source_groups"] = {str(season): chosen_group}
                    log(f"追番 {name}: 第{season}季选源 {chosen_group}（覆盖 {_ginfo.get('coverage')}/{_ginfo.get('total')} 集"
                        f"{'，完整' if _ginfo.get('full') else '，不完整'}）")
                best = {}
                for it in items:
                    ep = _item_episode(it)
                    if not ep or ep in have or ep <= base_ep:
                        continue
                    if chosen_group and _item_group(it) != chosen_group:
                        continue
                    sc = _item_score(it)
                    if ep not in best or sc > best[ep][1]:
                        best[ep] = (it, sc)
                if not best:
                    log(f"追番 {name}: 第{season}季没有新集")
                    _fail_searching(wid, season, "未找到片源")
                    continue
                for ep in sorted(best):
                    it, sc = best[ep]
                    try:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or name or ""),
                                 "status": "queued", "stage": "已找到片源，准备下载",
                                 "source": str(it.get("source") or ""),
                                 "source_url": str(it.get("url") or it.get("magnet") or "")})
                    except Exception:
                        pass
                    if cfg.get("video_target") or cfg.get("video_fallback_target"):
                        try:
                            if video_store.has_video(cfg, work, season, ep):
                                log(f"追番 {name} S{season}E{ep}：目标目录已有视频，跳过下载")
                                linked = None
                                for _tgt in (cfg.get("video_target"), cfg.get("video_fallback_target")):
                                    if not isinstance(_tgt, dict) or not _tgt:
                                        continue
                                    try:
                                        hit = video_store.find_existing_video(cfg, _tgt, work, season, ep)
                                    except Exception:
                                        hit = None
                                    if hit:
                                        linked = hit
                                        break
                                if linked:
                                    fid = linked["mount_id"] + "~" + (linked.get("pc") or linked.get("fid") or "")
                                    dst = _write_strm(cfg, work, work.get("title") or name, fid,
                                                      linked["name"], "115", season, ep)
                                    if dst:
                                        log(f"追番 {name} S{season}E{ep}：已把现有视频写入播放地址 {linked['name']}")
                                        # 总是把本集最新状态落成 done（同一集仅保留一条记录）；
                                        # 否则先前写入的 queued 占位会永远停在“准备下载”。
                                        _record({"work": wid, "season": season, "ep": ep,
                                                 "title": linked["name"], "name": linked["name"],
                                                 "size_bytes": linked.get("size"),
                                                 "status": "done", "stage": "目标目录已有视频",
                                                 "preexisting": True, "strm": dst})
                                continue
                        except (ValueError, OSError, RuntimeError) as exc:
                            log("检查视频目录失败：" + str(exc)[:120])
                            result["failed"] += 1
                            continue
                    if it.get("direct"):
                        brole, btarget, bkind = _bili_storage_target(cfg)
                        if not btarget:
                            log("B站直下需要配置本地或 115 视频存储目录")
                            continue
                        job_id = f"bili-{wid}-{season}-{ep}"
                        extra = {"bili_kind": bkind}
                        if bkind == "local":
                            try:
                                bdest, brel = _bili_dest_path(btarget, work, season, ep)
                            except Exception as exc:
                                log(f"追番 {name}: B站直下目标路径无效：{str(exc)[:120]}")
                                result["failed"] += 1
                                continue
                            if os.path.isfile(bdest) and os.path.getsize(bdest) > 0:
                                log(f"追番 {name} S{season}E{ep}：本地目标已有视频，跳过")
                                continue
                            extra.update({"bili_dest": bdest, "bili_dest_rel": brel, "bili_uid": btarget["uid"],
                                          "bili_filename": os.path.basename(brel)})
                        else:
                            parts, fname = _bili_115_plan(work, season, ep)
                            bdest = _bili_temp_path(job_id)
                            extra.update({"bili_dest": bdest, "bili_cid": str(btarget.get("cid") or ""),
                                          "bili_mount_id": btarget.get("mount_id") or "",
                                          "bili_dir_parts": parts, "bili_filename": fname})
                        if any(t.get("bili_job") == job_id for t in tasks):
                            continue
                        _biep = it["bili_ep"]
                        _surl = (f"https://www.bilibili.com/video/{_biep.get('bvid')}"
                                 if _biep.get("bvid") else
                                 f"https://www.bilibili.com/bangumi/play/ep{_biep.get('ep_id')}")
                        tk = {"bili": True, "bili_job": job_id, "bili_ep": _biep, "bili_hash": job_id,
                              "title": it.get("title", ""), "work": wid, "rel": work["path"],
                              "library": work.get("library", "动漫"), "season": season, "ep": ep,
                              "layout": {k: work.get(k) for k in ("title", "year", "tmdb", "library")},
                              "source_url": _surl, "bili_remaster": bool(it.get("remaster")),
                              "added": int(time.time())}
                        tk.update(extra)
                        try:
                            _bili_start_job(cfg, tk, bb.get("cookies") or "", log=log)
                        except Exception as exc:
                            log(f"追番 {name}: B站直下启动失败：{str(exc)[:120]}")
                            result["failed"] += 1
                            _record({"work": wid, "season": season, "ep": ep,
                                     "title": str(it.get("title") or ""), "status": "failed",
                                     "error": str(exc)[:160]})
                            continue
                        TS.init_record(tk, "queued", now=tk.get("added"))
                        tasks.append(tk)
                        result["queued"] += 1
                        _tag = "B站4K重制首选" if it.get("remaster") else ("B站官方源优先" if _bili_primary else "B站官方源备选")
                        log(f"追番 {name}: 已开始 {_tag} S{season:02d}E{ep:02d}")
                        continue
                    ih = _resolve_infohash(it)
                    if not ih:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "片源没有可用哈希"})
                        continue
                    if any(t.get("hash") == ih for t in tasks):
                        continue
                    if (cfg.get("video_target") or cfg.get("video_fallback_target")) and not any(str(c).startswith("mount:") and
                            any(m["id"] == c[6:] and m["type"] == "115" for m in cfg.get("mounts", [])) for c in chans):
                        try:
                            url = "magnet:?xt=urn:btih:" + ih
                            local = _submit_video_target(cfg, url, log=log)
                        except (ValueError, OSError) as exc:
                            log("视频目录提交失败：" + str(exc)[:140])
                            result["failed"] += 1
                            _record({"work": wid, "season": season, "ep": ep,
                                     "title": it.get("title", ""), "status": "failed",
                                     "error": str(exc)[:160]})
                            continue
                        tasks.append(TS.init_record(dict(
                            local, hash=ih, title=it.get("title", ""), work=wid,
                            layout={k: work.get(k) for k in ("title", "year", "tmdb", "library")},
                            rel=work["path"], library=work.get("library", "动漫"),
                            season=season, ep=ep, added=int(time.time()), source_url=url),
                            "queued"))
                        result["queued"] += 1
                        continue
                    chan_cookies = _cookies_for(cfg, chans, cookies)
                    if not chan_cookies:
                        log(f"追番 {name}: 配置的渠道没有可用的 115 账号，无法离线")
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "没有可用的 115 账号"})
                        continue
                    if offline_add(chan_cookies, it.get("title", ""), ih, log=log):
                        tasks.append(TS.init_record({
                            "hash": ih, "title": it.get("title", ""), "work": wid,
                            "rel": work.get("path"), "library": work.get("library", "动漫"),
                            "season": season, "ep": ep, "added": int(time.time())}, "queued"))
                        result["queued"] += 1
                    else:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "115 离线提交失败"})
                _fail_searching(wid, season, "未找到片源")

        # 引擎本轮未处理的搜索占位（如未配置视频目录）也要落明确失败状态
        for _h in hist[-200:]:
            if str(_h.get("status") or "") == "searching":
                _h.update({"status": "failed", "error": "未配置视频存储目录或未找到片源",
                           "stage": "未配置视频存储目录或未找到片源", "at": int(time.time())})

        STATE["last_run"] = int(time.time())
        STATE["last_result"] = result
        cfg["tasks"] = tasks + deferred
        cfg["history"] = hist
        try:
            TS.cleanup(cfg, now=STATE["last_run"], max_history=TS.DEFAULT_MAX_HISTORY,
                       failed_ttl=None)
        except Exception:
            pass
        if not playback_only or result["done"] or result["failed"]:
            log(f"引擎一轮结束 {result}，待收尾任务 {len(tasks)}")
        if result["done"] and jf_refresh:
            try:
                jf_refresh()
            except Exception:
                pass
        return {"ok": True, **result}
    except Exception as e:                          # noqa: BLE001
        log(f"引擎异常 {str(e)[:160]}")
        return {"ok": False, "error": str(e)[:200]}
    finally:
        STATE["running"] = False
