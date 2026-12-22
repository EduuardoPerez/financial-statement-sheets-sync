# Orchestrator boundary for the current local APIs

This document is the handoff for the separate orchestrator. It describes the
existing interfaces; it does not add a synchronizer command or an orchestration
implementation. The orchestrator owns paths, sequencing, durable checkpoints,
and resumption. The processor owns extraction, rules, and the review journal;
the synchronizer owns reconciliation, suggestions, previews, and the Sheets
writer. Keep all real artifacts, approvals, and credentials in private paths.

## Inputs and outputs

| Step | Existing call or command | Input | Result and failure |
| --- | --- | --- | --- |
| Extract | Processor `export DECLARATION --output-dir DIRECTORY` and `rules --json` | Explicit source paths in a coverage declaration and output directory | Processor package v1.0 (manifest plus JSONL) and rules v1.0. A failed command or incomplete coverage must remain visible; do not infer missing counterparts. |
| Load | `load_package(directory: Path)` | Processor package directory | `ReconciliationPackage(manifest, observations)`. Raises `ValueError` for invalid version, manifest, file, digest, count, coverage, or observation; file reads can raise `OSError`. |
| Candidate and result | `find_bank_candidates(package)`, `build_reconciliation_result(package, *, rules_version, rules_document=None, decisions=())`, `write_reconciliation_result(result, destination)` | Validated package, processor rules document, current review decisions | Candidate result is in memory. Result schema v1.0 has `source_digest` (manifest movement SHA-256) and `source_manifest_digest` (canonical manifest SHA-256). Writer atomically replaces local JSON. Invalid rules version raises `ValueError`; invalid input or I/O can fail. The result, rather than candidate objects, is the durable handoff. |
| Review history and suggestions | Processor `review-history --journal ... --result ... --output ...`; `build_suggestions(result, history)` or `python -m financial_statement_sheets_sync.suggestions RESULT HISTORY --output REPORT`; processor `review --result ... --journal ... --decisions-output ... --suggestions REPORT` | Current result and processor journal; exported history schema v1.0 | Suggestion report schema v1.1 contains `result_digest`, `history_digest`, and `suggestions`. Suggestions do not decide reviews. The processor rejects stale or unsupported reports and invalid cases before opening interactive review. A canceled or failed review must not be recorded as completed. |
| Historical review | `load_historical_snapshot(path)`, `build_historical_preview(package, result, snapshot, *, registry=None)`, `record_historical_link(path, snapshot, *, charge_key, row_number, allocation)` | Fresh snapshot v1.0 and explicit reviewer allocations | Read-only proposals and an atomic, locked local registry v1.0. Invalid or stale versions, rows, fingerprints, or allocations raise errors. Preserve the registry and its lock independently of run checkpoints. |
| Import preview | `build_import_preview(package, result, snapshot, *, rules_document, registry=None, choices=None, control_relations=None, free_rows=None)`; `verify_import_preview(preview, package, result, snapshot, *, rules_document, registry=None, choices=None, control_relations=None, free_rows=None)` | Current review inputs and destination snapshot, control relations, free rows | Deterministic preview schema v1.0 with `review_inputs_digest`, `inputs_digest`, and `preview_digest`. Verification rebuilds and rejects stale or modified inputs. A writable create needs a verified physical target row. Neither call grants approval. |
| Write | `apply_import_preview(sheet, preview, package, result, *, rules_document, approved_digest, approved_keys, registry=None, choices=None)` | Explicit approval for the exact preview digest and import keys, current `GoogleSheetsGateway` | `{"status": "applied" | "already_applied", "rows": ...}` after readback. Invalid approval, drift, conflicting relations, or uncertain readback raise `ValueError`; transport errors can also leave the outcome uncertain. No approval is inferred from a checkpoint. |

The canonical JSON digest used for result, history, manifest, and preview values
is SHA-256 of UTF-8 JSON with sorted keys, compact separators, and
`ensure_ascii=False`. The suggestion `result_digest` covers the complete
result. Its `history_digest` covers the effective history `cases` sorted by
`case_id`, not the history wrapper or raw journal. Processor review computes
the same digest over its exported effective cases and rejects either mismatch.
The processor package movement digest is instead the SHA-256 of the actual
JSONL bytes; do not recompute it from parsed observations.

## Repeated inputs and changed packages

The processor `compare-packages PREVIOUS CURRENT` report identifies revised files,
changed paths, repeated file identities, and overlapping verified intervals.
`load_package` retains all manifest declarations and validates the raw JSONL
count and digest. For a byte-identical file supplied through distinct paths,
matching file metadata and identical observation records with exactly one
occurrence per declared copy are required. The returned observations contain
one logical record per verified observation identity. Distinct observations,
including equal-date/amount charges with different references, are retained.
Conflicting repeated inputs remain invalid. Treat a changed manifest digest as
a rebuild of downstream evidence and require new approval for a new preview.

## Durable checkpoint for a future run

Record a versioned run identifier and explicit input/configuration references;
the processor package and its manifest/digests; rules version and document;
reconciliation result and source digests; processor journal path and exported
effective-history digest; suggestion report version and both digests; historical
snapshot and registry references; review decisions; current preview artifact
and all three preview digests; destination sheet identifier; selected import
keys and an independently recorded approval for that exact digest; and a
per-step state with error details. Track each source file as completed,
pending, or failed. Store these artifacts privately, atomically, and without
copying the processor's review journal into a new authority.

For a write, persist the approved artifact and inputs **before** calling the
writer. Mark the write state uncertain before the remote batch, then record the
returned status only after readback. If interrupted after the remote call but
before local acknowledgement, resume with the same approved artifact and
review inputs through `apply_import_preview`. The existing writer re-reads the
remote control relations and affected cells and returns `already_applied` only
for the exact approved effect. A missing, partial, changed, or conflicting
effect remains uncertain and needs investigation; never replay the batch
blindly. A changed source, review input, destination, or free-row inventory
requires a new preview and a **new explicit approval** before any new write.
Do not automatically retry pending review cases.

The Sheets API has no compare-and-swap between read and batch update. Require
exclusive access to the reviewed copy during a write. The production workbook
is outside this boundary. See [import preview](IMPORT_PREVIEW_V1.md),
[controlled-copy writes](CONTROLLED_COPY_WRITES.md), and the processor's
[package](https://github.com/EduuardoPerez/financial-statement-processor/blob/main/docs/RECONCILIATION_DATA_CONTRACT_V1.md)
and [review](https://github.com/EduuardoPerez/financial-statement-processor/blob/main/docs/RECONCILIATION_REVIEW_V1.md)
contracts for field-level definitions.
