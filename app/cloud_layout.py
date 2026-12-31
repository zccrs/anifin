"""Normalize cloud videos before publishing their playback addresses."""
import os
import re

import videolayout as layout


class CloudLayout:
    def __init__(self, cfg, dest, provider):
        import video_store as store
        import v115
        self.provider = provider
        if provider == "115":
            self.cookie = (store.cookies(cfg, dest["mount_id"]) if dest.get("mount_id")
                           else (cfg.get("storage") or {}).get("115", {}).get("cookies"))
            if not self.cookie:
                raise ValueError("115 未登录")
            self.client = v115.client(self.cookie)
        elif provider == "quark":
            self.cookie = store.quark_cookie(cfg, dest["mount_id"])
            if not self.cookie:
                raise ValueError("夸克网页登录已失效")
        else:
            raise ValueError("不支持的网盘")

    def entries(self, parent):
        if self.provider == "115":
            import v115
            return [{"id": str(x.get("fid") or x.get("cid") or ""),
                     "fid": str(x.get("fid") or ""),
                     "pc": str(x.get("pc") or x.get("pick_code") or ""),
                     "name": str(x.get("n") or ""), "dir": not bool(x.get("fid")),
                     "size": int(x.get("s") or x.get("size") or 0)}
                    for x in v115.list_dir(self.cookie, parent)]
        import quark_offline as q
        return [{"id": str(x["fid"]), "fid": str(x["fid"]),
                 "pc": str(x.get("pc") or x.get("pick_code") or ""),
                 "name": x["name"], "dir": x["is_dir"],
                 "size": int(x.get("size") or 0)}
                for x in q.list_dir(self.cookie, parent)["files"]]

    def mkdir(self, parent, name):
        if str(name or "").lower().endswith(tuple(layout.VIDEO_EXTS)):
            raise ValueError("目录名不能是视频文件名：" + str(name))
        if self.provider == "115":
            import v115
            r = v115.call(self.cookie, self.client, "fs_mkdir", name, pid=parent) or {}
            fid = str(r.get("cid") or "")
        else:
            import quark_offline as q
            fid = q.mkdir(self.cookie, parent, name)
        if not fid:
            raise ValueError("创建标准目录失败：" + name)
        return fid

    def move(self, fid, parent):
        if self.provider == "115":
            import v115
            r = v115.call(self.cookie, self.client, "fs_move", fid, pid=parent)
        else:
            import quark_offline as q
            r = q.move_items(self.cookie, [fid], parent)
        if isinstance(r, dict) and (r.get("state") is False or
                                     r.get("code") not in (None, 0, "0")):
            raise ValueError("移动视频失败")

    def rename(self, fid, name):
        if self.provider == "115":
            import v115
            r = v115.call(self.cookie, self.client, "fs_rename", (fid, name))
        else:
            import quark_offline as q
            r = q.rename_item(self.cookie, fid, name)
        if isinstance(r, dict) and (r.get("state") is False or
                                     r.get("code") not in (None, 0, "0")):
            raise ValueError("重命名视频失败")
        return str(fid)

    def delete(self, fid):
        if self.provider == "115":
            import v115
            r = v115.call(self.cookie, self.client, "fs_delete", fid)
            if isinstance(r, dict) and r.get("state") is False:
                raise ValueError("删除重复视频失败")
            return True
        import quark_offline as q
        if not q.delete_items(self.cookie, [fid]):
            raise ValueError("删除重复视频失败")
        return True


def normalize(adapter, root, work, task, items):
    """Move each file into its standard folder and canonical metadata filename."""
    names = [str(x.get("n") or x.get("name") or "") for x in items]
    plan = layout.episode_plan(work, task, names)
    out = []
    for item, original, (season, episode) in zip(items, names, plan):
        fid = str(item.get("fid") or "")
        ext = os.path.splitext(original)[1].lower()
        if not fid or ext not in layout.VIDEO_EXTS:
            raise ValueError("视频标识或扩展名无效")
        # target_path supplies canonical work/season/filename (title - SxxExx);
        # download history keeps the release original in source_name.
        path = layout.target_path({"video_dir": "/virtual"}, work, season, episode, ext)
        parts = os.path.relpath(path, "/virtual").split(os.sep)
        parent = str(root or "")
        if not parent:
            raise ValueError("视频目录未配置")
        for idx, part in enumerate(parts[:-1]):
            entries = adapter.entries(parent)
            if idx == 1:
                # 作品目录：规范名优先，兼容复用旧的 {tmdb-ID} 目录，避免重复建目录。
                dirs = [x for x in entries if x["dir"] and layout.folder_matches(x["name"], part)]
                exact = [x for x in dirs if x["name"] == part]
                if len(exact) == 1:
                    dirs = exact
            else:
                dirs = [x for x in entries if x["dir"] and x["name"] == part]
            if len(dirs) > 1:
                raise ValueError("存在同名目录：" + part)
            parent = dirs[0]["id"] if dirs else adapter.mkdir(parent, part)
        entries = adapter.entries(parent)
        current = next((x for x in entries if x["id"] == fid and not x["dir"]), None)
        if not original or not os.path.basename(original):
            raise ValueError("视频文件名无效")
        occupied = {x["name"] for x in entries if x["id"] != fid}
        name = parts[-1]
        # Direct B站 jobs probe the merged file before uploading and persist
        # its measured quality tag. Keep that tag even when no filename clash
        # exists; the generic downloader path still uses the canonical base.
        task_variant = str(task.get("bili_variant") or "").strip()
        variant = task_variant or layout.version_from_title(original)
        if variant:
            name = layout.canonical_video_name(work, season, episode, ext, variant)
        if name in occupied:
            # B站 upload names are already canonical and carry their variant
            # after the episode token, so version_from_title (which parses
            # release titles) cannot infer it from those names.
            if not variant:
                stem = os.path.splitext(os.path.basename(original))[0]
                prefix = layout.canonical_video_name(work, season, episode, "")
                prefix = os.path.splitext(prefix)[0]
                if stem.startswith(prefix + " - "):
                    variant = stem[len(prefix) + 3:].strip()
                else:
                    match = re.search(r"S\d{1,2}E\d{1,4}\s+-\s+(.+)$", stem, re.I)
                    if match:
                        variant = match.group(1).strip()
            tried = 0
            while name in occupied:
                tried += 1
                if tried > 3:
                    raise ValueError("目标目录同集版本已达上限（3）：" + name)
                alt = variant if tried == 1 and variant else (
                    f"{variant} v{tried}" if variant else f"v{tried}")
                name = layout.canonical_video_name(work, season, episode, ext, alt)
        if not current:
            adapter.move(fid, parent)
            current = next((x for x in adapter.entries(parent)
                            if x["id"] == fid and not x["dir"]), None)
            if not current:
                raise ValueError("等待网盘确认视频已移动到标准目录")
        if current["name"] != name:
            adapter.rename(fid, name)
        verified = next((x for x in adapter.entries(parent)
                         if x["id"] == fid and not x["dir"] and x["name"] == name), None)
        if not verified:
            raise ValueError("等待网盘确认视频已按规范名保存")
        out.append(dict(item, n=name, name=name, source_name=original,
                        season=season, ep=episode,
                        std_path="/".join(parts[:-1] + [name])))
    return out


def normalize_cloud(cfg, task, work, items, provider):
    dest = task["cloud_destination"]
    return normalize(CloudLayout(cfg, dest, provider), dest.get("cid"), work, task, items)
