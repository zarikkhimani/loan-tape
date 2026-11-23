# Loan servicing field definitions

Version 1.0.0. This project reference defines six fields in the opt-in `loan.servicing` dictionary pack. For the tape's as-of date, use the existing `loan.dates:reporting_date` definition. [Date field definitions](DATE_FIELDS.md)

| Field ID | Entity | Type | Unit | Meaning to confirm from the source |
| --- | --- | --- | --- | --- |
| `loan.servicing:commitment_amount` | `loan` | `decimal` | `currency units` | Total contractual commitment in effect for the identified loan or facility on the reporting date. An original commitment, an undrawn amount, and available borrowing capacity each have a distinct meaning. |
| `loan.servicing:outstanding_principal` | `loan` | `decimal` | `currency units` | Funded principal still unpaid for the whole loan or facility on the reporting date. Follow the source's treatment of capitalized amounts. A payoff quote that includes separately accrued interest or fees requires an identifiable principal component. |
| `loan.dates:reporting_date` | `report` | `date` | | Source-stated date to which the report or portfolio information relates. Confirm the report scope, as-of basis, and source date convention. |
| `loan.servicing:days_past_due` | `loan` | `integer` | `days` | Count of whole days past due as reported by the servicer on the reporting date under its aging convention. Keep an explicit count of `0` distinct from a missing entry. A value such as `30-59` describes a delinquency bucket. |
| `loan.servicing:servicing_status` | `loan` | `text` | | Literal servicing status label or code supplied for the loan or facility on the reporting date. Preserve its spelling, case, spacing, and any leading zeros. The servicer's codebook establishes the meaning of a code. |
| `loan.servicing:charge_off_amount` | `loan` | `decimal` | `currency units` | Gross principal charged off in one identified event, before recoveries. The event can cover part or all of the principal. |
| `loan.servicing:charge_off_date` | `loan` | `date` | | Source-stated effective date of one identified principal charge-off. A posting date or default date qualifies only when the source confirms it is also the effective date of that event. |

## Interpreting the amounts

Identify the loan or facility each amount covers, its currency, the scale used in the tape (for example, dollars or thousands of dollars), and its sign convention. Preserve the reported precision. A facility commitment repeated on several draw rows still represents one commitment. A lender's participation balance measures that lender's share and requires a holding-level definition.

Confirm the source date convention and pair a charge-off amount and effective date only when the source ties both to the same loan and event. A cumulative or period charge-off total can include multiple events even when the tape also supplies the latest charge-off date. Totals that combine principal with interest or fees, and losses net of recoveries, each require their own field meaning.

## Missing and ambiguous values

Field presence and permission for blanks depend on the source. The dictionary leaves `required` and `blank_allowed` unspecified (`null`). Preserve a reported zero, a blank, an explicit missing token, an invalid value, and an unreadable value separately. Use the source's documentation to interpret special numeric codes and unfamiliar statuses. A missing amount or date stays missing even when the other half of a charge-off event is supplied. [Data contracts](DATA_CONTRACTS.md)
