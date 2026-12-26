"""115 网盘：扫码登录 + 目录浏览 + 直链解析（供代理取流）"""
import timing
import re
import threading
import hashlib
import os
from functools import lru_cache
import base64, io, json, time, urllib.parse, urllib.request

# 115 已下架电脑端（windows/mac/linux 会提示「电脑端已下架」）
APPS = ["web", "android", "ios", "tv", "wechatmini", "alipaymini", "qandroid"]
QR_TOKEN = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"
QR_STATUS = "https://qrcodeapi.115.com/get/status/?uid={uid}&time={time}&sign={sign}"
QR_IMAGE = "https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode?uid={uid}"
QR_LOGIN = "https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 115Browser/27.0.0.1")


QR_UA = "115-netdisk-skill/1.0"


def _qr_ua(app):
    """115 会按请求 UA 识别扫码设备。

    本地技能 115-netdisk 已实测：token/二维码/status/换 cookie 全部用同一个
    自定义 UA（不是 115Browser Windows，也不是带 Mac OS X 的 iPhone UA），
    再配合 URL 里的 app 才是正确的设备类型；否则会显示
    「115浏览器Windows版」/「网页端」/「Mac网页端」。
    """
    return QR_UA


def _get(url, retries=3, timeout=None, ua=None):
    last = None
    headers = {"User-Agent": ua or UA, "Referer": "https://115.com/"}
    for i in range(retries):
        try:
            rq = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()
        except Exception as e:                      # noqa: BLE001
            last = e
            time.sleep(1 + i)
    raise last


def _post_form(url, data, timeout=None, ua=None):
    body = urllib.parse.urlencode(data).encode()
    rq = urllib.request.Request(url, data=body, headers={
        "User-Agent": ua or UA, "Referer": "https://115.com/",
        "Content-Type": "application/x-www-form-urlencoded"})
    return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()


def qr_start(app="web", legacy=False):
    """申请二维码，返回 uid/time/sign 与 PNG(base64)。

    参考 OpenList/Gist 的流程：
    - 获取二维码 token 固定走网页端 `api/1.0/web/1.0/token/`
    - 二维码图片固定走 `api/1.0/mac/1.0/qrcode`
    - 用户扫码确认后，才按界面所选客户端 `app` 调 login/qrcode 交换 Cookie

    legacy=True 保留按所选 app 取 token/二维码图片的旧流程，供对照测试。
    """
    if app not in APPS:
        raise ValueError("不支持的 115 登录客户端")
    ua = _qr_ua(app)
    token_app = app if legacy else "web"
    image_app = app if legacy else "mac"
    d = json.loads(_get(QR_TOKEN.format(app=token_app), ua=ua).decode())
    data = d.get("data") or {}
    if not all(data.get(k) for k in ("uid", "time", "sign")):
        raise ValueError("115 未返回有效二维码信息")
    uid, ts, sign = str(data.get("uid")), str(data.get("time")), str(data.get("sign"))
    png = _get(QR_IMAGE.format(app=image_app, uid=uid), timeout=timing.seconds("cloud_seconds"), ua=ua)
    return {"uid": uid, "time": ts, "sign": sign, "app": app, "legacy": bool(legacy),
            "qr_png": "data:image/png;base64," + base64.b64encode(png).decode()}


# ssoent（Cookie UID 中间段）到客户端标识的映射，来自 p115client.const
SSOENT_APPS = {
    "A1": "web", "D1": "ios", "D2": "bios", "D3": "115ios",
    "F1": "android", "F2": "bandroid", "F3": "115android",
    "H1": "ipad", "H2": "bipad", "H3": "115ipad",
    "I1": "tv", "I2": "apple_tv",
    "M1": "qandroid", "N1": "qios", "O1": "qipad",
    "P1": "os_windows", "P2": "os_mac", "P3": "os_linux",
    "R1": "wechatmini", "R2": "alipaymini", "S1": "harmony",
}
APP_SSOENT = {
    "web": "A1", "desktop": "A1", "ios": "D1", "bios": "D2", "115ios": "D3",
    "android": "F1", "bandroid": "F2", "115android": "F3",
    "ipad": "H1", "bipad": "H2", "115ipad": "H3", "tv": "I1", "apple_tv": "I2",
    "qandroid": "M1", "qios": "N1", "qipad": "O1",
    "os_windows": "P1", "os_mac": "P2", "os_linux": "P3",
    "wechatmini": "R1", "alipaymini": "R2", "harmony": "S1",
}
APP_LABELS = {
    "web": "115生活_网页端", "desktop": "115浏览器",
    "ios": "115生活_苹果端", "115ios": "115_苹果端",
    "android": "115生活_安卓端", "115android": "115_安卓端",
    "ipad": "115生活_苹果平板端", "115ipad": "115_苹果平板端",
    "tv": "115生活_安卓电视端", "apple_tv": "115生活_苹果电视端",
    "qandroid": "115管理_安卓端", "qios": "115管理_苹果端", "qipad": "115管理_苹果平板端",
    "os_windows": "115生活_Windows端", "os_mac": "115生活_macOS端", "os_linux": "115生活_Linux端",
    "wechatmini": "115生活_微信小程序端", "alipaymini": "115生活_支付宝小程序",
    "harmony": "115_鸿蒙端",
}


def client_from_cookies(cookies):
    """解析 Cookie 中 UID 的 ssoent 段，返回实际登录客户端类型。"""
    m = re.search(r"(?:^|;\s*)UID=([^;]+)", str(cookies or ""))
    ssoent = ""
    if m:
        parts = m.group(1).split("_")
        if len(parts) >= 2:
            ssoent = parts[1].strip()
    app = SSOENT_APPS.get(ssoent, "")
    label = APP_LABELS.get(app) or (("未知客户端(%s)" % ssoent) if ssoent else "未知客户端")
    return {"ssoent": ssoent, "app": app, "label": label}


def qr_poll(uid, ts, sign, app="web", legacy=False):
    """返回 {state:0待扫/1已扫待确认/2成功/-1结束, cookies?, client?}"""
    if app not in APPS:
        raise ValueError("不支持的 115 登录客户端")
    ua = _qr_ua(app)
    # 115 的 /get/status/ 是长轮询（服务端 hold ~30s），超时必须给足
    d = json.loads(_get(QR_STATUS.format(uid=uid, time=ts, sign=sign), retries=2,
                        timeout=timing.seconds("qr_poll_seconds"), ua=ua).decode())
    code = d.get("code", 0)
    data = d.get("data") or {}
    if code in (40199002,):
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if code:
        return {"state": -1, "msg": str(d.get("message") or ("二维码状态异常 code=%s" % code))}
    if not data:
        return {"state": 0}
    status = data.get("status")
    if status in (-1, "-1"):
        return {"state": -1, "msg": "二维码已过期，请刷新"}
    if status in (-2, "-2"):
        return {"state": -1, "msg": "二维码已取消，请刷新"}
    if status == 2:
        # 确认后严格按用户所选客户端交换 Cookie（登录端由所选 app 绑定）。
        try:
            raw2 = _post_form(QR_LOGIN.format(app=app), {"app": app, "account": uid}, ua=ua)
            r2 = json.loads(raw2.decode())
            cookie = ((r2.get("data") or {}).get("cookie")) or {}
        except Exception as e:                  # noqa: BLE001
            return {"state": 0, "msg": f"换取所选客户端登录状态失败: {str(e)[:80]}"}
        pairs = [f"{k}={cookie[k]}" for k in ("UID", "CID", "SEID", "KID") if cookie.get(k)]
        if not pairs:
            return {"state": 0, "msg": "已确认但没拿到 cookie，请重试"}
        cookiestr = "; ".join(pairs)
        client = client_from_cookies(cookiestr)
        expected = SSOENT_APPS.get(APP_SSOENT.get(app, ""), "")
        return {"state": 2, "cookies": cookiestr, "client": client,
                "requested_app": app,
                "matched": bool(client.get("app") and client.get("app") == expected)}
    if status == 1:
        return {"state": 1}
    if status in (0, "0"):
        return {"state": 0}
    return {"state": -1, "msg": "二维码状态异常：%s" % str(status)}


def account_id(cookies):
    match = re.search(r"(?:^|;\s*)UID=(\d+)", cookies)
    return match[1] if match else cookies


@lru_cache(maxsize=1)
def _client_class():
    from p115client import P115Client

    class Timed115Client(P115Client):
        def request(self, *args, **kwargs):
            if "timeout" not in kwargs:
                kwargs["timeout"] = timing.seconds("cloud_seconds")
            return super().request(*args, **kwargs)

    return Timed115Client


def client(cookies: str):
    return _client_class()(cookies)


DL_UA = "curl/8.5.0"   # ⚠️ 直链带 f=1：取流 UA 必须与请求直链时一致

# 直链短缓存 + 同 key 并发合并 + 账号级并发/限流冷却。
# 直链本身有有效期；缓存太短会放大解析请求，太长会让播放器拿到过期链接。
_DL_CACHE = {}
_DL_LOCKS = {}
_DL_GUARD = threading.Lock()
_DL_COOLDOWN = {}
_DL_SEMAPHORES = {}
_DL_CACHE_TTL = float(os.environ.get("ANIFIN_V115_LINK_TTL", "120"))
_DL_COOLDOWN_MAX = float(os.environ.get("ANIFIN_V115_COOLDOWN_MAX", "30"))
_DL_MAX_CONCURRENCY = int(os.environ.get("ANIFIN_V115_MAX_CONCURRENCY", "4"))


def _account_key(cookies: str) -> str:
    raw = str(cookies or "").encode("utf-8", "ignore")
    return hashlib.sha1(raw).hexdigest()[:16]


def _is_rate_limit(exc) -> bool:
    text = str(exc)
    low = text.lower()
    # 115 的报错里会带 sha1/fid/文件名，不能直接在整个字符串里找 405/429：
    # 例如 sha1 "3AE42988..." 会误命中 429，把「文件过大」误判成限流冷却。
    if "filetoobig" in low or "50028" in low or "文件大小超出限制" in text:
        return False
    if any(x in low for x in ("190044", "限流", "频繁", "too many", "rate limit")):
        return True
    return bool(re.search(r"(?<![0-9a-f])(?:405|429)(?![0-9a-f])", low))


def clear_download_cache(cookies: str = "", fid: str = "") -> None:
    """Force a fresh resolve; called after an expired CDN link fails validation."""
    with _DL_GUARD:
        if not cookies and not fid:
            _DL_CACHE.clear()
            return
        ak = _account_key(cookies)
        for key in list(_DL_CACHE):
            if (not cookies or key[0] == ak) and (not fid or key[1] == str(fid)):
                _DL_CACHE.pop(key, None)


def _cooldown_remaining(ak: str) -> float:
    until, step = _DL_COOLDOWN.get(ak, (0.0, 0.0))
    return max(0.0, until - time.time())


def _mark_rate_limit(ak: str) -> float:
    until, step = _DL_COOLDOWN.get(ak, (0.0, 0.0))
    step = max(5.0, min(step * 2 or 5.0, _DL_COOLDOWN_MAX))
    _DL_COOLDOWN[ak] = (time.time() + step, step)
    return step


def _clear_cooldown(ak: str) -> None:
    _DL_COOLDOWN.pop(ak, None)


def _semaphore(ak: str):
    with _DL_GUARD:
        sem = _DL_SEMAPHORES.get(ak)
        if sem is None:
            sem = threading.BoundedSemaphore(max(1, _DL_MAX_CONCURRENCY))
            _DL_SEMAPHORES[ak] = sem
        return sem


def download_link(cookies: str, fid: str, ua: str = DL_UA, force: bool = False):
    """Keep the per-link headers supplied by 115 together with the URL.

    Concurrent requests for the same account/file/UA share one resolve
    (singleflight), results are cached briefly, and an account-level semaphore
    + rate-limit cooldown prevents one player from exhausting the 115 quota.
    """
    fid = str(fid)
    ak = _account_key(cookies)
    key = (ak, fid, ua)
    now = time.time()
    if not force:
        with _DL_GUARD:
            hit = _DL_CACHE.get(key)
            if hit and hit[0] > now:
                return hit[1]
    with _DL_GUARD:
        lock = _DL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DL_LOCKS[key] = lock
    with lock:
        now = time.time()
        if not force:
            with _DL_GUARD:
                hit = _DL_CACHE.get(key)
                if hit and hit[0] > now:
                    return hit[1]
        remaining = _cooldown_remaining(ak)
        if remaining > 0:
            raise RuntimeError("115 账号限流冷却中，请 %.0f 秒后重试" % remaining)
        sem = _semaphore(ak)
        if not sem.acquire(timeout=10):
            raise RuntimeError("115 账号并发已达上限，请稍后重试")
        try:
            last_err = None
            for app in ("web", "open", "android"):
                for attempt in range(2):
                    try:
                        c = client(cookies)
                        link = (c.download_url_open(fid, user_agent=ua) if app == "open"
                                else c.download_url(fid, app=app, user_agent=ua))
                        url = str(link) if isinstance(link, str) else link.get("url")
                        if url:
                            headers = link["headers"] if type(link) is not str else {}
                            out = (url, {k.lower(): v for k, v in headers.items()
                                         if k.lower() in ("cookie", "user-agent", "referer")})
                            with _DL_GUARD:
                                _DL_CACHE[key] = (time.time() + _DL_CACHE_TTL, out)
                            _clear_cooldown(ak)
                            return out
                    except Exception as exc:      # noqa: BLE001
                        last_err = exc
                        if "文件上传不完整" in str(exc):
                            # A directory pickcode or an unfinished upload
                            # cannot be fixed by switching client variants.
                            raise RuntimeError("115 文件上传不完整") from exc
                        if _is_rate_limit(exc):
                            step = _mark_rate_limit(ak)
                            time.sleep(min(step, 3.0))
                            if attempt == 0:
                                continue
                        break
                # don't hammer other app variants after a rate-limit hit
                if _cooldown_remaining(ak) > 0:
                    break
            msg = str(last_err or "")
            if _is_rate_limit(last_err):
                raise RuntimeError("115 请求限流，已进入冷却：" + msg[:120])
            raise RuntimeError("115 无法解析下载链接，请检查文件和登录状态" + (("：" + msg[:120]) if msg else ""))
        finally:
            sem.release()


def download_url(cookies: str, fid: str, ua: str = DL_UA) -> str:
    return download_link(cookies, fid, ua)[0]


def list_dir(cookies: str, cid: str = "0"):
    """列出目录；115 突发限流返回 405 时退避重试，避免任务卡在完成阶段。"""
    out, off = [], 0
    while True:
        last_err = None
        r = None
        for attempt in range(5):
            try:
                c = client(cookies)
                r = c.fs_files({"cid": str(cid), "limit": 1150, "offset": off, "show_dir": 1})
                last_err = None
                break
            except Exception as exc:          # noqa: BLE001
                last_err = exc
                msg = str(exc)
                if "405" not in msg and "429" not in msg and "Method Not Allowed" not in msg:
                    raise
                time.sleep(1.2 * (attempt + 1))
        if last_err is not None:
            raise last_err
        data = (r or {}).get("data") or []
        out += data
        if len(data) < 1150:
            break
        off += 1150
    return out


def account(cookies: str):
    try:
        c = client(cookies)
        r = c.user_info() or {}
        return {"ok": True, "name": r.get("data", {}).get("name") or r.get("name") or "已登录"}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
