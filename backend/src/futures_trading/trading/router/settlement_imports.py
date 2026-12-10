"""结算单导入路由：归一化 / CTP / CSV / 自动识别四个 POST。

从 ``trading.py`` 原样迁出，路径、method、鉴权与错误码不变。仅管理员可导入；
``settlement_imports`` 不持有 ``database`` 全局，DB patch 点仍是
``trading_shared.database``。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.settlement import (
    SettlementPosition,
    SettlementTooLargeError,
    build_ctp_document,
    build_document,
    import_settlement,
    parse_ctp_settlement,
    parse_settlement_auto,
    parse_settlement_csv,
)
from ..application.strategy import record_audit
from ..infrastructure.persistence.models import TradeAccount
from .auth import CurrentUser
from .trading_shared import _api_error, _is_admin, _session

router = APIRouter()


async def _import_settlement_or_422(**params: Any) -> dict[str, Any]:
    """导入结算单；方向未知等校验失败映射为 422，避免裸 DomainError 变成 500。"""
    try:
        return await import_settlement(**params)
    except ValidationError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_INVALID",
            str(exc),
            account_id=params.get("account_id"),
        ) from exc


class SettlementPositionIn(BaseModel):
    contract: str = Field(min_length=1, max_length=32)
    direction: str = Field(pattern="^(LONG|SHORT|买|卖)$")
    quantity: Decimal
    avg_price: Decimal | None = None


class SettlementCtpIn(BaseModel):
    text: str = Field(min_length=1)
    # 新导入必须显式归属账号，禁止再写 NULL/跨账号 diff 的结算行。
    account_id: int = Field(description="结算单所属交易账号（必填）")
    source: str = Field(default="ctp", min_length=1, max_length=32)


class SettlementCsvIn(BaseModel):
    text: str = Field(min_length=1)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    date: datetime | None = None
    source: str = Field(default="broker", min_length=1, max_length=32)


class SettlementImportIn(BaseModel):
    date: datetime
    source: str = Field(min_length=1, max_length=32)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    positions: list[SettlementPositionIn] = Field(default_factory=list)
    equity: Decimal | None = None
    cash: dict[str, Decimal] = Field(default_factory=dict)


class SettlementAutoIn(BaseModel):
    """C20 import-auto：前端读取文件文本后提交，不做 multipart。"""

    text: str = Field(min_length=1)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    source: str | None = Field(default=None, min_length=1, max_length=32)
    date: datetime | None = None


async def _ensure_account_exists(account_id: int) -> None:
    async with _session() as session:
        if await session.get(TradeAccount, account_id) is None:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")


async def _require_account_or_404(account_id: int) -> None:
    async with _session() as session:
        if await session.get(TradeAccount, account_id) is None:
            raise _api_error(
                404,
                "ACCOUNT_NOT_FOUND",
                f"交易账号 {account_id} 不存在",
                account_id=account_id,
            )


@router.post("/settlements/import")
async def import_settlement_file(payload: SettlementImportIn, user: CurrentUser) -> dict[str, object]:
    """导入归一化结算单并做持仓对账（M4-E-C；仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    positions = [
        SettlementPosition(
            contract=item.contract,
            direction=item.direction,
            quantity=item.quantity,
            avg_price=item.avg_price,
        )
        for item in payload.positions
    ]
    if not positions and payload.equity is None and not payload.cash:
        # INV-S2-06：整体无资金且无持仓不落结算行、不落 document。
        raise _api_error(
            422,
            "SETTLEMENT_FORMAT_UNRECOGNIZED",
            "结算单未识别到资金或持仓",
            account_id=payload.account_id,
        )
    await _ensure_account_exists(payload.account_id)
    result = await _import_settlement_or_422(
        date=payload.date,
        source=payload.source,
        account_id=payload.account_id,
        positions=positions,
        equity=payload.equity,
        cash=payload.cash,
        document=build_document(
            positions=positions,
            equity=payload.equity,
            cash=payload.cash,
            parse_status="raw_missing",
        ),
    )
    await record_audit(
        "settlement.import",
        user.username,
        {
            "date": result["date"],
            "source": result["source"],
            "ok": result["ok"],
            "position_diffs": len(result["position_diffs"]),
        },
    )
    return result


@router.post("/settlements/import-ctp")
async def import_settlement_ctp(payload: SettlementCtpIn, user: CurrentUser) -> dict[str, object]:
    """导入 CTP/期货公司标准文本结算单（仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    try:
        parsed = parse_ctp_settlement(payload.text)
    except SettlementTooLargeError as exc:
        raise _api_error(
            422, "SETTLEMENT_TOO_LARGE", str(exc), account_id=payload.account_id
        ) from exc
    except (ValidationError, ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"CTP 结算单解析失败：{exc}") from exc
    if parsed["equity"] is None and not parsed["positions"]:
        raise HTTPException(status_code=422, detail="CTP 结算单未识别到资金或持仓")
    await _ensure_account_exists(payload.account_id)
    result = await _import_settlement_or_422(
        date=parsed["date"],
        source=payload.source,
        account_id=payload.account_id,
        positions=parsed["positions"],
        equity=parsed["equity"],
        cash=parsed["cash"],
        document=build_ctp_document(payload.text, parsed),
    )
    await record_audit(
        "settlement.import",
        user.username,
        {
            "date": result["date"],
            "source": result["source"],
            "ok": result["ok"],
            "position_diffs": len(result["position_diffs"]),
            "format": "ctp",
        },
    )
    return result


@router.post("/settlements/import-csv")
async def import_settlement_csv(payload: SettlementCsvIn, user: CurrentUser) -> dict[str, object]:
    """导入归一化结算 CSV（中文/英文表头；仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    try:
        groups = parse_settlement_csv(
            payload.text, default_date=payload.date, default_source=payload.source
        )
    except SettlementTooLargeError as exc:
        raise _api_error(
            422, "SETTLEMENT_TOO_LARGE", str(exc), account_id=payload.account_id
        ) from exc
    except (ValidationError, ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"结算 CSV 解析失败：{exc}") from exc
    if not groups:
        raise HTTPException(status_code=422, detail="结算 CSV 没有有效持仓行")
    await _ensure_account_exists(payload.account_id)
    results = []
    for group in groups:
        result = await _import_settlement_or_422(
            date=group["date"],
            source=group["source"],
            account_id=payload.account_id,
            positions=group["positions"],
            equity=group.get("equity"),
            document=build_document(
                positions=group["positions"],
                equity=group.get("equity"),
                raw_format="csv",
                raw_text=payload.text,
                parse_status="parsed",
            ),
        )
        results.append(result)
        await record_audit(
            "settlement.import",
            user.username,
            {
                "date": result["date"],
                "source": result["source"],
                "ok": result["ok"],
                "position_diffs": len(result["position_diffs"]),
            },
        )
    return {"imported": len(results), "results": results}


@router.post("/settlements/import-auto")
async def import_settlement_auto_api(
    payload: SettlementAutoIn, user: CurrentUser
) -> dict[str, object]:
    """自动识别 CTP/CSV 并导入结算单（仅管理员）。

    复用现有 CTP/CSV 解析与 ``import_settlement``（幂等覆盖、持仓对账、
    审计）；失败按契约返回 ``SETTLEMENT_EMPTY/FORMAT_UNRECOGNIZED/PARSE_FAILED``。
    不做 multipart：前端读取文件文本后提交本端点。
    """
    if not _is_admin(user):
        raise _api_error(403, "ADMIN_REQUIRED", "仅管理员可导入结算单")
    if not payload.text.strip():
        raise _api_error(422, "SETTLEMENT_EMPTY", "结算单内容为空")
    await _require_account_or_404(payload.account_id)
    try:
        parsed = parse_settlement_auto(
            payload.text,
            default_date=payload.date,
            default_source=payload.source,
        )
    except SettlementTooLargeError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_TOO_LARGE",
            str(exc),
            account_id=payload.account_id,
        ) from exc
    except (ValidationError, ValueError, ArithmeticError) as exc:
        raise _api_error(
            422,
            "SETTLEMENT_PARSE_FAILED",
            f"结算单解析失败：{exc}",
            account_id=payload.account_id,
        ) from exc
    if parsed is None:
        raise _api_error(
            422,
            "SETTLEMENT_FORMAT_UNRECOGNIZED",
            "无法识别结算单格式（支持 CTP 标准文本或归一化 CSV）",
            account_id=payload.account_id,
        )

    results: list[dict[str, object]] = []
    if parsed["format"] == "ctp":
        result = await _import_settlement_or_422(
            date=parsed["date"],
            source=payload.source or "ctp",
            account_id=payload.account_id,
            positions=parsed["positions"],
            equity=parsed["equity"],
            cash=parsed["cash"],
            document=build_ctp_document(payload.text, parsed),
        )
        results.append(result)
        await record_audit(
            "settlement.import",
            user.username,
            {
                "date": result["date"],
                "source": result["source"],
                "ok": result["ok"],
                "position_diffs": len(result["position_diffs"]),
                "format": "ctp",
            },
        )
    else:
        for group in parsed["groups"]:
            result = await _import_settlement_or_422(
                date=group["date"],
                source=group["source"],
                account_id=payload.account_id,
                positions=group["positions"],
                equity=group.get("equity"),
                document=build_document(
                    positions=group["positions"],
                    equity=group.get("equity"),
                    raw_format="csv",
                    raw_text=payload.text,
                    parse_status="parsed",
                ),
            )
            results.append(result)
            await record_audit(
                "settlement.import",
                user.username,
                {
                    "date": result["date"],
                    "source": result["source"],
                    "ok": result["ok"],
                    "position_diffs": len(result["position_diffs"]),
                    "format": "csv",
                },
            )
    return {
        "imported": len(results),
        "format": parsed["format"],
        "results": results,
    }
