# 点播 `.strm` 流程：可配置超时与 HLS 占位流

## 实际流程

1. 播放器向 Jellyfin 请求播放信息或媒体流；Anifin `jfproxy` 反代请求并将 Anifin 媒体 URL 改写为签名 URL。Jellyfin 本地读取 `.strm` 内容，Anifin 不会再向 Jellyfin HTTP 拉取 `.strm` 正文。
2. 真实 `.strm` 可用时返回真实地址。direct 模式的鉴权、Item Path、地址解析和 Range `0-0` 探测共用 `playback_direct_budget_seconds` deadline，默认 20 秒，可配置为 1–120 秒；失败或超时回退 Anifin 流代理。探测只校验上游响应头（最多 1 秒），不等待响应体首字节：302 之后由播放器直接向真实上游取流，服务端若在此等待首字节会让同一段上游启动耗时被计算两次。探测超时按可用处理并乐观返回 302，HTTP 失效错误（401/403/404/410/412）仍刷新直链后重试一次。
3. placeholder 没有真实 `.strm` 时，点播入队在后台执行，播放请求不做同步下载。非 B 站来源刷新仍由 `collect_sources` 并行查询，最多 6 个站点任务；B 站候选由独立扩展处理。没有“先非 B 站、再 B 站”的优先保证。
4. placeholder 请求从入口开始共用 `placeholder_request_seconds` deadline，默认 20 秒，可配置为 1–120 秒；`placeholder_wait_seconds` 默认 3 秒，可配置为 0–120 秒，设为 0 时不等待：过了这个时间还没取到真实视频就返回占位 HLS 流。配置/状态读取、等待真实视频和占位 HLS 分片生成都受请求 deadline 约束；任一调用超时或抛异常时不返回 500/502，HLS 分片不可用时返回 503。等待超时后不会额外延长请求 deadline；默认 20 秒请求预算在 3 秒等待后仍余 17 秒用于状态刷新和占位分片生成。下载任务继续在后台进行。
5. 如果真实 `.strm` 在等待期内到达，当前请求 302 到真实流；HLS 占位流已返回后，后续 manifest 刷新与分片请求会继续检查真实地址，真实视频就绪后按 `placeholder_hls_ready_mode` 处理：`endlist` 保持占位清单与提示直到用户重新点播；`continue` 在同一 manifest 追加真实分片续播，不中途 302。

一次点播仍只按现有选择逻辑选一个可下载候选。下载失败不会自动换到下一来源。用户重复点击由播放触发节流与下载任务去重保护。

## HLS 占位流

- 统一使用 HLS 占位流，不再提供点播模式（`vod_mode`）设置；旧配置中的 `vod_mode=wait/hls` 或非法值读取时忽略并按 HLS 行为处理，不报错；设置页不再显示点播模式下拉。
- 设置页「内置媒体服务」保留 `placeholder_wait_seconds`：过了这个时间还没取到真实视频就返回占位 HLS 流（0 表示不等待）。该值仅约束等待窗口，与 `placeholder_request_seconds` 共用请求 deadline。
- 真实 `.strm` 已可用时保持原生 302（已有视频路径不变，不等待）；尚未就绪时先按 `placeholder_wait_seconds` 等待，等待期内真实视频就绪直接 302，超时才在同一占位 URL 返回 HLS manifest（`application/vnd.apple.mpegurl`），后台触发播放事件与下载队列，并播放占位 TS 分片（约 6 秒一片、连续时间戳且不逐片声明 discontinuity，H.264 + 静音 AAC）。HEAD 请求不等待且不创建持久会话。
- HLS 占位状态文案有限集合：`status_for()` 中的标题、集数、错误详情等动态字段映射为固定状态文案（如「正在搜索片源…」「正在准备播放」「尚未下载，请重新点击播放」「已提交单集试看下载，正在等待开始」「试看下载未能开始，请稍后重新点击播放」「正在准备下载整季」「本季下载任务进行中」「视频整理失败，等待重试」「115 离线已完成，等待定位视频」「夸克离线下载完成，等待文件就绪」「懒猫下载器下载中」等），进度文案使用固定模板（「下载中 %d%%」「115 离线下载 %d%%」「夸克离线下载 %d%%」「夸克离线下载中 %d%%」「懒猫下载器下载 %d%%」「B站直下 %d%%」）。默认 WebVTT 字幕保留 1% 精度；只有关闭字幕或启用旧文本视频模式时，TS 文案才按 10% 分档以匹配有限预生成集合。
- 默认 `placeholder_hls_subtitles=true`（且未启用 `placeholder_legacy_text_video`）时，占位画面是缓存的 6 秒 4K 资产直接封装的 H.264 High + 静音 AAC TS（`hls-ph-static-<版本+尺寸+时长>.ts`，资产 `app/assets/placeholder-loop.mp4`，6.0s/144 帧/单关键帧），作品名/集数/状态与精确下载进度通过单行 WebVTT 字幕显示；字幕分片为 6 秒并与视频分片 1:1 对齐（相同的 `#EXT-X-TARGETDURATION`、内容时长和分片边界，每个 VTT 的 `X-TIMESTAMP-MAP` 指向同索引重写视频分片的首个视频 PTS），遵循 Apple HLS 5.5/5.6，避免 AVPlayer/SenPlayer 因 live 字幕 target duration/时长与视频不一致而忽略字幕轨；字幕清单请求和每个 VTT 分片请求都会检查状态，会话按 0.5 秒节流；分片与视频 6 秒对齐后客户端随视频清单约每 6 秒拉取一个 VTT 分片并更新状态/进度，不依赖单独的视频清单重载频率（mpv/curl 验证；SenPlayer 真机未验证）。VTT 分片响应使用 no-store。`placeholder_hls_subtitles=false` 或 `placeholder_legacy_text_video=true` 时回退上述有限文案集合的 6s TS 文本分片（H.264 Baseline）。应用启动时（`initialize_background`）在后台调用 `hls_prewarm_async()`：默认模式只预生成该尺寸对应的资产占位分片，文本模式预生成有限文案集合对应的 6s TS 分片（`hls-ph-<版本+尺寸+时长+文案>.ts`），均写入 `hls-ph-*` 缓存且不阻塞请求线程；播放时优先命中对应模式的缓存，未覆盖的文案仍回退 `_hls_kick_placeholder_ts` 按需生成且不报错。`_trim_hls_ph_cache` 保护预生成分片，不因普通分片数量增长而删除它们。每次刷新 manifest 都会更新当前状态；后台继续触发下载。HEAD 请求不持久化会话。
- 占位画面默认使用内置 6 秒 4K H.264 High Level 5.1 资产（3840×2160、24fps、144 帧、yuv420p、单关键帧、无音轨；直接作为 6 秒分片并配静音 AAC 立体声）。旧配置遗留的 `placeholder_video_width=640` / `placeholder_video_height=360` 组合在默认资产/WebVTT 字幕模式会迁移/忽略为 3840×2160（4K 直接 `-c:v copy`；其他显式自定义尺寸仍按比例缩放转码为 High profile），`placeholder_hls_subtitles=false` 文本分片模式则保留显式尺寸（H.264 Baseline 文本 TS；文本分片缓存键含尺寸、版本与分片时长，不跨分辨率命中），未设置的配置项继承 4K 默认值。4K 占位分片要求播放器支持 H.264 High L5.1；`placeholder_hls_ready_mode=continue` 严格校验真实视频的 H.264 参数与分辨率同占位 master 一致，4K 默认下不易满足，可显式设置其他自定义尺寸（如 1280×720）或改用默认 `endlist`（legacy 文本模式仍可 640×360）。
- 「HLS 真实就绪处理」由顶层配置 `placeholder_hls_ready_mode` 选择（设置页「HLS 真实就绪处理」，默认 `endlist`；老配置缺省或非法值读取/保存取默认值，不报错）。两种模式均在真实 `.strm` 写好、`_find_real_url` 能直出（直连模式等直连链接可拿到或 fallback 可播）后触发就绪处理：
  - `endlist`（默认，提示后结束）：占位 HLS 会话不用 ffmpeg 切真实视频分片、不追加真实分片边界；占位分片跨分片使用连续时间戳与连续性计数器，不输出 `#EXT-X-DISCONTINUITY`（仅真实分片边界输出）。真实视频就绪后字幕流持续提示「视频已就绪，请重新点击播放」，视频与字幕 manifest 不追加 `#EXT-X-ENDLIST`，保持内置占位视频画面直到用户手动返回并重新点播；重新点播请求会丢弃保持中的占位会话并走已有真实视频原路径（302 直连或原路径）。
  - `continue`（续播）：服务端用 ffmpeg 探测并生成真实 TS 分片（`-c:v copy`，首条音轨转码为 AAC 48k stereo），在同一 manifest 追加 `#EXT-X-DISCONTINUITY` 与真实分片，完成后追加 `#EXT-X-ENDLIST`；活动 HLS 会话不中途 302，真实 `.strm` 已可用时首次请求仍保持原生 302。该模式严格校验真实 H.264 参数与占位 master 一致（4K 默认对应 H.264 High L5.1 与 3840×2160），不满足时按复杂片源回退 `ENDLIST` 结束；`continue` 模式结束/fallback/real_done 时冻结占位分片数量，`ENDLIST` 输出后清单稳定不再追加分片，已发布 6 秒占位分片最多再播约 12 秒。
- 复杂片源（非 H.264、多视频、多音轨、内嵌字幕）或 ffmpeg/ffprobe 不可用/就绪检查失败时：`endlist` 模式不追加 `#EXT-X-ENDLIST`、不切换为其它格式，保持占位流与「视频已就绪，请重新点击播放」提示等待用户重新点播，重新点播后走真实原路径；`continue` 模式额外严格校验真实视频的 H.264 Profile/Level/参数与分辨率同占位 master 一致（`require_placeholder_format=True`），不匹配也触发 fallback：冻结占位分片并只在当前活动 manifest 追加 `#EXT-X-ENDLIST` 立即结束（已发布占位分片最多再播约 12 秒），不中途 302，下次播放重新检查真实视频或按原路径播放。
- HLS 分片与 manifest 使用同一签名/合法路径校验；占位分片和 `continue` 模式真实分片均支持 Range 与 HEAD。会话最多保留 4 小时，`endlist` 模式就绪保持中的会话同样按空闲 TTL 清理以避免累积，清理时释放临时目录（`continue` 真实分片缓存与 `hls-*` 目录）；`endlist` 模式不生成真实分片缓存或临时目录。
- 已移除旧 wait 模式的提示 MP4 与 JF 字幕流代理拦截；占位字幕统一通过 HLS WebVTT 轨道刷新。

## Jellyfin Web 对 HLS 占位字幕的限制

在本地隔离环境用 Jellyfin Server/Web 12.4.0 和浏览器验证了 Anifin 占位 `.strm` 的字幕链路。Jellyfin Web 请求服务端生成的 `/Videos/{itemId}/master.m3u8`；默认播放请求进入 Jellyfin FFmpeg HLS 转码，命令带 `-sn`，并记录 `Can't support the subtitle(uri: .../hls/subs.m3u8)`。Jellyfin 返回给 Web 的 master 不含 `#EXT-X-MEDIA`，Chromium 的 `video.textTracks` 为空，因此 Web 没有可自动选择的轨道。

测试也添加过与 `.strm` 同名的本地外挂 `.vtt`。Jellyfin `PlaybackInfo` 能把外挂 VTT 列为独立字幕流，但 Web 播放仍走服务端生成的 master，浏览器未请求字幕文件且没有 text track；对应 FFmpeg 日志排除了字幕流（`-map -0:s`）。把上游 HLS 声明改为 `LANGUAGE="zh"` 也没有改变结果。PlaybackInfo 报告支持 direct play，但这次 Jellyfin Web 实际播放仍创建了 FFmpeg HLS 转码任务，没有观察到 direct play 请求。

这些证据说明，在这套 Jellyfin 12.4.0 + Web 播放路径中，上游 HLS WebVTT 会在服务端转码/重封装时丢失；同目录外挂 VTT 虽能被服务端索引，也没有自动进入 Web 播放轨道。它们不能证明所有 Jellyfin 12.4 客户端和配置都会对任意 `.strm` 一律添加 `-sn`。目前 Anifin 仍提供 HLS WebVTT，未实现对 Jellyfin Web 的动态状态字幕兼容；避免把“JF 默认显示状态字幕”描述为已支持。复现时检查 Jellyfin 日志里的 FFmpeg 命令、`Can't support the subtitle` 警告，以及 Web master 是否含 `#EXT-X-MEDIA`。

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
    HR -->|复杂片源 / ffmpeg 不可用| E[仅 continue：ENDLIST 结束当前占位会话]
    HR -->|是| RM{placeholder_hls_ready_mode}
    RM -->|endlist 默认| HS[保持占位视频 +「视频已就绪，请重新点击播放」；不写 ENDLIST；重新点播 302]
    RM -->|continue| HC[追加 DISCONTINUITY + 2s 真实分片 → ENDLIST]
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
