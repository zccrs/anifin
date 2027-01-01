# 点播 `.strm` 流程：可配置超时与 HLS 占位流

## 实际流程

1. 播放器向 Jellyfin 请求播放信息或媒体流；Anifin `jfproxy` 反代请求并将 Anifin 媒体 URL 改写为签名 URL。Jellyfin 本地读取 `.strm` 内容，Anifin 不会再向 Jellyfin HTTP 拉取 `.strm` 正文。
2. 真实 `.strm` 可用时返回真实地址。direct 模式的鉴权、Item Path、地址解析和 Range `0-0` 探测共用 `playback_direct_budget_seconds` deadline，默认 20 秒，可配置为 1–120 秒；失败或超时回退 Anifin 流代理。探测只校验上游响应头（最多 1 秒），不等待响应体首字节：302 之后由播放器直接向真实上游取流，服务端若在此等待首字节会让同一段上游启动耗时被计算两次。探测超时按可用处理并乐观返回 302，HTTP 失效错误（401/403/404/410/412）仍刷新直链后重试一次。
3. placeholder 没有真实 `.strm` 时，点播入队在后台执行，播放请求不做同步下载。非 B 站来源刷新仍由 `collect_sources` 并行查询，最多 6 个站点任务；B 站候选由独立扩展处理。没有“先非 B 站、再 B 站”的优先保证。
4. placeholder 请求从入口开始共用 `placeholder_request_seconds` deadline，默认 20 秒，可配置为 1–120 秒；`placeholder_wait_seconds` 默认 3 秒，可配置为 0–120 秒，设为 0 时不等待：过了这个时间还没取到真实视频就返回占位 HLS 流。配置/状态读取、等待真实视频和占位 HLS 分片生成都受请求 deadline 约束；任一调用超时或抛异常时不返回 500/502，HLS 分片不可用时返回 503。等待超时后不会额外延长请求 deadline；默认 20 秒请求预算在 3 秒等待后仍余 17 秒用于状态刷新和占位分片生成。下载任务继续在后台进行。
5. 如果真实 `.strm` 在等待期内到达，当前请求 302 到真实流；HLS 占位流已返回后，后续 manifest 刷新与分片请求会继续检查真实地址，真实视频就绪后在同一 manifest 追加真实分片续播，不中途 302。

一次点播仍只按现有选择逻辑选一个可下载候选。下载失败不会自动换到下一来源。用户重复点击由播放触发节流与下载任务去重保护。

## HLS 占位流

- 统一使用 HLS 占位流，不再提供点播模式（`vod_mode`）设置；旧配置中的 `vod_mode=wait/hls` 或非法值读取时忽略并按 HLS 行为处理，不报错；设置页不再显示点播模式下拉。
- 设置页「内置媒体服务」保留 `placeholder_wait_seconds`：过了这个时间还没取到真实视频就返回占位 HLS 流（0 表示不等待）。该值仅约束等待窗口，与 `placeholder_request_seconds` 共用请求 deadline。
- 真实 `.strm` 已可用时保持原生 302（已有视频路径不变，不等待）；尚未就绪时先按 `placeholder_wait_seconds` 等待，等待期内真实视频就绪直接 302，超时才在同一占位 URL 返回 HLS manifest（`application/vnd.apple.mpegurl`），后台触发播放事件与下载队列，并播放占位 TS 分片（约 1 秒一片，H.264 + 静音 AAC）。HEAD 请求不等待且不创建持久会话。
- HLS 占位状态文案有限集合：`status_for()` 中的标题、集数、错误详情等动态字段映射为固定状态文案（如「正在搜索片源…」「正在准备播放」「尚未下载，请重新点击播放」「已提交单集试看下载，正在等待开始」「试看下载未能开始，请稍后重新点击播放」「正在准备下载整季」「本季下载任务进行中」「视频整理失败，等待重试」「115 离线已完成，等待定位视频」「夸克离线下载完成，等待文件就绪」「懒猫下载器下载中」等），进度文案使用固定模板（「下载中 %d%%」「115 离线下载 %d%%」「夸克离线下载 %d%%」「夸克离线下载中 %d%%」「懒猫下载器下载 %d%%」「B站直下 %d%%」），百分比按 10% 分档。
- 默认 `placeholder_hls_subtitles=true` 时，占位画面是缓存的静态黑底循环 spinner，作品名/集数/状态与精确下载进度通过每秒更新的单行 WebVTT 字幕显示；`placeholder_hls_subtitles=false` 时回退上述有限文案集合的 1s TS 文本分片。应用启动时（`initialize_background`）在后台调用 `hls_prewarm_async()`，预生成有限文案对应的 1s TS 分片写入 `hls-ph-*` 缓存，不阻塞请求线程；播放时优先命中缓存，未覆盖的文案仍回退 `_hls_kick_placeholder_ts` 按需生成且不报错。`_trim_hls_ph_cache` 保护预生成分片，不因普通分片数量增长而删除它们。每次刷新 manifest 都会更新当前状态；后台继续触发下载。HEAD 请求不持久化会话。
- 真实 `.strm` 就绪后，服务端用 ffmpeg 探测并生成真实 TS 分片（H.264 视频流复制，首条音轨转码为 AAC 48k stereo），在同一 manifest 追加 `#EXT-X-DISCONTINUITY` 与真实分片，完成后追加 `#EXT-X-ENDLIST`。活动 HLS 会话不会中途 302；真实视频在首次请求时已可用则保持现有原生 302。
- 复杂片源（非 H.264、多音轨、内嵌字幕）或 ffmpeg 探测/分片失败时，已开始的活动 HLS 会话只在当前 manifest 追加 `#EXT-X-ENDLIST` 结束，不切换为其它格式、不中途 302；下次播放重新检查真实视频。
- HLS 分片与 manifest 使用同一签名/合法路径校验；占位分片和真实分片均支持 Range 与 HEAD。真实分片缓存和会话最多保留 4 小时，结束后清理临时目录；缓存目录下过期的 `hls-*` 临时目录会在启动/定时清理（活动会话目录除外）。
- 已移除旧 wait 模式的提示 MP4 与 JF 字幕流代理拦截；占位字幕统一通过 HLS WebVTT 轨道刷新。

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
    H --> HR{真实 .strm 就绪且片源兼容?}
    HR -->|是| HS[追加 DISCONTINUITY + 真实分片 + ENDLIST]
    HR -->|复杂片源 / ffmpeg 失败| E[ENDLIST 结束当前占位会话]
    HR -->|尚未就绪| H
    X[非 B 站刷新并发最多 6] -.异步.-> Q
    B[B 站独立扩展] -.异步.-> Q
```

![点播可配置超时、trace 分阶段耗时与 HLS 占位流](playback-strm-flow.svg)

## 关键代码

- `app/placeholder.py`: 可配置请求 deadline、HLS 占位流/字幕刷新、真实分片续播与状态异常兜底。
- `app/direct_stream.py`、`app/timing.py`: direct 检查共享可配置 deadline，探测只读响应头且超时不阻塞 302，并输出 trace 阶段耗时。
- `app/playback_urls.py`、`app/proxy.py`、`app/lazy_drive.py`、`app/jfproxy.py`: 签名分发、代理取流、本地文件与 JF 回落的阶段耗时。
- `app/download_manager.py`: 选单一候选并异步入队、来源刷新。
- `app/engine.py`: 非 B 站在线来源并发查询。
- `app/bili_ugc_sources.py`: B 站候选扩展。
