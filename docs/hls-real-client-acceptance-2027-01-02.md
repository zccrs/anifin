# HLS 占位流真实客户端验收（2027-01-02）

## 客户端与隔离环境

- 服务端：Jellyfin `12.4.0.0`，使用 `/tmp/anifin-jf-validation` 中解包的官方 server/web 包和随包 .NET 10.0.14 runtime 启动。
- 隔离实例：从旧临时实例复制 config/data 到 `/tmp/anifin-jf-client-acceptance-*`，HTTP 端口 `18196`；未改动旧实例目录，未使用生产服务。
- 占位 fixture：`hls_fixture_server.py`，仅绑定 `127.0.0.1:8787`，由本 worktree 的 `app/placeholder.py` 提供 HLS。测试项是临时 Jellyfin 库中的 `HLS Subtitle Test`。
- 客户端一：Jellyfin Web `12.4+deb12`，在 Playwright `1.66.1` 驱动的 Chromium `161.0.8219.4` 中真实打开详情并点播放。浏览器来自 `~/.cache/ms-playwright/chromium-1260`。
- 第三方客户端：Jellyfin Vue `0.3.1`，上游 revision `ff3df80`。通过下载 `pnpm@12.30.1` 独立可执行包并运行 `pnpm install --frozen-lockfile`、`pnpm --filter ./packages/frontend build` 构建；在 Playwright Chromium 中打开 Vue 页面、连接隔离 Jellyfin、登录测试用户并点播放。为捕获 DeviceProfile 和浏览器媒体请求，仅在临时 checkout 加了诊断 hook；该 hook 未进入 Anifin 仓库。
- 另尝试 `jellyfin-mpv-shim`：`uv tool run` 可安装入口，但运行时报告 `Cannot find libmpv`。没有把它当作通过的客户端。

## Jellyfin Web：真实 PlaybackInfo 摘录（脱敏）

浏览器实际发出 `POST /Items/{itemId}/PlaybackInfo`。请求中的用户 ID、Authorization token、DeviceId 和 item ID 均不记录。DeviceProfile 没有 `Name` 字段，包含 18 个 `DirectPlayProfiles` 和 11 个 `TranscodingProfiles`。与占位流相关的真实客户端 profile 项如下：

```json
{
  "DirectPlayProfiles": [
    {
      "Container": "hls",
      "Type": "Video",
      "VideoCodec": "av1,h264,vp9",
      "AudioCodec": "aac,mp2,opus,flac"
    },
    {
      "Container": "hls",
      "Type": "Video",
      "VideoCodec": "h264",
      "AudioCodec": "aac,mp3,mp2"
    }
  ],
  "TranscodingProfiles": [
    {
      "Container": "mp4",
      "Type": "Audio",
      "Protocol": "hls",
      "AudioCodec": "aac",
      "MaxAudioChannels": "2"
    },
    {
      "Container": "mp4",
      "Type": "Video",
      "Protocol": "hls",
      "VideoCodec": "av1,h264,vp9",
      "AudioCodec": "aac,mp2,opus,flac"
    },
    {
      "Container": "ts",
      "Type": "Video",
      "Protocol": "hls",
      "VideoCodec": "h264",
      "AudioCodec": "aac,mp3,mp2"
    }
  ]
}
```

原始 Jellyfin PlaybackInfo HTTP 200，source 为 `Container=hls`，已报告 `Video=h264`、`Audio=aac`，但原始能力标记是 `SupportsDirectPlay=false`、`SupportsDirectStream=false`、`SupportsTranscoding=true`。这会让 Web 客户端选择服务端 HLS 转码；当 fixture 没启动时，该请求按预期以连接拒绝结束。

同一浏览器请求随后经 worktree 中实际 `jfproxy` 转发到隔离实例。归一化响应仍保留 H.264/AAC 轨道，并将 `SupportsDirectPlay`、`SupportsDirectStream` 设为 `true`。这是 master 已有的 HLS profile 兼容修复（`a597e44 fix(playback): accept HLS profiles with omitted codecs (#39)`）；本次实测未发现需要新增代码修复的情况。

## Jellyfin Web 播放结果

- 经 `jfproxy` 的 PlaybackInfo：HTTP 200，`Container=hls`，H.264/AAC，DirectPlay/DirectStream 均为 true。
- 客户端拉取 Jellyfin `stream.hls`：HTTP 200，`application/vnd.apple.mpegurl`。
- 占位主清单和 `video.m3u8`：HTTP 200；主清单声明 `CODECS="avc1.42c01e,mp4a.40.2"`、`RESOLUTION=640x360`。客户端读取到多个 MPEG-TS 视频分片和 VTT 字幕分片，均 HTTP 200。
- Chromium `<video>` 实测 `readyState=2`、`paused=false`、`currentTime=56.94s`、`duration=66.02s`、尺寸 `640×360`。因此客户端确实取到 HLS 并在浏览器中播放推进。

## Jellyfin Vue：真实第三方客户端结果

Vue 实际发出 `POST /Items/{itemId}/PlaybackInfo`；已去掉 item/user/device/session/API key。profile 有 15 个 `DirectPlayProfiles`、8 个 `TranscodingProfiles`。与本次视频相关的原始 profile 片段如下：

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

真实 PlaybackInfo POST 返回 HTTP 200。经 Anifin `jfproxy` 归一化后的 source 是 `Container=m3u8`、`SupportsDirectPlay=false`、`SupportsDirectStream=false`、`SupportsTranscoding=true`，并包含 Video `h264`、Audio `aac`。Vue 随后至少请求到 `/Videos/{itemId}/stream.hls`（200，`application/vnd.apple.mpegurl`）和 `/Videos/{itemId}/master.m3u8`（200，`application/vnd.apple.mpegurl`）；这证明请求确实进入 HLS 路径并取得 HLS 清单。

Vue 的 Hls.js 网络事件给出明确超时链路：`master.m3u8` 为 HTTP 200，耗时约 17 ms，`Content-Type: application/vnd.apple.mpegurl`、748 bytes；Hls.js 随即请求同一 Jellyfin session 的 `live.m3u8`，10 秒无响应后以 `net::ERR_ABORTED` 取消并重试。curl 在该会话仍活动时分别请求 jfproxy URL 和剥掉 `/jellyfin` 前缀后的隔离 JF URL，两边都是 12 秒超时、0 bytes、HTTP status 000、没有响应头。因两边结果一致，根因不在 jfproxy 透传或 CORS。

上游输入清单来自 Anifin placeholder fixture：`video.m3u8` HTTP 200，`Content-Type: application/vnd.apple.mpegurl`，当时 `Content-Length: 89443`，列出 1518 个占位 TS 分片，但没有 `#EXT-X-ENDLIST`。分片请求返回 HTTP 200、`Content-Type: video/mp2t`（样本 13724 bytes）。清单仍在增长且没有结束标记，Jellyfin 的 HLS 转码输入被当作直播流；服务端没有及时产出 `live.m3u8`，所以 Hls.js 等待 level playlist 超时。结论由同一 live URL 的 jfproxy/直连 JF 对照、有效的源清单/分片响应、以及 MPV Shim 直连播放对照共同支持。

## Jellyfin MPV Shim：真实第三方客户端播放

- 客户端：Jellyfin MPV Shim `3.3.0`，通过 `uv tool run --from jellyfin-mpv-shim` 安装。mpv 使用 AppImage `0.42.0` 解包后的外部 mpv binary；隔离 XDG 配置设 `vo=null`、`ao=null`，Shim 使用 external mpv backend。客户端连到隔离 JF，经本机 jfproxy 做占位流能力归一化。
- 实际 DeviceProfile（去掉设备 ID 和会话字段）有 3 个 DirectPlayProfiles、3 个 TranscodingProfiles：

```json
{
  "Name": "Jellyfin MPV Shim",
  "MaxStreamingBitrate": 2147483000,
  "DirectPlayProfiles": [
    {"Type":"Video"}, {"Type":"Audio"}, {"Type":"Photo"}
  ],
  "TranscodingProfiles": [
    {"Type":"Audio"},
    {"Container":"ts","Type":"Video","Protocol":"hls","AudioCodec":"aac,mp3,ac3,opus,flac,vorbis","VideoCodec":"h264,mpeg4,mpeg2video","MaxAudioChannels":"8"},
    {"Container":"jpeg","Type":"Photo"}
  ]
}
```

- Shim 的真实 PlaybackInfo 选择了直接播放。mpv IPC 的 `path` 为 `/Videos/{itemId}/stream?static=true&MediaSourceId={itemId}`，没有走 `master.m3u8` 转码路径。IPC 样本显示 `idle-active=false`、`pause=false`、`time-pos=2194.188`、`duration=2194.854667`；后续样本为 `time-pos=2240.188`、`duration=2240.854667`，表明播放器跟随增长中的占位 playlist 到达新的 live edge。视频参数报告 H.264、640×360。这个真实客户端能播放同一份无 ENDLIST placeholder HLS，因此 Vue 的超时是 HLS 转码/live playlist 初始化路径问题，不是清单/分片 URL 不可达。

## 待排队的清单改动（未合入）

在 `/tmp/anifin-hls-playback-fix` 留有一个未推送的候选 diff；没有开竞争 PR。每个 placeholder segment URL 实际复用同一个一秒 TS 文件，文件内 MPEG-TS 时间戳会重置。候选是在每个后续占位分片前声明 discontinuity：

```diff
 for index in range(ph_count):
+    if index:
+        lines.append("#EXT-X-DISCONTINUITY")
     lines.append("#EXTINF:%.3f," % _HLS_SEG_DURATION)
     lines.append(_hls_segment_url(base_path, "ph", index, sign_url))
```

对应测试会断言占位分片之间 discontinuity 数量为分片数减一；候选 diff 下该模块 66 项测试通过、2 项跳过。它是基于重复 TS 时间戳重置的诊断修复，尚未证明能消除 MPV Shim 后续的 live-edge 缓冲，因此不作为已验证修复。PR #50（head `804962c`）正在编辑同一个清单函数并跑 CI，所以此 diff 暂留档，等 PR #50 合并后再 rebase、重做真实客户端验收并决定是否单独开修复 PR。

## 复现方式摘要

从临时 Jellyfin 数据副本启动 12.4.0 和 placeholder fixture，Playwright 驱动 Jellyfin Web/Vue，Jellyfin MPV Shim 经 jfproxy 注册并由隔离会话发送 PlayTo。profile 摘录、playlist/segment 状态、Hls.js 请求耗时与 mpv IPC 进度均已脱敏；没有保存 token、cookie 或完整带 query 的 URL。Web 和 MPV Shim 播放通过；Vue 的 `live.m3u8` 超时根因已定位为服务端处理增长中的无 ENDLIST HLS playlist。
