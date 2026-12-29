"""存量视频规范化迁移：视频/strm/nfo 改名、重复清理，幂等可重复执行。"""
import html
import os
import re
import shutil
import urllib.parse

import cloud_layout
import config as C
import lazy_drive
import library
import meta_layout as ML
import placeholder
import video_manager
import video_store
import videolayout as layout

class LocalVideoAdapter:
    """把懒猫网盘视频目录包装成与 CloudLayout 相同的 entries/rename/delete 接口。"""

    def __init__(self, target):
        self.target = target
        self.uid = str(target.get("uid") or "")
        self.root = lazy_drive.resolve(self.uid, str(target.get("path") or ""))

    def _entry_id(self, rel):
        return str(rel).replace(os.sep, "/").strip("/")

    def entries(self, parent):
        p = self.root / parent if parent else self.root
        out = []
        try:
            children = list(p.iterdir())
        except OSError:
            return out
        for child in children:
            if child.is_symlink() or child.name.startswith("."):
                continue
            rel = self._entry_id(child.relative_to(self.root))
            if child.is_dir():
                out.append({"id": rel, "fid": "", "pc": "",
                            "name": child.name, "dir": True, "size": 0})
            else:
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
                out.append({"id": rel, "fid": "", "pc": "",
                            "name": child.name, "dir": False, "size": size})
        return out

    def rename(self, fid, name):
        src = self.root / str(fid)
        dst = src.parent / str(name)
        if src != dst and dst.exists():
            raise ValueError("目标目录已有同名视频：" + str(name))
        src.rename(dst)
        return self._entry_id(dst.relative_to(self.root))

    def delete(self, fid):
        p = self.root / str(fid)
        if p.is_file():
            p.unlink()
            return True
        raise ValueError("删除重复视频失败")


def _video_ext_ok(name):
    return os.path.splitext(str(name or ""))[1].lower() in layout.VIDEO_EXTS


def _sample(name):
    return bool(re.search(r"(?i)(?:^|[ ._-])(sample|trailer|preview)(?:$|[ ._-])",
                          os.path.splitext(str(name or ""))[0]))


def _find_dir(adapter, parent, name):
    for ent in adapter.entries(parent) or []:
        if ent.get("dir") and str(ent.get("name") or "") == str(name):
            return ent
    return None


def _target_type(cfg, target):
    return str(target.get("type") or video_store.mount_type(cfg, target.get("mount_id") or "") or "")


def _cloud_url_token(target, entry):
    mid = str(target.get("mount_id") or "")
    fid = str(entry.get("fid") or entry.get("id") or "")
    pc = str(entry.get("pc") or "")
    if mid:
        return mid + "~" + (pc or fid)
    return fid or pc


def _entry_url_ids(target, entry, typ):
    ids = set()
    if typ == "local":
        ids.add(str(entry.get("id") or ""))
        return ids
    mid = str(target.get("mount_id") or "")
    fid = str(entry.get("fid") or entry.get("id") or "")
    pc = str(entry.get("pc") or "")
    for value in (fid, pc, (mid + "~" + (pc or fid)) if mid else ""):
        if value:
            ids.add(value)
    if mid and pc:
        ids.add(mid + "~" + fid)
    return ids


def _parse_strm_url(text):
    raw = str(text or "").strip()
    if not raw or placeholder.is_placeholder_url(raw):
        return None
    try:
        u = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    parts = [p for p in u.path.split("/") if p]
    if "v" not in parts:
        return None
    idx = parts.index("v")
    if idx + 3 >= len(parts):
        return None
    provider = urllib.parse.unquote(parts[idx + 1])
    fid = urllib.parse.unquote(parts[idx + 2])
    name = urllib.parse.unquote("/".join(parts[idx + 3:]))
    return {"url": raw, "provider": provider, "fid": fid, "name": name,
            "u": u, "parts": parts, "idx": idx}


def _replace_strm_url(parsed, fid=None, name=None):
    u = parsed["u"]
    parts = list(parsed["parts"])
    idx = parsed["idx"]
    new_fid = parsed["fid"] if fid is None else str(fid)
    new_name = parsed["name"] if name is None else str(name)
    parts[idx + 2] = urllib.parse.quote(new_fid)
    parts[idx + 3:] = [urllib.parse.quote(new_name)]
    new_path = "/" + "/".join(parts)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, new_path, u.query, u.fragment))


def _same_strm_target(a, b):
    pa, pb = _parse_strm_url(a), _parse_strm_url(b)
    if not pa or not pb:
        return False
    return (pa["provider"] == pb["provider"] and pa["fid"] == pb["fid"]
            and pa["name"] == pb["name"])


def _write_strm_file(path, text):
    cur = ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            cur = fh.read()
    except OSError:
        pass
    if cur == text:
        return False
    tmp = path + ".tmp-migrate"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return True


def _work_history_names(cfg, work):
    wid = str(work.get("id") or "")
    out = {}
    for h in cfg.get("history") or []:
        if not isinstance(h, dict) or str(h.get("work") or "") != wid:
            continue
        try:
            sn = library.resolve_season_number(work, int(h.get("season") or 1))
            ep = library.standard_episode_number(work, sn, int(h.get("ep") or 0))
        except (TypeError, ValueError):
            continue
        if not ep:
            continue
        nm = str(h.get("name") or "").strip()
        if nm:
            out.setdefault((sn, int(ep)), set()).add(nm)
    return out


def _meta_work_root(meta_dir, work):
    rel = str(work.get("path") or "").strip("/")
    bases = []
    for base in (getattr(ML, "USER_LAYER_ROOT", ""), meta_dir,
                 getattr(ML, "META_ROOT", ""), "/data/user-library"):
        if base and base not in bases:
            bases.append(base)
    for base in bases:
        root = os.path.join(base, rel)
        if os.path.isdir(root):
            return root
    return os.path.join(str(meta_dir or getattr(ML, "USER_LAYER_ROOT", ML.DEFAULT_USER_ROOT)), rel)


def _meta_season_dir(meta_dir, work, sn, movie=False):
    root = _meta_work_root(meta_dir, work)
    return root if movie else os.path.join(root, f"Season {int(sn):02d}")


def _sidecar_info(name):
    low = str(name or "").lower()
    if low.endswith(".nfo"):
        return os.path.splitext(name)[0], ".nfo"
    m = re.match(r"^(.*?)(-thumb\.(?:jpg|jpeg|png|webp))$", name, re.I)
    if m:
        return m.group(1), m.group(2)
    return "", ""


def _legacy_title_prefix(work):
    title = str((work or {}).get("title") or (work or {}).get("name") or "").strip()
    return re.sub(r"\s*(?:第\s*[0-9一二三四五六七八九十]+\s*[季部期]|"
                  r"Season\s*\d+|S\d{1,2})\s*$", "", title, flags=re.I).strip()


def _is_placeholder_text(txt):
    txt = str(txt or "")
    return "/v/placeholder/" in txt or placeholder.is_placeholder_url(txt)


def _hide_meta_file(view_season_dir, meta_season_dir, name, dry_run=False):
    if str(name or "").startswith(".wh."):
        return False
    view_path = os.path.join(view_season_dir, name)
    if dry_run:
        return bool(os.path.lexists(view_path))
    if os.path.lexists(view_path):
        try:
            os.unlink(view_path)
            return True
        except OSError:
            pass
    up = os.path.join(meta_season_dir, name)
    if os.path.lexists(up):
        try:
            os.unlink(up)
        except OSError:
            pass
    try:
        os.makedirs(meta_season_dir, exist_ok=True)
        with open(os.path.join(meta_season_dir, ".wh." + name), "ab"):
            pass
        return True
    except OSError:
        return False


def _cleanup_obsolete_metadata(view_season_dir, meta_season_dir, work, sn,
                              summary, dry_run=False, movie=False):
    """隐藏下层内置/旧版遗留的非规范占位 .strm/.nfo，保留规范文件和真实多版本。"""
    if movie:
        return
    for d in (view_season_dir, meta_season_dir):
        if not d or not os.path.isdir(d):
            continue
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        strm_names = [n for n in names if n.lower().endswith(".strm")]
        nfo_names = [n for n in names if n.lower().endswith(".nfo")]
        legacy = _legacy_title_prefix(work)
        for nm in names:
            if nm.startswith(".wh."):
                continue
            low = nm.lower()
            if low.endswith(".strm"):
                stem = nm[:-5]
                parsed = video_manager._episode_from_video_name(stem, season=sn, work=work)
                if parsed and int(parsed[0]) == int(sn):
                    canon = os.path.splitext(
                        layout.canonical_video_name(work, sn, int(parsed[1]), ".mkv"))[0]
                    if stem == canon or stem.startswith(canon + " - "):
                        continue
                    real_canon = any(n == canon + ".strm" or n.startswith(canon + " - ")
                                     for n in strm_names)
                    txt = ""
                    try:
                        with open(os.path.join(d, nm), encoding="utf-8", errors="ignore") as fh:
                            txt = fh.read().strip()
                    except OSError:
                        pass
                    if _is_placeholder_text(txt) or real_canon:
                        if _hide_meta_file(view_season_dir, meta_season_dir, nm, dry_run):
                            summary["meta_hidden"].append((nm, d))
                elif parsed is None and legacy and stem.startswith(legacy):
                    # 已有规范分集文件时，旧标题前缀的幽灵占位（如 S02E27）直接隐藏；
                    # 即使下层文件不可读也按文件名清理，避免 Jellyfin 出现幽灵集。
                    if strm_names or nfo_names:
                        if _hide_meta_file(view_season_dir, meta_season_dir, nm, dry_run):
                            summary["meta_hidden"].append((nm, d))
            elif low.endswith(".nfo"):
                stem = nm[:-4]
                parsed = video_manager._episode_from_video_name(stem, season=sn, work=work)
                if parsed and int(parsed[0]) == int(sn):
                    canon = os.path.splitext(
                        layout.canonical_video_name(work, sn, int(parsed[1]), ".mkv"))[0]
                    if stem == canon or stem.startswith(canon + " - "):
                        continue
                    if any(n == canon + ".nfo" for n in nfo_names):
                        if _hide_meta_file(view_season_dir, meta_season_dir, nm, dry_run):
                            summary["meta_hidden"].append((nm, d))
                elif parsed is None and legacy and stem.startswith(legacy) and nfo_names:
                    if _hide_meta_file(view_season_dir, meta_season_dir, nm, dry_run):
                        summary["meta_hidden"].append((nm, d))


def _normalize_metadata_names(meta_season_dir, work, sn, desired_stems, summary,
                              dry_run=False, movie=False, catalog_work=None):
    if movie or not os.path.isdir(meta_season_dir):
        return
    try:
        names = sorted(os.listdir(meta_season_dir))
    except OSError:
        return
    catalog_eps = {}
    for season in (catalog_work or {}).get("seasons") or []:
        try:
            catalog_sn = int(season.get("season") or 1)
        except (TypeError, ValueError):
            continue
        for episode in season.get("episodes") or season.get("eps") or []:
            try:
                catalog_ep = int(episode.get("ep") if episode.get("ep") is not None
                                 else episode.get("episode"))
            except (TypeError, ValueError):
                continue
            plot = str(episode.get("plot") or "").strip()
            if len(re.findall(r"[\u4e00-\u9fff]", plot)) >= 8:
                catalog_eps[(catalog_sn, catalog_ep)] = plot
    for nm in names:
        if nm.startswith(".wh."):
            continue
        if nm.endswith(".strm") or nm.endswith(".sources.json"):
            continue
        stem, suffix = _sidecar_info(nm)
        if not stem or not suffix:
            continue
        parsed = video_manager._episode_from_video_name(stem, season=sn, work=work)
        if not parsed or int(parsed[0]) != int(sn):
            continue
        ep = int(parsed[1])
        want_stem = desired_stems.get((sn, ep))
        if not want_stem:
            continue
        # A stale user-library NFO can carry English text and be renamed over
        # the official Chinese NFO by the overlay. Prefer the official catalog
        # plot for empty/English NFOs before they get their canonical name.
        catalog_plot = catalog_eps.get((int(sn), ep))
        if catalog_plot:
            nfo_path = os.path.join(meta_season_dir, nm)
            try:
                with open(nfo_path, encoding="utf-8", errors="replace") as fh:
                    nfo_text = fh.read()
                plot_match = re.search(r"(<plot(?:\s[^>]*)?>)(.*?)(</plot>)",
                                       nfo_text, re.I | re.S)
                old_plot = ""
                if plot_match:
                    old_plot = html.unescape(re.sub(r"<[^>]+>", "", plot_match.group(2))).strip()
                english_plot = (len(old_plot) >= 25
                                and len(re.findall(r"[A-Za-z]", old_plot)) >= 20
                                and len(re.findall(r"[\u4e00-\u9fff]", old_plot)) < 8)
                if not plot_match or not old_plot or english_plot:
                    replacement = (plot_match.group(1) + html.escape(catalog_plot, quote=False)
                                   + plot_match.group(3)) if plot_match else nfo_text
                    if not plot_match:
                        replacement, self_closing = re.subn(
                            r"<plot\s*/>", "<plot>%s</plot>" % html.escape(catalog_plot, quote=False),
                            nfo_text, count=1, flags=re.I)
                        if not self_closing:
                            replacement = re.sub(r"</(?:episodedetails|tv)>",
                                                 "  <plot>%s</plot>\n</episodedetails>"
                                                 % html.escape(catalog_plot, quote=False),
                                                 nfo_text, count=1, flags=re.I)
                    if replacement != nfo_text and not dry_run:
                        with open(nfo_path, "w", encoding="utf-8") as fh:
                            fh.write(nfo_text.replace(plot_match.group(0), replacement, 1)
                                     if plot_match else replacement)
            except OSError:
                pass
        if stem == want_stem:
            continue
        target_name = want_stem + suffix
        target = os.path.join(meta_season_dir, target_name)
        if os.path.exists(target):
            continue
        if dry_run:
            summary["meta_renamed"].append((nm, target_name))
            continue
        try:
            os.rename(os.path.join(meta_season_dir, nm), target)
            summary["meta_renamed"].append((nm, target_name))
        except OSError as exc:
            summary["errors"].append(f"{nm}: {str(exc)[:100]}")


def normalize_work_target(cfg, work, target, adapter, root_id, dry_run=False, log=None):
    """规范化一个作品在某个存储目标中的存量视频；返回操作摘要。"""
    summary = {"renamed": [], "deleted": [], "strm_updated": 0,
               "strm_renamed": [], "meta_renamed": [], "meta_hidden": [], "errors": []}
    if not isinstance(work, dict):
        return summary
    cat = layout._category(work)
    work_name = (layout.movie_folder_name(work) if cat == "电影"
                 else layout.series_folder_name(work))
    cat_ent = _find_dir(adapter, root_id, cat)
    if not cat_ent:
        return summary
    work_ent = _find_dir(adapter, cat_ent["id"], work_name)
    if not work_ent:
        return summary
    catalog_work = library.catalog_entry(str(work.get("id") or "")) or {}
    typ = _target_type(cfg, target)
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    hist_names = _work_history_names(cfg, work)
    path_map = {}
    hist_basename_map = {}
    changes_by_old_id = {}
    alias_change = {}
    final_alias_name = {}
    final_name_set = set()
    to_delete = []

    def _register_change(old_entry, old_id, new_id, new_name, deleted=False, new_entry=None):
        target_entry = dict(new_entry or old_entry)
        target_entry["name"] = new_name
        target_entry["id"] = str(new_id)
        if new_entry is None and "~" not in str(new_id):
            target_entry["fid"] = target_entry.get("fid") or str(new_id)
        new_token = (_cloud_url_token(target, target_entry)
                     if typ in ("115", "quark") else str(new_id))
        change = {"old_name": old_entry.get("name") or "", "new_id": str(new_id),
                  "new_name": new_name, "deleted": bool(deleted),
                  "new_url_token": new_token,
                  "target_entry": target_entry}
        changes_by_old_id[str(old_id)] = change
        for aid in _entry_url_ids(target, old_entry, typ):
            alias_change[aid] = change

    def _register_final(entry, new_id=None):
        eid = str(new_id if new_id is not None else entry.get("id") or "")
        name = str(entry.get("name") or "")
        final_name_set.add(name)
        if name:
            final_alias_name[name] = name
        final_alias_name[str(entry.get("id") or "")] = name
        if new_id is not None:
            final_alias_name[str(new_id)] = name
        for aid in _entry_url_ids(target, entry, typ):
            final_alias_name[aid] = name
        if eid:
            final_alias_name[eid] = name

    season_specs = []
    if cat == "电影":
        season_specs.append((1, work_ent["id"], True))
    else:
        for ent in adapter.entries(work_ent["id"]) or []:
            if not ent.get("dir"):
                continue
            m = re.fullmatch(r"Season\s+(\d+)", str(ent.get("name") or ""), re.I)
            if m:
                season_specs.append((int(m.group(1)), ent["id"], False))

    for sn, season_dir_id, movie in season_specs:
        files = []
        for ent in adapter.entries(season_dir_id) or []:
            if ent.get("dir"):
                continue
            nm = str(ent.get("name") or "")
            if not _video_ext_ok(nm) or _sample(nm):
                continue
            try:
                size = int(ent.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size <= 0:
                continue
            if movie:
                parsed = (1, 1)
            else:
                parsed = video_manager._episode_from_video_name(nm, season=sn, work=work)
                if not parsed or int(parsed[0]) != int(sn):
                    continue
            files.append(dict(ent, _size=size, _ep=int(parsed[1]),
                              _ext=os.path.splitext(nm)[1].lower()))
        groups = {}
        for ent in files:
            groups.setdefault((sn, ent["_ep"], ent["_ext"]), []).append(ent)
        desired_stems = {}
        for (gsn, ep, ext), group in groups.items():
            base_name = layout.canonical_video_name(work, gsn, ep, ext)
            base_stem = os.path.splitext(base_name)[0]

            def is_canonical(nm):
                st = os.path.splitext(str(nm or ""))[0]
                return st == base_stem or st.startswith(base_stem + " - ")

            exact = [e for e in group if str(e.get("name")) == base_name]
            canonical_other = [e for e in group if e not in exact and is_canonical(e.get("name"))]
            if exact:
                primary = exact[0]
                secondary_exact = exact[1:]
            else:
                if canonical_other:
                    # 已有规范版本名的文件时，再选一个主文件补成无版本规范名。
                    rest = [e for e in group if e not in canonical_other]
                    primary = (rest or canonical_other)[0]
                    secondary_exact = []
                else:
                    hnames = hist_names.get((gsn, ep)) or set()
                    def _rank(e):
                        return (1 if str(e.get("name")) in hnames else 0,
                                int(e.get("_size") or 0),
                                -len(str(e.get("name") or "")))
                    primary = max(group, key=_rank)
                    secondary_exact = []
            occupied = set()
            if str(primary.get("name")) != base_name:
                old_entry = dict(primary)
                old_id = str(old_entry.get("id") or "")
                new_id = old_id
                if not dry_run:
                    try:
                        new_id = str(adapter.rename(old_id, base_name) or old_id)
                    except Exception as exc:
                        summary["errors"].append(f"rename {old_entry.get('name')}: {str(exc)[:100]}")
                        continue
                summary["renamed"].append((old_entry.get("name"), base_name))
                primary["name"] = base_name
                primary["id"] = new_id
                _register_change(old_entry, old_id, new_id, base_name, new_entry=primary)
            occupied.add(primary["name"])
            _register_final(primary)
            desired_stems.setdefault((gsn, ep), base_stem)
            for e in secondary_exact:
                old_entry = dict(e)
                old_id = str(old_entry.get("id") or "")
                if int(e.get("_size") or 0) == int(primary.get("_size") or 0):
                    _register_change(old_entry, old_id, primary["id"], primary["name"],
                                     deleted=True, new_entry=primary)
                    to_delete.append(old_entry)
                    continue
                # 同名不同内容的极端情况按版本后缀另存。
                variant = layout.version_from_title(old_entry.get("name") or "")
                candidate = layout.canonical_video_name(work, gsn, ep, ext, variant)
                n = 1
                while candidate in occupied:
                    n += 1
                    candidate = layout.canonical_video_name(
                        work, gsn, ep, ext, (f"{variant} v{n}" if variant else f"v{n}"))
                new_id = old_id
                if not dry_run:
                    try:
                        new_id = str(adapter.rename(old_id, candidate) or old_id)
                    except Exception as exc:
                        summary["errors"].append(f"rename {old_entry.get('name')}: {str(exc)[:100]}")
                        continue
                summary["renamed"].append((old_entry.get("name"), candidate))
                e["name"] = candidate
                e["id"] = new_id
                _register_change(old_entry, old_id, new_id, candidate, new_entry=e)
                _register_final(e)
                occupied.add(candidate)
            for e in group:
                if e is primary or e in secondary_exact:
                    continue
                if is_canonical(e.get("name")):
                    _register_final(e)
                    occupied.add(e["name"])
                    continue
                old_entry = dict(e)
                old_id = str(old_entry.get("id") or "")
                if int(e.get("_size") or 0) == int(primary.get("_size") or 0):
                    _register_change(old_entry, old_id, primary["id"], primary["name"],
                                     deleted=True, new_entry=primary)
                    to_delete.append(old_entry)
                    continue
                variant = layout.version_from_title(old_entry.get("name") or "")
                candidate = layout.canonical_video_name(work, gsn, ep, ext, variant)
                n = 1
                while candidate in occupied:
                    n += 1
                    candidate = layout.canonical_video_name(
                        work, gsn, ep, ext, (f"{variant} v{n}" if variant else f"v{n}"))
                new_id = old_id
                if not dry_run:
                    try:
                        new_id = str(adapter.rename(old_id, candidate) or old_id)
                    except Exception as exc:
                        summary["errors"].append(f"rename {old_entry.get('name')}: {str(exc)[:100]}")
                        continue
                summary["renamed"].append((old_entry.get("name"), candidate))
                e["name"] = candidate
                e["id"] = new_id
                _register_change(old_entry, old_id, new_id, candidate, new_entry=e)
                _register_final(e)
                occupied.add(candidate)

        meta_season_dir = _meta_season_dir(meta_dir, work, sn, movie=movie)
        # 1) 同步 .strm 内容与文件名（文件名沿用规范视频 stem）
        strm_names = []
        if os.path.isdir(meta_season_dir):
            try:
                strm_names = sorted(n for n in os.listdir(meta_season_dir)
                                    if n.lower().endswith(".strm"))
            except OSError:
                strm_names = []
        for strm_name in strm_names:
            strm_path = os.path.join(meta_season_dir, strm_name)
            try:
                with open(strm_path, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except OSError:
                continue
            parsed = _parse_strm_url(text)
            if not parsed:
                continue
            provider = parsed["provider"]
            new_text = text
            new_video_name = ""
            if typ in ("115", "quark") and provider == typ:
                ch = alias_change.get(parsed["fid"])
                if ch:
                    new_video_name = ch["new_name"]
                    if not dry_run:
                        new_id = ch.get("new_url_token") or ch["new_id"]
                        new_text = _replace_strm_url(parsed, fid=new_id, name=new_video_name)
                    summary["strm_updated"] += 1
                else:
                    nm = final_alias_name.get(parsed["fid"]) or final_alias_name.get(
                        str(parsed["fid"]).split("~", 1)[-1])
                    if nm:
                        new_video_name = nm
                        if nm != parsed["name"]:
                            if not dry_run:
                                new_text = _replace_strm_url(parsed, fid=parsed["fid"], name=nm)
                            summary["strm_updated"] += 1
            elif typ == "local" and provider == "local":
                ch = None
                try:
                    priv = lazy_drive.PRIVATE / parsed["fid"]
                    uid, rel = __import__("json").loads(priv.read_text())
                    if uid == target.get("uid"):
                        rel = str(rel).replace("\\", "/").lstrip("/")
                        basep = str(target.get("path") or "").strip("/")
                        if basep and rel.startswith(basep + "/"):
                            old_rel = rel[len(basep) + 1:]
                            ch = changes_by_old_id.get(old_rel)
                            if ch and not dry_run:
                                new_priv_rel = basep + "/" + ch["new_id"] if basep else ch["new_id"]
                                lock = getattr(lazy_drive, "_LOCK", None)
                                lazy_drive.save_private(parsed["fid"], [uid, new_priv_rel])
                except Exception:
                    ch = None
                if ch:
                    new_video_name = ch["new_name"]
                    if not dry_run:
                        new_text = _replace_strm_url(parsed, fid=parsed["fid"], name=new_video_name)
                    summary["strm_updated"] += 1
                else:
                    nm = final_alias_name.get(parsed["name"])
                    if nm and nm != parsed["name"]:
                        new_video_name = nm
                        if not dry_run:
                            new_text = _replace_strm_url(parsed, fid=parsed["fid"], name=nm)
                        summary["strm_updated"] += 1
            if not dry_run and new_text != text:
                try:
                    _write_strm_file(strm_path, new_text)
                    text = new_text
                except OSError as exc:
                    summary["errors"].append(f"{strm_name}: {str(exc)[:100]}")
            if not new_video_name:
                if typ in ("115", "quark") and provider == typ:
                    new_video_name = (final_alias_name.get(parsed["fid"])
                                      or final_alias_name.get(str(parsed["fid"]).split("~", 1)[-1])
                                      or final_alias_name.get(parsed["name"]) or "")
                elif typ == "local" and provider == "local":
                    new_video_name = final_alias_name.get(parsed["name"]) or ""
            if new_video_name:
                # 只有确定是该季视频文件时才同步 .strm 文件名。
                desired_strm = os.path.splitext(new_video_name)[0] + ".strm"
                if strm_name != desired_strm:
                    target_path = os.path.join(meta_season_dir, desired_strm)
                    if not dry_run and os.path.exists(target_path):
                        try:
                            with open(target_path, encoding="utf-8", errors="ignore") as fh:
                                tgt_text = fh.read()
                        except OSError:
                            tgt_text = ""
                        if placeholder.is_placeholder_url(tgt_text):
                            try:
                                _write_strm_file(target_path, text)
                                os.unlink(strm_path)
                                summary["strm_renamed"].append((strm_name, desired_strm))
                                path_map[strm_path] = target_path
                                hist_basename_map[strm_name] = desired_strm
                                strm_name = desired_strm
                            except OSError as exc:
                                summary["errors"].append(f"{strm_name}: {str(exc)[:100]}")
                            continue
                        if tgt_text.strip() == text.strip() or _same_strm_target(tgt_text, text):
                            try:
                                os.unlink(strm_path)
                            except OSError:
                                pass
                            path_map[strm_path] = target_path
                            if strm_name:
                                hist_basename_map[strm_name] = desired_strm
                            continue
                        # 目标有另一真实版本：保留当前文件名，不覆盖。
                        continue
                    if not dry_run:
                        try:
                            os.rename(strm_path, target_path)
                            path_map[strm_path] = target_path
                            hist_basename_map[strm_name] = desired_strm
                            summary["strm_renamed"].append((strm_name, desired_strm))
                        except OSError as exc:
                            summary["errors"].append(f"{strm_name}: {str(exc)[:100]}")
                    else:
                        summary["strm_renamed"].append((strm_name, desired_strm))
        # 2) 同步分集 nfo / 缩略图命名
        _normalize_metadata_names(meta_season_dir, work, sn, desired_stems,
                                  summary, dry_run=dry_run, movie=movie,
                                  catalog_work=catalog_work)
        view_base = cfg.get("meta_dir") or getattr(ML, "META_ROOT", "") or meta_dir
        view_root_for_work = os.path.join(str(view_base), str(work.get("path") or ""))
        view_season_dir = (meta_season_dir if os.path.abspath(view_root_for_work)
                           == os.path.abspath(os.path.dirname(meta_season_dir))
                           else os.path.join(view_root_for_work,
                                             os.path.basename(meta_season_dir)))
        _cleanup_obsolete_metadata(view_season_dir, meta_season_dir, work, sn,
                                   summary, dry_run=dry_run, movie=movie)

    # 3) 删除确认重复的文件（在 strm 指向更新之后）
    for old in to_delete:
        if dry_run:
            summary["deleted"].append((old.get("name"), old.get("id")))
            continue
        try:
            adapter.delete(str(old.get("id") or ""))
            summary["deleted"].append((old.get("name"), old.get("id")))
        except Exception as exc:
            summary["errors"].append(f"delete {old.get('name')}: {str(exc)[:100]}")
    # 4) 历史记录只同步 strm 路径，绝不改 name（保留原始发布文件名）
    hist_updates = []
    for h in cfg.get("history") or []:
        if not isinstance(h, dict) or str(h.get("work") or "") != str(work.get("id") or ""):
            continue
        sp = str(h.get("strm") or "")
        if not sp:
            continue
        if sp in path_map:
            hist_updates.append((h, path_map[sp]))
            continue
        base = os.path.basename(sp)
        if base in hist_basename_map:
            hist_updates.append((h, os.path.join(os.path.dirname(sp), hist_basename_map[base])))
    if hist_updates and not dry_run:
        for h, new_path in hist_updates:
            h["strm"] = new_path
        try:
            C.patch({"history": list(cfg.get("history") or [])})
        except Exception:
            pass
    if log and any((summary["renamed"], summary["deleted"], summary["strm_updated"],
                    summary["strm_renamed"], summary["meta_renamed"],
                    summary["meta_hidden"], summary["errors"])):
        log(f"存量视频规范化 {work.get('title') or work.get('id')}: "
            f"改名 {len(summary['renamed'])}，删重复 {len(summary['deleted'])}，"
            f"更新 strm {summary['strm_updated']}，重命名 strm {len(summary['strm_renamed'])}，"
            f"nfo/缩略图 {len(summary['meta_renamed'])}，"
            f"隐藏旧占位 {len(summary['meta_hidden'])}，错误 {len(summary['errors'])}")
    return summary


def _make_adapter(cfg, target):
    typ = str(target.get("type") or video_store.mount_type(cfg, target.get("mount_id") or "") or "")
    if typ in ("115", "quark"):
        adapter = cloud_layout.CloudLayout(cfg, target, typ)
        return typ, adapter, str(target.get("cid") or ""), target
    if target.get("uid") and target.get("path"):
        local_target = dict(target, type="local")
        adapt = LocalVideoAdapter(local_target)
        return "local", adapt, "", local_target
    return "", None, "", target


def normalize_existing_videos(cfg, work_ids=None, targets=None, dry_run=False, log=None):
    """扫描配置的标准视频存储目录，规范化存量视频/strm/nfo 并清理重复。"""
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    if work_ids:
        works = []
        for wid in work_ids:
            w = library.get(meta_dir, str(wid)) or library.catalog_entry(str(wid))
            if w:
                works.append(w)
    else:
        try:
            works, _scanning = library.merged(meta_dir)
        except Exception:
            works = []
    by_folder = {}
    for w in works or []:
        if not isinstance(w, dict):
            continue
        cat = layout._category(w)
        folder = (layout.movie_folder_name(w) if cat == "电影"
                  else layout.series_folder_name(w))
        by_folder[(cat, folder)] = w
    raw_targets = []
    if targets is not None:
        raw_targets = list(targets)
    else:
        for key in ("video_target", "video_fallback_target"):
            raw = cfg.get(key)
            if isinstance(raw, dict) and raw:
                raw_targets.append(raw)
    summary = {"renamed": [], "deleted": [], "strm_updated": 0,
               "strm_renamed": [], "meta_renamed": [], "meta_hidden": [], "errors": []}
    for raw_target in raw_targets:
        try:
            target = video_store.resolve_target(cfg, raw_target)
        except Exception:
            target = raw_target
        typ, adapter, root_id, norm_target = _make_adapter(cfg, target)
        if not adapter:
            continue
        wants = {str(x.get("id") or ""): x for x in (works or []) if isinstance(x, dict)}
        # 发现该目标中存在的标准作品目录
        try:
            root_entries = adapter.entries(root_id)
        except Exception as exc:
            summary["errors"].append(f"list target root: {str(exc)[:100]}")
            continue
        for cat in layout.CATS:
            cat_ent = next((e for e in root_entries if e.get("dir") and e.get("name") == cat), None)
            if not cat_ent:
                continue
            try:
                work_dirs = adapter.entries(cat_ent["id"])
            except Exception as exc:
                summary["errors"].append(f"list {cat}: {str(exc)[:100]}")
                continue
            for ent in work_dirs:
                if not ent.get("dir"):
                    continue
                w = by_folder.get((cat, str(ent.get("name") or "")))
                if not w:
                    continue
                if work_ids and str(w.get("id") or "") not in {str(x) for x in work_ids}:
                    continue
                res = normalize_work_target(cfg, w, norm_target, adapter, root_id,
                                            dry_run=dry_run, log=log)
                for k in ("renamed", "deleted", "strm_renamed", "meta_renamed",
                          "meta_hidden", "errors"):
                    summary[k].extend(res[k])
                summary["strm_updated"] += res["strm_updated"]
    if not dry_run:
        try:
            library.invalidate()
        except Exception:
            pass
        try:
            video_manager.VideoManager(cfg).clear_cloud_list_cache()
        except Exception:
            pass
        if (summary["strm_updated"] or summary["strm_renamed"]
                or summary["meta_renamed"] or summary["meta_hidden"]):
            try:
                ML.request_view_reload(wait=False)
            except Exception:
                pass
    return summary


