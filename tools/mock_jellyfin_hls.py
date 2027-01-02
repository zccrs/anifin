#!/usr/bin/env python3
"""Small disposable Jellyfin-compatible HLS server for SenPlayer debugging.

This deliberately implements only the public server, auth, library, item,
PlaybackInfo, and HLS routes needed by a native Jellyfin client. It generates a
short synthetic test clip with ffmpeg and logs the client's PlaybackInfo body,
including DeviceProfile, so responses can be compared with Anifin's proxy.

Run: python3 tools/mock_jellyfin_hls.py --port 8789
Login in SenPlayer with user ``test`` and password ``test``.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import threading
import uuid
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_ID = uuid.uuid4().hex
USER_ID = "a984bdb88ce34e748bcd81a342681981"
LIBRARY_ID = "be3464d31b6f4057a361de5339074ace"
ITEM_ID = "c4334d76418148209fa7e9a9b3b18c73"
TOKEN = "senplayer-hls-test-token"


class Handler(BaseHTTPRequestHandler):
    server_version = "Jellyfin/10.10.7"

    def log_message(self, fmt, *args):
        print("[mock-jellyfin] " + fmt % args, flush=True)

    def _json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(size) or b"{}")
        except (ValueError, TypeError):
            return {}

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        return TOKEN in auth or self.headers.get("X-Emby-Token") == TOKEN

    def _streams(self):
        mode = self.server.track_mode
        video = {
            "Index": 0, "Type": "Video", "Codec": "h264",
            "Profile": "Constrained Baseline", "Level": 31,
            "Width": 1280, "Height": 720,
            "AverageFrameRate": 24.0, "RealFrameRate": 24.0,
            "BitRate": 1500000, "PixelFormat": "yuv420p",
            "IsDefault": True, "IsExternal": False,
        }
        audio = {
            "Index": 1, "Type": "Audio", "Codec": "aac", "Profile": "LC",
            "Channels": 2, "SampleRate": 48000, "ChannelLayout": "stereo",
            "BitRate": 64000, "IsDefault": True, "IsExternal": False,
        }
        subtitle = {
            "Index": 2, "Type": "Subtitle", "Codec": "webvtt",
            "Language": "zh-Hans", "Title": "中文状态字幕",
            "DisplayTitle": "中文状态字幕", "IsDefault": True,
            "IsForced": False, "IsExternal": True,
            "IsTextSubtitleStream": True, "SupportsExternalStream": True,
            "DeliveryMethod": "Hls",
            "DeliveryUrl": "http://%s:%d/Videos/%s/subs.m3u8" %
                           (self.server.server_address[0], self.server.server_address[1], ITEM_ID),
        }
        if mode == "none":
            return []
        if mode == "incomplete":
            return [{"Index": 0, "Type": "Video"}, {"Index": 1, "Type": "Audio"}]
        if mode == "video":
            return [video]
        return [video, audio, subtitle]

    def _source(self):
        base = "http://%s:%d" % self.server.server_address[:2]
        return {
            "Protocol": "Http", "Id": "mock-hls-source",
            "Path": base + "/Videos/" + ITEM_ID + "/master.m3u8",
            "Type": "Default", "Container": "m3u8", "Name": "HLS test",
            "IsRemote": True, "SupportsDirectPlay": True,
            "SupportsDirectStream": True, "SupportsTranscoding": False,
            "MediaStreams": self._streams(),
            "Formats": ["m3u8"], "RequiredHttpHeaders": {},
            "SupportsProbing": True,
        }

    def _item(self):
        return {
            "Name": "SenPlayer HLS 轨道测试", "OriginalTitle": "HLS track test",
            "Id": ITEM_ID, "Type": "Episode", "SeriesName": "SenPlayer HLS 测试",
            "SeriesId": ITEM_ID, "SeasonName": "第 1 季", "SeasonId": ITEM_ID,
            "IndexNumber": 1, "ParentIndexNumber": 1,
            "RunTimeTicks": 15 * 10_000_000, "ProductionYear": 2026,
            "MediaSources": [self._source()],
            "UserData": {"Played": False, "IsFavorite": False, "PlaybackPositionTicks": 0},
        }

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/System/Info/Public":
            return self._json({
                "LocalAddress": "http://127.0.0.1:%d" % self.server.server_address[1],
                "ServerName": "SenPlayer HLS Test", "Version": "10.10.7",
                "ProductName": "Jellyfin Server", "Id": SERVER_ID,
                "StartupWizardCompleted": True,
            })
        if path == ("/Videos/%s/mock-hls-source/Subtitles/2/Stream.webvtt" % ITEM_ID):
            payload = ("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\n"
                       "00:00:00.000 --> 99:59:59.000\n"
                       "SenPlayer Jellyfin WebVTT endpoint test\n").encode()
            return self._bytes(payload, "text/vtt; charset=utf-8")
        if path.lower().startswith("/videos/"):
            return self._serve_hls(path)
        if not self._authorized():
            return self._json({"Message": "Unauthorized"}, 401)
        if path == "/System/Info":
            return self._json({"ServerName": "SenPlayer HLS Test", "Version": "10.10.7", "Id": SERVER_ID})
        if path == "/Items/Counts":
            return self._json({"MovieCount": 0, "SeriesCount": 1, "EpisodeCount": 1,
                               "ArtistCount": 0, "ProgramCount": 0, "TrailerCount": 0,
                               "SongCount": 0, "AlbumCount": 0, "MusicVideoCount": 0,
                               "BoxSetCount": 0, "BookCount": 0, "ItemCount": 1})
        if path == "/Users/Me" or path == "/Users/" + USER_ID:
            return self._json({"Name": "test", "Id": USER_ID, "ServerId": SERVER_ID})
        if path == "/Users/%s/Views" % USER_ID:
            return self._json({"Items": [{
                "Name": "HLS 测试", "Id": LIBRARY_ID, "Type": "CollectionFolder",
                "ServerId": SERVER_ID, "CollectionType": "tvshows", "ImageTags": {},
                "BackdropImageTags": [], "ChildCount": 1, "IsFolder": True,
            }]})
        if path in ("/Items", "/Users/%s/Items" % USER_ID,
                    "/Users/%s/Items/Resume" % USER_ID, "/Shows/NextUp" ):
            return self._json({"Items": [self._item()], "TotalRecordCount": 1})
        if path == "/Items/" + ITEM_ID or path == "/Users/%s/Items/%s" % (USER_ID, ITEM_ID):
            return self._json(self._item())
        if path == "/Shows/" + ITEM_ID + "/Episodes":
            return self._json({"Items": [self._item()], "TotalRecordCount": 1})
        if path.endswith("/PlaybackInfo") and ITEM_ID in path:
            return self._playback_info()
        if path.endswith("/Playback/BitrateTest"):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self._json({"Items": [], "TotalRecordCount": 0})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._body()
        if path == "/Users/AuthenticateByName":
            if body.get("Username") != "test" or body.get("Pw") != "test":
                return self._json({"Message": "Invalid username or password"}, 401)
            return self._json({"User": {"Name": "test", "Id": USER_ID, "ServerId": SERVER_ID},
                               "AccessToken": TOKEN, "ServerId": SERVER_ID})
        if not self._authorized():
            return self._json({"Message": "Unauthorized"}, 401)
        if path.endswith("/PlaybackInfo") and ITEM_ID in path:
            return self._playback_info(body)
        if path.endswith("/Sessions/Playing") or path.endswith("/Sessions/Playing/Progress"):
            return self._json({})
        return self._json({})

    def _playback_info(self, body=None):
        profile = (body or {}).get("DeviceProfile") or {}
        profiles = profile.get("DirectPlayProfiles") or []
        def summarize(name):
            return [{k: p.get(k) for k in
                     ("Container", "Type", "Protocol", "VideoCodec", "AudioCodec") if k in p}
                    for p in (profile.get(name) or []) if isinstance(p, dict)]
        print("[mock-jellyfin] PlaybackInfo DeviceProfile=" + json.dumps({
            "DirectPlayProfiles": summarize("DirectPlayProfiles"),
            "TranscodingProfiles": summarize("TranscodingProfiles"),
        }), flush=True)
        return self._json({"PlaySessionId": "mock-play-session",
                           "MediaSources": [self._source()]})

    def _serve_hls(self, path):
        root = self.server.fixture_dir
        prefix = "/Videos/" + ITEM_ID + "/"
        rel = path[len(prefix):] if path.lower().startswith(prefix.lower()) else ""
        if rel in ("master.m3u8", "stream.m3u8"):
            data = ("#EXTM3U\n#EXT-X-VERSION:3\n"
                    '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="中文状态字幕",'
                    'LANGUAGE="zh-Hans",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,URI="subs.m3u8"\n'
                    '#EXT-X-STREAM-INF:BANDWIDTH=1600000,CODECS="avc1.42c01f,mp4a.40.2",'
                    'RESOLUTION=1280x720,SUBTITLES="subs"\n'
                    "media.m3u8\n").encode()
            return self._bytes(data, "application/vnd.apple.mpegurl")
        if rel == "subs.m3u8":
            media = (root / "media.m3u8").read_text(encoding="utf-8").splitlines()
            durations = [float(line.split(":", 1)[1].split(",", 1)[0])
                         for line in media if line.startswith("#EXTINF:")]
            target = max(1, int(max(durations or [3]) + 0.999))
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % target,
                     "#EXT-X-MEDIA-SEQUENCE:0"]
            for index, duration in enumerate(durations):
                lines += ["#EXTINF:%.3f," % duration, "sub%d.vtt" % index]
            lines.append("#EXT-X-ENDLIST")
            return self._bytes(("\n".join(lines) + "\n").encode(),
                               "application/vnd.apple.mpegurl")
        if rel.endswith(".vtt") and rel[3:-4].isdigit() and rel.startswith("sub"):
            index = int(rel[3:-4])
            payload = ("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:%d,LOCAL:00:00:00.000\n\n"
                       "00:00:00.000 --> 00:00:03.000\n"
                       "SenPlayer HLS 外置 VTT 字幕验证分片 %d\n" % (index * 270000, index + 1))
            return self._bytes(payload.encode(), "text/vtt; charset=utf-8")
        file_path = (root / rel).resolve()
        if not file_path.is_relative_to(root.resolve()) or not file_path.is_file():
            return self._json({"Message": "Not found"}, 404)
        ctype = "application/vnd.apple.mpegurl" if file_path.suffix == ".m3u8" else "video/mp2t"
        return self._bytes(file_path.read_bytes(), ctype)

    def _bytes(self, data, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self.wfile.write(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--tracks", choices=("all", "video", "incomplete", "none"), default="all",
                        help="PlaybackInfo track shape to expose")
    parser.add_argument("--fixture-dir", type=Path,
                        help="Reuse a directory containing media.m3u8 and TS segments")
    args = parser.parse_args()
    fixture = args.fixture_dir.resolve() if args.fixture_dir else Path(tempfile.mkdtemp(prefix="senplayer-hls-"))
    fixture.mkdir(parents=True, exist_ok=True)
    if not (fixture / "media.m3u8").is_file():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SystemExit("ffmpeg is required to generate the disposable HLS test clip")
        subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=15",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=15",
            "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1",
            "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-tune", "zerolatency",
            "-c:a", "aac", "-b:a", "64k", "-ac", "2", "-ar", "48000",
            "-muxdelay", "0", "-muxpreload", "0",
            "-f", "hls", "-hls_time", "3", "-hls_playlist_type", "vod",
            "-hls_segment_filename", str(fixture / "segment%03d.ts"),
            str(fixture / "media.m3u8"),
        ], check=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.track_mode = args.tracks
    server.fixture_dir = fixture
    print("SenPlayer mock Jellyfin: http://%s:%d (user=test password=test, tracks=%s)" %
          (args.host, args.port, args.tracks), flush=True)
    print("Synthetic clip: %s" % fixture, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if not args.fixture_dir:
            shutil.rmtree(fixture, ignore_errors=True)


if __name__ == "__main__":
    main()
