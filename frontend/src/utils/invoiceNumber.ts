/**
 * 发票号码位数规则（D25/D28，纯函数，无 Vue 依赖，便于单测/脚本核对）。
 *
 * 必须与后端 backend/app/services/invoice_recognize.py 的 invoice_number_reason 一致：
 * - 只认 ASCII 数字 [0-9]（全角数字算非数字字符，前后端不会一个说「20 位」一个说「0 位」）；
 * - 20 位数字：数电票标准号码，任何类型都接受（含「电子发票（普通发票）」这类
 *   没有「数电」字样的数电票标签）；
 * - 8 位数字：旧版普通/专用/增值税发票接受；
 * - 其他位数按类型给期望值：数电/未知类型优先 20 位，旧版类型期望 8 位；
 * - 含非数字字符单独提示。
 */

export type InvoiceNumberTone = 'ok' | 'warn'

export interface InvoiceNumberBadge {
  text: string
  tone: InvoiceNumberTone
}

export interface InvoiceNumberRule {
  /** 号码是否按当前类型可接受（后端不会标「请核对」） */
  accepted: boolean
  /** ASCII 数字个数 */
  digits: number
  /** 是否含非 ASCII 数字字符（含全角数字） */
  hasNonDigits: boolean
  /** 该类型下期望的位数（20 或 8） */
  expected: 8 | 20
  /** 是否旧版普通/专用/增值税发票 */
  oldStyle: boolean
}

export function classifyInvoiceNumber(
  value: string,
  invoiceType: string,
): InvoiceNumberRule {
  const text = value ?? ''
  const type = invoiceType ?? ''
  const digital = type.indexOf('数电') !== -1 || type.indexOf('全电') !== -1
  const oldStyle = !digital && /普通|专用|增值税/.test(type)
  let digits = 0
  let hasNonDigits = false
  for (const char of Array.from(text)) {
    if (char >= '0' && char <= '9') digits += 1
    else hasNonDigits = true
  }
  const length = Array.from(text).length
  const accepted =
    !hasNonDigits && (length === 20 || (oldStyle && length === 8))
  return {
    accepted,
    digits,
    hasNonDigits,
    expected: oldStyle ? 8 : 20,
    oldStyle,
  }
}

/** 实时位数徽标文案；号码为空时返回 null（不显示）。 */
export function invoiceNumberBadge(
  value: string,
  invoiceType: string,
): InvoiceNumberBadge | null {
  const text = (value ?? '').trim()
  if (!text) return null
  const rule = classifyInvoiceNumber(text, invoiceType)
  const length = Array.from(text).length
  if (rule.accepted) {
    return length === 8
      ? { text: '8 位 · 普通/专用发票号码', tone: 'ok' }
      : { text: '20 位 ✓', tone: 'ok' }
  }
  let textOut: string
  if (rule.hasNonDigits) {
    textOut = rule.digits + ' 位 · 含非数字字符'
  } else if (rule.oldStyle) {
    textOut = length + ' 位 · 普通/专用发票号码应为 8 位'
  } else {
    textOut = length + ' 位 · 数电发票号码应为 20 位'
  }
  return { text: textOut, tone: 'warn' }
}
