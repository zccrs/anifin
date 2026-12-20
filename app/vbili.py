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
