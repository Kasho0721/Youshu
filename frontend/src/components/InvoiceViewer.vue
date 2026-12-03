<script setup lang="ts">
import { CircleAlert, Download, FileText, LoaderCircle, X } from 'lucide-vue-next'
import { onBeforeUnmount, onMounted, ref } from 'vue'

import { fetchOriginalBlob, loadPreviewUrl } from '../api/invoice'
import type { LedgerEntry } from '../api/invoice'

/**
 * D14：台账发票原件/预览查看器。
 *
 * - 打开时才通过带鉴权的 blob 请求加载 preview（列表行绝不为预览发请求）；
 * - 桌面：模态框 fit-to-width，点击图片切换 100% 缩放并可滚动查看；
 * - 手机：全屏覆盖，图片在滚动容器里，不禁用 touch-action / 浏览器缩放，支持原生双指缩放；
 * - 下载原件走 GET /invoices/{id}/original，文件名取 Content-Disposition；
 * - 关闭：✕ / Esc / 手机返回手势（pushState + popstate）；卸载时 revoke object URL。
 */
const props = defineProps<{ entry: LedgerEntry }>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

const MARKER = '__xqysInvoiceViewer'
const previewUrl = ref('')
const previewLoading = ref(true)
const previewError = ref('')
const zoomed = ref(false)
const downloading = ref(false)
const downloadError = ref('')
let disposed = false
let historyPushed = false

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '—'
  return (
    '¥' +
    Math.abs(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

function fileTypeLabel(): string {
  const type = (props.entry.fileType || '').trim()
  if (type) return type.replace(/^\./, '').toUpperCase()
  const name = props.entry.fileName || ''
  const match = /\.([a-z0-9]+)$/i.exec(name)
  return match ? match[1].toUpperCase() : '文件'
}

function revokePreview(): void {
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = ''
  }
}

async function loadPreview(): Promise<void> {
  previewLoading.value = true
  previewError.value = ''
  if (!props.entry.fileId) {
    previewLoading.value = false
    previewError.value = '这条账目没有关联发票文件'
    return
  }
  try {
    const url = await loadPreviewUrl(props.entry.fileId)
    if (disposed) {
      URL.revokeObjectURL(url)
      return
    }
    previewUrl.value = url
  } catch {
    previewError.value = '发票预览加载失败，请稍后重试'
  } finally {
    previewLoading.value = false
  }
}

async function downloadOriginal(): Promise<void> {
  if (downloading.value || !props.entry.fileId) return
  downloading.value = true
  downloadError.value = ''
  try {
    const { blob, filename } = await fetchOriginalBlob(
      props.entry.fileId,
      props.entry.fileName || 'invoice.bin',
    )
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.rel = 'noopener'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    // 给浏览器留出读取 blob 的时间后再 revoke
    window.setTimeout(() => URL.revokeObjectURL(url), 1500)
  } catch {
    downloadError.value = '下载原件失败，请稍后重试'
  } finally {
    downloading.value = false
  }
}

function toggleZoom(): void {
  if (!previewUrl.value) return
  zoomed.value = !zoomed.value
}

function popHistoryMarker(): void {
  if (!historyPushed) return
  historyPushed = false
  try {
    window.history.back()
  } catch {
    // 没有可回退的历史时忽略
  }
}

/** ✕ / Esc / 父组件关闭：先弹掉我们 push 的 history，再通知关闭。 */
function requestClose(): void {
  popHistoryMarker()
  emit('close')
}

function onPopState(): void {
  // 手机返回手势：只关闭 viewer，不再 back 一次
  if (!historyPushed) return
  historyPushed = false
  emit('close')
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') requestClose()
}

onMounted(() => {
  try {
    const base = typeof window.history.state === 'object' && window.history.state ? window.history.state : {}
    window.history.pushState({ ...base, [MARKER]: true }, '')
    historyPushed = true
  } catch {
    historyPushed = false
  }
  window.addEventListener('popstate', onPopState)
  document.addEventListener('keydown', onKeydown)
  void loadPreview()
})

onBeforeUnmount(() => {
  disposed = true
  window.removeEventListener('popstate', onPopState)
  document.removeEventListener('keydown', onKeydown)
  revokePreview()
  // 父组件直接销毁（非 ✕/返回）时也把 history 标记弹掉
  popHistoryMarker()
})
</script>

<template>
  <Teleport to="body">
    <div
      class="fixed inset-0 z-[80] flex items-stretch justify-center bg-scrim/70 md:items-center md:p-6"
      role="dialog"
      aria-modal="true"
      aria-label="发票原件查看"
      @click.self="requestClose"
    >
      <section
        class="flex h-full w-full flex-col bg-bg md:h-auto md:max-h-[92vh] md:w-[min(960px,92vw)] md:rounded-card md:bg-pop md:shadow-modal"
      >
        <!-- Header：条目信息 + 原始文件信息 + 下载/关闭 -->
        <header class="shrink-0 border-b border-line bg-card px-4 py-3 md:px-5">
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <p class="text-body font-medium text-ink">
                {{ entry.counterpartyName || '对方待核对' }}
                <span class="ml-1 text-ink-3">·</span>
                <span class="ml-1">{{ entry.date || '日期待核对' }}</span>
              </p>
              <p class="mt-0.5 truncate text-caption text-ink-3">
                {{ entry.fileName || '发票文件' }} · {{ fileTypeLabel() }}
              </p>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <button
                type="button"
                class="flex h-9 items-center gap-1.5 rounded-full bg-primary-500 px-3 text-caption font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
                :disabled="downloading || !entry.fileId"
                aria-label="下载原件"
                @click="downloadOriginal"
              >
                <LoaderCircle v-if="downloading" :size="14" class="animate-spin" aria-hidden="true" />
                <Download v-else :size="14" aria-hidden="true" />
                下载原件
              </button>
              <button
                type="button"
                class="flex h-9 w-9 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-bg hover:text-ink"
                aria-label="关闭发票预览"
                @click="requestClose"
              >
                <X :size="18" />
              </button>
            </div>
          </div>
          <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-caption">
            <span class="text-ink-3">金额</span>
            <span
              class="font-semibold tabular-nums"
              :class="entry.direction === 'income' ? 'text-income' : 'text-expense'"
            >
              {{ entry.direction === 'income' ? '+' : '-' }}{{ formatMoney(entry.total) }}
            </span>
            <span v-if="entry.category" class="text-ink-3">· {{ entry.category }}</span>
            <span v-if="entry.invoiceNumber" class="text-ink-3">· 发票号码 {{ entry.invoiceNumber }}</span>
          </div>
          <p v-if="downloadError" class="mt-2 text-caption text-warn" role="alert">
            {{ downloadError }}
          </p>
        </header>

        <!-- Image：桌面 fit-to-width、点击切换 100% 缩放；手机滚动容器 + 原生 pinch zoom -->
        <div class="min-h-0 flex-1 overflow-auto bg-line md:bg-bg">
          <div class="flex min-h-full items-start justify-center p-2 md:p-4">
            <div v-if="previewLoading" class="flex items-center gap-2 py-16 text-secondary text-ink-3">
              <LoaderCircle :size="18" class="animate-spin" aria-hidden="true" />
              正在加载发票预览…
            </div>
            <div
              v-else-if="previewError"
              class="flex flex-col items-center gap-2 py-16 text-center text-secondary text-ink-3"
            >
              <CircleAlert :size="22" class="text-warn" aria-hidden="true" />
              <p>{{ previewError }}</p>
            </div>
            <img
              v-else-if="previewUrl"
              :src="previewUrl"
              alt="发票预览"
              class="block h-auto rounded-tag bg-white shadow-card"
              :class="
                zoomed
                  ? 'w-auto max-w-none cursor-zoom-out'
                  : 'w-full max-w-full cursor-zoom-in md:w-full'
              "
              @click="toggleZoom"
            />
            <div v-else class="flex flex-col items-center gap-2 py-16 text-secondary text-ink-3">
              <FileText :size="26" aria-hidden="true" />
              <p>没有可显示的发票预览</p>
            </div>
          </div>
        </div>

        <footer class="shrink-0 border-t border-line bg-card px-4 py-2 text-caption text-ink-3 md:px-5">
          {{ zoomed ? '已放大到 100%，可拖动/滚动查看；点击图片恢复适应宽度' : '点击图片可放大到 100% 查看' }}
        </footer>
      </section>
    </div>
  </Teleport>
</template>
