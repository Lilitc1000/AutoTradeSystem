/** 版本/策略/实例停止的统一内容型确认弹窗（禁止 window.confirm）。
 *
 *  只负责确认状态与执行；停止单实例时若实例未运行则转交启动回调。
 *  失败明细保留弹窗（部分停止失败），便于用户重试或逐个停止。
 */

import { computed, ref, type ComputedRef, type Ref } from "vue";
import type { MessageApi } from "naive-ui";
import {
  strategiesApi,
  type StrategyDetail,
  type StrategyInstance,
} from "../../../api/strategies";
import { errorText } from "../../../lib/errors";
import { isActiveInstanceStatus } from "../../../lib/strategy_display";
import type { StrategyBusyState } from "../lib/detail_form";

export interface ConfirmState {
  kind: "switch" | "delete-version" | "delete-strategy" | "stop-instance" | "stop-all";
  title: string;
  version: number | null;
  /** 停止单实例时的目标；其他操作不用。 */
  instanceId?: string | null;
  confirmText: string;
}

export interface StrategyVersionActionsOptions {
  detail: Ref<StrategyDetail | null>;
  running: ComputedRef<boolean>;
  busy: Ref<StrategyBusyState>;
  message: MessageApi;
  applyDetail: (detail: StrategyDetail, preferred?: number | null) => void;
  load: () => Promise<void>;
  refreshInstances: () => Promise<void>;
  refreshDetailOnly: () => Promise<void>;
  startInstance: (inst: StrategyInstance) => Promise<void>;
  isInstanceBusy: () => boolean;
  navigateToStrategies: () => Promise<unknown>;
}

export function useStrategyVersionActions(options: StrategyVersionActionsOptions) {
  const confirmState = ref<ConfirmState | null>(null);
  const confirmBusy = ref(false);
  const confirmError = ref<string | null>(null);

  const confirmOpen = computed({
    get: () => confirmState.value !== null,
    set: (value: boolean) => {
      if (!value) closeConfirm();
    },
  });

  const confirmTitle = computed(() => confirmState.value?.title ?? "请确认");
  const confirmConsequence = computed(() => {
    const kind = confirmState.value?.kind;
    if (kind === "switch") {
      return "切换只影响新建实例与详情默认版本；运行中实例仍沿用已绑版本，不会自动切换。";
    }
    if (kind === "delete-version") {
      return "删除后不可恢复；被实例或回测记录引用的版本会被后端拒绝删除。";
    }
    if (kind === "stop-instance" || kind === "stop-all") {
      // 统一停止语义：只停策略运行，不触碰持仓。
      return "停止只结束策略运行，不会自动平仓；已有持仓请在策略内平仓，或确认保护单后手工处理。";
    }
    // R-22：历史回测不阻塞删除；历史报告保留策略名，实例/进行中回测仍会阻塞。
    return "删除后不可恢复；历史回测记录会保留，并继续显示该策略名称。策略仍有运行实例时请先停止并删除实例；存在进行中的回测时请先等待完成或取消。";
  });

  function requestSwitchVersion(version: number) {
    if (!options.detail.value || options.busy.value) return;
    if (options.running.value) {
      options.message.warning("存在运行中实例，请先停止实例再切换版本");
      return;
    }
    confirmError.value = null;
    confirmState.value = {
      kind: "switch",
      title: "切换当前版本",
      version,
      confirmText: "确认切换",
    };
  }

  function requestDeleteVersion(version: number) {
    if (!options.detail.value || options.busy.value) return;
    if (options.running.value) {
      options.message.warning("存在运行中实例，请先停止实例再删除版本");
      return;
    }
    confirmError.value = null;
    confirmState.value = {
      kind: "delete-version",
      title: "删除版本",
      version,
      confirmText: "删除版本",
    };
  }

  function requestDeleteStrategy() {
    if (!options.detail.value || options.busy.value) return;
    confirmError.value = null;
    confirmState.value = {
      kind: "delete-strategy",
      title: "删除策略",
      version: null,
      confirmText: "删除策略",
    };
  }

  function requestStopInstance(inst: StrategyInstance) {
    if (!options.detail.value || options.busy.value || options.isInstanceBusy()) return;
    if (!isActiveInstanceStatus(inst.status)) {
      void options.startInstance(inst);
      return;
    }
    confirmError.value = null;
    confirmState.value = {
      kind: "stop-instance",
      title: "停止实例",
      version: null,
      instanceId: inst.instance_id,
      confirmText: "停止实例",
    };
  }

  function requestStopAll() {
    if (!options.detail.value || options.busy.value) return;
    confirmError.value = null;
    confirmState.value = {
      kind: "stop-all",
      title: "停止全部实例",
      version: null,
      instanceId: null,
      confirmText: "停止全部实例",
    };
  }

  function closeConfirm() {
    if (confirmBusy.value) return;
    confirmState.value = null;
    confirmError.value = null;
  }

  async function runConfirm() {
    const state = confirmState.value;
    if (!state || confirmBusy.value || !options.detail.value) return;
    confirmBusy.value = true;
    confirmError.value = null;
    try {
      if (state.kind === "switch" && state.version !== null) {
        options.busy.value = "switch";
        const next = await strategiesApi.switchVersion(
          options.detail.value.strategy_id,
          state.version,
        );
        options.applyDetail(next, state.version);
        options.message.success(`当前版本已切换为 v${state.version}`);
      } else if (state.kind === "delete-version" && state.version !== null) {
        options.busy.value = "delete";
        await strategiesApi.deleteVersion(options.detail.value.strategy_id, state.version);
        options.message.success(`v${state.version} 已删除`);
        await options.load();
      } else if (state.kind === "delete-strategy") {
        options.busy.value = "delete-strategy";
        await strategiesApi.deleteStrategy(options.detail.value.strategy_id);
        options.message.success("策略已删除");
        confirmState.value = null;
        await options.navigateToStrategies();
        return;
      } else if (state.kind === "stop-instance" && state.instanceId) {
        options.busy.value = "stop";
        await strategiesApi.stop(state.instanceId);
        options.message.success("实例已停止，未自动平仓");
        await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
      } else if (state.kind === "stop-all") {
        options.busy.value = "stop";
        const result = await strategiesApi.stopStrategy(options.detail.value.strategy_id);
        const failed = result.failed ?? [];
        if (failed.length) {
          confirmError.value = `部分实例停止失败：${failed
            .map((item) => `${item.instance_id}（${item.message || item.code}）`)
            .join("；")}`;
          await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
          // 保留确认弹窗显示失败原因，便于用户重试/逐个停止。
          return;
        }
        options.message.success("已停止全部实例，未自动平仓");
        await Promise.all([options.refreshInstances(), options.refreshDetailOnly()]);
      }
      confirmState.value = null;
    } catch (e) {
      confirmError.value = errorText(e);
    } finally {
      confirmBusy.value = false;
      options.busy.value = "";
    }
  }

  return {
    confirmState,
    confirmBusy,
    confirmError,
    confirmOpen,
    confirmTitle,
    confirmConsequence,
    requestSwitchVersion,
    requestDeleteVersion,
    requestDeleteStrategy,
    requestStopInstance,
    requestStopAll,
    closeConfirm,
    runConfirm,
  };
}
