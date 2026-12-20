# Anifin

运行在懒猫微服上的媒体追番管理工具。Anifin 管理元数据、追番任务和流地址，Jellyfin 提供媒体库浏览与播放。内置媒体服务随应用一同启动。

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
  M --> E[定时下载引擎]
  E --> S[发布源与网盘]
  S --> F[下载完成与 STRM]
  F --> J[Jellyfin 媒体库]
  U --> J
  J --> P[Anifin 取流代理]
  P --> S
  J -->|通过 Anifin 反代收藏| A
```

在任意 Jellyfin 客户端收藏内置服务的元数据作品时，反代捕获成功的收藏请求并登记追番。应用复制作品元数据，随后等待 Jellyfin 识别用户库中的对应条目，再转移该用户的收藏。扫描未完成时会重试。已有用户元数据时保留原文件并发送冲突通知。

取消原条目的收藏只改变收藏状态。Jellyfin 的媒体库条目仍由其扫描机制管理，Anifin 不调用删除媒体文件的接口。

## 目录布局

```mermaid
flowchart TD
  B["/data/builtin_meta<br/>内建元数据"] -->|季度或年份软链接| M["/data/meta<br/>可更新元数据"]
  M -->|追番时完整复制并解引用软链接| U["/data/user_meta<br/>用户元数据与 STRM"]
  B --> BC["动漫 / 电视剧 / 电影"]
  M --> MC["动漫 / 电视剧 / 电影"]
  U --> UC["动漫 / 电视剧 / 电影"]
```

默认 Docker 镜像包含内建元数据，可将元数据同步到共享卷供 Jellyfin 访问（需要额外约 1.7 GB 空间）；LPK 包内嵌的是不含元数据的小代码镜像，由 LPK 中的 meta 服务从远端的元数据镜像把元数据写入共享卷。默认目录中的软链接按季度或年份建立。用户更新或删除某一分组后，不会在每次启动时重建已删除的链接。追番复制会解引用元数据内部软链接，临时下载文件与原有 .strm 不会复制。

## 功能与设置

- 首页支持季度筛选、搜索、海报详情和右键菜单。详情展示分集、演职员与可用的媒体分段信息。
- 追番引擎支持定时检查和手动检查。默认检查间隔为 120 分钟，可在设置或作品配置中调整。
- 存储支持 115、夸克和固定的 /懒猫网盘。离线下载及取流能力取决于所选存储与账号权限。
- 视频下载来源支持哔哩哔哩（扫码登录），蜜柑计划 / Nyaa 可修改为自己的镜像或反向代理地址，也可添加任意带 `{query}` 占位符的自定义 RSS/Atom 搜索来源（如动漫花园、ACG.RIP 等）。
- 视频存储目录由用户选择，自动创建动漫、电视剧和电影分类。默认过滤儿童剧和 R18，可分别关闭或设置最低评分。季度更新可在任务进行时暂停或取消。
- 通知支持站内通知、Webhook、Bark 和 Telegram。Webhook 接收包含 title、body、kind、time 的 JSON。
- 内置媒体服务自动建库，设置中可管理媒体用户和扫描片头片尾。
- 小龙猫可通过 MCP 和技能连接 Anifin，辅助搜索、选源和质检。连接配置位于设置页。

## 超时与计划任务

在「设置 → 超时与计划任务」调整网络、搜索、网盘、视频流、通知、扫码、启动等待及取回时限。视频流超时按连接读取等待计算，网盘取回时限约束单次文件传输。

自动追番可按默认间隔检查，或选择每日执行时间和 IANA 时区。每日模式会在当天指定时间后补查一次。下载任务仍按轮询间隔检查，手动检查可随时执行。各作品已设置的检查间隔在间隔模式下优先使用。

115 离线下载通过 p115client 调用 115 接口。其创建目录、提交任务、按状态轮询的流程参考了 [OpenList 115 驱动](https://github.com/OpenListTeam/OpenList/blob/main/internal/offline_download/115/client.go)，应用无需安装 OpenList。

## 播放流模式

设置中可选择代理或直连，默认使用代理。代理模式由 Anifin 转发视频并支持 Range 请求。直连模式根据当前 Jellyfin 用户和作品的挂载账号获取网盘链接，通过 HTTP 301 跳转。获取链接或服务端探测失败时会回退代理。部分网盘链接受客户端 IP、请求头和有效期限制，跳转后客户端遇到的错误无法由服务端自动重试，此时可切换代理模式。

## 视频存储目录和懒猫下载器

- 需要微服系统 1.5.2 或更新版本，并允许文稿访问和应用间用户委托。系统 1.7 起需要管理员显式授权兼容文稿目录。
- 存储页的固定挂载名为「懒猫网盘」。目录选择器显示完整虚拟路径，挂载名不能包含路径分隔符 /。
- 管理员在设置中选择共享媒体库的视频目录。保存前会检查下载器的 MCP 工具和任务列表权限，并测试目录可写性。失败时保留原配置。
- 视频目录从虚拟树选择。懒猫下载器默认保存到 /懒猫网盘/下载，目标不同时会在校验入库后清理任务源视频。115 挂载支持离线写入，夸克目前仅支持浏览，无法作为下载目标。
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

界面测试使用模拟 API，覆盖桌面和移动视口。真实网盘、媒体库与通知需在懒猫上另行验证。

前端源码位于 `web/src`，构建产物位于 `app/static_web`。后端入口为 `app/main.py`，默认监听 8787。开发环境可通过 `CHASEANIME_CFG` 指定配置文件位置。内嵌 Jellyfin 集成需要实际的 Jellyfin 地址和对应卷映射。

```bash
docker build --platform linux/amd64 -t lzcapp-chaseanime:latest .
python3 build_lpk.py --embed
lzc-cli app install release/cloud.lazycat.app.anifin-v1.0.2.lpk
```

默认 `build_lpk.py` 内嵌**代码镜像**（不含元数据，约 100MB），同时在 manifest 中声明远程 `meta` 服务（`registry.lazycat.cloud/zccrs/zccrs/anifin:37a82e7d803cbf23`）提供内置元数据；应用启动后立即监听 HTTP，后台初始化元数据并刷新媒体库。LPK 不内嵌 1.7GB 元数据，也无需从网上拉取代码镜像。可用 `ANIFIN_META_IMAGE=<registry ref>` 覆盖元数据镜像，`--remote` 可改用远程代码镜像（调试用）；测试使用 `docker build --target with-meta`。元数据由独立的 [anifin-meta](https://github.com/zccrs/anifin-meta) 子模块管理，版本标签见其 `v1.0.0`。首次安装需要下载内嵌 Jellyfin 镜像，启动与扫描可能需要较长时间。测试真实下载、网盘登录和外部通知需要用户自己的账号或服务。

## 排查

- 首次打开请等待内置媒体服务初始化完成。
- 首页暂时没有作品时检查应用日志和元数据目录初始化状态。
- 收藏后未播放时，检查下载任务、用户库中的 .strm、Jellyfin 扫描状态和收藏转移通知。
- 下载失败时检查挂载登录状态、渠道和 115 离线权限。通知测试失败时检查目标地址和网络。

## 许可（REUSE）

本仓库每个文件的许可通过 `REUSE.toml`、`LICENSES/` 声明（符合 REUSE 3.3）：

- 应用代码/脚本/前端：**MIT**（`LICENSES/MIT.txt`）
- `app/data/` 下的小型元数据/翻译种子：**CC-BY-NC-SA-4.0 AND LicenseRef-ThirdParty-Content-AllRightsReserved**
- `builtin_meta/` 是独立仓库 `zccrs/anifin-meta` 的 submodule，其许可见该仓库的 `REUSE.toml` / `NOTICE.md`

可用 `uv tool run reuse lint` 校验。
