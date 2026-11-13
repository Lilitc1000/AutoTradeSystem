<script setup lang="ts">
/** 首启引导页（P0）：零用户时创建管理员（后端 bootstrap，409 即已初始化）。 */
import { reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from "naive-ui";
import ErrorNotice from "../components/ErrorNotice.vue";
import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const router = useRouter();

const form = reactive({ username: "", password: "", passwordConfirm: "" });
const submitting = ref(false);
const errorMsg = ref<string | null>(null);

/** F-107：确认密码框的 Enter 可绕过按钮 disabled，提交前必须再次校验。 */
function validate(): string | null {
  if (!form.username.trim()) return "请填写管理员用户名";
  if (form.password.length < 8) return "密码至少 8 位";
  if (form.password !== form.passwordConfirm) return "两次输入的密码不一致";
  return null;
}

async function submit() {
  if (submitting.value) return;
  errorMsg.value = null;
  const invalid = validate();
  if (invalid) {
    errorMsg.value = invalid;
    return;
  }
  submitting.value = true;
  try {
    await auth.setup(form.username.trim(), form.password, form.passwordConfirm);
    void router.push("/dashboard");
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : String(e);
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="setup-wrap">
    <n-card title="初始化管理员账号" style="width: min(380px, 94vw)">
      <template #header-extra>
        <span class="dim">首次启用</span>
      </template>
      <n-alert type="info" style="margin-bottom: 12px">
        系统尚未创建任何账号——设置后将以此账号登录工作台。
      </n-alert>
      <ErrorNotice
        :message="errorMsg"
        :auto-dismiss-ms="5000"
        :busy="submitting"
        data-testid="setup-error"
        @close="errorMsg = null"
      />
      <n-form label-placement="left" label-width="72">
        <n-form-item label="用户名">
          <!-- 创建管理员：不应被浏览器自动填入已保存的账号（autocomplete=off） -->
          <n-input
            v-model:value="form.username"
            :input-props="{ autocomplete: 'off', name: 'setup-username' }"
            placeholder="管理员用户名"
          />
        </n-form-item>
        <n-form-item label="密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'new-password', name: 'setup-password' }"
            placeholder="至少 8 位，建议字母+数字"
          />
        </n-form-item>
        <n-form-item label="确认密码">
          <n-input
            v-model:value="form.passwordConfirm"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'new-password', name: 'setup-password-confirm' }"
            placeholder="再输一次"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-form-item>
          <n-button
            type="primary"
            :loading="submitting"
            :disabled="submitting || !form.username || form.password.length < 8 || form.password !== form.passwordConfirm"
            @click="submit"
          >
            创建并登录
          </n-button>
        </n-form-item>
      </n-form>
    </n-card>
  </div>
</template>

<style scoped>
.setup-wrap {
  display: flex;
  justify-content: center;
  padding-top: 12vh;
}
/* 同 LoginView：统一 focus 背景，避免"输入区整块换底色"的观感 */
.setup-wrap :deep(.n-input) {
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
