"""把 /jellyfin/* 反代到内嵌 Jellyfin（支持流式响应与 WebSocket）"""
import timing
import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid

HOP = ("connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade")


def upstream():
    hint = os.environ.get("CHASEANIME_JELLYFIN_HINT", "").strip()
    if not hint:
        return None
    u = urllib.parse.urlparse(hint)
    return (u.hostname, u.port or (443 if u.scheme == "https" else 80))


# Set by the startup probe. The proxy has no access to Jellyfin's config volume.
_base_path = ""


def set_upstream_base(url):
    global _base_path
    _base_path = urllib.parse.urlsplit(url).path.rstrip("/")


def fwd_path(p):
    """浏览器/应用统一请求 /jellyfin/...：若 JF BaseUrl 为空则剥掉前缀；若已设 /jellyfin 则原样转发"""
    base = _base_path
    if base:
        if p.startswith(base + "/") or p == base:
            return p
        return base + (p if p.startswith("/") else "/" + p)
    if p.startswith("/jellyfin"):
        out = p[len("/jellyfin"):]
        return out if out.startswith("/") else ("/" + out if out else "/")
    return p


def _safe_hdr(v):
    """header 值里可能有非 latin-1 字符（中文文件名等），避免 send_header 抛错"""
    try:
        v.encode("latin-1")
        return v
    except Exception:                               # noqa: BLE001
        return v.encode("utf-8", "replace").decode("latin-1")


def _is_ws(handler):
    return (handler.headers.get("Upgrade") or "").lower() == "websocket"


def _ws_tunnel(handler, host, port):
    try:
        s = socket.create_connection((host, port), timeout=timing.seconds("network_seconds"))
    except Exception:
        handler.send_error(502)
        return
    lines = [f"{handler.command} {fwd_path(handler.path)} {handler.request_version}"]
    for k, v in handler.headers.items():
        if k.lower() == "x-hc-user-ticket":
            continue
        if k.lower() == "host":
            v = host
        lines.append(f"{k}: {v}")
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "replace")
    try:
        s.sendall(raw)
    except Exception:
        s.close()
        handler.send_error(502)
        return

    def up2down():
        try:
            while True:
                data = s.recv(65536)
                if not data:
                    break
                handler.connection.sendall(data)
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
            try:
                handler.connection.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

    threading.Thread(target=up2down, daemon=True).start()
    try:
        while True:
            data = handler.connection.recv(65536)
            if not data:
                break
            s.sendall(data)
    except Exception:
        pass
    finally:
        try:
            s.close()
        except Exception:
            pass
    handler.close_connection = True


def _favorite_event(path, method):
    # Favorite changes are Jellyfin-only state. Let every request pass through
    # unchanged without dispatching any follow mutation or intercept.
    return None


def _dispatch_favorite(event, host, port, headers):
    try:
        item_id, uid, method = (tuple(event) + ("POST",))[:3]
        if not uid:
            # Resolve the actual Jellyfin user from the same authenticated request.
            auth = {k: v for k, v in headers.items() if k.lower() in
                    ("authorization", "x-emby-token", "x-emby-authorization")}
            conn = http.client.HTTPConnection(host, port, timeout=timing.seconds("network_seconds"))
            try:
                conn.request("GET", fwd_path("/jellyfin/Users/Me"), headers=auth)
                r = conn.getresponse()
                if r.status != 200:
                    return
                import json
                uid = (json.loads(r.read()) or {}).get("Id") or ""
            finally:
                conn.close()
        if uid:
            import follow_ops
            if method == "DELETE":
                follow_ops.unfollow_from_jellyfin(item_id, uid)
                return
            r = follow_ops.follow_from_jellyfin(item_id, uid)
            if isinstance(r, dict) and r.get("ok") and not r.get("ignored"):
                try:
                    import config as _C
                    import engine
                    threading.Thread(target=lambda: engine.run_and_save(log=print, force=True), daemon=True).start()
                except Exception:
                    pass
    except Exception as e:
        print(f"[jfproxy] favorite event failed: {str(e)[:100]}", flush=True)


def _played_event(path, method):
    """Detect requests that mark an item played (POST PlayedItems / UserPlayedItems)."""
    if str(method or "").upper() != "POST":
        return None
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    qs = urllib.parse.parse_qs(route.query)
    uid = (qs.get("userId") or qs.get("UserId") or [""])[0]
    m = re.match(r"^/UserPlayedItems/([0-9a-fA-F-]{32,36})/?$", p)
    if m:
        return m.group(1), uid
    m = re.match(r"^/Users/([^/]+)/PlayedItems/([0-9a-fA-F-]{32,36})/?$", p)
    if m:
        return m.group(2), uid or m.group(1)
    return None


def _playing_item(path, body):
    """Item id from Sessions/Playing progress/stopped JSON bodies."""
    try:
        route = urllib.parse.urlsplit(path)
        p = route.path
        if p.startswith("/jellyfin/"):
            p = p[len("/jellyfin"):]
        if not re.match(r"^/Sessions/Playing/(?:Progress|Stopped|Started|Playing)/?$", p):
            return ""
        data = json.loads((body or b"{}").decode("utf-8", "replace"))
        return str(data.get("ItemId") or "")
    except Exception:
        return ""


def _playback_event(path, method):
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    m = re.match(r"^/(?:Items|Videos)/([0-9a-fA-F-]{32,36})/(?:PlaybackInfo|stream(?:\.[A-Za-z0-9]+)?)(?:/|$)", p, re.I)
    if not m:
        return None
    qs = urllib.parse.parse_qs(route.query)
    uid = (qs.get("UserId") or qs.get("userId") or [""])[0]
    return m.group(1), uid


def _subtitle_stream_request(path, method):
    """Recognize Jellyfin's external subtitle stream endpoint."""
    if str(method or "").upper() not in ("GET", "HEAD"):
        return None
    route = urllib.parse.urlsplit(str(path or ""))
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    match = re.fullmatch(
        r"/(?:Videos|Items)/([0-9a-fA-F-]{32,36})/[^/]+/Subtitles/\d+"
        r"(?:/\d+)?/Stream\.(vtt|ass|ssa)", p, re.I)
    if not match:
        return None
    query = urllib.parse.parse_qs(route.query)
    uid = (query.get("UserId") or query.get("userId") or [""])[0]
    return match.group(1), uid, match.group(2).lower()


def _wait_subtitle_text(response, subtitle_format):
    text = str(response.get("text") or "")
    if text:
        return text
    body = str(response.get("body") or "")
    if str(subtitle_format).lower() == "vtt":
        lines = [line for line in body.splitlines()
                 if line.strip() and "-->" not in line and line.strip() != "WEBVTT"]
        return lines[-1] if lines else ""
    for line in body.splitlines():
        if line.startswith("Dialogue:"):
            return line.rsplit(",", 1)[-1]
    return ""


_WAIT_SUBTITLE_MAX_CUES = 4 * 3600
_WAIT_SUBTITLE_MAX_SECONDS = 4 * 3600
_WAIT_SUBTITLE_MAX_REFRESH_ERRORS = 5


def _clean_wait_subtitle_text(text, subtitle_format):
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("-->", "→")
    if str(subtitle_format).lower() == "vtt":
        return " ".join(part.strip() for part in value.split("\n") if part.strip())
    return value.replace("\\", "\\\\").replace("\n", "\\N").replace(",", "，")


def _vtt_time(value):
    ms = int(round(max(0.0, float(value)) * 1000))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    seconds, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d.%03d" % (hours, minutes, seconds, ms)


def _ass_time(value):
    cs = int(round(max(0.0, float(value)) * 100))
    hours, cs = divmod(cs, 360000)
    minutes, cs = divmod(cs, 6000)
    seconds, cs = divmod(cs, 100)
    return "%d:%02d:%02d.%02d" % (hours, minutes, seconds, cs)


def _wait_subtitle_cue(text, start, end, subtitle_format):
    start = max(0.0, float(start))
    end = max(start + 0.001, float(end))
    if subtitle_format == "vtt":
        return "%s --> %s\n%s\n\n" % (
            _vtt_time(start), _vtt_time(end),
            _clean_wait_subtitle_text(text, subtitle_format))
    safe_text = _clean_wait_subtitle_text(text, subtitle_format)
    return "Dialogue: 0,%s,%s,Default,,0,0,0,,%s\n" % (
        _ass_time(start), _ass_time(end), safe_text)


def _send_wait_subtitle(handler, response, refresh=None, refresh_interval=1.0,
                        item_id="", session_token=""):
    subtitle_format = str(response.get("format") or "vtt").lower()
    is_head = str(getattr(handler, "command", "")).upper() == "HEAD"
    interval = max(0.001, float(refresh_interval or 1.0))
    handler.send_response(200)
    handler.send_header("Content-Type", response.get("content_type") or "text/vtt; charset=utf-8")
    # HEAD mirrors GET headers (including the chunked transfer coding) instead
    # of advertising a bogus Content-Length: 0 for an open-ended stream.
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate, no-transform")
    handler.send_header("Pragma", "no-cache")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    if is_head:
        return

    headers_sent = True
    terminated = False
    broken = False
    had_error = False

    def write_chunk(data):
        payload = data.encode("utf-8")
        handler.wfile.write(("%X\r\n" % len(payload)).encode("ascii"))
        handler.wfile.write(payload)
        handler.wfile.write(b"\r\n")
        flush = getattr(handler.wfile, "flush", None)
        if flush:
            flush()

    def write_end():
        nonlocal terminated
        handler.wfile.write(b"0\r\n\r\n")
        flush = getattr(handler.wfile, "flush", None)
        if flush:
            flush()
        terminated = True

    state_lock = threading.Lock()
    state = {
        "latest": response,
        "version": 0,
        "terminal": False,
        "busy": False,
        "errors": 0,
    }
    wake = threading.Event()
    stop = threading.Event()
    worker = None

    def refresh_worker():
        while not stop.is_set():
            if not wake.wait(timeout=0.5):
                continue
            wake.clear()
            if stop.is_set():
                break
            try:
                nxt = refresh()
            except Exception as exc:  # noqa: BLE001
                if stop.is_set():
                    break
                with state_lock:
                    state["busy"] = False
                    state["errors"] += 1
                    errors = state["errors"]
                    if errors >= _WAIT_SUBTITLE_MAX_REFRESH_ERRORS:
                        state["terminal"] = True
                if errors == 1 or errors >= _WAIT_SUBTITLE_MAX_REFRESH_ERRORS:
                    print(f"[jfproxy] wait subtitle refresh failed: {str(exc)[:120]}",
                          flush=True)
                continue
            if stop.is_set():
                break
            with state_lock:
                state["busy"] = False
                if isinstance(nxt, dict) and nxt.get("retry"):
                    state["errors"] += 1
                    errors = state["errors"]
                    if errors >= _WAIT_SUBTITLE_MAX_REFRESH_ERRORS:
                        state["terminal"] = True
                elif nxt is None:
                    state["terminal"] = True
                else:
                    state["errors"] = 0
                    state["latest"] = nxt
                    state["version"] += 1
                    errors = 0
            if isinstance(nxt, dict) and nxt.get("retry"):
                if errors == 1 or errors >= _WAIT_SUBTITLE_MAX_REFRESH_ERRORS:
                    print("[jfproxy] wait subtitle refresh returned transient error",
                          flush=True)
                continue
            if nxt is None:
                break

    try:
        if subtitle_format == "vtt":
            write_chunk("WEBVTT\n\n")
        elif subtitle_format in ("ass", "ssa"):
            write_chunk(response.get("header") or "")
        stream_started = time.monotonic()
        base_offset = max(0.0, float(response.get("start_offset") or 0))
        next_emit = stream_started + interval
        previous_end = None
        emitted_version = -1
        cue_count = 0
        if refresh:
            worker = threading.Thread(target=refresh_worker,
                                      name="wait-subtitle-refresh", daemon=True)
            worker.start()
        while True:
            now = time.monotonic()
            if now - stream_started >= _WAIT_SUBTITLE_MAX_SECONDS:
                break
            if cue_count >= _WAIT_SUBTITLE_MAX_CUES:
                break
            with state_lock:
                current = state["latest"]
                version = state["version"]
                terminal = state["terminal"]
            if terminal and emitted_version >= version:
                break
            caption = _wait_subtitle_text(current, subtitle_format) if current else ""
            if caption:
                start = base_offset + (now - stream_started)
                if previous_end is not None and start < previous_end:
                    start = previous_end
                end = start + interval
                write_chunk(_wait_subtitle_cue(caption, start, end, subtitle_format))
                previous_end = end
                cue_count += 1
            emitted_version = version
            if not refresh:
                break
            if terminal and emitted_version >= version:
                break
            with state_lock:
                if not state["busy"] and not state["terminal"]:
                    state["busy"] = True
                    wake.set()
            delay = next_emit - time.monotonic()
            if delay > 0:
                before = time.monotonic()
                time.sleep(delay)
                if time.monotonic() - before < delay * 0.5:
                    # Test doubles often stub sleep(); yield briefly so the
                    # refresh worker can still make progress.
                    threading.Event().wait(0.002)
            next_emit = max(next_emit + interval, time.monotonic())
        write_end()
    except (BrokenPipeError, ConnectionResetError, OSError):
        broken = True
    except Exception as exc:  # noqa: BLE001
        had_error = True
        print(f"[jfproxy] wait subtitle stream stopped: {str(exc)[:120]}", flush=True)
    finally:
        stop.set()
        wake.set()
        if worker is not None and worker is not threading.current_thread():
            # A refresh blocked in network I/O must not delay closing the
            # chunked response; the daemon worker exits as soon as it returns.
            worker.join(timeout=0.05)
        if headers_sent and not is_head and not terminated:
            try:
                write_end()
            except Exception:  # noqa: BLE001
                broken = True
        if state["errors"] >= _WAIT_SUBTITLE_MAX_REFRESH_ERRORS:
            had_error = True
        if broken or had_error:
            try:
                handler.close_connection = True
            except Exception:  # noqa: BLE001
                pass
        if item_id:
            try:
                import placeholder
                placeholder._clear_wait_subtitle(item_id, token=session_token or None)
            except Exception:  # noqa: BLE001
                pass


def _playback_start_item(path, method, body=None):
    """Item id for playback-start requests (PlaybackInfo or Sessions/Playing)."""
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    verb = str(method or "").upper()
    if verb in ("GET", "POST"):
        match = re.fullmatch(
            r"/(?:Items|Videos)/([0-9a-fA-F-]{32,36})/PlaybackInfo/?", p, re.I)
        if match:
            return match.group(1)
    if verb == "POST" and re.fullmatch(
            r"/Sessions/Playing(?:/Started)?/?", p, re.I):
        try:
            data = json.loads((body or b"{}").decode("utf-8", "replace"))
            item_id = str(data.get("ItemId") or "").strip()
            return item_id if re.fullmatch(r"[0-9a-fA-F-]{32,36}", item_id) else ""
        except Exception:
            return ""
    return ""


def _dispatch_danmu_playback(item_id, host, port):
    try:
        import config as C
        cfg = C.load() or {}
        if (cfg.get("danmu") or {}).get("enabled") is not True:
            return
        jf = cfg.get("jellyfin") or {}
        base = str(jf.get("url") or "").strip().rstrip("/") or f"http://{host}:{port}"
        token = str(jf.get("api_key") or "").strip()
        user_id = str(jf.get("user_id") or "").strip()
        if not token:
            return
        import danmu_refresh
        result = danmu_refresh.ensure_playback_danmu(
            item_id, base, token, user_id=user_id)
        if result.get("saved"):
            print(f"[jfproxy] danmu playback saved: {item_id} -> "
                  f"{result.get('site_id')}:{result.get('comment_id')}", flush=True)
        elif result.get("queued"):
            print(f"[jfproxy] danmu playback queued: {item_id}", flush=True)
        elif result.get("error"):
            print(f"[jfproxy] danmu playback skipped: {item_id}: "
                  f"{result.get('error')}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] danmu playback failed: {str(exc)[:120]}", flush=True)


def _dispatch_playback(event):
    try:
        import played_guard
        played_guard.schedule_clear(event[0], event[1] or "", log=print)
    except Exception:
        pass
    try:
        import placeholder
        placeholder.on_playback(event[0], event[1] or "")
    except Exception as exc:
        print(f"[jfproxy] playback event failed: {str(exc)[:120]}", flush=True)


def _playback_identity(handler, host, port):
    """Resolve the Jellyfin identity used to request media sources."""
    import json
    import direct_stream
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    token = direct_stream._token(handler.headers, query)
    if not token:
        return ""
    conn = http.client.HTTPConnection(host, port, timeout=timing.seconds("direct_seconds"))
    try:
        conn.request("GET", fwd_path("/jellyfin/Users/Me"),
                     headers={"Authorization": 'MediaBrowser Token="%s"' % token})
        response = conn.getresponse()
        if response.status != 200:
            return ""
        user = json.loads(response.read())
        policy = user.get("Policy") or {}
        if policy.get("IsDisabled") or policy.get("EnableMediaPlayback") is False:
            return ""
        return str(user.get("Id") or "")
    except Exception:
        return ""
    finally:
        conn.close()


def proxy(handler):
    import direct_stream
    trace = uuid.uuid4().hex[:12]
    playback_related = bool(re.search(
        r"/(?:Items|Videos)/[0-9a-fA-F-]{32,36}/(?:PlaybackInfo|stream(?:\.[A-Za-z0-9]+)?)(?:/|$)",
        urllib.parse.urlsplit(handler.path).path, re.I))
    target = direct_stream.redirect_target(handler, trace=trace)
    if target:
        return direct_stream.send_redirect(handler, target)
    up = upstream()
    if not up:
        handler.send_error(404)
        return
    host, port = up
    subtitle_request = _subtitle_stream_request(handler.path, handler.command)
    if subtitle_request:
        try:
            import placeholder
            item_id, _untrusted_uid, subtitle_format = subtitle_request
            # /jellyfin is a public path: authenticate against JF and use the
            # resolved user instead of trusting the query UserId.
            resolved_uid = _playback_identity(handler, host, port)
            if resolved_uid:
                response = placeholder.wait_subtitle_for_item(
                    item_id, resolved_uid, subtitle_format, trace=trace)
                if isinstance(response, dict) and response.get("retry"):
                    response = None
                if response:
                    def refresh(_item_id=item_id, _uid=resolved_uid,
                                _fmt=subtitle_format):
                        return placeholder.wait_subtitle_for_item(
                            _item_id, _uid, _fmt, trace=uuid.uuid4().hex[:12])
                    return _send_wait_subtitle(
                        handler, response, refresh=refresh, item_id=item_id,
                        session_token=response.get("session_token") or "")
        except Exception as exc:  # noqa: BLE001
            print(f"[jfproxy] wait subtitle intercept failed: {str(exc)[:120]}", flush=True)
    if _is_ws(handler):
        return _ws_tunnel(handler, host, port)
    try:
        import danmu_refresh
        if danmu_refresh.intercept(handler, host, port):
            return
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] danmu season refresh check failed: {str(exc)[:120]}", flush=True)
    playback = _playback_event(handler.path, handler.command)
    if playback:
        threading.Thread(target=_dispatch_playback, args=(playback,), daemon=True).start()

    length = int(handler.headers.get("Content-Length") or 0)
    body = handler.rfile.read(length) if length else None
    headers = {}
    for k, v in handler.headers.items():
        if k.lower() == "x-hc-user-ticket":
            continue
        lk = k.lower()
        if lk in HOP or lk in ("host", "accept-encoding"):
            continue
        headers[k] = v
    headers["Host"] = f"{host}:{port}"
    headers["Accept-Encoding"] = "identity"

    played = _played_event(handler.path, handler.command)
    if played:
        try:
            import played_guard
            if played_guard.item_is_placeholder(played[0], played[1] or ""):
                played_guard.clear_item_once(played[0], played[1] or "",
                                             require_placeholder=False, log=print)
                handler.send_response(204)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
        except Exception:
            pass
    _playing_iid = _playing_item(handler.path, body)
    if _playing_iid:
        try:
            import played_guard
            played_guard.schedule_clear(_playing_iid, "", log=print)
        except Exception:
            pass
    danmu_iid = _playback_start_item(handler.path, handler.command, body)
    if danmu_iid:
        threading.Thread(
            target=_dispatch_danmu_playback,
            args=(danmu_iid, host, port), daemon=True).start()

    event = _favorite_event(handler.path, handler.command)
    if event and event[2] == "POST":
        item_id, uid, _ = event
        if not uid:
            try:
                conn0 = http.client.HTTPConnection(host, port, timeout=timing.seconds("network_seconds"))
                auth = {k: v for k, v in headers.items() if k.lower() in
                        ("authorization", "x-emby-token", "x-emby-authorization")}
                conn0.request("GET", fwd_path("/jellyfin/Users/Me"), headers=auth)
                r0 = conn0.getresponse()
                body0 = r0.read()
                conn0.close()
                if r0.status == 200:
                    uid = (json.loads(body0) or {}).get("Id") or ""
            except Exception:
                pass
        try:
            import follow_ops
            if follow_ops.is_meta_view_item(item_id, uid):
                def _meta_fav(_iid=item_id, _uid=uid):
                    try:
                        import config as _C
                        import engine
                        r = follow_ops.follow_from_jellyfin(_iid, _uid)
                        if isinstance(r, dict) and r.get("ok") and not r.get("ignored"):
                            threading.Thread(target=lambda: engine.run_and_save(log=print, force=True), daemon=True).start()
                    except Exception as exc:
                        print(f"[jfproxy] meta favorite intercept failed: {str(exc)[:120]}", flush=True)
                threading.Thread(target=_meta_fav, daemon=True).start()
                handler.send_response(204)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
        except Exception:
            pass

    conn = http.client.HTTPConnection(host, port, timeout=timing.seconds("stream_seconds"))
    forward_started = time.perf_counter()
    try:
        conn.request(handler.command, fwd_path(handler.path), body=body, headers=headers)
        r = conn.getresponse()
    except Exception:
        handler.send_error(502)
        return
    if playback_related:
        timing.emit(trace, "jf_headers",
                    (time.perf_counter() - forward_started) * 1000)

    if event and 200 <= r.status < 300:
        threading.Thread(target=_dispatch_favorite, args=(event, host, port, headers), daemon=True).start()

    # Jellyfin exposes STRM URLs as direct-play paths. Translate our internal
    # URLs before clients see them, including cached metadata and PlaybackInfo.
    prefix = b""
    content_type = (r.getheader("Content-Type") or "").lower()
    if (handler.command != "HEAD" and r.status == 200 and
            "application/json" in content_type and
            not r.getheader("Content-Encoding")):
        body_started = time.perf_counter()
        prefix = r.read(16 * 1024 * 1024 + 1)
        if playback_related:
            timing.emit(trace, "jf_body",
                        (time.perf_counter() - body_started) * 1000)
        if len(prefix) <= 16 * 1024 * 1024:
            try:
                import json
                import config as C
                import playback_urls
                data = json.loads(prefix)
                cfg = C.load()
                user_id = ""
                if b'"MediaSources"' in prefix:
                    user_id = _playback_identity(handler, host, port)
                match = re.search(r"/(?:Items|Videos)/([0-9a-fA-F-]{32,36})/PlaybackInfo(?:\?|$)", handler.path, re.I)
                item_id = match.group(1) if match else ""
                changed = False
                if match:
                    device_profile = None
                    if body:
                        try:
                            request_data = json.loads(body.decode("utf-8", "replace"))
                            if isinstance(request_data, dict):
                                device_profile = request_data.get("DeviceProfile")
                        except (ValueError, TypeError):
                            device_profile = None
                    if device_profile is None:
                        query = urllib.parse.parse_qs(
                            urllib.parse.urlsplit(handler.path).query)
                        encoded_profile = (query.get("DeviceProfile") or
                                           query.get("deviceProfile") or [""])[0]
                        if encoded_profile:
                            try:
                                device_profile = json.loads(encoded_profile)
                            except (ValueError, TypeError):
                                device_profile = None
                    changed = playback_urls.normalize_playback_info(
                        data, cfg, device_profile=device_profile)
                if user_id:
                    changed = playback_urls.rewrite(
                        data, handler.headers, cfg, user_id=user_id,
                        item_id=item_id) or changed
                if changed:
                    out = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                    handler.send_response(r.status, r.reason)
                    handler.send_header("Content-Type", "application/json; charset=utf-8")
                    handler.send_header("Content-Length", str(len(out)))
                    handler.send_header("Cache-Control", "private, no-store")
                    handler.end_headers()
                    try:
                        handler.wfile.write(out)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        conn.close()
                    return
            except (ValueError, TypeError, OSError):
                pass

    cl = r.getheader("Content-Length")
    handler.send_response(r.status, r.reason)
    for k, v in r.getheaders():
        lk = k.lower()
        if lk in HOP:
            continue
        handler.send_header(k, _safe_hdr(v))
    if cl is None:
        handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    try:
        if handler.command == "HEAD":
            return
        if prefix:
            if cl is None:
                handler.wfile.write(b"%x\r\n" % len(prefix) + prefix + b"\r\n")
            else:
                handler.wfile.write(prefix)
        read = getattr(r, "read1", r.read)
        first_chunk = not prefix
        first_started = time.perf_counter()
        while True:
            chunk = read(65536)
            if not chunk:
                break
            if first_chunk and playback_related:
                timing.emit(trace, "jf_first_chunk",
                            (time.perf_counter() - first_started) * 1000)
                first_chunk = False
            if cl is None:
                handler.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            else:
                handler.wfile.write(chunk)
        if cl is None:
            handler.wfile.write(b"0\r\n\r\n")
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
