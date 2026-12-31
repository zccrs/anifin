# 点播 `.strm` 代理流程：现状与 7 步设想核对

核对基于当前代码。这里的“代理收到 `.strm`”需要拆成两类请求：Jellyfin `PlaybackInfo/stream` 等 API 请求由 `jfproxy` 反代；播放器随后请求 Jellyfin 暴露的媒体流路径；如果 `.strm` 指向 Anifin 占位 URL，则进入占位处理器。普通 `.strm` 文件内容由 Jellyfin 本地读取，代理不会先单独 GET `.strm` 文件正文。

## 现状流程图

```mermaid
flowchart TD
    P[播放器请求 PlaybackInfo / stream] --> J[Jellyfin]
    J -->|请求经 /jellyfin 入口| A[Anifin jfproxy]
    A -->|反代| J
    J -->|MediaSources / stream 路径| A
    A -->|改写 Anifin 媒体 URL 为签名 URL| P
    P -->|请求签名流 URL| S[Anifin signed URL]
    S --> D{真实云盘地址且 direct 模式?}
    D -->|是| V[鉴权 + 读取 Jellyfin item Path 对应的本地 .strm]
    V --> C[解析地址、允许 host/provider、解析直链并发起 Range 0-0 探测]
    C -->|探测通过| R[302 返回云盘 HTTPS 直链]
    C -->|不通过| F[回退 Anifin 代理流]
    D -->|否 / 占位地址| H{占位 URL?}
    H -->|否| F
    H -->|是| O[placeholder.serve: 查真实 .strm/来源状态]
    O -->|已有真实 URL| R2[302 到真实流（可签名）]
    O -->|没有真实 URL| Q[后台触发单集试看/追番下载入队]
    Q --> X[并行后台来源刷新：collect_sources；最多 6 个站点任务并发]
    X -->|刷新结果写 sources sidecar；必要时尝试兜底入队| E[现有 sidecar 选一个可下载候选]
    E -->|选到| N[离线下载任务异步运行]
    E -->|没选到 / 入队失败| W[等待/返回动态生成提示 MP4]
    N -->|10 秒内真实 .strm 可用| R2
    N -->|等待满 placeholder_wait_seconds（默认 10 秒）| W
    W -->|后续 Range 请求可检测到真实 URL 后切换| R2
```

![现状流程图](playback-strm-flow.svg)

## 对照老大设想的 7 步

| 步骤 | 判断 | 当前行为与证据 |
|---|---|---|
| 1. 播放器从 Jellyfin 请求 strm | 部分一致 | 播放器请求 Jellyfin 的播放 API/媒体流；Jellyfin 读取本地 `.strm`。不是代理直接接到“取 `.strm` 正文”的请求。入口在 `app/main.py` 路由及 `app/jfproxy.py:proxy`。 |
| 2. 代理拦截请求 | 一致（经反代） | `/jellyfin` 请求由 `jfproxy.proxy` 转发 Jellyfin。启用 direct 模式且满足流请求条件时，`direct_stream.redirect_target` 會提前嘗試直連；PlaybackInfo JSON 的 Anifin URL 由 `playback_urls.rewrite` 改写。 |
| 3. 并行：从 Jellyfin 取 `.strm` + 触发来源刷新，刷新不阻塞 | 不一致/表述需修正 | 代理不会再向 Jellyfin 请求 `.strm` 文件正文。对占位播放，`playback_urls.serve` 单独后台触发 `on_placeholder_playback`；占位请求也会后台入队。`enqueue_trial_episode` 启动 `_refresh_sources_detached` 后继续读已有 sidecar、选源和入队，在线刷新不等待。刷新按作品/季去重，冷却 TTL，见 `app/download_manager.py:515-574,697-748`。 |
| 3a. 优先非 B 站来源，多平台并行 | 非 B 站并发，B 站不在这条刷新中 | `engine.collect_sources` 对启用的内置/RSS 来源用 `ThreadPoolExecutor(max_workers=min(6, len(jobs)))` 并发。点播会过滤 B 站 direct/offline 不适用候选；B 站扩展来自 `BUS.expand_and_persist` 的独立处理，并非该后台 `collect_sources` 的优先刷新队列。没有“先非 B 站再 B 站”的顺序保证。见 `app/engine.py:955-1006`、`app/download_manager.py:734-746`。 |
| 4. 拿真实 strm，检查连接和文件存在，再返回直连 | 部分一致 | direct 模式下读取的是 Jellyfin Item `Path` 映射到共享卷里的 `.strm`（`direct_stream._source_file`），不是从 Jellyfin HTTP 拉文件；检查 URL 属于允许 host/provider、解析云盘直链，并以 `Range: bytes=0-0` 请求验证响应/至少一个字节。没有单独对云盘目录做“文件存在”查询；实际取流失败另有真实 `.strm` 降级占位处理（`proxy.py`）。非 direct 模式走 Anifin 流代理。 |
| 5. 没有可用视频，读来源默认来源、离线下载后返回直连 | 部分一致 | 占位请求读取 sidecar，过滤不可离线的 B 站 direct 候选，按季来源完整度/评分选字幕组，再选一个集候选并入队；队列异步下载，完成写真实 `.strm`。未找到候选时会报错/提示，不会同步等待下载完成后再返回同一响应。见 `download_manager.enqueue_trial_episode` 和下载任务处理。 |
| 6. 失败后下一秒再走步骤 4，换下一个来源 | 不一致 | 没有请求内每秒重试、换下一个来源的循环。一次点播从候选池选一个来源并入队；刷新线程完成后若未有活动任务可再尝试一次兜底入队，但仍按选择逻辑选源，不保证排除上次来源。用户再次点击会启动新尝试。真实直链失效时 `_checked_url` 只强制重新解析同一来源一次（`direct_stream.py`），不是换源。 |
| 7. 步骤 4、5 各 10 秒，超时返回提示视频 | 部分一致 | direct 解析/Range 探测用 `direct_seconds`（默认 8 秒，配置范围 1–120），并非 10 秒总时限；Jellyfin 反代取流使用 `stream_seconds`（默认 600 秒）。占位分支等待 `placeholder_wait_seconds`（默认 10 秒）看下载能否完成，超时生成并返回提示 MP4。只对占位等待适用，不是 4/5 两步统一硬超时。见 `app/timing.py`、`app/placeholder.py:711-890`。 |

## 代码位置

- `app/main.py`: `/v/placeholder/`、`/v/signed/`、Jellyfin 代理路由。
- `app/jfproxy.py`: Jellyfin 请求反代与 PlaybackInfo JSON 改写调用。
- `app/playback_urls.py`: 媒体 URL 签名、重写，以及占位/真实 URL 路由。
- `app/direct_stream.py`: direct 模式取 Item Path、本地 `.strm` 读取、直链解析和 Range 探测。
- `app/placeholder.py`: 占位流、下载触发、10 秒等待和动态提示视频。
- `app/download_manager.py`: 点播选源、异步来源刷新、离线任务入队。
- `app/engine.py`: 在线来源并发查询。
- `app/video_manager.py`: `.strm` 解析和已有视频校验/失效降级。

## 结论与待改写项

老大设想的核心时序当前并未实现：没有“每秒换源重试”，direct 取流校验也不是完整的网盘文件存在性检查；10 秒只覆盖占位等待。上述属于行为改写，已建议拆成独立实现卡并经 hc:t2d 验收；本说明只记录现状，不改播放行为。
