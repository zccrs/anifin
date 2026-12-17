"""把网盘目录镜像成本地 strm（指向本服务代理），供 Jellyfin 扫描。"""
import json, os, time, urllib.parse

VIDEO_EXT = (".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")


def _safe(name: str) -> str:
    return name.replace("/", "_").strip()


def mirror_115(cookies: str, root_cid: str, meta_root: str, library: str,
               public_base: str, log=print, limit: int = 20000) -> dict:
    """遍历 115 目录树，写 strm。返回统计。"""
    from p115client import P115Client
    c = P115Client(cookies)
    base = public_base.rstrip("/")
    out_root = os.path.join(meta_root, library)
    os.makedirs(out_root, exist_ok=True)
    stats = {"dirs": 0, "strm": 0, "skipped": 0}
    index = {}

    def ls(cid):
        last = None
        for i in range(5):
            try:
                r = c.fs_files({"cid": str(cid), "limit": 1000, "offset": 0, "show_dir": 1})
                return r.get("data") or []
            except Exception as e:                  # noqa: BLE001
                last = e
                if "405" in str(e) or "429" in str(e):
                    time.sleep(2 + i * 3)
                    continue
                raise
        raise last if last else RuntimeError("列目录失败")

    stack = [(str(root_cid), out_root)]
    seen = 0
    while stack and seen < limit:
        cid, path = stack.pop()
        try:
            items = ls(cid)
        except Exception as e:                      # noqa: BLE001
            log(f"列目录失败 {cid}: {str(e)[:80]}")
            continue
        for it in items:
            seen += 1
            name = it.get("n") or ""
            if not name:
                continue
            if it.get("fid"):
                if name.lower().endswith(VIDEO_EXT):
                    fid = it["fid"]
                    rel = os.path.relpath(os.path.join(path, os.path.splitext(_safe(name))[0] + ".strm"), out_root)
                    dst = os.path.join(out_root, rel)
                    url = f"{base}/v/115/{fid}/{urllib.parse.quote(name)}"
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    try:
                        open(dst, "w", encoding="utf-8").write(url)
                        stats["strm"] += 1
                        index[str(fid)] = {"name": name, "rel": rel}
                    except Exception as e:          # noqa: BLE001
                        stats["skipped"] += 1
                        log(f"写 strm 失败 {rel}: {str(e)[:60]}")
                else:
                    stats["skipped"] += 1
            else:
                stats["dirs"] += 1
                stack.append((str(it.get("cid")), os.path.join(path, _safe(name))))
    try:
        json.dump(index, open(os.path.join(out_root, "_index.json"), "w", encoding="utf-8"),
                  ensure_ascii=False)
    except Exception:
        pass
    return stats
