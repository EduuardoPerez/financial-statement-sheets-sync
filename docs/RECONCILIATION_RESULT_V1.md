# Local reconciliation result v1

`build_reconciliation_result(package, rules_version=...,
rules_document=..., decisions=...)` consumes the validated processor v1
package and returns a JSON-compatible object. The rules document comes from
the processor's `rules --json` command. Without a recognized, matching rules
document, automatic confirmation is disabled.
`write_reconciliation_result(result, path)` writes that object atomically as
canonical UTF-8 JSON. The result is local review input, not a purchase or a
Google Sheets import.

The top-level fields are `schema_version`, `source_schema_version`,
`source_digest`, `source_manifest_digest`, `rules_version`, `source_complete`,
`links`, `cases`, and `summary`. The manifest digest covers coverage and file
diagnostics as well as the movement reference, allowing downstream previews to
reject a result after source coverage changes. Each link has a `link_id`
derived from relationship type and sorted
bank and operation participants. A participant uses its source system and
confirmed source key; otherwise it uses its observation ID. Source movement,
link, purchase, installment charge, and future import row are separate
identities. The result does not assign purchase or import row IDs.

When a card is compared with a wallet funding signal (an equal and opposite
inflow and payment under one operation), candidate discovery uses the payment
for date, sign and amount comparisons. Both observations remain in the
evidence. Their identifier order cannot determine the sign of the match.
This comparison does not automatically confirm a purchase or authorize an import.

For example, this synthetic review excerpt shows the interface consumed by
processor review:

```json
{
  "schema_version": "1.0",
  "rules_version": "1.0",
  "links": [{
    "link_id": "link:<sha256-of-type-and-participants>",
    "relationship_type": "bank_operation",
    "observation_ids": ["bank-example", "mp-example"],
    "evidence": ["amount_equal", "merchant_overlap", "nearby_date"],
    "conflicts": [],
    "alternatives": {
      "bank": ["link:<sha256-of-type-and-participants>"],
      "operation": ["link:<sha256-of-type-and-participants>"]
    },
    "evidence_digest": "<sha256-of-evidence-snapshot>",
    "status": "confirmed_auto"
  }],
  "cases": {
    "bank": [{"subject_id": "bank-example", "alternatives": ["link:<sha256-of-type-and-participants>"], "status": "candidate_review"}],
    "operation": [{"subject_id": "operation-example", "alternatives": ["link:<sha256-of-type-and-participants>"], "status": "candidate_review"}]
  }
}
```

The complete link also carries sorted participant identities, bank and operation
observation IDs, source provenance, a per-observation coverage result,
`review_context` with source amounts, dates and installment reference, and a
decision action if supplied. Its budget date is null until the purchase date
and installment position are verified under the processor's date policy. Source
observations remain unchanged in the processor package; this result records
references and an evidence digest. Each link includes the sorted alternatives
for its bank and operation sides; the digest includes those alternatives.

The review journal supplies its latest action for each link as
`{"link_id": ..., "action": "confirm|separate|pending", "evidence_digest": ...,
"rules_version": ..., "observation_ids": [...]}`. A decision applies only while
its link, evidence digest, and rules version match. A changed identity with the
same observations returns to `pending_re_review`. Review actions and undo are
persisted by the processor, not by the result writer.
If a prior reviewed link disappears, any new link sharing its observations
also remains `pending_re_review` until its new relationship is reviewed.

A statement transaction may carry the original purchase date from an earlier
cycle. For a file with statement-cycle coverage, its single verified cycle
must end on the observation's unique statement close. A transaction dated
after that close remains uncovered. The original date still drives matching
and installment date policy. Tabular exports use their transaction dates.

Automatic confirmation requires verified coverage for every participating
observation, one alternative on each side, no conflicts, compatible opposite
source signs and amounts, and either an exact reference or both nearby date and
merchant overlap. Installments additionally require matching installment
numbers and a compatible total amount relation. Refunds, adjustments,
unmatched cases, and ambiguous signs stay pending.
