/** S-11 身份展示：用 /me.id + owner_id 判定“我的账号”（纯函数）。 */

import { describe, expect, it } from "vitest";
import { accountUsage, myActiveAccountId } from "../src/lib/accountUsage";

type Row = { id: number; is_active: boolean; owner_id: number | null };

function row(id: number, is_active: boolean, owner_id: number | null): Row {
  return { id, is_active, owner_id };
}

describe("myActiveAccountId", () => {
  it("只返回当前用户的 active 账号", () => {
    const accounts = [row(1, true, 10), row(2, true, 20), row(3, false, 10)];
    expect(myActiveAccountId(accounts, 10)).toBe(1);
    expect(myActiveAccountId(accounts, 20)).toBe(2);
  });

  it("同一用户多个 active 时只标记第一个（每用户仅一个‘使用中’）", () => {
    const accounts = [row(1, true, 10), row(2, true, 10), row(3, false, 10)];
    const activeId = myActiveAccountId(accounts, 10);
    expect(activeId).toBe(1);
    expect(accountUsage(accounts[1], 10, activeId)).toBe("other");
  });

  it("me.id 未知时返回 null（调用方降级）", () => {
    expect(myActiveAccountId([row(1, true, 10)], null)).toBeNull();
  });
});

describe("accountUsage", () => {
  const accounts = [row(1, true, 10), row(2, true, 20), row(3, false, 10)];
  const myActiveId = myActiveAccountId(accounts, 10);

  it("自己的 active → active；他人 active → other；未激活 → inactive", () => {
    expect(accountUsage(accounts[0], 10, myActiveId)).toBe("active");
    expect(accountUsage(accounts[1], 10, myActiveId)).toBe("other");
    expect(accountUsage(accounts[2], 10, myActiveId)).toBe("inactive");
  });

  it("owner_id 缺失的 active 不当作我的账号", () => {
    expect(accountUsage(row(9, true, null), 10, myActiveId)).toBe("other");
  });

  it("me.id 缺失时不得把 is_active 显示为“使用中”，降级为 unknown", () => {
    expect(accountUsage(accounts[0], null, null)).toBe("unknown");
    expect(accountUsage(accounts[1], null, null)).toBe("unknown");
    expect(accountUsage(accounts[2], null, null)).toBe("inactive");
  });

  it("me.id 缺失时同 owner 多个 active 也不会出现多个“使用中”", () => {
    // 全是 unknown，不标记任何“使用中”；每用户最多一个 active 的约束不被破坏
    const rows = [row(1, true, 10), row(2, true, 10)];
    const usages = rows.map((r) => accountUsage(r, null, null));
    expect(usages).toEqual(["unknown", "unknown"]);
  });

  it("自己无 active 时他人 active 仍是 other", () => {
    expect(accountUsage(accounts[1], 10, null)).toBe("other");
  });
});
