"""取流代理：/v/115/{fid}/{name} —— 解析直链并按 115 能接受的 UA 转发，支持 Range。"""
import timing
import http.server, json, socketserver, threading, urllib.request, urllib.parse, urllib.error, sys, os
import hashlib, re, time
from collections import OrderedDict

sys.path.insert(0, os.path.dirname(__file__))
import config as C
import v115
import vquark

CHUNK = 1 << 18
UA_CANDIDATES = [v115.DL_UA]
_LINKS = OrderedDict()
_RECOVERED = OrderedDict()
_LINK_LOCK = threading.Lock()
_LINK_TTL = 20


def _link_key(provider, credential, fid):
    return provider, hashlib.sha256(credential.encode()).digest(), str(fid)


def _cached_link(key, resolve, refresh=False):
    # 短期复用解析结果，拖动进度时仍为每个请求建立独立的 CDN 流。
    with _LINK_LOCK:
        if refresh:
            _LINKS.pop(key, None)
        item = _LINKS.get(key)
        if item and time.monotonic() - item[0] < _LINK_TTL:
            _LINKS.move_to_end(key)
            return item[1]
    value = resolve()
    if value and (not isinstance(value, tuple) or value[0]):
        with _LINK_LOCK:
            _LINKS[key] = (time.monotonic(), value)
            _LINKS.move_to_end(key)
            while len(_LINKS) > 128:
                _LINKS.popitem(last=False)
    return value


def _retry_link(error):
    return isinstance(error, urllib.error.HTTPError) and error.code in (401, 403, 404, 410, 412)


def _recovered_id(key):
    with _LINK_LOCK:
        value = _RECOVERED.get(key)
        if value and time.monotonic() - value[0] < 300:
            _RECOVERED.move_to_end(key)
            return value[1]
        _RECOVERED.pop(key, None)
    return ""


def _remember_recovered(key, fid):
    with _LINK_LOCK:
        _RECOVERED[key] = (time.monotonic(), fid)
        _RECOVERED.move_to_end(key)
        while len(_RECOVERED) > 128:
            _RECOVERED.popitem(last=False)


def open_stream(cookies: str, fid: str, rng=None, timeout=None):
    ua = UA_CANDIDATES[0]
    """返回 (response, used_ua)；依次尝试不同 UA 直到拿到 200/206。"""
    cache_key = _link_key("115:" + ua, cookies, fid)
    last = None
    for attempt in range(2):
        url, signed = _cached_link(cache_key, lambda: v115.download_link(cookies, fid, ua), refresh=bool(attempt))
        if not url:
            raise RuntimeError("解析直链失败")
        if any(ord(ch) > 127 for ch in url):
            url = urllib.parse.quote(url, safe=":/?&=%+-_.~@!,;()[]")
        try:
            hdr = {"Referer": "https://115.com/"}
            if rng:
                hdr["Range"] = rng
            if ua:
                hdr["User-Agent"] = ua
            rq = urllib.request.Request(url, headers=hdr)
            for key, value in signed.items():
                if key == "cookie":
                    rq.add_unredirected_header(key, value)
                else:
                    rq.add_header(key, value)
            r = urllib.request.urlopen(rq, timeout=timeout or timing.seconds("stream_seconds"))
            if r.status in (200, 206):
                return r, ua
            last = f"HTTP {r.status}"
        except Exception as e:                      # noqa: BLE001
            last = str(e)[:80]
            if not _retry_link(e):
                break
    raise RuntimeError(f"取流失败: {last}")


def open_stream_quark(cfg, fid, rng=None, timeout=None):
    """夸克：解析直链后用网盘 UA 转发"""
    import video_store
    mid, file_id = fid.split("~", 1) if "~" in fid else (None, fid)
    qk = video_store.quark_account(cfg, mid)
    tok = qk.get("access_token") or ""
    cookie = qk.get("cookies") or ""
    if not tok and not cookie:
        raise RuntimeError("夸克未登录")
    use_cookie = not tok
    import quark_offline
    ua = quark_offline.DOWNLOAD_UA if use_cookie else vquark.UA
    # 夸克 CDN 要求带 Cookie（缺了会 412 Precondition Failed）
    device = qk.get("device_id") or ""
    credential = "cookie:" + cookie if use_cookie else tok
    cache_key = _link_key("quark:" + device, credential, file_id)
    for attempt in range(2):
        result = _cached_link(cache_key, lambda: video_store.quark_url(cfg, fid), refresh=bool(attempt))
        url, active_token, _ = result
        if not url:
            raise RuntimeError("夸克直链解析失败")
        if use_cookie:
            hdr = {"User-Agent": ua, "Referer": "https://pan.quark.cn/", "Cookie": cookie}
        else:
            hdr = {"User-Agent": ua, "Referer": "https://pan.quark.cn/",
                   "Cookie": f"x_pan_client_id=third_party_agent;x_pan_access_token={active_token}"}
        if rng:
            hdr["Range"] = rng
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=hdr),
                                       timeout=timeout or timing.seconds("stream_seconds"))
            if r.status not in (200, 206):
                r.close()
                raise RuntimeError(f"夸克取流 HTTP {r.status}")
            return r, ua
        except Exception as e:
            if attempt or not _retry_link(e):
                raise


def _jerr(handler, code, msg=""):
    body = json.dumps({"ok": False, "error": msg}).encode()
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body)
    except Exception:                               # noqa: BLE001
        pass


def _safe_hdr(v):
    try:
        v.encode("latin-1")
        return v
    except Exception:                               # noqa: BLE001
        return v.encode("utf-8", "replace").decode("latin-1")


def _strm_roots(cfg):
    """元数据里真实 .strm 所在的可写目录（按优先级去重）。"""
    try:
        import meta_layout as ML
    except Exception:
        ML = None
    candidates = [cfg.get("meta_dir") if isinstance(cfg, dict) else "",
                  "/data/user-library", "/data/user-library-upper"]
    if ML is not None:
        candidates += [getattr(ML, "USER_LAYER_ROOT", ""),
                      getattr(ML, "META_ROOT", ""),
                      getattr(ML, "LOCAL_ROOT", ""),
                      getattr(ML, "OFFICIAL_ROOT", "")]
    roots, seen = [], set()
    for raw in candidates:
        p = str(raw or "").strip()
        if not p or p in seen:
            continue
        try:
            rp = os.path.realpath(p)
        except OSError:
            continue
        if rp in seen or not os.path.isdir(rp):
            continue
        seen.add(rp)
        roots.append(rp)
    return roots


def _find_strm_for_stream(cfg, stream_path):
    """按 .strm 内容里的播放地址反查真实 .strm 文件与所在元数据根。"""
    want = urllib.parse.unquote(str(stream_path or ""))
    if not want.startswith("/"):
        want = "/v/" + want
    elif not want.startswith("/v/"):
        want = "/v/" + want.lstrip("/")
    try:
        import placeholder as PH
    except Exception:
        PH = None
    for root in _strm_roots(cfg):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if not fn.lower().endswith(".strm"):
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    if os.path.getsize(fp) > 8192:
                        continue
                    with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                        text = fh.read(4096).strip()
                except OSError:
                    continue
                if not text or (PH is not None and PH.is_placeholder_url(text)):
                    continue
                try:
                    path = urllib.parse.urlsplit(text).path
                except ValueError:
                    continue
                if urllib.parse.unquote(path) == want:
                    return fp, root
    return "", ""


def _resolve_strm_target(cfg, fp, root):
    """从 .strm 相对路径解析作品、季、集，供占位流与补下载使用。"""
    try:
        import placeholder as PH, library
    except Exception:
        return None
    try:
        rel = os.path.relpath(fp, root).replace(os.sep, "/")
    except ValueError:
        return None
    parts = [p for p in rel.split("/") if p]
    if len(parts) < 3:
        return None
    season = 1
    work_parts = parts[:-1]
    for idx in range(len(parts) - 2, -1, -1):
        m = re.fullmatch(r"Season\s+(\d+)", parts[idx], re.I)
        if m:
            season = int(m.group(1))
            work_parts = parts[:idx]
            break
    if len(work_parts) < 2:
        return None
    work_rel = "/".join(work_parts)
    wid = hashlib.sha1(work_rel.encode("utf-8")).hexdigest()[:12]
    work = None
    try:
        work = library.catalog_entry(wid)
    except Exception:
        work = None
    if not work:
        try:
            for w in (library.catalog() or []):
                if str(w.get("path") or "") == work_rel:
                    work = w
                    break
        except Exception:
            work = None
    if not work:
        title = re.sub(r"\s*\{tmdb-\d+\}", "", work_parts[-1])
        title = re.sub(r"\s*\(\d{4}\)\s*$", "", title).strip() or work_parts[-1]
        lib = work_parts[0] if work_parts[0] in ("动漫", "电视剧", "电影") else "动漫"
        work = {"id": wid, "path": work_rel, "title": title, "library": lib}
    movie = (str(work.get("library") or "") == "电影"
             or (work_parts and work_parts[0] == "电影"))
    if movie:
        season, ep = 1, 1
    else:
        try:
            ep = int(PH.episode_from_name(os.path.basename(fp), season) or 0)
        except Exception:
            ep = 0
        if ep < 1:
            return None
    return {"work": work, "season": int(season), "episode": int(ep),
            "movie": bool(movie), "strm": fp}


def _placeholder_route(parsed):
    wid = str((parsed.get("work") or {}).get("id") or "")
    tail = "movie" if parsed.get("movie") else "S%02dE%02d" % (
        max(1, int(parsed.get("season") or 1)), max(1, int(parsed.get("episode") or 1)))
    return "/v/placeholder/%s/%s" % (wid, tail)


def _reset_strm_to_placeholder(cfg, fp, parsed):
    """失效真实 .strm 回退为占位地址，让播放走占位流并触发补下载。"""
    try:
        import placeholder as PH
        target = PH.make_url(cfg, (parsed.get("work") or {}).get("id") or "",
                             parsed.get("season") or 1, parsed.get("episode") or 1,
                             movie=bool(parsed.get("movie")))
    except Exception:
        target = _placeholder_route(parsed)
    if not target:
        target = _placeholder_route(parsed)
    try:
        tmp = fp + ".tmp-writing"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(target)
        os.replace(tmp, fp)
        return True
    except OSError:
        return False


def _serve_placeholder_clip(handler, parsed):
    """极端情况下（.strm 无法回写）直接返回占位提示流，避免 502。"""
    try:
        import placeholder as PH
        work = parsed.get("work") or {}
        title = str(work.get("title") or "")
        if parsed.get("movie"):
            text = "《%s》\n正在准备播放，请稍候" % title
        else:
            text = "《%s》第 %d 集\n正在准备播放，请稍候" % (title, int(parsed.get("episode") or 1))
        clip = PH.make_long_clip(text)
        if not clip:
            clip = PH.make_clip(text)
        if not clip:
            return False
        PH._serve_file(handler, clip)
        return True
    except Exception:
        return False


def _serve_missing_stream(handler, cfg, stream_path):
    """真实 .strm 指向的网盘文件取流失败时：解析作品/季/集 → 占位流/补下载。"""
    fp, root = _find_strm_for_stream(cfg, stream_path)
    if not fp:
        return False
    parsed = _resolve_strm_target(cfg, fp, root)
    if not parsed:
        return False
    wid = str((parsed.get("work") or {}).get("id") or "")
    try:
        import video_events
        video_events.request_playback(wid, parsed["season"], parsed["episode"])
    except Exception:
        video_events = None
    reset_ok = _reset_strm_to_placeholder(cfg, fp, parsed)
    try:
        import placeholder as PH
        threading.Thread(target=PH._queue_playback,
                         args=(parsed.get("work") or {}, parsed["season"], parsed["episode"],
                               parsed.get("movie")),
                         daemon=True).start()
    except Exception:
        pass
    try:
        import library
        library.invalidate()
    except Exception:
        pass
    try:
        if video_events is not None:
            video_events.notify()
    except Exception:
        pass
    if not reset_ok:
        return _serve_placeholder_clip(handler, parsed)
    handler.send_response(302)
    handler.send_header("Location", _placeholder_route(parsed))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", "0")
    handler.end_headers()
    return True


def handle_request(handler, path):
    """/v/115/<fid>/<name>"""
    parts = path.split("/")
    if len(parts) < 3:
        _jerr(handler, 400, "路径应为 /v/<115|quark>/<fid>/<文件名>"); return
    kind, fid = parts[0], parts[1]
    if kind not in ("115", "quark"):
        _jerr(handler, 404, "未知取流类型"); return
    req_path = "/v/" + str(path or "").lstrip("/")
    cfg = C.load()
    rng = handler.headers.get("Range")
    try:
        if kind == "quark":
            r, ua = open_stream_quark(cfg, fid, rng)
        else:
            mid = ""
            if "~" in fid:
                import video_store
                mid, fid = fid.split("~", 1)
                cookies = video_store.cookies(cfg, mid)
            else:
                cookies = cfg["storage"]["115"]["cookies"]
            if not cookies:
                _jerr(handler, 503, "115 未登录"); return
            recovery_key = _link_key("115-recovery:" + mid, cookies, fid)
            recovered = _recovered_id(recovery_key) if mid else ""
            try:
                r, ua = open_stream(cookies, recovered or fid, rng)
            except RuntimeError as exc:
                if not mid or recovered or "文件上传不完整" not in str(exc):
                    raise
                import video_store
                recovered = video_store.recover_115_directory(cfg, mid, fid)
                if not recovered:
                    raise
                r, ua = open_stream(cookies, recovered, rng)
                _remember_recovered(recovery_key, recovered)
    except Exception as e:                          # noqa: BLE001
        try:
            if _serve_missing_stream(handler, cfg, req_path):
                return
        except Exception:
            pass
        _jerr(handler, 502, str(e)[:160]); return
    try:
        handler.send_response(r.status)
        for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            v = r.headers.get(k)
            if v:
                handler.send_header(k, _safe_hdr(v))
        handler.end_headers()
        if handler.command == "HEAD":
            return
        read = getattr(r, "read1", r.read)
        while True:
            b = read(CHUNK)
            if not b:
                break
            handler.wfile.write(b)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            r.close()
        except Exception:
            pass


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.startswith("/v/"):
            handle_request(self, self.path[3:].split("/", 1)[1] if self.path.count("/") >= 3 else "")
        else:
            self.send_error(404)

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, *a):
        pass
