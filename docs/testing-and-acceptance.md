# Anifin 测试验收要求说明文档

更新时间：2027-01-01
适用对象：Anifin 仓库（`~/workspace/anifin`）的所有缺陷修复、功能新增、元数据/下载/追番/点播/前端改动，以及看板卡验收。

本文是测试与验收的唯一规范：**每个修复和每个新需求都必须带测试用例；验收必须提供“单测、脚本/E2E、生产核验”三件套证据；代码评审与运行时/数据验收由不同角色分别完成。**

配套测试指导技能：`~/.config/alma/skills/anifin-testing/SKILL.md`（仓库副本 `docs/anifin-testing-SKILL.md`）。

---

## 测试策略红线（老大 2027-01-01 09:31 CST / 01:31 UTC 重申）

> 「不用在线上测试，本地跑起来测试就行，大部分功能都能本地直接跑起来测试，这些我不是说过吗，是测试策略。」

这是既定测试策略，不是单次建议；所有实现、评审、验收与轮询 chat 一律按此执行：

1. **修复/功能验证一律优先本地**：本地起服务（第 1 节临时目录方案）、本地单测/验收流程/Playwright E2E、本地 HTTP 请求与本地元数据/测试库；大部分功能都能在本地直接跑起来测试，不需要联网或安装懒猫应用。
2. **生产只读核验仅在发版验收门做证据核对**：只在发版验收环节按验收门只读核对 `/api/about` 版本、脱敏字段与日志等证据，用于确认发布结果与证据一致，不作为日常调试/排查手段。
3. **禁止把生产当交互式试错环境**：不得对生产实例（`app.cloud.lazycat.app.anifin.lzcapp`）反复 `curl` `/api/work`、`/api/skip`、`/api/library`、触发刷新或清理来「试错」。需要生产数据根因分析时，用仓库元数据、本地检出或只读快照；涉及生产的删除/刷新必须老大明确授权且先出逐条路径清单。
4. 第 4 节件套③ 的“生产核验”按上述口径收窄：发版验收门只读证据核对；非发版修复在本地完成件套①②并写明“不涉及生产核验”。

---

## 1. 一键入口与本地运行

本地环境不需要安装懒猫应用即可运行大部分自动化测试；网盘、B站、下载器等外部依赖使用 fake/fixture 或临时目录。

```bash
cd ~/workspace/anifin

# 默认：全量 Python 单测 + 验收流程（含新增 tests/test_acceptance_flows.py）
bash scripts/test_all.sh

# 只跑追番/点播/选源/重复文件判断验收流程
bash scripts/test_all.sh --acceptance

# 前端 Playwright E2E（需要 web/node_modules 与 Chromium 动态库）
bash scripts/test_all.sh --e2e

# 真实凭证只读冒烟（默认跳过；需显式开关与凭证）
bash scripts/test_all.sh --real

# 全量 Python + Playwright + 真实凭证冒烟
bash scripts/test_all.sh --all
```

环境注意：

- 本机 `python3` 可能不在 PATH；使用 `/home/alma/.local/bin/python3.12`，脚本会自动探测，也可设 `ANIFIN_PYTHON`。
- 直接跑单测：`/home/alma/.local/bin/python3.12 -B -m unittest discover -s tests -v`。
- 定向单测：`/home/alma/.local/bin/python3.12 -B -m unittest tests.test_acceptance_flows tests.test_follow_api tests.test_download_manager_flow tests.test_video_manager tests.test_cloud_layout tests.test_bili_duplicate_strm -v`。
- 前端 Node 使用 `/opt/alma-server/runtime/node`；Chromium 在 `~/.cache/ms-playwright`，缺少系统动态库时设置 `ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH`（常见路径 `/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu`，旧布局 `/tmp/chromelibs/usr/lib/x86_64-linux-gnu:...` 也兼容）。
- 前端构建/类型检查可绕过 npm：`cd web && node node_modules/vite/bin/vite.js build && node node_modules/typescript/bin/tsc --noEmit`。

本地起服务（无懒猫安装）：

```bash
TMP=$(mktemp -d)
mkdir -p "$TMP/meta/动漫" "$TMP/meta/电视剧" "$TMP/meta/电影" "$TMP/upper"
cp builtin_meta/catalog.json.gz "$TMP/meta/catalog.json.gz"
ANIFIN_OVERLAY_REQUIRED=1 ANIFIN_STANDALONE=1 \
ANIFIN_META_ROOT="$TMP/meta" ANIFIN_BUILTIN_ROOT="$PWD/builtin_meta" \
ANIFIN_META_UPPER_ROOT="$TMP/upper" \
CHASEANIME_CFG="$TMP/config.json" CHASEANIME_PORT=18787 \
ANIFIN_PUBLIC_BASE=http://127.0.0.1:18787 \
  /home/alma/.local/bin/python3.12 -B app/main.py
# 另一个终端：curl -sS http://127.0.0.1:18787/api/version
```

懒猫下载器本地探针：`python3 -B tools/local_lazy_drive_probe.py --video tests/fixtures/handshake.webm`，用模拟 MCP 和本地 HTTP 媒体覆盖 check/submit/轮询、文件落盘、STRM 播放、历史与回调；不访问生产或外网，不能替代真实懒猫安装/授权验收。

真实凭证只从正式应用只读获取，绝不写死/提交/打印到日志或聊天：

- 本机正式包数据目录通常为 `/lzcapp/var/anifin/config.json`（容器内 `/data/config.json`）。优先直接只读引用：
  `ANIFIN_REAL_E2E=1 ANIFIN_REAL_CONFIG=/lzcapp/var/anifin/config.json bash scripts/test_all.sh --real`
- 远程正式实例：用 `lzc-docker ps | grep anifin` 找到正式包容器，只读读取 `/data/config.json`，**只提取** `storage.115.cookies`、`mounts[].cookies`、`sources.bilibili.cookies` 到权限 `0600` 的临时文件（或进程环境变量），测试后立即删除；不复制整个配置，不打印任何值。
- 也可通过环境变量 `ANIFIN_115_COOKIES` / `ANIFIN_BILI_COOKIES` 注入（用 `read -rs` 或密钥注入，不写进命令行历史）。
- 真实冒烟只做只读检查：115 `user_info`、B站 `nav`；不创建离线任务、不上传、不删除、不改配置。

---

## 2. 现状盘点：现有覆盖与缺口

基线（2026-12-30，本次改动前）：`python3.12 -B -m unittest discover -s tests -q` 为 1620 项（skip=3）；本次新增 `tests/test_acceptance_flows.py`（14 项）与 `tests/test_real_credentials.py`（3 项，默认 skip 2 项）后见第 11 节实跑记录。前端 `web/e2e` 当前 2 个 spec 文件、72 个测试执行项（桌面/移动两 project）。

### 已覆盖

| 领域 | 现有文件与代表性用例 | 覆盖内容 |
|---|---|---|
| 追番 API/状态 | `tests/test_follow_api.py`：`FollowApiTests.test_follow_start_new_split_work_uses_structural_season_and_baseline`、`test_follow_start_seeds_pending_and_triggers_engine`、`test_follow_start_refreshes_bilibili_and_persists_sidecar`、`test_follow_source_pref_real_season_updates_effective_key`、`test_follow_season_download_real_season_runs_structural_and_zeroes_baseline`、`test_follow_remove_updates_app_follow_without_jellyfin_favorite_request` | 追番增删、真实季号/结构季号映射、基线、预置下载、来源偏好、B站来源刷新、取消追番、Jellyfin 收藏解耦 |
| 追番默认源/合集 | `tests/test_follow_ops.py`：`EnsureFollowSourceTests.*`；`tests/test_follow_batch_sources.py`：`test_choose_follow_source_group_recommends_batch_group`、`test_quality_gate_rejects_low_resolution_or_low_score`、`test_follow_queues_one_whole_season_batch_instead_of_singles`、`test_partial_range_batch_does_not_preempt_singles`；`tests/test_follow_source_stickiness.py` | 默认源选择、整季合集优先、画质/评分门槛、只排一次队、追番来源滞后检测 |
| 追番解耦/投影 | `tests/test_follow_decoupling.py`：`test_follow_membership_adds_and_removes_user_library_projection`、`test_favorite_reconciliation_and_hooks_are_noops`；`tests/test_follow_proxy.py` | 用户库投影、取消追番清理、不写 Jellyfin 收藏 |
| 点播下单/预检 | `tests/test_download_manager_flow.py`：`test_add_video_download_rejects_invalid_inputs`、`test_add_video_download_precheck_existing_video_repairs_placeholder_strm`、`test_add_video_download_allow_multi_version_skips_precheck`、`test_enqueue_trial_episode_prefers_single_episode_over_batch`、`test_enqueue_trial_episode_ignores_bilibili_direct_source`、`test_enqueue_trial_episode_precheck_duplicate_returns_already`、`CompletionProcessingTest.*`；`tests/test_download_manager.py`：`test_history_queued_does_not_block_new_download`、`test_missing_video_with_stale_real_strm_and_history_falls_back` | 参数校验、预检修复占位 strm、多版本跳过预检、单集优先、忽略 B站直下、活动任务去重、云端/本地完成收尾 |
| 点播选源/来源刷新 | `tests/test_download_manager_flow.py`：`SourceSeasonAndTrialTest.test_download_source_season_filters_source_group_and_best_score`、`DetachedSourceRefreshTest.test_refresh_is_detached_persists_and_retries_with_fresh_sidecar`；`tests/test_engine_episodes.py`：`ChooseSeriesSourceTests.*`、`BatchSourceTests.*`；`tests/test_download_sources.py`：`test_batch_entry_is_preserved_and_default_prefers_single` | 按字幕组/来源过滤、最高分选择、单集优先回退合集、后台刷新落盘与重试、默认候选规则 |
| 选源评分/B站降权 | `tests/test_weekdays_bili.py`：`test_bilibili_direct_does_not_win_default_source_selection`、`test_bili_variant_uses_measured_resolution_codec_and_bit_depth`、`test_playurl_prefers_h264_then_audio_highest`；`tests/test_sources.py`：`test_collect_sources_queries_all_enabled_with_urls` 等 | 评分权重、B站直下不作默认离线源、B站分P/清晰度标签、各站点搜索 URL |
| 重复文件/预检标签 | `tests/test_video_manager.py`：`test_empty_dir_and_zero_byte_are_cleaned_and_not_existing`、`test_same_episode_multiple_versions_are_all_valid`、`test_precheck_matches_group_resolution_bitdepth_and_hdr`、`test_unversioned_precheck_requires_known_equal_size`、`test_detail_and_download_precheck_agree_across_validity_cases`；`tests/test_video_manager_strm.py`：`StrmWriteTest.*`、`StrmResolveTest.*` | 空目录/0 字节清理、同集多版本、字幕组/分辨率/位深/HDR 标签匹配、无标签按 size、strm 解析/覆盖/版本分离 |
| strm/跨目录去重 | `tests/test_bili_duplicate_strm.py`：`test_same_115_fid_in_overlay_and_meta_roots_maps_once`；`tests/test_missing_strm_fallback_multiversion.py`：`test_versions_get_independent_strm_files`、`test_detail_reads_each_version_strm_path`；`tests/test_existing_video_paths.py` | 跨 overlay/meta 根同 fid 只映射一次、多版本独立 strm、详情不扫本地/网盘目录 |
| B站直下 v2 去重/标签 | `tests/test_cloud_layout.py`：`test_bilibili_collision_keeps_variant_in_v2_filename`、`test_bilibili_measured_quality_tag_is_kept_without_collision`、`test_multiple_versions_get_version_suffix_without_overwriting`；`tests/test_bili_history_repair.py`：`test_relabels_existing_115_file_and_updates_history_and_strm` | 碰撞生成 `- B站 v2`、保留实测质量标签、历史记录/STRM 改名 |
| 元数据/FUSE/缓存/弹幕/构建 | `tests/test_meta_fuse.py`（`test_image_cache_expiry_never_expiry_and_touch`、`test_merged_layers_upper_priority_whiteout_and_copy_up`、`test_upper_files_in_existing_lower_work_are_visible`、`test_fuse_notifier_*` 等）、`tests/test_overlay_fuse.py`、`tests/test_meta_git.py`、`tests/test_meta_stat.py`、`tests/test_meta_manifest.py`、`tests/test_danmu_refresh.py`、`tests/test_danmu_plugin.py`、`tests/test_today_feature_scatter.py`、`tests/test_build_lpk.py` | 两层 FUSE 合并/whiteout/copy-up、图片缓存 TTL/异步 sha、Git 基座/增量、stat 前缀、弹幕刷新/插件、构建公开路径/owner |
| 前端 | `web/e2e/app.spec.ts`、`web/e2e/storage-size.spec.ts`（mock API，桌面/移动两 project） | 首页/搜索/详情/追番/设置/存储/下载/入门指南/流模式/存储大小格式化等交互 |
| 容器冒烟（非 discover） | `tests/test_smoke.py` | 真实容器启动后的元数据布局、API、MCP、下载目录等端到端冒烟（需要运行中的实例） |

### 本次识别并补齐的缺口

1. **缺少统一入口和验收规范**：原先只能零散记忆 `unittest`/Playwright 命令；本次新增 `scripts/test_all.sh`、本文与 `anifin-testing` 技能。
2. **缺少本地无懒猫安装的完整流程验收**：原有测试多为分层单测/路由 mock；新增 `tests/test_acceptance_flows.py` 在本机 HTTP 服务 + 临时元数据目录 + fake 115 驱动下覆盖：
   - `FollowFullFlowTests.test_follow_start_full_flow_selects_batch_default_source_and_projects`：追番 API → 默认源选择（整季合集）→ 预置下载记录 → 用户库投影 → 取消追番清理。
   - `FollowFullFlowTests.test_follow_source_pref_and_quarter_season_mapping`：真实季号/结构季号来源偏好落盘。
   - `VodFullFlowTests.test_download_episode_end_to_end_writes_real_strm`：sidecar 选源（忽略 B站直下）→ 下单预检 → fake 115 收尾/规范命名 → 写真实 strm → 历史 done → 可播 URL 反查。
   - `VodFullFlowTests.test_download_episode_only_bilibili_source_reports_clear_error`：仅 B站源时的明确失败提示。
   - `VodFullFlowTests.test_download_source_season_picks_highest_score_per_group`：按字幕组/来源/最高分逐集加入下载。
   - `SourceSelectionAcceptanceTests.*`：评分权重、完整组优先、B站直下降权、整季合集质量门槛、默认源/单集优先回退合集。
   - `DuplicateDetectionAcceptanceTests.*`：同版本跳过、不同字幕组/HDR 不跳过、无标签按 size、下载预检不建新任务、跨目录重复 strm 只映射一次、B站直下 v2 碰撞幂等、同版本 strm 原地更新/异版本分离。
3. **缺少真实凭证可选开关**：新增 `tests/test_real_credentials.py`，默认跳过；`--real` 时才读取正式应用配置/环境变量做只读 115/B站登录态检查。
4. **仍不能本地替代的项**：真实懒猫应用安装/容器/FUSE 挂载与重启持久性、真实 115/夸克/B站网络下载与播放、Jellyfin 实际交互、生产部署/升级/发布核验——仅在发版验收门做只读证据核对（第三件套“生产核验”），不得用本地单测冒充，也不得因此把生产当交互式试错环境。
5. **懒猫下载器本地协议探针**：运行 `python3 -B tools/local_lazy_drive_probe.py --video tests/fixtures/handshake.webm`，以模拟 MCP + 本地 HTTP 媒体覆盖下载生命周期与 STRM 播放；不触生产/外网，不能替代真实懒猫安装/授权验收。

---

## 3. 每修复/新需求必须带测试用例（CI 硬门禁）

**硬规则：没有新增或更新的测试用例，卡片不得移 Review/Done；业务代码与对应测试必须在同一个提交里，CI 会直接拦截。**

- **提交级强绑定**（`scripts/check_test_pairing.py`，`.github/workflows/quality-gate.yml` 的 `test-pairing` job）：任一提交改动 `app/`（除 `app/changelog.json`、`app/static_web/` 构建产物、`app/VERSION`）或 `web/src/`，同一提交必须包含 `tests/test_*.py` 或 `web/e2e/*.spec.ts`。无豁免、无 `continue-on-error`；合并提交与纯文档/测试/构建提交跳过。
- **缺陷修复**：必须新增能复现原 bug 的回归用例（修复前失败、修复后通过；至少在提交说明/证据中写明用例名与断言点）。测试必须断言用户可见行为/边界结果，不能只断言“不抛异常”或重复实现细节；用例注释或 docstring 写明来源 bug/卡片/commit，并在 [docs/bug-regression-matrix.md](bug-regression-matrix.md) 登记 bug → 用例映射。
- **功能新增**：必须覆盖正常路径、至少一个边界/错误路径、以及与该功能交互的既有契约（例如追番改动要覆盖来源偏好/预置下载/用户库投影；下载改动要覆盖预检/去重/收尾/strm；选源改动要覆盖评分/默认源/字幕组/合集）。
- **修改既有行为**：更新所有受影响的既有断言与调用方测试；不得为了过测试删除或放宽既有断言（除非需求明确改变契约，并在卡片写明）。
- **测试位置**：优先放在对应模块既有 `tests/test_*.py`；跨模块完整流程放 `tests/test_acceptance_flows.py`；真实凭证放 `tests/test_real_credentials.py`（默认跳过）；前端交互放 `web/e2e/*.spec.ts`。新增测试文件不得与并发任务争用同一路径。
- **禁止**：只写手工步骤、只贴 curl 结果、只测 mock 常量、把真实 token/cookie 写入测试/夹具/日志、用 skip 掩盖失败（环境缺失需写清 skip 原因）、把业务修复和测试拆成两个提交。
- **测试应隔离**：临时目录/临时配置，不写 `/data`、不污染 `builtin_meta`、不触碰正式应用；不依赖测试执行顺序；外部网络默认关闭，B站/115/夸克/Jellyfin/TMDB/Bangumi 全用 mock/fixture，真实网络必须走可选开关。
- **CI 质量门禁**（push master / PR 必过，任一 job 失败即拦截）：
  - `test-pairing`：`python3 scripts/check_test_pairing.py "$BASE_SHA" "$HEAD_SHA"`（提交级测试绑定）。
  - `unit-tests`：`python3 -B -m unittest discover -s tests -v` + `bash scripts/test_all.sh --acceptance`（全量 Python 单测与验收流程）。
  - `frontend-build`：`npm ci` + `npx tsc --noEmit` + `npm run build`（阻塞门禁）。
  - Playwright E2E 不在 `quality-gate.yml` 阻塞门禁里：仅在 PR 改动界面相关路径（`web/**`、`app/static_web/**`、`.github/workflows/playwright-e2e.yml`）时由 `Playwright E2E` workflow 自动运行，其他 PR 不跑；也可在 GitHub Actions 手动触发（`workflow_dispatch`），或本地运行 `cd web && npm run test:e2e -- --reporter=line`（或 `bash scripts/test_all.sh --e2e`）。
  - 已有 `.github/workflows/test.yml` 的容器冒烟继续并行执行；所有门禁 job 均不得设置 `continue-on-error`。
- **修复卡配套**：e1-e6 等修复卡新增的测试也按本规范；验收时按第 6 节格式提供证据与 Actions run 链接。

---

## 4. 验收三件套

| 件套 | 内容 | 命令/操作 | 通过标准 | 证据 |
|---|---|---|---|---|
| ① 单测（必选） | Python unittest，覆盖改动模块、调用方及边界；前端改动加 Playwright/类型检查 | `bash scripts/test_all.sh --acceptance`；`bash scripts/test_all.sh`（全量）；前端 `bash scripts/test_all.sh --e2e` 或 `cd web && node node_modules/typescript/bin/tsc --noEmit` | 相关用例全过；全量 Python 全过（允许已解释的既有 skip）；新增/更新用例名与断言可复核 | 命令、退出码、`Ran N tests`/`OK`/skip 数、新增用例列表 |
| ② 脚本/E2E（必选） | 一键验收流程/真实流程脚本；前端页面交互；必要时本地服务 API 冒烟 | `bash scripts/test_all.sh --acceptance`；`bash scripts/test_all.sh --e2e`；本地起服务后 `curl /api/version /api/state`；`tests/test_smoke.py`（实例环境） | 追番/点播/选源/重复判断验收流程通过；页面关键交互无 console/pageerror；本地服务可启动并返回预期 API | 脚本输出摘要、HTTP 状态/字段、截图或 Playwright 结果 |
| ③ 生产核验（仅发版验收门只读证据核对） | 发版验收门核对部署到测试包/正式包后的版本、API、日志、真实只读链路证据 | 按发版验收流程只读核对 `/api/about`、`/api/state` 等；**禁止**在生产上反复试 `/api/work`、`/api/skip`、`/api/library` 或触发刷新/清理；真实凭证仅只读或按卡片边界 | 版本/提交匹配；修复点在真实实例可见；无新增高严重度错误；证据为只读核对，不是交互式排查 | 版本号/commit、URL 与脱敏响应字段、日志片段、时间、边界说明；不含 token/cookie/签名 URL |

说明：

- 纯本地代码/文档/测试改动也必须完成 ①②；③ 写明“不涉及生产部署/无需生产核验”，不得为验证修复去线上试跑。
- 涉及 LPK/懒猫安装、FUSE、真实网盘、Jellyfin 交互、生产发布的卡片，③ 在发版验收门做只读证据核对，不可省略；未执行时必须明确写阻塞原因，不得宣称通过；发版验收之外不得对生产做交互式探测。
- 真实凭证只用于必要的只读核验；默认自动化测试不需要、也不得依赖正式应用凭证。

---

## 5. 必须覆盖的回归点清单

| 回归点 | 最低覆盖要求 | 参考测试 |
|---|---|---|
| 追番全流程 | 开始/重复开始/取消追番；默认源写入 `source_groups/source_prefs`；预置下载；用户库投影；真实季号/结构季号映射；渠道合并 | `tests/test_follow_api.py`、`tests/test_follow_ops.py`、`tests/test_acceptance_flows.py::FollowFullFlowTests` |
| 追番来源刷新 | 追番动作触发后台来源刷新且不阻塞响应；已有 B站 sidecar 走 UGC 展开；无 sidecar 收集落盘；失败不阻断追番 | `tests/test_follow_api.py::test_follow_start_refreshes_bilibili_and_persists_sidecar`、`tests/test_bili_source_links.py`、`tests/test_acceptance_flows.py` |
| 点播全流程 | 单集/整季选源；忽略 B站直下；预检（已有视频/占位修复/多版本）；下单；fake 115 收尾；规范命名；strm 写入；失败提示；可播地址反查 | `tests/test_download_manager_flow.py`、`tests/test_acceptance_flows.py::VodFullFlowTests`、`tests/test_placeholder_events_api.py`、`tests/test_playback_urls.py`、`tests/test_direct_stream.py` |
| 视频选源（评分/默认源） | 评分权重（2160p/1080p/10bit/HEVC/BDRip/中字/双语）；完整组优先；偏好完整组；B站直下不作默认离线源；追番整季合集质量门槛与回退；默认候选单集优先 | `tests/test_engine_episodes.py`、`tests/test_weekdays_bili.py`、`tests/test_follow_batch_sources.py`、`tests/test_download_sources.py`、`tests/test_acceptance_flows.py::SourceSelectionAcceptanceTests` |
| 重复文件判断 | 下载预检同版本跳过；不同字幕组/分辨率/位深/HDR 不跳过；无标签按 size（未知 size 不跳过）；空目录/0 字节清理；跨目录重复 strm 只映射一次；占位不算；B站直下 v2 碰撞幂等；同版本 strm 原地更新/异版本独立 | `tests/test_video_manager.py`、`tests/test_video_manager_strm.py`、`tests/test_bili_duplicate_strm.py`、`tests/test_cloud_layout.py`、`tests/test_acceptance_flows.py::DuplicateDetectionAcceptanceTests` |
| 来源刷新/下载预检 | 后台刷新不阻塞、持久化 sidecar、失败重试；活动任务去重；历史不拦截新下载；任务完成收尾/失败回退 | `tests/test_download_manager_flow.py`、`tests/test_download_manager.py`、`tests/test_task_reliability.py`、`tests/test_task_state.py` |
| 下载瞬态错误自动重试 | 115 并发/写并发/限流冷却/请求过快/网络瞬态不标最终失败；任务留队列封顶指数退避并遵守 `cloud_gate` 冷却与并发槽，耗尽才失败；不写失败历史不弹失败通知；不可解决错误立即失败；旧失败历史兼容且重试任务不被旧失败行遮挡；`cloud_gate` 默认排队、显式超时抛 `CloudBusy` | `tests/test_download_transient_retry.py`、`tests/test_cloud_gate.py`、`tests/test_direct_stream_stress.py`、`web/e2e/app.spec.ts` |
| 缓存时间/FUSE/元数据 | 图片缓存 TTL（1 天清理旧留新、0 永不清理、异步 sha 修复）；两层 FUSE 合并/whiteout/copy-up/只读保护/notify；Git 基座/增量同步；stat 前缀 | `tests/test_meta_fuse.py`、`tests/test_overlay_*.py`、`tests/test_meta_git.py`、`tests/test_meta_stat.py`、`tests/test_meta_manifest.py`、`tests/test_today_feature_scatter.py` |
| 设置/弹幕/构建/安全 | 设置字段校验与敏感字段脱敏不回显；弹幕插件 XML/开关/刷新；构建公开路径与 owner；凭据不落日志/不提交 | `tests/test_api_paths.py`、`tests/test_danmu_plugin.py`、`tests/test_danmu_refresh.py`、`tests/test_build_lpk.py`、`tests/test_credentials.py`、`tests/test_community_guards.py` |
| 前端 | 桌面/移动关键页面与交互；存储大小格式化；流模式/入门指南/追番对话框/详情来源/下载页刷新 | `web/e2e/app.spec.ts`、`web/e2e/storage-size.spec.ts` |

---

## 6. 验收证据格式

每个卡片在移 Review/提交验收时，按以下结构写入卡片或评论（中文；实际值替换占位）：

```markdown
### 验收证据

- 卡片：c_xxxxxx
- 提交：master <commit>（如有多提交列出范围）
- 实现 chat pane：<实现 chat pane ID>
- 独立代码评审 chat pane：<评审 chat pane ID，与实现 chat 不同>
- 独立代码评审：<通过 / 退回；评审员/时间；退回时列具体文件:行号与问题>
- 变更摘要：<修复/功能一句话；不改业务行为则写明>
- 新增/更新用例：
  - tests/test_xxx.py::ClassName.test_name — <断言点>
- 件套① 单测：
  - 命令：/home/alma/.local/bin/python3.12 -B -m unittest discover -s tests -q
  - 结果：Ran <N> tests in <T>s; OK (skipped=<S>)；定向用例：...
- 件套② 脚本/E2E：
  - 命令：bash scripts/test_all.sh --acceptance（及 --e2e / 本地服务 curl）
  - 结果：<通过数/失败数/截图或输出摘要>
- 件套③ 生产核验：
  - 对象：<仅发版验收门；测试包/正式包/版本或“不涉及生产部署”>
  - 观察：/api/about version=<...>；<关键 API/日志/页面字段>
  - 边界：<是否只读证据核对；无交互式线上试错；未执行项与原因>
- 脱敏确认：证据不含 token/cookie/密钥/带签名直链/个人媒体信息；临时凭证文件已删除
- 运行时/数据验收员：hc:t2d（只读验收）
```

要求：

- 记录真实命令、退出码、测试数量与耗时；不得编造输出。
- 失败必须列明用例名、错误摘要、是否本次回归/环境依赖/既有失败；未解释失败不得记通过。
- 生产/测试实例证据只记录状态码、字段摘要、版本、脱敏日志；敏感值一律不出现。
- 前端证据附 Playwright 通过数或截图路径（截图需隐藏敏感配置）。

---

## 7. 独立代码评审

- **先核对需求文档**：修改行为前必须先核对 `docs/PRODUCT_REQUIREMENTS.md`；文档没写的需求先补文档再改代码，禁止按未写入文档的理解改动行为（例如把「缺季」误当成「只显示本季」）。
- **每个改动都必须评审**：修复和新功能均由实现 chat 之外的另一个独立评审 chat 做只读代码 review，包括轮询 cron 创建或派发的卡片。实现 chat 不得评审自己的改动；评审 chat 不得修改代码、测试、配置或提交。
- **角色记录**：卡片必须记录实现 chat pane 与评审 chat pane，且二者不同。需要时新建独立评审 chat；该 chat 只负责代码评审。`hc:t2d` 可与评审 chat 分开，负责后续运行时/数据验收。
- **评审范围**：
  1. diff 是否只改需求范围内内容，有无无关改动、密钥或构建垃圾。
  2. 逻辑正确性，包括边界、错误路径、并发行为与回归风险。
  3. 测试断言是否有效，是否能捕获本次缺陷或约束新功能。
  4. 是否遗漏文档或迁移；命名与项目风格是否一致。
- **结论记录**：评审员把 `通过` 或 `退回` 写入卡片。退回时必须列出具体文件与行号、问题和需要的修改；修复后重新由独立评审 chat 评审。
- **顺序与门禁**：独立代码评审通过后，才交 `hc:t2d` 做运行时/数据验收（可以先准备验收证据，但正式功能验收须在评审通过后）。两道门都必须通过，方可 move done。

### 自测/评审检查项

- [ ] **是否在线上测试**：修复/功能验证是否一律本地起服务并用本地单测/e2e 完成？生产是否只在发版验收门做只读证据核对、没有把生产当交互式试错环境（无反复 curl `/api/work`、`/api/skip`、`/api/library`、触发刷新或清理）？不满足则退回补齐本地证据。

### 轮询 cron（f796c737）额外门禁

轮询 cron 创建或派发的修复/新功能卡，以及它处理的所有 Review 卡，都适用独立代码评审门。在送 `hc:t2d` 做功能验收前，先确认卡片已有独立评审 chat 的代码 review 结论 `通过`，并核对实现 chat pane 与评审 chat pane 不同。缺少评审记录、评审退回或两者为同一 chat 时，不得送验收或 move done；要求补齐/修复后再处理。

## 8. `hc:t2d` 只读运行时/数据验收

- **验收角色**：独立代码评审通过后，由 `hc:t2d` 做只读运行时/数据验收；`hc:t2d` 不替代代码评审。卡片移 Review 后按“独立代码评审 → hc:t2d 验收”顺序处理；两者均通过才可移 Done。
- **只读边界**：`hc:t2d` 只读取代码、提交、测试输出、卡片证据与允许的实例 API/日志；不得修改业务代码、配置、测试数据、正式应用或重启/部署实例（除非卡片明确授权且属于只读范围外另行安排）。
- **验收动作**：
  1. 确认卡片已有独立代码评审 `通过`，且实现 chat pane 与评审 chat pane 不同；否则停止验收并退回补齐评审。
  2. 核对三件套证据是否齐全、真实、脱敏；核对「是否在线上测试」检查项：修复/功能验证在本地起服务与本地单测/e2e 完成，生产只读核验只在发版验收门做证据核对，无交互式线上试错；涉及生产/真实链路的检查是否有实例证据或明确阻塞说明。
  3. 给出结论：`通过` / `退回`（列明阻塞点与复现证据）/ `阻塞`（环境原因与已尝试动作）。
- **退回**：需求未覆盖、缺测试、测试断言无效、证据不足/含敏感信息、未解释失败、业务行为越界；退回时卡片回 In progress 并说明具体修改点。
- 验收员不代替实现者修代码；不因“测试通过”忽略未覆盖的真实环境风险。

---

## 9. 完成定义（DoD）

一个卡片只有同时满足以下条件才算完成：

- [ ] 需求/修复完整实现，未遗留 stub/TODO/静默降级；未改变未声明的业务行为。
- [ ] 新增或更新了可复现/可回归的测试用例；缺陷修复有回归用例；边界/错误路径覆盖。
- [ ] 本地件套①通过：全量 Python 测试 `OK`（skip 有解释）；涉及前端时类型检查/Playwright 通过。
- [ ] 本地件套②通过：`bash scripts/test_all.sh --acceptance` 覆盖相关流程；必要时本地服务/API/页面验证通过。
- [ ] 涉及部署/真实链路的件套③仅在发版验收门做只读证据核对，或明确记录“不涉及/阻塞原因”；真实凭证仅只读且未泄露；未把生产当交互式试错环境。
- [ ] 文档/技能同步：行为或测试方式变化已更新 `docs/` 与 `~/.config/alma/skills/anifin-testing/SKILL.md`（仓库副本同步）。
- [ ] 仅提交自己的文件；未提交 `builtin_meta/`、`.t2d_quarter_audit.txt`、`anifin-site/` 等无关/生成物；无密钥/临时文件。
- [ ] 独立代码评审通过，卡片记录实现/评审 chat pane；之后由 `hc:t2d` 完成只读运行时/数据验收。
- [ ] 已推送 master；卡片写入评审与验收证据并移 Review；两道门通过后由验收员/用户移 Done。

---

## 10. 常见坑

- **Python 路径**：默认 PATH 可能无 `python3`；用 `/home/alma/.local/bin/python3.12` 或 `ANIFIN_PYTHON`。
- **Playwright 动态库**：Chromium 缺少 `libnss3/libatk/libgbm` 等时设置 `LD_LIBRARY_PATH` 或 `ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH`；Node 用 `/opt/alma-server/runtime/node`；`web/node_modules` 缺失先 `npm ci`。
- **本地服务元数据**：`builtin_meta` 约 3GB，不要复制到临时目录；本地起服务用 `ANIFIN_OVERLAY_REQUIRED=1` + 临时 meta（仅复制 `catalog.json.gz`）+ `ANIFIN_BUILTIN_ROOT=$PWD/builtin_meta`，避免写坏子模块。
- **依赖**：本地测试不应依赖 `p115client`/真实网络；需要 115 路径时 patch `video_store.v115`/`cloud_layout.CloudLayout` 或使用 `Fake115Client`。若导入/调用真实 `v115.client` 会报 `No module named 'p115client'`。
- **隔离**：所有测试写临时目录并 patch `CHASEANIME_CFG`/`meta_layout` 根；不要读写 `/data`；不要并行跑会改同一全局配置的测试。
- **真实凭证**：只读、临时、`0600`、用后即删；不要出现在命令行参数、日志、截图、Git、卡片正文；不要把整个正式 `config.json` 复制到仓库。
- **把生产当测试环境**：不要用生产实例反复试接口/刷新/清理；大部分功能本地起服务 + 单测/e2e 即可验证，生产只在发版验收门做一次只读证据核对。
- **并发工作区**：仓库可能有其他 agent 未提交改动；提交时只 `git add` 自己的文件，避免 `git add -A`；推送前确认不要带上 `builtin_meta/`、`.t2d_quarter_audit.txt`、`anifin-site/`。
- **既有测试**：全量 `unittest discover` 包含容器冒烟以外的所有单测；`tests/test_smoke.py` 需要运行中的实例与 `BASE_URL`/`TEST_DATA_DIR`，不是本地默认发现的一部分。

---

## 11. 参考

- 测试指导技能：`~/.config/alma/skills/anifin-testing/SKILL.md` / `docs/anifin-testing-SKILL.md`
- 历史验收计划：`docs/acceptance-test-plan.md`、`docs/meta-layout-fuse-acceptance.md`
- 下载来源格式：`docs/download_sources_format.md`
- 一键入口：`scripts/test_all.sh`
- 提交级测试绑定门禁：`scripts/check_test_pairing.py`
- CI 质量门禁：`.github/workflows/quality-gate.yml`
- 全功能覆盖矩阵：[docs/coverage-matrix.md](coverage-matrix.md)（汇总表）与 [docs/bug-regression-matrix.md#1-全功能测试覆盖矩阵](bug-regression-matrix.md#1-全功能测试覆盖矩阵)
- 历史 bug 回归对照：[docs/bug-regression-matrix.md](bug-regression-matrix.md)
- 验收流程用例：`tests/test_acceptance_flows.py`
- 真实凭证冒烟：`tests/test_real_credentials.py`


---

## 12. 本次落地实跑记录（2026-12-30）

- 验收流程：`bash scripts/test_all.sh --acceptance` → `Ran 14 tests in 1.1s; OK`（14/14 通过）。
- 真实凭证冒烟（未提供凭证，默认跳过）：`/home/alma/.local/bin/python3.12 -B -m unittest tests.test_real_credentials -v` → `Ran 3 tests; OK (skipped=2)`；配置提取用例通过。
- 本地服务启动冒烟：按第 1 节临时目录/环境变量启动 `app/main.py`，`GET /api/version` 返回 `{"ok": true, ...}`，`GET /api/about` 返回 `ok=true`，无 `/data` 写入。
- 全量 Python 套件：`/home/alma/.local/bin/python3.12 -B -m unittest discover -s tests -q` → `Ran 1649 tests in 50.2s; OK (skipped=5)`（2026-12-30 实跑）。
- Playwright 环境冒烟：设置 `LD_LIBRARY_PATH=/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu` 后，单条桌面用例 `stream mode is saved and explains fallback` 通过（1 passed）；完整 `--e2e` 入口见第 1 节。
