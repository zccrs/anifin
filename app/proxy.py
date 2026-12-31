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
            if quark_offline.is_auth_expired_error(e):
                # CDN 回调明确返回 auth expired 时重试无意义，直接给出可操作错误。
                raise RuntimeError(quark_offline.AUTH_EXPIRED_ERROR) from e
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
    """元数据里真实 .strm 所在的可写目录（ delegate 统一 VideoManager）。"""
    import video_manager
    return video_manager.VideoManager(cfg).strm_roots()


def _find_strm_for_stream(cfg, stream_path):
    """按 .strm 内容里的播放地址反查真实 .strm 文件与所在元数据根。"""
    import video_manager
    return video_manager.VideoManager(cfg).find_strm_for_stream(stream_path)


def _resolve_strm_target(cfg, fp, root):
    """从 .strm 相对路径解析作品、季、集，供占位流与补下载使用。"""
    import video_manager
    return video_manager.VideoManager(cfg).resolve_strm_file_target(fp, root)


def _placeholder_route(parsed):
    import video_manager
    return video_manager.VideoManager({}).placeholder_route(parsed)


def _reset_strm_to_placeholder(cfg, fp, parsed):
    """失效真实 .strm 回退为占位地址，让播放走占位流并触发补下载。"""
    import video_manager
    return video_manager.VideoManager(cfg).reset_strm_to_placeholder(fp, parsed)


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
    try:
        import video_manager
        vm = video_manager.VideoManager(cfg)
        writable_fp = vm.writable_strm_path(fp, root)
    except Exception:
        writable_fp = fp
    reset_ok = _reset_strm_to_placeholder(cfg, writable_fp, parsed)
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


def _record_stream_failure(cfg, stream_path, err, parsed=None, hard=True):
    """Persist a failed playback-attempt history record for proxy stream failures."""
    try:
        import placeholder as PH
        fp, root = "", ""
        if not parsed:
            try:
                fp, root = _find_strm_for_stream(cfg, stream_path)
                parsed = _resolve_strm_target(cfg, fp, root) if fp else None
            except Exception:
                parsed = None
        parts = [urllib.parse.unquote(x) for x in str(stream_path or "").split("/") if x]
        provider = parts[1] if len(parts) >= 2 and parts[0] == "v" else ""
        work = (parsed or {}).get("work") or {}
        wid = str(work.get("id") or "")
        season = int((parsed or {}).get("season") or 1)
        episode = int((parsed or {}).get("episode") or 1)
        msg = str(err or "取流失败")[:160]
        PH._record_trial_failure(
            wid or "", season, episode, msg, str(work.get("title") or ""),
            stage="取流失败", source_url=str(stream_path or ""), provider=provider)
        if hard and wid:
            key = "%s:%s:%s" % (wid, season, episode)
            errs = dict(C.load().get("playback_errors") or {})
            errs[key] = {"error": msg, "at": int(time.time())}
            errs = dict(list(errs.items())[-100:])
            C.patch({"playback_errors": errs})
            try:
                import video_events
                video_events.notify()
            except Exception:
                pass
    except Exception:
        pass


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
        err = str(e)[:160]
        served = False
        try:
            served = _serve_missing_stream(handler, cfg, req_path)
        except Exception as fallback_exc:           # noqa: BLE001
            err = (err + "；回退失败: " + str(fallback_exc)[:80])[:200]
        if served:
            _record_stream_failure(cfg, req_path, err, hard=False)
            return
        _record_stream_failure(cfg, req_path, err, hard=True)
        _jerr(handler, 502, "获取播放流失败：" + err); return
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
