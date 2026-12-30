#!/usr/bin/env python3
"""Quality gate: every bug-fix / feature commit must ship tests in the same commit.

Usage:
  python3 scripts/check_test_pairing.py [BASE_SHA] [HEAD_SHA]

Checks commits in BASE_SHA..HEAD_SHA (or HEAD only when BASE_SHA is omitted,
all-zero, or not an ancestor). Merge commits and commits that do not touch
application/frontend source are skipped. A commit touching app/ or web/src/
must also touch tests/test_*.py or web/e2e/*.spec.ts.

No waivers: a failing commit is a hard CI failure (never continue-on-error).
"""
from __future__ import annotations

import subprocess
import sys

CODE_PREFIXES = ("app/", "web/src/")
TEST_PREFIXES = ("tests/test_", "web/e2e/")
# Generated / non-behavioural files under app/ that do not require a test.
CODE_EXEMPT = (
    "app/changelog.json",
    "app/static_web/",
    "app/VERSION",
)


def git(*args: str) -> str:
    return subprocess.check_output(("git", *args), text=True, errors="replace")


def is_code(path: str) -> bool:
    if not path.startswith(CODE_PREFIXES):
        return False
    return not any(path.startswith(p) for p in CODE_EXEMPT)


def is_test(path: str) -> bool:
    return path.startswith(TEST_PREFIXES) and (
        path.endswith(".py") or path.endswith(".spec.ts")
    )


def commits_in_range(base: str | None, head: str) -> list[str]:
    if base and base.strip("0") and subprocess.call(
        ("git", "merge-base", "--is-ancestor", base, head),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) == 0:
        return git("rev-list", "--no-merges", "--reverse", f"{base}..{head}").splitlines()
    parents = git("rev-list", "--parents", "-n", "1", head).split()[1:]
    if len(parents) > 1:
        return []
    return [head]


def check_commit(sha: str) -> tuple[bool, str]:
    raw = git("show", "--format=%H%x1f%s", "--name-only", "--no-renames", sha)
    header, _, body = raw.partition("\n")
    _, _, subject = header.partition("\x1f")
    files = [line.strip() for line in body.splitlines() if line.strip()]
    code = [f for f in files if is_code(f)]
    tests = [f for f in files if is_test(f)]
    if not code:
        return True, f"skip {sha[:9]} {subject} (no app/web source changes)"
    if not tests:
        return False, (
            f"FAIL {sha[:9]} {subject}\n"
            f"      code changed: {', '.join(code[:10])}\n"
            f"      no tests/test_*.py or web/e2e/*.spec.ts in the same commit"
        )
    return True, f"ok   {sha[:9]} {subject} -> {', '.join(tests[:5])}"


def main() -> int:
    head = sys.argv[2] if len(sys.argv) > 2 else "HEAD"
    base = sys.argv[1] if len(sys.argv) > 1 else None
    commits = commits_in_range(base, head)
    print(f"test-pairing gate: checking {len(commits)} commit(s) in {base or 'HEAD'}..{head}")
    failures: list[str] = []
    for sha in commits:
        ok, msg = check_commit(sha)
        print(msg)
        if not ok:
            failures.append(msg)
    if failures:
        print(
            "\n质量门禁失败：修复/新增功能的提交必须包含对应测试用例（tests/test_*.py 或 web/e2e/*.spec.ts）。"
            "\n请不要拆开业务代码与测试提交；详见 docs/testing-and-acceptance.md。",
            file=sys.stderr,
        )
        return 1
    print("test-pairing gate: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
