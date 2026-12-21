# 外部项目研究报告（Phase 0）

> 目的：在动手改代码/清洗数据前，先确认每个项目的数据结构、许可、可用字段与接入方式。
> 结论会用于重排 Anifin 后续待办。研究日期：2026-12-21。本文只记录研究与本地实测，不改正式环境。

## 总览结论

1. **media-index** 最适合补「分集标题 / 分集简介 / 分集剧照 / 播出日期 / 时长 / AniList/TMDB/MAL/Bangumi ID」。
2. **open-ani/bangumi-tmdb** 最适合做「Bangumi 章节 → TMDB 剧集」的确定性逐集映射与跨季纠错。
3. **Fribb/anime-lists** 适合做跨站 ID、季号（season.tvdb/tmdb）与集数偏移（episode_offset）。
4. **bangumi-data** 适合补「正版观看平台」链接，和 `.sources.json` 的下载来源分开展示。
5. **AnimeAtlas** 的字段级 provenance + GitHub Issue 审核发布机制适合作为社区纠错模板。
6. **dantalian** 只参考 NFO 规范（GPLv3，不复制代码）。
7. **115-Station / 115 Media Hub / Openlist-Ani / AutoBangumi** 分别提供播放链路、任务状态机、插件事件的最佳样例。

## 1. media-index

- 仓库：`pommieyewear/media-index`（曾名 anilili-metadata；本机镜像 `git.gay/itsmechinmoy/anilili-media-index`）
- 许可：**MIT No Attribution**（LICENSE，Copyright 2026 sanilili）
- 数据源：AniList + TMDB；每日重建；`data/sync-status.json` 显示 generator `konoha_build.py`，`last_updated 2026-12-20T10:58:59Z`
- 规模：`index.json` 21,069 条；README 称约 20,800 作品 / 135,000 集；`stats.json` formats：TV 5108 / MOVIE 2959 / OVA 3778 / TV_SHORT 1302 / SPECIAL 1732 / ONA 3455 / MUSIC 2651
- 目录：
  - `index.json`：id/title/slug/poster/poster_color/year/status/format/episodes/score/popularity/genres
  - `id-map.json`：21,070 条；key=AniList id，value 含 `tmdb`, `tmdb_type`, `mal`, `kitsu`, `anidb`, `simkl`, `tvdb`, `tvdb_season`, `confidence`, `bangumi`, `bangumi_confidence`
  - `anime/<floor(anilist_id/1000)>/<id>/index.json`：ids、titles(romaji/english/native)、format/status/season/season_year/episodes/duration/description/genres/score_anilist/popularity/images(poster/banner/logo)、`anilist` 原始数据、`series`、`recommendations`、`bangumi`（id/name/name_cn/search_names/confidence）
  - `anime/<shard>/<id>/episodes.json`：数组 [{number, title, overview, air_date, still, runtime, rating}]
- 关键设计：
  - **集号按位置从 1 重编**，解决 TMDB 把多季合并成一条长季导致第 2 季从 13 开始的问题（README 明确）。
  - 缺 `episodes.json` 表示没有高置信度 TMDB 匹配（刻意不产出，避免拿别番剧照错配）。
- 本地对 Anifin 实测：
  - 标题（含 Bangumi 中文名/别名）匹配 **1618 / 1923 部**；唯一候选 1577 部。
  - 单季作品且年份/集数验证后选中 **1073 部**；可补 454 条空白/占位分集简介（需翻译）。
  - 本库缺分集剧照 5345 集（但选中作品大多已有剧照；缺图集中在未匹配/国产作品，需扩大匹配/其他来源）。
  - `id-map` 中带 `bangumi` 字段（21k 条），可反向按 Bangumi ID 建立关联。
- 接入建议：
  - 下载/同步 `index.json`、`id-map.json` 与按需 `anime/...` 单作品 JSON，不把 397MB 全量塞进应用。
  - 分集简介、标题先用英文/日文读取，再走翻译流水线写入中文。
  - 现有 `tools/import_media_index.py` 只做保守匹配（标题规范+年份+集数+季号），支持 `--translate`；后续补：剧照下载、分集 `rating` 只作为**来源评分**记录（禁止平均计算）、multis-season 映射。
- 风险：MIT-0 只覆盖仓库代码/数据？图片是 TMDB/AniList CDN URL，需按各自条款（TMDB attribution、AniList 条款），不能重新授权；使用时要标注来源。

## 2. open-ani/bangumi-tmdb

- 仓库：`open-ani/bangumi-tmdb`（本机 `datasets/bangumi-tmdb`，137MB shallow clone）
- 许可：脚本 MIT，映射/种子 **CC BY 4.0**（LICENSE-DATA）；NOTICE 要求署名；TMDB API 使用不受 TMDB 背书。
- 数据现状（README，Archive 2026-12-15）：
  - AniList 底库 31,680 动画条目；已建立映射 20,416（64.4%）：电影 7141、TV 指定到季 13,202、TV 仅作品 73。
  - 逐集对应 18,315 条带规则，共 212,870 条 Bangumi 章节→TMDB 集/电影；覆盖本篇 78.4%。
  - 147,421 话有 TMDB 剧集图（69.5%）。
  - 来源：codex 13,149 / deterministic 6,798 / seed 469 / community 0。
  - 本地 `data/*.json` 实测 20,416 个文件、245,874 个 episode id 条目、11,712 个带 rules。
- 单个映射文件结构（`data/<bangumi subject id>.json`）：
  - `bangumiId`, `targets`[{id, season, type:tv/movie}], `rules`[{bangumiType,start,end,episodeStart,season,tmdbId}], `episodes`[{id, sort, type}], `provenance`{method, source, evidence, verifiedAt}, `locked`, `overrides`
- 发布消费文件（Release）：`manifest.json`（schema、counts、SHA-256）、`subjects.json`、`episodes.json`（`bangumiEpisodeId`→`targets`[{type,id,season,episode}]）、`coverage.json`（complete/partial/season-only/work-only/movie/no-episodes/unresolved/unanalyzed + missing/noImage 列表）。
- 质量机制：TMDB 在线核验；放送日期 ±1 天；集数范围一致推导；模型研究读取的候选必须真实；`locked` 人工锁定不被自动化改；错误映射 108 条标记待修复。
- 接入建议：
  - 同步最新 Release 的 `manifest/subjects/episodes/coverage`（比 clone 仓库轻），校验 SHA-256。
  - 用 Bangumi subject id（本库目前约 184 部有 `bangumiid`；可后续补匹配）关联 `rules`，为我们的 `SxxEyy` 建立 canonical episode offset；用于来源匹配/分集偏移/跨季纠错。
  - 缺集、多季合并、TMDB 编号偏移场景优先用该表的明确 targets 覆盖默认按位置推断。
  - 读取 `coverage.json` 的 `noImage/missing` 避免把无图/未映射当缺口。
- 待做：写 `tools/import_bangumi_tmdb.py` 投影为本地紧凑索引（bangumi id + bangumi episode id → tmdb targets），并加测试。

## 3. Fribb/anime-lists

- 仓库：`Fribb/anime-lists`；由 `anime-lists-generator` 合并 `anime-offline-database` + `Anime-Lists/anime-lists`。
- 许可：需按仓库 LICENSE（数据来自多个上游，使用时要保留上游署名；具体以仓库 LICENSE/NOTICE 为准）。
- 字段（README）：
  - `anime-list-full.json`（也提供 mini/reduced）：`type`, `anidb_id`, `anilist_id`, `mal_id`, `themoviedb_id`{`tv`: id, `movie`: [ids]}, `imdb_id`[], `tvdb_id`, `season`{`tvdb`,`tmdb`}, `episode_offset`{`tvdb`,`tmdb`}, 其他站 id。
  - `indices/<source>.json`：按来源 ID 定位数组下标；`collections/<source>.json`：双向关联作品集合；`anime-lists-reduced`、`anime-offline-database-reduced`。
  - 注意：`themoviedb_id.tv` 是单值，`movie` 是数组（README 明确）。
- 接入建议：
  - 只投影需要的 `anidb/anilist/tmdb/tvdb/mal + season + episode_offset`，生成 ~几 MB 本地索引，不整包进应用。
  - 用 `episode_offset` 处理“TMDB 第 2 季从 13 集编号”或跨季偏移；用 collection 判断 series/season 归属，修复重复条目。
  - 与 bangumi-tmdb、media-index 交叉验证：多源一致才自动写入，冲突记录待人工确认。

## 4. bangumi-data

- 仓库：`bangumi-data/bangumi-data`；数据在 npm/CDN `dist/data.json`（v0.3.x）。
- 许可：**CC BY 4.0**（注明来源 bangumi-data 即可）。
- 内容：动画番组及放送/资讯/资源站点；条目含标题、年份/开始时间、外部 ID（bangumi/tmdb/anidb/aniList 等）、site 列表（site 标识、id、url、type: `onair`/`info`/`resource`、region）。
- 接入建议：
  - Action 定时拉取 `dist/data.json`，按 Bangumi subject id / 标题+年份匹配，写入每部作品的 `platforms`（单独 `platforms.json` 或 catalog 字段）。
  - 详情页新增「正版观看平台」卡片；按地区分组，标明 `onair`；与「候选下载来源 `.sources.json`」完全分开显示。
  - 页面/元数据注明来源 bangumi-data (CC BY 4.0)。
- 待确认：`dist/data.json` 的站点名称有时为英文/日文，展示前按需做中文标签映射（平台名可保留品牌名）。

## 5. AnimeAtlas

- 仓库：`ModerRAS/AnimeAtlas`；许可 **MIT**；数据以 SQLite 快照发布（固定链接 `releases/download/download/animeatlas.sqlite`），仓库也给 JSON 索引 + CLI。
- 数据模型：`series -> media -> episode`；SQLite 表：series, media(season/part/cour, metadata_json, provenance_json), series_aliases, aliases(value/normalized/language/type/source/confidence), provider_refs, episodes, episode_provider_refs, episode_numbers(namespace, number_value, source), search_tokens, release_info。
- 关键机制：
  - 字段级 provenance：每个值记录来源数据源、字段、规则。
  - 别名候选集合；同名别名在不同 installment 间重复合法，只有能唯一解析的才暴露为唯一别名。
  - 剧集编号带命名空间（`bangumi:ep`, `bangumi:sort` 等），防止跨季静默混淆；每集只属于一个 media。
  - 社区贡献：Issue 表单（recognition / season-episode error）→ 维护者打 `approved` → Actions 校验/导入/生成/检查 → 提交到 `source/`、`db/`、`generated/` 并刷新 SQLite release；未批准不写正式数据。
- 接入建议（可先轻量落地）：
  - 为我们的作品/季度/剧集加 `provenance` 或 `sources` 字段（source + field + rule + confidence），至少在评分、中文翻译、外部 ID、来源匹配上记录。
  - 社区纠错采用 GitHub Issue 表单 + `approved` 标签门禁；站内「纠错」按钮可生成预填 issue/本地贡献记录，审核后进入 `user-library-upper` 或官方仓库。
  - 剧集内部保留 `bangumi_ep` / `tmdb_ep` 等命名空间，匹配来源时按源校验，不能只靠总集号。

## 6. dantalian

- 参考其 NFO 生成规则（**GPLv3，禁止复制代码**）：
  - Bangumi 数据生成 Kodi/Jellyfin 兼容的 `tvshow.nfo` + 分集 NFO；
  - SP/OVA 不粗暴塞进 Season 00，单独处理；
  - 标准文件名+同名 NFO 配套；
  - 匹配失败可手动指定 Bangumi subject id；
  - 不覆盖用户已有观看数据的 NFO；
  - 支持自定义文件名正则/多语言标题选择。
- 接入原则：只参考规则与字段兼容性，重写实现并加来源声明。

## 7. 115-Station（播放链路）

- 仓库：`pancras-loe/115-station`（DaisyYijin/STRMhub 二次开发；Go 单体 + Vue）；README/AGENTS 显示播放链路 `proxy.go`/`embyproxy.go`/`embyplayback.go`/`playmode.go`/`playproxy.go`。
- 播放实现（从 AGENTS 与文档确认）：
  - 302 直连 115 CDN（服务器不转发视频流量）；也支持本机中转（`playmode.go`/`playproxy.go`），全局 `playback.mode` + 按用户 + 每账号连接上限 `max_conns` + `transcode` 开关。
  - **直链缓存 / 在途合并**：`playbackCacheKey`；缓存键不带 UA（实测分享直链不绑 UA）；`proxyDownloadURLFull`/`shareDownloadURLFor` 分流 `/d/` 直链和 `s~` 分享链；解析并发合并。
  - 账号连接上限：中转连接名额算到分享登记账号 `shareAcctOf`。
  - 302 失败明确报错，不静默退化成中转（空 UA 曾导致静默中转被删）。
  - 反代鉴权：Emby 服务器自己的探测/转码请求一律 302；经本站反代的按 `authorizeEmbyPlayback` 核验用户 id（用 `playGrant.user`，不信任请求里 UserId）；直连 8096 的按全局默认。
- 对 Anifin 的直接映射：
  - 已在 `app/v115.py` 实现直链短缓存（120s）+ 同 key singleflight + 账号级 BoundedSemaphore（默认 4）+ 405/429/190044 冷却退避 5→30s；`app/direct_stream.py` 增加失败后强制重解析一次。
  - 还需补：真实的 Range/断流恢复测试、并发释放/冷却单元测试、按用户/账号更细的配额设置、302/中转显式开关与空 UA 策略对齐。

## 8. 115 Media Hub（任务系统）

- 仓库：`xianer235/115-media-hub`；MIT；FastAPI + Docker。文档 `docs/cross-copy.md` 等。
- 关键机制：
  - 跨盘复制（115/夸克/阿里两两）：取直链流式读取并算 SHA1/MD5 → 目标秒传探测 → 分片上传 → 回调/complete；暂存 `cross_copy_tmp`；任务结束（成功/失败/取消）清理暂存，容器强杀留下的 `xcopy-*.part` 启动时及每 30 分钟清理（>24h 作废）。
  - 断点续传：记录分段边界，重试从对齐边界续；源文件哈希变更则断点作废；数据库保存状态，重启不丢。
  - 去重：同名同大小已存在跳过；已 skipped 不再每轮入队；Folder ≤2000 文件/20 层限制。
  - 订阅补源：只补实际缺的集（按目标目录已落地文件集合，不只是最高集）；先转存到夸克中转 → 复制 → 自动改名对齐订阅命名 → 清理中转。
  - 播放支持 302 直跳 / 服务端中转 / 307 中继。
- Anifin 已有：`add_video_download` 按 infohash 去重、下载记录占位、115 离线任务恢复、`_kids115` 15s 缓存、`_V115_CACHE`。
- 待补：持久化任务状态机、按 `(provider, infohash, target)` 全量去重、已完成/跳过历史去重、临时目录 `Anifin-*`/`xcopy` 清理、失败冷却与断点重试、跨盘补源/缺集集合判断测试。

## 9. Openlist-Ani

- 仓库：`TwooSix/Openlist-Ani`；Python；RSS → OpenList 离线下载 → AI/正则+TMDB 解析 → 重命名入库。
- 状态机：RSS 发现 → 解析 → TMDB 校验 → 提交离线 → 文件检测 → 移动/整理 → 完成；失败重试；持久化任务与去重；候选优先级（fansub/quality/languages）。
- 对 Anifin：可把 `tasks/history` 从单列表升级为持久任务记录（阶段/进度/错误/重试次数/来源/目标/唯一键），SSE 输出状态；任务完成后再整理和刷新媒体库，不在请求线程里做全流程。

## 10. AutoBangumi

- 仓库：`EstrellaXD/Auto_Bangumi`（4.0 插件化重构）；文档 `autobangumi.org/en/dev/plugins`。
- 机制：
  - 插件 SDK（Python 包，进程内），manifest 校验 sdk 版本；extension points：downloader、notifier、llm_provider、search_site、scheduled_task、metadata_provider、rename_strategy、media_files、conflict_policy、api_router、mcp_tool/resource；hooks：torrent.filter、title.parsed、torrent.adding、http.request、torrent.organized、hardlink.linked 等。
  - 内置 `media-server-refresh` 插件订阅 `torrent.organized`/`hardlink.linked`，有 `delay` 防抖：首个事件后等 delay 秒，期间共享一次刷新；延迟后再来事件再刷一次。
  - 社区插件通过签名目录/本地插件启用，内建插件用同一 SDK。
- 对 Anifin：先做内部事件总线（download.* / library.updated / follow.added），媒体库刷新防抖；再考虑插件 SDK（先内置来源/解析器/通知，不做第三方市场）；这也能把现有散落的 hook 规范化。

## 11. 评分规则的研究结论（用户强制）

- **只拉取现成评分，禁止计算/平均**：
  - Bangumi：每季若是独立 subject，取该 subject 的 `rating.score`；整部作品取既有 `rating`。
  - TMDB：`season/<n>` 的 `vote_average`（需 API key / 或已缓存数据）；作品 `vote_average`。
  - AniList/media-index：每个 AniList 条目（通常一季一条）`score` 0-100，可按来源明确换算为 10 分制（换算系数固定、记录来源/原值）。
  - 无来源评分 → 留空；不能把分集 rating 平均当季评分。
- 当前本地数据里此前生成的 564 个「分集均值」季评分必须删除/回退；后续只保留有来源的评分并写入 `rating_source`/`provenance`。

## 12. 翻译流水线研究结论

- 允许拉取英文/日文资料，但入库前必须翻译成简体中文；原文保留在缓存/来源字段。
- 现有 `builtin_meta/translation_cache.json` 已有 885 条英→中缓存，可复用。
- 新脚本 `tools/translate_util.py` 使用 Hermes 托管的 OpenAI-compatible endpoint，批量翻译、持久化缓存、不打印 key；`tools/import_media_index.py --translate` 仅在翻译成功时才写入中文简介。
- 需要补：翻译质量抽样（数字、人名、长文本）、翻译失败跳过并在报告中列明、后续作品简介/角色名批量翻译。

## 13. 后续实施优先级建议（按研究调整）

P0：
1. 清理已自动计算的季评分，启用“只拉取现成评分”规则并记录 provenance。
2. 把 `media-index` 翻译后的分集简介接入并验证；下载缺失剧照（只对高置信匹配）。
3. 接入 `bangumi-tmdb` Release 投影 + `Fribb` 投影，用于多季/跨季/集数偏移校验。
4. 补 115 播放缓存/限流/重解析测试，修完现有主仓单测基线。
P1：
5. 任务去重/持久状态机/临时目录清理（参考 115 Media Hub/Openlist-Ani）。
6. 事件总线 + 媒体库刷新防抖（参考 AutoBangumi）。
7. bangumi-data 平台链接（Action + 详情页）。
8. AnimeAtlas 风格 provenance + Issue 审核机制设计。
P2：
9. dantalian NFO 规范校对。
10. 一键补全缺失季度（用户层）与全量来源/弹幕回填。
