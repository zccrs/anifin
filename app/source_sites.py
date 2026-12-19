"""内置视频下载来源站点定义（RSS/BT 搜索）。"""

# 顺序即默认优先级：国内可直连/镜像优先，其次国际站点
BUILTIN_SOURCES = [
    {"id": "mikan_cn", "name": "蜜柑计划（国内）", "kind": "mikan",
     "url": "https://mikanime.tv", "domestic": True,
     "hint": "国内直连优先；支持改为自定义镜像或反代"},
    {"id": "dmhy", "name": "动漫花园 DMHY", "kind": "dmhy",
     "url": "https://www.dmhy.org", "domestic": True,
     "hint": "中文字幕组 RSS"},
    {"id": "acg_rip", "name": "ACG.RIP", "kind": "acg_rip",
     "url": "https://acg.rip", "domestic": True,
     "hint": "中文字幕组 RSS"},
    {"id": "mikan", "name": "蜜柑计划（国际）", "kind": "mikan",
     "url": "https://mikanani.me", "domestic": False,
     "hint": "原主站，部分地区需代理"},
    {"id": "nyaa_land", "name": "Nyaa.land（镜像）", "kind": "nyaa",
     "url": "https://nyaa.land", "domestic": True,
     "hint": "Nyaa 镜像，部分网络可能触发 Cloudflare 校验"},
    {"id": "nyaa", "name": "Nyaa.si", "kind": "nyaa",
     "url": "https://nyaa.si", "domestic": False,
     "hint": "BD/字幕组资源，部分地区需代理"},
]


def by_id(sid):
    for s in BUILTIN_SOURCES:
        if s["id"] == sid:
            return s
    return None


def defaults():
    return {s["id"]: {"enabled": True, "base_url": s["url"]} for s in BUILTIN_SOURCES}
