/** 交易数据来源与新鲜度（W3-04）：持仓/资金快照是否仍可当柜台权威。
 *
 *  后端 broker_positions 快照 TTL 180s（Q-07）；超过阈值或时间缺失时
 *  页面必须显式提示“陈旧/不可判定”，不得把 LOCAL 标成 BROKER。
 */

export const SNAPSHOT_STALE_MS = 180_000;

/** 解析后端 ISO 时间；空值/非法值返回 null。 */
export function parseSnapshotTime(value: string | null | undefined): number | null {
  if (!value) return null;
  const ts = new Date(value).getTime();
  return Number.isFinite(ts) ? ts : null;
}

/** 快照是否陈旧：时间缺失按陈旧处理（无法证明新鲜）。 */
export function isSnapshotStale(
  value: string | null | undefined,
  now: number = Date.now(),
  thresholdMs: number = SNAPSHOT_STALE_MS,
): boolean {
  const ts = parseSnapshotTime(value);
  if (ts === null) return true;
  return now - ts > thresholdMs;
}

/** 快照时间展示（本地时区 HH:mm:ss）；缺失/非法返回 "--"。 */
export function snapshotTimeLabel(value: string | null | undefined): string {
  const ts = parseSnapshotTime(value);
  if (ts === null) return "--";
  return new Date(ts).toLocaleTimeString("zh-CN", {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}
