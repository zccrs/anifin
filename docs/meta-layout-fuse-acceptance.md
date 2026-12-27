# `feat/meta-layout-fuse` 验收与测试计划

## 目的与边界

本计划覆盖 `feat/meta-layout-fuse` 从 `origin/feat/meta-layout-fuse` 到当前 HEAD 的全部已提交变更：双层 FUSE 视图、缓存通知、构建包测试公开根路径、缓存过期、点播来源异步刷新、设置页/about、弹幕 API 默认值，以及随后的分散乱序回归用例。验收对象是测试包 `cloud.lazycat.app.anifin-fusetest`。**禁止安装、升级、重启、改配置或写数据到正式包 `cloud.lazycat.app.anifin`**；正式包只允许读取 `config.json` 中运行网盘集成所需的凭据，并将凭据临时注入测试包配置，不写回正式包。日志、报告和提交不得包含 token、Cookie、密码或完整凭据。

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
| FUSE-02 | `/data/meta-view` 与 `/data/user-library` 都由 FUSE 提供并共享两层数据 | 单元、容器真机、页面浏览器 | 两路径挂载/访问成功；用户库只投影符合条件作品；对 upper 的变化可见；重启后挂载恢复；挂载失败时应用报告错误且不静默写入底层 |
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
| 全量 Python unittest | 通过 | 当前 **1389 项运行 OK、3 项跳过、0 失败/错误**。此前唯一失败 `test_placeholder.PlaceholderTest.test_dynamic_clip_renders_if_ffmpeg_available` 的根因是环境无 ffmpeg 时 `app/placeholder.py::_find_ffmpeg()` 仍返回不存在的 `/usr/bin/ffmpeg`，使测试 skip 条件失效；修复提交 `7283ce7` 将未找到时的返回值改为空串（`shutil.which("ffmpeg") or ""`），并让测试在路径不存在或不可执行时 skip。修复后 `tests.test_placeholder` 5 项 OK（skip=1），全量 1389 项 OK（skip=3），无其它失败。 |
| 前端生产构建/类型检查 | 通过 | Node v24.24.0；直接调用本地 Vite 与 TypeScript CLI。Vite 构建成功（有既存大 chunk 提示）。 |
| 前端 Playwright E2E | 通过 | 环境：Node `/opt/alma-server/runtime/node`；Chromium 已安装于 `~/.cache/ms-playwright/chromium_headless_shell-1260`，动态库解压在 `/tmp/chromelibs`（`LD_LIBRARY_PATH=/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu`）；`npm` 使用 `/tmp/pwshim/npm`（仅 shim `run dev`）。命令：`cd ~/workspace/anifin/web && PATH=/tmp/pwshim:/opt/alma-server/runtime/node:$PATH LD_LIBRARY_PATH=/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu /opt/alma-server/runtime/node node_modules/@playwright/test/cli.js test --reporter=line`。修复后结果：48 项（桌面/移动各 24）全部通过（1.3m）。基线对比：master（`b4bb13c`，临时 worktree `/tmp/anifin-master-base`）用同一命令运行结果为 33 通过、15 失败；15 项均为 master 既有过时用例，非本分支业务代码问题。本轮修复 `web/e2e/app.spec.ts` 中的过时选择器与交互步骤，并修复验证中发现的真实 UI bug：`.gbtn:active` 对容器 `div.gbtn` 也缩放，导致搜索栏内「取消搜索」等子控件按下时移出指针（`web/src/styles.css` 收窄为 `button.gbtn:active`）；「取消搜索」已改回真实点击，重跑 48 项全部通过。 |
| 测试包 manifest/包 ID 断言 | 通过 | `tests.test_build_lpk` 中测试根路径开关和 owner 解析通过。已构建并安装 `cloud.lazycat.app.anifin-fusetest` `1.2.18-test`（基于 `fd5d09d`，元数据镜像来自 `anifin-meta` `572a50d`）：LPK `package.yml` 为 `package: cloud.lazycat.app.anifin-fusetest` / `version: 1.2.18-test`，`manifest.yml` 含 `subdomain: anifin-fusetest`、公开根路径 `/`、独立 bind 路径 `/lzcapp/var/anifin-fusetest`、`/lzcapp/var/jellyfin-config-fusetest`、`/lzcapp/var/jellyfin-cache-fusetest`；`/api/about` HTTP 200 返回 `version: 1.2.18-test`。正式应用 `cloud.lazycat.app.anifin` 未部署或修改。 |
| fusetest FUSE/容器实机 | 通过（1.2.18-test） | 通过 LightOS `lzc-docker` 安装并核对：fusetest 5 个容器均正常 Up，`cloudlazycatappanifin-fusetest-app-1` 为 healthy，`anifin-1` 运行新代码镜像（`a886bab179a8`），`jellyfin-1` / `jellyfin-runtime-1` / `nginx-1` 正常；`/api/about` HTTP 200 返回 `1.2.18-test`；`/api/builtin/stats` 返回 `in_image=true`、`work_files=70506`、`catalog_size=3712377`、`builtin_total=1951`，元数据镜像含 2022–2026 新 commit 与 2025 中文前缀文件名。正式包容器仍为 5 小时前启动，未被重启或替换。 |
| fusetest 页面浏览器 | 通过（Chromium 抽查） | 本地 Chromium（Playwright headless）访问 `https://anifin-fusetest.zccrs.heiyu.space`（`/api/about`=1.2.18-test）：首页 `/` 与 `/api/about` 均 HTTP 200；搜索栏输入「一杆青空」后真实鼠标点击「取消搜索」，搜索框与结果面板关闭、顶部导航恢复；点击结果进入详情页，标题、评分 5.9、12 集、简介、演员配音及 E01–E12 分集与播出日期均正常渲染；控制台 `console error=0`、`pageerror=0`（仅页面关闭时 `/api/events` SSE `ERR_ABORTED`，非控制台报错）。页面加载新 bundle `assets/index-o1Ne65PK.css`，其中含 `button.gbtn:active` 修复。 |
| 点播来源异步逻辑（验收G） | 通过（1.2.19-test） | 1.2.18-test 首轮只读观察发现后台刷新未写回 sidecar；修复提交 `9d38e5db04`（`fix: persist live source refresh episodes without explicit ep fields`）后，证据来源 hc:t1j 在 1.2.19-test 实机复测：后台刷新成功写出 `S02E01.sources.json`（`episode=1`、`sources=6`、`with_magnet=2`），84 项单测通过。首轮 1.2.18-test 观察证据与根因保留在下节「验收 G」。 |
| 2026 秋季番空 sources 补源（验收K） | 通过（新增 14，剩余 85 无可用源） | 在 99 个空 sidecar（26 部作品）上逐部复核 mikan/DMHY/Nyaa/AnimeGarden/AniBT 及 Bangumi 中/日/英文/罗马音别名；新增 14 个真实 Nyaa 来源并校验 JSON/磁力/infohash/集号映射，剩余 85 个经复核确无对应来源、未硬造数据。详见下节「验收 K」。 |
| 真实 115/夸克 E2E | 通过（1.2.19-test，验收J） | fusetest 以 115 主挂载 `m314fc44788` 完成真实点播→下载→播放，夸克备用挂载 `ma8c0b2d953` 仅配置未使用；首轮 1.2.18-test 跑通真实链路并发现后台刷新 sidecar 落盘缺陷，修复部署 1.2.19-test 后复测后台刷新、Jellyfin PlaybackInfo 与签名流通过。详见下节「验收 J」。 |
| 正式包未改动复核 | 通过（应用态） | 只读查看 manifest：正式包仍为 `1.7.1`、运行状态正常、公开路径没有 `/`；未调用正式包写入/升级操作。未读取配置文件内容，因此无法给出 config 文件哈希复核。 |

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
