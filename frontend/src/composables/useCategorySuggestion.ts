import { onBeforeUnmount, ref, watch } from 'vue'

import { suggestLedgerCategory } from '../api/invoice'
import type { CategorySuggestion, EntryDirection } from '../api/invoice'

/**
 * ALGO-4：科目建议的防抖/取消/静默降级。
 * - 最后一次输入变化后 700ms 请求；方向 +（摘要 ≥4 字或对方单位非空）才请求；
 * - AbortController 取消旧请求，序号忽略迟到响应；
 * - 超时/429/非法输出由 API 层返回 null，这里只隐藏建议，不影响录入。
 */
export interface CategorySuggestionInput {
  direction: EntryDirection
  itemSummary: string
  counterpartyName: string
  amount?: number
  taxRate?: number
  items?: string[]
}

const DEBOUNCE_MS = 700

export function useCategorySuggestion(
  source: () => CategorySuggestionInput,
  options: { enabled?: () => boolean } = {},
) {
  const suggestion = ref<CategorySuggestion | null>(null)
  const loading = ref(false)
  let timer: ReturnType<typeof setTimeout> | null = null
  let controller: AbortController | null = null
  let token = 0

  function enabled(): boolean {
    return options.enabled ? options.enabled() : true
  }

  function abortRequest(): void {
    if (controller) {
      controller.abort()
      controller = null
    }
  }

  function clear(): void {
    token += 1
    if (timer) {
      clearTimeout(timer)
      timer = null
    }
    abortRequest()
    suggestion.value = null
    loading.value = false
  }

  async function request(): Promise<void> {
    if (!enabled()) return
    const input = source()
    const summary = input.itemSummary.trim()
    const counterparty = input.counterpartyName.trim()
    if (!(summary.length >= 4 || counterparty)) {
      clear()
      return
    }
    const current = ++token
    abortRequest()
    controller = new AbortController()
    loading.value = true
    const result = await suggestLedgerCategory(
      {
        direction: input.direction,
        item_summary: summary,
        counterparty_name: counterparty || undefined,
        amount: Number.isFinite(input.amount) ? input.amount : undefined,
        tax_rate: input.taxRate,
        items: input.items?.map((item) => item.trim()).filter(Boolean).slice(0, 10),
      },
      controller.signal,
    )
    if (current !== token) return
    loading.value = false
    suggestion.value = result
  }

  function schedule(): void {
    if (!enabled()) {
      clear()
      return
    }
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = null
      void request()
    }, DEBOUNCE_MS)
  }

  watch(source, schedule, { deep: true, immediate: true })

  onBeforeUnmount(clear)

  return { suggestion, loading, clear, schedule, refresh: request }
}
