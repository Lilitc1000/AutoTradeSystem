/** 结算单导入请求载荷（弹窗与页面共用）。 */
export interface SettlementImportPayload {
  text: string;
  account_id: number;
  source: string;
  date: string | null;
}
