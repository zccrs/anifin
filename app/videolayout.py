"""视频存储目录布局：按网盘媒体库标准建立分类/作品/季度目录和文件名。

视频目录（cfg.video_dir，默认未设置）只放视频本体：
  动漫/剧名 (年份)/Season 01/剧名 - S01E01.mkv
  电视剧/剧名 (年份)/Season 01/剧名 - S01E01.mkv
  电影/片名 (年份)/片名 (年份).mkv
作品目录名与元数据目录 basename 一致并去掉旧 {tmdb-ID} 后缀（与云端视频目录、
元数据目录统一，避免同一作品拆成两个目录）；旧 {tmdb-ID} 目录仍可识别复用。
多版本同集：动漫/.../Season 01/剧名 - S01E01 - 2160p.mkv、剧名 - S01E01 - 1080p.mkv
TMDB id 写进保存到元数据目录的 nfo。元数据（nfo/海报/字幕/弹幕/strm）仍然只放
元数据目录。
"""
import os
import re

CATS = ("动漫", "电视剧", "电影")
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".webm",
              ".flv", ".rmvb", ".wmv", ".m4v", ".mpg", ".mpeg")


def video_root(cfg=None):
    """视频存储目录没有默认值：未设置时返回空串。"""
    root = str((cfg or {}).get("video_dir") or "").strip()
    return os.path.abspath(os.path.expanduser(root)) if root else ""


def _sanitize(name):
    s = str(name or "").strip()
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s)
    s = re.sub(r"\s+", " ", s)
    s = s.rstrip(" .")
    return s or "未命名"


def _year_of(work):
    y = str((work or {}).get("year") or "").strip()
    if re.fullmatch(r"\d{4}", y):
        return y
    m = re.search(r"(19\d{2}|20\d{2})", str((work or {}).get("premiered") or ""))
    return m.group(1) if m else ""


def _tmdb_of(work):
    t = str((work or {}).get("tmdb") or (work or {}).get("tmdbid") or "").strip()
    return t if re.fullmatch(r"\d+", t) else ""


def _base_title(work):
    return _sanitize((work or {}).get("title") or (work or {}).get("name") or "未命名")


_TMDB_TAG_RE = re.compile(r"(?i)\s*\{tmdb-\d+\}\s*$")


def strip_tmdb_tag(name):
    """去掉旧命名规则追加在末尾的 ``{tmdb-ID}`` 后缀。"""
    return _TMDB_TAG_RE.sub("", str(name or "").strip()).strip()


def folder_matches(existing, canonical):
    """已有目录名是否等价于当前规范名（兼容旧 ``{tmdb-ID}`` 后缀目录）。"""
    existing, canonical = str(existing or "").strip(), str(canonical or "").strip()
    if not existing or not canonical:
        return False
    return existing == canonical or strip_tmdb_tag(existing) == canonical


def find_existing_folder(parent_dir, canonical):
    """返回 parent_dir 下与 canonical 等价的已有目录名（规范名优先，兼容旧 tmdb 目录）。"""
    canonical = str(canonical or "").strip()
    if not canonical:
        return ""
    try:
        names = os.listdir(parent_dir)
    except OSError:
        return ""
    if canonical in names and os.path.isdir(os.path.join(parent_dir, canonical)):
        return canonical
    for name in sorted(names):
        if folder_matches(name, canonical) and os.path.isdir(os.path.join(parent_dir, name)):
            return name
    return ""


def _work_folder_name(work):
    """作品目录名：优先取元数据 path basename（去掉旧 tmdb 后缀），否则 title (year)。"""
    rel = str((work or {}).get("path") or "").strip().strip("/")
    base = strip_tmdb_tag(os.path.basename(rel)) if rel else ""
    if base:
        return _sanitize(base)
    title = _base_title(work)
    year = _year_of(work)
    return f"{title} ({year})" if year else title


def series_folder_name(work):
    """系列作品目录名：与元数据目录名一致，不再拼 {tmdb-ID} 后缀。"""
    return _work_folder_name(work)


def movie_folder_name(work):
    """电影文件夹不带 {tmdb-ID}，避免 JF/Emby 把多版本拆条。"""
    return _work_folder_name(work)


def _category(work):
    lib = str((work or {}).get("library") or (work or {}).get("cat") or "").strip()
    if lib in CATS:
        return lib
    if lib in ("剧集", "剧", "tv", "series"):
        return "电视剧"
    return "电影"


def _ext(ext):
    e = str(ext or ".mkv").lower().strip()
    if not e.startswith("."):
        e = "." + e
    return e if e in VIDEO_EXTS else ".mkv"


def work_dir(cfg, work):
    """作品在视频存储目录下的目录（不保证已创建）；未设置目录返回空串。"""
    cat = _category(work)
    base = video_root(cfg)
    if not base:
        return ""
    root = os.path.join(base, cat)
    if cat == "电影":
        return os.path.join(root, movie_folder_name(work))
    return os.path.join(root, series_folder_name(work))


def version_from_title(title):
    """从发布名提取多版本标签：字幕组 + 分辨率(+位深)，避免同分辨率不同字幕组撞名。"""
    if isinstance(title, dict):
        item = title
        be = item.get("bili_ep") if isinstance(item.get("bili_ep"), dict) else {}
        quality = item.get("quality") if isinstance(item.get("quality"), dict) else {}
        pieces = [item.get("release_title"), item.get("title"), be.get("title"),
                  be.get("long_title"),
                  ("UP主：" + str(be.get("author") or quality.get("up") or "")),
                  be.get("bvid"), quality.get("resolution"), quality.get("quality"),
                  quality.get("bit")]
        title = " ".join(str(x) for x in pieces if x)
    s = str(title or "")
    low = s.lower()
    res = ""
    for tag, words in (("4320p", ("4320p", "8k")), ("2160p", ("2160p", "4k")),
                       ("1600p", ("1600p",)),
                       ("1440p", ("1440p",)), ("1080p", ("1080p",)),
                       ("720p", ("720p",)), ("480p", ("480p",))):
        if any(w in low for w in words):
            res = tag
            break
    group = ""
    bili_group = re.search(r"(?i)(B站官方|B站|Bilibili\s+Official)(?:\s+(中字))?", s)
    if bili_group:
        group = " ".join(x for x in bili_group.groups() if x)
    up = re.search(r"(?i)(?:UP主|UP|作者)\s*[:：]\s*([^\s\]】]+)", s)
    if up and not group:
        group = "UP " + _sanitize(up.group(1))[:24]
    bvid = re.search(r"(?i)\bBV[0-9A-Za-z]{4,20}\b", s)
    if bvid:
        group = (group + " " if group else "") + bvid.group(0)
    for m in re.finditer(r"[\[【]([^\]】]{1,24})[\]】]", s):
        if group:
            break
        g = _sanitize(m.group(1)).strip()
        gl = g.lower()
        if any(platform in gl for platform in (
                "mikan", "mikanime", "蜜柑计划", "nyaa", "dmhy", "动漫花园")):
            continue
        if not g or any(k in gl for k in ("4320p", "2160p", "1600p", "1440p", "1080p", "720p", "480p", "8k", "4k", "hevc",
                                         "avc", "10bit", "8bit", "web", "bd", "简", "繁", "内封", "字幕",
                                         "hdr", "dolby", "vision")) or re.fullmatch(r"dv", gl):
            continue
        group = g[:24]
        break
    bit = "10bit" if re.search(r"(?:10\s*bit|hi10p)", low) else (
        "8bit" if re.search(r"8\s*bit", low) else "")
    hdr = ""
    if re.search(r"dolby[ ._-]*vision|\bdv\b", low):
        hdr = "DV"
    elif re.search(r"hdr10\+|hdr[ ._-]*10[+＋]", low):
        hdr = "HDR10+"
    elif re.search(r"\bhdr\b", low):
        hdr = "HDR"
    parts = [x for x in (group, res, bit if res else "", hdr) if x]
    return " - ".join(parts)


def canonical_video_name(work, season=None, episode=None, ext=".mkv", variant=""):
    """元数据标准视频文件名：电影 `片名 (年份).ext`；剧集 `作品名 - SxxExx[ - 版本].ext`。"""
    cat = _category(work)
    if cat == "电影":
        base = movie_folder_name(work)
    else:
        title = _base_title(work)
        try:
            sn = max(1, int(season or (work or {}).get("season") or 1))
        except (TypeError, ValueError):
            sn = 1
        try:
            ep = max(1, int(episode or 1))
        except (TypeError, ValueError):
            ep = 1
        base = f"{title} - S{sn:02d}E{ep:02d}"
    variant = str(variant or "").strip()
    if variant:
        base += " - " + _sanitize(variant)
    return base + _ext(ext)


def target_path(cfg, work, season=None, episode=None, ext=".mkv", variant=""):
    """返回标准视频落盘路径（纯计算，不创建目录/文件）；未设置目录返回空串。"""
    cat = _category(work)
    wd = work_dir(cfg, work)
    if not wd:
        return ""
    if cat == "电影":
        return os.path.join(wd, canonical_video_name(work, ext=ext))
    try:
        sn = max(1, int(season or (work or {}).get("season") or 1))
    except (TypeError, ValueError):
        sn = 1
    try:
        ep = max(1, int(episode or 1))
    except (TypeError, ValueError):
        ep = 1
    tag = variant if str(variant or "").strip() else str((work or {}).get("version") or "").strip()
    return os.path.join(wd, f"Season {sn:02d}",
                        canonical_video_name(work, sn, ep, ext, tag))


def episode_plan(work, task, names):
    """Resolve each video to an unambiguous season and episode before moving it."""
    if not names:
        raise ValueError("没有可整理的视频")
    if _category(work) == "电影":
        if len(names) != 1:
            raise ValueError("电影任务包含多个视频，无法确定版本")
        return [(1, 1)]
    from placeholder import episode_from_name
    result = []
    for name in names:
        match = re.search(r"S(\d{1,2})E(\d{1,4})", str(name), re.I)
        if match:
            season, episode = map(int, match.groups())
            structural = _structural_seasons(work)
            series_season = _series_season_number(work)
            if (len(structural) == 1 and series_season > 0
                    and season == series_season and structural[0] != season):
                # 拆分后的单季作品（结构季=1）仍按系列季号命名发布文件，
                # 文件季号与作品系列季号一致时映射回唯一结构季。
                season = structural[0]
        elif len(names) == 1 and task.get("ep"):
            season, episode = int(task.get("season") or 1), int(task["ep"])
        else:
            season = int(task.get("season") or 1)
            episode = episode_from_name(name, season)
        if season < 1 or not episode or episode < 1:
            raise ValueError("无法确定视频的季集：" + str(name)[:100])
        if len(names) == 1 and task.get("ep") and (
                season != int(task.get("season") or 1) or episode != int(task["ep"])):
            raise ValueError("视频季集与下载任务不一致：" + str(name)[:100])
        result.append((season, episode))
    if len(set(result)) != len(result):
        raise ValueError("任务内存在重复季集，需要确认视频版本")
    return result


def ensure_video_layout(cfg=None, log=None):
    """创建视频存储根目录和 动漫/电视剧/电影 三个分类目录。
    未设置 video_dir 时只提示、不创建任何默认目录。失败只记录错误，不阻塞应用启动。"""
    root = video_root(cfg)
    if not root:
        if log:
            log("视频存储目录未设置（需用户在设置中选择网盘挂载目录）")
        return {"ok": True, "configured": False, "root": "", "categories": list(CATS), "created": []}
    out = {"ok": True, "configured": True, "root": root, "categories": list(CATS), "created": []}
    try:
        os.makedirs(root, exist_ok=True)
        for cat in CATS:
            p = os.path.join(root, cat)
            existed = os.path.isdir(p)
            os.makedirs(p, exist_ok=True)
            if not existed:
                out["created"].append(p)
    except Exception as e:                          # noqa: BLE001
        out["ok"] = False
        out["error"] = str(e)[:200]
        if log:
            log(f"视频存储目录初始化失败 {root}: {str(e)[:120]}")
    return out


def ensure_work_dir(cfg, work, season=None, log=None):
    """下载完成后按标准在视频目录内建好作品/季目录（不写视频文件，实际文件由下载/搬运流程放进去）。"""
    wd = work_dir(cfg, work)
    if not wd:
        if log:
            log("视频存储目录未设置，跳过创建视频子目录")
        return None
    try:
        parent = os.path.dirname(wd)
        existing = find_existing_folder(parent, os.path.basename(wd))
        if existing:
            wd = os.path.join(parent, existing)
        os.makedirs(wd, exist_ok=True)
        if _category(work) != "电影" and season is not None:
            try:
                sn = max(1, int(season))
            except (TypeError, ValueError):
                sn = 1
            os.makedirs(os.path.join(wd, f"Season {sn:02d}"), exist_ok=True)
    except Exception as e:                          # noqa: BLE001
        if log:
            log(f"创建视频目录失败 {wd}: {str(e)[:120]}")
        return None
    return wd


def work_for(title, library="电影", year="", tmdb=""):
    """把下载参数转成布局所需的最小 work 字典。"""
    return {"title": title or "", "library": library or "电影",
            "year": str(year or ""), "tmdb": str(tmdb or "")}


_LAYOUT_WORK_KEYS = (
    "title", "name", "year", "tmdb", "library", "path", "season_number", "seasonNumber",
    "seasonnumber", "season_label", "seasonLabel", "seasonlabel",
    "series_id", "series_title",
)


def _structural_seasons(work):
    nums = []
    for si, s in enumerate((work or {}).get("seasons") or []):
        if not isinstance(s, dict):
            continue
        raw = s.get("season") if s.get("season") is not None else si + 1
        try:
            n = int(raw)
        except (TypeError, ValueError):
            n = si + 1
        if n not in nums:
            nums.append(n)
    if not nums:
        for key in ("structural_seasons", "season_numbers"):
            vals = (work or {}).get(key)
            if not isinstance(vals, (list, tuple)):
                continue
            for raw in vals:
                try:
                    n = int(raw)
                except (TypeError, ValueError):
                    continue
                if n > 0 and n not in nums:
                    nums.append(n)
            if nums:
                break
    return nums


def _cn_number(text):
    s = str(text or "").strip()
    if s.isdigit():
        return int(s)
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    total = section = current = 0
    seen = False
    for ch in s:
        if ch in digits:
            current = digits[ch]; seen = True
        elif ch == "十":
            if current == 0:
                current = 1
            section += current * 10; current = 0; seen = True
        elif ch == "百":
            current = current or 1
            section += current * 100; current = 0; seen = True
        else:
            return None
    return total + section + current if seen else None


def _season_from_text(text):
    s = str(text or "")
    m = re.search(r"第\s*([0-9一二三四五六七八九十百零〇两]+)\s*[季部期]", s)
    if m:
        n = _cn_number(m.group(1))
        if n and n > 0:
            return n
    m = re.search(r"(?:Season|\bS)\s*(\d{1,2})\b", s, re.I)
    if m:
        n = int(m.group(1))
        if n > 0:
            return n
    return None


def _series_season_number(work):
    work = work or {}
    for key in ("season_number", "seasonNumber", "seasonnumber"):
        raw = work.get(key)
        if raw in (None, ""):
            continue
        try:
            n = int(float(raw))
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            return n
    for key in ("title", "name"):
        n = _season_from_text(work.get(key))
        if n:
            return n
    for key in ("season_label", "seasonLabel", "seasonlabel"):
        n = _season_from_text(work.get(key))
        if n:
            return n
    return 0


def layout_work(work):
    """Compact work metadata stored on tasks for later episode_plan calls."""
    work = work or {}
    out = {k: work.get(k) for k in _LAYOUT_WORK_KEYS
           if work.get(k) not in (None, "")}
    nums = _structural_seasons(work)
    if nums:
        out["structural_seasons"] = nums
    return out
