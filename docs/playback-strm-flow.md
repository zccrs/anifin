# 点播 `.strm` 流程：可配置超时与提示流兜底

## 实际流程

1. 播放器向 Jellyfin 请求播放信息或媒体流；Anifin `jfproxy` 反代请求并将 Anifin 媒体 URL 改写为签名 URL。Jellyfin 本地读取 `.strm` 内容，Anifin 不会再向 Jellyfin HTTP 拉取 `.strm` 正文。
2. 真实 `.strm` 可用时返回真实地址。direct 模式的鉴权、Item Path、地址解析和 Range `0-0` 探测共用 `playback_direct_budget_seconds` deadline，默认 20 秒，可配置为 1–120 秒；失败或超时回退 Anifin 流代理。探测只校验上游响应头（最多 1 秒），不等待响应体首字节：302 之后由播放器直接向真实上游取流，服务端若在此等待首字节会让同一段上游启动耗时被计算两次。探测超时按可用处理并乐观返回 302，HTTP 失效错误（401/403/404/410/412）仍刷新直链后重试一次。
3. placeholder 没有真实 `.strm` 时，点播入队在后台执行，播放请求不做同步下载。非 B 站来源刷新仍由 `collect_sources` 并行查询，最多 6 个站点任务；B 站候选由独立扩展处理。没有“先非 B 站、再 B 站”的优先保证。
4. placeholder 请求从入口开始共用 `placeholder_request_seconds` deadline，默认 20 秒，可配置为 1–120 秒；`placeholder_wait_seconds` 可设置更短的网盘等待（0–120 秒）。配置/状态读取、等待真实文件和动态提示生成都受请求 deadline 约束；任一调用超时或抛异常时，立即使用内置通用 MP4。动态提示依次尝试长片段、短片段和缓存片段。下载任务继续在后台进行。
5. 如果真实 `.strm` 在等待期内到达，当前请求 302 到真实流；提示 MP4 已经返回后，后续 Range 请求会重新检查真实地址并尝试 302 切换。

一次点播仍只按现有选择逻辑选一个可下载候选。下载失败不会自动换到下一来源。用户重复点击由播放触发节流与下载任务去重保护。

## 兜底边界

状态、配置、播放事件、等待和动态生成过程的异常不应直接返回 500/502。慢状态读取与动态生成最多占用 8 个后台 worker；请求线程最多等到对应的可配置 deadline。每个点播请求生成独立 trace，并按阶段记录耗时；日志只输出 trace、stage 和耗时，不记录鉴权信息或请求 URL。真实视频链路覆盖签名校验/分发（`signed_verify`、`signed_total`）、JF 鉴权与 PlaybackInfo/Item Path（`jellyfin_user`、`playback_info`、`item_path`）、STRM 读取（`source_file`）、网盘解析与探测（`resolve_url`、`url_probe`）、代理取流（`open_stream`、`stream_first_chunk`、`proxy_total`）、本地文件（`local_open`、`local_first_chunk`、`local_total`）以及 JF 回落转发（`jf_headers`、`jf_body`、`jf_first_chunk`）；302 之后的拉流发生在播放器侧，不在服务端 trace 内。应用随包带有一个通用提示 MP4；动态长片段、短片段和缓存都不可用或超时时，仍以该文件返回视频流。异常兜底画面不包含实时任务状态。

## 流程图

```mermaid
flowchart TD
    P[播放器] --> J[Jellyfin 经 jfproxy]
    J --> S[签名 URL / placeholder]
    S --> R{真实 .strm 已可用?}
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
