#!/usr/bin/env python3
"""把汇总的 download_sources.json 拆成每个剧集目录下的 <剧集基名>.sources.json。

每个 strm/剧集文件旁边对应一个 .sources.json，访问该作品元数据目录即可拿到下载来源。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
META = ROOT / "builtin_meta"
SRC = META / "download_sources.json"


def episode_stem(season_dir, season, ep):
    pat = re.compile(rf"S{season:02d}E{ep:02d}", re.I)
    candidates = []
    for f in sorted(season_dir.iterdir()):
        if f.is_dir() or f.suffix.lower() not in (".nfo", ".strm", ".mkv", ".mp4"):
            continue
        if f.name.endswith(".sources.json"):
            continue
        if pat.search(f.name):
            candidates.append(f.stem)
    if candidates:
        # 优先 nfo/strm 对应的基名
        return candidates[0]
    return f"S{season:02d}E{ep:02d}"


def main():
    if not SRC.exists():
        print("missing", SRC)
        sys.exit(1)
    data = json.loads(SRC.read_text(encoding="utf-8"))
    works = data.get("works") or {}
    written = 0
    missing_work = 0
    for wid, w in works.items():
        rel = str(w.get("path") or "")
        wdir = META / rel
        if not rel or not wdir.is_dir():
            missing_work += 1
            continue
        for s_key, s_obj in (w.get("seasons") or {}).items():
            try:
                season = int(s_key)
            except Exception:
                season = 1
            sdir = wdir / f"Season {season:02d}"
            if not sdir.is_dir():
                # 电影或单集作品可能直接在作品根目录
                sdir = wdir
            sdir.mkdir(parents=True, exist_ok=True)
            for e_key, e_obj in ((s_obj or {}).get("episodes") or {}).items():
                try:
                    ep = int(e_key)
                except Exception:
                    continue
                srcs = (e_obj or {}).get("sources") or []
                if not srcs:
                    continue
                stem = episode_stem(sdir, season, ep)
                out = {
                    "schema": 1,
                    "work_id": wid,
                    "title": w.get("title") or "",
                    "year": w.get("year") or "",
                    "tmdb": w.get("tmdb") or "",
                    "path": rel,
                    "season": season,
                    "episode": ep,
                    "default_index": e_obj.get("default_index", 0),
                    "sources": srcs,
                }
                fp = sdir / f"{stem}.sources.json"
                fp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                written += 1
        if w.get("batches"):
            fp = wdir / "download_sources.batches.json"
            fp.write_text(json.dumps({
                "schema": 1, "work_id": wid, "title": w.get("title") or "",
                "path": rel, "batches": w["batches"],
            }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"written episode files={written} missing_work={missing_work} works={len(works)}")
    # 删除旧的单文件汇总
    if "--keep-global" not in sys.argv[1:] and SRC.exists():
        SRC.unlink()
        print("removed global", SRC.name)


if __name__ == "__main__":
    main()
