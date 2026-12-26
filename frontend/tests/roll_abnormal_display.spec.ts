import { describe, expect, it } from "vitest";

import { abnormalReasonLabel, triggerLabel } from "../src/features/roll/lib/roll_display";

describe("roll abnormal display", () => {
  it("distinguishes live preopen from post-close fallback", () => {
    expect(triggerLabel("live_preopen")).toBe("盘前主力检测");
    expect(triggerLabel("validated_event")).toBe("盘后补检换月");
  });

  it("maps abnormal fallback reasons to explicit Chinese labels", () => {
    expect(abnormalReasonLabel("PREOPEN_MISSED_FALLBACK")).toContain("盘前漏检");
    expect(abnormalReasonLabel("PREOPEN_LATE_AFTER_FIRST_BAR")).toContain("首段后");
    expect(abnormalReasonLabel("UNKNOWN_REASON")).toBe("UNKNOWN_REASON");
  });
});
