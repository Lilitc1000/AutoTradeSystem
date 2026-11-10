/** 结算文件读取（S-10/C20）：UTF-8 解码、BOM、大小格式化。 */

import { describe, expect, it } from "vitest";
import { decodeText, formatFileSize } from "../src/lib/fileText";

function bytes(text: string): ArrayBuffer {
  const encoded = new TextEncoder().encode(text);
  return encoded.buffer.slice(encoded.byteOffset, encoded.byteOffset + encoded.byteLength) as ArrayBuffer;
}

describe("结算文件文本解码", () => {
  it("UTF-8 中文正常解码", () => {
    expect(decodeText(bytes("客户权益 100000\n持仓明细"))).toBe("客户权益 100000\n持仓明细");
  });

  it("UTF-8 BOM 被剥离", () => {
    const body = bytes("合约,方向\nrb2701,多");
    const withBom = new Uint8Array(body.byteLength + 3);
    withBom.set([0xef, 0xbb, 0xbf]);
    withBom.set(new Uint8Array(body), 3);
    expect(decodeText(withBom.buffer as ArrayBuffer)).toBe("合约,方向\nrb2701,多");
  });

  it("文件大小格式化", () => {
    expect(formatFileSize(512)).toBe("512 B");
    expect(formatFileSize(2048)).toBe("2.0 KB");
    expect(formatFileSize(1024 * 1024 * 2)).toBe("2.0 MB");
    expect(formatFileSize(Number.NaN)).toBe("--");
  });
});
