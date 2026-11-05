/** 结算 API：导入 CTP/CSV 结算单、查询对账记录。 */
export interface SettlementDiff {
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

export interface SettlementRecord {
  id: number;
  account_id: number | null;
  date: string;
  source: string;
  diff_summary: SettlementDiff;
  imported_at: string;
}

export interface SettlementResult {
  date: string;
  source: string;
  account_id?: number | null;
  ok: boolean;
  position_diffs: string[];
  local_position_count?: number;
  settlement_position_count?: number;
  equity?: string | null;
  cash?: Record<string, string>;
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/trading${path}`, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const text = await resp.text();
    let message = `API ${path} -> ${resp.status}: ${text.slice(0, 300)}`;
    try {
      const data = JSON.parse(text) as { detail?: unknown };
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      // 保留原文
    }
    throw new Error(message);
  }
  return (await resp.json()) as T;
}

export const settlementsApi = {
  /** Wave 2-A：结算查询必须显式绑定账号；无 account_id 后端会返回全部账号。 */
  list: (accountId: number, limit = 50) => {
    const query = new URLSearchParams({ account_id: String(accountId), limit: String(limit) });
    return req<{ settlements: SettlementRecord[]; account_id: number; aggregate: boolean }>(
      "GET",
      `/settlements?${query.toString()}`,
    );
  },
  /** Wave 2-A：导入必须带 account_id（后端必填）。 */
  importCsv: (text: string, source: string, accountId: number, date?: string) =>
    req<{ imported: number; results: SettlementResult[] }>("POST", "/settlements/import-csv", {
      text,
      source,
      account_id: accountId,
      date: date || null,
    }),
  importCtp: (text: string, source: string, accountId: number) =>
    req<SettlementResult>("POST", "/settlements/import-ctp", {
      text,
      source,
      account_id: accountId,
    }),
};
