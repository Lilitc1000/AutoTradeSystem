/** 策略详情数据层：详情/实例加载、版本选择与运行态派生。
 *
 *  不直接持有编辑器/运行检查状态：详情应用后通过回调通知调用方重载编辑器，
 *  避免 data ↔ editor ↔ dry-run 相互 import 成环。
 */

import { computed, ref, type ComputedRef, type Ref } from "vue";
import {
  strategiesApi,
  type StrategyDetail,
  type StrategyInstance,
} from "../../../api/strategies";
import { errorText } from "../../../lib/errors";
import {
  instancesOf,
  runStateOf,
  strategySummaryText,
} from "../../../lib/strategy_display";

export interface StrategyDetailDataOptions {
  strategyId: ComputedRef<string>;
  /** 实例刷新失败写入操作错误区（与原页面 actionError 一致）。 */
  actionError: Ref<string | null>;
  /** 详情已应用：调用方据此重载编辑器并作废在途运行检查。 */
  onDetailApplied: (preferred?: number | null) => void;
  /** 详情刷新发起时作废在途运行检查。 */
  onInvalidateDryRun: () => void;
}

export function useStrategyDetailData(options: StrategyDetailDataOptions) {
  const loading = ref(false);
  const error = ref<string | null>(null);
  const detail = ref<StrategyDetail | null>(null);
  const instances = ref<StrategyInstance[]>([]);
  const selectedVersion = ref<number | null>(null);

  const versions = computed(() => detail.value?.versions ?? []);
  const currentVersion = computed(() => {
    const explicit = detail.value?.current_version;
    if (explicit !== null && explicit !== undefined) return explicit;
    return versions.value[versions.value.length - 1]?.version ?? null;
  });
  const selected = computed(
    () =>
      versions.value.find((item) => item.version === selectedVersion.value) ??
      versions.value.find((item) => item.version === currentVersion.value) ??
      null,
  );
  const strategyInstances = computed(() => instancesOf(instances.value, detail.value?.id));
  const summary = computed(() =>
    runStateOf(detail.value?.instance_summary, strategyInstances.value),
  );
  const running = computed(
    () => detail.value?.risk_editable === false || summary.value.running > 0,
  );
  const riskEditable = computed(() => detail.value?.risk_editable ?? !running.value);
  const kind = computed(() => detail.value?.kind ?? "LEGACY");
  const legacy = computed(
    () => detail.value?.runnable === false || kind.value === "LEGACY",
  );
  // B8-D：IR/CODE 可保存新版本（新契约必须带 PLAN）；LEGACY 只读，运行中只读。
  const canModifyVersion = computed(() => !running.value && !legacy.value);
  const summaryText = computed(() =>
    strategySummaryText(detail.value?.universe, strategyInstances.value),
  );

  /** F-23：切换策略/刷新时用序号丢弃旧响应，避免 A 的迟到详情覆盖后选中的 B。 */
  let _detailSeq = 0;
  let _instancesSeq = 0;

  function applyDetail(next: StrategyDetail, preferred?: number | null) {
    detail.value = next;
    const target =
      preferred ?? next.current_version ?? next.versions[next.versions.length - 1]?.version ?? null;
    selectedVersion.value = next.versions.some((item) => item.version === target)
      ? target
      : (next.versions[next.versions.length - 1]?.version ?? null);
    options.onDetailApplied(selectedVersion.value);
  }

  async function load() {
    if (!options.strategyId.value) return;
    const detailSeq = ++_detailSeq;
    const instancesSeq = ++_instancesSeq;
    loading.value = true;
    error.value = null;
    try {
      const [nextDetail, nextInstances] = await Promise.all([
        strategiesApi.get(options.strategyId.value),
        strategiesApi.instances(),
      ]);
      if (detailSeq !== _detailSeq) return;
      if (instancesSeq === _instancesSeq) instances.value = nextInstances.instances;
      applyDetail(nextDetail, selectedVersion.value);
    } catch (e) {
      if (detailSeq !== _detailSeq) return;
      error.value = errorText(e);
    } finally {
      if (detailSeq === _detailSeq) loading.value = false;
    }
  }

  async function refreshInstances() {
    const seq = ++_instancesSeq;
    try {
      const next = await strategiesApi.instances();
      if (seq !== _instancesSeq) return;
      instances.value = next.instances;
    } catch (e) {
      if (seq !== _instancesSeq) return;
      options.actionError.value = errorText(e);
    }
  }

  /** 启停后只刷新详情字段，保留未保存的编辑内容。 */
  async function refreshDetailOnly() {
    if (!detail.value) return;
    // 详情刷新一经发起即作废在途运行检查（其基于旧详情/草稿），迟到响应不得回填。
    options.onInvalidateDryRun();
    const seq = ++_detailSeq;
    try {
      const next = await strategiesApi.get(detail.value.strategy_id);
      if (seq !== _detailSeq) return;
      detail.value = next;
      if (
        selectedVersion.value !== null &&
        !next.versions.some((item) => item.version === selectedVersion.value)
      ) {
        selectedVersion.value = next.current_version ?? null;
        options.onDetailApplied(selectedVersion.value);
      }
    } catch (e) {
      if (seq !== _detailSeq) return;
      options.actionError.value = errorText(e);
    }
  }

  function selectVersion(version: number) {
    if (selectedVersion.value === version) return;
    selectedVersion.value = version;
    options.onDetailApplied(selectedVersion.value);
  }

  /** 切换策略：作废旧请求并清空旧详情，避免 A 的详情在 B 页面继续显示。 */
  function resetState() {
    _detailSeq += 1;
    _instancesSeq += 1;
    selectedVersion.value = null;
    detail.value = null;
    instances.value = [];
    error.value = null;
  }

  return {
    loading,
    error,
    detail,
    instances,
    selectedVersion,
    versions,
    currentVersion,
    selected,
    strategyInstances,
    summary,
    running,
    riskEditable,
    kind,
    legacy,
    canModifyVersion,
    summaryText,
    load,
    refreshInstances,
    refreshDetailOnly,
    applyDetail,
    selectVersion,
    resetState,
  };
}
