<script setup lang="ts">
/** 交易账号切换器（顶栏）：多账号 + 单激活——切换即调 activate。
 *  必须渲染在 NMessageProvider 内（useMessage 依赖）。
 *  账号清单走共享 store——账号页增删改后自动同步，无需刷新。
 *
 *  Wave 3-02：切换前先清空 account/trading store，旧请求由 store epoch 丢弃，
 *  避免“新账号名 + 旧数据”和旧响应覆盖新账号。 */
import { computed, onMounted, ref } from "vue";
import { NSelect, useMessage } from "naive-ui";
import { accountsApi } from "../api/accounts";
import { useAccountStore } from "../stores/account";
import { useTradeAccountsStore } from "../stores/tradeAccounts";
import { useTradingStore } from "../stores/trading";

const store = useTradeAccountsStore();
const accountStore = useAccountStore();
const tradingStore = useTradingStore();
const switching = ref(false);
const message = useMessage();

const options = computed(() => store.options);
const activeId = computed(() => store.activeId);

async function onSwitch(id: number) {
  if (switching.value) return;
  switching.value = true;
  // W3-02：切换瞬间清空旧账号数据（进入 loading/empty），不展示 A 的残留数据。
  accountStore.reset();
  tradingStore.reset();
  try {
    await accountsApi.activate(id);
    await store.load();
    if (store.error) throw new Error(store.error);
    window.dispatchEvent(new Event("trade-account-changed"));
    message.success("已切换激活交易账号（交易网关将自动重连）");
  } catch (e) {
    const text = e instanceof Error ? e.message : String(e);
    // B-016：默认 activate 在有活动实例时 409；文案已由 API 层取出，
    // 这里补一句下一步动作，避免用户只看到“被拒绝”。
    message.error(
      text.includes("策略实例")
        ? `${text}；请到“交易账号”页停止实例后切换`
        : text,
    );
    // 切换失败：重新加载账号列表，并让页面恢复原账号数据。
    await store.load();
    window.dispatchEvent(new Event("trade-account-changed"));
  } finally {
    switching.value = false;
  }
}

onMounted(store.load);
defineExpose({ load: store.load });
</script>

<template>
  <n-select
    v-if="options.length > 0"
    data-testid="account-switcher"
    :value="activeId"
    :options="options"
    :loading="switching"
    size="tiny"
    placeholder="未激活账号"
    style="width: 200px"
    @update:value="onSwitch"
  />
  <span v-else class="no-account" data-testid="account-switcher-empty">未激活交易账号</span>
</template>

<style scoped>
.no-account {
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
