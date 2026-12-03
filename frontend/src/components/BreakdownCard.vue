<script setup lang="ts">
import { CircleAlert, LoaderCircle } from 'lucide-vue-next'
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'

import {
  getBreakdownReport,
} from '../api/report'
import type {
  BreakdownDirection,
  BreakdownDimension,
  BreakdownItem,
  BreakdownLevel,
  BreakdownReport,
} from '../api/report'
import { countLabel } from '../utils/countLabel'
import Card from './Card.vue'

/**
 * D18：经营报表「收支统计」卡片。
 *
 * - 收入 / 支出两个 tab；按分类 / 按对方单位两个维度；
 * - 本月 / 本季 / 今年 / 近 12 个月；
 * - 表格：名称、口径金额、占比条、笔数；顶部合计 + basis 说明；
 * - 点击行跳转台账并带上 direction + category/counterparty（未填写对方单位用 counterparty_empty），
 *   以及统计使用的 start/end 日期区间；
 * - 手机 375：行内堆叠、长名称省略（title 保留全名），无横向滚动。
 */
type RangeKey = 'month' | 'quarter' | 'year' | 'last12'

interface RangeOption {
  key: RangeKey
  label: string
}

const DIRECTION_TABS: { value: BreakdownDirection; label: string }[] = [
  { value: 'income', label: '收入' },
  { value: 'expense', label: '支出' },
]
const DIMENSION_TABS: { value: BreakdownDimension; label: string }[] = [
  { value: 'category', label: '按分类' },
  { value: 'subject', label: '按科目' },
  { value: 'counterparty', label: '按对方单位' },
  { value: 'expense_detail', label: '按报销明细' },
]
const EXPENSE_DETAIL_LEVELS: { value: BreakdownLevel; label: string }[] = [
  { value: '1', label: '一级' },
  { value: '2', label: '二级' },
  { value: 'leaf', label: '明细' },
]
const RANGE_OPTIONS: RangeOption[] = [
  { key: 'month', label: '本月' },
  { key: 'quarter', label: '本季' },
  { key: 'year', label: '今年' },
  { key: 'last12', label: '近 12 个月' },
]

const props = defineProps<{
  /** D31：企业启用报销明细后才显示「按报销明细」维度 */
  reimbursementEnabled?: boolean
}>()

const router = useRouter()
const direction = ref<BreakdownDirection>('expense')
const dimension = ref<BreakdownDimension>('category')
const range = ref<RangeKey>('month')
const expenseDetailLevel = ref<BreakdownLevel>('2')
const showExpenseDetailDimension = computed(
  () => props.reimbursementEnabled === true && direction.value === 'expense',
)
const report = ref<BreakdownReport | null>(null)
const loading = ref(false)
const error = ref('')
let requestToken = 0

function pad(value: number): string {
  return String(value).padStart(2, '0')
}

function isoDate(date: Date): string {
  return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate())
}

function firstOfMonth(year: number, monthIndex: number): string {
  return isoDate(new Date(year, monthIndex, 1))
}

function lastOfMonth(year: number, monthIndex: number): string {
  return isoDate(new Date(year, monthIndex + 1, 0))
}

function rangeDates(key: RangeKey): { start: string; end: string } {
  const now = new Date()
  const year = now.getFullYear()
  if (key === 'month') {
    return { start: firstOfMonth(year, now.getMonth()), end: lastOfMonth(year, now.getMonth()) }
  }
  if (key === 'quarter') {
    const quarterStart = Math.floor(now.getMonth() / 3) * 3
    return { start: firstOfMonth(year, quarterStart), end: lastOfMonth(year, quarterStart + 2) }
  }
  if (key === 'year') {
    return { start: firstOfMonth(year, 0), end: lastOfMonth(year, 11) }
  }
  // 近 12 个月：含当前月，共 12 个自然月
  return { start: firstOfMonth(year, now.getMonth() - 11), end: lastOfMonth(year, now.getMonth()) }
}

async function load(): Promise<void> {
  const token = ++requestToken
  loading.value = true
  error.value = ''
  try {
    const dates = rangeDates(range.value)
    const data = await getBreakdownReport({
      direction: direction.value,
      dimension: dimension.value,
      start: dates.start,
      end: dates.end,
      limit: dimension.value === 'counterparty' ? 10 : undefined,
      level:
        dimension.value === 'expense_detail' ? expenseDetailLevel.value : undefined,
    })
    if (token !== requestToken) return
    report.value = data
  } catch {
    if (token !== requestToken) return
    report.value = null
    error.value = '收支统计加载失败，请稍后重试'
  } finally {
    if (token === requestToken) loading.value = false
  }
}

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '—'
  return (
    '¥' +
    Math.abs(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

function countText(value: number): number {
  return Number.isFinite(value) ? Math.round(value) : 0
}

/** D25/D28：一行全是发票时称「张」，否则称「笔」（规则在 utils/countLabel.ts）。 */
function countUnit(item: BreakdownItem): string {
  return countLabel(item.count, item.invoice_count)
}

function sharePercent(item: BreakdownItem): string {
  if (!Number.isFinite(item.share)) return '—'
  return (Math.max(0, item.share) * 100).toFixed(1) + '%'
}

function shareWidth(item: BreakdownItem): string {
  if (!Number.isFinite(item.share)) return '0%'
  return Math.min(100, Math.max(0, item.share * 100)).toFixed(1) + '%'
}

function totalShareWidth(): string {
  const value = report.value
  if (!value || !Number.isFinite(value.total) || value.total <= 0) return '0%'
  const others = value.others && Number.isFinite(value.others.amount) ? value.others.amount : 0
  return Math.min(100, Math.max(0, (others / value.total) * 100)).toFixed(1) + '%'
}

function othersText(value: BreakdownReport['others']): string {
  if (!value) return ''
  return '其他 ' + countText(value.count) + ' 笔'
}

function openFiltered(item: BreakdownItem): void {
  const value = report.value
  if (!value) return
  const query: Record<string, string> = {
    // D30：台账已拆成独立页面，不再带 tab=ledger
    direction: direction.value,
  }
  if (dimension.value === 'category') {
    query.category = item.name
  } else if (dimension.value === 'subject') {
    query.subject = item.name
  } else if (dimension.value === 'expense_detail') {
    if (item.name !== '未填写报销明细') {
      // 一级/二级是前缀；末级是精确路径（台账两种语义都支持）
      if (expenseDetailLevel.value === 'leaf') query.expense_detail = item.name
      else query.expense_detail_prefix = item.name
    }
  } else if (item.name === '未填写对方单位') {
    query.counterparty_empty = '1'
  } else {
    query.counterparty = item.name
  }
  // 台账按统计的同一日期区间过滤，保证列表与卡片合计一致（本月/本季/今年/近 12 个月）
  if (value.start && value.end) {
    query.start = value.start
    query.end = value.end
  }
  void router.push({ path: '/ledger', query })
}

const emptyText = computed(
  () => '这个范围内还没有' + (direction.value === 'income' ? '收入' : '支出') + '记录',
)

const hasItems = computed(() => {
  const value = report.value
  if (!value) return false
  return value.items.length > 0 || countText(value.others.count) > 0
})

watch([direction, dimension, range, expenseDetailLevel], () => {
  if (dimension.value === 'expense_detail' && !showExpenseDetailDimension.value) {
    dimension.value = 'category'
    return
  }
  void load()
})

watch(showExpenseDetailDimension, (visible) => {
  if (!visible && dimension.value === 'expense_detail') dimension.value = 'category'
})

onMounted(() => {
  void load()
})
</script>

<template>
  <Card title="收支统计" class="min-w-0">
    <template #extra>
      <span class="text-caption text-ink-3">{{ RANGE_OPTIONS.find((item) => item.key === range)?.label }}</span>
    </template>

    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex rounded-full bg-bg p-0.5" role="tablist" aria-label="收支统计方向">
        <button
          v-for="option in DIRECTION_TABS"
          :key="option.value"
          type="button"
          role="tab"
          :aria-selected="direction === option.value"
          class="rounded-full px-3 py-1 text-caption transition-colors"
          :class="
            direction === option.value
              ? option.value === 'income'
                ? 'bg-income-50 font-medium text-income'
                : 'bg-expense-50 font-medium text-expense'
              : 'text-ink-3 hover:text-ink-2'
          "
          @click="direction = option.value"
        >
          {{ option.label }}
        </button>
      </div>

      <div class="flex flex-wrap rounded-full bg-bg p-0.5" role="group" aria-label="统计维度">
        <template v-for="option in DIMENSION_TABS" :key="option.value">
          <button
            v-if="option.value !== 'expense_detail' || showExpenseDetailDimension"
            type="button"
            class="rounded-full px-3 py-1 text-caption transition-colors"
            :class="
              dimension === option.value
                ? 'bg-card font-medium text-ink shadow-card'
                : 'text-ink-3 hover:text-ink-2'
            "
            @click="dimension = option.value"
          >
            {{ option.label }}
          </button>
        </template>
      </div>
    </div>

    <!-- 范围 chips -->
    <div class="mt-2 flex flex-wrap gap-1.5" role="group" aria-label="统计范围">
      <button
        v-for="option in RANGE_OPTIONS"
        :key="option.key"
        type="button"
        class="rounded-full border px-2.5 py-1 text-caption transition-colors"
        :class="
          range === option.key
            ? 'border-primary/40 bg-primary-50 font-medium text-primary'
            : 'border-line bg-card text-ink-3 hover:text-ink-2'
        "
        @click="range = option.key"
      >
        {{ option.label }}
      </button>
    </div>

    <!-- D31：报销明细维度的层级（一级 / 二级 / 明细，默认二级） -->
    <div
      v-if="dimension === 'expense_detail'"
      class="mt-2 flex flex-wrap items-center gap-1.5"
      role="group"
      aria-label="报销明细层级"
    >
      <span class="text-caption text-ink-3">层级</span>
      <button
        v-for="option in EXPENSE_DETAIL_LEVELS"
        :key="option.value"
        type="button"
        class="rounded-full border px-2.5 py-1 text-caption transition-colors"
        :class="
          expenseDetailLevel === option.value
            ? 'border-primary/40 bg-primary-50 font-medium text-primary'
            : 'border-line bg-card text-ink-3 hover:text-ink-2'
        "
        @click="expenseDetailLevel = option.value"
      >
        {{ option.label }}
      </button>
    </div>

    <div v-if="loading" class="flex items-center justify-center gap-2 py-10 text-secondary text-ink-3">
      <LoaderCircle :size="16" class="animate-spin" aria-hidden="true" />
      正在统计…
    </div>

    <div v-else-if="error" class="flex flex-col items-center gap-2 py-8 text-center">
      <CircleAlert :size="20" class="text-warn" aria-hidden="true" />
      <p class="text-secondary text-ink-2">{{ error }}</p>
      <button
        type="button"
        class="rounded-full border border-line px-3 py-1 text-caption text-ink-2 hover:bg-bg"
        @click="load"
      >
        重试
      </button>
    </div>

    <template v-else-if="report && hasItems">
      <div class="mt-3 flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <span class="text-caption text-ink-3">
          合计
          <span class="ml-1 text-caption text-ink-3">· {{ countText(report.count) }} 笔</span>
        </span>
        <span
          class="text-card-title tabular-nums"
          :class="direction === 'income' ? 'text-income' : 'text-expense'"
        >
          {{ formatMoney(report.total) }}
        </span>
      </div>
      <p v-if="report.basis" class="mt-1 text-caption leading-5 text-ink-3">{{ report.basis }}</p>

      <!-- 桌面表头（手机隐藏，行内已包含全部信息） -->
      <div
        class="mt-2 hidden grid-cols-[minmax(0,1fr)_110px_minmax(140px,1fr)_56px] items-center gap-x-3 border-b border-line pb-1.5 text-caption text-ink-3 md:grid"
      >
        <span>名称</span>
        <span class="text-right">金额</span>
        <span>占比</span>
        <span class="text-right">笔数</span>
      </div>

      <div class="flex flex-col">
        <button
          v-for="item in report.items"
          :key="item.name"
          type="button"
          class="grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 border-b border-line py-2.5 text-left transition-colors last:border-b-0 hover:bg-bg/70 md:grid-cols-[minmax(0,1fr)_110px_minmax(140px,1fr)_56px]"
          :aria-label="'查看' + item.name + '在台账中的记录'"
          @click="openFiltered(item)"
        >
          <span class="min-w-0 truncate text-body text-ink" :title="item.name">{{ item.name }}</span>
          <span class="shrink-0 text-right text-body tabular-nums text-ink md:order-none">
            {{ formatMoney(item.amount) }}
          </span>
          <span class="col-span-2 flex items-center gap-2 md:col-span-1">
            <span class="h-1.5 flex-1 overflow-hidden rounded-full bg-bg">
              <span
                class="block h-full rounded-full"
                :class="direction === 'income' ? 'bg-income' : 'bg-expense'"
                :style="{ width: shareWidth(item) }"
              />
            </span>
            <span class="w-12 shrink-0 text-right text-caption tabular-nums text-ink-3">
              {{ sharePercent(item) }}
            </span>
            <span class="w-12 shrink-0 text-right text-caption text-ink-3 md:hidden">
              {{ countUnit(item) }}
            </span>
          </span>
          <span class="hidden text-right text-caption tabular-nums text-ink-3 md:block">
            {{ countUnit(item) }}
          </span>
        </button>

        <div
          v-if="report.others && countText(report.others.count) > 0"
          class="grid w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 py-2.5 text-caption text-ink-3 md:grid-cols-[minmax(0,1fr)_110px_minmax(140px,1fr)_56px]"
        >
          <span class="min-w-0 truncate" :title="othersText(report.others)">{{ othersText(report.others) }}</span>
          <span class="shrink-0 text-right tabular-nums">{{ formatMoney(report.others.amount) }}</span>
          <span class="col-span-2 flex items-center gap-2 md:col-span-1">
            <span class="h-1.5 flex-1 overflow-hidden rounded-full bg-bg">
              <span class="block h-full rounded-full bg-ink-3/40" :style="{ width: totalShareWidth() }" />
            </span>
            <span class="w-12 shrink-0 text-right tabular-nums">{{ Number.isFinite(report.total) && report.total > 0 ? ((report.others.amount / report.total) * 100).toFixed(1) + '%' : '—' }}</span>
          </span>
          <span class="hidden text-right tabular-nums md:block">{{ countText(report.others.count) }} 笔</span>
        </div>
      </div>
    </template>

    <div v-else class="flex flex-col items-center gap-2 py-10 text-center">
      <p class="text-secondary leading-6 text-ink-3">{{ emptyText }}</p>
    </div>
  </Card>
</template>
