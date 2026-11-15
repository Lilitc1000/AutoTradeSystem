<script setup lang="ts">
/** CodeMirror 6 代码编辑器（R-24）：只封装 Python 编辑与 v-model，不做业务校验。
 *
 *  - 新建自定义策略必须用本组件，不再用 textarea 编辑策略代码；
 *  - 高度由 `height` 控制，内部滚动，避免长代码撑破弹窗；
 *  - 只读模式用于历史版本预览（可选）。
 *  注意：jsdom 单测不 mount 本组件（CodeMirror 依赖真实布局），逻辑走 lib 纯函数。
 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import { basicSetup } from "codemirror";
import { EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { python } from "@codemirror/lang-python";
import { oneDark } from "@codemirror/theme-one-dark";

const props = withDefaults(
  defineProps<{
    modelValue: string;
    readonly?: boolean;
    height?: string;
  }>(),
  { readonly: false, height: "320px" },
);
const emit = defineEmits<{ "update:modelValue": [value: string] }>();

const host = ref<HTMLDivElement | null>(null);
let view: EditorView | null = null;

function _extensions() {
  return [
    basicSetup,
    python(),
    oneDark,
    EditorState.readOnly.of(props.readonly),
    EditorView.editable.of(!props.readonly),
    EditorView.theme({
      "&": { height: "100%", fontSize: "12px" },
      ".cm-scroller": {
        fontFamily: "var(--font-mono)",
        lineHeight: "1.5",
        overflow: "auto",
      },
      ".cm-content": { minHeight: "100%" },
    }),
    EditorView.updateListener.of((update) => {
      if (update.docChanged) emit("update:modelValue", update.state.doc.toString());
    }),
  ];
}

onMounted(() => {
  if (!host.value) return;
  view = new EditorView({
    state: EditorState.create({ doc: props.modelValue, extensions: _extensions() }),
    parent: host.value,
  });
});

onBeforeUnmount(() => {
  view?.destroy();
  view = null;
});

watch(
  () => props.modelValue,
  (value) => {
    if (!view) return;
    const current = view.state.doc.toString();
    if (current === value) return;
    // 外部重置（切换新建模式/清空）才替换全文；用户输入不触发，避免光标跳回开头。
    view.dispatch({ changes: { from: 0, to: current.length, insert: value } });
  },
);
</script>

<template>
  <div ref="host" class="code-editor" :style="{ height }" data-testid="code-editor" />
</template>

<style scoped>
.code-editor {
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  background: #282c34;
}
</style>
