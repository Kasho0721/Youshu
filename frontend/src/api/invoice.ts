import http from './http'

/**
 * 发票识别 / 台账接口封装。
 *
 * 后端字段可能带 snake_case，且响应结构在 D6 迭代中可能微调，
 * 这里统一做一层宽容归一化（normalize*），页面只使用下方稳定的前端模型。
 */

export type EntryDirection = 'income' | 'expense'
export type Direction = EntryDirection | 'unknown'
export type DirectionFilter = 'all' | EntryDirection
export type CheckStatus = 'ok' | 'check'
/** D32：后台 AI 补全状态；旧后端/手动记账缺省为 done */
export type AiStatus = 'pending' | 'running' | 'done' | 'failed'
/** D32：来自发票二维码的字段名 */
export type QrField = 'invoice_number' | 'date' | 'total' | 'amount'

/** 单个字段的校验状态：ok = 通过，check = 请核对 */
export interface FieldState {
  status: CheckStatus
  reason: string
  /** D25/D28：名称↔税号双向匹配给出的建议值（可选；旧后端没有该字段） */
  suggestion?: string
}

export interface InvoiceItem {
  name: string
  amount: string
  taxRate: string
  taxAmount: string
}

/** 识别结果的可编辑表单（全部用字符串保存，便于 v-model 与用户修改） */
export interface InvoiceForm {
  invoiceNumber: string
  invoiceType: string
  date: string
  sellerName: string
  sellerTaxId: string
  buyerName: string
  buyerTaxId: string
  amount: string
  /** 税率显示为百分数文本，如 "1%" */
  taxRate: string
  taxAmount: string
  total: string
  totalInWords: string
  category: string
  /** D31：报销明细叶子完整路径；空串表示未填写（仅支出，服务端按明细映射 category） */
  expenseDetail: string
  note: string
  items: InvoiceItem[]
}

/** 风险提示：docId 用于打开政策原文抽屉 */
export interface RiskTip {
  docId: string
  policyTitle: string
  content: string
}

/** 重复入账提示（识别阶段或确认 409 时） */
export interface DuplicateInfo {
  invoiceNumber: string
  message: string
  date: string
  total: string
}

/** POST /api/invoices/recognize 归一化后的结果 */
export interface RecognizedInvoice {
  fileId: string
  previewUrl: string
  form: InvoiceForm
  fieldStatus: Record<string, FieldState>
  direction: Direction
  warnings: string[]
  riskTips: RiskTip[]
  duplicate: DuplicateInfo | null
  raw: unknown
}

export interface LedgerEntry {
  id: number
  direction: EntryDirection
  date: string
  counterpartyName: string
  counterpartyTaxId: string
  itemSummary: string
  amount: number
  taxRate: number
  taxAmount: number
  total: number
  category: string
  /** D31：报销明细完整路径（末级）；空串表示未填写 */
  expenseDetail: string
  /** ALGO-4：准则科目与主营/其他业务标注 */
  subject: string
  businessTag: string
  invoiceNumber: string
  fileId: string
  /** D14：原始发票文件名与类型（后端 ledger 返回 file_name / file_type；旧数据可能为空） */
  fileName: string
  fileType: string
  note: string
  source: 'invoice' | 'manual'
  /** D8：确认入账时仍有「请核对」字段 → true；台账列表显示橙色「待核对」 */
  needsReview: boolean
  /** D8：待核对字段与原因简述 */
  reviewNotes: string
  /** D32：后台 AI 补全状态；旧后端缺省为 done */
  aiStatus: AiStatus
  /** D32：来自发票二维码、可信且不被 AI 覆盖的字段 */
  qrFields: QrField[]
  /** 报销人（支出）；未指定为 null */
  claimantId: number | null
  claimantName: string
  claimantNo: string
  createdAt: string
}

export interface LedgerTotals {
  income: number
  expense: number
  balance: number
  /** D25/D28：当前过滤条件下的账目笔数与发票张数 */
  count: number
  invoice_count: number
}

export interface LedgerList {
  entries: LedgerEntry[]
  totals: LedgerTotals
}

/** POST/PUT /api/ledger 的请求体（发票确认与手动记账共用） */
export interface LedgerEntryPayload {
  direction: EntryDirection
  date: string
  counterparty_name: string
  counterparty_tax_id: string
  item_summary: string
  amount: number
  tax_rate: number
  tax_amount: number
  total: number
  category: string
  /** D31：报销明细叶子完整路径；给了明细后服务端按映射设置 category */
  expense_detail?: string
  invoice_number: string
  file_id: string | null
  note: string
  source: 'invoice' | 'manual'
  override_duplicate?: boolean
  /** D8：仍有「请核对」字段时置 true（体检检查 9 依赖它） */
  needs_review?: boolean
  /** D8：待核对字段与原因简述，如「税额：…；价税合计：…」 */
  review_notes?: string
  /** 报销人 id（只对支出生效） */
  claimant_id?: number | null
}

export interface CategoryGroup {
  subject: string
  businessTag: string
  description: string
  categories: string[]
}

export interface CategorySuggestion {
  category: string
  subject: string
  businessTag: string
  reason: string
}

export interface CategorySuggestPayload {
  direction: EntryDirection
  item_summary: string
  counterparty_name?: string
  amount?: number
  tax_rate?: number
  items?: string[]
}

/**
 * D27：兜底收入分类（3 个准则科目分组）。
 * 正常情况收入列表按企业行业来自 GET /api/ledger/categories 的 income / income_groups；
 * 只有接口不可用（或还没建企业）时才用这份兜底，保证下拉仍可录入。
 */
export const FALLBACK_INCOME_CATEGORY_GROUPS: readonly CategoryGroup[] = [
  {
    subject: '主营业务收入',
    businessTag: '主营',
    description: '销售商品、提供主营服务等日常主营业务收到的钱',
    categories: ['主营业务收入'],
  },
  {
    subject: '其他业务收入',
    businessTag: '其他业务',
    description: '出租房屋、设备等兼营业务收到的钱',
    categories: ['其他业务收入'],
  },
  {
    subject: '营业外收入',
    businessTag: '营业外',
    description: '与日常经营没有直接关系的收入，如补贴、资产处置收益',
    categories: ['其他收入'],
  },
] as const

export const EXPENSE_CATEGORY_GROUPS: readonly CategoryGroup[] = [
  {
    subject: '主营业务成本',
    businessTag: '主营',
    description: '卖主营产品或服务时直接发生的成本',
    categories: ['采购成本', '生产人工', '外包成本', '直接运输/仓储'],
  },
  {
    subject: '其他业务成本',
    businessTag: '其他业务',
    description: '做兼营业务时直接发生的成本',
    categories: ['出租资产折旧', '出租资产维护', '其他业务材料'],
  },
  {
    subject: '税金及附加',
    businessTag: '主营',
    description: '城建税、教育费附加、印花税、房产税等小税种',
    categories: ['城建税及附加', '印花税', '房产税', '土地使用税', '车船税', '其他税费'],
  },
  {
    subject: '销售费用',
    businessTag: '主营',
    description: '为了把东西卖出去花的钱',
    categories: ['广告宣传', '业务招待', '餐饮', '销售人员薪酬', '运输费', '销售佣金', '其他销售费用'],
  },
  {
    subject: '管理费用',
    businessTag: '不区分',
    description: '公司日常管理开销',
    categories: [
      '人工薪酬',
      '房租物业',
      '水电',
      '办公用品',
      '通讯网络',
      '咨询服务',
      '软件/信息服务采购',
      '折旧摊销',
      '差旅交通',
      '职工福利费',
      '其他',
    ],
  },
  {
    subject: '财务费用',
    businessTag: '不区分',
    description: '跟资金往来有关的费用',
    categories: ['银行手续费', '利息支出', '汇兑损益', '其他财务费用'],
  },
  {
    subject: '营业外支出',
    businessTag: '营业外',
    description: '跟日常经营没有直接关系的损失',
    categories: ['罚款滞纳金', '捐赠支出', '资产报废/盘亏', '其他营业外支出'],
  },
  {
    subject: '所得税费用',
    businessTag: '不区分',
    description: '按利润计算并预缴/缴纳的企业所得税',
    categories: ['企业所得税'],
  },
] as const

function flatCategories(groups: readonly CategoryGroup[]): string[] {
  return groups.flatMap((group) => group.categories)
}

export const INCOME_CATEGORY_OPTIONS = flatCategories(FALLBACK_INCOME_CATEGORY_GROUPS)
export const EXPENSE_CATEGORY_OPTIONS = flatCategories(EXPENSE_CATEGORY_GROUPS)

/** 兼容旧代码：默认支出分类列表。新代码应按 direction 选择。 */
export const CATEGORY_OPTIONS = EXPENSE_CATEGORY_OPTIONS

/** D31：报销明细树（叶子 selectable，excludedReason 非空表示不可计入费用的类目） */
export type ReimbursementGroup = '管理费用' | '销售费用'

export interface ReimbursementNode {
  name: string
  /** 完整路径，如 管理费用/差旅费/住宿费 */
  path: string
  level: number
  selectable: boolean
  excludedReason: string
  /** 末级映射到的 ALGO-4 分类；excluded/非末级为空串 */
  category: string
  children: ReimbursementNode[]
}

export interface ReimbursementInfo {
  enabled: boolean
  defaultGroup: ReimbursementGroup
  tree: ReimbursementNode[]
}

export const EMPTY_REIMBURSEMENT: ReimbursementInfo = {
  enabled: false,
  defaultGroup: '管理费用',
  tree: [],
}

/** 深度优先展开报销明细树（保持后端顺序）。 */
export function flattenReimbursementNodes(tree: ReimbursementNode[]): ReimbursementNode[] {
  const result: ReimbursementNode[] = []
  const walk = (nodes: ReimbursementNode[]): void => {
    for (const node of nodes) {
      result.push(node)
      if (node.children.length > 0) walk(node.children)
    }
  }
  walk(tree)
  return result
}

export function findReimbursementNode(
  tree: ReimbursementNode[],
  path: string,
): ReimbursementNode | null {
  return flattenReimbursementNodes(tree).find((node) => node.path === path) ?? null
}

export interface LedgerCategoryOptions {
  income: string[]
  expense: string[]
  incomeGroups: CategoryGroup[]
  expenseGroups: CategoryGroup[]
  reimbursement: ReimbursementInfo
}

function normalizeCategoryList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const result: string[] = []
  for (const item of value) {
    const name = asString(item)
    if (name && !result.includes(name)) result.push(name)
  }
  return result
}

function cloneGroups(groups: readonly CategoryGroup[]): CategoryGroup[] {
  return groups.map((group) => ({
    subject: group.subject,
    businessTag: group.businessTag,
    description: group.description,
    categories: [...group.categories],
  }))
}

function normalizeCategoryGroups(value: unknown, fallback: readonly CategoryGroup[]): CategoryGroup[] {
  if (!Array.isArray(value)) return cloneGroups(fallback)
  const groups: CategoryGroup[] = []
  for (const item of value) {
    const raw = asRecord(item)
    const subject = asString(raw.subject)
    const categories = normalizeCategoryList(raw.categories)
    if (!subject || categories.length === 0) continue
    groups.push({
      subject,
      businessTag: asString(raw.business_tag ?? raw.businessTag),
      description: asString(raw.description),
      categories,
    })
  }
  return groups.length > 0 ? groups : cloneGroups(fallback)
}

function normalizeReimbursementNode(value: unknown): ReimbursementNode | null {
  const raw = asRecord(value)
  const name = asString(raw.name)
  if (!name) return null
  const path = asString(raw.path) || name
  const levelValue = toNumber(raw.level)
  const childrenRaw = Array.isArray(raw.children) ? raw.children : []
  return {
    name,
    path,
    level: Number.isFinite(levelValue) ? levelValue : path.split('/').length,
    selectable: raw.selectable === true,
    excludedReason: asString(raw.excluded_reason ?? raw.excludedReason),
    category: asString(raw.category),
    children: childrenRaw
      .map((child) => normalizeReimbursementNode(child))
      .filter((child): child is ReimbursementNode => child !== null),
  }
}

function normalizeReimbursementInfo(value: unknown): ReimbursementInfo {
  const raw = asRecord(value)
  const treeRaw = Array.isArray(raw.tree) ? raw.tree : []
  const tree = treeRaw
    .map((node) => normalizeReimbursementNode(node))
    .filter((node): node is ReimbursementNode => node !== null)
  return {
    enabled: raw.enabled === true,
    defaultGroup: asString(raw.default_group ?? raw.defaultGroup) === '销售费用' ? '销售费用' : '管理费用',
    tree,
  }
}

const FALLBACK_CATEGORIES: LedgerCategoryOptions = {
  income: [...INCOME_CATEGORY_OPTIONS],
  expense: [...EXPENSE_CATEGORY_OPTIONS],
  incomeGroups: cloneGroups(FALLBACK_INCOME_CATEGORY_GROUPS),
  expenseGroups: cloneGroups(EXPENSE_CATEGORY_GROUPS),
  reimbursement: { ...EMPTY_REIMBURSEMENT, tree: [] },
}

/** GET /api/ledger/categories；后端不可用时用前端静态列表兜底。 */
export async function fetchLedgerCategories(): Promise<LedgerCategoryOptions> {
  try {
    const { data } = await http.get<unknown>('/ledger/categories')
    const raw = asRecord(data)
    const income = normalizeCategoryList(raw.income)
    const expense = normalizeCategoryList(raw.expense)
    return {
      income: income.length > 0 ? income : [...INCOME_CATEGORY_OPTIONS],
      expense: expense.length > 0 ? expense : [...EXPENSE_CATEGORY_OPTIONS],
      incomeGroups: normalizeCategoryGroups(raw.income_groups, FALLBACK_INCOME_CATEGORY_GROUPS),
      expenseGroups: normalizeCategoryGroups(raw.expense_groups, EXPENSE_CATEGORY_GROUPS),
      reimbursement: normalizeReimbursementInfo(raw.reimbursement),
    }
  } catch {
    return {
      income: [...FALLBACK_CATEGORIES.income],
      expense: [...FALLBACK_CATEGORIES.expense],
      incomeGroups: cloneGroups(FALLBACK_CATEGORIES.incomeGroups),
      expenseGroups: cloneGroups(FALLBACK_CATEGORIES.expenseGroups),
      reimbursement: { ...EMPTY_REIMBURSEMENT, tree: [] },
    }
  }
}

/** POST /api/ledger/suggest-account：超时/限流/非法输出都静默返回 null。 */
export async function suggestLedgerCategory(
  payload: CategorySuggestPayload,
  signal?: AbortSignal,
): Promise<CategorySuggestion | null> {
  try {
    const { data } = await http.post<unknown>(
      '/ledger/suggest-account',
      payload,
      { timeout: 3500, signal },
    )
    const raw = asRecord(asRecord(data).suggestion)
    const category = asString(raw.category)
    if (!category) return null
    return {
      category,
      subject: asString(raw.subject),
      businessTag: asString(raw.business_tag ?? raw.businessTag),
      reason: asString(raw.reason),
    }
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// 通用归一化工具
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

function toNumber(value: unknown): number {
  if (typeof value === 'number') return Number.isFinite(value) ? value : Number.NaN
  if (typeof value === 'boolean' || value === null || value === undefined) return Number.NaN
  // 去掉货币符号/千分位/单位后，空串或只有符号（- . -. .-）一律视为「缺失」→ NaN。
  // 注意：Number('') === 0，绝不能直接 Number 空串，否则缺失金额会被静默记成 0。
  const cleaned = asString(value).replace(/[^0-9.-]/g, '')
  if (
    !cleaned ||
    cleaned === '-' ||
    cleaned === '.' ||
    cleaned === '-.' ||
    cleaned === '.-'
  ) {
    return Number.NaN
  }
  const numeric = Number(cleaned)
  return Number.isFinite(numeric) ? numeric : Number.NaN
}

function pickNumber(primary: unknown, fallback: number): number {
  const numeric = toNumber(primary)
  return Number.isFinite(numeric) ? numeric : fallback
}

/** 金额统一成两位小数字符串 */
function moneyText(value: unknown): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value === 'number') return Number.isFinite(value) ? value.toFixed(2) : ''
  const text = asString(value).replace(/[¥,]/g, '')
  const numeric = Number(text)
  return Number.isFinite(numeric) ? numeric.toFixed(2) : text
}

function trimZeros(value: number): string {
  const text = value.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')
  return text
}

/** 后端税率（0.01 或 1 或 "1%"）显示为百分数文本 */
function rateText(value: unknown): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value === 'string') {
    const text = value.trim()
    if (!text) return ''
    if (text.indexOf('%') !== -1) return text
  }
  const numeric = toNumber(value)
  if (!Number.isFinite(numeric)) return asString(value)
  const percent = numeric > 0 && numeric <= 1 ? numeric * 100 : numeric
  return trimZeros(percent) + '%'
}

/** 用户输入的税率文本（"1%" / "0.01" / "6"）转小数 */
export function parseTaxRate(value: string): number {
  const text = asString(value)
  if (!text) return 0
  const hasPercent = text.indexOf('%') !== -1
  const numeric = Number(text.replace(/%/g, '').trim())
  if (!Number.isFinite(numeric) || numeric < 0) return 0
  if (hasPercent) return Math.round((numeric / 100) * 10000) / 10000
  if (numeric >= 1) return Math.round((numeric / 100) * 10000) / 10000
  return Math.round(numeric * 10000) / 10000
}

/** 用户输入的金额文本转数字 */
export function parseMoneyText(value: string): number {
  const text = asString(value).replace(/[¥,\s]/g, '')
  if (!text) return 0
  const numeric = Number(text)
  return Number.isFinite(numeric) ? numeric : 0
}

function snakeToCamel(key: string): string {
  return key.replace(/_([a-z])/g, (_match, letter: string) => letter.toUpperCase())
}

const STATUS_KEY_MAP: Record<string, string> = {
  invoice_number: 'invoiceNumber',
  invoice_type: 'invoiceType',
  date: 'date',
  seller_name: 'sellerName',
  seller_tax_id: 'sellerTaxId',
  buyer_name: 'buyerName',
  buyer_tax_id: 'buyerTaxId',
  amount: 'amount',
  tax_rate: 'taxRate',
  tax_amount: 'taxAmount',
  total: 'total',
  total_in_words: 'totalInWords',
  category: 'category',
}

function normalizeFieldState(value: unknown): FieldState {
  if (typeof value === 'string') {
    const text = value.toLowerCase()
    const ok = text === 'ok' || text === 'pass' || text === 'valid' || text === 'green'
    return { status: ok ? 'ok' : 'check', reason: '' }
  }
  const record = asRecord(value)
  const statusText = asString(record.status ?? record.state ?? record.level ?? record.result).toLowerCase()
  const ok =
    statusText === 'ok' ||
    statusText === 'pass' ||
    statusText === 'valid' ||
    statusText === 'green' ||
    record.ok === true
  return {
    status: ok ? 'ok' : 'check',
    reason: asString(record.reason ?? record.message ?? record.detail ?? record.hint),
    suggestion: asString(record.suggestion ?? record.suggest),
  }
}

function normalizeStatuses(raw: Raw): Record<string, FieldState> {
  let source = asRecord(raw.field_status ?? raw.fieldStatus ?? raw.statuses ?? raw.status)
  if (Object.keys(source).length === 0) {
    const fields = asRecord(raw.fields)
    source = asRecord(fields.field_status ?? fields.fieldStatus ?? fields.statuses)
  }
  const result: Record<string, FieldState> = {}
  for (const key of Object.keys(source)) {
    result[STATUS_KEY_MAP[key] ?? snakeToCamel(key)] = normalizeFieldState(source[key])
  }
  return result
}

function normalizeDirection(value: unknown): Direction {
  const text = asString(value).toLowerCase()
  if (text === 'income' || text === '收入' || text === '销项') return 'income'
  if (text === 'expense' || text === '支出' || text === '进项') return 'expense'
  return 'unknown'
}

function normalizeItems(value: unknown): InvoiceItem[] {
  if (!Array.isArray(value)) return []
  const items: InvoiceItem[] = []
  for (const entry of value) {
    const record = asRecord(entry)
    const name = asString(record.name ?? record.item ?? record.item_name)
    if (!name && Object.keys(record).length === 0) continue
    items.push({
      name: name,
      amount: moneyText(record.amount ?? record.price),
      taxRate: rateText(record.tax_rate ?? record.taxRate ?? record.rate),
      taxAmount: moneyText(record.tax_amount ?? record.taxAmount),
    })
  }
  return items
}

function normalizeForm(raw: Raw): InvoiceForm {
  const fields = asRecord(raw.fields ?? raw)
  const merged: Raw = Object.assign({}, raw, fields)
  const items = normalizeItems(merged.items)
  // 后端未返回发票级 tax_rate，从明细税率推断（全明细一致时采用）
  let taxRate = rateText(merged.tax_rate ?? merged.taxRate)
  if (!taxRate && items.length > 0) {
    const rates = items.map((item) => item.taxRate).filter((rate) => !!rate)
    if (rates.length > 0 && rates.every((rate) => rate === rates[0])) taxRate = rates[0]
    else if (rates.length > 0) taxRate = rates[0]
  }
  return {
    invoiceNumber: asString(merged.invoice_number ?? merged.invoiceNumber),
    invoiceType: asString(merged.invoice_type ?? merged.invoiceType),
    date: asString(merged.date ?? merged.invoice_date ?? merged.invoiceDate),
    sellerName: asString(merged.seller_name ?? merged.sellerName),
    sellerTaxId: asString(merged.seller_tax_id ?? merged.sellerTaxId).toUpperCase(),
    buyerName: asString(merged.buyer_name ?? merged.buyerName),
    buyerTaxId: asString(merged.buyer_tax_id ?? merged.buyerTaxId).toUpperCase(),
    amount: moneyText(merged.amount),
    taxRate: taxRate,
    taxAmount: moneyText(merged.tax_amount ?? merged.taxAmount),
    total: moneyText(merged.total),
    totalInWords: asString(merged.total_in_words ?? merged.totalInWords),
    category: asString(merged.category ?? merged.suggested_category),
    expenseDetail: asString(merged.expense_detail ?? merged.expenseDetail),
    note: asString(merged.note),
    items: normalizeItems(merged.items),
  }
}

function normalizeWarnings(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const warnings: string[] = []
  for (const entry of value) {
    if (typeof entry === 'string') {
      if (entry.trim()) warnings.push(entry.trim())
      continue
    }
    const record = asRecord(entry)
    const text = asString(record.message ?? record.detail ?? record.text ?? record.content ?? record.reason)
    if (text) warnings.push(text)
  }
  return warnings
}

function normalizeRiskTips(value: unknown): RiskTip[] {
  if (!Array.isArray(value)) return []
  const tips: RiskTip[] = []
  for (const entry of value) {
    if (typeof entry === 'string') {
      if (entry.trim()) tips.push({ docId: '', policyTitle: '', content: entry.trim() })
      continue
    }
    const record = asRecord(entry)
    const docId = asString(
      record.doc_id ?? record.docId ?? record.policy_doc_id ?? record.policyDocId ?? record.id,
    )
    const policyTitle = asString(
      record.policy_title ?? record.policyTitle ?? record.title ?? record.policy ?? record.name,
    )
    const content = asString(
      record.content ??
        record.tip ??
        record.message ??
        record.text ??
        record.detail ??
        record.description,
    )
    if (docId || policyTitle || content) tips.push({ docId, policyTitle, content })
  }
  return tips
}

function normalizeDuplicate(value: unknown): DuplicateInfo | null {
  if (value === null || value === undefined || value === false) return null
  if (value === true) {
    return { invoiceNumber: '', message: '这张发票已入账', date: '', total: '' }
  }
  const record = asRecord(value)
  if (record.exists === false || record.duplicate === false) return null
  const nested = asRecord(record.entry ?? record.existing ?? record.existing_entry)
  const merged: Raw = Object.assign({}, record, nested)
  return {
    invoiceNumber: asString(merged.invoice_number ?? merged.invoiceNumber),
    message: asString(merged.message ?? merged.detail) || '这张发票已入账',
    date: asString(merged.date),
    total: moneyText(merged.total),
  }
}

const QR_FIELD_NAMES: readonly QrField[] = ['invoice_number', 'date', 'total', 'amount']

function normalizeAiStatus(value: unknown): AiStatus {
  const text = asString(value).toLowerCase()
  if (text === 'pending' || text === 'running' || text === 'failed') return text
  return 'done'
}

/** 后端返回 string[]（旧后端也可能没有该字段，甚至给逗号分隔字符串）。 */
function normalizeQrFields(value: unknown): QrField[] {
  const source = Array.isArray(value)
    ? value
    : typeof value === 'string'
      ? value.split(',')
      : []
  const result: QrField[] = []
  for (const item of source) {
    const name = asString(item).toLowerCase()
    if (!name) continue
    const field = QR_FIELD_NAMES.find((candidate) => candidate === name)
    if (field && !result.includes(field)) result.push(field)
  }
  return result
}

function normalizeEntry(value: unknown): LedgerEntry {
  const raw = asRecord(value)
  const entry = asRecord(raw.entry ?? raw.item ?? raw)
  // 缺失的金额字段保留 NaN（展示层回退为「—」），绝不静默变成 0；
  // id 用于编辑/删除，非法时兜底 0（不会展示给用户）。
  const idValue = toNumber(entry.id)
  return {
    id: Number.isFinite(idValue) ? idValue : 0,
    direction: normalizeDirection(entry.direction) === 'income' ? 'income' : 'expense',
    date: asString(entry.date),
    counterpartyName: asString(entry.counterparty_name ?? entry.counterpartyName),
    counterpartyTaxId: asString(entry.counterparty_tax_id ?? entry.counterpartyTaxId),
    itemSummary: asString(entry.item_summary ?? entry.itemSummary ?? entry.summary),
    amount: toNumber(entry.amount),
    taxRate: toNumber(entry.tax_rate ?? entry.taxRate),
    taxAmount: toNumber(entry.tax_amount ?? entry.taxAmount),
    total: toNumber(entry.total),
    category: asString(entry.category),
    expenseDetail: asString(entry.expense_detail ?? entry.expenseDetail),
    subject: asString(entry.subject),
    businessTag: asString(entry.business_tag ?? entry.businessTag),
    invoiceNumber: asString(entry.invoice_number ?? entry.invoiceNumber),
    fileId: asString(entry.file_id ?? entry.fileId),
    fileName: asString(entry.file_name ?? entry.fileName),
    fileType: asString(entry.file_type ?? entry.fileType),
    note: asString(entry.note),
    source: entry.source === 'manual' ? 'manual' : 'invoice',
    needsReview: entry.needs_review === true || entry.needsReview === true,
    reviewNotes: asString(entry.review_notes ?? entry.reviewNotes),
    aiStatus: normalizeAiStatus(entry.ai_status ?? entry.aiStatus),
    qrFields: normalizeQrFields(entry.qr_fields ?? entry.qrFields),
    claimantId: Number.isFinite(toNumber(entry.claimant_id)) && toNumber(entry.claimant_id) > 0
      ? toNumber(entry.claimant_id)
      : null,
    claimantName: asString(entry.claimant_name),
    claimantNo: asString(entry.claimant_no),
    createdAt: asString(entry.created_at ?? entry.createdAt),
  }
}

function resolveApiUrl(url: string): string {
  const text = asString(url)
  if (!text) return ''
  if (text.indexOf('http://') === 0 || text.indexOf('https://') === 0) return text
  if (text.indexOf('/api/') === 0) return text
  if (text.charAt(0) === '/') return '/api' + text
  return '/api/' + text
}

// ---------------------------------------------------------------------------
// 发票识别
// ---------------------------------------------------------------------------

/** POST /api/invoices/recognize（multipart，不要写入台账） */
export async function recognizeInvoice(file: File): Promise<RecognizedInvoice> {
  const body = new FormData()
  body.append('file', file, file.name)
  const response = await http.post<unknown>('/invoices/recognize', body, { timeout: 120000 })
  const raw = asRecord(response.data)
  return {
    fileId: asString(raw.file_id ?? raw.fileId),
    previewUrl: asString(raw.preview_url ?? raw.previewUrl),
    form: normalizeForm(raw),
    fieldStatus: normalizeStatuses(raw),
    direction: normalizeDirection(raw.direction ?? asRecord(raw.fields).direction),
    warnings: normalizeWarnings(raw.warnings ?? raw.warning),
    riskTips: normalizeRiskTips(raw.risk_tips ?? raw.riskTips),
    duplicate: normalizeDuplicate(raw.duplicate ?? raw.duplicate_info ?? raw.duplicateInfo),
    raw: response.data,
  }
}

/** POST /api/invoices/upload 的结果（D32：上传即入账，AI 后台补全） */
export interface UploadInvoiceResult {
  entry: LedgerEntry
  qrFound: boolean
  qrFields: QrField[]
  message: string
}

/**
 * POST /api/invoices/upload（multipart，立即写台账）。
 * 409 时 http.ts 的拦截器会把后端 detail（「这张发票已入账…」）作为 ApiError.message 抛出。
 */
export async function uploadInvoice(file: File): Promise<UploadInvoiceResult> {
  const body = new FormData()
  body.append('file', file, file.name)
  const response = await http.post<unknown>('/invoices/upload', body, { timeout: 120000 })
  const raw = asRecord(response.data)
  const entry = normalizeEntry(raw.entry)
  const responseFields = normalizeQrFields(raw.qr_fields ?? raw.qrFields)
  return {
    entry,
    qrFound: raw.qr_found === true || raw.qrFound === true || responseFields.length > 0,
    qrFields: responseFields.length > 0 ? responseFields : entry.qrFields,
    message: asString(raw.message),
  }
}

/** GET /api/ledger/ai-status?ids=1,2,3（最多 50 个 id，未命中的 id 会被后端忽略） */
export async function fetchAiStatus(
  ids: number[],
): Promise<Array<{ id: number; aiStatus: AiStatus }>> {
  const clean = Array.from(new Set(ids.filter((id) => Number.isInteger(id) && id > 0))).slice(0, 50)
  if (clean.length === 0) return []
  const response = await http.get<unknown>('/ledger/ai-status', {
    params: { ids: clean.join(',') },
  })
  const list = Array.isArray(response.data) ? response.data : []
  const result: Array<{ id: number; aiStatus: AiStatus }> = []
  for (const item of list) {
    const raw = asRecord(item)
    const id = toNumber(raw.id)
    if (!Number.isFinite(id) || id <= 0) continue
    result.push({ id, aiStatus: normalizeAiStatus(raw.ai_status ?? raw.aiStatus) })
  }
  return result
}

/** 从 Content-Disposition 中提取服务端原始文件名（支持 RFC 5987 filename*=UTF-8''...）。 */
function filenameFromContentDisposition(header: string, fallback: string): string {
  if (!header) return fallback
  const utf8Match = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header)
  if (utf8Match && utf8Match[1]) {
    try {
      const decoded = decodeURIComponent(utf8Match[1].trim().replace(/^"|"$/g, ''))
      if (decoded) return sanitizeFilename(decoded, fallback)
    } catch {
      // 非法百分号编码时退回普通 filename
    }
  }
  const asciiMatch = /filename\s*=\s*"?([^";]+)"?/i.exec(header)
  if (asciiMatch && asciiMatch[1]) {
    return sanitizeFilename(asciiMatch[1].trim().replace(/^"|"$/g, ''), fallback)
  }
  return fallback
}

function sanitizeFilename(value: string, fallback: string): string {
  const cleaned = value
    .replace(/[\\/:*?"<>|\r\n\t]/g, '_')
    .replace(/^[.\s]+|[.\s]+$/g, '')
  return cleaned || fallback
}

/** 下载原始上传文件（GET /api/invoices/{file_id}/original），返回 blob 与服务端文件名。 */
export async function fetchOriginalBlob(
  fileId: string,
  fallbackName = '',
): Promise<{ blob: Blob; filename: string }> {
  const fallback = sanitizeFilename(fallbackName, 'invoice.bin')
  const response = await http.get('/invoices/' + encodeURIComponent(fileId) + '/original', {
    responseType: 'blob',
    timeout: 120000,
  })
  const headers = (response.headers ?? {}) as Record<string, unknown>
  const disposition = asString(headers['content-disposition'] ?? headers['Content-Disposition'])
  return {
    blob: response.data as Blob,
    filename: filenameFromContentDisposition(disposition, fallback),
  }
}

/**
 * 通过带鉴权的 axios 拉取预览图并转成 object URL。
 * （img 标签无法携带 Bearer，所以不能直接用 preview_url）
 */
export async function loadPreviewUrl(fileId: string, fallbackUrl = ''): Promise<string> {
  if (fileId) {
    try {
      const response = await http.get('/invoices/' + encodeURIComponent(fileId) + '/preview', {
        responseType: 'blob',
        timeout: 60000,
      })
      return URL.createObjectURL(response.data as Blob)
    } catch (error) {
      if (!fallbackUrl) throw error
    }
  }
  return resolveApiUrl(fallbackUrl)
}

// ---------------------------------------------------------------------------
// 台账
// ---------------------------------------------------------------------------

/** POST /api/ledger：确认识别结果入账（overrideDuplicate=true 时忽略重复提示） */
export async function confirmLedgerEntry(
  payload: LedgerEntryPayload,
  options: { overrideDuplicate?: boolean } = {},
): Promise<LedgerEntry> {
  const body: Record<string, unknown> = { ...payload }
  if (options.overrideDuplicate) body.override_duplicate = true
  const response = await http.post<unknown>('/ledger', body)
  return normalizeEntry(response.data)
}

/** POST /api/ledger：手动记一笔 */
export async function createManualEntry(payload: LedgerEntryPayload): Promise<LedgerEntry> {
  const response = await http.post<unknown>('/ledger', payload)
  return normalizeEntry(response.data)
}

export interface LedgerListFilters {
  category?: string
  subject?: string
  counterparty?: string
  counterpartyEmpty?: boolean
  start?: string
  end?: string
  /** D29：只看待核对条目；为 true 时不发送 month/start/end（跨全部日期） */
  needs_review?: boolean
  /** 只看某位报销人的账目 */
  claimant_id?: number | null
  /** D30：只看发票口径账目（source=invoice 或带发票号码，与 totals.invoice_count 同口径） */
  invoice_only?: boolean
  /** D31：报销明细精确筛选（末级完整路径） */
  expense_detail?: string
  /** D31：报销明细前缀筛选（按 / 边界匹配，如 管理费用/差旅费） */
  expense_detail_prefix?: string
}

/** GET /api/ledger?month=YYYY-MM | start/end=YYYY-MM-DD | needs_review=true & direction=&category=&counterparty= */
export async function listLedger(
  month: string,
  direction: DirectionFilter = 'all',
  filters: LedgerListFilters = {},
): Promise<LedgerList> {
  const params: Record<string, string> = {}
  // D29：待核对优先（跨全部日期，不发送 month/start/end）；否则区间与月份互斥
  if (filters.needs_review) {
    params.needs_review = 'true'
  } else if (filters.start && filters.end) {
    params.start = filters.start
    params.end = filters.end
  } else if (month) {
    // D30：不传 month = 全部日期（台账「全部」模式）
    params.month = month
  }
  if (direction !== 'all') params.direction = direction
  if (filters.category && filters.category.trim()) params.category = filters.category.trim()
  if (filters.subject && filters.subject.trim()) params.subject = filters.subject.trim()
  if (filters.counterparty && filters.counterparty.trim()) {
    params.counterparty = filters.counterparty.trim()
  }
  if (filters.counterpartyEmpty) params.counterparty_empty = '1'
  if (filters.claimant_id) params.claimant_id = String(filters.claimant_id)
  if (filters.invoice_only) params.invoice_only = 'true'
  if (filters.expense_detail && filters.expense_detail.trim()) {
    params.expense_detail = filters.expense_detail.trim()
  }
  if (filters.expense_detail_prefix && filters.expense_detail_prefix.trim()) {
    params.expense_detail_prefix = filters.expense_detail_prefix.trim()
  }
  const response = await http.get<unknown>('/ledger', { params })
  const data = response.data
  const raw = asRecord(data)
  const entriesSource = Array.isArray(data)
    ? data
    : raw.items ?? raw.entries ?? raw.ledger ?? raw.records ?? []
  const entries = Array.isArray(entriesSource) ? entriesSource.map(normalizeEntry) : []
  const totalsRaw = asRecord(raw.totals ?? raw.summary ?? raw.monthly_totals ?? raw.monthlyTotals)
  let computedIncome = 0
  let computedExpense = 0
  for (const entry of entries) {
    // 缺失 total（NaN）不计入 fallback 合计，避免整列变成 NaN
    if (!Number.isFinite(entry.total)) continue
    if (entry.direction === 'income') computedIncome += entry.total
    else computedExpense += entry.total
  }
  const income = pickNumber(totalsRaw.income ?? totalsRaw.total_income, computedIncome)
  const expense = pickNumber(totalsRaw.expense ?? totalsRaw.total_expense, computedExpense)
  const balance = pickNumber(totalsRaw.balance ?? totalsRaw.net, income - expense)
  // D25/D28：发票张数口径与后端一致（source=invoice 或带发票号码）；旧后端回退为本地统计
  const invoiceFallback = entries.filter(
    (entry) => entry.source === 'invoice' || !!entry.invoiceNumber,
  ).length
  const count = pickNumber(totalsRaw.count, entries.length)
  const invoiceCount = pickNumber(
    totalsRaw.invoice_count ?? totalsRaw.invoiceCount,
    invoiceFallback,
  )
  return {
    entries,
    totals: { income, expense, balance, count, invoice_count: invoiceCount },
  }
}

/** PUT /api/ledger/{id} */
export async function updateLedgerEntry(
  id: number,
  payload: LedgerEntryPayload,
): Promise<LedgerEntry> {
  const response = await http.put<unknown>('/ledger/' + encodeURIComponent(String(id)), payload)
  return normalizeEntry(response.data)
}

/** DELETE /api/ledger/{id} */
export async function deleteLedgerEntry(id: number): Promise<void> {
  await http.delete('/ledger/' + encodeURIComponent(String(id)))
}
