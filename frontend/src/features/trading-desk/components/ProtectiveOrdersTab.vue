<script setup lang="ts">
/** 工作台 · 保护单 Tab（R-26）：唯一用户管理入口。
 *
 *  实际能力位于 features/protection 的 ProtectiveOrdersPanel（跨 feature 只经出口），
 *  本文件只做工作台 Tab 的 props 转发，不复制任何保护单逻辑。
 */
import { ProtectiveOrdersPanel } from "../../protection";

defineProps<{
  accountId: number | null;
  ownerId: number | null;
  readOnly: boolean;
  active: boolean;
  refreshToken: number;
}>();
</script>

<template>
  <ProtectiveOrdersPanel
    :account-id="accountId"
    :owner-id="ownerId"
    :read-only="readOnly"
    :active="active"
    :refresh-token="refreshToken"
  />
</template>
