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
MIXIN = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
         33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
         26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
         20, 34, 44, 52]
_WBI = {"at": 0, "key": ""}
_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _hdrs(cookies=None):
    h = dict(HDR)
    if cookies:
        h["Cookie"] = cookies
    return h


def _get_json(url, cookies=None, timeout=20):
    rq = urllib.request.Request(url, headers=_hdrs(cookies))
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


def search_bangumi(cookies, keyword):
    """返回番剧搜索结果 [{season_id,title,...}]。"""
    d = _get_json(SEARCH + "?" + _signed(
        {"search_type": "media_bangumi", "keyword": keyword, "page": 1}, _wbi_key(cookies)), cookies)
    if d.get("code") not in (0, None):
        raise RuntimeError(d.get("message") or "B站搜索失败")
    out = []
    for x in ((d.get("data") or {}).get("result") or []):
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


def search_videos(cookies, keyword):
    """搜索 UGC 视频（用于侦查 UP 主 4K 重制版）。"""
    d = _get_json(SEARCH + "?" + _signed(
        {"search_type": "video", "keyword": keyword, "page": 1}, _wbi_key(cookies)), cookies)
    if d.get("code") not in (0, None):
        raise RuntimeError(d.get("message") or "B站视频搜索失败")
    out = []
    for x in ((d.get("data") or {}).get("result") or []):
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
        title = _clean_title(e.get("title"))
        m = re.fullmatch(r"\d+(?:\.\d+)?", title)
        if not m:
            continue
        ep = int(float(title))
        ep_id = e.get("ep_id") or e.get("id")
        cid = e.get("cid")
        if not ep_id or not cid:
            continue
        out.append({"ep": ep, "ep_id": int(ep_id), "cid": int(cid),
                    "bvid": e.get("bvid") or "", "title": title,
                    "long_title": _clean_title(e.get("long_title")),
                    "duration_ms": e.get("duration") or 0})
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


def match_season(cookies, titles):
    """按作品标题/别名匹配唯一 B站番剧季：先严格全等，失败后按基础名+季号兜底。"""
    wanted = {_norm_title(t) for t in titles if _norm_title(t)}
    wanted_keys = {_season_key(t) for t in titles if _season_key(t)[0]}
    exact, fuzzy = {}, {}
    for t in titles:
        if not t:
            continue
        try:
            rs = search_bangumi(cookies, str(t))
        except Exception:
            continue
        for x in rs:
            xt = str(x.get("title") or "")
            if _norm_title(xt) in wanted:
                exact[x["season_id"]] = x
            elif _season_key(xt) in wanted_keys:
                fuzzy[x["season_id"]] = x
        if exact:
            break
    found = exact or fuzzy
    if not found:
        return None
    return sorted(found.values(), key=lambda x: x["season_id"])[0]


def _query_aliases(work):
    titles = []
    for k in ("title", "name"):
        if work.get(k):
            titles.append(str(work.get(k)))
    for a in (work.get("aliases") or work.get("alias") or []):
        if a:
            titles.append(str(a))
    out = []
    for t in titles:
        out.append(t)
        stripped = re.sub(r"[～〜~][^～〜~]*[～〜~]", " ", t)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if stripped and stripped not in out:
            out.append(stripped)
        base = re.sub(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季期部]|Season\s*\d+|Part\s*\d+|S\s*\d+).*$", "", stripped, flags=re.I).strip()
        if base and base not in out:
            out.append(base)
    return out


def find_work_episodes(cookies, work, log=None):
    """给作品找 B站番剧并返回 {ep: epinfo}；找不到返回 {}。"""
    titles = _query_aliases(work)
    season = match_season(cookies, titles)
    if not season:
        if log:
            log(f"B站直下：未匹配到《{work.get('title') or ''}》的番剧")
        return {}, None
    eps = season_episodes(cookies, season["season_id"])
    if log:
        log(f"B站直下：匹配《{season['title']}》 season_id={season['season_id']}（{len(eps)} 集）")
    return {e["ep"]: e for e in eps}, season


def _ugc_page(cookies, bvid):
    d = _get_json("https://api.bilibili.com/x/web-interface/view?bvid=" + urllib.parse.quote(str(bvid)),
                  cookies)
    if d.get("code") != 0:
        raise RuntimeError(d.get("message") or "B站获取视频信息失败")
    data = d.get("data") or {}
    pages = data.get("pages") or []
    cid = (pages[0].get("cid") if pages else data.get("cid")) or 0
    if not cid:
        raise RuntimeError("B站视频缺少 cid")
    return int(cid)


def playurl(cookies, ep_id=0, cid=0, qn=127, bvid=""):
    """取分集播放流（优先 DASH 最高码率 H.264 视频 + 最高码率音频）。支持 PGC ep_id 与 UGC bvid。"""
    if bvid:
        if not cid:
            cid = _ugc_page(cookies, bvid)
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
                     bvid=epinfo.get("bvid") or "")
    tmpdir = tempfile.mkdtemp(prefix="anifin_bili_")
    try:
        out_tmp = dest_path + ".part.mp4"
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
        return {"path": dest_path, "size": os.path.getsize(dest_path), "stream": stream}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def start_job(job_id, cookies, epinfo, dest_path, log=None, upload=None):
    """后台线程下载一集，状态供引擎轮询；upload 非空时下载完成后再调用 upload(path)->fid。"""
    with _JOBS_LOCK:
        cur = _JOBS.get(job_id)
        if cur and cur.get("state") == "running":
            return
        _JOBS[job_id] = {"state": "running", "progress": 0, "dest": str(dest_path), "error": "", "fid": ""}

    def run():
        try:
            r = download_episode(cookies, epinfo, dest_path,
                                 progress=lambda p: _JOBS.get(job_id, {}).update(progress=int(p)))
            fid = ""
            if upload:
                with _JOBS_LOCK:
                    _JOBS[job_id].update(progress=99)
                fid = str(upload(r.get("path") or dest_path) or "")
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
