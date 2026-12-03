# 财税体检 (tax health check): design

> Status: design only. The task brief (D8–9) will be written after D6 (invoices and ledger) lands, because every check reads the ledger.
> Why: the competition track is "小微企业财税健康诊断助手", and "实践契合度" carries 35% of the score. The health check makes the track name the centre of the product.

## What the user gets
One button, "一键体检", produces a report with:
1. **A health score** (0–100) and grade (A/B/C/D), plus a separate data-completeness indicator.
2. **A risk list**, sorted by severity. Each item gives the finding with its number, why it matters, the policy behind it (opens the existing policy drawer), and a "去处理" link to the relevant page.
3. **This period's tax estimate**: VAT, surcharges and income tax, calculated by the existing `tax_calc` functions, never by the model.
4. **An AI reading** (体检解读): 3–5 sentences plus a prioritised to-do list, written by the model **from the findings only**.

## Design principles
- **Every check is deterministic Python.** The model never decides whether something is a risk and never produces a number; it only explains the findings.
- **Every check cites a knowledge-base policy id**, so the report is backed by the same verified sources as the Q&A.
- **No made-up benchmarks.** There is no sourced industry tax-burden table in the knowledge base, so tax burden is shown as a trend over the company's own quarters, not compared with an "industry average". Add a benchmark only if we find an official source.
- **Inform, don't advise avoidance.** Threshold warnings state the facts ("距起征点还有 2.1 万元；超过后本季度全额计税约 3,000 元"). They never suggest splitting or delaying invoices to stay under a threshold.
- **Not enough data → say so.** With less than one month of ledger entries, show "数据不足，先记几笔账再体检" instead of a misleading score.

## Checks (v1)

| # | Check | Data | Rule | Severity | Policy |
|---|---|---|---|---|---|
| 1 | Filing deadline coming up | `filing_deadlines.json`, taxpayer type | Days to this period's deadline ≤ 7 → medium; ≤ 2 → high | med/high | `filing-calendar-2026` |
| 2 | Close to the VAT threshold (small-scale) | Ledger income this quarter (excluding tax) | 27万 ≤ income < 30万 → medium: show distance and the tax due if crossed | med | `vat-small-threshold` |
| 3 | Over the VAT threshold | Same | income ≥ 30万 → info: tax due via `small_vat` | info | `vat-small-threshold`, `vat-small-rate` |
| 4 | Approaching 500万 annual sales | Ledger income, rolling 12 months | ≥ 450万 → medium; > 500万 → high (general taxpayer registration) | med/high | `vat-general-rates` |
| 5 | Small low-profit enterprise limit | Year-to-date profit, annualised | Annualised taxable income ≥ 270万 → medium; > 300万 → high. Note that headcount (≤300) and assets (≤5000万) also count | med/high | `sme-income-tax` |
| 6 | Entertainment over the deduction limit | Year-to-date 业务招待 expense, revenue | Use `entertainment_deduction`; any upward adjustment → medium, with the amount | med | `eit-expense-deduction` |
| 7 | Entertainment input VAT (general taxpayers) | 业务招待/餐饮 entries with a 专票 | Any → low: input VAT not deductible | low | `vat-input-nondeductible` |
| 8 | Expenses without invoices | Manual expense entries | Share of expense amount without an invoice > 30% → medium (may not be deductible) | med | `eit-expense-deduction` |
| 9 | Unresolved recognition warnings | Ledger entries saved with fields marked 请核对 | Any → low, with a count | low | `digital-invoice` |
| 10 | Duplicate invoices | Ledger `invoice_number` | Any duplicate → high | high | `digital-invoice` |
| 11 | Preferential policies in use | Taxpayer type, figures above | Info items listing what applies: 1% rate, 六税两费 halved, 5% income tax, or VAT-exempt this quarter | info | the matching policy |
| 12 | Tax burden swing | Estimated tax ÷ revenue per quarter | Change > 50% quarter on quarter → low: "please check" | low | none (trend only) |
| 13 | Incomplete company profile | Company fields | No tax ID or industry → low: some checks are less accurate | low | none |

**Phase 2 (only if time allows):** shareholder loans not repaid by year end (`owner-withdrawal-tax`; needs a 股东借款 ledger category), social insurance reminders (`social-insurance`; needs payroll data).

## Scoring
- Start at 100. Deduct per finding: high −15, medium −8, low −3; info items deduct nothing. Floor at 0.
- Grades: A ≥ 90, B ≥ 75, C ≥ 60, D < 60.
- Show each deduction next to its finding, so the score is explainable.
- Data completeness (separate from the score): months of ledger data, share of entries from invoices, company profile fields filled.

## AI reading
- Input: the findings as structured JSON (id, severity, numbers already formatted, policy ids), the tax estimate, and the company profile.
- Output: a 3–5 sentence summary plus up to 5 prioritised actions.
- Rules: use only the numbers in the input; cite the policy title when mentioning a rule; no new risks the checks didn't find; if there are no findings above "info", say the company looks healthy and name the next deadline.
- Generated once per run and stored with the report; not regenerated on every page view.

## Where it lives (merged into the D8–9 report page)
Top to bottom on `/report` (mobile stacks in the same order):
1. **Health card**: score ring, grade, last run time, "一键体检" button, data completeness.
2. **Risk list**: severity colours from the design spec (`warn` for high/medium, `ink-2` for low, `primary` for info); each item opens its policy in the drawer and has "去处理".
3. **This period's tax estimate**.
4. **Charts** from mockups 04/05: monthly income and expense, expense categories, tax burden trend.
5. **AI reading** panel (replaces the old "AI 分析").

The home page uses the latest report: the "预估应纳税额" KPI and the "AI 经营建议" cards come from it.

## Data and API
- Depends on: D6 `LedgerEntry` (direction, category, date, amounts, source, invoice number, check status), `Company` (taxpayer type, industry, region, tax ID; add optional headcount and total assets for check 5), `filing_deadlines.json`, `tax_calc`, knowledge-base ids.
- `HealthReport`: id, company_id, created_at, score, grade, findings (JSON), tax_estimate (JSON), summary, data_completeness (JSON).
- `POST /api/health-check/run` → runs all checks, generates the reading, stores and returns the report.
- `GET /api/health-check/latest` and `GET /api/health-check/history` (score trend).

## Testing and demo
- Each check gets unit tests at its boundaries (for example 26.9万 / 27万 / 29.99万 / 30万 for check 2).
- The D12 demo seed data should trigger a realistic mix: close to the threshold, entertainment over the limit, a deadline in 5 days, two invoices still marked 请核对, plus a few healthy items, so the report shows a B with a clear to-do list.
