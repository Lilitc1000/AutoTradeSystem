/** E2E 截图目录解析（测试基础设施，不涉及业务代码）。
 *
 *  历史验收目录里的 PNG 由 root 属主写入（或目录属 root），e2e 容器以 uid 1000
 *  覆盖写会 EACCES。这里不依赖宿主 chown：显式传入（env）的目录优先，未设置或
 *  建目录失败时回退到容器内可写的 /tmp/e2e-shots/<name>。
 *
 *  需要把截图沉淀为仓库验收证据时，显式设置对应 env（如 S02_SHOT_DIR=/workspace/backend/...），
 *  并确保目标目录内无 root 属主同名文件。
 */
import { mkdirSync } from "node:fs";
import { join } from "node:path";

const FALLBACK_ROOT = process.env.E2E_SHOT_TMP_ROOT?.trim() || "/tmp/e2e-shots";

/** 解析截图目录：环境变量目录可建则用，否则回退到 /tmp 临时目录。 */
export function resolveShotDir(preferred: string | undefined, name: string): string {
  const envDir = preferred?.trim();
  if (envDir) {
    try {
      mkdirSync(envDir, { recursive: true });
      return envDir;
    } catch {
      // 目录不可创建（权限/只读），回退临时目录。
    }
  }
  const fallback = join(FALLBACK_ROOT, name.replace(/[^a-zA-Z0-9._-]/g, "-"));
  mkdirSync(fallback, { recursive: true });
  return fallback;
}
