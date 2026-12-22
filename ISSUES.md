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

## 当前仍需推进的实际事项

- 数据补齐：分集剧照、分集简介、作品级简介、fanart（按用户口径不强行补无来源的冷门/国产作品）
- 视频来源覆盖：继续通过 Mikan / DMHY / ACG.RIP / Nyaa 等公开来源补 `.sources.json`
- 配音演员 cast 覆盖：按 curated 映射批量补全已跑完（映射内 1,180 部中 898 部有 cast.json；剩余 282 部 Bangumi 角色数据为空，均在 7 天重试窗口内）；后续只能靠 `tools/enrich_cast.py` 的搜索匹配或补映射
- 元数据清理：仅保留有证据的审计项，不再产生「人工复核」待办
- 播出日期可疑集：规则已细化为 `early`/`copy`/`outlier` 三类（`tools/sync_episode_nfo_plots.py`），本轮写入 26 集；仍有 1,915 集（`early` 1,821 + `copy` 12 + `outlier` 82）待核实，其中 `early` 多为整季抄了本系列更早一季的日期（如凡人修仙传 第五季），需先修 catalog 源数据，详见 `audit_episode_aired.md`
- 外部项目后续集成：media-index 剧照/简介回填、Fribb 集数偏移在更多链路使用；插件体系暂不做

## 本轮核实数据（2026-12-23）

- Bangumi 映射：1,228 / 1,923 部作品有 subject（本轮新增 270 部；工具 `tools/validate_bangumi_mapping.py`，需同时满足季号唯一、年份 ±1、标题相似、集数不矛盾，默认 dry-run）
- 配音演员 cast.json：1,167 / 1,923 部（本轮 +97 部 / 1,800 条演员，其中 1,651 条带头像且图片文件全部存在；`builtin_meta/automation/sync_cast.py --limit 240 --apply`）。映射（1,228 部有 subject）内 898 部已有 cast，余 282 部 Bangumi 角色列表为空（cast-state 记录 cast_count=0）
- 分集简介为空：9,017 集 / 662 部作品（占位文案已清空，按用户口径不硬补无源条目）
- 分集剧照缺失：4,918 集；分集 NFO 缺 `<aired>`：4,048 集（其中 1,941 集为年份可疑跳过）
- 分集 NFO `<aired>`：本轮再补 26 集（3 部作品）→ NFO 带 `<aired>` 19,777 集；catalog 有日期而 NFO 仍缺 1,915 集（全部为可疑日期跳过）；catalog 本身无日期（无源）4,048 集
- 单测：主仓 408 项通过（skipped 2），`builtin_meta/automation` 99 项通过
