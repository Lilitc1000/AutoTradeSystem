"""typeignore_policy.py 自测：合法原因、无 code、total 增长、staged 与 baseline 幂等。

在临时 git 仓库中运行，不触碰真实基线；只用标准库，无新增依赖。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "typeignore_policy.py"
_SPEC = importlib.util.spec_from_file_location("typeignore_policy_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
typeignore_policy = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = typeignore_policy  # dataclass 解析注解需要模块已注册
_SPEC.loader.exec_module(typeignore_policy)


class TypeIgnorePolicyTest(unittest.TestCase):
    """门禁行为的正负向用例（临时 git 仓库隔离）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "backend" / "src" / "pkg").mkdir(parents=True)
        self._git("init")
        self._git("config", "user.email", "selftest@example.com")
        self._git("config", "user.name", "selftest")
        (self.root / "backend" / "src" / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "init")
        self.baseline_path = self.root / "baseline.json"
        self._patchers = [
            mock.patch.object(typeignore_policy, "REPO_ROOT", self.root),
            mock.patch.object(typeignore_policy, "BASELINE_PATH", self.baseline_path),
        ]
        for patcher in self._patchers:
            patcher.start()
        self.addCleanup(self._tear_down)

    def _tear_down(self) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._tmp.cleanup()

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def _run(self, *args: str) -> tuple[int, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = int(typeignore_policy.main(list(args)))
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 2
        return code, stdout.getvalue() + stderr.getvalue()

    def _main(self, *args: str) -> int:
        return self._run(*args)[0]

    def _freeze(self) -> None:
        self.assertEqual(self._main("baseline", "--update", "--reason", "自测初始基线"), 0)

    def _write_src(self, name: str, text: str) -> Path:
        path = self.root / "backend" / "src" / "pkg" / name
        path.write_text(text, encoding="utf-8")
        return path

    def _read_baseline(self) -> dict:
        return json.loads(self.baseline_path.read_text(encoding="utf-8"))

    def test_reasoned_ignore_within_baseline_passes(self) -> None:
        self._write_src("ok.py", "x = 1  # type: ignore[arg-type] - 第三方类型缺少 stub\n")
        self._freeze()
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 0, output)

    def test_reasoned_ignore_growth_fails(self) -> None:
        self._freeze()
        self._write_src("grown.py", "x = 1  # type: ignore[arg-type] - 第三方类型缺少 stub\n")
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 1, output)
        self.assertIn("只减不增", output)

    def test_unreasoned_growth_fails(self) -> None:
        self._freeze()
        self._write_src("grown.py", "x = 1  # type: ignore[arg-type]\n")
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 1, output)

    def test_baseline_update_rejects_no_code_ignore(self) -> None:
        self._write_src("bad.py", "x = 1  # type: ignore\n")
        code, output = self._run("baseline", "--update", "--reason", "尝试冻结裸抑制")
        self.assertEqual(code, 2, output)
        self.assertIn("无 code", output)

    def test_no_code_ignore_fails_check_even_under_baseline(self) -> None:
        self._write_src("seeded.py", "x = 1  # type: ignore[arg-type]\n")
        self._freeze()
        self._write_src("bad.py", "x = 1  # type: ignore[arg-type]\ny = 2  # type: ignore\n")
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 1, output)
        self.assertIn("禁止无 code", output)

    def test_changed_line_without_reason_fails(self) -> None:
        path = self._write_src("line.py", "x = 1  # type: ignore[arg-type]\n")
        self._freeze()
        path.write_text("x = 1  # type: ignore[arg-type] trailing text\n", encoding="utf-8")
        self._git("add", str(path.relative_to(self.root)))
        code, output = self._run("check", "--staged", "--scope", "all")
        self.assertEqual(code, 1, output)
        self.assertIn("缺少合规原因", output)

    def test_changed_line_with_valid_reason_passes(self) -> None:
        path = self._write_src("line.py", "x = 1  # type: ignore[arg-type]\n")
        self._freeze()
        path.write_text("x = 1  # type: ignore[arg-type] - 第三方类型缺少 stub\n", encoding="utf-8")
        self._git("add", str(path.relative_to(self.root)))
        code, output = self._run("check", "--staged", "--scope", "all")
        self.assertEqual(code, 0, output)

    def test_hash_comment_reason_passes(self) -> None:
        """mypy 2.4 只接受 `]  # 原因`；该形式必须计为已补原因。"""
        self._write_src("hash.py", "x = 1  # type: ignore[arg-type]  # 第三方类型缺少 stub\n")
        self._freeze()
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 0, output)
        self.assertEqual(self._read_baseline()["unreasoned"]["backend/src"], 0)

    def test_hash_comment_reason_on_changed_line_passes(self) -> None:
        path = self._write_src("line.py", "x = 1  # type: ignore[arg-type]\n")
        self._freeze()
        path.write_text("x = 1  # type: ignore[arg-type]  # 第三方类型缺少 stub\n", encoding="utf-8")
        self._git("add", str(path.relative_to(self.root)))
        code, output = self._run("check", "--staged", "--scope", "all")
        self.assertEqual(code, 0, output)

    def test_second_hash_noqa_is_not_reason(self) -> None:
        """`]  # noqa: ...` 仍是抑制指令，不能被当成原因。"""
        self._write_src("noqa.py", "x = 1  # type: ignore[arg-type]  # noqa: SLF001\n")
        code, output = self._run("report", "--scope", "all", "--json")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["backend/src"]["unreasoned"], 1)

    def test_staged_ignores_untracked_worktree_change(self) -> None:
        self._freeze()
        self._write_src("not_staged.py", "x = 1  # type: ignore[arg-type]\n")
        code, output = self._run("check", "--staged", "--scope", "all")
        self.assertEqual(code, 0, output)
        self._git("add", "backend/src/pkg/not_staged.py")
        code, output = self._run("check", "--staged", "--scope", "all")
        self.assertEqual(code, 1, output)

    def test_baseline_update_rejects_growth(self) -> None:
        self._freeze()
        self._write_src("grown.py", "x = 1  # type: ignore[arg-type] - 第三方类型缺少 stub\n")
        code, output = self._run("baseline", "--update", "--reason", "尝试放宽基线")
        self.assertEqual(code, 1, output)
        self.assertIn("不得增大", output)

    def test_baseline_update_tightens_and_is_idempotent(self) -> None:
        path = self._write_src("tmp.py", "x = 1  # type: ignore[arg-type]\n")
        self._freeze()
        path.unlink()
        code, output = self._run("baseline", "--update", "--reason", "清理后收紧")
        self.assertEqual(code, 0, output)
        self.assertEqual(self._main("baseline"), 0)

    def test_report_json_counts_directives_not_strings(self) -> None:
        self._write_src(
            "mixed.py",
            'text = "# type: ignore[attr-defined]"\n'
            "x = 1  # type: ignore[arg-type]\n"
            "y = 2  # type: ignore[index] - 索引来源是动态配置\n",
        )
        code, output = self._run("report", "--scope", "all", "--json")
        self.assertEqual(code, 0, output)
        payload = json.loads(output)
        detail = payload["backend/src"]
        self.assertEqual(detail["total"], 2)
        self.assertEqual(detail["unreasoned"], 1)
        self.assertEqual(detail["no_code"], 0)
        self.assertEqual(detail["by_code"], {"arg-type": 1, "index": 1})

    def test_missing_baseline_fails_closed(self) -> None:
        code, output = self._run("check", "--scope", "all")
        self.assertEqual(code, 2, output)
        self.assertIn("基线缺失", output)


if __name__ == "__main__":
    unittest.main()
