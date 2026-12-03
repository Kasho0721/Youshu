<script setup lang="ts">
import type { EChartsOption } from 'echarts'
import {
  ChevronRight,
  Bell,
  CircleAlert,
  LoaderCircle,
  RefreshCw,
  ShieldAlert,
  Sparkles,
} from 'lucide-vue-next'
import { storeToRefs } from 'pinia'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { getKnowledgeDoc } from '../api/chat'
import { ApiError, getErrorMessage } from '../api/http'
import {
  getLatestHealthReport,
  getMonthlyReport,
  runHealthCheck,
  severityLabel,
  severityRank,
} from '../api/report'
import type {
  FindingAction,
  HealthFinding,
  HealthReport,
  MonthlyReport,
  Severity,
} from '../api/report'
import BreakdownCard from '../components/BreakdownCard.vue'
import Card from '../components/Card.vue'
import EChart from '../components/EChart.vue'
import PolicyDrawer from '../components/PolicyDrawer.vue'
import StreamText from '../components/StreamText.vue'
import { useColorScheme } from '../composables/useColorScheme'
import { useAuthStore } from '../stores/auth'
import { getChartPalette } from '../theme/colors'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()
const { company } = storeToRefs(auth)
const { isDark } = useColorScheme()

/**
 * D39：ECharts / SVG 需要真实色值，系统主题翻转后重新读取 CSS 变量。
 * 所有图表 option 与环图颜色都通过这个 computed 消费，isDark 变化即触发重算。
 */
const palette = computed(() => {
  void isDark.value
  return getChartPalette()
})

const report = ref<HealthReport | null>(null)
const monthly = ref<MonthlyReport | null>(null)
const loading = ref(true)
const running = ref(false)
const healthError = ref('')
const monthlyError = ref('')
const activeDocId = ref<string | null>(null)
const rangeMonths = ref(6)
const policyTitles = ref<Record<string, string>>({})

// 环图沿用 D38 的配色顺序：4 个图表系列色 + violet / warn-500 / success
const DONUT_COLORS = computed(() => {
  const p = palette.value
  return [...p.series, p.violet, p.warn500, p.income]
})

const SEVERITY_ORDER: Record<Severity, number> = { high: 0, medium: 1, low: 2, info: 3 }

// FIX-4：提醒/税额判断依赖的企业资料字段（与设置页 CTA 保持一致）
const PROFILE_FIELDS = [
  { key: 'tax_id', label: '统一社会信用代码' },
  { key: 'industry', label: '所属行业' },
  { key: 'employee_count', label: '从业人数' },
  { key: 'total_assets', label: '资产总额' },
] as const

type ProfileFieldKey = (typeof PROFILE_FIELDS)[number]['key']

function isProfileFieldMissing(key: ProfileFieldKey): boolean {
  const value = company.value
  if (!value) return false
  switch (key) {
    case 'tax_id':
      return !(value.tax_id ?? '').trim()
    case 'industry':
      return !(value.industry ?? '').trim()
    case 'employee_count':
      return value.employee_count === null || value.employee_count === undefined
    case 'total_assets':
      return value.total_assets === null || value.total_assets === undefined
    default:
      return false
  }
}

const missingProfileFields = computed(() =>
  PROFILE_FIELDS.filter((field) => isProfileFieldMissing(field.key)),
)
const missingProfileLabels = computed(() => missingProfileFields.value.map((field) => field.label))
const firstMissingProfileField = computed(() => missingProfileFields.value[0]?.key ?? null)
const setupLink = computed(() => {
  const query: Record<string, string> = { from: route.fullPath }
  if (firstMissingProfileField.value) query.focus = firstMissingProfileField.value
  return { path: '/setup', query }
})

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

function toWan(value: number): number {
  return Number.isFinite(value) ? value / 10000 : 0
}

function toWanText(value: number): string {
  return toWan(value).toFixed(2)
}

function monthLabel(month: string): string {
  const text = (month || '').trim()
  if (!text) return ''
  const parts = text.split('-')
  if (parts.length >= 2) return String(Number(parts[1])) + '月'
  return text
}

function formatDateTime(value: string): string {
  if (!value) return '—'
  const hasZone = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(value)
  const timestamp = Date.parse(hasZone ? value : value + 'Z')
  if (Number.isNaN(timestamp)) return value
  const date = new Date(timestamp)
  const pad = (input: number): string => String(input).padStart(2, '0')
  return (
    date.getFullYear() +
    '-' +
    pad(date.getMonth() + 1) +
    '-' +
    pad(date.getDate()) +
    ' ' +
    pad(date.getHours()) +
    ':' +
    pad(date.getMinutes())
  )
}

const hasReport = computed(() => report.value !== null)
const insufficient = computed(() => report.value?.status === 'insufficient_data')
// 得分与等级（D41：用户要求保留分数，文案不再用「体检」「健康」）
const score = computed<number | null>(() => report.value?.score ?? null)
const grade = computed(() => report.value?.grade || '—')
const ringCircumference = 2 * Math.PI * 52
const ringDash = computed(() => {
  const value = score.value
  if (value === null) return '0 ' + ringCircumference
  return (Math.max(0, Math.min(100, value)) / 100) * ringCircumference + ' ' + ringCircumference
})
const ringColor = computed(() => {
  const value = score.value
  const p = palette.value
  if (value === null) return p.grid
  if (value >= 90) return p.income
  if (value >= 75) return p.primary
  if (value >= 60) return p.warn500
  return p.expense
})
const gradePillClass = computed(() => {
  const value = score.value
  if (value === null) return 'bg-bg text-ink-3'
  if (value >= 90) return 'bg-success-50 text-success'
  if (value >= 75) return 'bg-primary-50 text-primary'
  if (value >= 60) return 'bg-warn-50 text-warn'
  return 'bg-danger-50 text-danger'
})

const MISSING_FIELD_LABELS: Record<string, string> = {
  tax_id: '统一社会信用代码',
  industry: '所属行业',
  employee_count: '从业人数',
  total_assets: '资产总额',
}

const completenessText = computed(() => {
  if (!report.value) return ''
  const completeness = report.value.dataCompleteness
  // 后端已生成友好中文描述（如「已记录 6 个月账目，xx% 来自发票」），优先直接使用
  if (completeness.summary) return completeness.summary
  const parts: string[] = []
  if (completeness.months !== null) parts.push('已记录 ' + completeness.months + ' 个月账目')
  if (completeness.invoiceShare !== null) {
    parts.push('发票入账占 ' + Math.round(completeness.invoiceShare) + '%')
  }
  if (completeness.missingFields.length > 0) {
    parts.push(
      '待补充：' +
        completeness.missingFields
          .map((field) => MISSING_FIELD_LABELS[field] ?? field)
          .join('、'),
    )
  }
  return parts.join(' · ')
})

const lastCheckText = computed(() => formatDateTime(report.value?.createdAt ?? ''))

const riskCount = computed(
  () => report.value?.findings.filter((finding) => finding.severity !== 'info').length ?? 0,
)
const benefitCount = computed(
  () => report.value?.findings.filter((finding) => finding.severity === 'info').length ?? 0,
)

const sortedFindings = computed<HealthFinding[]>(() => {
  const findings = report.value?.findings ?? []
  return findings.slice().sort((a, b) => {
    const rank = SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity]
    return rank !== 0 ? rank : severityRank(a.severity) - severityRank(b.severity)
  })
})

const estimateRows = computed(() => {
  const estimate = report.value?.taxEstimate
  if (!estimate) return []
  if (estimate.rows.length > 0) return estimate.rows
  if (Number.isFinite(estimate.total)) {
    return [{ label: '合计', amount: estimate.total, periodLabel: estimate.totalPeriodLabel }]
  }
  return []
})

const estimateTotal = computed(() => report.value?.taxEstimate.total ?? Number.NaN)
const estimateTotalPeriod = computed(() => report.value?.taxEstimate.totalPeriodLabel ?? '')
/** 免责声明只保留一处（后端 note 与前端兜底去重） */
const taxNotes = computed(() => {
  if (!report.value) return []
  const notes = report.value.taxEstimate.notes.filter((note) => !!note.trim())
  const unique: string[] = []
  for (const note of notes) {
    if (!unique.includes(note)) unique.push(note)
  }
  if (unique.length === 0) unique.push('以上均为估算，实际应纳税额以申报结果为准。')
  return unique
})

const aiReading = computed(() => {
  const summary = report.value?.summary ?? ''
  return summary || '解读暂时不可用，可以稍后刷新。'
})

const rangeMonthsList = computed(() => monthly.value?.months ?? [])

const monthPoints = computed(() => rangeMonthsList.value.slice(-rangeMonths.value))

const barOption = computed<EChartsOption>(() => {
  const points = monthPoints.value
  const p = palette.value
  return {
    tooltip: {
      trigger: 'axis',
      ...p.tooltip,
    },
    legend: {
      data: ['收入', '支出'],
      right: 0,
      top: 0,
      itemWidth: 10,
      itemHeight: 10,
      textStyle: { fontSize: 12, color: p.text },
    },
    grid: { left: 8, right: 8, top: 36, bottom: 0, containLabel: true },
    xAxis: {
      type: 'category',
      data: points.map((point) => monthLabel(point.month)),
      axisLine: { lineStyle: { color: p.grid } },
      axisTick: { show: false },
      axisLabel: { color: p.axis, fontSize: 12 },
    },
    yAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: p.grid } },
      axisLabel: { color: p.axis, fontSize: 12 },
    },
    series: [
      {
        name: '收入',
        type: 'bar',
        data: points.map((point) => toWan(point.income)),
        itemStyle: { color: p.income, borderRadius: [4, 4, 0, 0] },
        barMaxWidth: 20,
      },
      {
        name: '支出',
        type: 'bar',
        data: points.map((point) => toWan(point.expense)),
        itemStyle: { color: p.expense, borderRadius: [4, 4, 0, 0] },
        barMaxWidth: 20,
      },
    ],
  }
})

const subjectSlices = computed(() => {
  const source =
    monthly.value && monthly.value.latestMonthSubjects.length > 0
      ? monthly.value.latestMonthSubjects
      : (monthly.value?.rangeSubjects ?? [])
  const sorted = source
    .filter((slice) => Number.isFinite(slice.amount) && slice.amount > 0)
    .slice()
    .sort((a, b) => b.amount - a.amount)
  if (sorted.length <= 5) return sorted
  const head = sorted.slice(0, 4)
  const rest = sorted.slice(4).reduce((sum, slice) => sum + slice.amount, 0)
  head.push({ category: '其他支出', amount: rest })
  return head
})

const subjectTotal = computed(() =>
  subjectSlices.value.reduce((sum, slice) => sum + slice.amount, 0),
)

const subjectLegend = computed(() => {
  const total = subjectTotal.value
  const donutColors = DONUT_COLORS.value
  return subjectSlices.value.map((slice, index) => ({
    category: slice.category,
    amount: slice.amount,
    color: donutColors[index % donutColors.length],
    percent: total > 0 ? Math.round((slice.amount / total) * 100) : 0,
    // 图例每行：科目名 · 占比% · 金额（与环图中心「11.00万」一致）
    amountText: toWanText(slice.amount) + ' 万',
  }))
})

const donutOption = computed<EChartsOption>(() => {
  const p = palette.value
  const donutColors = DONUT_COLORS.value
  return {
    tooltip: {
      trigger: 'item',
      formatter: '{b}: {c} 万元 ({d}%)',
      ...p.tooltip,
    },
    title: [
      {
        text: toWanText(subjectTotal.value) + '万',
        left: 'center',
        top: '40%',
        textStyle: { color: p.ink, fontSize: 18, fontWeight: 600 },
      },
      {
        text: '总支出',
        left: 'center',
        top: '53%',
        textStyle: { color: p.axis, fontSize: 11, fontWeight: 400 },
      },
    ],
    series: [
      {
        type: 'pie',
        radius: ['58%', '82%'],
        center: ['50%', '50%'],
        avoidLabelOverlap: false,
        itemStyle: { borderColor: p.card, borderWidth: 2 },
        label: { show: false },
        data: subjectSlices.value.map((slice, index) => ({
          name: slice.category,
          value: toWan(slice.amount),
          itemStyle: { color: donutColors[index % donutColors.length] },
        })),
      },
    ],
  }
})

const taxBurdenPoints = computed(() => monthly.value?.taxBurden ?? [])

const taxBurdenOption = computed<EChartsOption>(() => {
  const p = palette.value
  return {
    // FIX-5：tooltip 展示增值税及附加 + 分摊的所得税（估算），不只给一个百分比
    tooltip: {
      trigger: 'axis',
      ...p.tooltip,
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const first = asTooltipParam(list[0])
        const point = taxBurdenPoints.value[first.dataIndex ?? 0]
        if (!point) return ''
        const lines = [point.period + '：' + point.rate.toFixed(2) + '%']
        if (Number.isFinite(point.vatAndSurcharges)) {
          lines.push('增值税及附加：' + formatMoney(point.vatAndSurcharges))
        }
        if (Number.isFinite(point.estimatedIncomeTax)) {
          lines.push('企业所得税（估算）：' + formatMoney(point.estimatedIncomeTax))
        }
        return lines.join('<br/>')
      },
    },
    grid: { left: 8, right: 16, top: 24, bottom: 0, containLabel: true },
    xAxis: {
      type: 'category',
      data: taxBurdenPoints.value.map((point) => point.period),
      axisLine: { lineStyle: { color: p.grid } },
      axisTick: { show: false },
      axisLabel: { color: p.axis, fontSize: 12 },
    },
    yAxis: {
      type: 'value',
      min: 0,
      splitLine: { lineStyle: { color: p.grid } },
      axisLabel: { color: p.axis, fontSize: 12, formatter: '{value}%' },
    },
    series: [
      {
        type: 'line',
        data: taxBurdenPoints.value.map((point) => point.rate),
        smooth: false,
        symbolSize: 6,
        lineStyle: { color: p.primary, width: 2 },
        itemStyle: { color: p.primary },
        areaStyle: { color: p.primary, opacity: 0.08 },
        label: {
          show: true,
          position: 'top',
          color: p.primary,
          fontSize: 10,
          formatter: (params: { value?: unknown }) => Number(params.value).toFixed(2) + '%',
        },
      },
    ],
  }
})

interface TooltipParam {
  dataIndex?: number
  axisValue?: string
  value?: unknown
}

function asTooltipParam(value: unknown): TooltipParam {
  return value && typeof value === 'object' ? (value as TooltipParam) : {}
}

const barEmpty = computed(() => monthPoints.value.length === 0)
const donutEmpty = computed(() => subjectSlices.value.length === 0)
const burdenEmpty = computed(() => taxBurdenPoints.value.length === 0)

/**
 * 等级配色（红黄绿 + 蓝）：统一「同色 50 浅底 + 同色文字 + 500 圆点」，高=红、中=黄、低=绿、提示（可享受的优惠）=主色蓝。
 * 对比度（12px 文字，浅色/深色）：高 4.5/6.5、中 4.6/10.2、低 4.6/7.5、提示 4.6（见 scripts/check-contrast.mjs）。
 */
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

/** 扣分小标签：跟随等级色（50 浅底）。 */
function deductionClass(severity: Severity): string {
  if (severity === 'high') return 'bg-danger-50 text-danger'
  if (severity === 'low') return 'bg-success-50 text-success'
  return 'bg-caution-50 text-caution'
}

function deductionText(finding: HealthFinding): string {
  if (!Number.isFinite(finding.deduction) || finding.deduction <= 0) return ''
  return '-' + finding.deduction + ' 分'
}

function policyLabel(docId: string): string {
  const title = policyTitles.value[docId]
  return title ? '政策依据：' + title : '政策依据'
}

function openPolicy(docId: string): void {
  if (docId) activeDocId.value = docId
}

function goAction(action: FindingAction, firstPolicyId?: string): void {
  if (action.label === '了解政策') {
    if (firstPolicyId) openPolicy(firstPolicyId)
    return
  }

  // FIX-4：check13 的「去完善」原来跳 /settings，需要再点一次；这里直接进企业资料表单并聚焦缺失字段
  if (
    missingProfileFields.value.length > 0 &&
    (action.route === '/settings' || action.route === '/setup')
  ) {
    void router.push(setupLink.value)
    return
  }
  void router.push({ path: action.route, query: action.query })
}

async function loadPolicyTitles(findings: HealthFinding[]): Promise<void> {
  // 后端 findings 里已带 policy_titles（doc_id → 标题），优先使用；缺失的才回源知识库接口
  const titles: Record<string, string> = Object.assign({}, policyTitles.value)
  const missing: string[] = []
  for (const finding of findings) {
    for (const docId of finding.policyIds) {
      const provided = finding.policyTitles[docId]
      if (provided) {
        titles[docId] = provided
        continue
      }
      if (titles[docId] === undefined) missing.push(docId)
    }
  }
  policyTitles.value = titles
  for (const docId of Array.from(new Set(missing))) {
    try {
      const doc = await getKnowledgeDoc(docId)
      policyTitles.value = Object.assign({}, policyTitles.value, { [docId]: doc.title })
    } catch {
      policyTitles.value = Object.assign({}, policyTitles.value, { [docId]: '' })
    }
  }
}

async function loadReport(): Promise<void> {
  healthError.value = ''
  try {
    const latest = await getLatestHealthReport()
    report.value = latest
    void loadPolicyTitles(latest.findings)
  } catch (error) {
    report.value = null
    if (!(error instanceof ApiError && error.status === 404)) {
      healthError.value = getErrorMessage(error, '加载失败，请稍后重试')
    }
  }
}

async function loadMonthly(): Promise<void> {
  monthlyError.value = ''
  try {
    monthly.value = await getMonthlyReport(rangeMonths.value)
  } catch (error) {
    monthly.value = null
    monthlyError.value = getErrorMessage(error, '经营数据加载失败，请稍后重试')
  }
}

async function runCheck(): Promise<void> {
  if (running.value) return
  running.value = true
  healthError.value = ''
  try {
    const next = await runHealthCheck()
    report.value = next
    await loadPolicyTitles(next.findings)
    await loadMonthly()
  } catch (error) {
    healthError.value = getErrorMessage(error, '刷新失败，请稍后重试')
  } finally {
    running.value = false
  }
}

async function loadAll(): Promise<void> {
  loading.value = true
  await Promise.all([loadReport(), loadMonthly()])
  loading.value = false
}

watch(rangeMonths, () => {
  void loadMonthly()
})

onMounted(() => {
  void loadAll()
})
</script>

<template>
  <div class="flex flex-col gap-4 md:gap-5">
    <!-- 加载中 -->
    <div v-if="loading" class="flex flex-col gap-4">
      <Card>
        <div class="flex flex-col gap-3" aria-label="加载中">
          <div class="h-24 animate-pulse rounded-btn bg-bg" />
          <div class="h-4 w-2/3 animate-pulse rounded-tag bg-bg" />
          <div class="h-4 w-1/2 animate-pulse rounded-tag bg-bg" />
        </div>
      </Card>
    </div>

    <template v-else>
      <p
        v-if="healthError"
        class="flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
        role="alert"
      >
        <CircleAlert :size="16" class="mt-0.5 shrink-0" />
        <span>{{ healthError }}</span>
      </p>

      <!-- 首次进入：还没有提醒报告 -->
      <Card v-if="!hasReport">
        <div class="flex flex-col items-center gap-3 px-2 py-8 text-center md:py-12">
          <span
            class="flex h-12 w-12 items-center justify-center rounded-full bg-primary-50 text-primary"
          >
            <Bell :size="24" aria-hidden="true" />
          </span>
          <h2 class="text-card-title text-ink">先生成一次提醒</h2>
          <p class="max-w-md text-secondary leading-6 text-ink-2">
            用最近 6 个月的账，查申报、起征点、优惠和费用扣除。
          </p>
          <button
            type="button"
            class="mt-2 flex h-11 items-center justify-center gap-2 rounded-btn bg-primary-500 px-5 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
            :disabled="running"
            @click="runCheck"
          >
            <LoaderCircle v-if="running" :size="18" class="animate-spin" aria-hidden="true" />
            <Sparkles v-else :size="18" aria-hidden="true" />
            {{ running ? '生成中…' : '生成提醒' }}
          </button>
        </div>
      </Card>

      <template v-else>
        <!-- 提醒卡：得分 + 待处理件数 -->
        <Card>
          <div class="flex flex-col gap-4 md:flex-row md:flex-wrap md:items-center md:gap-6">
            <div v-if="!insufficient" class="flex shrink-0 items-center gap-4">
              <svg viewBox="0 0 120 120" class="h-24 w-24 md:h-28 md:w-28" aria-hidden="true">
                <circle cx="60" cy="60" r="52" fill="none" :stroke="palette.grid" stroke-width="10" />
                <circle
                  cx="60"
                  cy="60"
                  r="52"
                  fill="none"
                  :stroke="ringColor"
                  stroke-width="10"
                  stroke-linecap="round"
                  :stroke-dasharray="ringDash"
                  transform="rotate(-90 60 60)"
                />
                <text x="60" y="64" text-anchor="middle" :fill="ringColor" font-size="30" font-weight="600">
                  {{ score === null ? '—' : score }}
                </text>
                <text x="60" y="82" text-anchor="middle" :fill="palette.axis" font-size="11">得分</text>
              </svg>
              <div>
                <p class="text-caption text-ink-3">等级</p>
                <span
                  class="mt-1 inline-flex items-center rounded-full px-3 py-0.5 text-body font-semibold"
                  :class="gradePillClass"
                >
                  {{ grade }} 级
                </span>
                <p class="mt-2 text-caption text-ink-3">满分 100 分</p>
              </div>
            </div>

            <div class="min-w-0 flex-1 md:min-w-[240px]">
              <p class="text-card-title font-semibold text-ink">
                {{ insufficient ? '账还太少，先记几笔再看' : riskCount ? riskCount + ' 件事要处理' : '暂时没有要处理的事' }}
              </p>
              <p v-if="benefitCount" class="mt-1 text-secondary text-ink-2">
                {{ benefitCount }} 项优惠可以享受
              </p>
              <p v-if="completenessText" class="mt-1 text-caption leading-5 text-ink-3">
                数据完整度：{{ completenessText }}
              </p>
              <p class="mt-1 text-caption text-ink-3">
                <span class="whitespace-nowrap">上次更新：{{ lastCheckText }}</span>
              </p>
            </div>

            <!-- 卡片变窄（约 800px）时按钮换到文案下方整行显示 -->
            <div class="flex w-full shrink-0 items-stretch md:items-end lg:w-auto">
              <button
                type="button"
                class="flex h-11 w-full items-center justify-center gap-2 rounded-btn bg-primary-500 px-5 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60 lg:w-auto"
                :disabled="running"
                @click="runCheck"
              >
                <LoaderCircle v-if="running" :size="18" class="animate-spin" aria-hidden="true" />
                <RefreshCw v-else :size="18" aria-hidden="true" />
                {{ running ? '刷新中…' : '刷新' }}
              </button>
            </div>
          </div>

          <!-- FIX-4：资料缺失时在数据完整度旁边给出 CTA，一键跳到企业资料表单 -->
          <RouterLink
            v-if="missingProfileFields.length > 0"
            :to="setupLink"
            class="group mt-4 flex flex-col gap-3 rounded-btn border border-warn-200 bg-warn-50 p-3.5 transition-colors hover:border-warn-500/70 hover:bg-warn-200 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-warn-500/50 md:flex-row md:items-center md:gap-4"
            aria-label="补全企业资料，税额估算更准"
          >
            <span
              class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-card text-warn"
            >
              <CircleAlert :size="18" aria-hidden="true" />
            </span>
            <span class="min-w-0 flex-1">
              <span class="block text-body font-semibold text-ink">补全企业资料，税额估算更准</span>
              <span class="mt-0.5 block text-secondary leading-5 text-ink-2">
                还差：{{ missingProfileLabels.join('、') }}
              </span>
            </span>
            <span
              class="flex w-full shrink-0 items-center justify-center gap-1 rounded-btn bg-warn-700 px-4 py-2 text-secondary font-medium text-white transition-colors group-hover:bg-warn-800 md:w-auto"
            >
              点击这里完善
              <ChevronRight :size="15" aria-hidden="true" />
            </span>
          </RouterLink>
        </Card>

        <!-- 数据不足 -->
        <Card v-if="insufficient">
          <div class="flex flex-col items-center gap-3 px-2 py-6 text-center md:py-10">
            <span
              class="flex h-12 w-12 items-center justify-center rounded-full bg-warn-50 text-warn"
            >
              <CircleAlert :size="24" />
            </span>
            <h2 class="text-card-title text-ink">账还太少</h2>
            <p class="max-w-md text-secondary leading-6 text-ink-2">
              至少记满 1 个月的账才能生成提醒。
            </p>
            <button
              type="button"
              class="mt-1 rounded-full bg-primary-50 px-5 py-2 text-secondary font-medium text-primary transition-colors hover:bg-primary/15"
              @click="router.push('/invoice')"
            >
              去记账
            </button>
          </div>
        </Card>

        <template v-else>
          <!-- 提醒列表 + 解读 -->
          <div class="grid grid-cols-1 gap-4 md:gap-5 lg:grid-cols-3">
            <Card title="提醒" class="min-w-0 lg:col-span-2">
              <div v-if="sortedFindings.length === 0" class="py-8 text-center text-secondary text-ink-3">
                暂时没有要处理的事
              </div>
              <div v-else class="flex flex-col">
                <div
                  v-for="finding in sortedFindings"
                  :key="finding.id || finding.title"
                  class="border-b border-line py-3 first:pt-0 last:border-b-0 last:pb-0"
                >
                  <div class="flex items-start gap-2.5">
                    <span
                      class="mt-0.5 flex w-16 shrink-0 items-center justify-center gap-1 rounded-full py-0.5 text-caption font-medium"
                      :class="severityChipClass(finding.severity)"
                    >
                      <span class="h-1.5 w-1.5 rounded-full" :class="severityDotClass(finding.severity)" />
                      {{ severityLabel(finding.severity) }}
                    </span>
                    <div class="min-w-0 flex-1">
                      <div class="flex flex-wrap items-center gap-2">
                        <p class="text-body font-medium text-ink">{{ finding.title }}</p>
                        <span
                          v-if="deductionText(finding)"
                          class="rounded-full px-2 py-0.5 text-caption"
                          :class="deductionClass(finding.severity)"
                        >
                          {{ deductionText(finding) }}
                        </span>
                      </div>
                      <div class="mt-2 flex flex-wrap items-center gap-2">
                        <button
                          v-for="docId in finding.policyIds"
                          :key="docId"
                          type="button"
                          class="inline-flex max-w-full items-center gap-1 rounded-full bg-primary-50 px-2.5 py-1 text-caption text-primary transition-colors hover:bg-primary/15"
                          @click="openPolicy(docId)"
                        >
                          <ShieldAlert :size="13" class="shrink-0" aria-hidden="true" />
                          <span class="truncate">{{ policyLabel(docId) }}</span>
                        </button>
                        <button
                          v-if="finding.action && (finding.action.label !== '了解政策' || finding.policyIds[0])"
                          type="button"
                          class="ml-auto inline-flex shrink-0 items-center gap-0.5 text-caption font-medium text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
                          @click="goAction(finding.action, finding.policyIds[0])"
                        >
                          {{ finding.action.label }}
                          <ChevronRight :size="14" aria-hidden="true" />
                        </button>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </Card>

            <Card title="解读" class="min-w-0 lg:col-span-1">
              <template #extra>
                <button
                  type="button"
                  class="flex items-center gap-1 rounded-full bg-primary-50 px-3 py-1.5 text-caption font-medium text-primary transition-colors hover:bg-primary/15 disabled:cursor-not-allowed disabled:opacity-60"
                  :disabled="running"
                  @click="runCheck"
                >
                  <LoaderCircle v-if="running" :size="14" class="animate-spin" aria-hidden="true" />
                  <RefreshCw v-else :size="14" aria-hidden="true" />
                  {{ running ? '刷新中…' : '刷新' }}
                </button>
              </template>
              <StreamText :content="aiReading" compact />
            </Card>
          </div>

          <!-- 图表 + 税额估算 -->
          <div class="grid grid-cols-1 gap-4 md:gap-5 lg:grid-cols-3">
            <div class="flex min-w-0 flex-col gap-4 md:gap-5 lg:col-span-2">
              <Card title="月度收支">
                <template #extra>
                  <div class="flex items-center gap-1 text-caption text-ink-3">
                    <span>近</span>
                    <select
                      v-model.number="rangeMonths"
                      class="h-8 rounded-btn border border-line bg-card px-1 text-ink focus:border-primary focus:outline-none"
                      aria-label="选择统计月份范围"
                    >
                      <option :value="6">6</option>
                      <option :value="12">12</option>
                    </select>
                    <span>个月</span>
                  </div>
                </template>
                <div v-if="barEmpty" class="py-10 text-center text-secondary text-ink-3">
                  暂无收支数据
                </div>
                <template v-else>
                  <p class="text-caption text-ink-3">单位：万元</p>
                  <EChart :option="barOption" height="280px" aria-label="月度收支柱状图" />
                </template>
              </Card>

              <!-- D18：支出分类 donut 与收支统计并排（desktop），手机端上下堆叠 -->
              <div class="grid grid-cols-1 gap-4 md:gap-5 lg:grid-cols-3">
                <Card title="支出科目" class="min-w-0 lg:col-span-1">
                  <template #extra>
                    <span class="text-caption text-ink-3">单位：万元</span>
                  </template>
                  <div v-if="donutEmpty" class="py-10 text-center text-secondary text-ink-3">
                    暂无支出数据
                  </div>
                  <div v-else class="flex flex-wrap items-center gap-3">
                    <!-- Step0.3：卡片较窄时图例自动折到环图下方（flex-wrap + min basis），分类名不再被挤没 -->
                    <EChart
                      :option="donutOption"
                      height="200px"
                      aria-label="支出科目环形图"
                      class="w-full basis-full sm:w-[140px] sm:flex-none sm:basis-[140px]"
                    />
                    <!-- 图例两行：科目名完整显示（可换行），下一行左占比、右金额 -->
                    <div class="flex min-w-0 flex-1 basis-[170px] flex-col gap-3">
                      <div
                        v-for="item in subjectLegend"
                        :key="item.category"
                        class="flex items-start gap-2 text-secondary"
                      >
                        <span
                          class="mt-1.5 h-2.5 w-2.5 shrink-0 rounded-full"
                          :style="{ backgroundColor: item.color }"
                        />
                        <div class="min-w-0 flex-1">
                          <p class="break-words text-ink-2">{{ item.category }}</p>
                          <p class="flex items-center justify-between gap-2">
                            <span class="tabular-nums text-ink-3">{{ item.percent }}%</span>
                            <span class="tabular-nums font-medium text-ink">{{ item.amountText }}</span>
                          </p>
                        </div>
                      </div>
                    </div>
                  </div>
                </Card>

                <BreakdownCard
                  class="min-w-0 lg:col-span-2"
                  :reimbursement-enabled="company?.reimbursement_detail_enabled === true"
                />

                <Card title="税负率趋势" class="min-w-0 md:col-span-2 lg:col-span-3">
                  <template #extra>
                    <span class="text-caption text-ink-3">单位：%</span>
                  </template>
                  <div v-if="burdenEmpty" class="py-10 text-center text-secondary text-ink-3">
                    暂无税负数据
                  </div>
                  <template v-else>
                    <EChart
                      :option="taxBurdenOption"
                      height="200px"
                      aria-label="税负率趋势折线图"
                    />
                    <p class="mt-2 text-caption leading-5 text-ink-3">
                      {{ monthly?.taxBurdenNote || '含增值税及附加、企业所得税（估算）' }}
                    </p>
                  </template>
                </Card>
              </div>
            </div>

            <Card title="本期税额估算" class="min-w-0">
              <template #extra>
                <span class="text-caption text-ink-3">估算</span>
              </template>
              <div v-if="estimateRows.length === 0" class="py-6 text-center text-secondary text-ink-3">
                暂无税额估算数据
              </div>
              <template v-else>
                <dl class="flex flex-col">
                  <div
                    v-for="row in estimateRows"
                    :key="row.label"
                    class="flex items-center justify-between gap-3 border-b border-line py-2.5 text-secondary last:border-b-0"
                  >
                    <dt class="text-ink-2">{{ row.label }}</dt>
                    <dd class="font-medium tabular-nums text-ink">{{ formatMoney(row.amount) }}</dd>
                  </div>
                </dl>
                <div class="mt-3 flex items-center justify-between gap-3">
                  <span class="text-secondary text-ink-2">
                    合计{{ estimateTotalPeriod ? '（' + estimateTotalPeriod + '）' : '' }}
                  </span>
                  <span class="text-card-title tabular-nums text-primary">
                    {{ formatMoney(estimateTotal) }}
                  </span>
                </div>
              </template>
              <!-- 免责声明只保留这处（优先用后端 note，缺失时用前端兜底，且去重） -->
              <p
                v-for="(note, index) in taxNotes"
                :key="index"
                class="mt-1.5 text-caption leading-5 text-ink-3"
              >
                {{ note }}
              </p>
            </Card>
          </div>
        </template>
      </template>
    </template>

    <PolicyDrawer :doc-id="activeDocId" @close="activeDocId = null" />
  </div>
</template>
