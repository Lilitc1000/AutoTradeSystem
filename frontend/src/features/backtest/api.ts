/** 回测参数扫描 API：独立于任务/报告 API。
 *
 *  约束（设计页 §D2/§D5）：
 *  - 只接受新契约：`signal_intervals[]` + 单值 `execution_interval`，不再发送旧 `interval`；
 *  - 同步长请求：`timeoutMs=null` 豁免 15s 客户端超时，取消由调用方 AbortSignal 控制；
 *  - 错误体 `{code,message,context}` 统一翻译成面向用户的中文，API 原文不直接回显。
 */

import { apiFetch } from "../../api/client";
import type { RollAdjustMode } from "../../api/backtest";

export interface ScanPayload {
  symbols: string[];
  signal_intervals: string[];
  execution_interval: string;
  params: Record<string, number>;
  grid: Record<string, number[]>;
  initial_capital: string;
  risk_per_trade_pct: string;
  stop_multiplier: string;
  start_date: string | null;
  end_date: string | null;
  /** B-5 P2：换月复权口径，与新建回测一致；后端默认 ratio。 */
  roll_adjust: RollAdjustMode;
  /** 扫描对象：策略最新 IR/CODE 版本；后端按版本识别 kind，LEGACY 返回 422。 */
  strategy_id: string;
  strategy_version: number;
}

export interface ScanResultRow {
  candidate_index: number;
  signal_interval: string;
  execution_interval: string;
  params: Record<string, string>;
  total_return_pct: string;
  max_drawdown_pct: string;
  sharpe: string;
  round_trips: number;
  /** 慢执行 pending 统计；旧响应可能缺失，不得按 0 展示。 */
  pending_stats?: Record<string, number> | null;
}

export interface ScanFailureRow {
  candidate_index: number;
  signal_interval: string;
  execution_interval: string;
  params: Record<string, string>;
  code: string;
  message: string;
}

export interface ScanResponse {
  signal_intervals: string[];
  execution_interval: string;
  grid: Record<string, string[]>;
  candidate_count: number;
  evaluated_count: number;
  partial: boolean;
  results: ScanResultRow[];
  failures: ScanFailureRow[];
  /** 各候选 pending 统计的聚合；旧响应可能缺失，前端显示“未记录”。 */
  pending_stats?: Record<string, number> | null;
  /** 本次扫描实际使用的策略/版本（旧响应可能缺失）。 */
  strategy_id?: string | null;
  strategy_version?: number | null;
}

/** 扫描错误：`message` 已是面向用户的中文；`code` 供排查（不直接展示英文码）。 */
export class ScanError extends Error {
  readonly status: number;
  readonly code: string | null;

  constructor(status: number, message: string, code: string | null) {
    super(message);
    this.name = "ScanError";
    this.status = status;
    this.code = code;
  }
}

function _parseScanError(status: number, text: string): ScanError {
  try {
    const data = JSON.parse(text) as { detail?: unknown };
    const detail = data.detail;
    if (typeof detail === "string" && detail.trim()) {
      return new ScanError(status, detail, null);
    }
    if (detail && typeof detail === "object") {
      const body = detail as { message?: unknown; code?: unknown };
      const message = typeof body.message === "string" ? body.message : "";
      if (message.trim()) {
        return new ScanError(status, message, typeof body.code === "string" ? body.code : null);
      }
    }
  } catch {
    // 非 JSON 错误体：走通用中文兜底。
  }
  return new ScanError(status, `参数扫描失败（HTTP ${status}），请稍后重试`, null);
}

export const scanApi = {
  /** 同步扫描可能持续数分钟；timeoutMs=null，取消只 abort 前端等待。 */
  scan: async (payload: ScanPayload, signal?: AbortSignal): Promise<ScanResponse> => {
    const resp = await apiFetch("/api/backtest/scan", {
      method: "POST",
      body: payload,
      signal,
      timeoutMs: null,
    });
    if (!resp.ok) {
      throw _parseScanError(resp.status, await resp.text());
    }
    return (await resp.json()) as ScanResponse;
  },
};
