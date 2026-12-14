/** 全局 Naive UI locale：日期面板/分页等组件内置文案中文（App.vue 顶层只注入一次）。 */

import { describe, expect, it } from "vitest";
import { APP_DATE_LOCALE, APP_LOCALE } from "../src/lib/naive_locale";

describe("全局 Naive UI 中文 locale", () => {
  it("使用 zh-CN 语言包与日期包", () => {
    expect(APP_LOCALE.name).toBe("zh-CN");
    expect(APP_DATE_LOCALE.name).toBe("zh-CN");
  });

  it("日期面板确认/清除/今天等内置文案为中文", () => {
    expect(APP_LOCALE.DatePicker.confirm).toBe("确认");
    expect(APP_LOCALE.DatePicker.clear).toBe("清除");
    expect(APP_LOCALE.DatePicker.today).toBe("今天");
    expect(APP_LOCALE.DatePicker.dateFormat).toBe("yyyy-MM-dd");
  });

  it("分页与空态文案为中文", () => {
    expect(APP_LOCALE.Pagination.goto).toBe("跳至");
    expect(APP_LOCALE.Pagination.selectionSuffix).toBe("页");
    expect(APP_LOCALE.Empty.description).toBe("无数据");
  });
});
