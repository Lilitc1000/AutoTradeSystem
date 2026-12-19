/** 实例监控展示纯函数：行粒度、declared=false 未声明、统计与事件排序。 */

import { describe, expect, it } from "vitest";
import type { InstanceStateResponse, StrategyInstance, StrategyStateEvent, SymbolState } from "../src/api/strategies";
import {
  barBlockedReasonText,
  barSourceAlertText,
  barSourceLabel,
  barSourceTagType,
  buildMonitorRows,
  eventCategory,
  eventLabel,
  eventSummary,
  eventTimes,
  machineStateLabel,
  monitorStats,
  phaseTagText,
  phaseTagType,
  positionText,
  sortEventsNewest,
  sortEventsOldest,
  type MonitorRow,
} from "../src/lib/instance_monitor";

const INSTANCE: StrategyInstance = {
  instance_id: "inst-1",
  strategy_pk: 1,
  strategy_version_pk: 1,
  param_version: 1,
  account_id: 318,
  execution_environment: "SIM",
  bound_at: "2026-11-15T09:00:00+08:00",
  status: "RUNNING",
  subscriptions: [{ symbol: "rb", interval: "15m" }],
  capital_slice: "1000000",
  slice_peak: "0",
  daily_pnl: "0",
  state: {},
  last_bar_ts: null,
  last_heartbeat_at: null,
  last_error: null,
  created_at: "2026-11-15T09:00:00+08:00",
  updated_at: "2026-11-15T10:00:00+08:00",
};

function symbolState(overrides: Partial<SymbolState> = {}): SymbolState {
  return {
    ownership: null,
    position: null,
    data_gap: false,
    last_bars: { "15m": "2026-11-15T10:30:00+08:00" },
    rules: {
      main: {
        machine_state: null,
        phase: null,
        reason: null,
        error_state: "NORMAL",
        data_gap: false,
        last_bars: {},
        last_event_seq: 0,
        updated_at: "2026-11-15T10:30:00+08:00",
      },
    },
    declared: { "main.machine_state": false, "main.phase": false, "main.reason": false },
    updated_at: "2026-11-15T10:30:00+08:00",
    ...overrides,
  };
}

function state(symbols: Record<string, SymbolState>): InstanceStateResponse {
  return {
    instance_id: "inst-1",
    strategy_id: "strat-1",
    schema_version: 1,
    status: "RUNNING",
    runtime_kind: "IR",
    plan_source: "form_generated",
    last_event_seq: 12,
    heartbeat_at: "2026-11-15T10:30:00+08:00",
    updated_at: "2026-11-15T10:30:00+08:00",
    source: "db",
    symbols,
  };
}

describe("实例监控行", () => {
  it("每品种每规则一行；declared=false 显示未声明，不伪造 0/空串", () => {
    const rows = buildMonitorRows(
      state({
        rb: symbolState(),
        i: symbolState({
          rules: {
            main: {
              machine_state: "IN_POSITION",
              phase: "建仓",
              reason: "cross_over",
              error_state: "NORMAL",
              data_gap: false,
              last_bars: {},
              last_event_seq: 8,
              updated_at: "2026-11-15T10:31:00+08:00",
            },
            exit: {
              machine_state: null,
              phase: null,
              reason: null,
              error_state: "NORMAL",
              data_gap: false,
              last_bars: {},
              last_event_seq: 0,
              updated_at: null,
            },
          },
          declared: { "exit.machine_state": false, "exit.phase": false, "exit.reason": false },
        }),
      }),
      INSTANCE,
    );
    expect(rows).toHaveLength(3);
    const rb = rows.find((row) => row.symbol === "rb");
    expect(rb?.phaseDeclared).toBe(false);
    expect(phaseTagText(rb!)).toBe("未声明");
    expect(rb?.reasonDeclared).toBe(false);
    const iExit = rows.find((row) => row.symbol === "i" && row.ruleId === "exit");
    expect(iExit?.phaseDeclared).toBe(false);
    const iMain = rows.find((row) => row.symbol === "i" && row.ruleId === "main");
    expect(iMain?.phaseDeclared).toBe(true);
    expect(phaseTagText(iMain!)).toBe("建仓");
    expect(iMain?.accountId).toBe(318);
  });

  it("持仓/空仓与统计条", () => {
    expect(positionText(symbolState())).toBe("空仓");
    const held: SymbolState = symbolState({
      position: { contract: "rb2601", direction: "LONG", quantity: "2", rule_id: "main" },
      rules: {
        main: {
          machine_state: "IN_POSITION",
          phase: "建仓",
          reason: null,
          error_state: "NORMAL",
          data_gap: true,
          last_bars: {},
          last_event_seq: 6,
          updated_at: "2026-11-15T10:31:00+08:00",
        },
      },
      declared: { "main.reason": false },
    });
    expect(positionText(held)).toBe("多 2 手 · rb2601");
    // 同一品种多规则：只有归属规则显示持仓，其他规则为空仓。
    expect(positionText(held, "main")).toBe("多 2 手 · rb2601");
    expect(positionText(held, "exit")).toBe("空仓");
    const rows = buildMonitorRows(state({ rb: held, i: symbolState() }), INSTANCE);
    const stats = monitorStats(rows);
    expect(stats.symbolCount).toBe(2);
    expect(stats.activeSymbols).toBe(1);
    expect(stats.abnormalSymbols).toBe(1);
    expect(stats.rowCount).toBe(2);
  });

  it("状态机中文映射：FLAT / stage_N / 内置状态 / 未知原值", () => {
    expect(machineStateLabel("FLAT")).toBe("空仓");
    expect(machineStateLabel("stage_2")).toBe("阶段 2");
    expect(machineStateLabel("IN_POSITION")).toBe("持仓");
    expect(machineStateLabel("ARMED")).toBe("待触发");
    expect(machineStateLabel("CUSTOM_STATE")).toBe("未知（CUSTOM_STATE）");
    expect(machineStateLabel(null)).toBe("未声明");
  });

  it("阶段映射：内置英文阶段转中文，自定义阶段保留用户命名", () => {
    const row = (phase: string): MonitorRow => ({ phase, phaseDeclared: true, dataGap: false, errorState: "NORMAL" }) as MonitorRow;
    expect(phaseTagText(row("holding"))).toBe("持仓");
    expect(phaseTagText(row("ENTRY"))).toBe("建仓");
    expect(phaseTagText(row("EXIT"))).toBe("离场");
    expect(phaseTagText(row("观察"))).toBe("观察");
    expect(phaseTagText(row("自定义阶段"))).toBe("自定义阶段");
    expect(phaseTagType(row("exiting"))).toBe("warning");
    expect(phaseTagType(row("entering"))).toBe("success");
  });
});

const EVENT = (overrides: Partial<StrategyStateEvent>): StrategyStateEvent => ({
  seq: 1,
  event_type: "STATE_TRANSITION",
  severity: "INFO",
  ts: "2026-11-15T10:30:05+08:00",
  bar_close_ts: "2026-11-15T10:30:00+08:00",
  symbol: "rb",
  rule_id: "main",
  timeframe: "15m",
  phase: null,
  payload: { from: "FLAT", to: "stage_2" },
  reason: "cross_over_ema20",
  ...overrides,
});

describe("状态事件", () => {
  it("事件类型/分类/摘要与信号/成交时间分开", () => {
    const event = EVENT({});
    expect(eventLabel(event.event_type)).toBe("状态转移");
    expect(eventCategory(event.event_type)).toBe("阶段");
    expect(eventSummary(event)).toBe("FLAT → stage_2 · cross_over_ema20");
    expect(eventTimes(event)).toEqual({
      signal: "2026-11-15T10:30:00+08:00",
      execution: null,
      event: "2026-11-15T10:30:05+08:00",
    });
    const executed = EVENT({
      event_type: "INTENT_EXECUTED",
      payload: {
        price: "3512",
        quantity: "1",
        execution_price_source: "bar_open",
        signal_bar_close_ts: "2026-11-15T10:30:00+08:00",
        execution_open_ts: "2026-11-15T10:31:00+08:00",
      },
    });
    expect(eventTimes(executed)).toEqual({
      signal: "2026-11-15T10:30:00+08:00",
      execution: "2026-11-15T10:31:00+08:00",
      event: "2026-11-15T10:30:05+08:00",
    });
    expect(eventSummary(executed)).toContain("成交价 3512");
    expect(eventSummary(executed)).toContain("下一根开盘价");
    const cancelled = EVENT({
      event_type: "INTENT_CANCELLED",
      payload: { cancel_reason: "EXECUTION_BAR_MISSING" },
    });
    expect(eventCategory(cancelled.event_type)).toBe("订单");
    expect(eventSummary(cancelled)).toContain("取消原因 EXECUTION_BAR_MISSING");
    expect(eventCategory("RISK_REJECTED")).toBe("风控");
    expect(eventCategory("DATA_GAP")).toBe("错误");
  });

  it("实时最新在上、回测最早在上", () => {
    const list = [EVENT({ seq: 1 }), EVENT({ seq: 3 }), EVENT({ seq: 2 })];
    expect(sortEventsNewest(list).map((event) => event.seq)).toEqual([3, 2, 1]);
    expect(sortEventsOldest(list).map((event) => event.seq)).toEqual([1, 2, 3]);
  });
});

describe("CTP-E bar 来源/暂停原因", () => {
  it("规则 bar_source 显示来源；缺失标记未声明，不伪造", () => {
    const withSource = symbolState({
      rules: {
        main: {
          machine_state: "IN_POSITION",
          phase: "建仓",
          reason: null,
          error_state: "NORMAL",
          data_gap: false,
          last_bars: { "15m": "2026-11-15T10:30:00+08:00" },
          bar_source: "tq_fallback",
          last_event_seq: 3,
          updated_at: "2026-11-15T10:30:00+08:00",
        },
      },
    });
    const rows = buildMonitorRows(state({ rb: withSource }), INSTANCE);
    expect(rows[0].barSource).toBe("tq_fallback");
    expect(rows[0].barSourceDeclared).toBe(true);
    expect(barSourceLabel(rows[0].barSource)).toBe("TQ 回退");
    expect(barSourceTagType(rows[0].barSource)).toBe("warning");

    const missing = buildMonitorRows(state({ rb: symbolState() }), INSTANCE);
    expect(missing[0].barSource).toBeNull();
    expect(missing[0].barSourceDeclared).toBe(false);
    expect(barSourceLabel(missing[0].barSource)).toBe("未声明");
    expect(barSourceTagType(missing[0].barSource)).toBe("default");
  });

  it("BAR_SOURCE_UNAVAILABLE 映射为暂停原因；未知码不编造", () => {
    expect(barSourceAlertText("BAR_SOURCE_UNAVAILABLE")).toContain("已暂停该品种新开仓");
    expect(barSourceAlertText("OTHER_CODE")).toBeNull();
    expect(barBlockedReasonText("BAR_SOURCE_UNAVAILABLE")).toContain("已阻断新开仓");
    expect(barBlockedReasonText("OTHER_CODE")).toBe("OTHER_CODE");
    expect(barBlockedReasonText(null)).toBeNull();

    const gap = EVENT({
      event_type: "DATA_GAP",
      payload: { reason_code: "BAR_SOURCE_UNAVAILABLE", scope: "bar_source" },
      reason: "该品种无可用 final bar，停止新开仓",
    });
    expect(eventSummary(gap)).toContain("K 线来源不可用");

    const fallback = EVENT({
      event_type: "BAR_EVALUATED",
      payload: { bar_source: "tq_fallback" },
    });
    expect(eventSummary(fallback)).toContain("K 线来源 TQ 回退");
  });

  it("接入 last_bar_source/last_bar_ts/bar_blocked_reason：规则级优先，旧响应缺失不伪造", () => {
    const withLast = symbolState({
      last_bar_source: "tq",
      last_bar_ts: "2026-11-15T10:31:00+08:00",
      bar_blocked_reason: "BAR_SOURCE_UNAVAILABLE",
      rules: {
        main: {
          machine_state: "IN_POSITION",
          phase: "建仓",
          reason: null,
          error_state: "NORMAL",
          data_gap: false,
          last_bars: { "15m": "2026-11-15T10:31:00+08:00" },
          bar_source: "ctp",
          last_bar_source: "tq_fallback",
          last_bar_ts: "2026-11-15T10:30:00+08:00",
          bar_blocked_reason: "RULE_BLOCKED",
          last_event_seq: 3,
          updated_at: "2026-11-15T10:31:00+08:00",
        },
      },
    });
    const rows = buildMonitorRows(state({ rb: withLast }), INSTANCE);
    expect(rows[0].lastBarSource).toBe("tq_fallback");
    expect(rows[0].lastBarTs).toBe("2026-11-15T10:30:00+08:00");
    expect(rows[0].barBlockedReason).toBe("RULE_BLOCKED");
    expect(barSourceTagType(rows[0].lastBarSource)).toBe("warning");

    // 规则未声明时回退品种级字段（不把缺失当暂停）。
    const symbolOnly = buildMonitorRows(
      state({
        rb: symbolState({ last_bar_source: "tq", last_bar_ts: "2026-11-15T10:31:00+08:00" }),
      }),
      INSTANCE,
    );
    expect(symbolOnly[0].lastBarSource).toBe("tq");
    expect(symbolOnly[0].lastBarTs).toBe("2026-11-15T10:31:00+08:00");
    expect(symbolOnly[0].barBlockedReason).toBeNull();

    const legacy = buildMonitorRows(state({ rb: symbolState() }), INSTANCE);
    expect(legacy[0].lastBarSource).toBeNull();
    expect(legacy[0].lastBarTs).toBeNull();
    expect(legacy[0].barBlockedReason).toBeNull();
  });
});

describe("resting LIMIT 事件展示", () => {
  it("限价挂单生命周期事件有中文标签/订单分类与关键字段摘要", () => {
    const expired = EVENT({
      event_type: "RESTING_EXPIRED",
      payload: { client_order_id: "L-1", ttl_bars: 2, order_ids: "ord-1", limit_price: "3490" },
      reason: "RESTING_TTL_EXPIRED",
    });
    expect(eventLabel(expired.event_type)).toBe("限价挂单到期");
    expect(eventCategory(expired.event_type)).toBe("订单");
    expect(eventSummary(expired)).toContain("挂单 L-1");
    expect(eventSummary(expired)).toContain("限价 3490");
    expect(eventSummary(expired)).toContain("TTL 2 根");
    expect(eventSummary(expired)).toContain("订单 ord-1");

    const cancel = EVENT({
      event_type: "RESTING_CANCEL_REQUESTED",
      payload: { client_order_id: "L-1", ttl_remaining: 0, order_ids: "ord-1", limit_price: "3490" },
      reason: "ACTION_CANCEL",
    });
    expect(eventLabel(cancel.event_type)).toBe("限价撤单请求");
    expect(eventCategory(cancel.event_type)).toBe("订单");
    expect(eventSummary(cancel)).toContain("挂单 L-1");
    expect(eventSummary(cancel)).toContain("剩余 0 根");
    expect(eventSummary(cancel)).toContain("ACTION_CANCEL");

    const executing = EVENT({
      event_type: "INTENT_EXECUTING",
      payload: { limit_price: "3490", quantity: "1" },
    });
    expect(eventLabel(executing.event_type)).toBe("意图执行中");
    expect(eventCategory(executing.event_type)).toBe("订单");
    expect(eventSummary(executing)).toContain("限价 3490");
  });
});
