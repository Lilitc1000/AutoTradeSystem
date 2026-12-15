/** 工作台订单表格列：全部委托 / 挂单两个 Tab 共用的基础列与详情列。
 *
 *  差异只通过参数表达：合约列 testid（全部委托需要，挂单没有）、状态标签类型
 *  （全部委托把 REJECTED 标红，挂单回退默认色）、详情 testid 前缀。
 *  抽列只搬 h() 渲染，不改列顺序/文案/class/testid。
 */
import { h } from "vue";
import { NButton, NTag } from "naive-ui";
import type { DataTableColumns } from "naive-ui";
import type { Order } from "../../../api/types";
import { fmt } from "../../../lib/format";
import { orderDirectionLabel, orderOffsetLabel, orderStatusLabel } from "../../../lib/status_text";
import { UNKNOWN_TIME_TEXT, brokerOrderTime, localReceiveTime } from "../../../lib/time_display";

export type OrderStatusTagType = "info" | "warning" | "success" | "error" | "default";

/** 限价/市价文案：两 Tab 原逻辑一致。 */
function orderPriceText(row: Order): string {
  if (row.price_type === "LIMIT") return fmt(row.limit_price);
  return row.price_type === "MARKET" ? "市价" : row.price_type;
}

/** 基础列：合约/方向/开平/价格/数量/已成交/状态/柜台时间/本地接收时间。 */
export function buildOrderBaseColumns(options: { statusType: (status: string) => OrderStatusTagType; contractTestId?: string }): DataTableColumns<Order> {
  const contractAttrs = options.contractTestId ? { class: "num", "data-testid": options.contractTestId } : { class: "num" };
  return [
    {
      title: "合约",
      key: "contract",
      render: (row) => h("span", contractAttrs, row.contract),
    },
    {
      title: "方向",
      key: "direction",
      render: (row) =>
        h(NTag, { type: row.direction === "LONG" ? "error" : "success", size: "small", bordered: false }, () => orderDirectionLabel(row.direction)),
    },
    {
      title: "开平",
      key: "offset",
      render: (row) => h("span", { class: "text-secondary" }, orderOffsetLabel(row.offset)),
    },
    {
      title: "价格",
      key: "price",
      render: (row) => h("span", { class: "num" }, orderPriceText(row)),
    },
    {
      title: "数量",
      key: "quantity",
      render: (row) => h("span", { class: "num" }, fmt(row.quantity, 0)),
    },
    {
      title: "已成交",
      key: "filled_quantity",
      render: (row) => h("span", { class: "num text-secondary" }, fmt(row.filled_quantity, 0)),
    },
    {
      title: "状态",
      key: "status",
      render: (row) => h(NTag, { type: options.statusType(row.status), size: "small", bordered: false }, () => orderStatusLabel(row.status)),
    },
    {
      title: "柜台时间",
      key: "broker_insert_time",
      render: (row) => {
        const text = brokerOrderTime(row.broker_insert_time, row.broker_trading_day);
        // 柜台未回报时显示「未知」而不是 0/--；hover 说明原因与替代口径，避免与本地接收时间混淆。
        const attrs =
          text === UNKNOWN_TIME_TEXT
            ? {
                class: "num text-tertiary",
                title: "柜台未回报报单时间时为「未知」，请以本地接收时间为准",
              }
            : { class: "num text-tertiary" };
        return h("span", attrs, text);
      },
    },
    {
      title: "本地接收时间",
      key: "created_at",
      render: (row) => h("span", { class: "num text-tertiary" }, localReceiveTime(row.local_received_at ?? row.created_at, { seconds: true })),
    },
  ];
}

/** 详情列：`testIdPrefix + order_id` 保持各 Tab 原有 testid。 */
export function buildOrderDetailColumn(testIdPrefix: string, onOpen: (row: Order) => void): DataTableColumns<Order>[number] {
  return {
    title: "",
    key: "detail",
    width: 64,
    align: "right",
    render: (row) =>
      h(
        NButton,
        {
          size: "tiny",
          quaternary: true,
          "data-testid": `${testIdPrefix}${row.order_id}`,
          title: "订单详情",
          onClick: () => onOpen(row),
        },
        () => "详情",
      ),
  };
}
