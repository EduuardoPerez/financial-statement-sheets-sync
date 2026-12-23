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
from Sheets. A create needs a category, instrument and cutoff. The category may come from explicit choices or a scoped processor decision as described below.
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

## Effective-dated category decisions

The existing choices mapping remains supported. To consume the processor's
source-decision replay, pass the following versioned document through the same
choices input (including the orchestrator's choices file):

```json
{
  "schema_version": "1.0",
  "artifact_kind": "budget_policy_choices",
  "choices": {},
  "decision_context": {},
  "source_decisions": {}
}
```

Replace the empty context and artifact objects with the complete processor
replay context and export. Choices retains the existing charge-key mapping.
Create the context from reviewed evidence, using the canonical SHA-256 of each
current source observation and its proposed budget effective date. Historical
evidence and reviewed merchant/item attributes must be supplied from verified
sources. The processor owns scope matching, precedence and correction replay.
The synchronizer checks the context and payload digests, current observations,
selected revision scope, evidence, dates, policy version and category. It
rejects mismatches rather than extrapolating an override to another purchase.

A transaction or finite-set decision is explicit owner provenance. A reusable
rule or policy outcome remains policy-derived. An explicit current category or
split can override reusable policy; conflict with a confirmed scoped owner
decision requires review. Conflicting, cancelled or stale replay outcomes remain
pending. Categories are only applied to new rows; existing links and amount or
cutoff corrections preserve recorded categories. This applies independently to
each destination snapshot, including individual and shared budgets. Identity,
amount, date and allocation review gates continue to apply. A proposal includes
the replay outcome and revision references when consulted. Both input digests
pin the entire choices document, including the context and replay, and the
writer requires the exact approved preview and matching inputs on retry.

To reproduce a synthetic integration, export the replay from the processor
journal using its documented source-decisions command, then provide the above
choices document to preview and verification. No live workbook access is
required. The caller remains responsible for verifying external historical
evidence and obtaining approval of the specific preview before any write.

## Optional receipt evidence

A charge choice can contain `receipt_evidence` with the complete versioned
Gmail request and returned artifact, the exact charge observation IDs,
the selected evidence_id (null for unavailable results), and
`required_for_allocation`. The existing choices input pins these values in
both preview digests, including when using the budget policy envelope.
The report exposes independent reference and amount checks, item residual,
recomputed delivery or invoice component differences, funding differences
and limitations. Exact supported source reference matches are evidence for
review; a matching date or amount alone never confirms identity. Possible
partial funding remains pending. Unknown items and conflicting receipts
remain visible.

When receipt evidence is required, an unavailable, partial, conflicting,
unmatched or unresolved result prevents creation. Explicit manual category
and split decisions can proceed through existing review and approval gates
when receipt evidence is optional. No category is assigned by the receipt
producer. The complete original receipt evidence is private and must be
provided again to verify or retry the approved preview. MAIL-09 can pass the
same choices field without importing any mail dependency into the synchronizer.

## Reviewed direct installments and series evidence

A direct card installment can use the existing direct_budget_date choice with
a reviewed_installment object containing purchase_date, statement_close,
number and total. The date and index must match explicit source evidence,
the close must match a complete declared statement cycle, and any posting
date must lie inside that cycle. The first installment uses the verified
purchase date; subsequent installments use the first of the corresponding
purchase-relative month. The cutoff remains a separate reviewed dimension.
Source amounts and existing charge identities are unchanged.

The reconciliation result optionally exposes installment_series for explicit
purchase_id references. It reports observed indexes, missing indexes between
observations, duplicate indexes, declared counts and the exact observed
amount. When all indexes are present and purchase_total is explicitly
declared, the purchase total difference is shown without rounding or
redistribution. No missing charge is fabricated. A duplicate index prevents
new allocations until reviewed. Series without explicit purchase references
remain outside this audit. Existing historical rows retain their categories.
SYNC-08 can consume the optional result field for cycle reconciliation.

## Statement adjustment coverage

The optional adjustment_audit field reports tax, fee, reversal and refund
observations from card statements grouped by institution, currency,
verified statement close, adjustment kind and explicit adjustment_group
or source_reference. Descriptions provide a conservative candidate kind
when no explicit type exists. An unknown reference remains individual.
The report preserves separate signed source amounts and observation IDs even
for a zero-net pair. Allocation coverage requires a matching import key or
accepted registry allocation, source/budget date, currency, close month and
visible row total. Proposed creates are separate from observed allocation
coverage. Repeated source observations are retained under their charge identity.
An omitted debit and credit remain pending even when the source and
allocated net both equal zero; earlier cycles and unrelated equal amounts
cannot satisfy those identities. Partial offsets remain visible and do not
erase any expense. SYNC-08 consumes this read-only evidence independently
of aggregate totals. Unknown coverage and non-card adjustment sources require
further review.

## Reviewed third-party reimbursements

For each explicitly reviewed incoming BBVA account credit, supply its
direct_budget_date and a reviewed_reimbursement object containing
purchase_key, relationship ("third_party") and payer_reference. The source
must be a positive account export with confirmed source identity and the
same payer reference; self-transfer evidence blocks this path. Repeated
identical observations of the confirmed identity are counted once.
The original gross expense must be present in the reviewed proposal set.
Include every known reimbursement for that expense in the same choices
input, including existing reviewed links, to verify the cumulative amount.
The preview reports gross, individual credit keys and net independently of
the card subtotal. Each credit retains its own posting/budget month.
Categories must be consistent with the verified gross expense. New or
corrected rows in one group require approval together. Existing historical
registry, amount correction, and exact-preview retry gates continue to apply.
Ambiguous payer identity, excess credits, overlapping rebate/reversal
relationships, or unverified original expenses require further review.
This contract does not infer relationships from payer history.
