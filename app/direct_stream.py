"""可选 Jellyfin 直连。仅为已验证有播放权限的用户处理原始流请求。"""
import timing
import ipaddress
import os
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
import time
import uuid

import config as C
import jelly
import v115
import video_store
import meta_layout as ML

_RESOLVE_SLOTS = threading.BoundedSemaphore(8)
# Only verify that the upstream answers headers before redirecting. Waiting for
# the first body byte here makes the server pay upstream startup latency twice:
# once in the probe and again when the player follows the 302. Timeouts are
# treated as inconclusive so the player can connect directly.
_PROBE_TIMEOUT_SECONDS = 1.0


def _timeout_error(exc):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    return isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (TimeoutError, socket.timeout))


def _token(headers, query):
    auth = headers.get("Authorization", "")
    m = re.search(r'\bToken\s*=\s*"([^"]+)"', auth, re.I)
    return (m.group(1) if m else "") or headers.get("X-Emby-Token", "") or headers.get("X-MediaBrowser-Token", "") or (query.get("api_key") or [""])[0]


def _https_public(url):
    try:
        if not isinstance(url, str) or len(url) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in url):
            return False
        u = urllib.parse.urlsplit(url)
        if u.scheme != "https" or not u.hostname or u.username or u.password:
            return False
        host = u.hostname.lower()
        if host == "localhost" or host.endswith((".local", ".lzcapp", ".lzcx")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host
    except ValueError:
        return False


def _source_file(cfg, item_path):
    # 只读取应用共享卷内用户元数据目录中的 STRM。
    if not isinstance(item_path, str) or not item_path.startswith("/media/anif/"):
        return ""
    path = os.path.realpath("/data/" + item_path[len("/media/anif/"):])
    roots = [os.path.realpath(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT),
             os.path.realpath("/data/meta-view"),
             os.path.realpath("/data/quarter-library")]
    if not any(path.startswith(root + os.sep) for root in roots) or not path.lower().endswith(".strm"):
        return ""
    with open(path, encoding="utf-8") as f:
        value = f.read(8193).strip()
    return value if len(value) <= 8192 and "\n" not in value else ""


def _resolve(cfg, source, ua, force=False):
    u = urllib.parse.urlsplit(source)
    import playback_urls
    allowed = playback_urls.allowed_hosts(cfg)
    if u.netloc not in allowed or u.scheme not in ("http", "https") or u.query or u.fragment:
        return ""
    parts = u.path.split("/")
    if len(parts) < 4 or parts[1] != "v":
        return ""
    provider, fid = parts[2], parts[3]
    if not re.fullmatch(r"[A-Za-z0-9_~-]+", fid):
        return ""
    if provider == "115":
        if "~" in fid:
            mid, fid = fid.split("~", 1)
            cookies = video_store.cookies(cfg, mid)
        else:
            cookies = cfg["storage"]["115"].get("cookies") or ""
        if not cookies:
            return ""
        return v115.download_link(cookies, fid, ua, force=force)[0] or ""
    if provider == "quark":
        return video_store.quark_url(cfg, fid)[0] or ""
    return ""


def redirect_target(handler, cfg=None, trace=None):
    """返回可用直链或空串。任何鉴权、解析或直连失败均走原 Jellyfin 流程。"""
    if handler.command not in ("GET", "HEAD"):
        return ""
    route = urllib.parse.urlsplit(handler.path)
    match = re.fullmatch(r"(?:/jellyfin)?/Videos/([0-9a-fA-F]{32}|[0-9a-fA-F-]{36})/stream(?:\.[A-Za-z0-9]+)?", route.path, re.I)
    query = {k.lower(): v for k, v in urllib.parse.parse_qs(route.query).items()}
    if not match or (query.get("static") or [""])[0].lower() != "true":
        return ""
    request_started = time.monotonic()
    trace = trace or uuid.uuid4().hex[:12]
    total_started = time.perf_counter()
    try:
        if not cfg:
            cfg = timing.timed(trace, "config_load", C.load)
        return _redirect_target_valid(handler, cfg, match.group(1), query,
                                      request_started, trace)
    finally:
        timing.emit(trace, "direct_total", (time.perf_counter() - total_started) * 1000)


def _redirect_target_valid(handler, cfg, item_id, query, request_started, trace):
    deadline = request_started + timing.seconds("playback_direct_budget_seconds", cfg)
    if cfg.get("stream_mode") != "direct":
        return ""
    # 选择字幕、音轨或指定转码参数时交给 Jellyfin。
    if any(k in query for k in ("audiostreamindex", "subtitlestreamindex", "videocodec", "audiocodec", "maxstreamingbitrate", "transcodingcontainer")):
        return ""
    token = _token(handler.headers, query)
    if not token:
        return ""
    base = ((cfg.get("jellyfin") or {}).get("url") or "").rstrip("/")
    if not base:
        return ""
    try:
        # 使用请求者自己的令牌校验用户及媒体播放权限。
        _, user = timing.timed(trace, "jellyfin_user", lambda: jelly._req(
            base + "/Users/Me", token, timeout=max(0.05, deadline - time.monotonic())))
        uid = user.get("Id")
        policy = user.get("Policy") or {}
        if not uid or policy.get("IsDisabled") or policy.get("EnableMediaPlayback") is False:
            return ""
        _, info = timing.timed(trace, "playback_info", lambda: jelly._req(
            base + "/Items/" + item_id + "/PlaybackInfo?UserId=" + uid,
            token, method="POST", body={"UserId": uid, "IsPlayback": True},
            timeout=max(0.05, deadline - time.monotonic())))
        sources = (info or {}).get("MediaSources") or []
        selected = (query.get("mediasourceid") or [""])[0]
        if len(sources) != 1 or (selected and str(sources[0].get("Id", "")).lower() != selected.lower()):
            return ""
        if not any(s.get("SupportsDirectPlay") or s.get("SupportsDirectStream") for s in sources):
            return ""
        # PlaybackInfo often already includes the STRM source path. Reuse it
        # when safe and avoid a serial Jellyfin round trip; otherwise retain
        # the authoritative item lookup fallback.
        item_path = sources[0].get("Path")
        if not isinstance(item_path, str) or not item_path.lower().endswith(".strm"):
            _, item = timing.timed(trace, "item_path", lambda: jelly._req(
                base + "/Users/" + uid + "/Items/" + item_id + "?Fields=Path",
                token, timeout=max(0.05, deadline - time.monotonic())))
            item_path = (item or {}).get("Path")
        source = timing.timed(trace, "source_file", lambda: _source_file(cfg, item_path))
        ua = handler.headers.get("User-Agent") or ""
        if not source or not ua:
            return ""
        return _checked_url(cfg, source, ua, deadline=deadline, trace=trace)
    except Exception:
        return ""


def _checked_url(cfg, source, ua, deadline=None, trace=None):
    trace = trace or uuid.uuid4().hex[:12]
    if not ua:
        return ""
    deadline = deadline or (time.monotonic() + timing.seconds("playback_direct_budget_seconds", cfg))
    last = None
    for attempt in range(2):
        if deadline - time.monotonic() <= 0:
            return ""
        if not _RESOLVE_SLOTS.acquire(blocking=False):
            return ""
        try:
            resolved = []
            def _resolve_worker():
                try:
                    resolved.append(_resolve(cfg, source, ua, force=bool(attempt)))
                except Exception:
                    resolved.append("")
                finally:
                    _RESOLVE_SLOTS.release()
            worker = threading.Thread(target=_resolve_worker, name="direct-url-resolve", daemon=True)
            try:
                worker.start()
            except Exception:
                _RESOLVE_SLOTS.release()
                return ""
            timing.timed(trace, "resolve_url", lambda: worker.join(max(0, deadline - time.monotonic())))
            if worker.is_alive():
                return ""
            url = resolved[0] if resolved else ""
            if time.monotonic() >= deadline:
                return ""
            if not _https_public(url):
                return ""
            request = urllib.request.Request(url, headers={"User-Agent": ua, "Range": "bytes=0-0"})
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return ""
            probe_timeout = min(remaining, _PROBE_TIMEOUT_SECONDS)
            probe_started = time.perf_counter()
            try:
                with urllib.request.urlopen(request, timeout=probe_timeout) as response:
                    # Status/headers are enough to reject an expired link; do
                    # not wait for the body, which the player will fetch next.
                    probe_ok = response.status in (200, 206) and _https_public(response.geturl())
            except Exception as exc:
                timing.emit(trace, "url_probe",
                            (time.perf_counter() - probe_started) * 1000)
                if _timeout_error(exc):
                    # Inconclusive: hand the freshly resolved URL to the player
                    # instead of blocking the 302 on a slow upstream.
                    timing.emit(trace, "url_probe_optimistic", 0.0)
                    return url
                raise
            timing.emit(trace, "url_probe",
                        (time.perf_counter() - probe_started) * 1000)
            if probe_ok:
                return url
            return ""
        except Exception as exc:
            last = exc
            # an expired direct link should be resolved again once; the v115
            # cache is bypassed via force=True on attempt 1.
            if attempt == 0:
                try:
                    import v115
                    v115.clear_download_cache(fid="")
                except Exception:
                    pass
                continue
            break
    _ = last
    return ""


def signed_target(path, item_id, user_id, cfg, ua, trace=None):
    """Recheck the requesting user's permissions before issuing a cloud redirect."""
    trace = trace or uuid.uuid4().hex[:12]
    total_started = time.perf_counter()
    try:
        import playback_urls
        deadline = time.monotonic() + timing.seconds("playback_direct_budget_seconds", cfg)
        base = ((cfg.get("jellyfin") or {}).get("url") or "").rstrip("/")
        key = (cfg.get("jellyfin") or {}).get("api_key") or ""
        if not base or not key or not ua:
            return ""
        try:
            _, user = timing.timed(trace, "jellyfin_user", lambda: jelly._req(
                base + "/Users/" + user_id, key,
                timeout=max(0.05, deadline - time.monotonic())))
            policy = (user or {}).get("Policy") or {}
            if not user or policy.get("IsDisabled") or policy.get("EnableMediaPlayback") is False:
                return ""
            _, item = timing.timed(trace, "item_path", lambda: jelly._req(
                base + "/Users/" + user_id + "/Items/" + item_id + "?Fields=Path",
                key, timeout=max(0.05, deadline - time.monotonic())))
            source = timing.timed(trace, "source_file", lambda: _source_file(
                cfg, (item or {}).get("Path")))
            parsed = playback_urls.owned_url(source, cfg)
            if parsed and parsed.path.startswith("/v/placeholder/"):
                import placeholder
                p = placeholder.parse_path(parsed.path)
                if not p:
                    return ""
                info = timing.timed(trace, "status_lookup", lambda: placeholder.status_for(
                    cfg, p["work_id"], p["season"], p["episode"], p["movie"], trace=trace))
                source = (info or {}).get("real_url") or ""
                parsed = playback_urls.owned_url(source, cfg)
            if not parsed or parsed.path != path:
                return ""
            return _checked_url(cfg, source, ua, deadline=deadline, trace=trace)
        except Exception:
            return ""
    finally:
        timing.emit(trace, "direct_total", (time.perf_counter() - total_started) * 1000)


def send_redirect(handler, url):
    handler.send_response(302)
    handler.send_header("Location", url)
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Vary", "Authorization, User-Agent, X-Emby-Token")
    handler.send_header("Content-Length", "0")
    handler.end_headers()
