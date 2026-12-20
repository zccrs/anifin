"""单部作品元数据刷新（Bangumi）：重写 tvshow.nfo + 更新海报"""
import timing
import os, re, time, urllib.request
from xml.sax.saxutils import escape

import bgm


def _norm(s):
    return re.sub(r"[\s\W_]+", "", (s or "").lower())


def parse_work_dir(dirname):
    clean = re.sub(r"\s*\{tmdb-\d+\}", "", dirname)
    ym = re.search(r"\((\d{4})\)", clean)
    year = ym.group(1) if ym else ""
    title = re.sub(r"\s*\(\d{4}\)", "", clean).strip()
    return title, year


def match(title, year=""):
    for attempt in range(3):
        try:
            its = bgm.search(title, limit=8)
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
    n1 = _norm(title)
    best, bs = None, 0
    for it in its:
        sc = 0
        for nm in (_norm(it.get("name")), _norm(it.get("name_origin"))):
            if nm and nm == n1:
                sc = max(sc, 3)
            elif nm and (n1.startswith(nm) or nm.startswith(n1)) and abs(len(n1) - len(nm)) <= 8:
                sc = max(sc, 2)
            elif nm and len(nm) >= 4 and nm[:5] == n1[:5]:
                sc = max(sc, 1)
        if sc and year and year[:4] in (it.get("date") or ""):
            sc += 1
        if sc > bs:
            bs, best = sc, it
    return (best if bs >= 2 else None), bs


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


def _cdata(s):
    return str(s or "").replace("]]>", "] ]>")


def refresh_work(meta_dir, work_dir_rel, log=print, fallback_dir=None):
    """刷新一部作品的 nfo + 海报（写入本地自更新层）。返回 (status, note)，status ∈ ok/skip/fail"""
    root = os.path.join(meta_dir, work_dir_rel)
    view_root = os.path.join(fallback_dir, work_dir_rel) if fallback_dir else ""
    if not os.path.isdir(root):
        if view_root and os.path.isdir(view_root):
            try:
                os.makedirs(root, exist_ok=True)
            except OSError as e:
                return "fail", f"创建本地更新目录失败: {str(e)[:50]}"
        else:
            return "fail", "目录不存在"
    title, year = parse_work_dir(os.path.basename(root.rstrip("/")))
    try:
        best, bs = match(title, year)
    except Exception as e:                      # noqa: BLE001
        return "fail", f"Bangumi 搜索失败: {str(e)[:60]}"
    if not best:
        return "skip", "Bangumi 没匹配到"
    try:
        sub = bgm.subject(best["id"])
    except Exception:                           # noqa: BLE001
        sub = {}
    nfo_path = os.path.join(root, "tvshow.nfo")
    old = ""
    read_nfo = nfo_path
    if not os.path.exists(read_nfo) and view_root:
        read_nfo = os.path.join(view_root, "tvshow.nfo")
    if os.path.exists(read_nfo):
        try:
            old = open(read_nfo, encoding="utf-8", errors="replace").read()
        except Exception:
            old = ""

    def pick(tag):
        m = re.search(rf"<{tag}>([^<]*)</{tag}>", old or "")
        return m.group(1).strip() if m else ""

    plot = (sub.get("summary") or "").strip() or pick("plot")
    score = sub.get("score") or pick("rating")
    air = sub.get("air_date") or pick("premiered") or (best.get("date") or "")
    tmdbid = pick("tmdbid")
    anilistid = pick("anilistid")
    orig = sub.get("name_origin") or best.get("name_origin") or best.get("name") or title
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', "<tvshow>",
             f"  <plot><![CDATA[{_cdata(plot)}]]></plot>",
             f"  <outline><![CDATA[{_cdata(plot)}]]></outline>",
             "  <lockdata>false</lockdata>",
             f"  <title>{escape(str(title))}</title>",
             f"  <originaltitle>{escape(str(orig))}</originaltitle>",
             f"  <year>{escape(str(year))}</year>",
             f"  <sorttitle>{escape(str(title))}</sorttitle>",
             f"  <premiered>{escape(str(air))}</premiered>",
             f"  <releasedate>{escape(str(air))}</releasedate>"]
    if score:
        lines.append(f"  <rating>{score}</rating>")
    if tmdbid:
        lines.append(f"  <tmdbid>{tmdbid}</tmdbid>")
    if anilistid:
        lines.append(f"  <anilistid>{anilistid}</anilistid>")
    lines.append(f'  <uniqueid type="bangumi">{best.get("id")}</uniqueid>')
    lines.append(f"  <bangumiid>{best.get('id')}</bangumiid>")
    lines.append(f"  <dateadded>{time.strftime('%F %T')}</dateadded>")
    lines.append("</tvshow>")
    try:
        with open(nfo_path, "w", encoding="utf-8") as nfo_file:
            nfo_file.write("\n".join(lines) + "\n")
    except Exception as e:                      # noqa: BLE001
        return "fail", f"写 nfo 失败: {str(e)[:50]}"

    poster_ok = False
    url = sub.get("image") or best.get("image") or ""
    if url:
        url = url.replace("/r/200/", "/r/400/")
        ext = "png" if url.lower().endswith(".png") else "jpg"
        dst = os.path.join(root, "poster." + ext)
        poster_ok = _grab(url, dst)
        if poster_ok:
            for other in ("jpg", "png", "webp"):
                if other != ext:
                    op = os.path.join(root, "poster." + other)
                    try:
                        if os.path.exists(op):
                            os.remove(op)
                    except Exception:
                        pass
    note = f"已更新（{'含海报' if poster_ok else '无新海报'}）"
    return "ok", note
