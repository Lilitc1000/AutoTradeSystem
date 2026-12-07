/** B8-D 条件树编辑器：根 CMP 统一包装、子行编辑不回弹、指标默认值一致。 */

import { mount } from "@vue/test-utils";
import { NInputNumber, NSelect } from "naive-ui";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ConditionTreeEditor from "../src/features/strategy/components/ConditionTreeEditor.vue";
import {
  makeBarOperand,
  makeCmp,
  makeGroup,
  makeIndicatorOperand,
  type ConditionNode,
} from "../src/lib/strategy_ir";

class ResizeObserverStub {
  observe(): void {}
  unobserve(): void {}
  disconnect(): void {}
}

function cmpNode() {
  return makeCmp(
    makeBarOperand("15m", "close"),
    "CROSS_OVER",
    makeIndicatorOperand("15m", "sma"),
  );
}

function lastUpdate(wrapper: ReturnType<typeof mount>): ConditionNode {
  const events = wrapper.emitted("update:modelValue") ?? [];
  expect(events.length).toBeGreaterThan(0);
  return events[events.length - 1][0] as ConditionNode;
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("条件树编辑器（B8-D）", () => {
  it("根是单个 CMP 时自动包成 AND 组，条件行仍可编辑", async () => {
    const wrapper = mount(ConditionTreeEditor, { props: { modelValue: cmpNode() } });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const updated = lastUpdate(wrapper);
    expect(updated.kind).toBe("group");
    expect(updated.op).toBe("AND");
    expect(updated.children).toHaveLength(1);
    expect(updated.children[0].cmp).toBe("CROSS_OVER");
  });

  it("子行字段/运算符编辑作用于 child，根组不被污染", async () => {
    const root = makeGroup("AND", [cmpNode()]);
    const wrapper = mount(ConditionTreeEditor, { props: { modelValue: root } });

    const selects = wrapper.findAllComponents(NSelect);
    // 0=组操作符 1=左种类 2=左字段 3=左周期 4=比较符 5=右种类 6=指标 7=右周期
    selects[2].vm.$emit("update:value", "high");
    await new Promise((resolve) => setTimeout(resolve, 0));
    const afterField = lastUpdate(wrapper);
    const child = afterField.children[0];
    expect(child.kind).toBe("cmp");
    expect(child.left.field).toBe("high");
    // 失败实现会把子行编辑写到根组的默认 left 上；根组必须保持默认 close。
    expect(afterField.left.field).toBe("close");

    // 模拟父组件 v-model 回写，再验证下一个编辑仍只改 child。
    await wrapper.setProps({ modelValue: afterField });
    const nextSelects = wrapper.findAllComponents(NSelect);
    nextSelects[4].vm.$emit("update:value", "GT");
    await new Promise((resolve) => setTimeout(resolve, 0));
    const afterCmp = lastUpdate(wrapper);
    expect(afterCmp.children[0].cmp).toBe("GT");
    expect(afterCmp.children[0].left.field).toBe("high");
  });

  it("指标参数缺失时编辑框显示默认值，与预览 MA20 一致", () => {
    const node = cmpNode();
    node.right = { ...node.right, params: {} };
    const wrapper = mount(ConditionTreeEditor, {
      props: { modelValue: makeGroup("AND", [node]) },
    });
    const numbers = wrapper.findAllComponents(NInputNumber);
    expect(numbers[0].props("value")).toBe(20);
  });
});
