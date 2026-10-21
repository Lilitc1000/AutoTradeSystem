<script setup lang="ts">
/** 登录页（P0）：用户名 + 密码 → cookie 会话。 */
import { reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from "naive-ui";
import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const router = useRouter();

const form = reactive({ username: "", password: "" });
const submitting = ref(false);
const errorMsg = ref<string | null>(null);

async function submit() {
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
    <n-card title="ATS 交易工作台" style="width: 380px">
      <template #header-extra>
        <span class="dim">请登录</span>
      </template>
      <n-alert v-if="errorMsg" type="error" :title="errorMsg" style="margin-bottom: 12px" />
      <n-form label-placement="left" label-width="72">
        <n-form-item label="用户名">
          <n-input v-model:value="form.username" placeholder="用户名" @keyup.enter="submit" />
        </n-form-item>
        <n-form-item label="密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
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
.dim {
  color: #888;
  font-size: 12px;
}
</style>
