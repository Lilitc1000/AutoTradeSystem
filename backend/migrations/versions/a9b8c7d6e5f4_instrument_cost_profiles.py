"""品种成本配置版本表 + 常用品种 EXCHANGE_DEFAULT seed（Wave RC-B1/B2）

Revision ID: a9b8c7d6e5f4
Revises: c7d8e9f0a1b2
Create Date: 2026-11-21

只新增 ``instrument_cost_profiles``，不改既有表。口径（设计 §8 + 用户确认）：

- ``(symbol, effective_from)`` 唯一，新增费率只插新版本，不覆盖旧行；
- 交易所标准 + 0.01 元/手、保证金默认交易所标准不加收、滑点默认 NONE；
  当前 seed 的保证金取 registry/catalog 现有近似值（note 标注待校准），不是已校准的券商值；
- ``source`` 只允许 EXCHANGE_DEFAULT / EXCHANGE_RULE / BROKER_SETTLEMENT / MANUAL，
  不存在 LEGACY / LEGACY_SEED，也不写旧 10 元 / 1 tick 默认；
- **B2 第一版 seed**：常用/主力品种的品种级基础费率，``effective_from=2020-01-01``
  （**回溯基准，不是历史逐日精确费率；仅用于相对比较/第一版回测**），
  ``source=EXCHANGE_DEFAULT``；按 symbol 建版本，**不拆合约**，合约/月份/临近交割
  例外只写入 ``note``、不参与计算；合约级拆分留给后续批次；
- **全品种近似补种（2026-11-21）**：除上述已确认品种外，按
  ``common/instrument_registry.py::known_symbols()`` 为每个 registry 品种补一条
  ``source=MANUAL`` 近似 profile（``note`` 明示“近似，不是逐合约官方标准”）；
  手续费方向为“交易所标准 + 0.01 元/手”：商品默认 3 元/手（开/平昨/平今同），
  股指按额 0.000023（平今 0.00023）、国债 3 元/手（平今 0），保证金取
  registry/catalog 近似值。**不得把这些近似行标成 EXCHANGE_DEFAULT**；
- 只有缺乘数/交易所/有效保证金等无法形成 profile 的品种才跳过（运行时仍
  fail-closed：COST_PROFILE_NOT_FOUND / COST_PROFILE_INCOMPLETE）；
- 保证金沿用 ``common/instrument_registry.py`` 的有效值（``_SPECS`` 优先，其次
  ``instrument_catalog.json``；note 已标注待交易所/结算单校准），不在此处另造数字；
- catalog 的小写品种（如 ``lc/si/ps/sc``）随 registry 一起补近似行；大写
  ``LC/SI/PS/SC`` 不在 registry，不 seed；
- **已应用/已 stamp 的库不会自动补 seed**：部署后执行
  ``PYTHONPATH=src python3 scripts/data/seed_cost_profiles.py`` 幂等补行
  （``ON CONFLICT (symbol, effective_from) DO NOTHING``，不覆盖已有版本）。

降级：直接删表（seed 与管理员的版本一并丢失，需重跑 upgrade 或重建）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

from futures_trading.common.instrument_registry import get_instrument, known_symbols
from futures_trading.trading.domain.model.instrument import Exchange

revision: str = "a9b8c7d6e5f4"
down_revision: str | None = "c7d8e9f0a1b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEED_EFFECTIVE_FROM = date(2020, 1, 1)

# 官方费率/业务参数页（note 必须可追溯；保证金校准前只用于估算/相对比较）。
SHFE_FEE_URL = "https://www.shfe.com.cn/reports/businessdata/feeandcharges"
CZCE_FEE_URL = "https://www.czce.com.cn/cn/jysfw/hyfw/sfbz/H077004002017index_1.htm"
CFFEX_FEE_URL = "http://www.cffex.com.cn/cn/zjssf/20240701/39212.html"
# DCE 官方首页仅作入口；具体品种费率公告链接待补，note 如实标注，不伪造公告 URL。
DCE_FEE_URL = "https://www.dce.com.cn/"
_DCE_SOURCE_NOTE = f"交易所标准来源：{DCE_FEE_URL}（公告/业务参数；具体公告链接待补）"

_MARGIN_NOTE = "保证金沿用当前 registry 近似值，待交易所/结算单校准。"

# 生效日回溯说明：seed 只表达“第一版可用基准”，不是对历史逐日费率的还原。
# 早期区间回测只能用于相对比较（同一基准下的策略/参数对比），不得对外宣称
# 与当年实盘逐笔一致；校准来源（BROKER_SETTLEMENT）到位后插新版本覆盖。
_BACKFILL_NOTE = (
    "回溯基准（effective_from=2020-01-01）：不是历史逐日精确费率，"
    "仅用于相对比较/第一版回测；校准后插新版本覆盖。"
)

# 品种级 seed（不含合约维度）。数值均为交易所基准的品种级近似，例外见 note。
SEED_PROFILES: tuple[dict[str, object], ...] = (
    # ---- SHFE 螺纹钢/热卷：按成交额 0.0001，1/5/10 与非 1/5/10 合约例外仅记 note ----
    {
        "symbol": "rb",
        "exchange": "SHFE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{SHFE_FEE_URL}；"
            "RB 1/5/10 合约与非 1/5/10 合约的手续费/平今规则不同，"
            "本行为品种级基准，合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "hc",
        "exchange": "SHFE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{SHFE_FEE_URL}；"
            "HC 1/5/10 合约与非 1/5/10 合约的手续费/平今规则不同，"
            "本行为品种级基准，合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    # ---- SHFE 铜：开/平昨 0.00005，平今 0.0001 ----
    {
        "symbol": "cu",
        "exchange": "SHFE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.00005"),
        "close_rate": Decimal("0.00005"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.00005"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{SHFE_FEE_URL}；"
            "CU 平今按 0.0001、平昨按 0.00005；特定合约（临近交割等）例外不参与计算；"
            + _MARGIN_NOTE
        ),
    },
    # ---- SHFE 白银：0.00001，AG 6/12 合约例外 ----
    {
        "symbol": "ag",
        "exchange": "SHFE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.00001"),
        "close_rate": Decimal("0.00001"),
        "close_today_rate": Decimal("0.00001"),
        "close_yesterday_rate": Decimal("0.00001"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{SHFE_FEE_URL}；"
            "AG 6/12 合约手续费按 0.00005，本行为品种级基准，合约例外不参与计算；"
            + _MARGIN_NOTE
        ),
    },
    # ---- SHFE 黄金：按手 10 元，平今 0；AU 6/12 合约例外 ----
    {
        "symbol": "au",
        "exchange": "SHFE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("10"),
        "close_per_lot": Decimal("10"),
        "close_today_per_lot": Decimal("0"),
        "close_yesterday_per_lot": Decimal("10"),
        "margin_exchange_rate": Decimal("0.09"),
        "note": (
            f"交易所标准来源：{SHFE_FEE_URL}；"
            "AU 6/12 合约手续费按 20 元/手，本行为品种级基准，合约例外不参与计算；"
            + _MARGIN_NOTE
        ),
    },
    # ---- DCE 铁矿石/焦炭/焦煤/豆粕/豆油 ----
    {
        "symbol": "i",
        "exchange": "DCE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.13"),
        "note": (
            f"{_DCE_SOURCE_NOTE}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "j",
        "exchange": "DCE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.00014"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.15"),
        "note": (
            f"{_DCE_SOURCE_NOTE}；"
            "J 平今按 0.00014、开/平昨按 0.0001，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "jm",
        "exchange": "DCE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.15"),
        "note": (
            f"{_DCE_SOURCE_NOTE}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "m",
        "exchange": "DCE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("1.5"),
        "close_per_lot": Decimal("1.5"),
        "close_today_per_lot": Decimal("1.5"),
        "close_yesterday_per_lot": Decimal("1.5"),
        "margin_exchange_rate": Decimal("0.10"),
        "note": (
            f"{_DCE_SOURCE_NOTE}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "y",
        "exchange": "DCE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("2.5"),
        "close_per_lot": Decimal("2.5"),
        "close_today_per_lot": Decimal("2.5"),
        "close_yesterday_per_lot": Decimal("2.5"),
        "margin_exchange_rate": Decimal("0.10"),
        "note": (
            f"{_DCE_SOURCE_NOTE}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    # ---- CZCE TA/MA/CF ----
    {
        "symbol": "TA",
        "exchange": "CZCE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("3"),
        "close_per_lot": Decimal("3"),
        "close_today_per_lot": Decimal("3"),
        "close_yesterday_per_lot": Decimal("3"),
        "margin_exchange_rate": Decimal("0.10"),
        "note": (
            f"交易所标准来源：{CZCE_FEE_URL}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "MA",
        "exchange": "CZCE",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.0001"),
        "close_rate": Decimal("0.0001"),
        "close_today_rate": Decimal("0.0001"),
        "close_yesterday_rate": Decimal("0.0001"),
        "margin_exchange_rate": Decimal("0.10"),
        "note": (
            f"交易所标准来源：{CZCE_FEE_URL}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "CF",
        "exchange": "CZCE",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("4.3"),
        "close_per_lot": Decimal("4.3"),
        "close_today_per_lot": Decimal("4.3"),
        "close_yesterday_per_lot": Decimal("4.3"),
        "margin_exchange_rate": Decimal("0.10"),
        "note": (
            f"交易所标准来源：{CZCE_FEE_URL}；"
            "品种级基准，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    # ---- CFFEX 股指：开/平昨 0.000023，平今 0.00023 ----
    {
        "symbol": "IF",
        "exchange": "CFFEX",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.000023"),
        "close_rate": Decimal("0.000023"),
        "close_today_rate": Decimal("0.00023"),
        "close_yesterday_rate": Decimal("0.000023"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "股指开/平昨按 0.000023、平今按 0.00023，特定合约例外不参与计算；"
            + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "IC",
        "exchange": "CFFEX",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.000023"),
        "close_rate": Decimal("0.000023"),
        "close_today_rate": Decimal("0.00023"),
        "close_yesterday_rate": Decimal("0.000023"),
        "margin_exchange_rate": Decimal("0.12"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "股指开/平昨按 0.000023、平今按 0.00023，特定合约例外不参与计算；"
            + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "IH",
        "exchange": "CFFEX",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.000023"),
        "close_rate": Decimal("0.000023"),
        "close_today_rate": Decimal("0.00023"),
        "close_yesterday_rate": Decimal("0.000023"),
        "margin_exchange_rate": Decimal("0.15"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "股指开/平昨按 0.000023、平今按 0.00023，特定合约例外不参与计算；"
            "保证金取自 common/instrument_catalog.json 的 0.15（registry 目录近似值）；"
            + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "IM",
        "exchange": "CFFEX",
        "commission_mode": "BY_NOTIONAL",
        "open_rate": Decimal("0.000023"),
        "close_rate": Decimal("0.000023"),
        "close_today_rate": Decimal("0.00023"),
        "close_yesterday_rate": Decimal("0.000023"),
        "margin_exchange_rate": Decimal("0.18"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "股指开/平昨按 0.000023、平今按 0.00023，特定合约例外不参与计算；"
            "保证金取自 common/instrument_catalog.json 的 0.18（registry 目录近似值）；"
            + _MARGIN_NOTE
        ),
    },
    # ---- CFFEX 国债：按手 3 元、平今 0；保证金取 registry/catalog 当前值 ----
    {
        "symbol": "T",
        "exchange": "CFFEX",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("3"),
        "close_per_lot": Decimal("3"),
        "close_today_per_lot": Decimal("0"),
        "close_yesterday_per_lot": Decimal("3"),
        "margin_exchange_rate": Decimal("0.03"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "国债开/平昨按 3 元/手、平今 0，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "TF",
        "exchange": "CFFEX",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("3"),
        "close_per_lot": Decimal("3"),
        "close_today_per_lot": Decimal("0"),
        "close_yesterday_per_lot": Decimal("3"),
        "margin_exchange_rate": Decimal("0.02"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "国债开/平昨按 3 元/手、平今 0，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "TS",
        "exchange": "CFFEX",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("3"),
        "close_per_lot": Decimal("3"),
        "close_today_per_lot": Decimal("0"),
        "close_yesterday_per_lot": Decimal("3"),
        "margin_exchange_rate": Decimal("0.01"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "国债开/平昨按 3 元/手、平今 0，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
    {
        "symbol": "TL",
        "exchange": "CFFEX",
        "commission_mode": "PER_LOT",
        "open_per_lot": Decimal("3"),
        "close_per_lot": Decimal("3"),
        "close_today_per_lot": Decimal("0"),
        "close_yesterday_per_lot": Decimal("3"),
        "margin_exchange_rate": Decimal("0.05"),
        "note": (
            f"交易所标准来源：{CFFEX_FEE_URL}；"
            "国债开/平昨按 3 元/手、平今 0，特定合约例外不参与计算；" + _MARGIN_NOTE
        ),
    },
)

# ---- 全品种近似补种（source=MANUAL，禁止冒充 EXCHANGE_DEFAULT） ----
APPROX_NOTE = (
    "全品种近似 seed（近似，不是逐合约官方标准）；交易所标准未逐项核实；"
    "合约例外未展开；保证金用 catalog 近似"
)
_CFFEX_INDEX_SYMBOLS = frozenset({"IF", "IC", "IH", "IM"})


def _approx_profile(symbol: str) -> tuple[dict[str, object] | None, str | None]:
    """生成单品种近似 profile；返回 ``(profile, 跳过原因)``。

    保证金取 registry/catalog 有效值；缺失/越界则跳过并回报，不编造数字。
    手续费方向为“交易所标准 + 0.01 元/手”的近似，不逐合约展开。
    """
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return None, "registry 缺交易所/乘数元数据"
    margin = instrument.margin_rate
    if not (Decimal("0") < margin <= Decimal("1")):
        return None, f"保证金率不可用（{margin}）"
    exchange = instrument.exchange
    row: dict[str, object] = {
        "symbol": symbol,
        "exchange": exchange.value,
        "margin_exchange_rate": margin,
        "source": "MANUAL",
        "note": f"{APPROX_NOTE}；保证金取 registry/catalog 的 {margin}（未逐项核实）。",
    }
    if exchange is Exchange.CFFEX and symbol.upper() in _CFFEX_INDEX_SYMBOLS:
        row.update(
            {
                "commission_mode": "BY_NOTIONAL",
                "open_rate": Decimal("0.000023"),
                "close_rate": Decimal("0.000023"),
                "close_today_rate": Decimal("0.00023"),
                "close_yesterday_rate": Decimal("0.000023"),
            }
        )
    elif exchange is Exchange.CFFEX:
        # 国债：开/平昨 3 元/手、平今 0。
        row.update(
            {
                "commission_mode": "PER_LOT",
                "open_per_lot": Decimal("3"),
                "close_per_lot": Decimal("3"),
                "close_today_per_lot": Decimal("0"),
                "close_yesterday_per_lot": Decimal("3"),
            }
        )
    else:
        # 商品默认 3 元/手，开/平昨/平今同价。
        row.update(
            {
                "commission_mode": "PER_LOT",
                "open_per_lot": Decimal("3"),
                "close_per_lot": Decimal("3"),
                "close_today_per_lot": Decimal("3"),
                "close_yesterday_per_lot": Decimal("3"),
            }
        )
    return row, None


def approximate_profiles() -> tuple[list[dict[str, object]], list[str]]:
    """为 registry 中未被 ``SEED_PROFILES`` 覆盖的品种生成近似 profile。

    返回 ``(profiles, 无法形成 profile 的说明列表)``；调用方必须回报跳过的品种。
    """
    seeded = {str(profile["symbol"]) for profile in SEED_PROFILES}
    profiles: list[dict[str, object]] = []
    unavailable: list[str] = []
    for symbol in known_symbols():
        if symbol in seeded:
            continue
        profile, reason = _approx_profile(symbol)
        if profile is None:
            unavailable.append(f"{symbol}: {reason}")
        else:
            profiles.append(profile)
    return profiles, unavailable


# seed 行的公共列（source/滑点/版本/券商加收按 §4.3 默认口径）。
_SEED_DEFAULTS: dict[str, object] = {
    "effective_from": SEED_EFFECTIVE_FROM,
    "broker_per_lot_fee": Decimal("0.01"),
    "slippage_mode": "NONE",
    "slippage_value": Decimal("0"),
    "source": "EXCHANGE_DEFAULT",
    "version": 1,
}

_SEED_COLUMNS = (
    "symbol",
    "effective_from",
    "exchange",
    "commission_mode",
    "open_per_lot",
    "open_rate",
    "close_per_lot",
    "close_rate",
    "close_today_per_lot",
    "close_today_rate",
    "close_yesterday_per_lot",
    "close_yesterday_rate",
    "broker_per_lot_fee",
    "margin_exchange_rate",
    "slippage_mode",
    "slippage_value",
    "source",
    "version",
    "note",
)

_DEFAULTS_BY_COLUMN: dict[str, object] = {
    "open_per_lot": Decimal("0"),
    "open_rate": Decimal("0"),
    "close_per_lot": Decimal("0"),
    "close_rate": Decimal("0"),
    "close_today_per_lot": None,
    "close_today_rate": None,
    "close_yesterday_per_lot": None,
    "close_yesterday_rate": None,
}


def _seed_row(profile: dict[str, object]) -> dict[str, object]:
    """展开单条 profile 为完整行（缺省列按契约默认值补 0/NULL）。"""
    row = {**_SEED_DEFAULTS, **_DEFAULTS_BY_COLUMN, **profile}
    note = str(row.get("note") or "").rstrip("。")
    row["note"] = f"{note}；{_BACKFILL_NOTE}" if note else _BACKFILL_NOTE
    return {column: row.get(column) for column in _SEED_COLUMNS}


def _seed_rows() -> list[dict[str, object]]:
    """展开已确认 seed + registry 全品种近似 profile（单一真相源）。"""
    approximate, _ = approximate_profiles()
    return [_seed_row(profile) for profile in (*SEED_PROFILES, *approximate)]


def upgrade() -> None:
    op.create_table(
        "instrument_cost_profiles",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("commission_mode", sa.String(length=24), nullable=False, server_default="PER_LOT"),
        sa.Column("open_per_lot", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("open_rate", sa.Numeric(10, 6), nullable=False, server_default="0"),
        sa.Column("close_per_lot", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("close_rate", sa.Numeric(10, 6), nullable=False, server_default="0"),
        sa.Column("close_today_per_lot", sa.Numeric(20, 8), nullable=True),
        sa.Column("close_today_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("close_yesterday_per_lot", sa.Numeric(20, 8), nullable=True),
        sa.Column("close_yesterday_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("broker_per_lot_fee", sa.Numeric(20, 8), nullable=False, server_default="0.01"),
        sa.Column("broker_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("min_commission_per_order", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("margin_exchange_rate", sa.Numeric(10, 6), nullable=False),
        sa.Column("margin_broker_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("margin_holiday_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("margin_holiday_multiplier", sa.Numeric(10, 6), nullable=False, server_default="1"),
        sa.Column("slippage_mode", sa.String(length=8), nullable=False, server_default="NONE"),
        sa.Column("slippage_value", sa.Numeric(20, 8), nullable=False, server_default="0"),
        sa.Column("source", sa.String(length=24), nullable=False, server_default="EXCHANGE_DEFAULT"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "symbol", "effective_from", name="uq_instrument_cost_profiles_symbol_effective_from"
        ),
        sa.CheckConstraint(
            "commission_mode IN ('PER_LOT','BY_NOTIONAL','PER_LOT_PLUS_NOTIONAL')",
            name="commission_mode",
        ),
        sa.CheckConstraint(
            "slippage_mode IN ('NONE','TICKS','BPS')",
            name="slippage_mode",
        ),
        sa.CheckConstraint(
            "source IN ('EXCHANGE_DEFAULT','EXCHANGE_RULE','BROKER_SETTLEMENT','MANUAL')",
            name="source",
        ),
        sa.CheckConstraint(
            "margin_exchange_rate > 0 AND margin_exchange_rate <= 1",
            name="margin_exchange_rate",
        ),
        sa.CheckConstraint(
            "margin_broker_rate IS NULL OR "
            "(margin_broker_rate > 0 AND margin_broker_rate <= 1 "
            "AND margin_broker_rate >= margin_exchange_rate)",
            name="margin_broker_rate",
        ),
        sa.CheckConstraint(
            "margin_holiday_rate IS NULL OR (margin_holiday_rate > 0 AND margin_holiday_rate <= 1)",
            name="margin_holiday_rate",
        ),
        sa.CheckConstraint(
            "margin_holiday_multiplier > 0",
            name="margin_holiday_multiplier",
        ),
        sa.CheckConstraint(
            "slippage_value >= 0 AND (slippage_mode <> 'NONE' OR slippage_value = 0)",
            name="slippage_value",
        ),
        sa.CheckConstraint(
            "broker_per_lot_fee >= 0", name="broker_per_lot_fee"
        ),
        sa.CheckConstraint(
            "open_per_lot >= 0 AND open_rate >= 0 AND close_per_lot >= 0 AND close_rate >= 0 "
            "AND (close_today_per_lot IS NULL OR close_today_per_lot >= 0) "
            "AND (close_today_rate IS NULL OR close_today_rate >= 0) "
            "AND (close_yesterday_per_lot IS NULL OR close_yesterday_per_lot >= 0) "
            "AND (close_yesterday_rate IS NULL OR close_yesterday_rate >= 0) "
            "AND (broker_rate IS NULL OR broker_rate >= 0) "
            "AND min_commission_per_order >= 0",
            name="rates_non_negative",
        ),
    )
    op.create_index(
        "ix_instrument_cost_profiles_symbol_effective_from",
        "instrument_cost_profiles",
        ["symbol", sa.text("effective_from DESC")],
    )

    # B2 第一版 seed：品种级 EXCHANGE_DEFAULT 基准；contract 例外只写 note。
    cost_profiles = sa.table(
        "instrument_cost_profiles",
        *[sa.column(column) for column in _SEED_COLUMNS],
    )
    op.bulk_insert(cost_profiles, _seed_rows())


def downgrade() -> None:
    # 历史库可能由 create_all 建表（仅唯一约束索引，无此显式索引），
    # 或已手工清理；用 IF EXISTS 保证降级可重入。
    op.execute(
        "DROP INDEX IF EXISTS ix_instrument_cost_profiles_symbol_effective_from"
    )
    op.drop_table("instrument_cost_profiles")
