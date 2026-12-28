# 大改版验收测试计划与执行矩阵

更新时间：2026-12-28

适用范围：元数据只读层 + 用户 upper 两层合并，另有独立临时图片缓存第三层 `/data/.anifin-image-cache`；以及缓存失效通知、公开根路径、设置页、弹幕、点播异步刷新、`.anifin-stat` 前缀及 owner 环境变量。图片缓存不参与 FUSE 元数据合并。本文作为合并/发布前的执行清单；未取得目标 LPK/Jellyfin/网盘运行环境的项目明确标为待执行，不将单测通过当作端到端验收。

## 验收目标与约束

- 证明元数据只读 lower + 可写 upper 的合并、whiteout、copy-up、追番目录投影、重启后持久性均正确；容器内挂载验证须在具备 `/dev/fuse` 的目标 LPK 环境完成。
- 证明 FUSE 变更通知能令已有目录/属性缓存及时失效；与 `.anifin-stat` 图片缓存过期策略分别检查。系统没有独立 inotify watcher；“inotify/失效”在本计划指文件变更后 FUSE kernel cache invalidation 行为（`notify_inval_inode/entry`），不把它误记为 Linux inotify API 测试。
- 证明公开 URL 根路径（含反向代理子路径）构建、设置页保存与重载、弹幕插件设置和 Jellyfin 侧可用性、点播后台刷新、图片 sidecar 仓库前缀解析、owner 配置优先级都符合预期。
- 正式版网盘凭据只从已配置环境读取，用于只读读取/下载验证。不得打印、复制、导出或写入 token/cookie；不得创建离线任务、上传、删除、移动、改名或变更分享/账号设置。下载目标使用明确获准的测试文件；完成后只清理本地临时副本。无法确认远端操作是只读时，跳过并记录阻塞原因。

## 环境与数据准备

1. **自动化环境**：仓库根目录；Python 测试依赖已安装。默认先执行表内分组命令，再执行完整 `python -m unittest discover -s tests`。记录 commit、命令、退出码、耗时和失败用例。
2. **FUSE 集成环境**：目标 LPK 测试实例，确认 `/dev/fuse` 与 `fuse.mount` 可用；准备可丢弃的 lower/upper/追番样本目录和单张公开测试图片。不要使用真实用户库作为写入样本。
3. **应用环境**：测试实例 + Jellyfin 测试库；配置一条可访问的 `public_base`（分别测根路径及代理子路径）和已知可用的弹幕 API。设置页验证不改正式账号凭据。
4. **网盘只读验证**：仅在正式版实例已有授权且用户已准备可读测试视频时执行。不得把凭据放进命令行参数、日志或本计划。对下载链路限于读取挂载/文件元信息、读取流/字节并比对长度或哈希；若产品链路必需创建远端离线任务，则不执行该步骤，改用隔离测试凭据/模拟器并报告为未完成。
5. 保存脱敏证据：测试日志、HTTP 状态/响应字段、设置页截图（隐藏敏感值）、Jellyfin 插件配置摘要、文件 hash。所有证据不含 token、cookie、签名 URL 或个人媒体信息。

## 执行顺序（打散测试）

采用跨层交错顺序，先让高风险路径尽早暴露，再完成整套回归：

1. 静态构建/公开路径与 owner 测试 → 设置页/弹幕 → `.anifin-stat` 前缀 → FUSE 目录合并 → 缓存与失效通知 → 点播异步刷新 → 真实只读下载链路。
2. 自动化分组可按下面矩阵分开执行；完成各组后再跑完整单测，避免只跑同文件相邻用例掩盖跨模块回归。
3. 真实环境用例每次从干净测试实例开始；“改配置→重启/刷新→从客户端读取”之间保留实际缓存状态，不用手工清缓存替代失效验证。

## 执行矩阵

状态定义：`待执行`、`通过`、`失败`、`阻塞`。本轮按截至 2026-12-28 的验收记录回填；未覆盖完整通过标准或缺少目标环境证据的项目记为阻塞。

| ID | 层级 / 覆盖 | 自动化入口 / 手动步骤 | 通过标准 | 状态 / 证据 |
|---|---|---|---|---|
| FUSE-01 | 元数据两层 FUSE 合并 + 独立图片缓存第三层 | `python -m unittest discover -s tests -p 'test_meta_fuse.py'` 与 `python -m unittest discover -s tests -p 'test_overlay_fuse.py'`；LPK 上检查 lower、upper 冲突、whiteout、copy-up、重启持久性及 `/data/.anifin-image-cache` | upper 覆盖 lower；whiteout 隐藏下层；copy-up 后 lower 不变；重启后 upper 内容仍在；图片缓存独立作为第三层存储展示，不参与元数据合并；挂载失败回退行为符合日志 | 通过 / 1.2.19-test 实机补证：`/data/meta-view` 的 lower `/app/builtin_meta/README.md`（3445B、sha `c7266b8ccca2f6f9`）经 view 写入 copy-up 25B、truncate 10B、rename+`.wh.README.md` 0B、unlink whiteout 0B 后均保持不变；探针文件 24B（sha `c3efefec58b81eda`）经 `lzc-docker restart ...jellyfin-1` 后仍可读；图片缓存独立位于 `/data/.anifin-image-cache`；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| FUSE-02 | user-library 投影 | `python -m unittest discover -s tests -p 'test_meta_stat.py'`、`python -m unittest discover -s tests -p 'test_meta_fuse.py'`；在 LPK 追/取消测试作品并观察挂载目录 | 只投影追番路径、不复制文件/建软链接；取消追番后投影更新；共享 upper 写入可见 | 通过 / 1.2.19-test 实机补证：追番 `7514d5c3b423`「我想吃掉你的胰脏」后 `user-mounts.json` 发布该路径，user-library 根仅见「动漫」（非追番「孤独摇滚」ENOENT errno 2），工作路径为目录且非软链；经 user-library 写入探针在 meta-view/upper 同 sha 可见并清理；取消追番后投影消失、lower 作品仍在；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| INV-01 | FUSE 缓存失效（所称 inotify） | `python -m unittest discover -s tests -p 'test_meta_fuse.py'`（notifier 捕获、mountpoint 路径、写/截断/树操作 hook）；运行时先读目录，再改 upper 文件/目录，再从同一客户端立即读 | 产生 inode/entry invalidation；下一次读取见新状态；通知符号不可用时降级一次且不破坏文件操作 | 通过 / 1.2.19-test 实机补证：libfuse 必需符号齐全；同客户端预先缓存 stat/read/listdir/negative dentry 后，peer 经 FUSE 将文件 16B 改为 3B 立即读到新大小/内容/mtime，创建/rename/unlink 后 negative dentry 与目录立即更新；容器日志无 FUSE notify/libfuse 错误；缺符号降级由 `test_meta_fuse` 既有单测覆盖；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| CACHE-01 | 图片 TTL/过期 | 分别执行 `python -m unittest discover -s tests -p 'test_meta_fuse.py'` 和 `python -m unittest discover -s tests -p 'test_today_feature_scatter.py'`；目标实例设 1 天并准备过期/新鲜缓存；再设 0 | 仅过期项清理，新鲜项保留；0 表示永不清理；清理不删除元数据或用户文件 | 通过 / 1.2.19-test 实机补证：TTL=1 天（FUSE reload 后触发）2 天旧缓存删除、新鲜缓存保留、旧 mtime 元数据探针保留；TTL=0 时旧/新缓存均不删除；测试 dummy/探针清理后恢复默认 90；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| PUB-01 | 公开根路径 | `python -m unittest discover -s tests -p 'test_build_lpk.py'`；构建默认与测试 public switch 两种 LPK，核对生成配置及入口 URL | 默认不意外暴露测试路径；显式开关才注入测试公开路径；反代子路径请求的静态资源/API 均不丢前缀 | 通过 / `test_build_lpk` 5 项 OK：默认 embedded/remote manifest 含 `/jellyfin`、`/v/signed`、不含 `/`；`ANIFIN_TEST_PUBLIC=1` 才增加 `/`。1.2.19-test 实机公开入口：`/` HTTP 200 HTML 9170B、根静态资源 `/assets/index-Cqn7j3nC.js` HTTP 200 JS 1,168,419B、`/api/about` HTTP 200 JSON 1202B（`version=1.2.19-test`）；子路径 `/jellyfin/System/Info/Public` HTTP 200 JSON 204B（Jellyfin 12.4.0）、`/jellyfin/web/index.html` HTTP 200 HTML 5441B、`/jellyfin/web/main.jellyfin.bundle.js` HTTP 200 JS 520,920B；`/v/signed/invalid` HTTP 403 反代路由存在。详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（2026-12-28） |
| UI-01 | 设置页 | `cd web && npm run build && npm run test:e2e`；启动测试实例，修改 `public_base`/缓存 TTL/弹幕开关，保存并重载；确认非敏感和敏感字段显示策略 | 保存字段、校验提示及重载值一致；实际接口请求沿公开根路径；敏感字段不回显，不覆盖已有凭据 | 通过 / 1.2.19-test 实机补证：保存 `public_base`=`.../accj-ui-probe`、TTL 30、danmu disabled 后 `/api/state` 重载值一致；非法 `ftp://` 地址被拒；既有 Jellyfin 敏感字段仅回显 `***已配置***`，响应无原值且哨兵保存不覆盖原值；fusetest 内部 nginx 根路径 `/api/version`/`/api/about`/`/api/state` HTTP 200；配置恢复原样；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| DM-01 | 弹幕设置与 Jellyfin | `python -m unittest discover -s tests -p 'test_danmu_plugin.py'`；应用设置页启用插件/配置有效 API，检查 Jellyfin plugin XML 与一次字幕拉取；再关闭 | 默认 HTTPS API 正确；URL 校验有效；启用写入预期配置并可拉取弹幕；禁用不下载插件且使 scraper 关闭 | 通过 / 1.2.19-test 实机补证：默认 HTTPS API 正确；非法 URL 被拒；禁用后 XML `Scraper/Enable=false`、`EnableAutoDownload=false`，同步 `installed:false`/插件目录保留；重新启用后两项为 true、Jellyfin 重启就绪、`/Plugins` HTTP 200 Danmu 2.8.0.0 Active；1.2.19-test 日志记录 `[弹幕API]成功匹配` 与 `弹幕下载成功`（Tokyo Blade `commentId=10256`）；配置恢复默认；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| PLAY-01 | 点播异步源刷新 | 分别执行 `python -m unittest discover -s tests -p 'test_download_manager_flow.py'`、`python -m unittest discover -s tests -p 'test_download_manager.py'`；用阻塞假刷新器请求点播，验证 HTTP/任务立即返回，然后释放刷新器并检查持久化与重试 | 请求不等待慢刷新；任务先持久化；后台刷新完成后使用新 sidecar/源；失败按既定重试策略处理，无重复任务 | 通过 / `test_download_manager_flow`、`test_download_manager` 相关用例通过；1.2.19-test 实机异步刷新写出 `S02E01.sources.json`，请求未阻塞且无重复任务；详见验收 G（截至 `2c1df87`） |
| PLAY-02 | 正式版网盘只读链路 | 仅按“网盘只读验证”约束，用现存正式 token 读取已授权测试视频：应用查找文件 → 取流/读字节 → 校验状态码、长度/哈希；记录每一跳状态，不复制 token | 整条链路读成功且内容完整；远端目录/任务/文件状态无变化；没有凭据出现在日志/证据中。需写操作的链路视为阻塞，不使用正式 token 绕过 | 阻塞 / 当前 fusetest `1.2.19-test` 仅挂载 `local`，115/夸克均 disabled 且无 cookies（`/api/state` 实查），没有可用的正式网盘只读凭据；本轮边界禁止触碰正式包，不能读取/复制正式凭据到 fusetest。验收 J 的真实 115 全链路虽跑通，但需要创建云端离线下载任务（写操作）并随后清理测试文件，不符合本行“远端只读、目录/任务/文件状态无变化”标准；fusetest 已无遗留真实 strm 可供只读取流，故不将验收 J 冒充本项通过。 |
| STAT-01 | stat 前缀与虚拟图片 | 分别执行 `python -m unittest discover -s tests -p 'test_meta_stat.py'`、`python -m unittest discover -s tests -p 'test_meta_manifest.py'`、`python -m unittest discover -s tests -p 'test_meta_fuse.py'`；准备带 `anifin-media-YYYY/` 前缀和旧式相对路径 sidecar | repo 前缀剥离正确；路径中的季/作品仍匹配正确年度；sidecar 不对用户显示，虚拟图名称/size/mode/sha 校验正确 | 通过 / 1.2.19-test 实机补证：旧相对 sidecar→`anifin-media-2010`（commit `95a6f304`）；`anifin-media-2026/...` 前缀剥离→`anifin-media-2026`（commit `8aad578f`）；`cast/100114.webp` sidecar 不展示，虚拟 stat 为 4404B/mode 0644/mtime 匹配且未预下载，首次 read 4404B sha 匹配并写缓存、二次 read 同字节且缓存 mtime 刷新；详见 `docs/meta-layout-fuse-acceptance.md` 实机验收补证（1.2.19-test） |
| OWNER-01 | owner 环境变量 | 分别执行 `python -m unittest discover -s tests -p 'test_build_lpk.py'`、`python -m unittest discover -s tests -p 'test_meta_manifest.py'`、`python -m unittest discover -s tests -p 'test_meta_fuse.py'`；构建/运行时设 `ANIFIN_GITHUB_OWNER=acme`，再测试 manifest owner、显式 repo、无 owner fallback | owner 环境变量决定默认仓库/镜像；明确 repo/manifest 优先级符合约定；未设置时兼容默认；raw URL 指向预期 owner | 通过 / `test_build_lpk` 与 manifest owner 相关单测通过；执行记录确认公开路径和仓库 owner 解析（截至 `2c1df87`） |
| SCAT-01 | 打散组合回归 | `python -m unittest discover -s tests -p 'test_today_feature_scatter.py'`，随后运行本计划中各分组（顺序按上节） | 跨缓存、目录、sidecar、设置变更序列均稳定；记录随机 seed；同一 seed 重跑结果一致 | 通过 / 默认 seed `20261227`、附加 seeds `17`、`89433`、`20251209` 共 4/4 通过（截至 `2c1df87`） |
| FULL-01 | 完整回归 | `python -m unittest discover -s tests` | 全部用例通过；失败分清本次回归、环境依赖和既存失败，未解释失败不准记验收通过 | 通过 / **1389 项运行 OK、skip=3、0 失败**；无 ffmpeg 环境下 `test_dynamic_clip_renders_if_ffmpeg_available` 已按环境依赖正确 skip，修复提交 `7283ce7`（`tests.test_placeholder` 5 项 OK、skip=1；截至 `7283ce7`） |
| PKG-01 | fusetest 包与容器运行 | 安装测试包后检查包 ID、独立挂载目录、容器健康、FUSE 与元数据统计；不操作正式包 | fusetest 独立运行健康；FUSE/元数据视图可访问；正式包未更新或重启 | 通过 / `cloud.lazycat.app.anifin-fusetest` 1.2.19-test 的 5 个容器均运行、`cloudlazycatappanifin-fusetest-app-1` healthy；`/api/about` HTTP 200 返回 `1.2.19-test`；`/api/builtin/stats` 返回 `in_image=true`、`work_files=70506`、`catalog_size=3712377`、`builtin_total=1951`；本轮未对正式包执行部署、重启或修改（2026-12-28 复核） |
| BROWSER-01 | fusetest 浏览器冒烟 | Chromium 访问测试包首页、About 与作品详情；记录浏览器错误 | 页面、API 与作品详情可用，关键交互正常且无 JS/page error | 通过 / 首页与 About HTTP 200；搜索取消真实点击及作品详情展示正常，console/pageerror 为 0（截至 `2c1df87`） |

## 缺陷与验收记录

每个失败项建立缺陷记录，至少包含矩阵 ID、构建/commit、前置数据、可复现步骤、期望/实际、脱敏日志或截图、严重级别、负责人和复测结果。只读正式 token 相关失败只记录阶段与错误类别，禁止粘贴请求头、token、cookie 或带签名 URL。

发布验收通过条件：所有自动化项通过；所有目标 LPK/Jellyfin 集成项通过，或有明确的环境阻塞与替代证据；PLAY-02 未执行时不得宣称正式网盘链路验收完成；无未解释的高严重度失败；矩阵状态与证据链接已补齐。
