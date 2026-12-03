import http from './http'

/**
 * 财税体检 / 经营报表 / 申报提醒接口。
 *
 * 后端响应字段可能为 snake_case 且仍在演进，这里统一做宽容归一化，
 * 页面只依赖下方稳定的前端模型；缺失数值一律用 NaN 表示（展示层回退「—」），
 * 绝不静默变成 0。
 */

export type Severity = 'high' | 'medium' | 'low' | 'info'

export interface FindingAction {
  label: string
  route: string
  query: Record<string, string>
}

export interface HealthFinding {
  id: string
  title: string
  severity: Severity
  detail: string
  numbers: Record<string, unknown>
  policyIds: string[]
  /** 后端直接给出的 doc_id → 政策标题映射（用于政策 chip 展示，免二次请求） */
  policyTitles: Record<string, string>
  action: FindingAction | null
  /** 该发现扣了多少分（info 为 0） */
  deduction: number
}

export interface TaxEstimateRow {
  /** 展示用名称，已拼接期间（如「增值税及附加（本季度）」） */
  label: string
  amount: number
  /** 后端给出的期间说明（本季度 / 今年以来，估算） */
  periodLabel: string
}

/** 今年以来税费汇总（首页 KPI 使用） */
export interface TaxYearToDate {
  label: string
  vatAndSurcharges: number
  incomeTax: number
  total: number
}

export interface TaxEstimate {
  periodLabel: string
  rows: TaxEstimateRow[]
  total: number
  /** 合计行的期间说明（如「今年以来，估算」） */
  totalPeriodLabel: string
  notes: string[]
  yearToDate: TaxYearToDate | null
  raw: unknown
}

export interface DataCompleteness {
  months: number | null
  invoiceShare: number | null
  missingFields: string[]
  summary: string
}

export interface HealthReport {
  id: number | null
  status: string
  score: number | null
  grade: string
  findings: HealthFinding[]
  taxEstimate: TaxEstimate
  summary: string
  dataCompleteness: DataCompleteness
  createdAt: string
}

export interface MonthPoint {
  /** 后端返回的月份标识，如 "2026-05" */
  month: string
  income: number
  expense: number
  profit: number
}

export interface CategorySlice {
  category: string
  amount: number
}

export interface TaxBurdenPoint {
  period: string
  /** 百分数数值，如 1.2 表示 1.2% */
  rate: number
  /** 该季度增值税及附加 */
  vatAndSurcharges: number
  /** 该季度分摊的企业所得税（估算） */
  estimatedIncomeTax: number
}

export interface MonthlyReport {
  months: MonthPoint[]
  latestMonthCategories: CategorySlice[]
  rangeCategories: CategorySlice[]
  /** ALGO-4：支出按准则科目汇总（与分类共用 CategorySlice 形状，category 字段存科目名） */
  latestMonthSubjects: CategorySlice[]
  rangeSubjects: CategorySlice[]
  taxBurden: TaxBurdenPoint[]
  /** 税负率口径说明（含增值税及附加、企业所得税（估算）） */
  taxBurdenNote: string
  totals: { income: number; expense: number; profit: number }
}

export type BreakdownDirection = 'income' | 'expense'
export type BreakdownDimension = 'category' | 'counterparty' | 'subject' | 'expense_detail'
export type BreakdownLevel = '1' | '2' | 'leaf'

export interface BreakdownItem {
  name: string
  /** 口径金额：收入为不含税金额，支出为所得税成本口径 */
  amount: number
  /** 价税合计 */
  total: number
  /** amount ÷ 范围内 amount 合计，4 位小数 */
  share: number
  /** 行内账目笔数 */
  count: number
  /** D25/D28：行内发票张数（等于 count 时前端称「张」，否则「笔」） */
  invoice_count: number
}

export interface BreakdownOthers {
  amount: number
  count: number
}

export interface BreakdownReport {
  direction: BreakdownDirection
  dimension: BreakdownDimension
  start: string
  end: string
  basis: string
  total: number
  count: number
  items: BreakdownItem[]
  others: BreakdownOthers
}

export interface BreakdownParams {
  direction: BreakdownDirection
  dimension: BreakdownDimension
  start?: string
  end?: string
  limit?: number
  /** D31：报销明细维度层级，默认 2 */
  level?: BreakdownLevel
}

export interface FilingReminder {
  taxName: string
  periodLabel: string
  dueDate: string | null
  daysLeft: number | null
}

const SEVERITY_ORDER: Record<Severity, number> = { high: 0, medium: 1, low: 2, info: 3 }
const SEVERITY_LABELS: Record<Severity, string> = {
  high: '高风险',
  medium: '中风险',
  low: '低风险',
  info: '提示',
}

export function severityRank(severity: Severity): number {
  return SEVERITY_ORDER[severity] ?? 3
}

export function severityLabel(severity: Severity): string {
  return SEVERITY_LABELS[severity] ?? '提示'
}

// ---------------------------------------------------------------------------
// 归一化工具
// ---------------------------------------------------------------------------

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

/** 数字解析：缺失/空串/仅符号 → NaN（不要静默变 0） */
function toNumber(value: unknown): number {
  if (typeof value === 'number') return Number.isFinite(value) ? value : Number.NaN
  if (typeof value === 'boolean' || value === null || value === undefined) return Number.NaN
  const nested = asRecord(value)
  if (Object.keys(nested).length > 0) {
    return toNumber(nested.amount ?? nested.value ?? nested.total ?? nested.tax)
  }
  const cleaned = asString(value).replace(/[^0-9.-]/g, '')
  if (!cleaned || cleaned === '-' || cleaned === '.' || cleaned === '-.' || cleaned === '.-') {
    return Number.NaN
  }
  const numeric = Number(cleaned)
  return Number.isFinite(numeric) ? numeric : Number.NaN
}

function toStringArray(value: unknown): string[] {
  if (Array.isArray(value)) {
    const result: string[] = []
    for (const item of value) {
      const text = typeof item === 'string' ? item.trim() : asString(asRecord(item).id ?? asRecord(item).doc_id ?? asRecord(item).title)
      if (text) result.push(text)
    }
    return result
  }
  const text = asString(value)
  return text ? [text] : []
}

function normalizeSeverity(value: unknown): Severity {
  const text = asString(value).toLowerCase()
  if (text === 'high' || text === '高' || text === '高风险') return 'high'
  if (text === 'medium' || text === '中' || text === '中风险') return 'medium'
  if (text === 'low' || text === '低' || text === '低风险') return 'low'
  return 'info'
}

function normalizeFinding(value: unknown): HealthFinding {
  const raw = asRecord(value)
  const actionRaw = asRecord(raw.action)
  const queryRaw = asRecord(actionRaw.query)
  const query: Record<string, string> = {}
  for (const key of Object.keys(queryRaw)) {
    query[key] = asString(queryRaw[key])
  }
  const route = asString(actionRaw.route)
  const deduction = toNumber(raw.deduction ?? raw.score_deduction ?? raw.points)
  return {
    id: asString(raw.id ?? raw.check_id ?? raw.code ?? raw.check),
    title: asString(raw.title ?? raw.name ?? raw.check_title),
    severity: normalizeSeverity(raw.severity ?? raw.level),
    detail: asString(raw.detail ?? raw.message ?? raw.description ?? raw.summary),
    numbers: asRecord(raw.numbers ?? raw.data ?? raw.values),
    policyIds: toStringArray(raw.policy_ids ?? raw.policyIds ?? raw.policies),
    policyTitles: (() => {
      const titleRaw = asRecord(raw.policy_titles ?? raw.policyTitles)
      const titles: Record<string, string> = {}
      for (const key of Object.keys(titleRaw)) titles[key] = asString(titleRaw[key])
      return titles
    })(),
    action: route
      ? { label: asString(actionRaw.label) || '去处理', route, query }
      : null,
    deduction: Number.isFinite(deduction) ? deduction : 0,
  }
}

function normalizeTaxEstimate(value: unknown): TaxEstimate {
  const raw = asRecord(value)
  const notes = toStringArray(raw.notes ?? raw.note ?? raw.remark)
  const rows: TaxEstimateRow[] = []
  const labelMap: Record<string, string> = {
    vat: '增值税',
    vat_tax: '增值税',
    surcharge: '附加税费',
    surcharges: '附加税费',
    surtax: '附加税费',
    income_tax: '企业所得税',
    corporate_income_tax: '企业所得税',
    stamp_tax: '印花税',
    payroll_tax: '个人所得税',
  }
  const pushRow = (label: string, amount: number, periodLabel: string): void => {
    if (!label || !Number.isFinite(amount)) return
    if (rows.some((row) => row.label === label)) return
    rows.push({ label, amount, periodLabel })
  }
  /** 读取形如 {"name":"增值税及附加","amount":0,"period_label":"本季度"} 的金额对象 */
  const objectInfo = (
    key: string,
  ): { name: string; amount: number; periodLabel: string } | null => {
    const rawValue = raw[key]
    if (rawValue === null || rawValue === undefined) return null
    const amount = toNumber(rawValue)
    if (!Number.isFinite(amount)) return null
    const record = asRecord(rawValue)
    return {
      name: asString(record.name) || labelMap[key] || key,
      amount,
      periodLabel: asString(record.period_label ?? record.periodLabel),
    }
  }
  const normalizePeriodLabel = (period: string): string => {
    const text = period.trim()
    if (!text) return ''
    // 后端 period_label 形如「今年以来（估算）」→ 展示为「今年以来，估算」
    return text.replace(/（估算）/g, '，估算').replace(/\(估算\)/g, '，估算')
  }
  const withPeriod = (name: string, period: string): string => {
    if (!name) return period
    const normalized = normalizePeriodLabel(period)
    if (!normalized || name.indexOf('（') !== -1 || name.indexOf('(') !== -1) return name
    return name + '（' + normalized + '）'
  }

  // 优先使用「增值税及附加」合并行；旧后端没有合并行时退回增值税 + 附加税两行
  const vatTotal = objectInfo('vat_total')
  if (vatTotal) {
    pushRow(withPeriod(vatTotal.name, vatTotal.periodLabel), vatTotal.amount, vatTotal.periodLabel)
  } else {
    const vat = objectInfo('vat') ?? objectInfo('vat_tax')
    const surcharges = objectInfo('surcharges') ?? objectInfo('surcharge') ?? objectInfo('surtax')
    if (vat) pushRow(withPeriod(vat.name, vat.periodLabel), vat.amount, vat.periodLabel)
    if (surcharges) {
      pushRow(
        withPeriod(surcharges.name, surcharges.periodLabel),
        surcharges.amount,
        surcharges.periodLabel,
      )
    }
  }
  const incomeTax =
    objectInfo('income_tax') ??
    objectInfo('corporate_income_tax') ??
    objectInfo('payroll_tax')
  if (incomeTax) {
    pushRow(
      withPeriod(incomeTax.name, incomeTax.periodLabel),
      incomeTax.amount,
      incomeTax.periodLabel,
    )
  }

  // 兼容 items/rows 结构
  const items = raw.items ?? raw.rows ?? raw.details
  if (Array.isArray(items)) {
    for (const item of items) {
      const record = asRecord(item)
      const label = asString(record.label ?? record.name ?? record.tax ?? record.tax_name)
      const period = asString(record.period_label ?? record.periodLabel)
      pushRow(
        withPeriod(label || '税费', period),
        toNumber(record.amount ?? record.value ?? record.total),
        period,
      )
    }
  }

  // 其它未识别的数字字段（如印花税）
  const handled = new Set([
    'total', 'total_tax', 'total_amount', 'vat_total', 'vat', 'vat_tax',
    'surcharge', 'surcharges', 'surtax', 'income_tax', 'corporate_income_tax',
    'payroll_tax', 'period', 'period_label', 'month', 'notes', 'note', 'remark',
    'currency', 'unit', 'items', 'rows', 'details', 'is_estimate', 'label',
    'policy_ids', 'year_to_date',
  ])
  for (const key of Object.keys(raw)) {
    if (handled.has(key)) continue
    const amount = toNumber(raw[key])
    if (!Number.isFinite(amount)) continue
    const record = asRecord(raw[key])
    const period = asString(record.period_label ?? record.periodLabel)
    pushRow(withPeriod(asString(record.name) || labelMap[key] || key, period), amount, period)
  }

  // 今年以来汇总：首页 KPI 与「合计（今年以来，估算）」使用
  const ytdRaw = asRecord(raw.year_to_date ?? raw.yearToDate)
  const yearToDate: TaxYearToDate | null =
    Object.keys(ytdRaw).length > 0
      ? {
          label: asString(ytdRaw.label) || '今年以来，估算',
          vatAndSurcharges: toNumber(ytdRaw.vat_and_surcharges ?? ytdRaw.vatAndSurcharges),
          incomeTax: toNumber(ytdRaw.income_tax ?? ytdRaw.incomeTax),
          total: toNumber(ytdRaw.total),
        }
      : null

  let total = Number.NaN
  let totalPeriodLabel = ''
  if (yearToDate && Number.isFinite(yearToDate.total)) {
    total = yearToDate.total
    totalPeriodLabel = normalizePeriodLabel(yearToDate.label)
  }
  if (!Number.isFinite(total)) {
    const totalInfo =
      objectInfo('total') ?? objectInfo('total_tax') ?? objectInfo('total_amount')
    if (totalInfo) {
      total = totalInfo.amount
      totalPeriodLabel = totalInfo.periodLabel
    }
  }
  if (!Number.isFinite(total)) {
    total = rows.reduce((sum, row) => sum + row.amount, 0)
  }

  return {
    periodLabel: asString(raw.period_label ?? raw.period ?? raw.month ?? raw.label),
    rows,
    total,
    totalPeriodLabel,
    notes,
    yearToDate,
    raw: value,
  }
}

function normalizeCompleteness(value: unknown): DataCompleteness {
  const raw = asRecord(value)
  const months = toNumber(raw.months ?? raw.months_with_data ?? raw.ledger_months)
  const share = toNumber(raw.invoice_share ?? raw.invoice_ratio ?? raw.invoice_entries_share)
  let invoiceShare = Number.isFinite(share) ? share : null
  if (invoiceShare !== null && invoiceShare <= 1) invoiceShare = invoiceShare * 100
  return {
    months: Number.isFinite(months) ? months : null,
    invoiceShare,
    missingFields: toStringArray(raw.missing_fields ?? raw.missing_profile_fields ?? raw.missing),
    summary: asString(raw.summary ?? raw.text ?? raw.label),
  }
}

function normalizeReport(value: unknown): HealthReport {
  const raw = asRecord(asRecord(value).report ?? value)
  const score = toNumber(raw.score)
  const id = toNumber(raw.id)
  return {
    id: Number.isFinite(id) ? id : null,
    status: asString(raw.status) || (Number.isFinite(score) ? 'ok' : 'insufficient_data'),
    score: Number.isFinite(score) ? score : null,
    grade: asString(raw.grade),
    findings: Array.isArray(raw.findings)
      ? raw.findings.map(normalizeFinding).sort((a, b) => severityRank(a.severity) - severityRank(b.severity))
      : [],
    taxEstimate: normalizeTaxEstimate(raw.tax_estimate ?? raw.taxEstimate),
    summary: asString(raw.summary ?? raw.ai_reading ?? raw.reading),
    dataCompleteness: normalizeCompleteness(
      raw.data_completeness ?? raw.dataCompleteness ?? raw.completeness,
    ),
    createdAt: asString(raw.created_at ?? raw.createdAt),
  }
}

function normalizeMonthPoint(value: unknown): MonthPoint {
  const raw = asRecord(value)
  return {
    month: asString(raw.month ?? raw.period ?? raw.label ?? raw.name),
    income: toNumber(raw.income ?? raw.income_amount),
    expense: toNumber(raw.expense ?? raw.expense_amount),
    profit: toNumber(raw.profit ?? raw.profit_amount),
  }
}

function normalizeCategories(value: unknown): CategorySlice[] {
  if (Array.isArray(value)) {
    return value
      .map((item) => {
        const record = asRecord(item)
        return {
          category: asString(record.category ?? record.name ?? record.category_name ?? record.label),
          amount: toNumber(record.amount ?? record.value ?? record.total),
        }
      })
      .filter((item) => item.category && Number.isFinite(item.amount))
  }
  const record = asRecord(value)
  return Object.keys(record)
    .map((key) => ({ category: key, amount: toNumber(record[key]) }))
    .filter((item) => Number.isFinite(item.amount))
}

function normalizeMonthly(value: unknown): MonthlyReport {
  const raw = asRecord(asRecord(value).report ?? value)
  const monthsRaw = raw.months ?? raw.monthly ?? raw.series
  const months = Array.isArray(monthsRaw)
    ? monthsRaw.map(normalizeMonthPoint).filter((point) => !!point.month)
    : []
  const categoriesRaw = raw.expense_by_category ?? raw.expense_categories ?? raw.categories ?? {}
  const categoryRecord = asRecord(categoriesRaw)
  const latestRaw = categoryRecord.latest_month ?? categoryRecord.latest ?? categoryRecord.current_month
  const rangeRaw = categoryRecord.range ?? categoryRecord.three_months ?? categoryRecord.months ?? categoriesRaw
  const latestMonthCategories = normalizeCategories(latestRaw)
  const rangeCategories = normalizeCategories(rangeRaw)
  const subjectsRaw = raw.expense_by_subject ?? raw.expense_subjects ?? {}
  const subjectRecord = asRecord(subjectsRaw)
  const latestSubjectRaw =
    subjectRecord.latest_month ?? subjectRecord.latest ?? subjectRecord.current_month
  const rangeSubjectRaw =
    subjectRecord.range ?? subjectRecord.three_months ?? subjectRecord.months ?? subjectsRaw
  const latestMonthSubjects = normalizeCategories(latestSubjectRaw)
  const rangeSubjects = normalizeCategories(rangeSubjectRaw)
  const burdenRaw = raw.tax_burden ?? raw.tax_burden_trend ?? raw.tax_burden_series ?? []
  const taxBurden: TaxBurdenPoint[] = Array.isArray(burdenRaw)
    ? burdenRaw
        .map((item) => {
          const record = asRecord(item)
          let rate = toNumber(
            record.rate ??
              record.burden_rate ??
              record.tax_burden_rate ??
              record.value ??
              record.ratio,
          )
          if (Number.isFinite(rate) && rate <= 1) rate = rate * 100
          return {
            period: asString(record.period ?? record.quarter ?? record.month ?? record.label),
            rate,
            vatAndSurcharges: toNumber(
              record.vat_and_surcharges ?? record.vatAndSurcharges ?? record.vat,
            ),
            estimatedIncomeTax: toNumber(
              record.estimated_income_tax ??
                record.estimatedIncomeTax ??
                record.income_tax,
            ),
          }
        })
        .filter((point) => Number.isFinite(point.rate))
    : []
  const totalsRaw = asRecord(raw.totals ?? raw.summary)
  const totals = {
    income: toNumber(totalsRaw.income ?? totalsRaw.total_income),
    expense: toNumber(totalsRaw.expense ?? totalsRaw.total_expense),
    profit: toNumber(totalsRaw.profit ?? totalsRaw.total_profit),
  }
  return {
    months,
    latestMonthCategories,
    rangeCategories,
    latestMonthSubjects,
    rangeSubjects,
    taxBurden,
    taxBurdenNote: asString(raw.tax_burden_note ?? raw.taxBurdenNote),
    totals,
  }
}

function normalizeFiling(value: unknown): FilingReminder {
  const raw = asRecord(value)
  const dueDate = asString(raw.due_date ?? raw.dueDate)
  const daysLeft = toNumber(raw.days_left ?? raw.daysLeft)
  return {
    taxName: asString(raw.tax_name ?? raw.taxName ?? raw.name ?? raw.tax),
    periodLabel: asString(raw.period_label ?? raw.periodLabel ?? raw.period),
    dueDate: dueDate || null,
    daysLeft: Number.isFinite(daysLeft) ? daysLeft : null,
  }
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------

/** POST /api/health-check/run：跑完 13 项检查 + 税额估算 + AI 解读并存储 */
export async function runHealthCheck(): Promise<HealthReport> {
  const { data } = await http.post<unknown>('/health-check/run', {}, { timeout: 60000 })
  return normalizeReport(data)
}

/** GET /api/health-check/latest；从未体检时后端返回 404，调用方需要捕获 */
export async function getLatestHealthReport(): Promise<HealthReport> {
  const { data } = await http.get<unknown>('/health-check/latest')
  return normalizeReport(data)
}

/** GET /api/health-check/history?limit=12 */
export async function getHealthCheckHistory(limit = 12): Promise<HealthReport[]> {
  const { data } = await http.get<unknown>('/health-check/history', { params: { limit } })
  const raw = asRecord(data)
  const list = Array.isArray(data) ? data : raw.items ?? raw.reports ?? raw.history ?? []
  return Array.isArray(list) ? list.map(normalizeReport) : []
}

function normalizeBreakdownItem(value: unknown): BreakdownItem {
  const raw = asRecord(value)
  return {
    name: asString(raw.name ?? raw.category ?? raw.counterparty ?? raw.label) || '未命名',
    amount: toNumber(raw.amount ?? raw.value),
    total: toNumber(raw.total ?? raw.amount_with_tax ?? raw.value_with_tax),
    share: toNumber(raw.share ?? raw.ratio),
    count: toNumber(raw.count ?? raw.entries),
    invoice_count: toNumber(raw.invoice_count ?? raw.invoiceCount),
  }
}

function normalizeBreakdown(value: unknown): BreakdownReport {
  const raw = asRecord(value)
  const directionText = asString(raw.direction).toLowerCase()
  const dimensionText = asString(raw.dimension).toLowerCase()
  const othersRaw = asRecord(raw.others)
  const items = Array.isArray(raw.items)
    ? raw.items.map(normalizeBreakdownItem).filter((item) => Number.isFinite(item.amount))
    : []
  return {
    direction: directionText === 'income' ? 'income' : 'expense',
    dimension:
      dimensionText === 'counterparty'
        ? 'counterparty'
        : dimensionText === 'subject'
          ? 'subject'
          : dimensionText === 'expense_detail'
            ? 'expense_detail'
            : 'category',
    start: asString(raw.start),
    end: asString(raw.end),
    basis: asString(raw.basis),
    total: toNumber(raw.total),
    count: toNumber(raw.count),
    items,
    others: {
      amount: toNumber(othersRaw.amount ?? 0),
      count: toNumber(othersRaw.count ?? 0),
    },
  }
}

/** GET /api/report/breakdown：分类/对方单位收支统计（收入为不含税口径，支出为所得税成本口径） */
export async function getBreakdownReport(params: BreakdownParams): Promise<BreakdownReport> {
  const query: Record<string, string | number> = {
    direction: params.direction,
    dimension: params.dimension,
  }
  if (params.start) query.start = params.start
  if (params.end) query.end = params.end
  if (params.limit !== undefined) query.limit = params.limit
  if (params.dimension === 'expense_detail') query.level = params.level ?? '2'
  const { data } = await http.get<unknown>('/report/breakdown', { params: query })
  return normalizeBreakdown(data)
}

/** GET /api/report/monthly?months=6 */
export async function getMonthlyReport(months = 6): Promise<MonthlyReport> {
  const { data } = await http.get<unknown>('/report/monthly', { params: { months } })
  return normalizeMonthly(data)
}

/** GET /api/filing/upcoming：近期申报提醒（用于首页） */
export async function getUpcomingFilings(): Promise<FilingReminder[]> {
  const { data } = await http.get<unknown>('/filing/upcoming')
  const raw = asRecord(data)
  const list = Array.isArray(data)
    ? data
    : raw.items ?? raw.filings ?? raw.deadlines ?? raw.upcoming ?? []
  return Array.isArray(list) ? list.map(normalizeFiling).filter((item) => !!item.taxName) : []
}
