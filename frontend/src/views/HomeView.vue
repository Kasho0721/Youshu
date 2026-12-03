<script setup lang="ts">
import type { EChartsOption } from 'echarts'
import {
  Calculator,
  CalendarDays,
  CreditCard,
  RefreshCw,
  Sparkles,
  TrendingUp,
  Wallet,
} from 'lucide-vue-next'
import { storeToRefs } from 'pinia'
import type { Component } from 'vue'
import { computed, defineAsyncComponent, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'

import { getUpcomingFilings } from '../api/filing'
import type { FilingCalendarItem } from '../api/filing'
import { ApiError } from '../api/http'
import { getLatestHealthReport, getMonthlyReport, severityLabel } from '../api/report'
import type {
  FindingAction,
  HealthFinding,
  HealthReport,
  MonthlyReport,
  Severity,
} from '../api/report'
import Card from '../components/Card.vue'
import StatCard from '../components/StatCard.vue'
import { useColorScheme } from '../composables/useColorScheme'
import { useAuthStore } from '../stores/auth'
import { getChartPalette } from '../theme/colors'

interface KpiItem {
  label: string
  icon: Component
  tone: 'primary' | 'teal' | 'warn' | 'violet' | 'income' | 'expense'
  amount: string
  trend: string | null
  trendLabel: string
}

// echarts 体积较大，首页图表异步加载，避免进入首屏主 chunk（FIX-7）
const EChart = defineAsyncComponent(() => import('../components/EChart.vue'))

const auth = useAuthStore()
const router = useRouter()
const { company } = storeToRefs(auth)
const { isDark } = useColorScheme()

const monthly = ref<MonthlyReport | null>(null)
const report = ref<HealthReport | null>(null)
const reminders = ref<FilingCalendarItem[]>([])
const loading = ref(true)
const refreshingSuggestions = ref(false)

const greeting = computed(() => {
  const hour = new Date().getHours()
  if (hour >= 5 && hour < 12) return '上午好'
  if (hour >= 12 && hour < 18) return '下午好'
  return '晚上好'
})

const shortName = computed(() => company.value?.short_name || company.value?.name || '老板')
const fullName = computed(() => company.value?.name ?? '')
const taxpayerLabel = computed(() =>
  company.value?.taxpayer_type === 'general' ? '一般纳税人' : '小规模纳税人',
)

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

function toWanText(value: number): string {
  if (!Number.isFinite(value)) return '—'
  return (value / 10000).toFixed(2)
}

function monthLabel(month: string): string {
  const text = (month || '').trim()
  if (!text) return ''
  const parts = text.split('-')
  if (parts.length >= 2) return String(Number(parts[1])) + '月'
  return text
}

const monthPoints = computed(() => monthly.value?.months ?? [])
const currentPoint = computed(() =>
  monthPoints.value.length > 0 ? monthPoints.value[monthPoints.value.length - 1] : null,
)
const previousPoint = computed(() =>
  monthPoints.value.length > 1 ? monthPoints.value[monthPoints.value.length - 2] : null,
)

/** 今年以来预估税费（增值税及附加 + 企业所得税，估算）；旧后端无 year_to_date 时回退 total */
const estimatedTax = computed(() => {
  const estimate = report.value?.taxEstimate
  if (!estimate) return Number.NaN
  const yearTotal = estimate.yearToDate?.total
  if (typeof yearTotal === 'number' && Number.isFinite(yearTotal)) return yearTotal
  const total = estimate.total
  return typeof total === 'number' && Number.isFinite(total) ? total : Number.NaN
})

const kpiItems = computed<KpiItem[]>(() => {
  const current = currentPoint.value
  const previous = previousPoint.value
  return [
    {
      label: '本月收入',
      icon: Wallet,
      tone: 'income',
      amount: current ? formatMoney(current.income) : '—',
      trend: previous ? formatMoney(previous.income) : null,
      trendLabel: '上月',
    },
    {
      label: '本月支出',
      icon: CreditCard,
      tone: 'expense',
      amount: current ? formatMoney(current.expense) : '—',
      trend: previous ? formatMoney(previous.expense) : null,
      trendLabel: '上月',
    },
    {
      label: '本月利润',
      icon: TrendingUp,
      tone: 'warn',
      amount: current ? formatMoney(current.profit) : '—',
      trend: previous ? formatMoney(previous.profit) : null,
      trendLabel: '上月',
    },
    {
      label: '预估税费（今年以来）',
      icon: Calculator,
      tone: 'violet',
      amount: Number.isFinite(estimatedTax.value) ? formatMoney(estimatedTax.value) : '—',
      // 用空白 trend 让 StatCard 只展示口径说明、不出现无意义的「—」
      trend: ' ',
      trendLabel: '含增值税及附加、企业所得税（估算）',
    },
  ]
})

const hasTrendData = computed(() => monthPoints.value.length > 0)

const trendOption = computed<EChartsOption>(() => {
  // 系统主题切换时 isDark 变化，这里重新读取 CSS 变量（ECharts 需要真实色值）
  void isDark.value
  const palette = getChartPalette()
  const points = monthPoints.value.slice(-6)
  return {
    tooltip: {
      trigger: 'axis',
      ...palette.tooltip,
    },
    legend: {
      data: ['收入', '支出'],
      right: 0,
      top: 0,
      itemWidth: 10,
      itemHeight: 10,
      textStyle: { fontSize: 12, color: palette.text },
    },
    grid: { left: 8, right: 12, top: 36, bottom: 0, containLabel: true },
    xAxis: {
      type: 'category',
      data: points.map((point) => monthLabel(point.month)),
      boundaryGap: false,
      axisLine: { lineStyle: { color: palette.grid } },
      axisTick: { show: false },
      axisLabel: { color: palette.axis, fontSize: 12 },
    },
    yAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: palette.grid } },
      axisLabel: { color: palette.axis, fontSize: 12 },
    },
    series: [
      {
        name: '收入',
        type: 'line',
        smooth: false,
        symbolSize: 6,
        data: points.map((point) => Number((point.income / 10000).toFixed(2))),
        lineStyle: { color: palette.income, width: 2 },
        itemStyle: { color: palette.income },
        areaStyle: { color: palette.income, opacity: 0.1 },
        label: {
          show: true,
          position: 'top',
          color: palette.income,
          fontSize: 10,
          formatter: (params: { dataIndex?: number; value?: unknown }) =>
            // 只标最后一个点，且为 0 时不标（当月无数据时两条 0.00 会叠在一起）
            params.dataIndex === points.length - 1 && Number(params.value) !== 0
              ? toWanText(Number(params.value) * 10000)
              : '',
        },
      },
      {
        name: '支出',
        type: 'line',
        smooth: false,
        symbolSize: 6,
        data: points.map((point) => Number((point.expense / 10000).toFixed(2))),
        lineStyle: { color: palette.expense, width: 2 },
        itemStyle: { color: palette.expense },
        areaStyle: { color: palette.expense, opacity: 0.08 },
        label: {
          show: true,
          position: 'bottom',
          color: palette.expense,
          fontSize: 10,
          formatter: (params: { dataIndex?: number; value?: unknown }) =>
            // 只标最后一个点，且为 0 时不标（当月无数据时两条 0.00 会叠在一起）
            params.dataIndex === points.length - 1 && Number(params.value) !== 0
              ? toWanText(Number(params.value) * 10000)
              : '',
        },
      },
    ],
  }
})

function isOverdue(reminder: FilingCalendarItem): boolean {
  return reminder.overdue || (reminder.daysLeft !== null && reminder.daysLeft < 0)
}

function sortByUrgency(items: FilingCalendarItem[]): FilingCalendarItem[] {
  return items.slice().sort((a, b) => {
    const aOverdue = isOverdue(a) ? 0 : 1
    const bOverdue = isOverdue(b) ? 0 : 1
    if (aOverdue !== bOverdue) return aOverdue - bOverdue
    const aDays = a.daysLeft === null ? Number.MAX_SAFE_INTEGER : a.daysLeft
    const bDays = b.daysLeft === null ? Number.MAX_SAFE_INTEGER : b.daysLeft
    return aDays - bDays
  })
}

function countdownText(reminder: FilingCalendarItem): string {
  if (isOverdue(reminder)) {
    return reminder.daysLeft === null
      ? '已逾期'
      : '已逾期 ' + Math.abs(reminder.daysLeft) + ' 天'
  }
  if (reminder.daysLeft === null) return reminder.dueDate ? '待确认' : '待更新'
  if (reminder.daysLeft === 0) return '今天截止'
  return '剩余 ' + reminder.daysLeft + ' 天'
}

function countdownClass(reminder: FilingCalendarItem, highlighted: boolean): string {
  if (isOverdue(reminder)) return 'text-danger'
  return highlighted ? 'text-warn' : 'text-ink-2'
}

function reminderRowClass(reminder: FilingCalendarItem, index: number): string {
  // 逾期最紧急：第一张卡用红色告警底；否则最近一条用 warn-50 高亮
  if (isOverdue(reminder)) return 'bg-danger-50'
  return index === 0 ? 'bg-warn-50' : 'bg-bg'
}

function reminderIconClass(reminder: FilingCalendarItem, index: number): string {
  if (isOverdue(reminder)) return 'text-danger'
  return index === 0 ? 'text-warn' : 'text-ink-3'
}

const aiSuggestions = computed<HealthFinding[]>(() => {
  const findings = (report.value?.findings ?? []).filter((finding) => finding.action?.route !== '/calendar')
  const important = findings.filter((finding) => finding.severity !== 'info')
  const info = findings.filter((finding) => finding.severity === 'info')
  return important.concat(info).slice(0, 3)
})

function severityChipClass(severity: Severity): string {
  if (severity === 'high') return 'bg-danger-50 text-danger'
  if (severity === 'medium') return 'bg-caution-50 text-caution'
  if (severity === 'low') return 'bg-success-50 text-success'
  return 'bg-primary-50 text-primary'
}

function severityDotClass(severity: Severity): string {
  if (severity === 'high') return 'bg-danger-500'
  if (severity === 'medium') return 'bg-caution-500'
  if (severity === 'low') return 'bg-success-500'
  return 'bg-primary'
}

function goAction(action: FindingAction): void {
  void router.push({ path: action.route, query: action.query })
}

async function loadMonthly(): Promise<void> {
  try {
    monthly.value = await getMonthlyReport(6)
  } catch {
    monthly.value = null
  }
}

async function loadReport(): Promise<void> {
  try {
    report.value = await getLatestHealthReport()
  } catch (error) {
    report.value = null
    if (!(error instanceof ApiError && error.status === 404)) {
      // 首页对报告加载失败保持静默，页面其余内容照常展示
    }
  }
}

async function loadReminders(): Promise<void> {
  try {
    // 近 30 天未申报事项（含超过截止日 60 天内的逾期项）；已申报会被后端过滤
    reminders.value = sortByUrgency(await getUpcomingFilings(30))
  } catch {
    reminders.value = []
  }
}

async function refreshSuggestions(): Promise<void> {
  if (refreshingSuggestions.value) return
  refreshingSuggestions.value = true
  try {
    await loadReport()
  } finally {
    refreshingSuggestions.value = false
  }
}

onMounted(() => {
  void Promise.all([loadMonthly(), loadReport(), loadReminders()]).then(() => {
    loading.value = false
  })
})
</script>

<template>
  <!--
    D41 留白：组与组之间（问候 / 指标 / 趋势与申报 / 建议）用 32–40px，
    组内卡片之间 12–20px，保证「组外间距 > 组内间距」。
  -->
  <div class="flex flex-col gap-8 md:gap-10">
    <!-- 问候 + 企业全称 + 纳税人类型 pill -->
    <section class="flex flex-col gap-2">
      <h1 class="text-2xl font-semibold text-ink md:text-page-title">
        {{ greeting }}，{{ shortName }}
      </h1>
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
        <p v-if="fullName" class="text-secondary text-ink-2">{{ fullName }}</p>
        <span
          class="inline-flex items-center rounded-full bg-primary-50 px-3 py-0.5 text-caption font-medium text-primary"
        >
          {{ taxpayerLabel }}
        </span>
      </div>
    </section>

    <!-- 4 个经营指标卡：本月真实数据 + 上月金额 -->
    <!-- 768~1023px 内容区较窄，4 列会把金额挤到溢出，这里 2×2 排列到 lg 起再 4 列 -->
    <section aria-label="本月经营指标" class="grid grid-cols-2 gap-3 md:gap-5 lg:grid-cols-4">
      <StatCard
        v-for="item in kpiItems"
        :key="item.label"
        :label="item.label"
        :icon="item.icon"
        :tone="item.tone"
        :amount="loading ? '—' : item.amount"
        :trend="item.trend"
        :trend-label="item.trendLabel"
      />
    </section>

    <!-- 收支趋势 + 近期申报提醒 -->
    <div class="grid grid-cols-1 gap-8 md:gap-10 lg:grid-cols-3 lg:gap-5">
      <Card title="收支趋势" class="lg:col-span-2">
        <template #extra>
          <span class="text-caption text-ink-3">单位：万元</span>
        </template>
        <div v-if="!hasTrendData" class="flex flex-col items-center gap-2 py-10 text-center">
          <p class="text-secondary text-ink-3">还没有账目，拍张发票试试吧</p>
          <RouterLink
            to="/invoice"
            class="rounded-full bg-primary-500 px-4 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600"
          >
            去记账
          </RouterLink>
        </div>
        <EChart v-else :option="trendOption" height="240px" aria-label="近 6 个月收支趋势" />
      </Card>

      <Card title="近期申报提醒">
        <template #extra>
          <RouterLink to="/calendar" class="text-caption text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300">
            查看全部 &gt;
          </RouterLink>
        </template>
        <div v-if="reminders.length === 0" class="py-10 text-center text-secondary text-ink-3">
          暂无近期申报提醒
        </div>
        <div v-else class="flex flex-col gap-2.5">
          <div
            v-for="(item, index) in reminders.slice(0, 3)"
            :key="item.key"
            class="relative flex items-center gap-3 rounded-btn px-3 py-3"
            :class="reminderRowClass(item, index)"
          >
            <span
              v-if="index === 0"
              class="absolute inset-y-2 left-0 w-[3px] rounded-full"
              :class="isOverdue(item) ? 'bg-danger-500' : 'bg-warn-500'"
              aria-hidden="true"
            />
            <span
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-card"
              :class="reminderIconClass(item, index)"
            >
              <CalendarDays :size="18" />
            </span>
            <span class="min-w-0 flex-1">
              <span class="block truncate text-secondary font-medium text-ink">
                {{ item.taxName }}
              </span>
              <span class="block truncate text-caption text-ink-3">
                {{ item.periodLabel || '申报期' }}
                <template v-if="item.dueDate"> · 截止 {{ item.dueDate }}</template>
              </span>
            </span>
            <span
              class="shrink-0 whitespace-nowrap text-caption font-medium"
              :class="countdownClass(item, index === 0)"
            >
              {{ countdownText(item) }}
            </span>
          </div>
        </div>
      </Card>
    </div>

    <!-- 提醒（来自最新报告） -->
    <section aria-label="提醒">
      <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
        <h2 class="text-card-title text-ink">提醒</h2>
        <div class="flex items-center gap-3">
          <RouterLink
            to="/report"
            class="text-caption text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
          >
            查看全部 &gt;
          </RouterLink>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-card hover:text-primary"
            aria-label="刷新提醒"
            title="刷新"
            :disabled="refreshingSuggestions"
            @click="refreshSuggestions"
          >
            <RefreshCw
              :size="15"
              :class="refreshingSuggestions ? 'animate-spin' : ''"
            />
          </button>
        </div>
      </div>

      <div
        v-if="!report"
        class="flex flex-col items-start gap-4 rounded-card bg-card p-5 shadow-card md:flex-row md:items-center"
      >
        <span
          class="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-primary-50 text-primary"
        >
          <Sparkles :size="20" />
        </span>
        <div class="min-w-0 flex-1">
          <p class="text-body font-medium text-ink">还没有提醒</p>
        </div>
        <RouterLink
          to="/report"
          class="shrink-0 rounded-btn bg-primary-500 px-4 py-2 text-secondary font-medium text-white transition-colors hover:bg-primary-600"
        >
          去生成
        </RouterLink>
      </div>

      <div
        v-else-if="aiSuggestions.length === 0"
        class="rounded-card bg-card p-5 text-secondary text-ink-3 shadow-card"
      >
        暂时没有要处理的事
      </div>

      <Card v-else class="min-w-0">
        <ul class="divide-y divide-line">
          <li
            v-for="suggestion in aiSuggestions"
            :key="suggestion.id || suggestion.title"
            class="flex min-w-0 items-center gap-2.5 py-2.5 first:pt-0 last:pb-0"
          >
            <span
              class="flex w-16 shrink-0 items-center justify-center gap-1 rounded-full py-0.5 text-caption font-medium"
              :class="severityChipClass(suggestion.severity)"
            >
              <span class="h-1.5 w-1.5 rounded-full" :class="severityDotClass(suggestion.severity)" />
              {{ severityLabel(suggestion.severity) }}
            </span>
            <p class="min-w-0 flex-1 break-words text-secondary font-medium text-ink">{{ suggestion.title }}</p>
            <button
              v-if="suggestion.action"
              type="button"
              class="max-w-[35%] shrink-0 break-words text-right text-caption font-medium text-primary transition-colors hover:text-primary-600 dark:text-primary-300 dark:hover:text-primary-300"
              @click="goAction(suggestion.action)"
            >
              {{ suggestion.action.label }} &gt;
            </button>
          </li>
        </ul>
      </Card>
    </section>
  </div>
</template>
