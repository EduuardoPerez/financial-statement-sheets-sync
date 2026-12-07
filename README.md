# Financial statement Sheets sync

A local Python component for reconciliation and reviewed Google Sheets import
preparation. A reusable writer can apply explicitly approved import previews
to a controlled test copy through local OAuth.

## Setup

Install [uv](https://docs.astral.sh/uv/), then run:

```sh
uv sync
uv run pytest
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
```

Python 3.15 is selected by `.python-version`. The input is the processor's
[reconciliation package v1](https://github.com/EduuardoPerez/financial-statement-processor/blob/0f838cb6be1ecf8650d64b10a6d33fccbbc9d43b/docs/RECONCILIATION_DATA_CONTRACT_V1.md).
See [project context](docs/CONTEXT.md) for ownership, current work, and evidence
limits.

Install hooks with `uv run pre-commit install` once per checkout. Run every hook
on demand with `uv run pre-commit run --all-files`. The hooks run Ruff lint and
formatting plus mypy with the repository's current configuration.

## Shared agent skills

Install the [agent-skills package](https://github.com/EduuardoPerez/agent-skills#install-in-codex).
This repository configures the Project Kanban and multi-repository coordination
skills under `.agents/skills-config/agent-skills/`; the processor's local parser
skills remain in the processor repository. Audit each profile with the package's
`scripts/audit_profile.py` before changing profile keys. Check the package's
README for current installation and update commands.

## Source operation candidates

`group_operations(package: ReconciliationPackage) -> tuple[OperationCandidate, ...]`
returns deterministic, in-memory candidates for every observation in a loaded
package. A candidate retains the original `observation_ids`; use those IDs to
retrieve unchanged source records from `package.observations`. No purchase is
confirmed by this API.

Mercado Pago transaction `SOURCE_ID` and balance `Operación Relacionada` form
an exact source-side reference. Equal confirmed source identity keys merge
repeated observations into one `SourceMovement`, while unconfirmed identities
remain separate. A repeated `Número de Movimiento` with unconfirmed identity
is flagged as `possible_repeat` and its amount check stays pending.

Each `SourceMovement` has a role such as transaction, payment, inflow, discount,
refund, or adjustment. `AmountCheck` keeps the CSV `TRANSACTION_AMOUNT` in
`source_amount`, the separate `REAL_AMOUNT` reference, and the signed Decimal
sum of balance movements in `balance_net`. Its status can be `match`,
`mismatch`, `pending`, `pending_repeat`, `currency_mismatch`, or
`invalid_reference`. Conflicts and evidence are explicit string codes for
review. Candidates without a usable operation reference remain singletons;
other source systems are also preserved as singletons. These are proposals for
later reconciliation and review, not Sheets import rows.

## Bank and Mercado Pago candidates

`find_bank_candidates(package)` uses the unchanged observations and
`group_operations` result to propose read-only links. It returns links plus
bank and Mercado Pago cases, so each side exposes all alternatives. Evidence
codes describe date proximity, amount equality, installment totals, merchant
overlap, and exact references when present. Conflicts retain competing matches,
source sign issues, refunds, adjustments, and amount differences. A candidate
never confirms a link or purchase. Cases without alternatives remain pending;
an incomplete package marks them `pending_incomplete_coverage`. The current
coverage flag is package-wide and does not assert that a particular nearby
statement is present or absent. Review decisions and Sheets writes are outside
this API.

## Local reconciliation result

`build_reconciliation_result` turns candidates into stable local links, cases,
coverage checks, decision states, and a deterministic summary. Use
`write_reconciliation_result` for an atomic JSON file. See the
[v1 result contract](docs/RECONCILIATION_RESULT_V1.md) for the review interface
and confirmation boundary. Neither API writes to Google Sheets.

## Review suggestions

`build_suggestions(result, history)` consumes a local reconciliation result and
the processor's `review-history` export. It suggests `confirm` or `separate`
only when at least three independent human cases have the same relationship,
source systems, evidence, conflicts, coverage, alternatives, rule version, and
installment condition, with no opposing decision. Confirmation also requires
verified link coverage, compatible source signs, and sufficient amount and
reference evidence. Report version `1.1` contains precedent case IDs, a digest
of the exact result, and a canonical digest of the exported effective history.
It does not record decisions or write to Sheets.

Generate a private, deterministic report with:

```sh
uv run python -m financial_statement_sheets_sync.suggestions \
  output/result.json output/review-history.json \
  --output output/suggestions.json
```

Pass that report to the processor's `review --suggestions` option. Recreate it
whenever the result, rules, or effective review history change. Keep the
history and report under the ignored `output/` directory; they may contain
private source details.

## Historical rows

`load_historical_snapshot`, `build_historical_preview`, and
`record_historical_link` provide a read-only comparison with manual budget rows
and a local record of explicitly accepted allocations. See the
[v1 historical preview contract](docs/HISTORICAL_PREVIEW_V1.md). They do not
modify the spreadsheet.

## Import preview

`build_import_preview` and `verify_import_preview` prepare and check a local,
read-only import artifact. See the [v1 import preview contract](docs/IMPORT_PREVIEW_V1.md).

## Controlled-copy writes

`GoogleSheetsGateway` in `google_gateway.py` reads the live destination and
uses a local OAuth desktop client. `apply_import_preview` in `writer.py`
requires an approved preview digest and exact import keys, rechecks the live
snapshot, control relations, and approved physical rows. It writes one atomic
Sheets batch and reads the result back. See the
[controlled-copy procedure](docs/CONTROLLED_COPY_WRITES.md) for the private
control tab, approval steps, and uncertain-result recovery. Production writes
are not part of this workflow.
