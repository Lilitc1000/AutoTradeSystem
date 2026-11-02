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
  date: string;
  source: string;
  diff_summary: SettlementDiff;
  imported_at: string;
}

export interface SettlementResult {
  date: string;
  source: string;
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
  list: (limit = 50) => req<{ settlements: SettlementRecord[] }>("GET", `/settlements?limit=${limit}`),
  importCsv: (text: string, source: string, date?: string) =>
    req<{ imported: number; results: SettlementResult[] }>("POST", "/settlements/import-csv", {
      text,
      source,
      date: date || null,
    }),
  importCtp: (text: string, source: string) =>
    req<SettlementResult>("POST", "/settlements/import-ctp", { text, source }),
};
