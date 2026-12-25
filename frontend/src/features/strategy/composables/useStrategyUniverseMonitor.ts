/** 策略详情/监控的自动跟踪实例名单状态加载与轮询。
 *
 *  只拉取 `universe_mode=auto_turnover` 的实例；普通实例不发请求、不展示名单卡。
 *  轮询静默：不亮按钮 loading、不清空上次成功数据；失败保留旧数据并在页面标注过期。
 *  请求按实例序号丢弃旧响应；切换策略时由页面 reset 清空。
 */

import { onBeforeUnmount, onMounted, ref, watch, type ComputedRef, type Ref } from "vue";
import { ApiAbortError } from "../../../api/client";
import { strategiesApi, type InstanceUniverseResponse, type StrategyInstance } from "../../../api/strategies";
import { errorText } from "../../../lib/errors";

const POLL_INTERVAL_MS = 5000;

export function useStrategyUniverseMonitor(instances: ComputedRef<StrategyInstance[]>) {
  const universes = ref<Record<string, InstanceUniverseResponse>>({});
  const loading = ref<Record<string, boolean>>({});
  const errors = ref<Record<string, string | null>>({});
  let _pollTimer: number | null = null;
  const _seq: Record<string, number> = {};

  function autoIds(): string[] {
    return instances.value.filter((item) => item.universe_mode === "auto_turnover").map((item) => item.instance_id);
  }

  async function refreshInstance(instanceId: string, options: { silent?: boolean } = {}): Promise<void> {
    if (!instanceId || !autoIds().includes(instanceId)) return;
    const seq = (_seq[instanceId] ?? 0) + 1;
    _seq[instanceId] = seq;
    if (!options.silent) loading.value = { ...loading.value, [instanceId]: true };
    try {
      const response = await strategiesApi.instanceUniverse(instanceId);
      if (_seq[instanceId] !== seq) return;
      universes.value = { ...universes.value, [instanceId]: response };
      errors.value = { ...errors.value, [instanceId]: null };
    } catch (e) {
      if (_seq[instanceId] !== seq) return;
      if (e instanceof ApiAbortError) return;
      errors.value = { ...errors.value, [instanceId]: errorText(e, "跟踪名单加载失败") };
    } finally {
      if (_seq[instanceId] === seq && !options.silent) {
        loading.value = { ...loading.value, [instanceId]: false };
      }
    }
  }

  async function refreshAll(options: { silent?: boolean } = {}): Promise<void> {
    const ids = autoIds();
    await Promise.all(ids.map((id) => refreshInstance(id, { silent: options.silent ?? Boolean(universes.value[id]) })));
  }

  function reset(): void {
    for (const key of Object.keys(_seq)) _seq[key] += 1;
    universes.value = {};
    loading.value = {};
    errors.value = {};
  }

  function startPolling(): void {
    if (_pollTimer !== null) return;
    _pollTimer = window.setInterval(() => {
      if (document.hidden) return;
      if (autoIds().length === 0) return;
      void refreshAll({ silent: true });
    }, POLL_INTERVAL_MS);
  }

  function stopPolling(): void {
    if (_pollTimer !== null) {
      window.clearInterval(_pollTimer);
      _pollTimer = null;
    }
  }

  watch(
    () => instances.value.map((item) => `${item.instance_id}:${item.universe_mode ?? ""}`).join("|"),
    () => {
      if (autoIds().length === 0) return;
      void refreshAll();
    },
    { immediate: true },
  );

  onMounted(startPolling);
  onBeforeUnmount(stopPolling);

  return {
    universes: universes as Ref<Record<string, InstanceUniverseResponse>>,
    loading,
    errors,
    refreshInstance,
    refreshAll,
    reset,
  };
}
