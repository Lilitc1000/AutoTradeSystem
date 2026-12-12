/** E2E 截图证据共享骨盘：三视口截图、manifest/TSV 落盘与控制台错误收集。
 *
 *  cost_profiles_screenshots 与 market_bar_source_screenshots 原本各抄一份；
 *  这里只合并完全一致的记录/落盘流程，页面 fixture 与断言仍留在各 spec。
 *  `verifyPng` 保留 market 的像素/文件大小兜底检查。
 */

import { expect, type Page } from "@playwright/test";
import { readFileSync, statSync, writeFileSync } from "node:fs";

export interface Viewport {
  label: string;
  width: number;
  height: number;
}

export const VIEWPORTS: Viewport[] = [
  { label: "1440", width: 1440, height: 900 },
  { label: "900", width: 900, height: 900 },
  { label: "760", width: 760, height: 900 },
];

export interface ShotRecord {
  page: string;
  viewport: string;
  url: string;
  file: string;
  full_page: boolean;
  body_text_chars: number;
  bytes?: number;
  png_w?: number;
  png_h?: number;
  console_errors: string[];
  page_errors: string[];
}

export interface ShotManifest {
  records: ShotRecord[];
  collectBrowserErrors(page: Page): string[];
  capture(page: Page, pageKey: string, viewport: Viewport, errors: string[]): Promise<void>;
  flushManifest(): void;
  flushTsv(): void;
}

function pngSize(path: string): { width: number; height: number } {
  const buf = readFileSync(path);
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20) };
}

export function createShotManifest(
  outDir: string,
  note: string,
  options: { verifyPng?: boolean } = {},
): ShotManifest {
  const records: ShotRecord[] = [];

  function flushManifest(): void {
    writeFileSync(
      `${outDir}/manifest.json`,
      `${JSON.stringify(
        {
          generated_at: new Date().toISOString(),
          base_url: process.env.E2E_BASE_URL ?? null,
          note,
          records,
        },
        null,
        2,
      )}\n`,
    );
  }

  function flushTsv(): void {
    const header = [
      "file",
      "bytes",
      "png_w",
      "png_h",
      "viewport",
      "url",
      "console_errors",
      "page_errors",
    ];
    const lines = records.map((r) =>
      [
        r.file,
        r.bytes,
        r.png_w,
        r.png_h,
        r.viewport,
        r.url,
        r.console_errors.length,
        r.page_errors.length,
      ].join("\t"),
    );
    writeFileSync(`${outDir}/screenshots.tsv`, `${[header.join("\t"), ...lines].join("\n")}\n`);
  }

  function collectBrowserErrors(page: Page): string[] {
    const errors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      const text = msg.text();
      if (text.includes("Failed to load resource")) return;
      errors.push(`console.error: ${text}`);
    });
    page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
    return errors;
  }

  async function capture(
    page: Page,
    pageKey: string,
    viewport: Viewport,
    errors: string[],
  ): Promise<void> {
    await page.waitForTimeout(350);
    const bodyTextChars = await page.evaluate(() => document.body.innerText.trim().length);
    expect(bodyTextChars, `${pageKey} 页面内容不应为空白`).toBeGreaterThan(80);
    const file = `${pageKey}-${viewport.label}.png`;
    const path = `${outDir}/${file}`;
    await page.screenshot({ path, fullPage: true });
    let bytes: number | undefined;
    let width: number | undefined;
    let height: number | undefined;
    if (options.verifyPng) {
      bytes = statSync(path).size;
      ({ width, height } = pngSize(path));
      // 非空白兜底：正文有实质文本 + 截图像素宽度与视口一致 + 文件不是空白压缩的小图。
      expect(bytes, `${file} 不应是空白小图`).toBeGreaterThan(5000);
      expect(width).toBe(viewport.width);
    }
    records.push({
      page: pageKey,
      viewport: `${viewport.width}x${viewport.height}`,
      url: page.url(),
      file,
      full_page: true,
      body_text_chars: bodyTextChars,
      ...(options.verifyPng ? { bytes, png_w: width, png_h: height } : {}),
      console_errors: errors.filter((item) => item.startsWith("console.error:")),
      page_errors: errors.filter((item) => item.startsWith("pageerror:")),
    });
    flushManifest();
  }

  return { records, collectBrowserErrors, capture, flushManifest, flushTsv };
}
