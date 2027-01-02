"""Signed public URLs for Anifin streams returned through Jellyfin."""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import uuid

import config as C
import timing

PREFIX = "/v/signed/"
_PLACEHOLDER_SUBTITLE_LOCK = threading.RLock()
_PLACEHOLDER_SUBTITLE_SOURCES = {}
PLACEHOLDER_HLS_BITRATE = 1_500_000


def allowed_hosts(cfg=None):
    """Hosts considered owned by this Anifin instance (derived, not hardcoded)."""
    hosts = {"127.0.0.1:8787", "localhost:8787", "[::1]:8787"}
    svc = str(os.environ.get("LAZYCAT_APP_SERVICE_NAME") or "").strip()
    app_id = str(os.environ.get("LAZYCAT_APP_ID") or "").strip()
    if svc:
        hosts.add(svc + ":8787")
        if app_id:
            hosts.add(f"{svc}.{app_id}.lzcapp:8787")
            short = app_id.rsplit(".", 1)[-1]
            if short:
                hosts.add(f"{short}.{app_id}.lzcapp:8787")
    cfg = cfg if cfg is not None else C.load()
    pb = C.public_base(cfg)
    if pb:
        hosts.add(urllib.parse.urlsplit(pb).netloc.lower())
    um = C.user_meta_host(cfg)
    if um:
        hosts.add(urllib.parse.urlsplit(um).netloc.lower())
    return hosts
_PATH = re.compile(r"^/v/(?:placeholder/[0-9a-fA-F]{6,24}/(?:(?:S\d+E\d+|movie)(?:\.mp4)?|(?:S\d+E\d+|movie)/hls/(?:video\.m3u8|ts\.m3u8|fmp4\.m3u8|subs\.m3u8|(?:ph|real)/(?:init\.mp4|\d+\.(?:ts|m4s|vtt))|sub/\d+\.vtt))|(?:115|quark)/[A-Za-z0-9_~-]+/[^/?#]+|local/[A-Za-z0-9_~-]+(?:/[^/?#]+)?|test302/(?:stream|target\.mp4))$")


def valid_path(path):
    if not isinstance(path, str) or len(path) > 2048 or not _PATH.fullmatch(path):
        return False
    decoded = urllib.parse.unquote(path)
    return not any(ord(c) < 32 or ord(c) == 127 for c in decoded) and "\\" not in decoded and ".." not in decoded and decoded.count("/") == path.count("/")


def _key(cfg):
    return str((cfg.get("jellyfin") or {}).get("api_key") or "").encode()


def origin(headers, cfg):
    """Requester origin (Host + proxy scheme); if unavailable, fall back to settings host."""
    configured = urllib.parse.urlsplit(str(cfg.get("public_base") or ""))
    fallback_base = C.user_meta_host(cfg) or str(cfg.get("public_base") or "")
    fallback = urllib.parse.urlsplit(fallback_base) if fallback_base else urllib.parse.SplitResult("", "", "", "", "")
    host = (headers.get("Host") or "").strip()
    if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?", host):
        if not fallback.netloc:
            return ""
        host = fallback.netloc
        scheme = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if scheme not in ("http", "https"):
            scheme = fallback.scheme if fallback.scheme in ("http", "https") else (
                configured.scheme if configured.scheme in ("http", "https") else "https")
        return scheme + "://" + host
    # Reverse proxies / multiple domains: prefer the scheme sent by the requester's
    # proxy, then platform domain, then configured public_base scheme.
    scheme = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if scheme not in ("http", "https"):
        if (lambda h: bool(os.environ.get("LAZYCAT_BOX_DOMAIN")) and (h == str(os.environ.get("LAZYCAT_BOX_DOMAIN")).lower() or h.endswith("." + str(os.environ.get("LAZYCAT_BOX_DOMAIN")).lower())))(host.lower().split(":")[0]):
            scheme = "https"
        elif host.lower() == configured.netloc.lower() and configured.scheme in ("http", "https"):
            scheme = configured.scheme
        else:
            scheme = configured.scheme if configured.scheme in ("http", "https") else "https"
    return scheme + "://" + host


def owned_url(value, cfg):
    try:
        u = urllib.parse.urlsplit(value)
        netloc = u.netloc.lower()
        allowed = allowed_hosts(cfg)
        # 内置元数据的占位 .strm 可能仍带着旧懒猫服务域名；路径是我们自己的 /v/... 即可在代理层重写，不需要启动时批量改文件。
        legacy = netloc.endswith(".lzcapp:8787")
        # 占位 /v/placeholder/... 是元数据里的中立占位地址，不绑定任何实例域名。
        placeholder = u.path.startswith("/v/placeholder/")
        return u if u.scheme in ("http", "https") and (netloc in allowed or legacy or placeholder) and not u.query and not u.fragment and valid_path(u.path) else None
    except (ValueError, TypeError):
        return None


def _signature(key, payload):
    return hmac.new(key, b"anifin-playback-v1:" + payload.encode(), hashlib.sha256).hexdigest()


def signed_url(path, base, cfg, now=None, item_id="", user_id=""):
    key = _key(cfg)
    if not key or not base or not valid_path(path):
        return ""
    expires = int(time.time() if now is None else now) + 86400
    claims = [expires, path]
    if re.fullmatch(r"[0-9a-fA-F-]{32,36}", item_id or "") and re.fullmatch(r"[0-9a-fA-F-]{32,36}", user_id or ""):
        claims.extend([item_id, user_id])
    payload = base64.urlsafe_b64encode(json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode()).decode().rstrip("=")
    return base.rstrip("/") + PREFIX + payload + "." + _signature(key, payload)


def claims(token, cfg, now=None):
    key = _key(cfg)
    if not key or len(token) > 4096:
        return []
    try:
        payload, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(_signature(key, payload), sig):
            return []
        values = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(values, list) or len(values) not in (2, 4):
            return []
        expires, path = values[:2]
        if int(expires) < int(time.time() if now is None else now) or not valid_path(path):
            return []
        return values
    except (ValueError, TypeError, UnicodeError):
        return []


def _is_placeholder_source(source):
    if not isinstance(source, dict):
        return False
    try:
        path = urllib.parse.urlsplit(str(source.get("Path") or "")).path
    except ValueError:
        return False
    return bool(re.fullmatch(
        r"/v/placeholder/[0-9a-fA-F]{6,24}/(?:S\d+E\d+|movie)(?:\.mp4)?", path))


def _source_storage_identity(value, cfg):
    """Return the Anifin storage identity behind a stream URL.

    The user and quarter FUSE libraries can expose the same STRM under two
    different virtual paths. Keep the first Jellyfin MediaSource when both
    paths resolve to the same mounted file, while leaving separate files in
    the same episode available as genuine versions.
    """
    u = owned_url(value, cfg) if isinstance(value, str) else None
    if not u:
        return None
    parts = u.path.split("/")
    if len(parts) < 5 or parts[1] != "v":
        return None
    provider = parts[2]
    if provider not in ("115", "quark"):
        return None
    mounted_file = parts[3]
    if "~" in mounted_file:
        mount_id, file_id = mounted_file.split("~", 1)
        if mount_id and file_id:
            return provider, mount_id, file_id
    return provider, mounted_file


def _media_source_storage_identity(source, cfg):
    if not isinstance(source, dict):
        return None
    value = source.get("Path")
    identity = _source_storage_identity(value, cfg)
    if identity:
        return identity
    # Jellyfin can report a STRM's filesystem path instead of its target URL.
    # Read only STRMs under Anifin's configured metadata/library roots using
    # the same path validation as direct playback.
    if not isinstance(value, str) or not value.lower().endswith(".strm"):
        return None
    try:
        import direct_stream
        target = direct_stream._source_file(cfg, value)
    except (OSError, ValueError, TypeError):
        return None
    return _source_storage_identity(target, cfg)


def _dedupe_media_sources(data, cfg):
    sources = data.get("MediaSources")
    if not isinstance(sources, list):
        return False
    kept = []
    seen = set()
    changed = False
    for source in sources:
        identity = _media_source_storage_identity(source, cfg)
        if identity is not None and identity in seen:
            changed = True
            continue
        if identity is not None:
            seen.add(identity)
        kept.append(source)
    if changed:
        data["MediaSources"] = kept
    return changed


def _profile_tokens(value):
    return {part.strip().lower() for part in str(value or "").split(",") if part.strip()}


def _profile_supports(value, candidate):
    raw = str(value or "").strip()
    if not raw:
        return True
    denied = raw.startswith("-")
    tokens = _profile_tokens(raw[1:] if denied else raw)
    matches = candidate.lower() in tokens
    return not matches if denied else matches


def _condition_matches(condition, values):
    """Evaluate a DeviceProfile condition against the emitted HLS streams."""
    if not isinstance(condition, dict):
        return True
    prop = str(condition.get("Property") or "").lower()
    current = values.get(prop)
    required = condition.get("IsRequired", True) is not False
    if current is None or current == "":
        return not required
    expected = condition.get("Value")
    op = str(condition.get("Condition") or "Equals").lower()
    if op == "equalsany":
        expected_values = [part.strip() for part in str(expected or "").split("|")]
        if isinstance(current, str):
            return any(current.casefold() == item.casefold() for item in expected_values)
        try:
            return any(float(current) == float(item) for item in expected_values)
        except (TypeError, ValueError):
            return False
    if isinstance(current, str):
        if op == "equals":
            return current.casefold() == str(expected or "").casefold()
        if op == "notequals":
            return current.casefold() != str(expected or "").casefold()
        return False
    try:
        actual = float(current)
        target = float(expected)
    except (TypeError, ValueError):
        return False
    return {
        "equals": lambda: actual == target,
        "notequals": lambda: actual != target,
        "lessthanequal": lambda: actual <= target,
        "greaterthanequal": lambda: actual >= target,
    }.get(op, lambda: False)()


def _conditions_match(conditions, values):
    return all(_condition_matches(condition, values) for condition in conditions or [])


def _profile_placeholder_hls_container(device_profile, stream_values=None):
    """Return a container label when the profile accepts our H.264/AAC HLS.

    The profile fields follow Jellyfin's DeviceProfile matching model. Codec
    and container profiles further constrain a direct-play profile; HLS
    transcoding profiles advertise acceptable HLS output formats/codecs.
    """
    if not isinstance(device_profile, dict):
        return ""
    values = stream_values or {}

    def codecs_match(profile):
        return (_profile_supports(profile.get("VideoCodec"), "h264")
                and _profile_supports(profile.get("AudioCodec"), "aac"))

    def condition_profiles_match(container):
        # Jellyfin applies all matching container profile conditions and codec
        # profile conditions whose ApplyConditions match.
        for profile in device_profile.get("ContainerProfiles") or []:
            if not isinstance(profile, dict) or str(profile.get("Type") or "").strip().lower() != "video":
                continue
            if not _profile_supports(profile.get("Container"), container):
                continue
            if not _conditions_match(profile.get("Conditions"), values):
                return False
        for profile in device_profile.get("CodecProfiles") or []:
            if not isinstance(profile, dict):
                continue
            kind = str(profile.get("Type") or "").strip().lower()
            codec = profile.get("Codec")
            if not _profile_supports(profile.get("Container"), container):
                continue
            applies = ((kind == "video" and _profile_supports(codec, "h264"))
                       or (kind == "audio" and _profile_supports(codec, "aac"))
                       or (kind == "videoaudio" and (_profile_supports(codec, "h264")
                                                       or _profile_supports(codec, "aac"))))
            if applies and _conditions_match(profile.get("ApplyConditions"), values):
                if not _conditions_match(profile.get("Conditions"), values):
                    return False
        return True

    for profile in device_profile.get("DirectPlayProfiles") or []:
        if not isinstance(profile, dict) or str(profile.get("Type") or "").strip().lower() != "video":
            continue
        if not (_profile_supports(profile.get("Container"), "hls")
                or _profile_supports(profile.get("Container"), "m3u8")):
            continue
        container = "hls" if _profile_supports(profile.get("Container"), "hls") else "m3u8"
        if codecs_match(profile) and condition_profiles_match(container):
            return container

    for profile in device_profile.get("TranscodingProfiles") or []:
        if not isinstance(profile, dict) or str(profile.get("Type") or "").strip().lower() != "video":
            continue
        containers = _profile_tokens(profile.get("Container"))
        if (str(profile.get("Protocol") or "").strip().lower() == "hls"
                and (not containers or "ts" in containers) and codecs_match(profile)
                and condition_profiles_match("m3u8")):
            return "m3u8"
    return ""


def _subtitle_source_key(item_id, media_source_id, stream_index):
    item = re.sub(r"[^0-9a-f]", "", str(item_id or "").lower())
    source = str(media_source_id or "").strip().lower()
    try:
        index = int(stream_index)
    except (TypeError, ValueError):
        return ""
    return "%s|%s|%d" % (item, source, index) if item and source else ""


def _register_placeholder_subtitle(item_id, source_id, stream_index, placeholder_path):
    key = _subtitle_source_key(item_id, source_id, stream_index)
    path = urllib.parse.urlsplit(str(placeholder_path or "")).path
    if not key or not _is_placeholder_source({"Path": path}):
        return
    now = time.time()
    with _PLACEHOLDER_SUBTITLE_LOCK:
        _PLACEHOLDER_SUBTITLE_SOURCES[key] = (path, now + 4 * 3600)
        if len(_PLACEHOLDER_SUBTITLE_SOURCES) > 4096:
            for old_key, (_path, expiry) in list(_PLACEHOLDER_SUBTITLE_SOURCES.items()):
                if expiry <= now:
                    _PLACEHOLDER_SUBTITLE_SOURCES.pop(old_key, None)
            while len(_PLACEHOLDER_SUBTITLE_SOURCES) > 4096:
                _PLACEHOLDER_SUBTITLE_SOURCES.pop(next(iter(_PLACEHOLDER_SUBTITLE_SOURCES)))


def normalize_playback_info(data, cfg, device_profile=None, item_id=""):
    """Normalize Anifin duplicate views and zero-stream placeholder sources.

    Jellyfin 12.4 probes remote .strm sources while building PlaybackInfo. If
    that probe returns no streams, provide the format emitted by our HLS
    placeholder encoder. When an actual alternate already has video metadata,
    remove placeholder alternatives from this response so clients cannot pick
    the zero-stream source instead. Duplicate user/quarter projections of one
    mounted file are also collapsed by storage identity; distinct file IDs
    remain selectable as separate versions.
    """
    if not isinstance(data, dict):
        return False
    sources = data.get("MediaSources")
    if not isinstance(sources, list):
        return False
    changed = _dedupe_media_sources(data, cfg)
    sources = data.get("MediaSources")
    placeholders = [s for s in sources if _is_placeholder_source(s)]
    if not placeholders:
        return changed

    def has_video(source):
        streams = source.get("MediaStreams")
        return isinstance(streams, list) and any(
            isinstance(stream, dict)
            and str(stream.get("Type") or "").lower() == "video"
            and bool(stream.get("Codec"))
            for stream in streams)

    if any(not _is_placeholder_source(source) and has_video(source)
           and (source.get("SupportsDirectPlay")
                or source.get("SupportsDirectStream")
                or source.get("SupportsTranscoding"))
           for source in sources if isinstance(source, dict)):
        kept = [source for source in sources if not _is_placeholder_source(source)]
        if len(kept) != len(sources):
            data["MediaSources"] = kept
            return True

    import placeholder
    width, height = placeholder._hls_dimensions(cfg)
    level = placeholder._hls_h264_level(width, height)

    has_device_profile = isinstance(device_profile, dict)
    for source in placeholders:
        real_info = placeholder.hls_current_stream_info(source.get("Path"))
        profile = str(real_info.get("profile")
                      or placeholder._hls_placeholder_profile(cfg))
        stream_level = int(real_info.get("level") or level)
        stream_width = int(real_info.get("width") or width)
        stream_height = int(real_info.get("height") or height)
        frame_rate = float(real_info.get("frame_rate") or 24.0)
        pixel_format = str(real_info.get("pixel_format") or "yuv420p")
        audio_count = int(real_info.get("audio_streams") or 0) if real_info else 1
        stream_values = {
            "videoprofile": profile,
            "videolevel": stream_level,
            "width": stream_width,
            "height": stream_height,
            "videoframerate": frame_rate,
            "videobitrate": PLACEHOLDER_HLS_BITRATE,
            "videobitdepth": 8 if "10" not in pixel_format else 10,
            "isavc": True,
            "isinterlaced": False,
            "isanamorphic": False,
            "numstreams": 1 + bool(audio_count),
            "numvideostreams": 1,
            "numaudiostreams": audio_count,
            "audioprofile": "LC",
            "audiochannels": 2,
            "audiosamplerate": 48000,
            "audiobitrate": 64000,
            "audiobitdepth": 16,
        }
        hls_container = _profile_placeholder_hls_container(device_profile, stream_values)
        max_bitrate = device_profile.get("MaxStreamingBitrate") if has_device_profile else None
        try:
            max_bitrate = int(max_bitrate) if max_bitrate is not None else None
        except (TypeError, ValueError):
            max_bitrate = None
        if max_bitrate and max_bitrate < PLACEHOLDER_HLS_BITRATE:
            hls_container = ""
        streams = source.get("MediaStreams")
        if not isinstance(streams, list):
            streams = []
            source["MediaStreams"] = streams
            changed = True
        kinds = {str(s.get("Type") or "").lower()
                 for s in streams if isinstance(s, dict)}
        if "video" not in kinds:
            streams.append({
                "Index": 0, "Type": "Video", "Codec": "h264",
                "Profile": profile, "Level": stream_level,
                "Width": stream_width, "Height": stream_height,
                "AverageFrameRate": frame_rate, "RealFrameRate": frame_rate,
                "BitRate": PLACEHOLDER_HLS_BITRATE, "PixelFormat": pixel_format,
                "IsDefault": True, "IsExternal": False,
            })
            changed = True
        if audio_count and "audio" not in kinds:
            streams.append({
                "Index": 1, "Type": "Audio", "Codec": "aac",
                "Profile": "LC", "Channels": 2, "SampleRate": 48000,
                "ChannelLayout": "stereo", "BitRate": 64000,
                "IsDefault": True, "IsExternal": False,
            })
            changed = True
        if (cfg.get("placeholder_hls_subtitles", True)
                and not cfg.get("placeholder_legacy_text_video", False)
                and not real_info
                and "subtitle" not in kinds):
            next_index = max((int(s.get("Index", -1)) for s in streams
                              if isinstance(s, dict)
                              and str(s.get("Index", "")).lstrip("-").isdigit()),
                             default=-1) + 1
            stream_path = str(source.get("Path") or "").split("?", 1)[0].rstrip("/")
            streams.append({
                "Index": next_index, "Type": "Subtitle", "Codec": "webvtt",
                "Language": "zh-Hans", "Title": "播放状态",
                "DisplayTitle": "播放状态", "IsDefault": True,
                "IsForced": False, "IsExternal": True,
                "IsTextSubtitleStream": True, "SupportsExternalStream": True,
                "DeliveryMethod": "Hls",
                # Sign this relative Anifin URL with the request host below;
                # never expose the container-only internal .lzcapp host.
                "DeliveryUrl": stream_path + "/hls/subs.m3u8",
            })
            _register_placeholder_subtitle(
                item_id, source.get("Id"), next_index, source.get("Path"))
            changed = True
        wanted_container = hls_container or "m3u8"
        if str(source.get("Container") or "").lower() != wanted_container:
            source["Container"] = wanted_container
            changed = True
        # Preserve the server's prior decisions when no profile was sent.
        # If a profile was sent, don't retain stale STRM capabilities when it
        # cannot play the generated HLS/H.264/AAC stream.
        if has_device_profile:
            supported = bool(hls_container)
            for key in ("SupportsDirectPlay", "SupportsDirectStream"):
                wanted = supported if supported else False
                if source.get(key) is not wanted:
                    source[key] = wanted
                    changed = True
    return changed


def _placeholder_subtitle_entry(item_id, media_source_id, stream_index):
    key = _subtitle_source_key(item_id, media_source_id, stream_index)
    if not key:
        return None
    now = time.time()
    with _PLACEHOLDER_SUBTITLE_LOCK:
        entry = _PLACEHOLDER_SUBTITLE_SOURCES.get(key)
        if entry and entry[1] <= now:
            _PLACEHOLDER_SUBTITLE_SOURCES.pop(key, None)
            entry = None
    return entry


def placeholder_subtitle_registered(item_id, media_source_id, stream_index):
    """True when this item source advertises an Anifin status subtitle route."""
    return _placeholder_subtitle_entry(item_id, media_source_id, stream_index) is not None


def serve_placeholder_subtitle(handler, item_id, media_source_id, stream_index):
    """Serve the external WebVTT route used by Jellyfin clients such as SenPlayer.

    The caller must authenticate the Jellyfin request before calling this.
    """
    entry = _placeholder_subtitle_entry(item_id, media_source_id, stream_index)
    if not entry:
        return False
    import placeholder
    parsed = placeholder.parse_path(entry[0])
    session = ((placeholder._hls_session(parsed)
                or placeholder._hls_session(parsed, compat=True))
               if parsed else None)
    if not session:
        return False
    with placeholder._HLS_LOCK:
        real_active = bool(session.get("real_started") or session.get("real_done"))
        if (session.get("ready") and not session.get("fallback")) or real_active:
            status = placeholder._HLS_READY_TEXT
        else:
            status = str(session.get("ph_text") or "正在准备播放")
        title = str(session.get("subtitle_title") or "")
    text = placeholder._hls_subtitle_caption(title, status).replace("-->", "→")
    payload = ("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n"
               "00:00:00.000 --> 99:59:59.000\n%s\n" % text).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/vtt; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    if getattr(handler, "command", "") != "HEAD":
        try:
            handler.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass
    return True


def verify(token, cfg, now=None):
    values = claims(token, cfg, now)
    return values[1] if values else ""


def rewrite(data, headers, cfg, user_id="", item_id=""):
    """Rewrite only Anifin-owned media source paths in Jellyfin JSON."""
    base = origin(headers, cfg)
    if not base or not _key(cfg):
        return False
    changed = False

    def visit(obj, parent_id=""):
        nonlocal changed
        if isinstance(obj, dict):
            candidate = str(obj.get("Id") or "")
            current_id = candidate if re.fullmatch(r"[0-9a-fA-F-]{32,36}", candidate) else parent_id
            sources = obj.get("MediaSources")
            if isinstance(sources, list):
                for source in sources:
                    if not isinstance(source, dict):
                        continue
                    value = source.get("Path")
                    if not isinstance(value, str):
                        continue
                    u = owned_url(value, cfg)
                    if not u:
                        continue
                    url = signed_url(u.path, base, cfg, item_id=current_id, user_id=user_id)
                    if url:
                        source["Path"] = url
                        changed = True
                    streams = source.get("MediaStreams")
                    if isinstance(streams, list):
                        for stream in streams:
                            if (not isinstance(stream, dict)
                                    or str(stream.get("DeliveryMethod") or "").lower() != "hls"):
                                continue
                            delivery = stream.get("DeliveryUrl")
                            try:
                                delivery_path = urllib.parse.urlsplit(
                                    str(delivery or "")).path
                            except ValueError:
                                delivery_path = ""
                            if (not delivery_path.startswith("/v/placeholder/")
                                    or not valid_path(delivery_path)):
                                continue
                            delivery_url = signed_url(
                                delivery_path, base, cfg, item_id=current_id,
                                user_id=user_id)
                            if delivery_url and delivery != delivery_url:
                                stream["DeliveryUrl"] = delivery_url
                                changed = True
            for value in obj.values():
                visit(value, current_id)
        elif isinstance(obj, list):
            for value in obj:
                visit(value, parent_id)
    visit(data, item_id)
    return changed


def serve(handler):
    import config as C
    import lazy_drive
    import placeholder
    import proxy
    trace = uuid.uuid4().hex[:12]
    started = time.perf_counter()
    try:
        cfg = timing.timed(trace, "config_load", C.load)
        path = urllib.parse.urlsplit(handler.path).path
        token = path[len(PREFIX):] if path.startswith(PREFIX) else ""
        values = timing.timed(trace, "signed_verify", lambda: claims(token, cfg))
        target = values[1] if values else ""
        if not target:
            handler.send_error(403)
            return
        if len(values) == 4 and target.startswith(("/v/115/", "/v/quark/")) and cfg.get("stream_mode") == "direct":
            import direct_stream
            url = direct_stream.signed_target(
                target, values[2], values[3], cfg,
                handler.headers.get("User-Agent") or "", trace=trace)
            if url:
                return direct_stream.send_redirect(handler, url)
        if target.startswith("/v/placeholder/"):
            context = values[2:] if len(values) == 4 else ["", ""]
            if handler.command == "GET" and placeholder.parse_path(target):
                import threading
                def trigger():
                    try:
                        placeholder.on_placeholder_playback(target)
                    except Exception:
                        pass
                threading.Thread(target=trigger, daemon=True).start()
            def redirect(url):
                u = owned_url(url, cfg)
                if u:
                    return signed_url(u.path, origin(handler.headers, cfg), cfg,
                                      item_id=context[0], user_id=context[1]) or url
                return url
            def sign_target(target_path):
                try:
                    return signed_url(target_path, origin(handler.headers, cfg), cfg,
                                      item_id=context[0], user_id=context[1]) or ""
                except Exception:
                    return ""
            return placeholder.serve(handler, target, redirect_url=redirect,
                                     trace=trace, sign_url=sign_target)
        if target.startswith("/v/test302/"):
            import test302

            def redirect(url):
                return signed_url(url, origin(handler.headers, cfg), cfg) or url

            return test302.serve(handler, target, None, redirect)
        if target.startswith("/v/local/"):
            return lazy_drive.stream(handler, target.split("/")[3], trace=trace)
        return proxy.handle_request(handler, target[3:], trace=trace)
    finally:
        timing.emit(trace, "signed_total", (time.perf_counter() - started) * 1000)
