# 计划任务与事件驱动架构

## 目标

旧的 `engine_loop` 每 60 秒醒来一次，同时负责下载任务检查、追番周期检查、每日模式、元数据 marker 检查和 Jellyfin 刷新触发。它把「什么时候该做」和「做什么业务」混在同一个轮询里，新数据到达也只能等下一次 tick。

现在拆成两个独立角色：

1. **计划任务调度器（`app/scheduler.py`）**：只管理「到点触发」。
2. **事件驱动检查器（`app/event_checker.py`）**：不走轮询；订阅数据/操作事件，收到后立即触发引擎检查或下载。

`app/engine.py` 仍然只负责执行「一轮」：收尾任务、检查缺集、提交下载、写入 `.strm`。它不再自己决定什么时候运行，也不包含常驻定时循环。

```mermaid
flowchart LR
  S[计划任务调度器<br/>app/scheduler.py] -->|到点触发回调| E[事件驱动检查器<br/>app/event_checker.py]
  M[元数据同步 / marker / 文件落地 / 追番与点播操作] -->|发布 events 总线事件| E
  E -->|合并去重| W[巡检 worker]
  E -->|点播独立队列| P[点播 worker]
  W --> G[engine.run_and_save 一轮]
  P --> G
  G -->|发布 file.landed / 任务结果| M
  U[模块或用户注册计划任务] --> S
```

## 计划任务调度器

`app/scheduler.py` 是通用的进程内计划任务表，不包含任何追番、下载或 Jellyfin 业务判断。模块或用户可以在任意时刻调用：

```python
import scheduler

# 周期任务（秒）
scheduler.schedule("my-job", callback, every=300, args=("x",),
                   meta={"owner": "my-module"})

# 每日定时任务（时区 + HH:MM）
scheduler.schedule("daily-job", callback, daily="09:00",
                   timezone="Asia/Shanghai")

# 一次性任务
scheduler.schedule("once-job", callback, at=timestamp)

scheduler.cancel("my-job")
scheduler.tasks()       # 查看所有已注册任务和下次触发时间
```

特性：

- 线程安全；`schedule` 对同名任务默认替换，相同定义重复注册会保留原有 `next_run`，不会重置计时；
- 周期任务只按计划触发回调；回调运行在独立工作线程，单个回调异常不会中断调度器，错误记录在 `last_error`；
- 每日任务按 IANA 时区计算下一次触发时间；应用重启时如果当天已经过设定时间且尚未执行，会在启动后立即补执行一次；
- `loop()` 用条件等待最近到期时间，不再用固定 60 秒轮询扫描业务；
- 提供 `run_due(now=...)` 便于确定性测试。

### 当前注册的核心计划任务

| 任务名 | 类型 | 说明 |
| --- | --- | --- |
| `follow:<work_id>` | interval | 间隔模式：按该作品 `interval_minutes`（否则全局 `engine.interval_minutes`，默认 120 分钟）到期触发该作品追番检查 |
| `follow_daily` | daily | 每日模式：在 `engine.daily_time` / `engine.timezone` 触发一次全量追番检查，并记住 `last_daily` |
| `meta_git_sync` | interval | 官方 Git 元数据同步：按 `meta_sync.interval_minutes` 触发（默认 60 分钟），更新后发布 `meta.updated` |
| `meta_marker_watch` | interval (60s 内部常量) | 必要兜底：检查外部进程写入的 `meta_changed.marker` mtime，发现变化发布 `meta.updated` |
| `download_fallback` | interval (10s) | 必要兜底：仅当配置里仍有活动下载任务时触发事件检查，处理离线/本地下载进度 |
| `follow_pending_fallback` | interval | 必要兜底：按 `timing.pending_retry_seconds`（限制在 10–60 秒）检查 `jf_follow_pending` 中的收藏转移重试 |
| `played_guard_cleanup` | interval (20s) | 清理占位视频遗留的 Jellyfin 播放状态 |
| `jellyfin_daily_refresh` | daily | 每日按 `jellyfin_refresh.time` / `engine.timezone`（默认 02:00、`Asia/Shanghai`）调用 `jelly.refresh_all` 全库刷新；需配置 Jellyfin 地址与 API Key 且 `jellyfin_refresh.enabled=true`，可在设置页开关与改时间 |

调度器只负责上述「触发」；是否真正搜索、提交任务、刷新媒体库由回调调用的 `event_checker` / `engine` 决定。

## 事件驱动检查器

`app/event_checker.py` 订阅 `app/events.py` 进程内事件总线（线程安全发布/订阅）。事件触发后只做合并去重和调度，不直接访问网盘或 Jellyfin：

- 相同 `(work_id, season, playback_only)` 的待处理请求会合并，`force` / `follow_check` 取并集；
- 巡检请求由单个工作线程串行消费；点播请求由独立 worker 执行，不等待追番巡检完整结束；
- 两条执行通道分别串行，同类轮次不会互相重入；点播到达后，追番巡检在下一个作品边界让出；
- 引擎对活动轮次计数；运行中的下载任务与新单集提交都使用进程内单飞标记，任务保存通过配置更新回调做三方字段合并；
- 每轮结束后按引擎结果补齐 Jellyfin 刷新（`jf_refresh`）和 `jf_follow_pending` 重试；
- 失败记录日志，不阻塞后续事件。

### 事件名与发布入口

| 事件 | 发布来源 | 检查器反应 |
| --- | --- | --- |
| `meta.updated` | `meta_git` 更新、`meta_auto.trigger_follow_refresh` / `episodes_added`、`meta_refresh.refresh_work`、marker 兜底检测 | 立即 `force=True, follow_check=True` |
| `follow.refresh` | 兼容刷新请求 | 立即全量追番检查 |
| `library.changed` / `library.updated` / `library.invalidated` | 外部模块需要通知媒体库变化时 | 立即追番检查 |
| `follow.changed` | 追番新增/更新/移除/渠道/历史、MCP 追番工具 | 同步计划任务并立即检查对应作品（`only_work`）；Jellyfin Favorite 不触发追番事件 |
| `download.requested` | 点播/单集下载/整季补全/来源下载/MCP 视频下载、在线来源兜底 | 立即 `force=True` 处理下载任务，可按作品/季限定 |
| `file.landed` | `VideoManager.write_strm` 写入真实 `.strm` 后 | 立即检查后续任务（`follow_check=True, force=False`） |
| `playback.requested` | `video_events.request_playback`（点播/占位流点播） | 立即处理点播任务（`playback_only=True`） |
| `check.requested` | 手动「检查更新」接口 / MCP | 立即执行指定范围检查 |
| `tasks.changed` | 外部任务队列变更通知 | 同步计划任务并立即处理下载 |
| `config.changed` | `/api/config` 保存后 | 重新同步计划任务（周期/每日/元数据同步设置） |

点播路径仍保留 `video_events` 的播放等待/优先级状态，但下载轮次由事件触发；旧的 `playback_loop` 和 `engine_loop` 已移除。

## 必要的定时兜底

事件驱动覆盖正常的数据/操作路径；以下情况无法保证一定有进程内事件，因此保留低频、廉价的 scheduler 任务作为兜底：

1. **元数据 marker 外部写入**：其他进程只写 `meta_changed.marker`，`meta_marker_watch` 发现 mtime 变化后发布 `meta.updated`。
2. **活动下载进度**：网盘离线/懒猫下载器完成不经过本进程事件；`download_fallback` 每 10 秒检查「是否有活动任务」，没有任务时立即返回，只有存在任务才触发一轮下载检查。
3. **Jellyfin 索引等待**：`follow_pending_fallback` 定期重试 `jf_follow_pending`。
4. **占位播放状态清理**：`played_guard_cleanup` 低频清理。

这些任务只触发回调，不承担业务判断，也不会像旧 `engine_loop` 那样无条件每 60 秒跑一整轮引擎。

## 配置边界与旧配置兼容

- 高级设置保留网络/搜索/网盘/视频流/通知/扫码/启动/取回等超时时长，包括 `playback_direct_budget_seconds` 与 `placeholder_request_seconds`（默认 20 秒、范围 1–120 秒）；另外保留后台行为参数 `pending_retry_seconds`、`segment_delay_seconds` 和追番调度模式、默认追番检查间隔、每日执行时间和时区。`placeholder_wait_seconds` 在设置页「内置媒体服务」面板显示：过了这个时间还没取到真实视频就返回占位 HLS 流；不再在「超时与计划任务」重复显示，配置键与保存逻辑不变。点播模式（`vod_mode`）设置已移除，旧配置字段读取时由 `config._sanitize` 忽略并按 HLS 处理。只有纯调度器内部轮询节拍 `scheduler_poll_seconds` 已删除，由 `timing.py` 内部固定常量 `META_MARKER_WATCH_SECONDS` 决定，旧配置读取时由 `config._sanitize` 过滤。
- Jellyfin 每日刷新配置在 `config.DEFAULTS["jellyfin_refresh"]`（`{enabled: true, time: "02:00"}`），`/api/config` 通过 `timing.validate_jellyfin_refresh` 校验布尔开关与 `HH:MM` 时间；设置页「超时与计划任务」可修改，保存后由 `config.changed` 事件同步调度器任务。
- 追番调度配置在 `config.DEFAULTS["engine"]` 与 `/api/config` 校验中保留，旧配置里的同名调度字段继续生效。
- 回归测试位于 `tests/test_scheduler_events.py` 和 `tests/test_playback_priority.py`，覆盖计划任务触发/异常隔离/取消、每日补执行、事件立即触发、双队列隔离、点播并发、单集单飞、计划任务同步与兜底任务注册、内部轮询节拍移除兼容。

## 启动与兼容

- `main.initialize_background()` 在元数据布局就绪后调用 `event_checker.start(log=log)`：安装事件订阅、初始化 marker mtime、启动 scheduler 和事件工作线程，并同步一次当前计划任务。
- 旧 `main.engine_loop` / `main.playback_loop` 已删除；旧 `meta_git.loop` 不再由主程序启动，元数据同步由 `meta_git_sync` 计划任务负责。
- 新增周期性模块逻辑请调用 `scheduler.schedule(...)`，不要新增 `while True + sleep` 轮询。
- 新增数据变化路径请发布 `events.publish(...)`（或使用 `event_checker` 提供的 `meta_updated` / `follow_changed` / `download_requested` / `file_landed` 等 helper），不要直接读写引擎状态触发下载。

## 页面推送（HTTP SSE）

`/api/events` 为前端提供页面级 `change` 事件，轮询比较以下轻量签名，不推送业务 payload：

- `config.json`：下载任务、下载历史、下载引擎结果与用户设置；活动下载期间 `download_fallback` 每 10 秒触发一轮引擎检查并保存配置，因此任务进度变化会改变配置 mtime。
- `meta_jobs.json`：元数据任务与历史；`metajobs.start/update/add_result/pause/cancel/finish/record` 均落盘，进度更新会触发页面刷新。
- `library_cache.json`：媒体库扫描结果缓存。
- 图片缓存：缓存目录、`.rev` 版本标记（FUSE 下载完成或清理删除时更新）与 `.summary.json`；与版本绑定的内存列表/摘要缓存在标记变化时失效，后台摘要刷新写盘后再次触发事件。
- 引擎内存状态：`engine.STATE` 的运行标记与最近完成时间。

下载页收到 `change` 后会节流刷新 `/api/downloads`、`/api/meta/job`、`/api/image-cache/summary`，缓存记录展开时重拉 `/api/image-cache/list?offset=0&limit=30`；同时保留 15 秒可见页面轮询作为 SSE 断线兜底。`danmu-download` 事件携带同一弹幕任务合并后的最新记录（稳定 `id`），前端收到后原地更新或插入对应条目，不追加重复行；弹幕下载记录面板默认折叠，位于元数据刷新之后，只显示最近 30 条。测试覆盖：`tests/test_api_paths.py`（快照数据源、元数据任务进度落盘）、`tests/test_danmu_history.py`、`tests/test_download_history.py`（任务合并、旧格式兼容、SSE 推送）、`tests/test_meta_fuse.py` / `tests/test_meta_stat.py`（缓存版本与缓存失效）、`web/e2e/app.spec.ts`（30 条上限与 SSE 自动刷新）、`web/e2e/danmu-downloads.spec.ts`（弹幕记录折叠、排序与 SSE 原地刷新）。
