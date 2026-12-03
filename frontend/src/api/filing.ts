import http from './http'

/** 申报日历条目（后端 /api/filing/calendar 与 /api/filing/upcoming 同构） */
export interface FilingCalendarItem {
  /** 稳定标识，如 vat:2026Q3 / eit_prepay:2026Q3 / iit_withhold:2026-09 */
  key: string
  taxName: string
  /** 所属期，如「2026年第3季度」 */
  periodLabel: string
  dueDate: string | null
  /** 距截止日天数：负数表示已过期 */
  daysLeft: number | null
  kind: 'monthly' | 'quarterly' | 'annual' | string
  /** 政策原文 doc_id（如 filing-calendar-2026），用于打开 PolicyDrawer */
  policyId: string
  /** 估算文案，如「估算 ¥3,180.00（含附加）」「该季度免征」「按实际工资申报」 */
  estimate: string
  filed: boolean
  filedAt: string | null
  /** 是否已逾期（截止日已过且未申报，且截止日在公司入驻 app 之后；旧后端用 days_left<0 推断） */
  overdue: boolean
  /** 该期是否在本应用记录范围内：false = 截止日早于公司入驻 app 的日期（未申报也不算逾期） */
  recorded: boolean
}

export interface FilingCalendar {
  items: FilingCalendarItem[]
  /** 当月说明，如「2027 年申报期限待税务总局公布」 */
  monthNote: string
}

type Raw = Record<string, unknown>

function asRecord(value: unknown): Raw {
  return value && typeof value === 'object' ? (value as Raw) : {}
}

function asString(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : ''
  return ''
}

function toNumber(value: unknown): number {
  if (typeof value === 'number') return value
  if (typeof value === 'string' && value.trim() !== '') return Number(value)
  return Number.NaN
}

function asBoolean(value: unknown): boolean {
  return value === true || value === 1 || value === 'true' || value === '1'
}

function formatEstimateAmount(value: number): string {
  if (!Number.isFinite(value)) return ''
  return (
    '估算 ¥' +
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

function normalizeEstimate(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (typeof value === 'number') return formatEstimateAmount(value)
  if (value && typeof value === 'object') {
    const record = asRecord(value)
    const text = asString(
      record.text ?? record.label ?? record.estimate ?? record.note ?? record.summary,
    )
    if (text) return text
    const amount = toNumber(record.amount ?? record.total ?? record.value)
    return formatEstimateAmount(amount)
  }
  return ''
}

function normalizeItem(value: unknown): FilingCalendarItem | null {
  const raw = asRecord(value)
  const key = asString(raw.key ?? raw.filing_key ?? raw.id)
  if (!key) return null
  const dueDate = asString(raw.due_date ?? raw.dueDate)
  const daysLeft = toNumber(raw.days_left ?? raw.daysLeft)
  const filedAt = asString(raw.filed_at ?? raw.filedAt)
  const filed = asBoolean(raw.filed)
  // 旧后端没有 recorded 字段时默认 true，避免把正常账期误判为「未在本应用记录」
  const recorded =
    raw.recorded === undefined || raw.recorded === null ? true : asBoolean(raw.recorded)
  return {
    key,
    taxName: asString(raw.tax_name ?? raw.taxName ?? raw.name ?? raw.tax) || '申报事项',
    periodLabel: asString(raw.period_label ?? raw.periodLabel ?? raw.period),
    dueDate: dueDate || null,
    daysLeft: Number.isFinite(daysLeft) ? daysLeft : null,
    kind: asString(raw.kind) || 'monthly',
    policyId: asString(raw.policy_id ?? raw.policyId),
    estimate: normalizeEstimate(raw.estimate),
    filed,
    filedAt: filedAt || null,
    recorded,
    // 已申报 / 入驻前（recorded=false）的过期项都不算逾期；后端提供 overdue 时优先，旧后端用 days_left<0 兜底
    overdue:
      !filed &&
      recorded &&
      (asBoolean(raw.overdue) || (Number.isFinite(daysLeft) && daysLeft < 0)),
  }
}

function extractItems(data: unknown): Raw[] {
  if (Array.isArray(data)) return data.map(asRecord)
  const raw = asRecord(data)
  const list = raw.items ?? raw.filings ?? raw.deadlines ?? raw.upcoming ?? raw.list
  return Array.isArray(list) ? list.map(asRecord) : []
}

/** GET /api/filing/calendar?year&month：某月全部申报节点（含已申报） */
export async function getFilingCalendar(year: number, month: number): Promise<FilingCalendar> {
  const { data } = await http.get<unknown>('/filing/calendar', { params: { year, month } })
  const raw = asRecord(data)
  return {
    items: extractItems(data)
      .map(normalizeItem)
      .filter((item): item is FilingCalendarItem => item !== null),
    monthNote: asString(raw.month_note ?? raw.monthNote ?? raw.note),
  }
}

/** GET /api/filing/upcoming?days=N：未来 N 天内未申报的事项（首页 / 顶栏铃铛） */
export async function getUpcomingFilings(days = 30): Promise<FilingCalendarItem[]> {
  const { data } = await http.get<unknown>('/filing/upcoming', { params: { days } })
  return extractItems(data)
    .map(normalizeItem)
    .filter((item): item is FilingCalendarItem => item !== null && !item.filed)
}

/** POST /api/filing/{key}/filed：标记已申报 */
export async function markFilingFiled(key: string): Promise<void> {
  await http.post('/filing/' + encodeURIComponent(key) + '/filed', {})
}

/** DELETE /api/filing/{key}/filed：撤销「已申报」 */
export async function unmarkFilingFiled(key: string): Promise<void> {
  await http.delete('/filing/' + encodeURIComponent(key) + '/filed')
}

/** GET /api/filing/ics?months=N：下载手机日历 .ics 文件流 */
export async function getFilingIcs(months = 3): Promise<Blob> {
  const response = await http.get<Blob>('/filing/ics', {
    params: { months },
    responseType: 'blob',
  })
  return response.data
}
