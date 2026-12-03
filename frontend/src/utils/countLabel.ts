/**
 * D25/D28：统计行的数量文案（纯函数，便于脚本核对）。
 *
 * 一行全部是发票时称「张」，否则称「笔」：invoice_count == count 且 > 0 → "N 张"。
 */
export function countLabel(count: number, invoiceCount: number): string {
  const total = Number.isFinite(count) ? Math.round(count) : 0
  const invoices = Number.isFinite(invoiceCount) ? Math.round(invoiceCount) : 0
  const unit = invoices > 0 && invoices === total ? '张' : '笔'
  return total + ' ' + unit
}
