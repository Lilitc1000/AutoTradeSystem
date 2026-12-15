/** 主题 store（P1）：暗色默认 + 明暗切换，选择持久化 localStorage。 */

import { defineStore } from "pinia";
import { ref, watch } from "vue";
import { darkTheme } from "naive-ui";

const STORAGE_KEY = "ats-theme";

function _initial(): "dark" | "light" {
  const saved = localStorage.getItem(STORAGE_KEY);
  return saved === "light" ? "light" : "dark";
}

export const useThemeStore = defineStore("theme", () => {
  const mode = ref<"dark" | "light">(_initial());

  function apply() {
    document.documentElement.dataset.theme = mode.value;
  }

  function toggle() {
    mode.value = mode.value === "dark" ? "light" : "dark";
  }

  watch(
    mode,
    (value) => {
      localStorage.setItem(STORAGE_KEY, value);
      apply();
    },
    { immediate: true },
  );

  return { mode, toggle, naiveTheme: () => (mode.value === "dark" ? darkTheme : null) };
});
