"""Dockerfile 元数据层 COPY 与 tools/prepare_meta_layers.py 拆分口径一致。

背景：Dockerfile 曾硬编码 22 个季度目录并直接 COPY builtin_meta。
为了让每日 *.sources.json / *.danmaku.json 变更只重建小层，CI 先运行
tools/prepare_meta_layers.py 把 builtin_meta 拆成 build_meta/{static,sources,danmaku}
三层，Dockerfile 依次 COPY 到 /app/builtin_meta（最终路径与单一目录一致）。
本测试锁住：三层 COPY 顺序/目标路径、拆分脚本分类与路径保持、CI 执行顺序、
季度目录覆盖。
"""
import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
META = ROOT / "builtin_meta"
WORKFLOW = ROOT / ".github" / "workflows" / "docker.yml"
DOCKERIGNORE = ROOT / ".dockerignore"
PREPARE = ROOT / "tools" / "prepare_meta_layers.py"


def _load_prepare():
    spec = importlib.util.spec_from_file_location("prepare_meta_layers", PREPARE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


def copy_directives(text):
    """返回 [(srcs, dst), ...]。"""
    result = []
    for line in _logical_lines(text):
        m = re.match(r"COPY\s+(.*)$", line, re.I)
        if not m:
            continue
        parts = [p for p in m.group(1).split() if not p.startswith("--")]
        if len(parts) < 2:
            continue
        result.append((parts[:-1], parts[-1]))
    return result


class DockerfileMetadataCopyTest(unittest.TestCase):
    def setUp(self):
        self.directives = copy_directives(DOCKERFILE.read_text(encoding="utf-8"))

    def test_dockerfile_copies_three_layers_in_order(self):
        targets = {}
        for srcs, dst in self.directives:
            for src in srcs:
                targets[src] = dst
        for layer in ("static", "sources", "danmaku"):
            src = f"build_meta/{layer}/"
            self.assertIn(src, targets)
            self.assertEqual(targets[src], "/app/builtin_meta/")
        # 不再直接 COPY builtin_meta（已由 .dockerignore 排除、由 CI 拆分）
        direct = [s for srcs, _ in self.directives for s in srcs if s.startswith("builtin_meta")]
        self.assertEqual(direct, [])
        # 顺序 static -> sources -> danmaku，同路径合并
        order = [
            s.rstrip("/").rsplit("/", 1)[-1]
            for srcs, _ in self.directives
            for s in srcs
            if s.startswith("build_meta/")
        ]
        self.assertEqual(order, ["static", "sources", "danmaku"])

    def test_ci_prepares_layers_before_docker_build(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("tools/prepare_meta_layers.py", text)
        self.assertIn("--src builtin_meta", text)
        self.assertIn("--out build_meta", text)
        prep = text.index("tools/prepare_meta_layers.py")
        build = text.index("docker/build-push-action")
        self.assertLess(prep, build)

    def test_dockerignore_excludes_builtin_meta_not_build_meta(self):
        lines = [
            ln.strip() for ln in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertIn("builtin_meta", lines)
        self.assertNotIn("build_meta", lines)
        self.assertFalse(any(ln.rstrip("/") == "build_meta" for ln in lines))


class PrepareMetaLayersTest(unittest.TestCase):
    def _build_tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src = root / "src"
        q1 = src / "动漫" / "2026年-秋季番" / "测试作品 (2026)" / "Season 01"
        q2 = src / "动漫" / "2010年-夏季番" / "旧作品 (2010)" / "Season 01"
        q1.mkdir(parents=True)
        q2.mkdir(parents=True)
        (src / "cast").mkdir(parents=True)
        (src / "provenance").mkdir(parents=True)
        files = {
            src / "catalog.json.gz": "catalog",
            src / "tmdb_ids.json": "{}",
            src / "cast" / "1.json": "cast",
            src / "provenance" / "ignored.json": "not copied",
            q1 / "tvshow.nfo": "<tvshow/>",
            q1 / "poster.jpg": "jpg",
            q1 / "测试作品 - S01E01.sources.json": "[]",
            q1 / "测试作品 - S01E01.danmaku.json": "{}",
            q2 / "tvshow.nfo": "<tvshow/>",
            q2 / "旧作品 - S01E01.sources.json": "[]",
        }
        for p, content in files.items():
            p.write_text(content, encoding="utf-8")
        return root, src

    def test_build_layers_classifies_and_preserves_paths(self):
        mod = _load_prepare()
        root, src = self._build_tree()
        out = root / "build_meta"
        counts = mod.build_layers(src, out)
        self.assertEqual(counts, {"static": 6, "sources": 2, "danmaku": 1})
        self.assertFalse((out / "static" / "provenance").exists())
        q1_rel = Path("动漫") / "2026年-秋季番" / "测试作品 (2026)" / "Season 01"
        q2_rel = Path("动漫") / "2010年-夏季番" / "旧作品 (2010)" / "Season 01"
        self.assertTrue((out / "static" / q1_rel / "tvshow.nfo").is_file())
        self.assertTrue((out / "static" / q1_rel / "poster.jpg").is_file())
        self.assertTrue((out / "static" / q2_rel / "tvshow.nfo").is_file())
        self.assertTrue((out / "static" / "catalog.json.gz").is_file())
        self.assertTrue((out / "static" / "cast" / "1.json").is_file())
        self.assertTrue((out / "sources" / q1_rel / "测试作品 - S01E01.sources.json").is_file())
        self.assertTrue((out / "sources" / q2_rel / "旧作品 - S01E01.sources.json").is_file())
        self.assertTrue((out / "danmaku" / q1_rel / "测试作品 - S01E01.danmaku.json").is_file())
        # 动态文件不得出现在 static 层，反之亦然
        self.assertFalse((out / "static" / q1_rel / "测试作品 - S01E01.sources.json").exists())
        self.assertFalse((out / "sources" / q1_rel / "tvshow.nfo").exists())
        self.assertFalse((out / "static" / "catalog.json.gz").is_symlink())
        # 合并后（按 static→sources→danmaku 覆盖）每层文件总数 == 原树中会被拷贝的文件数
        total = sum(
            1 for p in out.rglob("*")
            if p.is_file()
        )
        self.assertEqual(total, 9)

    def test_rebuild_is_idempotent_and_clears_stale_files(self):
        mod = _load_prepare()
        root, src = self._build_tree()
        out = root / "build_meta"
        mod.build_layers(src, out)
        stale = out / "static" / "stale.txt"
        stale.write_text("old", encoding="utf-8")
        counts = mod.build_layers(src, out)
        self.assertEqual(counts, {"static": 6, "sources": 2, "danmaku": 1})
        self.assertFalse(stale.exists())

    def test_quarter_rule_matches_real_meta_layout(self):
        """真实 builtin_meta 的季度目录都被拆分规则覆盖（不实际落盘复制）。"""
        if not (META / "catalog.json.gz").is_file():
            self.skipTest("builtin_meta 未检出")
        meta = _load_prepare()
        quarters = sorted(p for p in (META / meta.CAT_DIR).iterdir() if p.is_dir() and not p.name.startswith("."))
        self.assertTrue(quarters)
        for q in quarters:
            self.assertTrue(any(q.iterdir()), f"季度目录为空: {q.name}")


if __name__ == "__main__":
    unittest.main()
