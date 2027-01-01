"""哔哩哔哩 扫码登录（passport-login web qrcode）
- generate → {url, qrcode_key}
- poll    → code 86101 待扫 / 86090 已扫待确认 / 0 成功（Set-Cookie 含 SESSDATA 等）
"""
import timing
import base64, io, json, urllib.parse, urllib.request, http.cookiejar

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/122.0 Safari/537.36")
GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key={k}"
NAV = "https://api.bilibili.com/x/web-interface/nav"
HDR = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}


def _json(url, cookies=None):
    h = dict(HDR)
    if cookies:
        h["Cookie"] = cookies
    rq = urllib.request.Request(url, headers=h)
    return json.loads(urllib.request.urlopen(rq, timeout=timing.seconds("network_seconds")).read() or b"{}")


def qr_start():
    d = _json(GEN)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "bilibili qr generate 失败")
    q = d.get("data") or {}
    url = q.get("url") or ""
    try:
        import segno
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="png", scale=6, border=2)
        png = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:                              # noqa: BLE001
        png = ""
    return {"qrcode_key": q.get("qrcode_key") or "", "url": url, "qr_png": png}


def qr_poll(qrcode_key):
    """返回 {state:0待扫/1已扫待确认/2成功(cookies)/-1过期}"""
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    rq = urllib.request.Request(POLL.format(k=urllib.parse.quote(qrcode_key)), headers=HDR)
    d = json.loads(op.open(rq, timeout=timing.seconds("network_seconds")).read() or b"{}")
    data = d.get("data") or {}
    code = data.get("code")
    if code == 0:
        ck = {c.name: c.value for c in jar}
        # url 里也带一份（DedeUserID / SESSDATA / bili_jct 等）
        for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(data.get("url") or "").query).items():
            if k in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
                ck.setdefault(k, v[0] if v else "")
        pairs = [f"{k}={v}" for k, v in ck.items() if v]
        return {"state": 2, "cookies": "; ".join(pairs)}
    if code == 86090:
        return {"state": 1}
    if code == 86038:
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if code == 86101:
        return {"state": 0}
    return {"state": 0, "msg": data.get("message") or ""}


def nav(cookies):
    """验证登录态，返回昵称/uid/大会员"""
    d = _json(NAV, cookies=cookies)
    data = d.get("data") or {}
    if not data.get("isLogin"):
        return {"ok": False, "error": d.get("message") or "未登录"}
    vip = data.get("vipStatus") == 1
    return {"ok": True, "uname": data.get("uname"), "mid": data.get("mid"), "vip": vip}


# ---------------- B 站直下引擎 ----------------
import datetime as _dt
import difflib
import hashlib
import html
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error

SEARCH = "https://api.bilibili.com/x/web-interface/wbi/search/type"
SEASON = "https://api.bilibili.com/pgc/view/web/season"
PLAYURL = "https://api.bilibili.com/pgc/player/web/playurl"
SPI = "https://api.bilibili.com/x/frontend/finger/spi"
MIXIN = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
         33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
         26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
         20, 34, 44, 52]
_WBI = {"at": 0, "key": ""}
_BUVID = {"at": 0, "cookies": ""}
_BUVID_LOCK = threading.Lock()
_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _hdrs(cookies=None):
    h = dict(HDR)
    if cookies:
        h["Cookie"] = cookies
    return h


def _get_json(url, cookies=None, timeout=20):
    h = _hdrs(cookies)
    if url.startswith(SEARCH):
        # 搜索接口对 Referer 敏感：www 页会触发 v_voucher 风控，搜索页可用。
        h["Referer"] = "https://search.bilibili.com/"
    rq = urllib.request.Request(url, headers=h)
    try:
        raw = urllib.request.urlopen(rq, timeout=timeout).read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"B站接口 HTTP {exc.code}") from None
    except Exception as exc:                          # noqa: BLE001
        raise RuntimeError(f"B站接口请求失败：{str(exc)[:100]}") from None
    try:
        return json.loads(raw)
    except Exception:
        raise RuntimeError("B站接口返回不是 JSON（可能触发风控）") from None


def anonymous_cookies(force=False):
    """匿名访客 buvid cookies：搜索接口风控所需，不依赖登录态。"""
    with _BUVID_LOCK:
        if not force and _BUVID["cookies"] and time.time() - _BUVID["at"] < 1800:
            return _BUVID["cookies"]
    try:
        d = _get_json(SPI, "")
        data = d.get("data") or {}
        pairs = []
        if data.get("b_3"):
            pairs.append("buvid3=" + str(data["b_3"]))
        if data.get("b_4"):
            pairs.append("buvid4=" + str(data["b_4"]))
        ck = "; ".join(pairs)
        if ck:
            with _BUVID_LOCK:
                _BUVID.update(at=time.time(), cookies=ck)
        return ck
    except Exception:
        return ""

def _wbi_key(cookies):
    if _WBI["key"] and time.time() - _WBI["at"] < 1800:
        return _WBI["key"]
    d = _get_json(NAV, cookies)
    img = (((d.get("data") or {}).get("wbi_img") or {}).get("img_url") or "")
    sub = (((d.get("data") or {}).get("wbi_img") or {}).get("sub_url") or "")
    a = img.rsplit("/", 1)[-1].split(".")[0]
    b = sub.rsplit("/", 1)[-1].split(".")[0]
    s = a + b
    key = "".join(s[i] for i in MIXIN if i < len(s))[:32]
    if not key:
        raise RuntimeError("无法获取 B站 wbi 签名密钥")
    _WBI.update(at=time.time(), key=key)
    return key


def _signed(params, key):
    ps = dict(params)
    ps["wts"] = str(int(time.time()))
    q = "&".join(f"{urllib.parse.quote(str(k))}={urllib.parse.quote(str(v))}"
                 for k, v in sorted(ps.items()))
    return q + "&w_rid=" + hashlib.md5((q + key).encode()).hexdigest()


def _clean_title(t):
    return html.unescape(re.sub(r"<[^>]+>", "", str(t or ""))).strip()


def _norm_title(t):
    return re.sub(r"\W+", "", _clean_title(t).lower())


def _search_result(cookies, search_type, keyword, page=1):
    """搜索接口统一处理：匿名默认带 buvid cookies，风控时刷新重试。"""
    base_ck = str(cookies or "")
    ck = base_ck or anonymous_cookies()
    last = None
    for attempt in range(3):
        try:
            d = _get_json(SEARCH + "?" + _signed(
                {"search_type": search_type, "keyword": keyword, "page": int(page)},
                _wbi_key(ck)), ck)
        except Exception as exc:                      # noqa: BLE001
            last = exc
            if attempt < 2:
                time.sleep(0.35 * (attempt + 1))
                if not base_ck:
                    ck = anonymous_cookies(force=True)
                continue
            raise
        code = d.get("code")
        if code not in (0, None):
            if code in (-412, -352, -509) and attempt < 2:
                time.sleep(0.45 * (attempt + 1))
                if not base_ck:
                    ck = anonymous_cookies(force=True)
                continue
            raise RuntimeError(d.get("message") or "B站搜索失败")
        data = d.get("data") or {}
        if "result" in data:
            return data.get("result") or []
        if attempt < 2 and (data.get("v_voucher") or not data):
            time.sleep(0.35 * (attempt + 1))
            if not base_ck:
                ck = anonymous_cookies(force=True)
            continue
        if data.get("v_voucher"):
            raise RuntimeError("B站搜索触发风控(v_voucher)，可配置 cookies 后重试")
        return []
    if last is not None:
        raise last
    return []


def search_bangumi(cookies, keyword):
    """返回番剧搜索结果 [{season_id,title,...}]。"""
    out = []
    for x in _search_result(cookies, "media_bangumi", keyword):
        try:
            sid = int(x.get("season_id") or 0)
        except (TypeError, ValueError):
            sid = 0
        if sid <= 0:
            continue
        out.append({"season_id": sid, "title": _clean_title(x.get("title")),
                    "index_show": _clean_title(x.get("index_show")),
                    "season_type_name": x.get("season_type_name") or ""})
    return out


def _duration_seconds(value):
    s = str(value or "").strip()
    if not s:
        return 0
    try:
        if ":" in s:
            total = 0
            for part in s.split(":"):
                total = total * 60 + int(part or 0)
            return total
        return int(float(s))
    except (TypeError, ValueError):
        return 0


def search_videos(cookies, keyword, page=1):
    """搜索 UGC 视频（用于侦查 UP 主 4K 重制版）。"""
    out = []
    for x in _search_result(cookies, "video", keyword, page=page):
        if not x.get("bvid"):
            continue
        out.append({"bvid": str(x.get("bvid")), "title": _clean_title(x.get("title")),
                    "duration": _duration_seconds(x.get("duration")),
                    "author": x.get("author") or "", "play": int(x.get("play") or 0),
                    "desc": _clean_title(x.get("description"))[:200]})
    return out


def find_remaster_videos(cookies, title, durations, log=None):
    """按官方分集时长核对 UP 主 4K 重制版；只有时长正确才作为高质量首选。"""
    if not durations:
        return {}
    nt = _norm_title(title)
    seen, candidates = set(), []
    for kw in (str(title) + " 4K", str(title) + " 4K 修复"):
        try:
            rs = search_videos(cookies, kw)
        except Exception:
            rs = []
        for x in rs:
            if x["bvid"] in seen:
                continue
            seen.add(x["bvid"])
            if nt and nt not in _norm_title(x["title"]):
                continue
            if not re.search(r"(4k|2160|uhd|超分|超清修复|修复版|重制|修复)", x["title"], re.I):
                continue
            if not re.search(r"(4k|2160|uhd)", x["title"], re.I):
                continue
            candidates.append(x)
    # 优先时长精确匹配；同集多条取播放量最高
    matched = {}
    for ep, ms in durations.items():
        if not ms:
            continue
        ok = [x for x in candidates if x.get("duration") and
              abs(x["duration"] * 1000 - int(ms)) <= max(90000, int(ms) * 0.02)]
        if not ok:
            continue
        best = max(ok, key=lambda x: x.get("play") or 0)
        matched[int(ep)] = {"ep": int(ep), "bvid": best["bvid"], "title": best["title"],
                            "duration_ms": best["duration"] * 1000, "remaster": True,
                            "author": best.get("author") or "", "play": best.get("play") or 0}
        if log:
            log(f"B站4K重制候选：第{ep}集 {best['title'][:40]}（{best.get('author','')}）")
    return matched


def season_episodes(cookies, season_id):
    """拉番剧分集：{ep:int, ep_id, cid, bvid, title, long_title} 列表（仅正片）。"""
    d = _get_json(f"{SEASON}?season_id={int(season_id)}", cookies)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "B站番剧信息失败")
    res = d.get("result") or {}
    out = []
    for idx, e in enumerate(res.get("episodes") or [], 1):
        if e.get("section_type") not in (None, 0):
            continue
        if "预告" in str(e.get("badge") or ""):
            continue
        title = _clean_title(e.get("title"))
        long_title = _clean_title(e.get("long_title"))
        # PGC season payloads usually put the episode number in `title`, but
        # some seasons use a display label there and put "第N话" in
        # `long_title`. A numeric 0 is a section/intro item, not an episode.
        m = re.fullmatch(r"\d+(?:\.\d+)?", title)
        split_part = re.fullmatch(r"(\d+)[上下]", title)
        ep = (int(float(title)) if m else
              (int(split_part.group(1)) if split_part else
               (_parse_video_episode(title) or
                _parse_video_episode(long_title) or 0)))
        if ep <= 0:
            continue
        ep_id = e.get("ep_id") or e.get("id")
        cid = e.get("cid")
        if not ep_id or not cid:
            continue
        out.append({"ep": ep, "ep_id": int(ep_id), "cid": int(cid),
                    "bvid": e.get("bvid") or "", "title": title,
                    "long_title": long_title,
                    "duration_ms": e.get("duration") or 0,
                    "pub_time": int(e.get("pub_time") or 0)})
    out.sort(key=lambda x: x["ep"])
    return out


def _season_key(title):
    """(规范化基础名, 季号) —— 忽略 ～副标题～、标点与季号写法差异。"""
    t = _clean_title(title)
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*[季期]", t)
    sn = None
    if m:
        v = m.group(1)
        if v.isdigit():
            sn = int(v)
        else:
            digits = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
            if v == "十":
                sn = 10
            elif "十" in v:
                a, _, b = v.partition("十")
                sn = (digits.get(a, 1) if a else 1) * 10 + (digits.get(b, 0) if b else 0)
            else:
                sn = digits.get(v)
    if sn is None:
        m = re.search(r"\b(?:Season|Part)\s*(\d+)", t, re.I)
        if m:
            sn = int(m.group(1))
        else:
            m = re.search(r"\bS(\d{1,2})\b", t, re.I)
            if m:
                sn = int(m.group(1))
    base = re.sub(r"[～〜~][^～〜~]*[～〜~]", " ", t)
    base = re.sub(r"第\s*[0-9一二三四五六七八九十]+\s*[季期部]", " ", base)
    base = re.sub(r"\b(?:Season|Part|S)\s*\d+\b", " ", base, flags=re.I)
    base = re.sub(r"第\s*\d+\s*部分?", " ", base)
    return _norm_title(base), sn


def _dub_variant(title):
    low = str(title or "").lower()
    return any(x in low for x in ("中配版", "国配", "國語", "普通话", "普通話",
                                  "粤语", "粵語", "台配", "中配"))


_SPINOFF_TOKENS = ("q版", "小剧场", "特别篇", "剧场版", "番外", "迷你",
                   "总集篇", "總集篇", "短片", "电影版", "映画")


_MOVIE_TITLE_TOKENS = ("剧场版", "电影版", "映画")


def _spinoff_conflict(title, titles, allow_movie_tokens=False):
    low = _clean_title(title).lower()
    joined = " ".join(_clean_title(t).lower() for t in titles if t)
    for token in _SPINOFF_TOKENS:
        if allow_movie_tokens and token in _MOVIE_TITLE_TOKENS:
            continue
        if token in low and token not in joined:
            return True
    return False


def _base_match_score(title, titles):
    nb = _season_key(title)[0]
    if not nb:
        return 0
    best = 0
    for t in titles:
        tb = _season_key(t)[0] or _norm_title(t)
        if not tb:
            continue
        if nb == tb:
            best = max(best, 100)
        elif len(tb) >= 4 and (tb in nb or nb in tb):
            best = max(best, 20 + min(len(tb), 10))
    return best


def _is_movie_work(work):
    try:
        import library as _L
        return _L.is_movie_work(work)
    except Exception:                                     # noqa: BLE001
        return str((work or {}).get("library") or "") == "电影"


def _work_season_hint(work):
    for key in ("season_number", "seasonNumber", "seasonnumber"):
        raw = work.get(key)
        if raw in (None, ""):
            continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            return n
    for key in ("season_label", "seasonLabel", "seasonlabel"):
        raw = work.get(key)
        if raw:
            n = _season_key(str(raw))[1]
            if n:
                return n
    for key in ("title", "name"):
        raw = work.get(key)
        if raw:
            n = _season_key(str(raw))[1]
            if n:
                return n
    return None


def _cn_num_value(text):
    text = str(text or "").strip()
    if text.isdigit():
        return int(text)
    digits = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    if text == "十":
        return 10
    if "十" in text:
        a, _, b = text.partition("十")
        return digits.get(a, 1) * 10 + digits.get(b, 0)
    return digits.get(text)


def _part_number(title):
    t = _clean_title(title)
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*部分", t)
    if m:
        return _cn_num_value(m.group(1)) or None
    m = re.search(r"\bPart\s*(One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|\d+)",
                  t, re.I)
    if m:
        v = m.group(1).lower()
        words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
        return words.get(v) or int(v) if v.isdigit() else None
    return None


def _fit_work_part(title, eps, expected_count):
    if not eps or not expected_count or len(eps) == expected_count:
        return eps
    part = _part_number(title)
    if not part or len(eps) < expected_count:
        return eps
    offset = (part - 1) * expected_count
    if offset + expected_count > len(eps):
        return eps
    out = []
    for local_ep, e in enumerate(eps[offset:offset + expected_count], 1):
        item = dict(e)
        item["source_ep"] = e.get("ep")
        item["ep"] = local_ep
        out.append(item)
    return out


def _cn_season(n):
    nums = "零一二三四五六七八九"
    if 0 < n < 10:
        return "第" + nums[n] + "季"
    if n == 10:
        return "第十季"
    if n < 100:
        tens, ones = divmod(n, 10)
        return "第" + (nums[tens] if tens > 1 else "") + "十" + (nums[ones] if ones else "") + "季"
    return f"第{n}季"


def _query_aliases(work):
    """Build title/alias queries; include nfo season metadata and series title."""
    raw = []
    for key in ("title", "name", "series_title", "originaltitle",
                "original_title", "sorttitle"):
        value = work.get(key)
        if value:
            raw.append(str(value))
    for value in (work.get("aliases") or work.get("alias") or []):
        if value:
            raw.append(str(value))
    season_no = _work_season_hint(work)
    season_label = ""
    for key in ("season_label", "seasonLabel", "seasonlabel"):
        if work.get(key):
            season_label = str(work.get(key)).strip()
            break
    low = []
    for t in raw:
        if t in low:
            continue
        low.append(t)
        stripped = re.sub(r"[～〜~][^～〜~]*[～〜~]", " ", t)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if stripped and stripped not in low:
            low.append(stripped)
        base = re.sub(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季期部]|Season\s*\d+|Part\s*\d+|S\s*\d+).*$",
                      "", stripped, flags=re.I).strip()
        if base and base not in low:
            low.append(base)
    qualified = []
    if season_no:
        labels = []
        for lab in (season_label, _cn_season(season_no), f"第{season_no}季"):
            lab = str(lab or "").strip()
            if lab and lab not in labels:
                labels.append(lab)
        bases = []
        for t in (work.get("title"), work.get("series_title"), raw[0] if raw else ""):
            t = str(t or "").strip()
            if not t or t in bases:
                continue
            base = re.sub(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季期部]|Season\s*\d+|Part\s*\d+|S\s*\d+).*$",
                          "", t, flags=re.I).strip()
            if base and base not in bases:
                bases.append(base)
        for base in bases:
            for lab in labels:
                q = f"{base} {lab}"
                if q not in qualified:
                    qualified.append(q)
    main_title = str(work.get("title") or work.get("name") or "")
    out = []
    if _season_key(main_title)[1] is None and qualified:
        ordered = qualified + [main_title] + low
    else:
        ordered = low + qualified
    for q in ordered:
        q = str(q or "").strip()
        if q and q not in out:
            out.append(q)
    return out[:10]


def _season_candidates(cookies, titles, declared, work_seasons=None, movie=False):
    """Collect B站 PGC rows matching the work title and season constraints."""
    found = {}
    explicit_found = False
    for query in titles:
        if not query:
            continue
        try:
            rows = search_bangumi(cookies, str(query))
        except Exception:
            continue
        for row in rows:
            xt = str(row.get("title") or "")
            sid = int(row.get("season_id") or 0)
            if not sid:
                continue
            bscore = _base_match_score(xt, titles)
            if bscore <= 0 or _spinoff_conflict(xt, titles, allow_movie_tokens=movie):
                continue
            sn = _season_key(xt)[1]
            if declared is not None:
                if sn is not None and sn != declared:
                    continue
                seasonless = sn is None
            else:
                if sn is not None and work_seasons and sn not in work_seasons and sn != 1:
                    continue
                seasonless = sn is None
            if sn is not None:
                explicit_found = True
            rank = (0 if sn is not None else 1,
                    1 if _dub_variant(xt) else 0,
                    -bscore, sid)
            prev = found.get(sid)
            if prev is None or rank < prev[0]:
                found[sid] = (rank, row, seasonless, sn, bscore)
        if explicit_found:
            break
    ordered = sorted(found.values(), key=lambda item: item[0])
    return [(row, seasonless, sn, bscore)
            for _rank, row, seasonless, sn, bscore in ordered]


def match_season(cookies, titles):
    """按作品标题/别名匹配唯一 B站番剧季，并拒绝误配到其他季。"""
    declared = next((_season_key(t)[1] for t in titles
                     if _season_key(t)[1] is not None), None)
    rows = []
    for row, seasonless, _sn, _bscore in _season_candidates(cookies, titles, declared):
        if seasonless and declared is not None and declared > 1:
            continue
        rows.append(row)
    if not rows:
        return None
    rows.sort(key=lambda x: (1 if _dub_variant(x.get("title")) else 0,
                             int(x.get("season_id") or 0)))
    return rows[0]


def _work_episode_dates(work, season_no=None):
    seasons = [s for s in (work.get("seasons") or []) if isinstance(s, dict)]
    if not seasons:
        return {}
    target = None
    if season_no is not None:
        for s in seasons:
            try:
                if int(s.get("season") or 1) == int(season_no):
                    target = s
                    break
            except (TypeError, ValueError):
                continue
    if target is None:
        def _sn(s):
            try:
                return int(s.get("season") or 1)
            except (TypeError, ValueError):
                return 1
        target = max(seasons, key=_sn)
    out = {}
    for e in target.get("episodes") or []:
        if not isinstance(e, dict):
            continue
        try:
            ep = int(e.get("ep") or 0)
        except (TypeError, ValueError):
            continue
        if ep > 0:
            out[ep] = str(e.get("aired") or "")
    return out


def _work_expected_episodes(work):
    return _work_episode_dates(work)


def _day_from_text(value):
    m = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", str(value or ""))
    if not m:
        return None
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _day_from_ts(value):
    try:
        ts = int(value or 0)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    try:
        return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


_BILI_EARLY_TOLERANCE_DAYS = 7


def _validate_bili_episodes(eps, expected):
    """Return a match score, or None when the candidate is clearly wrong.

    A Bilibili episode may be published arbitrarily later than its metadata
    air date (4K remasters, repairs, complete collections).  Only clearly
    earlier publications are rejected, with a small tolerance for timezone
    differences or early leaks.  Episode count matching is unchanged.
    """
    if not eps or not expected:
        return None
    # Some PGC seasons expose an auxiliary item as episode 0. It must not
    # affect season matching, the displayed count, or the downloadable map.
    eps = [e for e in eps if _positive_episode_number(e.get("ep"))]
    if not eps:
        return None
    diff_count = abs(len(eps) - len(expected))
    if diff_count > max(1, len(expected) // 5):
        return None
    late_days = []
    for e in eps:
        ep = int(e.get("ep") or 0)
        aired = expected.get(ep)
        if not aired or not e.get("pub_time"):
            continue
        a = _day_from_text(aired)
        p = _day_from_ts(e.get("pub_time"))
        if not a or not p:
            continue
        delta = (p - a).days
        if delta < -_BILI_EARLY_TOLERANCE_DAYS:
            return None
        late_days.append(max(0, delta))
    if late_days:
        late_days.sort()
        return (diff_count, late_days[len(late_days) // 2])
    return (diff_count, 999)


def _positive_episode_number(value):
    try:
        return int(value or 0) > 0
    except (TypeError, ValueError):
        return False


def _parse_video_episode(title):
    t = _clean_title(title)
    m = re.search(r"\bS\d{1,2}E(\d{1,4})\b", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*(\d{1,4})\s*[话話集回]", t)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(?:EP?|E)\s*(\d{1,4})\b", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"[\[【](\d{1,3})[\]】]", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:^|[\s\-–—_])(\d{1,3})\s*$", t)
    return int(m.group(1)) if m else None


_UGC_REJECT = re.compile(
    r"(?:總集篇|总集篇|全[两兩三四五六七八九十\d]+季|"
    r"一口气|一口氣|解说|解說|混剪|切片|reaction|预告|預告|"
    r"(?<![a-z])pv(?![a-z])|(?<![a-z])op(?![a-z])|(?<![a-z])ed(?![a-z])|"
    r"ost|原声|原聲|主题曲|主題曲|片头|片頭|片尾|ncop|nced|(?<![a-z])menu(?![a-z])|"
    r"特典|剧场版|劇場版|电影版|电影|電影|(?<![a-z])mad(?![a-z])|"
    r"(?<![a-z])amv(?![a-z])|片段|速看|(?<![a-z])cut(?![a-z])|"
    r"配音后谈|配音後談|后谈|後談|广播剧|廣播劇|广播第|廣播第|广播回|廣播回|"
    r"访谈|訪談|採訪|采访|座谈|座談|主创|主創|声优|聲優|"
    r"有声书|有聲書|有声小说|有聲小說|有声剧|有聲劇|听书|聽書|"
    r"ai朗读|ai朗讀|ai配音|朗读版|朗讀版|(?<![a-z])tts(?![a-z])|"
    r"第?\d{1,3}\s*[-~–]\s*\d{1,3}\s*[话話集回])", re.I)
_UGC_MULTIPART_REJECT = re.compile(
    r"(?:全集|合集|全\s*\d+\s*[话話集回])", re.I)
_UGC_REJECT_MOVIE_TOKENS = re.compile(r"剧场版|劇場版|电影版|電影版|电影|電影", re.I)
_UGC_MOVIE_EXTRA_REJECT = re.compile(
    r"(?:前|后)\s*\d+\s*分钟|语音|直播|生放送|生配信|音声|舞台|见面会|"
    r"上映会|上映纪念|花絮|特报|特報|teaser|(?<![a-z])cm(?![a-z])|"
    r"バースデー|誕生日|記念|纪念|新番|补番|追番|盘点", re.I)


def _ugc_rejected(title, movie=False):
    """Whether a Bilibili UGC title is not the main content for this work."""
    if not movie:
        return bool(_UGC_REJECT.search(title))
    stripped = _UGC_REJECT_MOVIE_TOKENS.sub("", title)
    if _UGC_REJECT.search(stripped):
        return True
    return bool(_UGC_MOVIE_EXTRA_REJECT.search(title))


def _movie_title_close(alias, release):
    """Fuzzy title match for movie uploads with small subtitle differences."""
    if not alias or not release:
        return False
    width = len(alias)
    for start in range(0, max(1, len(release) - width + 1)):
        window = release[start:start + width]
        if difflib.SequenceMatcher(None, alias, window).ratio() >= 0.85:
            return True
    return False


_MOVIE_PART_GENERIC = ("正片", "全集", "完整版", "高清", "超清", "中字", "熟肉",
                       "无删减", "未删减", "电影", "剧场版")


def _movie_part_ok(part, titles):
    """Reject a movie upload whose part title is not the film itself."""
    text = _clean_title(part)
    if not text:
        return True
    if _ugc_rejected(text, movie=True):
        return False
    if _title_base_matches(text, titles, movie=True):
        return True
    if text in ("上", "下", "上集", "下集"):
        return True
    if any(token in text for token in _MOVIE_PART_GENERIC):
        return True
    return not re.search(r"[\u4e00-\u9fff]", text)


def _title_base_matches(title, titles, movie=False):
    nb = _season_key(title)[0]
    for t in titles:
        tb = _season_key(t)[0] or _norm_title(t)
        if not tb or not nb:
            continue
        if tb == nb:
            return True
        if len(tb) >= 4 and (tb in nb or nb in tb):
            return True
        if movie and len(tb) >= 4 and _movie_title_close(tb, nb):
            return True
    return False


def _season_ok_for_work(title, work_title, work_seasons):
    vsn = _season_key(title)[1]
    declared = _season_key(work_title)[1]
    if declared is not None:
        if vsn == declared:
            return True
        if vsn is None:
            return declared == 1
        return False
    if vsn is not None:
        return vsn in work_seasons or (vsn == 1 and 1 in work_seasons)
    return len(work_seasons) <= 1 or 1 in work_seasons


def _target_season(title, work_title, work_seasons, declared=None):
    vsn = _season_key(title)[1]
    if declared is None:
        declared = _season_key(work_title)[1]
    if vsn is not None and vsn in work_seasons:
        return vsn
    if declared is not None and declared in work_seasons:
        return declared
    if len(work_seasons) == 1:
        return work_seasons[0]
    if 1 in work_seasons:
        return 1
    return None


def _default_quality(title):
    low = str(title or "").lower()
    sc, q = 0, {}
    if "4k" in low or "2160p" in low:
        sc += 1000
        q["resolution"] = "2160p"
    elif "1080p" in low or "1080" in low:
        sc += 500
        q["resolution"] = "1080p"
    elif "720p" in low:
        sc += 150
        q["resolution"] = "720p"
    if ("4k" in low or "2160p" in low) and any(
            x in title for x in ("修复", "修復", "重制", "重製", "remaster")):
        sc += 300
    if any(x in title for x in ("中字", "字幕", "简中", "繁中", "双语", "雙語")):
        sc += 70
        q["subtitles"] = "中文"
    return sc, q, []


def _base_query(title):
    return re.sub(
        r"\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|Season\s*\d+|S\d+|Part\s*\d+).*$",
        "", str(title or ""), flags=re.I).strip()


def _iso_from_ts(value):
    try:
        ts = int(value or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts > 0 else ""


def collect_for_work(work, aliases=None, wanted=None, cookies="", quality_fn=None,
                     log=None):
    """采集单部作品的 B 站来源（官方番剧集数 + UP 主单集/4K 视频）。

    返回 ({(season, ep): [candidate,...]}, errors)。候选字段与现有来源兼容，
    并附带 direct/bili_ep 供应用按 B 站直下使用。
    """
    work_title = str(work.get("title") or work.get("name") or "")
    is_movie = _is_movie_work(work)
    movie_single = is_movie
    try:
        import library as _L
        movie_single = _L.is_single_episode_movie(work)
    except Exception:                                     # noqa: BLE001
        pass
    work_seasons = []
    allowed = set()
    for s in (work.get("seasons") or []):
        if not isinstance(s, dict):
            continue
        try:
            sn = int(s.get("season") or 1)
        except (TypeError, ValueError):
            continue
        if sn not in work_seasons:
            work_seasons.append(sn)
        for e in s.get("episodes") or []:
            try:
                allowed.add((sn, int(e.get("ep") or 0)))
            except (TypeError, ValueError):
                continue
    if wanted is not None:
        allowed = {(int(sn), int(ep)) for sn, ep in wanted}
    if not work_seasons:
        work_seasons = sorted({s for s, _ in allowed}) or [1]
    if not allowed:
        return {}, []
    qfn = quality_fn or _default_quality
    titles = []
    for a in _query_aliases(work):
        a = str(a or "").strip()
        if a and a not in titles:
            titles.append(a)
    for a in (aliases or []):
        a = str(a or "").strip()
        if a and a not in titles:
            titles.append(a)
    if not titles:
        return {}, []
    queries = titles[:6]
    declared = _work_season_hint(work)
    found, errors = {}, []
    official_by_key, official_durations = {}, {}
    official_target = None
    observed = set()

    # 1) 官方番剧：按季匹配后取该季分集；无季号条目按分集/日期校验
    candidates = _season_candidates(cookies, titles, declared, work_seasons,
                                    movie=is_movie)
    best_official = None
    for row, seasonless, _sn, bscore in candidates[:6]:
        sid = int(row.get("season_id") or 0)
        if not sid or sid in observed:
            continue
        target = _target_season(str(row.get("title") or ""), work_title,
                                work_seasons, declared=declared)
        if target is None:
            continue
        expected = _work_episode_dates(work, target)
        try:
            eps = season_episodes(cookies, sid)
        except Exception as exc:                      # noqa: BLE001
            errors.append(f"bilibili: {str(exc)[:100]}")
            continue
        if not eps:
            continue
        if expected:
            eps = _fit_work_part(work_title, eps, len(expected))
            match_score = _validate_bili_episodes(eps, expected)
            if match_score is None:
                continue
        elif seasonless and declared is not None and declared > 1:
            continue
        else:
            match_score = (0, 0)
        observed.add(sid)
        rank = (0 if not seasonless else 1,
                match_score,
                1 if _dub_variant(row.get("title")) else 0,
                -bscore, sid)
        if best_official is None or rank < best_official[0]:
            best_official = (rank, sid, row, target, eps)
    if best_official:
        _rank, sid, season, target, eps = best_official
        official_target = target
        expected_for_part = _work_episode_dates(work, target)
        if expected_for_part:
            eps = _fit_work_part(work_title, eps, len(expected_for_part))
        season_title = str(season.get("title") or work_title)
        for e in eps:
            ep = int(e.get("ep") or 0)
            key = (target, ep)
            if key not in allowed:
                continue
            dur = int(e.get("duration_ms") or 0)
            if dur:
                official_durations[ep] = dur
            long_title = str(e.get("long_title") or "").strip()
            title = f"{season_title} 第{ep}话" + (f" {long_title}" if long_title else "")
            q = {"platform": "bilibili", "official": True, "subtitles": "中文",
                 "group": "B站"}
            if dur:
                q["duration_ms"] = dur
            official_by_key[key] = {
                "source": "bilibili",
                "season": int(target),
                "release_title": title,
                "magnet": "",
                "infohash": "",
                "torrent_url": "",
                "size": 0,
                "pub": _iso_from_ts(e.get("pub_time")),
                "page_url": f"https://www.bilibili.com/bangumi/play/ep{int(e.get('ep_id') or 0)}",
                "score": 500,
                "quality": q,
                "episode": int(ep),
                "direct": True,
                "remaster": False,
                "bili_ep": {
                    "ep": int(ep),
                    "ep_id": int(e.get("ep_id") or 0),
                    "cid": int(e.get("cid") or 0),
                    "bvid": str(e.get("bvid") or ""),
                    "season_id": int(sid),
                    "title": str(e.get("title") or str(ep)),
                    "long_title": long_title,
                    "duration_ms": dur,
                },
            }

    # 2) UP 主视频：搜单集/4K 重制，按 UGC 分 P 展开后过滤非正片与错误时长
    vids = {}
    for q in queries:
        for page in (1, 2):
            try:
                rows = search_videos(cookies, q, page=page)
                if log:
                    log(f"B站视频搜索 {q} p{page}: {len(rows)} 条")
            except Exception as exc:                  # noqa: BLE001
                errors.append(f"bilibili: {str(exc)[:100]}")
                break
            for v in rows:
                bvid = str(v.get("bvid") or "")
                if bvid and bvid not in vids:
                    vids[bvid] = v
            if not rows:
                break
    remasters, ups = {}, {}
    for bvid, v in vids.items():
        vt = _clean_title(v.get("title"))
        if not vt or _ugc_rejected(vt, is_movie):
            continue
        if _spinoff_conflict(vt, titles, allow_movie_tokens=is_movie):
            continue
        if not _season_ok_for_work(vt, work_title, work_seasons):
            continue
        if not _title_base_matches(vt, titles, movie=is_movie):
            continue
        target = _target_season(vt, work_title, work_seasons)
        if target is None:
            continue
        base_ep = _parse_video_episode(vt)
        if base_ep is not None and base_ep <= 0:
            continue
        try:
            pages = _ugc_pages(cookies, bvid)
        except Exception as exc:                      # noqa: BLE001
            errors.append(f"bilibili: {str(exc)[:100]}")
            continue
        # Aggregate-looking titles can still be a genuine episode multi-P
        # upload. Keep them only when the page list exposes separate parts;
        # the normal episode-number, duration, and allowed-season filters
        # below decide which parts are usable.
        if _UGC_MULTIPART_REJECT.search(vt) and len(pages) <= 1:
            continue
        if movie_single and len(pages) != 1:
            continue
        try:
            total_duration = int(v.get("duration") or 0)
        except (TypeError, ValueError):
            total_duration = 0
        for p in pages:
            page_no = int(p.get("page") or 0)
            cid = int(p.get("cid") or 0)
            if page_no <= 0 or cid <= 0:
                continue
            part = _clean_title(p.get("part") or "")
            if movie_single and not _movie_part_ok(part, titles):
                continue
            part_ep = _parse_video_episode(part)
            if movie_single:
                ep = 1
            else:
                ep = part_ep if part_ep is not None else (
                    base_ep + page_no - 1 if base_ep is not None else
                    (page_no if len(pages) > 1 else None))
            if ep is None or ep <= 0:
                continue
            key = (target, ep)
            if key not in allowed:
                continue
            try:
                duration = int(p.get("duration") or (total_duration if len(pages) == 1 else 0))
            except (TypeError, ValueError):
                duration = 0
            off_ms = official_durations.get(ep) if target == official_target else 0
            if off_ms:
                if not duration or abs(duration * 1000 - off_ms) > max(90000, off_ms * 0.02):
                    continue
            else:
                short = any(x in work_title for x in ("迷你", "迷你动画", "短", "ショート"))
                if duration < (30 if short else 60) or duration > 10800:
                    continue
            title = vt if len(pages) == 1 else f"{vt} P{page_no}"
            low = title.lower()
            is4k = ("4k" in low or "2160p" in low or "uhd" in low)
            remaster = bool(is4k and off_ms)
            res = qfn(title)
            if isinstance(res, tuple) and len(res) >= 2:
                sc, q = res[0], res[1]
            else:
                sc, q = res, {}
            q = dict(q or {})
            q["platform"] = "bilibili"
            q["group"] = "B站"
            q["up"] = str(v.get("author") or "")
            q["play"] = int(v.get("play") or 0)
            if duration:
                q["duration_ms"] = duration * 1000
            if remaster:
                sc = 20000
                q["resolution"] = "2160p"
                q["remaster"] = True
            cand = {
                "source": "bilibili", "season": int(target),
                "release_title": title, "magnet": "", "infohash": "",
                "torrent_url": "", "size": 0, "pub": "",
                "page_url": f"https://www.bilibili.com/video/{bvid}?p={page_no}",
                "score": int(sc or 0), "quality": q, "episode": int(ep),
                "direct": True, "remaster": bool(remaster),
                "bili_ep": {
                    "ep": int(ep), "ep_id": 0, "cid": cid, "page": page_no,
                    "bvid": bvid, "title": title, "long_title": part,
                    "duration_ms": duration * 1000,
                    "author": str(v.get("author") or ""),
                    "play": int(v.get("play") or 0),
                },
            }
            bucket = remasters if remaster else ups
            prev = bucket.get(key)
            if prev is None or (cand["score"], cand["bili_ep"]["play"]) > (
                    prev["score"], prev["bili_ep"]["play"]):
                bucket[key] = cand

    # 3) 每集最多保留：最佳 4K 重制（若有）、官方集、最佳其他 UP 视频
    for key in set(official_by_key) | set(remasters) | set(ups):
        picked = []
        if key in remasters:
            picked.append(remasters[key])
        if key in official_by_key:
            picked.append(official_by_key[key])
        if key not in remasters and key in ups:
            picked.append(ups[key])
        if picked:
            seen, unique = set(), []
            for cand in picked:
                bili = cand.get("bili_ep") or {}
                ident = (cand.get("release_title"), cand.get("page_url"),
                         bili.get("bvid"), bili.get("ep_id"))
                if ident in seen:
                    continue
                seen.add(ident)
                unique.append(cand)
            found[key] = unique
    return found, sorted(set(errors))


def find_work_episodes(cookies, work, log=None):
    """给作品找 B站番剧并返回 {ep: epinfo}；找不到返回 {}。

    标题别名与 nfo season_number/season_label 一并参与检索；无季号的 B 站条目
    只有在分集数/播出日期与作品本季吻合时才作为兜底匹配，避免误配到其他季。
    """
    titles = _query_aliases(work)
    declared = _work_season_hint(work)
    work_seasons = set()
    for s in (work.get("seasons") or []):
        if not isinstance(s, dict):
            continue
        try:
            work_seasons.add(int(s.get("season") or 1))
        except (TypeError, ValueError):
            continue
    expected = _work_expected_episodes(work)
    candidates = _season_candidates(cookies, titles, declared, work_seasons,
                                    movie=_is_movie_work(work))
    best = None
    work_title = str(work.get("title") or work.get("name") or "")
    for row, seasonless, sn, bscore in candidates[:8]:
        sid = int(row.get("season_id") or 0)
        if not sid:
            continue
        try:
            eps = season_episodes(cookies, sid)
        except Exception:
            continue
        if not eps:
            continue
        if expected:
            eps = _fit_work_part(work_title, eps, len(expected))
            match_score = _validate_bili_episodes(eps, expected)
            if match_score is None:
                continue
        elif seasonless and declared is not None and declared > 1:
            continue
        else:
            match_score = (0, 0)
        rank = (0 if not seasonless else 1,
                match_score,
                1 if _dub_variant(row.get("title")) else 0,
                -bscore,
                sid)
        if best is None or rank < best[0]:
            best = (rank, row, eps)
    if not best:
        collected, _errors = collect_for_work(work, cookies=cookies, log=log)
        ugc = {}
        for (_sn, ep), candidates_for_ep in collected.items():
            hit = next((c.get("bili_ep") for c in candidates_for_ep
                        if (c.get("bili_ep") or {}).get("bvid")
                        and not (c.get("bili_ep") or {}).get("ep_id")), None)
            if hit:
                ugc[int(ep)] = hit
        if ugc:
            if log:
                log(f"B站直下：未匹配官方番剧，UP主来源展开 {len(ugc)} 集")
            return ugc, {"season_id": 0, "title": work_title, "ugc": True}
        if log:
            log(f"B站直下：未匹配到《{work.get('title') or ''}》的番剧")
        return {}, None
    _rank, season, eps = best
    if expected:
        eps = _fit_work_part(work_title, eps, len(expected))
    if log:
        log(f"B站直下：匹配《{season['title']}》 season_id={season['season_id']}（{len(eps)} 集）")
    return {e["ep"]: e for e in eps}, season


def _ugc_pages(cookies, bvid):
    d = _get_json("https://api.bilibili.com/x/web-interface/view?bvid=" + urllib.parse.quote(str(bvid)),
                  cookies)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "B站获取视频信息失败")
    data = d.get("data") or {}
    pages = data.get("pages") or []
    if not pages:
        pagelist = _get_json(
            "https://api.bilibili.com/x/player/pagelist?bvid=" + urllib.parse.quote(str(bvid)),
            cookies)
        pdata = pagelist.get("data") or []
        pages = pdata if isinstance(pdata, list) else pdata.get("pages") or []
    if not pages and data.get("cid"):
        pages = [{"page": 1, "cid": data.get("cid"), "part": data.get("title") or "",
                  "duration": data.get("duration") or 0}]
    result = []
    for ix, p in enumerate(pages, 1):
        try:
            cid = int(p.get("cid") or 0)
            page_no = int(p.get("page") or ix)
        except (TypeError, ValueError, AttributeError):
            continue
        if cid > 0 and page_no > 0:
            result.append({"page": page_no, "cid": cid,
                           "part": str(p.get("part") or ""),
                           "duration": int(p.get("duration") or 0)})
    if not result:
        raise RuntimeError("B站视频缺少 cid")
    return result


def _ugc_page(cookies, bvid, page=1):
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        page = 1
    if page <= 0:
        raise RuntimeError("B站分 P 序号无效")
    pages = _ugc_pages(cookies, bvid)
    match = next((p for p in pages if p["page"] == page), None)
    if not match:
        raise RuntimeError(f"B站视频没有 P{page}")
    return match["cid"]


def playurl(cookies, ep_id=0, cid=0, qn=127, bvid="", page=1):
    """取分集播放流（优先 DASH 最高码率 H.264 视频 + 最高码率音频）。支持 PGC ep_id 与 UGC bvid。"""
    if bvid:
        if not cid:
            cid = _ugc_page(cookies, bvid, page=page)
        url = (f"https://api.bilibili.com/x/player/playurl?bvid={urllib.parse.quote(str(bvid))}"
               f"&cid={int(cid)}&qn={int(qn)}&fnval=4048&fourk=1&fnver=0&platform=pc")
    else:
        url = (f"{PLAYURL}?ep_id={int(ep_id)}&cid={int(cid)}&qn={int(qn)}&fnval=4048&fourk=1"
               "&fnver=0&platform=pc")
    d = _get_json(url, cookies)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "B站取流失败")
    res = d.get("result") or d.get("data") or {}
    if res.get("is_preview"):
        raise RuntimeError("该集需要大会员或购买后才能播放")
    dash = res.get("dash") or {}
    videos = dash.get("video") or []
    audios = dash.get("audio") or []
    if videos:
        h264 = [v for v in videos if "avc" in str(v.get("codecs") or "").lower()
                or "h264" in str(v.get("codecs") or "").lower()]
        pool = h264 or videos
        v = max(pool, key=lambda x: int(x.get("bandwidth") or 0))
        a = max(audios, key=lambda x: int(x.get("bandwidth") or 0)) if audios else None
        return {"kind": "dash", "video_url": v.get("baseUrl") or v.get("base_url") or "",
                "video_backups": v.get("backupUrl") or v.get("backup_url") or [],
                "audio_url": (a.get("baseUrl") or a.get("base_url") or "") if a else "",
                "audio_backups": (a.get("backupUrl") or a.get("backup_url") or []) if a else [],
                "quality": v.get("id"), "codecs": v.get("codecs"),
                "bandwidth": v.get("bandwidth"), "width": v.get("width"), "height": v.get("height")}
    durl = res.get("durl") or []
    if durl:
        return {"kind": "durl", "urls": [x.get("url") for x in durl if x.get("url")],
                "backups": [u for x in durl for u in (x.get("backup_url") or x.get("backupUrl") or [])]}
    raise RuntimeError("B站未返回可播放流（可能需要大会员或该集受限）")


def _download(url, out_path, cookies, backups=None, progress=None):
    urls = [url] + [u for u in (backups or []) if u]
    last = None
    for u in urls:
        try:
            rq = urllib.request.Request(u, headers=_hdrs(cookies))
            with urllib.request.urlopen(rq, timeout=60) as resp, open(out_path, "wb") as fh:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(min(99, int(done * 100 / total)))
            if os.path.getsize(out_path) > 0:
                return out_path
            last = "空文件"
        except Exception as exc:                      # noqa: BLE001
            last = str(exc)[:120]
    raise RuntimeError("B站视频流下载失败：" + (last or "无可用地址"))


def download_episode(cookies, epinfo, dest_path, progress=None):
    """下载一集到 dest_path（先下载临时 DASH 视频/音频，再用 ffmpeg 合流为 mp4）。"""
    import placeholder as PH
    dest_path = str(dest_path)
    parent = os.path.dirname(dest_path)
    os.makedirs(parent, exist_ok=True)
    stream = playurl(cookies, epinfo.get("ep_id") or 0, epinfo.get("cid") or 0,
                     bvid=epinfo.get("bvid") or "", page=epinfo.get("page") or 1)
    tmpdir = tempfile.mkdtemp(prefix="anifin_bili_")
    out_tmp = dest_path + ".part.mp4"
    try:
        ff = PH._find_ffmpeg()
        env = PH._ffmpeg_env(ff)
        if stream["kind"] == "dash":
            vpath = os.path.join(tmpdir, "video.m4s")
            _download(stream["video_url"], vpath, cookies, stream.get("video_backups"),
                      progress=lambda p: progress(int(p * 0.7)) if progress else None)
            args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", vpath]
            if stream.get("audio_url"):
                apath = os.path.join(tmpdir, "audio.m4s")
                _download(stream["audio_url"], apath, cookies, stream.get("audio_backups"),
                          progress=lambda p: progress(70 + int(p * 0.25)) if progress else None)
                args += ["-i", apath]
            args += ["-c", "copy", "-movflags", "+faststart", out_tmp]
        else:
            paths = []
            for i, u in enumerate(stream.get("urls") or []):
                p = os.path.join(tmpdir, f"part{i}.m4s")
                _download(u, p, cookies, stream.get("backups"), progress=progress)
                paths.append(p)
            if len(paths) == 1:
                shutil.move(paths[0], out_tmp)
            else:
                listfile = os.path.join(tmpdir, "concat.txt")
                with open(listfile, "w", encoding="utf-8") as fh:
                    for p in paths:
                        fh.write("file '" + p.replace("'", "'\\''") + "'\n")
                args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat",
                        "-safe", "0", "-i", listfile, "-c", "copy", "-movflags", "+faststart", out_tmp]
        if stream["kind"] == "dash" or len(stream.get("urls") or []) > 1:
            cp = subprocess.run(args, capture_output=True, env=env)
            if cp.returncode != 0 or not os.path.exists(out_tmp) or os.path.getsize(out_tmp) == 0:
                raise RuntimeError("ffmpeg 合流失败：" + (cp.stderr or b"").decode("utf-8", "ignore")[:120])
        os.replace(out_tmp, dest_path)
        if progress:
            progress(100)
        media = _probe_media(dest_path)
        variant = stream_variant(stream, media)
        return {"path": dest_path, "size": os.path.getsize(dest_path),
                "stream": stream, "media": media, "variant": variant}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        try:
            if os.path.exists(out_tmp):
                os.remove(out_tmp)
        except OSError:
            pass


def _probe_media(path):
    """Read the merged file's actual codec, dimensions and pixel bit depth."""
    import shutil
    import subprocess
    import placeholder as PH
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        try:
            ffprobe = os.path.join(os.path.dirname(PH._find_ffmpeg()), "ffprobe")
            if not os.path.isfile(ffprobe):
                ffprobe = ""
        except Exception:
            ffprobe = ""
    if not ffprobe:
        return {}
    try:
        cp = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=codec_name,width,height,bits_per_raw_sample,pix_fmt",
                             "-of", "json", str(path)], capture_output=True, timeout=15)
        if cp.returncode != 0:
            return {}
        data = json.loads(cp.stdout or b"{}")
        rows = data.get("streams") or []
        return rows[0] if rows and isinstance(rows[0], dict) else {}
    except Exception:
        return {}


def stream_variant(stream, media=None):
    """Compact official B站 source, resolution, bit depth and codec label."""
    stream = stream if isinstance(stream, dict) else {}
    media = media if isinstance(media, dict) else {}
    height = int(media.get("height") or stream.get("height") or 0)
    resolution = f"{height}p" if height else ""
    codec_raw = str(media.get("codec_name") or stream.get("codecs") or "").lower()
    codec = ("AVC" if "h264" in codec_raw or "avc" in codec_raw else
             "HEVC" if "hevc" in codec_raw or "h265" in codec_raw or "hev" in codec_raw else
             "AV1" if "av1" in codec_raw else "")
    bits = 0
    try:
        bits = int(media.get("bits_per_raw_sample") or 0)
    except (TypeError, ValueError):
        bits = 0
    pix_fmt = str(media.get("pix_fmt") or "").lower()
    if not bits:
        match = re.search(r"p(9|10|12|14|16)(?:le|be)?$", pix_fmt)
        if match:
            bits = int(match.group(1))
        elif pix_fmt:
            bits = 8
        elif codec == "AVC":
            # B站's AVC representations are 8-bit; use the codec profile from
            # ffprobe whenever available, otherwise retain this known default.
            bits = 8
    tags = ["B站官方", "中字", resolution, f"{bits}bit" if bits else "", codec]
    return " ".join(x for x in tags if x)


def start_job(job_id, cookies, epinfo, dest_path, log=None, upload=None):
    """后台线程下载一集，状态供引擎轮询；upload 非空时下载完成后再调用 upload(path)->fid。"""
    with _JOBS_LOCK:
        cur = _JOBS.get(job_id)
        if cur and cur.get("state") == "running":
            return
        _JOBS[job_id] = {"state": "running", "progress": 0, "dest": str(dest_path),
                         "error": "", "fid": "", "variant": ""}

    def run():
        try:
            r = download_episode(cookies, epinfo, dest_path,
                                 progress=lambda p: _JOBS.get(job_id, {}).update(progress=int(p)))
            fid = ""
            if upload:
                with _JOBS_LOCK:
                    _JOBS[job_id].update(progress=99)
                    _JOBS[job_id]["variant"] = str(r.get("variant") or "")
                fid = str(upload(r.get("path") or dest_path,
                                 r.get("stream") or {}, r.get("variant") or "") or "")
                if not fid:
                    raise RuntimeError("上传网盘后未返回文件 id")
                try:
                    os.remove(str(dest_path))
                except OSError:
                    pass
            with _JOBS_LOCK:
                _JOBS[job_id].update(state="done", progress=100, size=r.get("size", 0),
                                     path=r.get("path"), fid=fid)
            if log:
                log(f"B站直下完成：{os.path.basename(str(dest_path))}")
        except Exception as exc:                      # noqa: BLE001
            with _JOBS_LOCK:
                _JOBS[job_id].update(state="failed", error=str(exc)[:180])
            if upload:
                try:
                    os.remove(str(dest_path))
                except OSError:
                    pass
            if log:
                log(f"B站直下失败：{str(exc)[:120]}")

    threading.Thread(target=run, daemon=True, name="bili-" + str(job_id)[:20]).start()


def job_state(job_id, dest_path=""):
    st = _JOBS.get(job_id)
    if st:
        return dict(st)
    try:
        if dest_path and os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
            return {"state": "done", "progress": 100, "dest": str(dest_path), "size": os.path.getsize(dest_path)}
    except OSError:
        pass
    return {"state": "not_found", "progress": 0, "error": ""}
