/** 策略参数 schema → 表单字段（S-09/R-03/R-24）：禁止让用户手写 JSON。
 *
 *  schema 来源：
 *  - `GET /api/strategies/{id}` 的 `versions[].params_schema`（回测/详情参数表单）；
 *  - `GET /api/strategies/templates`（常用策略模板表单）；
 *  - 自定义策略的「参数定义行」→ `buildParamSchema()`（R-24，仍不出现 JSON 文本域）。
 *  本文件只做纯转换/校验，不依赖 Vue/DOM，可直接单测。
 *
 *  schema 写法：对象描述
 *  `{ type, default, label, min, max, step, options, description }`；
 *  写入端（模板/自定义策略定义行）只产对象描述，非对象项忽略。
 */

export type ParamFieldType = "int" | "float" | "bool" | "string" | "enum";

const PARAM_TYPE_LABELS: Record<ParamFieldType, string> = {
  int: "数字",
  float: "数字",
  bool: "布尔",
  string: "文本",
  enum: "枚举",
};

/** 参数类型 → 中文标签；未知类型不伪造含义，显示「未知（原值）」。 */
export function paramTypeLabel(type: string | null | undefined): string {
  if (!type) return "未知";
  return PARAM_TYPE_LABELS[type as ParamFieldType] ?? `未知（${type}）`;
}

export interface ParamOption {
  label: string;
  /** 与 Naive UI Select 选项一致：只允许字符串/数字（布尔枚举转字符串）。 */
  value: string | number;
}

export interface ParamField {
  key: string;
  label: string;
  type: ParamFieldType;
  defaultValue: unknown;
  min: number | null;
  max: number | null;
  step: number | null;
  options: ParamOption[];
  description: string | null;
}

function _isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function _number(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** 把 schema 里的 type 归一化为表单可渲染的类型。 */
export function normalizeParamType(type: unknown, defaultValue?: unknown): ParamFieldType {
  const text = String(type ?? "").toLowerCase();
  if (["int", "integer", "long"].includes(text)) return "int";
  if (["float", "number", "double", "decimal"].includes(text)) return "float";
  if (["bool", "boolean"].includes(text)) return "bool";
  if (["enum", "select", "choice", "options"].includes(text)) return "enum";
  // 未声明 type 时按默认值推断；数字默认 int（策略参数多为整数窗口）
  if (typeof defaultValue === "boolean") return "bool";
  if (typeof defaultValue === "number") {
    return Number.isInteger(defaultValue) ? "int" : "float";
  }
  return "string";
}

/** options 支持 `["a", "b"]`、`[{label, value}]` 或 `{a: "标签"}`。 */
export function normalizeParamOptions(value: unknown): ParamOption[] {
  if (Array.isArray(value)) {
    return value
      .map((item) => {
        if (_isPlainObject(item)) {
          const optionValue = item.value ?? item.key;
          const label = item.label ?? optionValue;
          if (optionValue === undefined || optionValue === null) return null;
          return {
            label: String(label),
            // 布尔枚举转为字符串，保持与 Select 选项类型一致
            value: typeof optionValue === "boolean" ? String(optionValue) : (optionValue as string | number),
          };
        }
        if (item === null || item === undefined) return null;
        return {
          label: String(item),
          value: typeof item === "boolean" ? String(item) : (item as string | number),
        };
      })
      .filter((item): item is ParamOption => item !== null);
  }
  if (_isPlainObject(value)) {
    return Object.entries(value).map(([key, label]) => ({
      label: String(label),
      value: key,
    }));
  }
  return [];
}

/** schema → 字段列表（保持 schema 键顺序）。 */
export function buildParamFields(schema: Record<string, unknown> | null | undefined): ParamField[] {
  if (!schema) return [];
  const fields: ParamField[] = [];
  for (const [key, raw] of Object.entries(schema)) {
    // `params.risk` 由策略版本保留给 R-10 风控（C2），不渲染到回测参数表单。
    if (key === "risk") continue;
    // schema 只接受对象描述；非对象项不是合法字段，直接忽略。
    if (!_isPlainObject(raw)) continue;
    const type = normalizeParamType(raw.type, raw.default ?? raw.value);
    fields.push({
      key,
      label: String(raw.label ?? raw.title ?? key),
      type,
      defaultValue: raw.default ?? raw.value,
      min: _number(raw.min ?? raw.minimum),
      max: _number(raw.max ?? raw.maximum),
      step: _number(raw.step ?? (type === "float" ? 0.01 : 1)),
      options: normalizeParamOptions(raw.options ?? raw.enum ?? raw.choices),
      description:
        typeof raw.description === "string"
          ? raw.description
          : typeof raw.help === "string"
            ? raw.help
            : null,
    });
  }
  return fields;
}

/** 生成提交参数：以版本 params 为基底（保留 risk 等非 schema 键），
 *  schema 字段用表单值覆盖；缺失时回落到 schema 默认值。 */
export function buildParamValues(
  fields: ParamField[],
  base: Record<string, unknown> | null | undefined,
  values?: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = { ...(base ?? {}) };
  for (const field of fields) {
    const current = values?.[field.key];
    if (current !== undefined && current !== null && current !== "") {
      out[field.key] = current;
    } else if (out[field.key] === undefined && field.defaultValue !== undefined) {
      out[field.key] = field.defaultValue;
    }
  }
  return out;
}

/** 字段级校验（R-03）：返回该字段第一条中文错误；null = 通过。
 *  详情页用它把错误就近渲染到字段下方，保存时再汇总阻断。 */
export function validateParamField(field: ParamField, value: unknown): string | null {
  if (field.type === "int" || field.type === "float") {
    if (value === null || value === undefined || value === "") {
      return `请填写「${field.label}」`;
    }
    const number = _number(value);
    if (number === null) return `「${field.label}」必须是数字`;
    if (field.type === "int" && !Number.isInteger(number)) {
      return `「${field.label}」必须是整数`;
    }
    if (field.min !== null && number < field.min) {
      return `「${field.label}」不能小于 ${field.min}`;
    }
    if (field.max !== null && number > field.max) {
      return `「${field.label}」不能大于 ${field.max}`;
    }
    return null;
  }
  if (field.type === "bool") {
    return typeof value === "boolean" ? null : `「${field.label}」必须是开/关`;
  }
  if (field.type === "enum") {
    if (field.options.length > 0 && !field.options.some((option) => option.value === value)) {
      return `「${field.label}」取值不在可选范围`;
    }
    return null;
  }
  return typeof value === "string" && value.trim() !== "" ? null : `请填写「${field.label}」`;
}

/** 表单级校验（返回第一条中文错误；null = 通过）。 */
export function validateParamValues(
  fields: ParamField[],
  values: Record<string, unknown>,
): string | null {
  for (const field of fields) {
    const message = validateParamField(field, values[field.key]);
    if (message) return message;
  }
  return null;
}

/* ---------------- R-24：自定义策略 PARAM_SCHEMA 定义行 ---------------- */

/** 自定义策略「参数定义」行（表单原始值均为字符串，提交前结构化生成 schema）。
 *  变量名允许展示：用户需要在代码里引用；参数值表单只显示 label，不显示 key。 */
export interface ParamDefinitionDraft {
  key: string;
  label: string;
  type: ParamFieldType;
  defaultValue: string;
  min: string;
  max: string;
  /** 仅 enum 使用：逗号/顿号分隔的选项文本。 */
  options: string;
}

export interface ParamSchemaBuildResult {
  schema: Record<string, unknown>;
  /** 中文错误；null = 通过。 */
  error: string | null;
}

export function emptyParamDefinition(): ParamDefinitionDraft {
  return { key: "", label: "", type: "int", defaultValue: "", min: "", max: "", options: "" };
}

const _PARAM_KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const _RESERVED_PARAM_KEYS = new Set(["risk"]);

function _splitOptions(text: string): string[] {
  return text
    .split(/[,，、]/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 定义行 → `params_schema` 对象；任何一行非法都返回第一条中文错误。
 *  新建路径强制 label 非空（INV-B7-C03），因此参数值表单无需回退显示 key。 */
export function buildParamSchema(definitions: ParamDefinitionDraft[]): ParamSchemaBuildResult {
  const schema: Record<string, unknown> = {};
  const seen = new Set<string>();
  for (let index = 0; index < definitions.length; index += 1) {
    const item = definitions[index];
    const position = `第 ${index + 1} 个参数`;
    const key = item.key.trim();
    const label = item.label.trim();
    if (!key) return { schema: {}, error: `${position}：请填写变量名` };
    if (!_PARAM_KEY_RE.test(key)) {
      return {
        schema: {},
        error: `${position}：变量名「${key}」不合法，需以字母或下划线开头，只能包含字母、数字、下划线`,
      };
    }
    if (_RESERVED_PARAM_KEYS.has(key.toLowerCase())) {
      return { schema: {}, error: `${position}：变量名「${key}」为系统保留键，请换一个名称` };
    }
    if (seen.has(key)) return { schema: {}, error: `${position}：变量名「${key}」重复` };
    seen.add(key);
    if (!label) return { schema: {}, error: `${position}：请填写显示名称（参数表单只显示名称）` };

    const entry: Record<string, unknown> = { type: item.type, label };
    const defaultText = item.defaultValue.trim();
    if (item.type === "int" || item.type === "float") {
      if (defaultText) {
        const parsed = Number(defaultText);
        if (!Number.isFinite(parsed)) {
          return { schema: {}, error: `${position}：默认值「${defaultText}」必须是数字` };
        }
        if (item.type === "int" && !Number.isInteger(parsed)) {
          return { schema: {}, error: `${position}：默认值「${defaultText}」必须是整数` };
        }
        entry.default = parsed;
      }
      const minText = item.min.trim();
      const maxText = item.max.trim();
      const min = minText ? Number(minText) : null;
      const max = maxText ? Number(maxText) : null;
      if (minText && !Number.isFinite(min)) {
        return { schema: {}, error: `${position}：最小值「${minText}」必须是数字` };
      }
      if (maxText && !Number.isFinite(max)) {
        return { schema: {}, error: `${position}：最大值「${maxText}」必须是数字` };
      }
      if (min !== null && max !== null && min > max) {
        return { schema: {}, error: `${position}：最小值不能大于最大值` };
      }
      if (min !== null) entry.min = min;
      if (max !== null) entry.max = max;
    } else if (item.type === "bool") {
      if (defaultText) {
        if (defaultText !== "true" && defaultText !== "false") {
          return { schema: {}, error: `${position}：布尔默认值只能填写 true 或 false` };
        }
        entry.default = defaultText === "true";
      }
      if (item.min.trim() || item.max.trim()) {
        return { schema: {}, error: `${position}：布尔参数不支持最小值/最大值` };
      }
    } else if (item.type === "enum") {
      const options = _splitOptions(item.options);
      if (options.length === 0) {
        return { schema: {}, error: `${position}：枚举参数至少需要一个选项` };
      }
      entry.options = options;
      if (defaultText && !options.includes(defaultText)) {
        return { schema: {}, error: `${position}：默认值「${defaultText}」不在选项中` };
      }
      if (defaultText) entry.default = defaultText;
    } else {
      if (defaultText) entry.default = defaultText;
      if (item.min.trim() || item.max.trim()) {
        return { schema: {}, error: `${position}：文本参数不支持最小值/最大值` };
      }
    }
    schema[key] = entry;
  }
  return { schema, error: null };
}

/** 新建路径（常用模板）要求每个参数都有非空 label/title（INV-B7-C03）。
 *  历史策略仍允许回退 key；模板缺 label 时前端禁用创建并提示，避免 DOM 暴露内部 key。 */
export function missingParamLabels(
  schema: Record<string, unknown> | null | undefined,
): string[] {
  const missing: string[] = [];
  for (const [key, raw] of Object.entries(schema ?? {})) {
    if (key === "risk") continue;
    const label = _isPlainObject(raw) ? raw.label ?? raw.title : null;
    if (typeof label !== "string" || !label.trim()) missing.push(key);
  }
  return missing;
}
