# 每集下载来源文件格式（`<剧集基名>.sources.json`）

下载来源不再放在单个全局汇总文件里，而是**每个剧集/每集一个 JSON 文件**，放在该作品的元数据目录中，
与 `.strm` / `.nfo` 同级（`Season NN/` 下）。

例如：

```text
动漫/2023年-春季番/和山田谈场Lv999的恋爱 (2023) {tmdb-208067}/Season 01/
├── 和山田谈场Lv999的恋爱 S01E12.nfo
├── 和山田谈场Lv999的恋爱 S01E12.strm
├── 和山田谈场Lv999的恋爱 S01E12-thumb.webp
└── 和山田谈场Lv999的恋爱 S01E12.sources.json
```

访问某集对应的 `.sources.json` 就能拿到该集的候选种子/磁力和默认下载来源。

电影（根目录单集 strm，无 `Season NN/`）的 `.sources.json` 与根目录 strm 同主干放在作品目录下，
例如 `电影/片名 (2026)/片名 (2026).sources.json`；不会创建 `Season 01/`。
跨仓 `anifin-meta` 的 `builtin_meta/automation/video_sources.py::episode_files` 只扫描 `Season NN/*.strm`，不会发现或刷新根目录电影 sidecar；电影来源由本仓刷新任务与实时搜索维护。

## 单集文件结构

```json
{
  "schema": 1,
  "work_id": "8490d5b388e6",
  "title": "和山田谈场Lv999的恋爱",
  "year": "2023",
  "tmdb": "208067",
  "path": "动漫/2023年-春季番/和山田谈场Lv999的恋爱 (2023) {tmdb-208067}",
  "season": 1,
  "episode": 12,
  "default_index": 0,
  "sources": [
    {
      "source": "mikan_cn",
      "season": 1,
      "release_title": "[喵萌奶茶屋&LoliHouse] 与山田谈一场Lv999的恋爱 - 12 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
      "magnet": "",
      "torrent_url": "https://mikanime.tv/Download/20230623/1e58f34547628f754b508d420e7a8feb11a19f44.torrent",
      "torrent_b64": "",
      "infohash": "",
      "size": 370440928,
      "pub": "2023-06-23T08:23:21.027",
      "score": 875,
      "quality": {
        "resolution": "1080p",
        "bit_depth": 10,
        "video_codec": "HEVC",
        "media": "WEB-DL",
        "subtitles": "中文",
        "group": "喵萌奶茶屋&LoliHouse"
      },
      "episode": 12
    }
  ]
}
```

## 字段说明

- `default_index`：默认下载在 `sources` 中的下标；`sources` 已按质量分从高到低排序，当前默认固定为 `0`。
- `sources`：每集最多保留 3 条不同来源/发布标题的高分候选。
- `source`：`mikan_cn` / `dmhy` / `acg_rip` / `nyaa` / `anime_garden` / `anibt` / `bilibili` 等来源 id。
- `release_title`：发布组原始标题。
- `magnet`：磁力链接；能直接拿到磁力时填写。
- `torrent_url`：种子下载地址；Mikan/ACG 等只提供种子链接时填写。
- `torrent_b64`：可选，`.torrent` 文件内容的 Base64；应用解析时可直接用它计算 infohash。
  当前批量采集以磁力/种子 URL 为主，避免每个 JSON 文件嵌入种子后体积过大。
- `infohash`：已知的 40 位十六进制 infohash。
- `size`：发布大小（字节），未知为 0。
- `score`：按质量规则计算的综合分。
- `quality`：分辨率/位深/编码/介质/字幕/字幕组标签；B 站候选另含 `platform: "bilibili"`、`up`（UP 主）、`play`（播放量）、`official` 或 `duration_ms`。
- `page_url`：来源页面链接；B 站候选指向 `bilibili.com/bangumi/play/ep<id>` 或 `bilibili.com/video/<bvid>`。
- `direct`：可选布尔值；`true` 表示该来源是应用可直下的 B 站来源，`magnet` / `torrent_url` / `infohash` 为空。
- `remaster`：可选布尔值；`true` 表示已核对官方分集时长的 4K 修复/重制 UP 主视频。
- `bili_ep`：`direct: true` 时必填，保存 B 站直下所需的分集信息：`ep`、`ep_id`、`cid`、`bvid`、`title`、`long_title`、`duration_ms`；UP 主视频另带 `author`/`play`。
- `batch`：可选布尔值；`true` 表示这是一条整季/合集候选，与单集候选区分。单集候选不写该字段（或写 `false`）。
- `episode_range`：仅合集候选使用；`[a, b]` 表示该合集覆盖第 a 到第 b 集，`null` 表示整季。合集候选不写 `episode` 字段，
  单集候选仍保留 `episode`。`schema` 维持 `1`，旧读取路径会忽略未知字段。
- `sources` 中单集候选始终排在合集候选之前。点播/按来源下载优先使用单集候选，某个已播出集没有单集候选时才回退到覆盖该集的合集候选；
  追番选源在遇到覆盖整季且画质达标的合集候选时，优先推荐并一次性下载整季合集，而不是先逐集下载单集。
  合集按 `episode_range`（`null` 为整季集数）确定范围，同一合集只提交一次，不按集重复下载。

## B 站直下来源

官方番剧分集与 UP 主单集/4K 修复视频统一写成 `source: "bilibili"` 候选，种子字段保持为空以兼容现有格式，
应用通过 `direct` + `bili_ep` 走 B 站直下。官方分集默认分 500；时长与官方分集吻合的 4K 修复/重制视频分 20000；
没有官方分集时按片名质量标签计分。每集最多保留最佳 4K 重制、官方分集和最佳其他 UP 主视频，合集/解说/片段会被过滤。

```json
{
  "source": "bilibili",
  "season": 2,
  "release_title": "测试作品 第二季 4K修复 第2话",
  "magnet": "",
  "infohash": "",
  "torrent_url": "",
  "size": 0,
  "pub": "",
  "page_url": "https://www.bilibili.com/video/BV1xxxxxxxxx",
  "score": 20000,
  "quality": {"resolution": "2160p", "platform": "bilibili", "up": "UP 主", "play": 99},
  "episode": 2,
  "direct": true,
  "remaster": true,
  "bili_ep": {
    "ep": 2, "ep_id": 0, "cid": 0, "bvid": "BV1xxxxxxxxx",
    "title": "测试作品 第二季 4K修复 第2话", "long_title": "",
    "duration_ms": 1400000, "author": "UP 主", "play": 99
  }
}
```

B 站搜索接口匿名可搜：采集端会自动从 `finger/spi` 获取访客 `buvid3`/`buvid4` cookies，不需要登录。
若某些网络触发 `v_voucher` 风控，可通过环境变量 `ANIFIN_BILI_COOKIES` 或 `BILIBILI_COOKIES`、命令行
`--bilibili-cookies`，或 GitHub Actions Secret `BILIBILI_COOKIES` 传入登录 cookies（应用扫码登录后保存在
`/data/config.json` 的 `sources.bilibili.cookies`，也可从浏览器登录后复制）。应用播放和直下仍需要配置 B 站登录
cookies 且追番渠道包含 `bilibili`；
未配置 cookies 时 sidecar 里的 `direct` 候选会被忽略，不会覆盖普通种子来源。

一个同时含单集与合集候选的 `.sources.json` 示例：

```json
{
  "schema": 1,
  "season": 1,
  "episode": 1,
  "sources": [
    {"source": "mikan_cn", "release_title": "[组] 作品 - 01 [1080p]", "episode": 1, "magnet": "magnet:?xt=urn:btih:..."},
    {"source": "mikan_cn", "release_title": "[组] 作品 [01-12 合集][1080p]", "batch": true,
     "episode_range": [1, 12], "magnet": "magnet:?xt=urn:btih:..."},
    {"source": "dmhy", "release_title": "[组] 作品 全集 [BDRip 1080p]", "batch": true,
     "episode_range": null, "magnet": "magnet:?xt=urn:btih:..."}
  ]
}
```

## 合集候选（旧版独立文件）

作品目录根部也可选保留旧格式 `download_sources.batches.json`，保存整季/合集来源：
@@

```json
{
  "schema": 1,
  "work_id": "...",
  "title": "...",
  "path": "...",
  "batches": [
    {
      "source": "mikan_cn",
      "season": 1,
      "release_title": "[字幕组] 作品名 [01-12][BDRip 1080p]",
      "magnet": "",
      "torrent_url": "https://...",
      "torrent_b64": "",
      "infohash": "",
      "score": 750,
      "batch": true,
      "episode_range": [1, 12]
    }
  ]
}
```

## 默认下载规则

`tools/collect_download_sources.py` 对匹配标题/季号/集号的所有候选全部收录，不按质量/时效/重复过滤；质量分仅用于排序与选择默认来源（`default_index=0`）：

1. 4K/2160p 优先，4K 修复/重制额外加分；动漫 10bit 优先。
2. 中文字幕、双语优先；可信字幕组优先。
3. 其次 BDRip 高于 WEB-DL/WebRip，HEVC/x265 优先。
4. 同分时按发布大小（码率/体量）及来源顺序选择。

应用在追番检查时，会先在作品元数据目录里读取每集 `.sources.json` 的默认来源；
如果该来源只有 `torrent_url`，会自动下载 `.torrent` 计算 infohash 后交给离线下载器。
没有对应 `.sources.json` 时才回退到实时搜索来源站点。
`source: "bilibili"` 且 `direct: true` 的候选由 B 站直下处理；未登录 B 站或未选择 `bilibili` 渠道时会被忽略。
