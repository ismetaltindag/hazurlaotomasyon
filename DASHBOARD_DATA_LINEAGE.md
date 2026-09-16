# HAZ Expense Agent — Dashboard Data Lineage Audit

Audit date: 2026-09-15  
Repository: `D:\Projeler\HAZ\haz-expense-agent`  
Method: read-only audit. ASTra was called first but timed out; Serena symbol/reference inspection was then used, followed by targeted `rg`, narrow file reads, and targeted existing tests. No production code, database, migration, deployment, commit, or push was performed.

## 1. Executive summary

The core approved financial paths are substantially centralized:

- Approved expense truth is `app.services.report.fetch_rows()`. Dashboard totals, Expenses, supplier spending, ledger purchases, profitability, Management, Sheets, and bookkeeping reuse it.
- Approved product-price eligibility is `app.services.pricing.priced_filters()`. Period averages, latest prices, price alerts, recipe prices, VAT provenance, and unpriced checks reuse it.
- Supplier balance truth is `app.services.ledger.summary()`: `opening + debt-method purchases + manual debt - supplier payments`.
- Approved revenue truth is `app.services.income.fetch_rows()` plus `IncomeSummary`.
- `management_report.build_summary()` is an aggregation/control layer, not a second ledger.
- Bank movements are reconciliation evidence. They never feed expense, income, product, recipe, or supplier-balance amounts.

Top correctness findings:

1. **Critical:** supplier merge moves `ExpenseRecord` and manual debt but not `Payment`, opening-balance fields, or `LineItem.supplier_id`. A normal merge can corrupt the visible supplier balance and split price attribution.
2. **High:** approved expense edits do not propagate date/supplier/amount changes to denormalized `LineItem` facts, so expense and product/recipe periods can diverge.
3. **High:** an approved expense can later have `payment_method` cleared. It remains in expenses but silently leaves debt-forming ledger purchases and is no longer caught by the inbox.
4. **High:** multiple Z reports on one day are allowed and summed; the warning is extraction-time only and Management has no persistent same-day duplicate control.
5. **High:** missing Z days warn on the Income screen but do not qualify/block Management revenue. No revenue is invented, so partial revenue and profitability may be understated.

Verified positive controls:

- Monetary expense/income/product/recipe/ledger/Management paths are approved-only.
- Expense→Z conversion deletes `ExpenseRecord` and all `LineItem` rows, then creates a `DailyIncome` draft. It enters revenue only after approval.
- Supplier payments/manual debts do not alter expense totals.
- Bank import/match/classification does not create accounting records.
- Today/comparison/income/credit/trend/health blocks are currently inside `.legacy-dashboard[hidden]`: they are computed but not visible on Overview.
- Management Summary has revenue and expense KPIs but no explicit profit/loss KPI.

## 2. System data-flow diagram

```mermaid
flowchart LR
  U[Telegram / Panel] --> R[receipts: status + kind]
  R -->|expense extraction| E[expense_records]
  R -->|expense lines| L[line_items]
  R -->|Z extraction| I[daily_incomes]
  E --> RF[report.fetch_rows\napproved expense truth]
  R --> RF
  L --> PF[pricing.priced_filters\napproved price eligibility]
  R --> PF
  PF --> PP[pricing.product_price / comparable_changes]
  PP --> RC[recipe.cost / cost_all]
  RF --> D[/api/gosterge + /api/ozet + /api/tedarikciler]
  RF --> LG[ledger.summary]
  RF --> PR[income.profitability]
  RF --> MR[management_report._build]
  I --> IF[income.fetch_rows / IncomeSummary]
  R --> IF
  IF --> IN[/api/gelirler]
  IF --> PR
  IF --> MR
  S[suppliers opening] --> LG
  P[payments] --> LG
  SD[supplier_debts] --> LG
  LG --> CA[/api/cari]
  LG --> MR
  BS[bank_statements] --> BM[bank_movements]
  BM --> FR[finance_report.monthly]
  BM -->|pending count only| MR
  BM -. evidence link only .-> R
```

## 3. Source-of-truth table

| Domain | Source of truth | Verified consumers | Governing rule |
|---|---|---|---|
| Approved expenses | `report.fetch_rows()` + `report.Report` | Dashboard, Expenses, Suppliers, Ledger, profitability, Management, Sheets, bookkeeping | `ExpenseRecord` joined to `Receipt`; only `Receipt.status == approved`; effective date is `coalesce(document_date, ExpenseRecord.created_at)` |
| Expense periods | `report.period_range()`, `month_range()`, `month_to_date_comparison()` | All report builders | Europe/Istanbul calendar boundaries converted to UTC; half-open `[start,end)` |
| Valid price rows | `pricing.priced_filters()` | Product average/latest/change, recipe VAT/price, health, curation | Approved receipt; linked product; non-null unit price, quantity > 0, amount |
| Product price | `pricing.product_price()` | Products, recipes | Period weighted average; otherwise last approved price; otherwise manual fallback |
| Recipe cost | `recipe.cost()` / `cost_all()` | Recipes, incomplete-recipe controls | Compatible linked product/subrecipe, valid price and known VAT basis; incomplete line blocks displayed total |
| Approved income | `income.fetch_rows()` + `IncomeSummary` | Income, profitability, Management | Approved receipt; date is `DailyIncome.report_date` |
| Supplier balance | `ledger.summary()` | Ledger, Overview balance, Management, Telegram | Opening + approved `credit`/`unpaid` purchases + manual debt − payments after cutoff |
| Duplicate control | `health.duplicate_groups()` | Health, ledger warnings, Management alerts | Same supplier/day/grand total; rejected/cancelled excluded; pending included |
| Management | `management_report.build_summary()` → `_build()` | `/api/management-summary` | Reuses report/income/ledger/pricing/finance services; adds availability rules |
| Bank report | `finance_report.monthly()` | Finance tab only | Account/kind/month/currency scoped bank evidence |
| Bank pending control | `pending_reconciliation_count()` | Management issue/data quality | Raw all-time `BankMovement.decision == pending`; not money |

## 4. Detailed lineage by dashboard/tab

### 4.1 Browser/API map

| UI | Frontend | Endpoint | Builder/service |
|---|---|---|---|
| Overview | `renderDashboard`, `renderLegacyDashboard`, `loadDashboardExtras` | `/api/gosterge`; extras `/api/cari`, `/api/kuyruk`, `/api/ozet?period=this_month` | `api.build_dashboard`, `build_ledger`, `build_inbox`, `build_summary` |
| Expenses/Documents | `loadDocuments`, legacy `render` | `/api/kuyruk`, `/api/ozet?period=...` | `api.build_inbox`, `api.build_summary` |
| Suppliers | `renderSuppliers` | `/api/tedarikciler?period=...` | `api.build_suppliers` |
| Products | `renderProducts` | `/api/urunler?period=...` | `api.build_products` → `pricing.price_list` |
| Recipes | `renderRecipes` | `/api/receteler?period=...` | `api.build_recipes` → `recipe.cost_all` |
| Income | `renderIncomes`, `renderIncomeBlock` | `/api/gelirler?period=...` | `api.build_incomes` |
| Ledger | `renderLedger`, `renderLedgerDetail` | `/api/cari`, `/api/cari/{supplier_id}` | `api.build_ledger/detail` → `ledger.summary/detail` |
| Management | `management-summary.js: load/render*` | `/api/management-summary?month=YYYY-MM` | `management_report.build_summary` (admin only) |
| Finance | `finance.js: load` | `/api/finans/rapor` | `finance_report.monthly` |

### 4.2 Visible Overview

| UI field/card | Full lineage | Rules/formula | Actions and affected screens |
|---|---|---|---|
| **Kontrol Bekleyen** | `#v1-pending` → `loadDashboardExtras()` → `/api/kuyruk` → `api.build_inbox()` → `Receipt`, optional `ExpenseRecord`/`DailyIncome` | All time; pending approval, needs information, duplicate suspected, quality-check failed, processing failed. Received/processing are excluded. | Extraction/edit/approval/rejection. Same records drive Documents review/action buckets. |
| **Bu Ay Onaylı Gider** | `#v1-month` → `renderDashboard()` → `/api/gosterge` → `api.build_dashboard()` → `report.build_range_report/fetch_rows` → `ExpenseRecord.grand_total`, `Receipt.status` | Approved only; current month through today; reconciled grand totals. | Approval, amount/date edits. Feeds Expenses, supplier spend, ledger classification, profitability, Management. |
| **Kayıtlı Tedarikçi Bakiyesi** | `#v1-debt` → `loadDashboardExtras()` → `/api/cari` → `api.build_ledger()` → `ledger.summary()` → Supplier/ExpenseRecord/Payment/SupplierDebt | As-of-now; opening cutoff; only credit/unpaid purchases create debt. Positive balances totalled; credits separate. | Payment method/supplier/approval, opening, manual debt, payments, merges. Expense total unchanged by ledger-only facts. |
| **Önce Bunlara Bak** | `renderActionCenter()` → `build_action_center()` → `build_inbox()`, SupplierMergeSuggestion, RecipeItem, `recipe.cost_all`; extras append opening-missing rows | All time; receipt buckets may overlap; problem KPI deduplicates receipt IDs. Frontend hides recipe action rows. | Receipt decisions/edits, merge decisions, ingredient links/prices, opening balances. |
| **Fiyatı Değişen Ürünler** | Static empty state in `panel.html` | No live Overview value. Management uses `pricing.comparable_changes()`. | None on this card. |
| **Son Belgeler** | `loadDashboardExtras()` → `/api/kuyruk` + `/api/ozet?period=this_month` | Union by receipt ID; all-time inbox plus current-month approved expenses; date/ID sort; top five. Received/processing and approved income do not appear. | Upload/extraction/decision/date edit; row opens `api.build_detail`. |

Computed but not visible because the parent has `hidden`: today expense, prior-period percentage, category/supplier change, income/profit, credit purchases, six-month expense trend, duplicate/problem KPIs, and health warnings.

### 4.3 Expenses

Common path: cards/tables → `panel.js: render()` and chart helpers → `GET /api/ozet?period=...` → `api.build_summary()` → `report.build_report()` → `report.fetch_rows()` → ExpenseRecord + Receipt/Personnel/Category/Supplier.

| Value | Columns/formula/filter | User action → downstream |
|---|---|---|
| Total expense | Reconciled `subtotal`, `vat_total`, `grand_total`; approved only. `Report.total = sum(row.total)`. | Approval/total/date. All expense consumers change. |
| Today/month expense | `period_range('today'/'this_month')`; Istanbul day/month, `[start,end)`. Today is hidden on Overview; month is visible. | Same. |
| Previous comparison | `month_to_date_comparison`; current 1..today vs prior 1..same day, clipped for short prior month. `%=(current-previous)/previous*100`; none when prior is zero. | Amount/date/status changes on either side. |
| Category breakdown | `category_id`, Category label, total; missing is `(atanmadı)`. | Category edit redistributes only; total unchanged; Management variance/distribution changes. |
| Payment-method breakdown | `payment_method`, localized label, total. | Method edit redistributes; total unchanged; debt transition changes ledger. |
| Supplier breakdown | Group by `supplier_id` and canonical Supplier name; unlinked fallback by normalized display name. Top eight plus folded Other. | Canonical reassignment/merge changes ownership. Raw `supplier_name` edit does not change linked canonical group. |
| Count/average/supplier count | Rows; `average=total/count`; number of supplier groups. | Approved row/date/total changes. |
| Monthly chart | `Report.by_month`; effective date is document date else ExpenseRecord.created_at. | Date edit moves expense month but not LineItem month. |
| Record table | ID/effective date/supplier/document/category/reconciled money/payment/uploader; 500-row display cap only. | `/api/fis/{id}` patch; approved edits resync Sheets. |

### 4.4 Suppliers and ledger

Supplier-tab purchases and Management “Dönem alış” are all approved expenses, regardless of payment method. Ledger purchases are only approved `credit`/`unpaid` rows after opening cutoff.

| Value | Lineage/rule | Changes |
|---|---|---|
| Supplier period amount/count/share | `renderSuppliers` → `api.build_suppliers` → `report.fetch_rows`; ExpenseRecord supplier/total + Supplier identity | Approval, total/date, canonical supplier/merge; matches Expenses supplier ownership. |
| Debt purchases | `ledger.summary` → `report.fetch_rows`; `DEBT_METHODS={credit,unpaid}`; before opening date excluded | Method/status/supplier/date/total. |
| Opening | Supplier `opening_balance`, `opening_balance_date`; set by `ledger.set_opening_balance` | None means unknown, zero known; earlier purchases/payments/debts excluded as already included. |
| Manual debt | SupplierDebt amount/incurred_on via add/delete | Adds balance only; never expense. |
| Supplier payment | Payment amount/paid_on via add/delete | Subtracts balance; Management period-paid uses paid_on; never expense. |
| Balance | `SupplierBalance.balance=(opening or 0)+purchases+manual_debt-paid` | Ledger, Overview, Management. |
| Duplicate effect | `_duplicate_counts` → `health.duplicate_groups` | Warning only; never subtracts balance. |
| Missing/stale warnings | `opening is None`; `never_paid`; positive balance with no payment or last payment older than 30 days | Cleared/changed by opening/payment facts. |
| Detail | `ledger.detail` lists same debt purchases/payments after cutoff plus manual debts | Ledger mutation endpoints refresh only ledger/management values. |

### 4.5 Products and price alerts

Path: `renderProducts` → `/api/urunler` → `api.build_products` → `pricing.price_list/product_price` → Product/LineItem/Receipt. Management price alerts use `pricing.comparable_changes`.

| Value | Formula/filter | Effects |
|---|---|---|
| Period average price | `sum(LineItem.amount)/sum(LineItem.quantity)`, rounded 0.01; rows must pass `priced_filters`. | Approval/rejection, line product/amount/quantity/date. Changes recipes using product; expense grand total independent. |
| Last known price | `_last_purchase`: latest eligible approved line by document date then ID; supplier from LineItem.supplier_id. | Line status/date/supplier. |
| Manual fallback | Product manual price/unit/VAT basis/rate, only when no approved document price exists at all. | Product gap + recipe costs; never expense/history counts. |
| Purchase count | Count of LineItem IDs, not distinct receipts. | Multiple lines in one receipt count separately. |
| Total quantity/amount | Sum normalized quantity and line amount among eligible period rows. | Extraction/reprocessing/status. Not reconciled to invoice grand total. |
| Source | `donem` → `donem_disi` → `elle` → `yok` priority. | Clearly labelled in UI. |
| Price alert | Latest two approved documents per `(product,supplier)`, ranked before comparability; current in period; distinct receipts, same kg/lt unit, TRY, same VAT basis/rate, positive prices; top ten absolute % | Management only. Incomparable latest pairs are omitted/counted, never replaced by older data. |

No product/recipe price calculation bypassing `pricing.priced_filters()` was found. `purchases_on_date()` intentionally uses approved-only eligibility for a purchase list, not a price calculation.

### 4.6 Recipes

Path: `renderRecipes` → `/api/receteler` → `api.build_recipes` → `recipe.cost_all/cost` → Recipe/RecipeItem/Product → `pricing.product_price`.

| Value | Formula/filter | Effects |
|---|---|---|
| Ingredient link | RecipeItem product_id or sub_recipe_id; raw_name retained when unresolved | Curation link/update; can unblock all dependent recipes; no expense change. |
| Unit conversion | Expense line ingestion `line_items.store` → `units.parse_quantity`: g→kg, ml/cl→lt, missing unit→adet; unknown→null | Controls price eligibility. Recipe/product unit mismatch blocks cost. |
| Waste | `factor = quantity × (1 + waste_percent/100)` | 10% raises cost 10%; product decision needed before interpreting as yield loss. |
| VAT basis | `detect_vat_basis` compares line sum to subtotal vs grand total; Recipe `_vat_context` reads latest eligible approved row only | Unknown/equidistant basis blocks line; no guessing. |
| Line cost | `_split_vat`, then unit price × waste-adjusted quantity, excl/incl separately | Approved/manual price, quantity, waste, VAT. |
| Subrecipe | Recursive cost; total/yield quantity if known, otherwise per portion; cycle/depth/incomplete child blocks parent | Recipe edits. |
| Per-portion | Sum complete line costs / Recipe.portions; hidden when any problem exists | Product/recipe changes. |
| Menu price | Recipe.menu_price is VAT included; excl = price/(1+menu VAT); override then type-specific config VAT | Recipe only. |
| Food cost | excl cost/excl menu price ×100; secondary incl/incl ×100; none if incomplete/non-positive menu | Product/recipe changes. |

### 4.7 Income / Z reports

Path: `renderIncomes/renderIncomeBlock` → `/api/gelirler` → `api.build_incomes` → `income.build_summary/fetch_rows` → DailyIncome + Receipt.

| Value | Columns/formula/rules | Effects |
|---|---|---|
| Gross revenue | Sum DailyIncome.gross_total from approved income receipts | Income, hidden Overview profitability, Management revenue/trend. |
| VAT/net | vat_total; net=sum subtotal | Missing VAT/subtotal is zero in IncomeSummary; Management blocks only missing gross/non-TRY. |
| Cash/card/meal-card/other | Separate fields; sum only readable values | Breakdown mismatch >1 TL warns but does not block approval. |
| Tickets/average | Sum non-null ticket_count; None if none; average=gross/tickets | No panel income edit path found. |
| Report date | DailyIncome.report_date; required for approval and all periods | Extraction/conversion. |
| Missing days | `income.missing_days`: starts at later of period start/first approved income; skips today; no records ever→empty; missing day not synthesized | Income warns; Management does not. |
| Approval | route dispatches to `income.approve`; requires income kind, pending, DailyIncome, gross, date, Z type, active manager/admin | Adds all approved-income views. |
| Multiple Z | `incomes_on` includes all except rejected/cancelled and warns; no unique date constraint | Legitimate multi-register reports allowed; approved duplicates both sum; no persistent Management control. |
| Profitability | gross revenue − approved gross expense; expense ratio = gross expense/gross revenue×100 | No display when zero income days; partial missing days still understate results. |

### 4.8 Management Summary

`management-summary.js` fetches `/api/management-summary?month=YYYY-MM`; route enforces admin; `management_report._build` reads expense/income horizon once and reuses ledger/pricing/finance services.

| Visible section | Inputs/formula | Blocking/coverage |
|---|---|---|
| Ciro KPI | Approved IncomeSummary gross; selected/current-aligned/previous | Unavailable for non-TRY or missing gross; no missing-day or same-day-Z check. |
| Alış/Gider KPI | Approved Report.total | Unavailable for non-TRY or missing total; missing date alerted but included via created-at. |
| Supplier debt KPI | `ledger.summary` current total | Not month-end; unsafe debt currency/total blocks; opening missing makes partial. |
| Open issues | Alert count/severity | Mixes selected-period quality with all-time pending/duplicate/bank/opening/stale. |
| Category distribution/variance | Current categories; aligned vs previous | Entire section blocked by unsafe currency/missing total. Uncategorized remains a category. |
| Supplier summary | Current-period all approved purchases; Payment by paid_on; current balance | Purchase/balance availability per quality; top ten. |
| Price changes | `pricing.comparable_changes` | Partial if latest pairs incomparable. |
| Six-month trend | Monthly approved revenue/expense | Null/unavailable is not plotted as zero. |
| Data quality/alerts | Approved counts, all pending, expense duplicates, raw bank pending, opening/stale | Coverage, not confidence score. No missing-Z-day or same-day-Z control. |
| Profit/loss | **Absent from payload/UI** | Hidden Overview/Income calculate it separately. |

### 4.9 Bank/statements

| Field/action | Lineage | Effect on financial truth |
|---|---|---|
| Import | Statements UI → `statements.import_file` → BankStatement/BankMovement | Bank evidence + audit only; exact file fingerprint dedup; no accounting rows. |
| Finance totals/categories/payees | `finance.js` → `finance_report.monthly` | Selected account identity/kind/month/currency; overlapping uploads deduped for report; bank-only. |
| Match | `statements.decide(decision='matched')` → BankMovement.receipt_id | Requires outgoing, same currency, approved expense, cumulative match ≤ invoice. Evidence link only; no expense/payment/ledger change. |
| Other decisions/rules | BankMovement decision; BankReportRule | Finance classification only. |
| Management bank count | `pending_reconciliation_count` | Only issue/data-quality count; raw all-time pending rows, not missing expenses. |

## 5. Status inclusion matrix

“Control” means queue/alert evidence, not money. Approved inclusion also depends on kind and the matching ExpenseRecord/DailyIncome.

| Status | Overview/control | Expenses money | Price pool/recipes | Supplier spend | Ledger purchase | Income money | Management money | Management control |
|---|---|---:|---:|---:|---:|---:|---:|---|
| received | Not in Overview queue/recent | No | No | No | No | No | No | Info pending alert |
| processing | Not in Overview queue/recent | No | No | No | No | No | No | Info pending alert |
| pending_approval | Queue/action/recent | No | No | No | No | No | No | Warning/count |
| needs_information | Queue/action/recent | No | No | No | No | No | No | Warning/count |
| duplicate_suspected | Queue/action/recent | No | No | No | No | No | No | Warning; may be in duplicate group |
| quality_check_failed | Queue/action/recent | No | No | No | No | No | No | Critical failed alert |
| processing_failed | Queue/action/recent | No | No | No | No | No | No | Critical failed alert |
| approved | Totals/recent for expense; hidden income block for Z | Yes, expense | Yes, expense lines | Yes, expense | Only credit/unpaid | Yes, income | Yes | Approved quality/duplicate checks |
| rejected | No | No | No | No | No | No | No | Excluded |
| cancelled | No | No | No | No | No | No | No | Excluded |

## 6. User-action impact matrix

| Scenario | Responsible functions | Unchanged | Changed |
|---|---|---|---|
| A. Veresiye→İşletme kartı | `PATCH /api/fis/{id}` → `expense.apply_edits`; reads by `report.fetch_rows`, `ledger.summary` | Expense total/category/product/recipe/income | Payment breakdown; row moves debt purchases→settled; supplier balance/Overview/Management debt falls by receipt total. |
| B. Category change | `expense.apply_edits(category_id)` or `curation.assign_category` | Total, supplier, ledger, product/recipe | Category distribution/variance and uncategorized control; supplier default may affect future receipts. |
| C. Supplier change | Detail edits only supplier_name; merge is `supplier_registry.accept_merge` | Linked canonical supplier_id stays unchanged for name edit | Merge moves ExpenseRecord/manual debt but misses payment/opening/LineItem (R1). No true per-receipt canonical reassignment exists. |
| D. Quantity 1kg→10kg | No panel mutation. Ingestion/replacement is `line_items.store` → `parse_quantity/unit_price` | Expense grand total unless separately edited | Fixed line amount makes unit price 1/10; product weighted price and all linked recipe/food costs change. Future editor must update/audit atomically. |
| E. Approve/reject | `/karar` → expense approve/reject or income approve | Pending/rejected never contributed money | Approval adds every applicable approved consumer; rejection removes queue only. No reject-approved panel path. |
| F. Expense→Z | `/gun-sonu` → `income.reclassify_as_income` → `income.apply_extraction` | Receipt/file/audit | Deletes ExpenseRecord/LineItems/pending merge; expense/product/recipe/supplier/ledger lose it; income gains only after approval. |
| G. Add/edit supplier payment | `ledger.add_payment/delete_payment`; edit is delete+add | Expense/product/recipe/income | Ledger current/period payments, Overview debt, Management supplier/debt. |
| H. Add bank movement | `statements.import_file/decide/undo`, finance rules | All accounting truth | Finance/evidence/pending issue only. |
| I. Missing Z day | `income.missing_days`, `income.fetch_rows`, `income.profitability` | No invented revenue/zero record | Income total omits day; Income warns; partial profitability still calculates; Management lacks qualification. |

## 7. Cross-screen dependency map

| Fact | Direct consumers | Downstream |
|---|---|---|
| Receipt.status | Inbox, expense/income and price eligibility | All financial screens, Management, exports |
| ExpenseRecord.grand_total | report + duplicate groups | Expense KPIs, supplier spend, ledger amount, profitability, Management; not LineItem price |
| ExpenseRecord.document_date | expense periods/duplicates | Expense/Supplier/Ledger/Management periods; not LineItem date |
| ExpenseRecord.category_id | category groups | Expenses, hidden health/breakdown, Management |
| ExpenseRecord.payment_method | payment group + debt classification | Expenses and supplier balance |
| ExpenseRecord.supplier_id | expense supplier/ledger owner | Suppliers, duplicates, Management; LineItem attribution separate |
| LineItem facts | product price/history/alerts | Recipe and food cost, Management prices |
| Product manual price | fallback price | Recipes only when no approved document price |
| Recipe/RecipeItem | recipe calculation | Incomplete/unmatched controls |
| DailyIncome + approved status | income | Profitability + Management revenue/trend |
| Supplier opening/Payment/SupplierDebt | ledger | Overview + Management balance |
| BankMovement/Rule | Finance | Management issue count only |

## 8. Date and period semantics

1. Europe/Istanbul local calendar, UTC storage boundaries, half-open ranges.
2. Expense date is document date else ExpenseRecord.created_at. Standard expense UI does not mark fallback; Management alerts but includes it.
3. LineItem gets only extracted document date, no upload fallback. Undated expense may be in an expense month but excluded from that product/recipe period.
4. Editing ExpenseRecord.document_date does not update LineItem.document_date.
5. Income uses required DailyIncome.report_date; same-day approved rows sum.
6. Payments use paid_on; manual debts use incurred_on; opening date is inclusive cutoff (earlier facts excluded, same day included).
7. Current month comparison is equal-day MTD and clips short previous months. Historical Management months compare full calendar months.
8. Product/recipe periods fall back to latest all-time approved price with `donem_disi` label.
9. Missing trend periods stay absent/null, never synthetic zero.

## 9. Duplicate handling semantics

- File hash duplicate prevention is separate from semantic duplicate controls.
- Expense semantic key is `(supplier_id, document day, grand_total)`.
- Rejected/cancelled are excluded; pending remains so approval can be prevented.
- Lowest receipt ID is original; later IDs are extras for warnings.
- Warnings never subtract money. If two duplicates are approved, both count until a deliberate reversal workflow changes status.
- Ledger duplicate count is warning-only.
- Same-day Z multiplicity is allowed for multiple registers; both approved rows sum. No persistent register identity/control exists.
- Bank duplicates are separate: exact files fingerprint-dedup; Finance monthly overlap-dedups while preserving repeated transactions inside one statement; Management pending count is raw.

## 10. Bank/reconciliation semantics

- BankStatement/BankMovement are evidence tables.
- BankMovement.receipt_id links to an existing approved expense without changing it.
- “Missing document” does not create ExpenseRecord.
- “Card payment”/transfer does not create supplier Payment.
- BankReportRule affects only Finance classification.
- Only pending raw movement count reaches Management open issues/data quality.
- Existing tests confirm import creates no expense and matching only links evidence.

## 11. Identified inconsistencies or risks

| ID | Severity | Risk and consequence |
|---|---|---|
| R1 | **critical** | `accept_merge` fails to move Payment, source opening fields, and LineItem supplier. Purchases can move while payments disappear from active ledger totals, corrupting debt; price attribution splits. |
| R2 | **high** | Approved expense edits do not synchronize denormalized LineItems. Date/total/supplier corrections can disagree across expense vs product/recipe screens. |
| R3 | **high** | Approved payment method can be cleared; expense remains counted but ledger treats it as non-debt and inbox no longer warns. |
| R4 | **high** | Same-day approved Z duplicates can double revenue without a persistent Management control. |
| R5 | **high** | Missing Z days do not qualify Management revenue; partial profit/revenue may appear complete. |
| R6 | **high** | Created-at expense fallback differs from null LineItem date, creating period drift; standard Expenses view is silent. |
| R7 | **medium** | Management has no profit/loss field. |
| R8 | **medium** | “Gross profit” elsewhere is gross revenue minus all approved gross expenses; this may be an operating proxy, not accounting gross profit. |
| R9 | **medium** | Z payment-breakdown mismatch warns but does not block approval. |
| R10 | **medium** | Detail “supplier” edit changes raw name, not canonical supplier ownership. |
| R11 | **medium** | Important health/income/trend controls are computed inside hidden legacy Overview. |
| R12 | **medium** | Raw bank pending count may overstate work across overlapping uploads. |
| R13 | **low** | Hidden legacy duplicate-share denominator sums all ExpenseRecords without matching status scope. |
| R14 | **low** | Received/processing are absent from Overview recent documents/Documents although frontend has labels for them; Management alone shows them. |

No pending/rejected leakage into approved money, Z LineItem leakage, price-filter bypass, ledger bypass of `report.fetch_rows`, or bank-to-accounting mixing was found.

## 12. Severity definitions

- **critical:** ordinary supported action can materially corrupt a current financial balance/ownership without a reliable guard.
- **high:** can materially misstate a KPI or create cross-screen financial disagreement.
- **medium:** misleading/incomplete financial presentation with mitigation or a required product decision.
- **low:** limited-scope control/UI inconsistency.

## 13. Recommended fixes, by financial correctness risk

1. Make supplier merge atomic across Payment, SupplierDebt, ExpenseRecord, LineItem supplier, aliases, and an explicitly reconciled opening-balance policy. Add conservation tests.
2. Enforce non-null payment method for approved expenses. Clearing should atomically return the receipt to needs_information or be rejected.
3. Build one audited correction service that synchronizes expense date/canonical supplier into LineItems; define, do not guess, total-to-line reconciliation.
4. Add persistent Z register/multiplicity and missing-day coverage controls to Management.
5. Align/explicitly label effective-date fallback across expense and price facts.
6. Add Management profit/loss only after defining scope, terminology, VAT basis, and quality blocking.
7. Persist and qualify/block inconsistent Z payment breakdowns.
8. Relocate the most important hidden health/missing-income controls into visible workflows.
9. Scope/deduplicate actionable bank pending counts or keep them separate from issue KPI.
10. Align legacy duplicate-share numerator/denominator if retained.

## 14. Do not change yet — product decision required

- Do not auto-reject same-day Z reports; define register identity first.
- Do not auto-remove duplicate-suspect approved expenses; suspicion is not a reversal.
- Do not combine supplier opening balances during merge without cutoff/accounting rules.
- Do not auto-scale LineItem amounts after invoice-total edits; discounts/shipping/VAT may explain differences.
- Do not change waste from additive allowance to yield-loss division without confirming meaning.
- Do not call revenue minus all expenses “gross profit” until category/VAT scope is agreed.
- Do not let bank decisions create expenses/payments without a separately authorized audited workflow.
- Do not silently change historical missing-date fallback.
- Do not turn manual product prices into synthetic LineItems; separate provenance is correct.

## Audit appendix

### Files inspected

`AGENTS.md`, targeted `ARCHITECTURE.md`/`UI_SYSTEM.md`/README references; `app/web/api.py`, `routes.py`, `templates/panel.html`, `static/panel.js`, `management-summary.js`, `finance.js`; services `report.py`, `pricing.py`, `recipe.py`, `income.py`, `ledger.py`, `health.py`, `management_report.py`, `finance_report.py`, `statements.py`, `expense.py`, `line_items.py`, `units.py`, `supplier_registry.py`, `curation.py`; `app/db/models.py`, `app/core/enums.py`; targeted test sections in dashboard, price pool, recipe, income, ledger, management, statements, Z reclassification, supplier registry, and panel-edit tests.

### Important symbols inspected

`report.fetch_rows`, Report groupings, period/comparison helpers; `pricing.priced_filters/product_price/_last_purchase/comparable_changes`; `recipe.cost/_cost_product/_cost_sub_recipe/_vat_context/_split_vat/RecipeCost`; `income.fetch_rows/IncomeSummary/Profitability/missing_days/incomes_on/apply_extraction/approve/reclassify_as_income`; `ledger.summary/SupplierBalance/detail/period_payments` and mutations; `management_report._build/_issues/_amount/_kpi`; `health.duplicate_groups/data_health`; `statements.import_file/decide/undo`; `finance_report.monthly/pending_reconciliation_count`; `expense.apply_extraction/apply_edits/approve/reject`; `line_items.store/detect_vat_basis`; `supplier_registry.accept_merge`; tab builders and frontend renderers.

### Tests run

Targeted result: **18 passed in 8.01s**. Covered dashboard/report parity, approved-only gating, missing-date fallback, weighted price/VAT eligibility, ledger debt methods, recipe waste, income approval/multiplicity/missing days, Management blocking/bank controls, evidence-only statement matching, Z conversion, and existing supplier-merge behavior. Full pytest was intentionally not run.

### Unresolved questions

1. When suppliers with openings/payments merge, which opening snapshot/cutoff wins?
2. Does supplier correction mean raw name, canonical per-receipt reassignment, or merge?
3. What identifies a Z source/register?
4. Should missing Z days make revenue unavailable, partial, or warning-qualified?
5. Is recipe waste additive allowance or yield loss?
6. Which expense categories and VAT basis define intended profit/loss?
7. Should panel line-item correction exist, and how should invoice-level differences allocate?
8. Should material edits to approved receipts require re-approval?

### Top five correctness risks

1. R1 incomplete supplier merge.
2. R2 expense/LineItem correction drift.
3. R3 cleared payment method on approved expense.
4. R4 same-day Z multiplicity without persistent control.
5. R5 missing Z coverage absent from Management qualification.

### Suggested next implementation task

Implement and test a **financially complete supplier-merge transaction** first. Decide opening-balance/cutoff reconciliation before coding. Use a fixture containing source/target openings, payments, debt and settled purchases, manual debts, and LineItems; assert total debt conservation, complete account detail, preserved price attribution, and auditable moved records.
