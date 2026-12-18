---
name: anifin
description: Use when the user wants to use Anifin (追番/媒体库/追番盒) — search anime library, follow/unfollow, check updates, view downloads/notifications via Anifin's MCP endpoint.
---

# Anifin（追番管家）MCP 技能

Anifin 是懒猫微服上的番剧追番应用（包名 `cloud.lazycat.app.anifin`，域名 `https://anifin.zccrs.heiyu.space`）。
它内置了一个无状态 MCP 服务（Streamable HTTP / JSON-RPC 2.0）：`POST https://anifin.zccrs.heiyu.space/mcp`
（局域网直连可用 `http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/mcp`；无鉴权）。

## 接入方式（任选其一）

### 方式 A：Hermes / 小龙猫 的 MCP 配置（推荐）
在 Hermes 的 `~/.hermes/config.yaml` 的 `mcp_servers:` 下加：
```yaml
mcp_servers:
  anifin:
    transport: streamable-http
    url: https://anifin.zccrs.heiyu.space/mcp
```
重载后即可直接调用 `anifin_*` 工具。

### 方式 B：mcporter
```bash
mcporter add anifin --transport http --url https://anifin.zccrs.heiyu.space/mcp
```

### 方式 C：直接 HTTP 调 JSON-RPC（任意 Agent 都能用）
```bash
URL="https://anifin.zccrs.heiyu.space/mcp"
# 列出工具
curl -s -X POST "$URL" -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
# 调工具
curl -s -X POST "$URL" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"anifin_search","arguments":{"keyword":"药屋"}}}'
```
返回格式：`{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"<JSON 字符串>"}]}}`，把 `text` 再解析一次即可。

## 可用工具

| 工具 | 作用 | 参数 |
|---|---|---|
| `anifin_status` | 媒体库/追番/引擎总体状态 | 无 |
| `anifin_search` | 按关键词/季度搜索番剧 | `keyword?`, `quarter?`（如 `2026年-秋季番`）, `limit?`(20) |
| `anifin_quarters` | 列出所有季度 | 无 |
| `anifin_work` | 番剧详情（简介/评分/集数/是否已追番） | `id` |
| `anifin_follow_list` | 当前追番列表（含渠道） | 无 |
| `anifin_follow_start` | 开始追番 | `id`, `name?`, `channels?`（如 `["mikan"]`；另有 `nyaa`、`bilibili`） |
| `anifin_follow_remove` | 取消追番（不删已下载文件） | `id` |
| `anifin_check_updates` | 立即触发一次追番检查更新（后台运行） | 无 |
| `anifin_engine_status` | 引擎运行状态/最近日志/任务 | 无 |
| `anifin_notifications` | 通知列表（新集下载完成等） | `limit?`, `unread_only?` |
| `anifin_downloads` | 下载任务与历史 | 无 |

## 典型流程

- **找番**：`anifin_search(keyword="药屋少女")` → 得到 `items[].id`
- **看详情**：`anifin_work(id="...")` → `plot`（中文简介）、`rating`、`seasons`、`followed`
- **追番**：`anifin_follow_start(id="...", channels=["mikan"])`
- **追更**：`anifin_check_updates()` → 稍后 `anifin_notifications(unread_only=true)` / `anifin_engine_status()`
- **退追**：`anifin_follow_remove(id="...")`

## 注意

- 新集下载完成时，如果 Anifin 设置页里配置了 Webhook / Bark / Telegram，会同时推送外部通知。
- `anifin_follow_start` 默认渠道 `mikan`（蜜柑计划），需应用设置里对应渠道可用（蜜柑/Nyaa 内置免登录；B 站需登录）。
- 媒体库中「点播条目」是占位（未下载），看到 `local=false` 属正常。
