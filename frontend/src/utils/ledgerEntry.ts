import type { LedgerEntry, LedgerEntryPayload } from '../api/invoice'

function finiteOrZero(value: number): number {
  return Number.isFinite(value) ? value : 0
}

/**
 * D30：「标记已核对」/快速核对时 PUT /api/ledger/{id} 需要完整请求体。
 * 把账目原样转成 payload（保留金额/税额/分类/对方/报销人/发票号码/文件），只把
 * needs_review 置 false 并清空 review_notes；后端 PUT 会逐字段写回，所以其它字段不能丢。
 */
export function reviewedEntryPayload(entry: LedgerEntry): LedgerEntryPayload {
  return {
    direction: entry.direction,
    date: entry.date,
    counterparty_name: entry.counterpartyName,
    counterparty_tax_id: entry.counterpartyTaxId,
    item_summary: entry.itemSummary,
    amount: finiteOrZero(entry.amount),
    tax_rate: finiteOrZero(entry.taxRate),
    tax_amount: finiteOrZero(entry.taxAmount),
    total: finiteOrZero(entry.total),
    category: entry.category,
    invoice_number: entry.invoiceNumber,
    file_id: entry.fileId || null,
    note: entry.note,
    source: entry.source,
    needs_review: false,
    review_notes: '',
    claimant_id: entry.claimantId,
  }
}
