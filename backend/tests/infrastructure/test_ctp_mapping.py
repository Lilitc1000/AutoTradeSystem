"""CTP 映射测试（纯函数，不依赖 openctp 库）。"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from futures_trading.common.market_data_dto import Tick
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.domain.model.order import OrderStatus
from futures_trading.trading.infrastructure.ctp import mapping, worker


class TestEnumMapping:
    def test_direction(self) -> None:
        assert mapping.direction_to_ctp(Direction.LONG) == "0"
        assert mapping.direction_to_ctp(Direction.SHORT) == "1"

    def test_offset(self) -> None:
        assert mapping.offset_to_ctp(Offset.OPEN) == "0"
        assert mapping.offset_to_ctp(Offset.CLOSE) == "1"

    def test_price_type(self) -> None:
        # CTP 编码反直觉：'1'=任意价(市价) '2'=限价（夜盘联调 79 号错误实锤）
        assert mapping.price_type_to_ctp(PriceType.LIMIT) == "2"
        assert mapping.price_type_to_ctp(PriceType.MARKET) == "1"

    def test_ctp_status_to_domain(self) -> None:
        assert mapping.ctp_to_order_status("0") is OrderStatus.FILLED
        assert mapping.ctp_to_order_status("1") is OrderStatus.PARTIAL
        assert mapping.ctp_to_order_status("2") is OrderStatus.SUBMITTED
        # 3/5 是过渡回报，不能直接置 CANCELLED；真正撤单是 4
        assert mapping.ctp_to_order_status("3") is OrderStatus.SUBMITTED
        assert mapping.ctp_to_order_status("5") is OrderStatus.SUBMITTED
        assert mapping.ctp_to_order_status("4") is OrderStatus.CANCELLED
        # 报单被拒绝优先于状态位
        assert mapping.ctp_to_order_status("2", "4") is OrderStatus.REJECTED

    def test_status_5_after_cancel_request_is_cancelled(self) -> None:
        """已发撤单请求后 SimNow 撤单终态 5 → CANCELLED；3 仍是过渡。"""
        assert mapping.ctp_to_order_status("5", "3", pending_cancel=True) is OrderStatus.CANCELLED
        assert mapping.ctp_to_order_status("3", "3", pending_cancel=True) is OrderStatus.SUBMITTED
        # 未发撤单的实时回报：3/5 保持过渡态语义（SUBMITTED），不能臆测撤单
        assert mapping.ctp_to_order_status("5", "3") is OrderStatus.SUBMITTED

    def test_authoritative_snapshot_status_5_submit_3_is_cancelled(self) -> None:
        """柜台 ReqQryOrder 快照 5/3（撤单终态）→ CANCELLED。

        3/3 仍是已接受挂单；5/5 等非明确组合保守保持 SUBMITTED。
        """
        assert mapping.ctp_to_order_status("5", "3", authoritative=True) is OrderStatus.CANCELLED
        assert mapping.ctp_to_order_status("3", "3", authoritative=True) is OrderStatus.SUBMITTED
        assert mapping.ctp_to_order_status("3", "5", authoritative=True) is OrderStatus.SUBMITTED
        assert mapping.ctp_to_order_status("5", "5", authoritative=True) is OrderStatus.SUBMITTED


class TestRejectReasonMapping:
    """任何拒单路径都必须产出可读、非空原因。"""

    def test_status_msg_preferred(self) -> None:
        assert (
            mapping.reject_reason_from_ctp({"StatusMsg": "持仓不足", "OrderStatus": "2", "OrderSubmitStatus": "4"})
            == "持仓不足"
        )

    def test_empty_status_msg_uses_status_codes(self) -> None:
        reason = mapping.reject_reason_from_ctp({"StatusMsg": "", "OrderStatus": "2", "OrderSubmitStatus": "4"})
        assert reason.startswith(mapping.REJECT_REASON_FALLBACK_PREFIX)
        assert "OrderStatus=2" in reason
        assert "OrderSubmitStatus=4" in reason
        assert mapping.is_placeholder_reject_reason(reason)

    def test_empty_payload_still_non_empty(self) -> None:
        reason = mapping.reject_reason_from_ctp({})
        assert reason == f"{mapping.REJECT_REASON_FALLBACK_PREFIX}）"
        assert mapping.is_placeholder_reject_reason(reason)

    def test_real_reason_is_not_placeholder(self) -> None:
        assert not mapping.is_placeholder_reject_reason("资金不足")
        assert mapping.is_placeholder_reject_reason(None)
        assert mapping.is_placeholder_reject_reason("")

    def test_error_reason_without_message(self) -> None:
        reason = mapping.ctp_error_reason("CTP 报单错误", 42, "")
        assert "42" in reason
        assert "未提供错误信息" in reason
        assert not reason.rstrip().endswith(":")

    def test_error_reason_without_code(self) -> None:
        reason = mapping.ctp_error_reason("CTP 报单错误", None, "资金不足")
        assert reason == "CTP 报单错误: 资金不足"

    def test_status_msg_sanitized_to_single_bounded_line(self) -> None:
        raw = "\x1b[31m资金\x00不足\x1b[0m\n\t请检查\t持仓  " + "x" * 500
        reason = mapping.reject_reason_from_ctp({"StatusMsg": raw})
        assert "\x1b" not in reason and "\x00" not in reason
        assert "\n" not in reason and "\t" not in reason
        assert "资金 不足" in reason
        assert reason.endswith("…")
        assert len(reason) == mapping._CTP_TEXT_MAX_LEN

    def test_error_reason_sanitized_preserving_code_label(self) -> None:
        reason = mapping.ctp_error_reason("CTP 报单错误", 31, "Error: boom\nTraceback: x\x07")
        assert reason.startswith("CTP 报单错误 31: ")
        assert "Error: boom Traceback: x" in reason
        assert "\n" not in reason and "\x07" not in reason


class TestCommandMapping:
    def test_market_open_long(self) -> None:
        command = OrderCommand(
            instance_id="i1",
            contract="rb2510",
            symbol="rb",
            direction=Direction.LONG,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal("2")),
            price_type=PriceType.MARKET,
        )
        ctp = mapping.command_to_ctp_input(command)
        assert ctp["Direction"] == "0"
        assert ctp["CombOffsetFlag"] == "0"
        assert ctp["OrderPriceType"] == "1"  # CTP: '1'=任意价(市价)
        assert ctp["VolumeTotalOriginal"] == 2
        assert ctp["LimitPrice"] == 0.0

    def test_limit_close_short(self) -> None:
        command = OrderCommand(
            instance_id="i1",
            contract="rb2510",
            symbol="rb",
            direction=Direction.SHORT,
            offset=Offset.CLOSE,
            quantity=Quantity(Decimal("3")),
            price_type=PriceType.LIMIT,
            limit_price=Price(Decimal("3456.5")),
        )
        ctp = mapping.command_to_ctp_input(command)
        assert ctp["Direction"] == "1"
        assert ctp["CombOffsetFlag"] == "1"
        assert ctp["OrderPriceType"] == "2"  # CTP: '2'=限价（编码反直觉）
        assert ctp["LimitPrice"] == 3456.5


class TestReportMapping:
    def test_trade_field_to_fill(self) -> None:
        """真实 CThostFtdcTradeField 无 Commission，来源必须是 missing。"""
        fill = mapping.ctp_trade_to_fill(
            {
                "InstrumentID": "rb2510",
                "Direction": "0",
                "OffsetFlag": "0",
                "Volume": "2",
                "Price": "3500.5",
                "TradeID": "T1",
                "TradeDate": "20261103",
                "OrderRef": "R1",
                "TradeTime": "09:35:00",
            }
        )
        assert fill["contract"] == "rb2510"
        assert fill["direction"] == "LONG"
        assert fill["quantity"] == Decimal("2")
        assert fill["price"] == Decimal("3500.5")
        assert fill["commission"] == Decimal("0")
        assert fill["commission_source"] == mapping.COMMISSION_SOURCE_MISSING
        assert fill["trade_id"] == "T1"
        assert fill["trade_date"] == "20261103"
        assert fill["ts"] == "09:35:00"

    def test_missing_commission_marked_not_silent_zero(self) -> None:
        """柜台未返回 Commission 时金额为 0，但来源必须标记 missing。"""
        fill = mapping.ctp_trade_to_fill(
            {
                "InstrumentID": "rb2510",
                "Direction": "0",
                "OffsetFlag": "0",
                "Volume": "2",
                "Price": "3500.5",
                "TradeID": "T2",
            }
        )
        assert fill["commission"] == Decimal("0")
        assert fill["commission_source"] == mapping.COMMISSION_SOURCE_MISSING

    def test_zero_commission_marked_ctp_zero(self) -> None:
        """防御分支：上游显式给 0 与字段缺失区分（真实 CTP 不提供该字段）。"""
        fill = mapping.ctp_trade_to_fill(
            {
                "InstrumentID": "rb2510",
                "Volume": "1",
                "Price": "3500",
                "Commission": "0",
                "TradeID": "T3",
            }
        )
        assert fill["commission"] == Decimal("0")
        assert fill["commission_source"] == mapping.COMMISSION_SOURCE_CTP_ZERO

    def test_invalid_commission_marked_invalid(self) -> None:
        """防御分支：上游显式给非法值（真实 CTP 不提供该字段）。"""
        fill = mapping.ctp_trade_to_fill(
            {
                "InstrumentID": "rb2510",
                "Volume": "1",
                "Price": "3500",
                "Commission": "not-a-number",
                "TradeID": "T4",
            }
        )
        assert fill["commission"] == Decimal("0")
        assert fill["commission_source"] == mapping.COMMISSION_SOURCE_INVALID

    def test_worker_trade_fields_exclude_commission(self) -> None:
        """CThostFtdcTradeField 没有 Commission，裁剪列表不得包含它。"""
        assert "Commission" not in worker._TRADE_FIELDS
        snapshot = worker._snapshot(SimpleNamespace(Commission=12.3), worker._TRADE_FIELDS)
        assert "Commission" not in snapshot

    def test_worker_position_fields_include_position_profit(self) -> None:
        """§7.5：逐持仓 PositionProfit 是浮盈浮亏的柜台权威来源。"""
        assert "PositionProfit" in worker._POSITION_FIELDS
        snapshot = worker._snapshot(
            SimpleNamespace(
                InstrumentID="rb2701",
                Position="2",
                PositionCost="70000",
                PositionProfit="-120.5",
            ),
            worker._POSITION_FIELDS,
        )
        assert snapshot["PositionProfit"] == "-120.5"
        assert snapshot["PositionCost"] == "70000"
        # 柜台未提供该字段时 snapshot 不补键、不伪造 0（API 侧走 DERIVED/null）。
        missing = worker._snapshot(
            SimpleNamespace(InstrumentID="rb2701", Position="2"),
            worker._POSITION_FIELDS,
        )
        assert "PositionProfit" not in missing

    def test_depth_to_tick(self) -> None:
        tick = mapping.ctp_depth_to_tick(
            {
                "LastPrice": "3501.0",
                "Volume": "12345",
                "OpenInterest": "999",
                "BidPrice1": "3500.0",
                "AskPrice1": "3502.0",
                "UpdateTime": "09:35:00",
                "UpdateMillisec": 500,
            },
            symbol="rb",
        )
        assert isinstance(tick, Tick)
        assert tick.symbol == "rb"
        assert Decimal(tick.last_price) == Decimal("3501.0")
        assert Decimal(tick.volume) == Decimal("12345")
        assert tick.ts.tzinfo is None  # CTP 时间是本地无时区


class TestOffsetMapping:
    """SHFE 平今/平昨映射（日盘 10-20 补）。"""

    def test_close_today_and_yesterday_flags(self) -> None:
        assert mapping.offset_to_ctp(Offset.OPEN) == "0"
        assert mapping.offset_to_ctp(Offset.CLOSE_TODAY) == "3"  # SHFE 平今
        assert mapping.offset_to_ctp(Offset.CLOSE_YESTERDAY) == "1"  # SHFE 平昨
        assert mapping.offset_to_ctp(Offset.CLOSE) == "1"  # 通用平仓


class TestRealDepthMarketDataField:
    """用真实 CThostFtdcDepthMarketDataField 覆盖多档与昨结算。

    手工 dict 可能包含 CTP 结构体实际不存在的字段，造成“字段已补”的假绿；
    本测试按真实 SWIG 结构体赋值 → worker._snapshot → mapping 全链路验证。
    """

    def test_real_field_carries_pre_settlement_and_five_level_depth(self) -> None:
        md_api = pytest.importorskip("openctp_ctp.thostmduserapi")
        field = md_api.CThostFtdcDepthMarketDataField()
        field.InstrumentID = "rb2701"
        field.UpdateTime = "09:35:00"
        field.UpdateMillisec = 500
        field.LastPrice = 3501.0
        field.Volume = 12345
        field.OpenInterest = 999.0
        field.PreSettlementPrice = 3480.0
        field.PreClosePrice = 3475.0
        field.OpenPrice = 3490.0
        field.HighestPrice = 3520.0
        field.LowestPrice = 3460.0
        field.AveragePrice = 3495.5
        field.BidPrice1 = 3500.0
        field.BidPrice2 = 3499.0
        field.BidPrice3 = 3498.0
        field.BidPrice4 = 3497.0
        field.BidPrice5 = 3496.0
        field.BidVolume1 = 11
        field.BidVolume2 = 12
        field.BidVolume3 = 13
        field.BidVolume4 = 14
        field.BidVolume5 = 15
        field.AskPrice1 = 3502.0
        field.AskPrice2 = 3503.0
        field.AskPrice3 = 3504.0
        field.AskPrice4 = 3505.0
        field.AskPrice5 = 3506.0
        field.AskVolume1 = 21
        field.AskVolume2 = 22
        field.AskVolume3 = 23
        field.AskVolume4 = 24
        field.AskVolume5 = 25

        snapshot = worker._snapshot(field, worker._FIELDS)
        assert snapshot["PreSettlementPrice"] == "3480.0"
        assert snapshot["PreClosePrice"] == "3475.0"
        assert snapshot["OpenPrice"] == "3490.0"
        assert snapshot["HighestPrice"] == "3520.0"
        assert snapshot["LowestPrice"] == "3460.0"
        assert snapshot["AveragePrice"] == "3495.5"
        assert snapshot["BidPrice5"] == "3496.0"
        assert snapshot["AskVolume5"] == "25"

        tick = mapping.ctp_depth_to_tick(snapshot, symbol="rb")
        payload = mapping.tick_to_payload(tick)

        assert tick.pre_settlement == Decimal("3480.0")
        assert tick.pre_close == Decimal("3475.0")
        assert tick.open_price == Decimal("3490.0")
        assert tick.high_price == Decimal("3520.0")
        assert tick.low_price == Decimal("3460.0")
        assert tick.average_price == Decimal("3495.5")
        assert payload["pre_settlement"] == "3480.0"
        assert payload["pre_close"] == "3475.0"
        assert payload["bids"] == [
            ["3500.0", "11"],
            ["3499.0", "12"],
            ["3498.0", "13"],
            ["3497.0", "14"],
            ["3496.0", "15"],
        ]
        assert payload["asks"] == [
            ["3502.0", "21"],
            ["3503.0", "22"],
            ["3504.0", "23"],
            ["3505.0", "24"],
            ["3506.0", "25"],
        ]
