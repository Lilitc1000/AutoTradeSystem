"""docs_check.py 自测：结构/引用门禁的正负向用例（临时目录隔离）。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "docs_check.py"
_SPEC = importlib.util.spec_from_file_location("docs_check_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
docs_check = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = docs_check
_SPEC.loader.exec_module(docs_check)


class DocsCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patcher = mock.patch.object(docs_check, "REPO_ROOT", self.root)
        self._patcher.start()
        self.addCleanup(self._tear_down)
        self._write_valid_tree()

    def _tear_down(self) -> None:
        self._patcher.stop()
        self._tmp.cleanup()

    def _write(self, relpath: str, text: str) -> None:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _write_valid_tree(self) -> None:
        self._write("AGENTS.md", "# AGENTS\n")
        for rel in (
            "docs/agents/workflow.md",
            "docs/agents/product.md",
            "docs/agents/orchestrator.md",
            "docs/agents/reviewer.md",
        ):
            self._write(rel, "# doc\n")
        self._write(
            "docs/backlog.md",
            "# 待办\n\n## 1. 待办\n\n| ID | 项 | 状态 |\n|---|---|---|\n| B-1 | demo | OPEN |\n",
        )
        self._write("docs/features/README.md", "# Features\n\n`demo.md`\n")
        self._write(
            "docs/features/demo.md",
            "# Demo\n\n> 需求状态见 `docs/features/requirements/current.md`；"
            "待办见 `backlog.md`。\n\n## 功能描述\n\n行为。\n",
        )
        self._write("docs/features/requirements/current.md", "# Current\n")

    def _run(self) -> tuple[int, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = docs_check.main(["check"])
        return code, stdout.getvalue() + stderr.getvalue()

    def test_valid_tree_passes(self) -> None:
        code, output = self._run()
        self.assertEqual(code, 0, output)

    def test_done_row_in_backlog_fails(self) -> None:
        self._write(
            "docs/backlog.md",
            "| ID | 项 | 状态 |\n|---|---|---|\n| B-1 | demo | DONE |\n",
        )
        code, output = self._run()
        self.assertEqual(code, 1, output)
        self.assertIn("DONE/CLOSED", output)

    def test_dated_feature_history_fails(self) -> None:
        self._write(
            "docs/features/demo.md",
            "# Demo\n\n> 需求状态见 `docs/features/requirements/current.md`；"
            "待办见 `backlog.md`。\n\n## 功能描述\n\n> **2026-01-01 更新**：旧状态\n",
        )
        code, output = self._run()
        self.assertEqual(code, 1, output)
        self.assertIn("按日期当前态", output)

    def test_missing_backlog_section_fails(self) -> None:
        self._write(
            "docs/features/demo.md",
            "# Demo\n\n> 需求状态见 `docs/features/requirements/current.md`；"
            "待办见 `backlog.md §9.9`。\n\n## 功能描述\n",
        )
        code, output = self._run()
        self.assertEqual(code, 1, output)
        self.assertIn("§9.9", output)

    def test_retired_inventory_fails(self) -> None:
        self._write("docs/features/inventory.md", "old\n")
        code, output = self._run()
        self.assertEqual(code, 1, output)
        self.assertIn("已退役文档", output)


if __name__ == "__main__":
    unittest.main()
