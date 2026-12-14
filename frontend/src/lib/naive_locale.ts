/** Naive UI 全局中文 locale（日期面板/分页/空态等组件内置文案）。
 *
 *  只在 `App.vue` 顶层 `NConfigProvider` 注入一次；不改变日期 `value-format`
 *  （各页显式 `yyyy-MM-dd`）、请求参数或时区，仅替换组件内置英文文案。
 */

import { dateZhCN, zhCN } from "naive-ui";

export const APP_LOCALE = zhCN;
export const APP_DATE_LOCALE = dateZhCN;
