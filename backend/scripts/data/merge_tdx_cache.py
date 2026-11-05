#!/usr/bin/env python3
"""把期货通缓存 minline 合并进主 TDX 数据目录（班后下载合并的轻量替代）。

- 以 (日期码, 时间码) 为唯一键；
- 已存在记录保留旧值，新缓存中的同键记录覆盖（新数据优先）；
- 新缓存没有的旧记录全部保留；
- 原子替换文件；支持 --dry-run。

用法（WSL）：
  python3 scripts/data/merge_tdx_cache.py --src /mnt/d/new_tdxqh/vipdoc/ds/minline \
      --dst /mnt/d/ds/minline --dry-run
  python3 scripts/data/merge_tdx_cache.py --src ... --dst ... --apply
"""

from __future__ import annotations

import argparse
import os
import struct
from pathlib import Path

REC = struct.Struct("<HHfffffii")


def _key(rec: bytes, ext: str) -> tuple[int, ...]:
    if ext == ".day":
        return struct.unpack_from("<I", rec, 0)
    return struct.unpack_from("<HH", rec, 0)


def merge_file(src: Path, dst: Path, *, apply: bool, ext: str) -> tuple[int, int, bool]:
    """返回 (旧记录数, 新记录数, 是否变化)。"""
    new_records: dict[tuple[int, int], bytes] = {}
    data = src.read_bytes()
    for offset in range(0, len(data) - 31, 32):
        rec = data[offset : offset + 32]
        new_records[_key(rec, ext)] = rec
    if not dst.exists():
        if apply:
            tmp = dst.with_name(dst.name + ".mergetmp")
            tmp.write_bytes(b"".join(new_records[k] for k in sorted(new_records)))
            os.replace(tmp, dst)
        return 0, len(new_records), True

    old_data = dst.read_bytes()
    old_count = len(old_data) // 32
    merged: dict[tuple[int, int], bytes] = {}
    for offset in range(0, len(old_data) - 31, 32):
        rec = old_data[offset : offset + 32]
        merged[_key(rec, ext)] = rec
    changed = 0
    for key, rec in new_records.items():
        if merged.get(key) != rec:
            merged[key] = rec
            changed += 1
    if not changed:
        return old_count, len(new_records), False
    if apply:
        tmp = dst.with_name(dst.name + ".mergetmp")
        tmp.write_bytes(b"".join(merged[k] for k in sorted(merged)))
        os.replace(tmp, dst)
    return old_count, len(new_records), True


def main() -> int:
    parser = argparse.ArgumentParser(description="合并期货通缓存 minline 到主目录")
    parser.add_argument("--src", default="/mnt/d/new_tdxqh/vipdoc/ds/minline")
    parser.add_argument("--dst", default="/mnt/d/ds/minline")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--ext", default=".lc1", choices=[".lc1", ".day"])
    args = parser.parse_args()
    src = Path(args.src)
    dst = Path(args.dst)
    if not src.exists() or not dst.exists():
        print(f"目录不存在: src={src} dst={dst}")
        return 2
    files = sorted(src.glob(f"*{args.ext}"))
    changed = added = 0
    for index, path in enumerate(files, start=1):
        target = dst / path.name
        old_count, new_count, did = merge_file(path, target, apply=args.apply, ext=args.ext)
        if did:
            changed += 1
            if old_count == 0:
                added += 1
        if index % 200 == 0 or index == len(files):
            print(f"[{index}/{len(files)}] 已处理，变化 {changed}（新增 {added}）")
    print(f"{'已写入' if args.apply else 'dry-run'}: 变化 {changed} 个文件，新增 {added} 个")
    if not args.apply:
        print("加 --apply 才写入主目录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
