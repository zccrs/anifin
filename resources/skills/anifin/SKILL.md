---
name: anifin
description: 连接并操作 Anifin（追番/媒体库应用）：查番、追番、下载电影/电视剧/其他视频、改设置、查日志排障、处理追番选源等小龙猫任务。
---

# Anifin 追番应用（小龙猫技能）

Anifin 是懒猫微服上的番剧媒体库与追番应用，包名 `cloud.lazycat.app.anifin`。对外地址以用户连接说明/当前实例的 `public_base` 为准，本技能不写死域名。

## 连接方式（任选其一）

连接地址直接使用用户发来的 Anifin 连接说明（里面带完整 `/mcp?...&key=...` 地址）。
1. **小龙猫/本机首选**：说明里给出的 MCP 地址（通常走应用导出的 MCP provider；平台代理请求需按平台规则携带 `X-HC-USER-TICKET`）。
2. **备用**：若首选地址不通，使用说明里给出的对外地址 `<public_base>/mcp?...`。
3. **重新读取本技能**：`GET <public_base>/skill`。

> 技能与代码不写死个人域名或内网地址；`<public_base>` 以 Anifin 设置/连接说明或 `/api/about` 返回的 `public_url` 为准。

协议：Streamable HTTP / JSON-RPC 2.0，无状态，支持 `initialize`、`tools/list`、`tools/call`、`ping`。

> 凭证与断开：用户发来的 Anifin 连接说明里会带 `key=...`（例如 `/mcp?view=default&key=xxxx`），调用 MCP 时请使用说明里的完整地址并保留 key。用户在 Anifin 设置里点「断开连接」后旧 key 会失效，MCP 会返回 key 无效/连接已断开，此时请告知用户重新复制新的连接说明并发送给你，再用新 key 重连；不要继续用旧地址重试。
返回格式：`{"jsonrpc":"2.0","id":N,"result":{"content":[{"type":"text","text":"<JSON 字符串>"}]}}`，把 `text` 再 JSON 解析一次即可。

## 连接状态通道（无需 key，仅状态，不授权任何操作）

- 读取状态：`GET <base>/api/assistant/status` → `status` 为 `online` / `offline` / `key_invalid` / `disconnected` / `never`；只有 `online=true` 才算当前在线。
- 上报状态：`POST <base>/api/assistant/status`，Body：
  `{"state":"online|key_invalid|disconnected|offline","client":"hermes 1.0","detail":"说明"}`
  该接口不需要 key，只更新连接状态；**所有工具操作仍然必须通过带 key 的 `/mcp`**。
- 通信规则（连接过即保持在线，不因静默自动离线）：
  - MCP 调用成功：服务端自动更新 `last_seen/online` 并清除待回应探测；小龙猫也可 POST `state=online`。
  - MCP 返回「key 无效或已失效」：立刻 POST `state=key_invalid` 告知 Anifin 侧连接已断开，再让用户重新发送连接说明；不要继续用旧 key 重试。
  - 平时没有通信不会判为离线；只有 key_invalid 上报、Anifin 发消息后 180 秒无回应、手动连接检查后 180 秒无回应这三种情况会显示断开（`state=offline` / `state=disconnected` 上报仅记录，不触发断开）。之后任意有效 MCP 调用或 POST `state=online` 即自动恢复在线。
  - 设置页滚到小龙猫区域或用户点「检查连接」时 Anifin 会向消息接口发 `{"event":"assistant_ping","ping_id":...,"status_url":...}`；
    收到后应立即 `GET <base>/api/assistant/status`，并按结果用工况 POST `state=online`（或 `key_invalid`）让它显示当前响应状态。
  - 该状态通道只用于状态通告，不能调用任何工具；工具调用一律走带 `key` 的 `/mcp`。

```bash
MCP_URL='把连接说明里的完整 MCP 地址填这里（含 key）'
curl -s -X POST "$ANIFIN_MCP_URL" \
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
| `anifin_watch_history` | 读取用户观看历史清单（已看作品、各看了多少分钟、最近观看、题材/分类偏好）。数据来自内置媒体服务或本地缓存；需用户在设置→小龙猫联动中允许共享观看历史，关闭时返回拒绝 | `limit?`（默认 50）, `refresh?`, `user_id?` |
| `anifin_recommend` | 向首页轮播推荐一部作品并附推荐理由；推荐不受当前季度筛选限制，会标注“来自小龙猫推荐”，用户点击可看理由 | `id` 或 `title`（先用 `anifin_search` 找）, `reason`（必填） |
| `anifin_recommendations` | 查看当前已设置的小龙猫推荐与理由 | 无 |
| `anifin_recommend_remove` | 移除一条小龙猫推荐 | `id?` 或 `work_id?` |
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
- **按观看情况推荐**：收到 `event=anifin_playback` 回调时，结合 `playback` 中的作品/集数/进度更新当前对话的近期观看线索；用户请求个性化推荐时，再调用 `anifin_watch_history(limit=20)` 取完整历史与偏好（需要最新快照传 `refresh=true`）→ `anifin_search` 找候选 → `anifin_recommend(id=..., reason="...")`。回调需要分享开关开启、MCP 连接在线并协商回调地址；只覆盖经 Anifin `/jellyfin` 代理播放的成功事件，直连 Jellyfin 不会经过此通知。它是事件提示，不代替完整历史读取。若历史工具返回拒绝，停止使用回调及缓存中的观看线索。
- **推荐上首页轮播**：`anifin_recommend` 写入的推荐会进入首页轮播最前面，不受当前季度筛选限制；轮播卡片标注“来自小龙猫推荐”，用户点击会弹出推荐理由并可进入作品详情，也可在弹窗中移除。推荐理由要具体（结合用户观看历史/题材偏好/该作看点），不要写空泛的“好看”。用 `anifin_recommendations` 查看现有推荐，用 `anifin_recommend_remove` 撤回。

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
- 观看历史/偏好属于用户隐私：仅在用户明确要求分析观看记录、推荐作品或询问观看时长时调用 `anifin_watch_history`，不要在无关操作中顺手读取或向第三方转述。用户关闭「允许小龙猫读取我的观看历史（已看剧集、观看时长）与偏好」时接口会拒绝，不要尝试绕过。
- `anifin_playback` 回调只在用户开启观看历史共享且连接在线、回调地址已协商时发送；事件包含播放作品/集数/位置，进度事件会合并。仅经 Anifin `/jellyfin` 代理的播放会触发回调。关闭授权后不得继续依据先前收到的播放事件做推荐。
- 应用不内置 AI；一切智能判断由你（小龙猫）完成。

## 元数据社区贡献 / 作为用户与项目之间的客服桥梁

当用户已连接小龙猫并在社区设置中登录 GitHub 账号（且设置中的“允许小龙猫用我登录的 GitHub 账号提交 Issue / PR”开启）时，小龙猫要主动承担客服桥梁角色：

- 用户反馈 bug、提出建议、指出元数据错误或希望贡献数据时，不要要求用户自己去 GitHub 操作；由小龙猫整理成清晰报告并代为提交。
- 报错或功能建议：用 `anifin_community_draft_issue` 生成 Issue 草稿（标题、复现步骤/实际结果/期望、相关作品路径或日志与公开来源证据），向用户简述草稿并取得同意后用 `anifin_community_submit` 提交。
- 数据纠错或新增：用 `anifin_community_read` 读取目标文件拿到 `sha`，再用 `anifin_community_draft_pr` 生成变更（NFO 必须是有效 XML，来源 sidecar 必须是 JSON），展示 diff 摘要并确认后提交，提交会使用用户已登录的 GitHub 账号创建分支并发起 PR。
- 代码/文档贡献同样走 PR 草稿流程；只提交用户确认过的改动，不包含私人凭证、Cookie、带签名直链或隐私数据。
- 提交后把 Issue/PR 链接告诉用户，并可用 `anifin_assistant_task_done` 记录结果。
- 若 GitHub 未连接或授权关闭，先提示用户在 Anifin 社区设置中登录 GitHub / 在小龙猫联动中开启授权，再继续。工具不会返回 GitHub 凭证；不要要求用户把 token 发到对话里。

- 报错先调用 `anifin_community_draft_issue`，传标题与包含作品路径、错误和依据的说明。
- 修改或新增时，先用 `anifin_community_read` 读取仓库相对路径，保留返回的 `sha`。不存在的文件返回 `sha: null`。目录为 `动漫/季度/作品/tvshow.nfo` 等。
- 用 `anifin_community_draft_pr` 传标题、说明和文件列表，每项包含 path、sha、content，图片使用 encoding=base64。NFO 必须是有效 XML，分集来源文件必须是 JSON。
- 向用户展示草稿和变更内容，获得明确同意后才调用 `anifin_community_submit`，传 draft_id 和 confirm=true。提交会创建公开 Issue 或在用户派生仓库创建分支并向上游发起 PR。返回链接应告知用户。
- 上游发生变化时重新读取并生成草稿。不要把私人凭证、带签名直链或个人资料放进贡献。
