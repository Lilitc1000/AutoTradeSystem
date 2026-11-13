<script setup lang="ts">
/** 登录页（P0）：用户名 + 密码 → cookie 会话。 */
import { reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { NButton, NCard, NForm, NFormItem, NInput } from "naive-ui";
import ErrorNotice from "../components/ErrorNotice.vue";
import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const router = useRouter();

const form = reactive({ username: "", password: "" });
const submitting = ref(false);
const errorMsg = ref<string | null>(null);

async function submit() {
  if (submitting.value) return;
  submitting.value = true;
  errorMsg.value = null;
  try {
    await auth.login(form.username, form.password);
    void router.push("/dashboard");
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : String(e);
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="login-wrap">
    <n-card title="ATS 交易工作台" style="width: min(380px, 94vw)">
      <template #header-extra>
        <span class="dim">请登录</span>
      </template>
      <!-- S-12：登录失败只展示友好文案（5s 自动消失），API 原文不上屏 -->
      <ErrorNotice
        :message="errorMsg"
        :auto-dismiss-ms="5000"
        :busy="submitting"
        data-testid="login-error"
        @close="errorMsg = null"
      />
      <n-form label-placement="left" label-width="72">
        <n-form-item label="用户名">
          <n-input
            v-model:value="form.username"
            :input-props="{ autocomplete: 'username', name: 'login-username' }"
            placeholder="用户名"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-form-item label="密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'current-password', name: 'login-password' }"
            placeholder="密码"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-form-item>
          <n-button
            type="primary"
            :loading="submitting"
            :disabled="!form.username || !form.password"
            @click="submit"
          >
            登录
          </n-button>
        </n-form-item>
      </n-form>
    </n-card>
  </div>
</template>

<style scoped>
.login-wrap {
  display: flex;
  justify-content: center;
  padding-top: 12vh;
}
/* naive-ui 默认 focus 背景是固定半透明白/黑，在自定义主题下会呈现"整块被换底色"的
   观感——这里统一成与卡片一致的填充色，只保留边框高亮作为聚焦反馈。 */
.login-wrap :deep(.n-input) {
  --n-color: var(--bg-surface-2);
  --n-color-focus: var(--bg-surface-2);
  --n-border-hover: var(--accent);
  --n-border-focus: var(--accent);
  --n-box-shadow-focus: 0 0 0 2px var(--accent-soft);
}
.dim {
  color: var(--text-tertiary);
  font-size: 12px;
}
</style>
