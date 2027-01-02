# HLS 占位流真实客户端验收（2027-01-02）

## 客户端与隔离环境

- 服务端：Jellyfin `12.4.0.0`，使用 `/tmp/anifin-jf-validation` 中解包的官方 server/web 包和随包 .NET 10.0.14 runtime 启动。
- 隔离实例：从旧临时实例复制 config/data 到 `/tmp/anifin-jf-client-acceptance-*`，HTTP 端口 `18196`；未改动旧实例目录，未使用生产服务。
- 占位 fixture：`hls_fixture_server.py`，仅绑定 `127.0.0.1:8787`，由本 worktree 的 `app/placeholder.py` 提供 HLS。测试项是临时 Jellyfin 库中的 `HLS Subtitle Test`。
- 客户端回退：Jellyfin Web `12.4+deb12`，在 Playwright `1.66.1` 驱动的 Chromium `161.0.8219.4` 中真实打开详情并点播放。浏览器来自 `~/.cache/ms-playwright/chromium-1260`。
- 第三方客户端尝试：Jellyfin Vue 仓库已克隆，但仓库要求 `pnpm@12.30.1`，环境没有 pnpm/corepack；npm 启动脚本引用缺失的 `/tmp/anifin-node/lib/node_modules/npm/bin/npm-cli.js`，无法构建运行。`jellyfin-mpv-shim` 通过 `uv tool run` 安装可执行入口，但 Python mpv binding 报 `Cannot find libmpv`；本机无系统 libmpv，单独解包的 `libmpv2` 还依赖未提供的 FFmpeg/SDL 等共享库。因此按环境提供的回退路径使用真实 Jellyfin Web 客户端。

## 真实 PlaybackInfo 摘录（脱敏）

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

## 播放结果

- 经 `jfproxy` 的 PlaybackInfo：HTTP 200，`Container=hls`，H.264/AAC，DirectPlay/DirectStream 均为 true。
- 客户端拉取 Jellyfin `stream.hls`：HTTP 200，`application/vnd.apple.mpegurl`。
- 占位主清单和 `video.m3u8`：HTTP 200；主清单声明 `CODECS="avc1.42c01e,mp4a.40.2"`、`RESOLUTION=640x360`。客户端读取到多个 MPEG-TS 视频分片和 VTT 字幕分片，均 HTTP 200。
- Chromium `<video>` 实测 `readyState=2`、`paused=false`、`currentTime=56.94s`、`duration=66.02s`、尺寸 `640×360`。因此客户端确实取到 HLS 并在浏览器中播放推进。

## 复现方式摘要

从临时 Jellyfin 数据副本启动 12.4.0，启动占位 fixture 后，用 Playwright 加载该实例自带的 Jellyfin Web 页面并登录临时用户。Playwright 把真实客户端发出的 PlaybackInfo POST 转发经过本 worktree `jfproxy`；浏览器继续请求该实例的播放端点，并将 `/v/placeholder/...` 媒体请求路由到本地 fixture 的 `127.0.0.1:8787`，由 fixture 实际提供 m3u8、TS 和 VTT 响应。采集结果只保留 profile/媒体字段与状态，不保存 token、cookie 或完整带 query 的 URL。
