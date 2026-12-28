# `feat/meta-layout-fuse` 验收与测试计划

## 目的与边界

本计划覆盖 `feat/meta-layout-fuse` 从 `origin/feat/meta-layout-fuse` 到当前 HEAD 的全部已提交变更：只读下层+upper 两层 FUSE 视图（另有独立临时图片缓存第三层 `/data/.anifin-image-cache` 作为存储展示，不参与合并）、缓存通知、构建包测试公开根路径、缓存过期、点播来源异步刷新、设置页/about、弹幕 API 默认值，以及随后的分散乱序回归用例。验收对象是测试包 `cloud.lazycat.app.anifin-fusetest`。**禁止安装、升级、重启、改配置或写数据到正式包 `cloud.lazycat.app.anifin`**；正式包只允许读取 `config.json` 中运行网盘集成所需的凭据，并将凭据临时注入测试包配置，不写回正式包。日志、报告和提交不得包含 token、Cookie、密码或完整凭据。

测试包与正式包使用独立数据目录、Jellyfin 配置/缓存目录。若未能确认当前运行包的 ID、绑定目录和可写目标均指向 fusetest，停止所有需要写入的操作。网盘链路先使用只读查询；只在测试账号/测试包允许的目标目录内创建测试任务及文件，不删除或覆盖用户已有文件。

## 验收分级与通过标准

| 层级 | 范围 | 通过标准 | 环境/限制 |
|---|---|---|---|
| 单元/回归 | Python unittest，FUSE 逻辑 fake filesystem，构建器，异步来源 fake engine | 全部相关用例通过；异常、冲突、失败回退和时序断言均通过；随机种子可复现 | Python 项目依赖；不需要 `/dev/fuse`；命令见执行记录 |
| 前端构建/E2E | `web` 构建、TypeScript、Playwright 页面测试 | 构建和类型检查成功；桌面/移动页面关键交互通过，无 console/page error | Node/npm；Playwright Chromium；mock API |
| 包/容器 | LPK manifest、测试包安装态、容器和 FUSE 运行时 | 只更新 fusetest；`/dev/fuse`、权限、服务健康正常；正式包版本、运行态和数据无变化 | `cloud.lazycat.app.anifin-fusetest`、Lazycat sysbox-runc/FUSE |
| 页面浏览器 | fusetest 页面设置/About、详情弹幕、播放/下载 | 页面可访问；设置无元数据增删入口且 About 正常；弹幕区块正常；操作后页面无错误 | 登录态浏览器、fusetest URL |
| 真机网盘 E2E | 115 或夸克现有挂载：点播→下载→播放 | 真实凭据只用于 fusetest；新来源后台刷新不阻塞首次点播；测试任务完成、下载内容可播放；测试文件及配置范围明确 | 正式包配置只读获取凭据；网盘可用性与媒体服务在线 |

**总通过门槛：**单元、构建/E2E 与包/页面关键验收全部通过；至少一条真实网盘 E2E 跑通。若硬件或授权环境不可用，按“阻塞”报告，不能将模拟结果记为通过。

## 覆盖矩阵

| ID | 改动/验收点 | 主要测试层级 | 通过标准及负向场景 |
|---|---|---|---|
| FUSE-01 | 只读下层由 Git 元数据与 base 镜像组成；upper 是唯一可写层 | 单元、容器真机 | 下层文件可读，写/截断/重命名只落 upper；下层不可被改写；同名优先级符合约定；upper 白化下层文件正确 |
| FUSE-02 | `/data/meta-view` 与 `/data/user-library` 都由 FUSE 提供并共享两层数据（图片缓存 `/data/.anifin-image-cache` 为独立第三层存储展示，不参与合并） | 单元、容器真机、页面浏览器 | 两路径挂载/访问成功；用户库只投影符合条件作品；对 upper 的变化可见；重启后挂载恢复；挂载失败时应用报告错误且不静默写入底层 |
| FUSE-03 | 旧 `/data/meta-local` 与 `/data/user-library-upper` 一次性导入 upper | 单元、容器真机 | 新文件导入且原目录保留；冲突不覆盖现存 upper；重复启动幂等；断电/半迁移后重试安全 |
| FUSE-04 | FUSE 内核缓存失效通知（inode/entry/delete） | 单元、容器真机 | 写入、创建、删除、重命名后外部观察立即一致；notify 不在 FUSE callback 同步调用；缺少 libfuse 符号/返回错误时安全降级并只记录一次 |
| IMG-01 | `.anifin-stat` 图片虚拟 stat/readdir 与按需下载、缓存 | 单元、页面/容器 | getattr/readdir 不触发下载；首次 read 下载一次、二次读取命中缓存；下载失败可重试且不暴露半文件；manifest/repository 前缀和有/无文件场景正确 |
| IMG-02 | 图片缓存过期设置：默认 90 天、0 永不清理、正数按天清理；访问续期 | 单元、设置页 | 默认值及配置持久化正确；90 天边界两侧正确；0 不删除；访问后 mtime/到期重新起算；非法值回退 90；清理不误删临时/非缓存文件 |
| BUILD-01 | `ANIFIN_TEST_PUBLIC=1` 只给测试包公开根路径 `/` | 单元、包 | fusetest manifest 含根路径；未设置时正式 manifest 不得有 `/`；构建包 ID 精确为 `cloud.lazycat.app.anifin-fusetest`；自动化断言阻止误把测试变量带进正式包 |
| BUILD-02 | owner 环境变量化、镜像/仓库 owner 解析 | 单元、构建包 | `ANIFIN_GITHUB_OWNER`、GitHub Actions 环境、镜像/manifest 回退顺序准确；空值、URL、owner/repo 与异常输入有覆盖；构建出的镜像仓库一致 |
| UI-01 | 设置页移除元数据自动刷新/增删入口，About props 修复且设置可打开 | 单元、Playwright、页面浏览器 | 设置页可加载/保存其他设置；元数据增删控件/请求消失；About 版本和链接可见；刷新、窄屏和后端失败状态无 JS 错误 |
| UI-02 | 弹幕区块与插件同步 | 单元、Playwright、页面浏览器 | 详情弹幕组件显示且插件配置生效；默认 `danmu_api` 为 `https://danmu-api.zccrs.heiyu.space`；非法 URL 被拒，已有用户设置保留 |
| PLAY-01 | 点播触发即后台查找新来源；先用既有来源 | 单元、真机 E2E | 既有来源可立即排队/返回，实时搜索在 daemon 后台执行；重复触发受并发/冷却限制；在线候选原子写入 sidecar；不阻塞播放器请求 |
| PLAY-02 | 异步来源搜索失败时兜底 | 单元、真机 E2E | 既有来源可用时后台失败不影响当前播放；既有来源缺失时在线刷新成功后只补入一个任务；刷新失败有明确记录、无重复任务/死锁 |
| PLAY-03 | `stat` sidecar path 仓库前缀解析 | 单元、容器 | 仓库相对路径、带 Git 前缀路径、manifest owner 与配置 owner 组合产生正确 URL；空/越界/不匹配前缀拒绝或回退，不把路径拼错到错误仓库 |
| DAN-01 | 同步弹幕 API 与插件服务默认 URL | 单元、页面 | 默认地址在后端默认配置、插件 manifest 和前端读取一致；升级保留用户自定义地址 |
| RAND-01 | 随机组合及乱序执行（非 happy path） | 单元/回归 | `tests/test_today_feature_scatter.py` 使用固定可复现种子；至少运行默认种子和 3 个不同种子；操作顺序打乱；覆盖层冲突、只读白化、缓存命中/过期、截断/重命名混合次序及回退 |
| REAL-01 | 115/夸克真实网盘点播→下载→播放 | fusetest 真机 E2E | 至少选一个已有挂载；凭据来源仅为正式包 config 的只读读取；测试配置仅写入 fusetest；验证点播返回、后台查源、下载落地、播放器成功打开并有实际数据；凭据不打印、不入 Git、不写回正式包 |

## 执行顺序与隔离规则

1. 记录分支、HEAD、工作树原状和两应用 package/version/status；先检查正式包与测试包绑定目录。未确认隔离前不做部署或文件写入。
2. 运行直接相关 Python 单测，再运行全量 Python unittest；将随机测试以默认 seed 和额外 seed 运行，失败可直接复现。
3. 运行前端类型检查、生产构建和 Playwright E2E；保存摘要，不保存敏感页面数据。
4. 本地构建只用 `ANIFIN_PACKAGE=cloud.lazycat.app.anifin-fusetest ANIFIN_TEST_PUBLIC=1`；检查生成 manifest 的包名/public_path。另以正式包默认变量做只读构建检查，断言 public_path 中不存在 `/`。安装/更新只允许目标 `cloud.lazycat.app.anifin-fusetest`。
5. fusetest 容器内检查 FUSE 挂载、容器日志、启动健康、元数据读写、旧目录导入和 cache notify。页面浏览器验证设置/About/弹幕交互。
6. 读取正式包 `/data/config.json` 只用于提取现有 115/夸克挂载凭据；不得复制正式包整个配置。对敏感值在内存中筛选后，通过受控方式加入 fusetest 的专用配置。验证凭据确属现有挂载，然后执行 REAL-01。不得在日志、终端回显、截图、测试产物、文档或 Git 中记录凭据。
7. 结束时复查正式包 version/status/config 文件 mtime（可读取元信息/哈希，不输出内容）未变；确认 fusetest 任务和文件范围，清除临时凭据副本；填执行矩阵与风险。

## 执行记录

下表由本轮执行者逐项填写。`通过`必须附命令或可复核观察；未能运行写明阻塞依赖，不以推测替代结果。

| 项目 | 状态 | 证据/原因 |
|---|---|---|
| 本地相关单元/回归 | 通过 | Python 3.12；`python -B -m unittest tests.test_meta_fuse tests.test_today_feature_scatter tests.test_build_lpk tests.test_danmu_plugin tests.test_download_manager tests.test_download_manager_flow -v`：89 项通过。覆盖双层、缓存过期/续期、通知 fake libfuse、owner/public path、弹幕默认值和异步来源。 |
| 随机种子矩阵 | 通过 | `test_today_feature_scatter` 默认 seed `20261227`、以及 `17`、`89433`、`20251209` 各运行一次，4/4 通过。 |
| 全量 Python unittest | 通过 | 2.0.0 复核 **1401 项运行 OK、3 项跳过、0 失败/错误**（含本轮新增 Git 基座/API 设置回归测试）。此前 1389 项基线的无 ffmpeg 环境 skip 处理修复见提交 `7283ce7`；该修复与全部既有用例保持通过。 |
| 前端生产构建/类型检查 | 通过 | Node v24.24.0；直接调用本地 Vite 与 TypeScript CLI。Vite 构建成功（有既存大 chunk 提示）。 |
| 前端 Playwright E2E | 通过 | 环境：Node `/opt/alma-server/runtime/node`；Chromium 已安装于 `~/.cache/ms-playwright/chromium_headless_shell-1260`，动态库解压在 `/tmp/chromelibs`（`LD_LIBRARY_PATH=/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu`）；`npm` 使用 `/tmp/pwshim/npm`（仅 shim `run dev`）。命令：`cd ~/workspace/anifin/web && PATH=/tmp/pwshim:/opt/alma-server/runtime/node:$PATH LD_LIBRARY_PATH=/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu /opt/alma-server/runtime/node node_modules/@playwright/test/cli.js test --reporter=line`。2.0.0 复核结果：**52 项（桌面/移动各 26）全部通过（1.3m）**，含新增 `storage shows three metadata layers`；此前 48 项基线通过。既有 `.gbtn:active` 修复与过时选择器修复保持通过。 |
| 测试包 manifest/包 ID 断言 | 通过 | `tests.test_build_lpk` 中测试根路径开关和 owner 解析通过。fusetest 当前安装 `cloud.lazycat.app.anifin-fusetest` `2.0.0`：当前 manifest 含 `subdomain: anifin-fusetest`、`public_path: /, /jellyfin, /v/signed`、独立 bind 路径 `/lzcapp/var/anifin-fusetest`、`/lzcapp/var/jellyfin-config-fusetest`、`/lzcapp/var/jellyfin-cache-fusetest`；LPK `cloud.lazycat.app.anifin-fusetest-v2.0.0.lpk`；`/api/about` HTTP 200 返回 `version: 2.0.0`。正式应用 `cloud.lazycat.app.anifin` 本轮未部署或修改。 |
| fusetest FUSE/容器实机 | 通过（2.0.0） | 通过 LightOS `lzc-docker` 复核：fusetest 5 个容器均运行（`app-1` healthy，`anifin-1`、`jellyfin-1`、`jellyfin-runtime-1`、`nginx-1` 正常）；`/data/meta-view` 与 `/data/user-library` 为 `anifin-meta` FUSE 挂载并已在本轮补证中读写验证；`/api/about` HTTP 200 返回 `2.0.0`；`/api/builtin/stats` 返回 `in_image=true`、`work_files=74782`、`catalog_size=3984479`、`builtin_total=2149`；`/app/meta_git/base.git` 存在。本轮未对正式包执行部署、重启或修改。 |
| fusetest 页面浏览器 | 通过（Chromium 抽查） | 本地 Chromium（Playwright headless）访问 `https://anifin-fusetest.zccrs.heiyu.space`（`/api/about`=1.2.18-test）：首页 `/` 与 `/api/about` 均 HTTP 200；搜索栏输入「一杆青空」后真实鼠标点击「取消搜索」，搜索框与结果面板关闭、顶部导航恢复；点击结果进入详情页，标题、评分 5.9、12 集、简介、演员配音及 E01–E12 分集与播出日期均正常渲染；控制台 `console error=0`、`pageerror=0`（仅页面关闭时 `/api/events` SSE `ERR_ABORTED`，非控制台报错）。页面加载新 bundle `assets/index-o1Ne65PK.css`，其中含 `button.gbtn:active` 修复。 |
| 点播来源异步逻辑（验收G） | 通过（1.2.19-test） | 1.2.18-test 首轮只读观察发现后台刷新未写回 sidecar；修复提交 `9d38e5db04`（`fix: persist live source refresh episodes without explicit ep fields`）后，证据来源 hc:t1j 在 1.2.19-test 实机复测：后台刷新成功写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`），84 项单测通过。首轮 1.2.18-test 观察证据与根因保留在下节「验收 G」。 |
| 2026 秋季番空 sources 补源（验收K） | 通过（新增 14，剩余 85 无可用源） | 在 99 个空 sidecar（26 部作品）上逐部复核 mikan/DMHY/Nyaa/AnimeGarden/AniBT 及 Bangumi 中/日/英文/罗马音别名；新增 14 个真实 Nyaa 来源并校验 JSON/磁力/infohash/集号映射，剩余 85 个经复核确无对应来源、未硬造数据。详见下节「验收 K」。 |
| 真实 115/夸克 E2E | 通过（1.2.19-test，验收J） | fusetest 以 115 主挂载 `m314fc44788` 完成真实点播→下载→播放，夸克备用挂载 `ma8c0b2d953` 仅配置未使用；首轮 1.2.18-test 跑通真实链路并发现后台刷新 sidecar 落盘缺陷，修复部署 1.2.19-test 后复测后台刷新、Jellyfin PlaybackInfo 与签名流通过。详见下节「验收 J」。 |
| FUSE-01 实机补证 | 通过（1.2.19-test） | `lzc-docker exec ...jellyfin-1` 运行时 Python：lower `README.md` 只读不变；view 写入 copy-up、truncate、rename+whiteout、unlink whiteout 后验证；upper 探针经 `lzc-docker restart ...jellyfin-1` 后仍可读。详见下节「实机验收补证」。 |
| FUSE-02 实机补证 | 通过（1.2.19-test） | 追番 `7514d5c3b423` 后 user-library 仅投影追番路径（目录、非软链；非追番路径 ENOENT）；共享 upper 写入跨视图可见；取消追番后投影消失、lower 作品保留。详见下节。 |
| INV-01 实机补证 | 通过（1.2.19-test） | 同客户端预热 stat/read/readdir/negative dentry，peer 经 FUSE 写/创建/rename/unlink 后立即读到新大小、内容、mtime 与新目录项；libfuse 符号齐全、日志无 notify 错误。详见下节。 |
| CACHE-01 实机补证 | 通过（1.2.19-test） | TTL=1 天于 FUSE reload 后触发：2 天旧缓存删除、新鲜缓存与旧 mtime 元数据探针保留；TTL=0 旧/新缓存均保留；清理后恢复默认 90。详见下节。 |
| STAT-01 实机补证 | 通过（1.2.19-test） | 旧相对 sidecar 映射 `anifin-media-2010`、`anifin-media-2026/` 前缀剥离映射 `anifin-media-2026`；`cast/100114.webp` sidecar 隐藏、虚拟 stat 字段匹配且无预下载、首次读下载并缓存、二次读命中且刷新 mtime。详见下节。 |
| UI-01 实机补证 | 通过（1.2.19-test） | `/api/config` 保存 `public_base`/TTL/danmu 开关并经 `/api/state` 重载一致；非法 URL 被拒；既有敏感字段仅回显 `***已配置***`、原值不出现且不覆盖；fusetest 内部 nginx 根路径 API HTTP 200。详见下节。 |
| DM-01 实机补证 | 通过（1.2.19-test） | 默认 HTTPS API、非法 URL 拒绝；禁用/启用同步更新 Jellyfin XML（scraper/auto-download false→true）、插件目录保留、Jellyfin 重启就绪、Danmu 2.8.0.0 Active；1.2.19-test 日志含真实 `[弹幕API]弹幕下载成功`。详见下节。 |
| 2.0.0 构建与安装（代码镜像/meta 镜像/测试 LPK） | 通过 | master `ba705bc` 上按 CI 生成 blobless depth=1 `meta_git/base.git`（128K，`BASE_COMMIT=d0144f6b99fdb832408e7818b5ccba53635989f8`）；构建 code 镜像 `lpk-code`（`4fbc74d0477f`，476MB）、anifin-meta `d0144f6`（年度子模块已检出并生成 `build_meta`）meta 镜像（`287c32fd8a2a`，1.2GB）及 `ANIFIN_TEST_PUBLIC=1` LPK（112MB），仅安装到 `cloud.lazycat.app.anifin-fusetest` 2.0.0。 |
| 2.0.0 元数据 Git 基座/三层存储 | 通过 | `/api/meta/sync`（实际状态接口）返回 `has_git_base=true`、`base_commit=d0144f6b99fd`、`active_commit=abfd0766b48a`、`layout=split`、`last_error=""`；`/api/meta/storage/layers` 顺序 `upper`→`image_cache`→`git`，`/api/meta/storage?force=1` 三层均计入且 image_cache 独立；页面存储面板显示三层说明且 console error=0。 |
| 2.0.0 设置精简/默认直连/Onboarding | 通过（含旧配置兼容说明） | 浏览器设置页无 `元数据目录`、无 `收藏/追番默认下载范围`；三层说明与弹幕区块正常、console error=0。临时空 `CHASEANIME_CFG` 运行 `config.load()` 实测默认 `stream_mode=direct`、无 `favorite_download_mode`、`meta_dir=/data/meta-view`；fusetest 旧配置显式保存 `stream_mode=proxy`，兼容保留未改写。Onboarding 第 4 步「探测 git 加速源」可见；`POST /api/meta/sync/probe` HTTP 200 返回 5 个候选并推荐 `github`。 |
| 2.0.0 弹幕复核 | 通过 | `danmu.enabled=true`、默认 `https://danmu-api.zccrs.heiyu.space`；Jellyfin XML `scraper_enable=true`、`auto_download=true`；`/Plugins` HTTP 200 `Danmu 2.8.0.0 Active`；插件 `/api/danmu/search?keyword=我推的孩子` HTTP 200、39 条结果。 |
| 2.0.0 FUSE/缓存复核 | 通过 | lower `README.md` 51B/sha `72ae4fc8b24d7ce6`：copy-up 23B→truncate 8B、rename/unlink 产生 `.wh` 白化且 lower 不变，清理后恢复原 sha；同容器 peer 写/创建/重命名/删除后父进程立即读新内容/目录项；`FuseNotifier._configure()` 6 个 libfuse 符号齐全；TTL=1 删除旧 dummy 保留新 dummy、TTL=0 均保留、恢复 90；追番 `7514d5c3b423` 投影非软链且取消后投影消失。 |
| 2.0.0 测试补强 | 通过 | 新增 `test_meta_git.MetaGitTests.test_status_reports_git_base_and_ensure_initializes_official_repo`、`test_api_paths.ApiPathsTest.test_meta_sync_status_route_reports_embedded_git_base`、`test_config_patch_ignores_meta_dir_and_removes_legacy_favorite_mode`；全量 Python `1401 tests OK (skipped=3)`；Playwright 全量 52 项通过（1.3m），含新增 `storage shows three metadata layers` 与既有 `stream mode`/`onboarding probes`。 |
| PUB-01 公开根路径/子路径实机 | 通过（2.0.0） | `test_build_lpk` 5 项 OK（默认无 `/`，测试开关才加 `/`）；1.2.19 基线及 2.0.0 复核：2.0.0 根 `/` 200 HTML 9170B、新静态资源 `/assets/index-B-pNU4cT.js` 200 JS 1,170,800B、`/api/about` 200 JSON（`version=2.0.0`）；子路径 `/jellyfin/System/Info/Public` 200 Jellyfin 12.4.0，`/jellyfin` 静态/API 均不丢前缀，`/v/signed/invalid` 403 路由保留。详见下节。 |
| PLAY-02 异步来源失败兜底（本文件定义） | 通过（1.2.19-test + 单测） | 既有来源可用时后台刷新失败不阻塞播放；1.2.19-test 验收 G 写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`）；无既有来源兜底重试由 `test_download_manager_flow` 相关用例覆盖，无重复任务/死锁。详见验收 G。 |
| PLAY-02 正式版网盘只读链路（计划矩阵定义） | 阻塞 | 当前 fusetest `2.0.0` 仅 `local` 挂载、115/夸克 disabled 且无 cookies（`/api/state` 实查），无正式网盘只读凭据；本轮禁止触碰正式包，不能读取/复制正式凭据；验收 J 的 115 全链路需要创建云端离线任务（写操作）并清理测试文件，不符合只读标准；fusetest 已无遗留真实 strm，故本项不能实测为通过。 |
| 正式包未改动复核 | 通过（应用态） | 只读查看 manifest：正式包仍为 `1.7.1`、运行状态正常、公开路径没有 `/`；未调用正式包写入/升级操作。未读取配置文件内容，因此无法给出 config 文件哈希复核。 |
| 2.1.2-test 元数据 gitlink/media 基座与 2015 | 通过（基座核对） | `2.1.2-test`（`BASE_COMMIT=72c7bdced924`、`layout=split`、12 年份）；`/api/meta/sync` `has_git_base=true`；本地核对 root `meta/*` gitlink 与年度 meta→media submodule commit 全部一致（2015 meta `8b609e744cf7` → media `0ae5ceccc0a5`，2026 meta `fc1f9e7f3935` → media `8aad578f65c2`）。 |
| 2.1.2-test 元数据增量同步 | **通过（修复后复测）** | 修复前失败记录保留：上游 `f38b3334a403` 两次在按需拉取缺失 blob（289/209 个）后报 `按需拉取元数据失败`。修复提交 `3844592` 改为每 100 个 blob 分块 `git fetch --stdin --filter=blob:none` 批量拉取（3 次重试）；fusetest 重新部署后 `POST /api/meta/sync/check` 成功切换 `active_commit` `72c7bdced924`→`452f384bfff8`（313 文件）→`923332073184`（3144 文件）→`f3acc6e50101`（2822 文件），`last_error=""`、`is_running=false`；`versions` 仅保留当前版本、`current` 指向当前版本、`state.json` 与接口一致，stale 探针目录被自动清理；2015 meta `9b2c7d67e433`/media `0ae5ceccc0a5`、2026 meta `c92a5706339c`/media `8aad578f65c2` 正确。上游随后推进到 `58a03bbb7458` 也成功。证据采集后按清理要求恢复官方层基座 `72c7bdced924`、`versions=[]`。详见下节。 |
| 2.1.2-test 追番/user-library/来源选择 | 通过（含竞态观察） | 炒翻天（2026）追番选整季合集 `LoliHouse`（coverage 12/12、batch=true）；我推的孩子第二季（2024）选单集组 `jibaketa合成`；user-library 目录非软链、只投影追番路径、非追番路径不存在、upper 无复制；取消追番后投影消失并可清理。首轮 2026 追番读到一次缺 `source_groups/source_prefs`，复测正常。 |
| 2.1.2-test 真实 115 点播→下载→落地→Jellyfin 可播 | 通过 | 临时注入只读提取的 115 cookie + 测试挂载/目标；点播 `7473100b68db` S02E01 选单集源 `dmhy/jibaketa合成`（`cae2af910f63`），约 20s done，`S02E01.mkv` 463377582B，STRM 写入 upper（108B，`/v/115/`）；Jellyfin `PlaybackInfo` 直连/代理 200、MediaSources=1、mkv、直链/代理重写；STRM Range `0-262143` HTTP 206 262144B、MKV magic `1a45dfa3`；`/Videos/{id}/stream` 206 4096B。测试 115 文件已按精确 fid 删除（同名误匹配的 4 个文件已全部回收站还原并核对 state=true）。 |
| 2.1.2-test FUSE/缓存/notify | 通过 | copy-up/append/truncate/rename+whiteout/unlink whiteout 全部符合、lower 不变并恢复；peer 写/创建/rename 后父进程立即见新内容/目录项，无 notify 错误；图片缓存相对路径无前缀、TTL=1 旧删新留、TTL=0 保留、后台 sha 校验 3s 修复、恢复 90；三层存储顺序与统计、`meta:git`/`meta:image_cache` 浏览均通过。 |
| 2.1.2-test 设置/Onboarding/弹幕 | **通过（修复后复测）** | 设置默认 direct、无 favorite、无 meta_dir 可改、TTL 30→90、非法 stream/弹幕 URL 拒绝；git probe 两接口 5 候选推荐 ghproxy；弹幕 XML Enable/EnableAutoDownload/ServerUrl 正确、插件 `/Plugins` 200 Danmu 2.8.0.0 Active、`/api/danmu/search` 38 条。修复 `e4f7795`/`4e45296`/`20a6e62`/`62b1d3c`/`33bbbb7` 后：真实分集 `73F1DAB2-...`（`S03E01`）单集 refresh 12s 落盘 upper XML 3000B，provider `danmuapi:13641`，代理 `/api/danmu/{id}` 返回公共 origin `.../jellyfin/api/danmu/{id}/raw`、`/raw` 200 `text/xml` 3000B，既有 S02E01 `/raw` 200 9768B，季 refresh 200 并解析 `danmuapi:49302 (13 episodes)`，Episode 字段完整保留；已恢复禁用与清理。详见 DANMU-2.1.2 节。 |
| 2.1.2-test 自动化 | 通过（本轮回归） | anifin 全量 `1417 tests OK (skipped=3)`（18.8s，新增覆盖批量 promisor fetch、info URL 改写、Season 回退、并发串行化、缺 `ParentIndexNumber` 计数、完整 DTO 更新）；anifin-meta 既有 `10 tests OK` 本轮未改未重跑；Playwright 既有 52 项通过（本轮后端修复未改页面，未重跑）保留为自动化回归补充。 |
| 2.1.2-test 清理与正式包 | 通过（应用态） | 临时 cookie/脚本/临时 prod 配置副本已删除；fusetest 配置恢复无 115 凭据、无 mounts/video_target、follow/source_prefs/tasks/history 空、danmu disabled（XML Enable=false/AutoDownload=false）、TTL 90；upper 仅原有电影/电视剧目录；user-library 空；测试写入的 `DanmuID` provider 全部移除（0 行），误清 E10 字段已恢复；`meta-official/versions` 空、`current` 不存在、`state.json` 基座 `72c7bdced924`；正式包仅只读读取 config 提取 115 cookie、状态 `Installed`，无写入/安装/重启。 |
| 2.1.2-test LightOS 浏览器页面验收 | 通过 | `mcp-lightos lazycat agent_browser_browser_*`（Agent Search profile）访问真实 fusetest：首页/搜索/详情/设置/存储截图与 DOM 快照存 `docs/acceptance-assets/2.1.2-test/`；详情 31 图 0 坏图（海报 2000×3000），设置页无元数据目录/无收藏默认范围、`#stream-mode=direct`、弹幕开关 off，存储页三层说明；交互 errors `[]`；首页 1 条 `/api/img` 404 图片观察。详见下节。 |

### 执行环境注意事项

- `python3` 不在默认 PATH，执行时使用 `/home/alma/.local/bin/python3.12`。
- 环境提供 Node 二进制但没有 npm；生产构建和 tsc 通过本地 node_modules CLI 执行。Playwright Chromium 已安装于 `~/.cache/ms-playwright`，运行 E2E 需设置 `LD_LIBRARY_PATH=/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu`；`npm` 使用 `/tmp/pwshim/npm`（仅 shim `run dev`）。
- `fd5d09d` 已将按 `bc28426` 修复重新生成的 `app/static_web` 产物提交到 `feat/meta-layout-fuse`（新 CSS `assets/index-o1Ne65PK.css` 含 `button.gbtn:active`），1.2.18-test 已包含该 bundle；早期 Playwright mock-API 轮次的恢复说明仅保留历史背景，当前不再有未提交静态产物待恢复。
- 本轮期间工作区另有并发编辑（包括 `app/meta_fuse.py`、`tests/test_meta_fuse.py` 和元数据审计文件）；这些均未暂存进本计划提交。

### Playwright E2E 基线与过时用例修复记录

基线：`git worktree` 临时检出 master `b4bb13c` 到 `/tmp/anifin-master-base`，使用与上面相同的命令运行，结果 `15 failed, 33 passed (3.5m)`；修复前本分支测试结果同为 `15 failed, 33 passed`，`test-results/.last-run.json` 中 15 个失败用例 ID 与基线完全一致。这些失败均为 master 上已存在的过时用例（非本分支业务代码回归）。本轮先修复 `web/e2e/app.spec.ts` 中的过时选择器与交互步骤；随后对桌面端「取消搜索」真实鼠标点击失效做最小验证，确认是 `.gbtn:active { transform: scale(0.96) }` 同时作用于搜索栏容器 `div.gbtn`：mousedown 时容器从 688px 缩至 660.48px，按钮 x 从 951 移至 938.56，指针落点变为父容器，mouseup/click 目标为 `DIV.gbtn` 且搜索未关闭。已将 `web/src/styles.css` 改为仅 `button.gbtn:active` 缩放，复测按下前后按钮/容器 boundingBox 不变、click 目标为按钮且搜索关闭；e2e「取消搜索」恢复真实点击。修复后用同一命令重跑结果为 `48 passed (1.3m)`。修复项：

- `first visit guide, navigation, persistence and help replay`、`help page shows project info and stats`（桌面/移动）：改为先点击「设置」导航，再点击「关于」按钮进入帮助页。
- `follow dialog uses configured source channels`、`follow dialog reports errors and supports retry`（桌面/移动）：先点击「管理 ▾」展开菜单再点「开始追番」；渠道对话框已改为「搜索推荐渠道」下拉框且要求可用字幕组，mock 渠道补充 `groups` 并改用 `selectOption` 选择来源。
- `official platforms have attributed links`（桌面/移动）：先点击 `summary` 展开「正版观看平台」`<details>`，再断言平台链接。
- `failed download retry button only appears on the downloads page`（桌面/移动）：先点击「测试作品 第一季」分组展开下载历史，并在「失败任务」行定位「重试」按钮（避免误点同组另一条历史失败项）。
- `detail shows cast, source candidates and episode rating`（桌面/移动）：改用 `aria-label="查看第1集视频信息"` 的缩略图按钮定位评分角标；纠错按钮位置类断言更新为 `bottom-2`；来源候选已移至「视频来源」折叠面板，改为展开该面板并给 mock 来源补充 `group: '测试片源'` 后断言。
- `skip guide and inspect navigation, search, theme and notifications`（仅桌面）：点击「切换主题」后等待 `data-sweep` 动画层结束；「取消搜索」恢复真实鼠标点击（同时修复 `web/src/styles.css` 的 `.gbtn:active` 容器缩放问题，见上）。

### 2.0.0 版本实机验收补证（2026-12-28）

**构建证据**：构建机在 master `ba705bcff275`（代码内容为 `be5c042`，含 `992db39`/`9863e91`/`be5c042`）执行 CI 同款 `Prepare metadata Git base`：清空 `meta_git` 后对 `zccrs/anifin-meta.git` 生成 blobless depth=1 `meta_git/base.git`（128K），校验/更新到 `builtin_meta` gitlink `d0144f6b99fdb832408e7818b5ccba53635989f8` 并写 `BASE_COMMIT`。随后构建 `lpk-code`（`GITHUB_REPOSITORY_OWNER=zccrs`、`GITHUB_REPOSITORY=zccrs/anifin`、`GITHUB_META_REPO=anifin-meta`，镜像 ID `4fbc74d0477f`，476MB）；在 anifin-meta `d0144f6` + 年度子模块检出上运行 `prepare_meta_layers.py`（base=4954、static=84493、sources=14856、danmaku=152，638MB）并构建 meta 镜像（`287c32fd8a2a`，1.2GB）；以 `ANIFIN_PACKAGE=cloud.lazycat.app.anifin-fusetest`、`ANIFIN_VERSION=2.0.0`、`ANIFIN_TEST_PUBLIC=1`、`ANIFIN_META_IMAGE=anifin-meta-fuse:latest` 等环境变量执行 `build_lpk.py` 生成 `cloud.lazycat.app.anifin-fusetest-v2.0.0.lpk`（112MB，manifest `public_path: /, /jellyfin, /v/signed`），加载 meta 镜像后仅执行 `lzc-cli lpk install` 到 fusetest。全程未操作正式包。

| 2.0.0 检查项 | 结果 | 证据 |
|---|---|---|
| `/api/about` 与容器 | 通过 | HTTP 200 `version=2.0.0`，works=2149、episodes=27700、quarters=28；fusetest 5 个容器运行、`app-1` healthy；`/api/builtin/stats` `in_image=true`、`work_files=74782`、`catalog_size=3984479`、`builtin_total=2149` |
| `/api/meta/sync` Git 基座 | 通过 | HTTP 200 `ok=true`、`has_git_base=true`、`base_commit=d0144f6b99fd`、`active_commit=abfd0766b48a`、`layout=split`、`last_error=""`；代码镜像 `/app/meta_git/BASE_COMMIT` 与运行时 `/app/meta_git/base.git` 均存在。注：当前代码实际路由为 `/api/meta/sync`，无 `/api/meta/sync/status` 子路由 |
| `/api/meta/storage/layers` 三层 | 通过 | 顺序 `upper` `/data/.anifin-overlay/upper` → `image_cache` `/data/.anifin-image-cache` → `git` `/data/meta-official`；`/api/meta/storage?force=1` 三层 `exists=true`（upper 8,006,351B/97 files、image_cache 1,070,654,076B/9512 files、git 309,360,742B/74880 files，快照）；浏览器存储面板显示“三层从上层到底层排列：用户可写 → 图片缓存（临时写入） → git 只读，越底层越在下面” |
| 设置页/流模式 | 通过（旧配置兼容） | 浏览器设置页不含“元数据目录”“收藏/追番默认下载范围”；三层说明与弹幕区存在，console error=0。临时空配置 `CHASEANIME_CFG` 运行 `config.load()` 得 `stream_mode=direct`、无 `favorite_download_mode`、`meta_dir=/data/meta-view`；fusetest 旧配置显式 `stream_mode=proxy` 按兼容保留并由 UI 显示 `proxy`，本次未改写用户配置 |
| Onboarding 探测步骤 | 通过 | 浏览器 8 步指南第 4 步按钮 `第 4 步，探测 git 加速源` 与标题可见；实机 `POST /api/meta/sync/probe` HTTP 200，`recommended=github`，5 个结果：github ok 1928ms、ghproxy ok 2281ms、ghfast 失败、kkgithub 失败、ghproxynet ok 3045ms |
| 弹幕 | 通过 | `/api/state` `danmu.enabled=true`、默认 `https://danmu-api.zccrs.heiyu.space`；Jellyfin XML `scraper_enable=true`、`auto_download=true`、`ServerUrl` 正确；直接 `GET /Plugins` HTTP 200 `Danmu 2.8.0.0 Active`；插件 `/api/danmu/search?keyword=我推的孩子` HTTP 200、39 条结果 |
| 图片缓存过期 | 通过 | TTL=1 + reload + 读取虚拟图 `cast/100114.webp`（4404B、sha `5b05423125995c28`）：2 天 old dummy 删除、fresh dummy 保留；TTL=0 时 old/new 均保留；恢复 90 且测试 dummy 移除 |
| FUSE/whiteout/失效 | 通过 | 2.0.0 `/data/meta-view`、`/data/user-library` 挂载；lower README 51B、sha `72ae4fc8b24d7ce6` 在 copy-up 23B→truncate 8B、rename/unlink 白化后保持不变并成功恢复；追番 `7514d5c3b423` 投影路径非软链、跨视图可见、取消后清空；同容器 peer 写/创建/重命名/删除后父进程立即读到新内容/目录项；`FuseNotifier._configure()` 6 个 libfuse notify/context 符号齐全，无 notify/libfuse 日志错误 |
| 新增测试 | 通过 | 新增无网络单测 `test_status_reports_git_base_and_ensure_initializes_official_repo`、`test_meta_sync_status_route_reports_embedded_git_base`、`test_config_patch_ignores_meta_dir_and_removes_legacy_favorite_mode`；全量 Python `1401 tests OK (skipped=3)`；Playwright 全量 52 项通过（1.3m），含新增 `storage shows three metadata layers` 与流模式/Onboarding 用例（桌面/移动） |

**2.0.0 剩余未覆盖项**：`PLAY-02` 正式版网盘只读链路仍阻塞（无正式网盘凭据、禁止触碰正式包；验收 J 需写云端离线任务，不符合只读标准）；未重跑 `REAL-01` 真实云端下载/播放（fusetest 当前无云盘凭据）；未在 2.0.0 上重启容器验证 FUSE 重启持久性（避免再次触发 fusetest 实例状态滞留 STARTING；该项保留 1.2.19 实机证据）；现有 fusetest 旧配置的显式 `stream_mode=proxy` 未改为 direct（干净配置默认已实测 direct）。

### 验收 G：点播来源异步逻辑（1.2.18-test 观测 → 1.2.19-test 通过）

**复测（1.2.19-test，证据来源 hc:t1j）**：修复提交 `9d38e5db04`（`fix: persist live source refresh episodes without explicit ep fields`）部署后，hc:t1j 在 `1.2.19-test` 实机复测通过：后台刷新成功写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`），84 项单测通过。

**首轮单测**：`/home/alma/.local/bin/python3.12 -B -m unittest tests.test_download_manager_flow tests.test_download_manager -v` → `Ran 58 tests ... OK`；含 `tests.test_download_manager_flow.DetachedSourceRefreshTest.test_refresh_is_detached_persists_and_retries_with_fresh_sidecar`（ok）。

**触发入口（代码核对）**：
- `POST /api/work/download_episode`（`app/main.py`）→ `enqueue_trial_episode(..., trial=False)` → `app/download_manager.py::_refresh_sources_detached(..., fallback=True)`。
- 播放占位流 `/v/placeholder/<wid>/SxxEyy`（`app/placeholder.py::on_placeholder_playback`）→ `enqueue_trial_episode(..., trial=True)`，同样触发后台刷新。
- 本轮遵守只读边界，未发送写请求、未改 fusetest 配置/凭据、未装包/重启；使用并发验收J在 fusetest 上留下的现有日志与任务记录观察。

**只读观察证据**：
- 容器：`lzc-docker ps | grep -i anifin` 显示 fusetest 容器已运行约 52 分钟（`cloudlazycatappanifin-fusetest-anifin-1` 镜像 `a886bab179a8`，`cloudlazycatappanifin-fusetest-jellyfin-1` 内运行 `overlay_supervisor.py` 与 `app/main.py`），正式包容器为 6 小时前启动；`/api/about` 返回 `version: 1.2.18-test`。
- 日志（`lzc-docker logs --since 2026-12-28T01:25:00 --until 2026-12-28T01:27:30 cloudlazycatappanifin-fusetest-jellyfin-1`，过滤 Jellyfin 行）：
  - `01:26:11 通用视频下载已加入：【我推的孩子】 第二季 → 动漫`
  - `01:26:11 试看任务已保存，当前任务数 1`
  - `01:26:11 单集试看已排队：【我推的孩子】 第二季 S02E01`
  - `01:26:12 Nyaa 搜索失败 【我推的孩子】 第二季: HTTP Error 403: Forbidden`
  - `01:26:14 来源 蜜柑计划（国内）: 21 条` / `来源 动漫花园 DMHY: 41 条` / `来源 蜜柑计划（国际）: 21 条`
  - `01:26:24`/`01:26:30 引擎一轮结束 ...`（01:26:30 `done: 1`）；`01:26:35 下载后刷新媒体库 → {'ok': True, 'code': 204}`；`01:26:47 触发媒体分段扫描`
- `/api/downloads` 只读：仅 1 条 history（work `7473100b68db`，`【我推的孩子】 第二季`，S2E1，`trial: true`，`status: done`，`added: 1798392371` = 01:26:11，`at: 1798392390` = 01:26:30）；当前 `tasks: []`，无重复任务；未见 `在线来源兜底已加入下载` 日志（既有任务处于活跃队列，符合 `already_queued` 不重试逻辑）。
- `/api/work?id=7473100b68db` 只读：S2E1 有 4 个来源（来自既有 sidecar）。
- FUSE/sidecar 只读检查：`/data/meta-view/动漫/2024年-夏季番/【我推的孩子】 (2024)/Season 02/` 下仍只有 13 个旧 sidecar（`【我推的孩子】 第二季 - S02E01.sources.json` … `S02E13.sources.json`），mtime epoch `1798388758`（2026-12-28 00:25:58，早于应用 00:40:13 启动）；`/data/meta-view`、`/data/meta-local` 与 `/data/.anifin-overlay/upper` 均未出现本次刷新应写的 `S02E01.sources.json` 等新文件；upper 中 01:25 之后仅新增下载完成产生的 `.strm` 与 `.wh.…tmp-writing`。即：01:26 触发的后台刷新没有把在线候选写回 sidecar。

**根因（对应 1.2.18-test 部署代码 / `fd5d09d`）**：
- `app/engine.py::_rss_items()` 返回的原始 RSS 条目只有 `title/torrent/infohash/pub/size`，没有 `ep`/`episode`。
- `app/download_manager.py::_refresh_sources_detached()` 只给条目补 `season`，随后调用 `app/engine.py::_normalize_season_items()`；后者只用 `_item_episode(it)` 解析标题做过滤，只有绝对集号需要减去前季集数时才写入 `it["ep"] = mapped`，普通本季集号（1..13）保持原样，仍无 `ep`/`episode` 字段。
- `app/download_manager.py::_persist_live_sources()` 按 `item.get("episode") or item.get("ep") or 0` 分组，全部条目得到 0 被跳过，`grouped` 为空，因此不写任何文件且不报错。
- 由于刷新结果未落盘，`fallback` 分支中的 `enqueue_trial_episode(..., _refresh=False)` 仍从磁盘 sidecar 取源，新来源重试兜底在真实数据下拿不到新候选；本轮因已有活跃任务（`already_queued`）未走到重试。单测 `test_refresh_is_detached_persists_and_retries_with_fresh_sidecar` 的 fake `item()` 自带 `"episode"` 字段，因此未覆盖真实 RSS schema。

**结论**：验收G **通过（1.2.19-test 复测，证据来源 hc:t1j）**。1.2.18-test 首轮观察暴露的「在线候选未写回 sidecar」已由修复提交 `9d38e5db04` 修复：`_persist_live_sources()` 在条目缺少显式 `episode`/`ep` 字段时改用 `E._item_episode(item)` 从标题解析集号。1.2.19-test 实机复测中后台刷新成功写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`），84 项单测通过；可确认「先用既有来源立即排队、后台刷新不阻塞、活跃任务存在时不重复建任务、在线候选原子写回 sidecar」，兜底重试逻辑由单测覆盖。此前 1.2.18-test 的阻塞观察保留作历史记录。

### 验收 J：真实 115/夸克 E2E（1.2.19-test 通过）

**测试对象与边界**：fusetest 包 `cloud.lazycat.app.anifin-fusetest`；115 主挂载 `m314fc44788` 实际下载，夸克备用挂载 `ma8c0b2d953` 仅配置未使用；作品 `【我推的孩子】 第二季`（ID `7473100b68db`，2024），第 2 季第 1 集 `Tokyo Blade`，来源 `dmhy / jibaketa合成`。凭据仅在 fusetest 内临时使用，未写入日志、文档或 Git；正式包未写入/升级/重启。

**执行说明**：首轮 `1.2.18-test` 完成 115 只读查询、点播触发、后台任务、strm 落盘与真实 Range 播放，并暴露后台在线来源未写回 sidecar 的缺陷；修复提交 `9d38e5db04` 部署到 `1.2.19-test` 后，实机复测后台刷新 sidecar、真实 strm、Jellyfin PlaybackInfo 与签名流播放通过，随后清理测试文件并恢复测试配置。

**证据链**：
- 115 只读查询：`/api/video-tree?path=/115/小龙猫/视频` HTTP 200、`ok=true`、5 项，目标挂载可读；115/夸克只读查询均正常。
- 点播触发：`PlaybackInfo` 请求 0.089s 即返回并异步触发试看，不等待下载或后台查源；试看任务 3s 后保存。真实 Jellyfin 用户认证后 `PlaybackInfo` HTTP 200、`MediaSources=1`。
- 后台任务耗时：115 离线任务 01:26:08 触发、01:26:11 保存、01:26:30 完成（约 22s），`status=done`、云任务状态完成、进度 100%，未回退夸克。
- strm 落盘：真实 strm 写入 `/data/meta-view/动漫/2024年-夏季番/【我推的孩子】 (2024)/Season 02/【我推的孩子】 第二季 - S02E01.strm`（mtime 01:26:29），指向 115 播放地址。
- 115 目标文件：`动漫/【我推的孩子】 第二季 (2024) {tmdb-244377}/Season 02/S02E01.mkv`，大小 `463,377,582` bytes（`size_bytes=463377582`）。
- 真实 Range 取流：`Range: bytes=0-262143` → HTTP 206、返回 `262,144` bytes、`Content-Range: bytes 0-262143/463377582`；MKV magic `1a45dfa3`，前 256KiB SHA-256 前缀 `38758e24a7ef355a`。
- Jellyfin 播放与签名流：`PlaybackInfo` HTTP 200（1.2.19-test 实机约 4.5s）返回签名播放地址；对签名地址同 Range 请求 HTTP 206、`262,144` bytes，`Content-Range` 与 magic/哈希一致（`1a45dfa3` / `38758e24a7ef355a`）。
- 后台刷新不阻塞：在线搜索返回 83 条（DMHY 41、蜜柑国内 21、蜜柑国际 21；Nyaa 403）；1.2.19-test 修复后写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`），首次点播响应未受影响。
- 清理与正式包：测试 115 文件已删除、测试元数据 upper 真实 strm 已移除且视图恢复占位 strm；fusetest 配置恢复为 115/夸克 disabled、无云盘凭据、无 tasks/history；正式包未改动（配置大小 `387248`、SHA-256 前缀 `aa088a10c18d8895` 清理前后一致）。

**结论**：验收 J **通过（1.2.19-test，验收J）**。

### 实机验收补证：FUSE/缓存/设置/弹幕（1.2.19-test）

**环境与边界**：仅操作 `cloud.lazycat.app.anifin-fusetest`（`1.2.19-test`），使用 `lzc-docker` 在 `cloudlazycatappanifin-fusetest-jellyfin-1` 内向 `/data/meta-view`、`/data/user-library`（均为 `anifin-meta` FUSE 挂载）及 fusetest 应用根路径 API 取证。FUSE lower=`/app/builtin_meta`，upper=`/data/.anifin-overlay/upper`；Jellyfin 配置在 `/config`。未操作正式包；临时探针脚本、配置改动和测试缓存文件已清理，fusetest 配置恢复到原始字节（2833B、mode `0644`、sha 前缀 `fe0189e4a4bffea7`，115/夸克 disabled 且无敏感凭据、follow/tasks/history=0）。以下敏感字段只说明掩码状态，不记录原值。

#### FUSE-01：只读下层+upper 两层合并、copy-up、whiteout、重启持久性（通过；图片缓存为独立第三层存储展示，不参与合并）

- **条件**：`/data/meta-view` 挂载成功（`/proc/self/mountinfo` 显示 `fuse anifin-meta`），lower `/app/builtin_meta/README.md` 存在且 upper 无同名文件；使用可丢弃探针路径，测试后恢复。
- **命令**：`lzc-docker exec cloudlazycatappanifin-fusetest-jellyfin-1 <runtime-python> /data/.accj_fuse01_pre.py` 对 view 执行 read/write/truncate/rename/unlink/stat/readdir；随后执行 `lzc-docker restart cloudlazycatappanifin-fusetest-jellyfin-1`，再用 `.accj_fuse01_post.py` 读取探针并清理。
- **观察**：lower/view 初始 `README.md` 均为 3445B、sha `c7266b8ccca2f6f9`。经 view 写入后 upper 出现同名文件（25B、sha `b442458f408ad5da`），view 内容为新值，lower sha/大小不变；truncate 到 10B 后 view/upper 均为 10B（`acceptance`），lower 不变；rename 到 `.accj-probe/README-renamed.md` 后 upper 存在新文件与 `.wh.README.md`（0B），旧路径 ENOENT，lower 不变；清理白化后 view 恢复 lower 原 sha；对 lower-only 文件 unlink 产生 0B `.wh.README.md`、view ENOENT、无 upper 实体、lower 不变，清理白化恢复原内容。永久探针 `.accj-probe/persist.txt`（24B、sha `c3efefec58b81eda`、mode `0644`）在容器重启后 `/data/meta-view`、`/data/user-library` 均仍为挂载且文件仍可读、upper 同 sha，随后清理。
- **结论**：FUSE-01 **通过（1.2.19-test）**：lower 只读保持不变，写入/截断/重命名只落 upper，同名 upper 优先；白化隐藏与恢复正确；重启后 upper 内容持久。

#### FUSE-02：user-library 追番投影（通过）

- **条件**：fusetest 1.2.19-test 初始 follow=0、`user-mounts.json=[]`，user-library 根为空；lower 中测试作品 `7514d5c3b423`「我想吃掉你的胰脏」存在。
- **命令**：容器内向 `http://127.0.0.1:8787` 发 `POST /api/follow/start`（`{"id":"7514d5c3b423","name":"我想吃掉你的胰脏"}`），读取 `/data/.anifin-overlay/user-mounts.json` 及 `/data/user-library`，经 user-library 写入/经 meta-view 删除探针，再发 `POST /api/follow/remove`（`{"id":"7514d5c3b423"}`）。
- **观察**：追番返回 HTTP 200、`ok=true`、follow=1；manifest 发布 `动漫/2018年-夏季番/我想吃掉你的胰脏 (2018)`；user-library 根仅见 `动漫`，作品目录存在、`isdir=true`、`islink=false`；非追番「孤独摇滚」`stat` 为 ENOENT（errno 2）；meta-view 中 lower 作品仍存在。经 user-library 写入 `.accj-fuse02.txt` 后 meta-view 与 upper 立即可见且 sha 一致，经 meta-view unlink 后三处均消失。取消追番返回 HTTP 200、`ok=true`、follow=0；manifest 恢复 `[]`、user-library 根为空、作品投影消失，meta-view 中作品仍存在。
- **结论**：FUSE-02 **通过（1.2.19-test）**：user-library 只投影追番路径、不复制文件/不建软链接，取消追番即时更新，且共享 upper 写入跨视图可见。

#### INV-01：FUSE 缓存失效（通过）

- **条件**：同一 fusetest 容器（同一 FUSE 客户端）内预热 `stat`/`read`/`listdir`/negative dentry 缓存；运行时 `import fuse` 检测 `_libfuse` 的 6 个 notify/context 符号均存在；另起同一容器内 peer 进程经 FUSE 修改 upper 视图。
- **命令**：`lzc-docker exec ...jellyfin-1 <runtime-python> /data/.accj_inv.py` 与 `.accj_inv2.py`：先读文件/目录并对不存在路径 `lstat`，再由 peer 子进程经 FUSE `write`/`create`/`rename`/`unlink`，父进程立即 `stat`/`read`/`readdir`/`lstat`；随后 `lzc-docker logs --since ...jellyfin-1 | grep -i 'notify|libfuse|meta_fuse|失败'`。
- **观察**：`libfuse_symbols_present=true`。预热值 `st_size=16`、内容 `old-content-1234`、negative `new.txt=ENOENT`；peer 写入后立即读到 `new-content-5678`（read_fresh=true）；peer 创建后 negative dentry 立即变为可见（size 15、`dir_has_new=true`）；rename 后旧名 ENOENT、新名可见；unlink 后目录立即不含新名。inode 属性用例：peer 将 16B 改为 3B 后立即 `stat` 得 3B、内容 `xyz`、mtime_ns 变化（均 fresh）。日志无 FUSE notify/libfuse/meta_fuse 错误。
- **结论**：INV-01 **通过（1.2.19-test）**：inode/entry/delete 失效后同一客户端下一次读取立即见新状态；本机符号齐全未触发降级，缺符号降级路径由 `test_meta_fuse` 既有单测覆盖。

#### CACHE-01：图片 TTL 1 天清理与 0 永不清理（通过）

- **条件**：fusetest 缓存目录 `/data/.anifin-image-cache` 存在；因 FUSE 进程有 6h sweep 间隔，先写 `/data/.anifin-overlay/reload` 触发 FUSE 重挂载以重置计时；使用丢弃 dummy 文件，不触碰真实用户文件。
- **命令**：`POST /api/config {"image_cache_ttl_days":1}`；在 cache 创建 2 天前 `old.bin` 与当前 `fresh.bin`，经 FUSE 创建旧 mtime `.accj-cache-probe/meta.txt`；写 reload marker 并等待 FUSE PID 变化（`938/943→970/975`），读取 `/data/meta-view/cast/1.webp` 触发 sweep。再 `POST /api/config {"image_cache_ttl_days":0}`，创建 `old2.bin`/`fresh2.bin`，reload（`71/82→938/943`）并再次触发 sweep；最后 `POST /api/config {"image_cache_ttl_days":90}`。
- **观察**：TTL=1 触发后 `old_deleted=true`、`fresh_kept=true`、`meta_probe_kept=true`，已有近期缓存文件保留；TTL=0 触发后 `old2_kept=true`、`fresh2_kept=true`、`meta_probe_kept=true`；随后 dummy、探针、reload marker 清理完成，配置 TTL 恢复 90。
- **结论**：CACHE-01 **通过（1.2.19-test）**：1 天仅清理过期项、保留新鲜项；0 表示永不清理；清理未删除元数据探针/用户文件，默认 90 已恢复。

#### STAT-01：`.anifin-stat` 前缀与虚拟图片（通过）

- **条件**：fusetest 运行时 `manifest.json` 与 `state.json` 可读；准备临时旧式相对 sidecar 与 `anifin-media-2026/` 前缀 sidecar；`/app/builtin_meta/cast/100114.webp.anifin-stat` 存在且 `100114.webp` 未缓存。
- **命令**：在容器内以运行时 `meta_stat` 解析两份 sidecar，并以 `meta_manifest.raw_urls(..., catalog_roots=(/app/builtin_meta,), owner=zccrs)` 解析；对 `/data/meta-view/cast/100114.webp` 执行 `readdir`/`stat`/两次 `open+read`。
- **观察**：旧相对路径 `media_repo=""` 且 `media_path` 保持原相对路径；前缀路径剥离后 `media_repo=anifin-media-2026`、`media_path` 为去前缀路径。实际解析：2010 年作品相对路径 → repo `anifin-media-2010`、commit `95a6f304`；前缀路径 → repo `anifin-media-2026`、commit `8aad578f`。FUSE readdir 包含虚拟 `100114.webp`、不列出 `.anifin-stat`（4894 项）；`stat` 为普通文件、size 4404、mode `0644`、mtime 匹配 sidecar，缓存文件尚不存在；首次 read 返回 4404B 且 sha 匹配，缓存文件出现且 sha 相同；等待后第二次 read 返回同字节、缓存 mtime 被刷新（`cache_touched=true`）；测试缓存与临时 sidecar 已清理。
- **结论**：STAT-01 **通过（1.2.19-test）**：仓库前缀剥离与年度/作品匹配正确；sidecar 对用户隐藏；虚拟图名称/size/mode/mtime/sha 校验、首次下载缓存与二次命中均实测通过。

#### UI-01：设置保存/重载与敏感字段（通过）

- **条件**：fusetest 1.2.19-test 应用根路径 API 可用；配置已有敏感字段（Jellyfin API Key/管理员密码）但不在响应中回显；`public_base`、`image_cache_ttl_days`、`danmu` 可修改。
- **命令**：经 `http://127.0.0.1:8787/api/state` 读取；`POST /api/config` 提交非法弹幕 URL、掩码哨兵敏感字段及设置 patch（`public_base=https://anifin-fusetest.zccrs.heiyu.space/accj-ui-probe`、`image_cache_ttl_days=30`、`danmu.enabled=false`）；再读 `/api/state`；另经 fusetest 内部 nginx `http://172.28.5.133/api/version|about|state` 请求根路径。
- **观察**：状态/响应 JSON 中均不含既有敏感原值，字段仅显示 `***已配置***` 且 `has_key/has_admin_password=true`。非法 URL `ftp://bad.example` 返回 `ok=false` 及格式错误提示，状态仍为原值；提交敏感字段掩码哨兵返回 `ok=true` 且原始敏感值哈希不变、响应无原值。设置保存返回 HTTP 200、`ok=true`、`resp_danmu_sync={ok:true,installed:false,changed:true,embedded:true}`；`/api/state` 重载 `public_base`/TTL/danmu 与保存值一致。fusetest 内部 nginx 根路径 `/api/version`、`/api/about`、`/api/state` 均 HTTP 200。配置已从备份恢复原始字节（`fe0189e4a4bffea7`）。
- **结论**：UI-01 **通过（1.2.19-test）**：设置字段保存/重载一致、URL 校验生效、敏感字段不回显且不覆盖已有值；根路径 API 返回正常；测试配置恢复原样。

#### DM-01：Jellyfin Danmu 插件 XML、字幕拉取与开关（通过）

- **条件**：fusetest 1.2.19-test `danmu.enabled=true`、默认服务为 `https://danmu-api.zccrs.heiyu.space`；Jellyfin 插件目录 `/config/plugins/Danmu_2.8.0.0` 与 XML `/config/plugins/configurations/Jellyfin.Plugin.Danmu.xml` 存在；可读取 Jellyfin 运行日志。
- **命令**：`POST /api/config` 提交非法 URL；提交 `danmu.enabled=false` 后检查 XML、marker/重启与应用 sync 响应；再提交 `danmu.enabled=true` + 默认 URL，检查 XML、内部 Jellyfin `/Plugins`、`/System/Info/Public`，并读取 `/config/log/log_20261228.log` 的 `[弹幕API]` 记录。
- **观察**：非法 URL HTTP 200 `ok=false`、提示地址需为有效 http(s) URL。禁用同步返回 `{ok:true,installed:false,changed:true,embedded:true}`；XML `ServerUrl=https://danmu-api.zccrs.heiyu.space`、`Scraper/Enable=false`、`EnableAutoDownload=false`，插件 DLL 仍在、无新下载；marker mtime 变化，Jellyfin 重启后 `/System/Info/Public` HTTP 200。重新启用同步 `changed:true/installed:false`，XML 两项回 `true`，Jellyfin 就绪；直接 `GET /Plugins` HTTP 200、Danmu `2.8.0.0` `Active`；1.2.19-test 日志记录真实字幕拉取 `01:46:55.550 [弹幕API]成功匹配 ... Tokyo Blade -> epId 10256 cid 10256` 与 `01:46:56.207 [弹幕API]弹幕下载成功 ... commentId=10256`。最终 XML 恢复 enabled 默认配置。
- **结论**：DM-01 **通过（1.2.19-test）**：默认 HTTPS API 与 URL 校验正确；禁用使 scraper/auto-download 关闭且不重新下载插件；启用恢复 XML、Jellyfin 加载插件并有真实字幕下载证据。

### 实机验收补证：PUB-01 公开根路径与反代子路径（1.2.19-test）

- **条件**：fusetest `1.2.19-test` 运行在 `cloud.lazycat.app.anifin-fusetest`；公开入口 `anifin-fusetest.zccrs.heiyu.space` 可用；`jellyfin` 子路径由 fusetest nginx 反代到 `jellyfin.cloud.lazycat.app.anifin-fusetest.lzcapp:8787`；`/v/signed` 为播放签名子路径。
- **命令**：本地 `/home/alma/.local/bin/python3.12 -B -m unittest tests.test_build_lpk -v`；`curl -sS --http1.1` 请求公开 `https://anifin-fusetest.zccrs.heiyu.space` 的 `/`、`/assets/index-Cqn7j3nC.js`、`/api/about`、`/jellyfin/System/Info/Public`、`/jellyfin/web/index.html`、`/jellyfin/web/main.jellyfin.bundle.js`、`/v/signed/invalid`。
- **观察**：`test_build_lpk` 5 项 OK；默认 embedded/remote manifest 的 `public_path` 只含 `/jellyfin`、`/v/signed` 且不含 `/`，设置 `ANIFIN_TEST_PUBLIC=1` 时才增加 `/`。实机结果：`/` HTTP 200 `text/html` 9170B；根静态资源 `/assets/index-Cqn7j3nC.js` HTTP 200 `application/javascript` 1,168,419B；`/api/about` HTTP 200 `application/json` 1202B，`version=1.2.19-test`；`/jellyfin/System/Info/Public` HTTP 200 JSON 204B，Jellyfin `12.4.0`；`/jellyfin/web/index.html` HTTP 200 `text/html` 5441B；`/jellyfin/web/main.jellyfin.bundle.js` HTTP 200 `text/javascript` 520,920B；`/v/signed/invalid` HTTP 403 `nginx/1.27.3`，说明签名子路径路由保留。全程未记录或输出任何 token/cookie。
- **结论**：PUB-01 **通过（1.2.19-test）**：默认/测试公开路径隔离由构建单测保证；公开根路径与 `/jellyfin` 反代子路径的静态资源、API 及 `/v/signed` 路由均实测正常且不丢前缀。

### PLAY-02 阻塞核对（计划矩阵：正式版网盘只读链路）

- **条件**：计划矩阵的 PLAY-02 要求使用现存正式 token 读取已授权测试视频，完整链路不限写入且要求远端目录/任务/文件状态无变化；本轮仅允许操作 fusetest 且禁止触碰正式包。
- **观察**：当前 fusetest `/api/state` 只挂载 `local`，115/夸克均 disabled、无 cookies；fusetest 已清理测试下载文件与真实 strm，无现存真实网盘流可用于只读取流。验收 J 的 115 全链路虽已通过，但点播链路会创建 115 离线任务并写文件（随后已清理），不满足“远端只读、状态无变化”的 PLAY-02 通过标准。
- **结论**：PLAY-02 **阻塞**（未通过）：无法在不触碰正式包/不使用正式凭据的前提下获得只读正式网盘链路证据；不将验收 J 冒充为 PLAY-02 通过。正式包未操作。

### 验收 K：2026 秋季番空 sources 补源（2026-12-28，通过：新增 14，剩余 85）

日期：2026-12-28

**范围与复核**：`anifin-meta-2026` 2026 年秋季番共 99 个空 `.sources.json`，分布在 26 部作品。逐部用 mikan（RSS + Bangumi 页）、DMHY、Nyaa（全动画分类）、AnimeGarden、AniBT 检索目录标题、`tvshow.nfo` 标题、Bangumi 中文/日文/英文/罗马音别名及季号/符号变体；同时避免误用旧季、旧作合集、主作或未发布的特别篇。

**新增 14 个真实来源（均为 Nyaa，写入原空 sidecar，未覆盖已有非空来源）**：

| 作品 | 集数 | 来源与映射 |
|---|---:|---|
| ゲルぴよ 第2期 | E05、E09 | `[Gecko] GelPiyo` S01E15 → E05、S01E19 → E09；按播出日映射绝对集号（偏移 -10） |
| ぷにるんず ぷに４ | E05、E08-E12 | `[Seigyoku] Punirunes Puni4` 05、08-12；与目录集号 1:1 |
| ねずみくんのチョッキ 第2期 | E05、E09-E12 | `[ToonsHub] Little Mouses Red Vest` S01E18、S01E22-25 → E05、E09-12；按播出日映射绝对集号（偏移 -13） |
| 乱世千金倪亚‧利斯顿 迷你动画 | E05 | `[CenturyZeta] Kyouran Reijou Nia Liston Mini Anime - 05`；用罗马音别名命中 |

**校验证据**：
- 14 个写入文件均通过 JSON 解析；`sources` 非空，候选含 `source: nyaa`、`release_title`、`magnet`、`infohash`、`page_url` 等有效字段；`episode` 字段与目标 sidecar 集号一致。
- 绝对集号作品按目录 `aired` 与发布条目日期逐集核对后再映射，未把主作/旧季/特别篇集混入；乱世千金仅补到已发布的 E05，未补未发布集。
- 数据提交使用全新克隆，未碰脏工作区与 2015 仓库：`anifin-meta-2026` `main` = `e73d14332390086df6f5cddf7ec8b6d3ca6bb4fc`（14 个 sidecar）；`anifin-meta` `feat/meta-layout-fuse` = `d0144f6b99fdb832408e7818b5ccba53635989f8`（`manifest.json` 2026.meta_commit 与 `meta/2026` gitlink → `e73d1433`）；`anifin` `feat/meta-layout-fuse` = `39e4e6b5616ffdf03f66770edc0233656a7b1f84`（`builtin_meta` gitlink → `d0144f6`）。`meta/2015` 与 manifest 2015 未动，未改正式包。
- 仍空 85 个（22 部作品）：`MrBeast Lab Season 2`(1)、`えぶりでい高校`(1)、`ショートアニメ『カリスマ』`(1)、`シルバニアファミリー フレアのカラフル・エブリデイ`(5)、`加菲猫`(8)、`宝可梦动画图鉴 第六季 云岫寻踪`(2)、`小凯文 第二季`(3)、`小蝴蝶小披风`(6)、`屁屁侦探 第11季`(1)、`探险时光：支线任务 第二季`(5)、`数码宝贝30周年纪念：我们选出的最佳冒险`(6)、`格林姐妹大冒险 第二季`(1)、`泰迪熊`(2)、`熊出没之神奇宝物 第二季`(7)、`狂王 第2季`(7)、`猫猫的呢喃 第三季`(5)、`肥志百科 第15季`(6)、`萤火虫的出嫁 迷你动画`(5)、`闹鬼酒店 第二季`(1)、`降世神通：七个避风港 第一季`(7)、`黑暗召唤师在地下恋爱中 迷你动画剧场`(4)、`黑暗学院 第二季`(1)。复核结果为五站无对应标题，或仅命中旧作/旧季/主作/真人电影/电影特别篇；黑暗召唤师 Omake 目前仅到 08、猫猫/萤火虫等迷你版未发布或未收录，均未用无关来源填充。

**结论**：验收 K **通过**（2026 秋季番空 sources 由 99 降至 85，14 个新增来源已写入年度 `main` 并完成 manifest/gitlink 链同步；剩余 85 个逐部复核后无可用真实来源，未硬造数据）。本结论仅记录验收结果，不修改来源数据。未找到源的完整清单见 `docs/empty-sources-2026.md` 并以上表更新后的剩余数为准。

### 实机验收补证：2.1.2-test 系列功能（2026-12-28，fusetest）

**测试对象**：`cloud.lazycat.app.anifin-fusetest` `2.1.2-test`（LPK `cloud.lazycat.app.anifin-fusetest-v2.1.2-test.lpk`；`BASE_COMMIT=72c7bdced924a2811e0235b8b7ce3cc80355eb18`）。修复前基线为 anifin master `151eff8`/code 镜像 `c173f5873f62`；修复后重新构建部署到 final runtime `87ca70f02211162b261c97d4a34f38bb2580bd50faca6baa3ae348a16c0605dd`（anifin master `33bbbb7`，包含 `3844592`/`e4f7795`/`4e45296`/`20a6e62`/`62b1d3c`/`33bbbb7`）。5 个容器运行。正式包 `cloud.lazycat.app.anifin` 只读 `/data/config.json` 提取既有 115 凭据，未执行 install/uninstall/restart/配置写入。以下均不记录 cookie/token/签名 URL。

#### META-2.1.2：gitlink、年度 meta → media、2015 与增量同步

- **基座核对（通过）**：`/api/meta/sync`：`ok=true`、`has_git_base=true`、`base_commit=active_commit=72c7bdced924`、`layout=split`、`last_error=""`、12 个年份。本地对 `72c7bdc` 的 `meta/*` gitlink 与年度 meta 仓库 `media` submodule 逐一核对一致：2015 meta `8b609e744cf7e07a572a3dac852b6499ce889dfd` → media `0ae5ceccc0a5a145bbf2baf28c4bda583e182b1c`；2026 meta `fc1f9e7f39356cf4b30cd3e7c9e6baae878a7c3a` → media `8aad578f65c2468f149c37ed311c60f9ac77b92c`；其余 2010/2018/2019/2020/2022/2023/2024/2025/2027/common 亦一致。
- **增量同步（修复前失败记录，保留）**：anifin-meta 上游 master 已更新至 `f38b3334a403490e877cf1010bce01868f070af0`（提交链 `5cba22a`→`d942602`→`f011e3e`→`f38b333`；root 新 `meta/2015`=`9b2c7d67e433780923251d551e71f4287b1168f5`、`meta/2026`=`c92a5706339cfd75324e37134144535e4f562cf0`）。触发 `POST /api/meta/sync/check` 两次（HTTP 200 `started=true`）：
  - 首轮日志：`按需获取缺失的元数据文件 289 个`；约 4 分钟后 `元数据 git 检查失败：按需拉取元数据失败`，`手动元数据 git 检查：{'ok': False, 'target': 'f38b3334a403', 'source': 'GitHub 官方', 'layout': 'split', 'error': '按需拉取元数据失败'}`。
  - 重试日志：`按需获取缺失的元数据文件 209 个`，轮询 250 次（约 4 分钟后仍以同一 `last_error` 结束）。
  - 最终状态：`active_commit` 仍 `72c7bdced924`、`version` 仍基座、`target_commit` 未切换、`updated_at` 未变化（仍 `1798437269`）、`files=null`；`/data/meta-official/current` 不存在（`islink=false/isdir=false`）；`versions` 中测试用 `stale-probe-acceptance` 未被同步清理（已手工删除）；root 12 条 gitlink 与 2015/2026 meta 链接均保持旧值。该项为修复前失败记录，根因与修复见下。
- **修复（3844592）**：旧 `_prefetch_blobs` 对缺失 blob 逐个走 `git cat-file --batch`，每个 blob 触发一次 promisor 懒拉取（顺序 HTTP）在 GitHub 上最终失败；改为按 100 个 blob 分块 `git fetch --stdin --filter=blob:none`（`-c fetch.negotiationAlgorithm=noop`、3 次退避重试），并新增 wrapper upload-pack 第二次失败的回归测试 `test_small_delta_prefetch_uses_single_batch_fetch`。
- **修复后复测（通过）**：重新构建部署 fusetest（code + meta 镜像与 LPK）后，`/api/meta/sync` 首次成功到 `active_commit=452f384bfff84b5ede20dd61d01f116d272d9c3f`（`files=313`、`last_error=""`、`updated_at=1798459139`、`years` 2015 meta `9b2c7d67e433`/media `0ae5ceccc0a5`、2026 meta `c92a5706339c`/media `8aad578f65c2`），`current` 为指向 `versions/452f384bfff84b5e` 的符号链接，`versions` 仅该目录；后续 `POST /api/meta/sync/check` 成功从 `923332073184` 切换到 `f3acc6e50101096ca71eb0cf63c00a454dbe4460`（`files=2822`、wait 27s、`last_error=""`、`is_running=false`），`versions` 仅 `f3acc6e50101096c`，`current` 指向该目录，`state.json` 中 `active_commit/target_commit` 同步，`stale-probe-fix` 自动删除（`stale_removed=true`）；上游随后推进到 `58a03bbb7458` 的增量也成功（6195 文件），日志无 `按需拉取元数据失败`。证据采集后按清理要求移除版本并恢复基座状态：`/data/meta-official/versions=[]`、`current` 不存在、`state.json` `active_commit=72c7bdced924`（写入 `last_check` 避免清理后自动重同步）。

#### DANMU-2.1.2：单集/季刷新、代理 URL 改写与 `/raw`

- **修复前失败记录（保留）**：启用后 `/api/danmu/{id}` 返回 200 但 `url=""`，`/api/danmu/{id}/raw` 404（`DanmuController.Download` `ResourceNotFoundException`）；后台 refresh 入队后单集未生成 XML，季匹配/分集解析与代理 info URL 未覆盖。
- **修复提交**：
  - `e4f7795`：季/单集 refresh 来源匹配与单集按 episode 更新 provider 流程。
  - `4e45296`：代理拦截 `/api/danmu/{id}` 并把上游 `http://127.0.0.1:8096/...` 改写为公共 origin 的 `/jellyfin/api/danmu/{id}/raw`；Episode 缺 `SeasonId` 时调用 `/Shows/{series}/Seasons` 按季号回退。
  - `20a6e62`：后台 refresh 串行化（`_REFRESH_LOCK`），避免并发 `/api/danmu/search` 触发 Jellyfin.Plugin.Danmu 的 `ScraperManager` 列表损坏并返回 500。
  - `62b1d3c`：更新 provider 前使用完整字段 DTO，避免稀疏 DTO POST 清空 `IndexNumber/ParentIndexNumber/Overview` 等字段；季分集计数不再依赖 `ParentIndexNumber`。
  - `33bbbb7`：改用 `/Items?Ids=...&Fields=UPDATE_FIELDS` 获取完整 DTO（API key 下 `GET /Items/{id}` 返回 400），并保留原有 Provider/媒体字段。
  - 对应新增/更新 `tests/test_danmu_refresh.py`：info URL 改写、Season 回退、并发串行化、缺 `ParentIndexNumber` 计数、完整字段更新。
- **修复后实机复测（通过）**：真实分集 `73F1DAB2-0939-DD52-FA54-A43B31EB9FD8`（`母与子`，`【我推的孩子】 第三季 S03E01`，初始无 provider/XML）通过代理 `GET /jellyfin/api/danmu/{id}/refresh` 返回 200“已加入单集弹幕刷新队列”；后台日志 `[jfproxy] danmu episode refresh queued: 母与子 -> danmuapi:13641 (episode 1)`，Jellyfin 日志 `Episode update: 1.母与子` 与 `[弹幕API]弹幕下载成功：name=1.母与子 commentId=13641`；12s 后 XML 落盘 `/data/.anifin-overlay/upper/动漫/2026年-冬季番/【我推的孩子】 (2026)/Season 03/【我推的孩子】 第三季 - S03E01.xml`（3000B，`<?xml ...><i><chatid>0...`）。`/Items?Ids=...` 读取该分集：`ProviderIds={"DanmuID":"danmuapi:13641","Imdb":"tt34201894"}`、`IndexNumber=1`、`ParentIndexNumber=3`、`ProductionYear=2026`、`Overview_len=73`、`PremiereDate=2026-01-14T00:00:00.0000000Z`（字段保留）。代理 `GET /jellyfin/api/danmu/{id}` 返回 `{"url":"https://anifin-fusetest.zccrs.heiyu.space/jellyfin/api/danmu/{id}/raw"}`，代理 `/raw` 返回 200 `text/xml` 3000B，按重写 URL 路径请求 200；既有 `S02E01` `/raw` 200 `text/xml` 9768B；季刷新 `21CC2011-...` 200，日志 `[jfproxy] danmu season refresh queued: 第 2 季 -> danmuapi:49302 (13 episodes)`。
- **中间缺陷与清理**：复测过程中发现并修复了并发 refresh 导致插件 500、`/Items/{id}` 400、稀疏更新清空字段；测试导致的 E10 `IndexNumber/ParentIndexNumber` 已恢复（`IndexNumber=10, ParentIndexNumber=3`），`BaseItemProviders` 中所有测试 `DanmuID` 已移除（0 行），upper `动漫` 测试目录已删除；最终 `danmu.enabled=false` 且插件 XML `Enable=false`/`EnableAutoDownload=false`。

#### FOLLOW-2.1.2：追番、user-library、来源选择与清理

- **新番 `68e6587ed473`「炒翻天 (2026)」**：`POST /api/follow/start` HTTP 200 `ok=true`；复测记录 `source_groups={"1":"LoliHouse"}`、`source_group="LoliHouse"`、`source_prefs={"1":{"source":"","group":"LoliHouse"}}`。运行期 `engine.choose_follow_source_group`：items 72、expected 12、`group=LoliHouse`、`info={"coverage":12,"total":12,"full":true,"batch":true,"avg":875}`，证明整季合集优先于单集组。
- **旧番 `7473100b68db`「【我推的孩子】 第二季」**：`source_groups={"2":"jibaketa合成"}`、`source_prefs={"2":...}`（该作品无整季合集，按单集候选组选择）。`seasons=[2]`。
- **user-library 投影**：两个作品在 `/data/user-library` 下均为真实目录视图（`isdir=true`、`islink=false`），不是复制/软链；`tvshow.nfo`、季 NFO/STRM/sidecar 可读；未追番作品路径不存在；`user-mounts.json` 只含追番相对路径；upper 在追番后无作品目录复制。
- **取消追番**：`POST /api/follow/remove` 后 2026 作品投影消失、follow 记录移除、upper 无残留；`source_prefs` 仍保留该 id（已与本轮测试 prefs 一起清理）。旧番在点播后取消，最终 follow/prefs 均为空。
- **竞态观察**：首次 2026 `follow/start` 后约 1 秒读取 follow 记录时未见 `source_groups/source_prefs`；同流程第二次执行正常写入 `LoliHouse`。记录为风险观察，不掩盖首次出现。

#### PLAY-2.1.2：真实 115 点播 → 异步下载 → STRM 落地 → Jellyfin 可播

- **临时配置**：fresh `2.1.2-test` 无 115 凭据、无 mounts、`video_target=null`。按只读边界从正式包 `/data/config.json` 提取既有 115 cookie 到临时受保护文件，再临时写入 fusetest：`storage.115`（`enabled=true`）、115 挂载 `m314fc44788`、`video_target={"mode":"mount","mount_id":"m314fc44788","cid":"3582501215109383470","virtual":"/115/小龙猫/视频","type":"115"}`；正式包未修改。临时期文件已删除，fusetest 已恢复无凭据/无挂载/无目标。
- **触发**：`POST /api/work/download_episode {"id":"7473100b68db","season":2,"ep":1}` HTTP 200 `ok=true`；infohash `cae2af910f6364ff80bbbf65ba83d5dd1c280ce6` 匹配 `S02E01.sources.json` 的 `dmhy / jibaketa合成` 单集源（`episode=1`、`batch=null`、`score=570`），不是合集项。
- **下载**：任务 `queued`，`115 离线下载 0%`→14s `100%`；约 20s `history.status=done`、`download_type=115`、`name=S02E01.mkv`、`size_bytes=463377582`。STRM 实际落盘 `/data/.anifin-overlay/upper/动漫/2024年-夏季番/【我推的孩子】 (2024)/Season 02/【我推的孩子】 第二季 - S02E01.strm`（108B，指向 `/v/115/m314fc44788~ctldp8js2jerad462/S02E01.mkv`，非占位）。
- **Jellyfin 可播**：管理员认证后 `POST /Items/A455C677-A718-CBA9-7941-9072A5DAE325/PlaybackInfo` 直连与 Anifin 代理均 HTTP 200、`MediaSources=1`、`Protocol=Http`、`Container=mkv`、`SupportsDirectPlay=true`、`SupportsDirectStream=true`；直连 `Path` 含 `/v/115/`，代理重写为 `/v/signed/...`。对 STRM 地址 `Range: bytes=0-262143` → HTTP 206、`Content-Range: bytes 0-262143/463377582`、返回 262144B、`Content-Type: application/octet-stream`、MKV magic `1a45dfa3`；Jellyfin `GET /Videos/{id}/stream?static=true` with Range 0-4095 → HTTP 206、4096B、Matroska 头部（`1a45dfa3`）。
- **清理**：测试 115 目标文件按精确 fid 删除并确认 `state=false`；其他 4 个因同名片段被搜索误匹配的文件已全部通过 115 回收站还原并逐一确认 `state=true`（最终仅测试文件删除）；upper 下载 STRM 与新建空目录已清除，视图恢复 lower 占位/元数据；config 恢复备份后清除 follow/source_prefs/tasks/history、mounts、video_target、115 cookies；无凭据/token 进入文档或 Git。

#### MATRIX-2.1.2：FUSE、缓存、设置、Onboarding、弹幕、三层存储、自动化

- **FUSE/INV**：lower `/app/builtin_meta/README.md` 51B；copy-up 追加后 upper 同名文件与 view 一致、lower sha 不变；truncate 0 生效；rename 产生 `.wh.README.md` 且旧路径 hidden、新路径 visible；unlink 产生 whiteout、lower 完整；清理白化后恢复原 sha。新建/rename/unlink 上层文件通过。peer 经 FUSE 创建/追加/rename 后父进程立即读到新内容/新目录项（`parent_saw_peer_append=true`、`parent_saw_peer_rename=true`），`notify_logs=[]`，无 notify/libfuse 错误。
- **CACHE**：`poster.jpg` 2015（65948B）经 `/data/meta-view` 下载缓存到 `/data/.anifin-image-cache/动漫/2015年-冬季番/ALDNOAH.ZERO 第二季 (2015)/poster.jpg`（相对路径，无 `anifin-media-*` 前缀）；2024 `poster.webp`（497830B）缓存 sha 与 sidecar 一致。TTL=1 + FUSE reload 后读图触发清扫：2 天旧 dummy 删除、新鲜 dummy 保留；破坏 `poster.webp` 同大小内容后，FUSE 立即返回损坏内容，后台 3.0s 重下修复，随后读取 sha 匹配；TTL=0 旧 dummy 保留；恢复 TTL=90。`meta:image_cache` 图层可按相对路径浏览到 `poster.jpg`。
- **STORAGE**：三层顺序 `upper`→`image_cache`→`git`；`/api/meta/storage?force=1` 统计 total 2,135,562,415B、upper 0 files/0B、image_cache 16,327 files/1,819,826,897B（85.2%）、git 83,414 files/315,735,518B（14.8%）；`meta:git` 合并视图 root 19 项，2026 炒翻天/2015 ALDNOAH.ZERO 可见虚拟图片/NFO，sidecar 隐藏；`meta:image_cache` 根为 `动漫` 目录。
- **SETTINGS/ONBOARDING**：默认 `stream_mode=direct`、`meta_dir=/data/meta-view`、TTL 90、danmu disabled/default URL；无 `favorite_download_mode` 键；TTL 30→90 保存重读一致；`meta_dir` patch 被忽略；`stream_mode=bad-mode` 与 `ftp://` 弹幕地址均 `ok=false`。`POST /api/meta/sync/probe` 与 `/api/onboarding/probe-mirror` 均 200、5 候选、`recommended=ghproxy`（github ok 2150/2323ms、ghproxy ok 2095/2119ms、ghproxynet ok 3324/2568ms；ghfast/kkgithub 失败）。
- **DANMU（修复后复测通过）**：修复前失败记录保留于 DANMU-2.1.2 节；修复后单集 refresh 生成 upper XML、代理 info URL 改为公共 origin、`/raw` 200 `text/xml`（3000B/9768B）、季 refresh 正常解析，插件 XML 配置与启用设置验证通过；最终恢复关闭后 XML `Enable=false`/`EnableAutoDownload=false`。详见 DANMU-2.1.2。
- **自动化**：anifin `python3.12 -B -m unittest discover -s tests -q`：`1417 tests OK (skipped=3)`（18.8s，新增回归覆盖见上）；anifin-meta 既有 `10 tests OK` 本轮未改未重跑；Playwright 既有 52 项通过（本轮后端修复、未改页面，未重跑）。
- **最终清理/边界**：fusetest `storage.115.enabled=false`、`cookies_len=0`、`mounts=[]`、`video_target=null`、`follow=[]`、`source_prefs={}`、`tasks/history=0`、`danmu.enabled=false`（XML `Enable=false`/`EnableAutoDownload=false`）、`ttl=90`、`stream_mode=direct`；upper 仅保留原有 `电影`/`电视剧`，`user-library` 空，测试 `DanmuID` provider 全部移除（0 行），E10 字段恢复，`meta-official/versions` 空、`current` 不存在、`state.json` 基座 `72c7bdced924`；临时 cookie/脚本/JSON 副本全部删除。正式包只读读取凭据，状态 `Installed`，未写入/升级/重启，未改配置。修复前失败项已保留为历史并完成复测通过。

#### BROWSER-2.1.2：LightOS 智能体浏览器真实页面复核（通过）

- **方式**：使用到 LightOS MCP 的 `agent_browser_browser_open_url`、`browser_dom_snapshot`、`browser_click`、`browser_type`、`browser_evaluate`、`browser_screenshot`（默认 Agent Search profile 运行中）；在首页 `browser_evaluate` 注入 `console.error`/`window.error`/`unhandledrejection` 监听后，真实交互遍历首页→搜索“我推的孩子”→详情→设置→存储。证据文件均由浏览器工具原始输出保存：[home.png](acceptance-assets/2.1.2-test/home.png)、[home-dom.json](acceptance-assets/2.1.2-test/home-dom.json)、[detail.png](acceptance-assets/2.1.2-test/detail.png)、[detail-dom.json](acceptance-assets/2.1.2-test/detail-dom.json)、[settings.png](acceptance-assets/2.1.2-test/settings.png)、[settings-dom.json](acceptance-assets/2.1.2-test/settings-dom.json)、[storage.png](acceptance-assets/2.1.2-test/storage.png)、[storage-dom.json](acceptance-assets/2.1.2-test/storage-dom.json)、汇总 [browser-evidence.json](acceptance-assets/2.1.2-test/browser-evidence.json)。
- **首页**：`open_url` 标题 `Anifin`；DOM 快照含季度卡片“27年一月 · 83 部”“26年十月 · 189 部”等，底部导航 `首页/追番/下载/存储/设置` 可见，onboarding 控件隐藏；195 个 `<img>`、51 个完成加载、1 个坏图（`/api/img?path=动漫/2024年-秋季番/...` HTTP 404，`naturalWidth=0`），其余懒加载/未完成；交互 JS errors `[]`。
- **详情与图片渲染**：真实点击搜索结果「【我推的孩子】 第二季 2024 · 13 集 · ★ 7.4」；快照文本含 2024、★7.4、13 集、超自然/剧情/心理/悬疑、简介、演员配音、“视频来源 默认来源：dmhy · jibaketa合成”；31 `<img>`、26 加载成功、0 坏图；主海报 2000×3000、演员头像 160×240；errors `[]`。
- **设置页**：显示“关于 v2.1.2-test”“基础设置”“对外访问地址”“过滤规则”“元数据统一在三层视图中”“弹幕”“本地视频目录”；DOM 检查无“元数据目录”可编辑项、无“收藏/追番默认下载范围”；`#stream-mode` 值为 `direct`（选项 `proxy`/`direct`）；danmu 开关 `aria-checked=false`；含缓存 TTL 区块；errors `[]`。
- **存储页**：真实页面显示“三层从上层到底层排列：用户可写 → 图片缓存（临时写入） → git 只读，越底层越在下面”“存储分析”“存储目录”“懒猫网盘/本地”；errors `[]`。
- **结论与观察**：页面级验收通过（真实页面/截图/快照/图片渲染/设置精简与默认 direct/三层说明），交互期间控制台错误与未处理异常 0 条；首页 1 条上游海报 `/api/img` 404 保留为资源观察项。Playwright 52 项通过作为自动化回归补充，不替代本页面级证据。注：`console.error` 钩子在首页初始 `open_url` 之后注入，初始加载期间的早期控制台输出未由该钩子捕获；已用资源失败检查与逐页交互错误数组交叉核对。
