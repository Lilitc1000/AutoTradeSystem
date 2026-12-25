/** 新建回测表单/数据加载/提交（从 BacktestView 抽出）。
 *
 *  约束保持：策略详情快速切换用 `_strategyDetailSeq` + 当前 id 双校验（F-101）；
 *  先展示策略列表再后台补 runnable（历史只读版本不可创建/重跑）；
 *  品种默认勾选散户高/中，已有选择不覆盖，stale 时保持空并提示手动选择。
 */

import { computed, reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { useMessage } from "naive-ui";
import { backtestApi, type BacktestJobPayload, type RollAdjustMode } from "../../../api/backtest";
import { marketApi, type InstrumentItem, type LiquidityMeta } from "../../../api/market";
import { strategiesApi, type StrategyBrief, type StrategyDetail, type StrategyVersion } from "../../../api/strategies";
import { backtestAutoCreateErrorText } from "../../../lib/backtestUniverse";
import { errorText } from "../../../lib/errors";
import { policyForVersion } from "../../../lib/instanceUniverse";
import { autoPolicyOfPlan, type RollingUniversePolicy } from "../../../lib/rollingUniverse";
import { defaultStrategyId } from "../../../lib/strategy_display";
import { defaultLiquiditySymbols, symbolsFromTreeKeys, treeKeysFromSymbols } from "../../../lib/instrumentGroups";
import { buildParamFields, buildParamValues, validateParamValues, type ParamField } from "../../../lib/paramsSchema";
import { validateDateRange } from "../../../lib/backtest_display";
import { defaultCreateForm, type BacktestCreateForm } from "../lib/create_form";

export function useBacktestCreate(options: { refreshRuns: (query?: { silent?: boolean }) => Promise<void> }) {
  const router = useRouter();
  const message = useMessage();

  const createOpen = ref(false);
  const creating = ref(false);
  const createError = ref<string | null>(null);
  const createForm = reactive<BacktestCreateForm>(defaultCreateForm());

  const strategies = ref<StrategyBrief[]>([]);
  const strategiesLoading = ref(false);
  const strategiesError = ref<string | null>(null);
  let _strategiesSeq = 0;
  const strategyDetail = ref<StrategyDetail | null>(null);
  /** F-101：新建弹窗快速切换策略时，旧策略详情/版本响应不得覆盖新选择。 */
  let _strategyDetailSeq = 0;

  const instruments = ref<InstrumentItem[]>([]);
  const instrumentsLoading = ref(false);
  const instrumentsError = ref<string | null>(null);
  /** 流动性元信息（旧后端缺省 null）；stale 时提示手动选择。 */
  const liquidityMeta = ref<LiquidityMeta | null>(null);

  /** 逆序时即时提示；提交时 validateCreate 也会再拦一次（按钮 disabled 不阻止回显）。 */
  const createDateError = computed(() => validateDateRange(createForm.startDate, createForm.endDate));

  /** R-22/R-24：策略下拉只列本人用户策略（默认副本就是普通策略）；
   *  参数与版本统一取策略最新版本，不提供其他入口。 */
  const strategyOptions = computed(() =>
    strategies.value.map((item) => ({
      label: item.source_template_key ? `${item.name || item.strategy_id}（默认）` : item.name || item.strategy_id,
      value: item.strategy_id,
    })),
  );

  /** 新建回测只使用策略最新版本：优先 current_version，缺失时回退最后一个可运行版本。 */
  const selectedVersion = computed<StrategyVersion | null>(() => {
    const detail = strategyDetail.value;
    if (!detail) return null;
    const versions = detail.versions ?? [];
    const current =
      detail.current_version === null || detail.current_version === undefined
        ? null
        : versions.find((item) => item.version === detail.current_version && item.runnable !== false);
    if (current) return current;
    return [...versions].filter((item) => item.runnable !== false).sort((a, b) => b.version - a.version)[0] ?? null;
  });

  /** 当前回测所选版本的自动跟踪条件；手动版本/旧响应为 null。 */
  const autoPolicy = computed<RollingUniversePolicy | null>(() => {
    const version = selectedVersion.value;
    const fromVersion = policyForVersion(version);
    if (fromVersion) return fromVersion;
    if (version && strategyDetail.value?.current_version === version.version) return autoPolicyOfPlan(strategyDetail.value?.plan);
    return null;
  });
  const autoMode = computed(() => autoPolicy.value !== null || selectedVersion.value?.universe_mode === "auto_turnover");
  /** 自动跟踪回测必须选齐起止日期（首次生效日与区间边界明确）。 */
  const autoDateMissing = computed(() => autoMode.value && (!createForm.startDate || !createForm.endDate));

  /** 参数表单只按最新版本的 schema 渲染（不展示 JSON 文本域）。 */
  const createFields = computed<ParamField[]>(() => {
    if (!createForm.strategyId) return [];
    return buildParamFields(selectedVersion.value?.params_schema ?? {});
  });

  async function loadStrategies() {
    if (strategiesLoading.value) return;
    strategiesLoading.value = true;
    strategiesError.value = null;
    try {
      const list = (await strategiesApi.list()).strategies;
      const seq = ++_strategiesSeq;
      // 先展示列表，避免逐条详情（可能慢/挂起）阻塞回测弹窗。
      strategies.value = list;
      // 历史只读版本不可创建/重跑回测。列表 brief 目前不带 kind/runnable，
      // 后台逐条拉详情补全后过滤；详情失败时保留策略，避免误伤正常策略。
      void Promise.all(
        list.map(async (item) => {
          if (item.runnable !== undefined) return item.runnable;
          try {
            const detail = await strategiesApi.get(item.strategy_id);
            return detail.runnable !== false && detail.kind !== "LEGACY";
          } catch {
            return true;
          }
        }),
      ).then((runnable) => {
        if (seq !== _strategiesSeq) return;
        strategies.value = list.filter((_, index) => runnable[index]);
      });
    } catch (e) {
      strategiesError.value = errorText(e, "策略列表加载失败");
    } finally {
      strategiesLoading.value = false;
    }
  }

  async function loadInstruments() {
    if (instrumentsLoading.value) return;
    instrumentsLoading.value = true;
    instrumentsError.value = null;
    try {
      const resp = await marketApi.instruments();
      instruments.value = resp.instruments;
      liquidityMeta.value = resp.liquidity_meta;
      // 默认勾选散户组高 + 中（后端 default_symbols 权威）；旧响应回退高/中流动性。
      // 已有用户选择时不覆盖；stale 时后端给空集合 → 保持空并提示手动选择。
      if (createForm.symbolKeys.length === 0) {
        createForm.symbolKeys = treeKeysFromSymbols(defaultLiquiditySymbols(instruments.value, liquidityMeta.value));
      }
    } catch (e) {
      instrumentsError.value = errorText(e, "品种列表加载失败，请重试");
    } finally {
      instrumentsLoading.value = false;
    }
  }

  async function openCreate() {
    // 打开弹窗时作废在途的策略详情请求（F-101）。
    _strategyDetailSeq += 1;
    Object.assign(createForm, defaultCreateForm());
    strategyDetail.value = null;
    createError.value = null;
    createOpen.value = true;
    if (strategies.value.length === 0 && !strategiesLoading.value) await loadStrategies();
    // R-22：默认选中本人默认副本；没有副本时退回第一条用户策略。
    // 不 await 详情：品种加载与弹窗交互不能被策略详情请求阻塞（F-101 同源）。
    const initialStrategy = defaultStrategyId(strategies.value);
    if (initialStrategy) void onStrategyChange(initialStrategy);
    if (instruments.value.length === 0 && !instrumentsLoading.value) {
      void loadInstruments();
    } else if (instruments.value.length > 0) {
      // 品种已缓存时不会再走 loadInstruments：这里补默认勾选，避免二次打开弹窗时默认丢失。
      createForm.symbolKeys = treeKeysFromSymbols(defaultLiquiditySymbols(instruments.value, liquidityMeta.value));
    }
  }

  async function onStrategyChange(value: string | number | null) {
    const strategyId = value === null ? "" : String(value);
    // 每次切换都推进序号，旧策略详情响应不得覆盖新选择。
    const seq = ++_strategyDetailSeq;
    createForm.strategyId = strategyId;
    createForm.version = null;
    createForm.paramValues = {};
    strategyDetail.value = null;
    createError.value = null;
    if (!strategyId) return;
    try {
      const detail = await strategiesApi.get(strategyId);
      if (seq !== _strategyDetailSeq || createForm.strategyId !== strategyId) return;
      strategyDetail.value = detail;
      const versions = detail.versions ?? [];
      const current =
        detail.current_version === null || detail.current_version === undefined
          ? null
          : versions.find((item) => item.version === detail.current_version && item.runnable !== false);
      const latest = current ?? [...versions].sort((a, b) => b.version - a.version).find((item) => item.runnable !== false);
      createForm.version = latest?.version ?? null;
    } catch (e) {
      if (seq !== _strategyDetailSeq || createForm.strategyId !== strategyId) return;
      createError.value = errorText(e, "策略详情加载失败");
    }
  }

  /** 弹窗受控字段变更：保持 reactive 对象身份，避免子组件直接改 prop。 */
  function replaceForm(next: BacktestCreateForm) {
    Object.assign(createForm, next);
  }

  function setParam(key: string, value: unknown) {
    createForm.paramValues = { ...createForm.paramValues, [key]: value };
  }

  function onStartDateChange(value: string | [string, string] | null) {
    createForm.startDate = Array.isArray(value) ? (value[0] ?? null) : value;
  }

  function onEndDateChange(value: string | [string, string] | null) {
    createForm.endDate = Array.isArray(value) ? (value[0] ?? null) : value;
  }

  function validateCreate(): string | null {
    if (autoMode.value) {
      if (!createForm.startDate || !createForm.endDate) return "请选择回测起止日期。";
      const autoDateError = validateDateRange(createForm.startDate, createForm.endDate);
      if (autoDateError) return autoDateError;
    } else {
      const symbolList = symbolsFromTreeKeys(createForm.symbolKeys);
      if (symbolList.length === 0) return "请至少选择一个品种";
    }
    const capital = Number(createForm.capital);
    if (!Number.isFinite(capital) || capital <= 0) return "初始资金必须大于 0";
    const risk = Number(createForm.riskPct);
    if (!Number.isFinite(risk) || risk <= 0 || risk > 1) return "单笔风险比例需在 0~1 之间";
    const stop = Number(createForm.stopMultiplier);
    if (!Number.isFinite(stop) || stop <= 0) return "止损倍数必须大于 0";
    if (!autoMode.value) {
      const dateError = validateDateRange(createForm.startDate, createForm.endDate);
      if (dateError) return dateError;
    }
    if (!createForm.strategyId) return "请先在策略库创建策略，再提交回测";
    if (strategyDetail.value && (strategyDetail.value.runnable === false || strategyDetail.value.kind === "LEGACY")) {
      return "历史策略，需迁移后运行，不能创建回测";
    }
    if (createForm.version === null) return "该策略没有可运行版本，请先在策略库保存版本";
    if (createForm.signalIntervals.length === 0) return "用户策略回测必须选择至少一个信号周期";
    const params = buildParamValues(createFields.value, selectedVersion.value?.params, createForm.paramValues);
    const paramError = validateParamValues(createFields.value, params);
    if (paramError) return paramError;
    return null;
  }

  async function submitCreate() {
    if (creating.value) return;
    createError.value = null;
    const invalid = validateCreate();
    if (invalid) {
      createError.value = invalid;
      return;
    }
    creating.value = true;
    try {
      const params = buildParamValues(createFields.value, selectedVersion.value?.params, createForm.paramValues);
      const payload: BacktestJobPayload = {
        // 自动跟踪回测不发送客户端品种；手动回测保持显式 symbols 列表。
        ...(autoMode.value ? {} : { symbols: symbolsFromTreeKeys(createForm.symbolKeys) }),
        initial_capital: createForm.capital,
        params,
        risk_per_trade_pct: createForm.riskPct,
        stop_multiplier: createForm.stopMultiplier,
        // 手动：始终显式发送，null 表示沿用全部历史；自动：起止日期已校验必填。
        start_date: createForm.startDate || null,
        end_date: createForm.endDate || null,
        // R-24：回测新建只使用用户策略（默认副本也是普通策略）。
        strategy_id: createForm.strategyId,
        strategy_version: createForm.version ?? undefined,
        signal_intervals: createForm.signalIntervals,
        execution_interval: createForm.executionInterval,
        roll_adjust: createForm.rollAdjust as RollAdjustMode,
      };
      const result = await backtestApi.create(payload);
      createOpen.value = false;
      message.success("回测任务已提交");
      await options.refreshRuns();
      void router.push({ name: "backtest-detail", params: { runId: result.run_id } });
    } catch (e) {
      createError.value = backtestAutoCreateErrorText(e, autoMode.value) ?? errorText(e, "回测任务提交失败");
    } finally {
      creating.value = false;
    }
  }

  return {
    createOpen,
    creating,
    createError,
    createForm,
    createDateError,
    autoMode,
    autoPolicy,
    autoDateMissing,
    strategies,
    strategiesLoading,
    strategiesError,
    strategyOptions,
    createFields,
    instruments,
    instrumentsLoading,
    instrumentsError,
    liquidityMeta,
    openCreate,
    loadInstruments,
    onStrategyChange,
    replaceForm,
    setParam,
    onStartDateChange,
    onEndDateChange,
    submitCreate,
  };
}
