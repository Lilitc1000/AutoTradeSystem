/** 策略实例绑定账号展示（B-016）：实例不再由用户选择 SIM/LIVE。
 *
 *  展示“最后绑定账号 + 执行环境快照”，从未启动/历史实例显示“未绑定”。
 *  历史 mode 字段一律忽略，不得再据此推断仿真/实盘。
 */

import type { TradeAccountView } from "../api/accounts";
import type { StrategyInstance } from "../api/strategies";
import { effectiveEnvironment, effectiveEnvironmentLabel } from "./accountEnvironment";

export type BoundEnvironment = "SIM" | "LIVE";

export interface BoundAccountDisplay {
  bound: boolean;
  /** 账号名；账号不可见时按 id 兜底，未绑定为“未绑定”。 */
  label: string;
  environment: BoundEnvironment | null;
  environmentLabel: string;
  tagType: "success" | "error" | "default";
}

type BindingSource = Pick<StrategyInstance, "account_id" | "execution_environment">;
type AccountSource = Pick<
  TradeAccountView,
  "id" | "name" | "environment" | "effective_environment"
>;

function environmentOf(value: unknown): BoundEnvironment | null {
  const raw = String(value ?? "").trim().toUpperCase();
  return raw === "SIM" || raw === "LIVE" ? raw : null;
}

export function boundAccountDisplay(
  instance: BindingSource,
  accounts: AccountSource[],
): BoundAccountDisplay {
  const accountId = instance.account_id ?? null;
  if (accountId === null) {
    return {
      bound: false,
      label: "未绑定",
      environment: null,
      environmentLabel: "",
      tagType: "default",
    };
  }
  const account = accounts.find((item) => item.id === accountId);
  const environment =
    environmentOf(instance.execution_environment) ??
    (account
      ? environmentOf(
          account.effective_environment ?? effectiveEnvironment(account.environment),
        )
      : null);
  return {
    bound: true,
    label: account?.name || `账号 #${accountId}`,
    environment,
    environmentLabel: environment ? effectiveEnvironmentLabel(environment) : "",
    tagType: environment === "SIM" ? "success" : environment === "LIVE" ? "error" : "default",
  };
}
