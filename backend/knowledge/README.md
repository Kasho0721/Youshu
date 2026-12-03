# Policy knowledge base

The retrieval source for tax Q&A. Each `.md` file is one policy, and each `##` section is one retrieval chunk. `retrieval.py` loads every `*.md` **except this README**.

- **Last checked:** 2026-10-18 (by Claude, against official texts from 财政部, 国家税务总局, provincial tax bureaus and gov.cn)
- **Front matter:** `id` / `title` / `source` / `effective` / `expires` / `tags`. A blank `expires` means the law has no end date, so it never gets filtered out as expired.
- **Updating:** when a policy is extended or replaced, edit the file and update `source` / `expires`. Most current preferential policies end on **2027-12-31**, so check them again before then.

| File | Contents | Expires |
|---|---|---|
| vat-small-threshold.md | Small-scale taxpayer VAT threshold (10万/month, 30万/quarter), giving up the exemption to issue a 专票 | 2027-12-31 |
| vat-small-rate.md | 3% levy rate reduced to 1%, fixed assets 2%, invoicing, the 500万 small-scale standard | 2027-12-31 |
| vat-input-nondeductible.md | Input VAT that can't be deducted (entertainment / catering / collective welfare / loan interest) | none |
| sme-income-tax.md | Small low-profit enterprise income tax (effective 5%) and how qualification is determined | 2027-12-31 |
| six-taxes-two-fees.md | "Six taxes and two fees" halved, how surcharges are calculated | 2027-12-31 |
| individual-business-iit.md | Individual business income tax halved on income up to 200万, rate table | 2027-12-31 |
| filing-calendar-2026.md | 2026 monthly filing deadlines, monthly vs quarterly taxes | 2026-12-31 |
| eit-expense-deduction.md | Deduction limits for business entertainment / staff welfare / advertising | none |
| digital-invoice.md | Digital e-invoice basics, lost invoices, 专票 vs 普票 | none |
| vat-general-rates.md | General taxpayer VAT rates 13%/9%/6%/0, how to calculate, when to register (500万) | none |
| rd-super-deduction.md | R&D expense super deduction (100% / 200%), excluded industries | none (permanent arrangement) |
| iit-wage-withholding.md | Withholding employee wage income tax, rate table, special additional deductions | none |
| invoice-red-letter.md | Fixing a wrong digital invoice (红冲), confirmation form, 72-hour rule | none |
| owner-withdrawal-tax.md | Owner taking money out: dividends 20%, loans treated as dividends, salary | none |
| social-insurance.md | Employer social insurance duties, waivers invalid (2025 interpretation), late fees | none |

Added on 2026-10-18 after the coverage test, which found these 6 topics were commonly asked but missing.

Data file: `data/filing_deadlines.json` holds the filing deadline tables for the D10 filing calendar (`tax_rules.py`). It is updated once a year — see below.

## 每年更新申报日历

申报期限由税务总局在**每年 12 月**发布《关于明确下一年度申报纳税期限的通知》确定（例如 2026 年度为税总办征科函〔2025〕64号）。更新只需要加数据，不改代码：

1. **关注通知**：每年 12 月查看税务总局 / 省税务局公告，拿到下一年度 12 个月的申报期限表。
2. **更新 JSON**：在 `data/filing_deadlines.json` 的 `deadlines` 下新增 `"{year}": {"1": "…", …, "12": "…"}`（12 个月必须齐全，日期要落在对应月份），并同时更新 `source` 与 `checked`。
3. **复制政策文件**：把 `filing-calendar-{prev}.md` 复制为 `filing-calendar-{year}.md`，改成新一年的日期，并更新 front matter 的 `source` / `effective` / `expires`。
4. **验证与发布**：先在 `backend` 运行 `pytest -q`（测试会校验每年 12 个月齐全且日期月份正确），再执行 `deploy/release.sh` 发布。

## Main sources
- 财政部 税务总局公告2026年第10号 (carry-over of preferential policies after the VAT Law took effect): https://www.mof.gov.cn/jrttts/202602/t20260203_3983175.htm
- 国家税务总局公告2026年第4号 (threshold standards and other VAT administration matters): https://fgk.chinatax.gov.cn/zcfgk/c100012/c5247426/content.html
- 增值税法实施条例 (国务院令第826号): https://fgk.chinatax.gov.cn/zcfgk/c100010/c5246349/content.html
- Non-deductible input VAT (天津市税务局 Q&A): https://tianjin.chinatax.gov.cn/11200000000/0300/030005/20260204151322528.shtml
- 财政部 税务总局公告2023年第12号: https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210453/content.html
- 税总办征科函〔2025〕64号 (2026 filing deadlines): https://shanghai.chinatax.gov.cn/zcfw/zcfgk/swzsgl/202512/t478680.html
- 增值税法 full text (财政部): https://m.mof.gov.cn/zcfb/202412/t20241225_3950494.htm
- 财政部 税务总局公告2023年第7号 (R&D super deduction): https://fgk.chinatax.gov.cn/zcfgk/c102416/c5201978/content.html
- 国发〔2023〕13号 (special additional deduction amounts): https://shanghai.chinatax.gov.cn/zcfw/zcfgk/grsds/202309/t468511.html
- Red-letter digital invoices (广东省税务局 guide): https://guangdong.chinatax.gov.cn/gdsw/zssw_nsrwkt_sphg_zbsp/2023-03/07/dba45c0a9d1b4395b98b08236cbb6ede/files/a4e6c11a56b941c8adeef45fddd66bf5.pdf
- 财税〔2003〕158号: https://fgk.chinatax.gov.cn/zcfgk/c102416/c5202842/content.html
- 社会保险法 (2018 revision) text: https://zh.wikisource.org/zh-hans/中华人民共和国社会保险法
- 法释〔2025〕12号 Art. 19 (social insurance waivers invalid): https://www.thepaper.cn/newsDetail_forward_31339390
