"""把 /jellyfin/* 反代到内嵌 Jellyfin（支持流式响应与 WebSocket）"""
import timing
import hashlib
import http.client
import json
import os
import queue
import re
import socket
import threading
import tempfile
import time
import urllib.parse
import uuid
import hls_utils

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
_STATUS_PTS_LOCK = threading.Lock()
_STATUS_PTS_CONTEXTS = {}
_STATUS_PTS_TTL = 1800.0
_STATUS_PTS_NEGATIVE_TTL = 10.0
_STATUS_PTS_PROBE_BUDGET = 11.5
_ASSISTANT_PLAYBACK_QUEUE = queue.Queue(maxsize=128)
_ASSISTANT_PLAYBACK_QUEUE_LOCK = threading.Lock()
_ASSISTANT_PLAYBACK_WORKER_STARTED = False
_PLAYBACK_ID_CACHE = {}
_PLAYBACK_ID_CACHE_LOCK = threading.Lock()
_PLAYBACK_ID_CACHE_TTL = 300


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


def _assistant_playback_event(path, method, body):
    """Extract only the playback fields needed for the opt-in assistant callback."""
    if str(method or "").upper() != "POST":
        return None
    route = urllib.parse.urlsplit(path)
    p = route.path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    match = re.fullmatch(r"/Sessions/Playing(?:/(Progress|Stopped|Started|Playing))?/?", p, re.I)
    if not match:
        return None
    try:
        data = json.loads((body or b"{}").decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    fields = {str(k).lower(): v for k, v in data.items()}
    item_id = str(fields.get("itemid") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", item_id):
        return None
    action = (match.group(1) or "Started").lower()
    if action == "playing":
        action = "started"
    def _ticks(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    paused = fields.get("ispaused")
    is_paused = (paused is True or paused == 1 or
                 isinstance(paused, str) and paused.strip().lower() in ("true", "1", "yes"))
    # Jellyfin's Session* payloads do not authenticate UserId; never trust a
    # body/query value here. The dispatcher fills user_id from /Users/Me only.
    return {"action": action, "item_id": item_id, "user_id": "",
            "session_id": str(fields.get("playsessionid") or ""),
            "position_ticks": _ticks(fields.get("positionticks")),
            "runtime_ticks": _ticks(fields.get("runtimeticks")),
            "is_paused": is_paused,
            "title": str(fields.get("itemname") or fields.get("name") or ""),
            "series_name": str(fields.get("seriesname") or ""),
            "season": fields.get("parentindexnumber"), "episode": fields.get("indexnumber")}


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


_MASTER_HLS_RE = re.compile(
    r"^/Videos/([0-9a-fA-F-]{32,36})/master\.m3u8/?$", re.I)


def _master_hls_item(path):
    """Item id for Jellyfin's HLS master playlist, including /jellyfin prefix."""
    p = urllib.parse.urlsplit(str(path or "")).path
    if p.startswith("/jellyfin/"):
        p = p[len("/jellyfin"):]
    match = _MASTER_HLS_RE.fullmatch(p)
    return match.group(1) if match else ""


def _hls_attributes(line):
    """Parse an HLS attribute list, allowing quoted values to contain commas."""
    _, separator, payload = str(line or "").partition(":")
    if not separator:
        return {}
    parts = []
    start = 0
    quoted = False
    escaped = False
    for i, char in enumerate(payload):
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            parts.append(payload[start:i])
            start = i + 1
    parts.append(payload[start:])
    attrs = {}
    for part in parts:
        key, equals, value = part.partition("=")
        if equals:
            attrs[key.strip().upper()] = value.strip().strip('"')
    return attrs


def _with_status_subtitle(playlist, item_id, prefix="/jellyfin", context_id=""):
    """Add Anifin's WebVTT rendition to a placeholder HLS master playlist."""
    if not isinstance(playlist, (bytes, bytearray)):
        playlist = str(playlist).encode("utf-8")
    text = bytes(playlist).decode("utf-8-sig", "replace")
    if "#EXTM3U" not in text or not item_id:
        return bytes(playlist)
    lines = text.splitlines()
    # STREAM-INF can reference only one subtitle group. Preserve Jellyfin's
    # existing subtitle selections exactly instead of merging into their groups.
    if any(line.upper().startswith("#EXT-X-MEDIA:") and
           _hls_attributes(line).get("TYPE", "").upper() == "SUBTITLES"
           for line in lines):
        return bytes(playlist)
    if any(line.startswith("#EXT-X-STREAM-INF:") and
           "SUBTITLES" in _hls_attributes(line)
           for line in lines):
        return bytes(playlist)
    insert_at = None
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        if insert_at is None:
            insert_at = i
        line = _add_webvtt_codec(line)
        lines[i] = line + ',SUBTITLES="anifin-status"'
    if insert_at is None:
        return bytes(playlist)
    subtitle_uri = "%s/Videos/%s/anifin-status.m3u8" % (prefix, item_id)
    if context_id:
        subtitle_uri += "?" + urllib.parse.urlencode({"ContextId": context_id})
    media = ('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="anifin-status",'
             'NAME="Anifin 状态",DEFAULT=YES,AUTOSELECT=YES,'
             'FORCED=NO,LANGUAGE="zh",URI="%s"' % subtitle_uri)
    lines.insert(insert_at, media)
    return ("\n".join(lines) + ("\n" if text.endswith("\n") else "")).encode("utf-8")


def _add_webvtt_codec(stream_inf):
    """Include Apple's recommended WebVTT codec while retaining other codecs."""
    match = re.search(r'(^|[:,])\s*CODECS="([^"]*)"', stream_inf, re.I)
    if not match:
        return stream_inf
    codecs = [codec.strip() for codec in match.group(2).split(",") if codec.strip()]
    if not any(codec.lower() == "wvtt" for codec in codecs):
        codecs.append("wvtt")
    replacement = match.group(1) + 'CODECS="%s"' % ",".join(codecs)
    return stream_inf[:match.start()] + replacement + stream_inf[match.end():]


def _send_hls_playlist(handler, status, reason, upstream_headers, body,
                       cache_control=None):
    compressed = hls_utils.accepts_gzip(getattr(handler, "headers", {}))
    if compressed:
        body = hls_utils.gzip_bytes(body)
    handler.send_response(status, reason)
    for key, value in upstream_headers or []:
        if key.lower() in HOP or key.lower() in (
                "content-length", "content-encoding", "content-type", "vary"):
            continue
        handler.send_header(key, _safe_hdr(value))
    handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
    if compressed:
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Vary", _hls_vary(upstream_headers))
    handler.send_header("Content-Length", str(len(body)))
    if cache_control:
        handler.send_header("Cache-Control", cache_control)
    handler.end_headers()
    if handler.command != "HEAD":
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def _hls_vary(headers):
    values = []
    for key, value in headers or []:
        if key.lower() == "vary":
            values.extend(part.strip() for part in value.split(",") if part.strip())
    if any(value == "*" for value in values):
        return "*"
    if not any(value.lower() == "accept-encoding" for value in values):
        values.append("Accept-Encoding")
    return ", ".join(values)


def _item_placeholder_status(item_id, host, port, headers):
    """Return current status text only when the Jellyfin item is an Anifin placeholder."""
    import config as C
    cfg = C.load() or {}
    conn = http.client.HTTPConnection(host, port, timeout=timing.seconds("network_seconds"))
    try:
        auth = {k: v for k, v in headers.items()
                if k.lower() in ("authorization", "x-emby-token", "x-emby-authorization")}
        if not auth:
            token = str((cfg.get("jellyfin") or {}).get("api_key") or "").strip()
            if token:
                auth["Authorization"] = 'MediaBrowser Token="%s"' % token
        conn.request("GET", fwd_path("/jellyfin/Items/" + item_id), headers=auth)
        response = conn.getresponse()
        if response.status != 200:
            response.read()
            return None
        item = json.loads(response.read())
        path = str(item.get("Path") or "")
        import placeholder
        local_path = path
        if not os.path.isfile(local_path) and path.startswith("/media/anif/"):
            local_path = "/data/" + path[len("/media/anif/"):]
        if not local_path.lower().endswith(".strm") or not placeholder.is_placeholder_file(local_path):
            return None
        with open(local_path, "rb") as stream:
            parsed = placeholder.parse_path(stream.read(512).decode("utf-8", "ignore"))
        if not parsed:
            return None
        status = placeholder.status_for(
            cfg, parsed["work_id"], parsed["season"], parsed["episode"], parsed["movie"])
        return str(status.get("text") or "正在搜索片源…") if status.get("ok") else None
    except Exception:
        return None
    finally:
        conn.close()


def _hls_first_variant_url(playlist, master_url, host, port):
    """Find the first same-origin variant URI so its first TS PTS can be mapped."""
    try:
        text = (bytes(playlist).decode("utf-8-sig", "replace")
                if isinstance(playlist, (bytes, bytearray))
                else str(playlist or ""))
    except Exception:
        return ""
    try:
        await_uri = False
        master_query = urllib.parse.urlsplit(master_url).query
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("#EXT-X-STREAM-INF:"):
                await_uri = True
                continue
            if line.startswith("#") or not await_uri:
                continue
            variant = urllib.parse.urljoin(master_url, line)
            parsed = urllib.parse.urlsplit(variant)
            if not parsed.query and master_query:
                parsed = parsed._replace(query=master_query)
                variant = urllib.parse.urlunsplit(parsed)
            if (parsed.scheme not in ("http", "https") or
                    (parsed.hostname or "").lower() != str(host or "").lower() or
                    parsed.port not in (None, int(port))):
                return ""
            return variant
    except (TypeError, ValueError, UnicodeError):
        return ""
    return ""


def _register_status_pts_context(context_id, variant_url, host, port, headers):
    if not context_id or not variant_url:
        return
    auth_headers = {}
    allowed = {"authorization", "x-emby-token", "x-emby-authorization",
               "user-agent", "x-emby-device-id", "x-emby-client", "x-emby-device-name"}
    for key, value in (headers or {}).items():
        if str(key).lower() in allowed:
            auth_headers[key] = value
    auth_headers["Accept-Encoding"] = "identity"
    auth_headers["Host"] = "%s:%s" % (host, port)
    with _STATUS_PTS_LOCK:
        now = time.monotonic()
        for key in [key for key, entry in _STATUS_PTS_CONTEXTS.items()
                    if float(entry.get("expires") or 0) <= now]:
            _STATUS_PTS_CONTEXTS.pop(key, None)
        existing = _STATUS_PTS_CONTEXTS.get(context_id)
        if (existing and float(existing.get("expires") or 0) > now and
                (existing.get("probing") or existing.get("resolved") or
                 float(existing.get("negative_until") or 0) > now)):
            return
        _STATUS_PTS_CONTEXTS[context_id] = {
            "variant_url": variant_url, "host": host, "port": int(port),
            "headers": auth_headers, "pts": 0, "resolved": False,
            "negative_until": 0.0,
            "expires": now + _STATUS_PTS_TTL,
            "probing": False, "ready": threading.Event(),
        }


def _probe_status_pts_context(context):
    """Fetch the selected HLS variant's first TS segment and read its video PTS."""
    host, port = context["host"], context["port"]
    variant_url = context["variant_url"]
    try:
        parsed = urllib.parse.urlsplit(variant_url)
    except (TypeError, ValueError):
        return None
    variant_path = urllib.parse.urlunsplit(("", "", parsed.path, parsed.query, ""))
    conn = http.client.HTTPConnection(host, port, timeout=3)
    try:
        conn.request("GET", variant_path, headers=context["headers"])
        response = conn.getresponse()
        if response.status != 200:
            response.read(4096)
            return None
        playlist = response.read(1024 * 1024 + 1)
        if len(playlist) > 1024 * 1024:
            return None
    except Exception:
        return None
    finally:
        conn.close()
    try:
        text = playlist.decode("utf-8-sig", "replace")
        segment_uri = ""
        after_extinf = False
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("#EXTINF:"):
                after_extinf = True
                continue
            if line.startswith("#") or not after_extinf:
                continue
            segment_uri = urllib.parse.urljoin(variant_url, line)
            segment_parts = urllib.parse.urlsplit(segment_uri)
            if not segment_parts.query and parsed.query:
                segment_parts = segment_parts._replace(query=parsed.query)
                segment_uri = urllib.parse.urlunsplit(segment_parts)
            break
        segment = urllib.parse.urlsplit(segment_uri)
        if (not segment_uri or not segment.path.lower().endswith(".ts") or
                segment.hostname != parsed.hostname or segment.port not in (None, int(port))):
            return None
        segment_path = urllib.parse.urlunsplit(("", "", segment.path, segment.query, ""))
    except Exception:
        return None
    conn = http.client.HTTPConnection(host, port, timeout=3)
    try:
        conn.request("GET", segment_path, headers=context["headers"])
        response = conn.getresponse()
        if response.status != 200:
            response.read(4096)
            return None
        data = response.read(256 * 1024)
        if not data:
            return None
    except Exception:
        return None
    finally:
        conn.close()
    path = ""
    try:
        import placeholder
        with tempfile.NamedTemporaryFile(prefix="anifin-status-pts-", suffix=".ts",
                                         delete=False) as stream:
            stream.write(data)
            path = stream.name
        return placeholder._hls_first_video_pts(path)
    except Exception:
        return None
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _status_pts_for_context(context_id):
    if not context_id:
        return 0
    with _STATUS_PTS_LOCK:
        context = _STATUS_PTS_CONTEXTS.get(context_id)
        if not context or float(context.get("expires") or 0) <= time.monotonic():
            _STATUS_PTS_CONTEXTS.pop(context_id, None)
            return 0
        if context.get("resolved"):
            return int(context["pts"])
        if float(context.get("negative_until") or 0) > time.monotonic():
            return 0
        if context.get("probing"):
            ready = context["ready"]
            owner = False
        else:
            context["probing"] = True
            ready = context["ready"]
            owner = True
    if owner:
        try:
            pts = _probe_status_pts_context(context)
        except Exception:
            pts = None
        with _STATUS_PTS_LOCK:
            now = time.monotonic()
            if pts is None:
                context["pts"] = 0
                context["resolved"] = False
                context["negative_until"] = now + _STATUS_PTS_NEGATIVE_TTL
            else:
                context["pts"] = int(pts) % (1 << 33)
                context["resolved"] = True
                context["negative_until"] = 0.0
            context["expires"] = now + _STATUS_PTS_TTL
            context["probing"] = False
            ready.set()
            return int(context["pts"])
    ready.wait(_STATUS_PTS_PROBE_BUDGET)
    with _STATUS_PTS_LOCK:
        return int(context.get("pts") or 0)


def _send_status_subtitle(handler, item_id, host, port, headers, vtt=False):
    status = _item_placeholder_status(item_id, host, port, headers)
    if status is None:
        handler.send_error(404)
        return
    import placeholder
    status = placeholder._wrap(status)
    handler.send_response(200)
    compressed = hls_utils.accepts_gzip(getattr(handler, "headers", {}))
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    context_id = str((query.get("ContextId") or [""])[0])
    if vtt:
        mpegts = _status_pts_for_context(context_id)
        out = hls_utils.webvtt_segment(status, 600, mpegts).encode("utf-8")
        handler.send_header("Content-Type", "text/vtt; charset=utf-8")
    else:
        segment_uri = "anifin-status.vtt"
        if context_id:
            segment_uri += "?" + urllib.parse.urlencode({"ContextId": context_id})
        out = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-PLAYLIST-TYPE:VOD\n"
               "#EXT-X-TARGETDURATION:600\n"
               "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:600.0,\n"
               + segment_uri + "\n#EXT-X-ENDLIST\n").encode("utf-8")
        handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        if compressed:
            out = hls_utils.gzip_bytes(out)
    if compressed:
        if vtt:
            out = hls_utils.gzip_bytes(out)
        handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Vary", "Accept-Encoding")
    handler.send_header("Content-Length", str(len(out)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(out)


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


def _dispatch_assistant_playback(event, host, port):
    try:
        import assistant
        event = dict(event or {})
        cfg = assistant.C.load()
        asst = cfg.get("assistant") or {}
        if (asst.get("share_watch_history") is False or
                not str(asst.get("endpoint") or "").strip() or
                not assistant.connection_status(cfg).get("online")):
            return
        token = str(event.pop("_auth_token", "") or "")
        if not token:
            return
        user_id = _playback_user_id(token, host, port)
        if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", str(user_id or "")):
            return
        event["user_id"] = user_id
        assistant.notify_playback_event(event)
    except Exception as exc:  # noqa: BLE001
        print(f"[jfproxy] assistant playback notification failed: {str(exc)[:120]}", flush=True)


def _assistant_playback_worker():
    while True:
        event, host, port = _ASSISTANT_PLAYBACK_QUEUE.get()
        try:
            _dispatch_assistant_playback(event, host, port)
        finally:
            _ASSISTANT_PLAYBACK_QUEUE.task_done()


def _queue_assistant_playback(event, host, port):
    """Bounded FIFO worker keeps Jellyfin proxy requests from spawning unbounded threads."""
    global _ASSISTANT_PLAYBACK_WORKER_STARTED
    try:
        _ASSISTANT_PLAYBACK_QUEUE.put_nowait((dict(event), host, port))
    except queue.Full:
        print("[jfproxy] assistant playback event queue full", flush=True)
        return False
    with _ASSISTANT_PLAYBACK_QUEUE_LOCK:
        if not _ASSISTANT_PLAYBACK_WORKER_STARTED:
            threading.Thread(target=_assistant_playback_worker, daemon=True,
                             name="assistant-playback-events").start()
            _ASSISTANT_PLAYBACK_WORKER_STARTED = True
    return True


def _playback_user_id(token, host, port):
    """Resolve an authenticated Jellyfin token to its actual user GUID."""
    if not token:
        return ""
    token_hash = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    now = time.time()
    with _PLAYBACK_ID_CACHE_LOCK:
        cached = _PLAYBACK_ID_CACHE.get(token_hash)
        if cached and now - cached[0] < _PLAYBACK_ID_CACHE_TTL:
            return cached[1]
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
        user_id = str(user.get("Id") or "")
        if re.fullmatch(r"[0-9a-fA-F-]{32,36}", user_id):
            with _PLAYBACK_ID_CACHE_LOCK:
                _PLAYBACK_ID_CACHE[token_hash] = (now, user_id)
                if len(_PLAYBACK_ID_CACHE) > 1000:
                    oldest = sorted(_PLAYBACK_ID_CACHE.items(), key=lambda x: x[1][0])[:250]
                    for key, _ in oldest:
                        _PLAYBACK_ID_CACHE.pop(key, None)
            return user_id
        return ""
    except Exception:
        return ""
    finally:
        conn.close()


def _playback_identity(handler, host, port):
    """Resolve the Jellyfin identity used to request media sources."""
    import direct_stream
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    token = direct_stream._token(handler.headers, query)
    return _playback_user_id(token, host, port)


def proxy(handler):
    import direct_stream
    trace = uuid.uuid4().hex[:12]
    subtitle = re.fullmatch(
        r"/(?:jellyfin/)?Videos/([0-9a-fA-F-]{32,36})/([^/]+)/Subtitles/([0-9]+)/"
        r"(?:[0-9]+/)?Stream\.(?:vtt|webvtt)",
        urllib.parse.urlsplit(handler.path).path, re.I)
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
    if subtitle:
        import playback_urls
        if playback_urls.placeholder_subtitle_registered(
                subtitle.group(1), subtitle.group(2), subtitle.group(3)):
            if not _playback_identity(handler, host, port):
                handler.send_error(403)
                return
            if playback_urls.serve_placeholder_subtitle(
                    handler, subtitle.group(1), subtitle.group(2), subtitle.group(3)):
                return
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
    assistant_event = _assistant_playback_event(handler.path, handler.command, body)
    if assistant_event:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
        assistant_event["_auth_token"] = direct_stream._token(handler.headers, query)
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
    is_hls_request = urllib.parse.urlsplit(handler.path).path.lower().endswith(".m3u8")

    clean_path = urllib.parse.urlsplit(handler.path).path
    if clean_path.startswith("/jellyfin/"):
        clean_path = clean_path[len("/jellyfin"):]
    subtitle_match = re.fullmatch(
        r"/Videos/([0-9a-fA-F-]{32,36})/anifin-status\.(m3u8|vtt)", clean_path, re.I)
    if subtitle_match:
        return _send_status_subtitle(
            handler, subtitle_match.group(1), host, port, headers,
            vtt=subtitle_match.group(2).lower() == "vtt")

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
        upstream_method = "GET" if is_hls_request and handler.command == "HEAD" else handler.command
        conn.request(upstream_method, fwd_path(handler.path), body=body, headers=headers)
        r = conn.getresponse()
    except Exception:
        handler.send_error(502)
        return
    if assistant_event and 200 <= r.status < 300:
        _queue_assistant_playback(assistant_event, host, port)
    if playback_related:
        timing.emit(trace, "jf_headers",
                    (time.perf_counter() - forward_started) * 1000)

    if event and 200 <= r.status < 300:
        threading.Thread(target=_dispatch_favorite, args=(event, host, port, headers), daemon=True).start()

    prefix = b""
    master_item = _master_hls_item(handler.path)
    content_type = (r.getheader("Content-Type") or "").lower()
    if (master_item and r.status == 200 and
            ("mpegurl" in content_type or "m3u8" in content_type)):
        max_master_bytes = 4 * 1024 * 1024
        playlist = r.read(max_master_bytes + 1)
        if len(playlist) <= max_master_bytes:
            master_url = "http://%s:%s%s" % (
                host, port, fwd_path(handler.path))
            variant_url = _hls_first_variant_url(playlist, master_url, host, port)
            context_id = (hashlib.sha256(
                (master_item + "\0" + variant_url).encode("utf-8")).hexdigest()[:32]
                if variant_url else "")
            candidate = _with_status_subtitle(
                playlist, master_item, context_id=context_id)
            if candidate != playlist and _item_placeholder_status(
                    master_item, host, port, headers) is not None:
                if context_id:
                    _register_status_pts_context(
                        context_id, variant_url, host, port, headers)
                _send_hls_playlist(handler, r.status, r.reason,
                                   r.getheaders(), candidate,
                                   cache_control="private, no-store")
                conn.close()
                return
        prefix = playlist

    # Playlists are small text responses. Buffer and gzip them so the Apple
    # authoring requirement is met even when no master rewrite is needed.
    is_hls_playlist = is_hls_request
    if is_hls_playlist and r.status == 200:
        max_playlist_bytes = 16 * 1024 * 1024
        remaining = max_playlist_bytes + 1 - len(prefix)
        if remaining > 0:
            playlist_body = prefix + r.read(remaining)
            if len(playlist_body) <= max_playlist_bytes:
                _send_hls_playlist(handler, r.status, r.reason,
                                   r.getheaders(), playlist_body)
                conn.close()
                return
            prefix = playlist_body

    # Jellyfin exposes STRM URLs as direct-play paths. Translate our internal
    # URLs before clients see them, including cached metadata and PlaybackInfo.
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
                    request_body = {}
                    if body:
                        try:
                            request_body = json.loads(body)
                        except (ValueError, TypeError):
                            request_body = {}
                    device_profile = (
                        request_body.get("DeviceProfile")
                        if isinstance(request_body, dict) else None)
                    changed = playback_urls.normalize_playback_info(
                        data, cfg, device_profile=device_profile, item_id=item_id)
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
        if lk in HOP or (is_hls_playlist and lk in ("content-type", "vary")):
            continue
        handler.send_header(k, _safe_hdr(v))
    if is_hls_playlist:
        handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        handler.send_header("Vary", _hls_vary(r.getheaders()))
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
