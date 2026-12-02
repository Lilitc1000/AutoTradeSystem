<script setup lang="ts">
/** CodeMirror 6 代码编辑器（R-24/R-01）：只封装 Python 编辑与 v-model，不做业务校验。
 *
 *  - 新建自定义策略、策略详情源码、历史版本预览统一用本组件，不再用 textarea；
 *  - 高度由 `height` 控制，内部滚动，避免长代码撑破弹窗；
 *  - 必须开启 `EditorView.lineWrapping`：源码常见超长 import/注释，若靠横向滚动，
 *    右边界会静默截断且没有可见滚动提示（UI 审 P1-1）；换行后长行完整可读，
 *    行号/高亮/缩进仍由 CodeMirror 提供；
 *  - `readonly` 必须支持运行时切换：运行中实例/历史版本预览只读，停止后恢复编辑；
 *    因此只读扩展放在 Compartment 里，watch 到变化就 reconfigure，不能只在初始化时生效；
 *  - `testId` 保留既有 E2E 语义（`strategy-code`/`version-code-content`），
 *    CodeMirror 自身生成 `.cm-editor/.cm-gutters/.cm-content` 供行号/高亮断言。
 *  注意：jsdom 单测不 mount 本组件（CodeMirror 依赖真实布局），逻辑走 lib 纯函数。
 */
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import { basicSetup } from "codemirror";
import { Compartment, EditorState } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { python } from "@codemirror/lang-python";
import { oneDark } from "@codemirror/theme-one-dark";

const props = withDefaults(
  defineProps<{
    modelValue: string;
    readonly?: boolean;
    height?: string;
    testId?: string;
  }>(),
  { readonly: false, height: "320px", testId: "code-editor" },
);
const emit = defineEmits<{ "update:modelValue": [value: string] }>();

const host = ref<HTMLDivElement | null>(null);
let view: EditorView | null = null;
/** 只读/可编辑必须能动态切换（INV-B2-02）。 */
const readonlyCompartment = new Compartment();

function _readonlyExtensions(readonly: boolean) {
  return [EditorState.readOnly.of(readonly), EditorView.editable.of(!readonly)];
}

function _extensions() {
  return [
    basicSetup,
    python(),
    oneDark,
    EditorView.lineWrapping,
    readonlyCompartment.of(_readonlyExtensions(props.readonly)),
    EditorView.theme({
      "&": { height: "100%", fontSize: "12px" },
      ".cm-scroller": {
        fontFamily: "var(--font-mono)",
        lineHeight: "1.5",
        overflow: "auto",
      },
      ".cm-content": { minHeight: "100%" },
      // 折行悬挂缩进（B2-UI-02）：lineWrapping 后续行默认顶格，与首行无法区分。
      // 用标准悬挂缩进技巧：padding-left 让整行（含续行）右移 1.2em，
      // text-indent 负值只把首行回拉到原 6px 内边距处，续行因此相对首行缩进 1.2em
      // （mono 12px 下约 2ch）。这里不用 `ch`：Web 字体异步加载前 `ch` 会按 fallback
      // 字体解析，导致缩进量跳动（实测 01 首帧仅约 1ch）；`em` 只依赖 font-size，稳定。
      // 只作用于本编辑器实例（EditorView.theme 生成唯一 class），不改全局主题、
      // 不关闭 lineWrapping、不恢复横向滚动；行号在 .cm-gutters，不受影响。
      ".cm-line": {
        paddingLeft: "calc(6px + 1.2em)",
        textIndent: "-1.2em",
      },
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
    // 外部重置（切换版本/清空）才替换全文；用户输入不触发，避免光标跳回开头。
    view.dispatch({ changes: { from: 0, to: current.length, insert: value } });
  },
);

watch(
  () => props.readonly,
  (readonly) => {
    view?.dispatch({ effects: readonlyCompartment.reconfigure(_readonlyExtensions(readonly)) });
  },
);
</script>

<template>
  <div
    ref="host"
    class="code-editor"
    :style="{ height }"
    :data-testid="testId"
    :data-readonly="readonly ? 'true' : 'false'"
  />
</template>

<style scoped>
.code-editor {
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  background: #282c34;
}
</style>
