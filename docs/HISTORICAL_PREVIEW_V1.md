# Historical row preview v1

`load_historical_snapshot(path)` reads a local JSON snapshot; it does not fetch
or edit a spreadsheet. The snapshot has `schema_version: "1.0"`, an opaque
`sheet_id`, and `rows`. Each row has its physical `row` number (at least 3) and
`cells` for exactly A, B, C, D, E, G, and H. Each cell contains `effective`;
an entered formula also carries `formula`. Dates in A use ISO `YYYY-MM-DD`, and
amounts in D are exact decimal strings. Preserve the original formula and its
effective value when making the snapshot. Keep real snapshots under an ignored
local directory such as `output/`.

`build_historical_preview(package, result, snapshot, registry=...)` returns a
deterministic JSON-compatible preview. It considers bank observations from the
reconciliation result and reports `create`, `link`, `correction`, or `pending`.
The package manifest and movement digest must still match the reconciliation
result; coverage drift requires rebuilding that result. Each proposal includes
the charge identity and every retained provenance record, source amount,
destination-signed amount, currency, description, dates, references,
installment context when available, budget date, candidate historical rows and
evidence, and accepted allocations. Confirmed duplicate source identities
produce one proposal; conflicting representations remain pending.
`manual_only_rows` lists snapshot rows without a resolved accepted allocation.
Candidate matches use supported date, amount, and description signals solely to
request review. A confirmed source link with a known budget date and no
historical candidate can propose `create`; it does not create a sheet row.

`record_historical_link(path, snapshot, charge_key=..., row_number=...,
allocation=...)` records one explicit reviewer allocation in an atomic local
JSON registry. Allocations use the destination row's sign. Card charges are
compared with the opposite sign used by budget expenses; account movements
retain their source sign. Use a `charge_key` from the preview. Repeating an
identical record is idempotent. Several allocations may share a charge or row.
Updates lock the complete read-modify-write transaction so concurrent local
reviewers do not overwrite one another. A row's cell fingerprint detects
edits; a moved row is found only when its fingerprint is unique. Ambiguous or
stale links return to `pending`. A difference between allocated and manual
amounts is a proposed `correction`; no existing cell is changed. Keep the
registry and its adjacent lock file private and out of Git.

This API does not decide category, payment method, or cutoff precedence, apply
corrections, authenticate to Google Sheets, or write import rows. The later
import preview must re-read the destination and reject drift before any
separately approved write. Incomplete source evidence and indistinguishable
installments remain pending.
