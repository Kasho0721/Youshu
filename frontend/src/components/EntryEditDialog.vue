<script setup lang="ts">
import { LoaderCircle, X } from 'lucide-vue-next'
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'

import {
  createManualEntry,
  findReimbursementNode,
  loadPreviewUrl,
  parseMoneyText,
  parseTaxRate,
  updateLedgerEntry,
} from '../api/invoice'
import type {
  CategoryGroup,
  LedgerCategoryOptions,
  LedgerEntry,
  LedgerEntryPayload,
  QrField,
} from '../api/invoice'
import { getErrorMessage } from '../api/http'
import CategorySelect from './CategorySelect.vue'
import ClaimantSelect from './ClaimantSelect.vue'

// D31：报销明细选择器只在启用报销明细时渲染，按需加载，避免拖大主包
const ReimbursementDetailPicker = defineAsyncComponent(
  () => import('./ReimbursementDetailPicker.vue'),
)
import { useCategorySuggestion } from '../composables/useCategorySuggestion'

/**
 * D30：从 InvoiceView 抽出的「手动记一笔 / 编辑账目」弹窗，/ledger 与记账页（待核对栏）
 * 共用同一份表单与保存逻辑。
 *
 * - entry === null：手动记一笔（source=manual）；
 * - entry 非空：编辑已有账目。默认保留 entry.needsReview（「仍需核对」勾选框），
 *   今日旧实现硬编码 needs_review:false，会把标记误清掉，D30 修正。
 * - 有 fileId 时在表单上方加载发票预览（打开弹窗时才请求 blob）。
 */
const props = defineProps<{
  /** null = 手动记一笔；否则编辑该账目 */
  entry: LedgerEntry | null
  /** 收支分类（含准则科目分组），由页面统一加载后传入 */
  categories: LedgerCategoryOptions
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'saved'): void
}>()

const isEditing = computed(() => props.entry !== null)

/** D32：后台 AI 还在补全时显示顶部提示（结果会自动写入并进入待核对）。 */
const aiBusy = computed(
  () =>
    props.entry?.aiStatus === 'pending' || props.entry?.aiStatus === 'running',
)

/** 记录打开表单时的二维码字段值，用于判断用户是否改动过。 */
const qrBaseline = reactive({
  invoiceNumber: '',
  date: '',
  amount: '',
  total: '',
})

function qrFieldFrom(field: QrField): boolean {
  return props.entry?.qrFields.includes(field) ?? false
}

function moneyKey(value: string): string {
  return String(parseMoneyText(value))
}

/** 只对真正来自二维码的字段给出提示；金额按数值比较，避免 "100" 与 "100.00" 误报。 */
function qrFieldEdited(field: QrField): boolean {
  if (!qrFieldFrom(field)) return false
  switch (field) {
    case 'invoice_number':
      return entryForm.invoiceNumber.trim() !== qrBaseline.invoiceNumber
    case 'date':
      return entryForm.date !== qrBaseline.date
    case 'amount':
      return moneyKey(entryForm.amount) !== qrBaseline.amount
    case 'total':
      return moneyKey(entryForm.total) !== qrBaseline.total
    default:
      return false
  }
}

const entrySaving = ref(false)
const entryError = ref('')
const entryForm = reactive({
  direction: 'expense' as 'income' | 'expense',
  invoiceNumber: '',
  date: '',
  counterpartyName: '',
  itemSummary: '',
  amount: '',
  taxRate: '',
  taxAmount: '',
  total: '',
  category: '其他',
  /** D31：报销明细末级完整路径（空串 = 未填写） */
  expenseDetail: '',
  note: '',
  claimantId: null as number | null,
  /** D30：编辑时默认继承账目的待核对标记；取消勾选 = 保存后视为已核对 */
  needsReview: false,
})

/** D31：只有企业开启报销明细时才展示选择器 */
const reimbursementEnabled = computed(
  () =>
    props.categories.reimbursement.enabled &&
    props.categories.reimbursement.tree.length > 0,
)
const reimbursementTree = computed(() => props.categories.reimbursement.tree)
const selectedExpenseDetail = computed(() =>
  findReimbursementNode(reimbursementTree.value, entryForm.expenseDetail),
)
const hideCategorySelect = computed(
  () =>
    reimbursementEnabled.value &&
    entryForm.direction === 'expense' &&
    selectedExpenseDetail.value !== null,
)

watch(
  () => entryForm.direction,
  (direction) => {
    // 收入不允许报销明细；切回收入时清空，避免把隐藏状态带到保存 payload
    if (direction === 'income') entryForm.expenseDetail = ''
  },
)

const editPreviewUrl = ref('')
const editPreviewLoading = ref(false)
const editPreviewError = ref('')
let editPreviewToken = 0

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

/**
 * 编辑旧账目时分类可能不在企业当前列表内（旧行业 / 兜底分类）：
 * 把原值合入对应准则科目分组，保证下拉显示原值、保存时不静默改值（后端按并集校验）。
 */
const entryCategoryGroups = computed<readonly CategoryGroup[]>(() => {
  const base =
    entryForm.direction === 'income'
      ? props.categories.incomeGroups
      : props.categories.expenseGroups
  const category = (entryForm.category || '').trim()
  if (!category || base.some((group) => group.categories.includes(category))) return base
  const subject = props.entry?.subject || ''
  const businessTag = props.entry?.businessTag || ''
  const subjectIndex = subject
    ? base.findIndex((group) => group.subject === subject)
    : -1
  if (subjectIndex >= 0) {
    return base.map((group, index) =>
      index === subjectIndex
        ? { ...group, categories: [...group.categories, category] }
        : group,
    )
  }
  return [
    ...base,
    {
      subject: subject || '历史分类',
      businessTag,
      description: '该分类不在企业当前分类列表中（旧数据），可保留或改选',
      categories: [category],
    },
  ]
})

/** 方向切换或打开表单时：当前分类不属于新列表则重置为第一项（不报错）。 */
function ensureEntryCategory(): void {
  const options = entryCategoryGroups.value.flatMap((group) => group.categories)
  if (options.length > 0 && !options.includes(entryForm.category)) {
    entryForm.category = options[0]
  }
}

function resetForm(): void {
  const entry = props.entry
  // 手动记账默认分类：支出「采购成本」（不在当前列表时 ensureEntryCategory 会改选第一项）；
  // 编辑保留原分类（不在当前列表时由分组兜底显示）。
  const defaultCategory = entry?.category || '采购成本'
  Object.assign(entryForm, {
    direction: entry?.direction ?? 'expense',
    invoiceNumber: entry?.invoiceNumber ?? '',
    date: entry?.date || todayText(),
    counterpartyName: entry?.counterpartyName ?? '',
    itemSummary: entry?.itemSummary ?? '',
    amount: Number.isFinite(entry?.amount ?? NaN) && entry?.amount ? entry.amount.toFixed(2) : '',
    taxRate:
      entry && entry.taxRate > 0
        ? String(Math.round(entry.taxRate * 10000) / 100) + '%'
        : '',
    taxAmount:
      Number.isFinite(entry?.taxAmount ?? NaN) && entry?.taxAmount
        ? entry.taxAmount.toFixed(2)
        : '',
    total: Number.isFinite(entry?.total ?? NaN) && entry?.total ? entry.total.toFixed(2) : '',
    category: defaultCategory,
    expenseDetail: entry?.expenseDetail ?? '',
    note: entry?.note ?? '',
    claimantId: entry?.claimantId ?? null,
    needsReview: entry?.needsReview ?? false,
  })
  Object.assign(qrBaseline, {
    invoiceNumber: entryForm.invoiceNumber.trim(),
    date: entryForm.date,
    amount: moneyKey(entryForm.amount),
    total: moneyKey(entryForm.total),
  })
  ensureEntryCategory()
}

const {
  suggestion: entryCategorySuggestion,
  loading: entrySuggestionLoading,
  clear: clearEntrySuggestion,
  schedule: scheduleEntrySuggestion,
} = useCategorySuggestion(() => ({
  direction: entryForm.direction,
  itemSummary: entryForm.itemSummary,
  counterpartyName: entryForm.counterpartyName,
  amount: parseMoneyText(entryForm.total),
  taxRate: parseTaxRate(entryForm.taxRate),
}))

function revokeEditPreview(): void {
  editPreviewToken += 1
  editPreviewLoading.value = false
  editPreviewError.value = ''
  if (editPreviewUrl.value) {
    URL.revokeObjectURL(editPreviewUrl.value)
    editPreviewUrl.value = ''
  }
}

/** D14：编辑弹窗顶部的发票预览，只在弹窗打开时通过鉴权 blob 加载。 */
async function loadEditPreview(entry: LedgerEntry): Promise<void> {
  revokeEditPreview()
  if (!entry.fileId) return
  const token = editPreviewToken
  editPreviewLoading.value = true
  try {
    const url = await loadPreviewUrl(entry.fileId)
    if (token !== editPreviewToken) {
      URL.revokeObjectURL(url)
      return
    }
    editPreviewUrl.value = url
  } catch {
    if (token === editPreviewToken) editPreviewError.value = '发票预览加载失败'
  } finally {
    if (token === editPreviewToken) editPreviewLoading.value = false
  }
}

function close(): void {
  clearEntrySuggestion()
  revokeEditPreview()
  emit('close')
}

function autoCalcTotal(): void {
  const total = parseMoneyText(entryForm.amount) + parseMoneyText(entryForm.taxAmount)
  entryForm.total = total.toFixed(2)
}

async function submitEntry(): Promise<void> {
  if (entrySaving.value) return
  entryError.value = ''
  if (!entryForm.date) {
    entryError.value = '请选择日期'
    return
  }
  if (!entryForm.counterpartyName.trim()) {
    entryError.value = '请填写对方名称'
    return
  }
  const total = parseMoneyText(entryForm.total)
  if (!(total > 0)) {
    entryError.value = '请填写有效的价税合计'
    return
  }
  const original = props.entry
  const payload: LedgerEntryPayload = {
    direction: entryForm.direction,
    date: entryForm.date,
    counterparty_name: entryForm.counterpartyName.trim(),
    counterparty_tax_id: original ? original.counterpartyTaxId : '',
    item_summary: entryForm.itemSummary.trim() || entryForm.category,
    amount: parseMoneyText(entryForm.amount) || total,
    tax_rate: parseTaxRate(entryForm.taxRate),
    tax_amount: parseMoneyText(entryForm.taxAmount),
    total: total,
    category: entryForm.category,
    // 功能关闭时不发送隐藏的旧明细，避免覆盖用户在普通分类下拉里的选择
    expense_detail:
      reimbursementEnabled.value && entryForm.direction === 'expense'
        ? entryForm.expenseDetail
        : '',
    invoice_number: original ? entryForm.invoiceNumber.trim() : '',
    file_id: original ? original.fileId || null : null,
    note: entryForm.note.trim(),
    source: original ? original.source : 'manual',
    // D30：默认保留原标记；手动记账无需核对；取消「仍需核对」才清除标记与原因
    needs_review: original ? entryForm.needsReview : false,
    review_notes: original && entryForm.needsReview ? original.reviewNotes : '',
    claimant_id: entryForm.direction === 'expense' ? entryForm.claimantId : null,
  }
  entrySaving.value = true
  try {
    if (original) {
      await updateLedgerEntry(original.id, payload)
    } else {
      await createManualEntry(payload)
    }
    close()
    emit('saved')
  } catch (error) {
    entryError.value = getErrorMessage(error, '保存失败，请稍后重试')
  } finally {
    entrySaving.value = false
  }
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') close()
}

onMounted(() => {
  resetForm()
  document.addEventListener('keydown', handleKeydown)
  scheduleEntrySuggestion()
  if (props.entry) void loadEditPreview(props.entry)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', handleKeydown)
  clearEntrySuggestion()
  revokeEditPreview()
})
</script>

<template>
  <Teleport to="body">
    <div
      class="fixed inset-0 z-[70] flex items-end justify-center bg-scrim/40 md:items-center md:p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="entry-modal-title"
      @click.self="close"
    >
      <div
        class="max-h-[92vh] w-full max-w-lg overflow-y-auto rounded-t-card bg-pop p-4 shadow-modal md:rounded-card md:p-5"
      >
        <div class="flex items-center justify-between gap-2">
          <h2 id="entry-modal-title" class="text-card-title text-ink">
            {{ isEditing ? '编辑账目' : '手动记一笔' }}
          </h2>
          <button
            type="button"
            class="flex h-9 w-9 items-center justify-center rounded-full text-ink-3 hover:bg-bg hover:text-ink"
            aria-label="关闭"
            @click="close"
          >
            <X :size="18" />
          </button>
        </div>

        <!-- D32：AI 后台补全中的顶部提示 -->
        <div
          v-if="isEditing && aiBusy"
          class="mt-3 flex items-start gap-2 rounded-btn bg-primary-50 px-3 py-2 text-secondary text-primary"
          role="status"
        >
          <LoaderCircle :size="16" class="mt-0.5 shrink-0 animate-spin" aria-hidden="true" />
          <span>AI 正在后台分析这张发票，稍后会自动补全其余字段</span>
        </div>

        <!-- D14：编辑已有发票账目时，在表单上方显示发票预览，方便和字段对照 -->
        <div
          v-if="isEditing && entry && entry.fileId"
          class="mt-3 overflow-hidden rounded-btn border border-line bg-bg"
        >
          <div
            v-if="editPreviewLoading"
            class="flex items-center justify-center gap-2 py-8 text-caption text-ink-3"
          >
            <LoaderCircle :size="16" class="animate-spin" aria-hidden="true" />
            正在加载发票预览…
          </div>
          <img
            v-else-if="editPreviewUrl"
            :src="editPreviewUrl"
            alt="发票预览"
            class="max-h-56 w-full object-contain"
          />
          <p v-else-if="editPreviewError" class="px-3 py-4 text-caption text-warn">
            {{ editPreviewError }}
          </p>
        </div>

        <form class="mt-4 flex flex-col gap-3" @submit.prevent="submitEntry">
          <fieldset class="flex flex-col gap-1.5">
            <legend class="text-secondary text-ink-2">收支方向</legend>
            <div class="mt-1 flex gap-2">
              <label
                class="flex flex-1 cursor-pointer items-center justify-center gap-2 rounded-btn border px-3 py-2 text-secondary transition-colors"
                :class="
                  entryForm.direction === 'expense'
                    ? 'border-expense bg-expense-50 font-medium text-expense'
                    : 'border-line bg-bg text-ink-2'
                "
              >
                <input v-model="entryForm.direction" type="radio" value="expense" class="h-4 w-4 accent-expense" />
                支出
              </label>
              <label
                class="flex flex-1 cursor-pointer items-center justify-center gap-2 rounded-btn border px-3 py-2 text-secondary transition-colors"
                :class="
                  entryForm.direction === 'income'
                    ? 'border-income bg-income-50 font-medium text-income'
                    : 'border-line bg-bg text-ink-2'
                "
              >
                <input v-model="entryForm.direction" type="radio" value="income" class="h-4 w-4 accent-income" />
                收入
              </label>
            </div>
          </fieldset>

          <div class="grid gap-3 md:grid-cols-2">
            <label class="flex flex-col gap-1">
              <span class="text-secondary text-ink-2">日期</span>
              <input
                v-model="entryForm.date"
                type="date"
                class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink focus:border-primary focus:outline-none"
              />
              <span
                v-if="qrFieldFrom('date') && !qrFieldEdited('date')"
                class="text-caption text-ink-3"
              >
                来自发票二维码
              </span>
              <span v-else-if="qrFieldFrom('date')" class="text-caption text-warn">
                已改动二维码字段，请确认
              </span>
            </label>
            <CategorySelect
              v-if="!hideCategorySelect"
              v-model="entryForm.category"
              label="分类"
              :groups="entryCategoryGroups"
              :suggestion="entryCategorySuggestion"
              :loading="entrySuggestionLoading"
            />
          </div>

          <label v-if="isEditing" class="flex flex-col gap-1">
            <span class="text-secondary text-ink-2">发票号码</span>
            <input
              v-model.trim="entryForm.invoiceNumber"
              type="text"
              maxlength="40"
              inputmode="numeric"
              placeholder="如：24312000000012345678"
              class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
            />
            <span
              v-if="qrFieldFrom('invoice_number') && !qrFieldEdited('invoice_number')"
              class="text-caption text-ink-3"
            >
              来自发票二维码
            </span>
            <span v-else-if="qrFieldFrom('invoice_number')" class="text-caption text-warn">
              已改动二维码字段，请确认
            </span>
          </label>

          <!-- D31：支出可选报销明细；选中末级后隐藏普通分类，科目由后端按明细映射 -->
          <div v-if="reimbursementEnabled && entryForm.direction === 'expense'" class="flex flex-col gap-1">
            <span class="text-secondary text-ink-2">报销明细（可选）</span>
            <ReimbursementDetailPicker
              v-model="entryForm.expenseDetail"
              :tree="reimbursementTree"
            />
          </div>

          <ClaimantSelect
            v-if="entryForm.direction === 'expense'"
            v-model="entryForm.claimantId"
            select-id="entry-claimant"
          />

          <label class="flex flex-col gap-1">
            <span class="text-secondary text-ink-2">对方名称</span>
            <input
              v-model="entryForm.counterpartyName"
              type="text"
              maxlength="120"
              placeholder="如：上海某某有限公司"
              class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
            />
          </label>

          <label class="flex flex-col gap-1">
            <span class="text-secondary text-ink-2">摘要</span>
            <input
              v-model="entryForm.itemSummary"
              type="text"
              maxlength="120"
              placeholder="如：办公用品采购"
              class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
            />
          </label>

          <div class="grid grid-cols-2 gap-3">
            <label class="flex flex-col gap-1">
              <span class="text-secondary text-ink-2">金额（不含税）</span>
              <input
                v-model="entryForm.amount"
                inputmode="decimal"
                type="text"
                placeholder="0.00"
                class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
              />
              <span
                v-if="qrFieldFrom('amount') && !qrFieldEdited('amount')"
                class="text-caption text-ink-3"
              >
                来自发票二维码
              </span>
              <span v-else-if="qrFieldFrom('amount')" class="text-caption text-warn">
                已改动二维码字段，请确认
              </span>
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-secondary text-ink-2">税额</span>
              <input
                v-model="entryForm.taxAmount"
                inputmode="decimal"
                type="text"
                placeholder="0.00"
                class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
              />
            </label>
          </div>

          <div class="grid grid-cols-2 gap-3">
            <label class="flex flex-col gap-1">
              <span class="text-secondary text-ink-2">价税合计</span>
              <input
                v-model="entryForm.total"
                inputmode="decimal"
                type="text"
                placeholder="0.00"
                class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
              />
              <span
                v-if="qrFieldFrom('total') && !qrFieldEdited('total')"
                class="text-caption text-ink-3"
              >
                来自发票二维码
              </span>
              <span v-else-if="qrFieldFrom('total')" class="text-caption text-warn">
                已改动二维码字段，请确认
              </span>
            </label>
            <label class="flex flex-col gap-1">
              <span class="text-secondary text-ink-2">税率</span>
              <input
                v-model="entryForm.taxRate"
                inputmode="decimal"
                type="text"
                placeholder="如 1%"
                class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
              />
            </label>
          </div>

          <button
            type="button"
            class="-mt-1 self-start text-caption text-primary dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
            @click="autoCalcTotal"
          >
            自动计算价税合计（金额 + 税额）
          </button>

          <label class="flex flex-col gap-1">
            <span class="text-secondary text-ink-2">备注（选填）</span>
            <input
              v-model="entryForm.note"
              type="text"
              maxlength="200"
              class="h-10 rounded-btn border border-line bg-bg px-3 text-body text-ink placeholder:text-ink-4 focus:border-primary focus:outline-none"
            />
          </label>

          <!-- D30：编辑时默认保留待核对标记；取消勾选并在保存后视为已核对 -->
          <label
            v-if="isEditing"
            class="flex items-center gap-2 rounded-btn border border-line bg-bg px-3 py-2 text-secondary text-ink-2"
          >
            <input v-model="entryForm.needsReview" type="checkbox" class="h-4 w-4 accent-warn" />
            <span>仍需核对</span>
            <span class="text-caption text-ink-3">勾选后保存仍保留「待核对」标记</span>
          </label>

          <p
            v-if="entryError"
            class="rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
            role="alert"
          >
            {{ entryError }}
          </p>

          <div class="mt-1 flex gap-3">
            <button
              type="button"
              class="h-11 flex-1 rounded-btn border border-line bg-card text-body text-ink-2 transition-colors hover:bg-bg"
              @click="close"
            >
              取消
            </button>
            <button
              type="submit"
              :disabled="entrySaving"
              class="h-11 flex-1 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {{ entrySaving ? '保存中…' : '保存' }}
            </button>
          </div>
        </form>
      </div>
    </div>
  </Teleport>
</template>
