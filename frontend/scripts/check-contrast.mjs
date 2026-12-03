#!/usr/bin/env node
/**
 * D38：调色板对比度自检（WCAG 2.1 相对亮度公式，普通文字阈值 4.5:1）。
 * D39：加入深色模式的 DARK 分组（值来自 src/style.css 的深色块）。
 *
 * 纯 Node、零依赖，也不 import 应用代码：下面的色值是从
 * `frontend/src/theme/colors.ts` / `frontend/src/style.css` 手工抄来的，改值后要同步这里。
 *
 * 用法：node frontend/scripts/check-contrast.mjs
 */

const LIGHT = {
  card: '#FFFFFF',
  bg: '#F4F7FB',
  ink: '#1F2937',
  ink2: '#4B5563',
  ink3: '#69717E',
  primary: '#1668DC',
  primary50: '#EAF2FF',
  primary600: '#0F55B8',
  danger: '#D32F2F',
  danger50: '#FEF1F1',
  warn: '#C2410C',
  warn50: '#FFF4EB',
  success: '#15803D',
  success50: '#EEF8F1',
  caution: '#A16207',
  caution50: '#FEF9C3',
  dangerSolid: '#D32F2F',
  white: '#FFFFFF',
}

const DARK = {
  bg: '#000000',
  card: '#111111',
  pop: '#1A1A1A',
  ink: '#E8EAED',
  ink2: '#ADB3BC',
  ink3: '#8E959F',
  primary: '#5BA3F8',
  primary50: '#0E2340',
  primary500: '#1668DC',
  primary600: '#0F55B8',
  success: '#4CC77A',
  success50: '#0C2617',
  success700: '#15803D',
  warn: '#F7954A',
  warn50: '#2E1A0B',
  warn700: '#C2410C',
  danger: '#F47A72',
  danger50: '#2F1212',
  dangerSolid: '#D32F2F',
  teal: '#2FC6B4',
  teal50: '#0A2724',
  violet: '#9C9FF7',
  violet50: '#1C1D3D',
  caution: '#FACC15',
  caution50: '#2A2306',
  white: '#FFFFFF',
}

const LIGHT_PAIRS = [
  { label: 'ink on card', fg: LIGHT.ink, bg: LIGHT.card },
  { label: 'ink on bg', fg: LIGHT.ink, bg: LIGHT.bg },
  { label: 'ink-2 on card', fg: LIGHT.ink2, bg: LIGHT.card },
  { label: 'ink-2 on bg', fg: LIGHT.ink2, bg: LIGHT.bg },
  { label: 'ink-3 on card', fg: LIGHT.ink3, bg: LIGHT.card },
  { label: 'ink-3 on bg', fg: LIGHT.ink3, bg: LIGHT.bg },
  { label: 'primary on card', fg: LIGHT.primary, bg: LIGHT.card },
  { label: 'primary on primary-50', fg: LIGHT.primary, bg: LIGHT.primary50 },
  { label: 'white on primary', fg: LIGHT.white, bg: LIGHT.primary },
  { label: 'white on primary-600', fg: LIGHT.white, bg: LIGHT.primary600 },
  { label: 'white on danger', fg: LIGHT.white, bg: LIGHT.danger },
  { label: 'white on warn', fg: LIGHT.white, bg: LIGHT.warn },
  { label: 'white on success', fg: LIGHT.white, bg: LIGHT.success },
  { label: 'danger on danger-50', fg: LIGHT.danger, bg: LIGHT.danger50 },
  { label: 'warn on warn-50', fg: LIGHT.warn, bg: LIGHT.warn50 },
  { label: 'success on success-50', fg: LIGHT.success, bg: LIGHT.success50 },
  { label: 'caution on caution-50', fg: LIGHT.caution, bg: LIGHT.caution50 },
  { label: 'white on danger-solid', fg: LIGHT.white, bg: LIGHT.dangerSolid },
]

const DARK_PAIRS = [
  // 中性文字在三种深色表面（页面 / 卡片 / 浮层）
  { label: 'ink on dark bg', fg: DARK.ink, bg: DARK.bg },
  { label: 'ink on dark card', fg: DARK.ink, bg: DARK.card },
  { label: 'ink on dark pop', fg: DARK.ink, bg: DARK.pop },
  { label: 'ink-2 on dark bg', fg: DARK.ink2, bg: DARK.bg },
  { label: 'ink-2 on dark card', fg: DARK.ink2, bg: DARK.card },
  { label: 'ink-2 on dark pop', fg: DARK.ink2, bg: DARK.pop },
  { label: 'ink-3 on dark bg', fg: DARK.ink3, bg: DARK.bg },
  { label: 'ink-3 on dark card', fg: DARK.ink3, bg: DARK.card },
  { label: 'ink-3 on dark pop', fg: DARK.ink3, bg: DARK.pop },
  // 状态色 DEFAULT 在三种深色表面 + 自己的深色 50 浅底上
  { label: 'primary on dark bg', fg: DARK.primary, bg: DARK.bg },
  { label: 'primary on dark card', fg: DARK.primary, bg: DARK.card },
  { label: 'primary on dark pop', fg: DARK.primary, bg: DARK.pop },
  { label: 'primary on dark primary-50', fg: DARK.primary, bg: DARK.primary50 },
  { label: 'success on dark bg', fg: DARK.success, bg: DARK.bg },
  { label: 'success on dark card', fg: DARK.success, bg: DARK.card },
  { label: 'success on dark pop', fg: DARK.success, bg: DARK.pop },
  { label: 'success on dark success-50', fg: DARK.success, bg: DARK.success50 },
  { label: 'warn on dark bg', fg: DARK.warn, bg: DARK.bg },
  { label: 'warn on dark card', fg: DARK.warn, bg: DARK.card },
  { label: 'warn on dark pop', fg: DARK.warn, bg: DARK.pop },
  { label: 'warn on dark warn-50', fg: DARK.warn, bg: DARK.warn50 },
  { label: 'danger on dark bg', fg: DARK.danger, bg: DARK.bg },
  { label: 'danger on dark card', fg: DARK.danger, bg: DARK.card },
  { label: 'danger on dark pop', fg: DARK.danger, bg: DARK.pop },
  { label: 'danger on dark danger-50', fg: DARK.danger, bg: DARK.danger50 },
  { label: 'teal on dark bg', fg: DARK.teal, bg: DARK.bg },
  { label: 'teal on dark card', fg: DARK.teal, bg: DARK.card },
  { label: 'teal on dark pop', fg: DARK.teal, bg: DARK.pop },
  { label: 'teal on dark teal-50', fg: DARK.teal, bg: DARK.teal50 },
  { label: 'violet on dark bg', fg: DARK.violet, bg: DARK.bg },
  { label: 'violet on dark card', fg: DARK.violet, bg: DARK.card },
  { label: 'violet on dark pop', fg: DARK.violet, bg: DARK.pop },
  { label: 'violet on dark violet-50', fg: DARK.violet, bg: DARK.violet50 },
  { label: 'caution on dark caution-50', fg: DARK.caution, bg: DARK.caution50 },
  // 白字下方的实心填充：500 / 700 / danger-solid
  { label: 'white on primary-500', fg: DARK.white, bg: DARK.primary500 },
  { label: 'white on primary-600', fg: DARK.white, bg: DARK.primary600 },
  { label: 'white on warn-700', fg: DARK.white, bg: DARK.warn700 },
  { label: 'white on success-700', fg: DARK.white, bg: DARK.success700 },
  { label: 'white on danger-solid', fg: DARK.white, bg: DARK.dangerSolid },
]

const MIN_RATIO = 4.5

function parseHex(hex) {
  const match = /^#?([0-9a-f]{6})$/i.exec(hex)
  if (!match) throw new Error(`invalid hex color: ${hex}`)
  const value = Number.parseInt(match[1], 16)
  return [(value >> 16) & 0xff, (value >> 8) & 0xff, value & 0xff]
}

/** WCAG 2.1 relative luminance */
function luminance(hex) {
  const [r, g, b] = parseHex(hex).map((channel) => {
    const c = channel / 255
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrastRatio(fg, bg) {
  const l1 = luminance(fg)
  const l2 = luminance(bg)
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05)
}

let failed = 0
let checked = 0

function checkGroup(title, pairs) {
  console.log(`== ${title} ==`)
  for (const pair of pairs) {
    const ratio = contrastRatio(pair.fg, pair.bg)
    const ok = ratio >= MIN_RATIO
    if (!ok) failed += 1
    checked += 1
    const status = ok ? 'PASS' : 'FAIL'
    const left = pair.label.padEnd(28)
    const right = `${pair.fg} on ${pair.bg}`.padEnd(20)
    console.log(`${status}  ${left} ${right} ${ratio.toFixed(3)}:1`)
  }
  console.log('')
}

console.log(`WCAG contrast check — normal text needs ${MIN_RATIO}:1\n`)

checkGroup('LIGHT', LIGHT_PAIRS)
checkGroup('DARK', DARK_PAIRS)

console.log(
  `${failed === 0 ? 'All checks passed.' : `${failed} check(s) FAILED.`} ${checked} pairs checked.`,
)

process.exitCode = failed === 0 ? 0 : 1
