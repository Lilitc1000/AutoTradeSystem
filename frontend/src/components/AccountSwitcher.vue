<script setup lang="ts">
/** 交易账号切换器（顶栏）：多账号 + 单激活——切换即调 activate。
 *  必须渲染在 NMessageProvider 内（useMessage 依赖）。 */
import { computed, onMounted, ref } from "vue";
import { NSelect, useMessage } from "naive-ui";
import { accountsApi, type TradeAccountView } from "../api/accounts";

const accounts = ref<TradeAccountView[]>([]);
const activeId = ref<number | null>(null);
const switching = ref(false);
const message = useMessage();

const options = computed(() =>
  accounts.value.map((a) => ({ label: `${a.name}（${a.user_id}）`, value: a.id })),
);

async function load() {
  try {
    accounts.value = (await accountsApi.list()).accounts;
    activeId.value = accounts.value.find((a) => a.is_active)?.id ?? null;
  } catch {
    // 顶栏非关键数据：失败静默，账号页仍可管理
  }
}

async function onSwitch(id: number) {
  if (switching.value) return;
  switching.value = true;
  try {
    await accountsApi.activate(id);
    activeId.value = id;
    message.success("已切换激活交易账号（trade_gateway 重启后连接新账号）");
  } catch (e) {
    message.error(e instanceof Error ? e.message : String(e));
  } finally {
    switching.value = false;
  }
}

onMounted(load);
defineExpose({ load });
</script>

<template>
  <n-select
    v-if="options.length > 0"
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
