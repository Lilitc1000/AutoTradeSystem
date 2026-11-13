<script setup lang="ts">
/** 修改密码页：校验旧密码 → 设置新密码（系统账号，非交易账号）。 */
import { computed, reactive, ref } from "vue";
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from "naive-ui";
import ErrorNotice from "../components/ErrorNotice.vue";
import { useAuthStore } from "../stores/auth";
import { authApi } from "../api/auth";

const auth = useAuthStore();
const form = reactive({ oldPassword: "", newPassword: "", confirm: "" });
const submitting = ref(false);
const errorMsg = ref<string | null>(null);
const okMsg = ref<string | null>(null);

const valid = computed(
  () =>
    form.oldPassword.length > 0 &&
    form.newPassword.length >= 8 &&
    form.newPassword === form.confirm &&
    form.newPassword !== form.oldPassword,
);

async function submit() {
  if (submitting.value) return;
  submitting.value = true;
  errorMsg.value = null;
  okMsg.value = null;
  try {
    await authApi.changePassword(form.oldPassword, form.newPassword);
    okMsg.value = "密码已更新（下次登录使用新密码）";
    form.oldPassword = "";
    form.newPassword = "";
    form.confirm = "";
  } catch (e) {
    errorMsg.value = e instanceof Error ? e.message : String(e);
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <div class="pwd-wrap">
    <n-card title="修改密码" style="width: min(380px, 94vw)">
      <template #header-extra>
        <span class="dim">{{ auth.user?.username ?? "" }}</span>
      </template>
      <ErrorNotice
        :message="errorMsg"
        :auto-dismiss-ms="5000"
        :busy="submitting"
        data-testid="password-error"
        @close="errorMsg = null"
      />
      <n-alert v-if="okMsg" type="success" :title="okMsg" style="margin-bottom: 12px" />
      <n-form label-placement="left" label-width="80">
        <n-form-item label="当前密码">
          <n-input
            v-model:value="form.oldPassword"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'current-password', name: 'password-old' }"
            placeholder="当前登录密码"
          />
        </n-form-item>
        <n-form-item label="新密码">
          <n-input
            v-model:value="form.newPassword"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'new-password', name: 'password-new' }"
            placeholder="至少 8 位，建议字母+数字"
          />
        </n-form-item>
        <n-form-item label="确认新密码">
          <n-input
            v-model:value="form.confirm"
            type="password"
            show-password-on="click"
            :input-props="{ autocomplete: 'new-password', name: 'password-confirm' }"
            placeholder="再输一次"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-form-item>
          <n-button type="primary" :loading="submitting" :disabled="!valid" @click="submit">确认修改</n-button>
          <span v-if="form.newPassword && form.newPassword.length < 8" class="dim hint">新密码至少 8 位</span>
          <span v-else-if="form.confirm && form.confirm !== form.newPassword" class="dim hint">两次输入不一致</span>
        </n-form-item>
      </n-form>
    </n-card>
  </div>
</template>

<style scoped>
.pwd-wrap {
  display: flex;
  justify-content: center;
  padding-top: 12vh;
}
.dim {
  color: var(--text-tertiary);
  font-size: 12px;
}
.hint {
  margin-left: 10px;
}
</style>
