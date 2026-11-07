"""平仓诊断探针的安全约束测试（不加载 openctp、不连接任何柜台）。

覆盖 B-009 收尾项：
- --account 必填，且 simnow 必须显式 --allow-simnow-session；
- flow 目录默认落系统临时目录，运行前清空残留 session 文件；
- 显式 flow 目录拒绝根目录（/、//）、空串、家目录、仓库根等危险路径；
- 退出时只清理本次创建的临时 flow 目录，用户显式指定目录不代删。
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
from pathlib import Path
from types import ModuleType

import pytest

_PROBE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ctp_probe" / "py_close_probe.py"


def _load_probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_py_close_probe_test", _PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


def test_account_is_required() -> None:
    """防误连：不指定 --account 必须被 argparse 拒绝。"""
    with pytest.raises(SystemExit) as exc:
        probe._parse_args([])
    assert exc.value.code == 2


def test_simnow_requires_explicit_session_allowance(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SimNow 同 UserID 登录会踢掉 trade_gateway：缺显式确认必须拒绝。"""
    with pytest.raises(SystemExit) as exc:
        probe._parse_args(["--account", "simnow"])
    assert exc.value.code == 2
    assert "--allow-simnow-session" in capsys.readouterr().err


def test_simnow_with_allowance_and_tts_parse_without_flag() -> None:
    assert probe._parse_args(["--account", "simnow", "--allow-simnow-session"]).account == "simnow"
    assert probe._parse_args(["--account", "tts"]).account == "tts"


def test_default_flow_dir_is_tempdir_and_empty() -> None:
    """默认 flow 目录必须在系统临时目录（不落仓库），且创建后为空。"""
    path, ephemeral = probe._prepare_flow_dir(None)
    flow = Path(path)
    try:
        assert ephemeral is True
        assert flow.is_dir()
        assert flow.parent == Path(os.path.realpath(tempfile.gettempdir()))
        assert list(flow.iterdir()) == []
    finally:
        probe._cleanup_flow_dir(path, ephemeral)


def test_prepare_flow_dir_removes_stale_session_files(tmp_path: Path) -> None:
    """残留 flow/session 会让 CTP Init 挂起：运行前必须清空重建。"""
    flow = tmp_path / "flow_td_close_probe"
    flow.mkdir()
    (flow / "session.bin").write_bytes(b"stale")
    (flow / "nested").mkdir()

    result, ephemeral = probe._prepare_flow_dir(str(flow))

    assert Path(result) == flow.resolve()
    assert ephemeral is False
    assert Path(result).is_dir()
    assert list(Path(result).iterdir()) == []


def test_cleanup_flow_dir_removes_ephemeral_directory() -> None:
    """默认临时目录在探针退出（finally）时必须清理。"""
    path, ephemeral = probe._prepare_flow_dir(None)
    assert ephemeral is True
    assert Path(path).is_dir()

    probe._cleanup_flow_dir(path, ephemeral)

    assert not Path(path).exists()


def test_cleanup_flow_dir_keeps_user_specified_directory(tmp_path: Path) -> None:
    """用户显式 --flow-dir 只清空重建，退出时不代删。"""
    flow = tmp_path / "explicit_flow"
    path, ephemeral = probe._prepare_flow_dir(str(flow))
    assert ephemeral is False

    probe._cleanup_flow_dir(path, ephemeral)

    assert Path(path).is_dir()


@pytest.mark.parametrize("raw", ["/", "//"])
def test_prepare_flow_dir_rejects_root(raw: str) -> None:
    """--flow-dir 指向文件系统根（含 //）时必须拒绝，避免 rmtree 误删。"""
    with pytest.raises(SystemExit):
        probe._prepare_flow_dir(raw)


def test_prepare_flow_dir_rejects_empty_string() -> None:
    """空串不得悄悄回落到临时目录，否则操作者误以为用了显式目录。"""
    with pytest.raises(SystemExit):
        probe._prepare_flow_dir("")


def test_prepare_flow_dir_rejects_home_directory() -> None:
    """家目录是典型误删目标，必须拒绝。"""
    with pytest.raises(SystemExit):
        probe._prepare_flow_dir(os.path.expanduser("~"))


def test_prepare_flow_dir_rejects_repo_root() -> None:
    """仓库根及其祖先必须拒绝。"""
    with pytest.raises(SystemExit):
        probe._prepare_flow_dir(probe._REPO_ROOT)


def test_prepare_flow_dir_rejects_sensitive_ancestor() -> None:
    """仓库根/家目录的祖先同样危险（一次 rmtree 会清掉整片数据）。"""
    with pytest.raises(SystemExit):
        probe._prepare_flow_dir(str(Path(probe._REPO_ROOT).parent))
