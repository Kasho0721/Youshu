<script setup lang="ts">
import {
  Camera,
  Check,
  CheckCheck,
  CircleAlert,
  LoaderCircle,
  Upload,
} from 'lucide-vue-next'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'

import {
  EMPTY_REIMBURSEMENT,
  EXPENSE_CATEGORY_GROUPS,
  FALLBACK_INCOME_CATEGORY_GROUPS,
  fetchAiStatus,
  fetchLedgerCategories,
  listLedger,
  updateLedgerEntry,
} from '../api/invoice'
import type {
  AiStatus,
  LedgerCategoryOptions,
  LedgerEntry,
  UploadInvoiceResult,
} from '../api/invoice'
import { getErrorMessage } from '../api/http'
import Card from '../components/Card.vue'
import EntryEditDialog from '../components/EntryEditDialog.vue'
import InvoiceQueue from '../components/InvoiceQueue.vue'
import InvoiceViewer from '../components/InvoiceViewer.vue'
import LedgerEntryRow from '../components/LedgerEntryRow.vue'
import { useInvoiceQueue } from '../composables/useInvoiceQueue'
import { reviewedEntryPayload } from '../utils/ledgerEntry'
import { countPdfPages, isPdfFile, renderPdfPages } from '../utils/pdfPages'

/** D30：记账页只有两个视图 —— 上传发票 / 待核对（台账已拆到 /ledger 独立页） */
type TabKey = 'upload' | 'review'

const route = useRoute()
const router = useRouter()

// D32：上传即入账；每张成功后用服务端 message 提示「可以直接上传下一张」。
const successMessage = ref('')
const queue = useInvoiceQueue({ onUploaded: handleUploaded })

const fileInputEl = ref<HTMLInputElement | null>(null)
const cameraInputEl = ref<HTMLInputElement | null>(null)
const dragging = ref(false)

const activeTab = ref<TabKey>('upload')

/**
 * D27：收入/支出分类（扁平 + 按准则科目分组）。
 * 收入按企业行业来自后端；接口未返回前先用兜底三类，避免下拉为空。
 */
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

// ---------------------------------------------------------------------------
// D30：待核对栏（跨全部日期，GET /api/ledger?needs_review=true）
// ---------------------------------------------------------------------------

const reviewEntries = ref<LedgerEntry[]>([])
const reviewCount = ref(0)
const reviewLoading = ref(false)
const reviewError = ref('')
const reviewActionError = ref('')
const reviewNotice = ref('')
const markingReviewId = ref<number | null>(null)

const entryEditorOpen = ref(false)
const editingEntry = ref<LedgerEntry | null>(null)
const viewerEntry = ref<LedgerEntry | null>(null)

async function loadReviewQueue(): Promise<void> {
  reviewLoading.value = true
  reviewError.value = ''
  try {
    const data = await listLedger('', 'all', { needs_review: true })
    reviewEntries.value = data.entries
    reviewCount.value = data.totals.count
  } catch (error) {
    reviewError.value = getErrorMessage(error, '待核对账目加载失败，请稍后重试')
  } finally {
    reviewLoading.value = false
  }
}

// ---------------------------------------------------------------------------
// D32：上传完成提示 + 后台 AI 状态轮询
// ---------------------------------------------------------------------------

let reviewReloadTimer: number | null = null
let viewDisposed = false

/** 多次上传/多条 AI 完成时合并成一次待核对列表刷新。 */
function scheduleReviewReload(delay = 200): void {
  if (viewDisposed) return
  if (reviewReloadTimer !== null) window.clearTimeout(reviewReloadTimer)
  reviewReloadTimer = window.setTimeout(() => {
    reviewReloadTimer = null
    void loadReviewQueue()
  }, delay)
}

function handleUploaded(result: UploadInvoiceResult): void {
  successMessage.value = result.message
  scheduleReviewReload()
}

const AI_STATUS_POLL_MS = 3000
const AI_STATUS_BATCH_LIMIT = 50

function isAiBusy(status: AiStatus): boolean {
  return status === 'pending' || status === 'running'
}

/** 上传队列 + 待核对列表中仍在分析/排队分析的 id（后端最多接受 50 个）。 */
const watchedAiIds = computed<number[]>(() => {
  const ids = new Set<number>()
  for (const item of queue.items) {
    if (item.status === 'uploaded' && item.entry && isAiBusy(item.aiStatus)) {
      ids.add(item.entry.id)
    }
  }
  for (const entry of reviewEntries.value) {
    if (isAiBusy(entry.aiStatus)) ids.add(entry.id)
  }
  return Array.from(ids)
    .filter((id) => id > 0)
    .sort((left, right) => left - right)
    .slice(0, AI_STATUS_BATCH_LIMIT)
})

let aiPollTimer: number | null = null
let aiPollInFlight = false

function stopAiPolling(): void {
  if (aiPollTimer !== null) {
    window.clearTimeout(aiPollTimer)
    aiPollTimer = null
  }
}

/** 用递归 setTimeout（而不是 setInterval），请求慢时不会叠加。 */
function scheduleAiPoll(): void {
  if (viewDisposed || aiPollTimer !== null || aiPollInFlight) return
  if (document.visibilityState === 'hidden') return
  if (watchedAiIds.value.length === 0) return
  aiPollTimer = window.setTimeout(() => {
    aiPollTimer = null
    void pollAiStatus()
  }, AI_STATUS_POLL_MS)
}

async function pollAiStatus(): Promise<void> {
  if (aiPollInFlight || document.visibilityState === 'hidden') return
  const ids = watchedAiIds.value
  if (ids.length === 0) return
  aiPollInFlight = true
  let becameTerminal = false
  try {
    const statuses = await fetchAiStatus(ids)
    if (viewDisposed) return
    for (const status of statuses) {
      const queueItem = queue.items.find((item) => item.entry?.id === status.id)
      const reviewEntry = reviewEntries.value.find((entry) => entry.id === status.id)
      const wasBusy =
        (queueItem ? isAiBusy(queueItem.aiStatus) : false) ||
        (reviewEntry ? isAiBusy(reviewEntry.aiStatus) : false)
      queue.setAiStatus(status.id, status.aiStatus)
      if (reviewEntry) reviewEntry.aiStatus = status.aiStatus
      if (wasBusy && !isAiBusy(status.aiStatus)) becameTerminal = true
    }
  } catch {
    // 轮询失败静默重试；不要用错误横幅打断用户继续上传。
  } finally {
    aiPollInFlight = false
    if (!viewDisposed) {
      if (becameTerminal) scheduleReviewReload()
      if (watchedAiIds.value.length > 0) scheduleAiPoll()
    }
  }
}

function handleVisibilityChange(): void {
  if (document.visibilityState === 'hidden') stopAiPolling()
  else scheduleAiPoll()
}

watch(
  watchedAiIds,
  (ids) => {
    if (ids.length === 0) stopAiPolling()
    else scheduleAiPoll()
  },
)

function openReviewEntry(entry: LedgerEntry): void {
  editingEntry.value = entry
  entryEditorOpen.value = true
}

function closeEntryEditor(): void {
  entryEditorOpen.value = false
  editingEntry.value = null
}

function onEntryEditorSaved(): void {
  void loadReviewQueue()
}

/** D30：快捷「标记已核对」——PUT 完整请求体，保留金额/分类/对方/报销人/发票号等字段。 */
async function markReviewed(entry: LedgerEntry): Promise<void> {
  if (isAiBusy(entry.aiStatus)) return
  if (markingReviewId.value !== null) return
  markingReviewId.value = entry.id
  reviewActionError.value = ''
  reviewNotice.value = ''
  try {
    await updateLedgerEntry(entry.id, reviewedEntryPayload(entry))
    reviewNotice.value = '已标记「' + (entry.itemSummary || entry.category || '该账目') + '」为已核对'
    await loadReviewQueue()
  } catch (error) {
    reviewActionError.value = getErrorMessage(error, '标记已核对失败，请稍后重试')
  } finally {
    markingReviewId.value = null
  }
}

function openViewer(entry: LedgerEntry): void {
  viewerEntry.value = entry
}

// ---------------------------------------------------------------------------
// 批量上传（逻辑在 useInvoiceQueue，本页只负责交互编排）
// ---------------------------------------------------------------------------

function openFilePicker(): void {
  fileInputEl.value?.click()
}

function openCamera(): void {
  cameraInputEl.value?.click()
}

/** 拆分多页 PDF 时的进度提示，例如「正在拆分 12 / 62 页」 */
const splitNotice = ref('')
const splitting = ref(false)

/**
 * 选中/拖入的文件：多页 PDF（每页一张发票照片）先问是否按页拆开，
 * 拆开后每页渲染成 JPG 进入上传队列；其余文件照旧入队。
 */
async function handleIncomingFiles(files: File[]): Promise<void> {
  if (files.length === 0) return
  successMessage.value = ''
  const others: File[] = []
  const multiPagePdfs: { file: File; pages: number }[] = []
  for (const file of files) {
    if (isPdfFile(file)) {
      const pages = await countPdfPages(file)
      if (pages > 1) {
        multiPagePdfs.push({ file, pages })
        continue
      }
    }
    others.push(file)
  }
  if (others.length > 0) queue.addFiles(others)
  for (const { file, pages } of multiPagePdfs) {
    const split = window.confirm(
      '「' + file.name + '」有 ' + pages + ' 页。按「每页一张发票」拆开逐张上传吗？\n选择「取消」则整份 PDF 当作一张发票上传。',
    )
    if (!split) {
      queue.addFiles([file])
      continue
    }
    splitting.value = true
    splitNotice.value = '正在拆分「' + file.name + '」…'
    try {
      const images = await renderPdfPages(file, (done, total) => {
        splitNotice.value = '正在拆分「' + file.name + '」' + done + ' / ' + total + ' 页'
      })
      queue.addPages(images, file.name)
      splitNotice.value = ''
    } catch (error) {
      splitNotice.value = '拆分「' + file.name + '」失败：' + getErrorMessage(error, '文件可能已损坏或加密')
    } finally {
      splitting.value = false
    }
  }
}

function onFileInput(event: Event): void {
  const input = event.target as HTMLInputElement
  // 先复制成数组再清空 input：部分浏览器清空 value 后 FileList 会变成空
  const files = input.files ? Array.from(input.files) : []
  input.value = ''
  void handleIncomingFiles(files)
}

function onDragOver(): void {
  dragging.value = true
}

function onDragLeave(): void {
  dragging.value = false
}

function onDrop(event: DragEvent): void {
  dragging.value = false
  successMessage.value = ''
  if (!event.dataTransfer) return
  void handleIncomingFiles(Array.from(event.dataTransfer.files))
}

function removeQueueItem(id: number): void {
  queue.removeItem(id)
}

function retryQueueItem(id: number): void {
  queue.retryItem(id)
}

// ---------------------------------------------------------------------------
// 视图切换 + URL（D30：/invoice?tab=review；默认 upload）
// ---------------------------------------------------------------------------

function tabQueryString(value: unknown): string {
  if (Array.isArray(value)) return typeof value[0] === 'string' ? value[0] : ''
  return typeof value === 'string' ? value : ''
}

function applyInvoiceTab(): void {
  if (route.name !== 'invoice') return
  const tab = tabQueryString(route.query.tab)
  const reviewFlag = tabQueryString(route.query.review).toLowerCase()
  const wanted: TabKey =
    tab === 'review' || reviewFlag === '1' || reviewFlag === 'true' ? 'review' : 'upload'
  activeTab.value = wanted
  // 规范化旧链接：/invoice?review=1 → /invoice?tab=review
  if (wanted === 'review' && tab !== 'review') {
    void router.replace({ name: 'invoice', query: { tab: 'review' } })
  } else if (wanted === 'upload' && tab === 'upload') {
    void router.replace({ name: 'invoice', query: {} })
  }
}

function setInvoiceTab(tab: TabKey): void {
  activeTab.value = tab
  void router.replace({ name: 'invoice', query: tab === 'review' ? { tab: 'review' } : {} })
}

watch(
  () => route.query,
  () => {
    applyInvoiceTab()
  },
  { deep: true },
)

// ---------------------------------------------------------------------------
// 生命周期 / 离开守卫
// ---------------------------------------------------------------------------

function handleBeforeUnload(event: BeforeUnloadEvent): void {
  if (queue.activeCount.value === 0) return
  // 浏览器会忽略自定义文案，只显示通用确认框；这里仍按规范设置
  event.preventDefault()
  event.returnValue = ''
}

onBeforeRouteLeave(() => {
  if (queue.activeCount.value === 0) return true
  return window.confirm('还有 ' + queue.activeCount.value + ' 张发票正在上传，确定离开？')
})

onMounted(() => {
  // D27：收入分类按企业行业以后端为准；接口失败时保留兜底三类
  void fetchLedgerCategories()
    .then((categories) => {
      ledgerCategories.value = categories
    })
    .catch(() => undefined)
  applyInvoiceTab()
  void loadReviewQueue()
  window.addEventListener('beforeunload', handleBeforeUnload)
  document.addEventListener('visibilitychange', handleVisibilityChange)
})

onBeforeUnmount(() => {
  viewDisposed = true
  stopAiPolling()
  if (reviewReloadTimer !== null) {
    window.clearTimeout(reviewReloadTimer)
    reviewReloadTimer = null
  }
  queue.dispose()
  window.removeEventListener('beforeunload', handleBeforeUnload)
  document.removeEventListener('visibilitychange', handleVisibilityChange)
})
</script>

<template>
  <div class="flex flex-col gap-4 md:gap-5">
    <!-- 移动端视图切换：上传发票 / 待核对 -->
    <div
      class="grid grid-cols-2 gap-1 rounded-btn bg-card p-1 shadow-card lg:hidden"
      role="tablist"
      aria-label="票据记账视图切换"
    >
      <button
        type="button"
        role="tab"
        :aria-selected="activeTab === 'upload'"
        class="rounded-btn py-2 text-secondary transition-colors"
        :class="activeTab === 'upload' ? 'bg-primary-500 font-medium text-white' : 'text-ink-2'"
        @click="setInvoiceTab('upload')"
      >
        上传发票
      </button>
      <button
        type="button"
        role="tab"
        :aria-selected="activeTab === 'review'"
        class="rounded-btn py-2 text-secondary transition-colors"
        :class="activeTab === 'review' ? 'bg-primary-500 font-medium text-white' : 'text-ink-2'"
        @click="setInvoiceTab('review')"
      >
        待核对 ({{ reviewCount }})
      </button>
    </div>

    <div
      class="flex flex-col gap-4 lg:grid lg:grid-cols-[minmax(0,1.1fr)_minmax(0,0.9fr)] lg:items-start lg:gap-5"
    >
      <!-- 左：上传发票（二维码优先，上传即入账） -->
      <div
        :class="
          activeTab === 'upload' ? 'flex min-w-0 flex-col gap-4' : 'hidden lg:flex lg:flex-col lg:gap-4'
        "
      >
        <Card>
          <p
            v-if="successMessage"
            class="mb-3 flex items-start gap-1.5 rounded-btn bg-success/10 px-3 py-2 text-secondary text-success"
            role="status"
          >
            <Check :size="16" class="mt-0.5 shrink-0" />
            <span>{{ successMessage }}</span>
          </p>
          <p
            v-if="queue.batchNotice.value"
            class="mb-3 flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
            role="alert"
          >
            <CircleAlert :size="16" class="mt-0.5 shrink-0" />
            <span>{{ queue.batchNotice.value }}</span>
          </p>
          <p
            v-if="splitNotice"
            class="mb-3 flex items-start gap-1.5 rounded-btn bg-primary-50 px-3 py-2 text-secondary text-primary"
            role="status"
            aria-live="polite"
          >
            <LoaderCircle v-if="splitting" :size="16" class="mt-0.5 shrink-0 animate-spin" />
            <CircleAlert v-else :size="16" class="mt-0.5 shrink-0" />
            <span>{{ splitNotice }}</span>
          </p>

          <input
            id="invoice-file-input"
            ref="fileInputEl"
            type="file"
            class="hidden"
            accept="image/*,.pdf,.ofd,.xml"
            multiple
            aria-label="选择发票文件（可多选）"
            @change="onFileInput"
          />
          <input
            id="invoice-camera-input"
            ref="cameraInputEl"
            type="file"
            class="hidden"
            accept="image/*"
            capture="environment"
            aria-label="拍照上传发票"
            @change="onFileInput"
          />

          <!-- 上传区：始终可用，单张/多张走同一队列 -->
          <div
            class="flex flex-col items-center justify-center gap-2 rounded-card border-2 border-dashed px-4 py-8 text-center transition-colors md:py-10"
            :class="
              dragging
                ? 'border-primary bg-primary-50'
                : 'border-line bg-bg hover:border-primary/40 hover:bg-primary-50/50'
            "
            role="button"
            tabindex="0"
            aria-label="拍照或批量上传发票"
            @click="openFilePicker"
            @keydown.enter.prevent="openFilePicker"
            @keydown.space.prevent="openFilePicker"
            @dragover.prevent="onDragOver"
            @dragleave="onDragLeave"
            @drop.prevent="onDrop"
          >
            <span class="flex h-12 w-12 items-center justify-center rounded-full bg-primary-50 text-primary">
              <Upload :size="22" />
            </span>
            <p class="text-body font-medium text-ink">拍照 / 上传发票（可多选）</p>
            <p class="text-secondary text-ink-3">点击选择文件，或将多张发票拖拽到这里</p>
            <p class="text-caption text-ink-3">
              JPG、PNG、PDF、OFD、XML，单文件不超过 10MB，一次最多 10 张
            </p>
            <button
              type="button"
              class="mt-2 flex items-center gap-1.5 rounded-full border border-primary/40 bg-card px-3 py-1.5 text-caption text-primary md:hidden"
              @click.stop="openCamera"
            >
              <Camera :size="15" />
              拍照
            </button>
          </div>

          <p class="mt-2 text-caption leading-5 text-ink-3">
            传完就自动记账，可以接着传下一张。识别好的账会进「待核对」。
          </p>

          <div v-if="queue.items.length > 0" class="mt-4">
            <InvoiceQueue
              :items="queue.items"
              @remove="removeQueueItem"
              @retry="retryQueueItem"
            />
          </div>
        </Card>
      </div>

      <!-- 右：待核对（跨全部日期；桌面常驻，移动端 tab） -->
      <div
        :class="
          activeTab === 'review' ? 'flex min-w-0 flex-col gap-4' : 'hidden lg:flex lg:flex-col lg:gap-4'
        "
      >
        <Card title="待核对">
          <template #extra>
            <span
              class="rounded-full bg-warn-50 px-2.5 py-1 text-caption font-medium text-warn"
              data-review-count
            >
              待核对 ({{ reviewCount }})
            </span>
          </template>

          <p
            v-if="reviewNotice"
            class="mb-3 flex items-start gap-1.5 rounded-btn bg-success/10 px-3 py-2 text-secondary text-success"
            role="status"
          >
            <Check :size="16" class="mt-0.5 shrink-0" />
            <span>{{ reviewNotice }}</span>
          </p>
          <p
            v-if="reviewActionError"
            class="mb-3 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
            role="alert"
          >
            {{ reviewActionError }}
          </p>

          <div v-if="reviewLoading" class="flex items-center justify-center gap-2 py-10 text-secondary text-ink-3">
            <LoaderCircle :size="16" class="animate-spin" aria-hidden="true" />
            正在加载待核对账目…
          </div>
          <div v-else-if="reviewError" class="flex flex-col items-center gap-3 py-10 text-center">
            <p class="text-secondary text-ink-2">{{ reviewError }}</p>
            <button
              type="button"
              class="rounded-full border border-line bg-card px-4 py-1.5 text-caption text-ink-2 hover:bg-primary-50 hover:text-primary"
              @click="loadReviewQueue"
            >
              重试
            </button>
          </div>
          <div
            v-else-if="reviewEntries.length === 0"
            class="flex flex-col items-center gap-2 py-10 text-center"
          >
            <CheckCheck :size="26" class="text-success" aria-hidden="true" />
            <p class="text-secondary leading-6 text-ink-3">所有账目都核对完了</p>
            <RouterLink
              to="/ledger"
              class="mt-1 rounded-full bg-primary-500 px-4 py-1.5 text-caption font-medium text-white transition-colors hover:bg-primary-600"
            >
              查看全部台账
            </RouterLink>
          </div>
          <!-- D36：待核对行用间距分组，不再依赖分隔线 -->
          <div v-else class="mt-1 space-y-1">
            <p class="mb-1 text-caption text-ink-3">
              共 {{ reviewCount }} 条待核对账目，可逐条核对或标记已核对
            </p>
            <LedgerEntryRow
              v-for="entry in reviewEntries"
              :key="entry.id"
              :entry="entry"
              review-mode
              @view="openViewer"
              @edit="openReviewEntry"
              @review="markReviewed"
            />
          </div>
        </Card>
      </div>
    </div>

    <!-- D30：待核对栏/编辑入口共用同一份手动记账与编辑弹窗 -->
    <EntryEditDialog
      v-if="entryEditorOpen"
      :entry="editingEntry"
      :categories="ledgerCategories"
      @close="closeEntryEditor"
      @saved="onEntryEditorSaved"
    />

    <!-- D14：发票预览/下载原件查看器（打开时才加载 preview blob） -->
    <InvoiceViewer v-if="viewerEntry" :entry="viewerEntry" @close="viewerEntry = null" />
  </div>
</template>
