/**
 * 前端质量门禁（G-01-B）：ESLint flat config。
 *
 * 定位：先建立可运行的 lint/边界工具链，不要求存量全绿（baseline 阶段）。
 * 规则收紧顺序：新增文件 fail -> 存量逐批收敛，见 docs/agents/quality-baseline.md。
 *
 * 边界约定（与 architecture §5 对齐）：
 * - features 之间只能经目标 feature 的 index.ts 出口；
 * - shared 不得依赖 feature；
 * - views/api/stores/lib/components 等现状目录暂按“允许”处理，后续 F 批逐步收敛。
 */
import js from "@eslint/js";
import tseslint from "typescript-eslint";
import pluginVue from "eslint-plugin-vue";
import boundaries from "eslint-plugin-boundaries";
import eslintConfigPrettier from "eslint-config-prettier/flat";

const projectRoot = import.meta.dirname;

export default [
  {
    ignores: [
      "dist/**",
      "coverage/**",
      "node_modules/**",
      "playwright-report/**",
      "test-results*/**",
      "tsconfig.tsbuildinfo",
      "src/env.d.ts",
      "src/shims-vue.d.ts",
    ],
  },
  {
    // 抑制门禁：eslint-disable 指令必须对应真实违规；规则已修或本就不触发时，
    // 残留的 disable 注释直接报 error，防止靠静默抑制蒙混过关。
    linterOptions: {
      reportUnusedDisableDirectives: "error",
    },
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  ...pluginVue.configs["flat/essential"],
  {
    files: ["**/*.vue"],
    languageOptions: {
      parserOptions: {
        parser: tseslint.parser,
        extraFileExtensions: [".vue"],
        ecmaVersion: "latest",
        sourceType: "module",
      },
    },
  },
  {
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
    },
    rules: {
      // TS/Vue 编译器已覆盖未定义变量；避免 defineProps/defineEmits 等编译宏误报。
      "no-undef": "off",
      // 存量 any 先 warn；新增文件后续切 error（G-01-C）。
      "@typescript-eslint/no-explicit-any": "warn",
      // 禁止无理由的 @ts-ignore/@ts-expect-error/@ts-nocheck。
      // 原因长度 ≥8 与后端 noqa 口径一致（scripts/quality/README.md §113-115）。
      "@typescript-eslint/ban-ts-comment": [
        "error",
        {
          "ts-expect-error": "allow-with-description",
          "ts-ignore": "allow-with-description",
          "ts-nocheck": "allow-with-description",
          "ts-check": false,
          minimumDescriptionLength: 8,
        },
      ],
      // vue-tsc 已做未使用检查；ESLint 对 <script setup> 模板引用易误报，先观察。
      "@typescript-eslint/no-unused-vars": "warn",
      // 项目存量存在 App.vue 等单字组件名；该规则不影响正确性。
      "vue/multi-word-component-names": "off",
      // Vue 3 模板内的 TS 类型断言（as string | number | null）会被该规则误判为 filter。
      "vue/no-deprecated-filter": "off",
    },
  },
  {
    files: ["src/**/*.{ts,vue}"],
    plugins: { boundaries },
    settings: {
      "boundaries/root-path": projectRoot,
      "boundaries/elements": [
        { type: "feature", pattern: "src/features/*", capture: ["featureName"] },
        { type: "shared", pattern: "src/shared", capture: ["sharedName"] },
      ],
      "boundaries/files": [
        // feature 对外唯一出口：index.ts。
        { pattern: "src/features/*/index.ts", category: "feature-entry", exclusive: true },
        // feature 内部实现文件：跨 feature 不得直接 deep import。
        { pattern: "src/features/**", category: "feature-internal" },
      ],
      // boundaries 需要解析无扩展名 TS / .vue 相对导入。
      "import/resolver": {
        node: {
          extensions: [".js", ".mjs", ".cjs", ".ts", ".tsx", ".vue"],
        },
      },
    },
    rules: {
      "boundaries/dependencies": [
        "error",
        {
          default: "allow",
          policies: [
            {
              from: { element: { type: "feature" } },
              disallow: {
                to: {
                  element: { type: "feature" },
                  file: { categories: "feature-internal" },
                },
              },
              message: "跨 feature 只能经目标 feature 的 index.ts 出口导入。",
            },
            {
              from: { element: { type: "shared" } },
              disallow: { to: { element: { type: "feature" } } },
              message: "shared 不得依赖 feature；依赖方向应为 feature/views → shared。",
            },
          ],
        },
      ],
    },
  },
  // 关闭与 Prettier 冲突的格式类规则；必须放最后，格式由 `npm run format:check` 守护。
  eslintConfigPrettier,
];
