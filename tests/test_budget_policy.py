"""Synthetic processor replay contract through preview and writer."""

from copy import deepcopy

import pytest
from test_bank_candidates import row as source_row
from test_historical import result, row, snapshot
from test_result import RULES, covered
from test_writer import FakeSheet, write

from financial_statement_sheets_sync import build_import_preview
from financial_statement_sheets_sync.historical import _digest


def case():
    charge = source_row("card", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    charge["source"]["record_type"] = "statement_transaction"
    charge["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-30"})
    source = covered(charge)
    source.manifest["expected_files"][0]["observed_coverage"].append(
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    )
    evidence = [{"id": "card", "sha256": _digest(charge)}]
    context = {
        "schema_version": "1.0",
        "as_of": "2026-02-01T00:00:00Z",
        "evidence": evidence,
        "subjects": [
            {
                "observation_id": "card",
                "effective_date": "2026-01-12",
                "policy_version": "v1",
                "attributes": {"merchant": "Shop Alpha"},
            }
        ],
    }
    revision = {
        "decision_id": "decision",
        "revision_id": "revision",
        "supersedes": None,
        "category": "Food",
        "provenance": "owner_confirmed",
        "action": "set",
        "actor": "owner",
        "decided_at": context["as_of"],
        "effective_from": "2026-01-01",
        "effective_until": None,
        "policy_version": "v1",
        "evidence": evidence,
        "scope": {"kind": "rule", "match": {"merchant": "Shop Alpha"}},
    }
    artifact = {
        "schema_version": "1.0",
        "artifact_kind": "source_decisions",
        "owner": "processor",
        "as_of": context["as_of"],
        "context_sha256": _digest(context),
        "revisions": [revision],
        "revision_states": {"revision": "confirmed"},
        "legacy_link_events": [],
        "outcomes": [
            {
                "observation_id": "card",
                "state": "policy_applied",
                "reason": "scoped_decision",
                "category": "Food",
                "revision_ids": ["revision"],
            }
        ],
    }
    document = {
        "schema_version": "1.0",
        "artifact_kind": "budget_policy_choices",
        "choices": {
            "observation:card": {
                "instrument": "Card",
                "cutoff": "January",
                "direct_budget_date": "2026-01-12",
            }
        },
        "decision_context": context,
        "source_decisions": artifact,
    }
    seal(document)
    return source, document


def seal(document):
    artifact = document["source_decisions"]
    artifact.pop("payload_sha256", None)
    artifact["context_sha256"] = _digest(document["decision_context"])
    artifact["payload_sha256"] = _digest(artifact)


def preview(source, document, sheet, registry=None):
    return build_import_preview(
        source,
        result(source),
        sheet.destination,
        rules_document=RULES,
        choices=document,
        registry=registry,
        free_rows=sheet.free_rows,
        control_relations=sheet.relations,
    )


def test_policy_write_retry_and_changed_review_inputs():
    source, document = case()
    sheet = FakeSheet(snapshot(row(description="Earlier purchase", amount="-42")))
    original = deepcopy(sheet.destination["rows"][0])
    proposed = preview(source, document, sheet)
    assert proposed["proposals"][0]["category"] == "Food"
    assert (
        proposed["proposals"][0]["source_category_decisions"][0]["state"]
        == "policy_applied"
    )
    assert (
        write(sheet, source, result(source), proposed, document)["status"] == "applied"
    )
    assert sheet.destination["rows"][0] == original
    assert sheet.destination["rows"][1]["cells"]["H"]["effective"] == "Food"
    assert (
        write(sheet, source, result(source), proposed, document)["status"]
        == "already_applied"
    )
    changed = deepcopy(document)
    changed["choices"]["observation:card"]["category"] = "Other"
    with pytest.raises(ValueError):
        write(sheet, source, result(source), proposed, changed)
    assert len(sheet.batches) == 1


@pytest.mark.parametrize(
    "state,expected", [("policy_applied", "Other"), ("confirmed", None)]
)
def test_explicit_choice_precedence(state, expected):
    source, document = case()
    artifact = document["source_decisions"]
    artifact["outcomes"][0]["state"] = state
    if state == "confirmed":
        artifact["revisions"][0]["scope"] = {
            "kind": "transaction",
            "observation_ids": ["card"],
        }
    document["choices"]["observation:card"]["category"] = "Other"
    seal(document)
    item = preview(source, document, FakeSheet(snapshot()))["proposals"][0]
    assert item["category"] == expected
    if expected is None:
        assert item["action"] == "pending"
        assert "conflicting_owner_override" in item["conflicts"]


@pytest.mark.parametrize("drift", ["artifact", "context", "observation", "date"])
def test_stale_inputs_fail_closed(drift):
    source, document = case()
    if drift == "artifact":
        document["source_decisions"]["outcomes"][0]["category"] = "Changed"
    elif drift == "context":
        document["decision_context"]["subjects"][0]["policy_version"] = "v2"
    elif drift == "observation":
        source.observations[0]["parsed"]["description"] = "Changed"
    else:
        document["decision_context"]["subjects"][0]["effective_date"] = "2026-01-13"
        seal(document)
        item = preview(source, document, FakeSheet(snapshot()))["proposals"][0]
        assert item["action"] == "pending"
        assert "source_decision_scope_mismatch" in item["conflicts"]
        return
    with pytest.raises(ValueError, match="drift|artifact"):
        preview(source, document, FakeSheet(snapshot()))


def test_finite_scope_and_mixed_merchant():
    source, document = case()
    original = source.observations[0]
    other = deepcopy(original)
    other["observation_id"] = "other"
    other["source"]["file_id"] = "file-other"
    other["parsed"]["amount"] = "50"
    source = covered(original, other)
    for entry in source.manifest["expected_files"]:
        entry["observed_coverage"].append(
            {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
        )
    document["choices"]["observation:other"] = deepcopy(
        document["choices"]["observation:card"]
    )
    document["choices"]["observation:other"]["category"] = "Household"
    artifact = document["source_decisions"]
    artifact["outcomes"][0]["state"] = "confirmed"
    artifact["revisions"][0]["scope"] = {
        "kind": "finite_set",
        "observation_ids": ["card"],
    }
    seal(document)
    items = {
        item["charge_key"]: item
        for item in preview(source, document, FakeSheet(snapshot()))["proposals"]
    }
    assert items["observation:card"]["category"] == "Food"
    assert items["observation:other"]["category"] == "Household"
    assert "source_category_decisions" not in items["observation:other"]
