---
name: anifin
description: 连接并操作 Anifin（追番/媒体库应用）：查番、追番、下载电影/电视剧/其他视频、改设置、查日志排障、处理追番选源等小龙猫任务。
---

# Anifin 追番应用（小龙猫技能）

Anifin 是懒猫微服上的番剧媒体库与追番应用，包名 `cloud.lazycat.app.anifin`，对外域名 `https://anifin.zccrs.heiyu.space`。本技能教 agent 如何连接并操作它。

## 连接方式（任选其一）

1. **微服原生 MCP（小龙猫首选）**：本应用已导出 MCP provider（id `default`）与 Skill。按系统 `lazycat-local-resource` 规则发现后连接：
   - `http://app.cloud.lazycat.app.anifin.lzcx/mcp?view=default`（走平台代理时带上 `X-HC-USER-TICKET`）
2. **同设备内网直连（无需鉴权）**：`POST http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/mcp`
3. **公网**：`POST https://anifin.zccrs.heiyu.space/mcp`
4. **重新读取本技能**：`GET https://anifin.zccrs.heiyu.space/skill`

协议：Streamable HTTP / JSON-RPC 2.0，无状态，支持 `initialize`、`tools/list`、`tools/call`、`ping`。
返回格式：`{"jsonrpc":"2.0","id":N,"result":{"content":[{"type":"text","text":"<JSON 字符串>"}]}}`，把 `text` 再 JSON 解析一次即可。

```bash
curl -s -X POST "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/mcp" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"anifin_status","arguments":{}}}'
```

## 工具

| 工具 | 作用 | 参数 |
|---|---|---|
| `anifin_status` | 媒体库/追番/引擎总体状态 | 无 |
| `anifin_search` | 全库搜索（动漫/电影/电视剧都支持，不受季度限制） | `keyword?`, `quarter?`, `kind?`（movie/tv/anime/video）, `limit?` |
| `anifin_quarters` | 列出所有季度 | 无 |
| `anifin_work` | 作品详情（简介/评分/集数/分季剧集/是否已追番） | `id` |
| `anifin_follow_list` | 追番列表（含渠道） | 无 |
| `anifin_follow_start` | 开始追番 | `id`, `name?`, `channels?`（如 `["mikan"]`、`nyaa`、`bilibili`） |
| `anifin_follow_remove` | 取消追番（不删文件） | `id` |
| `anifin_check_updates` | 立即触发追番检查更新（后台） | 无 |
| `anifin_engine_status` | 引擎状态、最近日志、任务 | 无 |
| `anifin_notifications` | 通知列表（新集下载完成等） | `limit?`, `unread_only?` |
| `anifin_downloads` | 下载任务与历史 | 无 |
| `anifin_video_download` | 下载电影/电视剧/动漫/其他视频（任意 magnet/ed2k/HTTP 链接，走 115 离线下载，自动建元数据/写 strm/通知） | `title`, `url`, `kind?`（movie/tv/anime/video）, `name?`, `year?`, `season?`, `episode?`, `tmdb?`, `plot?`, `library?` |
| `anifin_settings_get` | 读取设置（敏感字段已脱敏） | 无 |
| `anifin_settings_set` | 修改设置（白名单字段） | `patch: {public_base,meta_dir,quality,notify,assistant,engine,bangumi,tmdb,omdb}` |
| `anifin_logs` | 引擎日志、任务/历史、通知、元数据任务，用于排查故障 | 无 |
| `anifin_assistant_tasks` | 查看应用请求小龙猫处理的任务（追番选源/下载质检等）与结果 | `pending_only?`, `limit?` |
| `anifin_assistant_task_done` | 把任务标记完成并写回摘要 | `id`, `result?` |
| `anifin_source_decision` | 提交追番选源建议（会记录并通知用户） | `work_id`, `source`, `channel?`, `title?`, `note?`, `episode?` |

## 典型流程

- **先摸清现状**：`anifin_status` → 看媒体库/追番/引擎状态
- **找番**：`anifin_search(keyword="药屋少女")` → 得到 `items[].id`
- **看详情**：`anifin_work(id="...")`
- **追番**：`anifin_follow_start(id="...", channels=["mikan"])`；若用户开启了「追番时由小龙猫挑选片源」，应用会生成一条 `pick_source` 任务
- **下载电影/电视剧/其他视频**：你自己找到资源链接（magnet/ed2k/HTTP）后调用 `anifin_video_download(title="...", kind="movie", url="magnet:...", year="2024")`；电视剧/动漫多集每集调用一次并传 `season`/`episode`。应用会加入 115 离线下载、自动在用户元数据目录创建作品目录与 NFO，完成后写 strm 入库并推送通知。先用 `anifin_search(keyword="...", kind="movie")` 看媒体库里是否已有。
- **改设置**：先 `anifin_settings_get`，再 `anifin_settings_set` 只传要改的字段（脱敏占位 `***已配置***` 不会被覆盖）
- **排障**：`anifin_logs` + `anifin_engine_status` + `anifin_notifications`，结合 `anifin_work`/`anifin_downloads` 判断问题，向用户给出结论与建议
- **处理小龙猫任务**：`anifin_assistant_tasks(pending_only=true)` 拉取待办 → 逐项处理 → 用 `anifin_source_decision` 或 `anifin_assistant_task_done` 回写结果

## 注意

- 操作前先 `anifin_status`；修改类操作（追番/取消/改设置/触发更新）要确认对应用户意图。
- 不要试图读取或回显敏感字段（cookie/token/api_key）；设置接口已自动脱敏。
- 应用不内置 AI；一切智能判断由你（小龙猫）完成。
