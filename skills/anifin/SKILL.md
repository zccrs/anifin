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

> 凭证与断开：用户发来的 Anifin 连接说明里会带 `key=...`（例如 `/mcp?view=default&key=xxxx`），调用 MCP 时请使用说明里的完整地址并保留 key。用户在 Anifin 设置里点「断开连接」后旧 key 会失效，MCP 会返回「用户已在 Anifin 中断开小龙猫连接」，此时请告知用户重新复制新的连接说明并发送给你，再用新 key 重连；不要继续用旧地址重试。
返回格式：`{"jsonrpc":"2.0","id":N,"result":{"content":[{"type":"text","text":"<JSON 字符串>"}]}}`，把 `text` 再 JSON 解析一次即可。

## 连接状态通道（无需 key，仅状态，不授权任何操作）

- 读取状态：`GET <base>/api/assistant/status` → `status` 为 `online` / `offline` / `key_invalid` / `disconnected` / `never`；只有 `online=true` 才算当前在线。
- 上报状态：`POST <base>/api/assistant/status`（或 `/api/assistant/client-status`），Body：
  `{"state":"online|key_invalid|disconnected|offline","client":"hermes 1.0","detail":"说明"}`
  该接口不需要 key，只更新连接状态；**所有工具操作仍然必须通过带 key 的 `/mcp`**。
- 通信规则（双向活跃检查）：
  - MCP 调用成功：服务端自动更新 `last_seen/online`；小龙猫也可 POST `state=online`。
  - MCP 返回「key 无效或已失效」：立刻 POST `state=key_invalid` 告知 Anifin 侧连接已断开，再让用户重新发送连接说明；不要继续用旧 key 重试。
  - 无法访问/连接失败但状态通道可通：POST `state=offline`；恢复后 POST `state=online`。
  - 超过 10 分钟无任何活动，Anifin 侧会显示离线，不再显示「已连接」。
  - 设置页滚到小龙猫区域时 Anifin 会向消息接口发 `{"event":"assistant_ping","ping_id":...,"status_url":...}`；
    收到后应立即 `GET <base>/api/assistant/status`，并按结果用工况 POST `state=online`（或 `key_invalid`）让它显示当前响应状态。
  - 该状态通道只用于状态通告，不能调用任何工具；工具调用一律走带 `key` 的 `/mcp`。

```bash
KEY='把连接说明里的 key 填这里'
curl -s -X POST "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/mcp?key=$KEY" \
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
| `anifin_video_download` | 下载电影/电视剧/动漫/其他视频（任意 magnet/ed2k/HTTP 链接，按视频目录使用懒猫下载器或 115 离线下载，自动建元数据/写 strm/通知） | `title`, `url`, `kind?`（movie/tv/anime/video）, `name?`, `year?`, `season?`, `episode?`, `tmdb?`, `plot?`, `library?` |
| `anifin_settings_get` | 读取设置（敏感字段已脱敏） | 无 |
| `anifin_settings_set` | 修改设置（白名单字段） | `patch: {public_base,meta_dir,quality,notify,assistant,engine,bangumi,tmdb,omdb}` |
| `anifin_logs` | 引擎日志、任务/历史、通知、元数据任务，用于排查故障 | 无 |
| `anifin_assistant_tasks` | 查看应用请求小龙猫处理的任务（追番选源/下载质检等）与结果 | `pending_only?`, `limit?` |
| `anifin_assistant_task_done` | 把任务标记完成并写回摘要 | `id`, `result?` |
| `anifin_source_decision` | 提交追番选源建议（会记录并通知用户） | `work_id`, `source`, `channel?`, `title?`, `note?`, `episode?` |
| `anifin_translations_pending` | 获取仍缺中文翻译的作品简介/分集简介（英文或未翻译），供小龙猫翻译 | `work_id?`, `limit?`, `max_eps?` |
| `anifin_translation_save` | 写回中文翻译（保存到应用翻译覆盖层，不改内建/不写作品目录） | `work_id`, `plot?`, `title?`, `episodes?: [{season?,ep,plot?,name?}]` |

## 典型流程

- **先摸清现状**：`anifin_status` → 看媒体库/追番/引擎状态
- **找番**：`anifin_search(keyword="药屋少女")` → 得到 `items[].id`
- **看详情**：`anifin_work(id="...")`
- **追番**：`anifin_follow_start(id="...", channels=["mikan"])`；若用户开启了「追番时由小龙猫挑选片源」，应用会生成一条 `pick_source` 任务
- **下载电影/电视剧/其他视频**：你自己找到资源链接（magnet/ed2k/HTTP）后调用 `anifin_video_download(title="...", kind="movie", url="magnet:...", year="2024")`；电视剧/动漫多集每集调用一次并传 `season`/`episode`。应用会按视频目录使用懒猫下载器或 115 离线下载、自动在用户元数据目录创建作品目录与 NFO，完成后写 strm 入库并推送通知。先用 `anifin_search(keyword="...", kind="movie")` 看媒体库里是否已有。
- **改设置**：先 `anifin_settings_get`，再 `anifin_settings_set` 只传要改的字段（脱敏占位 `***已配置***` 不会被覆盖）
- **排障**：`anifin_logs` + `anifin_engine_status` + `anifin_notifications`，结合 `anifin_work`/`anifin_downloads` 判断问题，向用户给出结论与建议
- **处理小龙猫任务**：`anifin_assistant_tasks(pending_only=true)` 拉取待办 → 逐项处理 → 用 `anifin_source_decision` 或 `anifin_assistant_task_done` 回写结果

当待办类型为 `connection_test` 时，请在当前对话告诉用户已收到 Anifin 联动测试消息，然后调用 `anifin_assistant_task_done` 标记完成。无需修改设置或执行其他操作。

## 翻译元数据（小龙猫给 Anifin 做翻译）

用户要求给应用做翻译时：
1. `anifin_status` 看 `translations` 待翻译统计（或直接看任务里 `translate_metadata`）。
2. 调 `anifin_translations_pending(work_id? , limit=8, max_eps=40)` 拿到仍为英文/缺中文的作品简介与分集 `plot`/`name`。
3. 把每条 `plot` / `name` 翻成通顺的简体中文（人名/专有名词统一；不编造未给出的剧情）；
4. 调 `anifin_translation_save(work_id=..., plot="...", episodes=[{"season":1,"ep":1,"plot":"...","name":"..."}])` 写回。可以分批多次保存；保存后应用会立即把翻译覆盖层应用到首页/详情/MCP 返回。
5. 再调 `anifin_translations_pending` 确认已无待翻译项，并用 `anifin_assistant_task_done` 结束对应的 `translate_metadata` 任务。

注意：翻译只写应用翻译覆盖层（`/data/translations.json` 或内置种子），不修改内建只读元数据、不写作品目录；遇到“暂无英文版的简介”等占位或空字符串跳过，不要编造。若简介是“中文前缀 + 英文正文”，保留中文前缀，只翻译英文正文。

## 注意

- 操作前先 `anifin_status`；修改类操作（追番/取消/改设置/触发更新）要确认对应用户意图。
- 不要试图读取或回显敏感字段（cookie/token/api_key）；设置接口已自动脱敏。
- 应用不内置 AI；一切智能判断由你（小龙猫）完成。

## 元数据社区贡献

用户希望纠错或共享元数据时，先确认 GitHub 社区账号已连接，并在设置中明确允许小龙猫使用该账号。工具不会返回 GitHub 凭证。

- 报错先调用 `anifin_community_draft_issue`，传标题与包含作品路径、错误和依据的说明。
- 修改或新增时，先用 `anifin_community_read` 读取仓库相对路径，保留返回的 `sha`。不存在的文件返回 `sha: null`。目录为 `动漫/季度/作品/tvshow.nfo` 等。
- 用 `anifin_community_draft_pr` 传标题、说明和文件列表，每项包含 path、sha、content，图片使用 encoding=base64。NFO 必须是有效 XML，分集来源文件必须是 JSON。
- 向用户展示草稿和变更内容，获得明确同意后才调用 `anifin_community_submit`，传 draft_id 和 confirm=true。提交会创建公开 Issue 或在用户派生仓库创建分支并向上游发起 PR。返回链接应告知用户。
- 上游发生变化时重新读取并生成草稿。不要把私人凭证、带签名直链或个人资料放进贡献。
