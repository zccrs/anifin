"""取流代理：/v/115/{fid}/{name} —— 解析直链并按 115 能接受的 UA 转发，支持 Range。"""
import http.server, json, socketserver, threading, urllib.request, urllib.parse, sys, os

sys.path.insert(0, os.path.dirname(__file__))
import config as C
import v115
import vquark

CHUNK = 1 << 18
UA_CANDIDATES = [v115.DL_UA]


def open_stream(cookies: str, fid: str, rng=None):
    ua = UA_CANDIDATES[0]
    """返回 (response, used_ua)；依次尝试不同 UA 直到拿到 200/206。"""
    url, signed = v115.download_link(cookies, fid, ua)
    if not url:
        raise RuntimeError("解析直链失败")
    # 直链里的文件名可能是未转义的中文，http.client 只能用 latin-1 → 必须转义
    if any(ord(ch) > 127 for ch in url):
        url = urllib.parse.quote(url, safe=":/?&=%+-_.~@!,;()[]")
    last = None
    for ua in UA_CANDIDATES:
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
            r = urllib.request.urlopen(rq, timeout=40)
            if r.status in (200, 206):
                return r, ua
            last = f"HTTP {r.status}"
        except Exception as e:                      # noqa: BLE001
            last = str(e)[:80]
    raise RuntimeError(f"取流失败: {last}")


def open_stream_quark(cfg, fid, rng=None):
    """夸克：解析直链后用网盘 UA 转发"""
    qk = cfg["storage"]["quark"]
    tok = qk.get("access_token") or ""
    if not tok:
        raise RuntimeError("夸克未登录")
    url = vquark.download_url(tok, qk.get("device_id") or "", fid)
    if not url:
        raise RuntimeError("夸克直链解析失败")
    ua = vquark.UA
    # 夸克 CDN 要求带 Cookie（缺了会 412 Precondition Failed）
    hdr = {"User-Agent": ua, "Referer": "https://pan.quark.cn/",
           "Cookie": f"x_pan_client_id=third_party_agent;x_pan_access_token={tok}"}
    if rng:
        hdr["Range"] = rng
    rq = urllib.request.Request(url, headers=hdr)
    r = urllib.request.urlopen(rq, timeout=40)
    if r.status not in (200, 206):
        raise RuntimeError(f"夸克取流 HTTP {r.status}")
    return r, ua


def _jerr(handler, code, msg=""):
    body = json.dumps({"ok": False, "error": msg}).encode()
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:                               # noqa: BLE001
        pass


def _safe_hdr(v):
    try:
        v.encode("latin-1")
        return v
    except Exception:                               # noqa: BLE001
        return v.encode("utf-8", "replace").decode("latin-1")


def handle_request(handler, path):
    """/v/115/<fid>/<name>"""
    parts = path.split("/")
    if len(parts) < 3:
        _jerr(handler, 400, "路径应为 /v/<115|quark>/<fid>/<文件名>"); return
    kind, fid = parts[0], parts[1]
    if kind not in ("115", "quark"):
        _jerr(handler, 404, "未知取流类型"); return
    cfg = C.load()
    rng = handler.headers.get("Range")
    try:
        if kind == "quark":
            r, ua = open_stream_quark(cfg, fid, rng)
        else:
            if "~" in fid:
                import video_store
                mid, fid = fid.split("~", 1)
                cookies = video_store.cookies(cfg, mid)
            else:
                cookies = cfg["storage"]["115"]["cookies"]
            if not cookies:
                _jerr(handler, 503, "115 未登录"); return
            r, ua = open_stream(cookies, fid, rng)
    except Exception as e:                          # noqa: BLE001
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
        while True:
            b = r.read(CHUNK)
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
