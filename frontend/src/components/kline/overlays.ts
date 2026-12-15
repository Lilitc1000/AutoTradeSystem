/** K 线图展示层：周期/数据映射、主题样式、overlay 注册与绘制。
 *
 *  纯展示辅助，不持有 Vue 响应式状态：
 *  - periodObj/toKlineData：props → klinecharts 数据结构；
 *  - chartStyles：坐标轴/网格/蜡烛颜色全部读取主题 CSS 变量（F-43）；
 *  - 三个自定义 overlay（成交标记/持仓线/保护线）在此注册与绘制。
 */
import { registerOverlay, type Chart, type KLineData, type Period } from "klinecharts";
import type { BarRow } from "../../api/market";
import { fmtQuantity, fmtPrice, type ProtectiveDragPayload, type ProtectiveLine } from "../../lib/protective";
import { markerSignature, tradeMarkerLabel, tradeMarkerTone, type ChartMarker } from "../../lib/trade_markers";

const UP = "#f0304a";
const DOWN = "#0bab77";
/** 持仓线蓝虚线（ui 已批准基线：持仓蓝 / 止损红 / 止盈绿）。 */
const ACCENT = "#2f7cf6";
// 平仓/平盘灰、换月橙（V21：买红卖绿平灰；文字统一白）
const FLAT = "#8a8f99";
const ROLL = "#e8a13a";

export interface KLinePosition {
  contract: string;
  avg_price: number;
  volume: number;
  direction: "long" | "short";
}

export function periodObj(interval: string): Period {
  if (interval === "day") return { type: "day", span: 1 };
  if (interval === "4h") return { type: "hour", span: 4 };
  if (interval === "60m") return { type: "hour", span: 1 };
  return { type: "minute", span: Number(interval.replace("m", "")) };
}

export function toKlineData(bar: BarRow): KLineData {
  return {
    timestamp: new Date(bar.ts).getTime(),
    open: bar.open,
    high: bar.high,
    low: bar.low,
    close: bar.close,
    volume: bar.volume,
  };
}

/** 读取主题 CSS 变量（styles/theme.css 是唯一颜色真相源；拿不到时用暗色兜底）。 */
function cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

export function chartStyles() {
  const axisColor = cssVar("--text-tertiary", "#5a6370");
  const gridColor = cssVar("--border", "#232a35");
  return {
    // 关掉内置 tooltip 浮层：OHLC 与指标数值会叠在画布上遮挡顶部 K 线，
    // 而这些数值已在顶部工具栏自绘展示（overlayValues/stackValues）——不重复。
    // 注意 v10 的开关是 candle/indicator 各自的 tooltip.showRule="none"，
    // 顶层 tooltip.show 无效（之前踩过）。
    grid: {
      show: true,
      horizontal: { color: gridColor, style: "dashed" as const },
      vertical: { color: gridColor, style: "dashed" as const },
    },
    candle: {
      type: "candle_solid" as const,
      tooltip: { showRule: "none" as const },
      bar: {
        upColor: UP,
        downColor: DOWN,
        upBorderColor: UP,
        downBorderColor: DOWN,
        upWickColor: UP,
        downWickColor: DOWN,
      },
      priceMark: {
        show: true,
        high: { show: false },
        low: { show: false },
        // 最新价标线（用户反馈的"横虚线"）——保留但实线+细，不再显眼
        last: {
          show: true,
          upColor: UP,
          downColor: DOWN,
          noChangeColor: cssVar("--flat", "#8a8f99"),
          line: { style: "solid" as const, dashValue: [] as number[] },
        },
      },
    },
    indicator: {
      tooltip: { showRule: "none" as const },
      // 关键：关闭 overlay 指标在价格轴上的 last-value 标记——避免与价格重叠
      lastValueMark: { show: false },
    },
    xAxis: {
      show: true,
      axisLine: { show: false },
      tickLine: { show: false },
      tickText: { color: axisColor, size: 11 },
    },
    yAxis: {
      show: true,
      axisLine: { show: false },
      tickLine: { show: false },
      tickText: { color: axisColor, size: 11 },
    },
    separator: { color: gridColor },
    layout: {
      backgroundColor: "transparent",
      textColor: cssVar("--text-secondary", "#c8cdd5"),
      fontSize: 11,
    },
  };
}

/** 当前窗口的时间范围（ms）；空窗口返回 null。成交标记/热区只处理该范围。 */
function windowRangeMs(bars: BarRow[]): { first: number; last: number } | null {
  if (bars.length === 0) return null;
  const first = Date.parse(bars[0].ts);
  const last = Date.parse(bars[bars.length - 1].ts);
  if (!Number.isFinite(first) || !Number.isFinite(last)) return null;
  return { first, last };
}

/** 持仓成本线（期货软件标配）：开仓均价画水平线 + 手数/方向标签。 */
export function drawPositionLines(chart: Chart, windowBars: BarRow[], positions: KLinePosition[]): number {
  for (const ov of chart.getOverlays({ name: "positionLine" })) chart.removeOverlay({ id: ov.id });
  const firstTs = windowBars.length > 0 ? new Date(windowBars[0].ts).getTime() : NaN;
  if (!Number.isFinite(firstTs)) return 0;
  let applied = 0;
  for (const pos of positions) {
    if (!(pos.avg_price > 0) || !(pos.volume > 0)) continue;
    chart.createOverlay({
      name: "positionLine",
      id: `pos-${pos.contract}`,
      lock: true,
      mode: "normal",
      points: [{ timestamp: firstTs, value: pos.avg_price }],
      extendData: `${pos.direction === "long" ? "多" : "空"}${pos.volume}手 @${pos.avg_price}`,
    });
    applied += 1;
  }
  return applied;
}

/** S-05：止损/止盈线（整宽虚线 + 左侧标签；可拖动的松手后抛给页面确认）。 */
function protectiveLabel(line: ProtectiveLine): string {
  const name = line.kind === "STOP_LOSS" ? "止损" : "止盈";
  const quantity = Number.isFinite(line.quantity) && line.quantity > 0 ? ` · ${fmtQuantity(line.quantity)}手` : "";
  // 价格按数值有效精度去尾零：API Decimal 尾部零不得画到图上（U-09）。
  return `${name} ${fmtPrice(line.trigger_price)}${quantity}`;
}

export function drawProtectiveLines(chart: Chart, windowBars: BarRow[], lines: ProtectiveLine[], onDrag: (payload: ProtectiveDragPayload) => void): number {
  for (const ov of chart.getOverlays({ name: "protectiveLine" })) {
    chart.removeOverlay({ id: ov.id });
  }
  const firstTs = windowBars.length > 0 ? new Date(windowBars[0].ts).getTime() : NaN;
  if (!Number.isFinite(firstTs)) return 0;
  let applied = 0;
  for (const line of lines) {
    if (!(line.trigger_price > 0)) continue;
    chart.createOverlay({
      name: "protectiveLine",
      id: `protective-${line.id}`,
      // 只读保护线（旧 trailing / 策略维护）：锁定后不响应拖动事件
      lock: !line.editable,
      mode: "normal",
      points: [{ timestamp: firstTs, value: line.trigger_price }],
      extendData: {
        label: protectiveLabel(line),
        color: line.kind === "STOP_LOSS" ? UP : DOWN,
        editable: line.editable,
      },
      onPressedMoveEnd: (event) => {
        if (!line.editable) return;
        const point = event.overlay.points[0];
        const price = Number(point?.value);
        if (!Number.isFinite(price)) return;
        onDrag({
          id: line.id,
          contract: line.contract,
          kind: line.kind,
          price,
        });
      },
    });
    applied += 1;
  }
  return applied;
}

/** 标记色：买卖按方向，平仓灰，换月橙（与 lib/trade_markers 的 tone 同源）。 */
function markerColor(marker: ChartMarker): string {
  const tone = tradeMarkerTone(marker.side, marker.offset);
  if (tone === "up") return UP;
  if (tone === "down") return DOWN;
  if (tone === "flat") return FLAT;
  return ROLL;
}

export function markerLabel(marker: ChartMarker): string {
  return marker.label ?? tradeMarkerLabel(marker.side, marker.offset);
}

export interface MarkerDrawResult {
  signature: string;
  clickable: boolean;
  markerCount: number;
  rollCount: number;
}

/** 回测买卖/平仓/换月标记：文字 + 圆点，避免密集时遮住 K 线。
 *  只画窗口内标记——20k 历史 × 数百成交时不再创建画布外 overlay。 */
export function drawTradeMarkers(chart: Chart, windowBars: BarRow[], markers: ChartMarker[]): MarkerDrawResult {
  const signature = markerSignature(markers);
  const rollCount = markers.filter((marker) => marker.offset === "ROLL" && typeof marker.trade_pk !== "number").length;
  const clickable = markers.some((marker) => typeof marker.trade_pk === "number");
  for (const ov of chart.getOverlays({ name: "tradeMarker" })) chart.removeOverlay({ id: ov.id });
  if (markers.length === 0) {
    return { signature, clickable, markerCount: 0, rollCount };
  }
  const range = windowRangeMs(windowBars);
  for (const [index, marker] of markers.entries()) {
    const price = Number(marker.price);
    const ts = new Date(marker.ts).getTime();
    if (!Number.isFinite(price) || !Number.isFinite(ts)) continue;
    if (range && (ts < range.first || ts > range.last)) continue;
    chart.createOverlay({
      name: "tradeMarker",
      id: `marker-${index}-${ts}`,
      lock: true,
      mode: "normal",
      points: [{ timestamp: ts, value: price }],
      extendData: {
        ...marker,
        label: markerLabel(marker),
        color: markerColor(marker),
      },
    });
  }
  return { signature, clickable, markerCount: markers.length, rollCount };
}

/** 注册自定义 overlay（组件 onMounted 调用一次；重复注册会覆盖同名）。 */
export function registerKlineOverlays(): void {
  registerOverlay({
    name: "tradeMarker",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const data = overlay.extendData as {
        label: string;
        color: string;
        contract?: string;
        pnl?: string | null;
        reason?: string | null;
      };
      return [
        {
          type: "circle",
          attrs: { x: point.x, y: point.y, r: 3.5 },
          styles: { style: "fill", color: data.color },
        },
        {
          type: "text",
          attrs: {
            x: point.x,
            y: point.y - 10,
            text: data.label,
            align: "center",
            baseline: "bottom",
          },
          // 文字统一白色（V21）；颜色只落在圆点上，避免亮/暗主题下文字对比度不足
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  registerOverlay({
    name: "positionLine",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const text = String(overlay.extendData ?? "");
      return [
        {
          type: "line",
          attrs: {
            coordinates: [
              { x: 0, y: point.y },
              { x: bounding.width, y: point.y },
            ],
          },
          styles: { style: "dashed", color: ACCENT, size: 1 },
        },
        {
          type: "text",
          attrs: { x: 8, y: point.y - 5, text, align: "left", baseline: "bottom" },
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
  registerOverlay({
    name: "protectiveLine",
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const point = coordinates[0];
      if (!point) return [];
      const data = overlay.extendData as { label: string; color: string; editable: boolean };
      return [
        {
          type: "line",
          attrs: {
            coordinates: [
              { x: 0, y: point.y },
              { x: bounding.width, y: point.y },
            ],
          },
          styles: { style: "dashed", color: data.color, size: 1 },
        },
        {
          type: "text",
          attrs: { x: 8, y: point.y - 5, text: data.label, align: "left", baseline: "bottom" },
          styles: { color: "#ffffff", size: 11, weight: "bold", family: "monospace" },
        },
      ];
    },
  });
}
