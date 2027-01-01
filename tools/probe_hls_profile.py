#!/usr/bin/env python3
"""Compare raw Jellyfin PlaybackInfo with Anifin's live jfproxy normalizer.

Use a temporary Jellyfin library item whose .strm points at an HLS source.
The probe logs in to Jellyfin, sends the same codec-omitting HLS profile to
Jellyfin directly and through the real jfproxy handler, then prints redacted
response fragments. It never prints the access token, stream URL, or signature.
"""
import argparse
import getpass
import io
import json
import secrets
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

import config  # noqa: E402
import danmu_refresh  # noqa: E402
import direct_stream  # noqa: E402
import jfproxy  # noqa: E402


PROFILE = {
    "Name": "SenPlayer HLS compatibility probe",
    "DirectPlayProfiles": [{"Container": "m3u8", "Type": "Video"}],
    "TranscodingProfiles": [{
        "Container": "ts", "Type": "Video", "Protocol": "hls",
        "VideoCodec": "h264", "AudioCodec": "aac", "Context": "Streaming",
        "MaxAudioChannels": "2",
    }],
}
CLIENT = 'MediaBrowser Client="HLS profile probe", Device="cli", DeviceId="hls-profile-probe", Version="1.0"'


def _api(base, path, method="GET", body=None, authorization=CLIENT):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": authorization, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    url = base.rstrip("/") + "/" + path.lstrip("/")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        return response.status, json.loads(raw) if raw else None


def _source_fragment(response):
    sources = (response or {}).get("MediaSources") or []
    fragment = []
    for source in sources:
        fragment.append({
            "Container": source.get("Container"),
            "MediaStreams": [
                {"Type": stream.get("Type"), "Codec": stream.get("Codec")}
                for stream in source.get("MediaStreams") or []
            ],
            "SupportsDirectPlay": source.get("SupportsDirectPlay"),
            "SupportsDirectStream": source.get("SupportsDirectStream"),
            "SupportsTranscoding": source.get("SupportsTranscoding"),
            "TranscodingUrl": "<present; redacted>" if source.get("TranscodingUrl") else None,
            "Path": "<present; redacted>" if source.get("Path") else None,
        })
    return {"MediaSources": fragment}


class _CaptureHandler:
    def __init__(self, path, body, authorization, public_base):
        self.command = "POST"
        self.path = path
        self.headers = {
            "Host": urllib.parse.urlsplit(public_base).netloc,
            "Authorization": authorization,
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = 0

    def send_response(self, status, _reason=None):
        self.status = status

    def send_header(self, *_args):
        pass

    def end_headers(self):
        pass

    def send_error(self, status, *_args):
        self.status = status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jellyfin-url", default="http://127.0.0.1:8096",
                        help="temporary Jellyfin base URL (default: %(default)s)")
    parser.add_argument("--item-id", required=True, help="ID of the temporary .strm item")
    parser.add_argument("--username", required=True, help="temporary Jellyfin test user")
    parser.add_argument("--public-base", default="http://127.0.0.1:8788",
                        help="Anifin public origin used when signing the returned path")
    args = parser.parse_args()
    password = getpass.getpass("Temporary Jellyfin password: ")

    status, login = _api(args.jellyfin_url, "/Users/AuthenticateByName", "POST",
                         {"Username": args.username, "Pw": password})
    if status != 200 or not login or not login.get("AccessToken"):
        raise SystemExit("Jellyfin login did not return an access token")
    user_id = login["User"]["Id"]
    authorization = CLIENT + ', Token="' + login["AccessToken"] + '"'
    request_body = {
        "UserId": user_id,
        "IsPlayback": True,
        "AutoOpenLiveStream": True,
        "DeviceProfile": PROFILE,
    }
    encoded_body = json.dumps(request_body).encode()
    route = "/jellyfin/Items/{}/PlaybackInfo?UserId={}".format(
        urllib.parse.quote(args.item_id), urllib.parse.quote(user_id))
    direct_route = "/Items/{}/PlaybackInfo?UserId={}".format(
        urllib.parse.quote(args.item_id), urllib.parse.quote(user_id))

    raw_status, raw_response = _api(args.jellyfin_url, direct_route, "POST",
                                    request_body, authorization)

    parsed_base = urllib.parse.urlsplit(args.jellyfin_url)
    if parsed_base.scheme not in ("http", "https") or not parsed_base.hostname:
        raise SystemExit("--jellyfin-url must be an HTTP(S) URL")
    if parsed_base.path not in ("", "/", "/jellyfin"):
        raise SystemExit("--jellyfin-url base path must be empty or /jellyfin")
    jfproxy.set_upstream_base(args.jellyfin_url)
    handler = _CaptureHandler(route, encoded_body, authorization, args.public_base)
    cfg = {
        "public_base": args.public_base,
        "jellyfin": {"api_key": secrets.token_hex(32)},
    }
    with patch.object(jfproxy, "upstream",
                      return_value=(parsed_base.hostname, parsed_base.port or
                                    (443 if parsed_base.scheme == "https" else 80))), \
            patch.object(jfproxy, "_playback_event", return_value=None), \
            patch.object(jfproxy, "_playback_start_item", return_value=""), \
            patch.object(direct_stream, "redirect_target", return_value=""), \
            patch.object(danmu_refresh, "intercept", return_value=False), \
            patch.object(config, "load", return_value=cfg):
        jfproxy.proxy(handler)

    try:
        proxied_response = json.loads(handler.wfile.getvalue())
    except (ValueError, UnicodeError) as exc:
        raise SystemExit("jfproxy returned a non-JSON response (HTTP {})".format(
            handler.status)) from exc

    printed_request = dict(request_body)
    printed_request["UserId"] = "<authenticated user id>"
    print(json.dumps({
        "request": {"method": "POST", "path": "/Items/{id}/PlaybackInfo",
                    "body": printed_request},
        "raw_jellyfin": {"http_status": raw_status,
                         "response_fragment": _source_fragment(raw_response)},
        "through_jfproxy": {"http_status": handler.status,
                            "response_fragment": _source_fragment(proxied_response)},
    }, ensure_ascii=False, indent=2))
    if raw_status != 200 or handler.status != 200:
        raise SystemExit("expected HTTP 200 from both Jellyfin and jfproxy")
    sources = (proxied_response or {}).get("MediaSources") or []
    if len(sources) != 1:
        raise SystemExit("expected exactly one normalized placeholder source")
    source = sources[0]
    streams = {(stream.get("Type"), str(stream.get("Codec") or "").lower())
               for stream in source.get("MediaStreams") or []}
    if (str(source.get("Container") or "").lower() not in ("hls", "m3u8")
            or ("Video", "h264") not in streams
            or ("Audio", "aac") not in streams
            or source.get("SupportsDirectPlay") is not True
            or source.get("SupportsDirectStream") is not True):
        raise SystemExit("jfproxy response did not advertise the expected HLS tracks")


if __name__ == "__main__":
    main()
