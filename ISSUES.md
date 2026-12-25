# Anifin 未解决事项（2026-12-22 清理）

> 元数据仓库：https://github.com/zccrs/anifin-meta
> 代码仓库：https://github.com/zccrs/anifin

## 已关闭（用户已真机验证通过，不再列为待办）

以下问题都是上周记录的历史项，已由用户真机验证通过，**不要再写进进展汇报或待办清单**：

- 内嵌媒体服务 12.4 初始安装无用户、用户列表空、点图标 `autologin` 401
- 设置页输入框聚焦后被抢走焦点
- 夸克挂载成功后存储页点目录报错
- 哔哩哔哩登录后仍显示「B 站扫码登录」
- 115 挂载向导登录端下拉框被对话框遮挡

## 当前仍需推进的实际事项（2026-12-25 第七十轮核实，口径 `tools/audit_meta_gaps.py` + `tools/audit_cross_work_episode_copy.py`）

- `untranslated` 标记：第七十轮已把 CI 新并入的 18 个字段（13 集日文剧集名 + 3 集日文简介 + 1 部作品标题/简介）全部补翻，复跑 `translate_untranslated.py --root builtin_meta` 输出 `no untranslated markers`
- 数据补齐缺口（catalog 1,930 部 / 25,775 集）：分集 `rating` 缺 12,817 集 / 988 部、`plot` 缺 8,389 集 / 583 部、`thumb` 缺 4,571 集 / 384 部、`aired` 缺 4,032 集 / 335 部、`name` 占位 5,052 集 / 456 部；作品级 `rating` 缺 169、`plot` 缺 33、`tmdb` 缺 579、`imdb` 缺 828、`cast` 缺 475、`fanart` 缺 602、`poster` 缺 6（6 部均无 TMDB id 的 2026/2027 未播条目）
- 上述缺口已逐项复核可用来源（TMDB 评分/简介/剧照/背图/别名、Bangumi、AniList 排期、media-index、本地 NFO 反向核对）：除 imdb 别名通道第六十四轮补 37 部、AniList `airingSchedule` 第六十六轮补 48 集 `aired` 外均无新候选（TMDB 分集评分新番 vote_count 普遍 <5；AniList cast 余 88 部有映射但角色日文声优全为空（国产 2D）；TMDB 背图标题/年份守卫 0 候选；NFO→catalog 反向仅 9 集有 `<plot>` 且作品级简介已有同文）
- 视频来源覆盖：`.sources.json` 14,503 个（由 15 分钟视频来源补齐进程持续写，本轮未提交该目录改动）
- 跨作品分集重复（第七十轮新增审计 `tools/audit_cross_work_episode_copy.py`，第七十一轮已修 11 部 / 125 集（`tools/fix_cross_work_episode_copy.py`），复跑实测剩 **43 对 / 514 集**，其中 29 对整季复制）：同一系列两个条目的「剧集名+播出日期」完全相同，如 胆大党 第一/二季（12/12）、鸭乃桥论的禁忌推理 第一/二季（13/13）、光阴之外 ↔ 光阴之外2（26/26）、牧神记 ↔ 牧神记3（26/26）、百炼飞升录 ↔ 百炼飞升录二季（40）、独步万古 第一/二季（40）、租借女友 第二/三季（12）、异修罗 第一/二季（12）。TMDB 复核（胆大党 `season 1` 实为 24 集合并季、鸭乃桥论为 26 集）证实是拆分季时两个条目都填成了同一段（后半段），第一季自己的前半段集号/日期丢失；修复需按合并季偏移重新切分两侧分集（会动集号/NFO/strm），待处理；已修的 11 部里 10 部是 TMDB 合并季按年份切分、1 部（兵主奇魂 下）同源
- 播出日期可疑集：`sync_episode_nfo_plots` 实测 `skipped_year`=44（`copy` 0 + `outlier` 44，全是「晚于作品年份」的续季日期，未核实）；第六十八轮已把 1,135 集「比作品年份早 1 年以上」的串季日期从 catalog 清掉（`provenance/suspicious_aired_cleared.json`，可 `--restore` 还原），并以 `backfill_aired_media_index` 补回 350 集正确日期；第六十九轮用来源整季对齐修好 31 集错序/照抄日期（`provenance/aired_out_of_order_fixes.json`，可 `--restore`）
- 残留日期倒挂 88 集 / 9 部（第六十九轮实测）：其中 37 集 / 6 部（疾风劲射 6、如果历史是一群喵 第八季 8、我是学校唯一的人类 8、胶囊计划 7、关于养猫我一直是新手 7、非人哉 第二季 第二部分 1）与 TMDB / AniList 逐集完全一致 = 上游自身档期（一天多集），不是错值，不动；另 51 集 / 3 部（绝世战魂 第二季 40、坂本日常 第二季 10、更多 1）无任何来源可对齐（无 tmdb、media-index 无条目），只能在拿到来源后再修
- 外部项目后续集成：media-index 剧照/简介回填、Fribb 集数偏移在更多链路使用；插件体系暂不做

## 本轮核实数据（2026-12-23）

- Bangumi 映射：1,228 / 1,923 部作品有 subject（本轮新增 270 部；工具 `tools/validate_bangumi_mapping.py`，需同时满足季号唯一、年份 ±1、标题相似、集数不矛盾，默认 dry-run）
- 配音演员 cast.json：1,167 / 1,923 部（本轮 +97 部 / 1,800 条演员，其中 1,651 条带头像且图片文件全部存在；`builtin_meta/automation/sync_cast.py --limit 240 --apply`）。映射（1,228 部有 subject）内 898 部已有 cast，余 282 部 Bangumi 角色列表为空（cast-state 记录 cast_count=0）
- 分集简介为空：9,017 集 / 662 部作品（占位文案已清空，按用户口径不硬补无源条目）
- 分集剧照缺失：4,918 集；分集 NFO 缺 `<aired>`：4,048 集（其中 1,941 集为年份可疑跳过）
- 分集 NFO `<aired>`：本轮再补 26 集（3 部作品）→ NFO 带 `<aired>` 19,777 集；catalog 有日期而 NFO 仍缺 1,915 集（全部为可疑日期跳过）；catalog 本身无日期（无源）4,048 集
- 单测：主仓 408 项通过（skipped 2），`builtin_meta/automation` 99 项通过
- 视频来源 `.sources.json`：12,476 个文件（共 25,798 集，48.4%；按去重后的真实路径统计，旧数 18,616 含 701 个跨季软链的重复计数）；弹幕 `.danmaku.json`：72 集；fanart：7 部；poster：1,919 个

## 2026-12-23 第四轮：builtin_meta 远端分叉合并（已推送）

- 合并前：本地 ahead 18 / behind 2（远端 2 个 github-actions「data: sync Bangumi metadata」提交，含 206 个新增 cast.json / cast/*.webp / *.danmaku.json / *.sources.json 与 catalog 增量）。
- 冲突 71 个（60 个 add/add `.sources.json`、7 个 add/add `cast.json`、3 个 automation 状态、`catalog.json.gz`）。
- 解决口径：`.sources.json` 按 (source, release_title, infohash/magnet/torrent_url) 并集、本地顺序优先；`cast.json` 按 (name, role) 并集、头像取非空一侧；automation 状态按 key 并集、同 key 取 `last_attempt` 更新者；catalog 保留本地（占位简介清理/剧照）并补入 CI 新增 4 部作品与 48 集。
- 合并结果：`builtin_meta` 1,927 部 / 25,798 集；已推送 `3f82d940c..8e531e98d`（远端 SHA 已核对一致）。

## 2026-12-23 第五轮：Bangumi 映射候选口径修正

- 复跑 `tools/validate_bangumi_mapping.py --root builtin_meta`：候选 143 → 接受 6，但 6 个 subject 全部已被兄弟作品占用（如「两不疑 第二季 下部」的 358689 已归「两不疑 第二季」），`apply()` 实际写入 0 条 —— 属「接受但写不进」的幽灵结果。
- 修正：`candidates()` 改为跳过 state / tvshow.nfo 里已被占用的 subject（新增 `_claimed()`），并补单测 `test_candidates_skip_subject_claimed_by_sibling_work`；修完复跑「候选 126，接受 0，跳过 126」。
- 结论：当前启发式（季号唯一 + 年份 ±1 + 标题相似 + 集数不矛盾）已无可用新映射；`builtin_meta/.bgm-cache/` 加入 .gitignore。
- 本轮只读核实：`backfill_episode_thumbs.py` 本地候选 0（缺的 4,948 集本地无素材，TMDB 无 key 不可取）；`sync_episode_nfo_plots.py` 待同步 0、年份可疑跳过 1,915；配音演员缺头像 464 条中仅 5 条能用同名演员头像补齐（未做）；`tmdb_ids.json` 有 37 条指向已删除作品。

## 2026-12-23 第六轮：来源采集补原名别名 + 新一批 `.sources.json`

- 开工核实：主仓与 `builtin_meta` 均干净；主仓 `1f948a0`、`builtin_meta` `4d18e25cb`；主仓单测 409 通过（skipped 2），`builtin_meta/automation` 99 通过。
- 定位缺口：538 部待重试作品里 528 部的 `tvshow.nfo` originaltitle 只有中文名，而分集 NFO/strm 文件名保留了原名（如 `Code Geass  Dakkan no Rozé - S01E01.nfo`）→ 站点按原名索引，中文名搜不到。
- 代码改动（`automation/video_sources.py`）：新增 `_filename_aliases()` 从分集文件名提取原名并入搜索别名；`collect_work()` 中站点连接失败（非 `HTTPError`）后跳出别名循环，不再对每个别名重复等超时；顺带修掉 `aliases_for()` 内 `root` 变量被覆盖。新增 2 个单测，README 同步。
- A/B 对照（同一 20 部随机 due 作品）：旧别名 0 集 → 新别名 12 集（超技舞台 11 集、缘结甘神家 1 集，均来自 nyaa 的罗马字原名命中）。
- 批次结果：扫描 70 部作品（30 + 40），命中 20 部，写入 **142 个 `.sources.json` / 569 条候选**；已推送 `builtin_meta` `50c373e79`（代码）+ `f2dc70c5b`（数据）、主仓 `d89584f`（子模块指针），远端 SHA 已核对。
- 现状：`.sources.json` 12,693 / 25,798 集（49.2%）；状态表 1,016 部，其中 479 部到期待重试、涉及 6,817 集。
- 环境事实：`acg.rip` 直连 URLError（http 307→https 连不上，acgrip.com 同样 000），是每部作品白等超时的根源；mikan/dmhy/nyaa 可直连。
- 另：工作区有 63 个 10:17 出现的 `.sources.json` 属其他进程产出，未提交、未改动。

## 2026-12-23 第七轮：tmdb_ids.json 失效缓存清理

- 开工核实：主仓 `0f1f924`、`builtin_meta` `f2dc70c5b`，两边都与 origin 同步；主仓单测 409 通过（skipped 2），`builtin_meta/automation` 101 通过。工作区另有 `0a9cf836cf87`（视频来源补齐，每 15 分钟）在 11:01 写入的 272 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口定位：`tmdb_ids.json` 有 37 条 stale（key 在 catalog 里已不存在），被 `tools/scan_missing_works.py` 当成 MISSING_TMDB 报出，混进真实缺片清单。
- 分类（`tools/cleanup_tmdb_ids.py`，默认 dry-run）：24 条 duplicate（TMDB id 已被某个现存作品占用，只是旧 work_id 的残留副本）+ 2 条 dirty（连 title 都没有）+ 11 条 backlog（TMDB id 无人占用、有 title，疑似 catalog 未收录作品，保留）。
- 执行 `--apply`：`tmdb_ids.json` 1,767 → 1,741（删 26 条，diff 仅 235 行删除，保持原 2 空格缩进与键序）。回读 `scan_missing_works.py`：`stale_tmdb` 37 → 11，`dead_state` 0、`missing_dirs` 0。
- 不做自动改键（remap）：3 条「同名且现存作品 tmdb 为空」的候选（YouTu喵 285418 / 影之诗F 98823 / 拳愿阿修罗 Season2 90660）实测不可信——TMDB 285418 页是「Youth (TV Series 2026)」与 YouTu喵(2023) 不符；另一条 stale「测不准的阿波连同学 第二季」带的 130237 本来就是第一季作品的 id。工具只列 `remap?` 供人工核实。核实途中 TMDB 网页被 Cloudflare 403 限流，无法批量验。
- 新增 `tests/test_cleanup_tmdb_ids.py`（3 项：分类、只删 duplicate/dirty、非 dict 行归 dirty）。单测：主仓 412 通过（skipped 2），`builtin_meta/automation` 101 通过。
- 本轮只读核实（未改数据）：`cast.json` 1,167 部（`find` 不跟软链；glob 会因 701 个跨季软链重复计数成 1,550）；演员 30,959 条里 794 条无头像、图片链接断链 0，同名可补仅 3 个名字 / 6 条（同名≠同人，未做）；fanart 7 部；无 poster 8 部（均为 2026/2027 未播）；只有 1 部用 `movie.nfo`（超辉夜姬！2026，无 Season 目录但 catalog 记 1 集）。


## 2026-12-23 第八轮：TMDB 配音演员 cast 补齐（113 部）

- 开工核实：主仓 `c5a47c4` 干净、`builtin_meta` `1a098ba35`；主仓单测 412 通过（skipped 2），`builtin_meta/automation` 101 通过。
- 修正上一轮误判：TMDB API key 已配置在线上 Anifin `/data/config.json` 的 `tmdb.api_key`（32 位），不是「无 key」。本轮未把 key 写入日志、元数据或提交（已回读校验 0 命中）。
- 缺口与产出：1,927 部作品中 760 部没有 `cast.json`，其中 179 部有 `tmdb` id；对这 179 部调用 TMDB `aggregate_credits`（tv→movie 兜底），113 部有配音演员 → 写入 113 个 `cast.json`（`source=tmdb`）共 790 位演员，694 位带头像（96 位 TMDB 本身无头像）；新增 `cast/<person_id>-tmdb.webp` 502 张（最长边 ≤240，WebP；首轮 487 + 重试补 15），回读 `image` 引用 0 缺失。
- 代码：`tools/backfill_cast_tmdb.py`（默认 dry-run，`--apply`；key 按 `TMDB_API_KEY` → `--config`/`ANIFIN_CONFIG`/`/data/config.json` 的 `tmdb.api_key` 解析；去 `(voice)` 后缀、按 (name, role) 去重、最多 30 位），`tests/test_backfill_cast_tmdb.py` 9 项；元数据 `REUSE.toml`/`NOTICE.md` 补充 TMDB 条款，新增 `provenance/tmdb_cast.json`。
- 元数据提交：`fbb56e5bf`（113 个 cast.json + 502 张头像 + 说明文件）。当前 cast 覆盖 1,167 → **1,280 / 1,927 部**（真实路径去重）。
- 同轮只读核实（未改数据）：TMDB 对分集补齐帮助很小 —— 217 部有 tmdb 且缺分集字段的作品最多只能补 44 集剧照、5 集中文简介、0 个播出日期；1,915 条年份可疑 `<aired>` 只涉及 6 部有 tmdb id 的作品，仅 39 集 TMDB 有 air_date。
- 测试：主仓 421 通过（skipped 2），`builtin_meta/automation` 101 通过。工作区仍有其他进程（15 分钟视频来源补齐）写入的 482 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。

## 2026-12-23 第九轮：media-index 横幅补齐 fanart（785 部）

- 开工核实：主仓 `bb7681f` 干净、`builtin_meta` `94d9dffd0`；主仓单测 421 通过（skipped 2），`builtin_meta/automation` 102 通过。
- 缺口：`builtin_meta` 1,927 部作品中仅 7 部有 `fanart.jpg`；`/home/abc/.hermes/workspace/datasets/media-index/data`（含 21,071 条 id 映射与全部 AniList 条目 `images.banner`）可用。
- 严格匹配口径：只处理单季作品；候选别名（romaji/english/native/bangumi name_cn/name/search_names，含去季号形式）规范化后与作品标题全等；候选 `season_year` == 作品 `year`；候选 `episodes` == 分季集数；多个候选同时命中视为歧义跳过；已有 `fanart.jpg` 不覆盖；下载内容必须为 JPEG 头。
- 产出：`tools/backfill_fanart.py`（默认 dry-run，`--apply --limit N --workers N`），`tests/test_backfill_fanart.py` 9 项。实测匹配 785 部，分两批（40 + 745）下载写入 785 张 fanart.jpg，共 127,916,911 字节，失败 0；写入后全量校验 785 张均为有效 JPEG。
- 提交：`builtin_meta` `1426b46e5`（仅 785 个 fanart.jpg）；主仓本轮工具/测试/文档与子模块指针见本轮提交。
- 同轮只读核实（未改数据）：`tools/sync_episode_nfo_plots.py` 待同步 0、年份可疑跳过 1,915（early 1,821 / copy 12 / outlier 82）；`tools/scan_missing_works.py` stale_tmdb 11、dead_state 0、missing_dirs 0、online_missing 0；工作区有 15 分钟视频来源补齐进程写入的 525 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 测试：主仓 430 通过（skipped 2），`builtin_meta/automation` 102 通过。

## 2026-12-23 第十轮：TMDB backdrop 补齐 fanart（279 部）

- 开工核实：主仓 `ce73d41` 干净、`builtin_meta` `1426b46e5`；主仓单测 430 通过（skipped 2），`builtin_meta/automation` 102 通过。工作区另有 15 分钟视频来源补齐进程写入的 583+ 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：1,927 部作品中 1,135 部没有 `fanart.jpg`，其中 339 部带 `tmdb` id。新增 `tools/backfill_fanart_tmdb.py`（默认 dry-run）：`/tv/{id}` 404 回退 `/movie/{id}`，只接受标题规范化后（或去季号后）与作品标题完全一致且年份差 ≤1 的条目，下载 TMDB `backdrop_path` 的 `original` 图、校验 JPEG 头后原子写入，不覆盖已有 `fanart.jpg`。
- 实测：339 部候选中 24 部 TMDB 无 `backdrop_path`、36 部标题不一致（含外传/日剧版/同名异作，宁缺毋滥跳过）、279 部命中；分两批写入 279 张 `fanart.jpg`，共 164,538,602 字节，失败 0（首轮 7 个瞬时请求错误第二批重试全部成功）；全量回读 1,071 张 `fanart.jpg` JPEG 魔数全部有效。
- 覆盖：fanart 792 → **1,071 / 1,927（55.6%）**；剩余 856 部无 fanart（其中 60 部有 tmdb 但无 backdrop 或标题不匹配，796 部无 tmdb）。
- 配套：新增 `provenance/tmdb_fanart.json`（279 条 path/tmdb/backdrop 记录）；`NOTICE.md`/`REUSE.toml` 补充 `**/fanart.jpg` 的 AniList/TMDB 条款；新增 `tests/test_backfill_fanart_tmdb.py` 12 项。
- 测试：主仓 442 通过（skipped 2），`builtin_meta/automation` 102 通过。


## 2026-12-23 第十一轮：用 bangumi-tmdb 映射补齐 TMDB id（235 部）+ cast/fanart

- 开工核实：主仓 `112499d` 干净（仅子模块指针），`builtin_meta` `c4a6740d7`；主仓单测 442 通过（skipped 2），`builtin_meta/automation` 102 通过。工作区另有 15 分钟视频来源补齐进程写入的 703 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 1,927 部里 1,070 部没有 `tmdb` id（其中 448 部已有 Bangumi subject）。`builtin_meta/bangumi_tmdb.json`（20,416 条 subject→TMDB 映射）里有 361 部作品可映射到唯一 (tv/movie, id)。
- 新增 `tools/backfill_tmdb_from_bangumi.py`（默认 dry-run）：候选须「catalog 无 tmdb + subject 唯一映射同一个 (type,id)」；再用 TMDB 详情逐条复核——标题规范化相似度 ≥0.85（对中文名/原文名）、年份差 ≤1（tv 用目标季 air_date，缺则 first_air_date）、目标季存在、集数不矛盾。通过才写 `catalog.json.gz` 的 `tmdb`、`tmdb_ids.json`、作品 NFO 的 `<tmdbid>`+`<uniqueid type="tmdb">`；`--sync-nfo` 另给已有 tmdb 但 NFO 缺标记的作品补写。
- 实测：候选 361，接受 **235**，拒绝 126（标题不符 79、集数不符 35、年份不符 11、缺目标季 1），请求错误 0。catalog 有 tmdb 的作品 857 → **1,092 / 1,927**。`--sync-nfo` 顺带补齐 3 部（无职转生 第二季/第2部分/第三季，catalog 有 tmdb 但 NFO 未写）。
- 联动补齐：`tools/backfill_cast_tmdb.py --apply` 为 52 部新 tmdb 作品写入 `cast.json`（541 位演员、新增头像 280 张）；`tools/backfill_fanart_tmdb.py --apply` 为 64 部写入 `fanart.jpg`（37,158,148 字节，provenance 记录 343 条）。回读：cast.json 1,280 → **1,332** 部（`image` 引用 0 缺失）；fanart 1,071 → **1,135** 部；NFO tmdb 标记 0 缺失。
- 单测：新增 `tests/test_backfill_tmdb_from_bangumi.py` 10 项（候选去重/多目标跳过、标题/年份/集数/缺季拒绝、电影、NFO 写入与幂等、已有 tmdb 不覆盖）；主仓 452 通过（skipped 2），`builtin_meta/automation` 102 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key` 读取，回读确认未写入任何改动文件。
- 剩余：126 部候选映射被严格校验拒绝（多为中文译名差异，如韩文原名/译名不同，或分季集数与 TMDB 不一致）；catalog 仍有 835 部无 tmdb（其中 390 部有 subject 但 bangumi_tmdb 无映射或校验未过，445 部无 subject）。


## 2026-12-23 第十二轮：TMDB 分集剧照补齐 84 集（22 部）

- 开工核实：主仓 `4ebf097`、`builtin_meta` `182ea48c3`；主仓单测 452 通过（skipped 2），`builtin_meta/automation` 102 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 25,798 集中 4,948 集缺 `thumb`（436 部）；其中 134 部已有 `tmdb` id，涉及 1,888 集。
- 新增 `tools/backfill_episode_thumbs_tmdb.py`（默认 dry-run）：取 TMDB 剧集详情与分季分集，按 `aired`↔`air_date` 日期吻合选出对应的 TMDB 季（分季拆播/第 N 季不会硬套季号，如「狂王」catalog S1 对应 TMDB S2、「无职转生 第三季」对应 S3），同一日期多集同放且集数相等时按集号对应；无任何日期佐证的季直接跳过。剧照取 `still_path` 的 w1280，转 WebP（宽 ≤1280、quality 78），写 `<分集 NFO 主干>-thumb.webp`，回填 catalog 的 `thumb`，已有 thumb 不覆盖。TMDB `404`（电影/无 TV 条目）视为无分集剧照跳过。
- 实测：dry-run 待补 84 集 / 22 部（`--workers 4`，无请求失败），`--apply` 写入 84 张 WebP（5,213,936 字节，全部 RIFF/WEBP、宽 1280），catalog 仅 84 个 `thumb` 字段变化（其他字段 diff 0），`git diff` 无 id 丢失。复跑 dry-run 为 0 条。
- 覆盖：分集剧照缺失 4,948 → **4,864 / 25,798**；来源记录 `builtin_meta/provenance/tmdb_episode_thumbs.json`（84 条）；`REUSE.toml`/`NOTICE.md` 补充 `**/*-thumb.webp` 的 TMDB API 条款。
- 同轮只读核实：fanart 1,135 / 1,927 部；cast.json 1,332 部；分集简介缺 9,019 集；`<aired>` 缺 4,048 集；剩余 4,864 缺 thumb 中 1,804 集 / 116 部有 TMDB（TMDB 无剧照或日期不对应），3,060 集 / 302 部无 TMDB id。
- 单测：新增 `tests/test_backfill_episode_thumbs_tmdb.py` 7 项（按日期选季节、同日期按集号、无日期佐证跳过、已有 thumb/缺 NFO 不碰、apply 回填与幂等、provenance 去重）；主仓 **459** 通过（skipped 2），`builtin_meta/automation` 102 通过。TMDB key 走 `--config /home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`，回读新增/修改文件 0 命中。


## 2026-12-23 第十三轮：media-index id-map 补齐 TMDB id（22 部）+ 伍六七之记忆碎片 cast

- 开工核实：主仓 `9bb2904`（仅子模块指针）、`builtin_meta` `aa5b776bf`；主仓单测 459 通过（skipped 2），`builtin_meta/automation` 102 通过。工作区另有视频来源补齐进程写入的 1,017 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`（修改态），本轮未触碰、未提交。
- 缺口：catalog 1,927 部里 835 部无 `tmdb`（213 部有 Bangumi subject）；`media-index/data/id-map.json`（21,071 条 AniList 条目，含 `bangumi`/`tmdb`/`tmdb_type`）里，111 部可经 subject 唯一映射到带 `tmdb` 的条目。
- 新增 `tools/backfill_tmdb_from_media_index.py`（默认 dry-run）：候选须「无 tmdb + subject 在 id-map 只对应一个带 tv/movie 的 TMDB 条目」；TV 要求 TMDB 详情里**恰好一个**正式季（`season_number>0`）同时满足 `episode_count == 作品集数` 且 `air_date` 年份 == 作品 `year`；标题与 TMDB 名称或 `alternative_titles`（CN/TW/HK/JP/US 等）规范化相似度 ≥0.85；Movie 要求 `release_date` 同年。写入 catalog `tmdb`、`tmdb_ids.json`（source=media-index）、作品 NFO 的 `<tmdbid>`+`<uniqueid type="tmdb">`。
- 关键口径修正：试跑发现放宽到年份 ±1 会把 2025 的「王者天下 第六季」错配到 2024 年播出的 TMDB S5（集数 13 恰巧相等），改为只认同年；放宽后 22 条接受全部靠 `alternative_titles` 中文/别名命中（如「暗机 DARK MACHINE」↔TMDB「黑暗机器」、「用【循环利息】强制收回借出的魔力」↔TMDB 中文名），并用 `tests/test_backfill_tmdb_from_media_index.py` 固化「近一年季不得匹配」回归用例。
- 实测：候选 111，接受 **22**，拒绝 88（title_mismatch 44、season_none 31、year_or_episodes_missing 13），详情请求错误 1；`--apply` 写入 22 部 catalog、22 个 NFO，`tmdb_ids.json` 新增 3 条（其余 19 条原有 search 来源记录，未覆盖）。catalog 有 tmdb 1,092 → **1,114 / 1,927**。
- 联动：`tools/backfill_cast_tmdb.py --apply` 为伍六七之记忆碎片（tmdb 79141）写入 19 位演员、新头像 6 张（失败 0），cast.json 1,332 → **1,333 / 1,927**；`tools/backfill_fanart_tmdb.py`、`tools/backfill_episode_thumbs_tmdb.py` dry-run 均为 0（限制来自 TMDB 无 backdrop / 无 still 或标题不一致，不是本地缺口未扫）。
- 同轮只读核实：TMDB 分集剧照剩余 1,804 集 / 116 部 dry-run 0（抽验神龙星主：48 集里 21 集有 still，缺的 27 集 TMDB `still_path` 为空）；分集简介 TMDB zh-CN 抽样基本无 overview（例：泡泡/黑暗学院 0 条，疾风劲射 zh 0 / en 26），不硬补；fanart 待补 0（29 部无 backdrop、120 部标题不一致跳过）。
- 单测：主仓 **475** 通过（skipped 2，含新增 16 项），`builtin_meta/automation` 102 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key` 读取，回读改动文件 0 命中。
- 环境备注：`backfill_cast_tmdb.py` 的 `convert_webp` 需 Pillow（系统 python 无 PIL），本轮用 `uv venv ~/.hermes/cache/scratch/pilvenv` + pillow 13.0.0 执行。
- 下轮线索（本轮核实数字）：`tmdb_ids.json` 共 1,784 条 —— 11 条指向已删作品、383 条是「catalog 无 tmdb 但 ids 有候选」（search 316 / search_orig 67），尚未写回 catalog；须逐条按本轮严格口径（同年季+集数+标题含 alt）校验后再决定是否写入，不可直接照抄 search 结果。


## 2026-12-23 第十四轮：tmdb_ids.json 既有候选严格复核写回（69 部）

- 开工核实：主仓 `17a3fde` 干净（仅子模块指针）、`builtin_meta` `f929e4dc1`；主仓单测 486 通过（skipped 2，含本轮新增 11 项），`builtin_meta/automation` 102 通过。工作区另有 15 分钟视频来源补齐进程写入的 1,015 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`（修改态），本轮未触碰、未提交。
- 缺口（上轮线索）：`tmdb_ids.json` 1,784 条里 11 条指向已删作品、383 条是「catalog 无 tmdb 但 ids 有数字候选」（search 316 / search_orig 67）。这些候选只是历史标题搜索命中，未经校验，不能直接写回。
- 新增 `tools/backfill_tmdb_from_ids.py`（默认 dry-run）：对每条候选依次查 TMDB TV 与 Movie 两个实体，复用 `backfill_tmdb_from_media_index.validate` 的严格口径 —— 标题规范化相似度 >= 0.85（基础名不达标才查 `alternative_titles`）、TV 必须恰好一个正式季同时满足「episode_count == 作品集数」且「air_date 年份 == 作品 year」（只认同年）、Movie 要求 `release_date` 同年；**只有一个实体通过才接受**，TV/Movie 同时通过记为 `ambiguous_kind` 跳过。写入 catalog `tmdb`、作品 NFO `<tmdbid>`+`<uniqueid>`，并把 `tmdb_ids.json` 对应条目 `source` 改为 `validated`、记录 `kind`（其余字段保留）。
- 实测：首轮 dry-run 383 → 接受 68 / 拒绝 314 / 请求错误 1（306 次网络请求后单条瞬时错误）；复跑（`--apply`）383 → 接受 **69**、拒绝 314（`season_none` 226 / `title_mismatch` 83 / `season_ambiguous` 5）、错误 0。69 部全部为 TV、season 分布 S1:8 S2:25 S3:15 S4:6 S5:8 S6:1 S7:3 S8:1 S10:1 S13:1。写入 catalog 69 部、NFO 69 个、tmdb_ids 条目 69 条。
- 回读校验：catalog 1,927 部不变、顶层其他键未动；diff 仅 69 部作品的 `tmdb` 字段变化（其他字段 0 变化）；catalog 有 tmdb 1,114 → **1,183 / 1,927（61.4%）**；`tmdb_ids.json` 键集不变、仅 69 条 `source` 变 `validated` 并加 `kind`；69 个 NFO 均含 `<tmdbid>` 且位于 `<genre>` 之前；key 泄漏扫描（catalog/tmdb_ids/NFO/新增代码）0 命中。
- 剩余：catalog 无 tmdb **744** 部，其中 314 部仍带已复核拒绝的候选（44 部有 Bangumi subject、270 部无 subject）、145 部有 subject 但无候选、285 部既无候选也无 subject；`tmdb_ids.json` 仍有 11 条 stale（上轮定的 backlog，保留不动）。
- 单测：新增 `tests/test_backfill_tmdb_from_ids.py` 11 项（候选筛选、TV/Movie 双实体 404 兜底、歧义跳过、both-404、传输错误、标题/年份拒绝、alt 标题命中、apply 写 catalog/NFO/ids 与幂等、错误计数）；主仓 **486** 通过（skipped 2），`builtin_meta/automation` 102 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key` 读取，未落地任何文件。

## 2026-12-23 第十五轮：TMDB 联动补齐 cast/fanart/剧照 + tmdb_cast provenance 断链修复

- 开工核实：主仓 `672e6a7`（子模块指针脏）、`builtin_meta` 干净（另有 15 分钟视频来源补齐进程写入的 1,027 个未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交）。
- 上一轮新增的 TMDB id（1,092 → 1,183 部）未联动三件套，先跑 dry-run 定位：缺 cast 且带 tmdb 129 部里 35 部能取到演员；缺 fanart 且带 tmdb 189 部里 3 部有 backdrop；缺分集剧照的 TMDB 候选中仅剩 1 集。
- 写入（`--config /home/abc/.hermes/state/anifin_credentials.json`，key 未落地）：
  - `tools/backfill_cast_tmdb.py --apply`：35 部 `cast.json`（546 位演员）+ 251 张 `cast/<person_id>-tmdb.webp`，失败 0；
  - `tools/backfill_fanart_tmdb.py --apply`：3 张 `fanart.jpg`（1,773,964 字节）；
  - `tools/backfill_episode_thumbs_tmdb.py --apply`：1 集剧照（极致软弱千金小姐 S01E12）。
- 发现并修复真实缺口：`tools/backfill_cast_tmdb.py` 从不写 `provenance/tmdb_cast.json`，该文件仍停在第 8 轮 113 条，第 11 轮 52 部、本轮 35 部及更早 1 部共 **88 条 TMDB cast 无归属记录**。新增 `write_provenance()`（按 path 去重、只记 `source=tmdb`、统计 `actors`/`with_image`、原子写），`--apply` 时自动调用；补齐后 provenance 113 → **201 条**，与 `cast.json` source=tmdb 的 201 部逐条对齐。
- 单测：`tests/test_backfill_cast_tmdb.py` 新增 `ProvenanceTest`（合并已有行、跳过非 tmdb 与缺失 cast、with_image 计数、幂等），10 项通过。
- 覆盖现状：cast **1,368 / 1,927**、fanart **1,138 / 1,927**、catalog 有 tmdb **1,183 / 1,927**；分集剧照缺 4,863、分集简介缺 9,019、`<aired>` 缺 4,048；缺 cast 且带 tmdb 94 部（TMDB 无演员），缺 fanart 且带 tmdb 186 部（无 backdrop 或标题不一致）。
- 提交：`builtin_meta` `6fd004072`（294 个文件：35 cast.json + 251 头像 + 3 fanart + 1 剧照 + catalog + 3 provenance）；主仓代码/单测/本记录见本轮 commit。
- 测试：主仓 **487** 通过（skipped 2），`builtin_meta/automation` 102 通过。合成头像/剧照需 Pillow，系统 python 无 PIL，用 `/home/abc/.hermes/workspace/daily_stock_analysis/.venv/bin/python` 执行。

## 2026-12-23 第十六轮：TMDB 搜索 API 补齐 67 部作品 tmdb id + 联动 cast/fanart

- 开工核实：主仓 `0851488`、`builtin_meta` `7a16a6bf0`（工作区另有 15 分钟视频来源补齐进程产出的未跟踪 `.sources.json` 与 `automation/video-source-state.json`，本轮未触碰、未提交）。期间另有并发进程提交 `65da794db`/`351cc3f74`（清理 NFO `[简介原文]` 段落，顺带包含本轮已写入的 catalog/NFO/cast.json），未回滚、未覆盖。
- 缺口：catalog 1,927 部中 744 部仍无 `tmdb`（`fail` 286 / `search` 257 / 无记录 144 / `search_orig` 57）；此前 TMDB 网页搜索只能按中文全名，带「第二季」等后缀检索不到，且无严格校验。
- 新增 `tools/backfill_tmdb_from_search.py`（默认 dry-run）：对无 tmdb 且有年份的作品，用 `/search/tv` 与 `/search/movie` 检索最多 3 个关键词（标题 → 去季号基础名 → tvshow.nfo originaltitle/sorttitle/title → 分集文件名保留原名），每类取前 5 个候选查详情，复用 `backfill_tmdb_from_media_index.validate` 的同季集数+同年校验；标题额外收紧为「规范化全等 / TV 允许 ≥4 字前缀包含 / 相似度 ≥0.88、Movie 不做包含匹配」。只有唯一候选通过才接受，多个通过记 ambiguous 跳过。
- 收紧原因（首轮 dry-run 73 部里核出误配）：宽松 `title_ratio` 的包含规则把「星 第三季」配到「明星大侦探」、「猫」配到「猫眼三姐妹」、把「哆啦A梦 / 名侦探柯南 / 黑色五叶草 第二季」等 1 集条目配到同名续作电影。修正后 dry-run 73 → 67，全部逐条核对标题/年份/集数。
- 实测：目标 744 → 接受 **67**、拒绝 677（`no_match` 250、`season_none` 209、`title_mismatch` 188、`year_or_episodes_missing` 22、`season_ambiguous` 6、`ambiguous` 1、`year_mismatch` 1），请求错误 0。catalog 有 tmdb 1,183 → **1,250 / 1,927（64.9%）**；`tmdb_ids.json` 共 1,787 条，其中 `source=tmdb-search` 67 条。67 个 NFO 全部回读含 `<tmdbid>`；顺带修 `apply` 的 NFO 选择——`library` 非电影但只有 `movie.nfo` 的作品（超辉夜姬！）原来会漏写，已 fallback。
- 联动补齐（同一批新 tmdb id）：
  - `tools/backfill_cast_tmdb.py --apply`：14 部 `cast.json`（170 位演员、新头像 60 张失败 0），cast 覆盖 1,368 → **1,382 / 1,927**，provenance `tmdb_cast` 201 → **215** 条；
  - `tools/backfill_fanart_tmdb.py --apply`：25 张 `fanart.jpg`（14,253,826 字节，失败 0），fanart 1,138 → **1,163 / 1,927**，provenance `tmdb_fanart` 343 → **371** 条；
  - `tools/backfill_episode_thumbs_tmdb.py` dry-run：候选 0 集（164 部待补，TMDB 无可用 still 或日期不对应），未写入。
- 单测：新增 `tests/test_backfill_tmdb_from_search.py` 17 项（关键词构造、严格标题/短标题/电影副标题/alt 标题、目标筛选、歧义与跨关键词去重、电影跳过、apply 与 movie.nfo fallback、幂等）；主仓全量 **504** 项通过（skipped 2），`builtin_meta/automation` 102 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件 key 泄漏扫描 0 命中。
- 提交：`builtin_meta` `c80a89155`（60 cast 头像 + 25 fanart + provenance/tmdb_ids；catalog/NFO/cast.json 随并发提交 `65da794db`/`351cc3f74` 落地）已推送；主仓代码/单测/本记录随本轮 commit。
- 剩余：catalog 仍 677 部无 tmdb（其中 314 部历史候选已复核拒绝、其余多为同名多季/无 TMDB 条目的国产或冷门作品）；cast 缺 545 部、fanart 缺 764 部、分集剧照缺 4,863 集、分集简介缺 9,019 集、`<aired>` 缺 4,048 集；视频来源 `.sources.json` 由 15 分钟补齐进程持续推进（本轮未统计、未干预）。


## 2026-12-23 第十七轮：AniList 标题匹配补齐 66 部 TMDB id（分集播出日期回退选季）+ 联动 cast/fanart/剧照

- 开工核实：主仓 `98eec66`、`builtin_meta` `7a16a6bf0`（工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与已修改的 `automation/video-source-state.json`，本轮未触碰、未提交）；主仓单测 504 通过（skipped 2），`builtin_meta/automation` 102 通过。
- 缺口：catalog 1,927 部中 677 部仍无 `tmdb`（且全部属「动漫」库）；上一轮 TVDB/TMDB 搜索口径（中文标题 + official 名称）对这批冷门/续作无命中，但 media-index 每个 AniList 条目自带 romaji/english/native 标题 + Bangumi `name_cn`/`search_names` 别名、`season_year`、`episodes`，与 `id-map.json` 的 TMDB 映射结合可绕开 Bangumi subject（此前只按 subject 关联）。
- 新增 `tools/backfill_tmdb_from_anilist.py`（默认 dry-run）：标题规范化全等（去空白标点、保留季号）命中 media-index AniList 条目的任一标题/别名 → 要求命中条目唯一 →「年份严格同年 + 集数相等」过滤后仍唯一 → `id-map` 有唯一 tmdb/tmdb_type → 复用 `backfill_tmdb_from_media_index.validate`（TMDB 详情标题/译名相似度 ≥0.85，TV 恰好一个正式季同年且集数相等 / Movie 上映年同年）。另加**分集播出日期回退**：TMDB 把两季合并为一条（如 胆大党 S1=24 集覆盖 2024+2025、药屋 S1=72 集）时 `season_none`，改为逐季取 `/tv/{id}/season/{n}`，统计 `air_date` 年份 == 作品年の分集数，唯一命中即接受（`season_source=episodes`）。
- 写回口径：`M.apply(..., source="anilist")`，`tmdb_ids.json` 新增/纠正条目并写 `anilist` 字段（不再写空 `subject_id`）；`tmdb_ids.json` 中 4 条历史 search 候选与本次验证结果冲突（如 更衣人偶 341323→123249、Keroro 63164→308977、乱马1_2 第三季 57706→259140）已一并纠正，回读 `catalog.tmdb` 与 `tmdb_ids.tmdb` 不一致 0 条。
- 实测：`--config /home/abc/.hermes/state/anifin_credentials.json --workers 8` dry-run 候选 166 → 接受 66（TV 65 + Movie 1）、拒绝 98（season_none 44 / title_mismatch 48 / season_ambiguous 6）、404 错误 2（怪兽8号 鸣海的平日、凹凸世界 Reborn，TMDB 无条目）；`--apply` 写入 catalog 66 部、NFO 66 个（`<uniqueid type="tmdb">`+`<tmdbid>` 在 `<genre>` 前）、`tmdb_ids` 新增 9 条（其余 57 部已有记录仅校正）；catalog 内部 diff 仅 `tmdb` 字段 66 处变化。
- 联动（同一批新 tmdb id）：`backfill_cast_tmdb.py --apply` 28 部 `cast.json` + 262 张 `cast/<id>-tmdb.webp`（`provenance/tmdb_cast.json` 同步）；`backfill_fanart_tmdb.py --apply` 8 张 `fanart.jpg`（`provenance/tmdb_fanart.json`）；`backfill_episode_thumbs_tmdb.py --apply` 1 集剧照（Keroro军曹☆ S01E12，`provenance/tmdb_episode_thumbs.json`）。
- 覆盖现状：catalog 有 tmdb **1,316 / 1,927（68.3%）**（+66）；cast **1,410 / 1,927**（+28，全部 25,106 条 `image` 引用文件存在）；fanart **1,171 / 1,927**（+8）；分集剧照缺 4,862、分集简介缺 9,019、`<aired>` 缺 4,048；`tmdb_ids.json` 1,789 条。
- 单测：新增 `tests/test_backfill_tmdb_from_anilist.py` 11 项（标题规范化、唯一匹配/严格年份集数/歧义与缺失映射跳过、NFO 原名、分集播出日期选季及歧义/不命中跳过、`season_none` 回退与严格命中不触发回退、apply 写 source=anilist 且不写空 subject_id）；`tests/test_backfill_tmdb_from_media_index.py` 新增 1 项（apply 覆盖冲突的旧 tmdb_ids）。主仓 **516** 通过（skipped 2），`builtin_meta/automation` 102 通过。
- 提交：`builtin_meta` `3683edd1d`（catalog/tmdb_ids/66 NFO/29 cast.json/262 webp/8 fanart/1 thumb/3 provenance，已推送）；主仓本轮工具/单测/本记录随本轮 commit。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件回读扫描 0 命中。
- 剩余：catalog 仍 611 部无 tmdb（多为国产/冷门剧集与 TMDB 无条目）；cast 缺 517 部（无 tmdb 且 Bangumi 角色列表为空）、fanart 缺 756 部、分集剧照缺 4,862 集、分集简介缺 9,019 集、`<aired>` 缺 4,048 集；视频来源 `.sources.json` 由 15 分钟补齐进程持续推进（本轮未统计、未干预）。

## 2026-12-23 第十八轮：tmdb_ids 候选按分集播出年份回退校验（34 部）+ 联动 cast/fanart

- 开工核实：主仓 `3991aeb`（干净，仅子模块指针）、`builtin_meta` `40531f093`；主仓单测 516 通过（skipped 2），`builtin_meta/automation` 102 通过。工作区另有视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，以及其它进程在建的 `automation/local_refresh.py`/`meta_core.py`（含修改中的 `sync_*.py`/`video_sources.py`/`update_airing.py`），本轮均未触碰、未提交。
- 缺口：`tools/backfill_tmdb_from_ids.py` 只能靠「TMDB 恰好一个正式季同年且集数相等」通过，而 TMDB 常把多季/分季拆播合并成一条（如 咒术回战 S1=59 集、非人哉 S2=48 集、光阴之外 S1=78 集），这批候选被 `season_none` 挡掉，catalog 仍有 611 部无 tmdb。
- 代码改动：`tools/backfill_tmdb_from_ids.py` 复用 `backfill_tmdb_from_anilist.pick_season_by_episodes` 作为 `season_none` 回退 —— 逐个正式季取 `/tv/{id}/season/{n}`，统计 `air_date` 年份等于作品 year 的分集数恰好等于作品集数的季，唯一命中才接受（`season_source=episodes`）；标题/年份/歧义等其它失败原因不触发回退；`season_fn` 缺省从 `--config` 的 key 构造，测试可注入。`tests/test_backfill_tmdb_from_ids.py` 新增 3 项（合并季回退接受、年份不符与标题不符不触发回退、双季同时命中仍拒绝），该文件 14 项通过。
- 实测（`--config /home/abc/.hermes/state/anifin_credentials.json --workers 8`）：候选 234，接受 **34**，拒绝 200（`season_none` 120 / `title_mismatch` 75 / `season_ambiguous` 5），请求错误 0。34 部逐条核对：TMDB 名称与标题规范化相似度均 ≥0.86（`瓦尼塔斯的手记`→`瓦尼塔斯的手札` 0.86，其余 1.00），接受项全部为同系列续作/分部（一拳超人 S3 2025 12 集在 2025、死神 2023→BLEACH S2、咒术回战 2023→S1 中 23 集落在 2023、非人哉 三季/两部、光阴之外2、怪獣８号 第二季等），无跨作品错配。
- 写入：catalog `tmdb` 只改 34 处（其它字段 diff 0）、34 个 `tvshow.nfo` 补 `<tmdbid>`+`<uniqueid type="tmdb">`（位于 `<genre>` 之前）、`tmdb_ids.json` 34 条 `source` → `validated`。覆盖：catalog 有 tmdb 1,316 → **1,350 / 1,927（70.1%）**。
- 联动（同一批新 tmdb id）：`backfill_cast_tmdb.py --apply` 29 部 `cast.json`（545 位演员、新头像 110 张失败 0，`provenance/tmdb_cast.json` 215 → **272** 条）；`backfill_fanart_tmdb.py --apply` 3 张 `fanart.jpg`（1,259,925 字节，`provenance/tmdb_fanart.json` 371 → **382** 条）；`backfill_episode_thumbs_tmdb.py` dry-run 0 集（扫描 165 部）。回读：cast 覆盖 1,410 → **1,439 / 1,927**（全部 `image` 引用文件存在，0 缺失）、fanart 1,171 → **1,174 / 1,927**。key 泄漏扫描（catalog/tmdb_ids/34 NFO）0 命中。
- 提交：`builtin_meta` `82a15206d`（180 文件：34 NFO + 29 cast.json + 110 webp + 3 fanart + catalog + tmdb_ids + 2 provenance）；主仓本轮工具/单测/本记录随本轮 commit。
- 测试：主仓 **547** 通过（skipped 2，含本轮新增 3 项）；`builtin_meta/automation` 116 项中 1 项失败，失败项在其它进程在建的 `test_local_refresh.py`（`stats["files"] == 0 != 1`），与本轮改动无关，本轮未修改该文件。
- 剩余：catalog 仍 **577 部**无 tmdb（200 部本轮复核拒绝 + 其余无候选）；cast 缺 488 部、fanart 缺 753 部、分集剧照缺 4,862 集、分集简介缺 9,019 集、`<aired>` 缺 4,048 集。

## 2026-12-23 第十九轮：重复分集再清理（45 集）+ Bangumi 同步查重守卫

- 开工核实：主仓 `d6884d2`（仅子模块指针与 1 个未跟踪的 `tools/repair_cloud_layout.py`，非本轮改动）、`builtin_meta` `a2ddcf056`；主仓单测 **551** 通过（skipped 2），`builtin_meta/automation` **116** 通过（上一轮失败的 `test_local_refresh.py` 已由其它进程修好）。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口定位：`tools/audit_duplicate_episodes.py` 报 3 部作品 45 集同名同播出日的幻影分集（绝世战魂 第二季 20 / 足球小将 13 / 街角魔族 2丁目 12），且 catalog 里有 28 条 `thumb` 路径指向已不存在的文件。根因：第 4 轮合并 origin 的 CI catalog 时把这 45 集又写回（`8e531e98d`，此前 `6918780a2` 已清理过一次）；另外 `tools/dedupe_duplicate_episodes.py` 要求「同名同播出日且 plot 相同」，而这 45 集里 20 集的 plot 是 TMDB 占位文案（「暂无英文版的简介…」），与真正那集的空 plot 不等，工具因此漏掉它们。
- 代码改动：
  - `tools/dedupe_duplicate_episodes.py`：新增 `plot_key()`，把 `cleanup_placeholder_plots.is_placeholder` 认出的 TMDB 占位文案按空 plot 比较（原「同名同播出日 + plot 相同」口径不变）；`tests/test_dedupe_duplicate_episodes.py` 新增 1 项。
  - `builtin_meta/automation/sync_bangumi.py`：新增 `episode_signature()`（规范化 name + aired + plot），追加 Bangumi 分集前把同一季已有分集登记进 `signatures`，命中即跳过 —— 防止 CI 同步把清掉的重复集再写回来；`automation/test_sync_bangumi.py` 新增 1 项（上游返回重复集只保留第一个）。
- 数据执行：`tools/dedupe_duplicate_episodes.py --meta-root builtin_meta --apply` 剔除 45 集（磁盘 sidecar 文件此前已被删，本轮 `files=0`）；catalog 25,798 → **25,753 集**，3 部作品集数分别 100→80、39→26、24→12（与磁盘 NFO/剧照数量一致）。逐字段回读 diff：仅这 3 部作品的 `seasons`/`episodes` 变化，其它 1,924 部与顶层键 0 变化。
- 复核：`audit_duplicate_episodes.py` 0 集；catalog 悬空 `thumb` 引用 28 → **0**；`cleanup_placeholder_plots.py` dry-run 0 条（占位文案随重复集一起消失）。
- 本轮只读核实（未改数据）：
  - 分集简介缺 9,019 集 / 663 部、分集剧照缺 4,845 集 / 416 部、`<aired>` 缺 4,048 集 / 362 部；
  - 用 media-index `episodes.json`（经 id-map 的 bangumi→anilist 精确映射）核对剩余缺口：可映射且有剧集文件的 95 部 / 1,508 集里 overview 与 still 命中 **0**（`index` 本地无可用素材，与 `import_media_index.py` dry-run 结果 plots 1 / thumbs 0 一致）；
  - 配音 cast 缺 488 部：其中 84 部能经 subject → id-map 映射到唯一 AniList 条目，逐个调 AniList GraphQL 查 `characters` 后 **有 voiceActors 的 0 部**（这批多为国产 ONA，AniList 无配音数据）→ cast 侧现有三类来源（Bangumi 角色列表 / TMDB aggregate_credits / AniList）已全部取尽；
  - api.bgm.tv 的 `/v0/subjects/<id>` 正常（200），但 `/v0/episodes?subject_id=...` 连续 20s/60s 无响应（挂起，非 4xx）→ 暂不能用它补分集播出日；`.bgm-cache/` 只有 subject 级快照（无分集）。
- 单测：主仓 **557** 通过（skipped 2），`builtin_meta/automation` **117** 通过。
- 提交：`builtin_meta` `be792eb93`（catalog + sync_bangumi.py + 其单测）；主仓本轮工具/单测/本记录随本轮 commit。
## 2026-12-23 第二十轮：media-index 分集播出日期补 224 集 aired（24 部）

- 开工核实：主仓 `6640cff`（工作区另有其它进程未跟踪的 `tools/repair_cloud_layout.py`，本轮未触碰、未提交）、`builtin_meta` `be792eb93`；主仓单测 **557** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口定位：catalog 25,753 集中 4,048 集缺 `aired`（362 部）；其中一批作品能经 `media-index/data/id-map.json`（`tmdb == work.tmdb` 或 `automation/bangumi-state.json` subject → `bangumi`）映射到 AniList 条目，而 `anime/<aid//1000>/<aid>/episodes.json` 带每集 `air_date`（上轮只查了 overview/still，没利用 `air_date`）。
- 新增 `tools/backfill_aired_media_index.py`（默认 dry-run）：只补空调度 `aired`；只处理单季作品；候选须 `index.json` 的 `episodes` 等于该季集数、`season_year` 与作品年份相差 ≤1、`episodes.json` 覆盖 1..N 全部集号且全部为合法 `YYYY-MM-DD`、至少一集日期年份等于作品年份；通过全部条件的候选必须恰好唯一（无候选/不合法/歧义/多季一律跳过）。
- 实测：`--root builtin_meta` 干跑待补 **24 部 / 224 集**（无候选 294、候选不合法 39、歧义 1、多季跳过 4；歧义为「不死者之王 噗咧噗咧昴宿星团 4」两个候选同年同集数）；`--apply` 写入 224 集，逐字段回读 diff 仅 224 个 `aired` 变化（21,705 → **21,929 / 25,753**，其余字段与顶层键 0 变化）。
- 分集 NFO：`tools/sync_episode_nfo_plots.py --apply` 写入 224 条 `<aired>`（简介 0；年份可疑跳过 1,915 不变），逐个 NFO 回读 diff 仅新增 1 行 `<aired>`（224 文件 add 224 / del 0）；`待同步 0`、再跑 aired 工具 `待补 0 部 / 0 集`。NFO 带 `<aired>` 文件数 19,790 → **20,014**。
- 单测：新增 `tests/test_backfill_aired_media_index.py` 4 项（tmdb/bangumi 两条候选来源与多季/年份不符跳过、歧义候选跳过、apply 只补空缺且幂等、候选集数/年份/缺日期校验收紧）；主仓 **561** 通过（skipped 2），`builtin_meta/automation` **117** 通过。
- 提交：`builtin_meta` `77e189909`（catalog + 224 NFO）；主仓本轮工具/单测/本记录随本轮 commit。
- 剩余（本轮只读核实）：分集 `aired` 仍缺 **3,824** 集；分集剧照缺 4,845 集、分集简介缺 9,019 集；cast 1,439 / 1,927 部、fanart 1,174 / 1,927 部、catalog 有 tmdb 1,350 / 1,927 部（与上轮一致，未变）。

## 2026-12-24 第二十一轮：TMDB 分集中文简介补齐 130 集（21 部）

- 开工核实：主仓 `ad422ba`、`builtin_meta` `77e189909`；主仓单测 **561** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。另有其它进程未跟踪的 `tools/repair_cloud_layout.py`，未触碰。
- 缺口：分集简介缺 **9,019 集 / 663 部**；其中 336 部 / 4,944 集已有 `tmdb` id。此前评判「TMDB 分集无 overview」只按少量作品抽样，本轮实测并非整体为空：`斩神之凡尘神域 第二季`、`云深不知梦 特别篇` 等作品 TMDB 有整季中文 overview，可补。
- 新增 `tools/backfill_episode_plots_tmdb.py`（默认 dry-run）：复用 `backfill_episode_thumbs_tmdb` 的 `candidate_seasons` / `choose_tmdb_season`（按 `aired` ↔ TMDB `air_date` 匹配选季，分季拆播自动落到正确季，无日期佐证整季跳过）；逐集映射同日期唯一→该集，同日期多集且集数相等→按集号；只接受**中文**简介（含汉字且无假名）、≥4 字、非 `cleanup_placeholder_plots.is_placeholder` 占位文案；`--apply` 只填为空 `catalog.plot` 并写 `provenance/tmdb_episode_plots.json`（按 path/season/episode 去重）。分集 NFO 交 `tools/sync_episode_nfo_plots.py --apply` 同步。
- 实测：dry-run 扫描 336 部 → 待补 **130 集 / 21 部**（请求错误 0）；`--apply` 写入 130 条 `plot`，`provenance/tmdb_episode_plots.json` +130。逐字段回读 diff：仅 130 集的 `plot`（位于 `seasons` 内）变化，其它字段与顶层键 0 变化。
- NFO：`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写入 130 条 `<plot>`（130 个 NFO，+144 / -45 行，其中 45 条为替换自闭合 `<plot />`），回读 NFO 均含中文 `<plot>`；复跑 dry-run 待同步 0。
- 覆盖：分集简介缺 9,019 → **8,889 / 25,753**；其余缺口未变（`aired` 缺 3,824、`thumb` 缺 4,845、cast 1,439、fanart 1,174、catalog 有 tmdb 1,350）。
- 剩余结构（本轮 dry-run 统计）：336 部带 tmdb 的缺简介作品中，**256 部**已匹配季但 TMDB 该季无中文 overview（如 斩神之凡尘神域 第二季 TMDB S2 15 集 overview 全空；同 id 的 S1 有 overview 但属上一季，不能套用）、**41 部** tmdb id 404（电影/无 TV 条目）、18 部无可按播出日期匹配的 TMDB 季，21 部本轮已补；无 tmdb 的 4,075 集暂无来源。
- 单测：新增 `tests/test_backfill_episode_plots_tmdb.py` 8 项（按日期选季、跳过非中文/占位、同日期按集号、缺 aired 且集数相等回退集号、无日期佐证跳过、apply 只填空且 provenance 幂等、404 忽略/其它错误上报、文本规则）；主仓 **569** 通过（skipped 2），`builtin_meta/automation` 117 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件 key 泄漏扫描 0 命中。

## 2026-12-24 第二十二轮：TMDB 分集播出日期补 149 集 aired（8 部）

- 开工核实：主仓 `4158612`（仅子模块脏指针 + 其它进程未跟踪的 `tools/repair_cloud_layout.py`）、`builtin_meta` `09eba1006`；主仓单测 569 通过（skipped 2），`builtin_meta/automation` 117 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json`（31 个）与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 25,753 集中 3,824 集缺 `aired`（338 部），其中 673 集 / 70 部有 `tmdb` id。
- 新增 `tools/backfill_aired_tmdb.py`（默认 dry-run）：先用标题校验 TMDB 条目（规范化全等 / 去季号基名全等 / 包含（双方≥4 字）/ 相似度 ≥0.85），挡掉了「狗」↔「天狗的厨房」、「九」↔「九义人」、「死神 第二季」↔「决斗大师 LOST」等重名错配；候选 TMDB 季须「集数完全相等 + 季首播年份 == 作品年份 + 特别篇（季号 0）只在 catalog 季号 0 时采用」，候选不唯一直接跳过；拉取分季后校验：集号集合覆盖整季、日期合法 `YYYY-MM-DD`、按集号非降序、已存在的 `aired` 必须逐集一致（冲突整季拒绝）、日期年份与作品年相差 ≤1。
- 实测（`--config /home/abc/.hermes/state/anifin_credentials.json --workers 4`）：扫描 70 部 → 待补 **149 集 / 8 部**，请求错误 0 —— 风姿物语 仙罗篇 20、紫川 第二季 52、狐妖小红娘 黄风岭 16、胶囊计划 奇迹 8、火凤燎原 第二季 16、画江湖之不良人Ⅵ 12、不死者之王 噗咧噗咧昴宿星团 4 13、永生 第二季 12；逐部核对 TMDB 季名与作品对应（仙罗篇 / 光明王者 / 第 13 季 / 奇迹 / 第 2 季 / 执棋天下 巅峰对决 / 第 4 季 / 十年之约）。
- `--apply` 写入 149 条 `aired`；逐字段回读 diff：仅 149 个 `aired` 叶子变化（其它字段与顶层键 0 变化），`provenance/tmdb_episode_aired.json` +149（含 aired 字段）。
- NFO：`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写入 149 条 `<aired>`（149 文件、+149 行 / -0 行），复跑 dry-run 待同步 0；年份可疑跳过仍 1,915（未变）。
- 覆盖：缺 `aired` 3,824 → **3,675 / 25,753（330 部）**；有 tmdb 的缺 aired 集 673 → 524（剩余 62 部 dry-run 复查无可用匹配：404 电影条目、季集数/年份不符、标题不符）。其它缺口未变：分集简介 8,889、分集剧照 4,845、cast 1,439、fanart 1,174、catalog 有 tmdb 1,350。
- 单测：新增 `tests/test_backfill_aired_tmdb.py` 9 项（标题/去季号、候选季年份集数特别篇、季校验冲突/非法日期/非降序/年份越界、只补空缺、歧义跳过、404 忽略与其它错误上报、apply 只填空且 provenance 幂等）；主仓 **578** 通过（skipped 2），`builtin_meta/automation` 117 通过。key 泄漏扫描（153 个改动文件）0 命中。

## 2026-12-24 第二十三轮：media-index 标题匹配补 335 集 aired（21 部）

- 开工核实：主仓 `583eee3`（另有其它进程未跟踪的 `tools/repair_cloud_layout.py`，本轮未触碰未提交）、`builtin_meta` `1d09aaed7`；主仓单测 **578** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 25,753 集中 3,675 集缺 `aired`（330 部作品；排除 4 部多季后单季可处理 326 部）。此前 `tools/backfill_aired_media_index.py` 只从「tmdb → id-map」与「Bangumi subject → id-map」拿候选，无 tmdb 且无 subject 的作品（122 部无任何候选）从未尝试按标题匹配 AniList 条目。
- 代码改动（`tools/backfill_aired_media_index.py`）：新增 `match_key()`（NFKC + 小写 + 去空白标点）与 `load_title_index()`（AniList 条目的 `anilist.title` 各语言 + `bangumi.name`/`name_cn`/`search_names`，键长 ≥2）；只有 tmdb/Bangumi 映射**没有任何候选**时才启用标题回退，且标题来源额外要求候选 `season_year` 与作品年份**严格同年**（映射来源仍按原 ±1），命中多条时只保留通过全部原严格校验（集数、完整合法日期、日期年份匹配）的条目，仍不唯一按歧义跳过；新增 `merge_provenance()` 写 `provenance/media_index_episode_aired.json`（按 path/season/episode 去重，source=media-index）。
- 实测（`--root builtin_meta`）：dry-run 待补 **21 部 / 335 集**（无候选 122、候选不合法 183、歧义 0、多季跳过 4；标题候选 171 部）。21 部含 双人单身露营 16、东京复仇者 天竺篇 13、銀河英雄伝説 Die Neue These 激突 12、链锯人 10、逃走中 终极任务 97、冒险大陆 安利亚王国 39、【我推的孩子】 第二季 13 等；`--apply` 写入 335 条 `aired`、provenance +335。
- 回读校验：逐字段 diff（改前备份于 scratch）仅 **335 个 `aired` 叶子**变化、涉及 21 部作品，其余字段与顶层键 0 变化。`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写入 335 条 `<aired>`（335 个 NFO 各 +1 行 / -0 行），复跑 dry-run 待同步 0、年份可疑跳过仍 1,915；NFO 带 `<aired>` 20,498。
- 覆盖：分集 `aired` 缺 3,675 → **3,340 / 25,753（309 部）**；其它缺口未变：分集简介缺 8,889、分集剧照缺 4,845、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927。
- 单测：`tests/test_backfill_aired_media_index.py` 新增 3 项（标题/别名标点匹配 + 严格同年拒绝 + 同名歧义 + 单字标题不参与；已有 tmdb 映射时不回退标题；apply 写 media-index provenance 且幂等）；主仓 **581** 通过（skipped 2），`builtin_meta/automation` 117 通过。
- 提交：`builtin_meta` `72d44b079`（catalog + 335 NFO + provenance/media_index_episode_aired.json）；主仓本轮工具/单测/本记录随本轮 commit。



## 2026-12-24 第二十四轮：TMDB 分集中文简介 105 集 + 分集剧照 129 集（含 NFO 同步）

- 开工核实：主仓 `69db01d`、`builtin_meta` `72d44b079`；主仓单测 **581** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交；主仓未跟踪 `tools/repair_cloud_layout.py` 属并行任务，未动。
- 缺口复测：catalog 1,927 部 / 25,753 集，1,350 部有 `tmdb`；缺分集简介 8,889 集 / 646 部、缺分集剧照 4,845 集 / 415 部、缺 `aired` 3,340 集 / 309 部（带 tmdb 493 集 / 59 部）。
- 分集简介：`tools/backfill_episode_plots_tmdb.py` dry-run 命中 105 集 / 7 部（紫川 第二季 51、不死者之王 噗咧噗咧昴宿星团 4 13、画江湖之不良人Ⅵ 12、永生 第二季 11、火凤燎原 第二季 10、胶囊计划 奇迹 4、狐妖小红娘 黄风岭 4）。`--apply` 写入 105 条 `plot`（与改前 catalog 逐字段比对：仅 105 个 `plot` 变化、其它字段与顶层键 0 变化），`provenance/tmdb_episode_plots.json` 130 → 235 条；`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 同步 105 个分集 NFO 的 `<plot>`（年份可疑跳过仍 1,915），复跑 dry-run 待同步 0。
- 分集剧照：`tools/backfill_episode_thumbs_tmdb.py --apply`（Pillow，workers 6）写入 129 张 `<NFO 主干>-thumb.webp`，全部 RIFF/WEBP、宽 ≤1280，`catalog.thumb` 129 处，`provenance/tmdb_episode_thumbs.json` 86 → 215 条；复跑 dry-run 0 集（扫描 157 部）。
- 回读覆盖：分集简介缺 8,784 集 / 642 部、分集剧照缺 4,716 集 / 407 部、分集 `aired` 缺 3,340 集 / 309 部；cast 1,439 / 1,927、fanart 1,174 / 1,927、`.sources.json` 13,693 / 25,753 集（53.2%）。
- 同轮只读 dry-run：`backfill_cast_tmdb` 0 部（缺 cast 且带 tmdb 116 部 TMDB 无演员）；`backfill_fanart_tmdb` 0 部（无 backdrop 35、标题不一致 209）；`backfill_aired_tmdb` 0 集（59 部扫描）。
- 提交：`builtin_meta` `8f3712aba`（catalog + 105 NFO + 129 thumb + 2 provenance），已推送；主仓本记录/待办随本轮 commit。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件扫描 0 命中。

## 2026-12-24 第二十五轮：bangumi-tmdb 逐集映射补 TMDB 分集剧照 162 集 + 中文简介 16 集

- 开工核实：主仓 `ada2aed`、`builtin_meta` `8f3712aba`；主仓单测 581 通过（skipped 2），`builtin_meta/automation` 117 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交；未跟踪 `tools/repair_cloud_layout.py` 属并行任务，未动。
- 缺口：分集剧照缺 4,716 集 / 407 部、分集简介缺 8,784 集 / 642 部、分集 `aired` 缺 3,340 集 / 309 部、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927。
- 新数据源：本地 `/home/abc/.hermes/workspace/datasets/bangumi-tmdb/data/<subject>.json`（open-ani/bangumi-tmdb，Archive 2026-12-15）含 Bangumi 章节 sort → TMDB `(tmdbId, season, episode)` 规则（`rules[].{bangumiType, start, end, episodeStart}`）。此前 `backfill_episode_thumbs_tmdb.py` 只能靠 `aired` ↔ `air_date` 完全相等选季，缺 `aired` 或首播日差 1 天的作品整季被跳过。
- 新增 `tools/backfill_episode_thumbs_bangumi.py`（默认 dry-run）：只用 `bangumiType == 0` 规则，catalog 集号落在 `[start, end]` 时映射 `episodeStart + (ep - start)`；**对齐校验**要求映射与 TMDB 季至少有 1 集双方都有日期，且全部重叠集日期差 ≤1 天（实测多数是首播日口径差 1 天；季号错位会差 8+ 天），有一集超 1 天整部跳过；只补空缺 `thumb`（`still_path`）与空缺 `plot`（zh-CN overview 须含汉字、无假名、≥4 字、非占位文案）；写 `provenance/tmdb_episode_thumbs.json` / `tmdb_episode_plots.json` 并带 `mapping: bangumi-tmdb`。
- 实测 dry-run：扫描 311 部，待补 162 张剧照（25 部）+ 16 集简介（3 部）；跳过 无映射 22、无本编规则 13、无日期对齐 20、日期冲突 8、请求错误 0。`--apply`（Pillow venv 执行，workers 8）写入 162 张 `<分集 NFO 主干>-thumb.webp`（首跑被 180s 前台超时打断留下 45 张，续跑复用 45 + 新写 117），全部 RIFF/WEBP、宽 1280；`catalog.thumb` +162、`plot` +16，与改前备份逐字段 diff **仅 178 个叶子（thumb 162 / plot 16）**、其它字段与顶层键 0 变化；`tmdb_episode_thumbs.json` 215 → 377 条、`tmdb_episode_plots.json` 235 → 251 条。
- NFO：`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 同步 16 条 `<plot>`（3 部作品 16 个 NFO，年份可疑跳过仍 1,915），复跑 dry-run 待同步 0；再跑 bangumi 剧照工具 dry-run 为 0。
- 覆盖：分集剧照缺 4,716 → **4,554 / 25,753（382 部）**；分集简介缺 8,784 → **8,768 集（640 部）**；`aired` 3,340 / 309、cast 1,439、fanart 1,174、tmdb 1,350 未变。
- 单测：新增 `tests/test_backfill_episode_thumbs_bangumi.py` 8 项（规则集号/集偏移/范围、1 天漂移接受与周级冲突拒绝、无日期重叠跳过、只补空缺且非中文/假名简介被过滤、冲突整部跳过、无映射/非本编规则跳过、apply 写 catalog 与 provenance 且幂等）；主仓 **589** 通过（skipped 2），`builtin_meta/automation` 117 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件（181 个）与新增代码/测试 key 泄漏扫描 0 命中。执行需 Pillow：用 `/home/abc/.hermes/workspace/daily_stock_analysis/.venv/bin/python`。
- 提交：`builtin_meta` `4d8606297`（181 文件：catalog + 162 webp + 16 NFO + 2 provenance；远端并发提交 `dba2d5218` 为视频来源/danmaku 刷新，已 rebase 在其上，未强推）；主仓本轮工具/单测/本记录见本轮 commit。
- 剩余：分集 `aired` 缺 3,340 集 / 309 部（其中仅 16 部 / 81 集有 Bangumi subject；本轮 bangumi-tmdb 映射对这些集实测可补 aired **0**（TMDB 该季无 air_date 或集在规则区间外），抽验 `/v0/episodes` 两部（444634、349317）total=12 而 catalog 13 集、缺的正是第 13 集，Bangumi 侧也无该集；desc 抽样多为空，不能补简介）；分集剧照缺 4,554 集、简介缺 8,768 集；cast 缺 488 部、fanart 缺 753 部、无 tmdb 577 部；`.sources.json` 由 15 分钟补齐进程持续推进。

## 2026-12-24 第二十六轮：TMDB Movie 回退补单集作品 aired（30 集）

- 开工核实：主仓 `b615ce7`（工作区另有并行任务未跟踪的 `tools/repair_cloud_layout.py`，未触碰）、`builtin_meta` `4d8606297`；主仓单测 **589** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 25,753 集中 3,340 集缺 `aired`（309 部）；`tools/backfill_aired_tmdb.py` 只查 TMDB `/tv/{id}`，实测其中 30 部单集作品（剧场版/单集 OVA）`/tv/{id}` 全 404 而 `/movie/{id}` 有 `release_date`。复核 30 部全部标题/年份与 catalog 一致（如「遮天剧场版 背棺战王腾」2026-04-04、「七大罪 怨嗟的爱丁堡 前篇」2022-12-20、「漂流家园」2022-09-09）。
- 代码改动：`tools/backfill_aired_tmdb.py` 新增 `fetch_movie()` 与 `collect(..., movie_fn=...)` 的 Movie 回退 —— 仅当 TV 详情 404、作品**全库恰好单季单集**、`release_date` 为合法 `YYYY-MM-DD`、年份与作品相差 ≤1、标题（`title`/`original_title`，`title_matches` 同步支持）通过时才写入；provenance 行记 `tmdb_type: "movie"`、`tmdb_season: null`；`--apply` 仍只填空 `aired` 且幂等。`tests/test_backfill_aired_tmdb.py` 新增 5 项（Movie 回退命中、标题/年份/非法日期拒绝与 ±1 接受、多集作品不调用 movie_fn、正常 TV 命中不走回退、Movie 404 忽略与传输错误上报）。
- 实测 dry-run（`--config /home/abc/.hermes/state/anifin_credentials.json --workers 6`）：扫描 59 部带 tmdb 的缺 aired 作品 → 待补 **30 集 / 30 部**、请求错误 0（其余 29 部为多集作品 TMDB 季/年/集数口径不符或无可用季，`season_none` 类拒绝）。`--apply` 写入 30 条 `aired`；逐字段回读 diff（改前备份在 scratch）仅 **30 个 `aired` 叶子**变化、其它字段与顶层键 0 变化；`provenance/tmdb_episode_aired.json` 149 → **179 条**（movie 30 条）。
- NFO：`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写入 30 个分集 NFO 的 `<aired>`（30 文件各 +1 行 / -0 行），逐个复查均含对应日期；复跑 dry-run 待同步 0，年份可疑跳过仍 1,915。NFO 带 `<aired>` 20,498 → **20,528**。
- 覆盖：分集 `aired` 缺 3,340 → **3,310 / 25,753（308 部）**；其它缺口未变：分集简介缺 8,768 集 / 640 部、分集剧照缺 4,554 集 / 382 部、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927、`.sources.json` 13,694 个文件（由 15 分钟补齐进程持续推进，本轮未统计未干预）。
- 单测：主仓 **594** 通过（skipped 2，含本轮新增 5 项），`builtin_meta/automation` **117** 通过。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 读取，改动文件（35 个）key 泄漏扫描 0 命中。
- 剩余：分集 aired 缺 3,310 集 / 308 部（带 tmdb 的 29 部只剩「季/年/集数口径不符」无安全匹配，其余 279 部无 tmdb/无 Bangumi subject）；分集简介缺 8,768 集、分集剧照缺 4,554 集；cast 缺 488 部、fanart 缺 753 部、无 tmdb 577 部。

## 2026-12-24 第二十七轮：Bangumi 分集接口补简介 350 集 + 播出日期 15 集（35 部）

- 开工核实：主仓 `a6a7327`（另有并行任务未跟踪的 `tools/repair_cloud_layout.py`，未触碰）、`builtin_meta` `65a87ed59`；主仓单测 **594** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的 27 个未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 新数据源（旧结论已修正）：此前记录「api.bgm.tv `/v0/episodes` 挂起不可用」，本轮实测已恢复正常 —— `GET https://api.bgm.tv/v0/episodes?subject_id=<id>&type=0&limit=100&offset=0` 返回 200（约 1.9s），带 `ep`/`sort`/`airdate`/`name_cn`/`desc`。
- 缺口：分集简介缺 8,768 集 / 640 部、`aired` 缺 3,310 集 / 308 部；其中已绑定 Bangumi subject 的 260 部作品里 **3,961 集缺简介 / 80 集缺 aired**（其余作品无 subject，与本轮无关）。
- 新增 `tools/backfill_bangumi_episodes.py`（默认 dry-run；`--apply` / `--zh-only` / `--limit` / `--workers` / `--delay` / `--refresh`；分集响应缓存 `builtin_meta/.bgm-cache/episodes/<subject>.json`（已 gitignore）；provenance `provenance/bangumi_episodes.json`）：
  - **结构对齐守卫**：作品全部季的分集号必须唯一，且集合与 Bangumi 分集号完全一致，否则整部跳过（避免季号/集号错位；跳过 383 条候选）。
  - **简介守卫**：先裁掉 Bangumi desc 尾部附带的制作/配音名单（`【制作人员】`/`【配音阵容】`/`脚本：…`/`分镜：…` 等）；裁完为空、或本身就是纯制作名单/CAST 名单（胶囊计划 奇迹 4 集、黄金庭院 2 集、驭灵师 1 集）、或英文为主（DDDD 恶魔的破坏 S1E18 裁后为纯英文）的一律不作简介；中文直写（42 条），日文用 `translate_util.Translator`（`translation_cache.json`，Hermes 托管网关）译成中文（308 条），译文允许保留假名人名（まめこ / あいるん）但必须中文为主、非制作名单。
  - **aired 守卫**：只补空缺；要求同作品已有 aired 与 Bangumi 逐集完全一致（至少 1 条可比对且零冲突）且日期年份与作品年相差 ≤1 年。
- 实测：`--apply` 写入 **350 条 `plot` + 15 条 `aired`**，涉及 35 部作品。catalog 改前/改后逐字段 diff：仅 **365 个叶子**（`ep.plot` 350、`ep.aired` 15）变化，其它字段与顶层键 0 变化；`provenance/bangumi_episodes.json` 365 条（plot 350＝中文直写 42 + 翻译 308；aired 15）；`translation_cache.json` 1,611 → **1,927** 条。执行中发现并已回滚 7 条不合格误写（纯制作名单/CAST/纯英文），另 16 条截掉尾部制作名单后保留；回滚的 NFO 恢复原状。
- NFO：`tools/sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写入 365 个分集 NFO（365 行新增），复跑 dry-run 待同步 0；年份可疑跳过仍 1,915。逐个 NFO XML 解析校验 0 失败、无残留制作名单。
- 覆盖：分集简介缺 8,768 → **8,418 集 / 613 部**；分集 `aired` 缺 3,310 → **3,295 集 / 277 部**；其它缺口本轮实测未变：分集剧照缺 4,554 集 / 382 部、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927、`.sources.json` 13,694 个（真实路径，15 分钟补齐进程持续推进）。
- 单测：新增 `tests/test_backfill_bangumi_episodes.py` 15 项（分集映射/重复检测、中文直写/日文翻译、对齐集合不符与集号重复跳过、aired 精确一致与年份守卫、拉取失败跳过、制作名单/CAST/英文混排拒绝、假名人名译文接受、apply 只补空缺与 provenance 幂等）；主仓 **609** 通过（skipped 2），`builtin_meta/automation` **117** 通过。
- 提交：`builtin_meta` 本轮数据提交（catalog + 365 NFO + provenance + translation_cache）；主仓本轮工具/单测/本记录随本轮 commit。
- 剩余（本轮实测）：Bangumi 260 部候选里 3,291 条候选仍无可用 desc（多为空/过短/纯制作名单），无本地可补来源；分集 `aired` 缺 4,032 集 / 335 部、简介缺 8,418 集 / 613 部、剧照缺 4,554 集 / 382 部；无 tmdb 577 部。

## 2026-12-24 第二十八轮：用已绑定 Bangumi subject 评分补整部 rating（20 部）

- 开工核实：主仓 `a1597a7`（工作区另有并行任务未跟踪的 `tools/repair_cloud_layout.py`，未触碰）、`builtin_meta` `b9d34547b`；主仓单测 **609** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`，本轮未触碰、未提交。
- 缺口：catalog 1,927 部里 193 部 `rating` 为空；其中 **86 部**已在 `automation/bangumi-state.json` 绑定了 Bangumi subject，但 `sync_bangumi.py` 只在新建作品时写 `rating`，这些作品绑定后从未回填整部评分。
- 新增 `tools/backfill_rating_bangumi.py`（默认 dry-run；`--min-votes 5` / `--limit` / `--refresh` / `--apply`）：
  - 只用 state 里已绑定的 subject，不自行猜 subject；
  - 取 `GET https://api.bgm.tv/v0/subjects/<id>` 的 `rating.score`（0 < score <= 10）与 `rating.total`，要求票数 ≥ 5（1~3 票噪声不采用，跳过 8 部）；
  - 标题兼容守卫 `title_compatible`：规范化（NFKC + 去零宽与标点 + 中文数字转阿拉伯数字）后「相等 / 互相包含 / token 相等 / 最长公共子串 ≥ 6」，拦下绑定错的「给我来个小和尚 → 给我来个小狐狸」；
  - subject 详情缓存 `builtin_meta/.bgm-cache/subject-<id>.json`（已 gitignore）。
- 实测：dry-run 扫描 193 部无评分 → 绑定 subject 86 部 → 接受 **20 部**（其余 58 部 Bangumi 无评分、8 部不足 5 票）；`--apply` 后 catalog 逐字段 diff 仅 **20 个 `rating` 叶子**变化、其它字段与顶层键 0 变化；20 个 `tvshow.nfo` 的 `<rating></rating>` 各写入 1 行（逐文件 1 行增删，XML 全部可解析且 rating 非空）；新增 `provenance/bangumi_ratings.json`（20 条，含 path/work_id/subject/votes/source）。
- 覆盖：整部 `rating` 1,734 → **1,754 / 1,927（缺 173）**；剩余 173 部里 66 部有绑定 subject（58 部 Bangumi 无评分、8 部 <5 票），107 部无绑定 subject。其它缺口本轮复测未变：分集 `aired` 3,295 / 277 部、分集简介 8,418 / 613 部、分集剧照 4,554 / 382 部、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927。
- 单测：新增 `tests/test_backfill_rating_bangumi.py` 15 项（标题规范化/包含/token/LCS/错绑拒绝、评分合法性、票数门槛、已有评分不覆盖、标题不符计数、请求错误跳过、apply 写 catalog+NFO+provenance、已有 NFO 评分不覆盖、缺 `<rating>` 标签时插入 `</plot>` 后、缺 NFO 不致命、幂等）；主仓 **624** 通过（skipped 2），`builtin_meta/automation` 117 通过。
- 提交：`builtin_meta` 本轮数据提交（catalog + 20 NFO + provenance/bangumi_ratings.json）；主仓本轮工具/单测/本记录随本轮 commit。
- 同轮只读：`tools/translate_untranslated.py --root builtin_meta` dry-run 仍有 15 个 `untranslated` 字段待补翻（赛博朋克：边缘行者 2 的 10 集英文简介 + E03 名、世界最强的魔女 S01E12 name/plot、Pupstruction Season 3 title），本轮未执行。

## 2026-12-24 第二十九轮：补翻 catalog 全部 15 条 untranslated 标记文本（残留 STAFF 名单清理）

- 开工核实：主仓 `5bd6338`（另有并行任务未跟踪的 `tools/repair_cloud_layout.py`，未触碰）、`builtin_meta` `86802fa8e`（rebase 到 CI `8f10eb0e0` 之上）；主仓单测 **624** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的 33 个未跟踪 `.sources.json` 与修改态 `automation/video-source-state.json`（rebase 期间备份并于完成后原样恢复），本轮未提交、未改动。
- 缺口：`tools/translate_untranslated.py --root builtin_meta` dry-run 报 15 个 `untranslated` 标记字段（上轮遗留）：`赛博朋克：边缘行者 2` 10 集英文简介 + E03 名 `0+2=1` + 作品简介标记、`世界最强的魔女，就此开始` S01E12 name/plot（日文）、`Pupstruction Season 3` title。
- 代码改动（`tools/translate_untranslated.py`）：① 新增 `strip_staff_block()` —— 正文末尾若出现独立一行 `STAFF`（TMDB 英文简介附带的制作名单，E09 515 字、E10 663 字）先裁掉再翻译，避免把制作名单翻进简介；② `split_source()` 对不含任何 Unicode 字母的文本（如分集名 `0+2=1`）直接判 `ready` 原样保留并清除标记，不再永久滞留待译。`tests/test_translate_untranslated.py` 新增 2 项（STAFF 名单裁切、符号型标题免译），该文件 9 项通过。
- 实测执行：`translate_untranslated.py --root builtin_meta --apply` 写入 **15 个字段 / 14 个文件**（catalog + 13 个 NFO），`pending=0`、`remaining_marked=0`，备份 `translate-untranslated-backup-20261224-074544`（含 manifest）。改前/改后 catalog 逐字段 diff 仅 **26 个叶子**（13 个值变化 + 13 处 `untranslated` 标记移除；其中作品 plot 原已是中文译文，只清标记），其它字段与顶层键 0 变化；13 个 NFO XML 全部可解析、无 `STAFF` 残留。`translation_cache.json` 1,927 → 1,941 条。复跑 `translate_untranslated.py` 输出 `no untranslated markers`、`sync_episode_nfo_plots.py` dry-run 待同步 0。
- 覆盖/复核：catalog `untranslated` 标记 15 → **0**；其它缺口本轮复测未变：分集 `aired` 缺 4,032 集 / 335 部、分集简介缺 8,418 集 / 613 部、分集剧照缺 4,554 集 / 382 部、整部 `rating` 1,754 / 1,927、cast 1,439 / 1,927、fanart 1,174 / 1,927、catalog 有 tmdb 1,350 / 1,927、`.sources.json` 13,694 个（真实路径去重）。
- 同轮只读核实：剩余 173 部无 `rating` 里仅 20 部能在 media-index 查到 AniList 条目，且这 20 个条目 `score_anilist` 全为空 → AniList 评分无可补；cast/fanart/剧照/简介/aired 其他来源此前已穷尽，本轮无新增可补来源。
- 提交：`builtin_meta` `86802fa8e`（catalog + translation_cache + 13 NFO，已推送）；主仓本轮代码/单测/本记录随本轮 commit。


## 2026-12-24 第三十轮：已绑定 Bangumi subject 经 id-map 补 fanart 37 部

- 开工核实：主仓 `dac3a4f`（工作区另有并行任务未跟踪的 `tools/repair_cloud_layout.py`，未触碰）、`builtin_meta` `e223f0cc7`（并行提交「清理点播占位集标题/简介」）；主仓单测 **630** 通过（skipped 2），`builtin_meta/automation` **117** 通过。工作区另有 15 分钟视频来源补齐进程写入的 `automation/video-source-state.json`（修改态）与未跟踪 `.sources.json`（并发提交后仅余少量），本轮未触碰、未提交。
- 缺口：fanart 缺 753 部（上一轮口径）；其中 299 部已绑定 Bangumi subject，此前 `backfill_fanart.py` 只按标题全等匹配 AniList，`backfill_fanart_tmdb.py` 对无 backdrop 的 TMDB 条目无能为力。
- 新增 `tools/backfill_fanart_subject.py`（默认 dry-run，`--apply --workers N --limit N`）：作品只绑**一个** subject → id-map 反查 `bangumi_confidence in {STRONG, OVERRIDE}` 且**唯一**的 AniList 条目 → `index.json` 的 `images.banner` 必须是 `*.anilist.co` 的 https URL → 标题兼容守卫复用 `backfill_rating_bangumi.title_compatible` → `season_year` 与 `year` 差 ≤1 → 条目 `episodes` 非空且作品集数 >0 时要求 作品集数 ≤ 条目集数（在播作品只记已播集数）→ 只处理单季作品、已有 `fanart.jpg` 不覆盖。写 `provenance/media_index_fanart.json`（按 path 去重）。
- 实测：dry-run 候选 **37** 部；跳过 `has_fanart=1174`、`no_subject=448`、`no_banner=176`、`no_mapping=85`、`multi_season=6`、`title_mismatch=1`（「给丑女献花」被标题守卫拦下）。`--apply` 写入 37 张 `fanart.jpg`，共 **6,380,582 字节**，失败 0；回读 37 张均为 JPEG 魔数 `FFD8FF`、provenance 37 条且 0 缺失；复跑 dry-run 待补 **0**。
- 覆盖：fanart 1,174 → **1,211 / 1,927（62.8%）**，缺口 753 → **716** 部（余：`no_subject` 448、`no_banner` 176、`no_mapping` 85、`multi_season` 6、`title_mismatch` 1）。其它缺口本轮实测未变：分集 `aired` 缺 4,032 集 / 335 部、分集简介缺 **8,431** 集 / 617 部（并行进程清理点播占位简介 8,418→8,431）、分集剧照缺 4,554 集 / 382 部、整部 `rating` 1,754 / 1,927、cast 1,439 / 1,927、catalog 有 tmdb 1,350 / 1,927、`.sources.json` 13,694 个（真实路径去重）。
- 单测：新增 `tests/test_backfill_fanart_subject.py` 9 项（唯一 STRONG subject 接受、已有 fanart 跳过、多 subject/无 subject、歧义映射与非 STRONG 忽略、标题/年份拒绝与 ±1 接受、集数冲突与在播集数/缺集数接受、非 AniList 域名拒绝、多季跳过、apply 写文件与 provenance 幂等、非 JPEG 拒绝）；主仓 **639** 通过（skipped 2），`builtin_meta/automation` **117** 通过。NOTICE.md 补充 `provenance/media_index_fanart.json` 来源说明（fanart 的 AniList/TMDB 许可声明原本已覆盖）。
- 提交：`builtin_meta` 本轮数据提交（37 个 fanart.jpg + provenance + NOTICE.md）；主仓本轮工具/单测/本记录随本轮 commit。
- 剩余：fanart 缺 716（无 subject 448、有 subject 但 AniList 条目无 banner 176、id-map 无 STRONG 映射 85、多季 6、标题不符 1）；分集 `aired` 3,295 / 277 部、简介 8,431 / 617 部、剧照 4,554 / 382 部、rating 173 部、cast 488 部、无 tmdb 577 部；`.sources.json` 由 15 分钟补齐进程持续推进。

## 2026-12-24 第三十一轮：TMDB 分集简介补 10 集 + 元数据镜像重发 + 详情页下拉放大统一

- 开工核实：主仓 `7a69cbf`（meta-20261224 已由并行流程发布并更新默认镜像）、`builtin_meta` `4e0cd1981`；工作区保留并行任务未提交的 `app/*.py` 改动与未跟踪 `tools/repair_cloud_layout.py`，本轮未触碰。
- 只读 dry-run 复核剩余缺口：`backfill_aired_tmdb` 0、`backfill_episode_thumbs_tmdb` 0、`backfill_cast_tmdb` 0、`backfill_rating_bangumi` 0、`backfill_fanart_subject` 0、`translate_untranslated` 0、`cleanup_placeholder_plots` 0、`sync_episode_nfo_plots` 0；`backfill_episode_plots_tmdb` 命中 **10 集 / 1 部**（`冷淡的佐藤同学只对我撒娇` S01E01–E10，TMDB 316891，当前在播作品）。
- 补齐：`backfill_episode_plots_tmdb --apply` 写入 10 条中文 `plot`（catalog 逐字段 diff 仅 10 个 `plot` 叶子变化），`provenance/tmdb_episode_plots.json` 251 → **261** 条；`sync_episode_nfo_plots --apply` 同步 10 个分集 NFO 的 `<plot>`，复跑 dry-run 0。分集简介缺 8,431 集 / 617 部 → **8,421 集 / 616 部**；其它缺口未变：aired 3,295 / 277 部、剧照 4,554 / 382 部、rating 1,754 / 1,927、cast 1,439 / 1,927、fanart 1,211 / 1,927、catalog 有 tmdb 1,350 / 1,927。
- 提交：`builtin_meta` `a579284ef`（catalog + 10 NFO + provenance，已推送）。因该提交在 meta-20261224 构建后产生，重新触发 docker.yml 发布 `meta-20261224b`，`build_lpk.py` 默认 `META_IMAGE` 更新为该 tag，主仓同步子模块指针。
- UI 修复：首页轮播与详情页此前都只靠 `object-cover` + 容器高度增长产生“放大”，方形海报会触发缩放而竖版 2:3 海报只露出更多纵向内容，观感不一致。现两处统一改为显式 `translate(-50%,-50%) scale(1 + pagePull / 基础高度)` 的媒体层（以中心四周等比放大），首页/详情页方形与竖版海报实测拉拽放大倍率一致（0.975→1.279、0.848→1.112，+31%），且缩放后媒体层与容器等高无露底。
- UI 修复（季度下拉命名统一）：详情页季度切换原来混用两种名字来源——同一作品内部分季用后端 `library.season_title()` 生成的「作品名 第N季」，独立兄弟作品（如 `胆大党` / `胆大党 第二季`）直接用作品原始标题，导致第一季显示裸标题、第二季带「第二季」。现前端统一走 `seasonLabel()`：裸标题按第 1 季补「第一季」，`第2季/Season 2` 归一为中文「第N季」，两季以上合并/兄弟作品都显示「作品名 第N季」。

## 2026-12-24 第三十二轮：无职转生视频来源根因修复 + 季度下拉命名统一（补记）

- 现象：用户反馈 24h 前就报过的「无职转生没有视频来源」仍未解决。排查：catalog 里 `无职转生 第二季 ～到了异世界就拿出真本事～`（c7b03755ca45，2023，13 集）0 个 `.sources.json`；state 显示 2026-12-23 01:37 扫描过，missing 全 13 集，`retry_after=2026-12-30 01:37`（默认 168h 重试）。
- 根因：`automation/video_sources.py` 的 `collect_work()` 别名循环里 `usable` 只比较集号、不看解析出的季号。mikan 先搜到 `Mushoku Tensei II` 的第三季 S03E13（同集号、不同季），误判为可用而提前退出别名循环，没再尝试后续中文别名 `无职转生 第二季`（mikan 该词有 1–24 集完整单集源），最终候选全被季号过滤 → 0 条。同类问题让 `第2部分` 12 个 sidecar 被写成第三季 1–12 集（误配）。
- 修复：抽出 `resolve_season(work, title, seasons)`（含季号映射、跨季拒绝、无季号旧片拒绝），`usable` 与候选筛选共用；新增回归测试 `test_wrong_season_hit_does_not_stop_alias_search`（automation 12 项通过）。
- 数据：补齐无职转生第二季 13 集 `.sources.json`（mikan/dmhy 候选，13/13，每集 3–4 个来源）；备份后重写第2部分 12 个 sidecar 为正确的第二季 13–24 集来源（内部 E01–E12 对应总集 13–24）；`provenance/episode_sources.json` 同步更新。旧误配文件备份在 scratch `anifin_wuzhuan_part2_backup`。
- 提交：`builtin_meta` `270100bec`（代码+测试+数据+provenance，已推送）。因 UI 季度下拉修复（`9186a68`）与来源修复均在 meta-20261224b 之后，重新触发 docker.yml 发布 `meta-20261224c`，`build_lpk.py` 默认镜像切到该 tag。
- 另：详情季度下拉名字来源不一致原因——同作品多季用后端 `season_title()` 生成「作品名 第N季」，独立兄弟作品用原始 title（第一季常是裸标题、第二季才带季号）；已在前端统一 `seasonLabel()` 归一为「作品名 第N季」，`第2季/Season 2` 转中文、裸标题补「第一季」，已提交 `9186a68`。

## 2026-12-24 第三十三轮：回退详情下拉放大改动 + 元数据层统一季标题（115 部）

- 按用户要求回退：`2525b07`（详情/首页显式媒体层 scale 下拉放大）引入观感回归，已 `61077cb` 回退；`9186a68` 前端 `seasonLabel()` 猜名方案也按用户意见回退（`21a706a`），改为修元数据本身。设备上临时回退到 1.4.0 恢复原缩放，随后向前迭代新包。
- 元数据修复：新增 `tools/fix_split_season_titles.py`（默认 dry-run；同系列分组、有季号兄弟条目时裸标题补「第一季」、`Part N` 归一为中文第N季，保留原目录路径/originaltitle；同步 tvshow.nfo `<title>` + `provenance/season_titles.json`），单测 `tests/test_fix_split_season_titles.py` 3 项通过。对 `builtin_meta` 应用 **115 部**（如 `胆大党 第一季`、`擅长逃跑的殿下 第一季`），提交 `builtin_meta` `5dbd6aa56`。
- 镜像/包：`meta-20261224c` 因含回退前界面已取消；重新触发 `meta-20261224d`（含回退后的缩放、来源修复、季标题数据），`build_lpk.py` 默认镜像改为 `meta-20261224d`，随后打 1.4.3 包安装验证。


## 2026-12-24 第三十二轮：整部作品简介补译中文 454 部（日文 431 + 英文 23）

- 开工核实：主仓 `21a706a`（工作区另有并行任务未跟踪的 `tools/repair_cloud_layout.py`、`tools/fix_split_season_titles.py` 等改动，未触碰）、`builtin_meta` `270100bec`；主仓单测 **674** 通过（skipped 2），`builtin_meta/automation` **117** 通过。`.sources.json` 13,707 个（本轮未干预）。
- 缺口：catalog 1,927 部里有 510 部日本语简介、23 部英文简介（`translate_untranslated.py` 只处理带 `untranslated` 标记的字段，这些未打标记所以一直没译）；另有 37 部简介为空（实测 36 部有 Bangumi subject，但 `/v0/subjects/<id>` 的 `summary` 全为空 → 无来源，保持空）。
- 新增 `tools/translate_work_plots.py`（默认 dry-run，`--apply`；`--restore <manifest>` 按哈希恢复）：
  - 分类守卫 `classify_plot`：无假名的中文 / 含中文段（无假名且 ≥4 汉字的行占 ≥30%）/ 汉字 ≥8 且假名×3 ≤ 汉字（中文译文里夹日文专名）→ `chinese` 不动；平假名 ≥5 或（假名 ≥5 且有汉字）→ `japanese`；无汉字且拉丁字母 ≥15 → `english`。
  - 译文守卫：≥8 汉字、假名×2 ≤ 汉字、非占位、长度 ≥ 原文 15%、与原文不同。
  - 复用 `translate_util.Translator` + `translation_cache.json`；`--apply` 先备份到元数据根目录外（`translate-work-plots-backup-<ts>/`），catalog 只改 `works[].plot`，`tvshow.nfo` 只改 `<plot>`，追加 `provenance/translated_work_plots.json`（按 path 去重），回读校验。
- 实测：dry-run 待译 **455 部**（日文 432 + 英文 23）；`--apply` 写入 **454 部**（日文 431 + 英文 23），catalog 与备份逐字段 diff 仅 **454 个 `plot` 叶子**变化、其它字段与顶层键 0 变化；454 个 `tvshow.nfo` 抽查 60 个 XML 解析一致、除 `<plot>` 外标签 0 变化；provenance 454 条、`translation_cache.json` 1,941 → 2,323 条。复跑 dry-run 仅剩 **1 部**（「胡言乱语的世界情节剧」是日文 MV 制作名单，译文含假名专名被守卫拒绝）。
- 覆盖：作品简介中文可读 **1,889 / 1,927**（含 52 部中+日双语已带中文段），余 1 部日文 + 37 部空（均无来源）。
- 同轮只读核实：分集 `aired` 缺 3,247 集 / 275 部（有 tmdb 仅 27 部）、简介缺 8,421 集 / 616 部、剧照缺 4,554 集 / 382 部、整部 `rating` 1,754 / 1,927、cast 1,439 / 1,927（缺的 488 部里 116 部 TMDB `aggregate_credits` 无 cast；147 部有 Bangumi subject 的角色列表只有 8 部有角色且全部 `actors=[]` → 无配音演员来源）、fanart 1,211 / 1,927、catalog 有 tmdb 1,350 / 1,927。
- 单测：新增 `tests/test_translate_work_plots.py` 16 项（分类：中文/带假名专名的中文/日文/英文/双语跳过/空与占位；译文验收：假名输出/过短/原样/占位拒绝；候选筛选、计划生成与拒绝、apply 写 catalog+NFO+provenance 且幂等、备份在根目录外、restore、缺 tvshow.nfo 容错、dry-run 不写盘）；主仓 **674** 通过（skipped 2，含并行任务新增测试），`builtin_meta/automation` **117** 通过。
- 提交：`builtin_meta` `952121e2e`（catalog 454 plot + 454 NFO + provenance + translation_cache），与并行任务的 `5dbd6aa56`（季标题 115 部）合并为 `f7e9808`（catalog = 季标题 + 454 plot，NFO 各自保留，translation_cache 取并集）；主仓 `e0f8a39`（工具/单测/本记录）+ `8bf65e7`（子模块指针 f7e9808）。
- 剩余：分集 `aired` 3,295 / 277 部、分集简介 8,421 / 616 部、分集剧照 4,554 / 382 部、整部 `rating` 173 部、cast 488 部、fanart 716 部、无 tmdb 577 部（以上均无新可用来源）；作品简介余 1 部日文 MV 名单 + 37 部空。

## 2026-12-24 第三十四轮：TMDB 纠正可疑分集播出日期（34 部 / 471 集）

- 开工核实：主仓 `a9cdd37`（工作区另有并行任务未提交的 13 个 `app/*.py` 等改动与未跟踪 `tools/repair_cloud_layout.py`，本轮未触碰、未提交）、`builtin_meta` `f7e9808cd`（并行 15 分钟来源进程的 `automation/video-source-state.json`、`translation_cache.json` 修改态未提交、未改动）；开工时主仓单测 **674** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 缺口：`sync_episode_nfo_plots.py` 的年份审计里，分集 `aired` 与作品年份对不上的可疑集为 `early` 1,821 + `copy` + `outlier` 182（共 1,915 集，本轮口径），这些日期因可疑既不写 NFO 也未纠正，根因是 catalog 的整季日期抄了系列前作/兄弟季（如 `重来吧、魔王大人！`(2024) 整季是 2019 第一季日期、`诛仙 第二季` 是 2016 日期）。既有 `backfill_aired_tmdb.py` 只补**空缺** aired，且遇到已有日期冲突整季拒绝，无法纠正错误值。
- 新增 `tools/fix_suspicious_aired_tmdb.py`（默认 dry-run，`--apply`，`--restore <backup_dir>`）：只纠正 `classify_aired` 判为 `early/copy/outlier` 的集，口径很严——作品有 `tmdb`、TMDB 名称过 `title_matches`、候选季唯一（集数相等且首播年份等于作品年份）、TMDB 集号集合与 catalog 一致、日期合法且按集号非降序、全部日期年份与作品年份差 ≤1、**非可疑集已有 aired 必须逐集与 TMDB 相同**（`other_conflict` 整季跳过），且当前值仍等于扫描时旧值才改。`--apply` 先备份 catalog 与将改动的 NFO 到元数据根目录外（`fix-suspicious-aired-backup-<ts>/`），同步替换/插入分集 NFO 的 `<aired>`，old→new 记 `provenance/suspicious_aired_fixes.json`。
- 实测（TMDB key 从线上 `/data/config.json` 的 `tmdb.api_key` 经 stdout 直接落 600 权限临时文件注入，未出现在日志/提交）：dry-run 候选 **471 集 / 34 部**（扫描 88 部有 tmdb 的可疑作品，另 5 部 TMDB 404）；`--apply` 写入 catalog 471 条、NFO 471 个、provenance +471，备份目录 `fix-suspicious-aired-backup-20261224-101148`；回读 471 条 catalog 与 provenance 逐条一致（bad=0），471 个 NFO `xml.etree` 全部可解析，抽查 diff 仅 `<aired>` 行变化/插入；复跑 dry-run **0 集**。可疑集 `early` 1,821 → **1,387**、`outlier` 182 → **145**、同日期重复（copy 口径）1,752 → **1,708**。
- 仍未纠正的剩余可疑：有 tmdb 但候选季不唯一/标题不符/TMDB 404 的 54 部（如 `cands_0` 24、`title_mismatch` 23、`404` 5、`other_conflict` 1、`nonmonotonic` 1），以及没有 tmdb id 的 74 部作品。
- 单测：新增 `tests/test_fix_suspicious_aired_tmdb.py` 8 项（可疑集识别、严格校验 4 类拒绝、collect+apply 写 catalog/NFO/provenance 且幂等、备份落在根目录外、restore、并发改动跳过、非可疑/标题不符不产出）；主仓 **682** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 提交：`builtin_meta` `bafccc0eb`（catalog + 471 个分集 NFO + `provenance/suspicious_aired_fixes.json`）；主仓本轮工具/单测/本记录随本轮 commit。

## 2026-12-24 第三十五轮：TMDB 别名（alternative_titles）纠正可疑分集播出日期（14 部 / 244 集）

- 开工核实：主仓 `6cda409`（工作区另有并行任务未提交的 `app/*.py`、`tests/*`、未跟踪 `tools/repair_cloud_layout.py` 等，本轮未触碰、未提交）、`builtin_meta` `bafccc0eb`（并行 15 分钟来源进程的 `automation/video-source-state.json`、`translation_cache.json` 修改态未提交、未改动）；开工时主仓 682 测试通过（skipped 2），`builtin_meta/automation` 118 通过。
- 缺口：上一轮后仍剩 54 部带 `tmdb` 的可疑 `aired` 作品被拒，其中 **23 部**因 `title_mismatch` 整部跳过——实测是 TMDB 主标题用了译名/标点变体（如「公主大人“拷问”的时间到了」↔「公主殿下，“拷问”的时间到了」），而 `/tv/{id}/alternative_titles` 中存在与作品标题规范化后完全一致的别名。
- 代码：`tools/fix_suspicious_aired_tmdb.py` 新增 `fetch_alternative_titles()` 与 `alt_title_matches()`（只用规范化**全等/包含**，不含模糊相似，避免「闇芝居 十期」误配「闇芝居 十三期」）；`collect()` 在主标题不匹配时用别名复核，别名接口失败/404 只记错误不通过；季校验（集数、年份、逐集日期、非可疑集一致）口径不变。新增 4 项单测（别名命中/别名不命中与报错/主标题命中不请求别名/严格规范化）。
- 实测：dry-run 候选 **244 集 / 14 部**（扫描 54 部，5 部 TMDB 404、35 部仍无可用季/证据）；`--apply` 写入 catalog 244 条、NFO 244 个、provenance +244，备份目录 `fix-suspicious-aired-backup-20261224-105903`；复跑 dry-run **0 集**。按 `classify_aired` 复核：可疑集 **1,494 → 1,250**（`early` 1,387 → 1,143，`outlier` 95、`copy` 12 不变）；抽查 207 个 NFO XML 解析与 `<aired>` 一致（0 坏）。
- 受影响 14 部：妖神记 第八季 52、雄兵连3 雷霆万钧 27、小书痴的下克上 领主的养女 24、眷思量之风烟迭起 15、青春猪头少年不会梦到圣诞服女郎 13、最遊記RELOAD -ZEROIN 13、黑执事 -绿之魔女篇- 13、卡片战斗先导者 Divinez Deluxe篇 13、我家大师兄有点靠谱 13、弦音 -连结的一射- 13、百妖谱·司府篇 12、增田幸助剧场 搞笑漫画日和GO 12、辉夜大小姐想让我告白-超级浪漫- 12、战国千年 12。
- 剩余可疑 aired 1,250 集 / 111 部：有 tmdb 但 TMDB 404（5 部）或候选季不唯一/集数年份不符需继续找证据；无 tmdb 的 71 部。
- 单测：主仓 **686** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 提交：`builtin_meta`（catalog + 244 NFO + provenance），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第三十六轮：单集作品 TV 404 的 Movie 回退纠正可疑 aired（5 部 / 5 集）

- 开工核实：主仓 `28793f5`（工作区另有并行任务未提交的 13 个 `app/*.py`/`tests/*`/未跟踪 `tools/repair_cloud_layout.py` 等，本轮未触碰、未提交）、`builtin_meta` `2419e67d6`（并行 15 分钟来源进程的 `automation/video-source-state.json`、`translation_cache.json` 修改态未提交、未改动）；开工时主仓 686 测试通过（skipped 2），`builtin_meta/automation` 118 通过。
- 缺口：上轮复跑 dry-run 仍有 40 部带 `tmdb` 的可疑作品被拒，其中 **5 部**整部 `TMDB HTTP 404`。核实后确认这 5 部是**单集作品（剧场版/OVA）**，其 `tmdb` id 是 TMDB **movie** id（`/movie/{id}` 有真实 `release_date` 且标题一致），而工具只查 `/tv/{id}` → 404 后直接放弃；`backfill_aired_tmdb.py` 的 `movie_fallback` 只补「aired 为空」的集，不覆盖「已有但可疑」的集。
- 代码：`tools/fix_suspicious_aired_tmdb.py` 新增 `movie_fallback()`（仅 全作品 1 集 + 该季 1 集 + 该集可疑 + `/movie` release_date 合法 + 年份与作品年差 ≤1 + `title_matches` 通过 才产出，`tmdb_type=movie`、`tmdb_season=None`），`collect()` 在 detail 抛 404 时走回退（非 404 错误照旧记 error）；provenance 增记 `tmdb_type`；CLI 打印兼容 `tmdb_season=None`（显示 `tmdb movie`）。新增 2 项单测（回退命中并写入 catalog/NFO/provenance；标题不符/年份偏差/日期无效/movie 也 404/多集作品一律不产出）。
- 实测：dry-run **5 集 / 5 部**（扫描 40 部，请求错误 0）：画江湖之天罡 2015-10-08→2023-12-29、中国惊奇先生 2014-02-28→2023-11-30、两人份的证明 2009-01-10→2022-12-23、天体観測 2002-07-02→2023-03-20、秘密的花园 2003-01-19→2023-03-21。`--apply` 写入 catalog 5 条、NFO 5 个（缺 NFO 0）、provenance +5，备份 `fix-suspicious-aired-backup-20261224-114434`；逐条回读 catalog/NFO/XML 解析/provenance 一致；复跑 dry-run **0 集**（扫描 35 部）。可疑 aired 1,250 → **1,245 集**、111 → **106 部**（带 tmdb 40 → 35，无 tmdb 仍 71）。
- 剩余可疑口径（本轮复核）：带 tmdb 35 部里 31 部是 TMDB 季结构与 catalog 对不上（TMDB 把多季并成一季，例：药屋少女的呢喃 第二季 n=24 vs TMDB season1=72、青之箱 sn2 n=11 vs TMDB season1=37）；已试「TMDB 单季集数 = catalog 季集数 ×k 分块」启发式，仅 1 部通过非可疑集比对（药屋），且对上的分块正是被复制的旧错日期 → 证据不足，不采用。另 2 部 title_mismatch（闇芝居 十期 / 武庚纪 第四季 下）、2 部 `season_problem`（aired_conflict / not_monotonic）、71 部无 tmdb（待补 id，无可靠来源）。
- 单测：主仓 **688** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 提交：`builtin_meta`（catalog + 5 NFO + provenance），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第三十七轮：详情长标题换行 + 管理菜单历史季度入口常显 + 选源候选完整换行 + B站番剧匹配兜底

- 用户反馈 4 项：详情长标题（无职转生 第二季副标题）单行硬截断；管理菜单缺少「补全历史季度元数据」（未追番时被 `isFollowed` 隐藏）；“开始追番”弹窗最高分候选说明被后端 `[:70]` 截断；B 站提示未找到剧集但 B 站有全集。
- 修复：① 详情季度标题改为可见 `span`（`whitespace-normal break-words` 允许换行）+ 透明原生 `<select>` 覆盖，选项与箭头对齐；② 管理菜单「历史季度元数据补全」分组/按钮/状态不再要求已追番，常显；③ `/api/channels` 的 `最高分 X · release_title` 不再截断 70 字，完整换行显示；④ `vbili.match_season()` 增加“基础名+季号”兜底匹配（忽略 ～副标题～ 顺序、标点、中文/Season/S 季号写法），搜索关键词自动派生去掉副标题和基础名标题；新增 `tests/test_bilibili_title_match.py` 3 项。
- `builtin_meta` 最新数据 `a52fe16f4`（第三十六轮 TV/Movie 纠正完成）；`meta-20261224e` 已构建但随后 UI 修复落地，统一改发 `meta-20261224f` 并更新默认镜像。

## 2026-12-24 第三十八轮：选源渠道查询超时修复 + 详情标题换行/B站匹配并入 meta-20261224g

- 用户反馈“怎么那么多查询超时”：`/api/channels` 并行查询用 `wait(timeout=5s)`，但 RSS 搜索默认 `search_seconds=25s` 且 `_get()` 重试 3 次（退避 1.2+2.4s），任何慢站/不可达站必然超过 5s 被统一标成「查询超时」；且查询用含 ～副标题～ 的完整标题，命中率低。
- 修复：`engine.search_site`/四个 RSS search 支持 `timeout/retries` 参数；`/api/channels` 渠道评分改为每次 3 秒超时、单次重试（不重试三遍），并自动用「完整标题 → 去副标题 → 基础名」候选搜索；总等待 5s → 8s；新增 `Engine.search_site` 超时透传。
- 合并发布：`meta-20261224f` 因随后又补了超时修复已取消，统一发 `meta-20261224g`（含详情长标题换行、历史季度入口常显、候选完整换行、B站基础名+季号匹配、查询超时修复 + `builtin_meta a52fe16f4` 最新数据）。

## 2026-12-24 第三十九轮：超时/重试参数对齐 + 选源渠道优先读元数据来源（不再从零实时抓）

- 按用户要求调整默认：`timing.network_seconds` 默认 30s→**10s**（数据拉取）；`search_seconds` 默认保持 **25s**（搜索类慢响应）；RSS/HTTP 失败 `_get` 默认重试 3 次尝试（首次 + 重试 2 次）。
- `/api/channels` 评分不再无条件实时抓全部渠道：先读元数据 `.sources.json`（`download_sources.sources_for_work`）按 `source` 统计，已有记录的渠道直接用元数据最高分/候选和条数（`from_metadata`，注记“元数据已有 N 条来源 · 最高分 …”）；没有记录但元数据已有其他来源的渠道显示“元数据未记录该渠道来源”；仅当该作品完全没有元数据来源时才对 RSS 渠道做实时搜索（超时 25s、retries=3、外层等待 `search_seconds*3+10`）。
- 合并发布：`meta-20261224g` 取消，统一发 `meta-20261224h`（含详情标题换行、历史季度入口常显、候选完整、B站匹配、超时/重试与元数据优先选源）。

## 2026-12-24 第四十轮：移植 Ani-RSS Mikan 番剧页查找能力（全字幕组/全分集/磁力）

- 用户反馈 Mikan 上《无职转生》第二季明明有很多字幕组，我们的来源只有 ANi/GJ.Y。核实：旧 `video_sources.py` 只走 `/RSS/Search?searchstr=` 关键词 RSS，只返回最新 100 条且无 Mikan 番剧页全量分组；Ani-RSS 的 `MikanService.search` → `/Home/Search` 找到 bangumiId → `/Home/Bangumi/<id>` 解析 `.leftbar-item` 字幕组与每个 `tbody` 分集行（磁力 `data-clipboard-text`、种子链接、大小、时间）才是全量来源。
- 实现：`builtin_meta/automation/video_sources.py` 新增 `_mikan_html_items/_mikan_entries/_pick_mikan_entry/_mikan_bangumi_items`，按 Ani-RSS 路径抓取番剧页全部字幕组分集并直接解析磁力；`release_season` 补 2期/罗马数字季号；移除“命中一集就停止别名循环”的限制，按站点逐别名聚合全部候选。实测《无职转生 第二季》Mikan 页 13 个字幕组、161 条目，重写 13 集来源后每集 4–16 个候选，覆盖 喵萌奶茶屋&LoliHouse、星空字幕组、爱恋字幕社&漫猫字幕社、Skymoon-Raws、ANi、Lilith-Raws、GJ.Y、北宇治字幕组、桜都字幕组、沸羊羊制作、萌樱字幕组等；提交 `builtin_meta 6bd2dc333`。
- 元数据定时刷新/历史批量尚未改完：`video_sources.py plan()` 默认只处理 `airing.json` 在播作品且 `retry_after` 7 天，导致历史 backlog 不被扫描、cron 多次 eligible=0 / 新增 0 文件；将增加 `--all`/刷新模式并把 cron 切到全量轮转队列。

## 2026-12-24 第四十一轮：并入已完成未提交改动（网盘回退/通知/观看历史/推荐等）

- 用户指出之前已完成的并行改动没带入发布：本轮把工作区中已完成的 `app/config.py`、`metadata/meta_auto.py`、`mcp.py`、`proxy.py`、`quark_offline.py`、`video_manager.py`、`video_store.py`、`download_manager.py` 及对应 tests（含 `tests/test_cloud_fallback_root_cause.py` 6 项）、`tools/repair_cloud_layout.py` 一并提交并入镜像；全量单测 697 项通过（skipped 2）。
- 统一发 `meta-20261224i`（含以上已完成改动 + Ani-RSS Mikan 全字幕组来源 + 无职转生第二季扩充 + 选源元数据优先 + 超时/重试 + UI 修复 + 最新内置数据）。

## 2026-12-24 第四十二轮：Ani-RSS 三平台移植补齐（Mikan/AnimeGarden/AniBT）+ 开始追番弹窗标准化

- `video_sources.py` 新增 AnimeGarden（`POST api.animes.garden/resources` subject=bgmId）与 AniBT（`GET anibt.net/api/anime/groups?bgmId=`）查找；bgmId 从 tvshow.nfo `<bangumiid>` 读取；与 Mikan 番剧页共同作为元数据来源采集器；无职转生第二季已加入 anime_garden 来源。
- `/api/channels` 返回每个平台 `groups`（字幕组、集数、分辨率、10bit、HDR、编码、BDRip/WEB-DL），优先取元数据已有来源，其次实时搜索（25s 超时/重试 2 次/别名查询）。
- 前端开始追番弹窗改为与详情「视频来源」一致的规范布局：横向平台标签切换，切换后逐行显示字幕组 + 1080P/4K/HDR/10bit/HEVC 等标识与数量，选择平台作为追番渠道；同时保留选源分/推荐标识。
- 统一发 `meta-20261224j`；之前取消 meta-20261224i 避免重复构建缺项。

## 2026-12-24 第四十二轮：Bangumi 分集日期纠正可疑 aired（3 部 / 15 集）

- 开工核实：主仓 `b693c57`（工作区有并行进程未提交的 `app/*.py` 等改动，期间并行进程陆续提交到 `9d491fd` / `3b17a42`，本轮未触碰）、`builtin_meta` `a52fe16f4`（期间并行进程提交 `53b093283` Mikan/AnimeGarden 来源采集，`automation/video-source-state.json`、`translation_cache.json` 未提交改动本轮未触碰）；开工时主仓 691 项测试通过（skipped 2），本轮结束后主仓 **705** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 缺口口径（本轮实测）：分集 `aired` 缺 3,247 集 / 275 部；分集简介缺 8,421 集 / 616 部；分集剧照缺 4,554 集 / 382 部；整部 `rating` 1,754 / 1,927（缺 173）；cast 1,439 / 1,927（缺 488）；fanart 1,211 / 1,927（缺 716）；catalog 有 tmdb 1,350 / 1,927（缺 577）。
- 只读 dry-run 复核（无新候选）：`backfill_fanart_tmdb` 0 部（无 backdrop 34、标题不一致 190）；`backfill_cast_tmdb` 0 部（缺 cast 且带 tmdb 116 部）；`backfill_episode_thumbs_tmdb` 0 集（扫描 148 部）；`backfill_fanart` 0 部；`backfill_fanart_subject` 0 部（skipped：no_subject 448 / no_banner 176 / no_mapping 85 / multi_season 6 / title_mismatch 1）。
- 新进展：`sync_episode_nfo_plots` 审计剩余可疑 aired 1,245 集 / 106 部，其中 7 部绑定了 Bangumi subject（67 集）。核实：Bangumi `/v0/episodes` 的 `airdate` 可用，对其中 3 部结构与锚点均自洽的作品可安全纠正 15 集（前两轮 TMDB 工具对它们无法匹配——`Fate/Grand Order 藤丸立香想不明白 第一季` 12 集是 catalog 写成 2026–2027 的 outlier、`是王者啊？ 第六季` 2 集、`Keroro军曹☆` 1 集；`测不准的阿波连同学 第一季`（18 vs 12）、`疾风劲射`（52 vs 26）、`彻夜之歌 第一季`（22 vs 13）结构不符跳过，`龙族 第一季` 锚点冲突跳过）。
- 新增 `tools/fix_suspicious_aired_bangumi.py`（默认 dry-run；`--apply` / `--restore <backup>` / `--cache-dir` / `--refresh` / `--json`）：只用 `automation/bangumi-state.json` 已绑定的**唯一** subject；分集响应复用 `backfill_bangumi_episodes.fetch_episodes/episode_map`（带缓存 `.bgm-cache/episodes`）；守卫：结构（catalog 集号必须都在 Bangumi 分集里，允许 Bangumi 多出未播/整季规划集）、锚点（非可疑且有日期的集至少 1 条且逐集与 Bangumi 完全一致，否则整季跳过）、年份（新日期合法 `YYYY-MM-DD` 且与作品年份差 ≤1）、并发（当前值仍等于扫描旧值才写）；`--apply` 备份 catalog 与 NFO 到元数据根目录外 `fix-suspicious-aired-bangumi-backup-<时间戳>/`，同步写 catalog 与分集 NFO `<aired>`，追加 `provenance/suspicious_aired_fixes_bangumi.json`（按 path/season/episode 去重）。
- 实测 `--apply`：纠正 **15 集 / 3 部**（catalog 逐字段 diff 仅 15 个 `aired` 叶子变化、其它字段与顶层键 0 变化）；15 个 NFO 各只新增 `<aired>` 一行（diff 15 files changed, 15 insertions）；provenance +15；备份 `fix-suspicious-aired-bangumi-backup-20261224-124534`；复跑 dry-run **0 集**（跳过 anchor_conflict=1、structure=3、no_fixable=1）；`sync_episode_nfo_plots` 待同步 0 条，年份可疑跳过 1,245 → **1,230 集**（early 1,138→1,135、outlier 95→83、copy 12），涉及作品 106 → **104 部**。
- 单测：新增 `tests/test_fix_suspicious_aired_bangumi.py` 14 项（可疑集判定、只改可疑集、锚点冲突/缺锚点/缺集结构跳过、Bangumi 多出集允许、年份不符与非法日期拒绝、多 subject 跳过、episode_map 冲突跳过、collect+apply 写 catalog/NFO/provenance 且幂等、并发改动跳过、缺 NFO 计数、restore 还原、NFO 标签替换/插入）；主仓 **705** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 剩余可疑 aired 1,230 集 / 104 部中，Bangumi 侧已无可补（余 4 部有 subject 的结构/锚点不符，71 部无 tmdb/无 subject，31 部有 tmdb 但 TMDB 季结构对不上、2 部 title_mismatch、2 部 season_problem）。

## 2026-12-24 第四十三轮：TMDB 补 14 集分集简介 + Bangumi 子集对齐补 6 集（含译文）

- 开工核实：主仓 `4b0dbcc`、`builtin_meta` `dcc1b31dd`；主仓开工时干净（仅子模块指针）。并行进程在跑 `refill_video_sources.py` + `video_sources.py --all --apply --limit 20`，工作区有它写的未跟踪 `.sources.json` 与 `automation/video-source-state.json`、`provenance/episode_sources.json`、`translation_cache.json` 改动，本轮未触碰、未提交。开工时主仓 705 项通过（skipped 2）、`builtin_meta/automation` 118 项通过。
- 缺口口径（本轮实测）：分集 `plot` 缺 8,421 集 / 616 部；`aired` 缺 3,247 集 / 275 部；`thumb` 缺 4,554 集 / 382 部；整部 `rating` 缺 173 部（1,754 / 1,927）；`.sources.json` 13,879 个（15 分钟来源补齐进程在跑）；`backfill_rating_bangumi` dry-run 0（缺 rating 173 部里 66 部绑定 subject，58 无 score、8 票数不足）；`backfill_bangumi_episodes` 旧口径 0。
- TMDB 分集简介（key 从线上 Anifin `/data/config.json` 的 `tmdb.api_key` 读入 600 临时文件注入，未写入日志/元数据/提交）：`backfill_episode_plots_tmdb.py` dry-run 本轮 **14 集 / 3 部**（扫描 294 部、请求错误 0；之前几轮为 0）→ `--apply` 写 catalog 14 条 + `provenance/tmdb_episode_plots.json` +14（261→275），`sync_episode_nfo_plots.py --apply` 同步 14 个 NFO；备份 `fix-plots-tmdb-backup-20261224-134238`。同轮只读抽样：同一批缺简介作品按 `language=en-US` 取前 40 部，可补 **0 集**（TMDB 对这些作品无英文分集简介）→ 不走英译中路线。
- Bangumi 分集简介：`backfill_bangumi_episodes.py` 原要求 catalog 分集号集合与 Bangumi **完全相等**，24 部「catalog 只列了部分分集」的作品（如 丹道至尊 cat=1 / bgm=168）被整部跳过。新增 `subset_align_ok()`：catalog 分集号 ⊆ Bangumi 时才放行，且必须至少 1 条已填 `aired` 与 Bangumi 逐集完全一致（零冲突）作锚点；多季重号仍由 `work_season_numbers` 拒绝。单测调整/新增 4 项（超集跳过、子集带锚点补齐、锚点冲突跳过、无锚点跳过）。dry-run **6 集 / 6 部**（zh 直写 2 + 译 4）→ `--apply` 写 catalog 6 条（4 条经网关翻译，0 失败）+ `provenance/bangumi_episodes.json` +6（365→371），NFO 同步 6；备份 `fix-plots-bangumi-backup-20261224-134955`。复跑 dry-run 0（align 302 / no_source 3367 / aired_guard 2）。
- 结果：分集简介缺 8,421 → **8,401 集**（616 → **607 部**）；`sync_episode_nfo_plots.py` 待同步 0；复跑 `backfill_episode_plots_tmdb.py` dry-run **0 集**（扫描 288 部，错误 0）、`backfill_bangumi_episodes.py` dry-run **0 集**。
- 单测：主仓 **708** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 提交：`builtin_meta 08e18bbb4`（catalog + 20 个 NFO + 2 个 provenance 文件），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第四十四轮：AniList 日文声优补 cast 14 部 + bangumi-tmdb 补 1 集剧照

- 开工核实：主仓 `6a31f56`、`builtin_meta` `3d4b45f70`；主仓单测 710 项通过（skipped 2），`builtin_meta/automation` 118 项通过。并行进程（15 分钟 `refill_video_sources.py`）仍在写 `.sources.json` / `automation/video-source-state.json` / `provenance/episode_sources.json`（本轮期间 `.sources.json` 13,879→14,147 个），本轮未触碰、未提交。
- 缺口与来源核实（本轮实测）：cast 缺 486 部，其中 114 部有 tmdb（`backfill_cast_tmdb` dry-run 0）、147 部绑 Bangumi（角色无配音演员）、**102 部经 media-index `id-map.json` 唯一映射到 AniList**（tmdb 相等或 bangumi subject + `bangumi_confidence` STRONG）。
- 新增 `tools/backfill_cast_anilist.py`（默认 dry-run；`--apply` / `--limit` / `--media-index`）：按 id-map 映射到 AniList，GraphQL `Page(perPage:25){media(id_in:$ids){characters{s edges{node name voiceActors(language:JAPANESE)}}}}` 批量取日文声优；只补没有 `cast.json` 的动漫；演员字段同 Bangumi 结构（`source=anilist`、`subject_id=anilist id`、`actors[{name,role,image}]`，最多 30 位，名字取 native 优先）；头像下载 `cast/<staff_id>-anilist.webp`（最长边 ≤240 WebP），跳过 AniList `default.jpg` 占位；`provenance/anilist_cast.json` 按 path 去重。
- 实测 `--apply`：102 candidate 里 AniList 有日文声优 **14 部** → 写 14 个 `cast.json` / **85 位演员**（82 条带图；落盘 73 张 `*-anilist.webp`，同一声优跨作品共用；2 条 AniList `default.jpg` 占位、1 条无图按空处理）。回读：`provenance/anilist_cast.json` 14 条，85 条 image 引用文件全部存在（RIFF WebP 校验）。cast 覆盖 1,441 → **1,455 / 1,927**（缺 486 → 472）。注：首次用系统 python3 跑（无 Pillow）头像转码全败，已删 14 个 cast.json 重跑，改用 `/tmp/anifin-work` venv（Pillow 13.0.0）。
- 剧照：`backfill_episode_thumbs_bangumi.py` dry-run 本轮 1 集候选（迪士尼 扭曲仙境 EPISODE of SAVANACLAW S01E01）→ `--apply` 写 1 张 thumb（65,674 B）+ catalog 1 条 `thumb` + `provenance/tmdb_episode_thumbs.json` +1；catalog 逐叶子 diff 仅 1 处 `thumb`。分集剧照缺 4,554 → 4,553。
- 复跑 dry-run 全 0：`backfill_aired_tmdb` 0（扫描 27 部）、`backfill_aired_media_index` 0、`backfill_episode_thumbs_tmdb` 0（扫描 148 部）、`backfill_fanart_tmdb` 0 部、`backfill_cast_tmdb` 0 部（缺 cast 有 tmdb 114 部）、`backfill_fanart_subject` 0 部、`backfill_rating_bangumi` 0 候选、`backfill_bangumi_episodes` 0、`backfill_episode_thumbs` 0（本地库）。
- 单测：新增 `tests/test_backfill_cast_anilist.py` 12 项（id-map 置信度门槛与歧义、native 名优先、`default.jpg` 占位跳过、去重与 30 上限、批查询与 GraphQL 报错、collect tmdb/bangumi 双入口、plan、apply 幂等、头像失败清空、provenance 合并）；主仓 **722** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 缺口更新：cast 1,455 / 1,927（缺 472）；分集剧照缺 4,553 集 / 381 部；分集简介缺 8,401 集 / 607 部；分集 aired 缺 3,295 集 / 277 部；fanart 1,211 / 1,927（缺 716）；no tmdb 577。
- 提交：`builtin_meta b95fb5d46`（14 cast.json + 73 anilist webp + 1 thumb + catalog + provenance 两文件 + NOTICE/REUSE），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第四十五轮：发布 1.4.5（meta-20261224o）

- 汇总自 1.4.4 之后的改动：UI 季度下拉按季号/部分/年份排序、开始追番弹窗平台下拉/锁定背景滚动/字幕组可选并默认推荐/单选中项才允许开始、字幕组评分与质量徽标、元数据三平台来源采集（Mikan/AnimeGarden/AniBT）、AniList cast 与简介/剧照、Bangumi 子集对齐等。
- 全量单测 722 项通过（skip 2），并入 meta-20261224o；LPK 1.4.5 安装到设备。

## 2026-12-24 第四十五轮：TMDB 分集评分补 1,296 集（新工具）

- 开工核实：主仓 `6d8cca8`（工作区仅子模块指针）、`builtin_meta` `b95fb5d46`；主仓单测 722 项通过（skipped 2），`builtin_meta/automation` 118 项通过。`builtin_meta` 工作区有 15 分钟来源补齐进程写的 `automation/video-source-state.json`、`provenance/episode_sources.json` 改动与 578 个未跟踪 `.sources.json`，本轮只提交自己改的文件（未触碰上述路径）。
- 本轮重新核实的缺口（脚本实测，非沿用旧数据）：catalog 1,927 部 / 25,753 集；分集 `rating` 空 **14,091 集**（985 部有缺，其中 567 部带 tmdb id，7,383 集有 aired 日期可做锚点）；分集 `aired` 缺 3,295 / 277 部、`plot` 缺 8,401 / 607 部、`thumb` 缺 4,553 / 381 部；整部 `rating` 缺 173（`backfill_rating_bangumi` dry-run 0：66 部有 subject 但 58 无 score、8 票数不足）；`fanart` 缺 716；`cast` 缺 472；`tmdb` 缺 577；整部简介缺 37。既有分集评分本就来自 TMDB 分集页（episode NFO `<rating>`），分集评分此前没有任何回填工具，属未记录的大缺口。
- 新增 `tools/backfill_episode_ratings_tmdb.py`（默认 dry-run；`--apply` / `--min-votes`（默认 5）/ `--limit` / `--workers` / `--config` / `--json`）：复用 `backfill_episode_thumbs_tmdb` 的 `candidate_seasons` / `choose_tmdb_season`（按 `aired` ↔ TMDB `air_date` 选季，至少 1 集日期相同；同日多集仅集数相等时按集号对应），`match_episode_info` 产出 catalog 集 → TMDB `(vote_average, vote_count)`；只有 `vote_count >= min_votes` 且 `0 < vote_average <= 10` 才采用；评分格式 `%.1f` 去尾 `.0`（8 / 8.4）；只补空缺不覆盖；`--apply` 写 `catalog.json.gz`、分集 NFO `<rating>`（复用 `backfill_rating_bangumi.set_nfo_rating`，本轮顺手给它加了 `</episodedetails>` 锚点）与 `provenance/tmdb_episode_ratings.json`（按 path/season/episode 去重）。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json`（`tmdb.api_key`，600 权限）经 `--config` 读取，未打印、未入库。
- 修 bug：首版 provenance/`items` 里的 `votes` 按 catalog 集号取 TMDB 集，遇到「catalog 拆季 / TMDB 合并整季」的日期偏移（如胆大党 第二季 → TMDB S01E13）会写错票数（28 票写成 50 票）；已拆出 `match_episode_info()` 统一返回匹配到的 TMDB 集信息，并加单测（`test_votes_follow_date_matched_tmdb_episode_not_number`）锁住。
- 实测：dry-run **1,296 集 / 567 部**（请求错误 0）→ `--apply` 写 catalog 1,296 条、分集 NFO 1,296 个（`nfo_skipped` 空）、`provenance/tmdb_episode_ratings.json` 1,296 行（`votes` 最小 5 最大 122）；备份 `fix-episode-ratings-tmdb-backup-20261224-163755/`。验收：catalog 逐叶子 diff **只有 1,296 个 `rating` 叶子变化、原值全为空**（非 rating 或原值非空 0 条），works 数不变；1,296 个 NFO 全部 `xml.etree` 可解析、`<rating>` 恰 1 个、`git diff --stat -- '*.nfo'` = 1296 files changed / 1296 insertions(+)。分集 `rating` 空 14,091 → **12,795**（1,296 集补齐）。
- 剩余核验：`--min-votes 1` 只读 dry-run 还有 2,290 集 / 494 部（票数 1~4，噪声大，本轮不采用）；分集 `rating` 空里的 985 部只有 494 部带 tmdb，其余无 TMDB 分集评分来源。
- 单测：新增 `tests/test_backfill_episode_ratings_tmdb.py` 12 项（评分格式、坏集号跳过、播出日期选季、票数阈值/非法评分、同日多集按集号、缺日期回退集号、无日期证据跳过、offset 情形 votes 对齐、apply 只补空值 + NFO + provenance 幂等、NFO 已有评分不覆盖、`</episodedetails>` 锚点、detail 404 忽略/其它错误上报）；主仓 **734** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 缺口更新：分集 `rating` 缺 12,795 集 / 985 部；分集 `aired` 缺 3,247 集 / 275 部；`plot` 缺 8,401 集 / 607 部；`thumb` 缺 4,553 集 / 381 部；整部 `rating` 缺 173；`cast` 缺 472；`fanart` 缺 716；`tmdb` 缺 577。

## 2026-12-24 第四十六轮：TMDB 补作品 imdb id 314 部（新工具）

- 开工核实：主仓 `9f1047c`（工作区仅子模块指针），`builtin_meta` `c24ac43f3`；主仓单测 **734** 通过（skipped 2），`builtin_meta/automation` **118** 通过。`builtin_meta` 工作区另有来源补齐进程写的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与 600 个未跟踪 `.sources.json`，本轮未触碰、未提交。
- 本轮重新核实的缺口（脚本实测）：catalog 1,927 部 / 25,753 集；`imdb` 只有 749 部（其中 732 部同时有 tmdb）；**缺 imdb 1,178 部，其中 618 部已有 tmdb id**（可经 TMDB `external_ids` 取），560 部连 tmdb 都没有。分集缺口与上一轮一致（`rating` 12,795 集 / 985 部、`plot` 8,401 / 607、`thumb` 4,553 / 381、`aired` 3,295 / 277；整部 `rating` 173、`plot` 37、`tmdb` 577）。
- 新增 `tools/backfill_imdb_tmdb.py`（默认 dry-run；`--apply` / `--limit` / `--workers` / `--config` / `--json`）：每个条目 1 次请求 `/{tv|movie}/{id}?append_to_response=external_ids`（tv 404 回退 movie）；标题守卫＝规范化全等/去季号全等，或规范化后作品标题以 TMDB 标题为前缀（拆季条目 TMDB 只给总条目名，如「石纪元 科学与未来」↔「石纪元」）；年份守卫＝movie 比 `release_date` 年份、tv 比任一分季（含 `first_air_date`）年份，差 ≤1 年（tv 不比集数，TMDB 常把多季合并成 1 季）；imdb 必须匹配 `^tt\d{6,10}$`；只补空缺不覆盖已有值。`--apply` 写 `catalog.json.gz` 的 `imdb`、作品 `tvshow.nfo`/`movie.nfo`（在 `<genre>` 前、tmdb 行后插入 `<uniqueid type="imdb">` + `<imdbid>`）、合并写 `provenance/tmdb_imdb.json`（按 path 去重）。TMDB key 经 `--config /home/abc/.hermes/state/anifin_credentials.json` 读取（`tmdb.api_key`），未打印、未入库。
- 事前验证（不改数据）：在有 tmdb+imdb 的 732 部里随机抽 40 部回查，31 部 id 一致、8 部是标题变体被守卫拦下（值本身一致）、1 部发现既有值冲突；随后全量只读审计 732 部＝**582 一致 / 12 冲突 / 138 标题变体跳过**。12 部冲突里多为「catalog 拆季用该季专属 imdb、TMDB 给整剧 imdb」（如 BLEACH 千年血戦篇 `tt14986406` vs 整剧 `tt0434665`），既有值不动。唯一确证跨作品串号：**`邪神与厨二病少女 X`（tmdb 80713）误写 `tt13706018`（间谍过家家）→ 已改 `tt8400662`**（catalog + tvshow.nfo，备份在 `backfill-imdb-backup-20261224-174554/`）。
- 实测：dry-run **314 部**（请求错误 0）→ `--apply` 写 catalog 314 条、NFO 314 个（`nfo_skipped` 空）、provenance +314；复跑 dry-run 待补 **0**（剩 304 部有 tmdb 的：no_imdb 190 / title_mismatch 85 / year_mismatch 28，另 1 部 URLError 属瞬时错误）。验收：catalog 逐叶子 diff **只有 314 个 `imdb` 叶子、原值全为空**，works 数不变；315 个 NFO（314 + 修正 1）`xml.etree` 全部可解析、`<imdbid>`/`<uniqueid type="imdb">` 各恰 1 个、`git diff --stat -- '*.nfo'` = 315 files changed / 630 insertions(+)。`imdb` 749 → **1,063 / 1,927**。
- 单测：新增 `tests/test_backfill_imdb_tmdb.py` 23 项（标题全等/前缀/无关/空、tv 任一分季年份与超年份拒收、movie 上映年、fetch_card 读 `external_ids`、tv 404 回退 movie、非 404 报错上抛、无 imdb 返回空、classify 五类结果、collect 跳过已有 imdb/无 tmdb、跳过原因计数与报错、limit 截断、apply 写 catalog+NFO+provenance 与插入位置、幂等、无 `<genre>` 时插到闭合标签前、既有 `<imdbid>` 不重复、缺 NFO 仍写 catalog、已有 catalog imdb 不覆盖、provenance 幂等）；主仓 **757** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 缺口更新：`imdb` 缺 864 部（其中带 tmdb 的 304 部被守卫判为无来源/标题不一致/年份不符）；其余缺口同上轮未变。

## 2026-12-24 第四十七轮：media-index 分集标题补 386 集 + TMDB 补 1 部（街角魔族 2丁目）

- 开工核实：主仓 `00b92f5`、`builtin_meta` `174a29d2e`；主仓单测 **757** 通过（skipped 2），`builtin_meta/automation` **118** 通过。`builtin_meta` 工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与 654 个未跟踪 `.sources.json`（期间并行提交 `ecd5690a0` 仅新增 `automation/refresh_existing_sources.py`），本轮未触碰、未提交上述路径。
- 缺口口径（本轮实测，catalog 1,927 部 / 25,753 集）：分集 `name` 为占位标题（第 N 集 / 第 N 话）**5,979 集 / 522 部**；分集 `rating` 缺 12,795 集 / 985 部、分集简介缺 8,401 集 / 607 部、分集剧照缺 4,553 集 / 381 部、分集 `aired` 缺 3,247 集 / 275 部；整部 `rating` 缺 173、`plot` 缺 37、`imdb` 缺 864、`tmdb` 缺 577。
- 新增 `tools/backfill_episode_titles_media_index.py`（默认 dry-run；`--apply` / `--limit` / `--json`）：按 `backfill_aired_media_index.py` 同一套严格口径（单季；tmdb id / Bangumi subject / 标题规范化全等回退；候选唯一；`index.json` 的 `episodes` 等于该季集数且 `season_year` 与作品年份差 ≤1，标题回退须严格同年）读取 media-index `episodes.json` 的每集 `title`，只补 catalog 中空白或占位的 `name`；分集 NFO 的 `<title>` 仅在缺失/占位时同步（XML 转义，已有真实标题不覆盖）；写 `provenance/media_index_episode_titles.json`（按 path/season/episode 去重）。新增 `tests/test_backfill_episode_titles_media_index.py` 9 项（占位判定、NFO 只补占位/无标签插入、tmdb/Bangumi/标题回退、歧义与年份/集数不符跳过、重复集号丢弃、apply 与幂等、无 NFO 仍写 catalog）。
- 实测：dry-run **38 部 / 386 集** → `--apply` 写 catalog 386 个 `name`、386 个分集 NFO `<title>`、provenance 386 行；备份 `backfill-episode-titles-media-index-backup-20261224-183934/`。验收：catalog 逐叶子 diff **仅 386 个 `name` 叶子变化**（原值 100% 为占位，非占位覆盖 0，works/其它字段不变）；`git diff --stat -- '*.nfo'` = 386 files changed / 386 insertions(+) / 386 deletions(-)（每文件只改 `<title>` 一行），386 个 NFO `xml.etree` 全部可解析且 `<title>` 恰 1 个；复跑 dry-run **0**（`placeholder_works` 522→486）。分集 `name` 占位 5,979 → **5,593 集 / 486 部**（`title_candidate_works` 164、`skipped_invalid` 250、`skipped_ambiguous` 4、`skipped_multi_season` 15）。
- 顺手补 TMDB：`backfill_tmdb_from_bangumi.py` dry-run 唯一通过项「街角魔族 2丁目」→ tmdb 88806（title_ratio 1.0、season 2、12 集；`from_media_index`/`from_anilist` 同一候选）→ `--apply` 写 catalog `tmdb` + `tvshow.nfo`（`<uniqueid type="tmdb">`/`<tmdbid>`），`tmdb_ids.json` 已有旧 `search` 候选（同为 88806）未改写；备份 `backfill-tmdb-backup-20261224-1842/`。catalog 逐叶子 diff 仅 1 个 `tmdb` 叶子（空→88806）。`tmdb` 1,351 / 1,927（缺 576）。
- 复跑只读核实：`backfill_tmdb_from_bangumi` / `from_media_index` / `from_anilist` dry-run 现均 **accepted 0**（剩余候选被标题/季结构/年份守卫拒绝）；`backfill_aired_tmdb` 0、`backfill_aired_media_index` 0；media-index 剩余占位标题无可用候选（no_candidate 154 / invalid 250 / ambiguous 4 / multi_season 15），且该批条目 `overview` 基本为空 → 分集简介/剧照仍无可用来源，tvshow 层 TMDB 仍缺 576。
- 单测：主仓 **766** 通过（skipped 2），`builtin_meta/automation` **118** 通过。


## 2026-12-24 第四十八轮：TMDB 分集名称补 280 集（新工具）+ TMDB 补 1 部 imdb

- 开工核实：主仓 `208b2af`（工作区干净）、`builtin_meta` `fb42aae84`；主仓单测 **766** 通过（skipped 2），`builtin_meta/automation` **118** 通过。`builtin_meta` 工作区有 15 分钟来源补齐进程（`refresh_existing_sources.py --apply`，18:37 起）写入的 4,672 个已跟踪修改 + 689 个未跟踪 `.sources.json`，以及 `automation/video-source-state.json`、`provenance/episode_sources.json` 改动，本轮未触碰、未提交。
- 缺口口径（本轮实测，catalog 1,927 部 / 25,753 集）：分集 `name` 占位（第 N 集 / 第 N 话 / Episode N）**5,593 集 / 486 部**，其中 **2,337 集 / 189 部带 TMDB id**（此前只有 media-index 一条标题来源，没有工具走过 TMDB 分集名）；分集 `rating` 缺 12,795 集 / 985 部、`plot` 缺 8,401 集 / 607 部、`thumb` 缺 4,553 集 / 381 部、`aired` 缺 3,247 集 / 275 部；整部 `rating` 1,754、`plot` 1,890、`tmdb` 1,351 / 1,927（缺 576）、`imdb` 1,063 / 1,927（缺 864）。
- 新增 `tools/backfill_episode_titles_tmdb.py`（默认 dry-run；`--apply` / `--limit` / `--workers` / `--config` / `--json`）：只处理带 tmdb 且分集 `name` 为空白/占位的作品；沿用 `backfill_episode_thumbs_tmdb` 的 `candidate_seasons` + `choose_tmdb_season`（按 `aired` ↔ TMDB `air_date` 锚定季，至少 1 集日期相同；同日多集且集数相等时按集号对应；无日期且集数相等按集号）；TMDB 分集名（`language=zh-CN`）必须非空、非占位、中文（`CJK` 且无假名，`・` U+30FB 不算假名）、长度 ≤120；`--apply` 只写占位/空白 `name` 到 `catalog.json.gz`、分集 NFO `<title>`（复用 `backfill_episode_titles_media_index.apply_title_to_nfo`，已有真实标题不动）与 `provenance/tmdb_episode_titles.json`（path/season/episode 去重）。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json`（`tmdb.api_key`）经 `--config` 读取，未打印、未入库。
- 实测：dry-run **280 集 / 189 部扫描（0 错误）** → 备份 `backfill-episode-titles-tmdb-backup-20261224-193545/`（catalog + 280 个 NFO）→ `--apply` 写 catalog 280 个 `name`、280 个 NFO `<title>`、provenance +280。验收：catalog 逐叶子 diff **仅 280 个 `name` 叶子**（原值 100% 占位，非占位覆盖 0，works/其它字段不变）；`git diff --stat -- '*.nfo'` = 280 files changed / 280 insertions(+) / 280 deletions(-)；280 个 NFO `xml.etree` 全部可解析且 `<title>` 恰 1 个；复跑 dry-run **0**（扫描 169 部）。分集 `name` 占位 5,593 → **5,313 集 / 486 → 466 部**。
- 同轮只读核实（无新候选）：`backfill_episode_plots_tmdb` dry-run 0（扫描 288 部 0 错误）、`backfill_episode_ratings_tmdb` dry-run 0（扫描 495 部）、`fix_suspicious_aired_tmdb` dry-run 0（扫描 34 部）、`fix_suspicious_aired_bangumi` dry-run 0（扫描 5 部）。媒体索引 `episodes.json` 对缺 `plot` 作品 `overview` 0 命中、对缺 `thumb` 作品仅 2 集 `still`（无实际补齐意义）。
- 顺手补 TMDB imdb：`backfill_imdb_tmdb.py` dry-run 唯一通过项「街角魔族 2丁目」→ `tt10417572`（tmdb 88806）→ 备份 `backfill-imdb-backup-20261224-194007/` → `--apply` 写 catalog `imdb` + `tvshow.nfo`（`<imdbid>`/`<uniqueid type="imdb">`）+ `provenance/tmdb_imdb.json` +1；catalog 逐叶子 diff 合计 281 个（`name` 280 + `imdb` 1）。`imdb` 1,063 → **1,064 / 1,927**（缺 863）。
- 单测：新增 `tests/test_backfill_episode_titles_tmdb.py` 12 项（中文/假名/占位/超长判定、坏集号跳过、只补占位不改已有标题、同日期多集按集号、无日期按集号、歧义日期无等长跳过、按播出日期选对 TMDB 季、无日期锚点整季跳过、404 不算错误、apply 写 catalog+NFO+provenance 且幂等、已有真实标题的 NFO 不动）；主仓 **778** 通过（skipped 2），`builtin_meta/automation` **118** 通过。

## 2026-12-24 第四十九轮：Bangumi 分集名称补 303 集占位标题（新工具）

- 开工核实：主仓 `6a41b43`、`builtin_meta` `b4d7ffb34`；主仓单测 **778** 通过（skipped 2），`builtin_meta/automation` 118 通过。`builtin_meta` 工作区有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 改动，本轮未触碰、未提交。
- 缺口口径（本轮实测，catalog 1,927 部 / 25,753 集）：分集 `name` 占位 **5,313 集 / 466 部**（按 `第 N 集`/`Episode N` 口径），其中 **133 部 / 1,726 集**在 `automation/bangumi-state.json` 绑定了唯一 subject；另有 35 集是「第一集」这类中文数字占位（此前正则不认）。分集 `rating` 缺 12,795 集 / 985 部、`plot` 缺 8,401 集 / 607 部、`thumb` 缺 4,553 集 / 381 部、`aired` 缺 3,247 集 / 275 部；整部 `rating` 1,754、`plot` 1,890、`tmdb` 1,351、`imdb` 1,064、`cast` 1,455、`fanart` 1,211、`poster` 1,919。
- 新增 `tools/backfill_episode_titles_bangumi.py`（默认 dry-run；`--apply` / `--limit` / `--workers` / `--delay` / `--cache-dir` / `--refresh` / `--json`）：复用 `backfill_bangumi_episodes` 的 `fetch_episodes` / 分集缓存 / `work_season_numbers` / `subset_align_ok`，只处理绑定**唯一** subject 的作品（同作品多 subject 记 `ambiguous_subject` 跳过）；标题取 `name_cn` 优先、其次 `name`，必须非占位且中文（含汉字、无假名/谚文、≤120 字、空白折叠）；只补占位 `name`，绝不覆盖已有真实标题；`--apply` 写 `catalog.json.gz` 的 `name`、分集 NFO `<title>`（复用占位判定，插入/替换都做 XML 转义）与 `provenance/bangumi_episode_titles.json`（按 path/season/episode 去重）。
- 实测：dry-run **303 集 / 20 部**（跳过 对齐 141 / 无来源 1,316 / 歧义 0）→ 备份 `backfill-episode-titles-bangumi-backup-20261224-202711/`（catalog + 303 个 NFO）→ `--apply` 写 catalog 303 条、NFO 303 个、provenance +303。验收：catalog 逐叶子 diff **仅 303 个 `name` 叶子**（原值 100% 为占位，非占位覆盖 0，works/其它字段不变）；`git diff --stat -- '*.nfo'` = 303 files changed / 303 insertions(+) / 303 deletions(-)；复跑 dry-run **0**。分集 `name` 占位 5,313 → **5,010 集 / 451 部**（含中文数字占位合计 5,045 集）。
- 单测：新增 `tests/test_backfill_episode_titles_bangumi.py` 20 项（占位判定含中文数字、中文/假名/谚文/超长、`name_cn` 优先、分集映射与重复集号、只补占位不改真实标题、重复集号整部跳过、catalog 超集跳过、子集 aired 锚点全等才放行、多 subject 歧义、apply 写 catalog/NFO/provenance 与幂等、NFO 缺标签插入与 XML 转义、已有真实 NFO 标题不动、缓存命中不发请求）；主仓 **798** 通过（skipped 2），`builtin_meta/automation` 118 通过。
- 提交：`builtin_meta 484613159`（catalog + 303 个 NFO + provenance），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第五十轮：TMDB backdrop 补 fanart 82 部（分季年份判定修正）+ 占位标题识别补中文数字

- 开工核实：主仓 `1d33834`、`builtin_meta` `484613159`；主仓单测 798 通过（skipped 2），`builtin_meta/automation` 118 通过。`builtin_meta` 工作区有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 改动与未跟踪 `.sources.json`，本轮未触碰、未提交。
- 缺口（本轮实测，catalog 1,927 部 / 25,753 集）：`fanart.jpg` 1,211 / 1,927（缺 716），其中 224 部带 tmdb；`backfill_fanart_tmdb` 旧口径 dry-run 0（`skipped_title` 190 / `skipped_nobackdrop` 34）。分集 `rating` 缺 12,795、`plot` 缺 8,401、`thumb` 缺 4,553、`aired` 缺 3,295、`name` 占位 5,045 集 / 451 部（含中文数字占位 35 集）；整部 `rating` 缺 173、`plot` 缺 37、`tmdb` 缺 576、`imdb` 缺 863、`cast` 缺 472。
- 归因：`tools/backfill_fanart_tmdb.py` 旧口径把作品年份和 TMDB `first_air_date` 直接比。分季作品在 TMDB 只有一个总条目，`first_air_date` 是第一季年份（王者天下 第五季 2024 vs 2012、汉化日记 第四季 2024 vs 2019、武动乾坤 第三季 2022 vs 2019 等），整批被年份守卫拒掉并统计成「标题不一致」。
- 代码：`fetch_card` 额外返回 `years`（首播/上映年 + 各季 `air_date` 年份去重排序）；新增 `card_year_matches()` 任一分季年份与作品年份差 ≤1 即通过，无 `years` 时回退 `year`；`collect` 年份不符单独计入 `skipped_year`（JSON/文本输出同步）；标题仍要求规范化全等/去季号全等，`title_matches` 签名与行为不变（`backfill_imdb_tmdb` 仍复用）。
- 实测：dry-run **82 部**（`skipped_title` 102 / `skipped_year` 6 / `skipped_nobackdrop` 34 / errors 0）→ `--apply` 写 **82 张 `fanart.jpg`**（52,443,348 字节，0 失败），全部 JPEG 魔数校验通过（最小 102,232 B / 最大 1,876,694 B）；`provenance/tmdb_fanart.json` 382 → 464 条（+82）；复跑 dry-run 0。fanart 1,211 → **1,293 / 1,927（缺 716 → 634）**。
- 顺手：`backfill_episode_titles_media_index.is_placeholder_name` 现在也认中文数字占位（「第一集」「第十一集」等）共 35 集 / 4 部（大理寺日志 第二季 12、绝代双骄 18、大理寺日志 第三季 4、婚后日常 1）；TMDB / Bangumi / media-index 三个标题工具 dry-run 仍 0（这 4 部 TMDB zh-CN 分集名本身就是「第一集」类占位，Bangumi/media-index 无候选），并改掉 3 处把「第一集」当真实标题的测试夹具。
- 单测：新增 3 项（`fetch_card` 收集分季年份、`card_year_matches` 用分季年份、`collect` 接受分季条目并把年份不符归 `skipped_year`）+ 占位判定补中文数字用例；主仓 **801** 通过（skipped 2），`builtin_meta/automation` **118** 通过。
- 提交：`builtin_meta`（82 张 fanart.jpg + `provenance/tmdb_fanart.json`），主仓（工具/单测/本记录 + 子模块指针）。

## 2026-12-24 第四十九轮：发布 1.4.5（最终 meta-20261224p）

- 汇总 1.4.4 之后全部改动：UI（季度排序/开始追番平台下拉/锁定滚动/字幕组可选+推荐默认+选中才可点/评分徽标）、三平台来源采集、全量已有 sidecar 刷新 1142 部 +78260 候选、AniList cast、分集 rating/名称/imdb/简介、fanart 82 等。全量单测通过；构建 LPK 1.4.5 安装。

## 2026-12-24 第五十一轮：TMDB 整部评分补 7 部 + Bangumi→TMDB 补 2 张剧照 / 3 集简介

- 开工核实：主仓 `fe76c0b`（工作区有并行 agent 未提交的 `tests/test_api_paths.py` 与 `content/nginx.conf`），`builtin_meta` `eaec094ff`；主仓单测 825 项中 **824 通过（skipped 2，1 error 来自并行未提交的 test_api_paths 新用例）**，新工具 23 项全过；`builtin_meta/automation` 除并行 WIP 的 `test_video_sources` 外 106 项通过（原 118 基线）。
- 缺口（本轮实测，catalog 1,927 部 / 25,753 集）：整部 `rating` 缺 **173 部**（其中 31 部有 tmdb）；分集 `thumb` 缺 4,553 集 / 381 部、分集 `plot` 缺 8,401 集 / 607 部、分集 `aired` 缺 4,032 集 / 335 部、分集 `rating` 缺 12,795 集 / 985 部、分集 `name` 占位 5,045 集 / 451 部；整部 `plot` 缺 37、`tmdb` 缺 576、`imdb` 缺 863、`cast` 缺 472、`fanart` 缺 634。整部 rating 缺口此前有 `backfill_rating_bangumi`（dry-run 0：58 无分 / 8 票少），没有 TMDB 评分回填工具。
- 新增 `tools/backfill_rating_tmdb.py`（默认 dry-run；`--apply` / `--min-votes`（默认 5）/ `--limit` / `--workers` / `--config` / `--json`）：只处理 `rating` 空且带 `tmdb` 的作品；`/tv/{id}` 404 回退 `/movie/{id}`；标题/年份守卫复用 `backfill_imdb_tmdb.title_ok` / `year_guard`；同一 TMDB id 已被其它已评分作品占用时跳过（`shared_tmdb_rated`，避免「非人哉 第二季」已有 Bangumi 6.9 而拆出的两部分被写成 TMDB 8.4）；`vote_count >= min-votes` 且 0 < `vote_average` <= 10；评分 `%.1f` 去尾 `.0`（8.389→8.4、8→8）；`--apply` 写 catalog `rating`、作品 `tvshow.nfo`/`movie.nfo` 的空 `<rating>`（复用 `backfill_rating_bangumi.set_nfo_rating`）与 `provenance/tmdb_ratings.json`。TMDB key 从 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key` 读取，未打印未入库。
- 实测：dry-run **7 部 / 31 部有 tmdb**（跳过 `below_min_votes` 14、`title_mismatch` 6、`shared_tmdb_rated` 2、`year_mismatch` 2，请求错误 0）→ 备份 `backfill-rating-tmdb-backup-20261224-222053/` → `--apply` 写入 7 部：雄兵连3 雷霆万钧 8.1（12 票）、盒中之海 5.5（6 票）、机动战士高达 闪光的哈萨维 喀耳刻的魔女 7.9（38 票）、A Proud Family Wizmas 5.9（21 票）、加菲猫 8.7（6 票）、泰迪熊 7.9（803 票）、常见副作用 第二季 8.5（384 票）。验收：catalog 逐叶子 diff **仅 7 个 `rating` 叶子且原值全空**（works 数不变）；7 个 NFO `xml.etree` 可解析、`<rating>` 恰 1 个；`provenance/tmdb_ratings.json` 7 行。整部 `rating` 缺 173 → **166**（缺的 166 部中 24 部有 tmdb，其余 142 部无 tmdb）。
- 顺手（现有工具补缺口，均先备份 `backfill-episode-thumbs-bangumi-backup-20261224-222144/`）：`backfill_episode_thumbs_bangumi.py --apply` 本轮 dry-run 有 **剧照 2 张 + 中文简介 3 集**（扫描 270 部）→ 写《第一序列 第二季》S01E01/E02 两张 `*-thumb.webp`（55,426 / 37,480 B，RIFF WEBP）与《镇魂街 王国纷争篇》S01E01–E03 中文简介（catalog + `provenance/tmdb_episode_thumbs.json` +2 / `provenance/tmdb_episode_plots.json` +3）；`sync_episode_nfo_plots.py --apply` 把 3 条简介同步进 3 个分集 NFO（年份可疑跳过仍为 1,193）。验收：catalog 本轮第二段 diff 仅 5 个叶子（2 thumb + 3 plot，原值全空）；新增 WebP 头 `RIFF....WEBP`；分集 `thumb` 缺 4,553 → **4,551**、分集 `plot` 缺 8,401 → **8,398**。
- 单测：新增 `tests/test_backfill_rating_tmdb.py` 23 项（评分格式/范围、tv→movie 回退与非 404 上抛、标题/年份守卫、前缀匹配、票数阈值与 `--min-votes`、共享 tmdb 已有评分跳过、collect 跳过已有评分/无 tmdb 与 limit、apply 写 catalog/NFO/provenance 且幂等、已有评分/NFO 评分不覆盖、缺 NFO 仍写 catalog、provenance 去重）；另修正本轮 TMDB key/meta 使用方式（不再只看环境变量）。主仓新增 23 项全过；`builtin_meta/automation` 未改。


## 2026-12-24 第五十二轮：修复 Dockerfile 元数据分层单元测试（829 项全绿）

- 开工核实：主仓 `9c1725d`、`builtin_meta` `1aa7398f8`；主仓工作区有并行任务未提交的 `content/nginx.conf` 与子模块指针，`builtin_meta` 工作区有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json`，本轮只改自己的文件、未触碰未提交其它改动。main 全量单测开工时 **829 项 1 失败**（`test_dockerfile_metadata_copy.test_all_quarter_dirs_covered`），`builtin_meta/automation` 120 项通过。
- 归因：上轮 `9c1725d` 把 Dockerfile 从「逐季度 COPY builtin_meta」改成「COPY build_meta/{static,sources,danmaku} 三层」（CI 先运行 `tools/prepare_meta_layers.py`），旧测试仍按旧布局逐季度核对 `builtin_meta/动漫/<季度>` 的 COPY 行 → 必然全量未覆盖失败，属于测试未随构建方式更新，不是镜像构建坏了。
- 改动：`tools/prepare_meta_layers.py` 抽出可测试函数 `build_layers(src, out) -> dict`（CLI 输出与行为不变）；`tests/test_dockerfile_metadata_copy.py` 重写为 6 项：① Dockerfile 按 static→sources→danmaku 顺序 COPY 到 `/app/builtin_meta/` 且不再直接 COPY `builtin_meta`；② CI workflow 在 docker build 前运行 prepare 脚本；③ `.dockerignore` 排除 `builtin_meta` 但不排除 `build_meta`；④ 合成树上分类计数（static 6 / sources 2 / danmaku 1）、原路径保持、动态文件不落 static、`provenance/` 等未列入 ROOT_FILES 不拷贝；⑤ 重跑幂等且清理残留层文件；⑥ 真实 `builtin_meta/动漫` 季度目录非空且被规则覆盖（浅扫，不落盘复制）。
- 真实数据验证：`python3 tools/prepare_meta_layers.py --src builtin_meta --out <临时目录>` 实跑 9.7s，输出 `static=84924 sources=14490 danmaku=72`；三层合并后无重名冲突，27 个季度目录里 26 个进 static、空目录 `2027年-春季番` 属正常（其下仅空子目录）。
- 单测：主仓 **829** 通过（skipped 2），`builtin_meta/automation` **120** 通过。

## 2026-12-24 第五十三轮：TMDB 整部简介补 4 部作品 plot（新工具）

- 开工核实：主仓 `60459b8`（工作区仅有子模块指针与并行任务改的 `content/nginx.conf`），`builtin_meta` `ae1e23d72`；主仓全量单测 **829** 通过（skipped 2），`builtin_meta/automation` **120** 通过。`builtin_meta` 工作区另有 15 分钟来源补齐进程（`refresh_existing_sources.py --workers 16 --order newest`，23:17 起）写入的 109 个已跟踪修改与未跟踪 `.sources.json`，本轮未触碰、未提交。
- 缺口（本轮实测，catalog 1,927 部 / 25,753 集）：整部 `plot` 缺 **37 部**（其中 7 部带 tmdb）；分集 `rating` 缺 12,795 集 / 985 部、`plot` 缺 8,398 集 / 606 部、`thumb` 缺 4,551 集 / 380 部、`aired` 缺 4,032 集 / 335 部、`name` 占位 5,045 集 / 451 部；整部 `rating` 缺 166、`tmdb` 缺 576、`imdb` 缺 863、`cast` 缺 472、`fanart` 缺 634。
- 只读核实（本轮实测，无新候选）：AniList banner 对缺 fanart 的 634 部中 156 部有 id-map 映射，但只有 **6 部**有 banner（量太少，未做）；AniList `airingSchedule` 对缺 aired 的 18 部映射作品 **0 条**可用（多数国产 2D 无 AniList 排期）；缺 plot 的 37 部里 7 部可映到 AniList，但 description 多为英文短句/HTML 标记（需另译），本轮的 TMDB 通道更干净。
- 新增 `tools/backfill_work_plots_tmdb.py`（默认 dry-run；`--apply` / `--limit` / `--workers` / `--translate` / `--config` / `--json` / `--restore`）：只处理 `plot` 为空/占位且带 `tmdb` 的作品；`/tv/{id}` 404 回退 `/movie/{id}`；标题/年份守卫复用 `backfill_imdb_tmdb.title_ok` / `year_guard`；同一 tmdb id 已被其它已有简介作品占用时跳过（`shared_tmdb_plotted`，拆季条目共用 TMDB 总条目）；只接受中文 overview（含汉字无假名、10–4000 字、非占位）；中文为空但有英文原文的记 `needs_translation`，`--translate` 走 `translate_util.Translator` + `translation_cache.json` 翻译并验收；网络抖动（`RemoteDisconnected`/`IncompleteRead`）重试 3 次；`--apply` 写 catalog `plot`、作品 `tvshow.nfo`/`movie.nfo` 的 `<plot>`（已有非空不动），写盘前备份 catalog 与改动 NFO 到元数据根目录外 `backfill-work-plots-tmdb-backup-<ts>/`（含 manifest.json，`--restore` 可还原）；追加 `provenance/tmdb_work_plots.json`。
- 实测：dry-run **3 部直出 + 1 部待译** → `--translate --apply` 写 **4 部**：闹鬼酒店 第二季 56 字、常见副作用 第二季 50 字、极恶老大 第三季 72 字、MrBeast Lab Season 2 163 字（英文 TMDB overview 经网关翻译）。验收：catalog 逐叶子 diff **仅 4 个 `plot` 叶子且原值全空**（works 25,753 集/1,927 部不变）；4 个 `tvshow.nfo` 各只 +1 行 `<plot>`（`git diff --stat` = 4 files changed, 4 insertions(+)），`xml.etree` 全部可解析且 `<plot>` 恰 1 个；`provenance/tmdb_work_plots.json` 4 行；备份 `backfill-work-plots-tmdb-backup-20261224-234516`。整部 `plot` 缺 37 → **33**。
- 剩余 33 部（本轮核实）：30 部无 tmdb（多为 2026–2027 新番/国产短片，Bangumi/AniList 也无中文简介）；3 部带 tmdb 但无来源——Vikings Versus Cannibals（TMDB 中英文 overview 都为空）、你的友好邻居蜘蛛侠 第二季（TMDB 名「你的好邻居蜘蛛侠」标题守卫不符）、无职转生 第二季 第2部分（与第1部分共用 tmdb 94664，第1部分已有简介）。
- 单测：新增 `tests/test_backfill_work_plots_tmdb.py` 28 项（中文/假名/占位/长度判定、`plot_missing`、fetch_card 读 overview 与分季年份、tv 404 回退 movie、非 404 上抛、zh 空时抓 en overview、title/year 守卫、needs_translation、no_overview/no_tmdb_entry、collect 跳过已有 plot/无 tmdb、shared_tmdb_plotted、翻译候选分离、跳过原因与错误计数、limit、translate_plan 验收与失败、NFO 插在 `</year>` 后/填空 plot/已有 plot 不动/XML 转义/无 year 插到闭合标签前、apply 写 catalog+NFO+备份+provenance 且幂等、不覆盖已有 plot、缺 NFO、restore 还原）；主仓 **857** 通过（skipped 2），`builtin_meta/automation` **120** 通过。
- 提交：`builtin_meta`（catalog + 4 NFO + provenance + translation_cache），主仓（工具/单测/本记录 + 子模块指针）。


## 2026-12-25 第五十四轮：视频来源站点健康度熔断（acg_rip 死站不再逐部等 20s 超时）

- 开工核实：主仓 `7b595a7`（工作区仅并行任务改的 `content/nginx.conf` 与子模块指针），`builtin_meta` `2ee2111d8`；主仓全量单测 **857** 通过（skipped 2），`builtin_meta/automation` **120** 通过。`builtin_meta` 工作区另有 15 分钟来源补齐进程写入的 323 个已跟踪 `.sources.json` 改动与 `automation/video-source-state.json`，本轮未触碰、未提交。
- 问题定位（本轮实测）：`automation/video-source-state.json` 1,026 部里 **881 部**记录 `acg_rip: URLError`。实测 `video_sources.search("acg_rip", ...)` = `_ssl.c:983: The handshake operation timed out`，**每次 20.02s**（单镜像、DNS 可解但 TLS 握手超时）。`collect_work` 对每部作品都会重新探一次该站点，881×20s ≈ 4.9 小时线程时间（16 并发约 18 分钟）纯空等。
- 改动：`automation/video_sources.py` 新增 `SiteHealth`（线程安全、按单次运行隔离）与 `DEAD_AFTER=3`：同一站点本轮内连续 3 次「宿主级」失败（非 `HTTPError` 的 `URLError`/超时/OSError）即标记 dead，后续作品直接跳过并记 `"<site>: skipped_dead_host"`（保留错误印记 → 仍走 6 小时重试，不会被误判成「明确无候选」拉长到 7 天退避；任一成功响应清零计数）。`collect_work(..., site_health=None)` 新增可选参数（不传则行为与旧版完全一致）；`plan()` 每轮建一个 `SiteHealth` 并共享给线程池；`refresh_existing_sources.py`、`local_refresh.py` 各自在入口建一个共享实例；`plan()`/`refresh_existing_sources` 收尾打印 `dead_sites=`。
- 单测：`automation/test_video_sources.py` 新增 3 项（阈值后跳过且 calls=0、成功响应重置连败计数、`plan()` 跨 5 部作品共享熔断：「5 部里只前 3 部真的探测，18 次调用 vs 旧版 30 次」，workers 固定 1 保证确定性）；`builtin_meta/automation` **123** 通过。
- 实测：`refresh_existing_sources.py --root .. --limit 4 --workers 4`（dry-run）输出 `dead_sites=acg_rip`，确认第 3 部之后不再等该站超时；本轮未写任何元数据。
- 本轮缺口复核（catalog 1,927 部 / 25,753 集）：分集 `rating` 缺 12,795 集 / 985 部、`plot` 缺 8,398 集 / 606 部、`thumb` 缺 4,551 集 / 380 部、`aired` 缺 4,032 集 / 335 部、`name` 占位 5,050 集 / 451 部；整部 `rating` 缺 166、`plot` 缺 33、`tmdb` 缺 576、`imdb` 缺 863、`cast` 缺 472、`fanart` 缺 634。只读复核未发现新可用来源：AniList 评分对 166 部缺评分作品仅 2 部有分（百炼飞升录二季 58、兵主奇魂 下 55，量太少不做）；media-index `schedule/*.json` 对 3,295 集缺 `aired` **0 命中**；`episodes.json` 对缺 `plot`/`rating`/`thumb` 仅零星命中（plot 31 / rating 46 / thumb 144 集）；缺 `thumb`/`plot` 的 4,551/8,398 集中大量作品无 AniList/TMDB 映射。分集 NFO→catalog 反向核对：仅 9 集（9 部剧场版）NFO 有 `<plot>` 而 catalog 为空（作品级 plot 已有同文，未改）。
- 这些 NFO/字段反向校验另确认：catalog 引用的 21,202 个 `thumb` 文件 0 缺失；25,744 个配音演员头像（`cast/<id>.webp`）0 缺失；8 部无 poster 的作品均为 2026/2027 未播（其中 4 部有 tmdb）。


## 2026-12-25 第五十五轮：TMDB JSON 拉取共享层（HTTPException 不再击穿整批扫描）

- 开工核实：主仓 `6b832af`（工作区仅并行任务改的 `content/nginx.conf` 与子模块指针），`builtin_meta` `78a1cc988`（工作区有 15 分钟来源补齐进程写入的 `.sources.json` / `automation/video-source-state.json` / `provenance/episode_sources.json` 与未跟踪 `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **857** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 问题（本轮实测复现）：跑 `tools/backfill_tmdb_from_search.py` 全量 dry-run 中途整批崩溃 —— `http.client.IncompleteRead: IncompleteRead(0 bytes read)`（`api.themoviedb.org` 分块响应偶发截断）。根因：各工具自带的 `_get_json` 只捕 `URLError` / `TimeoutError` / `OSError`，而 `IncompleteRead` / `BadStatusLine` / `RemoteDisconnected` 属 `http.client.HTTPException`（不是 `OSError`）→ 原样抛出 `ThreadPoolExecutor.map`，一部作品的网络抖动报废整轮 576 部扫描。
- 改动：
  - 新增 `tools/tmdb_http.py`：`get_json(url, timeout=20, attempts=3, delay=1.0, ua=..., opener=None, sleep=None)` —— `HTTPError` 立即 `RuntimeError("TMDB HTTP <code>")`（不重试，调用方按 "404" 回退 movie 的逻辑不变）；`URLError`/`TimeoutError`/`OSError`/`http.client.HTTPException` 重试 3 次（1s / 2s 退避）后归一成 `RuntimeError("TMDB request failed: <异常类名>")`；UA 可传，不打印 URL 与 key。
  - 6 个 TMDB 工具的 `_get_json` 改为委托 `tmdb_http.get_json(..., ua=UA)`：`backfill_cast_tmdb`、`backfill_episode_thumbs_tmdb`（保留 timeout=25）、`backfill_fanart_tmdb`、`backfill_tmdb_from_bangumi`、`backfill_tmdb_from_media_index`、`backfill_tmdb_from_search`。
  - `backfill_tmdb_from_search.scan`：作品级 `try` 从 `except RuntimeError` 放宽到 `except Exception` 并用 `_label()` 记录 `<类名>: <消息>`，单部作品的意外异常只进 `errors` 不中断整批。
- 单测：新增 `tests/test_tmdb_http.py` 9 项（成功不重试且超时/UA 透传、IncompleteRead 重试后成功、3 次耗尽报 `TMDB request failed: IncompleteRead`、HTTP 404 不重试、URLError 两次退避 1s/2s、BadStatusLine 重试、attempts=1 不重试、自定义 UA、模块 `_get_json` 委托并带自身 UA）+ `tests/test_backfill_tmdb_from_search.py` 2 项（search 抛 IncompleteRead 时整批仍完成且错误含类名；detail 抛 RemoteDisconnected 同样只记错误）；主仓 **868** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 真实验证（全量 dry-run，576 部缺 tmdb 的作品）：`目标 576 部，接受 0，拒绝 576，请求错误 43`（no_match 254 / title_mismatch 176 / season_none 116 / year_or_episodes_missing 22 / season_ambiguous 6 / ambiguous 1 / year_mismatch 1）—— 43 条网络错误全部进 `errors`，整批正常跑完（旧代码即在该处崩掉）。结论：TMDB 搜索通道当前对这 576 部无可用新映射（0 接受）。
- 本轮缺口复核（catalog 1,927 部 / 25,753 集，脚本实算）：分集 `rating` 缺 12,795 集 / 985 部、`plot` 缺 8,398 集 / 606 部、`thumb` 缺 4,551 集 / 380 部、`aired` 缺 4,032 集 / 335 部、`name` 占位 5,045 集 / 451 部；整部 `rating` 缺 166、`plot` 缺 33、`tmdb` 缺 576、`imdb` 缺 863、`cast` 缺 472（1,455/1,927）、`fanart` 缺 634（1,293/1,927）、`poster` 缺 8（1,919/1,927，均为 2026/2027 未播）。
- 提交：主仓 `56535d2`（工具 / 单测 / 本记录）。


## 2026-12-25 第五十六轮：TMDB 传输层换 http.client（keep-alive + gzip），IncompleteRead 清零

- 开工核实：主仓 `50d2444`（工作区有并行任务改的 `content/nginx.conf`，另有子模块指针），`builtin_meta` `78a1cc988`（工作区有 15 分钟来源补齐进程写入的 `.sources.json` / `automation/video-source-state.json` / `provenance/episode_sources.json` 与未跟踪 `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **868** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`（32 位，实测 `GET /3/configuration` 200），未打印、未写盘。
- 问题定位（本轮实测）：上一轮 `tmdb_http` 仍走 `urllib.request.urlopen`，跑 `backfill_episode_ratings_tmdb.py --limit 40 --workers 6` 得 **请求错误 26/40**（`IncompleteRead` / `RemoteDisconnected`）；同一 URL（`/3/tv/60735`、`/3/tv/60735/season/1`）用 curl `--http1.1` 200，用 `http.client.HTTPSConnection` 200、36,362 B（gzip）/177,383 B（原始），只有 `urlopen` 必失败。对照发现 `urlopen` 强制 `Connection: close` → CloudFront chunked 响应在结束标记前被切断（`IncompleteRead(0 bytes read)`）。另外无 `Accept-Encoding` 时同批 10 个 id 仅 **4/10** 成功，加 `Accept-Encoding: gzip` 后 **9/10**。
- 改动：
  - `tools/tmdb_http.py`：默认传输换成 `http.client`（`_fetch_http_client(url, headers, timeout)`，不发 `Connection: close`，返回 `(raw, Content-Encoding)`）；请求统一带 `Accept-Encoding: gzip`，`_decode_body()` 按头解压（非 gzip 原样）；`TRANSIENT` 增补 `EOFError`、`zlib.error`（截断 gzip：`BadGzipFile` 已属 `OSError`）；`opener` 参数保留给测试，HTTP != 200 → `RuntimeError("TMDB HTTP <code>")`（不重试，调用方 404 回退逻辑不变）。
  - `app/tmdb.py`：`_get()` 同样用 `http.client` + `Accept-Encoding: gzip` + 2 次重试（`_fetch_json`），修掉应用内 `tmdb_detail` 大响应必 `IncompleteRead` 的问题（改前 3/3 失败，改后 `ok=True 闪电侠 cast 7 imdb tt3107288`，3.41 s）。
- 单测：`tests/test_tmdb_http.py` +5（请求带 `Accept-Encoding: gzip`、gzip 响应解码、identity 响应仍解析、截断 gzip 重试成功、原 8 项全过）→ 13 项；新增 `tests/test_app_tmdb.py` 6 项（keep-alive/无 `Connection: close` + gzip 头、gzip 解码、`IncompleteRead` 重试、404 不重试、重试耗尽报 `request failed: RemoteDisconnected`、`tmdb_detail` 捕获上游异常返 `ok=False`）。主仓 **878** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 真实验证（本轮）：
  - `backfill_episode_ratings_tmdb.py --limit 40 --workers 6`：错误 26 →（urllib+gzip）13 →（换 `http.client`）**0**，耗时 1m19s，候选 0 集（这 40 部都是新番，TMDB 分集 `vote_count` 普遍 4–7，低于默认 `--min-votes 5`；样例测 `min-votes=1` 时 12 集可得 5.8–6.8）。
  - `backfill_aired_tmdb.py`（27 部）：先前 1 条 `IncompleteRead` → 现在 **0 错误 / 0 候选**，17.9 s。
  - 只读 dry-run 复核：`backfill_episode_plots_tmdb.py --limit 40` → 0 候选 / 0 错误；`backfill_rating_tmdb.py` → 24 部有 tmdb 中 0 候选（`below_min_votes` 14、`title_mismatch` 6、`shared_tmdb_rated` 2、`year_mismatch` 2）；`backfill_work_plots_tmdb.py` → 3 部有 tmdb 中 0 候选（`shared_tmdb_plotted` 1、`no_overview` 1、`title_mismatch` 1）。
- 本轮缺口复核（catalog 1,927 部 / 25,753 集，脚本实算）：整部 `tmdb` 缺 576、`imdb` 缺 863、`rating` 缺 166、`plot` 缺 33；分集 `rating` 缺 12,795、`plot` 缺 8,398、`thumb` 缺 4,551、`aired` 缺 3,295；分集 `name` 占位 regex 实测 5,050 集 / 454 部。
- 提交：主仓（`tools/tmdb_http.py` / `app/tmdb.py` / 两个测试文件 / 本记录）。

## 2026-12-25 第五十七轮：TMDB imdb 补 1 部 + 新增只读缺口审计工具（口径固定）

- 开工核实：主仓 `82b5b1a`（工作区仅并行任务改的 `content/nginx.conf` 与子模块指针），`builtin_meta` `78a1cc988`（工作区有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` / `provenance/episode_sources.json` / `.sources.json` 等，另有未跟踪 `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **885** 通过（skipped 2，含本轮新增 7 项），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`（经 `--config` 传入，未打印、未入库）。
- TMDB imdb 复核（`tools/backfill_imdb_tmdb.py` 全量 dry-run，缺 `imdb` 且带 `tmdb` 的 **304** 部）：接受 **1** 部（金吾卫之风起金陵 2024 / tmdb 254577 → `tt43622007`），跳过 `no_imdb` 189、`title_mismatch` 86、`year_mismatch` 28，请求错误 0（上一轮 http.client 传输层修复后仍稳定）。
- 抽样核实 45 部被拒条目（实测拉 TMDB 详情）：`title_mismatch` / `year_mismatch` 均为真实差异或守卫合理拦截 —— 译名变体且语义偏移（「弱角友崎同学 第二季」↔「弱势角色友崎君」、「和班上第二可爱的女生成了朋友」↔「…女孩子成为了朋友」）、TMDB 条目只到旧季（「更衣人偶坠入爱河 第二季」2025 对 TMDB 仅 2022 一季、「百姓贵族 第三季」2025 对 2023）、真不同作品（「青春猪头少年不会梦到圣诞服女郎」↔「…兔女郎学姐」）、只有日文名（「最強王図鑑」）。结论：不放宽守卫，该批维持跳过。
- 落地（先备份 `backfill-imdb-backup-20261225-031732/`）：`backfill_imdb_tmdb.py --apply --limit 1` 写 catalog `imdb`、作品 `tvshow.nfo`（`<uniqueid type="imdb">` + `<imdbid>`）与 `provenance/tmdb_imdb.json`（`nfo_written=1`、`provenance_added=1`）。catalog 逐叶子 diff 仅 1 处（`/works/1207/imdb`）；`imdb` 1,064 → **1,065 / 1,927**。
- 新增 `tools/audit_meta_gaps.py`（只读、无副作用）：固定口径统计分集 `rating`/`plot`/`thumb`/`aired`/`name_placeholder`（复用 `is_placeholder_name`，含中文数字占位）与作品 `rating`/`plot`/`tmdb`/`imdb` 及磁盘文件 `cast.json`（需 `actors` 非空）/`fanart`/`poster`；`--json` 出快照、`--compare old.json` 打印逐项变化（负=缺口减少）。此前每轮缺口数字都是临时手写脚本，口径与统计范围易漂移（例如手写正则把占位标题数算成 5,050，本工具用官方 `is_placeholder_name` 得 5,045），今后统一以它为准。
- 单测：新增 `tests/test_audit_meta_gaps.py` 7 项（分集占位/缺失计数与涉及作品数、空目录零值、作品级字段+磁盘文件（空 actors 判缺、列表 cast 算有、backdrop 算 fanart）、audit 返回结构、compare 只列变化项、report 覆盖全部指标、CLI `--json` 与 `--compare` 输出 `(-1)`）；主仓 **885** 通过（skipped 2）。
- 本轮缺口快照（`audit_meta_gaps.py`，catalog 1,927 部 / 25,753 集）：分集 `rating` 缺 12,795 集/985 部、`plot` 8,398 集/606 部、`thumb` 4,551 集/380 部、`aired` 3,295 集/277 部、`name_placeholder` 5,045 集/451 部；作品 `rating` 缺 166、`plot` 33、`tmdb` 576、`imdb` 862、`cast` 472、`fanart` 634、`poster` 8（均为 2026/2027 未播）。


## 2026-12-25 第五十八轮：AniList 传输层重试 + TMDB 图片下载截断修复（+1 集剧照）

- 开工核实：主仓 `41aa2d3`（工作区另有并行任务改的 `content/nginx.conf`，未触碰），`builtin_meta` `dab36275e`；主仓全量单测 **885** 通过（skipped 2），`builtin_meta/automation` **123** 通过。`builtin_meta` 工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` / `provenance/episode_sources.json` 与未跟踪 `.sources.json`、`.catalog_hash`，本轮未触碰、未提交。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py`，本轮实测）：分集 `rating` 缺 12,795 集 / 985 部、`plot` 8,398 / 606、`thumb` 4,551 / 380、`aired` 3,295 / 277、`name_placeholder` 5,045 / 451；作品 `rating` 166、`plot` 33、`tmdb` 576、`imdb` 862、`cast` 472、`fanart` 634、`poster` 8。
- 问题 1（本轮实测）：`tools/backfill_cast_anilist.py` 直接崩 —— `RuntimeError: AniList request failed: RemoteDisconnected`。根因：`_post_json` / `_get_bytes` 只捕 `URLError` / `TimeoutError` / `OSError`，而 `http.client.RemoteDisconnected` / `IncompleteRead` 属 `http.client.HTTPException`，且 `fetch_media` 首批失败即抛穿整批（与第五十五/五十六轮 TMDB 同型）。
  - 新增 `tools/anilist_http.py`：`post_graphql()` / `get_bytes()`，`http.client` 传输 + `Accept-Encoding: gzip` + 最多 3 次重试（1s/2s 退避，含 `HTTPException`/`EOFError`/`zlib.error`），HTTP 状态码错误不重试，耗尽归一成 `RuntimeError("AniList request failed: <类名>")` / `"image download failed: <类名>"`。
  - `backfill_cast_anilist.py`：`_post_json` / `_get_bytes` 委托新模块；`fetch_media(..., errors=None)` 新增可选错误列表（传入时单批失败记 `{ids,error}` 并继续，不传保持旧抛错语义）；`plan()` 把批次错误并入 `errors`。
  - 实测：修复前整批崩；修复后 dry-run **88 部映射作品、0 错误、0 部有日文声优**（抽验 22 部有角色条目但 `voiceActors` 全空，属国产 2D 未登日配）→ cast 缺口 472 部无 AniList 来源，不再重试该通道。
  - 单测：新增 `tests/test_anilist_http.py` 8 项（gzip 头与解压、RemoteDisconnected 重试+退避、耗尽归一、截断 gzip 重试、HTTP 状态不重试、URLError 包装、图片重试/错误文案）；`tests/test_backfill_cast_anilist.py` +4 项（批次错误隔离、无 errors 时仍抛、`_post_json` 委托、`plan` 保留其他批次结果）。
- 问题 2（本轮实测）：`tools/backfill_episode_thumbs_bangumi.py --apply` 唯一候选（萤火虫的出嫁 S01E12）写盘失败 —— `image file is truncated (4 bytes not processed)`。复现：`urllib.request.urlopen` 抓 `image.tmdb.org/t/p/w1280/iYioIG3FFlyPzrFCdnGaetUiFz6.jpg` 抛 `IncompleteRead(81544 of 154463 bytes)`，而 `http.client` 同 URL 拿到完整 154,463 B 且 PIL 正常解码（1280×720 JPEG）→ 与第五十六轮同根因，图片链路没跟着改。
  - `tools/tmdb_http.py` 新增 `_fetch_bytes_http_client()` + `get_bytes(url, timeout=30, attempts=2, ...)`：`http.client` + `Accept-Encoding: gzip`，按 `Content-Length` 校验截断（不符抛 `EOFError` 进重试），`max_bytes` 超限抛 `ValueError("image too large")`，耗尽 `RuntimeError("image download failed: <类名>")`。
  - `tools/backfill_episode_thumbs_tmdb.py` 的 `_get_bytes` 改为委托（3 次尝试、`max_bytes=15MB`），`download_still` 默认参数随之生效（`backfill_episode_thumbs_bangumi.py` 复用同一函数）。
  - 实测（`/tmp/afvenv` 的 Pillow 13.0.0 执行 `--apply`）：写入 `动漫/2026年-秋季番/萤火虫的出嫁 (2026)/Season 01/萤火虫的出嫁 - S01E12-thumb.webp`（61,818 B，头 `RIFF....WEBP`）；catalog 逐叶子 diff **仅 1 处**（`/works/762/seasons/0/episodes/11/thumb`，原值为空）；`provenance/tmdb_episode_thumbs.json` 380 → 381。备份 `backfill-episode-thumbs-bangumi-backup-20261225-040743/`（主仓根，含 catalog 与 provenance）。
  - 单测：`tests/test_tmdb_http.py` +8 项（opener 成功与头、HTTP 404 不重试、IncompleteRead 重试与退避、耗尽文案、`max_bytes` 超限、gzip 解压、`http.client` 传输的 Content-Length 截断重试与 429 不重试）。
- 缺口更新：分集 `thumb` 缺 4,551 → **4,550 集 / 379 部**；其它不变（`rating` 12,795、`plot` 8,398、`aired` 3,295、`name_placeholder` 5,045；作品 `rating` 166 / `plot` 33 / `tmdb` 576 / `imdb` 862 / `cast` 472 / `fanart` 634 / `poster` 8）。
- 只读核实（本轮，均无新候选）：`backfill_episode_ratings_tmdb.py --limit 80` 0 候选 0 错误；`backfill_fanart_tmdb.py` 142 部有 tmdb 缺背图 → 标题不符 100 / 无背图 34 / 年份 6 / 错误 2，0 候选；`backfill_episode_thumbs.py`（本地媒体库）0 候选；`backfill_episode_thumbs_bangumi.py` 268 部里仅上述 1 集；本地 NFO→catalog 反向核对（评分/播出日/标题/简介）除 9 集 `<plot>`（作品级已有同文）外 0 命中；catalog 中文文本里的假名均为专有名词，非未翻译。
- 测试：主仓 **905** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 1 张剧照 + provenance），主仓（`tools/anilist_http.py`、`tools/tmdb_http.py`、`tools/backfill_cast_anilist.py`、`tools/backfill_episode_thumbs_tmdb.py`、3 个测试文件、本记录 + 子模块指针）。

## 2026-12-25 第五十九轮：TMDB Movie 回退补单集作品分集简介 29 部（含 22 NFO 同步）

- 开工核实：主仓 `f31eeaf`（工作区仅并行任务改的 `content/nginx.conf` 与子模块指针），`builtin_meta` `4274075ab`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json`/`.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **905** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`（`--config` 传入，未打印未入库）。
- 归因：`tools/backfill_episode_plots_tmdb.py` 只看 `/tv/{id}` 分季，TV 404 直接当无候选跳过 → 单集剧场版（`tmdb` 实为 Movie 条目）分集 `plot` 长期缺失。实测这类作品 48 部，其中 32 部 `/movie/{id}` 有中文 `overview`。
- 改动 `tools/backfill_episode_plots_tmdb.py`：`collect()` 新增 `movie_fn`（仅默认 detail_fn 时默认 `backfill_aired_tmdb.fetch_movie`）；`/tv` 404 时走 `movie_fallback()`（复用 `backfill_aired_tmdb.title_matches` 标题守卫、上映年与作品 year 差 ≤1、总集数/待补季均恰 1 集、`acceptable_plot()` 中文非占位校验）；条目带 `tmdb_type: "movie"`、`tmdb_season: None`；`merge_provenance()` 对 movie 行记 `tmdb_type`；非 JSON 输出兼容 `tmdb_season=None`。
- 实测（`backfill_episode_plots_tmdb.py --apply`，288 部扫描）：候选 **29 集 / 29 部**（全部 `tmdb_type=movie`，均已有剧集 NFO），写 catalog `plot` 29 条；备份 `backfill-episode-plots-movie-backup-20261225-052109/`（catalog + provenance + 29 NFO）。验收：catalog 逐叶子 diff **仅 29 个 `plot` 叶子且原值全为空**；`provenance/tmdb_episode_plots.json` 278 → 307 行（+29，movie 29 行）；复跑 dry-run 0 候选无误写。
- NFO 同步：`sync_episode_nfo_plots.py --apply` 写 **22 张 NFO** `<plot>`（22 files changed, 22 insertions, 18 deletions — `<plot />` 空标签替换为文本）；另 7 张 NFO 已有 `<plot>` 未覆盖（5 张与新 catalog 文本一致；鬼灭之刃剧场版 无限列车篇 / 无限城篇 保留原有更简短文案，工具设计只补空不覆盖）。
- 缺口更新（`audit_meta_gaps.py --compare`）：分集 `plot` 8,398 → **8,369 集 / 606 → 577 部**；其它不变（`rating` 12,795、`thumb` 4,550、`aired` 3,295、`name_placeholder` 5,045；作品 `rating` 166 / `plot` 33 / `tmdb` 576 / `imdb` 862 / `cast` 472 / `fanart` 634 / `poster` 8）。
- 只读复核（本轮无新候选）：`backfill_bangumi_episodes.py --limit 30` 0 候选（align 302 / no_source 3,364）；`fix_suspicious_aired_tmdb.py` 扫描 34 部 0 候选；`backfill_cast_tmdb.py --limit 80` 0 候选；`sync_episode_nfo_plots.py` 待同步 0（年份可疑仍 1,193：early 1,135 / copy 12 / outlier 46）；`translate_untranslated.py` 无未翻译标记；`audit_duplicate_episodes.py` 0 组重复。TV 路径本轮全量 dry-run 0 候选（288 部，先 7 条 SSLEOF 重试后 apply 轮 0 错误）。
- 单测：`tests/test_backfill_episode_plots_tmdb.py` +6 项（单集 Movie 回退写入 catalog/正确 NFO、多集作品拒绝回退、标题/年份守卫、中英文/空简介拒绝、movie 报错上报与 404 忽略、provenance 记 `tmdb_type`）；主仓 **911** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 22 NFO + provenance），主仓（工具/单测/本记录 + 子模块指针）。


## 2026-12-25 第六十轮：TMDB 分集剧照补 1 集（铁旅！meet with 铁道少女 S01E12）+ 测试等待加固

- 开工核实：主仓 `f8b99c5`（工作区仅并行任务改的 `content/nginx.conf`，本轮未触碰），`builtin_meta` `ca52b1c20`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json`/`.catalog_hash`，本轮未触碰、未提交）；主仓全量单测首跑 911 项中 `test_timing.test_invalidation_during_scan_discards_old_result` 偶发失败一次（第二轮等待仅 1s 预算，机器有并行进程时后台线程未调度完即断言），其余全过；`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py`，本轮实测）：分集 `rating` 缺 12,795 集/985 部、`plot` 8,369/577、`thumb` 4,550/379、`aired` 3,295/277、`name_placeholder` 5,045/451；作品 `rating` 166、`plot` 33、`tmdb` 576、`imdb` 862、`cast` 472、`fanart` 634、`poster` 8。
- 分集剧照复核（`backfill_episode_thumbs_tmdb.py` 全量 dry-run）：147 部扫描得 **1** 候选 —— 铁旅！meet with 铁道少女 S01E12（tmdb 302020 / TMDB S01 / `/vpWgTgrLZT2ZAFpQwjBCJEqUgND.jpg`），4 条 `SSLEOFError` 请求错误（修仙者大战超能力、火、你还是不懂群马～令和版～、GROTESQQQUE -怪诞-）；随后复跑 146 部 **0 候选 0 错误**，确认无遗漏候选。
- 落地（先备份 `builtin_meta/../backfill-episode-thumbs-tmdb-backup-20261225-0607/` 的 `catalog.json.gz` + `provenance/tmdb_episode_thumbs.json`）：`--apply` 写入 `.../Season 01/铁旅！meet with 铁道少女 - S01E12-thumb.webp`（30,092 B，RIFF WEBP 1280×720）；catalog 逐叶子 diff **仅 1 处**（`/works/779/seasons/0/episodes/11/thumb` 空 → `Season 01/铁旅！meet with 铁道少女 - S01E12-thumb.webp`）；`provenance/tmdb_episode_thumbs.json` 381 → **382** 行；缺口 `thumb` 4,550 → **4,549 集 / 379 → 378 部**。
- 分集标题只读复核（本轮无候选）：`backfill_episode_titles_tmdb.py` 158 部 0 候选 0 错误；`backfill_episode_titles_media_index.py --limit 2000` 占位 451 部/候选作品 164 部最终 0 采用（invalid 231 / no_candidate 153 / multi_season 15）；`backfill_episode_titles_bangumi.py --limit 60` 0 候选（align 141 / no_source 1316）。
- 测试加固：`tests/test_timing.py` 两处等待 `_SCAN["on"]` 的循环 100 → 500 次（1s → 5s）并 `assertFalse(..., "后台扫描未在 5s 内结束")`，避免并行进程负载下假失败。主仓全量单测 **911** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 1 张剧照 + provenance），主仓（test_timing 加固 + 本记录 + 子模块指针）。

## 2026-12-25 第六十一轮：bangumi-tmdb 集数偏移修正 迷你幼女战记2 串味的分集元数据（TMDB S0 E18–29）

- 开工核实：主仓 `642d69c`（工作区仅并行任务改的 `content/nginx.conf`，未触碰），`builtin_meta` `e2ba8c8f6`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **911** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`（`--config` 传入，未打印未入库）。
- 问题（本轮实测）：`迷你幼女战记2`（work `8ea54c732578`，Bangumi 658254，TMDB 69346）12 集的分集标题/简介/剧照全是 2017《幼女战记》第一季内容（莱茵的恶魔…）——`bangumi_tmdb.json` 的规则明确该 Bangumi 条目应映射 **TMDB 69346 第 0 季（特别篇）第 18–29 集**（`episodeStart=18`），而此前按 catalog 季号直达 `/season/1` 抓到了本篇 S1；aired 已被第 34–36 轮日期修正改成 2026-07-08..09-23（与 TMDB S0 E18–29 一致）。实测 TMDB S0 E18–29 有中文名（`迷你幼女战记2 #01/#02…`）、中文简介 11 条（E29 无简介且名是占位「第 29 集」）与 12 张剧照。
- 新增 `tools/backfill_episode_tmdb_offset.py`：读 `builtin_meta/bangumi_tmdb.json`（open-ani/bangumi-tmdb 投影）的 `bangumiId→rules[start,end,episodeStart,season,tmdbId]` 与 `automation/bangumi-state.json` 的 subject→work 绑定，catalog 第 `ep` 集 → TMDB 第 `episodeStart + (ep - start)` 集。安全口径：单季作品、集号严格等于规则区间、规则唯一且 `tmdbId == work.tmdb`、规则确有偏移（`season≠季号` 或 `episodeStart≠start`）、目标季逐集取得到、catalog `aired` 与 TMDB `air_date` 非空项全部相等（≥1 集），数据与目标完全相同则跳过（`unchanged`），已有 offset 修复记录则跳过（`already_fixed`，`--refresh` 可重跑）；`--apply` 先备份 catalog + 作品目录 + 4 个 provenance 文件。写入 catalog `name/plot/aired/thumb`、NFO `<title>/<plot>/<aired>`、剧照 WebP（沿用 `-tmdb.webp` 命名），并记 `provenance/tmdb_episode_{plots,titles,thumbs}.json` + 新文件 `provenance/tmdb_season_offset_fixes.json`。TMDB 占位名回落「第N集」，非中文简介不接受（清空）。
- 全量 dry-run 候选 8 部 / 122 集：除迷你幼女战记2 外，文豪野犬 汪！第二季 / 胶囊计划 奇迹 / 狂王 第2季 / 熊出没之神奇宝物 第二季 4 部已与目标完全一致（unchanged）；黑暗学院 第二季 仅占位标题空格差、闹鬼酒店 第二季 标题英文→中文、赛博朋克：边缘行者 2 现有中文译文与 TMDB zh-CN 不同 —— 本轮**只** `--work-id 8ea54c732578 --apply`，其余不动。
- 实测落地（备份 `backfill-tmdb-offset-backup-20261225-0706/`）：12 集全部重写 —— 标题 `迷你幼女战记2 #01..#11`（第 12 集 TMDB 名占位 → `第12集`）、简介 11 条中文（第 12 集 TMDB 无简介 → 清空旧错简介）、12 张剧照重新下载（30–41KB WebP，头部 `RIFF…WEBP`）、12 个 NFO `<title>/<plot>` 同步、aired 保持 2026-07-08..09-23；catalog 逐叶子 diff 仅 24 处（name 12 + plot 12），无其它作品字段变化；provenance 新增 12 行（plots/titles/thumbs）+ 1 条 offset fix。
- 缺口（`audit_meta_gaps.py`，本轮实测）：plot 8,369 → **8,370** 集 / 577 → 578 部、name_placeholder 5,045 → **5,046** 集 / 451 → 452 部（清掉错误内容后按口径计缺失，属预期）；其他不变：分集 rating 12,795、thumb 4,549、aired 3,295；作品级 rating 166 / plot 33 / tmdb 576 / imdb 862 / cast 472 / fanart 634 / poster 8。
- 只读复核（本轮均无新候选）：`backfill_fanart_subject.py` 0 部（has_fanart 1293 / no_subject 425 / no_banner 130 / no_mapping 72 / multi_season 6）；`backfill_rating_bangumi.py` 0 候选（无评分 54 / 票数不足 8）；`backfill_aired_media_index.py` 0 部 / 0 集；media-index 对缺失集逐集核（79,442 集含 overview 35,958 / still 45,193 / air 77,404）无可补新候选（与 catalog 同源）；`sync_episode_nfo_plots.py` 待同步 0（年份可疑跳过 1,193＝early 1,135 + copy 12 + outlier 46）。
- 单测：新增 `tests/test_backfill_episode_tmdb_offset.py` 9 项（偏移映射与占位回落/清空、identity 忽略、日期不符跳过、tmdb 不符/多规则跳过、完全一致跳过、区间不覆盖跳过、非中文简介拒绝、apply 写 catalog/NFO/剧照/provenance 与二次 `already_fixed`、备份目录）；主仓 **920** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 12 NFO + 12 剧照 + 4 provenance），主仓（新工具/单测/本记录 + 子模块指针）。

## 2026-12-25 第六十二轮：同日多集等组对齐 + 跳过 offset 修正作品（防止跨季错写标题/简介）

- 开工核实：主仓 `3c00d37`（工作区仅并行任务改的 `content/nginx.conf`，未触碰），`builtin_meta` `1a5615ef4`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **927** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py` 实测，与上轮一致）：分集 `rating` 12,795 集 / 985 部、`plot` 8,370 / 578、`thumb` 4,549 / 378、`aired` 3,295 / 277、`name_placeholder` 5,046 / 452；作品 `rating` 166、`plot` 33、`tmdb` 576、`imdb` 862、`cast` 472、`fanart` 634、`poster` 8。
- 缺口定位（本轮实测）：分集 `plot` 缺 4,383 集涉及 **260 部带 `tmdb` id 的作品**（另 318 部无 tmdb）。抽样 `隐世宗门掌教`（tmdb 250183，catalog 52 集缺 45）与 `神龙星主`（tmdb 244046，48 集缺 44）：catalog `aired` 与 TMDB 播出日期**逐日成组一致**（49/49、45/45 组组内集数相等），但 TMDB 该季 67 / 48 集的 `zh-CN` 简介分别只有 **7 / 4 条**（`zh-TW`/`zh-HK`/`en-US` 均 0 条）；`洪荒灵尊`（tmdb 235017）60 集有 43 条中文简介。→ 这 260 部的 plot 缺口是 TMDB 自身缺内容，不是我们的匹配问题。
- 改动 1（对齐口径补一条）：`tools/backfill_episode_plots_tmdb.py` / `tools/backfill_episode_titles_tmdb.py` 的 `map_missing_plots` / `map_missing_titles` 原先只有「整季集数相等」才在同日多集时按集号对应，其余整组放弃（同日放出多集的国产动画常见，且 TMDB 季常多出 catalog 未收录集）。新增：**整季集数不等、但该日期下两侧集数相等时，按集号升序在该组内一一对应**；组内集数不等 / catalog 无日期仍一律跳过（宁缺毋滥）。
- 改动 2（跨季错写隐患，本轮实测发现）：`backfill_episode_titles_tmdb.py` 全量 dry-run 唯一候选是 `迷你幼女战记2` S01E12 → 取自 **TMDB S2《幼女战记Ⅱ》(2026)** 的标题「出口」（`choose_tmdb_season` 因该季 12 集与 catalog 等集数优先选它）。该作品第 61 轮已按 bangumi-tmdb 规则锁定 TMDB **S0 E18–29**（《迷你幼女战记》SHORT），若写入会把另一部作品的标题塞进占位集。新增 `offset_fixed_paths(root)`：两个工具都跳过 `provenance/tmdb_season_offset_fixes.json` 记录在案的作品（此类作品的 catalog 季/集号与 TMDB 有意错开）。
- 单测：`tests/test_backfill_episode_plots_tmdb.py` 14 → **18** 项（同日成组等集数映射、组内集数不等跳过、catalog 无日期不猜、offset 修正作品跳过）；`tests/test_backfill_episode_titles_tmdb.py` 12 → **15** 项（同日成组映射、组内集数不等跳过、offset 修正作品跳过）；两模块 33 项通过；主仓全量 **927** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 复跑核实：`backfill_episode_titles_tmdb.py` 158 部 → **0 候选**（修前 1 个误配已拦掉）；`backfill_episode_plots_tmdb.py` 259 部 → **0 候选**（5 条 `SSLEOFError` 瞬时请求错误，`tmdb_http` 已重试，不影响结论）。
- 同轮只读核实（均无新候选）：`backfill_cast_tmdb.py`（缺 cast 且有 tmdb 109 部 → 0）；`translate_untranslated.py` 无未翻译标记；`scan_missing_works.py` `stale_tmdb=11`（其中 3 有同名作品）`dead_state=0 missing_dirs=0`；catalog 分集剧照引用与 `cast.json` 头像文件引用**0 缺失**。
- 结论：分集 plot/thumb/rating/aired 与作品 rating/cast/fanart 的剩余缺口在本轮所有既有来源（TMDB / Bangumi / AniList / media-index / 本地 NFO 反查 / Fribb 偏移）实测均无新候选 —— 除 TMDB 自身没有内容的情况外，只能等上游补数据或引入新来源。
- 提交：主仓（`tools/backfill_episode_plots_tmdb.py`、`tools/backfill_episode_titles_tmdb.py`、两个测试文件、本记录）。`builtin_meta` 本轮无改动（工作区改动均为并行进程产出）。


## 2026-12-25 第六十三轮：TMDB alternative_titles 补 fanart 35 部

- 开工核实：主仓 `d833d9e`（工作区仅并行任务改的 `content/nginx.conf`，未触碰），`builtin_meta` `1a5615ef4`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json`、`provenance/episode_sources.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **946** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py` 实测）：分集 `rating` 12,795 集 / 985 部、`plot` 8,370 / 578、`thumb` 4,549 / 378、`aired` 3,295 / 277、`name_placeholder` 5,046 / 452；作品 `rating` 166、`plot` 33、`tmdb` 576、`imdb` 862、`cast` 472、`fanart` 634、`poster` 8。
- 缺口定位（本轮实测）：缺 `fanart.jpg` 且带 `tmdb` 的 142 部全部被标题守卫拦下（上轮 `skipped_title` 100）。逐个拉详情 + `/alternative_titles` 实测：**35 部**有别名命中（22 部规范化全等、13 部去季号后全等），另 34 部 TMDB 无 backdrop、6 部年份差 >1、67 部别名也不符。旧代码只比 `name/title/original_name/original_title`，译名差异（「忍者与极道」↔「忍者和极道」、「雀魂 PONG☆」↔「雀魂」、「足球小将」↔「队长小翼」、「鬼灭之刃剧场版 无限列车篇」↔「鬼灭之刃：无限列车篇」）被误判成「不是本作」。
- 代码（`tools/backfill_fanart_tmdb.py`）：详情请求改为 `append_to_response=alternative_titles`（1 次请求拿齐，HTTP 数不增加）；新增 `alt_names(data)` 解析（TV 用 `results`、Movie 用 `titles`，空标题忽略）；`fetch_card` 返回 `alt_names`；`collect` 标题判定改为「主名命中 → `title_source=name`，否则别名命中 → `title_source=alt_title`，两者皆不中才 skipped_title」；`write_provenance` 仅对别名命中行追加 `"title_source": "alt_title"`；CLI/JSON 输出新增「靠别名命中」计数与 `title_source`。标题规范化、去季号、年份守卫（首播年或任一分季年 ±1）口径均未放宽。
- 落地（先备份 `backfill-fanart-alt-title-backup-20261225-100442/` 的 `catalog.json.gz` + `provenance/tmdb_fanart.json`）：dry-run 35 部 → `--apply` 写入 **35 张 `fanart.jpg`**（23,612,452 字节，0 失败，最小 115,179 B / 最大 2,103,384 B），全部 `FF D8 FF` JPEG 魔数校验通过、无 `.part` 残留；`catalog.json.gz` 与备份**逐字节相同**（本工具不改 catalog）；`provenance/tmdb_fanart.json` 464 → **499** 行（35 行带 `title_source=alt_title`）。验收：`find -name fanart.jpg` 1,293 → **1,328**；`audit_meta_gaps.py` fanart 缺 634 → **599 部**，其余指标不变。
- 单测：新增 6 项（`fetch_card` 收集 TV results 别名且带 `append_to_response`、Movie titles 别名、`alt_names` 忽略缺失块/空标题、`collect` 别名命中记 `alt_title` 且不相关别名仍 rejected、主名命中记 `name`、provenance 仅别名行写 `title_source`）；`tests/test_backfill_fanart_tmdb.py` 24 项通过；主仓全量 **952** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 同轮只读复核（均无新候选）：TMDB id 补写四通道全量 dry-run —— `backfill_tmdb_from_ids`（199 候选）/ `backfill_tmdb_from_bangumi`（91）/ `backfill_tmdb_from_media_index`（79）/ `backfill_tmdb_from_anilist`（95）**全部接受 0**（拒因 season_none / title_mismatch / season_ambiguous）；`backfill_bangumi_episodes` 全量 dry-run 0 候选（对齐 303 / 无来源 3,362 / 日期守卫 2）；缺 `aired` 的 277 部中 250 部无 tmdb、264 部无 Bangumi subject（13 部有 subject 的 65 集 Bangumi 亦无 airdate）；`scan_missing_works` stale_tmdb=11 / dead_state=0 / missing_dirs=0；`audit_duplicate_episodes` 0 组。
- 提交：`builtin_meta` `71be68c8b`（35 张 fanart.jpg + provenance），主仓 `e32320e`（`tools/backfill_fanart_tmdb.py`、单测、本记录 + 子模块指针）。
- 收尾推送（本轮）：`git push` 被拒（origin 前进 2 个 CI 提交：`4999e9c5e` sync Bangumi metadata + `42318df0a` refresh airing video sources and danmaku，新增 3 部作品 / 12 部作品 22 集 / 16 个 danmaku.json）。先暂存本地未提交的 `automation/video-source-state.json` / `provenance/episode_sources.json`（并行 15 分钟进程 10:08 写入），`git merge origin/master` 后：`catalog.json.gz` 二进制冲突按叶子并集解决（本地 31 部改动 vs origin 3 新作品+22 集 **零重叠**，逐叶子校验 0 冲突）→ 1,930 部 / 25,775 集；`provenance/episode_sources.json` origin 被 CI 覆盖成 3 条，按 path 并集 = 本地 673 + origin 新增 3 = **676**；`automation/video-source-state.json` 按 work id 并集、同 key 取 `last_attempt` 更新者（1,032 部，639 条取本地更新）；其余自动合并无冲突。合并提交 `284e91b6d` 已推送，`git ls-remote` 核对远端 SHA 一致。
- 合并后缺口（`audit_meta_gaps.py` 复算，1,930 部 / 25,775 集）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,295 / 277、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 865、`cast` 475、`fanart` **602**、`poster` 8。fanart 本轮 634 → 599（补 35 瘦），并入的 3 部新作品再 +3 → 602。


## 2026-12-25 第六十四轮：TMDB alternative_titles 别名补 imdb 37 部

- 开工核实：主仓 `8218bf7`、`builtin_meta` `284e91b6d`（两边与 origin 同步）；主仓全量单测 952 通过（skipped 2），`builtin_meta/automation` 123 通过。工作区另有并行任务改的 `content/nginx.conf`，`builtin_meta` 工作区有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交。
- 缺口复核（`tools/audit_meta_gaps.py` 实测，1,930 部 / 25,775 集）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,295 / 277、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 865、`cast` 475、`fanart` 602、`poster` 8。
- 缺口定位（本轮实测）：`backfill_imdb_tmdb.py` 只比 TMDB 主名（`name`/`original_name`/`title`/`original_title`），译名差异（`蔚蓝档案 动画版`↔`蔚蓝档案 The Animation`、`弱角友崎同学 第二季`↔`弱势角色友崎君`）一律判 `title_mismatch`。对 303 部「缺 imdb 且有 tmdb」实测：主名命中 213（多为 `no_imdb`）、另有 **47 部** 的 `alternative_titles` 别名规范化后与作品标题全等、8 部只有前缀命中（按「宁缺毋滥」不接受）。
- 代码改动 `tools/backfill_imdb_tmdb.py`：`fetch_card` 请求改为 `append_to_response=external_ids,alternative_titles`（仍 1 次请求，HTTP 数不变），返回 `alt_names`（复用 `backfill_fanart_tmdb.alt_names`）；`classify` 在主名不中时用别名做**规范化全等**（`title_matches`，含去季号）判定，命中记 `title_source=alt_title`，**不放松前缀、不放宽年份守卫**；provenance 仅别名命中行写 `title_source`（主名行格式不变，保持幂等）；dry-run 文本对别名行标 `[别名]`、`--json` 输出 `title_source`。
- 实测（TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`，未打印未入库）：dry-run `--workers 4` → **待补 37 部 / 请求错误 0**（跳过 `no_imdb` 198、`title_mismatch` 38、`year_mismatch` 30）；同工具 `--workers 8` 时有 16 条 `SSLEOFError`，并发降到 4 后清零。备份 `backfill-imdb-alt-title-backup-20261225-110430/`（catalog + provenance + 全部 1,930 个 NFO）。`--apply` 写入 37 部：catalog `imdb` 37 条、37 个 NFO 各加 `<uniqueid type="imdb">`+`<imdbid>`（37 files changed, 74 insertions, 0 deletions）、`provenance/tmdb_imdb.json` 316 → **353** 行（其中 37 行 `title_source=alt_title`）。
- 验收：catalog 逐叶子 diff **仅 37 个 `/imdb` 叶子且原值全空**（works 1,930 / episodes 25,775 不变）；37 个 NFO 用 `xml.etree` 可解析、`<imdbid>` 与 `uniqueid[type=imdb]` 各恰 1 且与写入值一致；`audit_meta_gaps.py` 作品 `imdb` 缺 865 → **828 部**，其它指标不变。
- 单测：`tests/test_backfill_imdb_tmdb.py` 23 → **31** 项（新增：请求带 `append_to_response=external_ids,alternative_titles` 并读 TV `results` / Movie `titles` 别名、别名命中记 `alt_title`、主名命中记 `name`、别名只前缀命中仍拒绝、无关别名拒绝、别名仍受年份守卫、provenance 仅别名行写 `title_source` 且主名行幂等）；主仓全量 **960** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta` `7de1815c7`（catalog + 37 NFO + provenance），主仓（`tools/backfill_imdb_tmdb.py`、单测、本记录 + 子模块指针）。
- 剩余 `imdb` 828 部：266 部有 tmdb 但别名也不中或 TMDB 无 imdb，562 部无 tmdb（需先补 tmdb，四通道本轮前已实测 0 接受）。


## 2026-12-25 第六十五轮：非 TMDB 抓取统一走 tmdb_http（Bangumi / AniList / media-index）

- 开工核实：主仓 `d82d76a`、`builtin_meta` `7de1815c7`（工作区仍有并行任务改的 `content/nginx.conf` 与 15 分钟来源补齐进程写入的 `automation/video-source-state.json` + 未跟踪 `.sources.json`（11 个） / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **960** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 缺口复核（`tools/audit_meta_gaps.py` 实测，1,930 部 / 25,775 集，与上轮一致）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,295 / 277、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 8。`tools/sync_episode_nfo_plots.py --json` 实测 `count=0`、`skipped_year=1193`（early 1,135 + copy 12 + outlier 46），与 `audit_episode_aired.md` 一致。
- 本轮改动（消除 urllib 直连的半张图/半截响应隐患，非 TMDB 工具全部改走 `tmdb_http` 的 `http.client` 传输 + 截断校验 + 重试）：
  - `tools/tmdb_http.py`：`get_json` / `get_bytes` / 两个 `_fetch_*` 传输函数新增 `label` 参数（默认 `TMDB`），HTTP 与失败消息用各自前缀（`Bangumi HTTP 404` / `Bangumi request failed: URLError` / `AniList HTTP 500` / `MediaIndex HTTP 503`），默认调用行为与文案不变。
  - `tools/backfill_fanart.py`：`fetch_bytes` → `tmdb_http.get_bytes(attempts=3, ua=UA, max_bytes=MAX_BYTES, label="AniList")`，`ValueError` 归成 `RuntimeError("image too large")`；删掉 `urllib.request` / `time` 依赖。
  - `tools/import_media_index.py`：`download_thumb` → `tmdb_http.get_bytes(timeout=30, attempts=3, ua="Anifin-Metadata/1.0", max_bytes=MAX_THUMB_BYTES=15MB, label="MediaIndex")`，删掉 `urllib.request` 依赖。
  - `tools/backfill_bangumi_episodes.py`：`_get_json` → `tmdb_http.get_json(attempts=1, ua=UA, label="Bangumi")`，外层保留 3 次重试且仅对 `429/5xx` 与网络类失败重试、`404` 立即抛（与改前语义一致）；删掉 `urllib.error` / `urllib.request` 依赖。
- 实测验证：`B._get_json("https://api.bgm.tv/v0/episodes?subject_id=12&...")` 返回正常（首条名 `ちぃ 目覚める`）；`F.fetch_bytes("https://s4.anilist.co/file/anilistcdn/media/anime/banner/123330-g5hGEeefeioP.jpg")` → **229,348 B、JPEG 魔数 `FF D8 FF` 校验通过**；猜测的错误 URL 返回 `RuntimeError: AniList HTTP 404`（label 生效）。
- 单测：主仓 960 → **970** 通过（skipped 2）：`tests/test_tmdb_http.py` 21 → 25（label 前缀：HTTPError / 耗尽 / get_bytes / http.client 传输）、`tests/test_backfill_fanart.py` 新增 `FanartBytesTest` 2 项、`tests/test_backfill_bangumi_episodes.py` 新增 `GetJsonTest` 3 项（429 重试、404 不重试、网络失败 3 次重试）、`tests/test_metadata_import.py` 新增 `DownloadThumbTransportTest` 1 项；`builtin_meta/automation` 123 通过。
- 提交：主仓 `8c6c611`（4 个工具 + 4 个测试文件 + 本记录），未强推。
- 仍走 urllib 的剩余脚本（均为一次性历史脚本或 LLM/网关调用，非图片补齐链路）：`upgrade_posters.py` / `upgrade_posters2.py`（已被 `upgrade_posters_tmdb.py` 取代）、`enrich_cast.py`、`validate_bangumi_mapping.py`、`import_fribb.py`、`restore_bangumi_works.py`、`sync_platforms.py`、`xiaoya_fill.py`、`repair_cloud_layout.py`、`translate_util.py`。

## 2026-12-25 第六十六轮：AniList airingSchedule 补分集 aired 48 集（3 部）

- 开工核实：主仓 `d76c633`（工作区另有并行任务未提交的 `app/main.py` / `web/src/App.tsx` / `content/nginx.conf` / `app/static_web` 构建产物，本轮未触碰、未提交），`builtin_meta` `7de1815c7`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **970** 通过（skipped 2），`builtin_meta/automation` **123** 通过。本轮无需 TMDB key（走 AniList 公共 GraphQL + media-index 映射）。
- 缺口复核（`tools/audit_meta_gaps.py`，本轮实测）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,295 / 277、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 8。
- 新来源定位：`aired` 缺 3,295 集 / 277 部里只有 18 部能唯一映射到 AniList（其余 252 部无映射、4 部歧义、4 部多季，与上轮「多数无 tmdb/Bangumi」一致）。AniList `Media.airingSchedule.nodes[]{episode,airingAt}` 是第三条独立日期来源（TMDB / media-index 两条已跑尽）。实测 6 部有排期命中、其中 3 部与 catalog 已有 `aired` 逐集一致可补，2 部（星际一游、DDDD 恶魔的破坏）日期与 catalog 已有值冲突、1 部分母集数不符被挡。
- 新增 `tools/backfill_aired_anilist.py`（默认 dry-run，`--apply` 才写）：
  - 映射只经 media-index `id-map.json`：`tmdb` 精确相等且 `confidence` ∈ MAPPED/HIGH/MEDIUM，或 `automation/bangumi-state.json` 的 subject 精确相等且 `bangumi_confidence` ∈ STRONG/OVERRIDE；多条目歧义跳过，不做标题猜测；
  - 只处理 catalog 恰 1 个季、AniList `episodes` 非 0 且等于该季集数的作品；跳过 `provenance/tmdb_season_offset_fixes.json` 里的偏移作品；
  - `airingAt` 按 **JST（UTC+9）** 归日；只补 `aired` 为空的集，**绝不覆盖**已有值；
  - 一致性校验：已有日期与 AniList 有冲突整部跳过；双方一致集数须 ≥ `--min-agree`（默认 1）；合并后按集号非降序；日期年份与作品 `year` 差 ≤1；不写未来日期（`--today` 可覆盖）；
  - `--apply` 前自动备份 catalog + provenance 到 `<root>/../backfill-aired-anilist-backup-<ts>/`，写 `provenance/anilist_aired.json`（`source=anilist`）。
- 实测：dry-run 3 部 / 48 集（`史上最强男主角` 12 集 agree=13、`我靠充值当武帝` 13 集 agree=12、`婚后日常` 23 集 agree=1；请求错误 0）。`--apply` 写入 48 集、provenance +48 行，备份 `backfill-aired-anilist-backup-20261225-122501/`。catalog 逐叶子 diff **仅 48 个 `aired` 叶子且原值全空**（works 1,930 / episodes 25,775 不变）。复跑 dry-run **0 候选**（幂等）。
- NFO 同步：`sync_episode_nfo_plots.py --meta-root builtin_meta --apply` 写 **48 张 NFO** `<aired>`（git diff 每张仅 +1 行；`skipped_year` 1,193 为既有可疑日期，未动）。
- 缺口更新（`audit_meta_gaps.py --compare`）：分集 `aired` 3,295 → **3,247 集 / 277 → 275 部**；其它指标不变（`rating` 12,817、`plot` 8,389、`thumb` 4,571、`name_placeholder` 5,052；作品 `rating` 169 / `plot` 33 / `tmdb` 579 / `imdb` 828 / `cast` 475 / `fanart` 602 / `poster` 8）。
- 同轮只读核实：AniList `streamingEpisodes` 分集剧照只命中 5 部 / 87 集，且 4 部集数或集号对不上（如 `鬼灭之刃剧场版 无限列车篇` 1 集 vs 26 个节点、`无职转生 第二季` 13 vs 25）→ 仅 1 部（`Obey Me! 第二季` 12=12）勉强匹配，收益太小且无日期类交叉佐证，本轮不做；`aired` 缺口余下 275 部里 252 部仍无 AniList 映射（多数是国产 2D / 无 TMDB 条目）。Bangumi 侧抽验（史上最强男主角 subject 381358）`airdate` 全空，与上轮结论一致。
- 单测：新增 `tests/test_backfill_aired_anilist.py` 17 项（JST 归日与非法输入、airingSchedule 节点去重/坏值、id-map 置信度过滤、补齐/冲突整部拒绝/无一致拒绝/min-agree 阈值/集数不符/乱序拒绝/未来日期丢弃/年份越界丢弃、tmdb 与 bangumi 两种映射、多季与偏移与歧义跳过、apply 写 catalog+provenance 且幂等、不覆盖已有值、备份目录、批量请求错误隔离）；主仓全量 **987** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 48 张 NFO + provenance），主仓（新工具 + 单测 + 本记录 + 子模块指针）。

## 2026-12-25 第六十七轮：缺失海报补齐 2 部 + 海报原图升级 59 部（upgrade_posters_tmdb --include-missing）

- 开工核实：主仓 `31f4cad`（工作区另有并行任务未提交的 `app/engine.py`、`app/main.py`、`web/src/App.tsx`、`app/static_web` 构建产物、`content/nginx.conf`、`tests/test_follow_source_stickiness.py`，本轮未触碰），`builtin_meta` `790f1bdf6`（工作区另有并行 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **1000** 通过（skipped 2），`builtin_meta/automation` **123** 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py`，本轮实测，works=1930 / episodes=25775）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,247 / 275、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` **8**。
- 问题定位：`tools/upgrade_posters_tmdb.py` 目标筛选里 `if not path or not os.path.exists(out): continue` —— 只升级「已有低分辨率 poster.webp」，**从来没有新建缺失海报**；且低分辨率阈值 `--min-width 1000` 只在已有文件上生效。缺海报的 8 部里 2 部有 TMDB id（Electro Andes 337388 / Vikings Versus Cannibals 1813876，后者 TMDB 是 Movie 条目、`/tv` 404 需回落 `/movie`），TMDB 主海报均可用。
- 代码改动 `tools/upgrade_posters_tmdb.py`：
  - 新增 `poster_state(out, min_width, include_missing)`（纯逻辑、可单测）：poster.webp 不存在且目录下无 `poster.jpg`/`poster.png` → 仅 `include_missing` 时纳入（宽度记 0，视为新建）；同目录已有 jpg/png 时跳过（本工具只维护 poster.webp，不重复造同款海报）；文件损坏不纳入；已存在且宽度 < min_width 才纳入；
  - `work_task` 写盘后返回类型区分新建与升级：原海报不存在 → `created`，否则 `ok`（其余 skip/small/nopage 不变）；
  - 新增 CLI `--include-missing`（默认关闭，保持旧行为）；main 目标筛选改用 `poster_state`，日志/统计里 `created` 与 `ok` 一起打印。
- 实测（`/tmp/afvenv/bin/python`，Pillow 13.0.0）：`--include-missing` 首轮 todo 298 部 → 写 **59 张升级**（全部 TMDB 原图，宽度均大于 HEAD 版本）+ **2 张新建**（`Electro Andes (2026)/poster.webp` 1500×2250 / 358,114 B、`Vikings Versus Cannibals (2026)/poster.webp` 1117×1677 / 401,734 B）；61 张全部 `Image.open` 可解、格式 WEBP、无 0 字节或 `.tmp` 残留。复跑 `--include-missing` **201 部全部 skip/small/nopage、0 写入**（幂等：skip 153 已达 TMDB 原图上限、nopage 46、small 2）。
  - 首批运行中途因超时被打断，第二轮按旧口径新建了 48 张 `poster.webp`（这些作品本来就已有 `poster.jpg`/`poster.png`）→ 已收紧 `poster_state` 口径并**删除这 48 个重复文件**（均为本轮未跟踪新增，HEAD 未受影响），只保留 2 张真正缺失的。
- 缺口更新（`audit_meta_gaps.py` 复算）：作品 `poster` 缺 8 → **6 部**；其余指标不变。剩余 6 部（凹凸世界·新生 重负赛场篇、Chibiverse_ The Doof That Ruined Christmas、无敌少侠 第五季、Dragon Striker Season 2、Chibiverse Season 5、海绵宝宝 第十八季）**均无 TMDB id 且集数为 0**（2026/2027 未播占位条目），TMDB 搜索通道（需唯一候选且集数年同年同等）对它们天然无解，不再重试。
- 单测：`tests/test_upgrade_posters_tmdb.py` 13 → **21** 项（新增 `poster_state` 五态：缺文件默认跳过 / `include_missing` 纳入 / 同目录 jpg 跳过 / 窄海报纳入 / 宽海报与损坏文件跳过；`work_task` 新建返回 `created` 且写盘 WEBP、升级返回 `ok` 不误记 created）；主仓全量 **1000** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（2 张新建 poster.webp + 59 张升级 poster.webp），主仓（`tools/upgrade_posters_tmdb.py`、单测、本记录 + 子模块指针）。


## 2026-12-25 第六十八轮：清理 1,135 集串季的 aired 日期 + media-index 补回 350 集（并修掉候选混季 bug）

- 开工核实：主仓 `0576cbe`（工作区另有并行任务未提交的 `app/main.py` / `web/src/App.tsx` / `app/static_web` 构建产物 / `content/nginx.conf`，本轮未触碰、未提交），`builtin_meta` `a9e7a88aa`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，未触碰、未提交）；主仓全量单测 **1000** 通过（skipped 2），`builtin_meta/automation` **123** 通过。本轮不需要 TMDB key（全程 media-index / 本地数据）。
- 缺口复核（`tools/audit_meta_gaps.py`，本轮开工实测，works=1930 / episodes=25775）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 3,247 / 275、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6。
- 问题定位（本轮实测）：`sync_episode_nfo_plots.py` 长期挂在「年份可疑跳过 1,193」的待核实项上，其中 `early` 1,135 集 / 91 部作品的 catalog `aired` 比作品 `year` 早 1 年以上，逐条看全是**系列更早一季或整部系列开播日**被抄进新一季（`凡人修仙传 第五季 (2026)` 52 集写着 2020-07-25..2022-05-29、`钻石王牌 (2026)` 写着 2015 年、`咒术回战 (2023)` S2 写着 2020-10-03..2021-03-20、`名侦探柯南 (2026)` 写着 1996-01-08）；实测这 1,135 集的分集 NFO `<aired>` **全部为空**（因为一直被 skip），所以只有 catalog 在向客户端吐错误年份。
- 新增 `tools/cleanup_suspicious_aired.py`（默认 dry-run，`--apply` 才写，`--restore` 可逆）：`is_early()` 要求 aired 是真实日历日期（比 `aired_is_valid` 的 `\d{4}-\d{2}-\d{2}` 更严一格）且年份 < 作品年份-1；只清 catalog 的 `aired`，NFO 的 `<aired>` 非空则跳过并单独计数；`--apply` 前自动备份 catalog 到 `cleanup-suspicious-aired-backup-<ts>/`，并把被清掉的每一天记进 `provenance/suspicious_aired_cleared.json`（`--restore` 按它写回，只写空值、不覆盖）。`tests/test_cleanup_suspicious_aired.py` 7 项（边界、只清 early、apply 备份+幂等+provenance、restore 往返、restore 不覆盖、limit、无 NFO 的占位集）。
- 落地（`--apply`，备份 `cleanup-suspicious-aired-backup-20261225-141138/`）：清空 **1,135 集 / 91 部** catalog `aired`；catalog 逐叶子 diff **仅 1,135 个 `/aired` 叶子且全部 非空→空**（works 1,930 / episodes 25,775 不变，其它叶子 0 变化）。`sync_episode_nfo_plots` 复跑：`skipped_year` 1,193 → **58**（`early` 0 + `copy` 12 + `outlier` 46）。
- 连锁补回：清空后 `tools/backfill_aired_media_index.py` 首次出现候选（此前所有轮都是 0 候选，因为目标作品整季都「有」日期而被排除）—— 27 部 / 350 集。**但第一遍写入 351 集后复核发现候选混季**：`药屋少女的呢喃 第二季` 第 13-24 集被写成 2024-01-07..2024-03-24（第一季日期）、`世界尽头的圣骑士 铁锈之山的君王` 第 12 集写成 2022-01-03、`蓝色监狱 VS. U-20` 第 13-14 集写成 2023-01-08..（旧守卫只看「season_year 差 ≤1」+「至少一集年份==作品年份」，挡不住把别季日期拼进本季）。
- 修 `tools/backfill_aired_media_index.valid_candidate()` 加两条守卫：① 全部日期年份都落在作品年份 ±1 内；② 日期随集号**非降序**（同一天多集合法，后一集更早必是串季）。`tests/test_backfill_aired_media_index.py` +1 项（药屋型混合年份、圣骑士型末集倒回、同日多集仍接受）。
- 回滚重跑（`git checkout -- '*.nfo'` + 恢复清理后的 catalog + `git checkout -- provenance/media_index_episode_aired.json`）→ 加严后 dry-run **27 部 / 350 集**（药屋被拒，世界尽头的圣骑士改取到日期正确的候选 143085）→ `--apply` 写 350 集（catalog 逐叶子 diff 仅 350 个 aired 叶子、全为空→日期）→ `sync_episode_nfo_plots --apply` 写 **350 张 NFO** `<aired>`（350 files changed, +350）。provenance `media_index_episode_aired.json` 335 → **685** 行。抽查日期均与本季真实播出吻合（`咒术回战` S2 2023-07-06..12-28、`伊甸星原` S2 2023-04-02..10-01、`JOJO 石之海` 2022-10-08..2023-04-08、`青之驱魔师 岛根启明结社篇` 2024-01-07..03-24）。
- 缺口更新（`audit_meta_gaps.py`）：分集 `aired` 3,247 → **4,032 集 / 335 部**（净 +785：清掉 1,135 条错误日期、补回 350 条正确日期；按「宁缺毋滥」错日期不再算数）；其它指标不变（`rating` 12,817、`plot` 8,389、`thumb` 4,571、`name_placeholder` 5,052；作品 `rating` 169 / `plot` 33 / `tmdb` 579 / `imdb` 828 / `cast` 475 / `fanart` 602 / `poster` 6）。
- 同轮只读核实（均无新候选）：`backfill_aired_tmdb.py --workers 4` 扫描 52 部 **0 候选**（清空后 TMDB 对这些集仍无 air_date）；`backfill_tmdb_from_search.py --limit 60` 60 部 0 接受（reject: no_match 28 / season_none 14 / title_mismatch 16 / year_mismatch 1 / season_ambiguous 1）；缺分集 `plot` 的 260 部有 tmdb 作品抽样 12 部 195 集：TMDB **en-US** overview 也是 0 条（之前只查 zh-CN，这轮把英文补查了，确认是 TMDB 本身没内容）；`backfill_rating_bangumi` 65 部绑定 subject 的缺评分只有 7 部有评分且总票数 ≤7（三体短篇集 7.3/7 票）；按 AniList `averageScore` 补作品评分：26 部有映射的作品里只有 2 部有平均分（百炼飞升录二季 58、兵主奇魂 下 55）且集数/年份对不上，放弃；AniList `streamingEpisodes` 分集剧照：127 部映射作品里仅 `魔法使黎明期` 有 12 条且 catalog 是 20 集，不匹配 → 放弃；`sync_episode_nfo_plots` 待同步 0、`skipped_year` 58。
- 单测：主仓 **1008** 通过（skipped 2：+7 新 cleanup 测试 +1 media-index 候选守卫测试），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta`（catalog + 350 NFO + provenance/suspicious_aired_cleared.json + provenance/media_index_episode_aired.json），主仓（`tools/cleanup_suspicious_aired.py`、`tools/backfill_aired_media_index.py`、两个测试文件、本记录 + 子模块指针）。


## 2026-12-25 第六十九轮：来源整季对齐修复 31 集错序/照抄的 aired（19 集错序 + 12 集照抄兄弟）

- 开工核实：主仓 `a995dfd`（工作区另有并行任务未提交的 `web/src/App.tsx` / `app/static_web` 构建产物 / `content/nginx.conf`，本轮未触碰），`builtin_meta` `ce52b50b4`（工作区另有 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交）；主仓全量单测 **1008** 通过（skipped 2，本轮开工实测），`builtin_meta/automation` 123 通过。TMDB key 取自 `/home/abc/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key`（`--config` 传入，未打印未入库）。
- 缺口复核（`tools/audit_meta_gaps.py`，开工实测，works=1930 / episodes=25775）：分集 `rating` 12,817 集 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 4,032 / 335、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6。
- 本轮问题（第六十八轮遗留的「年份差 1 年」串季日期）：全库扫出 **15 部 / 115 集** 日期倒挂（后一集比前一集早）。逐条比对来源后分成三类：
  1. **6 部 / 55 集是上游自身数据**（`疾风劲射` 一天放 8 集、`胶囊计划` 同日多集、`我是学校唯一的人类`、`关于养猫我一直是新手`、`如果历史是一群喵 第八季`、`非人哉 第二季 第二部分`）：catalog 与 TMDB / AniList 分集 `air_date` 逐集完全一致 → **不改**；
  2. **6 部 / 19 集是串了同系列另一季**：`药屋少女的呢喃 第二季` 第 13-24 集（2024 年第一季日期）、`我独自升级` S2 第 13 集（2025-01-04）、`世界尽头的圣骑士 铁锈之山的君王` 第 12 集（2022-01-03）、`我的幸福婚姻 第二季` 第 13 集（2025-01-06）、`蓝色监狱 VS. U-20` 第 13-14 集（2023-01 第一季日期）、`链锯人` 第 1-2 集（2025-09-05 剧场版日期，其余 10 集是 2022 年）；
  3. 另发现 1 部 **整季照抄兄弟作品**（不在倒挂集合里）：`公主大人“拷问”的时间到了 第一季`（2024）12 集全写着 `第二季`（2026）的 2026-01-12..03-30。
- 新增 `tools/fix_aired_out_of_order.py`（默认 dry-run，`--apply` 才写，`--restore` 可逆）：
  - 候选季 = ①日期倒挂（`has_inversion`）②整季与同系列兄弟作品逐集同日期且日期年份与本作年份差 >1（`copy_sibling_of`，同系列按 tmdb id / 去季号标题分组）；
  - 修复路径 ①**整季对齐**（`align`）：把 TMDB 各季、media-index（AniList）候选条目的分集 `air_date` 序列按偏移 k 对齐到本季（续季常被上游合进同一季：`我独自升级` 25 集一季、`药屋少女的呢喃` 72 集一季、`公主大人` 24 集一季）；接受需同时满足「命中 ≥ max(3, ⌈非空/2⌉)、窗口日期全合法、年份在作品年份 ±1、不写未来日期、窗口非降序、改写集数 ≤ 半季」，多个来源/偏移并列且改写集合不同 → 歧义跳过；
  - 修复路径 ②**兄弟锚定**（`sibling_window`）：本季无锚点时，若兄弟季与来源某季逐集一致（偏移 k_s）、且「兄弟集数 + 本季集数 == 来源该季集数」、相邻窗口恰有一个通过全部守卫 → 用该窗口（本次只此 1 例：`公主大人 第一季` ↔ TMDB S1 前 12 集 2024-01-09..03-26）；
  - `--apply` 先备份 `catalog.json.gz` 到 `fix-aired-out-of-order-backup-<ts>/`、写 `provenance/aired_out_of_order_fixes.json`（含 old/new/source/offset/anchor），并**同时改写分集 NFO 的 `<aired>`**（`sync_episode_nfo_plots` 只补空值不覆盖，这里会覆盖错值）；`--restore` 把 catalog 与 NFO 一起写回。
- 落地（两批备份 `fix-aired-out-of-order-backup-20261225-150757/`、`...-151848/`）：第一批 6 部 **19 集**（来源 `mi:176301` 药屋 24 集、`mi:127230` 链锯人、`mi:163146` 蓝色监狱、`mi:176496` 我独自升级、`tmdb:S2` 圣骑士、`mi:169441` 我的幸福婚姻；同一改写值多数同时被 TMDB 与 AniList 两个来源独立认可）；第二批 `公主大人 第一季` **12 集**（`tmdb:S1 offset=0 anchor=sibling`）。共 **31 集**。
- 验收：catalog 逐叶子 diff **仅 31 个 `/aired` 叶子**（works 1,930 / episodes 25,775 不变，非空 aired 数不变）；31 张分集 NFO `git diff --stat` = 31 files changed, 31 insertions(+), 17 deletions(-)（14 张原本没有 `<aired>` 行、本轮补写：链锯人 2 + 公主大人 第一季 12；17 张只替换旧值：药屋 12 + 幸福婚姻 1 + 我独自升级 1 + 圣骑士 1 + 蓝色监狱 2）；`sync_episode_nfo_plots --json` 复跑 **count=0**、`skipped_year` 58 → **44**、`skipped_copy` 12 → **0**；`fix_aired_out_of_order.py` 复跑 **0 集**（幂等）；`audit_meta_gaps.py` 缺口数字不变（改的是已有值的正确性，不是填补空缺）。
- 残留（本轮实测）：日期倒挂还剩 **88 集 / 9 部** —— 37 集 / 6 部与上游逐集一致（不动），51 集 / 3 部（`绝世战魂 第二季` 40、`坂本日常 第二季` 10、`更多` 1）无来源可对齐。`坂本日常 第二季` 第 2-11 集写着 2025-01-18..03-22（第一季日期），第 1 集 2027-01-18 来自 AniList 排期 → 第二季尚未开播，这批日期必错但无来源可给替代值，留待有来源再清。
- 单测：新增 `tests/test_fix_aired_out_of_order.py` 43 项（倒挂判定、逐集一致判定、三态跳过、对齐的年份守卫 / 半年上限 / 未来日期 / 非连续集号 / 歧义、兄弟照抄识别与兄弟锚定全部形态、apply 的备份+provenance+幂等、restore 往返与不覆盖后续编辑、NFO 写入/覆盖/缺文件）；主仓全量 **1051** 通过（skipped 2）。
- 提交：`builtin_meta`（catalog + 31 张 NFO + provenance），主仓（新工具 + 单测 + 本记录 + 子模块指针）。

## 2026-12-25 第七十轮：补翻 18 个 untranslated 字段 + 新增跨作品分集重复审计（54 对 / 639 集）

- 开工核实：主仓 `ef32b57`、`builtin_meta` `898a5a64b`（两边与 origin 同步）；主仓全量单测 1051 通过（skipped 2），`builtin_meta/automation` 123 通过。工作区另有并行任务未提交的 `web/src/App.tsx`、`app/static_web` 构建产物（`index-YPNzNo93.js` 等）、`content/nginx.conf`，以及 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交。
- 缺口复核（`tools/audit_meta_gaps.py`，与上一轮一致，1,930 部 / 25,775 集）：分集 `rating` 12,817、`plot` 8,389、`thumb` 4,571、`aired` 4,032、`name_placeholder` 5,052；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6。
- 推进 1（补翻）：`tools/translate_untranslated.py --root builtin_meta` 实测仍有 18 个 `untranslated` 标记字段（13 集日文剧集名、3 集日文简介、1 部作品标题/简介，全部来自 CI 新并入条目）。`--apply` 后 `applied fields=18 files=15 pending=0 remaining_marked=0`（15 = catalog + 14 个 NFO：13 个分集 NFO + 1 个 `tvshow.nfo`），备份 `translate-untranslated-backup-20261225-155716/`；catalog 逐叶子 diff = 32（18 个字段改写 + 14 个 `untranslated` 标记移除，其它叶子 0 变化），14 个 NFO 的 diff 只动 `<title>`/`<plot>` 与 XML 声明引号，复跑 dry-run 输出 `no untranslated markers`。翻译文本抽样核对：`マゼンチュ` S01E12「ペアの相性」→「组合的契合度」、`ONE PIECE Anime Lo-Fi...` →「《海贼王》动画 Lo-Fi 音乐，伴你扬帆远航」。
- 推进 2（新审计工具 `tools/audit_cross_work_episode_copy.py`，只读）：按「同 TMDB id（优先）或同系列名前缀」给作品分组，逐对比较 `(规范化剧集名, 播出日期)` 完全相同的分集，输出 `shared`（重复集数）、`ratio`（相对较短一侧的占比）、`full_copy`（较短一侧整季都是复制）。实测 **54 对 / 639 集，40 对为整季复制，14 对为部分重复**：
  - 整季复制：胆大党 第一季 ↔ 第二季（12/12，tmdb 240411）、鸭乃桥论的禁忌推理 第一季 ↔ 第二季（13/13，216523）、光阴之外 ↔ 光阴之外2（26/26）、牧神记 ↔ 牧神记3（26/26）、百炼飞升录 ↔ 百炼飞升录二季（40 集）、独步万古 第一/二季（40）、浪客剑心 -明治剑客浪漫谭- ↔ 京都动乱（23）、不死者之王 第四季 ↔ 噗咧噗咧昴宿星团 4（13）、租借女友 第二/三季（12）、异修罗 第一/二季（12）、转生为第七王子 第一/二季（12）、物理魔法使马修 ↔ 神觉者候补选拔试验篇（12）、极速车魂 第一/二季（12）等；
  - 部分重复：一念永恒 第三季 ↔ 第四季 39 集（0.848）、牧神记 3/4/5 互相重复 15 集（0.577）、彻夜之歌 第一季 ↔ 第二季 9 集（0.75）、龙族 第一季 ↔ 第二季 1 集（0.059）等。
  - TMDB 复核（`tmdb_http`，key 从 `~/.hermes/state/anifin_credentials.json` 读取，未打印未入库）：胆大党 `tv/240411/season/1` 实为 **24 集合并季**（第 13 集「大蛇传说就是这个」2025-07-04 就是 catalog 两个条目的第 1 集），鸭乃桥论 `tv/216523/season/1` 为 **26 集**（第 14 集 2024-10-07 = catalog 两个条目的第 1 集）→ 拆分季时两个条目都被填成了合并季的后半段，第一季自己的前半段集号/日期丢失。修复要按合并季的偏移重新切分两侧分集（会牵动集号、分集 NFO 与 strm 对应关系），本轮只做审计定位，未改数据。
  - 与第六十九轮「日期倒挂残留 51 集 / 3 部无来源」的联系：本审计中的 16 集（彻夜之歌 9 + 测不准的阿波连同学 6 + 龙族 1）就是「第二季日期被抄进第一季」，根因是这个整季/部分复制，不只是日期。
- 单测：新增 `tests/test_audit_cross_work_episode_copy.py` 12 项（`norm`/`franchise_key`、签名缺字段返回 None、tmdb 与标题两种配对、无关作品不配对、整季复制与部分重复判定与样例、缺日期不计入、`min_shared`/`min_ratio` 过滤、按重复集数降序）；主仓全量 **1063** 通过（skipped 2），`builtin_meta/automation` 123 通过。
- 提交：`builtin_meta`（catalog + 14 NFO + translation_cache.json），主仓（`tools/audit_cross_work_episode_copy.py`、单测、README、本记录 + 子模块指针）。

## 2026-12-25 第七十一轮：跨作品分集复制修复（11 部 / 125 集）+ 分集评分补 9 集

- 开工核实：主仓 `7c871cf`、`builtin_meta` `61594dea7`（两边与 origin 同步）；主仓全量单测 **1063** 通过（skipped 2），`builtin_meta/automation` 123 通过。工作区另有并行任务未提交的 `web/src/App.tsx`、`app/static_web` 构建产物、`content/nginx.conf`，以及 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交。
- 缺口复核（`tools/audit_meta_gaps.py`，works=1930 / episodes=25775）：分集 `rating` 12,817 / 988 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 4,032 / 335、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6 —— 与上一轮持平（本轮改的是**错值**不是空缺）。
- 缺口来源复核（TMDB，key 从 `~/.hermes/state/anifin_credentials.json` 的 `tmdb.api_key` 读取，未打印/未入库）：作品级 `backfill_imdb_tmdb` 0 候选（266 缺 → `no_imdb` 198 / `title_mismatch` 38 / `year_mismatch` 30）、`backfill_cast_tmdb` 0（109 缺全无 credits）、`backfill_fanart_tmdb` 0（107 缺 → 标题守卫 67 / 无 backdrop 34 / 年份 6）、`backfill_rating_tmdb` 0（24 缺 → 票数不足 14 / 标题 6 / 年份 2 / 共享 id 2）、`backfill_work_plots_tmdb` 0（3 缺）、`backfill_episode_titles_tmdb` 0（扫 158 部）→ **这些缺口目前无可用来源**，不再重复扫。
- 推进 1（新增 `tools/fix_cross_work_episode_copy.py`，默认 dry-run）：针对上一轮审计定位的「同一 TMDB 条目被拆两条作品、两侧分集完全相同」，按 TMDB 该条目的全集池**按年份切片**重新分派两侧分集。安全口径：两条共享同一 TMDB id 且年份不同、当前两侧分集签名（规范化剧名+播出日期）完全相同、按年份切片后各自集数 == 自身分集数且集号 1..N 连续、切片内剧名非空非占位且日期合法、两切片不重叠、当前内容恰是对方年份的切片（来源明确）；任一不满足跳过并记原因。
  - 实测落地 **11 部 / 125 集**：胆大党 第一季(2024, 12 ← TMDB 240411 S1，原为 S2 数据)、异修罗 第一季(2024, 12 ← 220286)、转生为第七王子 第二季(2025, 12 ← 213830)、噗妮露是可爱史莱姆 第二季(2025, 12 ← 241811)、神选 第二季(2024, 12 ← 222798)、放学后少年花子君 第二季(2024, 4 ← 233408)、鸭乃桥论的禁忌推理 第一季(2023, 13 ← 216523)、腼腆英雄 第二季(2024, 12 ← 211709)、兵主奇魂 下(2023, 12 ← 154681)、战队大失格 第一季(2024, 12 ← 215799)、女神咖啡厅 第一季(2023, 12 ← 209707)。
  - 写入 catalog 分集 `name`/`aired`/`plot`/`rating`（125 集）、125 张剧照 WebP（`Season NN/<work_id>-SxxEy?`）、**17 张分集 NFO**（其余 108 张本来就已是正确季内容，错的是 catalog —— 两条链路各自被写坏过）、`provenance/cross_work_episode_copy_fixes.json`；备份 `xwork-copy-backup-20261225-175608/`（文本阶段）与 `...-175649/`（剧照阶段）。
  - 跳过 5 对（本轮实测）：物理魔法使马修（2023 切片 26≠12）、奇异贤伴 黑色天使（36≠12）、极速车魂（13≠12）、监禁区域LevelX（切片剧名不完整）、狐妖小红娘 镜花缘↔无暮（`source_unclear`）。
  - 验收：`audit_cross_work_episode_copy.py` 复跑 **54 对 / 639 集 → 43 对 / 514 集**（整季复制 40 → 29）；`fix_cross_work_episode_copy.py` 用缓存复跑 **0 部待修**（幂等，0.2s）；catalog 逐叶回读 11 部首集（`那就是恋情的开端` 2024-10-04、`柳之剑宗次朗` 2024-01-03、`我要入教！` 2025-07-10 …）与 TMDB 一致；125 条 `thumb` 引用逐条 `isfile` 全部存在。
- 推进 2（分集评分补齐 `backfill_episode_ratings_tmdb.py`，本轮 dry-run 抓到 **9 集**新候选）：公主大人“拷问”的时间到了 第一季 S01E01 = 6.2、龙珠超 比鲁斯 S01E11 = 8.6、药屋少女的呢喃 第二季 S02E01-03 = 8.2/7.9/7.6、葬送的芙莉莲 第二季 S02E01-04 = 8.3/8.6/8.4/8.4（TMDB `vote_count` ≥ 5）。`apply_all` 给 9 个 NFO 写入 `<rating>`、`provenance/tmdb_episode_ratings.json` +9；备份 `episode-ratings-backup-20261225-170637/`（放在主仓根，builtin_meta 里不留备份目录）。
- 单测：新增 `tests/test_fix_cross_work_episode_copy.py` 12 项（按年切片、评分格式与 plot 中文守卫、季筛选、整季复制修复/已同步/非同源/同年/切片不足/重叠跳过、注入传输的 plan、apply 写 catalog+NFO+剧照+provenance+幂等、NFO 转义与 BOM 保留）；主仓全量 **1075** 通过（skipped 2），`builtin_meta/automation` 123 通过。README 增补该工具用法。
- 仍未做（如实记录）：剩下的 43 对 / 514 集里，`百炼飞升录`（60/40）、`独步万古`（90/40）、`一念永恒`（46/59）、`光阴之外`（26/52）、`牧神记`（26/26）、`浪客剑心 京都动乱`（24/23）等是「两侧集数 ≠ TMDB 年份切片」或 TMDB 未按年切分，需另找拆分依据；日期倒挂 88 集 / 9 部维持上一轮状态（37 集与上游一致不动、51 集 / 3 部无来源）；缺口 12,817 集 `rating` 等仍无来源。


## 2026-12-25 第七十二轮：小批分集标题 / 简介补缺（2 集标题 + 4 集简介）

- 开工核实：主仓 `0509a1f`、`builtin_meta` `7659fa449`（两边与 origin 同步）；主仓全量单测 **1075** 通过（skipped 2），`builtin_meta/automation` **123** 通过。工作区另有并行任务未提交的 `web/src/App.tsx`、`app/static_web` 构建产物、`content/nginx.conf`，以及 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交。
- 缺口复核（`tools/audit_meta_gaps.py`，works=1930 / episodes=25775）：分集 `rating` 12,794 集 / 984 部、`plot` 8,389 / 583、`thumb` 4,571 / 384、`aired` 4,032 / 335、`name_placeholder` 5,052 / 456；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6。
- 推进 1 — 分集标题 **2 集**（两个来源各 1 条候选，均过「单季 + 集数相等 + 非占位」校验，catalog 逐叶 diff 确认）：
  - `大主宰 年番3` S01E01「第 1 集」→「初入天罗」（Bangumi 726875，`tools/backfill_episode_titles_bangumi.py --apply`，plan 1 / align 141 / no_source 1321）；
  - `迷你幼女战记2` S01E12「第12集」→「Exit」（media-index / AniList 135865，`tools/backfill_episode_titles_media_index.py --apply`，placeholder_works 456 / title_candidate_works 164 / skipped_invalid 233 / skipped_multi_season 15）。
- 推进 2 — 分集简介 **4 集**：
  - `迷你幼女战记2` S01E12（Bangumi 日文简介 → Translator 译文，`tools/backfill_bangumi_episodes.py --apply`，translated_failed 0）；
  - TMDB 分集简介（`tools/backfill_episode_plots_tmdb.py --apply`，扫 259 部 → 3 条）：`铁旅！meet with 铁道少女` S01E12（tmdb 302020）、`婚后日常` S01E02 / S01E03（tmdb 271248；TMDB 本身对 E01-E03 给的是同一段系列简介，E01 此前已同文）。
- NFO 同步：`tools/sync_episode_nfo_plots.py --apply` 写 3 张 NFO `<plot>`（Bangumi 工具自身写 1 张），共 5 张 NFO diff。备份 `episode-titles-minor-backup-20261225-185656/`、`episode-plots-backup-20261225-191838/`（主仓根）。
- 缺口更新：`plot` 8,389 → **8,385**（-4）、`name_placeholder` 5,052 → **5,050**（-2）；其它指标不变。
- 本轮只读核实（实测）：
  - `audit_duplicate_episodes.py` 唯一告警 `神印王座 第三季` S03E06/E07 同名「骑士徽章」+ `aired` 空；对照 TMDB 198182 `season 1` 第 6/7 集，TMDB 自身即同名「骑士徽章」→ 上游原样，不是复制错误，不改；
  - `backfill_episode_titles_tmdb.py` 扫 158 部 **0 候选**；`backfill_episode_thumbs_tmdb.py` 扫 146 部 **0 候选**；`backfill_episode_thumbs.py`（本地媒体库）**0 候选**；`backfill_aired_tmdb.py` 扫 34 部 **0 候选**；`fix_cross_work_episode_copy.py` 复跑 **0 部待修**（跳过 5 对原因不变：slice_size ×3 / slice_incomplete / source_unclear）；
  - `backfill_bangumi_episodes.py` 跳过 对齐 302 / 无来源 3,379 / 日期守卫 2；`backfill_episode_titles_bangumi.py` 见上。
- 单测：主仓 **1075** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta` `a6f2a7c97`（catalog + 5 NFO + 4 provenance + translation_cache；未含 15 分钟进程的 `video-source-state.json` / `.sources.json`）；主仓（本记录 + 子模块指针）。

## 2026-12-25 第七十三轮：B 站番剧缓存补分集标题 47 集（2 部）

- 开工核实：主仓 `479bf24`、`builtin_meta` `5a585460a`（期间另有进程提交 `f54922689` 来源清理，未触碰）；主仓全量单测 **1075** 通过（skipped 2），`builtin_meta/automation` **123** 通过。工作区仍有并行任务未提交的 `web/src/App.tsx`、`app/static_web` 构建产物、`content/nginx.conf`、`fix-wuzhuan-part1-leftover-20261225-203115/`，以及 15 分钟来源补齐进程写入的 `automation/video-source-state.json` 与未跟踪 `.sources.json` / `.catalog_hash`，本轮未触碰、未提交。
- 缺口复核（`tools/audit_meta_gaps.py`，works=1930 / episodes=25775）：本轮改前分集 `rating` 12,794、`plot` 8,385、`thumb` 4,571、`aired` 4,032、`name_placeholder` 5,050；作品 `rating` 169、`plot` 33、`tmdb` 579、`imdb` 828、`cast` 475、`fanart` 602、`poster` 6 —— 与上一轮持平。
- 定位：`builtin_meta/bili_matches.json`（B 站番剧搜索结果缓存，此前只被 `tools/bili_fill.py` 用来补剧照）里每集已带 `long_title`（B 站分集长标题），「剑网3·沈剑心的365天」（35 集）与「百妖谱·洛阳篇」（12 集）两个作品的占位标题可直接从此缓存补齐；「旅途危机！圣芙蕾雅号特别事件」的 `long_title` 为空（跳过）。此前标题来源只有 media-index / TMDB / Bangumi，未用过这条。
- 新增 `tools/backfill_episode_titles_bili.py`（默认 dry-run）：只处理单季且分集号 1..N 连续的作品，要求 B 站缓存条目存在 `epmap`、`norm_title(clean_ver(B站标题))` 与作品标题规范化全等（去 `<em>`、去「中配版/国语版」等后缀）、`eps_total` 与作品集数相等、每集 `long_title` 非空非占位且中文（含汉字、无假名/谚文、≤120 字），只补 catalog 中占位/空白的 `name`、绝不覆盖已有真实标题；`--apply` 写 catalog `name`、分集 NFO `<title>`（NFO 也只在占位/缺失时替换）与 `provenance/bili_episode_titles.json`（按 path/season/episode 去重）。`--search N` 才会联 B 站搜索接口（仅命中项写入缓存，默认不联网）。
- 落地（备份 `episode-titles-bili-backup-20261225-203509/`，主仓根，含 `catalog.json.gz` 与两个作品 47 张 NFO 原件）：`--apply` 输出 written=47 / nfo_written=47 / provenance_added=47；`剑网3·沈剑心的365天` S01E01「第 1 集」→「滑板穿越成了祥瑞？」…E35，`百妖谱·洛阳篇` S01E01「第1集」→「绛君赠伞」…E12「平生无憾」。catalog 逐叶 diff 恰好 **47 个 `/name` 叶子**（works 1,930 / episodes 25,775 不变）；`builtin_meta` git diff = 49 files（`catalog.json.gz` + `provenance/bili_episode_titles.json` + 47 张 NFO）。
- 缺口更新：`name_placeholder` 5,050 → **5,003**（-47 集 / -2 部）；其它指标不变。复跑 dry-run 输出「待补 0 集 / 0 部」（幂等）。
- 本轮只读核实：`tools/backfill_rating_tmdb.py --config ~/.hermes/state/anifin_credentials.json`（key 从该文件 `tmdb.api_key` 读取，未打印未入库）待补 0（`shared_tmdb_rated` 2 / `below_min_votes` 14 / `title_mismatch` 6 / `year_mismatch` 2）；`backfill_rating_bangumi.py` 无评分 169 / 绑定 subject 65 / 候选 0；169 部缺评分的全部是单季作品，media-index 里 45 部有同名同年同集数候选但 `score_anilist` 为 null（AniList 本条本身无评分）、7 部集数不符、5 部年份不符、112 部标题无候选 → 工作级 rating 暂无新来源。`--search 40`（placeholder 最多的 40 部无缓存作品）命中 0，且实测 B 站搜索接口在批量请求后返回 HTTP 412（反爬），搜索路径暂不可依赖。
- 单测：新增 `tests/test_backfill_episode_titles_bili.py` **17** 项（占位判定、中文/假名/谚文/超长拒绝、`<em>` 与版本后缀清理、标题规范化全等、单季连续集号、命中/未匹配/标题不符/集数不符/无有效长标题、多季跳过、只补占位、apply 写 catalog+NFO+provenance 与幂等、NFO 缺标签插入与 XML 转义、搜索记录门槛、`--search` 仅缓存命中项）；主仓全量 **1092** 通过（skipped 2），`builtin_meta/automation` **123** 通过。
- 提交：`builtin_meta` `40ca8eded`（catalog + 47 NFO + provenance；未含 `video-source-state.json` / `.sources.json` / `.catalog_hash`）、主仓（新工具 + 单测 + README + 本记录 + 子模块指针）。
