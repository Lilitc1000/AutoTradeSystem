<script setup lang="ts">
/** 手工报单异步拒单提示（renderless，挂在 App.vue 的 n-message-provider 内）。
 *
 *  生命周期（消除“每单一条 EventSource”与订阅建立前竞态）：
 *  - 当前 active 账号始终只保留一条 `trade.order.status.acct.<id>` 订阅（App 挂载/切号建立）；
 *    owner 只读 / 注销 / 卸载时关闭；不跨账号泄漏。
 *  - 收到 manual ERROR/REJECTED 压入约 180s 缓冲（key=signal_id）；若已收到该单 submitted 则立即
 *    提示并清理，否则等 submitted 到达后从缓冲取出——即使 SSE 早于 HTTP 响应/事件派发也不丢。
 *  - 只匹配 instance_id=manual、signal_id、account；非 manual/非 ERROR|REJECTED 忽略。
 *  - error_code 依次回退 error_code → code → result_code；msg 回退 msg → error → 通用中文；
 *    文案不展示原始堆栈；同 signal_id+error_code 只 toast 一次（面板回传仍同步）。
 *  - pending 按 signal_id 管理，ERROR/REJECTED/终态/观察窗超时/切号/owner只读/卸载时清理；
 *    观察窗长于 outbox 有效期，保证 60s 到期回执到达时 pending 尚未清理。
 */
import { onBeforeUnmount, onMounted, watch } from "vue";
import { useMessage } from "naive-ui";
import type { OrderStatusEvent } from "../api/manual_order";
import { subscribeStream } from "../api/stream";
import { useOwnerScopeStore } from "../stores/ownerScope";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import type { StreamMessage } from "../api/types";
import {
  MANUAL_ORDER_STATUS_ERROR_EVENT,
  MANUAL_ORDER_STATUS_WATCH_TTL_MS,
  MANUAL_ORDER_SUBMITTED_EVENT,
  manualOrderAsyncErrorText,
  manualOrderStatusDedupeKey,
  parseManualOrderSubmittedDetail,
  type ManualOrderStatusErrorDetail,
} from "./orderStatusNotice";

interface PendingOrder {
  accountId: number;
  contract: string;
  timer: ReturnType<typeof setTimeout>;
}

interface BufferedRejection {
  accountId: number;
  contract: string;
  errorCode: string | null;
  message: string;
  timer: ReturnType<typeof setTimeout>;
}

const message = useMessage();
const tradeAccounts = useTradeAccountsStore();
const ownerScope = useOwnerScopeStore();

/** 当前 active 账号的唯一一条订阅（同一时刻至多一条）。 */
let _unsubscribe: (() => void) | null = null;
let _subscribedAccountId: number | null = null;
/** 已提交、等待异步回执的手工单（key=signal_id）。 */
const pending = new Map<string, PendingOrder>();
/** 早于 submitted 到达的拒单事件（key=signal_id，约 180s 过期）。 */
const buffered = new Map<string, BufferedRejection>();
/** 同 signal_id+error_code 只 toast 一次；面板错误事件仍同步，避免重复受理后成功提示残留。 */
const notifiedKeys = new Set<string>();

function _clearTimer(timer: ReturnType<typeof setTimeout>): void {
  clearTimeout(timer);
}

function _cleanupPending(signalId: string): void {
  const entry = pending.get(signalId);
  if (entry === undefined) return;
  pending.delete(signalId);
  _clearTimer(entry.timer);
}

function _cleanupBuffered(signalId: string): void {
  const entry = buffered.get(signalId);
  if (entry === undefined) return;
  buffered.delete(signalId);
  _clearTimer(entry.timer);
}

function _clearTransient(): void {
  for (const signalId of Array.from(pending.keys())) _cleanupPending(signalId);
  for (const signalId of Array.from(buffered.keys())) _cleanupBuffered(signalId);
}

function _closeSubscription(): void {
  if (_unsubscribe !== null) {
    try {
      _unsubscribe();
    } catch {
      // 取消订阅失败不得阻断切号/卸载
    }
    _unsubscribe = null;
  }
  _subscribedAccountId = null;
}

function _dispatchStatusError(detail: ManualOrderStatusErrorDetail): void {
  window.dispatchEvent(new CustomEvent<ManualOrderStatusErrorDetail>(MANUAL_ORDER_STATUS_ERROR_EVENT, { detail }));
}

function _notifyRejection(entry: { accountId: number; signalId: string; contract: string; errorCode: string | null; message: string }): void {
  const dedupeKey = manualOrderStatusDedupeKey(entry.signalId, entry.errorCode);
  if (!notifiedKeys.has(dedupeKey)) {
    notifiedKeys.add(dedupeKey);
    message.error(entry.message, { duration: 8000 });
  }
  // 即使 toast 已去重，也同步面板：重复受理响应可能又写入了“已提交”，需再次撤回。
  _dispatchStatusError({
    account_id: entry.accountId,
    signal_id: entry.signalId,
    contract: entry.contract,
    error_code: entry.errorCode,
    message: entry.message,
  });
}

function _nonEmptyString(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const text = value.trim();
  return text === "" ? null : text;
}

function _pickErrorCode(event: Partial<OrderStatusEvent> & Record<string, unknown>): string | null {
  return _nonEmptyString(event.error_code) ?? _nonEmptyString(event.code) ?? _nonEmptyString(event.result_code);
}

function _pickMsg(event: Partial<OrderStatusEvent> & Record<string, unknown>): string | null {
  return _nonEmptyString(event.msg) ?? _nonEmptyString(event.error);
}

function _eventAccount(event: { account_id?: unknown }): number | null {
  const raw = event.account_id;
  if (typeof raw === "number" && Number.isInteger(raw)) return raw;
  if (typeof raw === "string" && raw.trim() !== "") {
    const parsed = Number(raw);
    if (Number.isInteger(parsed)) return parsed;
  }
  return null;
}

function _onStatusMessage(accountId: number, msg: StreamMessage): void {
  if (_subscribedAccountId !== accountId) return;
  if (msg.channel !== `trade.order.status.acct.${accountId}`) return;
  const payload = msg.payload;
  if (payload === null || typeof payload !== "object") return;

  const event = payload as Partial<OrderStatusEvent> & Record<string, unknown>;
  if (event.instance_id !== "manual") return;
  const eventAccount = _eventAccount(event);
  if (eventAccount !== null && eventAccount !== accountId) return;
  const signalId = _nonEmptyString(event.signal_id);
  if (signalId === null) return;
  const status: string = typeof event.status === "string" ? event.status : "";
  const contract = _nonEmptyString(event.contract) ?? pending.get(signalId)?.contract ?? "";

  const isRejection = status === "ERROR" || status === "REJECTED";
  if (isRejection) {
    const errorCode = _pickErrorCode(event);
    const text = manualOrderAsyncErrorText({ error_code: errorCode, msg: _pickMsg(event), contract });
    const pendingEntry = pending.get(signalId);
    if (pendingEntry !== undefined) {
      // 已提交：立即提示并清理 pending/缓冲。
      _notifyRejection({ accountId, signalId, contract: contract || pendingEntry.contract, errorCode, message: text });
      _cleanupPending(signalId);
      _cleanupBuffered(signalId);
      return;
    }
    // 尚未收到 submitted：先缓冲，等 submitted 到达时立即提示（避免订阅/事件先后竞态）。
    if (notifiedKeys.has(manualOrderStatusDedupeKey(signalId, errorCode))) return;
    _cleanupBuffered(signalId);
    const timer = setTimeout(() => _cleanupBuffered(signalId), MANUAL_ORDER_STATUS_WATCH_TTL_MS);
    buffered.set(signalId, { accountId, contract, errorCode, message: text, timer });
    return;
  }
  // 终态（成功/撤单）静默清理；PARTIAL 等其他状态继续等待。
  if (status === "FILLED" || status === "CANCELLED") {
    _cleanupPending(signalId);
    _cleanupBuffered(signalId);
  }
}

function _onSubmitted(raw: Event): void {
  const detail = parseManualOrderSubmittedDetail((raw as CustomEvent<unknown>).detail);
  if (detail === null) return;
  const accountId = tradeAccounts.activeId;
  if (accountId === null || detail.account_id !== accountId || ownerScope.viewingOther) return;
  if (pending.has(detail.signal_id)) return;
  const bufferedEntry = buffered.get(detail.signal_id);
  if (bufferedEntry !== undefined) {
    // SSE 早于 submitted：立即提示并清理缓冲（不新建/重启订阅）。
    _notifyRejection({
      accountId,
      signalId: detail.signal_id,
      contract: bufferedEntry.contract || detail.contract,
      errorCode: bufferedEntry.errorCode,
      message: bufferedEntry.message,
    });
    _cleanupBuffered(detail.signal_id);
    _cleanupPending(detail.signal_id);
    return;
  }
  const timer = setTimeout(() => _cleanupPending(detail.signal_id), MANUAL_ORDER_STATUS_WATCH_TTL_MS);
  pending.set(detail.signal_id, { accountId, contract: detail.contract, timer });
}

/** 当前 active 账号维护唯一一条订阅；切号/owner只读/注销时重建或关闭。 */
function _syncAccountSubscription(): void {
  const accountId = tradeAccounts.activeId;
  const allowed = accountId !== null && !ownerScope.viewingOther;
  if (!allowed) {
    _closeSubscription();
    _clearTransient();
    return;
  }
  if (_subscribedAccountId === accountId && _unsubscribe !== null) return;
  _closeSubscription();
  _clearTransient();
  _subscribedAccountId = accountId;
  try {
    _unsubscribe = subscribeStream([`trade.order.status.acct.${accountId}`], {
      onMessage: (msg: StreamMessage) => _onStatusMessage(accountId, msg),
      onError: (err) => {
        if (!err.retryable) {
          // 终止性订阅错误（作用域/权限）：关闭本账号订阅，待切号/重新挂载恢复。
          _closeSubscription();
        }
      },
    });
  } catch {
    _unsubscribe = null;
    _subscribedAccountId = null;
  }
}

watch(
  () => [tradeAccounts.activeId, ownerScope.viewingOther] as const,
  () => _syncAccountSubscription(),
  { immediate: true, flush: "sync" },
);

onMounted(() => window.addEventListener(MANUAL_ORDER_SUBMITTED_EVENT, _onSubmitted));
onBeforeUnmount(() => {
  window.removeEventListener(MANUAL_ORDER_SUBMITTED_EVENT, _onSubmitted);
  _closeSubscription();
  _clearTransient();
});
</script>

<template>
  <span v-if="false" aria-hidden="true" />
</template>
