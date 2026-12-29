# Jellyfin 每日刷新与 EnableRealtimeMonitor 实测结论

日期：2026-12-29。环境：正式应用 `cloud.lazycat.app.anifin`（`aios` 节点），升级前 `2.1.28`、升级后 `2.1.29`。

## 1. 每日定时刷新

- 配置默认值：`config.DEFAULTS["jellyfin_refresh"] = {"enabled": True, "time": "02:00"}`；时区复用追番设置的 `engine.timezone`（默认 `Asia/Shanghai`）。
- `/api/config` 通过 `timing.validate_jellyfin_refresh` 校验：`enabled` 必须为布尔值，`time` 必须为 `HH:MM`。
- 调度器任务 `jellyfin_daily_refresh` 为 `daily` 类型，仅在 `jellyfin_refresh.enabled=true` 且已配置 `jellyfin.url` / `jellyfin.api_key` 时注册；回调调用现有 `jelly.refresh_all`，保留 60 秒合并窗口。
- 设置页「设置 → 超时与计划任务」提供开关与时间输入；保存后由 `config.changed` 事件触发 `sync_schedules()` 重新注册/取消任务。
- 回归测试：`tests/test_scheduler_events.py`、`tests/test_timing.py`、`tests/test_api_paths.py`。

## 2. Jellyfin 元数据存储位置与写入边界

升级前（`2.1.28`，59 个媒体库）读取 `GET /Library/VirtualFolders` 与容器挂载：

- 59 个库的 `LibraryOptions.MetadataPath` 均未设置（顶层与 `LibraryOptions` 内均无该字段）→ 全部使用 Jellyfin 全局数据目录存放元数据。
- 59 个库均为 `SaveLocalMetadata=false`、`EnableTrickplayImageExtraction=false`、`AutomaticRefreshIntervalDays=0`、`EnableInternetProviders=false`，`SaveLocalThumbnails` 未设置。
- Jellyfin 实际数据目录：`/config/metadata`（20,796 个文件：17,149 jpg、3,626 png、18 svg、3 webp，无 `.nfo`）与数据库 `/config/data/jellyfin.db`；缓存 `/cache/{images,imagesbyname,omdb,transcodes}`，无 `.trickplay`。
- 容器 bind（`cloudlazycatappanifin-jellyfin-1`）：
  - `/config` → `/lzcapp/var/jellyfin-config`（宿主 `/lzcsys/data/appvar/cloud.lazycat.app.anifin/jellyfin-config`）
  - `/cache` → `/lzcapp/var/jellyfin-cache`
  - `/data` → `/lzcapp/var/anifin`；`/media/anif` 是指向 `/data` 的符号链接
- 媒体库路径指向 `/media/anif/user-library/...` 与 `/media/anif/quarter-library/...`；`/data/meta-view`、`/data/user-library`、`/data/quarter-library` 均为 `anifin-meta` FUSE `ro` 挂载（`overlay_supervisor.py` 以 `read_only=True` 挂载），实测 `touch` 返回 `Read-only file system`。
- 可写 upper（`/data/.anifin-overlay/upper`）425 个文件：158 `.xml`、123 `.nfo`、105 `.strm`、14 `.json`、14 个 `.140379311560384`、11 `.tmp-writing`；无图片、无 `.trickplay`，未见 Jellyfin 向库目录写入 `.nfo`/图片。

**结论**：Jellyfin 元数据全部位于 `/config/metadata`（数据库 `/config/data/jellyfin.db`），没有启用「保存元数据到媒体文件夹」类选项（`SaveLocalMetadata=false`），且三个媒体库 FUSE 视图已经只读。库目录变只读后，Jellyfin 不会写入库目录，现有配置安全。

## 3. EnableRealtimeMonitor 实测

目的：确认把 Jellyfin 实时监控（FileSystemWatcher/inotify）打开后，能否由 `meta_fuse` 的 `notify_inval_*` 触发 Jellyfin 只刷新变更目录，从而替代主动全量刷新。

- 临时对生产库「动漫」「2027年-一月」通过 `POST /Library/VirtualFolders/LibraryOptions` 设置 `EnableRealtimeMonitor=true`（原值全 false）。
- Jellyfin 日志确认 watcher 启动：禁用时出现 `Stopping directory watching for path /media/anif/user-library/动漫`、`.../2027年-冬季番`；期间还出现 `Watching directory`。Jellyfin 进程有 4 个 inotify fd、89 个 watch。
- 在 FUSE 视图直接写入失败（`EROFS`）。在唯一可写层 upper 新建测试文件：
  `/data/.anifin-overlay/upper/动漫/2027年-冬季番/__rt_probe__ (2027)/Season 01/__rt_probe__ - S01E01.strm`
- FUSE 视图立即可见该目录（`VIEW_EXISTS=True`，`VIEW_LIST=['Season 01']`），但等待 10 秒后 Jellyfin `/Items` 搜索 `__rt_probe__` 返回 0 条；Jellyfin 新增日志中 `__rt_probe__` / refresh / scan / watch 命中 0 条。
- 根因：
  1. 应用写入走 `writable_meta_root` 直接写 upper（`download_manager` / `video_manager` / `meta_layout`），不经过 FUSE；
  2. 三个 FUSE 视图已只读，`meta_fuse` 的 `write/create/rename` 回调及其 `notify_inval_*` 永远不会被触发；
  3. `meta_fuse` 只在 mapping manifest / series-map diff 或图片缓存下载时通知，普通 upper 文件变更不会产生 inotify 事件。
- 已清理 probe，并将「动漫」「2027年-一月」恢复为 `EnableRealtimeMonitor=false`（其余库检查后均为 false）。

**结论**：当前架构下不要默认开启 `EnableRealtimeMonitor`——app 写入 upper 不经过 FUSE，Jellyfin 的 inotify 收不到事件，无法按变更目录自动刷新。保留 `jellyfin_daily_refresh`（默认每日 02:00）作为兜底刷新。若未来要让实时监控生效，需要让 app 写入经过 FUSE（或由 app 在写入后显式调用 Jellyfin 目录/库刷新 API），并重新实测。

## 4. 正式环境 2.1.29 发布核验

- GitHub Release `v2.1.29` 包含 `cloud.lazycat.app.anifin-v2.1.29.lpk`（CI `Build LazyCat LPK package` 成功）。
- 生产 `lzc-cli lpk install cloud.lazycat.app.anifin-v2.1.29.lpk --apk n`：安装成功，容器重建。
- `GET /api/about`：`version=2.1.29`。
- `GET /api/state`：`jellyfin_refresh={"enabled":true,"time":"02:00"}`，`jellyfin.url=http://127.0.0.1:8096`，`engine.timezone=Asia/Shanghai`。
- `POST /api/config`：非法 `time="2:00"` 返回 `{"ok":false,"error":"Jellyfin 刷新时间应为 HH:MM"}`；合法值保存成功。
- 调度器注册实测：临时把刷新时间设为下一分钟（23:25），`23:25:00` 应用日志出现 `Jellyfin 定时刷新已触发`；随后恢复为 `02:00`。
- 前端静态资源 `app/static_web/assets/index-CsUs6jtX.js` 包含「Jellyfin 每日媒体库刷新」设置项；`tsc --noEmit` 通过。
- 媒体库最终核验：59 个唯一库、无重复名、`ItemId` 全部有效、`SaveLocalMetadata` 全为 false、`EnableRealtimeMonitor` 全为 false；重装后自动初始化因元数据按需拉取超时曾产生 6 个数字后缀重复库并缺失 2011 年 4 个库，已通过 `/api/jellyfin/libraries/fix` 清理/补齐，2011 年四季库齐全。
