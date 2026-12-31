"""季度番剧库（新番点播的 年-季度 目录）：列出 / 新增（Bangumi 抓取占位）/ 删除"""
import timing
import os, re, shutil, time, urllib.request, tempfile
from xml.sax.saxutils import escape

import bgm
import meta_layout as ML

SEASON_NAMES = ("冬季番", "春季番", "夏季番", "秋季番")
MIN_YEAR = 2000
MAX_AHEAD = 1
QNAME_RE = re.compile(r"^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$")
VIDEO_DIR = "Season 01"
META_ROOT = ML.META_ROOT
META_CAT = "动漫"


def _quarter_dir(meta_dir, name):
    # 季度元数据统一在 /data/meta/动漫 下（内置季度是软链，用户刷新/新增写真实目录）
    return os.path.join(META_ROOT, META_CAT, name)


_QUARTERS_CACHE = {"key": None, "data": None, "at": 0.0}


def list_quarters(meta_dir):
    base = os.path.join(META_ROOT, META_CAT)
    try:
        st = os.stat(base)
        base_key = (base, st.st_mtime_ns)
    except OSError:
        base_key = (base, 0)
    now = time.time()
    cached = _QUARTERS_CACHE
    if (cached.get("key") == base_key and cached.get("data") is not None
            and now - cached.get("at", 0.0) < 30):
        return cached["data"]
    names = []
    if os.path.isdir(base):
        try:
            for x in sorted(os.listdir(base)):
                if not QNAME_RE.match(x):
                    continue
                p = os.path.join(base, x)
                if os.path.isdir(p):
                    names.append(x)
        except OSError:
            names = []
    # 计数直接来自内存中的媒体库（已扫描/已合并），避免在 FUSE 上逐个季度目录
    # listdir（几十个目录会放大成十几秒的冷请求）。没有作品数据时返回 0，不阻塞。
    counts = {}
    try:
        import library as _library
        works, _scanning = _library.merged(meta_dir)
        for w in works or []:
            for q in _library.work_quarters(w):
                counts[q] = counts.get(q, 0) + 1
    except Exception:
        counts = {}
    out = [{"name": x, "count": counts.get(x, 0)} for x in names]
    cached.update(key=base_key, data=out, at=now)
    return out


def _nfo(title, year, it):
    def es(s):
        return (str(s or "").replace("]]>", "] ]>"))
    score = (it.get("rating") or {}).get("score")
    date = it.get("date") or ""
    genres = "".join(f"  <genre>{escape(str(g['name']))}</genre>\n" for g in (it.get("tags") or [])[:6] if isinstance(g, dict) and g.get("name"))
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', "<tvshow>",
             f"  <plot><![CDATA[{es(it.get('summary') or '')}]]></plot>",
             f"  <outline><![CDATA[{es(it.get('summary') or '')}]]></outline>",
             "  <lockdata>false</lockdata>",
             f"  <dateadded>{time.strftime('%F %T')}</dateadded>",
             f"  <title>{escape(str(title))}</title>",
             f"  <originaltitle>{escape(str(it.get('name') or title))}</originaltitle>",
             f"  <year>{year}</year>",
             f"  <sorttitle>{escape(str(title))}</sorttitle>",
             f"  <premiered>{escape(str(date))}</premiered>",
             f"  <releasedate>{escape(str(date))}</releasedate>"]
    if genres:
        lines.append(genres.rstrip("\n"))
    if score:
        lines.append(f"  <rating>{score}</rating>")
    lines.append(f'  <uniqueid type="bangumi">{it.get("id")}</uniqueid>')
    lines.append(f"  <bangumiid>{it.get('id')}</bangumiid>")
    lines.append("  <status>Ongoing</status>")
    lines.append("</tvshow>")
    return "\n".join(lines) + "\n"


def _grab(url, dst):
    if not url:
        return False
    for i in range(3):
        try:
            b = urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=timing.seconds("search_seconds")).read()
            if len(b) > 800:
                open(dst, "wb").write(b)
                return True
        except Exception:                       # noqa: BLE001
            time.sleep(1 + i)
    return False


def add_quarter(meta_dir, year, season, log=print, progress=None, check=None):
    """在 新番点播/<year>年-<season> 下创建该季度番剧占位（目录+nfo+海报）"""
    year = int(year)
    if season not in bgm.SEASON_MONTHS:
        raise ValueError("季度必须是 冬季番/春季番/夏季番/秋季番")
    if year < MIN_YEAR:
        raise ValueError(f"最早只支持 {MIN_YEAR} 年")
    qname = f"{year}年-{season}"
    # 新季度和恢复的内建季度进入持久化 upper。
    qdir = os.path.join(ML.USER_LAYER_ROOT, META_CAT, qname)
    view_dir = os.path.join(META_ROOT, META_CAT, qname)
    builtin = os.path.join(ML.BUILTIN_ROOT, META_CAT, qname)
    if not os.path.lexists(view_dir) and os.path.ismount(META_ROOT):
        if ML.restore_quarter_whiteout(qname):
            log(f"已恢复季度 {qname}，继续使用当前元数据层")
    elif not os.path.lexists(view_dir) and os.path.isdir(builtin):
        parent = os.path.dirname(qdir)
        os.makedirs(parent, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".restore-", dir=parent)
        def copy_file(src, dst):
            if check and not check():
                raise RuntimeError("已取消")
            return shutil.copy2(src, dst)
        try:
            if progress:
                progress({"phase": "restore", "message": "正在完整恢复内建季度"})
            shutil.copytree(builtin, os.path.join(tmp, "quarter"), symlinks=False,
                            copy_function=copy_file)
            if check and not check():
                raise RuntimeError("已取消")
            os.replace(os.path.join(tmp, "quarter"), qdir)
            log(f"已完整恢复内建季度 {qname}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(qdir, exist_ok=True)
    existing = set()
    for base in (view_dir, qdir):
        if not os.path.isdir(base):
            continue
        for d in os.listdir(base):
            if os.path.isdir(os.path.join(base, d)):
                existing.add(re.sub(r"\s*\(\d{4}\)\s*$", "", d).strip())
    items = bgm.season_subjects(year, season)
    log(f"季度库 {qname}: Bangumi 返回 {len(items)} 部")
    if progress:
        progress({"total": len(items)})
    created = skipped = noposter = 0
    for it in items:
        if check and not check():
            raise RuntimeError("已取消")
        title = (it.get("name_cn") or it.get("name") or "").strip()
        if not title:
            continue
        safe = re.sub(r'[\\/:*?"<>|]', "_", title).strip()[:80]
        if safe in existing:
            skipped += 1
            if progress:
                progress({"title": safe, "status": "skip", "note": "已存在"})
            continue
        wd = os.path.join(qdir, f"{safe} ({year})")
        k = 1
        while os.path.exists(wd):
            k += 1
            wd = os.path.join(qdir, f"{safe} ({year}) {k}")
        os.makedirs(os.path.join(wd, VIDEO_DIR), exist_ok=True)
        open(os.path.join(wd, "tvshow.nfo"), "w", encoding="utf-8").write(_nfo(title, year, it))
        imgs = it.get("images") or {}
        url = imgs.get("large") or imgs.get("common") or imgs.get("medium") or ""
        if not _grab(url, os.path.join(wd, "poster.jpg")):
            noposter += 1
        existing.add(safe)
        created += 1
        log(f"  + {safe}")
        if progress:
            progress({"title": safe, "status": "ok", "note": "已创建"})
    try:
        import jf_refresh
        jf_refresh.notify_path(qdir, reason="quarter_added")
    except Exception:                           # noqa: BLE001
        pass
    return {"quarter": qname, "created": created, "skipped": skipped,
            "noposter": noposter, "total": len(items)}


def remove_quarter(meta_dir, name, log=print):
    if not QNAME_RE.match(name or ""):
        raise ValueError("季度目录名不合法")
    qdir = _quarter_dir(meta_dir, name)
    if not os.path.lexists(qdir):
        raise ValueError("该季度不存在")
    n = 0
    try:
        for x in os.listdir(qdir):
            if os.path.isdir(os.path.join(qdir, x)):
                n += 1
    except OSError:
        pass
    was_link = os.path.islink(qdir)
    if was_link:
        # 内置季度软链：删除软链，保留共享卷上的内建数据（其他库/应用仍可用）
        os.unlink(qdir)
    else:
        shutil.rmtree(qdir)
    try:
        import jf_refresh
        jf_refresh.notify_path(qdir, reason="quarter_removed")
    except Exception:                           # noqa: BLE001
        pass
    log(f"已删除季度库 {name}（{n} 部）")
    return {"name": name, "removed": n, "was_symlink": was_link}
