/** 账号环境展示纯函数（B-014）：标签/有效环境/未设置与 BrokerID 警告。 */

import { describe, expect, it } from "vitest";
import {
  BROKER_HINT_WARNING,
  UNKNOWN_ENVIRONMENT_HINT,
  brokerHintDetail,
  brokerHintWarning,
  effectiveEnvironment,
  effectiveEnvironmentLabel,
  environmentLabel,
  environmentTagType,
  environmentWarningText,
  normalizeEnvironment,
  unknownEnvironmentHint,
} from "../src/lib/accountEnvironment";

describe("账号环境：归一化与标签", () => {
  it("大小写/空白归一化，非法值兜底 UNKNOWN", () => {
    expect(normalizeEnvironment(" sim ")).toBe("SIM");
    expect(normalizeEnvironment("live")).toBe("LIVE");
    expect(normalizeEnvironment("UNKNOWN")).toBe("UNKNOWN");
    expect(normalizeEnvironment(null)).toBe("UNKNOWN");
    expect(normalizeEnvironment(undefined)).toBe("UNKNOWN");
    expect(normalizeEnvironment("PAPER")).toBe("UNKNOWN");
  });

  it("三态中文标签：仿真 / 实盘 / 未设置", () => {
    expect(environmentLabel("SIM")).toBe("仿真");
    expect(environmentLabel("LIVE")).toBe("实盘");
    expect(environmentLabel("UNKNOWN")).toBe("未设置");
    expect(environmentLabel(undefined)).toBe("未设置");
  });

  it("标签语义：仿真绿、实盘红、未设置黄", () => {
    expect(environmentTagType("SIM")).toBe("success");
    expect(environmentTagType("LIVE")).toBe("error");
    expect(environmentTagType("UNKNOWN")).toBe("warning");
  });
});

describe("账号环境：effective_environment（fail-closed）", () => {
  it("只有显式 SIM 才是 SIM，其余一律 LIVE", () => {
    expect(effectiveEnvironment("SIM")).toBe("SIM");
    expect(effectiveEnvironment("LIVE")).toBe("LIVE");
    expect(effectiveEnvironment("UNKNOWN")).toBe("LIVE");
    expect(effectiveEnvironment(null)).toBe("LIVE");
    expect(effectiveEnvironment("PAPER")).toBe("LIVE");
  });

  it("effective 展示文案", () => {
    expect(effectiveEnvironmentLabel("SIM")).toBe("仿真");
    expect(effectiveEnvironmentLabel("UNKNOWN")).toBe("实盘");
  });
});

describe("账号环境：警告", () => {
  it("UNKNOWN 显示 fail-closed 警告，SIM/LIVE 不显示", () => {
    expect(unknownEnvironmentHint("UNKNOWN")).toBe(UNKNOWN_ENVIRONMENT_HINT);
    expect(unknownEnvironmentHint(undefined)).toBe(UNKNOWN_ENVIRONMENT_HINT);
    expect(unknownEnvironmentHint("SIM")).toBeNull();
    expect(unknownEnvironmentHint("LIVE")).toBeNull();
  });

  it("仅声明 SIM 且 BrokerID 非 9999 时给出黄色警告", () => {
    expect(brokerHintWarning("SIM", "8888")).toBe(BROKER_HINT_WARNING);
    expect(brokerHintWarning("SIM", " 9999 ")).toBeNull();
    expect(brokerHintWarning("SIM", "")).toBe(BROKER_HINT_WARNING);
    expect(brokerHintWarning("LIVE", "8888")).toBeNull();
    expect(brokerHintWarning("UNKNOWN", "8888")).toBeNull();
    expect(brokerHintWarning(" sim ", "9999")).toBeNull();
  });

  it("主文案不含柜台编码；原始细节只在诊断文案", () => {
    expect(BROKER_HINT_WARNING).not.toContain("9999");
    expect(BROKER_HINT_WARNING).toContain("账号声明的仿真环境与当前柜台标识不一致");
    expect(brokerHintDetail("8888")).toContain("8888");
    expect(brokerHintDetail("8888")).toContain("9999");
    expect(brokerHintDetail("")).toContain("未填写");
  });

  it("后端 warning 码翻译为中文，未知码不直出", () => {
    expect(environmentWarningText("BROKER_NOT_IN_SIM_HINTS")).toBe(BROKER_HINT_WARNING);
    expect(environmentWarningText(null)).toBeNull();
    expect(environmentWarningText("SOMETHING_ELSE")).toBeNull();
  });
});
