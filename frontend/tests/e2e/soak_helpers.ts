/** soak 冒烟用例共享的浏览器测量/导航工具：keepalive 与 worker 两个 soak spec 复用。 */

import { expect, type Page } from "@playwright/test";

export async function measureFps(page: Page, ms = 1000): Promise<number> {
  return page.evaluate(
    (windowMs) =>
      new Promise<number>((resolve) => {
        let frames = 0;
        const start = performance.now();
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          resolve((frames * 1000) / Math.max(1, performance.now() - start));
        };
        const timer = setTimeout(finish, windowMs + 800);
        const step = (t: number) => {
          frames += 1;
          if (t - start >= windowMs) {
            clearTimeout(timer);
            finish();
            return;
          }
          requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      }),
    ms,
  );
}

export async function waitForList(page: Page): Promise<void> {
  await page.waitForURL((url) => url.pathname === "/market", { timeout: 20_000 });
  await expect(page.locator('[data-testid="market-card"]').first()).toBeVisible({ timeout: 20_000 });
  await page.waitForTimeout(400);
  const count = await page.locator('[data-testid="market-card"]').count();
  if (count < 50) {
    await expect
      .poll(() => page.locator('[data-testid="market-card"]').count(), { timeout: 20_000 })
      .toBeGreaterThanOrEqual(50);
  }
}

export async function openDetail(page: Page, symbol: string): Promise<void> {
  await page.locator(`[data-testid="market-card"][data-symbol="${symbol}"]`).click();
  await page.waitForURL((url) => url.pathname === `/market/${symbol}`, { timeout: 20_000 });
  await expect(page.locator(".kline-dom")).toBeVisible({ timeout: 30_000 });
  await expect(page.locator(".kline-dom")).toHaveAttribute("data-window-bars", /^\d+$/);
  await page.waitForTimeout(500);
}

export function pctChange(start: number | null, end: number | null): number | null {
  if (start === null || end === null) return null;
  if (start === 0) return end === 0 ? 0 : Infinity;
  return (end - start) / start;
}
