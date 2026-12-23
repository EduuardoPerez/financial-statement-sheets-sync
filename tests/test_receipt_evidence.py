from copy import deepcopy

import pytest
from test_bank_candidates import row as source_row
from test_historical import result, snapshot
from test_result import RULES, covered
from test_writer import FakeSheet, write

from financial_statement_sheets_sync import build_import_preview
from financial_statement_sheets_sync.historical import _digest


def case():
    card = source_row("card", "bbva_visa", "100", "2026-01-12", "Example Cart")
    card["references"]["order_id"] = "0012"
    card["source"]["record_type"] = "statement_transaction"
    card["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-30"})
    source = covered(card)
    source.manifest["expected_files"][0]["observed_coverage"].append(
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    )
    request = {
        "schema_version": "1.0",
        "start": "2026-01-12",
        "end": "2026-01-12",
        "merchant_aliases": ["Example Cart"],
        "references": ["0012"],
        "provider": "rappi",
        "amount": "100",
        "currency": "ARS",
    }
    items = [
        {"description": "Food", "total": "70.00", "kind": "item"},
        {"description": "Household", "total": "40.00", "kind": "item"},
        {"description": "Discount", "total": "-10.00", "kind": "discount"},
    ]
    candidate = {
        "evidence_id": "synthetic-receipt",
        "provider": "rappi",
        "source_reference": "part-1",
        "content_sha256": "a" * 64,
        "retrieved_at": "2026-02-01T00:00:00Z",
        "extractor_version": "delivery-1.0",
        "merchant": "Example Cart",
        "receipt_date": "2026-01-12",
        "currency": "ARS",
        "total": "100.00",
        "items": items,
        "limitations": [],
        "delivery": {
            "order_id": "0012",
            "identity_state": "unresolved",
            "delivery_timestamp": "2026-01-12T20:00:00Z",
            "lines": [
                {**item, "included": True, "quantity": None, "substitution": None}
                for item in items
            ],
            "reconciliation": {"state": "balanced", "difference": "0.00"},
        },
    }
    artifact = {
        "schema_version": "1.0",
        "artifact_kind": "receipt_candidates",
        "owner": "gmail",
        "request_sha256": _digest(request),
        "status": "available",
        "candidates": [candidate],
        "limitations": [],
    }
    choices = {
        "observation:card": {
            "instrument": "BBVA Visa",
            "cutoff": "January",
            "direct_budget_date": "2026-01-12",
            "category_allocations": {"Food": "-60.00", "Household": "-40.00"},
            "receipt_evidence": {
                "request": request,
                "artifact": artifact,
                "observation_ids": ["card"],
                "evidence_id": "synthetic-receipt",
                "required_for_allocation": True,
            },
        }
    }
    return source, choices


def preview(source, choices, sheet):
    return build_import_preview(
        source,
        result(source),
        sheet.destination,
        rules_document=RULES,
        choices=choices,
        free_rows=sheet.free_rows,
        control_relations=sheet.relations,
    )


def test_discounted_split_write_and_retry():
    source, choices = case()
    sheet = FakeSheet(snapshot())
    proposed = preview(source, choices, sheet)
    item = proposed["proposals"][0]
    assert item["action"] == "create"
    assert item["receipt_evidence"]["identity"] == "reference_match"
    assert item["receipt_evidence"]["amount"] == "matched"
    assert item["receipt_evidence"]["component_difference"] == "0.00"
    assert (
        write(sheet, source, result(source), proposed, choices)["status"] == "applied"
    )
    assert (
        write(sheet, source, result(source), proposed, choices)["status"]
        == "already_applied"
    )
    changed = deepcopy(choices)
    changed["observation:card"]["receipt_evidence"]["artifact"]["limitations"] = [
        "changed"
    ]
    with pytest.raises(ValueError):
        write(sheet, source, result(source), proposed, changed)
    assert len(sheet.batches) == 1


@pytest.mark.parametrize(
    "problem", ["absent", "conflict", "amount", "reference", "unknown", "residual"]
)
def test_receipt_required_fails_closed_but_manual_fallback_remains(problem):
    source, choices = case()
    evidence = choices["observation:card"]["receipt_evidence"]
    artifact = evidence["artifact"]
    candidate = artifact["candidates"][0]
    if problem == "absent":
        artifact.update(status="unavailable", candidates=[], limitations=["disabled"])
        evidence["evidence_id"] = None
    elif problem == "conflict":
        artifact.update(status="conflicting", limitations=["duplicate_conflict"])
    elif problem == "amount":
        candidate["total"] = "100.01"
    elif problem == "reference":
        candidate["delivery"]["order_id"] = "0013"
    elif problem == "unknown":
        candidate["items"][0]["total"] = None
    else:
        candidate["delivery"]["lines"][0]["total"] = "69.99"
    sheet = FakeSheet(snapshot())
    proposed = preview(source, choices, sheet)
    assert proposed["proposals"][0]["action"] == "pending"
    assert "receipt_evidence_unresolved" in proposed["proposals"][0]["conflicts"]
    assert not proposed["effects"]
    evidence["required_for_allocation"] = False
    assert preview(source, choices, sheet)["proposals"][0]["action"] == "create"


def test_partial_funding_is_visible_and_requires_review():
    source, choices = case()
    evidence = choices["observation:card"]["receipt_evidence"]
    candidate = evidence["artifact"]["candidates"][0]
    candidate["total"] = "150.00"
    candidate["commerce"] = {
        "records": [
            {
                "order_id": "0012",
                "operation_id": None,
                "funding": [
                    {"instrument": "Card", "amount": "100.00", "currency": "ARS"},
                    {"instrument": "Wallet", "amount": "50.00", "currency": "ARS"},
                ],
            }
        ]
    }
    item = preview(source, choices, FakeSheet(snapshot()))["proposals"][0]
    assert item["receipt_evidence"]["amount"] == "possible_partial_funding"
    assert item["receipt_evidence"]["funding_difference"] == "0.00"
    assert item["action"] == "pending"
