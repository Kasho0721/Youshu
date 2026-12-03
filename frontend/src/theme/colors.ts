/**
 * D34：全站唯一颜色来源。D38 补齐完整色阶。D39 接入深色模式。
 *
 * `tailwind.config.ts` 从这里生成工具类，ECharts / 运行时 JS 也从这里取值；
 * 不要在其他地方再写十六进制颜色。CSS 变量见 `src/style.css`（手工同步同一组值）。
 *
 * 语义色（D39 起）是 CSS 变量的引用：`rgb(var(--c-x) / <alpha-value>)`。
 * 这样 `bg-warn/10`、`border-primary/40`、`bg-scrim/40` 仍然可用，深色模式也只需
 * 在 `style.css` 的 `@media (prefers-color-scheme: dark)` 里换一组 RGB 三元组。
 * 变量值只写在 `src/style.css`；下表只是对照说明（改值先改 style.css）。
 *
 * | token | 浅色 | 深色 |
 * |---|---|---|
 * | bg | #F4F7FB | #000000 |
 * | card | #FFFFFF | #111111 |
 * | pop | #FFFFFF | #1A1A1A |
 * | line | #E8EDF3 | #2A2A2A |
 * | ink | #1F2937 | #E8EAED |
 * | ink-2 | #4B5563 | #ADB3BC |
 * | ink-3 | #69717E | #8E959F |
 * | ink-4 | #9CA3AF | #5F6670 |
 * | scrim | #1F2937 | #000000 |
 * | primary / info | #1668DC | #5BA3F8 |
 * | primary-50 / info-50 | #EAF2FF | #0E2340 |
 * | primary-200 | #ADDAFF | #1D3F6B |
 * | info-200 | #B5D4F4 | #1D3F6B |
 * | primary-500 / info-500 | #1668DC | #1668DC |
 * | success | #15803D | #4CC77A |
 * | success-50 | #EEF8F1 | #0C2617 |
 * | success-200 | #BBE3C8 | #1B4A2C |
 * | success-500 | #22C55E | #22C55E |
 * | warn | #C2410C | #F7954A |
 * | warn-50 | #FFF4EB | #2E1A0B |
 * | warn-200 | #FED7AA | #5A3214 |
 * | warn-500 | #F97316 | #F97316 |
 * | danger | #D32F2F | #F47A72 |
 * | danger-50 | #FEF1F1 | #2F1212 |
 * | danger-200 | #F7C1C1 | #5C2222 |
 * | danger-500 | #E5484D | #E5484D |
 * | teal | #14B8A6 | #2FC6B4 |
 * | teal-50 | #E6F7F5 | #0A2724 |
 * | violet | #6366F1 | #9C9FF7 |
 * | violet-50 | #EEF0FF | #1C1D3D |
 * | caution | #A16207 | #FACC15 |
 * | caution-50 | #FEF9C3 | #2A2306 |
 * | caution-500 | #EAB308 | #EAB308 |
 * | danger-solid | #D32F2F | #D32F2F |
 *
 * 除上表外的色阶（100–400、600–900 以及 neutral / slate-gray / chart-blue）保持静态 hex，
 * 两种模式一致。
 *
 * 色阶约定：
 * - `DEFAULT` 用于文字和图标（浅色白底 / 深色黑底对比度都 ≥ 4.5）；
 * - `50` 用于浅底，`200` 用于边框；
 * - `500` 用于色块填充（`warn-500` / `danger-500` 仅用于填充、圆点、徽章底色等「色块」场景）；
 * - `600/700` 用于悬停/按下；橙色实心按钮的白字悬停用更深的 `800`（`warn-600` 白字对比度不足）；
 * - 深色下 `primary` / `warn` / `success` / `danger` 的 DEFAULT 变成浅色文字色，白字实心填充
 *   改用 500 / 700 或 `danger-solid`（浅色值不变）。
 */

/** 语义色 → CSS 变量的唯一映射；透明度由 Tailwind 的 <alpha-value> 注入 */
const token = (name: string): string => `rgb(var(--c-${name}) / <alpha-value>)`

/** 中性色色阶（= Tailwind gray），静态 hex：深色模式下保持原值 */
const neutral = {
  50: '#F9FAFB',
  100: '#F3F4F6',
  200: '#E5E7EB',
  300: '#D1D5DB',
  400: '#9CA3AF',
  500: '#6B7280',
  600: '#4B5563',
  700: '#374151',
  800: '#1F2937',
  900: '#111827',
} as const

/** 主色色阶：D38 按 Refactoring UI 算法生成（色相旋转 ≤ 8°），50 / 600 沿用 D34 */
const primary = {
  DEFAULT: token('primary'),
  50: token('primary-50'),
  100: '#DBEAFE',
  200: token('primary-200'),
  300: '#6FBEFF',
  400: '#3CA1F4',
  500: token('primary-500'),
  600: '#0F55B8',
  700: '#0235AD',
  800: '#00288D',
  900: '#001E6B',
} as const

/**
 * 信息色与主色共用一套色板；只有 200（边框）保留 D34 的 `#B5D4F4`。
 * 深色模式下 info-200 与 primary-200 相同，但仍是独立 token（名字不改）。
 */
const info = {
  ...primary,
  DEFAULT: token('info'),
  50: token('info-50'),
  200: token('info-200'),
  500: token('info-500'),
} as const

/** 成功色色阶（= Tailwind green），50 / 200 / 700 沿用 D34 的锚点 */
const success = {
  DEFAULT: token('success'),
  50: token('success-50'),
  100: '#DCFCE7',
  200: token('success-200'),
  300: '#86EFAC',
  400: '#4ADE80',
  500: token('success-500'),
  600: '#16A34A',
  700: '#15803D',
  800: '#166534',
  900: '#14532D',
} as const

/** 警示色色阶（= Tailwind orange），50 / 200 / 700 沿用 D34 的锚点 */
const warn = {
  DEFAULT: token('warn'),
  50: token('warn-50'),
  100: '#FFEDD5',
  200: token('warn-200'),
  300: '#FDBA74',
  400: '#FB923C',
  500: token('warn-500'),
  600: '#EA580C',
  700: '#C2410C',
  800: '#9A3412',
  900: '#7C2D12',
} as const

/** 危险色色阶：D38 生成（色相旋转 ≤ 8°），50 / 200 / 500 沿用 D34 / D35 的锚点 */
const danger = {
  DEFAULT: token('danger'),
  50: token('danger-50'),
  100: '#FFEDEB',
  200: token('danger-200'),
  300: '#F98D7D',
  400: '#E76855',
  500: token('danger-500'),
  600: '#BB2121',
  700: '#A21414',
  800: '#880909',
  900: '#6B0000',
  /**
   * D39：深色下 danger DEFAULT 变成浅色文字色，不能再给白字做实心底。
   * 需要白字的红色实心填充用 `bg-danger-solid`；静态 hex，浅色 = D38 的 #D32F2F。
   */
  solid: '#D32F2F',
} as const

/** 次要色 1（图表第二系列、辅助图标），50 沿用 D34 */
const teal = {
  DEFAULT: token('teal'),
  50: token('teal-50'),
  100: '#CCFBF1',
  200: '#99F6E4',
  300: '#5EEAD4',
  400: '#2DD4BF',
  500: '#14B8A6',
  600: '#0D9488',
  700: '#0F766E',
  800: '#115E59',
  900: '#134E4A',
} as const

/** 次要色 2（报税相关图标），50 沿用 D34 */
const violet = {
  DEFAULT: token('violet'),
  50: token('violet-50'),
  100: '#E0E7FF',
  200: '#C7D2FE',
  300: '#A5B4FC',
  400: '#818CF8',
  500: '#6366F1',
  600: '#4F46E5',
  700: '#4338CA',
  800: '#3730A3',
  900: '#312E81',
} as const

/** D41：黄色（报表页中风险，与 danger 红 / success 绿组成红黄绿），只有 3 档 */
const caution = {
  DEFAULT: token('caution'),
  50: token('caution-50'),
  500: token('caution-500'),
} as const

export const colors = {
  // 主色
  primary,
  // 次要色（图表第二系列、辅助图标）
  teal,
  violet,
  // 状态色：信息 / 成功 / 警示 / 危险。DEFAULT 用于文字和图标，50 浅底，200 边框
  info,
  success,
  warn,
  caution,
  danger,
  // 中性色
  neutral,
  // 页面 / 卡片 / 分隔线；D39 新增浮层（pop）与遮罩（scrim）
  bg: token('bg'),
  card: token('card'),
  pop: token('pop'),
  line: token('line'),
  scrim: token('scrim'),
  // ink 是中性文字的语义别名；ink-3 例外：neutral-500 在页面底色 bg 上只有 4.499:1，
  // 微调为 #69717E（肉眼无差别，浅色 bg 上 4.58:1、白底 4.9:1）
  ink: {
    DEFAULT: token('ink'),
    2: token('ink-2'),
    3: token('ink-3'),
    4: token('ink-4'),
  },
  'slate-gray': '#94A3B8',
  'chart-blue': '#93C5FD',
} as const

/** 收支方向 = 成功 / 危险，红绿各只有一套 */
export const income = colors.success
export const expense = colors.danger

/**
 * ECharts 运行时配色。D39 起不再使用模块常量：深色模式切换后需要重新读取
 * `document.documentElement` 上的 CSS 变量，返回浏览器可解析的 `rgb(r, g, b)` 字符串。
 *
 * 除图表必需的基础色外，额外暴露 card / ink / violet / warn500：
 * ReportView 的环图、健康分 SVG 环也直接消费这些颜色，避免误用带 `<alpha-value>`
 * 占位符的 Tailwind token。
 */
export interface ChartPalette {
  text: string
  axis: string
  grid: string
  income: string
  expense: string
  series: string[]
  tooltipBg: string
  tooltipBorder: string
  tooltipText: string
  /** 深色下的 tooltip 配色；浅色返回空对象，沿用 ECharts 默认样式（保持浅色外观不变） */
  tooltip: { backgroundColor?: string; borderColor?: string; textStyle?: { color: string } }
  card: string
  ink: string
  primary: string
  violet: string
  warn500: string
}

/** 把样式表里的 `r g b` 变量转成 ECharts / SVG 可直接消费的颜色字符串 */
function readCssColor(name: string): string {
  if (typeof document === 'undefined') return 'transparent'
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  if (!raw) return 'transparent'
  const channels = raw.split(/[\s,]+/)
  return channels.length === 3 ? `rgb(${channels.join(', ')})` : raw
}

export function getChartPalette(): ChartPalette {
  return {
    text: readCssColor('--c-ink-2'),
    // D35：坐标轴刻度是信息，用 ink-3，网格线仍用 line
    axis: readCssColor('--c-ink-3'),
    grid: readCssColor('--c-line'),
    income: readCssColor('--c-success'),
    expense: readCssColor('--c-danger'),
    series: [
      readCssColor('--c-primary'),
      readCssColor('--c-teal'),
      colors['chart-blue'],
      colors['slate-gray'],
    ],
    tooltipBg: readCssColor('--c-pop'),
    tooltipBorder: readCssColor('--c-line'),
    tooltipText: readCssColor('--c-ink'),
    tooltip:
      typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches
        ? {
            backgroundColor: readCssColor('--c-pop'),
            borderColor: readCssColor('--c-line'),
            textStyle: { color: readCssColor('--c-ink') },
          }
        : {},
    card: readCssColor('--c-card'),
    ink: readCssColor('--c-ink'),
    primary: readCssColor('--c-primary'),
    violet: readCssColor('--c-violet'),
    warn500: readCssColor('--c-warn-500'),
  }
}
