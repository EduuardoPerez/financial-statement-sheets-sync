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
one physical `target_row`, and the free-row inventory enters the digest. A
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
`action` (`create`, `link`, `correction`, or `pending`), reason, conflicts, source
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
The choices are ephemeral preview inputs and are included in the digest.

Incomplete source coverage, an unresolved historical match, missing manual
choice, wallet adjustment, currency conflict, formula-entered amount difference, or fractional-cent
allocation stays pending. Corrections to ordinary numeric amount cells need an
explicit `accept_correction` choice for every charge sharing the row; the
preview then emits one row effect. It never changes an existing formula or
other manual field. Wallet transaction, payment and discount observations are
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
