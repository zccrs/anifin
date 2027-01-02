---
name: anifin-testing
description: Anifin 本地测试与验收指导：本地优先起服务、单测/验收流程/前端 E2E，不在线上试错；生产只读核验仅在发版验收门做证据核对；如何准备清理测试数据、从正式应用只读获取 115/B站凭证、常见环境坑与验收证据要求。
---

# Anifin 测试与验收技能

适用仓库：`~/workspace/anifin`。目标是让任何 agent 在本地环境（无需安装懒猫应用）就能完成大部分自动化测试；真实网盘/B站凭证只在可选开关下从正式应用只读获取，**绝不写死、打印或提交密钥**。

配套文档：`docs/testing-and-acceptance.md`（测试验收要求/三件套/独立代码评审与 `hc:t2d` 运行时数据验收双门）。

## 测试策略红线（老大 2027-01-01 09:31 CST / 01:31 UTC 重申）

> 「不用在线上测试，本地跑起来测试就行，大部分功能都能本地直接跑起来测试，这些我不是说过吗，是测试策略。」

这是既定测试策略，不是单次建议；所有实现、评审、验收与轮询 chat 一律按此执行：

1. **修复/功能验证一律优先本地**：本地起服务（第 4 节临时目录方案）、本地单测/验收流程/Playwright E2E、本地 HTTP 请求与本地元数据/测试库；大部分功能都能在本地直接跑起来测试，不需要联网或安装懒猫应用。
2. **生产只读核验仅在发版验收门做证据核对**：只在发版验收环节按验收门只读核对 `/api/about` 版本、脱敏字段与日志等证据，用于确认发布结果与证据一致，不作为日常调试/排查手段。
3. **禁止把生产当交互式试错环境**：不得对生产实例（`app.cloud.lazycat.app.anifin.lzcapp`）反复 `curl` `/api/work`、`/api/skip`、`/api/library`、触发刷新或清理来「试错」。需要生产数据根因分析时，用仓库元数据、本地检出或只读快照；涉及生产的删除/刷新必须老大明确授权且先出逐条路径清单。

### 自测/评审检查项

- [ ] **是否在线上测试**：修复/功能验证是否一律本地起服务并用本地单测/e2e 完成？生产是否只在发版验收门做只读证据核对、没有把生产当交互式试错环境（无反复 curl `/api/work`、`/api/skip`、`/api/library`、触发刷新或清理）？不满足则退回补齐本地证据。

## 1. 最快路径：一键测试

```bash
cd ~/workspace/anifin

bash scripts/test_all.sh --acceptance   # 只跑追番/点播/选源/重复文件判断验收流程（约 4s）
bash scripts/test_all.sh                # 全量 Python 单测 + 验收流程（默认）
bash scripts/test_all.sh --e2e          # 前端 Playwright E2E（需 web/node_modules + Chromium）
bash scripts/test_all.sh --real         # 真实凭证只读冒烟（默认跳过；需显式提供凭证）
bash scripts/test_all.sh --all          # 全量 Python + Playwright + 真实凭证冒烟
```

脚本自动探测 Python/Node。也可指定：
```bash
ANIFIN_PYTHON=/home/alma/.local/bin/python3.12 \
ANIFIN_NODE=/opt/alma-server/runtime/node bash scripts/test_all.sh
```

## 2. 直接跑 Python 测试

本机 `python3` 可能不在 PATH，使用 `/home/alma/.local/bin/python3.12`：

```bash
cd ~/workspace/anifin
/home/alma/.local/bin/python3.12 -B -m unittest discover -s tests -v
/home/alma/.local/bin/python3.12 -B -m unittest discover -s tests -q
```

常用定向套件：
```bash
# 本次验收流程（追番/点播/选源/重复判断）
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_acceptance_flows -v
# 追番
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_follow_api tests.test_follow_ops tests.test_follow_batch_sources -v
# 点播/下载
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_download_manager_flow tests.test_download_manager tests.test_video_manager tests.test_video_manager_strm -v
# 选源
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_engine_episodes tests.test_weekdays_bili tests.test_download_sources tests.test_sources -v
# 重复文件判断/strm 去重/B站 v2
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_video_manager tests.test_bili_duplicate_strm tests.test_cloud_layout tests.test_missing_strm_fallback_multiversion -v
# 元数据/FUSE/缓存/弹幕/构建
/home/alma/.local/bin/python3.12 -B -m unittest tests.test_meta_fuse tests.test_overlay_fuse tests.test_meta_git tests.test_danmu_plugin tests.test_build_lpk -v
```

说明：
- 全量 `unittest discover -s tests` 不依赖懒猫安装；外部网盘/B站用 fake/fixture（`tests/test_acceptance_flows.py` 使用临时目录 + 内存 HTTP 服务 + fake 115）。
- `tests/test_smoke.py` 是运行中实例的容器冒烟，不属于默认 discover；需要 `BASE_URL`、`TEST_DATA_DIR` 等环境。
- `tests/test_real_credentials.py` 默认跳过真实网络检查。

## 3. 前端类型检查/构建/Playwright

环境：
- Node：`/opt/alma-server/runtime/node`（v24+）；`npm` 可用 `/home/alma/.local/bin/npm`。
- Chromium：`~/.cache/ms-playwright/chromium-1260` 与 `chromium_headless_shell-1260`。
- 系统缺少 `libnss3/libatk/libgbm` 等动态库时，解压依赖到 `/tmp/chromelibs` 并设置 `LD_LIBRARY_PATH`（当前常见布局：`/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu`；旧布局 `/tmp/chromelibs/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/lib/x86_64-linux-gnu`）。
- 不依赖 npm 脚本时直接调用本地 CLI：

```bash
cd ~/workspace/anifin/web
node node_modules/vite/bin/vite.js build
node node_modules/typescript/bin/tsc --noEmit
LD_LIBRARY_PATH=/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu \
  /opt/alma-server/runtime/node node_modules/@playwright/test/cli.js test --reporter=line
```

或使用入口（自动探测 `LD_LIBRARY_PATH`）：
```bash
ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH=/tmp/chromelibs/root/usr/lib/x86_64-linux-gnu:/tmp/chromelibs/root/lib/x86_64-linux-gnu \
  bash scripts/test_all.sh --e2e
```

Playwright 使用 mock API，不依赖懒猫/真实网盘；桌面/移动两个 project。若 `web/node_modules` 不存在，先 `cd web && npm ci`。Playwright E2E 不在 `quality-gate.yml` 阻塞门禁里：仅在 PR 改动界面相关路径（`web/**`、`app/static_web/**`、`.github/workflows/playwright-e2e.yml`）时由 `Playwright E2E` workflow 自动运行，其他 PR 不跑；也可在 GitHub Actions 手动触发（`workflow_dispatch`），或本地运行 `cd web && npm run test:e2e -- --reporter=line`（或 `bash scripts/test_all.sh --e2e`）。

## 4. 本地起 Anifin 服务（不装懒猫应用）

使用临时配置/临时元数据目录，不写 `/data`、不修改 `builtin_meta` 子模块。`builtin_meta` 约 3GB，只复制 `catalog.json.gz`：

```bash
cd ~/workspace/anifin
TMP=$(mktemp -d)
mkdir -p "$TMP/meta/动漫" "$TMP/meta/电视剧" "$TMP/meta/电影" "$TMP/upper"
cp builtin_meta/catalog.json.gz "$TMP/meta/catalog.json.gz"

ANIFIN_OVERLAY_REQUIRED=1 ANIFIN_STANDALONE=1 \
ANIFIN_META_ROOT="$TMP/meta" ANIFIN_BUILTIN_ROOT="$PWD/builtin_meta" \
ANIFIN_META_UPPER_ROOT="$TMP/upper" \
CHASEANIME_CFG="$TMP/config.json" CHASEANIME_PORT=18787 \
ANIFIN_PUBLIC_BASE=http://127.0.0.1:18787 \
  /home/alma/.local/bin/python3.12 -B app/main.py
```

另一个终端验证并清理：
```bash
curl -sS http://127.0.0.1:18787/api/version
curl -sS http://127.0.0.1:18787/api/state
# 结束后 Ctrl-C，并 rm -rf "$TMP"
```

要点：
- `ANIFIN_OVERLAY_REQUIRED=1` 跳过镜像内置元数据同步/复制；`ANIFIN_STANDALONE=1` 使用普通可写元数据目录；`ANIFIN_META_ROOT`/`ANIFIN_BUILTIN_ROOT`/`ANIFIN_META_UPPER_ROOT` 必须指向临时或只读路径。
- 本地服务未配置 `video_target`/网盘时，下载相关 API 会返回“请选择视频存储目录”，属预期；测试用 `tests/test_acceptance_flows.py` 的 fixture 走 fake 115。
- 不要在仓库内或 `builtin_meta/` 中启动写操作；测试结束删除临时目录。

## 5. 测试数据准备与清理

- Python 测试统一使用 `tempfile.TemporaryDirectory()`/`tempfile.mkdtemp()` 写临时 `config.json`、`meta/`、`upper/`；通过 `patch.object(config, "CFG_PATH", ...)` 或 `CHASEANIME_CFG` 隔离。
- 作品元数据 fixture 最小结构：`<meta>/<作品路径>/Season 01/S01E01.sources.json`，sidecar 字段见 `docs/download_sources_format.md`（`source/release_title/magnet/score/quality/batch/episode_range/bili_ep` 等）。
- 测试结束清理：临时目录自动清理；若手工起了本地服务，`rm -rf "$TMP"`；不要留下 `/tmp/prod_anifin_config.json`、cookie 文件、探针脚本或 `*.tmp-writing` 临时文件。
- 不写正式应用数据；不修改 `builtin_meta/`、`app/static_web` 构建产物（除非任务要求并单独提交）；不提交 `.t2d_quarter_audit.txt`、`anifin-site/` 等无关/生成物。

## 6. 从正式应用只读获取 115/B站凭证（可选）

仅在 `--real` 或发版验收门的只读链路核验时需要；默认本地测试不要用真实凭证，也不要为了验证修复去线上试跑。

### 方式 A：直接只读引用正式应用配置（推荐）

正式包数据目录通常为 `/lzcapp/var/anifin/config.json`（容器内 `/data/config.json`），包含：
- 115：`storage.115.cookies`，或 `mounts[]` 中 `type=="115"` 的 `cookies`
- B站：`sources.bilibili.cookies`

```bash
cd ~/workspace/anifin
ANIFIN_REAL_E2E=1 \
ANIFIN_REAL_CONFIG=/lzcapp/var/anifin/config.json \
  bash scripts/test_all.sh --real
```
`tests/test_real_credentials.py` 只在内存读取所需字段，只做 `v115.account` / `vbili.nav` 只读检查；不复制整个配置、不打印值。

### 方式 B：远程/容器内正式实例

先定位正式包容器（不要操作测试包以外的实例，不要重启/改配置）：
```bash
lzc-docker ps | grep -i anifin
```
在正式应用容器内只读提取需要的字段到权限 `0600` 的临时文件（示例；不要把完整 config 复制出来，不要 echo 值）：
```bash
# 以实际正式容器名为准；只在容器内读取 /data/config.json
lzc-docker exec <正式应用容器> python3 - <<'PY'
import json, os
src = "/data/config.json"
data = json.load(open(src, encoding="utf-8"))
out = {}
c115 = (((data.get("storage") or {}).get("115") or {}).get("cookies") or "")
if not c115:
    for m in data.get("mounts") or []:
        if isinstance(m, dict) and m.get("type") == "115" and m.get("cookies"):
            c115 = m["cookies"]; break
bili = (((data.get("sources") or {}).get("bilibili") or {}).get("cookies") or "")
out["storage"] = {"115": {"cookies": c115}}
out["sources"] = {"bilibili": {"cookies": bili}}
p = "/tmp/anifin-real-test-config.json"
with open(p, "w", encoding="utf-8") as f:
    json.dump(out, f)
os.chmod(p, 0o600)
print("已写入临时只读测试配置（未显示密钥）")
PY
```
把临时文件取回/挂载到本地后运行 `ANIFIN_REAL_E2E=1 ANIFIN_REAL_CONFIG=<临时文件> bash scripts/test_all.sh --real`，结束后立即删除临时文件（容器内外都删）。**不要把临时文件加入 Git、聊天或文档。**

### 方式 C：环境变量

在交互 shell 中用 `read -rs` 或密钥注入，避免命令行历史：
```bash
read -rs ANIFIN_115_COOKIES; export ANIFIN_115_COOKIES
read -rs ANIFIN_BILI_COOKIES; export ANIFIN_BILI_COOKIES
ANIFIN_REAL_E2E=1 bash scripts/test_all.sh --real
```

安全规则：不写死 cookie/token/密钥；不打印、不截图、不写入日志/测试产物/Git/卡片；不创建 115 离线任务/上传/删除/改分享；测试后清理临时凭证文件。

## 7. 常见坑

- **`python3` 找不到**：用 `/home/alma/.local/bin/python3.12` 或设置 `ANIFIN_PYTHON`。
- **`No module named 'p115client'`**：本地环境未安装 115 客户端库；测试中 patch `video_store.v115`/`cloud_layout.CloudLayout` 或使用 `Fake115Client`，不要调用真实 `v115.client`。
- **Playwright 起不来**：缺 `libnss3` 等动态库，设置 `LD_LIBRARY_PATH`/`ANIFIN_PLAYWRIGHT_LD_LIBRARY_PATH`；缺 `web/node_modules` 先 `npm ci`；用 `/opt/alma-server/runtime/node`。
- **本地服务启动慢/复制元数据**：确保 `ANIFIN_OVERLAY_REQUIRED=1`、`ANIFIN_STANDALONE=1`，且 `ANIFIN_META_ROOT` 已有 `catalog.json.gz`（只复制该文件），避免复制 3GB `builtin_meta`。
- **测试互相污染**：不要改全局 `/data/config.json`；所有测试用临时 `CHASEANIME_CFG` 并 patch `meta_layout` 根；`event_checker.reset()` 清理后台事件线程；网络测试用 fake。
- **并发工作区**：仓库可能同时有其他 agent 的未提交修改；`git status` 确认后只 `git add` 自己的文件（如 `docs/testing-and-acceptance.md`、`docs/anifin-testing-SKILL.md`、`scripts/test_all.sh`、`tests/test_acceptance_flows.py`、`tests/test_real_credentials.py`），不要 `git add -A`，不要提交 `builtin_meta/`、`.t2d_quarter_audit.txt`、`anifin-site/`。
- **全量失败先分辨归属**：若失败在其他并发卡片的未提交代码/测试，记录具体用例与归属，不要修改无关文件；本卡验收以自身改动与可复跑证据为准，必要时在卡片写明。

## 8. 验收与证据

遵循 `docs/testing-and-acceptance.md`：
- 每个修复/新需求必须新增或更新测试用例。
- 验收三件套：① 单测 ② 脚本/E2E ③ 生产核验（仅发版验收门只读证据核对，涉及部署/真实链路时必做，否则注明不涉及/阻塞）；修复/功能验证一律优先本地起服务与本地单测/e2e，禁止把生产当交互式试错环境。
- 自测/评审检查项：核对「是否在线上测试」——无生产交互式试错（无反复 curl `/api/work`、`/api/skip`、`/api/library`、触发刷新或清理），生产只读核验仅在发版验收门做证据核对。
- 证据格式：commit、命令、退出码、`Ran N tests`/OK/skip、新增用例名、生产版本/脱敏字段、边界说明；不含敏感值。
- 每个修复/新功能（包括轮询 cron 创建或派发的卡片）先由实现 chat 之外的独立评审 chat 只读 review；在卡片记录实现 chat pane、评审 chat pane 与 `通过`/`退回` 结论，退回时列具体文件行号和问题。
- 独立代码评审通过后，再交 `hc:t2d` 做只读运行时/数据验收；两道门都通过才可移 Done。`hc:t2d` 不代替代码评审；轮询 cron 对 Review 卡也必须先核对独立评审通过和两个 pane 不同。
