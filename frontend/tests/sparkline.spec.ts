/** Sparkline：时间戳缺失/长度不符时退化均匀分布（不得渲染 NaN 路径）。 */

import { describe, expect, it } from "vitest";
import { mount } from "@vue/test-utils";
import Sparkline from "../src/components/Sparkline.vue";

describe("Sparkline 坐标退化", () => {
  it("ts 为空数组时按均匀分布绘制，不产生 NaN", () => {
    const wrapper = mount(Sparkline, {
      props: {
        values: [1, 2, 3],
        ts: [],
        symbol: "rb",
        dayStart: 1,
      },
    });
    const path = wrapper.get("path").attributes("d");
    expect(path).toBeTruthy();
    expect(path).not.toContain("NaN");
  });

  it("ts 与 values 长度不一致时同样退化", () => {
    const wrapper = mount(Sparkline, {
      props: {
        values: [1, 2, 3],
        ts: ["2026-11-13T09:00:00"],
        symbol: "rb",
        dayStart: 1,
      },
    });
    expect(wrapper.get("path").attributes("d")).not.toContain("NaN");
  });
});
