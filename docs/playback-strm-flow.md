# 点播 `.strm` 流程：可配置超时与提示流兜底

## 实际流程

1. 播放器向 Jellyfin 请求播放信息或媒体流；Anifin `jfproxy` 反代请求并将 Anifin 媒体 URL 改写为签名 URL。Jellyfin 本地读取 `.strm` 内容，Anifin 不会再向 Jellyfin HTTP 拉取 `.strm` 正文。
2. 真实 `.strm` 可用时返回真实地址。direct 模式的鉴权、Item Path、地址解析和 Range `0-0` 探测共用 `playback_direct_budget_seconds` deadline，默认 20 秒，可配置为 1–120 秒；失败或超时回退 Anifin 流代理。探测只校验上游响应头（最多 1 秒），不等待响应体首字节：302 之后由播放器直接向真实上游取流，服务端若在此等待首字节会让同一段上游启动耗时被计算两次。探测超时按可用处理并乐观返回 302，HTTP 失效错误（401/403/404/410/412）仍刷新直链后重试一次。
3. placeholder 没有真实 `.strm` 时，点播入队在后台执行，播放请求不做同步下载。非 B 站来源刷新仍由 `collect_sources` 并行查询，最多 6 个站点任务；B 站候选由独立扩展处理。没有“先非 B 站、再 B 站”的优先保证。
4. placeholder 请求从入口开始共用 `placeholder_request_seconds` deadline，默认 20 秒，可配置为 1–120 秒；`placeholder_wait_seconds` 默认等待 3 秒，可配置为 0–120 秒，设为 0 时不等待，两种点播模式通用：过了这个时间还没取到真实视频就播占位视频（HLS 播占位流，wait 播等待片段）。配置/状态读取、等待真实文件和动态提示生成都受请求 deadline 约束；任一调用超时或抛异常时，立即使用内置通用 MP4。等待超时后不会额外延长请求 deadline；默认 20 秒请求预算在 3 秒等待后仍余 17 秒用于状态刷新和提示视频生成，若预算已耗尽则直接回退内置通用 MP4。动态提示依次尝试长片段、短片段和缓存片段；长片段按 1/30 fps 编码（保持 4 小时时长），缓存 key 忽略下载进度百分比变化，避免同一作品反复重生成。下载任务继续在后台进行。
5. 如果真实 `.strm` 在等待期内到达，当前请求 302 到真实流；提示 MP4 已经返回后，后续 Range 请求会重新检查真实地址并尝试 302 切换。

一次点播仍只按现有选择逻辑选一个可下载候选。下载失败不会自动换到下一来源。用户重复点击由播放触发节流与下载任务去重保护。

## 点播模式（`vod_mode`）

- 设置页「内置媒体服务 → 点播模式」提供两个值：`hls`（默认，先按占位等待超时等待真实视频，超时播占位流、就绪后自动续播）和 `wait`（等待真实视频模式，超时播等待片段，仍可选）。旧配置缺少 `vod_mode` 或值非法时按 `hls` 读取/保存，显式保存的 `wait` 保持不变。
- 两种点播模式通用 `placeholder_wait_seconds`：过了这个时间还没取到真实视频就播占位视频（HLS 播占位流，wait 播等待片段）。设置页中该项与「点播模式」并排显示在「内置媒体服务」面板内。
- `hls` 模式：真实 `.strm` 已可用时保持原生 302（已有视频路径不变，不等待）；尚未就绪时先按 `placeholder_wait_seconds` 等待（与 `placeholder_request_seconds` 共用请求 deadline），等待期内真实视频就绪直接 302，超时才在同一占位 URL 返回 HLS manifest（`application/vnd.apple.mpegurl`），后台触发播放事件与下载队列，并播放占位 TS 分片（约 1 秒一片，H.264 + 静音 AAC）。HEAD 请求不等待且不创建持久会话。
- HLS 占位状态文案有限集合：`status_for()` 中的标题、集数、错误详情等动态字段映射为固定状态文案（如「正在搜索片源…」「正在准备播放」「尚未下载，请重新点击播放」「已提交单集试看下载，正在等待开始」「试看下载未能开始，请稍后重新点击播放」「正在准备下载整季」「本季下载任务进行中」「视频整理失败，等待重试」「115 离线已完成，等待定位视频」「夸克离线下载完成，等待文件就绪」「懒猫下载器下载中」等），进度文案使用固定模板（「下载中 %d%%」「115 离线下载 %d%%」「夸克离线下载 %d%%」「夸克离线下载中 %d%%」「懒猫下载器下载 %d%%」「B站直下 %d%%」）并按 10% 一档（0、10、…、100）分档。
- 默认 `placeholder_hls_subtitles=true` 时，占位画面是缓存的静态深色循环 spinner，作品名/集数/状态与精确下载进度通过每秒更新的单行 WebVTT 字幕显示；`placeholder_hls_subtitles=false` 时回退上述有限文案集合的 1s TS 文本分片。应用启动时（`initialize_background`）在后台调用 `hls_prewarm_async()`，预生成有限文案对应的 1s TS 分片写入 `hls-ph-*` 缓存，不阻塞请求线程；播放时优先命中缓存，未覆盖的文案仍回退 `_hls_kick_placeholder_ts` 按需生成且不报错。`_trim_hls_ph_cache` 保护预生成分片，不因普通分片数量增长而删除它们。每次刷新 manifest 都会更新当前状态；后台继续触发下载。HEAD 请求不持久化 HLS 会话，后续 GET 触发播放事件通知和队列（不等待超时）。
- 真实 `.strm` 就绪后，服务端用 ffmpeg 探测并生成真实 TS 分片（H.264 视频流复制，首条音轨转码为 AAC 48k stereo），在同一 manifest 追加 `#EXT-X-DISCONTINUITY` 与真实分片，完成后追加 `#EXT-X-ENDLIST`。活动 HLS 会话不会中途 302；真实视频在首次请求时已可用则保持现有原生 302。
- 复杂片源（非 H.264、多音轨、内嵌字幕）或 ffmpeg 探测/分片失败时，回退 `wait` 路径（真实可用时原生 302，否则提示 MP4），不返回 500/502；**已开始的活动 HLS 会话回退时只在当前 manifest 追加 `#EXT-X-ENDLIST` 结束，不切换为 MP4、不中途 302**，下次播放按 `wait` 路径处理。
- HLS 分片与 manifest 使用同一签名/合法路径校验；占位分片和真实分片均支持 Range 与 HEAD。真实分片缓存和会话最多保留 4 小时，结束后清理临时目录；缓存目录下过期的 `hls-*` 临时目录会在启动/定时清理（活动会话目录除外）。
- 显式 `vod_mode=wait` 时，真实视频未就绪的占位请求优先使用随包的 `app/assets/placeholder-wait-spinner.mp4`（纯黑底、320×180、12 fps、20 分钟），无需运行时调用 ffmpeg；资源缺失或 MP4 文件结构无效时回退原有 ffmpeg 生成路径，不烧录作品/集数/状态文字。播放器经 Jellyfin 代理请求占位条目的 VTT/ASS 字幕流时，代理保持 chunked 字幕响应打开，每秒重新读取任务状态并追加带作品名、集数/集名、状态和精确进度的 cue，不创建字幕文件。真实视频一旦就绪，当前刷新流结束，后续字幕请求恢复转发给 Jellyfin；非占位条目与没有活动 wait 占位会话的请求完全走原代理路径。
- wait 占位字幕会话按签名 claims 中的 item/user 与 JF token 解析出的真实用户绑定（用户 ID 归一化比较，缺失即拒绝），代理在拦截前通过 `/Users/Me` 校验身份；cue 时间戳按单调时钟推进并保持到下一条 cue 接续，刷新异常重试、断开或结束后清理会话，并受会话 TTL、最长 4 小时及最大 cue 数限制。字幕流响应带 `X-Accel-Buffering: no` 与 `no-transform`。若无法注册字幕会话（直连 `/v/placeholder/`、缺少签名 claims、作品信息暂不可用或 Range 续播），wait 模式回退带状态文字的长片段 `_prompt_clip`，不会只剩无文字 spinner。

## 兜底边界

状态、配置、播放事件、等待和动态生成过程的异常不应直接返回 500/502。慢状态读取与动态生成最多占用 8 个后台 worker；请求线程最多等到对应的可配置 deadline。每个点播请求生成独立 trace，并按阶段记录耗时；日志只输出 trace、stage 和耗时，不记录鉴权信息或请求 URL。真实视频链路覆盖签名校验/分发（`signed_verify`、`signed_total`）、JF 鉴权与 PlaybackInfo/Item Path（`jellyfin_user`、`playback_info`、`item_path`）、STRM 读取（`source_file`）、网盘解析与探测（`resolve_url`、`url_probe`）、代理取流（`open_stream`、`stream_first_chunk`、`proxy_total`）、本地文件（`local_open`、`local_first_chunk`、`local_total`）以及 JF 回落转发（`jf_headers`、`jf_body`、`jf_first_chunk`）；302 之后的拉流发生在播放器侧，不在服务端 trace 内。应用随包带有一个通用提示 MP4；动态长片段、短片段和缓存都不可用或超时时，仍以该文件返回视频流。异常兜底画面不包含实时任务状态。

## 流程图

```mermaid
flowchart TD
    P[播放器] --> J[Jellyfin 经 jfproxy]
    J --> S[签名 URL / placeholder]
    S --> M{vod_mode}
    M -->|wait 可选| R{真实 .strm 已可用?}
    M -->|hls 默认| HW[真实未就绪时按占位等待超时等待，受请求 deadline 约束]
    HW -->|等待期内就绪| D
    HW -->|超时仍未就绪| H[返回 HLS manifest + 占位分片/字幕]
    H --> HR{真实 .strm 就绪且片源兼容?}
    HR -->|是| HS[追加 DISCONTINUITY + 真实分片 + ENDLIST]
    HR -->|复杂片源 / ffmpeg 失败| G
    HR -->|尚未就绪| H
    R -->|是| D[302 真实流]
    R -->|否| Q[后台入队一个候选]
    Q --> W[等待真实文件，受请求 deadline 限制]
    W -->|真实文件到达| D
    W -->|超时 / 异常 / 队列失败| G[长提示 MP4]
    G -->|生成失败| F[短提示 MP4]
    F -->|生成失败| C[可用缓存 MP4]
    C --> V[返回提示视频流]
    C -.缓存不可用.-> E[内置通用 MP4]
    E --> V
    G --> V
    F --> V
    V -->|后续 Range 检查到真实文件| D
    X[非 B 站刷新并发最多 6] -.异步.-> Q
    B[B 站独立扩展] -.异步.-> Q
```

![点播可配置超时、trace 分阶段耗时与提示流兜底](playback-strm-flow.svg)

## 关键代码

- `app/placeholder.py` 与 `app/assets/placeholder-fallback.mp4`: 可配置请求 deadline、状态异常兜底、提示 MP4 回退和 Range 后续切换。
- `app/direct_stream.py`、`app/timing.py`: direct 检查共享可配置 deadline，探测只读响应头且超时不阻塞 302，并输出 trace 阶段耗时。
- `app/playback_urls.py`、`app/proxy.py`、`app/lazy_drive.py`、`app/jfproxy.py`: 签名分发、代理取流、本地文件与 JF 回落的阶段耗时。
- `app/download_manager.py`: 选单一候选并异步入队、来源刷新。
- `app/engine.py`: 非 B 站在线来源并发查询。
- `app/bili_ugc_sources.py`: B 站候选扩展。
