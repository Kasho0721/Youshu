<script setup lang="ts">
import { LoaderCircle, Plus, ReceiptText, SlidersHorizontal, X } from 'lucide-vue-next'
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import {
  EMPTY_REIMBURSEMENT,
  EXPENSE_CATEGORY_GROUPS,
  FALLBACK_INCOME_CATEGORY_GROUPS,
  deleteLedgerEntry,
  fetchLedgerCategories,
  findReimbursementNode,
  flattenReimbursementNodes,
  listLedger,
} from '../api/invoice'
import type {
  DirectionFilter,
  LedgerCategoryOptions,
  LedgerEntry,
  LedgerList,
  ReimbursementNode,
} from '../api/invoice'
import { employeeLabel } from '../api/employees'
import { getErrorMessage } from '../api/http'
import Card from '../components/Card.vue'
import EntryEditDialog from '../components/EntryEditDialog.vue'
import InvoiceViewer from '../components/InvoiceViewer.vue'
import LedgerEntryRow from '../components/LedgerEntryRow.vue'
import { useEmployees } from '../composables/useEmployees'

/**
 * D30：独立台账页（/ledger）。
 *
 * 从 InvoiceView 迁出的台账列表 + 筛选条：
 * - 日期维度四选一：按月 / 按年 / 全部 / 自定义区间（互斥，URL 只保留当前维度）；
 * - 方向 / 分类 / 准则科目 / 对方单位 / 报销人 / 只看发票，全部可组合；
 * - 所有筛选写入 URL（可分享/收藏）；默认当前月；
 * - 手动记一笔 / 编辑账目复用 EntryEditDialog，发票预览复用 InvoiceViewer。
 */

type DateMode = 'month' | 'year' | 'all' | 'range'
type ChipKey =
  | 'date'
  | 'direction'
  | 'category'
  | 'subject'
  | 'counterparty'
  | 'counterparty_empty'
  | 'claimant'
  | 'invoice_only'
  | 'expense_detail'

const route = useRoute()
const router = useRouter()
const { employees, find: findEmployee, load: loadEmployees } = useEmployees()

function todayText(): string {
  const date = new Date()
  return (
    date.getFullYear() +
    '-' +
    String(date.getMonth() + 1).padStart(2, '0') +
    '-' +
    String(date.getDate()).padStart(2, '0')
  )
}

function currentMonth(): string {
  return todayText().slice(0, 7)
}

function currentYear(): string {
  return String(new Date().getFullYear())
}

/** 当前月第一天（切到「自定义区间」时的默认起止，保证区间合法） */
function currentMonthStart(): string {
  return currentMonth() + '-01'
}

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '—'
  const sign = value < 0 ? '-' : ''
  const absolute = Math.abs(value)
  return (
    sign +
    '¥' +
    absolute.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

// ---------------------------------------------------------------------------
// 筛选状态（全部与 URL 双向同步）
// ---------------------------------------------------------------------------

const dateMode = ref<DateMode>('month')
const ledgerMonth = ref(currentMonth())
const ledgerYear = ref('')
const rangeStart = ref('')
const rangeEnd = ref('')
const rangeError = ref('')

const ledgerDirection = ref<DirectionFilter>('all')
const ledgerCategory = ref('')
const ledgerSubject = ref('')
const ledgerCounterparty = ref('')
/** 只看未填写对方单位的账目（BreakdownCard「未填写对方单位」行跳转） */
const ledgerCounterpartyEmpty = ref(false)
const ledgerClaimant = ref<number | null>(null)
const ledgerInvoiceOnly = ref(false)
/** D31：报销明细筛选。叶子用 exact，父级用 prefix */
const ledgerExpenseDetail = ref('')
const ledgerExpenseDetailPrefix = ref('')

/** D33：手机端筛选面板开关（桌面端由 md:flex 始终展开，不依赖这个状态） */
const filtersOpen = ref(false)

const ledger = ref<LedgerList>({
  entries: [],
  totals: { income: 0, expense: 0, balance: 0, count: 0, invoice_count: 0 },
})
const ledgerLoading = ref(false)
const ledgerError = ref('')
const deleteError = ref('')

const editorOpen = ref(false)
const editingEntry = ref<LedgerEntry | null>(null)
const viewerEntry = ref<LedgerEntry | null>(null)

const ledgerCategories = ref<LedgerCategoryOptions>({
  income: FALLBACK_INCOME_CATEGORY_GROUPS.flatMap((group) => group.categories),
  expense: EXPENSE_CATEGORY_GROUPS.flatMap((group) => group.categories),
  incomeGroups: FALLBACK_INCOME_CATEGORY_GROUPS.map((group) => ({
    ...group,
    categories: [...group.categories],
  })),
  expenseGroups: EXPENSE_CATEGORY_GROUPS.map((group) => ({
    ...group,
    categories: [...group.categories],
  })),
  reimbursement: { ...EMPTY_REIMBURSEMENT, tree: [] },
})

// D31：报销明细筛选选项（一级/二级父路径用 prefix，末级用 exact）
const reimbursementFilterNodes = computed<ReimbursementNode[]>(() =>
  flattenReimbursementNodes(ledgerCategories.value.reimbursement.tree).filter(
    (node) => node.children.length > 0 || node.selectable,
  ),
)
const reimbursementEnabled = computed(
  () =>
    ledgerCategories.value.reimbursement.enabled &&
    ledgerCategories.value.reimbursement.tree.length > 0,
)
const ledgerExpenseDetailPath = computed<string>({
  get: () => ledgerExpenseDetail.value || ledgerExpenseDetailPrefix.value,
  set: (path: string) => {
    const value = path.trim()
    if (!value) {
      ledgerExpenseDetail.value = ''
      ledgerExpenseDetailPrefix.value = ''
      return
    }
    const node = findReimbursementNode(ledgerCategories.value.reimbursement.tree, value)
    const isLeaf = !!node && node.children.length === 0
    ledgerExpenseDetail.value = isLeaf ? value : ''
    ledgerExpenseDetailPrefix.value = isLeaf ? '' : value
  },
})

let syncingQuery = false
let lastSyncedQuery = ''

/** URL 里由台账页负责的 key（其余 query 不读不写，保持可分享） */
const LEDGER_QUERY_KEYS = [
  'month',
  'year',
  'start',
  'end',
  'direction',
  'category',
  'subject',
  'counterparty',
  'counterparty_empty',
  'claimant',
  'invoice_only',
  'expense_detail',
  'expense_detail_prefix',
] as const

function queryString(value: unknown): string {
  if (Array.isArray(value)) return typeof value[0] === 'string' ? value[0] : ''
  return typeof value === 'string' ? value : ''
}

function serializeQuery(query: Record<string, string>): string {
  return LEDGER_QUERY_KEYS.filter((key) => query[key])
    .map((key) => key + '=' + query[key])
    .join('&')
}

function normalizeQueryMonth(value: string): string {
  return /^\d{4}-(0[1-9]|1[0-2])$/.test(value) ? value : ''
}

function normalizeQueryYear(value: string): string {
  return /^\d{4}$/.test(value) ? value : ''
}

function normalizeQueryDate(value: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return ''
  const date = new Date(value + 'T00:00:00')
  if (Number.isNaN(date.getTime())) return ''
  const normalized =
    date.getFullYear() +
    '-' +
    String(date.getMonth() + 1).padStart(2, '0') +
    '-' +
    String(date.getDate()).padStart(2, '0')
  return normalized === value ? value : ''
}

function normalizeQueryDirection(value: string): DirectionFilter {
  return value === 'income' || value === 'expense' ? value : 'all'
}

function isTruthyQuery(value: unknown): boolean {
  const text = queryString(value).toLowerCase()
  return text === '1' || text === 'true'
}

/** 年份下拉：今年往前 5 年，并保证当前选中的年份在列表里 */
const ledgerYearOptions = computed<string[]>(() => {
  const thisYear = new Date().getFullYear()
  const years = Array.from({ length: 6 }, (_, index) => String(thisYear - index))
  if (ledgerYear.value && !years.includes(ledgerYear.value)) {
    years.push(ledgerYear.value)
    years.sort((a, b) => b.localeCompare(a))
  }
  return years
})

interface FilterGroup {
  label: string
  options: { value: string; label: string }[]
}

/** 「准则科目」筛选：按方向给出科目（全部时收入/支出都列） */
const ledgerSubjectGroups = computed<FilterGroup[]>(() => {
  const groups: FilterGroup[] = []
  if (ledgerDirection.value !== 'expense') {
    groups.push({
      label: '收入科目',
      options: ledgerCategories.value.incomeGroups.map((group) => ({
        value: group.subject,
        label: group.subject,
      })),
    })
  }
  if (ledgerDirection.value !== 'income') {
    groups.push({
      label: '支出科目',
      options: ledgerCategories.value.expenseGroups.map((group) => ({
        value: group.subject,
        label: group.subject,
      })),
    })
  }
  return groups
})

/** 「分类」筛选：按方向给出业务二级小类（optgroup 用科目名） */
const ledgerCategoryGroups = computed<FilterGroup[]>(() => {
  const groups: FilterGroup[] = []
  if (ledgerDirection.value !== 'expense') {
    groups.push(
      ...ledgerCategories.value.incomeGroups.map((group) => ({
        label: '收入 · ' + group.subject,
        options: group.categories.map((category) => ({ value: category, label: category })),
      })),
    )
  }
  if (ledgerDirection.value !== 'income') {
    groups.push(
      ...ledgerCategories.value.expenseGroups.map((group) => ({
        label: '支出 · ' + group.subject,
        options: group.categories.map((category) => ({ value: category, label: category })),
      })),
    )
  }
  return groups
})

function ensureLedgerFilters(): void {
  const subjects = ledgerSubjectGroups.value.flatMap((group) =>
    group.options.map((option) => option.value),
  )
  if (ledgerSubject.value && !subjects.includes(ledgerSubject.value)) {
    ledgerSubject.value = ''
  }
  const categories = ledgerCategoryGroups.value.flatMap((group) =>
    group.options.map((option) => option.value),
  )
  if (ledgerCategory.value && !categories.includes(ledgerCategory.value)) {
    ledgerCategory.value = ''
  }
}

watch(ledgerDirection, () => {
  ensureLedgerFilters()
})

// ---------------------------------------------------------------------------
// 加载
// ---------------------------------------------------------------------------

/** 日期维度 → 请求参数：按年 = 该年 1/1–12/31；区间 = start/end；全部 = 不传日期；按月 = month。 */
function dateRangeParams(): { month: string; start?: string; end?: string } {
  if (dateMode.value === 'year' && ledgerYear.value) {
    return { month: '', start: ledgerYear.value + '-01-01', end: ledgerYear.value + '-12-31' }
  }
  if (dateMode.value === 'range') {
    return { month: '', start: rangeStart.value, end: rangeEnd.value }
  }
  if (dateMode.value === 'all') return { month: '' }
  return { month: ledgerMonth.value }
}

async function loadLedger(): Promise<void> {
  rangeError.value = ''
  if (dateMode.value === 'range') {
    if (!rangeStart.value || !rangeEnd.value) {
      rangeError.value = '请选择开始日期和结束日期'
      return
    }
    if (rangeStart.value > rangeEnd.value) {
      rangeError.value = '开始日期不能晚于结束日期'
      return
    }
  }
  ledgerLoading.value = true
  ledgerError.value = ''
  try {
    const dateParams = dateRangeParams()
    ledger.value = await listLedger(dateParams.month, ledgerDirection.value, {
      start: dateParams.start,
      end: dateParams.end,
      category: ledgerCategory.value,
      subject: ledgerSubject.value,
      counterparty: ledgerCounterparty.value,
      counterpartyEmpty: ledgerCounterpartyEmpty.value,
      claimant_id: ledgerClaimant.value,
      invoice_only: ledgerInvoiceOnly.value,
      expense_detail: ledgerExpenseDetail.value,
      expense_detail_prefix: ledgerExpenseDetailPrefix.value,
    })
  } catch (error) {
    ledgerError.value = getErrorMessage(error, '台账加载失败，请稍后重试')
  } finally {
    ledgerLoading.value = false
  }
}

// ---------------------------------------------------------------------------
// URL 同步（replace，不污染前进历史）
// ---------------------------------------------------------------------------

function currentQuery(): Record<string, string> {
  const query: Record<string, string> = {}
  if (dateMode.value === 'all') query.month = 'all'
  else if (dateMode.value === 'year') query.year = ledgerYear.value
  else if (dateMode.value === 'range') {
    if (rangeStart.value) query.start = rangeStart.value
    if (rangeEnd.value) query.end = rangeEnd.value
  } else query.month = ledgerMonth.value
  if (ledgerDirection.value !== 'all') query.direction = ledgerDirection.value
  if (ledgerCategory.value) query.category = ledgerCategory.value
  if (ledgerSubject.value) query.subject = ledgerSubject.value
  if (ledgerCounterparty.value) query.counterparty = ledgerCounterparty.value
  if (ledgerCounterpartyEmpty.value) query.counterparty_empty = '1'
  if (ledgerClaimant.value) query.claimant = String(ledgerClaimant.value)
  if (ledgerInvoiceOnly.value) query.invoice_only = '1'
  if (ledgerExpenseDetail.value) query.expense_detail = ledgerExpenseDetail.value
  else if (ledgerExpenseDetailPrefix.value) {
    query.expense_detail_prefix = ledgerExpenseDetailPrefix.value
  }
  return query
}

function routeSignature(): string {
  const query: Record<string, string> = {}
  for (const key of LEDGER_QUERY_KEYS) {
    const value = queryString(route.query[key])
    if (value) query[key] = value
  }
  return serializeQuery(query)
}

async function syncQuery(): Promise<void> {
  if (syncingQuery) return
  const query = currentQuery()
  const signature = serializeQuery(query)
  if (signature === lastSyncedQuery) return
  syncingQuery = true
  lastSyncedQuery = signature
  try {
    await router.replace({ path: '/ledger', query })
  } catch {
    // 路由 replace 失败不影响台账加载
  } finally {
    syncingQuery = false
  }
}

/** 外部链接（体检报告「查看台账」/收支统计行点击）与浏览器前进后退：从 URL 读取筛选。 */
function applyRouteFilters(): void {
  syncingQuery = true
  const monthRaw = queryString(route.query.month)
  const year = normalizeQueryYear(queryString(route.query.year))
  const start = normalizeQueryDate(queryString(route.query.start))
  const end = normalizeQueryDate(queryString(route.query.end))
  if (monthRaw === 'all') {
    dateMode.value = 'all'
    ledgerMonth.value = currentMonth()
    ledgerYear.value = ''
    rangeStart.value = ''
    rangeEnd.value = ''
  } else if (year) {
    dateMode.value = 'year'
    ledgerYear.value = year
    ledgerMonth.value = currentMonth()
    rangeStart.value = ''
    rangeEnd.value = ''
  } else if (start || end) {
    dateMode.value = 'range'
    rangeStart.value = start
    rangeEnd.value = end
    ledgerMonth.value = currentMonth()
    ledgerYear.value = ''
  } else {
    dateMode.value = 'month'
    ledgerMonth.value = normalizeQueryMonth(monthRaw) || currentMonth()
    ledgerYear.value = ''
    rangeStart.value = ''
    rangeEnd.value = ''
  }
  rangeError.value = ''
  ledgerDirection.value = normalizeQueryDirection(queryString(route.query.direction))
  ledgerCategory.value = queryString(route.query.category).trim()
  ledgerSubject.value = queryString(route.query.subject).trim()
  ledgerCounterparty.value = queryString(route.query.counterparty).trim()
  ledgerCounterpartyEmpty.value =
    !ledgerCounterparty.value && isTruthyQuery(route.query.counterparty_empty)
  const claimant = Number(queryString(route.query.claimant))
  ledgerClaimant.value = Number.isInteger(claimant) && claimant > 0 ? claimant : null
  ledgerInvoiceOnly.value = isTruthyQuery(route.query.invoice_only)
  ledgerExpenseDetail.value = queryString(route.query.expense_detail).trim()
  ledgerExpenseDetailPrefix.value = queryString(route.query.expense_detail_prefix).trim()
  // 同时存在时精确优先，避免一个请求同时带两个互斥筛选
  if (ledgerExpenseDetail.value) ledgerExpenseDetailPrefix.value = ''
  lastSyncedQuery = routeSignature()
  void nextTick(() => {
    syncingQuery = false
  })
  void loadLedger()
}

watch(
  [
    dateMode,
    ledgerMonth,
    ledgerYear,
    rangeStart,
    rangeEnd,
    ledgerDirection,
    ledgerCategory,
    ledgerSubject,
    ledgerCounterparty,
    ledgerCounterpartyEmpty,
    ledgerClaimant,
    ledgerInvoiceOnly,
    ledgerExpenseDetail,
    ledgerExpenseDetailPrefix,
  ],
  () => {
    if (syncingQuery) return
    void loadLedger()
    void syncQuery()
  },
)

watch(
  () => route.query,
  () => {
    if (syncingQuery) return
    if (routeSignature() === lastSyncedQuery) return
    applyRouteFilters()
  },
  { deep: true },
)

// ---------------------------------------------------------------------------
// 筛选操作
// ---------------------------------------------------------------------------

function setDateMode(mode: DateMode): void {
  if (mode === dateMode.value) return
  if (mode === 'month') {
    ledgerMonth.value = currentMonth()
  } else if (mode === 'year') {
    ledgerYear.value = currentYear()
  } else if (mode === 'range') {
    rangeStart.value = currentMonthStart()
    rangeEnd.value = todayText()
  }
  dateMode.value = mode
  rangeError.value = ''
}

function clearFilters(): void {
  dateMode.value = 'month'
  ledgerMonth.value = currentMonth()
  ledgerYear.value = ''
  rangeStart.value = ''
  rangeEnd.value = ''
  rangeError.value = ''
  ledgerDirection.value = 'all'
  ledgerCategory.value = ''
  ledgerSubject.value = ''
  ledgerCounterparty.value = ''
  ledgerCounterpartyEmpty.value = false
  ledgerClaimant.value = null
  ledgerInvoiceOnly.value = false
  ledgerExpenseDetail.value = ''
  ledgerExpenseDetailPrefix.value = ''
}

interface LedgerFilterChip {
  key: ChipKey
  label: string
}

/** 筛选 chip 上的报销人名字：优先名单，其次台账行里的名字 */
function claimantLabel(id: number): string {
  const employee = findEmployee(id)
  if (employee) return employeeLabel(employee)
  const row = ledger.value.entries.find((entry) => entry.claimantId === id)
  return row ? employeeLabel({ name: row.claimantName, employeeNo: row.claimantNo }) : '已选报销人'
}

const ledgerFilterChips = computed<LedgerFilterChip[]>(() => {
  const chips: LedgerFilterChip[] = []
  if (dateMode.value === 'all') {
    chips.push({ key: 'date', label: '日期：全部' })
  } else if (dateMode.value === 'year') {
    chips.push({ key: 'date', label: '年份：' + ledgerYear.value + ' 年' })
  } else if (dateMode.value === 'range') {
    chips.push({
      key: 'date',
      label:
        rangeStart.value && rangeEnd.value && rangeStart.value <= rangeEnd.value
          ? '日期：' + rangeStart.value + ' ~ ' + rangeEnd.value
          : '日期：自定义区间',
    })
  } else {
    chips.push({ key: 'date', label: '月份：' + ledgerMonth.value })
  }
  if (ledgerDirection.value !== 'all') {
    chips.push({
      key: 'direction',
      label: '方向：' + (ledgerDirection.value === 'income' ? '收入' : '支出'),
    })
  }
  if (ledgerCategory.value) chips.push({ key: 'category', label: '分类：' + ledgerCategory.value })
  if (ledgerSubject.value) chips.push({ key: 'subject', label: '科目：' + ledgerSubject.value })
  if (ledgerCounterparty.value) {
    chips.push({ key: 'counterparty', label: '对方：' + ledgerCounterparty.value })
  }
  if (ledgerCounterpartyEmpty.value) {
    chips.push({ key: 'counterparty_empty', label: '对方：未填写' })
  }
  if (ledgerClaimant.value) {
    chips.push({ key: 'claimant', label: '报销人：' + claimantLabel(ledgerClaimant.value) })
  }
  if (ledgerInvoiceOnly.value) chips.push({ key: 'invoice_only', label: '只看发票' })
  const detailPath = ledgerExpenseDetail.value || ledgerExpenseDetailPrefix.value
  if (detailPath) {
    chips.push({ key: 'expense_detail', label: '报销明细：' + detailPath })
  }
  return chips
})

/** D33：手机端「筛选」按钮的徽标。默认的当前月日期 chip 不算「额外筛选」。 */
const activeFilterCount = computed(() =>
  ledgerFilterChips.value.filter((chip) => {
    if (chip.key !== 'date') return true
    return !(dateMode.value === 'month' && ledgerMonth.value === currentMonth())
  }).length,
)

const isDefaultMonthFilter = computed(
  () => dateMode.value === 'month' && ledgerMonth.value === currentMonth() && activeFilterCount.value === 0,
)

function previousMonth(): void {
  const [year, month] = ledgerMonth.value.split('-').map(Number)
  const date = new Date(year, month - 2, 1)
  ledgerMonth.value = date.getFullYear() + '-' + String(date.getMonth() + 1).padStart(2, '0')
}

function removeFilter(key: ChipKey): void {
  switch (key) {
    case 'date':
      dateMode.value = 'month'
      ledgerMonth.value = currentMonth()
      ledgerYear.value = ''
      rangeStart.value = ''
      rangeEnd.value = ''
      rangeError.value = ''
      break
    case 'direction':
      ledgerDirection.value = 'all'
      break
    case 'category':
      ledgerCategory.value = ''
      break
    case 'subject':
      ledgerSubject.value = ''
      break
    case 'counterparty':
      ledgerCounterparty.value = ''
      break
    case 'counterparty_empty':
      ledgerCounterpartyEmpty.value = false
      break
    case 'claimant':
      ledgerClaimant.value = null
      break
    case 'invoice_only':
      ledgerInvoiceOnly.value = false
      break
    case 'expense_detail':
      ledgerExpenseDetail.value = ''
      ledgerExpenseDetailPrefix.value = ''
      break
  }
}

// ---------------------------------------------------------------------------
// 手动记账 / 编辑 / 删除 / 发票预览
// ---------------------------------------------------------------------------

function openManualEntry(): void {
  editingEntry.value = null
  editorOpen.value = true
}

function openEditEntry(entry: LedgerEntry): void {
  editingEntry.value = entry
  editorOpen.value = true
}

function closeEditor(): void {
  editorOpen.value = false
  editingEntry.value = null
}

function openViewer(entry: LedgerEntry): void {
  viewerEntry.value = entry
}

async function removeEntry(entry: LedgerEntry): Promise<void> {
  const label = entry.itemSummary || entry.category || '这笔账目'
  if (!window.confirm('确定删除「' + label + '」吗？')) return
  deleteError.value = ''
  try {
    await deleteLedgerEntry(entry.id)
    if (viewerEntry.value && viewerEntry.value.id === entry.id) viewerEntry.value = null
    await loadLedger()
  } catch (error) {
    deleteError.value = getErrorMessage(error, '删除失败，请稍后重试')
  }
}

function onEntrySaved(): void {
  void loadLedger()
}

onMounted(() => {
  void loadEmployees().catch(() => undefined)
  // D27：收入分类按企业行业以后端为准；接口失败时保留兜底三类
  void fetchLedgerCategories()
    .then((categories) => {
      ledgerCategories.value = categories
      ensureLedgerFilters()
    })
    .catch(() => undefined)
  applyRouteFilters()
})
</script>

<template>
  <div class="flex flex-col gap-4 md:gap-5">
    <Card>
      <template #title>
        <span class="hidden md:inline">账目明细</span>
      </template>
      <template #extra>
        <button
          type="button"
          class="flex items-center gap-1 rounded-full bg-primary-50 px-3 py-1.5 text-caption font-medium text-primary transition-colors hover:bg-primary/15"
          @click="openManualEntry"
        >
          <Plus :size="14" />
          手动记一笔
        </button>
      </template>

      <!-- 筛选区：桌面（≥ md）保持原有布局；手机端默认收起，只留收支方向和「筛选」按钮 -->
      <div class="flex flex-col gap-2.5" aria-label="台账筛选">
        <div class="flex flex-wrap items-center gap-2">
          <!-- 日期维度：手机端收进筛选面板；桌面端始终显示，并排在收支方向之前（与改动前同一行） -->
          <div
            id="ledger-filter-date"
            class="order-2 min-w-0 flex-wrap items-center gap-2 md:order-1"
            :class="filtersOpen ? 'flex' : 'hidden md:flex'"
          >
            <div class="flex rounded-full bg-bg p-0.5" role="group" aria-label="日期维度">
              <button
                v-for="option in [
                  { value: 'month', label: '按月' },
                  { value: 'year', label: '按年' },
                  { value: 'all', label: '全部' },
                  { value: 'range', label: '区间' },
                ] as const"
                :key="option.value"
                type="button"
                class="rounded-full px-3 py-1 text-caption transition-colors"
                :class="
                  dateMode === option.value
                    ? 'bg-card font-medium text-ink shadow-card'
                    : 'text-ink-3 hover:text-ink-2'
                "
                :aria-pressed="dateMode === option.value"
                @click="setDateMode(option.value)"
              >
                {{ option.label }}
              </button>
            </div>
            <input
              v-if="dateMode === 'month'"
              v-model="ledgerMonth"
              type="month"
              class="h-9 rounded-btn border border-line bg-bg px-2 text-secondary text-ink"
              aria-label="选择台账月份"
            />
            <select
              v-else-if="dateMode === 'year'"
              v-model="ledgerYear"
              class="h-9 rounded-btn border border-line bg-bg px-2 text-secondary text-ink"
              aria-label="选择台账年份"
            >
              <option v-for="year in ledgerYearOptions" :key="year" :value="year">
                {{ year }} 年
              </option>
            </select>
            <div v-else-if="dateMode === 'range'" class="flex flex-wrap items-center gap-1.5">
              <input
                v-model="rangeStart"
                type="date"
                class="h-9 rounded-btn border border-line bg-bg px-2 text-secondary text-ink"
                aria-label="区间开始日期"
              />
              <span class="text-caption text-ink-3">~</span>
              <input
                v-model="rangeEnd"
                type="date"
                class="h-9 rounded-btn border border-line bg-bg px-2 text-secondary text-ink"
                aria-label="区间结束日期"
              />
            </div>
            <span v-else class="text-caption text-ink-3">全部日期</span>
          </div>

          <!-- 收支方向始终可见；手机端与「筛选」按钮同一行，桌面端排在日期维度之后 -->
          <div class="order-1 flex min-w-0 items-center gap-2 md:order-2">
            <div class="flex rounded-full bg-bg p-0.5" role="group" aria-label="收支筛选">
              <button
                v-for="option in [
                  { value: 'all', label: '全部' },
                  { value: 'income', label: '收入' },
                  { value: 'expense', label: '支出' },
                ]"
                :key="option.value"
                type="button"
                class="rounded-full px-3 py-1 text-caption transition-colors"
                :class="
                  ledgerDirection === option.value
                    ? 'bg-card font-medium text-ink shadow-card'
                    : 'text-ink-3 hover:text-ink-2'
                "
                @click="ledgerDirection = option.value as DirectionFilter"
              >
                {{ option.label }}
              </button>
            </div>
            <button
              type="button"
              class="ml-auto flex shrink-0 items-center gap-1 rounded-full border px-3 py-1 text-caption transition-colors md:hidden"
              :class="
                filtersOpen
                  ? 'border-primary/40 bg-primary-50 text-primary'
                  : 'border-line bg-card text-ink-2 hover:bg-primary-50 hover:text-primary'
              "
              :aria-expanded="filtersOpen"
              aria-controls="ledger-filter-date ledger-filter-panel"
              @click="filtersOpen = !filtersOpen"
            >
              <SlidersHorizontal :size="14" aria-hidden="true" />
              筛选
              <span
                class="min-w-4 rounded-full px-1 text-center text-caption font-medium leading-4"
                :class="activeFilterCount > 0 ? 'bg-primary-500 text-white' : 'bg-bg text-ink-3'"
              >
                {{ activeFilterCount }}
              </span>
            </button>
          </div>
        </div>

        <!-- D33 折叠面板：< md 由「筛选」按钮控制，≥ md 始终展开；间距与改动前一致 -->
        <div
          id="ledger-filter-panel"
          class="flex-col gap-2.5"
          :class="filtersOpen ? 'flex' : 'hidden md:flex'"
        >
          <p v-if="rangeError" class="text-caption text-warn" role="alert">
            {{ rangeError }}
          </p>

          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-5">
            <select
              v-model="ledgerCategory"
              class="h-9 w-full rounded-btn border border-line bg-bg px-2 text-secondary text-ink focus:border-primary focus:outline-none"
              aria-label="按业务分类筛选台账"
            >
              <option value="">全部分类</option>
              <optgroup
                v-for="group in ledgerCategoryGroups"
                :key="group.label"
                :label="group.label"
              >
                <option v-for="option in group.options" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </optgroup>
            </select>
            <select
              v-if="reimbursementEnabled"
              v-model="ledgerExpenseDetailPath"
              class="h-9 w-full min-w-0 rounded-btn border border-line bg-bg px-2 text-secondary text-ink focus:border-primary focus:outline-none"
              aria-label="按报销明细筛选台账"
              data-expense-detail-filter
            >
              <option value="">全部报销明细</option>
              <option
                v-for="node in reimbursementFilterNodes"
                :key="node.path"
                :value="node.path"
              >
                {{ node.path }}
              </option>
            </select>
            <select
              v-model="ledgerSubject"
              class="h-9 w-full rounded-btn border border-line bg-bg px-2 text-secondary text-ink focus:border-primary focus:outline-none"
              aria-label="按准则科目筛选台账"
            >
              <option value="">全部科目</option>
              <optgroup
                v-for="group in ledgerSubjectGroups"
                :key="group.label"
                :label="group.label"
              >
                <option v-for="option in group.options" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </optgroup>
            </select>
            <input
              v-model="ledgerCounterparty"
              type="text"
              maxlength="120"
              placeholder="对方单位名称或税号（精确匹配）"
              class="h-9 w-full min-w-0 rounded-btn border border-line bg-bg px-2 text-secondary text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
              aria-label="按对方单位筛选台账"
            />
            <select
              v-if="employees.length > 0"
              :value="ledgerClaimant === null ? '' : String(ledgerClaimant)"
              class="h-9 w-full rounded-btn border border-line bg-bg px-2 text-secondary text-ink"
              aria-label="按报销人筛选"
              @change="ledgerClaimant = ($event.target as HTMLSelectElement).value ? Number(($event.target as HTMLSelectElement).value) : null"
            >
              <option value="">全部报销人</option>
              <option
                v-for="employee in employees"
                :key="employee.id"
                :value="String(employee.id)"
              >
                {{ employeeLabel(employee) }}
              </option>
            </select>
          </div>

          <div class="flex flex-wrap items-center gap-3">
            <label class="flex items-center gap-1.5 text-secondary text-ink-2">
              <input v-model="ledgerInvoiceOnly" type="checkbox" class="h-4 w-4 accent-primary" />
              只看发票
            </label>
            <button
              type="button"
              class="rounded-full border border-line bg-card px-3 py-1 text-caption text-ink-2 transition-colors hover:bg-primary-50 hover:text-primary"
              @click="clearFilters"
            >
              清空筛选
            </button>
          </div>

          <button
            type="button"
            class="h-10 w-full rounded-btn border border-line bg-card px-4 text-secondary font-medium text-ink-2 transition-colors hover:bg-primary-50 hover:text-primary md:hidden"
            @click="filtersOpen = false"
          >
            收起筛选
          </button>
        </div>
      </div>

      <!-- 筛选 chips：每项可单独移除 -->
      <div
        v-if="ledgerFilterChips.length > 0"
        class="mt-2 flex flex-wrap items-center gap-1.5"
        aria-label="台账筛选条件"
      >
        <button
          v-for="chip in ledgerFilterChips"
          :key="chip.key"
          type="button"
          class="flex items-center gap-1 rounded-full bg-primary-50 px-2.5 py-1 text-caption text-primary transition-colors hover:bg-primary/15"
          :aria-label="'移除筛选 ' + chip.label"
          @click="removeFilter(chip.key)"
        >
          {{ chip.label }}
          <X :size="12" aria-hidden="true" />
        </button>
      </div>

      <!-- D25/D28：当前筛选下的账目笔数与发票张数 -->
      <p class="mt-2 text-caption text-ink-3" data-ledger-count-text>
        共 {{ ledger.totals.count }} 笔
        <span class="mx-1">·</span>
        其中发票 {{ ledger.totals.invoice_count }} 张
      </p>

      <div class="mt-2 grid grid-cols-3 gap-2 rounded-btn bg-bg p-3 text-center">
        <div>
          <p class="text-caption text-ink-3">收入</p>
          <p class="mt-0.5 text-caption font-semibold leading-5 tabular-nums text-income sm:text-body">
            {{ formatMoney(ledger.totals.income) }}
          </p>
        </div>
        <div class="border-x border-line">
          <p class="text-caption text-ink-3">支出</p>
          <p class="mt-0.5 text-caption font-semibold leading-5 tabular-nums text-expense sm:text-body">
            {{ formatMoney(ledger.totals.expense) }}
          </p>
        </div>
        <div>
          <p class="text-caption text-ink-3">结余</p>
          <p class="mt-0.5 text-caption font-semibold leading-5 tabular-nums text-ink sm:text-body">
            {{ formatMoney(ledger.totals.balance) }}
          </p>
        </div>
      </div>

      <p
        v-if="deleteError"
        class="mt-2 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
        role="alert"
      >
        {{ deleteError }}
      </p>

      <div v-if="ledgerLoading" class="flex items-center justify-center gap-2 py-10 text-secondary text-ink-3">
        <LoaderCircle :size="16" class="animate-spin" aria-hidden="true" />
        正在加载台账…
      </div>
      <div v-else-if="ledgerError" class="flex flex-col items-center gap-3 py-10 text-center">
        <p class="text-secondary text-ink-2">{{ ledgerError }}</p>
        <button
          type="button"
          class="rounded-full border border-line bg-card px-4 py-1.5 text-caption text-ink-2 hover:bg-primary-50 hover:text-primary"
          @click="loadLedger"
        >
          重试
        </button>
      </div>
      <div
        v-else-if="ledger.entries.length === 0"
        class="flex flex-col items-center gap-2 py-10 text-center"
      >
        <template v-if="isDefaultMonthFilter">
          <ReceiptText :size="26" class="text-ink-3" aria-hidden="true" />
          <p class="text-secondary leading-6 text-ink-3">{{ Number(ledgerMonth.slice(5)) }} 月还没有账</p>
          <div class="mt-1 flex flex-wrap justify-center gap-2">
            <RouterLink
              to="/invoice"
              class="rounded-full bg-primary-500 px-4 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600"
            >
              上传发票
            </RouterLink>
            <button
              type="button"
              class="rounded-full border border-primary/40 px-4 py-1.5 text-caption font-medium text-primary transition-colors hover:bg-primary-50"
              @click="openManualEntry"
            >
              手动记一笔
            </button>
          </div>
          <button
            type="button"
            class="mt-1 text-caption text-primary transition-colors hover:text-primary-600 dark:text-primary-300"
            @click="previousMonth"
          >
            看 {{ Number(ledgerMonth.slice(5)) === 1 ? 12 : Number(ledgerMonth.slice(5)) - 1 }} 月
          </button>
        </template>
        <template v-else>
          <ReceiptText :size="26" class="text-ink-3" aria-hidden="true" />
          <p class="text-secondary leading-6 text-ink-3">没有符合条件的账目</p>
          <button
            type="button"
            class="mt-1 rounded-full bg-primary-500 px-4 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600"
            @click="clearFilters"
          >
            清空筛选
          </button>
        </template>
      </div>
      <!-- D36：列表用间距分组，不再依赖每一行的分隔线 -->
      <div v-else class="mt-1 space-y-1">
        <LedgerEntryRow
          v-for="entry in ledger.entries"
          :key="entry.id"
          :entry="entry"
          @view="openViewer"
          @edit="openEditEntry"
          @delete="removeEntry"
        />
      </div>
    </Card>

    <EntryEditDialog
      v-if="editorOpen"
      :entry="editingEntry"
      :categories="ledgerCategories"
      @close="closeEditor"
      @saved="onEntrySaved"
    />

    <InvoiceViewer v-if="viewerEntry" :entry="viewerEntry" @close="viewerEntry = null" />
  </div>
</template>
