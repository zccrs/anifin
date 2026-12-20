"""把 /jellyfin/* 反代到内嵌 Jellyfin（支持流式响应与 WebSocket）"""
import timing
import http.client
import os
import re
import socket
import threading
import urllib.parse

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
    if method != "POST":
        return None
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    uid = ""
    m = re.fullmatch(r"/Users/([0-9a-fA-F-]{32,36})/FavoriteItems/([0-9a-fA-F-]{32,36})/?", p, re.I)
    if m:
        return m.group(2), m.group(1)
    m = re.fullmatch(r"/UserFavoriteItems/([0-9a-fA-F-]{32,36})/?", p, re.I)
    if m:
        uid = (urllib.parse.parse_qs(route.query).get("userId") or [""])[0]
        return m.group(1), uid
    return None


def _dispatch_favorite(event, host, port, headers):
    try:
        item_id, uid = event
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
            r = follow_ops.follow_from_jellyfin(item_id, uid)
            if isinstance(r, dict) and r.get("ok") and not r.get("ignored"):
                try:
                    import config as _C
                    import engine
                    threading.Thread(target=lambda: engine.run(_C.load(), log=print, force=True), daemon=True).start()
                except Exception:
                    pass
    except Exception as e:
        print(f"[jfproxy] favorite event failed: {str(e)[:100]}", flush=True)


def _playback_event(path, method):
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    m = re.match(r"^/(?:Items|Videos)/([0-9a-fA-F-]{32,36})/(?:PlaybackInfo|stream)(?:/|$)", p, re.I)
    if not m:
        return None
    qs = urllib.parse.parse_qs(route.query)
    uid = (qs.get("UserId") or qs.get("userId") or [""])[0]
    return m.group(1), uid


def _dispatch_playback(event):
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
    target = direct_stream.redirect_target(handler)
    if target:
        return direct_stream.send_redirect(handler, target)
    up = upstream()
    if not up:
        handler.send_error(404)
        return
    host, port = up
    if _is_ws(handler):
        return _ws_tunnel(handler, host, port)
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

    conn = http.client.HTTPConnection(host, port, timeout=timing.seconds("stream_seconds"))
    try:
        conn.request(handler.command, fwd_path(handler.path), body=body, headers=headers)
        r = conn.getresponse()
    except Exception:
        handler.send_error(502)
        return

    event = _favorite_event(handler.path, handler.command)
    if event and 200 <= r.status < 300:
        threading.Thread(target=_dispatch_favorite, args=(event, host, port, headers), daemon=True).start()

    # Jellyfin exposes STRM URLs as direct-play paths. Translate our internal
    # URLs before clients see them, including cached metadata and PlaybackInfo.
    prefix = b""
    content_type = (r.getheader("Content-Type") or "").lower()
    if (handler.command != "HEAD" and r.status == 200 and
            "application/json" in content_type and
            not r.getheader("Content-Encoding")):
        prefix = r.read(16 * 1024 * 1024 + 1)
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
                if user_id and playback_urls.rewrite(data, handler.headers, cfg, user_id=user_id, item_id=item_id):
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
        while True:
            chunk = read(65536)
            if not chunk:
                break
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
