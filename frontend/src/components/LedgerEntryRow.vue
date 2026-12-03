<script setup lang="ts">
import { Check, Pencil, QrCode, ReceiptText, Trash2 } from 'lucide-vue-next'
import { computed } from 'vue'

import type { LedgerEntry } from '../api/invoice'

/**
 * 台账条目行：日期 / 摘要 / 分类 / 对方 / 金额 + 操作按钮。
 * D30：待核对栏（reviewMode）复用同一行，操作换成「核对」+「标记已核对」，不显示删除。
 * D36：一行只留一个状态徽标；二维码降级为标题后的小图标；手机上日期独占一行。
 */
const props = withDefaults(
  defineProps<{
    entry: LedgerEntry
    /** D30：待核对栏模式 —— 显示「标记已核对」快捷按钮并隐藏删除 */
    reviewMode?: boolean
  }>(),
  { reviewMode: false },
)

const emit = defineEmits<{
  (event: 'view', entry: LedgerEntry): void
  (event: 'edit', entry: LedgerEntry): void
  (event: 'delete', entry: LedgerEntry): void
  /** D30：待核对栏快捷标记已核对 */
  (event: 'review', entry: LedgerEntry): void
}>()

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '¥—'
  return (
    '¥' +
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

/** D32：AI 正在后台补全时，核对按钮暂不可用（避免 AI 结果覆盖用户确认）。 */
const aiBusy = computed(
  () => props.entry.aiStatus === 'pending' || props.entry.aiStatus === 'running',
)

/**
 * D36：状态徽标只保留一个，优先级 AI 分析中 > AI 分析失败 > 待核对。
 * 「二维码」不再占一个文字徽标，改为标题后的小图标。
 */
const statusBadge = computed<{
  label: string
  title: string
  pillClass: string
  pulse: boolean
} | null>(() => {
  if (aiBusy.value) {
    return {
      label: 'AI 分析中',
      title: 'AI 正在后台分析这张发票',
      pillClass: 'bg-primary-50 text-primary',
      pulse: true,
    }
  }
  if (props.entry.aiStatus === 'failed') {
    return {
      label: 'AI 分析失败',
      title: 'AI 分析失败，可手动补全后核对',
      pillClass: 'bg-expense-50 text-expense',
      pulse: false,
    }
  }
  if (props.entry.needsReview) {
    return {
      label: '待核对',
      title: props.entry.reviewNotes || '入账时仍有字段待核对',
      pillClass: 'bg-warn-50 text-warn',
      pulse: false,
    }
  }
  return null
})
</script>

<template>
  <!-- D36：行之间不再画分隔线，用列表间距 + 整行 hover 底色分组 -->
  <div
    class="-mx-2 flex items-center gap-2 rounded-btn px-2 py-3 transition-colors hover:bg-bg active:bg-bg"
  >
    <div class="min-w-0 flex-1">
      <!-- D32：徽标可换行，375px 下不挤成横向滚动；标题仍可截断 -->
      <div class="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
        <!-- D36：二维码来源用 14px 图标紧贴标题，不再显示「二维码」文字徽标 -->
        <div class="flex min-w-0 max-w-full items-center gap-1">
          <p class="min-w-0 truncate text-body font-medium text-ink">
            {{ props.entry.itemSummary || props.entry.category || '未填写摘要' }}
          </p>
          <QrCode
            v-if="props.entry.qrFields.length > 0"
            :size="14"
            class="shrink-0 text-ink-3"
            role="img"
            title="来自发票二维码"
            aria-label="来自发票二维码"
          />
        </div>
        <!-- D36：AI 分析中 > AI 分析失败 > 待核对，同一行最多一个状态徽标 -->
        <span
          v-if="statusBadge"
          class="inline-flex shrink-0 items-center gap-1 rounded-full px-1.5 py-0.5 text-caption leading-none"
          :class="statusBadge.pillClass"
          :title="statusBadge.title"
        >
          <span
            v-if="statusBadge.pulse"
            class="h-1.5 w-1.5 animate-pulse rounded-full bg-primary"
            aria-hidden="true"
          />
          {{ statusBadge.label }}
        </span>
        <span
          v-if="props.entry.source === 'manual'"
          class="shrink-0 rounded-full bg-bg px-1.5 py-0.5 text-caption leading-none text-ink-3"
        >
          手动
        </span>
        <span
          v-if="props.entry.claimantName"
          class="max-w-[7rem] shrink-0 truncate rounded-full bg-primary-50 px-1.5 py-0.5 text-caption leading-none text-primary"
          :title="'报销人：' + props.entry.claimantName + (props.entry.claimantNo ? '（' + props.entry.claimantNo + '）' : '')"
        >
          {{ props.entry.claimantName }}
        </span>
      </div>
      <!-- D36：手机只显示日期；≥ md 显示「日期 · 科目」，不再把科目截成「管理费…」 -->
      <p class="mt-0.5 truncate text-caption text-ink-3">
        <span class="md:hidden">{{ props.entry.date }}</span>
        <span class="hidden md:inline">{{ props.entry.date }} · {{ props.entry.subject || '未分类科目' }}</span>
      </p>
    </div>
    <p
      class="shrink-0 text-body font-semibold tabular-nums"
      :class="props.entry.direction === 'income' ? 'text-income' : 'text-expense'"
    >
      {{ props.entry.direction === 'income' ? '+' : '-' }}{{ formatMoney(props.entry.total) }}
    </p>
    <div class="flex shrink-0 items-center gap-0.5">
      <!-- D14/D36：有原始发票的条目只留「票」图标按钮；浅底是唯一保留的操作底色。 -->
      <button
        v-if="props.entry.fileId"
        type="button"
        class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-primary-50 text-primary transition-colors hover:bg-primary/15"
        aria-label="查看发票"
        :title="props.entry.fileName || '查看发票预览'"
        @click="emit('view', props.entry)"
      >
        <ReceiptText :size="15" aria-hidden="true" />
      </button>
      <!-- D30/D36：待核对栏快捷操作，图标化并保持 AI 分析中禁用 -->
      <button
        v-if="props.reviewMode"
        type="button"
        class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-ink-3 transition-colors enabled:hover:text-success disabled:cursor-not-allowed disabled:opacity-40"
        :aria-label="aiBusy ? 'AI 分析完成后再核对' : '标记已核对'"
        :title="aiBusy ? 'AI 分析完成后再核对' : '标记已核对'"
        :disabled="aiBusy"
        @click="emit('review', props.entry)"
      >
        <Check :size="15" aria-hidden="true" />
      </button>
      <button
        type="button"
        class="flex h-8 w-8 items-center justify-center rounded-full text-ink-3 transition-colors hover:text-primary"
        :aria-label="props.reviewMode ? '核对账目' : '编辑账目'"
        :title="props.reviewMode ? '核对' : '编辑'"
        @click="emit('edit', props.entry)"
      >
        <Pencil :size="15" aria-hidden="true" />
      </button>
      <button
        v-if="!props.reviewMode"
        type="button"
        class="flex h-8 w-8 items-center justify-center rounded-full text-ink-3 transition-colors hover:text-expense"
        aria-label="删除账目"
        title="删除"
        @click="emit('delete', props.entry)"
      >
        <Trash2 :size="15" aria-hidden="true" />
      </button>
    </div>
  </div>
</template>
