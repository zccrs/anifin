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

但这次第三方客户端**没有通过播放验收**：Chromium `<video>` 在等待后仍为 `readyState=0`、`paused=true`、`currentTime=0`、尺寸 `0×0`。在临时 Vue checkout 中把条目详情 DTO 的 `SupportsDirectPlay`/`SupportsDirectStream` 改为 false 后，Vue 才从原生 `src` 路径切到 Hls.js 并解析出 1 个 level；随后的 `live.m3u8` level load 多次 timeout，仍未开始播放。该改动只用于定位，不是 Anifin 代码变更。

定位到的行为差异：PlaybackInfo 对这个 profile 正确报告不支持 HLS DirectPlay；但 Vue 播放器的分支判断使用先前 `/Items` 响应中的 `currentMediaSource.SupportsDirectPlay`，而不是 PlaybackInfo source 的 profile-aware 标志。未修改 DTO 时 Vue 把 `stream.hls` 指派给 Chromium 原生 video；Chromium 不支持原生 HLS。用临时 flag override 后，Hls.js 能解析 Anifin/Jellyfin 返回的 master playlist，但 level 加载超时。证据不足以将此归因于 Anifin 的 profile 归一化代码，也没有将第三方源码改动冒充通过；本节记录的是可复现失败和待修处。

## 复现方式摘要

从临时 Jellyfin 数据副本启动 12.4.0，启动占位 fixture 后，分别在 Playwright Chromium 中运行 Jellyfin Web 和 Jellyfin Vue，连接隔离实例并登录临时用户。客户端发出的 PlaybackInfo POST 均经过本 worktree `jfproxy`；浏览器将 `/v/placeholder/...` 媒体请求路由到本地 fixture 的 `127.0.0.1:8787`。采集结果只保留 profile/媒体字段与状态，不保存 token、cookie 或完整带 query 的 URL。Web 播放通过；Vue 当前未通过播放验收，故整体第三方客户端验收仍未完成。
