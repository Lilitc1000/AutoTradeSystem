"""duplication.py 门禁口径自测：绝对重复量门禁 + percentage 分母效应。

只用标准库；不执行 jscpd（mock ``run_jscpd``），基线写临时目录。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "duplication.py"
_SPEC = importlib.util.spec_from_file_location("duplication_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
duplication = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = duplication
_SPEC.loader.exec_module(duplication)

FROZEN_BACKEND = {
    "clones": 182,
    "duplicated_lines": 4223,
    "percentage": 1.671158,
    "lines": 252699,
    "sources": 560,
}
FROZEN_FRONTEND = {
    "clones": 77,
    "duplicated_lines": 1874,
    "percentage": 1.645997,
    "lines": 113852,
    "sources": 534,
}
# WQ-FMT 后实测：绝对量下降，但格式化合行缩小总行导致 percentage 上升。
FORMATTED_BACKEND = {
    "clones": 176,
    "duplicated_lines": 4061,
    "percentage": 1.684531,
    "lines": 241076,
    "sources": 561,
}


def _stats(**overrides: float) -> dict:
    stats = dict(FORMATTED_BACKEND)
    stats.update(overrides)
    return stats


class JudgeTest(unittest.TestCase):
    """纯判定函数：percentage 不单独失败，绝对量上升才失败。"""

    def test_denominator_effect_is_not_failure(self) -> None:
        verdict = duplication.judge("backend", FORMATTED_BACKEND, FROZEN_BACKEND)
        self.assertEqual(verdict.failures, [])
        self.assertTrue(any("可收紧" in item for item in verdict.tighter))
        self.assertTrue(any("分母效应" in item for item in verdict.infos))
        self.assertFalse(any("percentage" in item for item in verdict.tighter))

    def test_clone_growth_with_percentage_growth_fails(self) -> None:
        verdict = duplication.judge(
            "backend", _stats(clones=190, percentage=1.75), FROZEN_BACKEND
        )
        self.assertTrue(any("backend.clones" in item for item in verdict.failures))
        self.assertTrue(any("backend.percentage" in item for item in verdict.failures))
        self.assertFalse(verdict.infos)

    def test_duplicated_lines_growth_fails(self) -> None:
        verdict = duplication.judge(
            "backend", _stats(duplicated_lines=4300, percentage=1.75), FROZEN_BACKEND
        )
        self.assertTrue(
            any("backend.duplicated_lines" in item for item in verdict.failures)
        )

    def test_clone_growth_fails_even_if_percentage_flat(self) -> None:
        verdict = duplication.judge(
            "backend", _stats(clones=183, percentage=FROZEN_BACKEND["percentage"]),
            FROZEN_BACKEND,
        )
        self.assertTrue(any("backend.clones" in item for item in verdict.failures))

    def test_unchanged_metrics_have_no_verdicts(self) -> None:
        verdict = duplication.judge("backend", dict(FROZEN_BACKEND), FROZEN_BACKEND)
        self.assertEqual(verdict.failures, [])
        self.assertEqual(verdict.tighter, [])
        self.assertEqual(verdict.infos, [])


class CommandTest(unittest.TestCase):
    """check / baseline 的退出码与落盘行为（patch jscpd 与基线路径）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".jscpd.json").write_text("{}", encoding="utf-8")
        (self.root / "frontend").mkdir()
        (self.root / "frontend" / ".jscpd.json").write_text("{}", encoding="utf-8")
        self.baseline_path = self.root / "baseline" / "duplication.json"
        self.baseline_path.parent.mkdir(parents=True)
        self.baseline_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "scopes": {
                        "backend": dict(FROZEN_BACKEND),
                        "frontend": dict(FROZEN_FRONTEND),
                    },
                }
            ),
            encoding="utf-8",
        )
        self._patchers = [
            mock.patch.object(duplication, "REPO_ROOT", self.root),
            mock.patch.object(duplication, "BASELINE_PATH", self.baseline_path),
            mock.patch.object(
                duplication,
                "CONFIG_BY_SCOPE",
                {
                    "backend": self.root / ".jscpd.json",
                    "frontend": self.root / "frontend" / ".jscpd.json",
                },
            ),
        ]
        for patcher in self._patchers:
            patcher.start()
        self.addCleanup(self._tear_down)

    def _tear_down(self) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._tmp.cleanup()

    def _main(self, *args: str) -> tuple[int, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = int(duplication.main(list(args)))
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 2
        return code, stdout.getvalue() + stderr.getvalue()

    def test_check_passes_on_denominator_effect_and_reports_percentage(self) -> None:
        with mock.patch.object(
            duplication, "run_jscpd", return_value=dict(FORMATTED_BACKEND)
        ):
            code, output = self._main("check", "--scope", "backend")
        self.assertEqual(code, 0, output)
        self.assertIn("1.6845%", output)
        self.assertIn("分母效应", output)
        self.assertNotIn("FAIL", output)

    def test_check_fails_on_real_growth(self) -> None:
        with mock.patch.object(
            duplication, "run_jscpd", return_value=_stats(clones=190, percentage=1.75)
        ):
            code, output = self._main("check", "--scope", "backend")
        self.assertEqual(code, 1, output)
        self.assertIn("backend.clones", output)
        self.assertIn("backend.percentage", output)

    def test_baseline_update_allows_percentage_only_change_and_writes_reason(
        self,
    ) -> None:
        with mock.patch.object(
            duplication, "run_jscpd", return_value=dict(FORMATTED_BACKEND)
        ):
            code, output = self._main(
                "baseline",
                "--update",
                "--reason",
                "WQ-FMT 分母效应",
                "--scope",
                "backend",
            )
        self.assertEqual(code, 0, output)
        data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        self.assertEqual(data["scopes"]["backend"], FORMATTED_BACKEND)
        self.assertEqual(data["scopes"]["frontend"], FROZEN_FRONTEND)
        self.assertEqual(data["reason"], "WQ-FMT 分母效应")

    def test_baseline_update_rejects_real_clone_growth(self) -> None:
        before = self.baseline_path.read_text(encoding="utf-8")
        with mock.patch.object(
            duplication, "run_jscpd", return_value=_stats(clones=183, percentage=1.75)
        ):
            code, output = self._main(
                "baseline", "--update", "--reason", "尝试放宽", "--scope", "backend"
            )
        self.assertEqual(code, 1, output)
        self.assertIn("REFUSE", output)
        self.assertEqual(self.baseline_path.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
