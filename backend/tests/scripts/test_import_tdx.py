"""TDX 导入 contract 规范化测试（F-105）：真实合约小写、L7/L8 保留 L 标识。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from futures_trading.trading.domain.model.instrument import is_contract_of
from scripts.data import import_tdx


def _write_lc1(path: Path, moment: datetime, price: float, volume: int) -> None:
    """写入单根 .lc1（32 字节定长，与通达信本地导出格式一致）。"""
    arr = np.zeros(1, dtype=import_tdx.LC1_DTYPE)
    arr[0] = (
        (moment.year - 2004) * 2048 + moment.month * 100 + moment.day,
        moment.hour * 60 + moment.minute,
        price,
        price,
        price,
        price,
        0.0,
        volume,
        0,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    arr.tofile(path)


@pytest.fixture
def tdx_src(tmp_path: Path) -> Path:
    """SHFE rb：具体合约 RB2701（大写文件名）+ 连续 RBL8。"""
    _write_lc1(tmp_path / "minline" / "30#RBL8.lc1", datetime(2026, 10, 21, 9, 1), 3000, 100)
    _write_lc1(tmp_path / "minline" / "30#RB2701.lc1", datetime(2026, 10, 22, 9, 1), 3100, 200)
    return tmp_path


@pytest.fixture
def tdx_src_czce(tmp_path: Path) -> Path:
    """CZCE TA：品种代码本身大写，contract 仍按 F-105 统一小写。"""
    _write_lc1(tmp_path / "minline" / "28#TAL8.lc1", datetime(2026, 10, 21, 9, 1), 4800, 100)
    _write_lc1(tmp_path / "minline" / "28#TA2701.lc1", datetime(2026, 10, 22, 9, 1), 4900, 200)
    return tmp_path


class TestBuildSymbolContract:
    def test_specific_contract_uppercase_filename_written_lowercase(self, tdx_src: Path) -> None:
        df = import_tdx.build_symbol(tdx_src, "rb", "1m", "rb")

        assert df is not None
        contracts = set(df["contract"])
        assert "rb2701" in contracts
        assert "RB2701" not in contracts

    def test_continuous_contract_lowercased_but_keeps_l_marker(self, tdx_src: Path) -> None:
        df = import_tdx.build_symbol(tdx_src, "rb", "1m", "rb")

        assert df is not None
        contracts = set(df["contract"])
        assert "rbl8" in contracts
        assert "RBL8" not in contracts
        # 连续码只是可识别标签，绝不能被当成可交易真实合约
        assert not is_contract_of("rb", "rbl8")

    def test_czce_uppercase_symbol_contract_still_lowercase(self, tdx_src_czce: Path) -> None:
        df = import_tdx.build_symbol(tdx_src_czce, "TA", "1m", "TA")

        assert df is not None
        assert {"ta2701", "tal8"} <= set(df["contract"])
        assert is_contract_of("TA", "ta2701")
        assert not is_contract_of("TA", "tal8")


class TestCollectCandidatesContract:
    def test_candidate_contract_column_normalized(self, tdx_src: Path) -> None:
        """day 锚定路径也走 collect_candidates，contract 列同样必须小写。"""
        candidates = import_tdx.collect_candidates(tdx_src, "rb", "1m")

        assert set(candidates) == {"RBL8", "RB2701"}  # 内部候选键保留文件名形态
        for name, df in candidates.items():
            assert set(df["contract"]) == {name.lower()}
