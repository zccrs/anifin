# HLS 占位流真实客户端验收（2027-01-02）

## 范围与结论

本记录包含 Jellyfin Web 和第三方 Jellyfin Vue 的真实 PlaybackInfo 请求，以及第三方 Jellyfin MPV Shim 的播放样本。Web 和 MPV Shim 的成功结果不能代替 Vue 的 HLS 转码路径验收：MPV Shim 实际选择了直连 `/Videos/{itemId}/stream?static=true`，没有请求 `master.m3u8` 或 `live.m3u8`。

Vue 的 `live.m3u8` 超时目前**没有已验证根因**。当前证据指向 Jellyfin 对增长中的 placeholder HLS 输入清单的处理：输入 `video.m3u8` 当时包含 1518 个片段且没有 `#EXT-X-ENDLIST`，而对应 Jellyfin `live.m3u8` 请求在 jfproxy 和隔离 JF 直连下都超时。不过，尚未通过控制变量实验验证服务端行为与该输入清单之间的因果关系；尤其 MPV Shim 未走同一转码路径，不能据此证明 Vue 超时根因。代理透传问题和 CORS 不是现有证据指向的方向，但本记录只报告观测结果，不把它们写成已排除的根因。

PR #50 当时尚在修改 HLS 清单函数、等待 CI；它之后已合并到 master `0cb4b2ff`，补齐 HLS 清单标准合规性。合并后 Vue 播放**尚未重新复验，也没有通过验收**。后续 MPV Shim 试播中，playlist/TS 可加载且 IPC `paused-for-cache=false`，但仍反复出现 `Packet corrupt` 和音视频时间戳回退，位置在约 40–41 秒间抖动；该结果同样不能证明 Vue 的 HLS 转码路径已恢复。

## 客户端和隔离环境

- 隔离服务端：Jellyfin `12.4.0.0`，从官方 Debian 包解包，使用随包 .NET `10.0.14` runtime、web 静态文件和 ffmpeg。服务只绑定回环地址，HTTP 端口 `18196`。所有 config/data/cache/logs 位于单独临时目录；没有接触生产实例。
- 第三方客户端：Jellyfin Vue `0.3.1`，上游 revision `ff3df80`。通过 pnpm 安装依赖并构建前端，由 Playwright 驱动 Chromium 打开 Vue 页面、连接隔离实例、登录测试用户并点播。
- 为捕获 PlaybackInfo DeviceProfile、Hls.js 事件和浏览器网络状态，临时 Vue checkout 加了诊断 hook；该 hook 未进入 Anifin 仓库。
- Jellyfin MPV Shim `3.3.0` 通过 `uv tool run --from jellyfin-mpv-shim` 安装。mpv `0.42.0` 通过 AppImage 解包后作为外部 mpv backend；本地配置使用 `vo=null`、`ao=null`。这是第三方桌面客户端的真实播放路径。
- 所有下面的路径都用变量或通用占位符表示。将 `<JF_PACKAGE_ROOT>` 指向已解包的 Jellyfin server/runtime/web 目录，将 `<ANIFIN_CHECKOUT>` 指向被测 Anifin worktree，将 `<RUN_DIR>` 指向新的临时目录。不可把这些变量指向生产实例目录。

## 重建隔离实例与复现步骤

### 1. 准备独立文件和占位 HLS fixture

准备好 Jellyfin 12.4.0 解包目录以及 Anifin worktree 的 Python 环境后执行：

```sh
export JF_PACKAGE_ROOT=/path/to/unpacked-jellyfin-12.4
export ANIFIN_CHECKOUT=/path/to/anifin-worktree
export RUN_DIR=/tmp/jf-hls-acceptance
mkdir -p "$RUN_DIR"/{config,data,cache,logs,library}
```

先启动占位 HLS fixture。fixture 直接导入当前 worktree 的 `app/placeholder.py`，HTTP 只绑定回环地址 `8787`。保存为 `$RUN_DIR/fixture.py`：

```python
import os, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import placeholder, video_events
PORT = int(os.environ.get('FIXTURE_PORT', '8787'))

cfg = {
    'timing': {'placeholder_wait_seconds': 0, 'placeholder_request_seconds': 10},
    'placeholder_hls_subtitles': True,
    'placeholder_legacy_text_video': False,
    'placeholder_video_width': 640,
    'placeholder_video_height': 360,
    'placeholder_hls_ready_mode': 'endlist',
}
work = {'id':'abcdef123456','title':'HLS Subtitles Test','library':'Anime','year':'2026',
        'path':'Anime/2026/HLS Subtitles Test',
        'seasons':[{'season':1,'episodes':[{'ep':1,'name':'State subtitle'}]}]}
status_count = 0
lock = threading.Lock()
def status(*args):
    global status_count
    with lock:
        status_count += 1
        n = status_count
    text = 'Preview download queued' if n == 1 else 'Preview download pending'
    return {'ok': True, 'text': text}
placeholder.C.load = lambda: cfg
placeholder.status_for = status
placeholder.library.catalog_entry = lambda wid: work
placeholder.library.get = lambda *args: None
placeholder._find_real_url = lambda *args: ''
placeholder._queue_playback = lambda *args: {'ok': True}
video_events.request_playback = lambda *args, **kwargs: None

class Handler(BaseHTTPRequestHandler):
    def do_GET(self): placeholder.serve(self, self.path.split('?', 1)[0])
    def do_HEAD(self): placeholder.serve(self, self.path.split('?', 1)[0])
    def log_message(self, fmt, *args): print('[fixture]', fmt % args, flush=True)

ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
```

Run it in a terminal and leave it running:

```sh
PYTHONPATH="$ANIFIN_CHECKOUT/app${PYTHONPATH:+:$PYTHONPATH}" uv run --no-project python "$RUN_DIR/fixture.py"
```

`--no-project` is intentional: this repository has no root or `app/pyproject.toml`; `PYTHONPATH` points directly at the modules imported by the fixture. To use a free port for a parallel local smoke test, prefix the command with `FIXTURE_PORT=18798`; the normal fixture port remains `8787`.

Create one STRM item that points at the fixture, then add `$RUN_DIR/library` as a temporary Jellyfin Shows library:

```sh
printf '%s\n' 'http://127.0.0.1:8787/v/placeholder/abcdef123456/S01E01' \
  > "$RUN_DIR/library/HLS Subtitle Test.strm"
```

### 2. Start a fresh isolated Jellyfin instance

Do not reuse the production config/data directory. Start from empty `$RUN_DIR/config`, `data`, `cache`, and `logs` directories (or copy a disposable local test snapshot into those directories). For a clean setup, seed the HTTP port configuration before first boot:

```sh
cat > "$RUN_DIR/config/network.xml" <<'XML'
<?xml version="1.0" encoding="utf-8"?>
<NetworkConfiguration xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <BaseUrl />
  <EnableHttps>false</EnableHttps><RequireHttps>false</RequireHttps>
  <InternalHttpPort>18196</InternalHttpPort><InternalHttpsPort>18920</InternalHttpsPort>
  <PublicHttpPort>18196</PublicHttpPort><PublicHttpsPort>18920</PublicHttpsPort>
  <AutoDiscovery>false</AutoDiscovery><EnableIPv4>true</EnableIPv4><EnableIPv6>false</EnableIPv6>
  <EnableRemoteAccess>false</EnableRemoteAccess>
</NetworkConfiguration>
XML
```

Start the service with:

```sh
"$JF_PACKAGE_ROOT/dotnet/dotnet" \
  "$JF_PACKAGE_ROOT/root/usr/lib/jellyfin/bin/jellyfin.dll" \
  -d "$RUN_DIR/data" -c "$RUN_DIR/config" -C "$RUN_DIR/cache" \
  -l "$RUN_DIR/logs" \
  -w "$JF_PACKAGE_ROOT/root/usr/share/jellyfin/web" \
  --ffmpeg "$JF_PACKAGE_ROOT/ffmpeg-btbn/ffmpeg" --service
```

The test server should answer `GET http://127.0.0.1:18196/System/Info/Public`. Open `http://127.0.0.1:18196/web/`, finish Jellyfin's first-run wizard, create a local test account, add `$RUN_DIR/library` as a Shows library, and trigger a library scan. No external metadata provider is needed. Confirm the item exists with authenticated `GET http://127.0.0.1:18196/Items?Recursive=true&SearchTerm=HLS%20Subtitle%20Test`; retain the returned instance-specific item ID only in local test scripts. In the test user's library, open `HLS Subtitle Test`; its STRM target is the fixture URL above.

### 3. Build and launch Jellyfin Vue, then trigger playback

Check out Vue `0.3.1` / revision `ff3df80`, install pnpm `12.30.1`, and build the frontend:

```sh
git clone https://github.com/jellyfin/jellyfin-vue.git "$RUN_DIR/jellyfin-vue"
cd "$RUN_DIR/jellyfin-vue"
git checkout ff3df80
npm install --global pnpm@12.30.1
pnpm install --frozen-lockfile
pnpm --filter ./packages/frontend build
```

Save this loopback server as `$RUN_DIR/vue_proxy.py`. It serves the generated Vue files, sends Jellyfin requests through Anifin's `jfproxy`, and sends fixture paths to the fixture server:

```python
import http.client, http.server, mimetypes, os, sys, urllib.parse
from pathlib import Path
import config, jfproxy
RUN = Path(os.environ['RUN_DIR'])
STATIC = (RUN / 'jellyfin-vue/packages/frontend/dist').resolve()
PORT = int(os.environ.get('VUE_PROXY_PORT', '18789'))
FIXTURE_PORT = int(os.environ.get('FIXTURE_PORT', '8787'))
os.environ['CHASEANIME_JELLYFIN_HINT'] = 'http://127.0.0.1:18196'
jfproxy.set_upstream_base('http://127.0.0.1:18196')
config.load = lambda: {'public_base': f'http://127.0.0.1:{PORT}',
    'jellyfin': {'api_key': ''}, 'library_root': str(RUN/'library'),
    'video_root': str(RUN/'library')}
HOP = {'connection','keep-alive','proxy-authenticate','proxy-authorization',
       'te','trailers','transfer-encoding','upgrade','host'}
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def do_GET(self): self.route()
    def do_HEAD(self): self.route()
    def do_POST(self): self.route()
    def do_PUT(self): self.route()
    def do_DELETE(self): self.route()
    def do_OPTIONS(self): self.route()
    def route(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith('/jellyfin'):
            jfproxy.proxy(self); return
        if path.startswith('/v/placeholder/'):
            conn = http.client.HTTPConnection('127.0.0.1', FIXTURE_PORT, timeout=30)
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length) if length else None
            headers = {k:v for k,v in self.headers.items() if k.lower() not in HOP}
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                response = conn.getresponse(); data = response.read()
                self.send_response(response.status)
                for k,v in response.getheaders():
                    if k.lower() not in HOP: self.send_header(k,v)
                self.end_headers()
                if self.command != 'HEAD': self.wfile.write(data)
            finally: conn.close()
            return
        rel = path.lstrip('/') or 'index.html'
        target = (STATIC / rel).resolve()
        if not str(target).startswith(str(STATIC)) or not target.is_file():
            self.send_error(404); return
        data = target.read_bytes(); self.send_response(200)
        self.send_header('Content-Type', mimetypes.guess_type(str(target))[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(len(data))); self.end_headers()
        if self.command != 'HEAD': self.wfile.write(data)
    def log_message(self, fmt, *args): print('[vue-proxy]', fmt % args, flush=True)
http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
```

Run it in another terminal and leave it running:

```sh
ANIFIN_CHECKOUT="$ANIFIN_CHECKOUT" RUN_DIR="$RUN_DIR" PYTHONPATH="$ANIFIN_CHECKOUT/app${PYTHONPATH:+:$PYTHONPATH}" uv run --no-project python "$RUN_DIR/vue_proxy.py"
```

`--no-project` avoids trying to discover a nonexistent `pyproject.toml`. For a parallel local smoke test, set `FIXTURE_PORT=18798 VUE_PROXY_PORT=18799` on this command and start the fixture with `FIXTURE_PORT=18798`; the normal ports are `8787` and `18789`.

Open `http://127.0.0.1:18789/` in Playwright Chromium. In Vue, enter server URL `http://127.0.0.1:18789/jellyfin`, click **Connect**, sign in as the temporary test user, open **HLS Subtitle Test**, then click **Play**. Capture the actual `POST /Items/{id}/PlaybackInfo` request body after redacting item/user/device/session IDs and credentials. In the same browser session record Hls.js request/response/failure events, including URL path (without query), status, elapsed time, and response headers. Repeat from a fresh playback session for each proxy/direct comparison.

To reproduce the observed Vue path, request `master.m3u8` and its Hls.js-selected `live.m3u8` while the playback session remains active. For each exact playlist path, compare the proxy endpoint with the same path directly on `127.0.0.1:18196` (remove the proxy's `/jellyfin` prefix). Use a 12-second curl deadline and record status, bytes, response headers, and elapsed time. Also request the placeholder `video.m3u8` and at least one listed TS segment from the fixture. Do not publish a full URL with query/API key.

With the full live URLs copied locally from browser Network (do not save or paste them into the report), run:

```sh
curl --max-time 12 -sS -D "$RUN_DIR/proxy.headers" -o "$RUN_DIR/proxy.body" \
  -w 'proxy code=%{http_code} bytes=%{size_download} seconds=%{time_total}\n' "$PLAYLIST_PROXY_URL"
curl --max-time 12 -sS -D "$RUN_DIR/direct.headers" -o "$RUN_DIR/direct.body" \
  -w 'direct code=%{http_code} bytes=%{size_download} seconds=%{time_total}\n' "$PLAYLIST_DIRECT_URL"
curl --max-time 12 -sS -D "$RUN_DIR/input.headers" -o "$RUN_DIR/input.m3u8" \
  -w 'input code=%{http_code} bytes=%{size_download} seconds=%{time_total}\n' \
  'http://127.0.0.1:8787/v/placeholder/abcdef123456/S01E01/hls/video.m3u8'
```

`PLAYLIST_DIRECT_URL` must use the exact `/Videos/{id}/live.m3u8` path and query from the browser request, with host `127.0.0.1:18196`; `PLAYLIST_PROXY_URL` uses the proxy host/port and `/jellyfin` prefix. Keep those shell variables local because the query contains a temporary API key.

### 4. MPV Shim playback procedure

Connect MPV Shim `3.3.0` to the same isolated Jellyfin instance, using a loopback proxy only to capture PlaybackInfo and expose its local address. Start with external mpv configured with `vo=null`, `ao=null`, and an IPC socket; authenticate as a separate temporary test user. Send Jellyfin's `PlayTo` command for the same STRM item (or click Play in Shim), then query mpv IPC properties `path`, `time-pos`, `duration`, `pause`, `paused-for-cache`, `video-format`, `width`, and `height` at one-second intervals. Save the outgoing `POST /Items/{id}/PlaybackInfo` DeviceProfile after removing identifiers and tokens. This MPV Shim path chose `/Videos/{id}/stream?static=true`; it is a direct-play comparison and does not exercise Vue's HLS live transcode URL.

## Jellyfin Web: real PlaybackInfo and playback

The official Jellyfin Web client `12.4+deb12` was driven in Chromium through Playwright. Its actual `POST /Items/{itemId}/PlaybackInfo` DeviceProfile had no `Name`, 18 `DirectPlayProfiles`, and 11 `TranscodingProfiles`. Relevant profile entries:

```json
{
  "DirectPlayProfiles": [
    {"Container":"hls","Type":"Video","VideoCodec":"av1,h264,vp9","AudioCodec":"aac,mp2,opus,flac"},
    {"Container":"hls","Type":"Video","VideoCodec":"h264","AudioCodec":"aac,mp3,mp2"}
  ],
  "TranscodingProfiles": [
    {"Container":"mp4","Type":"Audio","Protocol":"hls","AudioCodec":"aac","MaxAudioChannels":"2"},
    {"Container":"mp4","Type":"Video","Protocol":"hls","VideoCodec":"av1,h264,vp9","AudioCodec":"aac,mp2,opus,flac"},
    {"Container":"ts","Type":"Video","Protocol":"hls","VideoCodec":"h264","AudioCodec":"aac,mp3,mp2"}
  ]
}
```

PlaybackInfo returned HTTP 200, source `Container=hls`, video H.264 and audio AAC. Original flags were `SupportsDirectPlay=false`, `SupportsDirectStream=false`, `SupportsTranscoding=true`. Through Anifin `jfproxy`, normalized response preserved H.264/AAC and set DirectPlay/DirectStream true. This matched the existing master compatibility fix `a597e44 fix(playback): accept HLS profiles with omitted codecs (#39)`; this test did not identify a new PlaybackInfo bug.

The client fetched `stream.hls`, master playlist, multiple MPEG-TS segments, and VTT subtitle segments with HTTP 200. Chromium `<video>` reported `readyState=2`, `paused=false`, `currentTime=56.94s`, `duration=66.02s`, and `640×360` dimensions. This demonstrates successful playback for the official Web client's selected path.

## Jellyfin Vue: real DeviceProfile and current failure evidence

Vue `0.3.1` actually posted `/Items/{itemId}/PlaybackInfo`. Its profile had 15 `DirectPlayProfiles` and 8 `TranscodingProfiles`; relevant entries:

```json
{
  "DirectPlayProfiles": [
    {"Container":"webm","Type":"Video","VideoCodec":"vp8,vp9,av1","AudioCodec":"vorbis,opus"},
    {"Container":"mp4,m4v","Type":"Video","VideoCodec":"h264,vp8,vp9,av1","AudioCodec":"aac,mp3,opus,flac,vorbis"},
    {"Container":"mkv","Type":"Video","VideoCodec":"h264,vp8,vp9,av1","AudioCodec":"aac,mp3,opus,flac,vorbis"}
  ],
  "TranscodingProfiles": [
    {"Container":"ts","Type":"Video","VideoCodec":"h264","AudioCodec":"aac,mp3","Protocol":"hls","Context":"Streaming","MaxAudioChannels":"2","MinSegments":1},
    {"Container":"aac","Type":"Audio","AudioCodec":"aac","Protocol":"hls","Context":"Streaming","MaxAudioChannels":"2","MinSegments":1}
  ]
}
```

PlaybackInfo returned HTTP 200. Through jfproxy, source was `Container=m3u8`, `SupportsDirectPlay=false`, `SupportsDirectStream=false`, `SupportsTranscoding=true`, with video H.264 and audio AAC. Vue requested `/Videos/{itemId}/stream.hls` and `/Videos/{itemId}/master.m3u8`, both HTTP 200 with `application/vnd.apple.mpegurl`.

Hls.js then requested `live.m3u8`. In the captured run, `master.m3u8` returned HTTP 200, 748 bytes, about 17 ms, with `Content-Type: application/vnd.apple.mpegurl`. The `live.m3u8` request got no response before Hls.js aborted it after 10 seconds and retried. While the playback session was active, curl requests to the same playlist through jfproxy and directly to isolated Jellyfin each timed out at 12 seconds with 0 bytes, HTTP status 000, and no response headers. This establishes the observed timeout on both routes for that run; by itself it does not identify why Jellyfin did not answer.

The placeholder input `video.m3u8` returned HTTP 200 with `Content-Type: application/vnd.apple.mpegurl`, 89,443 bytes, and 1518 TS segment entries. It had no `#EXT-X-ENDLIST`. A sampled TS request returned HTTP 200, `Content-Type: video/mp2t`, 13,724 bytes. These observations make handling of a growing input playlist without ENDLIST a plausible explanation for the Jellyfin `live.m3u8` stall. It remains a hypothesis: no controlled run with an otherwise identical VOD playlist ending in `#EXT-X-ENDLIST` was completed, and MPV Shim direct play does not test this Vue HLS transcode path. After PR #50 merged as `0cb4b2ff`, Vue playback was not rerun; Vue is not marked passed.

## Jellyfin MPV Shim: direct-play evidence and limit

The captured MPV Shim `3.3.0` DeviceProfile (identifiers removed) had 3 direct-play and 3 transcoding profiles:

```json
{
  "Name":"Jellyfin MPV Shim",
  "MaxStreamingBitrate":2147483000,
  "DirectPlayProfiles":[{"Type":"Video"},{"Type":"Audio"},{"Type":"Photo"}],
  "TranscodingProfiles":[
    {"Type":"Audio"},
    {"Container":"ts","Type":"Video","Protocol":"hls","AudioCodec":"aac,mp3,ac3,opus,flac,vorbis","VideoCodec":"h264,mpeg4,mpeg2video","MaxAudioChannels":"8"},
    {"Container":"jpeg","Type":"Photo"}
  ]
}
```

In the original run, Shim selected direct playback. mpv IPC path was `/Videos/{itemId}/stream?static=true&MediaSourceId={itemId}`. Samples moved from `time-pos=2194.188` / `duration=2194.854667` to `time-pos=2240.188` / `duration=2240.854667`; reported video was H.264, 640×360. This is evidence that MPV Shim played the direct stream and observed the growing placeholder playback, not evidence about Vue's `live.m3u8` HLS transcode.

After PR #50 merged, a separate trial of the unmerged discontinuity candidate loaded the placeholder playlist and TS segments. IPC reported `paused-for-cache=false`, but logs still reported repeated `Packet corrupt` and invalid audio/video timestamp regressions; position oscillated around 40–41 seconds. Thus this later direct-play trial did not confirm that the live-edge buffering/timestamp issue was fixed, and it still does not validate Vue.

## Status

- PR #50 has merged into master `0cb4b2ff`; the earlier note that it was still pending describes only the state at the time of the original candidate investigation.
- Vue's failure remains reproduced but its root cause is unverified. Vue has not been re-tested after #50 and is not marked passed.
- MPV Shim proves direct playback only. It does not prove the Vue HLS transcode/live-playlist path succeeds.
- The `#EXT-X-DISCONTINUITY` candidate is tracked separately in PR #51; its MPV trial still showed timestamp regressions. That PR's review and acceptance are separate from this docs-only PR.
