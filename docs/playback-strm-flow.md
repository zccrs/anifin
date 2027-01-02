# 点播 `.strm` 流程：可配置超时与 HLS 占位流

## 实际流程

1. 播放器向 Jellyfin 请求播放信息或媒体流；Anifin `jfproxy` 反代请求并将 Anifin 媒体 URL 改写为签名 URL。Jellyfin 本地读取 `.strm` 内容，Anifin 不会再向 Jellyfin HTTP 拉取 `.strm` 正文。
2. 真实 `.strm` 可用时返回真实地址。direct 模式的鉴权、Item Path、地址解析和 Range `0-0` 探测共用 `playback_direct_budget_seconds` deadline，默认 20 秒，可配置为 1–120 秒；失败或超时回退 Anifin 流代理。探测只校验上游响应头（最多 1 秒），不等待响应体首字节：302 之后由播放器直接向真实上游取流，服务端若在此等待首字节会让同一段上游启动耗时被计算两次。探测超时按可用处理并乐观返回 302，HTTP 失效错误（401/403/404/410/412）仍刷新直链后重试一次。
3. placeholder 没有真实 `.strm` 时，点播入队在后台执行，播放请求不做同步下载。非 B 站来源刷新仍由 `collect_sources` 并行查询，最多 6 个站点任务；B 站候选由独立扩展处理。没有“先非 B 站、再 B 站”的优先保证。
4. placeholder 请求从入口开始共用 `placeholder_request_seconds` deadline，默认 20 秒，可配置为 1–120 秒；`placeholder_wait_seconds` 默认 3 秒，可配置为 0–120 秒，设为 0 时不等待：过了这个时间还没取到真实视频就返回占位 HLS 流。配置/状态读取、等待真实视频和占位 HLS 分片生成都受请求 deadline 约束；任一调用超时或抛异常时不返回 500/502，HLS 分片不可用时返回 503。等待超时后不会额外延长请求 deadline；默认 20 秒请求预算在 3 秒等待后仍余 17 秒用于状态刷新和占位分片生成。下载任务继续在后台进行。
5. 如果真实 `.strm` 在等待期内到达，当前请求 302 到真实流；HLS 占位流已返回后，后续 manifest 刷新与分片请求会继续检查真实地址，真实视频就绪后按 `placeholder_hls_ready_mode` 处理：默认 `fmp4` 将正片流式封装为渐进分片，每完成一个 2–4 秒分片立即追加到同一 manifest 续播；`endlist` 等用户重新点播；旧 `continue` 对片内 fMP4 占位同样走渐进 fMP4 续播，legacy TS 占位保留原 2 秒 TS 行为。真实分片尚未发布或续播失败时占位清单持续增长，不写 `ENDLIST`。

一次点播仍只按现有选择逻辑选一个可下载候选。下载失败不会自动换到下一来源。用户重复点击由播放触发节流与下载任务去重保护。

## HLS 占位流

- 统一使用 HLS 占位流，不再提供点播模式（`vod_mode`）设置；旧配置中的 `vod_mode=wait/hls` 或非法值读取时忽略并按 HLS 行为处理，不报错；设置页不再显示点播模式下拉。
- 设置页「内置媒体服务」保留 `placeholder_wait_seconds`：过了这个时间还没取到真实视频就返回占位 HLS 流（0 表示不等待）。该值仅约束等待窗口，与 `placeholder_request_seconds` 共用请求 deadline。
- 真实 `.strm` 已可用时保持原生 302（已有视频路径不变，不等待）；尚未就绪时先按 `placeholder_wait_seconds` 等待，等待期内真实视频就绪直接 302，超时才在同一占位 URL 返回 HLS manifest（`application/vnd.apple.mpegurl`），后台触发播放事件与下载队列，并播放 3 秒 fMP4 占位分片（6 秒 4K 素材拆成两段循环、连续 tfdt 且不逐片声明 discontinuity，H.264 + 静音 AAC；状态字幕走既有 WebVTT 轨道）。HEAD 请求不等待且不创建持久会话。
- 占位素材为 6 秒 4K H.264 视频，t=0 和 t=3 各有一个 IDR，拆成两个 3 秒关键帧对齐 fMP4 分片循环播放；分片仅包含视频与静音 AAC 音频，不再写入 `mov_text` 字幕轨。状态字幕按既有方式通过 HLS WebVTT 轨道提供（`/hls/subs.m3u8` 与对齐的 `/hls/sub/N.vtt`），并继续为 PlaybackInfo 与 JF `Stream.vtt` 提供外部状态字幕流；JF 的 `Stream.vtt` 拦截必须先通过 token/用户校验，正片开始/完成后返回就绪文案而不是旧的下载进度。状态在视频清单或下一个片段请求时检查，0.5 秒节流，因此实际 cue 更新节奏约为 3 秒。
- 真实视频就绪后，默认 `fmp4` 模式保留源视频编码，由 ffmpeg 仅按关键帧切分输出 fragmented MP4（`frag_keyframe`，不使用会切出 GOP 中间分片的 `-frag_duration`；`min_frag_duration=2s` 只合并过密关键帧），音频封装成 AAC；分片不写字幕轨，「视频已就绪」提示由既有 WebVTT 状态字幕提供。常规源 2–4 秒一片，长 GOP 源按关键帧切成更长分片、最多 12 秒；超过 12 秒的源按失败回退，不发布超过目标的片段。每个已完成的 moof+mdat 分片立即原子落盘并追加到会话，播放清单在 `#EXT-X-DISCONTINUITY` 与新的 `#EXT-X-MAP`（`init.mp4`）后只列出已完成分片，`.m4s` 编号单调递增；第一片就绪即可续播，不等待整集 remux。fMP4 会话从开始即固定 `EXT-X-TARGETDURATION` 上界（12 秒，与占位 3 秒分片共用），清单生命周期内不中途变化，不暴露未完成分片或空洞。init 与分片支持 Range/HEAD，并按 1 MiB 块发送。
- legacy 模式（`placeholder_hls_subtitles=false` 或 `placeholder_legacy_text_video=true`）的占位/真实分片扩展名、`EXT-X-MAP` 与响应 `Content-Type` 按各自真实格式判定：占位仍可为 3 秒 TS，真实 `fmp4` 续播仍使用 `init.mp4` + `.m4s` 和 `video/mp4`；旧 `continue` 的 TS 分片始终返回 `video/mp2t`。
- 已知边界：不再写入 fMP4 片内 `mov_text`/tx3g 字幕轨；ffmpeg 当前输出的 `tfdt` 为 64 位，若未来降为 32 位，长时间播放会回绕；fMP4 中途失败时已发布分片会保留并以 `ENDLIST` 结束，下一次点播恢复原路径；尚未发布任何真实分片时（探测失败、复杂片源、ffmpeg 不可用）占位与字幕清单无限增长且不写 `ENDLIST`。
- FFmpeg/mpv/ffprobe 兼容（variant switch）：FFmpeg 系 HLS demuxer 在同一媒体清单中切换 `#EXT-X-MAP` 时不会重建 MOV 上下文，因此对带 `Icy-MetaData` 或 Lavf/mpv/ffmpeg UA 的请求，master 提供 TS 兼容变体（高带宽，占位 TS + `#EXT-X-DISCONTINUITY` 后的真实 2 秒 TS 分片）与 fMP4 占位变体；FFmpeg 请求的 fMP4 init 清理 tkhd enabled 标记，使 ffmpeg/ffprobe 默认选择 TS 变体，mpv 按高带宽选择 TS 变体，不再在同一清单切换 `EXT-X-MAP`。兼容 fMP4 占位变体补 `ENDLIST` 避免 FFmpeg 映射全部流时等待；compat TS 会话固定 `continue` 模式（忽略显式 `endlist` 配置），仅接受 H.264 真实源，HEVC 在探测阶段拒绝并保持占位流继续循环，真实 TS 分片超过固定 `TARGETDURATION:12` 时在发布前失败回退；compat real WebVTT 的 MPEGTS 对齐重写后的真实 TS 首视频 PTS，避免字幕流非单调 DTS 与重复字幕事件。
- `endlist` 模式继续占位并提示重新点播；遗留 `continue` 配置在片内 fMP4 占位下走渐进 fMP4 续播，legacy TS 占位保留原 2 秒 TS 续播。正片若包含多个视频流、多音轨、内嵌字幕或编码不是 H.264/HEVC，或封装失败，且尚未发布任何真实分片时，当前会话保持占位流无限循环且不写 `ENDLIST`；fallback 后重新点播仍走真实视频路径，不改变已有真实视频的普通播放路径。

## Jellyfin Web 对 HLS 占位字幕的限制

在本地隔离环境用 Jellyfin Server/Web 12.4.0 和浏览器验证了 Anifin 占位 `.strm` 的字幕链路。Jellyfin Web 请求服务端生成的 `/Videos/{itemId}/master.m3u8`；默认播放请求进入 Jellyfin FFmpeg HLS 转码，命令带 `-sn`，并记录 `Can't support the subtitle(uri: .../hls/subs.m3u8)`。Jellyfin 返回给 Web 的 master 不含 `#EXT-X-MEDIA`，Chromium 的 `video.textTracks` 为空，因此 Web 没有可自动选择的轨道。

测试也添加过与 `.strm` 同名的本地外挂 `.vtt`。Jellyfin `PlaybackInfo` 能把外挂 VTT 列为独立字幕流，但 Web 播放仍走服务端生成的 master，浏览器未请求字幕文件且没有 text track；对应 FFmpeg 日志排除了字幕流（`-map -0:s`）。把上游 HLS 声明改为 `LANGUAGE="zh"` 也没有改变结果。PlaybackInfo 报告支持 direct play，但这次 Jellyfin Web 实际播放仍创建了 FFmpeg HLS 转码任务，没有观察到 direct play 请求。

这些证据针对旧的独立 HLS WebVTT rendition：它在特定 Jellyfin Web 路径中会丢失。当前实现已统一移除 fMP4 片内 `mov_text`/`tx3g`，状态字幕仍按既有方式通过 WebVTT 轨道与 PlaybackInfo/JF 状态字幕流保留；SenPlayer 实机复验仍待进行，不能据此声称播放端已验证通过。

## 兜底边界

状态、配置、播放事件、等待和占位分片生成过程的异常不应直接返回 500/502。慢状态读取与占位分片生成最多占用 8 个后台 worker；请求线程最多等到对应的可配置 deadline。每个点播请求生成独立 trace，并按阶段记录耗时；日志只输出 trace、stage 和耗时，不记录鉴权信息或请求 URL。真实视频链路覆盖签名校验/分发（`signed_verify`、`signed_total`）、JF 鉴权与 PlaybackInfo/Item Path（`jellyfin_user`、`playback_info`、`item_path`）、STRM 读取（`source_file`）、网盘解析与探测（`resolve_url`、`url_probe`）、代理取流（`open_stream`、`stream_first_chunk`、`proxy_total`）、本地文件（`local_open`、`local_first_chunk`、`local_total`）以及 JF 回落转发（`jf_headers`、`jf_body`、`jf_first_chunk`）；302 之后的拉流发生在播放器侧，不在服务端 trace 内。占位 HLS 分片生成失败时返回 503，不再回退其它视频格式。

## 流程图

```mermaid
flowchart TD
    P[播放器] --> J[Jellyfin 经 jfproxy]
    J --> S[签名 URL / placeholder]
    S --> R{真实 .strm 已可用?}
    R -->|是| D[302 真实流]
    R -->|否| Q[后台入队一个候选]
    Q --> W[按 placeholder_wait_seconds 等待，受请求 deadline 约束]
    W -->|等待期内就绪| D
    W -->|超时仍未就绪 / 异常| H[返回 HLS manifest + 占位分片/字幕]
    H --> HR{真实 .strm 就绪?}
    HR -->|尚未就绪| H
    HR -->|复杂片源 / ffmpeg 不可用| E[保持占位无限循环；不写 ENDLIST]
    HR -->|是| RM{placeholder_hls_ready_mode}
    RM -->|endlist 默认| HS[保持占位视频 +「视频已就绪，请重新点击播放」；不写 ENDLIST；重新点播 302]
    RM -->|continue / fmp4| HC[追加 DISCONTINUITY + 真实分片；仅真实分片发布完成后 ENDLIST]
    X[非 B 站刷新并发最多 6] -.异步.-> Q
    B[B 站独立扩展] -.异步.-> Q
```

![点播可配置超时、trace 分阶段耗时与 HLS 占位流](playback-strm-flow.svg)

## 关键代码

- `app/placeholder.py`: 可配置请求 deadline、HLS 占位流/字幕刷新、真实分片续播与状态异常兜底。
- `app/assets/placeholder-loop.mp4`: 内置 6 秒 4K H.264 High 占位资产（3840×2160、24fps、144 帧、单关键帧、无音轨），直接封装为 6 秒分片并配静音 AAC。
- `app/direct_stream.py`、`app/timing.py`: direct 检查共享可配置 deadline，探测只读响应头且超时不阻塞 302，并输出 trace 阶段耗时。
- `app/playback_urls.py`、`app/proxy.py`、`app/lazy_drive.py`、`app/jfproxy.py`: 签名分发、代理取流、本地文件与 JF 回落的阶段耗时。
- `app/download_manager.py`: 选单一候选并异步入队、来源刷新。
- `app/engine.py`: 非 B 站在线来源并发查询。
- `app/bili_ugc_sources.py`: B 站候选扩展。
