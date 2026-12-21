# GitHub Action 元数据同步只读审计报告

- 审计对象：`/home/abc/.hermes/workspace/chaseanime/builtin_meta`（元数据子模块，`zccrs/anifin-meta`）
- 工作流：`builtin_meta/.github/workflows/collaboration.yml`（主仓库 `/.github/workflows/` 下没有 collaboration.yml）
- 审计方式：只读检查 + 临时目录复现，未改动仓库受版本控制的文件（本报告除外）
- 审计时间：2026-12-21

## 0. 结论速览

自动化目前只真正串起了 3 个脚本：`sync_bangumi.py` → `video_sources.py` → `sync_danmaku.py`。`sync_cast.py`（已提交于 `6712f800e`，工作区干净）完全未接入工作流，Pillow 也未安装，剧照/背景图/翻译缓存没有对应同步步骤。更严重的是 **默认的 B 站弹幕 sidecar 结构与 `verify_sync.py` 不兼容，首次真正写入弹幕时校验必抛异常，定时任务会失败且不推送**（已复现）。

| 元数据项 | 当前覆盖 | 自动同步状态 | 主要缺口 |
| --- | --- | --- | --- |
| 基础元数据（作品/NFO/海报） | 1923 作品，poster 缺失 7，1 部缺 `tvshow.nfo` | `sync_bangumi.py` 仅补当前/下季新番与缺集 | 仅 184/1923 作品带 `bangumiid`；旧作品不回填 |
| 视频来源 `.sources.json` | 13314 / 25649 有 `.strm` 的剧集（51.9%） | `video_sources.py`，30 作品/次 | 仍缺 15208 集、涉及 1136 部作品 |
| 弹幕 `.danmaku.json` | 0 / 25649（0%） | `sync_danmaku.py` 默认走 B 站，但会触发校验 bug | 结构不兼容导致无法发布；从未产生文件；无 state 文件 |
| 演员 `cast.json` + `cast/*.webp` | 943 / 1923（49.0%），3298 张图 | **未接入 workflow** | 不在 sparse/paths/verify；prompt 依赖缺失；sparse 下会全量重写重下 |
| 分集剧照 `thumb` | 20422 / 25767（79.3%）非空 | 无脚本同步 | 5345 集为空；新集恒为 `thumb:""` |
| 背景图 `fanart.jpg` | 7 / 1923（0.4%） | 无脚本同步 | 无任何自动来源/生成步骤 |
| 翻译 | 新作品/新集的 title、plot、episode 名走 AI | 仅 `sync_bangumi.py` 新增路径 | 缓存 885 条未用；存量 261 集名/607 集简介/28 标题含假名；稀有 genre、cast 角色名未翻译 |

---

## 1. 工作流实际调用链与 `paths` 处理

`collaboration.yml` 触发方式只有 `schedule`（每 2 小时）与 `workflow_dispatch`（默认 `dry_run=true`）。

### 1.1 检出与 sparse 范围（第 33–41 行）

```yaml
sparse-checkout: |
  /.github/
  /automation/
  /catalog.json.gz
  /动漫/**/tvshow.nfo
sparse-checkout-cone-mode: false
```

**sparse 未包含的元数据**：`cast/`、`动漫/**/cast.json`、`动漫/**/Season */` 下的 `.nfo/.strm/.sources.json/.danmaku.json`、`*-thumb.*`、`fanart.jpg`、`poster.*`、`bili_matches.json`、`translation_cache.json`、`tmdb_ids.json`、`tmdb_pages.jsonl`、`xiaoya_matches.json`。脚本能依赖 `git ls-files` 看到索引中的历史文件，但任何 `Path.exists()` 判断都会把“稀疏检出不存在的已有文件”当成缺失。

### 1.2 APPLY 分支（第 51–61 行）

```bash
python automation/sync_bangumi.py --apply --paths-file "$RUNNER_TEMP/metadata-paths"
python automation/video_sources.py --apply --input-paths "$RUNNER_TEMP/metadata-paths" --paths-file "$RUNNER_TEMP/source-paths"
cat "$RUNNER_TEMP/source-paths" >> "$RUNNER_TEMP/metadata-paths"
python automation/sync_danmaku.py --apply --input-paths "$RUNNER_TEMP/metadata-paths" --paths-file "$RUNNER_TEMP/danmaku-paths"
cat "$RUNNER_TEMP/danmaku-paths" >> "$RUNNER_TEMP/metadata-paths"
if [[ -s "$RUNNER_TEMP/metadata-paths" ]]; then
  GIT_LITERAL_PATHSPECS=1 git add --sparse --pathspec-from-file="$RUNNER_TEMP/metadata-paths" --pathspec-file-nul
fi
python automation/verify_sync.py --paths-file "$RUNNER_TEMP/metadata-paths"
git diff --cached --check
```

- 三个 `--paths-file` 均为 NUL 分隔，拼接逻辑与 `verify_sync.py` 的 `read_bytes().split("\0")` 匹配，这部分没问题。
- `verify_sync.py` 的关键断言：`staged paths == expected paths`（`changed != expected` 会直接失败），因此**所有要提交的新文件都必须出现在 paths-file 中**；同时禁止删除、禁止自动修改已有 `.sources.json`、重算 blob SHA、校验 NFO/STRM/sources/danmaku/catalog。
- `sync_cast.py` 不在该链中，也不在 dry-run 分支（第 63–65 行）中。
- dry-run 分支不执行 `verify_sync.py`，所以校验器的问题只会在首次 `schedule` 真跑时暴露。

### 1.3 各脚本写盘与 paths 对照

| 脚本 | 写入路径 | 是否进入 paths-file | 是否在 sparse 范围 | `verify_sync` 语义校验 |
| --- | --- | --- | --- | --- |
| `sync_bangumi.py` | `catalog.json.gz`、`automation/bangumi-state.json`、新作品 `tvshow.nfo`/`poster.*`、新集 `*.nfo`/`*.strm` | 是（全部 `writes`） | automation/catalog 是；新作品目录不在 sparse（`--sparse` 可加新文件） | catalog/NFO/STRM 有；poster 无 |
| `video_sources.py` | 新 `*.sources.json`、`automation/video-source-state.json` | 是 | 新文件可加 | 有 schema/URL/集号校验 |
| `sync_danmaku.py` | 新 `*.danmaku.json`、`automation/danmaku-state.json` | 是 | 新文件可加 | **B 站格式会崩（见 P0-1）**；feed 格式可用 |
| `sync_cast.py` | `动漫/*/cast.json`、`automation/cast-state.json`，以及**直接写盘**的 `cast/{id}.webp` | 仅 cast.json + state；**图片不在 writes** | `cast/`、`cast.json` 不在 sparse | 仅对 paths-file 中路径做通用 SHA 校验；无 cast 专用校验 |

另：`verify_sync.py` 只对以下后缀做语义检查：`.nfo`、`.strm`、`.sources.json`、`.danmaku.json`、`catalog.json.gz`。`cast.json`、`cast/*.webp`、`fanart.jpg`、`*-thumb.*`、`poster.*` 即使被列入 paths-file 也只有 blob 哈希校验，没有 schema/存在性/尺寸/图片签名校验。

---

## 2. 单元测试运行结果

在 `builtin_meta/` 下执行工作流同款命令：

```bash
python3 -m unittest discover -s automation -p 'test_*.py' -v
```

结果：**Ran 17 tests in 0.115s — OK**（exit 0）。

覆盖：`test_sync_bangumi.py` 9 个、`test_sync_danmaku.py` 5 个、`test_video_sources.py` 3 个。

缺口：
- **`sync_cast.py` 0 个测试**（无 `test_sync_cast.py`）。
- **没有 `verify_sync.py` 的测试**，尤其没有把 `sync_danmaku.plan_bilibili` 的产物喂给 `verify_sync` 的集成测试 → P0-1 未被发现。
- 没有 sparse checkout / `git add --sparse` / paths 拼接的端到端测试；bili 测试只断言 sidecar 字段，不验证发布链。

---

## 3. 关键 Bug（按优先级）

### P0-1 `verify_sync.py` 与默认 B 站弹幕 sidecar 结构不兼容（发布必失败，已复现）

- `sync_danmaku.plan_bilibili`（`sync_danmaku.py:399-403`）写入的 sidecar 结构是：

```json
{"schema":1,"work_id":"...","bangumi_id":"","season":1,"episode":1,
 "source":{"name":"哔哩哔哩",...},"format":"xml","revision":"...","data":"<i>..."}
```

`season`/`episode`/`format`/`data` 在**顶层**。

- 而 `verify_sync.py:83-93` 假定 `episode` 是嵌套 dict（feed 模式）：

```python
ep = obj.get("episode") or {}
...
or ep.get("season") != int(match[1]) ...
validate_feed({"bangumi_id": ..., "source": ..., "episodes": [ep]}, ...)
```

对 B 站 sidecar，`obj["episode"]` 是 int `1`，`ep.get(...)` 抛 `AttributeError`（不是 `ValueError`），验证步骤直接崩溃。

**已复现**（临时 git 仓库 + 真实 `verify_sync.py`）：

```
Traceback (most recent call last):
  File ".../verify_sync.py", line 89, in main
    or ep.get("season") != int(match[1])
AttributeError: 'int' object has no attribute 'get'
```

即：`sync_danmaku.py` 默认模式一旦产出第一个 `.danmaku.json`，`verify_sync` 必挂，工作流失败、不提交。当前仓库 `.danmaku.json` 数量为 **0**（也无 `automation/danmaku-state.json`），说明这条链尚未成功跑通；一旦跑通即触发。

修复建议：在 `verify_sync.py` 按 `source`/`format` 分支：
- feed 模式沿用现有 `episode` dict 校验；
- B 站模式校验顶层 `season/episode` 与路径匹配、`schema==1`、`work_id`、`source.cid/url/name/license`、`format=="xml"` 且 `ET.fromstring(obj["data"])` 可解析，并调用一个适配后的校验函数（或让 `validate_feed` 支持两种形状）。

### P0-2 `sync_cast.py` 完全未接入 workflow，且图片永远不会被提交

- `collaboration.yml` 全文无 `sync_cast.py`；`automation/README.md` 也无 cast 章节。`sync_cast.py` 已提交在 `6712f800e`（工作区干净）。
- 工作流没有 `pip install pillow`（仅 `setup-python`），而 `sync_cast._save_webp` 依赖 `PIL.Image`；本地 `python3` 也确认无 `PIL`。脚本在 `except Exception: pass` 中静默降级：把未经缩放/转码的原始字节（可能是 JPEG/PNG）直接写成 `.webp`，应用 `/api/img` 会按 `.webp` 返回 Content-Type，存在格式/体积问题。
- 更关键：`_save_webp`（`sync_cast.py:33-57`）在 **plan 阶段**调用 `dest.write_bytes(raw)` 直接落盘，图片路径**不加入 `writes`**；`plan_cast` 只把 `cast.json` 与 `cast-state.json` 放进 `writes`（`:113-114`、`:121-122`）。`main --apply --paths-file` 只写 `writes` 的 key（`:149-150`）。因此：
  - `cast/*.webp` 不会出现在 paths-file；
  - `git add --pathspec-from-file` 不会添加图片；
  - `verify_sync` 不知道这些文件；
  - 最终只提交引用 `cast/xxx.webp` 的 `cast.json`，仓库里没有图片 → 演员头像全部 404。
- 附带：`_save_webp` 直接写文件，绕过 `apply_writes` 的 `is_relative_to` / symlink 校验与原子替换；dry-run（无 `--apply`）也会联网下载并写盘。

修复建议：把图片字节也放进 `writes`（如 `writes["cast/{aid}.webp"]=raw`），统一走 `apply_writes`；仅 `--apply` 时写盘；工作流增加 `python -m pip install --disable-pip-version-check pillow==<pin>`；在 `verify_sync` 校验 `cast.json` schema、`image` 指向的 `cast/*.webp` 存在、文件头为 RIFF/WEBP（Pillow 缺失时显式失败而不是静默写假 `.webp`）。

### P0-3 若把 `sync_cast.py` 接入当前 sparse workflow，会全量重写/重下已有数据

`plan_cast` 判断是否已有作品用 `(root / cast_path).exists()`（`sync_cast.py:74-76`），`_save_webp` 判断已有图片用 `dest.exists()`（`:38`）。当前 sparse checkout 既不包含 `cast/` 也不包含 `动漫/**/cast.json`：
- 943 个已跟踪 `cast.json` 全部被判为缺失 → 每轮重写并可能覆盖人工整理的 cast.json；
- 3298 张已有 `cast/*.webp` 全部被判为缺失 → 重新下载（限 30 作品/轮，仍会持续产生重复写盘）；
- 若重写内容与 HEAD 相同，`git add` 不产生 staged 变更，但 paths-file 仍列出该路径 → `verify_sync` 的 `changed != expected` 直接报错；若内容不同，则会造成大量非预期 diff。

修复：`sparse-checkout` 增加 `/cast/` 与 `/动漫/**/cast.json`（如接入）；`plan_cast` 对已存在作品优先信任 `git ls-files` 索引（类似 `video_sources.episode_files`），不要只依赖工作区 `exists()`；或显式记录“仅在 git index 中不存在时才写”。

### P0-4 Bangumi 映射覆盖过低，cast/danmaku(feed) 的能力上限只有 259 部

- 1923 部作品中只有 **184 部** `tvshow.nfo` 带 `bangumiid`（`<bangumiid>` 或 `uniqueid type="bangumi"`）；`automation/bangumi-state.json` 只有 **271** 条 subject 映射。
- `sync_danmaku.subject_ids()`（`:72-94`）逻辑：`ids = state 映射 ∪ nfo bangumi id`，**仅当 `len(ids)==1` 才返回**。实测 1923 部中仅 **259 部**可解析出唯一 subject；没有任何作品当前有多个 subject（多季多 subject 未来会出现并被永久跳过）。
- `sync_cast.plan_cast` 以 `wid not in ids: continue` 过滤，所以新脚本最多只能覆盖 259 部；现有 **943** 份 `cast.json` 是历史数据提交（首次出现在 `950b5d14a`），无法由当前脚本复现或增量更新；剩余 1664 部无 bangumi 映射的作品永远不会被自动补 cast。
- 多季作品若在 state 中映射了多个 subject（如未来 `sync_bangumi` 支持后），`len(ids)>1` 会让 cast 与 feed 弹幕永久跳过，需要按 season 维度取 subject，而不是整部作品取唯一 ID。

修复建议：为历史作品补 `bangumiid`（或建立 `work_id → [subject_id per season]` 的映射）；`subject_ids` 改为返回“每季 subject 列表/主 subject”，cast 与 feed 弹幕按 season 消费；至少让 `sync_cast` 对已有 cast.json 的作品走增量/刷新逻辑而不是跳过整部。

### P1-1 分集剧照 `thumb` 缺 5345 集，且新集永远为空

- catalog 25767 集中 20422 有非空 `thumb`（全部指向存在的文件），**5345 集为空**。
- `sync_bangumi.source_episode()`（`:227-228`）和补集路径新建的 episode 恒为 `"thumb": ""`；没有任何脚本去填 `thumb`。
- 可用来源：
  - `tmdb_pages.jsonl` 有 35689 集、其中 29381 集带 `img`（尚未接入自动化）；
  - B 站 season API 的 episode `cover`（现有 `bili_matches.json` 的 `epmap.*.cover` 只有 51 部/112 集，且该文件无人更新，见 P1-3）。
- 新集路径（`sync_bangumi.py:486-489`）应先下载/落盘剧照并把相对路径写入 `ep["thumb"]`，否则缺口只增不减。

### P1-2 背景图 `fanart` 仅 7 / 1923，无任何自动生成步骤

- 仓库仅 7 个 `fanart.jpg`，全部为人工历史数据；`sync_bangumi` 只处理 `poster`（`:388-394`），不读写 `fanart.jpg`；app 侧 `has_fanart` 也只检查本地工作目录。
- `verify_sync` 不校验 `fanart.jpg` 是否存在/有效；sparse-checkout 也不包含它。
- 建议明确来源（TMDB backdrop / B 站横图），加入与 poster 同等的下载、签名校验、路径登记与 verify 校验；同时给 app 的 `has_fanart` 交付路径保持兼容。

### P1-3 `bili_matches.json` / `xiaoya_matches.json` 无写入方，数据已过期

- `bili_matches.json` 共 51 条，其中 **50 条的 work_id 仍在 catalog、1 条已失效**；仅 112 集有 cover。`grep` 确认没有任何 automation 脚本读写它；`xiaoya_matches.json` 同样无引用。
- 若产品依赖它作为来源/剧照索引，需要在新流程中刷新（或删除死文件避免误导）。

### P1-4 翻译覆盖不全、缓存未复用

- `translation_cache.json`（885 条英文→中文）没有被 `sync_bangumi.py` 或其他脚本读取；每次运行 `API.translations` 都从空字典开始，重复调用 AI。
- 只翻译**新增**作品标题/简介与新增集名/简介；已有作品不修补。实测：
  - 261 集 `name` 含假名、607 集 `plot` 含假名、28 部作品 `title` 含假名；
  - 3927 集 `plot` 为空、35 部作品 `plot` 为空；
  - genre 标签 5471 个中 347 个非中文（含 `Sci-Fi & Fantasy`、制作公司/年份等噪声，`sync_bangumi.py:384` 直接取 Bangumi tags，未翻译/未过滤）；
  - `sync_cast.py` 完全不翻译角色名/演员名：943 份 cast.json 共 19064 个角色条目，其中 **9927 个 role 含假名**、2027 个 actor name 含假名。
- 建议：启动时加载/结束时回写 `translation_cache.json`（并纳入 sparse/paths/verify）；增加存量回填任务（仅补空/假名文本，不覆盖人工译文）；对 genres 做白名单映射而非直取 tag；cast 角色名接入同一翻译器。

### P1-5 视频来源仍有大量缺口（自动但 backlog 大）

- 25649 个带 `.strm` 的剧集中 13314 个有 `.sources.json`；catalog 共 25767 集，当前缺来源 **15208 集、涉及 1136 部作品**。按默认 30 作品/轮、2 小时一次计，理论上至少 ~38 轮（约 3 天）才能扫完一轮，且失败会按 6 小时/7 天退避。
- `verify_sync` 对 `.sources.json` 的校验与 `candidate_from_item` 输出字段（`magnet`/`torrent_url`）一致，可用；但没有任何测试覆盖 `verify_sync` 对真实产物的校验。

### P1-6 `verify_sync.py` 的校验范围缺口

- 对 `cast.json`、`cast/*.webp`、`fanart.jpg`、`*-thumb.*`、`poster.*` 只做“是否被 staged + blob 哈希”检查，没有：
  - cast.json schema（`source`/`subject_id`/`actors[*].name,role,image`）；
  - image 引用存在性（`/api/img?path=cast%2Fxxx.webp` → 文件存在且为有效 WebP）；
  - 图片签名/尺寸（poster、cast、thumb、fanart）；
  - `thumb` 路径文件存在性；
  - `catalog` 新增 episode 的 `thumb` 必须是空串或指向存在的文件。
- `verify_sync` 也不校验 `bili_matches.json`、`translation_cache.json` 的文件格式。

### P2 其他

1. **`__pycache__/*.pyc` 被提交**：`git ls-files` 中存在 7 个 `automation/__pycache__/*.pyc`，每次本地/CI 运行可能产生噪声 diff。建议 `git rm --cached` 并加入 `.gitignore`（工作流已设 `PYTHONDONTWRITEBYTECODE: '1'`，但历史文件仍在）。
2. **dry-run 不跑 `verify_sync.py`**：手工演练无法暴露 P0-1 这类校验器不兼容问题；建议 dry-run 至少对计划写入的临时目录跑一遍结构校验（或单测覆盖）。
3. **测试未覆盖 cast/verify/端到端 paths**：新增 `test_sync_cast.py`（含 Pillow 缺失分支、图片入 writes、sparse/index 判断）、`verify_sync` 集成用例（B 站弹幕 + feed 弹幕两种 sidecar）。
4. **无 PR 阶段自动化测试**：`collaboration.yml` 只有 schedule/dispatch；meta 仓库改动在 PR 时不会跑 `unittest`，建议增加 `push`/`pull_request` 触发仅跑测试（不写盘）。
5. **弹幕许可提示**：README 已提示 B 站弹幕协议/Dandanplay 条款风险；自动抓取默认开启时建议在 NOTICE/README 明确来源与再分发限制（当前 B 站 sidecar 的 `license` 字段只写“哔哩哔哩弹幕网用户使用协议”）。

---

## 4. 修复优先级清单

1. **P0** 修复 `verify_sync.py` 对 B 站弹幕 sidecar 的结构校验（否则首次写入 B 站弹幕即失败）。加 `verify_sync` 集成测试。
2. **P0** 将 `sync_cast.py` 接入 `collaboration.yml`：
   - 安装 Pillow（pin 版本）；
   - `sync_cast` 把图片纳入 `writes` 与 `--paths-file`；
   - 将图片改为 `--apply` 时才写盘并走 `apply_writes` 安全/原子逻辑；
   - sparse-checkout 增加 `/cast/`、`/动漫/**/cast.json`；
   - 工作流追加 `cast-paths` 到 `metadata-paths`，并扩展 `verify_sync` 的 cast 校验。
3. **P0** 补 Bangumi 映射（历史作品 `bangumiid` / 每季 subject 映射），否则 cast 覆盖上限 259、feed 弹幕同样受限；`subject_ids` 支持多季多 subject。
4. **P1** 分集剧照 `thumb` 回填 + 新集实时填充（接 TMDB `img` 或 B 站 `cover`）；`fanart` 自动化；`bili_matches.json` 重新生成或清理。
5. **P1** 翻译缓存复用与存量回填；genres 映射；cast 角色名翻译。
6. **P1** `verify_sync` 扩充对 cast/图片/thumb/fanart 的语义校验；dry-run 预校验。
7. **P2** 清理已提交 `.pyc`、补 `test_sync_cast.py`、PR 触发单测、补充 README/NOTICE 说明。

---

## 5. 复现与证据摘要

- 单测：`python3 -m unittest discover -s automation -p 'test_*.py' -v` → `Ran 17 tests ... OK`。
- 关键数据统计（均基于当前 `catalog.json.gz` 与 `git ls-files`）：
  - works 1923、tvshow.nfo 1922、带 bangumiid 184、state subjects 271、`subject_ids` 可解析唯一 ID 259；
  - `.strm` 25649、`.sources.json` 13314、缺口 15208 集 / 1136 作品；
  - `.danmaku.json` 0，无 `automation/danmaku-state.json`；
  - cast.json 943、`cast/*.webp` 3298、cast 角色条目 19064（role 含假名 9927、actor 名含假名 2027）；
  - thumb 非空 20422、空 5345；fanart 7；poster 缺失 7；
  - `bili_matches.json` 51 条（1 条 work 已不存在）；`translation_cache.json` 885 条未被引用。
- P0-1 复现：在临时 git 仓库写入 `动漫/Test/Season 01/Test - S01E01.danmaku.json`（B 站顶层字段结构），执行 `git add --sparse --pathspec-from-file=paths --pathspec-file-nul` 后运行 `python automation/verify_sync.py --paths-file paths`，在第 89 行得到 `AttributeError: 'int' object has no attribute 'get'`，退出码 1。

报告路径：`/home/abc/.hermes/workspace/chaseanime/audit_action.md`
