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

## 5. FUSE `notify_inval_*` 与 inotify 的关系

结论：`fuse_lowlevel_notify_inval_entry` / `fuse_lowlevel_notify_inval_inode` 只做内核 VFS 缓存失效，不会产生 Linux inotify 的 `IN_CREATE` / `IN_MODIFY` / `IN_MOVED_TO` / `IN_DELETE` 事件。

- 代码路径：`fuse_notify_inval_entry` 进入 `fuse_reverse_inval_entry`（失效 dentry / attr），`fuse_notify_inval_inode` 进入 `fuse_reverse_inval_inode`（失效 inode attr / page cache）；两者都不调用 `fsnotify_*`。它们与「文件系统内容发生变化」是两件事。
- Jellyfin（.NET `FileSystemWatcher`）在 Linux 上依赖 inotify；只有通过被监视挂载点发生真实 VFS 创建/修改/移动/删除才会产生事件。应用写 upper 不经过 FUSE 挂载点，只读视图也不触发 `meta_fuse` 的写回调，所以 `EnableRealtimeMonitor` 仍然收不到事件。
- 实机验证（正式容器内临时 fusepy 文件系统，`/dev/fuse` 可用）：在挂载点目录和文件上分别用 libc `inotify_add_watch` 监听 `IN_MODIFY|IN_ATTRIB|IN_CLOSE_WRITE|IN_MOVED_FROM|IN_MOVED_TO|IN_CREATE|IN_DELETE|IN_DELETE_SELF|IN_MOVE_SELF`，随后通过 `meta_fuse.FuseNotifier` 调用 `fuse_lowlevel_notify_inval_entry(parent, "a.txt")` 与 `fuse_lowlevel_notify_inval_inode(file)`。结果：`INODES {'dir': 1, 'file': 2}`、`EVENTS []`、`CHILD notify True True`。即 libfuse 通知成功，inotify 事件数为 0。
- 因此实时监控方案不可行；改用显式局部刷新 API。

## 6. 局部刷新实现（2.1.30 / 2.1.31）

### 6.1 变更收集与 debounce（`app/jf_refresh.py`）

- `notify_path` / `notify_paths` 记录写入 upper（或视图路径）的绝对路径；默认 2 秒 debounce 合并，`flush_now` 立即发送。
- 发送前按变更目录去重：文件写入取父目录（`Season NN` 或作品目录），目录变更取目录本身；忽略隐藏文件、`.tmp`、`.tmp-writing`、`.sources.json`、`.anifin-stat`。
- 映射到 Jellyfin 可见路径：
  - 追番/用户库：`jf_libraries.user_virtual_rel(rel)` 映射到 `user-library/` 的聚合虚拟目录；
  - 季度库：`jf_libraries.quarter_virtual_rel(rel)` 映射到 `quarter-library/` 对应季度虚拟目录；
  - 只有目标目录在 FUSE 视图中实际存在才发送，避免把不存在路径交给 Jellyfin 后回退到库根导致整库刷新；
  - 追番移除时旧用户库路径可能已消失，改为刷新其仍存在的父目录。
- 每批最多 100 个路径；未配置 Jellyfin 或没有可映射路径时静默跳过。

### 6.2 Jellyfin 局部刷新 API（`app/jelly.py`）

- 新增 `jelly.media_updated(url, token, updates)`：`POST /Library/Media/Updated`，body `{"Updates":[{"Path":..., "UpdateType":"Created|Modified"}]}`。
- Jellyfin 12.4 `LibraryController.PostUpdatedMedia` 对每个路径调用 `_libraryMonitor.ReportFileSystemChanged(path)`；`FileRefresher` 解析到具体 Series/Season 条目后调用 `ChangedExternally()`，只刷新该条目。`UpdateType` 实际被忽略；实测 Jellyfin `LibraryMonitorDelay` 约 60 秒，因此验证需等待约 1 分钟后看日志。

### 6.3 写入路径接入

以下写入 upper 后都会通知 `jf_refresh`：

| 写入点 | 触发内容 |
| --- | --- |
| `video_manager.write_strm_text` | 下载/修复/占位回退 `.strm` |
| `download_manager.add_video_download` | 新作品 `tvshow.nfo`/`movie.nfo` |
| `translations._materialize_local_nfo` | 翻译覆盖作品/分集 NFO |
| `meta_auto.sync_work` | 自动补集 NFO/STRM/缩略图 |
| `meta_refresh.refresh_work` | 单部作品元数据刷新 NFO/海报 |
| `backfill_history._run_job` | 历史季度补齐 NFO/剧照 |
| `seasons.add_quarter` / `remove_quarter` | 季度库目录变化 |
| `follow_ops`（追番加入/移除） | 用户库投影路径变化 |
| `engine.update_user_meta_host` | 重写 `.strm` 播放地址 |

替换掉的全库刷新：下载完成回调（改为 `jf_refresh.flush_now("download")`）、单部/批量元数据刷新（改为 flush 待发送路径）、追番投影变化（改为局部刷新用户库路径）。仍保留的全库刷新：每日 `jellyfin_daily_refresh` 兜底、手动 `/api/jellyfin/refresh`、官方 Git 元数据整体更新/启动准备完成、媒体库结构本身增删改（`jf_libraries.sync` 的 `changed` 分支）。追番不写 Jellyfin Favorite，Favorite 变化也不改追番。

## 7. 生产环境局部刷新实测

### 7.1 2.1.30 单作品/单集验证

- 安装 GitHub Release `v2.1.30` 后 `GET /api/about` 返回 `version=2.1.30`。
- 选择未追番的季度库作品「青之箱 第二季」（id `597f5fff0e3c`，路径 `动漫/2026年-秋季番/青之箱 第二季 (2026) {tmdb-207347}`），调用 `POST /api/meta/refresh_work`：
  - 应用日志 `00:27:01 单部元数据刷新 青之箱 第二季: ok 已更新（含海报）`；
  - 因未追番，只映射到季度库路径；Jellyfin 日志 `00:28:01 LibraryMonitor: "青之箱" ("/media/anif/quarter-library/动漫/2024年-秋季番/青之箱 (2024) {tmdb-207347}") will be refreshed.`；
  - 触发后 75 秒窗口内 Jellyfin 日志没有 `扫描媒体库`、`Validating media library` 或其它条目刷新，只有该作品条目。
- 追番作品「冰之城墙」（id `133c5e3f9ae4`）单部元数据刷新：应用日志 `00:20:36 Jellyfin 局部刷新 2 个路径（meta_refresh）`；Jellyfin 仅在 `00:22:55`/`00:23:07` 刷新 user-library 与 quarter-library 的「冰之城墙」系列/季目录，没有全库扫描。
- 启动后引擎对已有视频回写 `.strm` 产生 debounce 批次（应用日志 `局部刷新 6/4/2 个路径（debounce）`）；Jellyfin 对应只刷新 `无职转生 第三季`、`愚者之夜` 等具体季目录（如 `00:21:42 ... Season 01 will be refreshed`）。
- 容器重建启动阶段 Jellyfin 仍会执行一次启动扫描（`00:17:36` 至 `00:19:02`，属于启动兜底）；此后在局部刷新验证窗口内未再出现 `扫描媒体库` / `Validating media library`。

### 7.2 2.1.31 修复

- 修复追番局部刷新辅助函数误用 `library.get` 触发全量目录扫描的问题：改为 `library.catalog_entry`，追番移除直接使用已移除追番记录中的 `path` 提示，避免 `/api/follow/remove` 阻塞。
- 回归测试：`tests.test_follow_api` 25 项通过；全量离线单元测试（排除需要运行容器的 `tests/test_smoke.py`）1561 项通过（3 项跳过）。

## 8. 测试与发布核验（2.1.31）

- 新增 `tests/test_jf_refresh.py`：覆盖 `/Library/Media/Updated` 请求体、upper 路径到 user/quarter 虚拟目录映射、debounce 合并、同季去重、忽略临时/未管理路径、未配置 Jellyfin 跳过。
- 相关回归测试：`test_online_regressions`、`test_follow_proxy`、`test_series_aggregation`、`test_translations`、`test_api_paths`、`test_scheduler_events`、`test_follow_ops`、`test_download_manager*`、`test_meta_fuse`、`test_requested_changes`、`test_overlay_layout`、`test_metadata_paths`、`test_meta_auto` 全部通过。
- 全量离线单元测试：`python3 -m unittest`（排除 `tests/test_smoke.py`）1561 tests OK (skipped=3)。
- GitHub Release `v2.1.31` 包含 `cloud.lazycat.app.anifin-v2.1.31.lpk`（CI `Build LazyCat LPK package` 成功）；生产 `lzc-cli lpk install ... --apk n` 安装成功，`/api/about` 返回 `version=2.1.31`。

## 9. 用户库扁平化与 pending 重试（2.1.32）

### 9.1 根因

- 用户库 FUSE 视图中，未聚合的非多季作品仍保留 `动漫/<季度>/<作品>` 层级；Jellyfin TV 库把第一层目录当 Series，导致 `愚者之夜`、`恋爱药的魔女`、`无职转生 第三季` 在「动漫」用户库只被索引成 `2026年-秋季番` 之类的假 Series，`_find_jf_pair` 匹配不到 `user-library` 路径，pending 30 次等待失败。
- `process_pending` 每轮 `attempts=1`，而 `jf_sync_after_follow` 的 `attempts == 1` 会强制 `full_scan=True`，每轮分页扫描全部 Jellyfin Series/Movie 条目；3 条 pending 各扫一遍，一轮约 5–6 分钟，形成空转。

### 9.2 修复

- `jf_libraries._build_series_map`：聚合作品继续生成系列虚拟目录；非聚合的 `动漫`/`电视剧` 作品也生成顶层扁平虚拟行 `动漫/<作品目录>`（或 `电视剧/<作品目录>`），`seasons` 映射到真实季目录，`hide_paths` 隐藏原始季度路径；季度库 `_build_quarter_series_map` 保持不变，仍按季度分层。
- `deploy/overlay_supervisor.py`：在 Jellyfin 启动前调用 `jf_libraries.prepare_user_library_early()`（使用 follow 记录与 `jf_follow_pending` 的 `rel` 路径），确保 Jellyfin 启动扫描看到新的扁平投影。
- `jf_libraries._prepare_user_library`：系列投影文件变化且处于 FUSE 用户库路径时，通知用户库分类目录做局部刷新；`user_virtual_to_real` 支持把用户库虚拟路径反查回真实元数据路径，供收藏/取消收藏匹配使用。
- `follow_ops.process_pending`：调用 `jf_sync_after_follow(..., allow_full_scan=False)`；`attempts=1` 时只做标题/目录名定向搜索，不再分页全库。`_find_jf_pair` 额外用去掉年份/TMDB 后缀的目录名作为搜索词。
- 回归测试：`tests/test_series_aggregation.py` 覆盖扁平投影、FUSE 顶层视图与虚拟/真实路径互转；`tests/test_online_regressions.py` 覆盖 pending 重试禁用 full_scan、扁平用户库路径匹配。

### 9.3 生产核验（2.1.32）

- 安装 `v2.1.32` 后 `GET /api/about` 返回 `version=2.1.32`。
- 用户库顶层已扁平化：`/data/user-library/动漫` 仅见 `冰之城墙 (2026) {tmdb-283428}`、`愚者之夜 (2026)`、`你好，我是受心上人所托来做恋爱药的魔女。 (2026)`、`无职转生 第三季 ～到了异世界就拿出真本事～ (2026)`，不再出现 `2026年-秋季番` 等季度目录。
- `user-series.json` 中 3 部作品均为顶层扁平行（`root_path` 指向真实季度路径，`seasons` 指向真实季目录）。
- Jellyfin 已索引出用户库条目：`愚者之夜 | /media/anif/user-library/动漫/愚者之夜 (2026)`、`你好，我是受心上人所托来做恋爱药的魔女。 | /media/anif/user-library/动漫/你好，我是受心上人所托来做恋爱药的魔女。 (2026)`、`无职转生 第三季 ～到了异世界就拿出真本事～ | /media/anif/user-library/动漫/无职转生 第三季 ～到了异世界就拿出真本事～ (2026)`。
- `jf_follow_pending` 在下一轮重试后清零（3 → 0）；未出现全量分页扫描日志。

## 10. 重复收藏清理（2.1.33）

- Jellyfin Favorite 与追番完全分离；追番加入/移除只更新应用记录与 user-library 投影，不调用 Favorite API。
- 生产核验（2.1.33）：`/api/about` 返回 `version=2.1.33`；`jf_follow_pending=0`；启动同步日志清理「恋爱药的魔女」「无职转生 第三季」各 1 条 quarter 收藏；普通用户 `kt` 收藏数 6 → 4，全部为 user-library 条目（冰之城墙、愚者之夜、恋爱药的魔女、无职转生第三季），管理员 `anifin` 0 条。

## 11. 下载页实时更新与缓存记录上限（2.1.35）

### 11.1 实现

- 「缓存记录」改为只请求最近 30 条（`/api/image-cache/list?offset=0&limit=30`，沿用 newest-first 排序），移除前端分页缓存与翻页控件；汇总条数与总大小继续来自 `/api/image-cache/summary`（或列表响应的 `count/total/total_bytes`）。
- `/api/events` 快照新增：图片缓存目录、`.rev` 版本标记、`.summary.json` 与 `engine.STATE` 运行标记/最近完成时间；保留 `config.json`、`meta_jobs.json`、`library_cache.json`。
- FUSE 图片下载成功与缓存过期清理会更新 `.rev`；`meta_storage` 的内存列表/摘要缓存与版本绑定，版本变化立即失效，摘要后台刷新写盘后再次触发 SSE。
- `metajobs.update` / `add_result` 落盘 `meta_jobs.json`，元数据任务进度变化可触发 SSE；下载任务进度由 `download_fallback`（10 秒）经引擎轮次保存到 `config.json`，同样触发 SSE。
- 前端下载页收到 `change` 后节流（400ms）刷新 `/api/downloads`、`/api/meta/job`、`/api/image-cache/summary`，缓存记录展开时重拉最近 30 条；页面可见时保留 15 秒轮询兜底。进入下载页立即刷新上述全部数据源。

### 11.2 自动化验证

- Python 相关套件：`python3.12 -B -m unittest tests.test_api_paths tests.test_meta_fuse tests.test_meta_stat tests.test_scheduler_events -v` → 93 项通过（新增快照数据源、元数据任务进度落盘、FUSE 缓存版本、版本变化缓存失效用例）。
- 全量离线 Python（排除需容器的 `tests/test_smoke.py`）：1576 项运行，OK（3 项跳过）。
- 前端：`tsc --noEmit` 通过；`vite build` 成功。
- Playwright 定向用例（桌面/移动）`image cache header uses summary and shows only the latest 30 entries`、`downloads page refreshes all panels from SSE change events` → 4 项通过。
- Playwright 全量：64 项通过、4 项失败；失败均为与本改动无关的既有用例（`settings explain timers and send assistant test` 断言已在 `241b79b` 移除的调度说明文字；`follow source preference uses the work actual season` 期望季号 2 实际 1，涉及详情季选择逻辑），桌面/移动各 2 项。

### 11.3 发布与生产核验（2.1.35）

- 提交 `3f6c2f6` / `f8d199c`，tag `v2.1.35`；GitHub Actions `Build LazyCat LPK package`（52645632090）成功，Release `v2.1.35` 包含 `cloud.lazycat.app.anifin-v2.1.35.lpk`（111134720 B）。
- LightOS 终端部署：`lzc-cli lpk install cloud.lazycat.app.anifin-v2.1.35.lpk --apk n` 安装成功，容器重建。
- 容器内只读核验：`GET /api/about` 返回 `version=2.1.35`；`GET /` 引用 `assets/index-CFnjRm2A.js`，bundle 含「仅显示最近」与 `offset=0&limit=`；`GET /api/image-cache/list?offset=0&limit=30` 返回 `count=19940, total_bytes=2306340588, items=30, limit=30`。
- SSE 核验：连接 `/api/events` 返回 `text/event-stream; charset=utf-8` 与 `: connected`；请求 `/api/image-cache/summary?force=1` 写入摘要缓存后，同一连接收到 `event: change`。
- 生产页面浏览器交互未执行：公网入口跳转到 LazyCat 登录页，当前自动化浏览器无生产登录态；页面行为由 Playwright mock-API 用例覆盖，部署侧核验了实际 bundle 与 API/SSE。

## 12. 播放时按需下载弹幕（2.1.34 / 2.1.36）

### 12.1 行为变更

- `danmu_plugin._configure` 固定写入 `DownloadOption/EnableAutoDownload=false`：Jellyfin 扫描、元数据更新不再触发插件自动下载，避免全库扫描集中请求 `danmu_api` 触发限流。`Scraper/弹幕API Enable` 仍随设置开关。
- `jfproxy` 检测开始播放请求：`GET/POST /Items|Videos/{id}/PlaybackInfo`，以及 `POST /Sessions/Playing`、`/Sessions/Playing/Started` 的 `ItemId`；`/Sessions/Playing/Progress`、`Stopped` 和 `stream` 不触发。
- `danmu_refresh.ensure_playback_danmu`：
  - 先请求插件 `/api/danmu/{id}`，已有 XML 则跳过；
  - 同一集 5 分钟内去重节流（`PLAYBACK_COOLDOWN_SECONDS=300`），避免一次播放的多个请求重复触发；
  - 剧集已有 `DanmuID` 时优先按该来源下载；否则用季 `DanmuID` 或按标题/年份/集数匹配来源，写入剧集 `DanmuID`；
  - 通过插件 `/api/{site}/danmu/{commentId}/download` 获取 XML，由 Anifin 原子写入可写 upper（`meta_layout.writable_meta_root()`），并将 `quarter-library` / `user-library` / `meta-view` 路径映射回真实元数据相对路径；
  - 下载或写入失败时回退到插件 `/api/danmu/{id}/refresh`（`ForceSingle`）作为兼容路径。手动单集/整季 refresh 在插件自动下载关闭后也走同一显式触发/写入链路。
- `danmu_api`（`cloud.lazycat.app.danmu-api`）默认 `RATE_LIMIT_MAX_REQUESTS=3/min` 调整为 `50/min`（服务端说明上限 50，0 表示不限流），避免单集播放的搜索+分集+下载请求触发 429。

### 12.2 测试与发布核验（2.1.36）

- 单元测试：`tests.test_danmu_plugin`、`tests.test_danmu_refresh`、`tests.test_follow_proxy` 共 42 项通过；覆盖 `EnableAutoDownload=false`、播放检测、已有 XML 跳过、5 分钟去重、剧集/季来源 commentId 映射、未匹配来源匹配后写 XML、下载失败回退、非 Episode 跳过。
- 生产发布：GitHub Release `v2.1.36` LPK 安装到 `cloud.lazycat.app.anifin`，`GET /api/about` 返回 `version=2.1.36`；插件 XML `EnableAutoDownload=false`。
- 扫描不触发弹幕请求：2.1.36 启动及 `LibraryMonitor` 刷新日志（2026-12-30 08:38:15 之后）中 `弹幕API` 命中 0 条、`Episode update/force single` 命中 0 条。
- 点播触发下载：对无弹幕剧集 `483de28b0094186315bdb990beec84d8`（冰之城墙 S01E02）和 `a9dc206a4ed8bb1b3e4e7b8c27e72c38`（S01E03）经 `/jellyfin/Sessions/Playing` POST（HTTP 204）触发，`/api/danmu/{id}` 由 `{"url":""}` 变为非空 raw URL；`DanmuID=danmuapi:63710`，代理 `/jellyfin/api/danmu/{id}/raw` HTTP 200、675B XML；XML 落盘 upper：
  - `动漫/2026年-春季番/冰之城墙 (2026) {tmdb-283428}/Season 01/冰之城墙 - S01E02 - Sakurato - 1080p - 10bit.xml`
  - `.../冰之城墙 - S01E03 - Sakurato - 1080p - 10bit.xml`
  已有 `DanmuID` 的 `a902fcdc114549b818d0de51dedfc1ae`（S01E01）随后经同一入口补齐 XML，`/api/danmu/{id}` 返回非空。
- 限流核验：`GET https://danmu-api.zccrs.heiyu.space/api/config` 的 `envs.RATE_LIMIT_MAX_REQUESTS=50`。
- 观察：测试的 user-library `.strm` 剧集直接 `POST /PlaybackInfo` 在当前环境可能长时间无响应（与本次改动无关的媒体探测等待）；本改动的播放检测在后台线程执行，`Sessions/Playing` 路径 204 且弹幕下载不受影响。

## 13. 弹幕下载记录合并与折叠面板（2027-01-01）

### 13.1 实现

- `app/danmu_history.py` 按弹幕任务合并记录：优先以 `item_id` 为任务键，缺少 `item_id` 时以 `series`/`season`/`episode` 为键；同一任务再次 `record()` 时保留首条 `id`、原地更新状态（触发/排队/已保存/失败/跳过）、说明字段（`message`/`error`/`reason`）、来源字段与最新时间/`seq`，并把该条目移到列表末尾（`records()` 返回 newest-updated-first）。
- SSE 事件流仍按每次状态变化追加事件快照（每条带独立 `seq`，旧快照不会被后续原地合并改写），`latest_seq()` 保持单调递增以驱动 `/api/events` 的 `change` 与 `danmu-download` 推送。
- 读取旧 `data/danmu_history.json` 时兼容 dict `{seq, records}` 与纯数组格式：按同一任务键合并历史重复记录（保留先出现的 `id` 与后续补全的作品/来源字段），读取不重写文件；下次 `record()` 原子落盘时写入合并后的列表。
- `/api/downloads` 的 `danmu_history` 返回合并后的列表（新的在前）。
- 前端下载页「弹幕下载记录」面板移到「元数据刷新」之后、「缓存记录」之前；默认折叠，控件与「缓存记录」一致（`button aria-expanded` + `N 条` 摘要 + ▴/▾），展开后只渲染前 30 条（`DANMU_HISTORY_RECENT_LIMIT=30`），超出时提示「仅显示最近 30 条（共 N 条）」。
- 前端 `danmu-download` SSE 事件解析事件中的合并记录并按任务键原地替换已有条目（更新后移到首位），不新增重复行；未在列表中的新任务才插入。

### 13.2 自动化验证

- Python 单测：`tests/test_danmu_history.py`（同一任务原地合并、事件快照、newest-first 排序、无 `item_id` 的系列键合并、旧 dict/数组格式兼容与不丢字段、容量上限）；`tests/test_download_history.py`（`/api/downloads` 返回合并列表、SSE 推送同一任务的更新记录）；`tests/test_danmu_refresh.py`（播放触发后各阶段合并为一条最终状态记录）。
- 前端 Playwright：`web/e2e/danmu-downloads.spec.ts`（默认折叠与摘要、面板顺序、展开仅显示前 30 条、`danmu-download` SSE 原地更新不新增条目）。
