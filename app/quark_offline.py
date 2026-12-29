"""夸克网盘网页端接口与离线下载。

注意：本模块的离线下载接口只接受**网页扫码**得到的 Cookie（由 uop 扫码换
service_ticket 后在 pan.quark.cn 落下的 __pus/__puus 等）。vquark.py 里的
TV 端扫码拿到的是 access_token/refresh_token，不能当 Cookie 使用，也无法
调用 /offline/download/parse|submit。

协议参考（均为公开协议研究，不是官方 SDK）：
- https://github.com/yinzhenyu-su/qrypt  pkg/drivers/quark/{login,offline,offline_crypto,client}.go
- https://github.com/TabNahida/QuarkPlusPlus  docs/protocol.md

包含：
1. 网页扫码登录：uop.quark.cn CAS token -> su.quark.cn 二维码 -> service_ticket
   -> pan.quark.cn/account/info 换取网页 Cookie；
2. 网页 Cookie 鉴权的列目录/建目录/取直链接口（drive.quark.cn/1/clouddrive）；
3. 离线下载 parse/submit/task 流程与 wg 请求体/响应体加解密；
4. 离线完成后从 submit 返回的 dir_fid 递归遍历目录，收集全部视频文件。

只依赖 Python 标准库（AES-128-CBC 为纯 Python 实现，镜像内不需要 cryptography）。
"""
import base64
import hashlib
import http.cookiejar
import io
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import lru_cache

import timing
import cloud_gate

API_BASE = "https://drive.quark.cn/1/clouddrive"
UOP_BASE = "https://uop.quark.cn"
PAN_BASE = "https://pan.quark.cn"
QR_BASE = "https://su.quark.cn/4_eMHBJ"
LOGIN_CLIENT_ID = "532"
LOGIN_VERSION = "1.2"
QR_BIZ_STR = "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
LOGIN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
API_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
          "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch")
DOWNLOAD_UA = LOGIN_UA

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".webm",
             ".flv", ".rmvb", ".wmv", ".m4v", ".mpg", ".mpeg")

# wg 加密使用的 secureNo 与对应 16 字节数据密钥（key 同时作 CBC IV）。
# 14100 为生产版本常量，来自 qrypt offline_crypto.go；不在此处编造。
WG_SECURE_NO = 14100
WG_KEYS = {
    14100: "e21247a68938d36f",
}

# 夸克登录态分两种，能力互不通用：
# - web：uop 扫码 → service_ticket → pan.quark.cn 网页 Cookie（__pus/__puus）。
#   drive.quark.cn 的文件与 offline/download/parse|submit API 只认这套 Cookie；
# - tv ：vquark.py 的 TV 端二维码 → access_token/refresh_token（open-api-drive）。
#   只能用于 TV 端列目录/取直链，不能调用离线下载接口。
TV_ONLY_ERROR = ("当前夸克是 TV 端登录（无网页 Cookie）：TV 令牌只能浏览/播放，"
                 "不能用于离线下载；请使用“夸克网页扫码登录”重新扫码")
NO_COOKIE_ERROR = "未登录夸克网页 Cookie：离线下载必须使用“夸克网页扫码登录”重新扫码"
AUTH_EXPIRED_ERROR = "夸克网页登录已过期，请重新使用“夸克网页扫码登录”扫码"
_AUTH_EXPIRED_MARKERS = (
    "auth expired", "require login", "requestdeniedbycallback",
    "登录已过期", "登录失效", "登录状态已失效", "未登录",
)


def is_auth_expired_error(exc):
    """判断夸克接口/CDN 报错是否是网页登录态失效（重试 30 分钟也不会恢复）。"""
    if exc is None:
        return False
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        try:
            body = exc.read()
            if isinstance(body, bytes):
                body = body.decode("utf-8", "replace")
            text += " " + str(body or "")[:600]
        except Exception:                               # noqa: BLE001
            pass
    low = text.lower()
    return any(marker in low for marker in _AUTH_EXPIRED_MARKERS)


def login_mode(account):
    """返回夸克登录态类型：web（网页 Cookie）/ tv（TV 令牌）/ ''（未登录）。"""
    account = account or {}
    if str(account.get("cookies") or "").strip():
        return "web"
    if account.get("access_token") or account.get("refresh_token"):
        return "tv"
    return ""


# 夸克登录实际端：网页扫码换取网页 Cookie；TV 端扫码换取 access_token/refresh_token。
# 网页 Cookie 的 __pus/__puus 是网页登录态标记；TV 令牌来自 QuarkTV open API。
QUARK_CLIENT_LABELS = {"web": "夸克网页端", "tv": "夸克TV端"}
QUARK_TV_CLIENT_ID = "d3194e61504e493eb6222857bccfed94"


def client_from_cookies(cookies):
    """识别夸克网页 Cookie 对应的实际登录端（网页端）。"""
    text = str(cookies or "").strip()
    if not text:
        return {"app": "", "label": "未知客户端", "client_id": "", "source": ""}
    source = "__pus/__puus" if ("__pus=" in text or "__puus=" in text) else "cookie"
    return {"app": "web", "label": QUARK_CLIENT_LABELS["web"],
            "client_id": LOGIN_CLIENT_ID, "source": source}


def client_from_account(account):
    """从夸克登录态识别实际登录端，保留登录时记录的所选端匹配信息。"""
    account = account or {}
    if str(account.get("cookies") or "").strip():
        client = client_from_cookies(account["cookies"])
    elif account.get("access_token") or account.get("refresh_token"):
        client = {"app": "tv", "label": QUARK_CLIENT_LABELS["tv"],
                  "client_id": QUARK_TV_CLIENT_ID, "source": "token"}
    else:
        client = {"app": "", "label": "未知客户端", "client_id": "", "source": ""}
    prev = account.get("client")
    if isinstance(prev, dict) and client.get("app") and prev.get("app") == client.get("app"):
        for key in ("requested_app", "matched"):
            if key in prev:
                client[key] = prev[key]
    return client


def mark_requested(client, requested_app):
    """记录登录时用户所选端，并与实际登录端比较。"""
    out = dict(client or {})
    requested = str(requested_app or "")
    if requested:
        out["requested_app"] = requested
        out["matched"] = bool(out.get("app") and out.get("app") == requested)
    return out


def client_for_record(account):
    """优先使用已记录的登录端（含所选端匹配信息），否则按凭据重新解析。"""
    account = account or {}
    stored = account.get("client")
    if isinstance(stored, dict) and stored.get("app"):
        return dict(stored)
    return client_from_account(account)


def require_cookie(cookie, account=None):
    """离线下载前校验网页 Cookie；TV 令牌给出明确、可操作的错误提示。"""
    cookie = str(cookie or "").strip()
    if cookie:
        return cookie
    mode = login_mode(account)
    if mode == "tv":
        raise ValueError(TV_ONLY_ERROR)
    if mode == "web":
        raise ValueError("夸克网页 Cookie 无效，请重新使用“夸克网页扫码登录”扫码")
    raise ValueError(NO_COOKIE_ERROR)


# ---------------- 纯 Python AES-128（CBC/PKCS7） ----------------
def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _build_aes_tables():
    inv = [0] * 256
    for x in range(1, 256):
        for y in range(1, 256):
            if _gmul(x, y) == 1:
                inv[x] = y
                break
    sbox = [0] * 256
    for i in range(256):
        b = inv[i]
        r1 = ((b << 1) | (b >> 7)) & 0xFF
        r2 = ((b << 2) | (b >> 6)) & 0xFF
        r3 = ((b << 3) | (b >> 5)) & 0xFF
        r4 = ((b << 4) | (b >> 4)) & 0xFF
        sbox[i] = (b ^ r1 ^ r2 ^ r3 ^ r4 ^ 0x63) & 0xFF
    inv_sbox = [0] * 256
    for i, v in enumerate(sbox):
        inv_sbox[v] = i
    return tuple(sbox), tuple(inv_sbox)


SBOX, INV_SBOX = _build_aes_tables()


@lru_cache(maxsize=32)
def _aes_expand_key(key):
    key = bytes(key)
    if len(key) != 16:
        raise ValueError("AES-128 密钥必须为 16 字节")
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        temp = w[i - 1][:]
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [SBOX[x] for x in temp]
            temp[0] ^= rcon
            rcon = _xtime(rcon)
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return tuple(tuple(row) for row in w)


def _aes_encrypt_block(key, block):
    w = _aes_expand_key(key)
    s = [[block[c * 4 + r] for c in range(4)] for r in range(4)]

    def add_round_key(rnd):
        for c in range(4):
            word = w[rnd * 4 + c]
            for r in range(4):
                s[r][c] ^= word[r]

    add_round_key(0)
    for rnd in range(1, 11):
        for r in range(4):
            for c in range(4):
                s[r][c] = SBOX[s[r][c]]
        for r in range(1, 4):
            s[r] = s[r][r:] + s[r][:r]
        if rnd != 10:
            for c in range(4):
                a0, a1, a2, a3 = s[0][c], s[1][c], s[2][c], s[3][c]
                s[0][c] = _gmul(a0, 2) ^ _gmul(a1, 3) ^ a2 ^ a3
                s[1][c] = a0 ^ _gmul(a1, 2) ^ _gmul(a2, 3) ^ a3
                s[2][c] = a0 ^ a1 ^ _gmul(a2, 2) ^ _gmul(a3, 3)
                s[3][c] = _gmul(a0, 3) ^ a1 ^ a2 ^ _gmul(a3, 2)
        add_round_key(rnd)
    return bytes(s[r][c] for c in range(4) for r in range(4))


def _aes_decrypt_block(key, block):
    w = _aes_expand_key(key)
    s = [[block[c * 4 + r] for c in range(4)] for r in range(4)]

    def add_round_key(rnd):
        for c in range(4):
            word = w[rnd * 4 + c]
            for r in range(4):
                s[r][c] ^= word[r]

    add_round_key(10)
    for rnd in range(9, -1, -1):
        for r in range(1, 4):
            s[r] = s[r][-r:] + s[r][:-r]
        for r in range(4):
            for c in range(4):
                s[r][c] = INV_SBOX[s[r][c]]
        add_round_key(rnd)
        if rnd != 0:
            for c in range(4):
                a0, a1, a2, a3 = s[0][c], s[1][c], s[2][c], s[3][c]
                s[0][c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[1][c] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[2][c] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[3][c] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s[r][c] for c in range(4) for r in range(4))


def _cbc_encrypt(key, data):
    prev = bytes(key)
    out = bytearray()
    for off in range(0, len(data), 16):
        block = bytes(a ^ b for a, b in zip(data[off:off + 16], prev))
        enc = _aes_encrypt_block(key, block)
        out.extend(enc)
        prev = enc
    return bytes(out)


def _cbc_decrypt(key, data):
    prev = bytes(key)
    out = bytearray()
    for off in range(0, len(data), 16):
        block = data[off:off + 16]
        dec = _aes_decrypt_block(key, block)
        out.extend(a ^ b for a, b in zip(dec, prev))
        prev = block
    return bytes(out)


def _pkcs7_pad(data, block_size=16):
    pad = block_size - len(data) % block_size
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data, block_size=16):
    if not data or len(data) % block_size != 0:
        raise ValueError("wg 明文长度不是块对齐的")
    pad = data[-1]
    if pad == 0 or pad > block_size or pad > len(data):
        raise ValueError("wg 明文填充无效")
    if any(b != pad for b in data[-pad:]):
        raise ValueError("wg 明文填充无效")
    return data[:-pad]


def _wg_key(secure_no, keys=None):
    table = WG_KEYS if keys is None else keys
    key = table.get(int(secure_no))
    if not key:
        raise ValueError("未知的 wg secureNo: %s" % secure_no)
    raw = key.encode("ascii")
    if len(raw) != 16:
        raise ValueError("wg 数据密钥必须为 16 字节")
    return raw


def wg_encrypt(plain, secure_no=WG_SECURE_NO, keys=None):
    """返回 base64(2字节大端 secureNo + AES-128-CBC(PKCS7(plain), key, iv=key))。"""
    if isinstance(plain, str):
        plain = plain.encode("utf-8")
    key = _wg_key(secure_no, keys)
    cipher = _cbc_encrypt(key, _pkcs7_pad(plain, 16))
    return base64.b64encode(struct.pack(">H", int(secure_no)) + cipher).decode("ascii")


def wg_decrypt(cipher_b64, keys=None):
    raw = base64.b64decode(str(cipher_b64 or "").strip())
    if len(raw) < 2 + 16:
        raise ValueError("wg 密文过短")
    secure_no = struct.unpack(">H", raw[:2])[0]
    key = _wg_key(secure_no, keys)
    body = raw[2:]
    if len(body) % 16 != 0:
        raise ValueError("wg 密文不是块对齐的")
    plain = _cbc_decrypt(key, body)
    return _pkcs7_unpad(plain, 16)


# ---------------- HTTP 辅助 ----------------
def _timeout():
    try:
        return timing.seconds("cloud_seconds")
    except Exception:                                  # noqa: BLE001
        return 40


def _close(resp):
    try:
        resp.close()
    except Exception:                                  # noqa: BLE001
        pass


def _headers_get(headers, name):
    if not headers:
        return ""
    try:
        if hasattr(headers, "get_all"):
            vals = headers.get_all(name)
            if vals:
                return str(vals[-1])
    except Exception:                                  # noqa: BLE001
        pass
    try:
        val = headers.get(name)
        if val is None:
            for k, v in dict(headers).items():
                if str(k).lower() == name.lower():
                    val = v
                    break
        if isinstance(val, (list, tuple)):
            val = val[-1] if val else ""
        return str(val or "")
    except Exception:                                  # noqa: BLE001
        return ""


def _set_cookie_headers(headers):
    if not headers:
        return []
    try:
        if hasattr(headers, "get_all"):
            vals = headers.get_all("Set-Cookie")
            if vals:
                return [str(v) for v in vals]
    except Exception:                                  # noqa: BLE001
        pass
    try:
        if isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == "set-cookie":
                    if isinstance(v, (list, tuple)):
                        return [str(x) for x in v]
                    return [str(v)]
        val = headers.get("Set-Cookie") if headers else None
        if val:
            return [str(x) for x in val] if isinstance(val, (list, tuple)) else [str(val)]
    except Exception:                                  # noqa: BLE001
        pass
    return []


def _merge_cookie(cookie, set_cookies):
    updates = {}
    for raw in set_cookies or []:
        first = str(raw).split(";", 1)[0]
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        if name in ("__puus", "__pus") and value:
            updates[name] = value.strip()
    if not updates:
        return cookie or ""
    pairs = {}
    for part in str(cookie or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            pairs[k.strip()] = v.strip()
    pairs.update(updates)
    return "; ".join("%s=%s" % (k, pairs[k]) for k in sorted(pairs))


def _json_request(url, headers, timeout=None):
    def _do():
        rq = urllib.request.Request(url, headers=headers)
        resp = urllib.request.urlopen(rq, timeout=timeout or _timeout())
        try:
            raw = resp.read()
        finally:
            _close(resp)
        return json.loads(raw or b"{}")
    return cloud_gate.call(
        "quark", cloud_gate.account_key("quark", "quark-login"), _do,
        kind="read", retries=0)


def _quark_account_key(cookie):
    return cloud_gate.account_key("quark", cookie or "anonymous")


def _api_is_write(method, path):
    if str(path or "") in ("/file/sort", "/file/download", "/task"):
        return False
    return str(method or "GET").upper() not in ("GET", "HEAD")


def _api_call_raw(method, path, query=None, body=None, cookie="", wg=False, timeout=None):
    params = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
    params.update(query or {})
    url = API_BASE + path + "?" + urllib.parse.urlencode(params)
    headers = {
        "Cookie": cookie or "",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
        "User-Agent": API_UA,
    }
    data = None
    if body is not None:
        plain = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if wg:
            data = wg_encrypt(plain).encode("ascii")
            headers["X-U-Content-Encoding"] = "wg"
        else:
            data = plain
        headers["Content-Type"] = "application/json"
    rq = urllib.request.Request(url, data=data, headers=headers, method=method)
    resp = urllib.request.urlopen(rq, timeout=timeout or _timeout())
    try:
        raw = resp.read()
        resp_headers = getattr(resp, "headers", None)
    finally:
        _close(resp)
    enc = (_headers_get(resp_headers, "X-U-Content-Encoding") or
           _headers_get(resp_headers, "Content-Encoding")).strip().lower()
    if enc == "wg":
        raw = wg_decrypt(raw.decode("utf-8", "replace"))
    try:
        parsed = json.loads(raw or b"{}")
    except Exception as exc:                           # noqa: BLE001
        raise RuntimeError("夸克接口返回了无法解析的数据: %s" % str(exc)[:80]) from exc
    code = parsed.get("code")
    status = parsed.get("status")
    try:
        bad_code = code is not None and int(code) != 0
    except (TypeError, ValueError):
        bad_code = bool(code)
    try:
        bad_status = status is not None and int(status) >= 400
    except (TypeError, ValueError):
        bad_status = False
    if bad_code or bad_status:
        msg = parsed.get("message") or parsed.get("error_info") or str(parsed)[:160]
        raise RuntimeError("夸克接口失败: %s (code=%s)" % (str(msg)[:160], code))
    return parsed, resp_headers


def _api_call(method, path, query=None, body=None, cookie="", wg=False, timeout=None):
    """调用 drive.quark.cn 网页 API，统一走账号限流/冷却与写限速。"""
    kind = "write" if _api_is_write(method, path) else "read"
    return cloud_gate.call(
        "quark", _quark_account_key(cookie),
        lambda: _api_call_raw(method, path, query=query, body=body,
                              cookie=cookie, wg=wg, timeout=timeout),
        kind=kind, retries=1 if kind == "read" else 0)


# ---------------- 网页扫码登录 ----------------
def _login_headers():
    return {"User-Agent": LOGIN_UA, "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9"}


def qr_png(text):
    if not text:
        return ""
    try:
        import segno
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="png", scale=6, border=2)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:                                  # noqa: BLE001
        return ""


def new_request_id():
    return str(uuid.uuid4())


def web_qr_start():
    """申请网页登录二维码，返回 {token, query_token, url, qr_data, qr_png}。"""
    query = urllib.parse.urlencode({
        "client_id": LOGIN_CLIENT_ID,
        "v": LOGIN_VERSION,
        "request_id": new_request_id(),
    })
    d = _json_request(UOP_BASE + "/cas/ajax/getTokenForQrcodeLogin?" + query, _login_headers())
    if d.get("status") != 2000000:
        raise RuntimeError("夸克二维码申请失败: status=%s %s" %
                           (d.get("status"), str(d.get("message") or "")[:80]))
    token = (((d.get("data") or {}).get("members") or {}).get("token") or "").strip()
    if not token:
        raise RuntimeError("夸克未返回二维码令牌")
    url = QR_BASE + "?" + urllib.parse.urlencode({
        "token": token,
        "client_id": LOGIN_CLIENT_ID,
        "ssb": "weblogin",
        "uc_param_str": "",
        "uc_biz_str": QR_BIZ_STR,
    })
    return {"token": token, "query_token": token, "url": url, "qr_data": url,
            "qr_png": qr_png(url)}


def _is_quark_domain(domain):
    domain = str(domain or "").strip().lower().lstrip(".")
    return domain == "quark.cn" or domain.endswith(".quark.cn")


def _exchange_service_ticket(ticket):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    url = PAN_BASE + "/account/info?" + urllib.parse.urlencode({"st": ticket, "lw": "scan"})

    def _do():
        rq = urllib.request.Request(url, headers=_login_headers())
        resp = opener.open(rq, timeout=_timeout())
        try:
            resp.read()
        finally:
            _close(resp)

    cloud_gate.call(
        "quark", cloud_gate.account_key("quark", "quark-login"), _do,
        kind="write", retries=0)
    values = {}
    for cookie in jar:
        if cookie.value and _is_quark_domain(cookie.domain or "pan.quark.cn"):
            values[cookie.name] = cookie.value
    if not values:
        raise RuntimeError("夸克登录未返回网页 Cookie")
    return "; ".join("%s=%s" % (k, values[k]) for k in sorted(values))


def _validate_cookie(cookie):
    d, headers = _api_call("GET", "/file/sort", query={
        "pdir_fid": "0", "_size": "1", "_page": "1", "_fetch_total": "1",
    }, cookie=cookie)
    return _merge_cookie(cookie, _set_cookie_headers(headers))


def web_qr_poll(token, verify=True):
    """轮询网页扫码状态。返回 {state:0待扫/2成功(cookies)/-1过期/失败}。"""
    query = urllib.parse.urlencode({
        "client_id": LOGIN_CLIENT_ID,
        "v": LOGIN_VERSION,
        "token": token,
        "request_id": new_request_id(),
    })
    d = _json_request(UOP_BASE + "/cas/ajax/getServiceTicketByQrcodeToken?" + query, _login_headers())
    status = d.get("status")
    if status == 50004001:
        return {"state": 0}
    if status == 50004002:
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if status in (50004003, 50004004):
        return {"state": -1, "msg": "登录已取消或失败，请刷新二维码"}
    if status != 2000000:
        return {"state": 0, "msg": str(d.get("message") or "")[:120]}
    ticket = (((d.get("data") or {}).get("members") or {}).get("service_ticket") or "").strip()
    if not ticket:
        raise RuntimeError("夸克未返回 service_ticket")
    cookie = _exchange_service_ticket(ticket)
    if verify:
        cookie = _validate_cookie(cookie)
    return {"state": 2, "cookies": cookie}


# ---------------- 目录 / 文件 ----------------
def _norm_entry(item):
    fid = str(item.get("fid") or item.get("file_id") or "")
    name = str(item.get("file_name") or item.get("filename") or item.get("name") or "")
    if "dir" in item:
        is_dir = bool(item.get("dir"))
    elif "file" in item:
        is_dir = not bool(item.get("file"))
    elif "file_type" in item:
        is_dir = str(item.get("file_type")) == "0"
    elif "isdir" in item:
        is_dir = bool(item.get("isdir")) or str(item.get("isdir")) == "1"
    else:
        is_dir = False
    try:
        size = int(item.get("size") or item.get("file_size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"fid": fid, "name": name, "is_dir": is_dir, "size": size, "raw": item}


def list_entries(cookie, pdir_fid="0", page_size=100, page=1):
    def _load():
        d, headers = _api_call("GET", "/file/sort", query={
            "pdir_fid": str(pdir_fid or "0"),
            "_size": str(page_size),
            "_page": str(page),
            "_fetch_total": "1",
            "fetch_all_file": "1",
            "fetch_risk_file_name": "1",
        }, cookie=cookie)
        data = d.get("data") or {}
        items = data.get("list") or data.get("files") or []
        meta = d.get("metadata") or {}
        total = meta.get("_total")
        if total is None:
            total = data.get("_total", len(items))
        try:
            total = int(total)
        except (TypeError, ValueError):
            total = len(items)
        if total < len(items):
            total = len(items)
        return {"files": [_norm_entry(x) for x in items], "total": total, "headers": headers}
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _load, kind="read",
        cache_key=("list_entries", str(pdir_fid or "0"), int(page_size), int(page)),
        ttl=cloud_gate.list_cache_ttl(), retries=1)


def list_dir(cookie, pdir_fid="0", page_size=100):
    """列出目录全部条目（自动翻页），返回 {files:[{fid,name,is_dir,size}], total}。"""
    def _load():
        first = list_entries(cookie, pdir_fid, page_size=page_size, page=1)
        files = list(first["files"])
        total = max(int(first.get("total") or 0), len(files))
        page = 2
        while len(files) < total and page <= 100:
            batch = list_entries(cookie, pdir_fid, page_size=page_size, page=page)["files"]
            if not batch:
                break
            files.extend(batch)
            page += 1
        return {"files": files, "total": max(total, len(files))}
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _load, kind="read",
        cache_key=("list_dir", str(pdir_fid or "0"), int(page_size)),
        ttl=cloud_gate.list_cache_ttl(), retries=1)


def mkdir(cookie, pdir_fid, name):
    def _do():
        d, _headers = _api_call("POST", "/file", body={
            "pdir_fid": str(pdir_fid or "0"),
            "file_name": name,
            "dir_path": "",
            "dir_init_lock": False,
        }, cookie=cookie)
        data = d.get("data") or {}
        fid = str(data.get("fid") or data.get("file_id") or "")
        if not fid:
            raise RuntimeError("夸克创建目录未返回 fid")
        return fid
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


def ensure_dir(cookie, pdir_fid, name):
    for entry in list_dir(cookie, pdir_fid).get("files") or []:
        if entry.get("is_dir") and entry.get("name") == name:
            return str(entry["fid"])
    return mkdir(cookie, pdir_fid, name)


def delete_items(cookie, fids):
    """Delete one or more files/folders from Quark Drive (move to recycle bin)."""
    items = [str(x) for x in (fids or []) if str(x or "").strip()]
    if not items:
        return False

    def _do():
        d, _ = _api_call("POST", "/file/delete",
                         body={"filelist": items, "action_type": 1}, cookie=cookie)
        return bool(d) and str(d.get("code", 0)) in ("0", "None") and str(d.get("status", 200)) == "200"
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


def download_url(cookie, fid):
    def _load():
        d, _headers = _api_call("POST", "/file/download",
                                body={"fids": [str(fid)]}, cookie=cookie)
        data = d.get("data")
        if isinstance(data, list) and data:
            return str((data[0] or {}).get("download_url") or "")
        if isinstance(data, dict):
            return str(data.get("download_url") or "")
        return ""
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _load, kind="read",
        cache_key=("download_url", str(fid)),
        ttl=cloud_gate.link_cache_ttl(), retries=1)


def move_items(cookie, fids, to_pdir_fid):
    items = [str(x) for x in (fids or []) if str(x or "").strip()]
    if not items:
        return {}
    def _do():
        d, _ = _api_call("POST", "/file/move", body={
            "action_type": 1, "to_pdir_fid": str(to_pdir_fid or "0"),
            "filelist": items, "exclude_fids": []}, cookie=cookie)
        return d
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


def rename_item(cookie, fid, name):
    def _do():
        d, _ = _api_call("POST", "/file/rename", body={
            "fid": str(fid), "file_name": str(name)}, cookie=cookie)
        return d
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


# ---------------- 离线下载 ----------------
def selected_file_nos(files):
    out = []
    for item in files or []:
        value = item.get("file_no")
        if isinstance(value, int):
            out.append(value)
            continue
        for part in str(value if value is not None else "").split(","):
            part = part.strip()
            if part.isdigit():
                out.append(int(part))
    seen = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def parse_url(cookie, url, title="", parse_mode=0, attempts=5, delay=1.0):
    """调用 /offline/download/parse（wg 加密）并等待 finished。"""
    cookie = require_cookie(cookie)
    body = {
        "url": url,
        "fid": "",
        "title": title or "",
        "parse_mode": int(parse_mode),
        "cookie": "",
        "referer": "",
        "page_url": "",
        "entry": "download",
        "req_info": {"method": "", "body": "", "is_multipart": False},
        "conflict_mode": 4,
        "save_path": "",
        "auto_download": False,
        "support_v2_play": True,
    }

    def _do():
        parsed = {}
        for attempt in range(max(1, int(attempts))):
            d, _headers = _api_call("POST", "/offline/download/parse", query={"api_ver": "2"},
                                    body=body, cookie=cookie, wg=True)
            inner = d.get("data")
            if isinstance(inner, dict) and (inner.get("token") or inner.get("finished") or inner.get("files")):
                parsed = inner
            else:
                parsed = d
            if parsed.get("finished"):
                if not parsed.get("token"):
                    raise RuntimeError("夸克离线解析未返回 token")
                return parsed
            if attempt + 1 < max(1, int(attempts)):
                time.sleep(delay)
        raise RuntimeError("夸克离线资源解析超时")
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


def submit(cookie, token, pdir_fid, title="", selected_files=None, parse_mode=0):
    cookie = require_cookie(cookie)
    body = {
        "token": token,
        "entry": "download",
        "parse_mode": int(parse_mode),
        "pdir_fid": str(pdir_fid or "0"),
        "auto_select": False,
        "selected_files": list(selected_files or []),
        "title": title or "",
    }

    def _do():
        d, _headers = _api_call("POST", "/offline/download/submit", query={"api_ver": "2"},
                                body=body, cookie=cookie, wg=True)
        inner = d.get("data")
        data = inner if isinstance(inner, dict) and (inner.get("task_id") or inner.get("dir_fid") or inner.get("fid")) else d
        task_id = str(data.get("task_id") or "")
        if not task_id:
            raise RuntimeError("夸克离线提交未返回 task_id")
        return data
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="write", retries=0)


def start(cookie, url, pdir_fid, title=""):
    parsed = parse_url(cookie, url, title=title)
    files = parsed.get("files") or []
    if not files:
        raise RuntimeError("夸克离线解析未返回可下载文件")
    selected = selected_file_nos(files)
    if files and not selected:
        raise RuntimeError("夸克离线解析未返回有效 file_no")
    return submit(cookie, parsed["token"], pdir_fid,
                  title=parsed.get("title") or title or "",
                  selected_files=selected)


def task_status(cookie, task_id):
    cookie = require_cookie(cookie)

    def _do():
        d, _headers = _api_call("GET", "/task", query={"task_id": str(task_id)}, cookie=cookie)
        inner = d.get("data")
        if isinstance(inner, dict) and any(k in inner for k in
                                           ("task_id", "task_title", "progress", "offdl_result", "status")):
            return inner
        return d
    return cloud_gate.call(
        "quark", _quark_account_key(cookie), _do, kind="read", retries=1)


def _safe_list(cookie, fid, page_size=100):
    try:
        return list_dir(cookie, fid, page_size=page_size)["files"]
    except Exception:                                  # noqa: BLE001
        return []


def _result_entries(task_data):
    if not isinstance(task_data, dict):
        return []
    off = task_data.get("offdl_result") or {}
    if isinstance(off, dict):
        return off.get("list") or []
    if isinstance(off, list):
        return off
    return []


def _subtree_matches(cookie, fid, want_fids, want_names, visited, depth=0):
    if depth > 32 or not fid or fid in visited:
        return False
    visited.add(fid)
    for entry in _safe_list(cookie, fid):
        if entry["is_dir"]:
            if _subtree_matches(cookie, entry["fid"], want_fids, want_names, visited, depth + 1):
                return True
        else:
            if (entry["fid"] and entry["fid"] in want_fids) or (entry["name"] and entry["name"] in want_names):
                return True
    return False


def _discover_root(cookie, parent, task_data):
    result_files = _result_entries(task_data)
    want_fids = {str(x.get("fid")) for x in result_files if x.get("fid")}
    want_names = {str(x.get("file_name") or x.get("name")) for x in result_files
                  if (x.get("file_name") or x.get("name"))}
    if not want_fids and not want_names:
        return ""
    entries = _safe_list(cookie, parent)
    # 单文件资源的根可能直接是 parent 下的一个文件。
    for entry in entries:
        if entry["fid"] in want_fids:
            return entry["fid"]
    candidates = []
    for entry in entries:
        if not entry["is_dir"]:
            continue
        if _subtree_matches(cookie, entry["fid"], want_fids, want_names, set()):
            candidates.append(entry["fid"])
    if len(candidates) == 1:
        return candidates[0]
    return ""


def _walk_files(cookie, fid, prefix, out, visited, depth=0):
    if depth > 32:
        raise RuntimeError("夸克暂存目录层级过深")
    if not fid or fid in visited:
        return
    visited.add(fid)
    for entry in list_dir(cookie, fid)["files"]:
        if not entry["fid"]:
            continue
        rel = entry["name"] if not prefix else (prefix + "/" + entry["name"])
        if entry["is_dir"]:
            _walk_files(cookie, entry["fid"], rel, out, visited, depth + 1)
        else:
            out.append({"fid": entry["fid"], "name": entry["name"],
                        "size": entry.get("size", 0), "path": rel, "is_dir": False})


def resolve_files(cookie, dest, task_data=None):
    """从 submit 返回的目录信息递归收集任务暂存文件（不只依赖 offdl_result.list）。"""
    dest = dest or {}
    direct = []
    for x in _result_entries(task_data):
        fid = str(x.get("fid") or "").strip()
        if not fid:
            continue
        name = str(x.get("file_name") or x.get("name") or "")
        try:
            size = int(x.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        direct.append({"fid": fid, "name": name, "size": size,
                       "path": name, "is_dir": False})
    cfg_cid = str(dest.get("task_pdir_fid") or dest.get("cid") or dest.get("pdir_fid") or "").strip()
    submit_fid = str(dest.get("submit_fid") or dest.get("fid") or "").strip()
    submit_dir = str(dest.get("submit_dir_fid") or dest.get("dir_fid") or "").strip()
    root_id = submit_fid
    parent = ""
    if submit_fid:
        parent = submit_dir or cfg_cid
    elif submit_dir and submit_dir != cfg_cid:
        root_id = submit_dir
        parent = cfg_cid
    else:
        parent = cfg_cid or submit_dir
        root_id = _discover_root(cookie, parent, task_data) if parent else ""
    if not root_id:
        # 完成后 task_status 可能不再返回 result 文件列表；此时直接遍历任务目录
        # （task_pdir_fid 就是提交时创建的专用 Anifin-xxx 目录），避免文件存在却永远定位不到。
        if parent:
            entries = _safe_list(cookie, parent)
            if entries:
                root_id = parent
        if not root_id:
            return direct or []
    root_entry = None
    if parent:
        for entry in _safe_list(cookie, parent):
            if entry["fid"] == root_id:
                root_entry = entry
                break
    if root_entry is None:
        # 列表可能暂时不可见：若 root_id 本身能作为目录列出，则按目录遍历。
        children = _safe_list(cookie, root_id)
        if not children:
            return direct or []
        root_entry = {"fid": root_id, "name": "", "is_dir": True, "size": 0}
    if root_entry.get("is_dir"):
        out = []
        _walk_files(cookie, root_id, root_entry.get("name") or "", out, set())
        return out
    return [{"fid": root_id, "name": root_entry.get("name") or "",
             "size": root_entry.get("size", 0), "path": root_entry.get("name") or "",
             "is_dir": False}]


def is_video_name(name):
    base = os.path.basename(str(name or ""))
    return bool(base) and base == str(name or "") and base.lower().endswith(VIDEO_EXT)


def staged_videos(cookie, dest, task_data=None):
    files = resolve_files(cookie, dest, task_data)
    return [f for f in files if is_video_name(f.get("name", ""))]
