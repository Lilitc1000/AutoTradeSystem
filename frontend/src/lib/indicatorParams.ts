/** 指标参数全局配置（所有品种共用，localStorage 持久化）。

主图/副图指标的计算参数在这里统一管理：
- K 线绘制用 klinecharts 的 createIndicator({ name, calcParams }) 传入；
- 顶部工具栏的数值展示用 lib/indicators.ts 的同参数计算——两边必须一致。

默认值对齐主流行情软件（文华/通达信）的常用参数。
*/

const STORAGE_KEY = "ats.indicatorParams.v1";

export interface IndicatorParams {
  /** MA 周期列表（主图，如 [5, 10, 20]）。 */
  MA: number[];
  /** EMA 周期列表（主图）。 */
  EMA: number[];
  /** BOLL [周期, 倍数]（主图）。 */
  BOLL: [number, number];
  /** MACD [快线, 慢线, 信号线]（副图）。 */
  MACD: [number, number, number];
  /** KDJ [N, M1, M2]（副图）。 */
  KDJ: [number, number, number];
  /** RSI 周期列表（副图，如 [6, 12, 24]）。 */
  RSI: number[];
}

export const DEFAULT_PARAMS: IndicatorParams = {
  MA: [5, 10, 20],
  EMA: [12, 26],
  BOLL: [20, 2],
  MACD: [12, 26, 9],
  KDJ: [9, 3, 3],
  RSI: [6, 12, 24],
};

/** 指标元数据：参数标签 + 类型（驱动齿轮弹窗表单）。
 *  与 `lib/paramsSchema.ParamField`（策略参数表单字段）语义不同，不合并。 */
export interface IndicatorParamField {
  key: keyof IndicatorParams;
  label: string;
  hint: string;
  /** "list" = 逗号分隔周期列表；"pair" = 两个数。 */
  kind: "list" | "pair" | "triple";
}

export const PARAM_FIELDS: IndicatorParamField[] = [
  { key: "MA", label: "MA（主图均线）", hint: "逗号分隔，如 5,10,20,60", kind: "list" },
  { key: "EMA", label: "EMA（主图指数均线）", hint: "逗号分隔，如 12,26", kind: "list" },
  { key: "BOLL", label: "BOLL（主图布林）", hint: "周期,倍数，如 20,2", kind: "pair" },
  { key: "MACD", label: "MACD（副图）", hint: "快线,慢线,信号线，如 12,26,9", kind: "triple" },
  { key: "KDJ", label: "KDJ（副图）", hint: "N,M1,M2，如 9,3,3", kind: "triple" },
  { key: "RSI", label: "RSI（副图）", hint: "逗号分隔，如 6,12,24", kind: "list" },
];

function _clampPositive(values: number[], fallback: number[]): number[] {
  const out = values.filter((v) => Number.isFinite(v) && v >= 2 && v <= 250);
  return out.length > 0 ? out : fallback;
}

/** 服务端加载（per-user 同步）——失败/未登录回退 localStorage。 */
/** 服务端加载（per-user 同步）——失败/未登录回退 localStorage。 */
export async function loadParamsRemote(): Promise<IndicatorParams | null> {
  try {
    const r = await fetch("/api/preferences");
    if (!r.ok) return null;
    const data = (await r.json()) as { preferences: Record<string, unknown> };
    const saved = data.preferences?.indicator_params as Partial<IndicatorParams> | undefined;
    if (!saved) return null;
    const merged = _merge(saved);
    saveParams(merged); // 本地缓存（离线兜底）
    return merged;
  } catch {
    return null;
  }
}

/** 保存到服务端（per-user 同步）——失败静默（localStorage 已存）。 */
export async function saveParamsRemote(params: IndicatorParams): Promise<void> {
  saveParams(params);
  try {
    await fetch("/api/preferences/indicator_params", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ value: params }),
    });
  } catch {
    // 网络失败时本地已存，下次联网再同步
  }
}

/** 合并已保存的 Partial 参数到默认值（loadParams/loadParamsRemote 共用）。 */
function _merge(saved: Partial<IndicatorParams>): IndicatorParams {
  return {
    MA: _clampPositive(saved.MA ?? [], DEFAULT_PARAMS.MA),
    EMA: _clampPositive(saved.EMA ?? [], DEFAULT_PARAMS.EMA),
    BOLL: [saved.BOLL?.[0] ?? DEFAULT_PARAMS.BOLL[0], saved.BOLL?.[1] ?? DEFAULT_PARAMS.BOLL[1]],
    MACD: [
      saved.MACD?.[0] ?? DEFAULT_PARAMS.MACD[0],
      saved.MACD?.[1] ?? DEFAULT_PARAMS.MACD[1],
      saved.MACD?.[2] ?? DEFAULT_PARAMS.MACD[2],
    ],
    KDJ: [
      saved.KDJ?.[0] ?? DEFAULT_PARAMS.KDJ[0],
      saved.KDJ?.[1] ?? DEFAULT_PARAMS.KDJ[1],
      saved.KDJ?.[2] ?? DEFAULT_PARAMS.KDJ[2],
    ],
    RSI: _clampPositive(saved.RSI ?? [], DEFAULT_PARAMS.RSI),
  };
}

export function loadParams(): IndicatorParams {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return { ...DEFAULT_PARAMS };
    const saved = JSON.parse(raw) as Partial<IndicatorParams>;
    return _merge(saved);
  } catch {
    return { ...DEFAULT_PARAMS };
  }
}

export function saveParams(params: IndicatorParams): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(params));
  } catch {
    // 存储不可用（隐私模式等）——参数仅当次会话生效
  }
}

export function resetParams(): IndicatorParams {
  const d = { ...DEFAULT_PARAMS };
  saveParams(d);
  return d;
}
