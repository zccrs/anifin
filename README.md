# Anifin

运行在懒猫微服上的媒体追番管理工具。Anifin 管理元数据、追番任务和流地址，Jellyfin 提供媒体库浏览与播放。内置媒体服务随应用一同启动。

静态动漫库展示站：[https://zccrs.github.io/anifin-site/](https://zccrs.github.io/anifin-site/)

## 界面截图

### 桌面端

![首页](docs/screenshots/home-desktop.png)

![作品详情](docs/screenshots/detail-desktop.png)

![设置](docs/screenshots/settings-desktop.png)

### 手机端

<p align="center">
  <img src="docs/screenshots/home-mobile.jpg" width="30%" alt="手机端首页" />
  <img src="docs/screenshots/detail-mobile.jpg" width="30%" alt="手机端详情与剧集" />
  <img src="docs/screenshots/onboarding-mobile.jpg" width="30%" alt="手机端入门指南" />
</p>

## 快速开始

1. 安装 LPK。无需选择部署参数。首次启动会初始化内置媒体服务和媒体库。
2. 打开 Anifin。首次进入会显示入门指南，可以跳过，也可以在「帮助」重新打开。
3. 在「设置 → 存储与下载」配置 115 离线下载，或从虚拟目录树选择视频存储目录。
4. 在首页选择季度或搜索作品，进入详情，选择「开始追番」及渠道。
5. 在追番页检查更新。下载完成后，Anifin 写入 .strm 并请求 Jellyfin 刷新。也可在设置中测试通知。

## 运行方式

```mermaid
flowchart LR
  U[用户] --> A[Anifin 网页]
  A --> M[元数据与追番配置]
  M --> E[计划任务调度器 + 事件检查器]
  E --> S[发布源与网盘]
  S --> F[下载完成与 STRM]
  F --> J[Jellyfin 媒体库]
  U --> J
  J --> P[Anifin 取流代理]
  P --> S
  J -->|通过 Anifin 反代收藏| A
```

在任意 Jellyfin 客户端收藏内置服务的元数据作品时，反代捕获收藏请求并登记追番。用户库复用元数据视图，等待 Jellyfin 识别用户库条目后转移该用户的收藏。扫描未完成时会重试。

取消原条目的收藏只改变收藏状态。Jellyfin 的媒体库条目仍由其扫描机制管理，Anifin 不调用删除媒体文件的接口。

## 目录布局

```mermaid
flowchart TD
  G["只读下层<br/>官方 Git + 镜像基座"] --> M["/data/meta-view<br/>合并 FUSE 视图"]
  W["/data/.anifin-overlay/upper<br/>用户修改、追番与下载 STRM"] --> M
  G --> U["/data/user-library<br/>追番路径映射 FUSE"]
  W --> U
  M -. "按需下载" .-> C["/data/.anifin-image-cache<br/>临时图片缓存"]
```

元数据只读 lower 是 `/data/meta-git/worktree`：镜像内置 base 首次初始化 Git 工作树，之后根仓和年度仓更新在新一代 Git 工作树中 checkout，再原子切换链接。`/data/.anifin-overlay/upper` 是唯一可写 upper，点播、追番、翻译及 STRM 写入都落在这里。`meta-view`、季度库和追番库 FUSE 都合并同一个 lower 与 upper，并处理 `.anifin-stat` 图片的虚拟属性与按需下载。图片文件临时缓存于独立目录 `/data/.anifin-image-cache`，默认保留 90 天，可设为永不清理。旧 `/data/meta-local` 与 `/data/user-library-upper` 会在首次启动时把未冲突文件导入 upper。旧增量仓库会归档至 `/data/.anifin-rollback/`，确认新版本稳定后可删除。

LPK 使用懒猫的 `sysbox-runc`、`fuse.mount` 权限和 `/dev/fuse` 设备运行 FUSE 视图。官方元数据只通过 Git 仓库同步更新；设置中不再提供本地自动刷新方式。旧配置中的 `meta_auto` 和 `meta_sync.mode=local` 会被忽略，旧本地数据仅作一次性兼容导入。

`fuse-overlayfs` 调研结论：上游支持多 lower、upper/work 及 whiteout，适合通用文件树合并；Anifin 需要自有 FUSE 处理虚拟图片 `stat/readdir`、manifest URL 解析、按需下载和追番路径投影。元数据视图由只读下层与用户 upper 合并，图片缓存独立位于 `/data/.anifin-image-cache`，作为临时写入的第三层存储展示，不参与元数据合并。

元数据不复制到共享卷。为让 Jellyfin 和 Anifin 在同一挂载命名空间运行，首次启动会将 Jellyfin 程序及其运行库准备到共享卷，约需数百 MB 空间。代码镜像内嵌于 LPK，元数据和 Jellyfin 镜像从镜像仓库获取。首次准备期间网页可打开，写操作会在视图就绪后启用。

## 功能与设置

### 2.0.0 新功能

- 弹幕：设置页「内置媒体服务」面板内的弹幕区块配置 `danmu_api`，默认 `https://danmu-api.zccrs.heiyu.space`，并同步到 Jellyfin Danmu 插件；插件查询接口为 `/api/danmu/{itemId}`。
- 点播：触发时立即后台查找新来源，优先使用已有来源开始播放；既有来源不可用时，以后台找到的新来源兜底。
- 图片缓存：图片按需下载到 `/data/.anifin-image-cache`，默认保留 90 天；可选 1、30、60、90、180、365 天或永不清理。
- 下载页实时更新：页面通过 `/api/events` SSE 接收配置、元数据任务、图库缓存、图片缓存与引擎状态变化，自动刷新下载任务/历史、任务进度、元数据任务和缓存记录；「缓存记录」仅统计实际下载的图片并列出最近 30 条，FUSE 合成的系列 NFO 不计入统计，打开或读取缓存不会续期，汇总按下载写入时间保留至 TTL 到期。
- 合集来源：支持 `batch: true` 与 `episode_range`；追番优先推荐合集，界面区分合集和单集来源。
- FUSE：通过 kernel cache invalidation 通知刷新 inode 与目录项缓存，让外部读取尽快看到写入、重命名和删除。
- 入门指南新增 Git 加速源探测步骤。测试构建设置 `ANIFIN_TEST_PUBLIC=1` 可公开根路径 `/`；正式包不包含此路径。
- 元数据存储采用只读 Git/镜像下层、用户可写 upper 和独立临时图片缓存三层展示；版本为 2.0.0。

- 首页支持季度筛选、搜索、海报详情和右键菜单。详情展示分集、演职员与可用的媒体分段信息。
- 追番引擎支持定时检查和手动检查。默认检查间隔为 120 分钟，可在设置或作品配置中调整。
- 存储支持 115、夸克和固定的 /懒猫网盘。离线下载及取流能力取决于所选存储与账号权限。
- 视频下载来源支持哔哩哔哩（扫码登录），蜜柑计划 / Nyaa 可修改为自己的镜像或反向代理地址，也可添加任意带 `{query}` 占位符的自定义 RSS/Atom 搜索来源（如动漫花园、ACG.RIP 等）。
- 视频存储目录由用户选择，自动创建动漫、电视剧和电影分类。默认过滤儿童剧和 R18，可分别关闭或设置最低评分。季度更新可在任务进行时暂停或取消。
- 「高级选项」保留用户元数据 Host、图片缓存保留时间、超时参数和下载来源配置；TMDB/OMDb API Key、Bangumi Token 与季度番剧库管理入口已移除。评分使用元数据仓库已有字段，刮削/回填默认抓取公开页面，CLI 工具可选使用 `TMDB_API_KEY`。
- 通知支持站内通知、Webhook、Bark 和 Telegram。Webhook 接收包含 title、body、kind、time 的 JSON。
- 内置媒体服务自动建库，设置中可管理媒体用户和扫描片头片尾。
- 小龙猫可通过 MCP 和技能连接 Anifin，辅助搜索、选源和质检。连接配置位于设置页。

## 超时与计划任务

在「设置 → 超时与计划任务」调整网络、搜索、网盘、视频流、通知、扫码、启动等待及取回时限，也可调整收藏转移重试间隔和下载后片头片尾扫描延迟。视频流超时按连接读取等待计算，网盘取回时限约束单次文件传输。占位等待超时（`placeholder_wait_seconds`）在「设置 → 内置媒体服务」配置：过了这个时间还没取到真实视频就返回占位 HLS 流（0 表示不等待）。元数据同步间隔默认 60 分钟，可在「元数据同步」中配置；Jellyfin 每日媒体库刷新默认 02:00，可在「超时与计划任务」中开关和修改时间。

自动追番可按默认间隔检查，或选择每日执行时间和 IANA 时区。每日模式会在当天指定时间后补查一次。定时事项由计划任务调度器统一管理；元数据更新、文件落地、追番/点播点击等通过事件订阅立即触发检查，仅对活动下载、元数据 marker 等保留低频定时兜底，详见 [计划任务与事件驱动架构](docs/scheduler-events.md)。手动检查可随时执行，各作品已设置的检查间隔在间隔模式下优先使用。

只有纯调度器内部轮询节拍 `scheduler_poll_seconds` 使用内部固定常量，不再作为高级设置项；旧配置中的该字段读取时自动忽略。

115 离线下载通过 p115client 调用 115 接口。其创建目录、提交任务、按状态轮询的流程参考了 [OpenList 115 驱动](https://github.com/OpenListTeam/OpenList/blob/main/internal/offline_download/115/client.go)，应用无需安装 OpenList。

## 播放流模式

设置中可选择代理或直连，默认使用直连（`stream_mode=direct`）。旧配置兼容：显式保存的 `proxy` 继续使用代理，缺省配置按 `direct` 处理。代理模式由 Anifin 转发视频并支持 Range 请求；直连模式根据当前 Jellyfin 用户和作品的挂载账号获取网盘链接，通过 HTTP 301 跳转。获取链接或服务端探测失败时会回退代理。部分网盘链接受客户端 IP、请求头和有效期限制，跳转后客户端遇到的错误无法由服务端自动重试，此时可切换代理模式。

设置中不再提供「点播模式」开关：统一使用 HLS 占位流（旧配置中的 `vod_mode` 值忽略并按 HLS 处理，不报错）。占位流默认画面使用内置 6 秒 4K H.264 High 资产（`app/assets/placeholder-loop.mp4`，3840×2160、24fps、144 帧、Level 5.1、单关键帧、无音轨），直接封装为 6 秒 TS 分片并配静音 AAC 立体声双轨；占位尺寸与编码固定为 4K 资产（忽略旧 640×360 配置 `placeholder_video_width` / `placeholder_video_height`：不读取、不迁移、不改写用户配置；`placeholder_hls_subtitles=false` 的 legacy 文本分片模式同样固定 4K 并使用 H.264 Baseline 文本 TS）。4K 占位分片需要播放器支持 H.264 High L5.1；`placeholder_hls_ready_mode=continue` 严格校验真实视频的 H.264 参数、分辨率与占位 master 一致，4K 默认下极少真实片源能满足，可使用默认 `endlist` 模式。`placeholder_wait_seconds` 控制等待窗口：过了这个时间还没取到真实视频就返回占位 HLS 流。真实 `.strm` 已可用时立即原生 302；尚未就绪时先按 `placeholder_wait_seconds` 等待（受 `placeholder_request_seconds` 约束），等待期内真实视频就绪直接 302，超时才返回 HLS manifest，后台触发下载并播放约 6 秒一片、连续时间戳的占位分片；默认以内置 4K 占位视频画面 + 与视频 6 秒分片 1:1 对齐的 WebVTT 状态字幕（targetduration/分片边界/内容时长与视频一致，X-TIMESTAMP-MAP 对应同索引视频首 PTS，显示不中断；可回退文本分片并按 10% 进度分档预生成缓存）显示作品名/集数/检索状态与精确下载进度。「HLS 真实就绪处理」由 `placeholder_hls_ready_mode` 选择（默认 `endlist`，老配置缺省/非法值取默认）：`endlist` 真实视频就绪后保持占位流与「视频已就绪，请重新点击播放」字幕提示，不追加 `ENDLIST`，避免播放器误判播完自动跳集，重新点播走已有真实视频原路径（302 或原路径）；`continue` 恢复原续播行为，用 ffmpeg 把真实视频切成 2s TS 分片并追加 `DISCONTINUITY` 续播；仅在清单实际追加 `ENDLIST`（`continue` 模式结束/fallback/real_done）时冻结占位分片数量，`ENDLIST` 后清单稳定不再追加分片，已发布 6 秒占位分片最多再播约 12 秒。已有真实视频仍走原代码路径。HLS 占位流需要播放器支持 HLS；多音轨、内嵌字幕、非 H.264 或与占位流 H.264 Profile/Level/分辨率不匹配等复杂片源或 ffmpeg 不可用时，`endlist` 保持占位提示等待重新点播，`continue` 让当前活动 HLS 会话立即冻结占位分片并追加 `ENDLIST` 结束（已发布分片最多再播约 12 秒）。

## 视频存储目录和懒猫下载器

- 需要微服系统 1.5.2 或更新版本，并允许文稿访问和应用间用户委托。系统 1.7 起需要管理员显式授权兼容文稿目录。
- 存储页的固定挂载名为「懒猫网盘」。目录选择器显示完整虚拟路径，挂载名不能包含路径分隔符 /。
- 管理员在设置中选择共享媒体库的视频目录。保存前会检查下载器的 MCP 工具和任务列表权限，并测试目录可写性。失败时保留原配置。
- 视频目录从虚拟树选择。懒猫下载器默认保存到 /懒猫网盘/下载，目标不同时会在校验入库后清理任务源视频。115 挂载支持离线写入；夸克挂载需使用“夸克网页扫码登录”（网页 Cookie）才支持离线下载，TV 端扫码只返回浏览令牌，不支持离线下载。
- 115 与夸克登录后会识别并记录「实际登录端」：115 从 Cookie 中 `UID` 的 `ssoent` 段解析登录客户端；夸克按网页扫码 Cookie（夸克网页端）与 TV 令牌（夸克TV端）区分实际登录端，并同时记录登录时所选端是否匹配。设置页和挂载列表显示「实际登录端」，与所选端不一致时提示。
- 可选的网盘加速默认关闭。连续无进度达到设定分钟数后，按勾选顺序向 115 账号提交链接。成功后暂停原任务，云端临时目录需要自行清理。
- 自动追番和小龙猫提交的视频使用同一个目标。应用会保存管理员的委托票据供后台使用。授权失效时请重新打开应用，再次检查并保存。
- 在设置中滑动连接小龙猫，把生成的连接说明发送给小龙猫，确认连接后可启用自动选源和下载检查。

## 开发

```bash
git clone --recurse-submodules https://github.com/zccrs/anifin.git
cd anifin
git submodule update --init --depth 1 builtin_meta
cd web
npm ci
npm run build
npx tsc --noEmit
npx playwright install chromium --only-shell
npm run test:e2e
cd ..
python3 -B -m unittest discover -s tests -v
```

Playwright E2E 不在 `quality-gate.yml` 阻塞门禁里：仅在 PR 改动界面相关路径（`web/**`、`app/static_web/**`、`.github/workflows/playwright-e2e.yml`）时由 `Playwright E2E` workflow 自动运行，其他 PR 不跑；也可在 GitHub Actions 手动触发（`workflow_dispatch`），或本地运行 `cd web && npm run test:e2e -- --reporter=line`（或 `bash scripts/test_all.sh --e2e`）。

> `builtin_meta/` 指向 `anifin-meta` 的拆分总入口：根目录只保留公共索引、`automation/`、`tools/` 和 `meta/<year>` 子模块，不再保留扁平的 `动漫/`、`电影/`、`电视剧/` 目录。查看 2020 等年度数据请进入 `builtin_meta/meta/YYYY`（或对应的 `anifin-meta-YYYY` 仓库）；应用运行时使用独立的元数据镜像，而不是这个子模块里的扁平目录。

懒猫下载器本地探针：`python3 -B tools/local_lazy_drive_probe.py --video tests/fixtures/handshake.webm`，用模拟 MCP 和本地 HTTP 媒体验证授权请求、提交/轮询、落盘、STRM 播放与回调；不访问生产或外网，也不能替代真实懒猫安装/授权验收。

元数据缺口只读统计：`python3 tools/audit_meta_gaps.py --root builtin_meta`（`--json` 输出快照，`--compare old.json` 打印与上一轮快照的变化），口径固定，用于逐轮核对分集/作品级缺口。

跨作品分集重复审计：`python3 tools/audit_cross_work_episode_copy.py --meta-root builtin_meta`（`--json`、`--min-shared N`、`--min-ratio R`），列出同一系列（同 TMDB id 或同系列名前缀）两个条目里「剧集名+播出日期」完全相同的分集及其占比（`full_copy` 表示较短一侧整季被复制）。

分集标题补齐（B 站番剧缓存）：`python3 tools/backfill_episode_titles_bili.py --root builtin_meta [--search N] [--apply] [--json]`（默认 dry-run）。用 `builtin_meta/bili_matches.json` 里每集的 `long_title` 补 catalog 中占位/空白的 `name`：只处理单季作品，要求 B 站标题与作品标题（去 `<em>`、去版本后缀后）规范化全等、集数相等、`long_title` 为中文非占位标题，已有真实标题绝不覆盖；`--apply` 写 catalog `name`、分集 NFO `<title>` 与 `provenance/bili_episode_titles.json`。`--search N` 才会联 B 站搜索接口（仅命中项写入缓存）。

下载来源采集含 B 站：`python3 tools/collect_download_sources.py`（及 `tools/backfill_download_sources.py`）除蜜柑/DMHY/ACG.RIP/Nyaa 外，还调用 `app/vbili.py` 采集 B 站官方番剧分集与 UP 主单集/4K 修复视频，写入 `.sources.json` 的 `source: "bilibili"`、`direct: true`、`bili_ep` 字段（格式见 `docs/download_sources_format.md`）。搜索默认匿名：采集端自动获取访客 `buvid3`/`buvid4`（`finger/spi`），不要求登录；触发风控时可设环境变量 `ANIFIN_BILI_COOKIES` / `BILIBILI_COOKIES` 或 `--bilibili-cookies` 传入登录 cookies。应用内 B 站直下播放仍需在「设置 → 下载来源 → 哔哩哔哩」扫码登录。

跨作品分集复制修复：`TMDB_API_KEY=<key> python3 tools/fix_cross_work_episode_copy.py --root builtin_meta [--apply]`（也可用 `--config` 指向含 `tmdb.api_key` 的凭据 JSON；默认 dry-run，`--json`、`--limit N`、`--min-votes`）。仅在以下条件同时成立时动手：两条作品同一 TMDB id、年份不同、当前分集签名完全相同，且 TMDB 全集池按年份切片后各自集数与自身分集数一致、两侧切片不重叠、当前内容正是对方那一年的切片。`--apply` 会先备份 catalog 与受影响目录，再写 catalog 分集 `name`/`aired`/`plot`/`rating`/`thumb`、分集 NFO 对应标签与 `provenance/cross_work_episode_copy_fixes.json`。

界面测试使用模拟 API，覆盖桌面和移动视口。真实网盘、媒体库与通知需在懒猫上另行验证。

前端源码位于 `web/src`，构建产物位于 `app/static_web`。后端入口为 `app/main.py`，默认监听 8787。开发环境可通过 `CHASEANIME_CFG` 指定配置文件位置。内嵌 Jellyfin 集成需要实际的 Jellyfin 地址和对应卷映射。

```bash
docker build --platform linux/amd64 -t lzcapp-chaseanime:latest .
python3 build_lpk.py --embed
lzc-cli app install release/cloud.lazycat.app.anifin-v1.0.2.lpk
```

## 元数据仓库

`anifin` 只放应用代码、应用镜像和 LPK 打包，不再包含元数据打包脚本。

元数据由 `anifin-meta` 管理，已按年度拆分（默认仓库名保持不变，owner 由环境变量或配置决定）：

- `<owner>/anifin-meta`：总入口，包含年份 meta 子模块引用、打包脚本和元数据镜像 Dockerfile
- `<owner>/anifin-meta-YYYY`：该年份文本元数据、图片对应的 `.anifin-stat` 及指向图片仓库的 `media` submodule
- `<owner>/anifin-media-YYYY`：该年份图片文件
- `<owner>/anifin-meta-common` / `<owner>/anifin-media-common`：跨年份公共图片与 `.anifin-stat`

运行时环境变量：`ANIFIN_GITHUB_OWNER`（GitHub owner，Actions 自动注入 `${{ github.repository_owner }}`）、`ANIFIN_GITHUB_REPO`（代码仓库 slug，默认 `<owner>/anifin`）、`ANIFIN_META_REPO`（元数据仓库 slug 或仓库名，默认 `<owner>/anifin-meta`）。三者都未配置时使用中性的 `anifin` 兜底；构建 LPK 的默认元数据镜像为 `ghcr.io/<owner>/anifin-meta:latest`，无 owner 时退回 `ghcr.io/zccrs/anifin-meta:latest`。

`.anifin-stat` 记录图片的 `size/mtime/mode/sha256/content_type` 和仓库内相对 `path`，不写仓库 owner 和 commit；应用侧通过根仓库与年度 meta 仓库的 submodule gitlink 同步得到 `meta_commit`/`media_commit`，写入 `/data/meta-git/state.json` 并据此动态拼 raw URL，FUSE 按需映射成虚拟图片文件。图片缓存命中时仅校验 size 立即返回并续期，sha256 在后台线程异步校验（同路径去重），不匹配时重新下载覆盖并通知 inode 刷新。Git 工作树排除图片 payload，只保留文本与 `.anifin-stat`；图片仍从 `anifin-media-YYYY` 按需下载。

本仓库 `Dockerfile` 的 `final` 目标通过 `META_IMAGE` 引入元数据镜像，可用 `--build-arg META_IMAGE=<ref>` 覆盖；默认 `lpk-code` 目标只包含应用代码。2.0.0 的 LPK 默认镜像已切换为 `ghcr.io/zccrs/anifin-meta:latest`（`build_lpk.py` 默认值，可用 `ANIFIN_META_IMAGE` 覆盖）；运行时把官方年度 Git 增量叠加到只读视图，用户修改写入 upper，图片按需下载至独立缓存 `/data/.anifin-image-cache`。没有 `/dev/fuse` 或 FUSE 不可用时按运行环境降级处理。

```bash
# 元数据镜像（在 anifin-meta 仓库执行）
git submodule update --init --recursive
python3 tools/prepare_meta_layers.py --src . --out build_meta
docker build -t ghcr.io/<owner>/anifin-meta:latest .

# 完整应用镜像（本仓库）
docker build --platform linux/amd64 -t lzcapp-chaseanime:latest .
python3 build_lpk.py --embed
```

默认 `build_lpk.py` 内嵌不含元数据的代码镜像。Jellyfin 运行时服务准备程序文件，元数据镜像服务通过懒猫的 sysbox 运行时直接挂载内建层并启动 Anifin 和 Jellyfin。可用 `ANIFIN_META_IMAGE=<registry ref>` 覆盖元数据镜像，`--remote` 可改用远程代码镜像调试。

## 独立 Docker Compose 部署（非懒猫）

仓库提供 `docker-compose.yml`（anifin + jellyfin 两个服务，数据都在 `./data`）和 `.env.example`：

```bash
git clone --recurse-submodules https://github.com/zccrs/anifin.git
cd anifin
git submodule update --init --depth 1 builtin_meta
cp .env.example .env
# 编辑 .env：ANIFIN_PUBLIC_BASE 改成局域网 IP 或域名，如 http://192.168.1.10:8787
docker compose up -d --build
```

- 访问 `http://<主机IP>:8787`；第一次启动会把内置元数据（约 1.6GB）复制到 `./data`，需等待片刻。
- `ANIFIN_PUBLIC_BASE` 不能用 `localhost`/`127.0.0.1`：jellyfin 容器和手机/电视播放器都要能访问它。
- 默认使用同 compose 的 jellyfin（共享 `./data` 挂载到 `/media/anif`，Anifin 自动初始化并接管）；已有外部 jellyfin 时可删掉 `jellyfin` 服务，把 `ANIFIN_JELLYFIN_HINT` 指向外部地址，并把 `./data` 挂载到外部 jellyfin 的 `/media/anif`。
- 不使用 Jellyfin 也可以只用 `anifin` 服务（移除 `CHASEANIME_JELLYFIN_HINT` 和 `depends_on`），前端、搜索、下载和视频流代理仍可用。
- 独立 Compose 模式沿用 `/data/builtin_meta` 兼容布局；本地自动元数据刷新已停用。Git 增量同步仍可用，但独立模式的元数据视图部署方式与 LPK 两层 FUSE 挂载不同。
- 仓库 owner 通过 `ANIFIN_GITHUB_OWNER` 配置（可配 `ANIFIN_GITHUB_REPO`、`ANIFIN_META_REPO`、`ANIFIN_META_IMAGE`）；compose 未设置时使用默认镜像 `ghcr.io/zccrs/anifin-meta:latest`。
- 内置元数据里的 `.strm` 都是**占位地址**，播放时由代理层按 `/v/...` 路径识别，并用**访问方请求的 Host** 动态签发当前地址（支持多域名），不在启动时扫描或迁移元数据。客户端播放请走 Anifin 的 `/jellyfin` 入口，不要直接连 Jellyfin 的 8096 端口。
- 「高级选项」里可配置 **用户元数据 Host**（`user_meta_host`，默认留空自动以懒猫内网环境为主，独立部署回退到 `public_base`）；保存修改后会自动重写用户元数据里已下载视频的 `.strm`（占位地址不处理），不写死任何个人或平台域名。

## 排查

- 首次打开请等待内置媒体服务初始化完成。
- 首页暂时没有作品时检查应用日志和元数据目录初始化状态。
- 收藏后未播放时，检查下载任务、用户库中的 .strm、Jellyfin 扫描状态和收藏转移通知。
- 下载失败时检查挂载登录状态、渠道和 115 离线权限。通知测试失败时检查目标地址和网络。

## 许可（REUSE）

本仓库每个文件的许可通过 `REUSE.toml`、`LICENSES/` 声明（符合 REUSE 3.3）：

- 应用代码/脚本/前端：**MIT**（`LICENSES/MIT.txt`）
- `app/data/` 下的小型元数据/翻译种子：**CC-BY-NC-SA-4.0 AND LicenseRef-ThirdParty-Content-AllRightsReserved**
- `builtin_meta/` 是独立仓库 `anifin-meta` 的 submodule，其许可见该仓库的 `REUSE.toml` / `NOTICE.md`

可用 `uv tool run reuse lint` 校验。

## GitHub 社区贡献

连接 GitHub 后，可在作品详情报告元数据错误、编辑并提交 PR。小龙猫可在用户授权后准备和提交贡献。详见 [GitHub 社区贡献说明](docs/github-community.md)。

## 正版观看平台与弹幕

详情页展示元数据仓库的 `platforms.json` 中的正版平台链接和地区。数据来自
[bangumi-data](https://github.com/bangumi-data/bangumi-data)，采用 CC BY 4.0。
平台链接随元数据增量更新，显示优先读取合并视图。

播放时由 Jellyfin Danmu 插件按 `danmu_api`（默认 `https://danmu-api.zccrs.heiyu.space`）实时获取弹幕。
插件 `EnableAutoDownload` 关闭，媒体库扫描不会请求弹幕；Anifin 在 `/jellyfin` 代理层检测开始播放请求
（`PlaybackInfo` 或 `Sessions/Playing`），对该集无弹幕时按需匹配并触发单集下载，同一集 5 分钟内去重节流。
代理同时提供 `/api/danmu/{itemId}` 查询与手动刷新（单集/整季 refresh）。元数据仓库的历史弹幕侧车
仍可作为兼容数据读取；无法唯一匹配的作品会跳过。采集和再分发时请遵守数据来源条款。
