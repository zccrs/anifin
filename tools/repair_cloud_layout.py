#!/usr/bin/env python3
"""审计并整改网盘已下载视频的目录布局与标准命名（默认只读 dry-run）。

标准布局：
  动漫|电视剧|电影/<作品名 (年份)>/Season NN/SxxEyy - 字幕组 - 分辨率 - 位深.ext
  （作品目录名与元数据目录 basename 一致，不带旧 {tmdb-ID} 后缀；旧目录可识别）
  单版本可 SxxEyy.ext；同集多版本不覆盖；空目录和 0 字节文件删除。

范围：只处理下载历史中 status=done 的作品；只改对应作品目录内的文件/空目录。
安全：默认 dry-run；--apply 时先写备份，删除前回读确认空目录/0 字节，
改名/删除后逐一回读校验。不删除有内容的文件，不触碰无关目录。

凭据：115 走已安装 skill 的 `lib.get_client()`（默认 ~/.115-cookies），
cookie 只在内存中使用，不写入报告/备份。
运行（115 需要 skill 的 venv Python）：
  /home/abc/.hermes/skills/115-netdisk/.venv/bin/python tools/repair_cloud_layout.py \
      --downloads-json /tmp/downloads.json --works-json /tmp/works.json \
      --report /tmp/report.json [--apply]
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
import videolayout as VL  # noqa: E402

DEFAULT_SKILL_DIR = "/home/abc/.hermes/skills/115-netdisk"
VIDEO_EXTS = tuple(VL.VIDEO_EXTS)
RESOLUTIONS = ("2160p", "1080p", "720p", "480p")
BIT_DEPTHS = ("10bit", "8bit")
QUALITY_WORDS = ("1080p", "2160p", "720p", "480p", "4k", "10bit", "8bit", "10-bit",
                 "hevc", "avc", "x265", "x264", "aac", "webrip", "web-dl", "nf", "mkv", "mp4")
CATS = tuple(VL.CATS)


class AdapterError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Naming rules / pure helpers
# ---------------------------------------------------------------------------
def ext_of(name):
    low = str(name or "").lower()
    return next((e for e in VIDEO_EXTS if low.endswith(e)), "")


def is_video_name(name):
    return bool(ext_of(name))


def episode_of(name):
    m = re.search(r"S(\d{1,2})E(\d{1,4})", str(name or ""), re.I)
    return (int(m.group(1)), int(m.group(2))) if m else None


def classify_video_name(name):
    """Return classification of a video name against the standard."""
    s = str(name or "")
    ext = ext_of(s)
    if not ext:
        return {"standard": False, "reason": "非视频扩展名", "ep": episode_of(s)}
    stem = s[: -len(ext)]
    ep = episode_of(stem)
    if re.match(r"(?i)^S\d{2}E\d{2,3}$", stem):
        return {"standard": True, "kind": "single", "ep": ep}
    m = re.match(r"(?i)^S(\d{2})E(\d{2,3}) - (.+)$", stem)
    if not m:
        return {"standard": False, "reason": "缺少标准 SxxEyy 前缀或有多余前后缀", "ep": ep}
    suffix = m.group(3).strip()
    parts = [p.strip() for p in suffix.rsplit(" - ", 2)]
    group = res = bit = ""
    if len(parts) == 3 and parts[2].lower() in BIT_DEPTHS and parts[1].lower() in RESOLUTIONS:
        group, res, bit = parts[0], parts[1].lower(), parts[2].lower()
    elif len(parts) == 2 and parts[1].lower() in RESOLUTIONS:
        group, res = parts[0], parts[1].lower()
    else:
        return {"standard": False, "ep": ep,
                "reason": "多版本后缀应为「字幕组 - 分辨率 - 位深」，实际为「%s」" % suffix}
    if not group or any(w in group.lower() for w in QUALITY_WORDS):
        return {"standard": False, "ep": ep,
                "reason": "字幕组为空或包含画质词：「%s」" % suffix}
    return {"standard": True, "kind": "multi", "ep": ep, "group": group,
            "resolution": res, "bit": bit, "suffix": "%s - %s%s" % (group, res, (" - " + bit) if bit else "")}


def _parse_release_tags(text):
    """Extract (group, resolution, bit) conservatively from a release title fragment."""
    s = str(text or "")
    low = s.lower()
    res = ""
    for tag, words in (("2160p", ("2160p", "4k")), ("1080p", ("1080p",)), ("720p", ("720p",)),
                       ("480p", ("480p",))):
        if any(w in low for w in words):
            res = tag
            break
    bit = ""
    if re.search(r"10[- ]?bit", low):
        bit = "10bit"
    elif re.search(r"8[- ]?bit", low):
        bit = "8bit"
    group = ""
    for m in re.finditer(r"[\[【]([^\]】]{1,32})[\]】]", s):
        g = m.group(1).strip()
        if g and not any(w in g.lower() for w in QUALITY_WORDS) and not re.fullmatch(r"[\d\s]+", g):
            group = g
            break
    if not group:
        # strip bracketed noise and known release/quality tokens, keep first meaningful token
        cleaned = re.sub(r"[\[【][^\]】]*[\]】]", " ", s)
        cleaned = re.sub(r"(?i)\b(webrip|web[- ]dl|bluray|bdrip|hevc|avc|x265|x264|aac|flac|opus|"
                         r"10[- ]?bit|8[- ]?bit|2160p|1080p|720p|480p|4k|dual|multi|chs|cht)\b",
                         " ", cleaned)
        cleaned = re.sub(r"[._]+", " ", cleaned)
        for tok in re.split(r"\s+", cleaned):
            tok = tok.strip(" -–—[]()【】")
            if len(tok) >= 2 and not re.fullmatch(r"[\d\s]+", tok):
                group = tok[:24]
                break
    return group, res, bit


def _tag_name(ep, ext, group, res, bit):
    if group and res:
        parts = [group, res] + ([bit] if bit else [])
        return "S%02dE%02d - %s%s" % (ep[0], ep[1], " - ".join(parts), ext)
    return None


def suggest_standard_name(name, siblings=()):
    """Conservative suggestion for nonstandard video names; None when uncertain.

    `siblings` are other video names in the same directory, used only for the
    `SxxEyy(N).ext` duplicate-suffix case (borrow the sibling episode version tag).
    """
    s = str(name or "")
    ext = ext_of(s)
    if not ext or classify_video_name(s).get("standard"):
        return None
    stem = s[: -len(ext)]
    ep = episode_of(stem)
    if not ep:
        return None
    # 1) Already has SxxEyy prefix: nonstandard suffix or duplicate "(1)" suffix.
    m = re.match(r"(?i)^S(\d{2})E(\d{2,3})(.*)$", stem)
    if m:
        ep = (int(m.group(1)), int(m.group(2)))
        rest = m.group(3).strip()
        if re.fullmatch(r"\(\d+\)", rest):
            # 115 duplicate suffix, e.g. S02E03(1).mkv: borrow the version tag used
            # by sibling episodes of the same season when it is unique.
            tags = set()
            for sib in siblings:
                if sib == s:
                    continue
                se = episode_of(sib)
                if not se or se == ep:
                    continue
                sib_ext = ext_of(sib)
                sib_stem = sib[: -len(sib_ext)] if sib_ext else sib
                sm = re.match(r"(?i)^S\d{2}E\d{2,3} - (.+)$", sib_stem)
                if sm:
                    g, r, b = _parse_release_tags(sm.group(1))
                    if g and r:
                        tags.add("%s - %s%s" % (g, r, (" - " + b) if b else ""))
            if len(tags) == 1:
                tag = tags.pop()
                return "S%02dE%02d - %s%s" % (ep[0], ep[1], tag, ext)
            return None
        if rest.startswith("-"):
            group, res, bit = _parse_release_tags(rest[1:].strip())
            return _tag_name(ep, ext, group, res, bit)
        return None
    # 2) Work-title prefixed: "<title> - SxxEyy [- release tags].ext"
    m = re.match(r"(?i)^.+?\s+-\s+S(\d{2})E(\d{2,3})(?:\s+-\s+(.+))?$", stem)
    if m:
        ep = (int(m.group(1)), int(m.group(2)))
        rest = (m.group(3) or "").strip()
        if not rest:
            return "S%02dE%02d%s" % (ep[0], ep[1], ext)
        group, res, bit = _parse_release_tags(rest)
        tagged = _tag_name(ep, ext, group, res, bit)
        if tagged:
            return tagged
        # No group token (e.g. "[1080p]"): only collapse to single name when this
        # episode has no other version in the same directory.
        same_ep = [x for x in siblings if x != s and episode_of(x) == ep]
        if not same_ep:
            return "S%02dE%02d%s" % (ep[0], ep[1], ext)
    return None


def canonical_folder(work):
    return VL.series_folder_name(work or {})


def _norm_text(text):
    s = str(text or "").casefold()
    s = re.sub(r"\{?tmdb[- ]?\d+\}?", "", s)
    s = re.sub(r"[\s()（）\[\]【】{}_.\-–—·•:：]+", "", s)
    return s


def _strip_season_words(text):
    return re.sub(r"(第[一二三四五六七八九十0-9]+季|season\s*\d+)", "", str(text or ""), flags=re.I)


def folder_match_kind(folder_name, work):
    canonical = canonical_folder(work)
    if folder_name == canonical:
        return "exact"
    base = canonical
    tmdb = str((work or {}).get("tmdb") or "")
    if tmdb:
        base = canonical.replace(" {tmdb-%s}" % tmdb, "")
    if folder_name == base:
        return "near"
    a, b = _norm_text(folder_name), _norm_text(base)
    if a == b:
        return "near"
    # 允许「<作品名> 第二季 (年份)」这类旧目录名匹配同一作品
    if _norm_text(_strip_season_words(folder_name)) == _norm_text(_strip_season_words(base)):
        return "near"
    return None


def is_work_folder(folder_name, work):
    return folder_match_kind(folder_name, work) is not None


def season_number(name):
    m = re.match(r"(?i)^Season\s+(\d+)$", str(name or ""))
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------
class Skill115Adapter:
    """115 adapter via installed 115-netdisk skill (lib.get_client + fs_files_aps)."""

    provider = "115"

    def __init__(self, skill_dir=DEFAULT_SKILL_DIR, delay=0.7, retries=5):
        scripts = Path(skill_dir).expanduser() / "scripts"
        if not scripts.is_dir():
            raise AdapterError("找不到 115 skill scripts 目录: %s" % scripts)
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        try:
            import lib as skill_lib
        except Exception as exc:  # noqa: BLE001
            raise AdapterError("导入 115 skill lib 失败: %s" % str(exc)[:120]) from exc
        try:
            self._client = skill_lib.get_client()
        except SystemExit as exc:  # skill lib calls sys.exit on missing cookie
            raise AdapterError("115 skill 登录不可用（cookie 缺失或过期）") from exc
        self._delay = delay
        self._retries = retries

    def _call(self, fn):
        last = None
        for i in range(self._retries):
            try:
                r = fn()
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(2 + i * 2)
                continue
            if isinstance(r, dict) and not r.get("state") and (
                    r.get("code") in (770004, 990001, 990002) or
                    "访问上限" in str(r.get("message") or "") or
                    "稍后" in str(r.get("message") or "")):
                last = AdapterError("115 频率限制: %s" % str(r.get("message") or r)[:120])
                time.sleep(4 + i * 3)
                continue
            time.sleep(self._delay)
            return r
        if isinstance(last, Exception):
            raise AdapterError("115 API 失败: %s" % str(last)[:140])
        raise AdapterError("115 API 失败")

    def list(self, parent):
        out, offset, limit = [], 0, 100
        while True:
            r = self._call(lambda: self._client.fs_files_aps(
                {"cid": int(parent), "limit": limit, "offset": offset}))
            if not isinstance(r, dict) or not r.get("state"):
                raise AdapterError("115 列目录失败: %s" % str(r)[:160])
            data = r.get("data") or []
            for x in data:
                has_fid = "fid" in x
                out.append({
                    "id": str(x.get("fid") if has_fid else x.get("cid")),
                    "name": str(x.get("n") or ""),
                    "dir": not has_fid,
                    "size": int(x.get("s") or 0),
                    "pc": str(x.get("pc") or ""),
                })
            total = int(r.get("count") or 0)
            if len(data) < limit or (total and len(out) >= total) or len(out) >= 10000:
                break
            offset += len(data)
        return out

    def rename(self, item_id, new_name):
        r = self._call(lambda: self._client.fs_rename((str(item_id), str(new_name))))
        if not isinstance(r, dict) or r.get("state") is False:
            raise AdapterError("115 重命名失败: %s" % str(r)[:160])
        return r

    def delete(self, item_id):
        r = self._call(lambda: self._client.fs_delete([str(item_id)]))
        if not isinstance(r, dict) or r.get("state") is False:
            raise AdapterError("115 删除失败: %s" % str(r)[:160])
        return r


class AppHttp:
    def __init__(self, base_url, timeout=30, retries=3):
        self.base = str(base_url or "").rstrip("/")
        self.timeout = timeout
        self.retries = retries

    def get_json(self, path):
        last = None
        for i in range(self.retries):
            try:
                with urllib.request.urlopen(self.base + path, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(1 + i * 2)
        raise AdapterError("请求应用接口失败 %s: %s" % (path.split("?")[0], str(last)[:100]))


class QuarkReadOnlyAdapter:
    """Quark audit via app mount tree endpoint (read-only; no writes)."""

    provider = "quark"

    def __init__(self, http, mount_id, delay=0.35):
        self.http = http
        self.mount_id = str(mount_id)
        self.delay = delay

    def list(self, parent):
        q = urllib.parse.urlencode({"id": self.mount_id, "path": str(parent or "")})
        d = self.http.get_json("/api/mount/tree?" + q)
        if not isinstance(d, dict) or not d.get("ok"):
            raise AdapterError("夸克列目录失败: %s" % str((d or {}).get("error") if isinstance(d, dict) else d)[:140])
        time.sleep(self.delay)
        return [{"id": str(x.get("id") or ""), "name": str(x.get("name") or ""),
                 "dir": bool(x.get("dir")), "size": int(x.get("size") or 0), "pc": ""}
                for x in (d.get("items") or [])]

    def rename(self, item_id, new_name):
        raise AdapterError("夸克只读核验，未执行写入")

    def delete(self, item_id):
        raise AdapterError("夸克只读核验，未执行写入")


class ListingCache:
    def __init__(self, adapter):
        self.adapter = adapter
        self._cache = {}

    def list(self, parent):
        key = str(parent)
        if key not in self._cache:
            self._cache[key] = self.adapter.list(parent)
        return [dict(x) for x in self._cache[key]]

    def invalidate(self, parent=None):
        if parent is None:
            self._cache.clear()
        else:
            self._cache.pop(str(parent), None)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------
def find_roots(state_cfg):
    """Resolve provider video roots from state/config."""
    roots = {}
    for key in ("video_target", "video_fallback_target"):
        t = (state_cfg or {}).get(key)
        if not isinstance(t, dict):
            continue
        typ = str(t.get("type") or "").lower()
        if typ in ("115", "quark") and t.get("cid") and typ not in roots:
            roots[typ] = {"cid": str(t["cid"]), "mount_id": str(t.get("mount_id") or ""),
                          "virtual": t.get("virtual") or ""}
    return roots


def audit_work_folder(adapter, root_cid, library_name, work):
    """Read-only inspect one work across matching folders in a provider root."""
    canonical = canonical_folder(work)
    res = {"provider": getattr(adapter, "provider", ""), "work_id": work.get("id"),
           "title": work.get("title"), "canonical_folder": canonical,
           "library": library_name, "folders": [], "issues": [], "actual_episodes": []}
    root_items = adapter.list(root_cid)
    lib_entry = next((x for x in root_items if x["dir"] and x["name"] == library_name), None)
    if not lib_entry:
        res["issues"].append({"kind": "library_missing", "library": library_name,
                              "detail": "视频根目录下找不到分类目录 %s" % library_name})
        return res
    lib_items = adapter.list(lib_entry["id"])
    matched = [x for x in lib_items if x["dir"] and folder_match_kind(x["name"], work)]
    res["matched"] = bool(matched)
    if not matched:
        res["issues"].append({"kind": "work_folder_missing",
                              "detail": "分类目录下找不到作品目录 %s" % canonical})
        return res

    def walk_dir(folder_id, folder_name, rel, folder_rec, depth=0):
        """Inspect directory tree bottom-up; collect empty dirs and video files."""
        items = adapter.list(folder_id)
        entries = []
        for it in items:
            child_rel = rel + "/" + it["name"] if rel else it["name"]
            rec = {"id": it["id"], "name": it["name"], "dir": it["dir"],
                   "size": it["size"], "rel": child_rel}
            entries.append(rec)
            if it["dir"]:
                sub_entries, sub_empty = walk_dir(it["id"], it["name"], child_rel, folder_rec, depth + 1)
                rec["empty"] = len(sub_entries) == 0
                rec["children_count"] = len(sub_entries)
                if rec["empty"]:
                    folder_rec["empty_dirs"].append(dict(rec, parent_id=folder_id))
                if depth == 0:
                    # work folder direct children are season/other dirs
                    pass
            elif it["size"] == 0:
                folder_rec["zero_files"].append(dict(rec, parent_id=folder_id))
        return entries, None

    for m in matched:
        kind = folder_match_kind(m["name"], work)
        frec = {"name": m["name"], "id": m["id"], "match": kind,
                "canonical": m["name"] == canonical, "seasons": [],
                "video_files": [], "empty_dirs": [], "zero_files": [],
                "nonstandard_files": [], "other_files": [], "unexpected_dirs": []}
        res["folders"].append(frec)
        if kind != "exact":
            res["issues"].append({"kind": "nonstandard_work_dir", "folder": m["name"],
                                  "expected": canonical, "id": m["id"],
                                  "detail": "作品目录名为「%s」，标准应为「%s」" % (m["name"], canonical)})
        # Recursively list tree and gather files, empty dirs, zero-byte files.
        # A directory counts as "emptied" when everything under it is either an
        # emptied directory or a 0-byte file (both planned for deletion).
        def collect(parent_id, path_parts, depth=0):
            kids = adapter.list(parent_id)
            out = []
            kept = 0
            for it in kids:
                out.append(it)
                if it["dir"]:
                    sub, sub_kept = collect(it["id"], path_parts + [it["name"]], depth + 1)
                    it["parent_id"] = parent_id
                    it["kept_children"] = sub_kept
                    if sub_kept == 0:
                        frec["empty_dirs"].append({"id": it["id"], "name": it["name"],
                                                   "parent_id": parent_id,
                                                   "path": "/".join(path_parts + [it["name"]])})
                    else:
                        kept += 1
                else:
                    it["parent_id"] = parent_id
                    ext = ext_of(it["name"])
                    if it["size"] == 0:
                        frec["zero_files"].append({"id": it["id"], "name": it["name"],
                                                   "parent_id": parent_id,
                                                   "path": "/".join(path_parts + [it["name"]])})
                    else:
                        kept += 1
                    if ext:
                        ep = episode_of(it["name"])
                        info = classify_video_name(it["name"])
                        frec["video_files"].append({
                            "id": it["id"], "name": it["name"], "size": it["size"],
                            "path": "/".join(path_parts + [it["name"]]),
                            "parent_id": parent_id, "ep": list(ep) if ep else None,
                            "standard": bool(info.get("standard")), "kind": info.get("kind"),
                            "reason": info.get("reason", "")})
                        if ep:
                            res["actual_episodes"].append(list(ep))
                        if not info.get("standard"):
                            frec["nonstandard_files"].append(it["name"])
                    else:
                        frec["other_files"].append(it["name"])
            return out, kept
        collect(m["id"], [], 0)
        frec["child_count"] = len(adapter.list(m["id"]))
        # Per-folder issues
        for d in frec["empty_dirs"]:
            res["issues"].append({"kind": "empty_dir", "folder": m["name"], "path": d["path"],
                                  "id": d["id"], "detail": "空目录"})
        for z in frec["zero_files"]:
            res["issues"].append({"kind": "zero_bytes", "folder": m["name"], "path": z["path"],
                                  "id": z["id"], "detail": "0 字节文件"})
        for vf in frec["video_files"]:
            if not vf["standard"]:
                res["issues"].append({"kind": "nonstandard_name", "folder": m["name"],
                                      "path": vf["path"], "id": vf["id"],
                                      "reason": vf["reason"], "detail": "视频文件名不符合标准命名"})
        # Season structure summary
        top_children = adapter.list(m["id"])
        for ch in top_children:
            if ch["dir"]:
                sn = season_number(ch["name"])
                if sn is None and ch["name"] != "Specials":
                    frec["unexpected_dirs"].append(ch["name"])
                    res["issues"].append({"kind": "unexpected_dir", "folder": m["name"],
                                          "dir": ch["name"], "id": ch["id"],
                                          "detail": "作品目录下存在非 Season 目录"})
        # Group by season dir name
        for ch in top_children:
            if ch["dir"] and season_number(ch["name"]) is not None:
                frec["seasons"].append({"name": ch["name"], "season": season_number(ch["name"]),
                                        "id": ch["id"]})
    res["actual_episodes"] = sorted({tuple(x) for x in res["actual_episodes"]})
    res["actual_episodes"] = [list(x) for x in res["actual_episodes"]]
    return res


def audit_history(history_done, works, adapters, roots):
    """Audit all works present in done history for each available provider."""
    by_work = {}
    for rec in history_done:
        wid = str(rec.get("work") or "")
        if wid:
            by_work.setdefault(wid, []).append(rec)
    out = []
    for wid, recs in by_work.items():
        work = works.get(wid)
        if not work:
            out.append({"work_id": wid, "title": None, "error": "作品元数据缺失",
                        "expected_episodes": sorted({(int(r.get("season") or 1), int(r.get("ep") or 0))
                                                     for r in recs if str(r.get("ep") or "").isdigit()}),
                        "providers": {}})
            continue
        library = str(work.get("library") or (str(work.get("path") or "").split("/")[0] or "动漫"))
        if library not in CATS:
            library = "动漫" if "动漫" in library or "番" in library else (
                "电视剧" if "剧" in library else "电影")
        expected = sorted({(int(r.get("season") or 1), int(r.get("ep") or 0))
                           for r in recs if str(r.get("ep") or "").isdigit()})
        wres = {"work_id": wid, "title": work.get("title"), "year": work.get("year"),
                "tmdb": work.get("tmdb"), "library": library,
                "canonical_folder": canonical_folder(work),
                "done_records": len(recs), "expected_episodes": [list(x) for x in expected],
                "providers": {}}
        for provider, adapter in adapters.items():
            root = roots.get(provider)
            if not root:
                wres["providers"][provider] = {"error": "未配置该网盘视频根目录"}
                continue
            try:
                pr = audit_work_folder(adapter, root["cid"], library, work)
            except Exception as exc:  # noqa: BLE001
                pr = {"error": str(exc)[:180], "issues": []}
            if pr.get("actual_episodes") is not None and expected:
                actual = {tuple(x) for x in pr.get("actual_episodes") or []}
                pr["missing_episodes"] = [list(x) for x in sorted(set(expected) - actual)]
            wres["providers"][provider] = pr
        out.append(wres)
    return out


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
def build_plan(audit_works, provider="115"):
    actions, skipped = [], []
    for w in audit_works:
        pr = (w.get("providers") or {}).get(provider)
        if not pr or pr.get("error"):
            continue
        wid = w["work_id"]
        canonical = w["canonical_folder"]
        for folder in pr.get("folders") or []:
            fid = folder["id"]
            # 1) canonical work dir rename (noncanonical folder -> canonical)
            if not folder["canonical"]:
                # Only rename when the canonical name is not already used by another
                # matched folder in the same library (handled by caller collision check).
                actions.append({"provider": provider, "work_id": wid, "kind": "rename_work_dir",
                                "id": fid, "parent_id": None,
                                "from": folder["name"], "to": canonical,
                                "path": folder["name"]})
            # 2) file renames
            video_names = [v["name"] for v in folder["video_files"]]
            for vf in folder["video_files"]:
                if vf["standard"]:
                    continue
                suggestion = suggest_standard_name(vf["name"], video_names)
                if not suggestion:
                    skipped.append({"provider": provider, "work_id": wid, "kind": "rename_file",
                                    "id": vf["id"], "name": vf["name"], "path": folder["name"] + "/" + vf["path"],
                                    "reason": "无法从现有信息可靠推断标准名"})
                    continue
                if suggestion == vf["name"]:
                    continue
                actions.append({"provider": provider, "work_id": wid, "kind": "rename_file",
                                "id": vf["id"], "parent_id": vf["parent_id"],
                                "from": vf["name"], "to": suggestion,
                                "path": folder["name"] + "/" + vf["path"]})
            # 3) zero-byte file deletions
            for z in folder["zero_files"]:
                actions.append({"provider": provider, "work_id": wid, "kind": "delete_zero_file",
                                "id": z["id"], "parent_id": z["parent_id"],
                                "name": z["name"], "path": folder["name"] + "/" + z["path"]})
            # 4) empty dir deletions (bottom-up order by path depth desc)
            empties = sorted(folder["empty_dirs"], key=lambda x: x["path"].count("/"), reverse=True)
            for d in empties:
                actions.append({"provider": provider, "work_id": wid, "kind": "delete_empty_dir",
                                "id": d["id"], "parent_id": d["parent_id"],
                                "name": d["name"], "path": folder["name"] + "/" + d["path"]})
            # If a noncanonical duplicate work folder has no content left (or is
            # already empty), plan to remove it after deleting its empty children.
            if not folder["canonical"]:
                kept_files = [f for f in folder["video_files"] if f["size"] > 0] + \
                             [f for f in folder["other_files"] if f]
                if not kept_files and (folder["empty_dirs"] or folder.get("child_count", 0) == 0):
                    actions.append({"provider": provider, "work_id": wid,
                                    "kind": "delete_empty_work_dir", "id": fid,
                                    "parent_id": None, "name": folder["name"],
                                    "path": folder["name"]})
    # collision validation for renames
    valid = []
    for a in actions:
        if a["kind"] in ("rename_file", "rename_work_dir"):
            valid.append(a)
        else:
            valid.append(a)
    return valid, skipped


def apply_actions(adapter, actions, works_by_id, backup_dir):
    """Execute planned actions with pre/post readback; returns result dict."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(os.path.expanduser(backup_dir or "~/.cache/chaseanime-repair"))
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / ("repair-cloud-layout-%s-before.json" % ts)

    # minimal backup of planned actions (no secrets)
    backup = {"schema": 1, "kind": "before_apply",
              "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "provider": getattr(adapter, "provider", ""), "planned_actions": actions}
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    applied, failed, skipped = [], [], []
    # Order: rename work dirs/seasons, rename files, delete zero files, delete empty dirs deepest-first.
    order = {"rename_work_dir": 0, "rename_season_dir": 0, "rename_file": 1,
             "delete_zero_file": 2, "delete_empty_dir": 3, "delete_empty_work_dir": 4}
    pending_work_roots = {}
    for a in sorted(actions, key=lambda x: (order.get(x["kind"], 9),
                                            -str(x.get("path") or "").count("/"))):
        kind = a["kind"]
        try:
            if kind == "rename_work_dir":
                # find library parent by re-listing? we stored parent via report; resolve from id
                parent_id = a.get("parent_id")
                if not parent_id:
                    # locate parent by scanning library root via adapter caller-provided pending map
                    parent_id = pending_work_roots.get("library_" + str(a["work_id"]))
                cur_items = adapter.list(parent_id)
                cur = next((x for x in cur_items if x["id"] == a["id"]), None)
                if not cur:
                    skipped.append(dict(a, reason="目录已不存在（幂等跳过）"))
                    continue
                if any(x["name"] == a["to"] for x in cur_items if x["id"] != a["id"]):
                    skipped.append(dict(a, reason="目标名称已存在，跳过以避免覆盖"))
                    continue
                adapter.rename(a["id"], a["to"])
                after = adapter.list(parent_id)
                ok = any(x["id"] == a["id"] and x["name"] == a["to"] and x["dir"] for x in after)
                if not ok:
                    failed.append(dict(a, reason="改名后回读未找到目标名称"))
                else:
                    applied.append(dict(a, verified=True, readback="renamed"))
            elif kind == "rename_file":
                parent_id = a["parent_id"]
                cur_items = adapter.list(parent_id)
                cur = next((x for x in cur_items if x["id"] == a["id"]), None)
                if not cur:
                    skipped.append(dict(a, reason="文件已不存在（幂等跳过）"))
                    continue
                if cur["dir"]:
                    skipped.append(dict(a, reason="目标已是目录，拒绝改名"))
                    continue
                if any(x["name"] == a["to"] for x in cur_items if x["id"] != a["id"]):
                    # Paired same-episode double-version case: a bare SxxEyy.ext already
                    # exists for a known version (e.g. "Sakurato 1080p"), while `from`
                    # is the legacy untagged copy. Move the known one to the standard
                    # multi-version name first, then give the bare name to `from`, so
                    # both versions keep standard, non-colliding names.
                    existing = next((x for x in cur_items if x["name"] == a["to"]
                                     and x["id"] != a["id"] and not x["dir"]), None)
                    moved = False
                    aside = ""
                    if existing:
                        ep = episode_of(a["from"])
                        ext_from = ext_of(a["from"])
                        ext_to = ext_of(existing["name"])
                        to_stem = a["to"][: -len(ext_from)] if ext_from else a["to"]
                        ex_stem = existing["name"][: -len(ext_to)] if ext_to else existing["name"]
                        if (ep and episode_of(existing["name"]) == ep and
                                re.match(r"(?i)^S\d{2}E\d{2,3}$", to_stem) and
                                re.match(r"(?i)^S\d{2}E\d{2,3}$", ex_stem)):
                            tags = set()
                            for x in cur_items:
                                if x["dir"] or ext_of(x["name"]) == "":
                                    continue
                                e = ext_of(x["name"])
                                stem = x["name"][: -len(e)]
                                m = re.match(r"(?i)^S\d{2}E\d{2,3} - (.+)$", stem)
                                if m:
                                    g, r, b = _parse_release_tags(m.group(1))
                                    if g and r:
                                        tags.add("%s - %s%s" % (g, r, (" - " + b) if b else ""))
                            if len(tags) == 1:
                                tag = tags.pop()
                                aside = "S%02dE%02d - %s%s" % (ep[0], ep[1], tag, ext_to)
                                if not any(x["name"] == aside for x in cur_items):
                                    adapter.rename(existing["id"], aside)
                                    after_aside = adapter.list(parent_id)
                                    aside_ok = any(x["id"] == existing["id"] and x["name"] == aside
                                                   and not x["dir"] for x in after_aside)
                                    if aside_ok:
                                        cur_items = after_aside
                                        moved = True
                                    else:
                                        failed.append(dict(a, reason="配对改名后回读失败"))
                                        continue
                    if not moved:
                        skipped.append(dict(a, reason="同目录已存在目标文件名，跳过以避免覆盖"))
                        continue
                adapter.rename(a["id"], a["to"])
                after = adapter.list(parent_id)
                ok = any(x["id"] == a["id"] and x["name"] == a["to"] and not x["dir"] for x in after)
                if not ok:
                    failed.append(dict(a, reason="改名后回读未找到目标文件名"))
                else:
                    rec = dict(a, verified=True, readback="renamed")
                    if moved:
                        rec["paired_rename"] = {"id": existing["id"],
                                                "from": existing["name"], "to": aside}
                    applied.append(rec)
            elif kind == "delete_zero_file":
                parent_id = a["parent_id"]
                cur_items = adapter.list(parent_id)
                cur = next((x for x in cur_items if x["id"] == a["id"]), None)
                if not cur:
                    skipped.append(dict(a, reason="文件已不存在（幂等跳过）"))
                    continue
                if cur["dir"] or cur["size"] != 0:
                    skipped.append(dict(a, reason="回读不是 0 字节文件，拒绝删除"))
                    continue
                adapter.delete(a["id"])
                after = adapter.list(parent_id)
                if any(x["id"] == a["id"] for x in after):
                    failed.append(dict(a, reason="删除后回读仍存在"))
                else:
                    applied.append(dict(a, verified=True, readback="id_absent"))
            elif kind in ("delete_empty_dir", "delete_empty_work_dir"):
                parent_id = a.get("parent_id")
                # For work dir parent (library dir) recover via work root stored later.
                if kind == "delete_empty_work_dir" and not parent_id:
                    parent_id = pending_work_roots.get("library_" + str(a["work_id"]))
                cur_items = adapter.list(parent_id)
                cur = next((x for x in cur_items if x["id"] == a["id"]), None)
                if not cur:
                    skipped.append(dict(a, reason="目录已不存在（幂等跳过）"))
                    continue
                if not cur["dir"]:
                    skipped.append(dict(a, reason="回读目标不是目录，拒绝删除"))
                    continue
                kids = adapter.list(a["id"])
                if kids:
                    skipped.append(dict(a, reason="回读目录非空（%d 项），拒绝删除" % len(kids)))
                    continue
                adapter.delete(a["id"])
                after = adapter.list(parent_id)
                if any(x["id"] == a["id"] for x in after):
                    failed.append(dict(a, reason="删除后回读仍存在"))
                else:
                    applied.append(dict(a, verified=True, readback="id_absent"))
            else:
                skipped.append(dict(a, reason="未知动作类型"))
        except Exception as exc:  # noqa: BLE001
            failed.append(dict(a, reason=str(exc)[:200]))
    return {"applied": applied, "failed": failed, "skipped": skipped,
            "verified": not failed, "backup": str(backup_path)}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(description="审计/整改网盘已下载视频的标准目录布局与命名（默认只读）")
    p.add_argument("--app-url", default="", help="应用地址，用于只读获取下载历史/作品/夸克目录")
    p.add_argument("--downloads-json", default="", help="预存 /api/downloads 响应")
    p.add_argument("--works-json", default="", help="预存作品元数据 JSON（{id: work}）")
    p.add_argument("--state-json", default="", help="预存 /api/state 响应")
    p.add_argument("--skill-dir", default=DEFAULT_SKILL_DIR, help="115-netdisk skill 目录")
    p.add_argument("--report", default="", help="输出 JSON 报告路径")
    p.add_argument("--backup-dir", default="", help="apply 前备份目录")
    p.add_argument("--apply", action="store_true", help="执行安全整改（默认 dry-run）")
    p.add_argument("--no-quark", action="store_true", help="跳过夸克只读核验")
    p.add_argument("--delay", type=float, default=0.7, help="115 API 调用间隔秒")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    http = AppHttp(args.app_url) if args.app_url else None

    downloads = json.load(open(args.downloads_json, encoding="utf-8")) if args.downloads_json else (
        http.get_json("/api/downloads") if http else None)
    if downloads is None:
        raise SystemExit("需要 --downloads-json 或 --app-url")
    history = downloads.get("history") if isinstance(downloads, dict) else downloads
    history = [x for x in (history or []) if isinstance(x, dict)]
    done = [x for x in history if str(x.get("status") or "") == "done"]

    works = {}
    if args.works_json:
        wj = json.load(open(args.works_json, encoding="utf-8"))
        if isinstance(wj, list):
            works = {str(w.get("id")): w for w in wj if isinstance(w, dict)}
        else:
            works = {str(k): (v.get("work") if isinstance(v, dict) and "work" in v else v)
                     for k, v in wj.items()}
    elif http:
        ids = []
        for r in done:
            wid = str(r.get("work") or "")
            if wid and wid not in ids:
                ids.append(wid)
        for wid in ids:
            d = http.get_json("/api/work?" + urllib.parse.urlencode({"id": wid}))
            if isinstance(d, dict) and d.get("work"):
                works[wid] = d["work"]

    state_cfg = {}
    if args.state_json:
        st = json.load(open(args.state_json, encoding="utf-8"))
        state_cfg = st.get("config") if isinstance(st, dict) and "config" in st else (st or {})
    elif http:
        st = http.get_json("/api/state")
        state_cfg = (st or {}).get("config") or {}
    roots = find_roots(state_cfg)

    adapters = {}
    adapter_meta = {}
    warnings = []
    try:
        adapters["115"] = Skill115Adapter(args.skill_dir, delay=args.delay)
        adapter_meta["115"] = {"mode": "skill_direct_api", "present": True}
    except Exception as exc:  # noqa: BLE001
        adapter_meta["115"] = {"mode": "unavailable", "present": False, "error": str(exc)[:160]}
        warnings.append("115 适配器不可用: %s" % str(exc)[:160])

    if not args.no_quark and http and "quark" in roots:
        mid = roots["quark"].get("mount_id") or ""
        if mid:
            adapters["quark"] = QuarkReadOnlyAdapter(http, mid)
            adapter_meta["quark"] = {"mode": "app_readonly", "present": True, "writes": False}
        else:
            warnings.append("夸克挂载 id 缺失，跳过")
    elif args.no_quark:
        adapter_meta["quark"] = {"mode": "skipped", "present": False}

    audit_works = audit_history(done, works, adapters, roots)

    # Build 115 plan, filling parent ids for work dir renames via library id lookup.
    plan_actions, plan_skipped = build_plan(audit_works, "115") if "115" in adapters else ([], [])
    if plan_actions and "115" in adapters:
        a115 = adapters["115"]
        # Resolve library parent id per work so work-dir rename/delete can locate parent.
        for w in audit_works:
            lib = w.get("library")
            if not lib:
                continue
            root = roots.get("115") or {}
            if not root.get("cid"):
                continue
            try:
                lib_dir = next((x for x in a115.list(root["cid"]) if x["dir"] and x["name"] == lib), None)
            except Exception:  # noqa: BLE001
                lib_dir = None
            if not lib_dir:
                continue
            for a in plan_actions:
                if str(a.get("work_id")) != str(w["work_id"]):
                    continue
                if a["kind"] == "rename_work_dir" and not a.get("parent_id"):
                    a["parent_id"] = lib_dir["id"]
                if a["kind"] == "delete_empty_work_dir" and not a.get("parent_id"):
                    a["parent_id"] = lib_dir["id"]
        # Drop unsafe work-dir renames when target canonical exists alongside.
        filtered = []
        for a in plan_actions:
            if a["kind"] == "rename_work_dir":
                pr = next((w["providers"].get("115") for w in audit_works
                           if w["work_id"] == a["work_id"]), None) or {}
                names = [f["name"] for f in pr.get("folders") or []]
                if a["to"] in names:
                    plan_skipped.append(dict(a, reason="标准目录已存在，跳过重命名以避免冲突"))
                    continue
            filtered.append(a)
        plan_actions = filtered
        # Existing-name collision for file renames
        collisions = set()
        for a in plan_actions:
            if a["kind"] == "rename_file":
                collisions.add((a["parent_id"], a["to"]))
        final_actions = []
        for a in plan_actions:
            if a["kind"] == "rename_file" and \
                    sum(1 for x in plan_actions if x["kind"] == "rename_file"
                        and x["parent_id"] == a["parent_id"] and x["to"] == a["to"]) > 1:
                plan_skipped.append(dict(a, reason="多个文件建议同一目标名，跳过"))
                continue
            final_actions.append(a)
        plan_actions = final_actions

    report = {
        "schema": 2,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if args.apply else "dry-run",
        "providers": adapter_meta,
        "roots": roots,
        "history_total": len(history),
        "history_done": len(done),
        "works_audited": len(audit_works),
        "warnings": warnings,
        "plan": {"actions": plan_actions, "skipped": plan_skipped,
                 "counts": {k: sum(1 for a in plan_actions if a["kind"] == k)
                            for k in sorted({a["kind"] for a in plan_actions})}},
        "audit": audit_works,
    }

    if args.apply:
        if "115" not in adapters:
            raise SystemExit("115 适配器不可用，无法执行 --apply")
        if not plan_actions:
            report["apply_result"] = {"applied": [], "failed": [], "skipped": [],
                                      "verified": True, "note": "没有可执行动作"}
        else:
            res = apply_actions(adapters["115"], plan_actions, works, args.backup_dir)
            report["apply_result"] = res
            # Post-apply fresh verification
            fresh = {"115": Skill115Adapter(args.skill_dir, delay=args.delay)}
            if "quark" in adapters:
                fresh["quark"] = adapters["quark"]
            fresh_audit = audit_history(done, works, fresh, roots)
            report["post_verify"] = {
                "audit": fresh_audit,
                "summary": {},
            }
            # compute remaining nonstandard / empty / zero, split writer vs readonly
            remaining_files = []
            remaining_empty = []
            remaining_zero = []
            readonly_issues = []
            for w in fresh_audit:
                for prov, pr in (w.get("providers") or {}).items():
                    for f in pr.get("folders") or []:
                        for v in f.get("video_files") or []:
                            if not v["standard"]:
                                row = {"work": w["work_id"], "provider": prov, "path": v["path"]}
                                (remaining_files if prov == "115" else readonly_issues).append(row)
                        for d in f.get("empty_dirs") or []:
                            row = {"work": w["work_id"], "provider": prov, "path": d["path"]}
                            (remaining_empty if prov == "115" else readonly_issues).append(row)
                        for z in f.get("zero_files") or []:
                            row = {"work": w["work_id"], "provider": prov, "path": z["path"]}
                            (remaining_zero if prov == "115" else readonly_issues).append(row)
                        if prov == "115" and not f["canonical"] and f.get("child_count", 0) == 0:
                            remaining_empty.append({"work": w["work_id"], "provider": prov,
                                                    "path": f["name"] + " (空作品目录)"})
            writer_ok = not remaining_files and not remaining_empty and not remaining_zero
            report["post_verify"]["summary"] = {
                "nonstandard_video_files": remaining_files,
                "empty_dirs": remaining_empty,
                "zero_byte_files": remaining_zero,
                "readonly_provider_issues": readonly_issues,
                "verified": writer_ok,
            }
            if not writer_ok:
                report["apply_result"]["verified"] = False

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(text, encoding="utf-8")

    print("MODE", report["mode"])
    print("PROVIDERS", json.dumps({k: {kk: v.get(kk) for kk in ("mode", "present", "writes")}
                                   for k, v in adapter_meta.items()}, ensure_ascii=False))
    print("HISTORY", json.dumps({"total": len(history), "done": len(done),
                                  "works": len(audit_works)}, ensure_ascii=False))
    print("PLAN", json.dumps(report["plan"]["counts"], ensure_ascii=False),
          "skipped=%d" % len(plan_skipped))
    for a in plan_actions:
        print("  ", a["kind"], a.get("path"), "->", a.get("to") or "")
    if args.apply and report.get("apply_result"):
        ar = report["apply_result"]
        print("APPLY", json.dumps({"applied": len(ar["applied"]), "failed": len(ar["failed"]),
                                    "skipped": len(ar["skipped"]), "verified": ar["verified"]},
                                   ensure_ascii=False))
        if ar["failed"]:
            print("FAILED", json.dumps(ar["failed"][:5], ensure_ascii=False))
    if args.report:
        print("REPORT", args.report)
    ok = True
    if args.apply and report.get("apply_result"):
        ok = report["apply_result"].get("verified", True)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
