# Import preview v1

`build_import_preview(package, result, snapshot, rules_document=..., registry=...,
choices=..., control_relations=..., free_rows=...)` produces a deterministic,
JSON-compatible local artifact. It does
not contact Google Sheets, record approval, or write a row. The caller must
re-read the destination into a fresh historical snapshot before building a
preview. `verify_import_preview` rebuilds the artifact from the current inputs
and rejects any changed source, manifest, reconciliation result, rules document,
allocation registry, choice, destination cell, or physical control relation. The
caller must supply the current `_Import Control` relations when building a
preview for a copy that already has imports. Supply the gateway's current
`free_rows` when preparing a writable `create`: each create proposal then binds
one physical `target_row` per allocation, and the free-row inventory enters the digest. A
create without a bound target cannot be written. A physically empty row with
an existing control relation is rejected instead of reused. The artifact
includes a
`review_inputs_digest` covering the package, reconciliation result, rules,
allocation registry, and review choices. The separate `inputs_digest` also
covers the destination snapshot, control relations, and free-row inventory.
`preview_digest` covers the entire artifact. None of these digests is an
approval receipt. Because the artifact has a new field, a newly built preview
needs its own approved `preview_digest` and exact import-key list.

Each proposal has a logical `import_key` derived from its charge identity,
`action` (`create`, `link`, `correction`, `excluded`, or `pending`), reason, conflicts, source
provenance, source amount and sign, destination amount, currency, dates,
installment, references, wallet components, historical candidates and accepted
rows. Existing rows include each input cell's effective value and entered
formula; date and amount cells also retain the entered value type when read
from Sheets. A create needs explicit category, instrument and cutoff choices.
A reviewed direct card charge can also supply `direct_budget_date` in its
charge choice. The ISO date must match a source transaction date within the
verified statement cycle. This path requires a single positive statement
charge with no installment or reconciliation link. Existing destination
candidates and control relations still block creation. The date is bound by
the choices digest and the resulting preview still requires exact approval.
A reviewed direct charge with no paired rebate or reversal may replace
`category` with `"category_allocations": {"Food": "-60.25", "Other": "-39.75"}`.
Supply at least two distinct trimmed category names and negative decimal
strings with up to two fractional digits that sum to the signed budget amount.
The preview reserves a free row for each category in sorted order. Each part
carries its own amount and target row. The proposal references the first row
and counts the full amount once in the effects. A single import key covers
all parts. Recovery checks every row and control allocation.

The choices are ephemeral preview inputs and are included in the digest.

For a reviewed recurring direct charge, `distinct_prior_import` can name the
exact import key of a single earlier candidate already present in control.
The earlier row must match its source description, date, amount, currency,
instrument and allocation. Its verified cycle must close before the new charge,
with a different cutoff and a distinct source reference. The prior candidate
remains visible in the preview. This does not authorize an external write.

For a second purchase on the same day and statement, `distinct_prior_import`
may identify a prior charge recorded in one or more rows. Both charges
must have distinct references, source locations and totals. All candidates
must belong exclusively to that prior key and cover its entire allocation.
The original charge, date, merchant, currency, instrument, cutoff and signed
amounts are checked against the source, control records and destination.
Missing or additional allocations keep the new charge pending.

For two identical direct debits and one fully offsetting credit, the retained
debit may specify `reviewed_reversal` with the other debit and credit charge
keys in that order. All three must be distinct lines in one statement, with
matching dates, merchant, currency and voucher (ignoring a trailing asterisk).
Existing allocations, historical candidates, wallet links or additional lines
with that voucher block this treatment. The preview retains all three source
keys in `reversal_group` and excludes the offsetting pair. Only the remaining
debit can be written.

After reviewing a particular card payment or transfer between owned accounts,
set its sole choice to `{"exclude_from_budget": "card_payment"}` or
`{"exclude_from_budget": "own_transfer"}`. The observation stays visible as
`excluded` with its reason. It has no row, effect or writable approval.
This records a budget decision for the selected key only. It does not verify
the source period or establish a reconciliation link.

For a reviewed BBVA promotional credit, supply its posted date as
`direct_budget_date`, `instrument: "BBVA Account"`, an empty string for
`cutoff`, and `rebate_for` containing the matching BBVA card charge key.
The card needs its own reviewed date and verified cycle. Both entries must
be new, unlinked rows with the same category and currency. The credit must
come from a positive account export labeled `REINTEGRO PROMO BBVA.`, dated
on or after the purchase and at most equal to its amount. An unresolved pair
rejects the preview. Both proposals carry reciprocal `paired_import_key`
values and must be approved together. The account credit affects the budget
without increasing the card subtotal. No export period is inferred from it.

Incomplete source coverage, an unresolved historical match, missing manual
choice, wallet adjustment, currency conflict, formula-entered amount difference, or fractional-cent
allocation stays pending. Corrections to ordinary numeric amount cells need an
explicit `accept_correction` choice for every charge sharing the row; the
preview then emits one row effect. A separate cutoff-only correction uses
`{"reviewed_cutoff": "Enero", "statement_close": "2026-01-29"}` on one
explicitly linked card charge with a matching amount, instrument, currency
and verified statement cycle. The reviewed Spanish month label is supplied
separately because a cycle may close early in the following month. The row
must be unshared, with no control allocation or formula in G. A G effect
includes `column: "G"`, the current label and its replacement. It moves the
signed amount between cutoffs without changing the date or amount. An amount
effect without a column still targets D. Wallet transaction, payment and discount observations are
shown separately; the preview does not decide gross versus net treatment.
An operation classified as a funding signal remains pending even if its bank
link was confirmed, because the wallet transfer is not another purchase.

`effects` sums exact Decimal changes by currency, budget month and cutoff.
Creates add the destination-signed amount. Links have zero effect. Corrections
use the difference between the full accepted allocation sum and the current
effective amount once per physical row, even when several charges share it.
Pending proposals have no effect. These are projected budget changes, not
sheet write instructions.

Before a first write, the writer re-reads the sheet and invokes
`verify_import_preview` against the same source, result, rules, registry and
choices. On retry, it checks `review_inputs_digest`, approved control relations,
and affected cells before returning `already_applied`. The created date and
amount, or corrected amount, must remain numeric cells; equal-looking text is
not the approved effect. A retry does not require the sheet to return to its
pre-write state. Real-sheet writes still require a current reviewed preview
and explicit approval.
