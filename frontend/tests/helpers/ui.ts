/** 单测 DOM 交互替身：按按钮文案定位（弹窗内容 teleport 到 body 后使用）。 */

export function clickButtonByText(label: string): HTMLButtonElement {
  const nodes = Array.from(document.body.querySelectorAll("button"));
  const match = nodes.find((node) => (node.textContent ?? "").trim() === label);
  if (!match) throw new Error(`未找到按钮：${label}`);
  return match;
}
