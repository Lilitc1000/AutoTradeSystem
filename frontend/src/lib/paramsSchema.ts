/** 策略参数 schema → 表单字段（S-09/R-03）：禁止让用户手写 JSON。
 *
 *  schema 来自 `GET /api/strategies/{id}` 的 `versions[].params_schema`
 *  （策略代码声明 `{"fast": {"type": "int", "default": 10, "min": 2}}`）。
 *  本文件只做纯转换/校验，不依赖 Vue/DOM，可直接单测。
 *
 *  兼容两类写法（历史策略可能混用）：
 *  - 对象描述：`{ type, default, label, min, max, step, options, description }`
 *  - 裸默认值：`{"fast": 10}` → 按默认值推断 int/float
 */

export type ParamFieldType = "int" | "float" | "bool" | "string" | "enum";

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
    if (_isPlainObject(raw)) {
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
      continue;
    }
    const type = normalizeParamType(undefined, raw);
    fields.push({
      key,
      label: key,
      type,
      defaultValue: raw,
      min: null,
      max: null,
      step: type === "float" ? 0.01 : 1,
      options: [],
      description: null,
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

/** 表单级校验（返回第一条中文错误；null = 通过）。 */
export function validateParamValues(
  fields: ParamField[],
  values: Record<string, unknown>,
): string | null {
  for (const field of fields) {
    const value = values[field.key];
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
    } else if (field.type === "bool") {
      if (typeof value !== "boolean") return `「${field.label}」必须是开/关`;
    } else if (field.type === "enum") {
      if (field.options.length > 0 && !field.options.some((option) => option.value === value)) {
        return `「${field.label}」取值不在可选范围`;
      }
    } else if (typeof value !== "string" || value.trim() === "") {
      return `请填写「${field.label}」`;
    }
  }
  return null;
}
