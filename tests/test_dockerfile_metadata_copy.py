"""Dockerfile 里 builtin_meta 的 COPY 源必须真实存在，且覆盖元数据仓的全部季度目录。

背景：Dockerfile 曾硬编码 22 个季度目录并 COPY builtin_meta/电影、builtin_meta/电视剧，
但元数据仓已拆分且只保留 动漫 分类/若干季度 -> Functional smoke tests 的 docker build
直接报 "not found"，且 2010/2018/2019/2020 年的 5 个旧季度没被打进独立镜像。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
META = ROOT / "builtin_meta"


def _logical_lines(text):
    """把 Dockerfile 的反斜杠续行合并成逻辑行。"""
    out, buf = [], ""
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            if buf:
                out.append(buf)
                buf = ""
            continue
        if s.endswith("\\"):
            buf += s[:-1].strip() + " "
            continue
        out.append(buf + s)
        buf = ""
    if buf:
        out.append(buf)
    return out


def copy_sources(text):
    """返回所有 COPY 指令的源路径（去掉目标路径与 --flag）。"""
    srcs = []
    for line in _logical_lines(text):
        m = re.match(r"COPY\s+(.*)$", line, re.I)
        if not m:
            continue
        parts = [p for p in m.group(1).split() if not p.startswith("--")]
        if len(parts) < 2:
            continue
        srcs.extend(parts[:-1])
    return srcs


@unittest.skipUnless((META / "catalog.json.gz").is_file(), "builtin_meta 未检出")
class DockerfileMetadataCopyTest(unittest.TestCase):
    def setUp(self):
        self.srcs = copy_sources(DOCKERFILE.read_text(encoding="utf-8"))
        self.meta_srcs = [s for s in self.srcs if s.startswith("builtin_meta/")]

    def test_meta_copy_sources_exist(self):
        missing = []
        for src in self.meta_srcs:
            rel = src.rstrip("/")
            if any(ch in rel for ch in "*?["):
                if not list(ROOT.glob(rel)):
                    missing.append(src)
            elif not (ROOT / rel).exists():
                missing.append(src)
        self.assertEqual(missing, [], f"Dockerfile COPY 源不存在: {missing}")

    def test_all_quarter_dirs_covered(self):
        quarters = sorted(
            p.name for p in (META / "动漫").iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
        self.assertTrue(quarters, "builtin_meta/动漫 下没有季度目录")
        uncovered = []
        for q in quarters:
            exact = f"builtin_meta/动漫/{q}"
            covered = any(
                s.rstrip("/") == exact or s.rstrip("/") in ("builtin_meta/动漫", "builtin_meta")
                for s in self.meta_srcs
            )
            if not covered:
                uncovered.append(q)
        self.assertEqual(uncovered, [], f"季度目录未被打进镜像: {uncovered}")


if __name__ == "__main__":
    unittest.main()
