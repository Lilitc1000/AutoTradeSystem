"""suppression_policy.py 自测：无原因/文件级抑制、--staged 与注释边界。

在临时 git 仓库中运行，不触碰真实前端文件；只用标准库，无新增依赖。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "suppression_policy.py"
_SPEC = importlib.util.spec_from_file_location("suppression_policy_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
suppression_policy = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = suppression_policy  # dataclass 解析注解需要模块已注册
_SPEC.loader.exec_module(suppression_policy)


class SuppressionPolicyTest(unittest.TestCase):
    """门禁行为的正负向用例（临时 git 仓库隔离）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "frontend" / "src").mkdir(parents=True)
        (self.root / "frontend" / "tests").mkdir(parents=True)
        self._git("init")
        self._git("config", "user.email", "selftest@example.com")
        self._git("config", "user.name", "selftest")
        self._patcher = mock.patch.object(suppression_policy, "REPO_ROOT", self.root)
        self._patcher.start()
        self.addCleanup(self._tear_down)

    def _tear_down(self) -> None:
        self._patcher.stop()
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def _write(self, relpath: str, text: str) -> None:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _run(self, *args: str) -> tuple[int, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = int(suppression_policy.main(list(args)))
            except SystemExit as exc:  # pragma: no cover - argparse 错误
                code = int(exc.code or 0)
        return code, stdout.getvalue() + stderr.getvalue()

    def test_line_suppression_with_reason_passes(self) -> None:
        self._write(
            "frontend/src/ok.ts",
            "// eslint-disable-next-line no-console -- 保留调试日志输出\n"
            "/* eslint-disable-line no-console -- 该行需要输出诊断信息 */\n"
            "// @ts-ignore -- 第三方类型声明缺少字段\n"
            "// @ts-expect-error -- 故意传入非法参数验证兜底\n",
        )
        code, output = self._run("check")
        self.assertEqual(code, 0, output)
        self.assertIn("通过", output)

    def test_missing_reason_is_rejected(self) -> None:
        cases = (
            "// eslint-disable-next-line no-console\n",
            "// eslint-disable-line no-console\n",
            "// @ts-ignore\n",
            "// @ts-expect-error\n",
        )
        for index, source in enumerate(cases):
            with self.subTest(source=source):
                self._write(f"frontend/src/bad{index}.ts", source)
                code, output = self._run("check")
                self.assertEqual(code, 1, output)
        report_code, report_output = self._run("report", "--json")
        self.assertEqual(report_code, 0, report_output)
        self.assertIn('"total": 4', report_output)

    def test_file_level_suppression_is_rejected_even_with_reason(self) -> None:
        cases = (
            "/* eslint-disable */\n",
            "/* eslint-disable no-console -- 这里写了原因也不允许 */\n",
            "// eslint-disable no-console -- 文件级原因不算数\n",
            "// @ts-nocheck\n",
            "// @ts-nocheck -- 文件级原因同样不允许\n",
        )
        for index, source in enumerate(cases):
            with self.subTest(source=source):
                self._write(f"frontend/src/file{index}.ts", source)
                code, output = self._run("check")
                self.assertEqual(code, 1, output)

    def test_reason_quality_rules(self) -> None:
        cases = (
            "// eslint-disable-next-line no-console -- 临时\n",
            "// eslint-disable-next-line no-console -- TODO\n",
            "// eslint-disable-next-line no-console -- TODO 后面处理这个问题\n",
            "// eslint-disable-next-line no-console -- 暂缓处理这个问题\n",
            "// eslint-disable-next-line no-console -- no-console\n",
            "// eslint-disable-next-line vue/no-v-html -- vue/no-v-html\n",
            "// eslint-disable-next-line -- vue/no-v-html\n",
            "// eslint-disable-next-line no-console -- WQ-FE-2026\n",
            "// eslint-disable-next-line no-console -- G-01-E3-2026\n",
            "// eslint-disable-next-line no-console -- --------\n",
        )
        for index, source in enumerate(cases):
            with self.subTest(source=source):
                self._write(f"frontend/src/reason{index}.ts", source)
                code, output = self._run("check")
                self.assertEqual(code, 1, output)

    def test_plain_comments_and_strings_are_ignored(self) -> None:
        self._write(
            "frontend/src/ignored.ts",
            'const a = "// eslint-disable-next-line no-console";\n'
            'const b = "@ts-ignore";\n'
            "// 说明：不要使用 eslint-disable-next-line no-console\n"
            'const url = "https://example.com"; // 普通注释\n'
            "const re = /\\/\\//; // 正则里的斜杠不是注释\n"
            "/* 普通块注释提到 @ts-expect-error 但不是指令 */\n",
        )
        code, output = self._run("check")
        self.assertEqual(code, 0, output)

    def test_staged_reads_git_index_not_worktree(self) -> None:
        self._write(
            "frontend/tests/staged.ts",
            "// eslint-disable-next-line no-console -- 保留测试调试输出\n",
        )
        self._git("add", "frontend/tests/staged.ts")

        # 工作区改成违规版本，但索引仍合法：--staged 必须读索引并通过。
        self._write("frontend/tests/staged.ts", "// eslint-disable-next-line no-console\n")
        staged_code, staged_output = self._run("check", "--staged")
        self.assertEqual(staged_code, 0, staged_output)
        worktree_code, worktree_output = self._run("check")
        self.assertEqual(worktree_code, 1, worktree_output)

        # 把违规版本加入索引后，--staged 必须失败。
        self._git("add", "frontend/tests/staged.ts")
        code, output = self._run("check", "--staged")
        self.assertEqual(code, 1, output)

    def test_staged_rejects_report_only(self) -> None:
        code, output = self._run("check", "--staged", "--report-only")
        self.assertEqual(code, 2, output)


if __name__ == "__main__":
    unittest.main()
