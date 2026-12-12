/** 策略 IR 草稿模块的共享小工具（仅供 lib/strategy_ir_* 内部使用）。
 *
 *  职责：把散落在条件树/阶段链/校验里的数值解析与对象判定收敛到一处，
 *  保证「缺失参数按默认值补齐」的规则只有一个实现。不是公开 API，
 *  不通过 `lib/strategy_ir` 出口导出。
 */

/** 全局单调递增的草稿 id 序号：group/cmp/stage 共用，避免同前缀 id 冲突。 */
let _idSeq = 0;

/** 生成草稿节点 id（group-1 / cmp-2 / stage-3）。 */
export function nextGeneratedId(prefix: string): string {
  _idSeq += 1;
  return `${prefix}-${_idSeq}`;
}

/** 普通对象判定：数组、null、函数都排除。 */
export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** 数字解析：非有限值回退到 fallback。 */
export function numValue(value: unknown, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

/** 整数解析：非有限值回退到 fallback，有限值截断取整。 */
export function intValue(value: unknown, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.trunc(parsed) : fallback;
}
