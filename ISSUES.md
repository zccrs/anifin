# Anifin 未解决问题与交接清单（2026-12-19）

> **仓库已拆分**：元数据（约 1.7GB，`builtin_meta`）在独立仓库 https://github.com/zccrs/anifin-meta ；代码仓库 `zccrs/anifin` 的历史已强制重写删除全部 `builtin_meta` 对象，`.gitignore` 已忽略 `builtin_meta/`。构建前先运行 `./tools/fetch_metadata.sh` 拉取元数据到 `builtin_meta/`。

本文件汇总用户反馈的问题、当前代码状态和仍需真机/实测的项，供后续 agent 接手。

## 一、仍待解决 / 需真机验证（优先）

### 1. 内嵌 Jellyfin 初始安装无用户、用户列表空、点图标 401
- 现象：初始安装后 JF 无默认用户；设置页 JF 用户列表为空；点击 JF 图标 `/api/jellyfin/autologin` 返回 `HTTP Error 401: Unauthorized`。
- 线上取证（旧包）：
  - `/System/Info/Public` 显示 `StartupWizardCompleted=true`，但 `/Users/Public` 返回 `[]`。
  - 后端日志：`内嵌 Jellyfin 探测 ... wizard=False` → `初始化失败 Startup/User 失败 HTTP 404 Not Found` → `管理员已就绪: anifin (重置=True 新建=True)` → `补全向导 Complete → 204`；但之后 `/Users` 与 `/Users/Public` 仍为空。
  - `/api/jellyfin/test` 正常（server=anifin 12.4.0），`/api/jellyfin/users` 返回 `{"ok":true,"users":[]}`。
- 嫌疑方向：JF 12.4.0 的 `/Users/New`、`/Users/{id}/Password`、`/Startup/Complete` 行为/鉴权变化；或 API key 与用户上下文导致用户未真正落库；或 `complete_wizard` 在某些条件下清掉用户；或 JF 数据卷/配置路径与 app 不一致。需在真实 JF 12.4 实例上按步骤抓响应体复现（不要只看状态码 204）。
- 相关代码：`app/jelly.py::setup_wizard/ensure_admin/reset_password/list_users`、`app/main.py::_jelly_autosetup_inner`、`/api/jellyfin/autologin`。

### 2. 设置页输入框聚焦约 2 秒后被抢走焦点
- 原因已定位：`Settings` 组件内每次渲染重新定义 `Row`/`Field` 组件函数，父级每 2.5s 轮询 `metaJob` 触发重渲染 → `Row` 组件类型变化被 React 卸载重建 → 输入框失焦。
- 修复已写入最新代码：`Row`/`Field` 提升到模块顶层（`Row` 通过 `f/set` props 传入），web 已重新构建编译通过。
- **尚未在真实浏览器/真机验证**（需用懒猫智能体浏览器或真机打开设置页聚焦输入框等待 >3s 测 `document.activeElement`）。

### 3. 夸克挂载成功后存储页点目录报错
- 现象：`Refresh token identity index temporarily unavailable; tv: HTTP Error 400:`。
- 原因：应用二维码登录拿到的是 **QuarkTV 登录态**，旧代码先走开放平台 `_off_call`/`refresh_token`（身份不匹配报 Refresh token identity...），回退 TV 接口时用了过期 token 且不会 TV 刷新 → 400。
- 修复已写入最新代码（未真机验证）：
  - `app/vquark.py`：`list_dir`/`download_url` 改为 **TV 接口优先**，Token 失效时用 `_tv_refresh`（codescreen `/token` + `refresh_token`）刷新并重试一次；开放平台接口仅兜底。
  - `app/mounts.py::_fill`：夸克挂载始终使用全局 `storage.quark` 最新 token/device_id（刷新后挂载不拿旧 token）。
  - 已用模拟 `_req` 失效→刷新→重试单元测试通过。
- 仍需真机扫码后点开多级目录、下载直链验证；并确认 `refresh_token` 过期时错误文案应提示重新扫码。

### 4. 哔哩哔哩登录后仍显示“B 站扫码登录”
- 修复已写入最新代码（未真机 UI 验证）：设置页在 `biliSt.ok` 时显示「退出登录」按钮、隐藏扫码登录；后端新增 `POST /api/bili/logout` 清空 cookies。
- 需验证扫码完成后状态即时切换（QR 轮询成功后已有 `loadBili()` 调用）。

### 5. 115 挂载向导登录端下拉跑到对话框背后
- 原因：`Sel` 下拉 portal 到 body，遇到 GlassDialog 的顶层/层叠上下文被盖住。
- 修复已写入最新代码：登录端改用原生 `<select>`（浏览器顶层渲染），编译通过；未在真机/懒猫智能体浏览器视觉确认。

### 6. 小龙猫翻译元数据联动（新功能）
- 已加：`app/translations.py`（覆盖层存储 `/data/translations.json`，不改内建、不写作品目录）、MCP 工具 `anifin_translations_pending` / `anifin_translation_save`、SKILL.md 翻译流程、追番时已连接且缺中文翻译自动生成 `translate_metadata` 任务；`app/data/translations_seed.json` 已含《七叶树王国的七名骑士》等 8 部中文简介。
- 仍需：真实小龙猫连上后跑一次 `anifin_translations_pending` → `anifin_translation_save` → 页面/MCP 回读；目前仍有约 860 条分集 title/plot 待翻译（多数是旧番分集英文名，不编造空简介）。

### 7. 三目录元数据架构 + Jellyfin 追番/喜爱联动（新实现，需真机验证）
- 已实现：
  - `/data/builtin_meta`：启动把镜像 `/app/builtin_meta` 复制到共享卷真实目录（**会额外占 ~1.6GB**，首启同步需数秒）；`/data/meta/{动漫,电视剧,电影}` 按季度/年份建相对软链到 `../../builtin_meta/...`（仅在 `/data/meta/.seeded` 不存在时初始化；删除软链后不自动重建）。
  - 用户元数据目录默认 `/data/user_meta/{动漫,电视剧,电影}`（旧配置 `meta_dir=/data/meta` 自动迁到 `/data/user_meta`；旧真实目录启动时迁移）。
  - `app/library.py`：合并扫描 user meta + `/data/meta`；同路径优先 user meta；本地扫描 ID 按内置目录 path 归一（避免同一作品双 id）；内置目录补全分集信息并叠翻译覆盖层；详情/列表均可显示。
  - 设置页过滤规则 `filter.min_rating / filter_kids / filter_r18`（只影响 `/api/library` 展示）；UI 开关在「基础设置」。
  - 追番开始：来自 meta 的元数据复制到 user meta（忽略 `.strm/.ignore`，有同名用户库则忽略并推送报错通知）。
  - Jellyfin 媒体库：追番/电视剧/电影（meta 三库）+ 我的追番/我的电视剧/我的电影（user 三库），路径会转 `/media/anif/...`；追番复制后后台写 `.ignore` 让 JF 追番库隐藏该作品、刷新并把用户库条目加入管理员/配置用户「喜爱」、取消 meta 条目喜爱。
- 已验证（本地 Docker + 临时 `/data`）：软链初始化、删除季度软链不删内建、合并库 local 1753 + catalog 11、追番复制到 user_meta、过滤、翻译覆盖；**未用真实 Jellyfin 验证新库路径/喜爱接口/`.ignore` 扫描行为**，可能需调整 Jellyfin API 端点或扫描等待时序。
- 注意：设置页「元数据目录」选择器目前未禁止 `/data/meta`（应同时禁止 `/data/meta` 和 `/data/builtin_meta` 作为用户目录）；`ensure_layout` 对 `/data/meta` 会回退但配置本身不应保存。

### 8. 内置元数据覆盖缺口（数据补全）
- 当前：剧照 19,743/25,177（本地 11,675 原图 WebP + 小雅 5,571 + TMDB 2,497）；简介 21,519/25,177；海报 1,752 张原分辨率 WebP。
- 仍缺：4,524 集无剧照（421 部）、3,658 集无简介；其中很多是 2026 新番/国产短片，TMDB 中文页无中文简介、Bangumi 只有日文简介；B 站兜底接口曾限流。未强行全量拉取，后续可按限速补。
- 11 部作品仅在内置目录中（无本地路径，`library=新番点播` fallback，非本地）；`/api/library` 正常显示，追番时无法复制（无 meta 目录）→ 可能需要按需抓元数据到 meta。

### 9. 旧问题（若仍存在）
- `/jellyfin/*` 反向代理曾返回 404（需确认新包 JF BaseUrl/nginx 配置是否已解决；当前 `content/nginx.conf` 可能需复核）。
- 115 扫码真机最近未复测；夸克真实扫码目前可挂载但目录接口需按 #3 验证。
- 内置元数据首启复制 1.6GB 到 `/data/builtin_meta` 会导致首次启动慢若干秒（可接受但可优化为后台/进度提示）。

## 二、已修复并在旧包/新代码验证过的（供参考，不需重做）
- 设置页搜索定位失败 → 已修。
- 季度下拉出现未来年份（2028） → 改为当前年份到 2000。
- 下载/元数据任务显示 `0/0` → 改为「运行中 · 正在查询数据…」并支持暂停/继续/终止。
- 小雅/本地/ TMDB 剧照与海报原分辨率 WebP 补全（见数据统计）。
- 挂载向导去掉手选根目录；WebDAV 4 步自动完成；按钮尺寸统一。
- 夸克扫码成功后自动测试并创建挂载、登录状态展示等（需真机确认）。
- 115 扫码端选择传递、设置页输入框样式/16px、移动端适配、主题等。
- 七叶树王国的七名骑士：作品简介与第 1–10 集中文简介/标题已写入 `app/data/translations_seed.json`。

## 三、构建/部署信息
- 本地仓库：`/home/abc/.hermes/workspace/chaseanime`（github.com/zccrs/anifin，master）。
- 构建：`sudo docker build --network host -t lzcapp-chaseanime:latest .` → `python build_lpk.py`（1.6GB，含 `builtin_meta`）。
- 最新已交付 LPK：`/lzcapp/document/下载/cloud.lazycat.app.anifin-v1.0.0.lpk`（历史 sha256 见聊天；同步 GitHub 后需重新构建）。
- 测试：本地 Docker 临时 `/data` 测试不要指向真实媒体库；真机安装用 aios 的 `lzc-cli lpk install` 或用户从网盘安装。
