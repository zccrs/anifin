# 元数据季评分审计报告

- 审计对象：`builtin_meta/catalog.json.gz`（2026-12-21，工作日 HEAD 阶段）、`builtin_meta/automation/`、`tools/`、`app/`、`web/src/`
- 样例作品：《青之箱》，work id `4b87476191de`
- 审计方式：只读检查，未修改任何既有文件
- 重要时间点：审计开始时 catalog 为元数据仓库 commit `6712f800e`（22:00），`seasons[]` 没有 `rating` 字段；审计过程中仓库又出现 `a489c3c85`（22:07，补季评分）与代码 `ac9b2e9`（1.2.10，按季展示）。本报告同时列出修复前、修复后两套数字。

---

## 1. 结论摘要

1. **直接原因**：修复前的 catalog 数据模型中，只有 `works[].rating`（整部作品一个评分）和 `episodes[].rating`（单集评分），**`seasons[]` 对象完全没有 `rating` 字段**（全库 1938 个季对象，0 个带评分）。前端详情页和季度卡片都直接用作品级 `w.rating` / `cur.rating`，所以《青之箱》不论切到第 1 季还是第 2 季，头部都显示 `★ 6.8`。
2. **根因不是“把整部评分抄给了两季”这一个动作，而是整条元数据链路没有“季级评分”概念**：
   - 源媒体库的 `tvshow.nfo` 只有一个整部 `<rating>6.8</rating>`，`Season 01/season.nfo`、`Season 02/season.nfo` 都没有 `<rating>`；
   - `tools/build_builtin_meta.py` 只把 `work.rating` 写进 `tvshow.nfo`，不写季级评分；
   - `app/library.py` 的 `season_meta()` 在修复前只组装 `season/title/overview/episodes/quarters`，没有 `rating`；
   - `web/src/App.tsx` 详情页用 `cur.rating`、卡片用 `w.rating`，与季号无关；
   - `builtin_meta/automation/sync_bangumi.py` 新建作品时取 Bangumi subject 的整部 score，已有作品不刷新评分；`app/tmdb.py` 的 `tmdb_detail()` 只取整部 `vote_average`，没有取季级评分。
3. **数据表现**：全库 1923 部作品、1938 个季对象、25767 集；多季合并作品 15 部 / 30 个季。修复前 30/30 个季都复用整部 `work.rating`，15/15 部多季作品的所有季显示完全相同；同时 191 部作品（9.9%）`work.rating` 为空；1374 个季没有任何有效的分集评分可作评分来源。
4. **《青之箱》的具体数据**：`work.rating = 6.8`；第 1 季 25 集、25 集有有效分集评分，均值 **7.29**；第 2 季 11 集、仅 10 集有有效评分（1 集为空），均值 **7.45**。整部 6.8 既不是两季各自的均值，也不是全集加权均值（7.34），说明 `work.rating` 来自外部整部评分，而非分集汇总。
5. **审计期间已落地的修复**（commit `a489c3c85` / `ac9b2e9`）：为 564 个季补了 `seasons[].rating`，规则为“该季所有 >0 的分集评分取均值保留 1 位”；前端改为 `detailMeta.rating || cur.rating`、`sqMeta.rating || w.rating`。**修复方向正确，但覆盖不完整且不可复现**（见 §5）。

---

## 2. 字段结构（修复前快照，commit `6712f800e`）

### 2.1 work 字段（1923 部全部具备）

`id / title / year / rating / plot / tmdb / imdb / episodes / library / groups / quality / genres / seasons / path / quarters`

- `rating`：字符串，如 `"6.8"`，空字符串表示缺失（191 部）。
- `seasons`：数组，元素只有 `season` 与 `episodes` 两个键（个别旧条目是 `eps`），**无 `rating`**。

### 2.2 season / episode 字段

- 季对象（1938 个）：`season` 1938、`episodes` 1937、`eps` 2；**`rating` 0 个**。
- 集对象（25767 集）：`ep / name / plot / aired / rating / thumb`；`rating` 来自分集 NFO（TMDB 或 Bangumi 分集评分），可为空字符串或 `"0"`（0 表示未评分）。

### 2.3 《青之箱》修复前实际内容

- `id`: `4b87476191de`，`title`: 青之箱，`year`: 2024，`rating`: `"6.8"`，`tmdb`: `207347`，`episodes`: 36，`quarters`: `["2024年-秋季番","2025年-冬季番"]`
- `seasons`:
  - S1：25 集，无 `rating`；分集评分 6.0–8.1，均值 7.29
  - S2：11 集，无 `rating`；10 集有评分（1 集为空），均值 7.45
- 源媒体库 NFO 佐证：`媒体库/动漫/2024年-秋季番/青之箱 (2024) {tmdb-207347}/tvshow.nfo` 中 `<rating>6.8</rating>`；两个 `season.nfo` 均无 rating 节点。

### 2.4 同 IP 条目的历史评分互相矛盾（补充证据）

`builtin_meta` 历史上曾同时存在多个《青之箱》条目，各自带不同“整部评分”：

| 条目 | 出现阶段 | rating | 说明 |
|---|---|---|---|
| `4b87476191de` 青之箱（2 季合并） | 一直存在 | 6.8 | 来自源 `tvshow.nfo` |
| `0871d87af240` 青之箱 第二季 | 至 `6712f800e`（22:00）被删除 | 6.3 | Bangumi 同步生成的独立季条目 |
| `cae394b9b02d` 青之箱（2026，仅 S2） | 旧 `app/data/catalog.json.gz` 快照 | 8.3 | 早期重复条目，后被清理 |

同一部作品出现 6.8 / 6.3 / 8.3 三个整部评分，且没有任何一个季级评分，说明“按季给分”在数据层并不存在；合并后只保留主条目 6.8，于是两季同显 6.8。

---

## 3. 多季作品统计

### 3.1 汇总（修复前 / 当前 HEAD）

| 指标 | 修复前（6712f800e） | 当前（a489c3c85） |
|---|---|---|
| catalog 作品数 | 1923 | 1923 |
| 季对象总数 | 1938 | 1938 |
| 带 `season.rating` 的季 | **0** | **564（29.1%）** |
| 缺 `season.rating` 的季 | 1938 | 1374 |
| 多季合并作品 | 15 | 15 |
| 多季作品季对象 | 30 | 30 |
| 多季作品中带季评分的季 | 0 | 16 |
| 多季作品整部评分缺失 | 0 | 0 |
| 全部季显示相同的多季作品 | **15 / 15** | **6 / 15（均为两季都无季评分、回退整部评分）** |
| 至少一季仍回退整部评分的多季作品 | 15 | 8 |
| `work.rating` 为空 | 191（9.9%） | 191（9.9%） |

### 3.2 15 部多季作品明细（当前值；括号内为季内有效分集评分数）

| id | 标题 | work.rating | 修复前各季显示 | 当前 season.rating |
|---|---|---|---|---|
| `133c5e3f9ae4` | 冰之城墙 | 7.3 | S1/S2 均 7.3 | S1 7.7（14/14），S2 8.3（12/12） |
| `4b87476191de` | **青之箱** | **6.8** | **S1/S2 均 6.8** | **S1 7.3（25/25），S2 7.5（10/11）** |
| `68ed3c9c843e` | 我独自升级 | 6.5 | S1/S2 均 6.5 | S1 8.2（12/12），S2 8.6（13/13） |
| `05e89e36db2f` | 金牌得主 | 8.21 | S1/S2 均 8.21 | S1 8.4（13/13），S2 8.6（9/9） |
| `3076cb840dd2` | 卡片战斗先导者 | 6.4 | S1/S2 均 6.4 | S1 空（0/13），S2 空（0/13） |
| `623ce6e1f60a` | 地狱模式～…成为无双～ | 6 | S1/S2 均 6 | S1 7.1（12/12），S2 7.0（12/13） |
| `2cb784059605` | 相反的你和我 | 7.7 | S1/S2 均 7.7 | S1 7.9（12/12），S2 8.3（13/13） |
| `aac0963ad382` | 花样少年少女 | 5.2 | S1/S2 均 5.2 | S1 5.8（12/12），S2 4.5（**仅 2/13**） |
| `b5f178046d82` | 蜻蛉高球 | 6.6 | S1/S2 均 6.6 | S1 6.2（13/13），S2 空（0/13） |
| `4a58a11bd3d4` | 转生贵族凭鉴定技能扭转人生 | 5.2 | S1/S2 均 5.2 | S1 空（0/12），S2 空（0/12） |
| `f695e7762a55` | 高尔夫物语 第一季 | 5.8 | S1/S2 均 5.8 | S1 空（0/12），S2 空（0/14） |
| `844e54f6d09e` | 文豪野犬 第四季 | 6.7 | S4/S5 均 6.7 | S4 空（0/13），S5 空（0/11） |
| `a592ed606727` | 物之古物奇谭 | 5.8 | S1/S2 均 5.8 | S1 6.9（12/12），S2 空（0/12） |
| `5691d42538c3` | 卡片战斗先导者 will+Dress 第二季 | 5.5 | S2/S3 均 5.5 | S2 空（0/12），S3 空（0/13） |
| `824938821c8a` | 间谍教室 | 5.2 | S1/S2 均 5.2 | S1 空（0/12），S2 空（0/12） |

> 当前仍有两季完全相同的 6 部：`3076cb840dd2`、`4a58a11bd3d4`、`f695e7762a55`、`844e54f6d09e`、`5691d42538c3`、`824938821c8a`；另 `b5f178046d82`、`a592ed606727` 有 1 季回退整部评分。

### 3.3 分集评分覆盖率（全库）

| 项 | 数量 | 占比 |
|---|---|---|
| 总集数 | 25767 | 100% |
| `episodes[].rating` 为空 | 14105 | 54.7% |
| `episodes[].rating == "0"` | 5492 | 21.3% |
| **有效正分（>0）** | **6170** | **23.9%** |

- 1132 个季没有任何分集评分；另有 242 个季只有 `"0"` 分集评分。
- 因此全库只有 796 部作品能拿“分集均值”和整部评分对照，其中仅 **12 部**（1.5%）两者四舍五入到 1 位后一致 → `work.rating` 基本不是由分集评分算出来的。

---

## 4. 根因定位（代码链路）

| 环节 | 文件 / 位置 | 问题 |
|---|---|---|
| 源元数据 | 媒体库 `tvshow.nfo`、`season.nfo` | 只有整部 `<rating>`；`season.nfo` 无 rating；分集 NFO 才有逐集 `<rating>` |
| 目录导出 | `tools/export_catalog.py`（`"rating": w.get("rating")`） | 只搬作品级评分；seasons 只保留 `season` + `eps`，没有评分位 |
| 内置 NFO 生成 | `tools/build_builtin_meta.py` `nfo_common()` | 只写 `tvshow.nfo` 一个 `<rating>`，不生成季级评分 |
| 应用读取 | `app/library.py` `_scan_work()` 读 `tvshow.nfo`；`season_meta()` 修复前无 `rating` | 整部一个数；`season_meta` 只带季元信息 |
| 前端展示 | `web/src/App.tsx` 详情头部 / 季度卡片 | 修复前 `cur.rating` / `w.rating`，与 `detailSn`、`sqMeta` 无关，切季不换分 |
| Bangumi 同步 | `builtin_meta/automation/sync_bangumi.py` | 新作品 `rating = subject.rating.score`（整部）；已有作品不刷新 rating；`show_nfo()` 只写整部 rating；新同步出的季不会生成 `season.rating` |
| TMDB | `app/tmdb.py` `tmdb_detail()`；`tools/tmdb_fill.py`；`app/meta_auto.py` | 只取整部 `vote_average`；分集评分来自网页抓取（如 `episode_rating_*` 百分比转 10 分制），无季级 `vote_average` |
| 多季合并 | 数据提交（`9a5ef2f6a`、`6712f800e` 等） | 合并只保留主条目 `work.rating`；被删的独立季条目曾各自带不同整部评分 |
| 清洗/去重 | `tools/dedupe_builtin_meta.py`、`tools/enrich_builtin.py` | 均不触碰评分与季级字段 |

**一句话根因**：catalog 的 schema 只有“整部评分 + 单集评分”，没有“季评分”；整部评分来自源 NFO 的一个数字并在合并时整体继承，前端又按整部评分渲染，因此所有季天然同分。

---

## 5. 审计期间已出现的修复及遗留问题

### 5.1 已发生的修改（仅记录，本审计未执行）

- 元数据仓库 `a489c3c85` `data: 多季作品补充每季评分（按分集评分均值）`：`catalog.json.gz` 新增 564 个 `seasons[].rating`。抽样验证 564/564 全部等于“该季 >0 分集评分的算术平均，四舍五入 1 位”（0 处不符），例如青之箱 S1 7.3、S2 7.5。
- 代码仓库 `ac9b2e9`（1.2.10）`feat: 季度评分按季展示`：`app/library.py` 的 `season_meta()` 增加 `"rating": obj.get("rating") or ""`；`web/src/App.tsx` 详情头部用 `detailMeta.rating || cur.rating`，季度卡片用 `sqMeta.rating || w.rating`，并重新构建了 `app/static_web`。

### 5.2 仍存在的缺口（按严重度）

1. **覆盖不足**：564/1938 季（29.1%）有季评分；1374 个季仍无（1132 个无分集评分、242 个只有 0 分），其中 8 部多季作品的 14 个季仍回退整部评分，6 部多季作品依旧两季同分。`青之箱` 属于已覆盖的幸运样例，其他多季作品不稳定。
2. **修复不可复现**：`a489c3c85` 只改了 `catalog.json.gz`，仓库里**没有生成季评分的脚本**（`grep season_rating` 在 `tools/`、`automation/` 均无命中），也没有单元测试；下次重构 catalog 或新增季时会丢失/缺项。`sync_bangumi.py` 新建作品/季时仍不写 `season.rating`。
3. **整部评分仍是旧值且口径不同**：`青之箱 work.rating` 仍为 6.8，而季评分为 7.3/7.5，整部比两季都低 0.5 以上；`我独自升级` 6.5 vs 8.2/8.6；`金牌得主` 8.21 是 Bangumi 三位小数。修复后 UI 在有季评分时显示季分、无季评分时回退整部分，**同一部作品内会出现口径混用**。
4. **低样本季评分失真**：564 个季评分中，57 个只来自 ≤2 集有效评分（42 个仅 1 集），12 个 <4.0、25 个 >9.5（含 22 个 10.0）。典型：`航海王` work 8.3 / S1 10.0（仅 1 集有效）、`明治击剑－1874－` S1 4.0（仅 1 集）、`绽放的阿尔斯诺特利亚` 1.0（仅 1 集）、`花样少年少女` S2 4.5（2/13 集）。由极少数集数均值当整季评分，比原问题更容易误导。
5. **排序/筛选仍用整部评分**：`web/src/App.tsx` 的 rating 排序（约 629–630 行）和 `app/main.py` 的 `min_rating` 过滤（约 340 行）仍比较 `w.rating`，与页面展示的季评分不一致（可能展示 8.6 却按 6.5 排序/被过滤）。
6. **NFO / 内置树未同步**：`builtin_meta/动漫/.../Season 01/season.nfo` 和 `tvshow.nfo` 没有季评分；`tools/build_builtin_meta.py` 未更新。媒体服务器扫描/其它读取 NFO 的入口仍只有整部评分。
7. **备用/旧 catalog 仍是旧结构**：`app/data/catalog.json.gz`（1764 部，`app/library.py` 的最终回退）仍是修复前结构（seasons 只有 `season`+`eps`），且含已删除的重复条目（如 `cae394b9b02d` 青之箱 8.3）；若命中回退会复现旧问题，且比内置目录少 159 部。
8. **评分来源本身缺权威季级数据**：当前季评分是“分集评分均值”推算，不是 TMDB/Bangumi 的官方季评分；`app/tmdb.py` 未请求 `seasons[].vote_average`，`tmdb_pages.jsonl` 也只缓存了分集。整部 6.8 的陈旧值同样没有任何自动刷新入口（`sync_bangumi` 不刷新已有 `work.rating`）。

---

## 6. 修复建议

**P0（数据正确性/可复现）**

1. 把“季评分生成”固化为仓库脚本（如 `tools/fill_season_ratings.py`）：
   - 输入 catalog，按 `season` 产出 `seasons[].rating`；规则写入 README/单测；
   - 同时接入 `builtin_meta/automation/sync_bangumi.py` 的写入路径（新建作品/新增季时自动计算，或每次 sync 末尾重算受影响作品）；
   - 加回归测试：`4b87476191de` 断言 S1=7.3、S2=7.5；多季同分数量上限；缺分集评分季不写 rating。
2. 定义评分口径并统一：
   - `work.rating` 明确为“整部/系列评分”，展示时标注“整部”，并定期用权威源（TMDB `vote_average` / Bangumi subject score）刷新（如青之箱应为 TMDB 8.3 或 Bangumi 7.x，而不是陈旧 6.8）；
   - `seasons[].rating` 优先用 TMDB `GET /tv/{id}/season/{n}` 或 TMDB TV detail 的 `seasons[].vote_average` / Bangumi 对应季条目 score；仅当拿不到权威分且该季有效分集覆盖率达到阈值（建议 ≥60%，且 ≥5 集）时才用分集均值兜底，否则留空并显示“暂无季评分”。
3. 处理缺口：对 §3.2 的 8 部多季作品（尤其两季均无评分的 6 部）补季评分源；补完后把 `seasons[].rating` 覆盖率作为验收指标（建议多季作品 100%，全库 ≥90%，当前 29.1%）。

**P1（展示一致性）**

4. 排序与筛选改用“当前展示分”：`rating` 排序按 `sqMeta/detailMeta` 或 `season.rating || work.rating`；后端的 `min_rating` 过滤对多季作品按“任一季满足/整部评分”明确规则，并保持与前端一致。
5. 回退策略显式化：季评分缺失时，若同一作品各季均缺，则整部评分在 UI 上标注“整部”，避免用户再次把整部分当成季分；若仅一季缺失，不要用整部分数伪装成该季分（可显示“暂无”）。
6. 同步 NFO/内置树：`build_builtin_meta.py` 为 `season.nfo` 写入季评分（或至少在 catalog/static 中保留），保证媒体服务器与应用内一致。

**P2（清理与防回归）**

7. 删除或重建 `app/data/catalog.json.gz` 旧快照（1764 部、含已删重复条目），避免 `_catalog_file()` 回退时读到旧结构；或让回退也走同一套季评分生成。
8. 给 `season_meta()` 的 `rating` 字段补单测与 API 测试；在 `automation/README.md` 增加“季评分”维护说明，避免下次由人工改 `catalog.json.gz` 造成不可追溯。
9. 监控指标：`season.rating` 覆盖率、多季作品同分数量、低样本季评分数量（≤2 集）、`work.rating` 与服务端权威分偏差 >0.5 的作品数。

---

## 7. 引用文件与提交

- 数据：`builtin_meta/catalog.json.gz`（当前 HEAD `a489c3c85`）；修复前快照 `6712f800e:catalog.json.gz`
- 源元数据：`/lzcapp/document/小龙猫放文件/媒体库/动漫/2024年-秋季番/青之箱 (2024) {tmdb-207347}/tvshow.nfo`、`Season 01/season.nfo`、`Season 02/season.nfo`
- 代码：`tools/export_catalog.py`、`tools/build_builtin_meta.py`、`tools/enrich_episodes.py`、`tools/tmdb_fill.py`、`app/library.py`（`season_meta` / `_scan_work`）、`app/main.py`、`app/tmdb.py`、`app/meta_auto.py`、`web/src/App.tsx`、`builtin_meta/automation/sync_bangumi.py`
- 元数据提交：`a489c3c85`（补季评分）、`6712f800e`（删青之箱第二季重复条目）、`9a5ef2f6a`（合并冰之城墙）

## 8. 复现命令（只读）

```bash
cd /home/abc/.hermes/workspace/chaseanime
python3 - <<'EOF'
import gzip, json
d = json.load(gzip.open('builtin_meta/catalog.json.gz', 'rt', encoding='utf-8'))
ws = d['works']
multi = [w for w in ws if len(w.get('seasons') or []) > 1]
print('works', len(ws), 'multi', len(multi),
      'seasons_with_rating', sum(1 for w in ws for s in w.get('seasons') or [] if s.get('rating')))
for w in multi:
    if w['id'] == '4b87476191de':
        print(w['title'], w['rating'], [(s.get('season'), s.get('rating')) for s in w['seasons']])
EOF
```
