"""ui_copy.py 自测：用户可见文案的扫描边界与退出码。

在临时目录中运行，不触碰真实前端文件；只用标准库，无新增依赖。
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_MODULE_PATH = Path(__file__).resolve().parents[1] / "ui_copy.py"
_SPEC = importlib.util.spec_from_file_location("ui_copy_under_test", _MODULE_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 导入失败即环境错误
    raise RuntimeError(f"无法加载 {_MODULE_PATH}")
ui_copy = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = ui_copy  # dataclass 解析注解需要模块已注册
_SPEC.loader.exec_module(ui_copy)


class UiCopyTest(unittest.TestCase):
    """门禁行为的正负向用例（临时目录隔离）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "frontend" / "src").mkdir(parents=True)
        self._patcher = mock.patch.object(ui_copy, "REPO_ROOT", self.root)
        self._patcher.start()
        self.addCleanup(self._tear_down)

    def _tear_down(self) -> None:
        self._patcher.stop()
        self._tmp.cleanup()

    def _write(self, relpath: str, text: str) -> None:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _run(self, *args: str) -> tuple[int, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = int(ui_copy.main(list(args)))
            except SystemExit as exc:  # pragma: no cover - argparse 错误
                code = int(exc.code or 0)
        return code, stdout.getvalue() + stderr.getvalue()

    def test_vue_template_text_and_static_attrs(self) -> None:
        self._write(
            "frontend/src/View.vue",
            """<script setup lang="ts">
const code = "bwrap"; // 纯英文代码字符串不在模板扫描范围
</script>

<template>
  <div title="fail-closed">
    bwrap 沙箱
    {{ "next_open" }}
    <!-- DRAINING -->
    <span :title="'canonical'">正常文案</span>
    <span placeholder="reduce-only">正常文案</span>
  </div>
</template>
""",
        )
        code, output = self._run("check")
        self.assertEqual(code, 1, output)
        self.assertIn("[bwrap]", output)
        self.assertIn("[沙箱]", output)
        self.assertIn("[fail-closed]", output)
        self.assertIn("[reduce-only]", output)
        self.assertNotIn("[DRAINING]", output)
        self.assertNotIn("[next_open]", output)
        self.assertNotIn("[canonical]", output)

    def test_vue_script_chinese_strings_are_scanned(self) -> None:
        self._write(
            "frontend/src/ToastView.vue",
            """<script setup lang="ts">
const message = { error: (text: string) => text };
message.error("策略在 fail-closed 状态下停止");
// message.error("next_open 注释不扫描");
</script>

<template><div>正常文案</div></template>
""",
        )
        code, output = self._run("check")
        self.assertEqual(code, 1, output)
        self.assertIn("[fail-closed]", output)
        self.assertNotIn("[next_open]", output)

    def test_ts_chinese_strings_only(self) -> None:
        self._write(
            "frontend/src/copy.ts",
            """
const english = "next_open";
const chinese = "下一根开盘（next_open）";
const allowed = "执行计划（PLAN）";
const barePlan = "PLAN 版本";
const draining = "策略在 DRAINING 状态";
const redis = "Redis 快照";
// fail-closed 注释不扫描
const regex = /["']next_open["']/;
const bare = "bar 数据";
const sidebar = "侧边栏 sidebar";
""",
        )
        code, output = self._run("check")
        self.assertEqual(code, 1, output)
        self.assertIn("[next_open]", output)
        self.assertIn("[PLAN]", output)
        self.assertIn("[DRAINING]", output)
        self.assertIn("[Redis]", output)
        self.assertIn("[bar]", output)
        self.assertNotIn("fail-closed", output)
        self.assertNotIn("sidebar", output)
        # 纯英文技术字符串不进入扫描；只有中文串里的缩写才命中。
        self.assertEqual(output.count("[next_open]"), 1, output)

    def test_demand_ids(self) -> None:
        self._write(
            "frontend/src/ids.ts",
            """
const a = "错误 R-10 已阻断";
const b = "M4-F-2 策略隔离";
const c = "需求 S-08";
const d = "P0-01";
""",
        )
        code, output = self._run("check")
        self.assertEqual(code, 1, output)
        self.assertIn("[R-10]", output)
        self.assertIn("[M4-F-2/M4-F-3]", output)
        self.assertIn("[需求编号]", output)
        self.assertNotIn("P0-01", output)

    def test_code_identifiers_and_fields_are_not_hits(self) -> None:
        self._write(
            "frontend/src/fields.ts",
            """
const row = { ownership_kind: "STRATEGY", retained_reasons: ["MANUAL"] };
const ownership: SymbolOwnership | null = null;
const msg = "持仓归属 ownership 已迁移";
""",
        )
        code, output = self._run("check")
        self.assertEqual(code, 1, output)
        self.assertEqual(output.count("[ownership]"), 1, output)

    def test_excluded_files_are_not_scanned(self) -> None:
        self._write("frontend/src/a.spec.ts", 'const x = "bwrap 文案";\n')
        self._write("frontend/src/b.gen.ts", 'const x = "bwrap 文案";\n')
        self._write("frontend/src/node_modules/c.ts", 'const x = "bwrap 文案";\n')
        self._write("frontend/tests/d.ts", 'const x = "bwrap 文案";\n')
        self._write("frontend/src/ok.ts", 'const x = "正常文案";\n')
        code, output = self._run("check")
        self.assertEqual(code, 0, output)
        self.assertIn("通过", output)

    def test_no_hits_and_unknown_scope(self) -> None:
        self._write("frontend/src/ok.ts", 'const x = "正常文案";\n')
        code, output = self._run("check", "--scope", "frontend")
        self.assertEqual(code, 0, output)

        code, output = self._run("check", "--scope", "backend")
        self.assertEqual(code, 2, output)
        self.assertIn("未知 scope", output)

    def test_missing_scan_dir_fails_closed(self) -> None:
        shutil.rmtree(self.root / "frontend" / "src")
        code, output = self._run("check")
        self.assertEqual(code, 2, output)
        self.assertIn("扫描目录不存在", output)


if __name__ == "__main__":
    unittest.main()
