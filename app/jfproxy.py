"""把 /jellyfin/* 反代到内嵌 Jellyfin（支持流式响应与 WebSocket）"""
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


def _jf_base():
    """读取内嵌 Jellyfin 实际 BaseUrl（兼容空 base 与 /jellyfin 两种持久化卷）"""
    for fp in ("/jellyfin-config/config/network.xml", "/lzcapp/var/jellyfin-config/config/network.xml"):
        try:
            with open(fp, encoding="utf-8", errors="replace") as f:
                m = re.search(r"<BaseUrl>(.*?)</BaseUrl>", f.read())
            if m:
                return (m.group(1) or "").strip().rstrip("/")
            return ""
        except Exception:
            continue
    return ""


def fwd_path(p):
    """浏览器/应用统一请求 /jellyfin/...：若 JF BaseUrl 为空则剥掉前缀；若已设 /jellyfin 则原样转发"""
    base = _jf_base()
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
        s = socket.create_connection((host, port), timeout=30)
    except Exception:
        handler.send_error(502)
        return
    lines = [f"{handler.command} {fwd_path(handler.path)} {handler.request_version}"]
    for k, v in handler.headers.items():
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


def proxy(handler):
    up = upstream()
    if not up:
        handler.send_error(404)
        return
    host, port = up
    if _is_ws(handler):
        return _ws_tunnel(handler, host, port)

    length = int(handler.headers.get("Content-Length") or 0)
    body = handler.rfile.read(length) if length else None
    headers = {}
    for k, v in handler.headers.items():
        lk = k.lower()
        if lk in HOP or lk in ("host", "accept-encoding"):
            continue
        headers[k] = v
    headers["Host"] = f"{host}:{port}"
    headers["Accept-Encoding"] = "identity"

    conn = http.client.HTTPConnection(host, port, timeout=600)
    try:
        conn.request(handler.command, fwd_path(handler.path), body=body, headers=headers)
        r = conn.getresponse()
    except Exception:
        handler.send_error(502)
        return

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
        while True:
            chunk = r.read(65536)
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
