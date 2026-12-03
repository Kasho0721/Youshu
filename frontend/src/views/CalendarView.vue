<script setup lang="ts">
import {
  Building2,
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  Download,
  FileText,
  Landmark,
  LoaderCircle,
  ReceiptText,
  Users,
} from 'lucide-vue-next'
import type { Component } from 'vue'
import { computed, onMounted, ref, watch } from 'vue'

import {
  getFilingCalendar,
  getFilingIcs,
  markFilingFiled,
  unmarkFilingFiled,
} from '../api/filing'
import type { FilingCalendarItem } from '../api/filing'
import { getErrorMessage } from '../api/http'
import Card from '../components/Card.vue'
import IconChip from '../components/IconChip.vue'
import PolicyDrawer from '../components/PolicyDrawer.vue'

interface CalendarCell {
  dateKey: string
  day: number
  inMonth: boolean
  isToday: boolean
  items: FilingCalendarItem[]
}

interface MobileGroup {
  dateKey: string
  label: string
  weekday: string
  items: FilingCalendarItem[]
}

const WEEKDAY_NAMES = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
const GRID_WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日']
const DEFAULT_POLICY_ID = 'filing-calendar-2026'

const today = new Date()
const todayKey =
  today.getFullYear() +
  '-' +
  String(today.getMonth() + 1).padStart(2, '0') +
  '-' +
  String(today.getDate()).padStart(2, '0')

const currentYear = ref(today.getFullYear())
const currentMonth = ref(today.getMonth() + 1)
const items = ref<FilingCalendarItem[]>([])
const monthNote = ref('')
const loading = ref(true)
const error = ref('')
const actionError = ref('')
const pendingKey = ref('')
const selectedDate = ref<string | null>(null)
const activeDocId = ref<string | null>(null)
const downloadingIcs = ref(false)
const icsDone = ref(false)

function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

function dateKeyOf(year: number, month: number, day: number): string {
  return year + '-' + pad2(month) + '-' + pad2(day)
}

function parseDateKey(dateKey: string): Date | null {
  const parts = dateKey.split('-')
  if (parts.length !== 3) return null
  const year = Number(parts[0])
  const month = Number(parts[1])
  const day = Number(parts[2])
  if (!Number.isFinite(year) || !Number.isFinite(month) || !Number.isFinite(day)) return null
  return new Date(year, month - 1, day)
}

function weekdayOf(dateKey: string): string {
  const date = parseDateKey(dateKey)
  return date ? WEEKDAY_NAMES[date.getDay()] : ''
}

function formatMonthDay(dateKey: string): string {
  const date = parseDateKey(dateKey)
  if (!date) return dateKey
  return date.getMonth() + 1 + '月' + date.getDate() + '日'
}

function formatShortDate(value: string): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.getFullYear() + '-' + pad2(date.getMonth() + 1) + '-' + pad2(date.getDate())
}

function compareItems(a: FilingCalendarItem, b: FilingCalendarItem): number {
  const aDate = a.dueDate || '9999-12-31'
  const bDate = b.dueDate || '9999-12-31'
  if (aDate !== bDate) return aDate.localeCompare(bDate)
  return a.key.localeCompare(b.key)
}

const monthTitle = computed(() => currentYear.value + ' 年 ' + currentMonth.value + ' 月')
const monthItems = computed(() => items.value.slice().sort(compareItems))

const itemsByDate = computed<Record<string, FilingCalendarItem[]>>(() => {
  const map: Record<string, FilingCalendarItem[]> = {}
  for (const item of monthItems.value) {
    if (!item.dueDate) continue
    const list = map[item.dueDate] ?? []
    list.push(item)
    map[item.dueDate] = list
  }
  return map
})

const unfiledCount = computed(() => monthItems.value.filter((item) => !item.filed).length)
const filedCount = computed(() => monthItems.value.filter((item) => item.filed).length)
const overdueCount = computed(() => monthItems.value.filter((item) => isOverdue(item)).length)
const unrecordedCount = computed(
  () => monthItems.value.filter((item) => !item.filed && item.recorded === false).length,
)

const summaryText = computed(() => {
  const parts: string[] = []
  if (overdueCount.value > 0) parts.push(overdueCount.value + ' 项已逾期')
  if (unrecordedCount.value > 0) parts.push(unrecordedCount.value + ' 项未在本应用记录')
  const suffix = parts.length > 0 ? '（' + parts.join('；') + '）' : ''
  return '未申报 ' + unfiledCount.value + ' 项' + suffix + ' · 已申报 ' + filedCount.value + ' 项'
})

const calendarCells = computed<CalendarCell[]>(() => {
  const year = currentYear.value
  const month = currentMonth.value
  const firstDay = new Date(year, month - 1, 1)
  const offset = (firstDay.getDay() + 6) % 7
  const start = new Date(year, month - 1, 1 - offset)
  const cells: CalendarCell[] = []
  for (let index = 0; index < 42; index += 1) {
    const date = new Date(start.getFullYear(), start.getMonth(), start.getDate() + index)
    const dateKey = dateKeyOf(date.getFullYear(), date.getMonth() + 1, date.getDate())
    cells.push({
      dateKey,
      day: date.getDate(),
      inMonth: date.getFullYear() === year && date.getMonth() === month - 1,
      isToday: dateKey === todayKey,
      items: itemsByDate.value[dateKey] ?? [],
    })
  }
  return cells
})

const mobileGroups = computed<MobileGroup[]>(() => {
  const groups: MobileGroup[] = []
  const dated = monthItems.value.filter((item) => !!item.dueDate)
  const seen: string[] = []
  for (const item of dated) {
    const dateKey = item.dueDate || ''
    if (seen.indexOf(dateKey) === -1) {
      seen.push(dateKey)
      groups.push({
        dateKey,
        label: formatMonthDay(dateKey),
        weekday: weekdayOf(dateKey),
        items: [],
      })
    }
    const group = groups[groups.length - 1]
    group.items.push(item)
  }
  const undated = monthItems.value.filter((item) => !item.dueDate)
  if (undated.length > 0) {
    groups.push({ dateKey: '', label: '截止日待公布', weekday: '', items: undated })
  }
  return groups
})

const selectedItems = computed<FilingCalendarItem[]>(() => {
  if (!selectedDate.value) return []
  return itemsByDate.value[selectedDate.value] ?? []
})

const selectedDateLabel = computed(() => {
  if (!selectedDate.value) return ''
  return formatMonthDay(selectedDate.value) + ' ' + weekdayOf(selectedDate.value)
})

function itemIcon(item: FilingCalendarItem): Component {
  const name = item.taxName
  if (name.indexOf('增值税') !== -1) return ReceiptText
  if (name.indexOf('个税') !== -1 || name.indexOf('工资') !== -1) return Users
  if (name.indexOf('所得税') !== -1) return item.kind === 'annual' ? Landmark : Building2
  if (item.kind === 'annual') return Landmark
  return CalendarDays
}

function itemTone(item: FilingCalendarItem): 'primary' | 'teal' | 'warn' | 'violet' {
  if (item.filed) return 'primary'
  if (item.kind === 'annual') return 'violet'
  if (item.kind === 'quarterly') return 'primary'
  return 'teal'
}

/** 入驻前（recorded=false）的未申报项：展示中性灰「未在本应用记录」，不算逾期 */
function isUnrecorded(item: FilingCalendarItem): boolean {
  return item.recorded === false && !item.filed
}

function isOverdue(item: FilingCalendarItem): boolean {
  if (item.filed || isUnrecorded(item)) return false
  return item.overdue || (item.daysLeft !== null && item.daysLeft < 0)
}

function countdownText(item: FilingCalendarItem): string {
  if (item.filed) return ''
  if (isUnrecorded(item)) return '未在本应用记录'
  if (isOverdue(item)) {
    return item.daysLeft === null ? '已逾期' : '已逾期 ' + Math.abs(item.daysLeft) + ' 天'
  }
  if (item.daysLeft === null) return item.dueDate ? '待确认' : '待公布'
  if (item.daysLeft === 0) return '今天截止'
  return '剩余 ' + item.daysLeft + ' 天'
}

function countdownClass(item: FilingCalendarItem): string {
  if (isUnrecorded(item)) return 'bg-bg text-ink-3'
  if (isOverdue(item)) return 'bg-danger-50 text-danger'
  if (item.daysLeft === null) return 'bg-bg text-ink-3'
  if (item.daysLeft <= 7) return 'bg-warn-50 font-semibold text-warn'
  return 'bg-bg text-ink-2'
}

function cellClass(cell: CalendarCell): string {
  const classes = ['relative flex min-h-[76px] flex-col rounded-btn p-1.5 text-left transition-colors']
  if (!cell.inMonth) {
    classes.push('bg-bg/40 text-ink-3')
  } else if (cell.dateKey === selectedDate.value) {
    classes.push('bg-primary-50 text-ink')
  } else if (cell.items.length > 0) {
    classes.push('bg-bg text-ink hover:bg-primary-50/40')
  } else {
    classes.push('bg-card text-ink hover:bg-bg')
  }
  if (cell.inMonth && cell.dateKey === todayKey) {
    classes.push('ring-1 ring-inset ring-primary/40')
  }
  return classes.join(' ')
}

function dotClass(cell: CalendarCell): string {
  if (cell.items.length === 0) return ''
  // 逾期 > 正常未申报 > 入驻前未记录（中性灰）> 已申报
  if (cell.items.some((item) => isOverdue(item))) return 'bg-danger-500'
  if (cell.items.some((item) => !item.filed && !isUnrecorded(item))) return 'bg-warn-500'
  if (cell.items.some((item) => isUnrecorded(item))) return 'bg-ink-3'
  return 'bg-success'
}

function selectDate(dateKey: string): void {
  selectedDate.value = dateKey
}

function ensureSelection(): void {
  const dates = Object.keys(itemsByDate.value).sort()
  if (dates.length === 0) {
    selectedDate.value = null
    return
  }
  if (selectedDate.value && itemsByDate.value[selectedDate.value]) return
  const preferred = dates.find((dateKey) =>
    (itemsByDate.value[dateKey] ?? []).some((item) => !item.filed),
  )
  selectedDate.value = preferred ?? dates[0]
}

function shiftMonth(step: number): void {
  const next = new Date(currentYear.value, currentMonth.value - 1 + step, 1)
  currentYear.value = next.getFullYear()
  currentMonth.value = next.getMonth() + 1
}

function goToday(): void {
  const now = new Date()
  if (currentYear.value === now.getFullYear() && currentMonth.value === now.getMonth() + 1) {
    selectedDate.value = todayKey
    return
  }
  currentYear.value = now.getFullYear()
  currentMonth.value = now.getMonth() + 1
}

function notifyFilingChanged(): void {
  window.dispatchEvent(new Event('filing-changed'))
}

async function loadCalendar(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const calendar = await getFilingCalendar(currentYear.value, currentMonth.value)
    items.value = calendar.items
    monthNote.value = calendar.monthNote
    ensureSelection()
  } catch (cause) {
    items.value = []
    monthNote.value = ''
    error.value = getErrorMessage(cause, '申报日历加载失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

async function markFiled(item: FilingCalendarItem): Promise<void> {
  if (pendingKey.value) return
  pendingKey.value = item.key
  actionError.value = ''
  try {
    await markFilingFiled(item.key)
    notifyFilingChanged()
    await loadCalendar()
  } catch (cause) {
    actionError.value = getErrorMessage(cause, '标记已申报失败，请稍后重试')
  } finally {
    pendingKey.value = ''
  }
}

async function undoFiled(item: FilingCalendarItem): Promise<void> {
  if (pendingKey.value) return
  pendingKey.value = item.key
  actionError.value = ''
  try {
    await unmarkFilingFiled(item.key)
    notifyFilingChanged()
    await loadCalendar()
  } catch (cause) {
    actionError.value = getErrorMessage(cause, '撤销「已申报」失败，请稍后重试')
  } finally {
    pendingKey.value = ''
  }
}

function openPolicy(item: FilingCalendarItem): void {
  activeDocId.value = item.policyId || DEFAULT_POLICY_ID
}

async function downloadIcs(): Promise<void> {
  if (downloadingIcs.value) return
  downloadingIcs.value = true
  actionError.value = ''
  try {
    const blob = await getFilingIcs(3)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = 'xiaoqiyoushu-filing-' + currentYear.value + pad2(currentMonth.value) + '.ics'
    document.body.appendChild(link)
    link.click()
    link.remove()
    icsDone.value = true
    window.setTimeout(() => {
      URL.revokeObjectURL(url)
      icsDone.value = false
    }, 1200)
  } catch (cause) {
    actionError.value = getErrorMessage(cause, '日历文件下载失败，请稍后重试')
  } finally {
    downloadingIcs.value = false
  }
}

watch([currentYear, currentMonth], () => {
  void loadCalendar()
})

onMounted(() => {
  void loadCalendar()
})
</script>

<template>
  <div class="flex flex-col gap-4 md:gap-5">
    <!-- 月份切换 + 今天 + 添加到手机日历 -->
    <section
      class="flex flex-wrap items-center justify-between gap-3 rounded-card bg-card p-3 shadow-card md:p-4"
    >
      <div class="flex min-w-0 items-center gap-1.5 md:gap-2">
        <button
          type="button"
          class="flex h-9 w-9 items-center justify-center rounded-full text-ink-2 transition-colors hover:bg-bg hover:text-ink"
          aria-label="上个月"
          @click="shiftMonth(-1)"
        >
          <ChevronLeft :size="18" />
        </button>
        <h2 class="min-w-[112px] text-center text-card-title text-ink md:min-w-[132px]">
          {{ monthTitle }}
        </h2>
        <button
          type="button"
          class="flex h-9 w-9 items-center justify-center rounded-full text-ink-2 transition-colors hover:bg-bg hover:text-ink"
          aria-label="下个月"
          @click="shiftMonth(1)"
        >
          <ChevronRight :size="18" />
        </button>
        <button
          type="button"
          class="ml-1 rounded-full border border-line px-3 py-1 text-caption text-ink-2 transition-colors hover:border-primary/40 hover:text-primary"
          @click="goToday"
        >
          今天
        </button>
      </div>

      <div class="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
        <span class="hidden text-caption text-ink-3 sm:block">{{ summaryText }}</span>
        <button
          type="button"
          class="flex h-9 items-center gap-1.5 rounded-btn border border-line bg-card px-3 text-caption font-medium text-ink-2 transition-colors hover:border-primary/40 hover:text-primary disabled:cursor-not-allowed disabled:opacity-60"
          :disabled="downloadingIcs"
          @click="downloadIcs"
        >
          <LoaderCircle v-if="downloadingIcs" :size="15" class="animate-spin" aria-hidden="true" />
          <Download v-else-if="!icsDone" :size="15" aria-hidden="true" />
          <span v-else class="text-secondary">✓</span>
          {{ icsDone ? '已下载' : '添加到手机日历' }}
        </button>
      </div>
    </section>

    <p
      v-if="monthNote && !loading"
      class="flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
    >
      <CircleAlert :size="16" class="mt-0.5 shrink-0" aria-hidden="true" />
      <span>{{ monthNote }}</span>
    </p>

    <p
      v-if="actionError"
      class="flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
      role="alert"
    >
      <CircleAlert :size="16" class="mt-0.5 shrink-0" aria-hidden="true" />
      <span>{{ actionError }}</span>
    </p>

    <!-- 加载中 -->
    <div v-if="loading" class="rounded-card bg-card p-5 shadow-card" aria-label="加载中">
      <div class="flex flex-col gap-3">
        <div class="h-8 w-40 animate-pulse rounded-tag bg-bg" />
        <div class="h-64 animate-pulse rounded-btn bg-bg" />
      </div>
    </div>

    <!-- 错误 -->
    <div v-else-if="error" class="rounded-card bg-card p-6 text-center shadow-card">
      <p class="flex items-center justify-center gap-2 text-body font-medium text-ink">
        <CircleAlert :size="18" class="text-warn" aria-hidden="true" />
        {{ error }}
      </p>
      <button
        type="button"
        class="mt-3 rounded-full border border-primary/40 px-4 py-1.5 text-caption font-medium text-primary"
        @click="loadCalendar"
      >
        重试
      </button>
    </div>

    <!-- 当月无数据 -->
    <div v-else-if="items.length === 0" class="rounded-card bg-card p-8 text-center shadow-card">
      <span
        class="mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-primary-50 text-primary"
      >
        <CalendarDays :size="22" aria-hidden="true" />
      </span>
      <p class="mt-3 text-body font-medium text-ink">本月暂无申报事项</p>
      <p v-if="monthNote" class="mt-1 text-secondary text-ink-2">{{ monthNote }}</p>
    </div>

    <template v-else>
      <!-- 桌面：月历网格 + 右侧当天面板 -->
      <div class="hidden flex-col gap-4 md:flex md:gap-5 lg:flex-row">
        <Card class="min-w-0 flex-1">
          <div class="grid grid-cols-7 gap-1">
            <div
              v-for="weekday in GRID_WEEKDAYS"
              :key="weekday"
              class="pb-1 text-center text-caption font-medium text-ink-3"
            >
              {{ weekday }}
            </div>
            <button
              v-for="cell in calendarCells"
              :key="cell.dateKey"
              type="button"
              class="min-h-[76px]"
              :class="cellClass(cell)"
              :aria-label="cell.dateKey + ' ' + weekdayOf(cell.dateKey)"
              :aria-pressed="cell.inMonth && cell.dateKey === selectedDate"
              @click="selectDate(cell.dateKey)"
            >
              <span
                class="flex h-6 w-6 items-center justify-center rounded-full text-caption"
                :class="cell.isToday ? 'bg-primary-500 font-semibold text-white' : 'text-ink-2'"
              >
                {{ cell.day }}
              </span>
              <span v-if="cell.items.length > 0" class="mt-auto flex items-center gap-1">
                <span class="h-1.5 w-1.5 shrink-0 rounded-full" :class="dotClass(cell)" />
                <span class="whitespace-nowrap text-badge text-ink-3">
                  {{ cell.items.length > 1 ? cell.items.length + ' 项' : '申报' }}
                </span>
              </span>
            </button>
          </div>
        </Card>

        <aside class="w-full shrink-0 lg:w-[300px] xl:w-[340px]">
          <Card :title="selectedDateLabel || '申报事项'">
            <template #extra>
              <span v-if="selectedItems.length > 0" class="text-caption text-ink-3">
                {{ selectedItems.length }} 项
              </span>
            </template>
            <div v-if="selectedDate && selectedItems.length > 0" class="flex flex-col gap-2.5">
              <article
                v-for="item in selectedItems"
                :key="item.key"
                class="rounded-btn border p-3"
                :class="item.filed ? 'border-line bg-bg/60' : isOverdue(item) ? 'border-danger-200 bg-card' : isUnrecorded(item) ? 'border-line bg-bg/40' : 'border-line bg-card'"
              >
                <div class="flex items-start gap-2.5">
                  <IconChip :tone="itemTone(item)" size="sm">
                    <component :is="itemIcon(item)" :size="17" aria-hidden="true" />
                  </IconChip>
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-2">
                      <p
                        class="text-body font-medium"
                        :class="item.filed ? 'text-ink-3 line-through' : 'text-ink'"
                      >
                        {{ item.taxName }}
                      </p>
                      <span
                        v-if="item.filed"
                        class="rounded-full bg-bg px-2 py-0.5 text-caption text-ink-3"
                      >
                        已申报 · {{ formatShortDate(item.filedAt || '') }}
                      </span>
                      <span
                        v-else
                        class="rounded-full px-2 py-0.5 text-caption"
                        :class="countdownClass(item)"
                        :title="isUnrecorded(item) ? '该申报期早于企业入驻日期，未在本应用记录，不计入逾期' : ''"
                      >
                        {{ countdownText(item) }}
                      </span>
                    </div>
                    <p class="mt-0.5 text-caption text-ink-3">
                      {{ item.periodLabel || '所属期待公布' }}
                      <template v-if="item.dueDate"> · 截止 {{ item.dueDate }}</template>
                    </p>
                    <p v-if="item.estimate" class="mt-1 text-secondary text-ink-2">
                      {{ item.estimate }}
                    </p>
                    <div class="mt-2 flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        class="inline-flex items-center gap-1 rounded-full bg-primary-50 px-2.5 py-1 text-caption text-primary transition-colors hover:bg-primary/15"
                        @click="openPolicy(item)"
                      >
                        <FileText :size="13" aria-hidden="true" />
                        政策依据
                      </button>
                      <button
                        v-if="!item.filed"
                        type="button"
                        class="ml-auto inline-flex items-center gap-1 rounded-btn bg-primary-500 px-3 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-50"
                        :disabled="pendingKey === item.key"
                        @click="markFiled(item)"
                      >
                        <LoaderCircle
                          v-if="pendingKey === item.key"
                          :size="13"
                          class="animate-spin"
                          aria-hidden="true"
                        />
                        {{ pendingKey === item.key ? '提交中…' : '标记已申报' }}
                      </button>
                      <button
                        v-else
                        type="button"
                        class="ml-auto text-caption text-ink-3 transition-colors hover:text-ink"
                        :disabled="pendingKey === item.key"
                        @click="undoFiled(item)"
                      >
                        撤销
                      </button>
                    </div>
                  </div>
                </div>
              </article>
            </div>
            <p
              v-else-if="selectedDate"
              class="py-8 text-center text-secondary text-ink-3"
            >
              当天没有申报事项
            </p>
            <p v-else class="py-8 text-center text-secondary text-ink-3">
              点击日历上的日期，查看当天的申报事项
            </p>
          </Card>
        </aside>
      </div>

      <!-- 移动端：按日期分组的列表 -->
      <div class="flex flex-col gap-4 md:hidden">
        <div
          v-for="group in mobileGroups"
          :key="group.dateKey || 'undated'"
          class="flex flex-col gap-2"
        >
          <div class="flex items-center justify-between px-1">
            <p class="text-secondary font-medium text-ink">
              {{ group.label }}
              <span v-if="group.weekday" class="ml-1 font-normal text-ink-3">
                {{ group.weekday }}
              </span>
            </p>
            <span class="text-caption text-ink-3">{{ group.items.length }} 项</span>
          </div>
          <article
            v-for="item in group.items"
            :key="item.key"
            class="rounded-card border bg-card p-3 shadow-card"
            :class="item.filed ? 'border-line bg-bg/60' : isOverdue(item) ? 'border-danger-200' : isUnrecorded(item) ? 'border-line bg-bg/40' : 'border-line'"
          >
            <div class="flex items-start gap-2.5">
              <IconChip :tone="itemTone(item)" size="sm">
                <component :is="itemIcon(item)" :size="17" aria-hidden="true" />
              </IconChip>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <p
                    class="text-body font-medium"
                    :class="item.filed ? 'text-ink-3 line-through' : 'text-ink'"
                  >
                    {{ item.taxName }}
                  </p>
                  <span
                    v-if="item.filed"
                    class="rounded-full bg-bg px-2 py-0.5 text-caption text-ink-3"
                  >
                    已申报 · {{ formatShortDate(item.filedAt || '') }}
                  </span>
                  <span
                    v-else
                    class="rounded-full px-2 py-0.5 text-caption"
                    :class="countdownClass(item)"
                    :title="isUnrecorded(item) ? '该申报期早于企业入驻日期，未在本应用记录，不计入逾期' : ''"
                  >
                    {{ countdownText(item) }}
                  </span>
                </div>
                <p class="mt-0.5 text-caption text-ink-3">
                  {{ item.periodLabel || '所属期待公布' }}
                  <template v-if="item.dueDate"> · 截止 {{ item.dueDate }}</template>
                </p>
                <p v-if="item.estimate" class="mt-1 text-secondary text-ink-2">
                  {{ item.estimate }}
                </p>
                <div class="mt-2 flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    class="inline-flex items-center gap-1 rounded-full bg-primary-50 px-2.5 py-1 text-caption text-primary transition-colors hover:bg-primary/15"
                    @click="openPolicy(item)"
                  >
                    <FileText :size="13" aria-hidden="true" />
                    政策依据
                  </button>
                  <button
                    v-if="!item.filed"
                    type="button"
                    class="ml-auto inline-flex items-center gap-1 rounded-btn bg-primary-500 px-3 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-50"
                    :disabled="pendingKey === item.key"
                    @click="markFiled(item)"
                  >
                    <LoaderCircle
                      v-if="pendingKey === item.key"
                      :size="13"
                      class="animate-spin"
                      aria-hidden="true"
                    />
                    {{ pendingKey === item.key ? '提交中…' : '标记已申报' }}
                  </button>
                  <button
                    v-else
                    type="button"
                    class="ml-auto text-caption text-ink-3 transition-colors hover:text-ink"
                    :disabled="pendingKey === item.key"
                    @click="undoFiled(item)"
                  >
                    撤销
                  </button>
                </div>
              </div>
            </div>
          </article>
        </div>
      </div>
    </template>

    <PolicyDrawer :doc-id="activeDocId" @close="activeDocId = null" />
  </div>
</template>
