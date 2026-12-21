"""Synthetic historical row proposals and explicit local links."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_result import build_reconciliation_result, pair

from financial_statement_sheets_sync import (
    build_historical_preview,
    load_historical_snapshot,
    record_historical_link,
)


def snapshot(*rows):
    return {"schema_version": "1.0", "sheet_id": "synthetic-sheet", "rows": list(rows)}


def row(number=3, *, amount="-100", description="Shop Alpha", formula=None):
    values = {
        "A": "2026-01-12",
        "B": description,
        "C": "ARS",
        "D": amount,
        "E": "Card",
        "G": "January",
        "H": "Groceries",
    }
    cells = {key: {"effective": value} for key, value in values.items()}
    if formula:
        cells["D"]["formula"] = formula
    return {"row": number, "cells": cells}


def result(source):
    return build_reconciliation_result(source, rules_version="1.0")


def test_snapshot_validation_preserves_formula_and_rejects_missing_cells(tmp_path):
    path = tmp_path / "snapshot.json"
    source = snapshot(row(formula="=-50-50"))
    path.write_text(json.dumps(source), encoding="utf-8")
    assert load_historical_snapshot(path) == source
    del source["rows"][0]["cells"]["H"]
    path.write_text(json.dumps(source), encoding="utf-8")
    with pytest.raises(ValueError, match="A:E and G:H"):
        load_historical_snapshot(path)


def test_merchant_followed_by_colon_and_manual_note_is_a_candidate():
    source = pair()
    destination = snapshot(row(description="Alpha: personal note"))
    preview = build_historical_preview(source, result(source), destination)
    proposal = preview["proposals"][0]
    assert proposal["action"] == "pending"
    assert proposal["candidates"][0]["row"] == 3


def test_candidate_requires_review_and_no_sheet_mutation():
    source = pair()
    original = snapshot(row(formula="=-50-50"))
    before = json.dumps(original, sort_keys=True)
    preview = build_historical_preview(source, result(source), original)
    assert preview["proposals"][0]["action"] == "pending"
    assert preview["proposals"][0]["candidates"][0]["row"] == 3
    assert json.dumps(original, sort_keys=True) == before


def test_explicit_link_is_stable_and_preserves_manual_formula(tmp_path):
    source = pair()
    current = snapshot(row(formula="=-50-50"))
    path = tmp_path / "links.json"
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=3, allocation="-100"
    )
    first = path.read_bytes()
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=3, allocation="-100"
    )
    assert path.read_bytes() == first
    registry = json.loads(first)
    preview = build_historical_preview(
        source, result(source), current, registry=registry
    )
    assert preview["proposals"][0]["action"] == "link"
    assert current["rows"][0]["cells"]["D"]["formula"] == "=-50-50"
    moved = snapshot(row(8, formula="=-50-50"))
    assert build_historical_preview(source, result(source), moved, registry=registry)[
        "proposals"
    ][0]["accepted_rows"] == [{"row": 8, "allocation": "-100"}]
    ambiguous = snapshot(row(8, formula="=-50-50"), row(9, formula="=-50-50"))
    assert (
        build_historical_preview(source, result(source), ambiguous, registry=registry)[
            "proposals"
        ][0]["action"]
        == "pending"
    )


def test_create_and_correction_are_proposals_only(tmp_path):
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    empty = build_historical_preview(source, reviewed, snapshot())
    assert empty["proposals"][0]["action"] == "create"
    current = snapshot(row(amount="-99.98"))
    path = tmp_path / "links.json"
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=3, allocation="-100"
    )
    preview = build_historical_preview(
        source, result(source), current, registry=json.loads(path.read_text())
    )
    assert preview["proposals"][0]["action"] == "correction"
    assert current["rows"][0]["cells"]["D"]["effective"] == "-99.98"


def test_allocations_can_split_and_combine_without_double_acceptance(tmp_path):
    current = snapshot(row(3, amount="-60"), row(4, amount="-40"))
    path = tmp_path / "links.json"
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=3, allocation="-60"
    )
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=4, allocation="-40"
    )
    record_historical_link(
        path, current, charge_key="observation:other", row_number=3, allocation="-10"
    )
    assert len(json.loads(path.read_text())["links"]) == 3
    source = pair()
    preview = build_historical_preview(
        source, result(source), current, registry=json.loads(path.read_text())
    )
    assert preview["proposals"][0]["action"] == "correction"
    assert len(preview["proposals"][0]["accepted_rows"]) == 2


def test_unverified_source_cannot_propose_create():
    source = pair()
    source.manifest["complete"] = False
    proposal = build_historical_preview(source, result(source), snapshot())[
        "proposals"
    ][0]
    assert proposal["action"] == "pending"


def test_indistinguishable_charges_stay_grouped_and_unassigned():
    source = pair()
    duplicate = json.loads(json.dumps(source.observations[0]))
    duplicate["observation_id"] = "bank-2"
    source = type(source)(source.manifest, (*source.observations, duplicate))
    preview = build_historical_preview(source, result(source), snapshot(row()))
    assert {item["reason"] for item in preview["proposals"]} == {
        "indistinguishable_charges"
    }
    assert all(
        item["indistinguishable_observation_ids"] == ["bank", "bank-2"]
        for item in preview["proposals"]
    )


def test_omitted_source_rows_hold_back_creation():
    source = pair()
    source.manifest["expected_files"][0]["rows_discarded"] = 1
    preview = build_historical_preview(source, result(source), snapshot())
    assert preview["proposals"][0]["action"] == "pending"


def test_later_installment_with_amount_difference_stays_reviewable():
    source = pair()
    source.observations[0]["references"]["Cuota"] = "02/03"
    reviewed = result(source)
    reviewed["links"][0]["status"] = "confirmed_reviewed"
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    historical = snapshot(row(amount="-99.98"))
    proposal = build_historical_preview(source, reviewed, historical)["proposals"][0]
    assert proposal["action"] == "pending"
    assert proposal["reason"] == "historical_candidates_need_review"
    assert proposal["candidates"][0]["evidence"] == [
        "budget_date",
        "description_overlap",
    ]


def test_card_charge_matches_destination_amount_with_opposite_sign():
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["status"] = "confirmed_reviewed"
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    historical = snapshot(row(amount="-100", description="Manual wording"))

    proposal = build_historical_preview(source, reviewed, historical)["proposals"][0]

    assert proposal["action"] == "pending"
    assert proposal["reason"] == "historical_candidates_need_review"
    assert proposal["candidates"] == [
        {
            "row": 3,
            "fingerprint": proposal["candidates"][0]["fingerprint"],
            "evidence": ["budget_date", "amount_equal"],
        }
    ]


def test_account_movement_preserves_source_sign_for_destination_matching():
    source = pair()
    source.observations[0]["source"]["system"] = "macro_account"
    reviewed = result(source)
    reviewed["links"][0]["status"] = "confirmed_reviewed"
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    historical = snapshot(row(amount="100", description="Manual wording"))

    proposal = build_historical_preview(source, reviewed, historical)["proposals"][0]

    assert proposal["candidates"][0]["evidence"] == ["budget_date", "amount_equal"]
    assert proposal["destination_amount"] == "100"


def test_preview_rejects_result_from_different_package_or_manifest():
    source = pair()
    reviewed = result(source)
    reviewed["source_digest"] = "f" * 64
    with pytest.raises(ValueError, match="different package"):
        build_historical_preview(source, reviewed, snapshot())

    reviewed = result(source)
    source.manifest["complete"] = not source.manifest["complete"]
    with pytest.raises(ValueError, match="manifest changed"):
        build_historical_preview(source, reviewed, snapshot())


def test_confirmed_source_identity_produces_one_proposal_with_all_provenance():
    source = pair()
    first = source.observations[0]
    first["source_identity"] = {
        "status": "confirmed",
        "key": "stable-charge",
        "basis": ["native_id"],
    }
    duplicate = json.loads(json.dumps(first))
    duplicate["observation_id"] = "bank-2"
    duplicate["parsed"]["description"] = "Changed export wording"
    source = type(source)(source.manifest, (*source.observations, duplicate))

    preview = build_historical_preview(source, result(source), snapshot())

    assert len(preview["proposals"]) == 1
    assert preview["proposals"][0]["observation_ids"] == ["bank", "bank-2"]
    assert len(preview["proposals"][0]["provenance"]) == 2
    assert preview["proposals"][0]["action"] == "pending"


def test_unmatched_confirmed_identity_retains_every_bank_observation():
    source = pair()
    first = source.observations[0]
    first["source_identity"] = {
        "status": "confirmed",
        "key": "stable-unmatched-charge",
        "basis": ["native_id"],
    }
    duplicate = json.loads(json.dumps(first))
    duplicate["observation_id"] = "bank-2"
    duplicate["parsed"]["amount"] = "101"
    source = type(source)(source.manifest, (first, duplicate))

    preview = build_historical_preview(source, result(source), snapshot())

    assert len(preview["proposals"]) == 1
    assert preview["proposals"][0]["observation_ids"] == ["bank", "bank-2"]
    assert preview["proposals"][0]["reason"] == "conflicting_charge_observations"


def test_multiple_confirmed_links_for_one_charge_stay_pending():
    source = pair()
    reviewed = result(source)
    first = reviewed["links"][0]
    first["status"] = "confirmed_reviewed"
    first["review_context"]["budget_date"] = "2026-01-12"
    alternative = json.loads(json.dumps(first))
    alternative["link_id"] = "link:alternative"
    reviewed["links"].append(alternative)

    proposal = build_historical_preview(source, reviewed, snapshot())["proposals"][0]

    assert proposal["action"] == "pending"
    assert proposal["reason"] == "conflicting_charge_observations"


def test_identical_physical_rows_keep_independent_allocation_totals(tmp_path):
    source = pair()
    current = snapshot(row(3), row(4))
    path = tmp_path / "links.json"
    record_historical_link(
        path, current, charge_key="observation:bank", row_number=3, allocation="-100"
    )
    record_historical_link(
        path, current, charge_key="observation:other", row_number=4, allocation="-25"
    )

    proposal = build_historical_preview(
        source, result(source), current, registry=json.loads(path.read_text())
    )["proposals"][0]

    assert proposal["action"] == "link"


def test_concurrent_registry_updates_do_not_lose_links(tmp_path):
    current = snapshot(*(row(number) for number in range(3, 13)))
    path = tmp_path / "links.json"

    def record(number):
        record_historical_link(
            path,
            current,
            charge_key=f"observation:{number}",
            row_number=number,
            allocation="1",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(record, range(3, 13)))

    assert len(json.loads(path.read_text())["links"]) == 10
