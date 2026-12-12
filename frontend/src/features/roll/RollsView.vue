<script setup lang="ts">
/** 换月计划（设计 §14.4）：列表 / 详情抽屉 / 重试 / 人工解决 / 取消 / 手工预检。
 *
 *  边界：
 *  - 页面只读当前激活账号的计划（`GET /api/rolls?account_id=&status=`）；查看他人 owner
 *    时按现有只读约定不提供读写（后端仍兜底 403 ROLL_FORBIDDEN）。
 *  - `dry_run=true` 只做预检（无副作用），真实创建必须二次确认，且文案明确
 *    “只生成计划，不在收盘后下单”（执行由 trade_gateway 在目标 bar 完成）。
 *  - 409 预检阻断：主文案走 `errorText`，阻断原因从 `context.reasons` 翻译成中文；
 *    **不得**把 `{detail:{code,...}}` 原始 JSON 直接展示给用户。
 *  - 写操作后必须刷新列表与详情（状态机可能已被执行器推进）。
 *
 *  页面壳只保留布局；状态与动作在 `composables/useRollsPage`。
 */
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NDrawer,
  NDrawerContent,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NSpace,
  NSpin,
  NTag,
} from "naive-ui";
import OrderConfirmModal from "../../components/OrderConfirmModal.vue";
import { useRollsPage } from "./composables/useRollsPage";

const {
  readOnly,
  activeId,
  noActiveAccount,
  rows,
  loading,
  error,
  filterStatus,
  lastUpdatedAt,
  STATUS_OPTIONS,
  filteredCount,
  showStats,
  stats,
  formatTime,
  statusLabel,
  statusType,
  directionLabel,
  triggerLabel,
  ownershipLabel,
  legTypeLabel,
  legGroupLabel,
  legStatusLabel,
  legStatusType,
  costSourceText,
  costPriceText,
  lastErrorText,
  detailSummary,
  accountName,
  refresh,
  drawerWidth,
  showDetail,
  detail,
  detailLoading,
  detailError,
  activePlanId,
  detailTitle,
  detailLegs,
  detailEvents,
  detailRisks,
  clearDetail,
  loadDetail,
  openDetail,
  showAction,
  actionMeta,
  actionTarget,
  actionReason,
  actionError,
  actionSubmitting,
  actionReasonRequired,
  canRetry,
  canResolve,
  canCancel,
  openAction,
  submitAction,
  showCreate,
  formAccountName,
  formSymbol,
  formOld,
  formNew,
  dryRun,
  formError,
  formSubmitting,
  preview,
  createResult,
  blockedReasons,
  showCreateConfirm,
  openCreate,
  submitPreview,
  requestCreate,
  confirmCreate,
  cancelCreate,
  reasonText,
  riskRuleText,
  auditActionText,
  fmt,
  errorText,
  ownerScope,
} = useRollsPage();
</script>

<template>
  <n-spin :show="loading">
    <div class="rolls-page">
      <div class="page-head">
        <div>
          <div class="page-title">换月</div>
          <div class="page-sub">
            主力切换自动移仓 · 先平旧后开新 · 目标执行 bar · 仅生成计划，不追价
          </div>
        </div>
        <n-space>
          <span v-if="lastUpdatedAt" class="updated-at num">
            更新于 {{ formatTime(lastUpdatedAt) }}
          </span>
          <n-button size="small" data-testid="rolls-refresh" @click="refresh()">刷新</n-button>
          <n-button
            size="small"
            type="primary"
            data-testid="rolls-open-create"
            :disabled="readOnly || activeId === null || Boolean(error)"
            :title="readOnly ? '只读查看他人账号，不能创建' : activeId === null ? '未激活交易账号' : error ? '加载失败，请先重试' : '手工预检/创建换月计划'"
            @click="openCreate"
          >
            预检 / 创建计划
          </n-button>
        </n-space>
      </div>

      <n-alert
        v-if="readOnly"
        type="info"
        :bordered="false"
        class="page-alert"
        data-testid="rolls-owner-readonly"
      >
        正在查看 {{ ownerScope.ownerName ?? "他人账号" }}（只读）：换月计划按交易账号展示，
        请返回我的账号后操作。
      </n-alert>

      <!-- 加载失败必须常驻可重试：可关闭会让 rows 为空时误落空态并露出创建入口。 -->
      <n-alert
        v-if="error"
        type="error"
        class="page-alert"
        data-testid="rolls-error"
      >
        <div class="alert-row">
          <span>{{ errorText(error) }}</span>
          <n-button size="tiny" tertiary data-testid="rolls-retry" @click="refresh()">重试</n-button>
        </div>
      </n-alert>

      <div class="metrics">
        <div class="metric">
          <div class="metric-label">等待执行</div>
          <div class="metric-value num">{{ showStats ? stats.waiting : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">等待重试</div>
          <div class="metric-value num warn">{{ showStats ? stats.retry : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">执行中</div>
          <div class="metric-value num warn">{{ showStats ? stats.running : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">需人工</div>
          <div class="metric-value num danger">{{ showStats ? stats.manual : "--" }}</div>
        </div>
        <div class="metric">
          <div class="metric-label">已完成</div>
          <div class="metric-value num done">{{ showStats ? stats.completed : "--" }}</div>
        </div>
        <div class="metric" title="已取消或未知状态">
          <div class="metric-label">其他</div>
          <div class="metric-value num">{{ showStats ? stats.other : "--" }}</div>
        </div>
      </div>

      <n-card size="small" class="list-card">
        <div class="filters">
          <n-select
            v-model:value="filterStatus"
            :options="STATUS_OPTIONS"
            placeholder="全部状态"
            clearable
            style="width: 168px"
            data-testid="rolls-status-filter"
          />
          <span class="filter-note num">共 {{ filteredCount }} 条</span>
        </div>

        <div v-if="readOnly" class="empty-block" data-testid="rolls-owner-empty">
          <n-empty description="查看他人账号时暂不展示换月计划，请返回我的账号" />
        </div>
        <div v-else-if="noActiveAccount" class="empty-block" data-testid="no-active-account">
          <n-empty description="未激活交易账号，无法查看或创建换月计划">
            <template #extra>
              <n-button size="small" type="primary" tertiary @click="$router.push('/accounts')">
                前往交易账号页
              </n-button>
            </template>
          </n-empty>
        </div>
        <div v-else-if="rows.length > 0" class="table-wrap">
          <table class="rolls-table">
            <thead>
              <tr>
                <th>账号</th>
                <th>品种</th>
                <th>旧 → 新</th>
                <th>方向</th>
                <th>计划 / 已平 / 已开</th>
                <th>状态</th>
                <th>触发源</th>
                <th>检测时间</th>
                <th>目标执行 bar</th>
                <th>失败原因</th>
                <th class="actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in rows"
                :key="row.plan_id"
                data-testid="rolls-row"
                :data-plan-id="row.plan_id"
                class="roll-row"
                @click="openDetail(row)"
              >
                <td class="dim">{{ accountName(row.account_id) }}</td>
                <td class="symbol">{{ row.symbol }}</td>
                <td class="num">{{ row.old_contract }} → {{ row.new_contract }}</td>
                <td>
                  <span :class="row.direction === 'LONG' ? 'up' : 'down'">
                    {{ directionLabel(row.direction) }}
                  </span>
                </td>
                <td class="num">
                  {{ fmt(row.planned_qty, 0) }} / {{ fmt(row.close_filled, 0) }} /
                  {{ fmt(row.open_filled, 0) }}
                  <span v-if="Number(row.reduced_qty) > 0" class="dim">
                    缩量 {{ fmt(row.reduced_qty, 0) }}
                  </span>
                </td>
                <td>
                  <n-tag size="small" :bordered="false" :type="statusType(row.status)">
                    {{ statusLabel(row.status) }}
                  </n-tag>
                </td>
                <td class="dim">{{ triggerLabel(row.trigger_source) }}</td>
                <td class="dim num">{{ formatTime(row.detected_at) }}</td>
                <td class="dim num">{{ formatTime(row.target_exec_bar_ts) }}</td>
                <td class="error-cell" :title="row.last_error ?? undefined">
                  {{ lastErrorText(row) }}
                </td>
                <td class="actions" @click.stop>
                  <n-space :size="4" justify="end">
                    <n-button
                      size="tiny"
                      data-testid="rolls-detail"
                      @click="openDetail(row)"
                    >
                      详情
                    </n-button>
                    <n-button
                      v-if="canRetry(row)"
                      size="tiny"
                      data-testid="rolls-retry-action"
                      @click="openAction('retry', row)"
                    >
                      重试
                    </n-button>
                    <n-button
                      v-if="canResolve(row)"
                      size="tiny"
                      type="warning"
                      tertiary
                      data-testid="rolls-resolve-action"
                      @click="openAction('resolve', row)"
                    >
                      人工解决
                    </n-button>
                    <n-button
                      v-if="canCancel(row)"
                      size="tiny"
                      type="error"
                      tertiary
                      data-testid="rolls-cancel-action"
                      @click="openAction('cancel', row)"
                    >
                      取消
                    </n-button>
                  </n-space>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <!-- 三态互斥：请求失败时只给错误/重试，不渲染空态或创建入口。 -->
        <div v-else-if="error" class="empty-block" data-testid="rolls-error-block">
          <n-empty description="换月计划加载失败，请重试">
            <template #extra>
              <n-button size="small" @click="refresh()">重试</n-button>
            </template>
          </n-empty>
        </div>
        <div v-else class="empty-block" data-testid="rolls-empty">
          <n-empty description="暂无换月计划">
            <template #extra>
              <n-button size="small" data-testid="rolls-empty-create" @click="openCreate">
                手工预检 / 创建计划
              </n-button>
            </template>
          </n-empty>
        </div>
      </n-card>

      <!-- 详情抽屉：腿 / 成交 / 成本（NOT_APPLICABLE → 不适用）/ 事件 / 风险 -->
      <n-drawer
        v-model:show="showDetail"
        :width="drawerWidth"
        placement="right"
        @after-leave="clearDetail"
      >
        <n-drawer-content :title="detailTitle" closable data-testid="rolls-detail-drawer">
          <n-spin :show="detailLoading">
            <n-alert v-if="detailError" type="error" class="page-alert" data-testid="rolls-detail-error">
              <div class="alert-row">
                <span>{{ errorText(detailError) }}</span>
                <n-button
                  size="tiny"
                  tertiary
                  @click="activePlanId && loadDetail(activePlanId)"
                >
                  重试
                </n-button>
              </div>
            </n-alert>
            <n-empty v-else-if="!detail" description="暂无详情" />
            <div v-else class="detail-body" data-testid="rolls-detail-body">
              <div class="detail-tags">
                <n-tag size="small" :bordered="false" :type="statusType(detail.status)">
                  {{ statusLabel(detail.status) }}
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ directionLabel(detail.direction) }}头
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ ownershipLabel(detail.ownership_kind) }}
                </n-tag>
                <n-tag size="small" :bordered="false">
                  {{ triggerLabel(detail.trigger_source) }}
                </n-tag>
              </div>

              <!-- 首屏只保留进度/时间/失败原因；成本与持仓构成收进次级折叠区。 -->
              <div class="detail-grid">
                <div><span class="label">账号</span>{{ accountName(detail.account_id) }}</div>
                <div><span class="label">品种</span>{{ detail.symbol }}</div>
                <div class="num"><span class="label">旧 → 新</span>{{ detail.old_contract }} → {{ detail.new_contract }}</div>
                <div class="num"><span class="label">计划 / 已平 / 已开</span>{{ fmt(detail.planned_qty, 0) }} / {{ fmt(detail.close_filled, 0) }} / {{ fmt(detail.open_filled, 0) }}</div>
                <div class="num"><span class="label">事件时间</span>{{ formatTime(detail.event_ts) }}</div>
                <div class="num"><span class="label">检测时间</span>{{ formatTime(detail.detected_at) }}</div>
                <div class="num"><span class="label">目标执行 bar</span>{{ formatTime(detail.target_exec_bar_ts) }}</div>
                <div class="num"><span class="label">开始 / 结束</span>{{ formatTime(detail.started_at) }} / {{ formatTime(detail.finished_at) }}</div>
                <div class="num"><span class="label">尝试次数</span>{{ detail.attempts }}</div>
              </div>

              <n-alert
                v-if="detail.last_error"
                type="warning"
                :bordered="false"
                class="page-alert"
                data-testid="rolls-detail-last-error"
              >
                失败/人工原因：{{ lastErrorText(detail) }}
              </n-alert>

              <div v-if="detail.reduced_qty && Number(detail.reduced_qty) > 0" class="section-hint" data-testid="rolls-reduced-hint">
                超过策略单品种上限：旧仓全平，新仓按上限缩量（ROLL_REDUCED_BY_POSITION_LIMIT）。
              </div>

              <details class="secondary-group" data-testid="rolls-detail-secondary">
                <summary data-testid="rolls-detail-secondary-toggle">成本口径与持仓构成</summary>
                <div class="detail-grid secondary">
                  <div class="num"><span class="label">策略 / 手工 / 系统外</span>{{ fmt(detail.strategy_qty, 0) }} / {{ fmt(detail.manual_qty, 0) }} / {{ fmt(detail.external_qty, 0) }}</div>
                  <div class="num"><span class="label">无均价仓 / 缩量</span>{{ fmt(detail.cost_unknown_qty, 0) }} / {{ fmt(detail.reduced_qty, 0) }}</div>
                  <div class="num"><span class="label">成本口径</span>{{ costSourceText(detail.cost_basis_source) }}</div>
                  <div class="num"><span class="label">成本基准价</span>{{ costPriceText(detail.cost_basis_price) }}</div>
                  <div class="num"><span class="label">计划 ID</span>{{ detail.plan_id }}</div>
                </div>
              </details>

              <h3 class="section-title">腿</h3>
              <div v-if="detailLegs.length === 0" class="section-hint">该计划没有生成腿（预检阻断转发人工）。</div>
              <div v-else class="table-wrap">
                <table class="rolls-table compact">
                  <thead>
                    <tr>
                      <th>组</th>
                      <th>腿</th>
                      <th>合约</th>
                      <th>方向</th>
                      <th>数量 / 成交</th>
                      <th>状态</th>
                      <th>保护单</th>
                      <th>成本口径 / 价</th>
                      <th>错误</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="leg in detailLegs" :key="`${leg.leg_group}-${leg.leg_type}-${leg.seq}`">
                      <td class="dim">{{ legGroupLabel(leg.leg_group) }}</td>
                      <td>{{ legTypeLabel(leg.leg_type) }}</td>
                      <td class="num">{{ leg.contract }}</td>
                      <td>{{ directionLabel(leg.direction) }}</td>
                      <td class="num">{{ fmt(leg.quantity, 0) }} / {{ fmt(leg.filled_qty, 0) }}</td>
                      <td>
                        <n-tag size="tiny" :bordered="false" :type="legStatusType(leg.status)">
                          {{ legStatusLabel(leg.status) }}
                        </n-tag>
                      </td>
                      <td class="dim num">{{ leg.protective_id ?? "—" }}</td>
                      <td class="num">
                        {{ costSourceText(leg.cost_basis_source) }} /
                        {{ costPriceText(leg.cost_basis_price) }}
                      </td>
                      <td class="error-cell" :title="leg.error ?? undefined">
                        {{ leg.error ? reasonText(leg.error) : "—" }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <h3 class="section-title">风险事件</h3>
              <div v-if="detailRisks.length === 0" class="section-hint">无风险事件。</div>
              <ul v-else class="event-list">
                <li v-for="(risk, index) in detailRisks" :key="`risk-${index}`">
                  <n-tag size="tiny" :bordered="false" :type="risk.severity === 'CRITICAL' ? 'error' : risk.severity === 'HIGH' ? 'warning' : 'default'">
                    {{ risk.severity }}
                  </n-tag>
                  <span class="event-name">{{ riskRuleText(risk.rule) }}</span>
                  <span v-if="detailSummary(risk.detail)" class="event-detail">
                    {{ reasonText(detailSummary(risk.detail) as string) }}
                  </span>
                  <span class="dim num">{{ formatTime(risk.created_at) }}</span>
                </li>
              </ul>

              <h3 class="section-title">审计事件</h3>
              <div v-if="detailEvents.length === 0" class="section-hint">暂无审计事件。</div>
              <ul v-else class="event-list">
                <li v-for="(event, index) in detailEvents" :key="`event-${index}`">
                  <span class="event-name">{{ auditActionText(event.action) }}</span>
                  <span class="dim">{{ event.actor ?? "系统" }}</span>
                  <span v-if="detailSummary(event.detail)" class="event-detail">
                    {{ reasonText(detailSummary(event.detail) as string) }}
                  </span>
                  <span class="dim num">{{ formatTime(event.created_at) }}</span>
                </li>
              </ul>

              <div class="detail-actions">
                <n-button
                  v-if="canRetry(detail)"
                  size="small"
                  data-testid="rolls-detail-retry"
                  @click="openAction('retry', detail)"
                >
                  重试
                </n-button>
                <n-button
                  v-if="canResolve(detail)"
                  size="small"
                  type="warning"
                  tertiary
                  data-testid="rolls-detail-resolve"
                  @click="openAction('resolve', detail)"
                >
                  人工解决
                </n-button>
                <n-button
                  v-if="canCancel(detail)"
                  size="small"
                  type="error"
                  tertiary
                  data-testid="rolls-detail-cancel"
                  @click="openAction('cancel', detail)"
                >
                  取消计划
                </n-button>
              </div>
            </div>
          </n-spin>
        </n-drawer-content>
      </n-drawer>

      <!-- 操作弹窗：失败错误留在弹窗内（F-30） -->
      <n-modal
        v-model:show="showAction"
        preset="card"
        :title="actionMeta.title"
        :closable="!actionSubmitting"
        :mask-closable="!actionSubmitting"
        :close-on-esc="!actionSubmitting"
        :style="{ width: '460px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="计划">
            <span class="readonly-value num" data-testid="rolls-action-target">
              {{ actionTarget?.symbol }} · {{ actionTarget?.old_contract }} →
              {{ actionTarget?.new_contract }} · {{ actionTarget ? statusLabel(actionTarget.status) : "" }}
            </span>
          </n-form-item>
          <n-form-item
            :label="actionReasonRequired ? '处理原因（必填）' : '原因（可选）'"
            :required="actionReasonRequired"
          >
            <n-input
              v-model:value="actionReason"
              type="textarea"
              :rows="3"
              maxlength="500"
              show-count
              placeholder="写入审计；不修改成交与成交价"
              data-testid="rolls-action-reason"
            />
          </n-form-item>
          <div class="form-hint">{{ actionMeta.hint }}</div>
          <n-alert v-if="actionError" type="error" class="modal-alert" data-testid="rolls-action-error">
            {{ actionError }}
          </n-alert>
        </n-form>
        <template #footer>
          <n-space justify="end">
            <n-button :disabled="actionSubmitting" @click="showAction = false">取消</n-button>
            <n-button
              type="primary"
              :loading="actionSubmitting"
              data-testid="rolls-action-submit"
              @click="submitAction"
            >
              {{ actionMeta.positive }}
            </n-button>
          </n-space>
        </template>
      </n-modal>

      <!-- 手工预检/创建：默认 dry_run；真实创建需二次确认 -->
      <n-modal
        v-model:show="showCreate"
        preset="card"
        title="手工预检 / 创建换月计划"
        :closable="!formSubmitting"
        :mask-closable="!formSubmitting"
        :close-on-esc="!formSubmitting"
        :style="{ width: '560px', maxWidth: '94vw' }"
      >
        <n-form label-placement="top" size="small">
          <n-form-item label="交易账号">
            <span class="readonly-value">{{ formAccountName }}</span>
          </n-form-item>
          <n-form-item label="品种" required>
            <n-input
              v-model:value="formSymbol"
              placeholder="如 rb"
              maxlength="32"
              data-testid="rolls-form-symbol"
            />
          </n-form-item>
          <n-form-item label="旧合约" required>
            <n-input
              v-model:value="formOld"
              placeholder="如 rb2701"
              maxlength="32"
              data-testid="rolls-form-old"
            />
          </n-form-item>
          <n-form-item label="新合约" required>
            <n-input
              v-model:value="formNew"
              placeholder="如 rb2705"
              maxlength="32"
              data-testid="rolls-form-new"
            />
          </n-form-item>
          <n-form-item>
            <n-checkbox v-model:checked="dryRun" data-testid="rolls-form-dry-run">
              仅预检（dry_run）· 不创建计划
            </n-checkbox>
          </n-form-item>
          <div class="form-hint">
            预检只读取持仓/事件并返回计划数量与阻断原因，无副作用。
            真实创建<strong>只生成计划（WAITING_EXEC_BAR）</strong>，不在收盘后下单；
            实际移仓由执行器在下一个目标执行 bar 完成。
          </div>
          <n-alert v-if="formError" type="error" class="modal-alert" data-testid="rolls-form-error">
            {{ formError }}
          </n-alert>
          <n-alert
            v-if="blockedReasons.length > 0"
            type="warning"
            :bordered="false"
            class="modal-alert"
            data-testid="rolls-blocked-reasons"
          >
            <div class="blocked-title">预检阻断原因</div>
            <ul class="reason-list">
              <li v-for="reason in blockedReasons" :key="reason">{{ reason }}</li>
            </ul>
          </n-alert>
        </n-form>

        <div v-if="preview" class="preview-box" data-testid="rolls-preview-result">
          <div class="preview-head">
            <n-tag
              v-if="preview.executable && !preview.manual_required"
              size="small"
              type="success"
              :bordered="false"
            >
              预检通过
            </n-tag>
            <n-tag v-else-if="preview.manual_required" size="small" type="warning" :bordered="false">
              需人工确认
            </n-tag>
            <n-tag v-else size="small" type="warning" :bordered="false">预检不可执行</n-tag>
            <span class="dim num">
              计划 {{ fmt(preview.planned_qty, 0) }} 手 ·
              {{ directionLabel(preview.direction) }}头 ·
              {{ preview.executable ? "可执行" : "不可执行" }}
              <template v-if="preview.deferred"> · 延后</template>
            </span>
          </div>
          <div class="preview-meta num">
            策略 {{ fmt(preview.strategy_qty, 0) }} / 手工 {{ fmt(preview.manual_qty, 0) }} /
            系统外 {{ fmt(preview.external_qty, 0) }} · 无均价 {{ fmt(preview.cost_unknown_qty, 0) }} ·
            缩量 {{ fmt(preview.reduced_qty, 0) }} · 成本口径 {{ costSourceText(preview.cost_basis_source) }}
          </div>
          <div
            v-if="!preview.executable && preview.reasons.length === 0"
            class="form-hint"
            data-testid="rolls-preview-next-step"
          >
            当前不可直接执行：请检查该账号的持仓、主力合约与柜台对账状态后重新预检；
            仍不可执行请联系管理员确认换月事件与行情。
          </div>
          <ul v-if="preview.reasons.length > 0" class="reason-list">
            <li v-for="reason in preview.reasons" :key="reason">{{ reasonText(reason) }}</li>
          </ul>
          <div class="table-wrap">
            <table class="rolls-table compact">
              <thead>
                <tr>
                  <th>组</th>
                  <th>腿</th>
                  <th>合约</th>
                  <th>方向</th>
                  <th>数量</th>
                  <th>成本口径 / 价</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="leg in preview.legs" :key="`${leg.leg_group}-${leg.leg_type}-${leg.seq}`">
                  <td class="dim">{{ legGroupLabel(leg.leg_group) }}</td>
                  <td>{{ legTypeLabel(leg.leg_type) }}</td>
                  <td class="num">{{ leg.contract }}</td>
                  <td>{{ directionLabel(leg.direction) }}</td>
                  <td class="num">{{ fmt(leg.quantity, 0) }}</td>
                  <td class="num">
                    {{ costSourceText(leg.cost_basis_source) }} /
                    {{ costPriceText(leg.cost_basis_price) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div v-if="createResult" class="preview-box" data-testid="rolls-create-result">
          <div class="preview-head">
            <n-tag size="small" type="warning" :bordered="false">
              {{ createResult.reused ? "已复用现有计划" : "已创建计划" }}
            </n-tag>
            <span class="dim num">{{ statusLabel(createResult.status) }}</span>
          </div>
          <div class="form-hint">
            当前仅生成计划，未下单；执行器将在目标执行 bar 平旧、开新并迁移保护单。
          </div>
          <ul v-if="createResult.reasons.length > 0" class="reason-list">
            <li v-for="reason in createResult.reasons" :key="reason">{{ reasonText(reason) }}</li>
          </ul>
        </div>

        <template #footer>
          <n-space justify="end">
            <n-button :disabled="formSubmitting" @click="showCreate = false">关闭</n-button>
            <n-button
              :loading="formSubmitting"
              data-testid="rolls-form-preview"
              @click="submitPreview"
            >
              预检
            </n-button>
            <n-button
              type="primary"
              :disabled="dryRun || formSubmitting"
              :title="dryRun ? '请先关闭“仅预检”再真实创建' : '二次确认后创建计划（不下单）'"
              data-testid="rolls-form-create"
              @click="requestCreate"
            >
              真实创建计划
            </n-button>
          </n-space>
        </template>
      </n-modal>

      <OrderConfirmModal
        v-model:show="showCreateConfirm"
        title="确认创建换月计划"
        :summary="`${formAccountName} · ${formSymbol.trim()}：${formOld.trim()} → ${formNew.trim()}。仅生成计划（WAITING_EXEC_BAR），不在收盘后下单，执行由目标 bar 完成。`"
        :submitting="formSubmitting"
        positive-text="确认创建"
        test-id="rolls-create-confirm"
        @confirm="confirmCreate"
        @cancel="cancelCreate"
      />
    </div>
  </n-spin>
</template>

<style scoped src="./rolls_view.css"></style>
