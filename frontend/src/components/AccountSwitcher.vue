<script setup lang="ts">
/** 交易账号切换器（顶栏）：多账号 + 单激活——切换即调 activate。
 *  必须渲染在 NMessageProvider 内（useMessage 依赖）。
 *  账号清单走共享 store——账号页增删改后自动同步，无需刷新。 */
import { computed, onMounted, ref } from "vue";
import { NSelect, useMessage } from "naive-ui";
import { accountsApi } from "../api/accounts";
import { useTradeAccountsStore } from "../stores/tradeAccounts";

const store = useTradeAccountsStore();
const switching = ref(false);
const message = useMessage();

const options = computed(() => store.options);
const activeId = computed(() => store.activeId);

async function onSwitch(id: number) {
  if (switching.value) return;
  switching.value = true;
  try {
    await accountsApi.activate(id);
    await store.load();
    window.dispatchEvent(new Event("trade-account-changed"));
    message.success("已切换激活交易账号（交易网关将自动重连）");
  } catch (e) {
    message.error(e instanceof Error ? e.message : String(e));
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
  <span v-else class="no-account">未登录交易账号</span>
</template>

<style scoped>
.no-account {
  font-size: 12px;
  color: var(--text-tertiary);
}
</style>
