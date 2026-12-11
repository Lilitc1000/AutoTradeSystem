"""noqa_policy.py 自测：file-level noqa、by_code ratchet、src per-file-ignores 与 CLI 语义。

在临时 git 仓库中运行，不触碰真实基线；只用标准库，无新增依赖。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "noqa_policy.py"
_SPEC = importlib.util.spec_from_file_location("noqa_policy_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
noqa_policy = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = noqa_policy  # dataclass 解析注解需要模块已注册
_SPEC.loader.exec_module(noqa_policy)

_PYPROJECT = """\
[tool.ruff.lint]
select = ["E", "F"]
external = []

[tool.ruff.lint.per-file-ignores]
"src/futures_trading/trading/infrastructure/ctp/adapters.py" = ["ARG002"]
"""


class NoqaPolicyTest(unittest.TestCase):
    """门禁行为的负向用例（临时 git 仓库隔离）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "backend" / "src" / "pkg").mkdir(parents=True)
        (self.root / "backend" / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
        self._git("init")
        self._git("config", "user.email", "selftest@example.com")
        self._git("config", "user.name", "selftest")
        (self.root / "backend" / "src" / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "init")
        self.baseline_path = self.root / "baseline.json"
        self._patchers = [
            mock.patch.object(noqa_policy, "REPO_ROOT", self.root),
            mock.patch.object(noqa_policy, "BASELINE_PATH", self.baseline_path),
            mock.patch.object(
                noqa_policy, "RUFF_CONFIG", self.root / "backend" / "pyproject.toml"
            ),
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

    def _main(self, *args: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return int(noqa_policy.main(list(args)))
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else 2

    def _commit(self, message: str) -> None:
        self._git("add", "-A")
        self._git("commit", "-m", message)

    def _freeze(self) -> None:
        self.assertEqual(self._main("baseline", "--update", "--reason", "自测初始基线"), 0)

    def _write_src(self, name: str, text: str) -> Path:
        path = self.root / "backend" / "src" / "pkg" / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_file_level_forms_are_detected(self) -> None:
        for comment in ("# flake8: noqa", "# ruff: noqa", "# flake8: noqa: E501"):
            directive = noqa_policy._parse_comment("x.py", 1, comment)  # noqa: SLF001 - 测试内部门禁解析器
            self.assertIsNotNone(directive)
            self.assertTrue(directive.file_level)

    def test_flake8_noqa_fails_check(self) -> None:
        self._freeze()
        self._write_src("bad.py", "# flake8: noqa\nx = 1\n")
        self.assertEqual(self._main("check", "--scope", "all"), 1)

    def test_ruff_noqa_fails_check(self) -> None:
        self._freeze()
        self._write_src("bad_ruff.py", "# ruff: noqa\nx = 1\n")
        self.assertEqual(self._main("check", "--scope", "all"), 1)

    def test_by_code_growth_fails_check(self) -> None:
        self._freeze()
        self._write_src("reasoned.py", "x = 1  # noqa: BLE001 - 合法原因超过八字\n")
        self.assertEqual(self._main("check", "--scope", "all"), 1)

    def test_baseline_update_rejects_by_code_growth(self) -> None:
        self._freeze()
        self._write_src("reasoned.py", "x = 1  # noqa: BLE001 - 合法原因超过八字\n")
        self.assertEqual(self._main("baseline", "--update", "--reason", "尝试新增抑制"), 1)

    def test_baseline_update_allows_newly_enabled_rule_suppression(self) -> None:
        """从 HEAD external 移入 select 的规则码，其显式 noqa 可重新基线化。"""
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(
            '[tool.ruff.lint]\nselect = ["E", "F"]\nexternal = ["BLE"]\n'
            "\n[tool.ruff.lint.per-file-ignores]\n",
            encoding="utf-8",
        )
        self._commit("规则待启用：BLE 仍在 external")
        self._freeze()
        self._write_src("enabled.py", "x = 1  # noqa: BLE001 - 规则启用后显式抑制\n")
        pyproject.write_text(
            '[tool.ruff.lint]\nselect = ["E", "F", "BLE001"]\nexternal = []\n'
            "\n[tool.ruff.lint.per-file-ignores]\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "启用 BLE001 后重新基线化"), 0
        )

    def test_baseline_update_rejects_tampered_external_after_enable(self) -> None:
        """启用提交后把前缀写回 baseline，也不能再次放宽 by_code。"""
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(
            '[tool.ruff.lint]\nselect = ["E", "F"]\nexternal = ["BLE"]\n'
            "\n[tool.ruff.lint.per-file-ignores]\n",
            encoding="utf-8",
        )
        self._commit("规则待启用：BLE 仍在 external")
        self._freeze()
        self._write_src("enabled.py", "x = 1  # noqa: BLE001 - 规则启用后显式抑制\n")
        pyproject.write_text(
            '[tool.ruff.lint]\nselect = ["E", "F", "BLE001"]\nexternal = []\n'
            "\n[tool.ruff.lint.per-file-ignores]\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "启用 BLE001 后重新基线化"), 0
        )
        self._commit("启用 BLE001")
        self._write_src(
            "tamper.py", "x = 1  # noqa: BLE001 - 启用提交后新增抑制\n"
        )
        data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        data["external_max"] = ["BLE"]
        self.baseline_path.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotEqual(
            self._main("baseline", "--update", "--reason", "尝试用篡改基线放宽"), 0
        )

    def test_check_rejects_tampered_external_max(self) -> None:
        self._freeze()
        data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        data["external_max"] = ["BLE"]
        self.baseline_path.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotEqual(self._main("check", "--scope", "all"), 0)

    def test_check_rejects_missing_external_max(self) -> None:
        self._freeze()
        data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        del data["external_max"]
        self.baseline_path.write_text(json.dumps(data), encoding="utf-8")
        self.assertNotEqual(self._main("check", "--scope", "all"), 0)

    def test_baseline_update_rejects_new_src_per_file_ignore(self) -> None:
        self._freeze()
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(_PYPROJECT + '"src/**" = ["BLE001"]\n', encoding="utf-8")
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "尝试放宽 src 忽略"), 1
        )

    def test_check_rejects_src_directory_ignore(self) -> None:
        self._freeze()
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(_PYPROJECT + '"src/**" = ["BLE001"]\n', encoding="utf-8")
        self.assertEqual(self._main("check", "--scope", "all"), 1)

    def test_initial_baseline_rejects_src_directory_ignore(self) -> None:
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(_PYPROJECT + '"src/**" = ["BLE001"]\n', encoding="utf-8")
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "首次生成含目录级忽略"), 1
        )

    def test_baseline_update_allows_non_src_per_file_ignore(self) -> None:
        self._freeze()
        pyproject = self.root / "backend" / "pyproject.toml"
        pyproject.write_text(_PYPROJECT + '"tests/test_new.py" = ["ARG002"]\n', encoding="utf-8")
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "测试协议签名例外"), 0
        )

    def test_baseline_has_no_scope_option(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            noqa_policy.build_parser().parse_args(["baseline", "--scope", "all"])

    def test_ratchet_passes_base_to_noqa_check(self) -> None:
        ratchet = (_MODULE_PATH.parent / "ratchet.sh").read_text(encoding="utf-8")
        self.assertIn(
            'run_noqa_policy all "${STAGED_ARGS[@]}" "${BASE_ARGS[@]}"',
            ratchet,
        )
        self.assertNotIn('noqa_policy.py" baseline "${common_args[@]}"', ratchet)

    def test_report_only_rejected_on_hard_gate(self) -> None:
        self._freeze()
        self.assertEqual(self._main("check", "--staged", "--report-only"), 2)

    @mock.patch.dict(os.environ, {"CI": "1"})
    def test_report_only_rejected_in_ci(self) -> None:
        self._freeze()
        self.assertEqual(self._main("check", "--report-only"), 2)


if __name__ == "__main__":
    unittest.main()
