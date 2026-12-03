<script setup lang="ts">
import { Check, CircleAlert, FileText, LoaderCircle, QrCode, RefreshCw, Trash2 } from 'lucide-vue-next'
import { computed } from 'vue'

import type { QueueItem } from '../composables/useInvoiceQueue'

/**
 * D32：二维码优先上传队列（紧凑行）。
 * 上传即入账，不再有「逐张核对 / 全部确认入账」；每行只展示上传结果与后台 AI 状态。
 */
const props = defineProps<{
  items: QueueItem[]
}>()

const emit = defineEmits<{
  (event: 'remove', id: number): void
  (event: 'retry', id: number): void
}>()

function isAiBusy(item: QueueItem): boolean {
  return item.aiStatus === 'pending' || item.aiStatus === 'running'
}

function statusText(item: QueueItem): string {
  if (item.status === 'queued') return '排队中'
  if (item.status === 'uploading') return '上传中…'
  if (item.status === 'duplicate') return item.error || '这张发票已入账'
  if (item.status === 'failed') return item.error || '上传失败，请重试'
  if (item.aiStatus === 'failed') return 'AI 分析失败，稍后自动重试，也可手动补全'
  if (isAiBusy(item)) {
    return item.qrFound ? '已读取二维码 · AI 分析中' : '未识别到二维码 · AI 分析中'
  }
  return 'AI 已补全，待核对'
}

function statusClass(item: QueueItem): string {
  if (item.status === 'queued') return 'text-ink-3'
  if (item.status === 'uploading') return 'text-primary'
  if (item.status === 'duplicate') return 'text-warn'
  if (item.status === 'failed' || item.aiStatus === 'failed') return 'text-expense'
  if (isAiBusy(item) && item.qrFound) return 'text-success'
  if (isAiBusy(item)) return 'text-ink-3'
  return 'text-success'
}

type StatusIcon = 'spinner' | 'check' | 'alert' | 'qr' | 'none'

function statusIcon(item: QueueItem): StatusIcon {
  if (item.status === 'queued') return 'none'
  if (item.status === 'uploading') return 'spinner'
  if (item.status === 'duplicate' || item.status === 'failed') return 'alert'
  if (item.aiStatus === 'failed') return 'alert'
  if (isAiBusy(item)) return item.qrFound ? 'check' : 'qr'
  return 'check'
}

function rowClass(item: QueueItem): string {
  if (item.status === 'duplicate') return 'border-warn-200 bg-warn-50/40'
  if (item.status === 'failed') return 'border-expense/20 bg-expense-50/30'
  if (item.status === 'uploading') return 'border-primary/30'
  return 'border-line'
}

function thumb(item: QueueItem): string {
  return item.previewObjectUrl || item.localPreviewUrl
}

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '—'
  return (
    '¥' +
    value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

function entryMeta(item: QueueItem): string {
  const entry = item.entry
  if (!entry) return ''
  const parts: string[] = []
  if (entry.counterpartyName) parts.push(entry.counterpartyName)
  if (entry.date) parts.push(entry.date)
  if (Number.isFinite(entry.total) && entry.total > 0) parts.push(formatMoney(entry.total))
  return parts.join(' · ') || 'AI 补全后自动更新账目信息'
}

const summaryText = computed(() => {
  const total = props.items.length
  if (total === 0) return ''
  const uploaded = props.items.filter((item) => item.status === 'uploaded').length
  const busy = props.items.filter(
    (item) => item.status === 'queued' || item.status === 'uploading',
  ).length
  const duplicates = props.items.filter((item) => item.status === 'duplicate').length
  const failed = props.items.filter((item) => item.status === 'failed').length
  const parts = ['共 ' + total + ' 张']
  if (uploaded > 0) parts.push('已上传 ' + uploaded)
  if (busy > 0) parts.push('处理中 ' + busy)
  if (duplicates > 0) parts.push('已入账 ' + duplicates)
  if (failed > 0) parts.push('失败 ' + failed)
  return parts.join(' · ')
})
</script>

<template>
  <section v-if="props.items.length > 0" class="flex flex-col gap-2" aria-label="本次上传的发票">
    <p class="text-secondary text-ink-2">{{ summaryText }}</p>

    <ul class="flex flex-col gap-2" aria-label="上传队列">
      <li v-for="item in props.items" :key="item.id">
        <div class="flex items-start gap-3 rounded-card border bg-card p-3" :class="rowClass(item)">
          <div
            class="relative flex h-14 w-14 shrink-0 items-center justify-center overflow-hidden rounded-btn border border-line bg-bg"
            aria-hidden="true"
          >
            <img v-if="thumb(item)" :src="thumb(item)" alt="" class="h-full w-full object-cover" />
            <FileText v-else :size="20" class="text-ink-3" />
            <span
              v-if="item.status === 'uploading'"
              class="absolute inset-0 flex items-center justify-center bg-black/35"
            >
              <LoaderCircle :size="16" class="animate-spin text-white" />
            </span>
          </div>

          <div class="min-w-0 flex-1">
            <div class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
              <p class="min-w-0 max-w-full truncate text-body text-ink" :title="item.fileName">
                {{ item.fileName }}
              </p>
              <span
                v-if="item.qrFound && item.status === 'uploaded'"
                class="shrink-0 rounded-full bg-success/10 px-1.5 py-0.5 text-caption leading-none text-income"
                title="发票号码、日期、金额来自发票二维码"
              >
                二维码
              </span>
            </div>

            <p
              class="mt-1 flex items-start gap-1 break-words text-caption leading-5"
              :class="statusClass(item)"
            >
              <LoaderCircle
                v-if="statusIcon(item) === 'spinner'"
                :size="12"
                class="mt-1 shrink-0 animate-spin"
                aria-hidden="true"
              />
              <Check
                v-else-if="statusIcon(item) === 'check'"
                :size="12"
                class="mt-1 shrink-0"
                aria-hidden="true"
              />
              <CircleAlert
                v-else-if="statusIcon(item) === 'alert'"
                :size="12"
                class="mt-1 shrink-0"
                aria-hidden="true"
              />
              <QrCode
                v-else-if="statusIcon(item) === 'qr'"
                :size="12"
                class="mt-1 shrink-0"
                aria-hidden="true"
              />
              <span class="min-w-0">{{ statusText(item) }}</span>
            </p>

            <p
              v-if="item.status === 'uploaded' && entryMeta(item)"
              class="mt-0.5 truncate text-caption text-ink-3"
            >
              {{ entryMeta(item) }}
            </p>

            <div class="mt-2 flex flex-wrap items-center gap-2">
              <button
                v-if="item.status === 'failed' && item.retryable"
                type="button"
                class="flex items-center gap-1 rounded-full border border-line bg-card px-2.5 py-1 text-caption text-ink-2 transition-colors hover:border-primary/40 hover:text-primary"
                @click="emit('retry', item.id)"
              >
                <RefreshCw :size="12" aria-hidden="true" />
                重试
              </button>
              <button
                type="button"
                class="flex items-center gap-1 rounded-full px-2.5 py-1 text-caption text-ink-3 transition-colors hover:text-expense"
                @click="emit('remove', item.id)"
              >
                <Trash2 :size="12" aria-hidden="true" />
                移除
              </button>
            </div>
          </div>
        </div>
      </li>
    </ul>
  </section>
</template>