"""metrics.py 自测：ruff_external 基线防篡改与规则启用例外。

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

_MODULE_PATH = Path(__file__).resolve().parents[1] / "metrics.py"
_SPEC = importlib.util.spec_from_file_location("metrics_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
metrics = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = metrics
_SPEC.loader.exec_module(metrics)


def _pyproject(*, external: list[str], select: list[str] | None = None) -> str:
    select_part = json.dumps(select or ["E", "F"])
    return (
        "[tool.ruff.lint]\n"
        f"select = {select_part}\n"
        f"external = {json.dumps(external)}\n"
    )


class MetricsExternalBaselineTest(unittest.TestCase):
    """ruff_external 只能由已提交配置解释，不能由可手改基线放宽。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for sub in ("src", "tests", "scripts", "migrations"):
            (self.root / "backend" / sub).mkdir(parents=True)
        self.pyproject = self.root / "backend" / "pyproject.toml"
        self.pyproject.write_text(_pyproject(external=["SLF"]), encoding="utf-8")
        (self.root / "backend" / "src" / "mod.py").write_text("x = 1\n", encoding="utf-8")
        self._git("init")
        self._git("config", "user.email", "selftest@example.com")
        self._git("config", "user.name", "selftest")
        self._commit("init")
        self.baseline_path = self.root / "baseline.json"
        self._patchers = [
            mock.patch.object(metrics, "REPO_ROOT", self.root),
            mock.patch.object(metrics, "BASELINE_PATH", self.baseline_path),
            mock.patch.object(metrics, "RUFF_CONFIG", self.pyproject),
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

    def _commit(self, message: str) -> None:
        self._git("add", "-A")
        self._git("commit", "-m", message)

    def _main(self, *args: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return int(metrics.main(list(args)))
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else 2

    def _freeze(self) -> None:
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "自测初始基线", "--scope", "backend"),
            0,
        )

    def _baseline(self) -> dict:
        return json.loads(self.baseline_path.read_text(encoding="utf-8"))

    def _write_baseline(self, data: dict) -> None:
        self.baseline_path.write_text(json.dumps(data), encoding="utf-8")

    def _enable_slf_and_commit(self) -> None:
        """在 HEAD 仍含 SLF 时启用 SLF001，随后提交；HEAD external 变为空。"""
        self._freeze()
        (self.root / "backend" / "src" / "enabled.py").write_text(
            "y = 1  # noqa: SLF001 - 规则启用后显式抑制\n", encoding="utf-8"
        )
        self.pyproject.write_text(_pyproject(external=[]), encoding="utf-8")
        self.assertEqual(
            self._main("baseline", "--update", "--reason", "启用 SLF001 后重新基线化", "--scope", "backend"),
            0,
        )
        self._commit("启用 SLF001")

    def test_baseline_update_allows_newly_enabled_prefix(self) -> None:
        self._enable_slf_and_commit()
        self.assertEqual(self._baseline()["ruff_external"], [])

    def test_check_rejects_missing_ruff_external(self) -> None:
        self._freeze()
        data = self._baseline()
        del data["ruff_external"]
        self._write_baseline(data)
        self.assertNotEqual(self._main("check", "--scope", "backend"), 0)

    def test_check_rejects_tampered_ruff_external(self) -> None:
        self._enable_slf_and_commit()
        data = self._baseline()
        data["ruff_external"] = ["SLF"]
        self._write_baseline(data)
        self.assertNotEqual(self._main("check", "--scope", "backend"), 0)

    def test_baseline_update_rejects_tampered_external_on_growth(self) -> None:
        self._enable_slf_and_commit()
        (self.root / "backend" / "src" / "tamper.py").write_text(
            "z = 1  # noqa: SLF001 - 启用提交后新增抑制\n", encoding="utf-8"
        )
        data = self._baseline()
        data["ruff_external"] = ["SLF"]
        self._write_baseline(data)
        self.assertNotEqual(
            self._main("baseline", "--update", "--reason", "尝试用篡改基线放宽", "--scope", "backend"),
            0,
        )


class FrontendBareFetchTest(unittest.TestCase):
    """裸 fetch 指标只计调用表达式，不把 xxxPrefetch 函数名当命中。"""

    def test_counts_real_fetch_but_not_prefetch_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "frontend" / "src"
            src.mkdir(parents=True)
            (src / "calls.ts").write_text(
                "await fetch('/api/preferences');\n"
                "await window.fetch('/api/preferences');\n",
                encoding="utf-8",
            )
            (src / "prefetch.ts").write_text(
                "resetSymbolViewPrefetch();\n_scheduleDetailPrefetch();\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(root), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    "-c",
                    "user.email=selftest@example.com",
                    "-c",
                    "user.name=selftest",
                    "commit",
                    "-m",
                    "init",
                ],
                check=True,
                capture_output=True,
            )
            with mock.patch.object(metrics, "REPO_ROOT", root):
                counts = metrics.scan(staged=False, scope="frontend")

        # fetch( 与 window.fetch( 各计 1 行；Prefetch/resetSymbolViewPrefetch 不计。
        self.assertEqual(counts["frontend_bare_fetch"], 2)


if __name__ == "__main__":
    unittest.main()
