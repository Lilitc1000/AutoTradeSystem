/** 结算文件读取（S-10/C20）：选择/拖拽后读取文本，再调 `import-auto`。
 *
 *  - 不做 multipart：文件只在浏览器读取为文本；
 *  - CTP 结算单常由券商导出为 GBK，先按 UTF-8 解码，出现替换字符再尝试 GBK；
 *  - 两者都失败时保留 UTF-8 结果（后端会返回格式未识别，用户可换文件）。
 */

/** File → 文本（浏览器 File 与 jsdom 的 File 都走 arrayBuffer）。 */
export async function readFileText(file: File): Promise<string> {
  const buffer = await file.arrayBuffer();
  return decodeText(buffer);
}

/** ArrayBuffer → 文本；GBK 兜底由 TextDecoder 支持情况决定。 */
export function decodeText(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  // UTF-8 BOM 由 TextDecoder 自动剥离
  const utf8 = new TextDecoder("utf-8", { fatal: false }).decode(bytes);
  if (!utf8.includes("\uFFFD")) return utf8;
  try {
    const gbk = new TextDecoder("gbk", { fatal: false }).decode(bytes);
    if (gbk && !gbk.includes("\uFFFD")) return gbk;
  } catch {
    // 运行时无 GBK 解码器（非 full-icu）：保留 UTF-8 结果
  }
  return utf8;
}

/** 文件大小展示（KB/MB，保留 1 位）。 */
export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "--";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}
