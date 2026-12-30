/** 手工报单异步拒单：错误文案 helper + OrderStatusNotifier 单账号订阅/缓冲/过滤/去重/生命周期测试。 */

import { flushPromises, mount, type VueWrapper } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StreamHandlers } from "../src/api/stream";
import type { StreamMessage } from "../src/api/types";
import OrderStatusNotifier from "../src/components/OrderStatusNotifier.vue";
import {
  MANUAL_ORDER_STATUS_ERROR_EVENT,
  MANUAL_ORDER_STATUS_WATCH_TTL_MS,
  MANUAL_ORDER_SUBMITTED_EVENT,
  manualOrderAsyncErrorText,
  manualOrderStatusDedupeKey,
  parseManualOrderSubmittedDetail,
  type ManualOrderSubmittedDetail,
  type ManualOrderStatusErrorDetail,
} from "../src/components/orderStatusNotice";
import { useAuthStore } from "../src/stores/auth";
import { useOwnerScopeStore } from "../src/stores/ownerScope";
import { useTradeAccountsStore } from "../src/stores/tradeAccounts";
import { tradeAccountFixture } from "./helpers/accounts_fixtures";

const notifierStreamMock = vi.hoisted(() => ({ subscribeStream: vi.fn() }));
const notifierMessageMock = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
}));

vi.mock("../src/api/stream", () => ({ subscribeStream: notifierStreamMock.subscribeStream }));
vi.mock("naive-ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("naive-ui")>();
  return { ...actual, useMessage: () => notifierMessageMock };
});

interface NotifierSubscription {
  channels: string[];
  handlers: StreamHandlers;
  unsubscribe: ReturnType<typeof vi.fn>;
}

const notifierSubscriptions: NotifierSubscription[] = [];

function mountOrderStatusNotifier(): VueWrapper {
  const pinia = createPinia();
  setActivePinia(pinia);
  useAuthStore().user = { id: 1, username: "tester", role: "user" };
  const accounts = useTradeAccountsStore();
  accounts.accounts = [tradeAccountFixture({ id: 11, owner_id: 1, name: "模拟一号", is_active: true })];
  accounts.loaded = true;
  return mount(OrderStatusNotifier, { global: { plugins: [pinia] }, attachTo: document.body });
}

function subscriptionFor(accountId: number): NotifierSubscription {
  const found = [...notifierSubscriptions].reverse().find((item) => item.channels.length === 1 && item.channels[0] === `trade.order.status.acct.${accountId}`);
  if (!found) throw new Error(`未找到账号 ${accountId} 的订阅`);
  return found;
}

function emitManualOrderSubmitted(detail: Partial<ManualOrderSubmittedDetail> = {}): void {
  window.dispatchEvent(
    new CustomEvent<ManualOrderSubmittedDetail>(MANUAL_ORDER_SUBMITTED_EVENT, {
      detail: { account_id: 11, signal_id: "manual-sig-1", contract: "rb2701", ...detail },
    }),
  );
}

function emitStatusOn(subscription: NotifierSubscription, payload: Record<string, unknown>, channel?: string): void {
  subscription.handlers.onMessage?.({ channel: channel ?? (subscription.channels[0] as string), payload } as StreamMessage);
}

function quoteRejectionPayload(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    instance_id: "manual",
    status: "ERROR",
    signal_id: "manual-sig-1",
    error_code: "QUOTE_UNAVAILABLE",
    msg: "执行行情门拒绝：行情不可用",
    contract: "rb2701",
    account_id: 11,
    ...overrides,
  };
}

const QUOTE_UNAVAILABLE_TEXT = "rb2701：实时行情不可用，报单已被拒绝（错误码：QUOTE_UNAVAILABLE）；请等待行情恢复后重新下单；本次未报入柜台";

beforeEach(() => {
  notifierSubscriptions.length = 0;
  notifierStreamMock.subscribeStream.mockReset();
  notifierStreamMock.subscribeStream.mockImplementation((channels: string[], handlers: StreamHandlers) => {
    const unsubscribe = vi.fn();
    notifierSubscriptions.push({ channels, handlers, unsubscribe });
    return unsubscribe;
  });
});

afterEach(() => {
  document.body.innerHTML = "";
  notifierMessageMock.error.mockReset();
  notifierMessageMock.warning.mockReset();
  notifierMessageMock.success.mockReset();
  notifierMessageMock.info.mockReset();
  notifierStreamMock.subscribeStream.mockReset();
  notifierSubscriptions.length = 0;
  vi.useRealTimers();
});

describe("manualOrderAsyncErrorText", () => {
  it("QUOTE_UNAVAILABLE 给明确中文 + 错误码 + 下一步，不展示原始堆栈", () => {
    const text = manualOrderAsyncErrorText({ error_code: "QUOTE_UNAVAILABLE", msg: "Traceback: boom", contract: "rb2701" });
    expect(text).toBe(QUOTE_UNAVAILABLE_TEXT);
    expect(text).not.toContain("Traceback");
  });

  it("ORDER_EXPIRED 给中文过期指引 + 错误码 + 重新下单动作", () => {
    const text = manualOrderAsyncErrorText({ error_code: "ORDER_EXPIRED", msg: "拒绝执行：指令已过期", contract: "rb2701" });
    expect(text).toContain("报单已过期，未送达交易出口");
    expect(text).toContain("ORDER_EXPIRED");
    expect(text).toContain("重新下单");
    expect(text).not.toContain("拒绝执行：指令已过期");
  });

  it("交易保护异步拒绝复用 guard 文案并附带错误码", () => {
    const text = manualOrderAsyncErrorText({ error_code: "TRADE_GUARD_HALT_ALL", msg: "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单", contract: "rb2701" });
    expect(text).toContain("交易保护：全部报单已暂停");
    expect(text).toContain("TRADE_GUARD_HALT_ALL");
    expect(text).toContain("顶栏「交易保护」");
  });

  it("未知错误码用清洗后的中文 msg + 错误码 + 通用下一步；无 msg 或堆栈/英文 msg 用通用中文", () => {
    const readable = manualOrderAsyncErrorText({ error_code: "ORDER_REJECTED_BY_BROKER", msg: "  柜台拒绝：资金不足  ", contract: "rb2701" });
    expect(readable).toContain("柜台拒绝：资金不足");
    expect(readable).toContain("ORDER_REJECTED_BY_BROKER");
    expect(readable).toContain("挂单/委托列表");

    const stack = manualOrderAsyncErrorText({ error_code: "SOME_TECHNICAL_ERROR", msg: 'Traceback File "x.py", line 1 Error: boom', contract: "rb2701" });
    expect(stack).not.toContain("Traceback");
    expect(stack).not.toContain("boom");
    expect(stack).toContain("报单已被网关拒绝");
    expect(stack).toContain("SOME_TECHNICAL_ERROR");

    const english = manualOrderAsyncErrorText({ error_code: "UNKNOWN_CODE", msg: "internal failure", contract: null });
    expect(english).not.toContain("internal failure");
    expect(english).toContain("UNKNOWN_CODE");

    const generic = manualOrderAsyncErrorText({ error_code: "UNKNOWN_CODE", msg: null, contract: "rb2701" });
    expect(generic).toBe("rb2701：报单已被网关拒绝（错误码：UNKNOWN_CODE）；请到挂单/委托列表核对订单状态后重试；若持续失败请联系管理员");
  });

  it("事件 detail 运行期校验与去重键", () => {
    expect(parseManualOrderSubmittedDetail({ account_id: 11, signal_id: " sig-1 ", contract: " rb2701 " })).toEqual({
      account_id: 11,
      signal_id: "sig-1",
      contract: "rb2701",
    });
    expect(parseManualOrderSubmittedDetail({ account_id: 0, signal_id: "sig", contract: "rb2701" })).toBeNull();
    expect(parseManualOrderSubmittedDetail({ account_id: 11, signal_id: "", contract: "rb2701" })).toBeNull();
    expect(parseManualOrderSubmittedDetail({ account_id: 11, signal_id: "sig", contract: "" })).toBeNull();
    expect(parseManualOrderSubmittedDetail(null)).toBeNull();
    expect(manualOrderStatusDedupeKey("sig-1", "QUOTE_UNAVAILABLE")).toBe("sig-1:QUOTE_UNAVAILABLE");
    expect(manualOrderStatusDedupeKey("sig-1", null)).toBe("sig-1:UNKNOWN");
  });
});

describe("OrderStatusNotifier 单账号订阅与缓冲", () => {
  it("挂载即按当前 active 账号建立唯一订阅；多次提交不新建连接；ERROR 匹配后 toast/面板事件/清理 pending", async () => {
    const errors: ManualOrderStatusErrorDetail[] = [];
    const errorListener = (event: Event) => errors.push((event as CustomEvent<ManualOrderStatusErrorDetail>).detail);
    window.addEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();

    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);
    const subscription = subscriptionFor(11);
    expect(subscription.channels).toEqual(["trade.order.status.acct.11"]);

    emitManualOrderSubmitted({ signal_id: "manual-sig-1" });
    emitManualOrderSubmitted({ signal_id: "manual-sig-2" });
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);

    emitStatusOn(subscription, quoteRejectionPayload());
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);
    expect(notifierMessageMock.error).toHaveBeenCalledWith(QUOTE_UNAVAILABLE_TEXT, { duration: 8000 });
    expect(errors).toEqual([
      { account_id: 11, signal_id: "manual-sig-1", contract: "rb2701", error_code: "QUOTE_UNAVAILABLE", message: QUOTE_UNAVAILABLE_TEXT },
    ]);

    // 重复 SSE：pending 已清理，不再 toast/派发；仍只有一条订阅。
    emitStatusOn(subscription, quoteRejectionPayload());
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);
    expect(errors).toHaveLength(1);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);

    // 第二个单的 ERROR 使用同一条订阅。
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "manual-sig-2", error_code: "MARGIN_DATA_UNAVAILABLE", msg: "保证金数据不可用" }));
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(2);
    expect(errors).toHaveLength(2);
    expect(errors[1]?.signal_id).toBe("manual-sig-2");
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);

    // 卸载关闭唯一订阅。
    wrapper.unmount();
    expect(subscription.unsubscribe).toHaveBeenCalledTimes(1);
    window.removeEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
  });

  it("REJECTED 与 ERROR 同等回显：error_code 回退 error_code→code→result_code；msg 回退 msg→error→通用中文；不匹配忽略", async () => {
    const errors: ManualOrderStatusErrorDetail[] = [];
    const errorListener = (event: Event) => errors.push((event as CustomEvent<ManualOrderStatusErrorDetail>).detail);
    window.addEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);

    // 1) error_code 优先；REJECTED 且无 msg/error，用已知码固定文案。
    emitManualOrderSubmitted({ signal_id: "sig-code" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-code",
        status: "REJECTED",
        error_code: "QUOTE_UNAVAILABLE",
        code: "MARGIN_DATA_UNAVAILABLE",
        result_code: "SOMETHING_ELSE",
        msg: undefined,
      }),
    );
    expect(notifierMessageMock.error).toHaveBeenLastCalledWith(QUOTE_UNAVAILABLE_TEXT, { duration: 8000 });

    // 2) 无 error_code → 回退 code；无 msg/error。
    emitManualOrderSubmitted({ signal_id: "sig-code-fallback" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-code-fallback",
        status: "REJECTED",
        error_code: undefined,
        code: "MARGIN_DATA_UNAVAILABLE",
        result_code: "OTHER",
        msg: undefined,
      }),
    );
    const marginText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(marginText).toContain("保证金风控数据不可用，报单已被拒绝（错误码：MARGIN_DATA_UNAVAILABLE）");
    expect(errors.at(-1)).toMatchObject({ signal_id: "sig-code-fallback", error_code: "MARGIN_DATA_UNAVAILABLE" });

    // 3) 无 error_code/code → 回退 result_code；msg 缺省回退 error 中文。
    emitManualOrderSubmitted({ signal_id: "sig-result" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-result",
        status: "REJECTED",
        error_code: undefined,
        code: undefined,
        result_code: "BROKER_CUSTOM_REJECT",
        msg: undefined,
        error: " 柜台拒绝：资金不足 ",
      }),
    );
    const resultText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(resultText).toContain("柜台拒绝：资金不足");
    expect(resultText).toContain("BROKER_CUSTOM_REJECT");
    expect(resultText).toContain("挂单/委托列表");

    // 4) msg/error 都缺失且未知码 → 通用中文 + 错误码，不含原始技术字段。
    emitManualOrderSubmitted({ signal_id: "sig-generic" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-generic",
        status: "REJECTED",
        error_code: undefined,
        code: undefined,
        result_code: "UNKNOWN_REJECT",
        msg: undefined,
        error: undefined,
      }),
    );
    expect(String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "")).toBe(
      "rb2701：报单已被网关拒绝（错误码：UNKNOWN_REJECT）；请到挂单/委托列表核对订单状态后重试；若持续失败请联系管理员",
    );

    const toastCount = notifierMessageMock.error.mock.calls.length;
    // 不匹配：策略单 / 其他 signal / 其他账号 / 其他频道。
    emitStatusOn(subscription, quoteRejectionPayload({ instance_id: "strategy", signal_id: "sig-generic" }));
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "other-signal" }));
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-generic", account_id: 22 }));
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-generic" }), "trade.order.status.acct.22");
    expect(notifierMessageMock.error.mock.calls.length).toBe(toastCount);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    window.removeEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
  });

  it("柜台拒绝 BROKER_REJECTED 经 REJECTED 回执：无 message 用映射、有 message 优先展示柜台原因", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);

    // 无 msg：result_code 回退 BROKER_REJECTED → 中文标题 + 下一步 + 错误码。
    emitManualOrderSubmitted({ signal_id: "sig-broker-bare" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-broker-bare",
        status: "REJECTED",
        error_code: undefined,
        code: undefined,
        result_code: "BROKER_REJECTED",
        msg: undefined,
        error: undefined,
      }),
    );
    const bareText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(bareText).toContain("柜台拒绝报单");
    expect(bareText).toContain("BROKER_REJECTED");
    expect(bareText).toContain("请核对限价、交易时段、资金和持仓是否满足要求后重新下单");
    expect(bareText).toContain("具体原因以柜台回报为准");

    // 有 msg：保留柜台原因（中文）并补下一步，不出现原始堆栈/API 原文。
    const reason = "柜台拒绝报单：资金不足；请核对限价/交易时段/资金/持仓后重新下单";
    emitManualOrderSubmitted({ signal_id: "sig-broker-msg" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-broker-msg",
        status: "REJECTED",
        error_code: "BROKER_REJECTED",
        msg: reason,
      }),
    );
    const msgText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(msgText).toContain(reason);
    expect(msgText).toContain("BROKER_REJECTED");
    expect(msgText).toContain("具体原因以柜台回报为准");
    expect(msgText).not.toContain("API /api");
    wrapper.unmount();
  });

  it("合约主数据校验码经 REJECTED 回执（无 msg）仍可读：CONTRACT_MASTER_UNAVAILABLE / CONTRACT_EXPIRED", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);

    emitManualOrderSubmitted({ signal_id: "sig-master" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-master",
        status: "REJECTED",
        error_code: undefined,
        code: undefined,
        result_code: "CONTRACT_MASTER_UNAVAILABLE",
        msg: undefined,
        error: undefined,
      }),
    );
    const masterText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(masterText).toContain("合约主数据暂不可用，无法校验");
    expect(masterText).toContain("CONTRACT_MASTER_UNAVAILABLE");
    expect(masterText).toContain("刷新合约主数据");
    expect(masterText).not.toContain("Traceback");

    emitManualOrderSubmitted({ signal_id: "sig-expired-contract" });
    emitStatusOn(
      subscription,
      quoteRejectionPayload({
        signal_id: "sig-expired-contract",
        status: "REJECTED",
        error_code: undefined,
        code: "CONTRACT_EXPIRED",
        msg: undefined,
        error: undefined,
      }),
    );
    const expiredText = String(notifierMessageMock.error.mock.calls.at(-1)?.[0] ?? "");
    expect(expiredText).toContain("该合约已到期");
    expect(expiredText).toContain("CONTRACT_EXPIRED");
    expect(expiredText).toContain("换月到未到期合约");
    wrapper.unmount();
  });

  it("outbox 60s 到期回执在提交后 65s 到达仍会提示：观察窗必须长于 outbox TTL", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);
    vi.useFakeTimers();
    emitManualOrderSubmitted({ signal_id: "sig-outbox-expiry", contract: "ag2702" });
    vi.advanceTimersByTime(65_000);
    emitStatusOn(subscription, {
      instance_id: "manual",
      status: "REJECTED",
      signal_id: "sig-outbox-expiry",
      contract: "ag2702",
      account_id: 11,
      outbox_status: "EXPIRED",
      error_code: "ORDER_EXPIRED",
      msg: "拒绝执行：指令已过期（未在有效期内送达交易出口）",
    });
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);
    const text = String(notifierMessageMock.error.mock.calls[0]?.[0] ?? "");
    expect(text).toContain("报单已过期，未送达交易出口");
    expect(text).toContain("ORDER_EXPIRED");
    expect(text).toContain("确认交易账号会话已恢复后重新下单");
    wrapper.unmount();
  });

  it("消除订阅建立前竞态：SSE 早于 submitted 先缓冲不提示，submitted 到达后立即提示；缓冲/pending 观察窗过期", async () => {
    const errors: ManualOrderStatusErrorDetail[] = [];
    const errorListener = (event: Event) => errors.push((event as CustomEvent<ManualOrderStatusErrorDetail>).detail);
    window.addEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);

    // 拒单先到（尚无 pending）：只进观察窗缓冲，不弹 toast。
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-race", status: "REJECTED" }));
    expect(notifierMessageMock.error).not.toHaveBeenCalled();
    expect(errors).toHaveLength(0);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);

    // submitted 后到：立即提示并派发面板事件；仍不新建连接。
    emitManualOrderSubmitted({ signal_id: "sig-race", contract: "rb2701" });
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);
    expect(notifierMessageMock.error).toHaveBeenCalledWith(QUOTE_UNAVAILABLE_TEXT, { duration: 8000 });
    expect(errors).toHaveLength(1);
    expect(errors[0]).toMatchObject({ account_id: 11, signal_id: "sig-race", contract: "rb2701", error_code: "QUOTE_UNAVAILABLE" });
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);

    // 观察窗过期：buffer 与 pending 过期后不再提示。
    vi.useFakeTimers();
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-expired-buffer", status: "REJECTED" }));
    vi.advanceTimersByTime(MANUAL_ORDER_STATUS_WATCH_TTL_MS);
    emitManualOrderSubmitted({ signal_id: "sig-expired-buffer" });
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);

    emitManualOrderSubmitted({ signal_id: "sig-expired-pending" });
    vi.advanceTimersByTime(MANUAL_ORDER_STATUS_WATCH_TTL_MS);
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-expired-pending", status: "ERROR" }));
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1); // pending 已过期 → 仅进缓冲，不弹
    vi.advanceTimersByTime(MANUAL_ORDER_STATUS_WATCH_TTL_MS);
    emitManualOrderSubmitted({ signal_id: "sig-expired-pending" });
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1); // 缓冲也过期 → 不弹
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
    wrapper.unmount();
    window.removeEventListener(MANUAL_ORDER_STATUS_ERROR_EVENT, errorListener);
  });

  it("终态清理 pending：FILLED 后迟到拒单不弹；PARTIAL 继续等待；非 manual 忽略", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);

    emitManualOrderSubmitted({ signal_id: "sig-filled" });
    emitStatusOn(subscription, { instance_id: "manual", status: "FILLED", signal_id: "sig-filled", contract: "rb2701", account_id: 11 });
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-filled" }));
    expect(notifierMessageMock.error).not.toHaveBeenCalled(); // pending 已清理 → 仅缓冲

    emitManualOrderSubmitted({ signal_id: "sig-partial" });
    emitStatusOn(subscription, { instance_id: "manual", status: "PARTIAL", signal_id: "sig-partial", contract: "rb2701", account_id: 11 });
    emitStatusOn(subscription, {
      instance_id: "strategy",
      status: "ERROR",
      signal_id: "sig-partial",
      error_code: "QUOTE_UNAVAILABLE",
      contract: "rb2701",
      account_id: 11,
    });
    expect(notifierMessageMock.error).not.toHaveBeenCalled();
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-partial" }));
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1); // PARTIAL 后仍 pending，匹配 ERROR 才弹

    // 非 manual 的 ERROR 不弹、不缓冲；后续 submitted 不会因它弹。
    emitManualOrderSubmitted({ signal_id: "sig-strategy-ignored" });
    emitStatusOn(subscription, quoteRejectionPayload({ instance_id: "strategy", signal_id: "sig-strategy-ignored" }));
    emitManualOrderSubmitted({ signal_id: "sig-strategy-ignored" });
    expect(notifierMessageMock.error).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("切号/owner只读/注销/卸载：清理 pending/缓冲与旧订阅，每个 active 账号只保留一条连接", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);
    const subA = subscriptionFor(11);

    // 旧账号遗留 pending + 缓冲。
    emitManualOrderSubmitted({ signal_id: "sig-pending-a" });
    emitStatusOn(subA, quoteRejectionPayload({ signal_id: "sig-buffered-a" }));

    // 切到账号 22：关闭旧订阅、清理状态、只为 22 建一条新订阅。
    useTradeAccountsStore().accounts = [tradeAccountFixture({ id: 22, owner_id: 1, name: "模拟二号", is_active: true })];
    await flushPromises();
    expect(subA.unsubscribe).toHaveBeenCalledTimes(1);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(2);
    const subB = subscriptionFor(22);
    expect(subB.channels).toEqual(["trade.order.status.acct.22"]);
    // 旧连接迟到的拒单不得串到新账号。
    emitStatusOn(subA, quoteRejectionPayload({ signal_id: "sig-pending-a" }));
    emitStatusOn(subB, quoteRejectionPayload({ signal_id: "sig-pending-a", account_id: 11 }));
    emitManualOrderSubmitted({ account_id: 22, signal_id: "sig-pending-a" });
    expect(notifierMessageMock.error).not.toHaveBeenCalled();

    // owner 只读：关闭订阅且不再新建；恢复后重建。
    useOwnerScopeStore().ownerId = 2;
    await flushPromises();
    expect(subB.unsubscribe).toHaveBeenCalledTimes(1);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(2);
    useOwnerScopeStore().ownerId = null;
    await flushPromises();
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(3);
    const subB2 = subscriptionFor(22);
    expect(subB2.channels).toEqual(["trade.order.status.acct.22"]);

    // 注销（无 active 账号）：关闭订阅且不新建。
    useTradeAccountsStore().accounts = [];
    await flushPromises();
    expect(subB2.unsubscribe).toHaveBeenCalledTimes(1);
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(3);

    // 重新登录切回账号 11：再建一条；卸载关闭。
    useTradeAccountsStore().accounts = [tradeAccountFixture({ id: 11, owner_id: 1, name: "模拟一号", is_active: true })];
    await flushPromises();
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(4);
    const subA2 = subscriptionFor(11);
    wrapper.unmount();
    expect(subA2.unsubscribe).toHaveBeenCalledTimes(1);
  });

  it("非当前账号的 submitted / 无效 detail 不建立 pending；订阅仍只有一条", async () => {
    const wrapper = mountOrderStatusNotifier();
    await flushPromises();
    const subscription = subscriptionFor(11);
    emitManualOrderSubmitted({ account_id: 22, signal_id: "sig-wrong-account" });
    emitManualOrderSubmitted({ signal_id: "" });
    window.dispatchEvent(new CustomEvent(MANUAL_ORDER_SUBMITTED_EVENT, { detail: null }));
    // 若误建 pending，上面的 ERROR 会立即 toast；当前应仅缓冲（不提示）。
    emitStatusOn(subscription, quoteRejectionPayload({ signal_id: "sig-wrong-account" }));
    expect(notifierMessageMock.error).not.toHaveBeenCalled();
    expect(notifierStreamMock.subscribeStream).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });
});
