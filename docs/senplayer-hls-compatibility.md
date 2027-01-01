# 三方 Jellyfin 客户端 HLS 点播兼容

## 兼容调整

`PlaybackInfo` 归一化现在把视频 `DirectPlayProfile` 中缺省的
`VideoCodec` 或 `AudioCodec` 列表视为该流类型未设限制。客户端若显式给出
codec 列表，仍须包含 H.264 与 AAC 才会把占位 HLS 源标成可直放。`hls` 与
`m3u8` 两种容器名继续兼容。

这覆盖了只声明 HLS 容器、没有枚举 codec 能力的原生客户端 profile。
Jellyfin Web 的浏览器 profile 会明确列出 H.264/AAC，仍按原路径工作。

## 本地 Jellyfin 12.4.0 验收

测试使用本机临时 Jellyfin 12.4.0，数据目录为
`/tmp/anifin-senplayer-validation`。媒体库只有一个临时 `.strm` 测试条目，
指向本地 HLS fixture；没有访问生产 Jellyfin 地址或媒体库。

探针向 `POST /Items/{id}/PlaybackInfo` 发送视频 `DirectPlayProfile`：
`Container=m3u8`、`Type=Video`，codec 字段缺省；同时提供 TS/H.264/AAC 的
HLS streaming profile。这是对“客户端声明可播放 HLS 容器，但不声明 codec
列表”请求形状的协议探针，**不是从 SenPlayer app 抓取的网络包**。

| 响应 | Container | MediaStreams | DirectPlay / DirectStream | 转码字段 |
| --- | --- | --- | --- | --- |
| Jellyfin 12.4.0 原始 PlaybackInfo | `strm` | 空 | false / false | 支持，且有 URL |
| 同请求经过 Anifin `jfproxy` | `m3u8` | Video H.264、Audio AAC | true / true | 支持，URL 保留 |

HLS 请求返回 HTTP 200，`Content-Type: application/vnd.apple.mpegurl`，master
playlist 声明了 H.264/AAC variant。Jellyfin 返回的 HLS 转码 URL 也实际返回
了 HTTP 200 的 HLS playlist。经代理的 PlaybackInfo 只返回一个 source，且
Anifin 自有流地址已签名。

## 回归测试

`tests/test_playback_urls.py` 覆盖 codec 字段全缺省和只设置一个 codec 字段
的 HLS profile。已有负向用例继续确认显式不兼容的 codec profile 会关闭
DirectPlay 与 DirectStream。

## Jellyfin 源码参考

- [jellyfin-web playbackmanager.js](https://github.com/jellyfin/jellyfin-web/blob/master/src/components/playback/playbackmanager.js)：构造 `DeviceProfile` 并将它随 `PlaybackInfo` POST 发送。
- [Jellyfin DynamicHlsController.cs](https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/DynamicHlsController.cs)：提供 `Videos/{itemId}/main.m3u8` HLS 播放清单并消费 HLS/转码参数。
- [Jellyfin ItemsController.cs](https://github.com/jellyfin/jellyfin/blob/master/Jellyfin.Api/Controllers/ItemsController.cs)：按请求的播放 profile 生成媒体源决策。

## 客户端验证范围

SenPlayer 是 Apple 平台 app，本机 Linux 环境没有安装它。当前证据来自真实
Jellyfin 服务端与 Anifin 代理，profile 使用的是上述容器级 HLS 探针形状；
SenPlayer 实际 profile 字段仍需在 Apple 设备上抓取后确认。
