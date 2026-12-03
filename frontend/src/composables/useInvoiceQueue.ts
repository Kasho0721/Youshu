import { computed, reactive, ref } from 'vue'

import { ApiError, getErrorMessage } from '../api/http'
import { loadPreviewUrl, parseMoneyText, uploadInvoice } from '../api/invoice'
import type {
  AiStatus,
  Direction,
  DuplicateInfo,
  FieldState,
  InvoiceForm,
  LedgerEntry,
  QrField,
  RecognizedInvoice,
  RiskTip,
  UploadInvoiceResult,
} from '../api/invoice'
import { MAX_SPLIT_PAGES } from '../utils/pdfPages'

/**
 * D32：二维码优先上传队列。
 *
 * 上传即入账（POST /api/invoices/upload），不再在前端做「识别 → 复核表单 → 确认」。
 * 同一时刻最多 MAX_PARALLEL 个上传请求在飞，按入队顺序处理；上传完成后 AI 状态由
 * InvoiceView 轮询 /api/ledger/ai-status 更新。
 */
export const MAX_FILES_PER_BATCH = 10
export const MAX_PARALLEL = 2
export const MAX_FILE_SIZE = 10 * 1024 * 1024

/**
 * 以下字段级 helper 仍由暂未删除的 InvoiceReviewForm 引用（D32 起上传页不再展示它）。
 * 保留单一实现，避免以后恢复复核流程时两套逻辑分叉。
 */
export const PENDING_FIELD_KEYS = [
  'invoiceNumber',
  'date',
  'sellerName',
  'sellerTaxId',
  'buyerName',
  'buyerTaxId',
  'amount',
  'taxRate',
  'taxAmount',
  'total',
] as const

export const FIELD_LABELS: Record<string, string> = {
  invoiceNumber: '发票号码',
  date: '开票日期',
  sellerName: '销售方',
  sellerTaxId: '销售方税号',
  buyerName: '购买方',
  buyerTaxId: '购买方税号',
  amount: '金额',
  taxRate: '税率',
  taxAmount: '税额',
  total: '价税合计',
}

export type QueueItemStatus = 'queued' | 'uploading' | 'uploaded' | 'duplicate' | 'failed'

/** 队列中每张发票的处理结果；保留复核表单所需的旧字段（D32 上传路径不再使用）。 */
export interface QueueItem {
  id: number
  file: File
  fileName: string
  /** 图片文件可本地预览；PDF/OFD 在上传成功后加载服务端预览图 */
  isImage: boolean
  localPreviewUrl: string
  previewObjectUrl: string
  status: QueueItemStatus
  /** D32：后台 AI 补全状态（由 /api/ledger/ai-status 轮询更新） */
  aiStatus: AiStatus
  /** D32：服务端是否读到了发票二维码 */
  qrFound: boolean
  /** D32：来自二维码、AI 不会覆盖的字段 */
  qrFields: QrField[]
  /** 上传成功后服务端创建的台账条目 */
  entry: LedgerEntry | null
  /** 上传成功后服务端提示（含「可以直接上传下一张」） */
  message: string
  /** 上传失败 / 重复入账的文案（直接展示） */
  error: string
  /** API 失败可重试；格式/大小错误不可重试 */
  retryable: boolean

  // ---- 以下为暂未删除的 InvoiceReviewForm 保留字段，上传路径不再填充 ----
  recognized: RecognizedInvoice | null
  form: InvoiceForm
  fieldStatus: Record<string, FieldState>
  direction: Direction
  warnings: string[]
  riskTips: RiskTip[]
  duplicate: DuplicateInfo | null
  duplicateConfirmRequired: boolean
  saving: boolean
  saveError: string
  savedEntry: LedgerEntry | null
  claimantId: number | null
}

function emptyForm(): InvoiceForm {
  return {
    invoiceNumber: '',
    invoiceType: '',
    date: '',
    sellerName: '',
    sellerTaxId: '',
    buyerName: '',
    buyerTaxId: '',
    amount: '',
    taxRate: '',
    taxAmount: '',
    total: '',
    totalInWords: '',
    category: '',
    expenseDetail: '',
    note: '',
    items: [],
  }
}

function isImageFile(file: File): boolean {
  return file.type.indexOf('image/') === 0 || /\.(jpe?g|png|webp)$/i.test(file.name)
}

function isSupportedFile(file: File): boolean {
  return isImageFile(file) || /\.(pdf|ofd|xml)$/i.test(file.name)
}

function releaseItemUrls(item: QueueItem): void {
  if (item.localPreviewUrl) {
    URL.revokeObjectURL(item.localPreviewUrl)
    item.localPreviewUrl = ''
  }
  if (item.previewObjectUrl) {
    URL.revokeObjectURL(item.previewObjectUrl)
    item.previewObjectUrl = ''
  }
}

// ---------------------------------------------------------------------------
// 字段级纯函数（复核表单与队列行共用，保持单一实现）
// ---------------------------------------------------------------------------

export function amountMismatch(item: QueueItem): boolean {
  const { amount, taxAmount, total } = item.form
  if (!amount.trim() || !taxAmount.trim() || !total.trim()) return false
  const sum = parseMoneyText(amount) + parseMoneyText(taxAmount)
  return Math.abs(sum - parseMoneyText(total)) > 0.01
}

export function effectiveStatus(item: QueueItem, key: string): FieldState {
  if (amountMismatch(item) && (key === 'amount' || key === 'taxAmount' || key === 'total')) {
    const diff = Math.abs(
      parseMoneyText(item.form.amount) +
        parseMoneyText(item.form.taxAmount) -
        parseMoneyText(item.form.total),
    )
    return {
      status: 'check',
      reason: '金额 + 税额 ≠ 价税合计（差额 ' + diff.toFixed(2) + ' 元），请核对后入账',
    }
  }
  return item.fieldStatus[key] ?? { status: 'ok', reason: '' }
}

export function pendingCount(item: QueueItem): number {
  return PENDING_FIELD_KEYS.filter((key) => effectiveStatus(item, key).status === 'check').length
}

export function buildReviewNotes(item: QueueItem): string {
  const parts: string[] = []
  for (const key of PENDING_FIELD_KEYS) {
    const state = effectiveStatus(item, key)
    if (state.status !== 'check') continue
    parts.push((FIELD_LABELS[key] ?? key) + '：' + (state.reason || '请核对'))
  }
  return parts.join('；')
}

export function itemSummary(item: QueueItem): string {
  const names = item.form.items.map((row) => row.name).filter(Boolean)
  if (names.length > 0) return names.join('、')
  return item.form.invoiceType || '发票识别入账'
}

/** 批内重复来源：本批更早的同号发票（保留给暂未删除的复核表单）。 */
export interface BatchDuplicateSource {
  /** 更早那张在队列中的序号（1 开始） */
  index: number
  fileName: string
}

export interface InvoiceQueueCallbacks {
  /** 每张上传成功时触发（页面用它展示服务端 message 并刷新待核对列表） */
  onUploaded?: (result: UploadInvoiceResult) => void
}

export function useInvoiceQueue(callbacks: InvoiceQueueCallbacks = {}) {
  const items = reactive<QueueItem[]>([])
  const batchNotice = ref('')
  let seq = 0
  let running = false
  let disposed = false

  const activeCount = computed(
    () =>
      items.filter(
        (item) => item.status === 'queued' || item.status === 'uploading',
      ).length,
  )

  function addOneFile(file: File): void {
    const id = ++seq
    const image = isImageFile(file)
    let error = ''
    if (file.size > MAX_FILE_SIZE) {
      error = '文件超过 10MB，请压缩后重新上传'
    } else if (!isSupportedFile(file)) {
      error = '仅支持 JPG / PNG / PDF / OFD / XML 格式的发票文件'
    }
    const item: QueueItem = {
      id,
      file,
      fileName: file.name,
      isImage: image,
      localPreviewUrl: image ? URL.createObjectURL(file) : '',
      previewObjectUrl: '',
      status: error ? 'failed' : 'queued',
      aiStatus: 'pending',
      qrFound: false,
      qrFields: [],
      entry: null,
      message: '',
      error,
      retryable: false,

      recognized: null,
      form: emptyForm(),
      fieldStatus: {},
      direction: 'unknown',
      warnings: [],
      riskTips: [],
      duplicate: null,
      duplicateConfirmRequired: false,
      saving: false,
      saveError: '',
      savedEntry: null,
      claimantId: null,
    }
    items.push(item)
  }

  /**
   * 加入一批文件（文件选择器 / 拖拽 / 相机拍照）。
   * 超过 MAX_FILES_PER_BATCH 只取前 10 个，并给出提示；其它文件下一批再加入。
   * 不支持的类型/超大文件在入队时立刻变成错误行，不会发起网络请求。
   */
  function addFiles(files: FileList | File[] | null | undefined): number {
    if (!files) return 0
    const list = Array.from(files)
    if (list.length === 0) return 0
    batchNotice.value = ''
    if (list.length > MAX_FILES_PER_BATCH) {
      batchNotice.value = '一次最多 10 张，其余请下一批上传'
    }
    const accepted = list.slice(0, MAX_FILES_PER_BATCH)
    for (const file of accepted) addOneFile(file)
    if (accepted.length > 0) void drainQueue()
    return accepted.length
  }

  /** 拆分 PDF 得到的整页照片：最多 MAX_SPLIT_PAGES 页。 */
  function addPages(pages: File[], sourceName: string): number {
    if (pages.length === 0) return 0
    const accepted = pages.slice(0, MAX_SPLIT_PAGES)
    batchNotice.value =
      pages.length > accepted.length
        ? '「' + sourceName + '」超过 ' + MAX_SPLIT_PAGES + ' 页，只拆了前 ' + MAX_SPLIT_PAGES + ' 页'
        : ''
    for (const file of accepted) addOneFile(file)
    void drainQueue()
    return accepted.length
  }

  function removeItem(id: number): void {
    const index = items.findIndex((item) => item.id === id)
    if (index < 0) return
    releaseItemUrls(items[index])
    items.splice(index, 1)
  }

  function retryItem(id: number): void {
    const item = items.find((candidate) => candidate.id === id)
    if (!item || item.status !== 'failed' || !item.retryable) return
    item.status = 'queued'
    item.error = ''
    item.message = ''
    item.aiStatus = 'pending'
    item.qrFound = false
    item.qrFields = []
    item.entry = null
    void drainQueue()
  }

  /** PDF/OFD 没有本地缩略图，上传成功后再按 file_id 拉服务端预览（失败不影响上传）。 */
  function loadUploadedPreview(item: QueueItem): void {
    const fileId = item.entry?.fileId
    if (item.isImage || !fileId) return
    void loadPreviewUrl(fileId)
      .then((url) => {
        if (disposed || !items.includes(item)) {
          URL.revokeObjectURL(url)
          return
        }
        if (item.previewObjectUrl) URL.revokeObjectURL(item.previewObjectUrl)
        item.previewObjectUrl = url
      })
      .catch(() => {
        // 预览图加载失败不影响「上传即入账」的结果
      })
  }

  async function uploadItem(item: QueueItem): Promise<void> {
    item.status = 'uploading'
    item.error = ''
    try {
      const result = await uploadInvoice(item.file)
      if (disposed || !items.includes(item)) return // 页面已卸载 / 行被移除
      item.entry = result.entry
      item.aiStatus = result.entry.aiStatus
      item.qrFound = result.qrFound
      item.qrFields = result.qrFields
      item.message = result.message
      item.status = 'uploaded'
      callbacks.onUploaded?.(result)
      loadUploadedPreview(item)
    } catch (error) {
      if (disposed || !items.includes(item)) return
      if (error instanceof ApiError && error.status === 409) {
        item.status = 'duplicate'
        item.error = getErrorMessage(error, '这张发票已入账，请勿重复上传')
        item.retryable = false
        return
      }
      item.status = 'failed'
      item.retryable = true
      item.error = getErrorMessage(error, '上传失败，请稍后重试')
    }
  }

  /** 队列：最多 MAX_PARALLEL 个上传请求同时在飞，按入队顺序取行。 */
  async function drainQueue(): Promise<void> {
    if (running) return
    running = true
    try {
      const worker = async (): Promise<void> => {
        while (!disposed) {
          const next = items.find((item) => item.status === 'queued')
          if (!next) return
          await uploadItem(next)
        }
      }
      await Promise.all(Array.from({ length: MAX_PARALLEL }, () => worker()))
    } finally {
      running = false
    }
  }

  /** 轮询 /api/ledger/ai-status 后同步队列行上的 AI 状态。 */
  function setAiStatus(id: number, status: AiStatus): void {
    for (const item of items) {
      if (item.entry?.id !== id) continue
      item.aiStatus = status
      item.entry.aiStatus = status
    }
  }

  function dispose(): void {
    disposed = true
    for (const item of items) releaseItemUrls(item)
  }

  return {
    items,
    batchNotice,
    activeCount,
    addFiles,
    addPages,
    removeItem,
    retryItem,
    setAiStatus,
    dispose,
    MAX_PARALLEL,
    MAX_FILES_PER_BATCH,
  }
}

export type InvoiceQueue = ReturnType<typeof useInvoiceQueue>