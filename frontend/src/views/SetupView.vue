<script setup lang="ts">
/** 首启引导页（P0）：零用户时创建管理员（后端 bootstrap，409 即已初始化）。 */
import { reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { NAlert, NButton, NCard, NForm, NFormItem, NInput } from "naive-ui";
import { useAuthStore } from "../stores/auth";

const auth = useAuthStore();
const router = useRouter();

const form = reactive({ username: "", password: "", passwordConfirm: "" });
const submitting = ref(false);
const errorMsg = ref<string | null>(null);

async function submit() {
  submitting.value = true;
  errorMsg.value = null;
  try {
    await auth.setup(form.username, form.password, form.passwordConfirm);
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
    <n-card title="初始化管理员账号" style="width: 380px">
      <template #header-extra>
        <span class="dim">首次启用</span>
      </template>
      <n-alert type="info" style="margin-bottom: 12px">
        系统尚未创建任何账号——设置后将以此账号登录工作台。
      </n-alert>
      <n-alert v-if="errorMsg" type="error" :title="errorMsg" style="margin-bottom: 12px" />
      <n-form label-placement="left" label-width="72">
        <n-form-item label="用户名">
          <n-input v-model:value="form.username" placeholder="管理员用户名" />
        </n-form-item>
        <n-form-item label="密码">
          <n-input
            v-model:value="form.password"
            type="password"
            show-password-on="click"
            placeholder="至少 8 位，建议字母+数字"
          />
        </n-form-item>
        <n-form-item label="确认密码">
          <n-input
            v-model:value="form.passwordConfirm"
            type="password"
            show-password-on="click"
            placeholder="再输一次"
            @keyup.enter="submit"
          />
        </n-form-item>
        <n-form-item>
          <n-button
            type="primary"
            :loading="submitting"
            :disabled="!form.username || form.password.length < 8 || form.password !== form.passwordConfirm"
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
.dim {
  color: #888;
  font-size: 12px;
}
</style>
