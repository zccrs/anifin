# 追番管家 (chaseanime)

懒猫微服（LazyCat MicroServer）上的追番 / 老剧自动化应用：扫描本地元数据生成 strm，内置取流反代代理，支持 115 / 夸克 / WebDAV 多存储挂载，并有媒体库首页、详情页、追番渠道选择与 Jellyfin 集成。

## 功能

- **媒体库首页**：读取本地元数据目录（nfo / poster / fanart / strm），顶部大海报，封面评分，鼠标悬停看简介，右键菜单可开始追番。
- **详情页**：演员列表、每集简介（可展开）、视频信息（画质 / 字幕组 / 季集数量 / 最近更新 / TMDB 链接）、追番与添加渠道。
- **追番渠道**：追番时给出推荐渠道（哔哩哔哩 / 网盘离线 / 蜜柑计划 / Nyaa），可另选其它渠道，追番后可追加渠道（多版本）。
- **下载引擎**：对每个追番，从蜜柑 / Nyaa 搜发布 → 解析集号打分择优 → 磁力交 115 离线下载 → 完成后按 file_id 定位视频 → 写入 strm（`/v/115/<fid>/<名>`）→ 刷 Jellyfin；定时执行（默认 120 分钟），追番页可「立即检查更新」。
- **存储**：与 Alist 类似的目录树；支持 **115 / 夸克 / WebDAV**，同类型可挂载多个；添加时向导式逐步配置（类型 → 名称 → 登录/凭据 → 测试 → 根目录 → 完成）。
- **挂载镜像**：对某个挂载选一个目录「镜像到媒体库」，把其中视频批量写成 strm（结构 `<库>/_镜像_/<作品>/Season NN/*.strm`，指向本服务代理），完成后自动刷新 Jellyfin。
- **登录**：115 支持 10 种设备端扫码（web / android / ios / windows / mac / linux / tv / wechatmini / alipaymini / qandroid）或粘贴 cookies；夸克使用 QuarkTV 授权（参考 OpenList 实现）；WebDAV 用户名密码。
- **视频来源**：哔哩哔哩扫码登录。
- **元数据源**：Bangumi（免 key）、TMDB（免费 key）、OMDb（免费 key）。
- **Jellyfin 集成**：连通性测试、库刷新、**片头片尾（媒体分段）**：详情页每集显示 OP/ED 时间点（读可 Jellyfin MediaSegments），设置页可触发「扫描片头片尾」。
- **内置番剧目录**：`app/data/catalog.json.gz` 自带 1775 部近年番剧元数据（标题/年份/评分/简介/TMDB/集数/剧集），本地没有媒体库也能直接浏览；本地扫到的优先。
- **内置目录数据清洗**：去掉无剧集空壳、同名同年去重、被去重挪走的作品恢复原目录（`tools/export_catalog.py`）。
- **内置取流代理**：`/v/115/<fid>/<name>`、`/v/quark/<fid>/<name>`，strm 指向本服务，无需 Alist。
- **明暗主题**：右上角切换，记住偏好。

## 两种发布形态
- **标准版** `cloud.lazycat.app.chaseanime`：只装追番管家，Jellyfin 用你已有的（在设置里填地址 + API Key）。
- **全托管版** `cloud.lazycat.app.chaseanimefull`：同一 LPK 里多带一个 Jellyfin（镜像用社区现成的 `registry.lazycat.cloud/zccrs/jellyfin/jellyfin:...`），
  应用会自动发现它（`CHASEANIME_JELLYFIN_HINT`）并从它的库自动创建/读取 API Key，装完即用；
  入口：同一域名下的 `/jellyfin/` 路径（应用内置反代 /jellyfin → jellyfin:8096，含 WebSocket），Jellyfin 的 BaseUrl 自动设为 /jellyfin；首次启动自动走完向导（zh-CN/CN、管理员 anifin）并建好 4 个媒体库。
  打包：`CHASEANIME_VARIANT=full python3 build_lpk.py`。

## 运行

```bash
# 本地开发
cd app && python3 main.py          # 默认 0.0.0.0:8787
# 环境变量
CHASEANIME_PORT=8787
CHASEANIME_CFG=/data/config.json   # 配置与凭据
```

## 目录

```
app/
  main.py         HTTP 服务与路由
  config.py       配置存取（/data/config.json）
  library.py      媒体库扫描（nfo 解析、缓存）
  v115.py         115 网盘：扫码登录 / 列目录 / 直链
  vquark.py       夸克网盘（QuarkTV 接口）：扫码 / 列目录 / 直链
  vbili.py        哔哩哔哩扫码登录
  bgm.py          Bangumi 查询
  tmdb.py         TMDB / OMDb
  mounts.py       多存储挂载与目录树
  webdav.py       极简 WebDAV 客户端
  strmgen.py      115 目录 → 本地 strm 镜像
  proxy.py        取流反代
  jelly.py        Jellyfin 客户端
  static/index.html  前端单页
build_lpk.py      LPK 打包脚本
lzc-manifest.yml  懒猫应用清单
Dockerfile        应用镜像
```

## 打包与安装

```bash
docker build --network host -t lzcapp-chaseanime:latest .
python3 build_lpk.py
lzc-cli lpk install release/cloud.lazycat.app.chaseanime-v1.0.0.lpk
```

## 许可
MIT
