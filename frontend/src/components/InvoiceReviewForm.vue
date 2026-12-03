<script setup lang="ts">
import { Check, CircleAlert, FileText, LoaderCircle, ShieldAlert, X } from 'lucide-vue-next'
import { computed, defineAsyncComponent, ref, watch } from 'vue'

import {
  EXPENSE_CATEGORY_GROUPS,
  FALLBACK_INCOME_CATEGORY_GROUPS,
  findReimbursementNode,
  parseMoneyText,
  parseTaxRate,
} from '../api/invoice'
import type { CategoryGroup, ReimbursementNode } from '../api/invoice'
import {
  buildReviewNotes,
  effectiveStatus,
  itemSummary,
  pendingCount,
} from '../composables/useInvoiceQueue'
import type { BatchDuplicateSource, QueueItem } from '../composables/useInvoiceQueue'
import { useCategorySuggestion } from '../composables/useCategorySuggestion'
import { invoiceNumberBadge } from '../utils/invoiceNumber'
import CategorySelect from './CategorySelect.vue'
import ClaimantSelect from './ClaimantSelect.vue'
import FieldRow from './FieldRow.vue'

// D31：报销明细选择器按需加载（仅企业启用且支出复核时出现）
const ReimbursementDetailPicker = defineAsyncComponent(
  () => import('./ReimbursementDetailPicker.vue'),
)

/**
 * 单张发票复核表单（D12）：从 InvoiceView 抽出，仍保持「唯一编辑入口」。
 * 识别结果字段都在 item.form 上直接编辑；确认入账由父组件调用队列的串行保存。
 */
const props = defineProps<{
  item: QueueItem
  /** FIX-1：本批更早的同号发票；有值时展示批内重复警告并走「仍然入账」两步确认 */
  batchDuplicate?: BatchDuplicateSource | null
  /** D27：本企业行业的收入分类分组（未传时用兜底三类） */
  incomeGroups?: readonly CategoryGroup[]
  /** D27：分类接口是否已返回；未返回时不要按企业列表重置识别默认分类 */
  categoriesReady?: boolean
  /** D31：企业是否启用报销明细 + 类目树（关闭时不渲染选择器） */
  reimbursementEnabled?: boolean
  reimbursementTree?: ReimbursementNode[]
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'save', override: boolean): void
  (event: 'open-policy', docId: string): void
}>()

// D27：收入分类按企业行业（由父组件从 /api/ledger/categories 传入），支出仍用 ALGO-4 列表；
// 方向切换后如果当前分类不属于新列表，自动重置为第一项（识别默认值即企业列表第一项）。
const categoryGroups = computed(() => {
  if (props.item.direction !== 'income') return EXPENSE_CATEGORY_GROUPS
  return props.incomeGroups && props.incomeGroups.length > 0
    ? props.incomeGroups
    : FALLBACK_INCOME_CATEGORY_GROUPS
})
const categoryOptions = computed(() =>
  categoryGroups.value.flatMap((group) => group.categories),
)
watch(
  [
    () => props.item.direction,
    () => props.item.form.category,
    () => props.categoriesReady,
  ],
  () => {
    // 分类接口还没返回时保留后端识别默认值，避免被兜底列表误改
    if (props.item.direction === 'income' && props.categoriesReady === false) return
    const options = categoryOptions.value
    if (options.length > 0 && !options.includes(props.item.form.category)) {
      props.item.form.category = options[0]
    }
  },
  { immediate: true },
)
// D31：报销明细只对支出展示；选中有效末级时隐藏普通分类下拉，科目由后端按明细映射
const effectiveReimbursementTree = computed(() =>
  props.reimbursementTree && props.reimbursementTree.length > 0
    ? props.reimbursementTree
    : [],
)
const reimbursementPickerVisible = computed(
  () =>
    props.reimbursementEnabled === true &&
    effectiveReimbursementTree.value.length > 0 &&
    props.item.direction === 'expense',
)
const selectedExpenseDetail = computed(() =>
  findReimbursementNode(effectiveReimbursementTree.value, props.item.form.expenseDetail),
)
const hideCategorySelect = computed(
  () => reimbursementPickerVisible.value && selectedExpenseDetail.value !== null,
)

const previewOpen = ref(false)

const previewSrc = computed(() => props.item.previewObjectUrl || props.item.localPreviewUrl)
const pending = computed(() => pendingCount(props.item))
const reviewNotes = computed(() => buildReviewNotes(props.item))
const summaryText = computed(() => itemSummary(props.item))

const { suggestion: categorySuggestion, loading: suggestionLoading } = useCategorySuggestion(() => ({
  direction: props.item.direction === 'income' ? 'income' : 'expense',
  itemSummary: summaryText.value,
  counterpartyName:
    props.item.direction === 'income' ? props.item.form.buyerName : props.item.form.sellerName,
  amount: parseMoneyText(props.item.form.total || props.item.form.amount),
  taxRate: parseTaxRate(props.item.form.taxRate),
  items: props.item.form.items.map((item) => item.name).filter(Boolean),
}))

function autoFocusStatus(key: string): 'ok' | 'check' {
  return effectiveStatus(props.item, key).status
}

function reasonFor(key: string): string {
  return effectiveStatus(props.item, key).reason
}

function setDirection(value: 'income' | 'expense'): void {
  props.item.direction = value
  // 收入不带报销明细；切回收入时清空，避免保存隐藏字段
  if (value === 'income') props.item.form.expenseDetail = ''
}

function setClaimant(value: number | null): void {
  props.item.claimantId = value
}

/** D25/D28：四个往来方字段（名称↔税号双向匹配会给出 suggestion） */
type PartyFieldKey = 'sellerName' | 'sellerTaxId' | 'buyerName' | 'buyerTaxId'

const PARTY_FIELDS: { key: PartyFieldKey; label: string; maxlength: number }[] = [
  { key: 'sellerName', label: '销售方', maxlength: 120 },
  { key: 'buyerName', label: '购买方', maxlength: 120 },
  { key: 'sellerTaxId', label: '销售方税号', maxlength: 64 },
  { key: 'buyerTaxId', label: '购买方税号', maxlength: 64 },
]

function suggestionFor(key: PartyFieldKey): string {
  return props.item.fieldStatus[key]?.suggestion?.trim() ?? ''
}

/** 采用建议：写入表单并把该字段标记为已核对（不再计入「需核对」）。 */
function adoptSuggestion(key: PartyFieldKey): void {
  const suggestion = suggestionFor(key)
  if (!suggestion) return
  props.item.form[key] = suggestion
  props.item.fieldStatus[key] = { status: 'ok', reason: '', suggestion: '' }
  props.item.saveError = ''
}

/**
 * D28 §7.5：编辑往来方字段即视为人工核对，清掉该字段的「请核对」状态，
 * 这样只有校验位提示（没有建议）的发票也能通过「全部确认入账」。
 */
function onPartyInput(key: PartyFieldKey, value: string): void {
  props.item.form[key] = value
  const state = props.item.fieldStatus[key]
  if (state && state.status === 'check') {
    props.item.fieldStatus[key] = { status: 'ok', reason: '' }
  }
  props.item.saveError = ''
}

/** D25/D28：发票号码实时位数徽标（与后端 invoice_number_reason 同一套规则）。 */
const invoiceNumberBadgeInfo = computed(() =>
  invoiceNumberBadge(props.item.form.invoiceNumber, props.item.form.invoiceType),
)

function confirm(): void {
  emit('save', props.item.duplicateConfirmRequired)
}

function formatMoney(value: number): string {
  if (!Number.isFinite(value)) return '—'
  const sign = value < 0 ? '-' : ''
  return (
    sign +
    '¥' +
    Math.abs(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  )
}

function duplicateTotalText(): string {
  if (!props.item.duplicate || !props.item.duplicate.total) return ''
  return '金额 ' + formatMoney(parseMoneyText(props.item.duplicate.total))
}
</script>

<template>
  <section
    class="fixed inset-0 z-[60] flex min-h-0 flex-col bg-bg lg:static lg:z-auto lg:rounded-card lg:border lg:border-line lg:bg-card lg:shadow-card"
    role="dialog"
    aria-modal="true"
    aria-label="核对并确认发票"
  >
    <header
      class="flex items-start justify-between gap-3 border-b border-line bg-card px-4 py-3 lg:border-0 lg:bg-transparent lg:px-4 lg:pt-4"
    >
      <div class="min-w-0">
        <p class="text-body font-medium text-ink">已完成识别，请核对票据信息</p>
        <p class="mt-0.5 truncate text-caption text-ink-3">
          {{ item.fileName }}
          <template v-if="item.form.invoiceType"> · {{ item.form.invoiceType }}</template>
        </p>
      </div>
      <button
        type="button"
        class="flex h-9 w-9 shrink-0 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-bg hover:text-ink"
        aria-label="关闭核对表单"
        @click="emit('close')"
      >
        <X :size="18" />
      </button>
    </header>

    <div class="min-h-0 flex-1 overflow-y-auto px-4 py-3 lg:flex-none lg:overflow-visible lg:px-4 lg:py-0">
      <div class="flex flex-col gap-3">
        <button
          type="button"
          class="relative block w-full overflow-hidden rounded-card border border-line bg-bg"
          aria-label="查看发票大图"
          @click="previewSrc && (previewOpen = true)"
        >
          <img
            v-if="previewSrc"
            :src="previewSrc"
            alt="发票预览"
            class="max-h-64 w-full object-contain"
          />
          <span
            v-else
            class="flex flex-col items-center justify-center gap-2 py-10 text-ink-3"
          >
            <FileText :size="32" />
            <span class="max-w-full truncate text-secondary">{{ item.fileName }}</span>
          </span>
          <span
            v-if="previewSrc"
            class="absolute right-2 top-2 rounded-full bg-black/50 px-2 py-0.5 text-caption text-white"
          >
            点击放大
          </span>
        </button>

        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-secondary text-ink-2">收支方向</span>
          <div class="flex rounded-full bg-bg p-0.5" role="group" aria-label="收支方向">
            <button
              type="button"
              class="rounded-full px-3 py-1 text-caption transition-colors"
              :class="
                item.direction === 'income'
                  ? 'bg-income-50 font-medium text-income'
                  : 'text-ink-3 hover:text-ink-2'
              "
              :aria-pressed="item.direction === 'income'"
              @click="setDirection('income')"
            >
              收入
            </button>
            <button
              type="button"
              class="rounded-full px-3 py-1 text-caption transition-colors"
              :class="
                item.direction === 'expense'
                  ? 'bg-expense-50 font-medium text-expense'
                  : 'text-ink-3 hover:text-ink-2'
              "
              :aria-pressed="item.direction === 'expense'"
              @click="setDirection('expense')"
            >
              支出
            </button>
          </div>
        </div>
        <p v-if="item.direction === 'unknown'" class="text-caption leading-5 text-warn">
          发票购买方/销售方都不是本企业：请在「企业设置」补充统一社会信用代码，或手动选择收支方向。
        </p>

        <div
          v-if="pending > 0"
          class="flex items-center gap-1.5 rounded-full bg-warn-50 px-2.5 py-1 text-caption text-warn"
        >
          <span class="h-1.5 w-1.5 shrink-0 rounded-full bg-warn-500" aria-hidden="true" />
          有 {{ pending }} 项信息待核对，确认无误后即可入账
        </div>
        <div
          v-else
          class="flex items-center gap-1.5 rounded-full bg-success/10 px-2.5 py-1 text-caption text-success"
        >
          <Check :size="14" aria-hidden="true" />
          全部字段已核对
        </div>

        <div v-if="item.warnings.length > 0" class="rounded-btn bg-warn-50 p-3">
          <p class="flex items-center gap-1.5 text-secondary font-medium text-warn">
            <CircleAlert :size="16" aria-hidden="true" />
            温馨提示
          </p>
          <ul class="mt-1 list-disc pl-5 text-caption leading-5 text-ink-2">
            <li v-for="warning in item.warnings" :key="warning">{{ warning }}</li>
          </ul>
        </div>

        <div
          v-if="batchDuplicate || item.duplicate || item.duplicateConfirmRequired"
          class="rounded-btn border border-warn-200 bg-warn-50 p-3"
        >
          <p class="flex items-center gap-1.5 text-secondary font-medium text-warn">
            <CircleAlert :size="16" aria-hidden="true" />
            这张发票可能已入账
          </p>
          <p v-if="item.duplicate" class="mt-1 text-caption leading-5 text-ink-2">
            {{ item.duplicate.message }}
            <template v-if="item.duplicate.date">（日期 {{ item.duplicate.date }}）</template>
            <template v-if="duplicateTotalText()">（{{ duplicateTotalText() }}）</template>
          </p>
          <p v-else-if="batchDuplicate" class="mt-1 text-caption leading-5 text-ink-2">
            与本批第 {{ batchDuplicate.index }} 张（{{ batchDuplicate.fileName }}）发票号码相同，可能是同一张发票。
          </p>
          <p class="mt-1 text-caption text-ink-3">
            {{
              item.duplicateConfirmRequired
                ? '如确认不是重复报销，可点底部「仍然入账」。'
                : '如确认不是重复报销，可继续确认入账。'
            }}
          </p>
        </div>

        <div v-if="pending > 0" class="rounded-btn bg-warn-50 p-3 text-caption leading-5 text-warn">
          <p class="flex items-center gap-1.5 font-medium">
            <CircleAlert :size="14" aria-hidden="true" />
            待核对说明
          </p>
          <p class="mt-1">{{ reviewNotes }}</p>
        </div>

        <div v-if="item.riskTips.length > 0" class="rounded-btn border border-warn-200 bg-warn-50 p-3">
          <p class="flex items-center gap-1.5 text-secondary font-medium text-warn">
            <ShieldAlert :size="16" aria-hidden="true" />
            风险提示
          </p>
          <div
            v-for="(tip, index) in item.riskTips"
            :key="index"
            class="mt-2 text-caption leading-5 text-ink-2"
          >
            <p>{{ tip.content }}</p>
            <button
              v-if="tip.docId"
              type="button"
              class="mt-1 inline-flex items-center gap-1 text-caption text-primary transition-colors dark:text-primary-300 hover:text-primary-600 dark:hover:text-primary-300"
              @click="emit('open-policy', tip.docId)"
            >
              政策依据：{{ tip.policyTitle || '查看政策原文' }} &gt;
            </button>
            <p v-else-if="tip.policyTitle" class="mt-1 text-caption text-primary">
              政策依据：{{ tip.policyTitle }}
            </p>
          </div>
        </div>

        <div class="rounded-card border border-line bg-bg p-3 md:p-4">
          <div class="flex items-center justify-between gap-2">
            <h3 class="text-card-title text-ink">识别结果</h3>
            <span class="text-caption text-ink-3">点击字段可修改</span>
          </div>
          <div class="mt-3 grid gap-3 md:grid-cols-2">
            <FieldRow
              v-model="item.form.date"
              label="开票日期"
              type="date"
              :status="autoFocusStatus('date')"
              :reason="reasonFor('date')"
            />
            <div class="flex min-w-0 flex-col gap-1" data-invoice-number-field>
              <FieldRow
                v-model="item.form.invoiceNumber"
                label="发票号码"
                :maxlength="40"
                :status="autoFocusStatus('invoiceNumber')"
                :reason="reasonFor('invoiceNumber')"
              />
              <!-- D25/D28：实时位数提示（与后端同一套 ASCII 数字规则；纯文本，不遮罩） -->
              <p
                v-if="invoiceNumberBadgeInfo"
                data-invoice-number-badge
                class="text-caption leading-5 tabular-nums"
                :class="invoiceNumberBadgeInfo.tone === 'warn' ? 'text-warn' : 'text-ink-3'"
                aria-live="polite"
              >
                {{ invoiceNumberBadgeInfo.text }}
              </p>
            </div>
            <div
              v-for="party in PARTY_FIELDS"
              :key="party.key"
              class="flex min-w-0 flex-col gap-1"
              :data-party-field="party.key"
            >
              <FieldRow
                :model-value="item.form[party.key]"
                :label="party.label"
                :maxlength="party.maxlength"
                :status="autoFocusStatus(party.key)"
                :reason="reasonFor(party.key)"
                @update:model-value="(value) => onPartyInput(party.key, value)"
              />
              <!-- D25/D28：名称↔税号匹配建议；采用后写入字段并标记已核对 -->
              <div
                v-if="suggestionFor(party.key)"
                :data-suggestion-for="party.key"
                class="flex flex-wrap items-center gap-x-2 gap-y-1 text-caption leading-5"
              >
                <span class="min-w-0 break-all text-ink-2">
                  建议：<span class="text-primary">{{ suggestionFor(party.key) }}</span>
                </span>
                <button
                  type="button"
                  class="rounded-full bg-primary-50 px-2 py-0.5 font-medium text-primary transition-colors hover:bg-primary/15"
                  :aria-label="'采用建议 ' + suggestionFor(party.key)"
                  @click="adoptSuggestion(party.key)"
                >
                  采用
                </button>
              </div>
            </div>
            <FieldRow
              v-model="item.form.amount"
              label="金额（不含税）"
              inputmode="decimal"
              :status="autoFocusStatus('amount')"
              :reason="reasonFor('amount')"
            />
            <FieldRow
              v-model="item.form.taxRate"
              label="税率"
              inputmode="decimal"
              placeholder="如 1%"
              :status="autoFocusStatus('taxRate')"
              :reason="reasonFor('taxRate')"
            />
            <FieldRow
              v-model="item.form.taxAmount"
              label="税额"
              inputmode="decimal"
              :status="autoFocusStatus('taxAmount')"
              :reason="reasonFor('taxAmount')"
            />
            <FieldRow
              v-model="item.form.total"
              label="价税合计"
              inputmode="decimal"
              :status="autoFocusStatus('total')"
              :reason="reasonFor('total')"
            />
            <CategorySelect
              v-if="!hideCategorySelect"
              v-model="item.form.category"
              class="md:col-span-2"
              label="建议分类"
              hint="按准则科目分组"
              :groups="categoryGroups"
              :suggestion="categorySuggestion"
              :loading="suggestionLoading"
            />
            <div
              v-if="reimbursementPickerVisible"
              class="flex min-w-0 flex-col gap-1 md:col-span-2"
            >
              <span class="text-secondary text-ink-2">报销明细（可选）</span>
              <ReimbursementDetailPicker
                v-model="item.form.expenseDetail"
                :tree="effectiveReimbursementTree"
              />
            </div>
            <div v-if="item.direction !== 'income'" class="min-w-0 md:col-span-2">
              <ClaimantSelect
                :model-value="item.claimantId"
                :select-id="'review-claimant-' + item.id"
                @update:model-value="setClaimant"
              />
            </div>
            <div class="flex min-w-0 flex-col gap-1 md:col-span-2">
              <span class="text-secondary text-ink-2">摘要</span>
              <p class="truncate text-body text-ink">{{ summaryText }}</p>
            </div>
          </div>
          <p v-if="item.form.totalInWords" class="mt-2 text-caption leading-5 text-ink-3">
            价税合计大写：{{ item.form.totalInWords }}
          </p>
        </div>

        <p
          v-if="item.saveError"
          class="flex items-start gap-1.5 rounded-btn bg-warn-50 px-3 py-2 text-secondary text-warn"
          role="alert"
        >
          <CircleAlert :size="16" class="mt-0.5 shrink-0" />
          <span>{{ item.saveError }}</span>
        </p>
      </div>
    </div>

    <footer
      class="flex gap-3 border-t border-line bg-card px-4 py-3 pb-[calc(12px+env(safe-area-inset-bottom))] lg:border-0 lg:bg-transparent lg:px-4 lg:py-4 lg:pb-4"
    >
      <button
        type="button"
        class="flex h-12 flex-1 items-center justify-center gap-2 rounded-btn border border-line bg-card text-body text-ink-2 transition-colors hover:bg-bg"
        @click="emit('close')"
      >
        关闭
      </button>
      <button
        type="button"
        class="flex h-12 flex-1 items-center justify-center gap-2 rounded-btn bg-primary-500 text-body font-medium text-white transition-colors hover:bg-primary-600 disabled:cursor-not-allowed disabled:opacity-60"
        :disabled="item.saving"
        @click="confirm()"
      >
        <LoaderCircle v-if="item.saving" :size="18" class="animate-spin" aria-hidden="true" />
        {{ item.duplicateConfirmRequired ? '仍然入账' : '确认入账' }}
      </button>
    </footer>
  </section>

  <Teleport to="body">
    <div
      v-if="previewOpen && previewSrc"
      class="fixed inset-0 z-[70] flex items-center justify-center bg-black/70 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="发票大图预览"
      @click.self="previewOpen = false"
    >
      <button
        type="button"
        class="absolute right-4 top-4 flex h-10 w-10 items-center justify-center rounded-full bg-white/90 text-ink-2"
        aria-label="关闭预览"
        @click="previewOpen = false"
      >
        <X :size="20" />
      </button>
      <img :src="previewSrc" alt="发票大图" class="max-h-full max-w-full rounded-card object-contain" />
    </div>
  </Teleport>
</template>
