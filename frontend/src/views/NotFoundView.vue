<script setup lang="ts">
/** 404（S-12）：未知路径仍在外壳内渲染，避免空白页。
 *  只展示当前路径（次要信息）与返回总览入口，不暴露内部路由清单。 */
import { computed } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NButton } from "naive-ui";

const route = useRoute();
const router = useRouter();
const currentPath = computed(() => route.fullPath);
</script>

<template>
  <div class="not-found" data-testid="not-found">
    <div class="nf-icon" aria-hidden="true">404</div>
    <h2 class="nf-title">页面不存在</h2>
    <p class="nf-path num" data-testid="not-found-path">{{ currentPath }}</p>
    <n-button type="primary" data-testid="not-found-home" @click="router.push('/dashboard')">
      返回总览
    </n-button>
  </div>
</template>

<style scoped>
.not-found {
  min-height: calc(100vh - var(--topbar-h) - 2 * var(--content-pad-y));
  width: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  text-align: center;
}
.nf-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 72px;
  height: 72px;
  border-radius: var(--radius-lg);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 24px;
  font-weight: 700;
  letter-spacing: 1px;
}
.nf-title {
  margin: 0;
  font-size: var(--page-title-size);
  font-weight: 600;
}
.nf-path {
  margin: 0;
  max-width: 560px;
  overflow-wrap: anywhere;
  color: var(--text-tertiary);
  font-size: 12px;
}
</style>
