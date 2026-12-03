# Draft data contracts

Phase 8 CSV/XML adapters use native source metadata in transformation snapshots:
format, source SHA-256, explicit parser/group options, complete dimensions,
header/field labels and first data record. CSV cells retain record/field plus
physical line spans and actual record width; XML cells retain occurrence, node and
field paths with namespace-to-URI evidence. No synthetic workbook coordinates are
introduced. Fields reuse immutable dictionary/rule snapshots; proposals, approvals,
population reconciliation and revisions reuse the existing transformation contract.
See [SOURCE_ADAPTERS.md](SOURCE_ADAPTERS.md) for missingness and retention details.

These are design constraints, not implemented schemas or a complete error taxonomy. Final field names and serialization formats will be versioned with their implementation.

| Record family | Responsibility |
| --- | --- |
| Source manifest | Identity, hash, format, reporting context, and extraction version |
| Raw evidence | Original tokens and structural evidence with source addresses |
| Field dictionary | Source/target definitions, units, mapping status, and transformation rule |
| Positions | Canonical position fields with explicit missingness and interpretation status |
| Field lineage | Links from each normalized field to all contributing evidence and transformations |
| Exceptions | Rule finding, origin, field/record references, severity, and review status |
| Change log | Original/replacement values, rule, justification, approval state, reviewer, and time |
| Reconciliation | Comparable population, source/output counts and totals, exclusions, unresolved differences |
| Taxonomy coverage | Reviewed outcomes against a frozen taxonomy, including missed issues and false positives |

Use `source_manifest` consistently; the handoff's Excel-specific `sources.csv` is treated as the same conceptual output. Make field lineage common to the CSV and Excel adapters. For CSV, preserve source record and column positions; for Excel, preserve sheet and cell addresses. Lineage starts at the supplied file. Preserve any known upstream conversion metadata separately without inferring or certifying the original document's contents.

## Implemented dictionary pack contract

The independent dictionary pack/catalog format is implemented and versioned separately; see [PACKS.md](PACKS.md). Its expected types and missingness settings are descriptive metadata, not applied analysis rules. Activation profiles select exact pack snapshots and do not establish column mappings, field equivalence, reporting context, or regulatory applicability. The whole-loan CSV snapshot below implements one position format. The general position and reconciliation schemas remain draft contracts.

## Synthetic whole-loan CSV

Each detail row represents **one whole loan at one reporting date in one currency**. The fictional servicer `SYN-SERVICER` reports the entire `Whole loans` block of portfolio `SYN-BOOK` in one UTF-8, comma-delimited file. Record 1 contains the headers. All subsequent records are loan detail, including loans outside the selected Pool A. [Synthetic loan tape](../tests/fixtures/pool_snapshot/whole_loans.csv)

| Source column | Mapping and meaning for this tape |
| --- | --- |
| Loan ID | `example.loans:loan_id`. Preserve the literal text, including leading zeros. |
| Facility ID | Source grouping identifier. Multiple whole loans can share one facility. |
| Reporting Date | `loan.dates:reporting_date`. The servicer's as-of date in `YYYY-MM-DD` format. |
| Currency | Currency of both monetary columns on that row. Every row in this delivery states `USD`. |
| Facility Commitment | `loan.servicing:commitment_amount`. The whole facility's contractual commitment, repeated on each underlying loan. |
| Outstanding Principal | `loan.servicing:outstanding_principal`. The funded principal still owed on this individual whole loan. This is the balance to sum. |
| Pool A Member | The servicer supplies `Y` for a loan in Pool A and `N` for a loan outside it. Both belong to the source control. |

Within this servicer and portfolio, the position key is **Loan ID, Reporting Date, Currency**. A repeated key needs review across source records or overlapping deliveries. Retain both source locations. For a new tape, confirm whether the source supplies whole loans, draws, or lender participations before using this definition.

Amounts are in actual US dollars, with a scale of one, a decimal point and two decimal places. A positive principal is owed by the borrower. An explicit `0.00` is a reported zero. A blank remains unknown. Preserve the sign of a negative entry for review. The source file hash, one-based CSV record number and field number identify each amount.

The separately authored synthetic source control covers all three loans on September 30, 2026 and states **USD 110.00** outstanding. Loans `0001` and `0002` contribute USD 60.00 and USD 40.00 to Pool A. Both show the same USD 150.00 commitment on facility `F-17`. Loan `0003` accounts for the remaining USD 10.00 outside Pool A. [Source control CSV](../tests/fixtures/pool_snapshot/source_control.csv)

## Whole-loan pool snapshot

`loan-tape pool-snapshot` applies the `whole-loan-csv-v1` profile above. Supply the servicer, portfolio, source block and CSV path for each delivery with `--source`. Confirm that the tape uses the stated row, monetary and membership meanings. Each of the seven named headers must occur exactly once. Their order may vary. Extra columns retain their original names, positions and values. Invalid encoding, malformed CSV, an ambiguous mapping or a source change stops the run. [Run the sample](../README.md#build-a-whole-loan-pool-snapshot)

A complete header alone identifies a delivery with zero detail rows. Each detail record, including an empty line, receives one disposition. The snapshot retains known balances even when a row needs review.

| Disposition | Rule |
| --- | --- |
| `included` | The required position fields are valid, membership is `Y`, and the row has no conflict. An explicit zero principal qualifies. |
| `excluded` | The position is valid and membership is `N`. The reason is `outside_pool`. |
| `unresolved` | A required field or the identity of the position needs review. The output lists every reason. An `N` row also retains its `outside_pool` reason. |

Principal uses exact signed decimal text with two decimal places and a unit scale of one. A negative amount retains its sign and receives a review reason. Invalid amounts retain their original text and have a null interpreted principal. The default confirmed currency is USD. Repeat `--currency` for each source-confirmed code when the same profile applies in multiple currencies. Dates use calendar-valid `YYYY-MM-DD` values. Membership uses the literal `Y` and `N`. Use a field-specific option such as `--missing-token outstanding_principal N/A` for a servicer-declared marker. Blank text, whitespace, absent fields, declared markers and invalid values have separate reasons.

A repeated position key within one delivery flags every occurrence as `duplicate_position`. A key shared across deliveries in the same servicer and portfolio flags every occurrence as `overlapping_position`, including across source blocks. The conflict list identifies all affected source and record numbers. Unrelated rows keep their own outcomes. Byte-identical files submitted together flag every row in both deliveries as `repeated_source_file`, even if a row is missing its loan ID.

The JSON records the profile and its settings, each source's filename, SHA-256, scope, parser options and column bindings. Each row carries its one-based source and CSV record number, physical line span and full decoded original fields in source order. A short row retains its original width. Quoting and encoding can be inspected in the hash-identified original. Monetary values in JSON are decimal strings. The combined limit is 200,000 cells and 128 MiB of snapshot JSON. Saving requires a new JSON path and rechecks all input hashes during publication.

## Whole-loan source reconciliation

Supply a separately prepared control report with `--control CSV`. Repeat the option for additional reports. Use `--reconcile` alone to see which groups still need controls. In Python, `build_pool_snapshot(..., control_files=[path])` uses the same rules. An empty sequence requests a report with no supplied controls. [Run the synthetic example](../README.md#build-a-whole-loan-pool-snapshot)

Each control row covers **all whole-loan detail** for one servicer, source filename, portfolio, block, reporting date and currency, including loans outside Pool A. Use a control from the servicer or another independent record. A total calculated from the detail cannot establish independent agreement. The control format requires each header from the sample once. Column order may vary. Scope labels and filenames match literally, dates use `YYYY-MM-DD`, counts are nonnegative whole numbers, and principal uses signed decimal text with two places in the row's currency. [Control CSV](../tests/fixtures/pool_snapshot/source_control.csv)

| Group result | Calculation or evidence |
| --- | --- |
| Reported count and principal | Values from one matching control row. Missing or competing controls leave both unavailable. An invalid count or balance leaves that measure unavailable. |
| Observed count | Every detail row assigned to the group, including unresolved rows. The observed count residual is reported count less observed count. |
| Accounted count and principal | Included loans plus documented exclusions covered by the control. Each disposition lists its count, known principal and source records. |
| Count and principal residuals | Reported less accounted. A positive residual is still unaccounted for. A negative residual means the accounted amount or count exceeds the control. Known principal on unresolved rows is disclosed separately. |
| Unknown principal | Lists the source record for each unknown amount. Missing amounts stay unknown, even when other rows explain the entire control balance. |

A group is **reconciled** only when a unique valid control agrees exactly on count and principal, all its rows have a final disposition, and its source and scope are unambiguous. Every other group is **provisional** and lists the reasons. Differences stay with their source, date and currency. A control for a supplied file can cover zero detail rows if it explicitly reports zero loans and zero principal. A control naming an undelivered or ambiguous file stays unassigned.

Rows lacking a usable reporting date or currency retain their source references and individual amounts under `unassigned_rows`. They keep each compatible group in the same source provisional. The same rule applies to a control with a matched file and incomplete date or currency. Unassigned records and deliveries without an identifiable group also keep the overall report provisional. Each control file records its SHA-256, headers, column positions and original rows, including physical line spans. The reconciliation records the ID of the underlying snapshot and adds its results to the same JSON. The combined bounds and source-change checks cover the controls as well as the loan deliveries.

The command exits with code `0` for a reconciled report, `3` for a completed provisional report, and `1` for an input, read or publication error. A provisional report can be printed or saved for review.

## Whole-loan pool stratifications

Use `--stratify` or `build_pool_snapshot(..., stratify=True)` to add two tables to the reconciled snapshot. The servicing sample adds `Servicing Status` and `Days Past Due` to the original three loan records. Both source versions use the same independently specified USD 110.00 control. [Run the sample](../README.md#stratify-the-included-loans)

Each portfolio, reporting date and currency has its own denominator. Deliveries and source blocks in that scope contribute the records marked included by their source reconciliations. Each loan appears once per table, including loans with zero principal. Excluded and unresolved records remain in the source reconciliation. The tables retain the overall reconciliation status and identify each contributing source group's status. Running without controls produces a provisional report and exit code `3`.

| Table | Bucket rules |
| --- | --- |
| Servicing status | Group the exact reported text under its servicer. Case, spacing and leading zeros carry through. To apply a source codebook, repeat `--status-code LITERAL` for each accepted code, or pass `status_codes` in Python. Unlisted codes then go to **Unclassified**. |
| Days past due | Use the servicer's reported whole days on the reporting date. The bands are **0**, **1–29**, **30–59**, **60–89**, and **90+**. ASCII digits, including leading zeros, are accepted. Negative numbers, fractions and supplied range labels go to **Unclassified**. |

The optional column headers must be unique when present. A missing column, short record, empty value, whitespace or explicitly declared missing token goes to **Missing** in its own table. Declare servicer-specific markers with `--missing-token servicing_status LITERAL` or `--missing-token days_past_due LITERAL`. Each affected record gives the reason. Raw tokens, the one-based source record and the bound column remain available for inspection. [Servicing field definitions](SERVICING_FIELDS.md)

Each bucket reports its loan count, exact outstanding principal and percentage of the scope's included principal. Counts and balances in each table must add back to the source reconciliations before publication. Percentages round independently to two decimal places, with half rounded up. Displayed percentages can sum to 99.99% or 100.01%. A zero denominator gives a null percentage for every bucket.

## Whole-loan weighted averages

Use `--weighted-averages` or `build_pool_snapshot(..., weighted_averages=True)`. Add `--stratify` to produce both sets of analytics. Each portfolio, reporting date and currency receives its own WAC and WAM. Both start from the included record references and balances in the source reconciliation. The report carries the overall reconciliation status and the status of each contributing source. A missing control produces provisional results and exit code `3`. [Run the sample](../README.md#calculate-weighted-average-coupon-and-maturity)

| Measure | Source and calculation |
| --- | --- |
| Weighted-average coupon (WAC), percent | Use the reported **current annual cash coupon** in `Current Cash Coupon`. Sum each usable coupon in percentage points times its positive outstanding principal and divide by the sum of those balances. A reported `0%` is usable. PIK, total coupon, benchmark and spread fields cannot supply a missing cash coupon. |
| Weighted-average maturity (WAM), days | Use the **current contractual maturity** in `Current Maturity Date`. Subtract the reporting date from each usable ISO date (`YYYY-MM-DD`) in actual calendar days. Weight those days by positive outstanding principal. Same-day maturity contributes zero days. An earlier maturity is flagged `past_maturity` and omitted from WAM, with the signed day count retained for review. |

Confirm the two field meanings when selecting this profile. Column order can vary. Each analytical header must be unique if present. The rate parser accepts explicit units such as `5%`, `500 bps` and `0.05 decimal`. A bare value needs `--coupon-unit percent`, `basis_points` or `decimal_rate` (Python `coupon_unit`). The declared unit applies to bare coupons in every supplied delivery. Without a confirmed unit they remain ambiguous. Expressions such as `SOFR + 500 bps` require a separately reported cash coupon. [Rate conventions](RATES.md#canonical-conventions)

Each measure uses its own denominator. Missing or unusable coupons affect WAC coverage only. Missing or unusable maturities affect WAM coverage only. Declare exact source markers with `--missing-token cash_coupon_rate LITERAL` or `--missing-token current_maturity_date LITERAL`. Analysis distinguishes a missing column, absent cell, blank, whitespace and declared marker. Zero-principal loans stay in the included count and appear among the omissions for each measure.

The JSON lists the exact weighted sum, principal used and omitted, their loan counts, and the percentage of included principal used. Each record gives the source and record number, balance, and any omission reasons. The column mapping links it to the original token. Counts and principal must tie back to the included population before publication. Values and coverage round once to two decimal places, with halves rounded away from zero. A zero used balance gives a null average and `no_usable_positive_principal`. Coverage is `0.00` if positive included principal exists but none is usable, and null if included principal is zero.

## Saved data sets for pool analysis

The desktop applies the whole-loan population, reconciliation and analytics rules above to one saved selection per run. A saved run records its `whole-loan-saved-v1` profile, source hash, data-set ID and name, field-to-column mapping and native coordinates. The independent CSV control identifies the original delivery filename, servicer, portfolio, block, reporting date and currency. The source block must cover the same population as the selected range or group. [Desktop workflow](USER_GUIDE.md#review-a-saved-pool)

| Source | Reading convention and trace |
| --- | --- |
| CSV | The complete saved file uses its selected encoding, separator and header setting. Evidence records the CSV record number and physical line span, including quoted multiline records. |
| Excel | The saved worksheet range determines the rows and columns. If a header is selected, detail starts on the following row. Evidence retains worksheet row and column, stored token, cell kind, format and any formula. Monetary numbers must be exactly representable to cents. Numeric loan identifiers, stored errors and formulas require review. A date-formatted whole serial uses the workbook's 1900 or 1904 date system. Fictitious or ambiguous dates carry review reasons. A simple percentage format such as `0.00%` establishes decimal storage for the cash coupon. A conflicting declared unit omits that coupon. |
| XML | Each record in the saved group retains its occurrence path, field path, namespace bindings and node presence. An absent field, an empty element and an explicitly nil element have distinct reasons. Column choices bind to the displayed relative paths, including namespace prefixes. |

The analyst confirms the source columns by position. Exact whole-loan header matches are preselected, and the synthetic XML uses the same labels with spaces removed. Duplicate or unfamiliar labels require an explicit choice. Edits to the field or code settings invalidate the displayed results. Saving rechecks the selection, source and control bytes and the reviewed snapshot identity before publishing a new JSON file.

## Field semantics

The [canonicalization integration contract](CANONICALIZATION.md#integration-contract-10)
defines reviewed text transformations, exact rules, derived revisions and replay.
Phase 2 implements version 1 snapshots, previews, approvals and immutable derived
revision records, with an Excel adapter and atomic session storage. See the
[implemented schemas and limits](CANONICALIZATION.md#phase-2-implementation).
Phase 3 supplies pinned ftfy proposals and explicit desktop approvals. Its operation
records the selected column, all effective settings and engine/dependency versions;
application regenerates the exact reviewed output before publication. Phase 4 adds
the versioned `exact-text-rules` operation with a complete literal table, selected
column, policy and executor version. A rule chosen from spelling suggestions also
records source/parent/corpus identities, score, threshold, comparison settings,
Unicode version, scorer and RapidFuzz version. Replay verifies every eligible match
against the table. Category replacement is limited to frozen allowed values under
this specific policy; other transformations retain free-text eligibility.

Phase 5 implements recipe format 1: stable ID, semantic version, name, source/template
profile, applicability, relative mapped schema, frozen dictionary meanings and ordered
supported operations. A canonical fingerprint covers the complete data-only document.
Fresh source bindings record snapshot/recipe identities, profile, current reporting
context and explicit reviewer/time. Every recipe operation embeds that binding and
its recipe/step identity; no prior cell approvals are reused. Full-run envelopes
also retain the recipe and binding. Only the complete approved chain is published.
Saved recipes persist independently of temporary source-bound results. See
[RECIPES.md](RECIPES.md).

Phase 6 exports the complete selection with only approved text overlays and optionally
compatible valid date interpretations. Source tokens remain literal text, preserving
exact digits; ISO date text is explicit. Full raw evidence, every step decision and
the replayable histories are retained in workbook sheets. Chunked canonical JSON
preserves values too large for one audit cell. Existing targets, source workbooks and
intake copies cannot be overwritten. Complete recipe histories and matching original
date evidence are required. See [TEXT_EXPORT.md](TEXT_EXPORT.md).

- Identifiers remain text, including leading zeros and long digit strings.
- Missing, blank, invalid, unreadable, and numeric zero remain distinct.
- Preserve raw text before parsing. Any parse failure produces a typed status and a finding.
- Currency and unit definitions are explicit; a currency symbol alone may be ambiguous.
- Keep principal, commitment, cost, amortized cost, and fair value separate.
- Normalize contractual spreads to exact decimal basis points only when source meaning and units are established; use exact decimal rates for confirmed coupons, benchmark observations, floors, caps, and yields.
- Preserve source unit and resolution. Define any quantization, tolerance, and rounding explicitly rather than inheriting binary-float or display-format behavior.
- Require an established date convention before interpreting ambiguous date strings.
- Keep formulas and saved results separate, with cache validity treated as unknown unless established.

## Rules and findings

Rules need a stable ID, version, description, required fields, applicability, check logic, severity, allowed action, and review policy. Distinguish passing, failing, inapplicable, and unevaluable rules. Missing evidence must not silently count as a pass.

Keep error origin separate from operational action. Source-data, interpretation, extraction, normalization, validation, and export failures can have different severities and require different responses. Cross-field checks apply only when field definitions and populations are comparable.

## Evaluation

Entity relationships carry their source population hash, exact selected borrower
features, raw mapped evidence, optional reviewed text parent, exclusions, all labels,
blocked candidate pairs, grouping threshold, model/dependency provenance and explicit
group decisions. Borrower identifiers compare as literal text only. Training labels
and candidate approval are separate review stages; contradictory distinct-borrower
labels prevent group approval. Unclustered rows are unclassified. Accepted
same-borrower relationships never merge, delete or rewrite loan rows. Source, mapping
or saved-scope drift blocks publication. See [ENTITY_MATCHING.md](ENTITY_MATCHING.md).

Review ground truth independently of rule output. Keep development and holdout sets separate, including source-layout diversity. Sample passing records as well as findings. Record anticipated/detected, anticipated/missed, new, false-positive, and untestable outcomes against an immutable taxonomy version. Synthetic test success is not measured real-corpus coverage.
