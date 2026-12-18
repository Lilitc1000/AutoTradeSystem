"""fetch_tq 测试：TQ 数据保留主力连续序列标签，不伪造具体合约。"""

from __future__ import annotations

import pandas as pd

from scripts.data import fetch_tq


class TestContinuousLabel:
    def test_continuous_symbol_is_tq_series_label(self) -> None:
        assert fetch_tq._continuous_symbol("rb") == "KQ.m@SHFE.rb"

    def test_fetch_one_keeps_tq_label_not_specific_contract(self) -> None:
        """TQ 来源序列原样保留 ``KQ.m@...``，不得在导入时写成具体合约。"""
        timestamps = [
            pd.Timestamp("2026-01-05 01:00:00", tz="UTC").value,  # 北京 09:00
            pd.Timestamp("2026-01-05 13:00:00", tz="UTC").value,  # 北京 21:00
        ]

        class _Api:
            def get_kline_serial(self, *_args, **_kwargs):
                return pd.DataFrame(
                    {
                        "datetime": timestamps,
                        "open": [3500.0, 3510.0],
                        "high": [3501.0, 3511.0],
                        "low": [3499.0, 3509.0],
                        "close": [3500.5, 3510.5],
                        "volume": [10.0, 11.0],
                        "close_oi": [100.0, 101.0],
                    }
                )

        df = fetch_tq.fetch_one(_Api(), "rb", "1m")

        assert df is not None
        assert list(df["contract"]) == ["KQ.m@SHFE.rb", "KQ.m@SHFE.rb"]
        # series 与 contract 同为主力连续标签（TQ 不伪造具体合约）
        assert list(df["series"]) == ["KQ.m@SHFE.rb", "KQ.m@SHFE.rb"]
        assert list(df["source"]) == ["tq", "tq"]
        # 同时确认上一轮的按日期映射写入口已移除
        assert not hasattr(fetch_tq, "_map_contracts")
        assert not hasattr(fetch_tq, "_write_bars")
