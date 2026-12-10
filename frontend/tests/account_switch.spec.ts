/** W-MA-E 切换预检/激活结果展示：容量阻断、旧账号保护说明。 */

import { describe, expect, it } from "vitest";
import {
  activateNotice,
  retainedAfterSwitch,
  switchBlockedInfo,
  switchRetainedText,
} from "../src/lib/accountSwitch";

type Preflight = Parameters<typeof switchBlockedInfo>[0];

function preflight(overrides: Partial<Preflight> = {}): Preflight {
  return {
    current_account_id: 1,
    blocked_reason: null,
    capacity_ok: true,
    projected_md_sessions: 2,
    retained_after_switch: false,
    retained_reasons: [],
    current_positions_count: 0,
    current_orders_count: 0,
    current_protective_count: 0,
    current_pending_count: 0,
    ...overrides,
  };
}

describe("switchBlockedInfo", () => {
  it("MD_CAPACITY 阻断并给出可执行下一步", () => {
    const info = switchBlockedInfo(
      preflight({
        capacity_ok: false,
        blocked_reason: "MD_CAPACITY",
        projected_md_sessions: 5,
      }),
    );
    expect(info?.code).toBe("MD_CAPACITY");
    expect(info?.title).toContain("容量不足");
    expect(info?.hint).toContain("预计需要 5 个账号行情会话");
    expect(info?.hint).toContain("请先处理其他“保护中”账号");
  });

  it("OWNER_DISABLED 阻断并指引恢复用户状态", () => {
    const info = switchBlockedInfo(preflight({ blocked_reason: "OWNER_DISABLED" }));
    expect(info?.title).toContain("所有者已被禁用");
    expect(info?.hint).toContain("恢复该用户状态");
  });

  it("blocked_reason=null 时不阻断", () => {
    expect(switchBlockedInfo(preflight())).toBeNull();
  });

  it("未知阻断原因给通用中文兜底，不暴露服务端错误码", () => {
    const info = switchBlockedInfo(preflight({ blocked_reason: "SOMETHING_NEW" }));
    expect(info?.code).toBe("UNKNOWN");
    expect(info?.title).not.toContain("SOMETHING_NEW");
    expect(info?.hint).toContain("联系管理员");
  });
});

describe("switchRetainedText", () => {
  it("retained_after_switch=true 展示原因并说明继续在线保护", () => {
    const text = switchRetainedText(
      preflight({
        retained_after_switch: true,
        retained_reasons: ["POSITION", "PROTECTIVE", "OPEN_ORDERS"],
      }),
    );
    expect(text).toContain("仍保持在线保护（持仓、保护单、未完成委托）");
    expect(text).toContain("继续减仓、撤单与对账");
    expect(text).toContain("不会迁移到新账号");
  });

  it("retained_after_switch=false 说明延迟窗口后自动断开", () => {
    expect(
      switchRetainedText(preflight({ retained_after_switch: false })),
    ).toContain("自动断开");
  });

  it("当前没有激活账号时不渲染旧账号说明", () => {
    expect(
      switchRetainedText(preflight({ current_account_id: null, retained_after_switch: false })),
    ).toBeNull();
  });
});

describe("retainedAfterSwitch", () => {
  it("直接使用后端 retained_after_switch，不做敞口推断", () => {
    expect(
      retainedAfterSwitch(
        preflight({ retained_after_switch: false, current_positions_count: 3 }),
      ),
    ).toBe(false);
    expect(retainedAfterSwitch(preflight({ retained_after_switch: true }))).toBe(true);
  });
});

describe("activateNotice", () => {
  it("实例转 DRAINING + 旧账号仍保护", () => {
    expect(
      activateNotice({
        draining_instance_ids: ["si-1"],
        retained_previous_ids: [7],
      }),
    ).toBe(
      "已切换激活交易账号；1 个策略实例已转入保护执行（DRAINING），请在新账号手动启动；旧账号仍有敞口，将继续在线保护",
    );
  });

  it("空数组不误报已停止", () => {
    const text = activateNotice({ draining_instance_ids: [], retained_previous_ids: [] });
    expect(text).not.toContain("已停止");
    expect(text).toContain("交易网关将自动重连");
  });

  it("无实例变化/无 retained 时给通用成功提示", () => {
    expect(activateNotice({ draining_instance_ids: [], retained_previous_ids: [] })).toBe(
      "已切换激活交易账号（交易网关将自动重连）",
    );
  });
});
