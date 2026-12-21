"""Synthetic reconciliation result and persisted review boundaries."""

import json

from test_bank_candidates import package, row

from financial_statement_sheets_sync import (
    ReconciliationPackage,
    write_reconciliation_result,
)
from financial_statement_sheets_sync import (
    build_reconciliation_result as _build_reconciliation_result,
)

RULES = {
    "version": "1.0",
    "auto_confirmation": {
        "unique_both_sides": True,
        "valid_sign": True,
        "no_conflicts": True,
        "case_coverage_verified": True,
        "exact_reference": "exact_source_reference",
        "fallback_evidence": ["amount_compatible", "merchant_overlap", "nearby_date"],
        "installment_evidence": [
            "installment_number_match",
            "installment_amount_relation",
        ],
    },
    "date_policy": {
        "installment_one": "verified_purchase_date",
        "later_installments": "purchase_month_first_day_shifted_by_number_minus_one",
        "preserve_statement_close": True,
        "unknown_timestamp_timezone": "pending",
    },
}


def build_reconciliation_result(source, *, rules_version, decisions=()):
    return _build_reconciliation_result(
        source, rules_version=rules_version, rules_document=RULES, decisions=decisions
    )


def covered(*rows: dict):
    result = package(*rows)
    result.manifest.update(
        schema_version="1.0",
        movements={"sha256": "a" * 64},
        expected_files=[
            {
                "file_id": item["source"]["file_id"],
                "system": item["source"]["system"],
                "status": "complete",
                "rows_discarded": 0,
                "observed_coverage": [
                    {
                        "kind": "transaction_dates",
                        "start": "2026-01-01",
                        "end": "2026-12-31",
                    }
                ],
            }
            for item in rows
        ],
    )
    return result


def pair():
    return covered(
        row("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha"),
        row(
            "mp",
            "mercado_pago_transactions",
            "-100",
            "2026-01-11",
            "Shop Alpha",
            native_ids={"SOURCE_ID": "operation"},
        ),
    )


def test_result_is_stable_and_has_separate_identity_and_both_cases():
    source = pair()
    first = build_reconciliation_result(source, rules_version="1.0")
    second = build_reconciliation_result(
        ReconciliationPackage(source.manifest, tuple(reversed(source.observations))),
        rules_version="1.0",
    )
    assert first == second
    assert first["links"][0]["link_id"] == second["links"][0]["link_id"]
    assert first["links"][0]["link_id"] != "bank"
    assert first["links"][0]["link_id"] != "mp"
    assert first["links"][0]["status"] == "confirmed_auto"
    assert first["cases"]["bank"][0]["alternatives"] == [first["links"][0]["link_id"]]
    assert first["cases"]["operation"][0]["alternatives"] == [
        first["links"][0]["link_id"]
    ]
    assert first["summary"]["confirmed_auto"] == 1
    assert first["links"][0]["review_context"]["observations"][0]["amount"] == "100"
    assert first["links"][0]["review_context"]["budget_date"] is None
    assert "purchase_id" not in first["links"][0]
    assert "import_row_id" not in first["links"][0]


def test_statement_coverage_uses_verified_close_for_prior_purchase():
    source = pair()
    bank = source.observations[0]
    bank["source"]["record_type"] = "statement_transaction"
    bank["references"]["Cuota"] = "02/06"
    entry = source.manifest["expected_files"][0]
    entry["observed_coverage"] = [
        {"kind": "statement_cycle", "start": "2026-02-01", "end": "2026-02-28"}
    ]
    close = {"role": "statement_close", "value": "2026-02-28"}
    bank["parsed"]["dates"].append(close)
    link = build_reconciliation_result(source, rules_version="1.0")["links"][0]
    assert link["coverage"]["bank"] is True
    assert link["status"] == "pending_review"
    assert bank["parsed"]["dates"][0]["value"] == "2026-01-12"
    close["value"] = "2026-02-27"
    link = build_reconciliation_result(source, rules_version="1.0")["links"][0]
    assert link["status"] == "pending_coverage"


def test_competition_and_incomplete_case_coverage_block_auto_confirmation():
    source = covered(
        row("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha"),
        row("bank-2", "macro_visa", "100", "2026-01-12", "Shop Alpha"),
        row("mp", "mercado_pago_transactions", "-100", "2026-01-11", "Shop Alpha"),
    )
    result = build_reconciliation_result(source, rules_version="1.0")
    assert all(link["status"] == "pending_review" for link in result["links"])
    for link in result["links"]:
        assert link["alternatives"]["bank"] == [link["link_id"]]
        assert link["alternatives"]["operation"] == sorted(
            item["link_id"] for item in result["links"]
        )
    source = pair()
    source.manifest["expected_files"][0]["observed_coverage"] = []
    result = build_reconciliation_result(source, rules_version="1.0")
    assert result["links"][0]["status"] == "pending_coverage"


def test_installment_refund_and_sign_cases_stay_pending():
    charge = row(
        "charge",
        "bbva_visa",
        "30",
        "2026-04-02",
        "Shop Alpha",
        references={"Cuota": "02/03"},
    )
    purchase = row(
        "purchase", "mercado_pago_transactions", "-90", "2026-02-01", "Shop Alpha"
    )
    result = build_reconciliation_result(covered(charge, purchase), rules_version="1.0")
    assert result["links"][0]["status"] == "pending_review"
    refund = row("refund", "mercado_pago_balance", "30", "2026-04-02", "Devolución")
    result = build_reconciliation_result(covered(charge, refund), rules_version="1.0")
    assert result["links"][0]["status"] == "pending_review"


def test_zero_amounts_do_not_establish_opposite_signs():
    bank = row("bank", "bbva_visa", "0", "2026-01-12", "Shop Alpha")
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "0",
        "2026-01-11",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "operation"},
    )
    result = build_reconciliation_result(covered(bank, mp), rules_version="1.0")
    assert result["links"][0]["status"] == "pending_review"


def test_auto_confirmation_requires_known_processor_rules():
    source = pair()
    assert (
        _build_reconciliation_result(source, rules_version="1.0")["links"][0]["status"]
        == "pending_review"
    )
    assert (
        _build_reconciliation_result(source, rules_version="1.1", rules_document=RULES)[
            "links"
        ][0]["status"]
        == "pending_review"
    )


def test_confirmed_source_identity_reused_across_operations_does_not_duplicate_link():
    bank = row("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    first = row(
        "mp-1",
        "mercado_pago_transactions",
        "-100",
        "2026-01-11",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "first"},
        identity="same",
    )
    second = row(
        "mp-2",
        "mercado_pago_transactions",
        "-100",
        "2026-01-11",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "second"},
        identity="same",
    )
    result = build_reconciliation_result(
        covered(bank, first, second), rules_version="1.0"
    )
    assert len(result["links"]) == 1
    assert result["links"][0]["status"] == "pending_review"
    assert result["links"][0]["observation_ids"] == ["bank", "mp-1", "mp-2"]
    assert result["cases"]["bank"][0]["alternatives"] == [result["links"][0]["link_id"]]


def test_installment_confirms_only_with_number_and_amount_relation():
    bank = row(
        "bank",
        "bbva_visa",
        "30",
        "2026-01-12",
        "Shop Alpha",
        references={"Cuota": "01/03"},
    )
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "-90",
        "2026-01-11",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "operation"},
        references={"Cuota": "01/03"},
    )
    result = build_reconciliation_result(covered(bank, mp), rules_version="1.0")
    assert result["links"][0]["status"] == "confirmed_auto"
    assert result["links"][0]["review_context"]["installment_number"] == 1
    mp["references"]["Cuota"] = "02/03"
    result = build_reconciliation_result(covered(bank, mp), rules_version="1.0")
    assert result["links"][0]["status"] == "pending_review"


def test_verified_purchase_date_gives_later_installment_budget_month():
    bank = row(
        "bank",
        "bbva_visa",
        "30",
        "2026-12-12",
        "Shop Alpha",
        references={"Cuota": "02/03"},
    )
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "-90",
        "2026-11-25",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "operation"},
        references={"Cuota": "02/03"},
    )
    mp["parsed"]["dates"] = [{"role": "purchase", "value": "2026-11-25"}]
    result = build_reconciliation_result(covered(bank, mp), rules_version="1.0")
    assert result["links"][0]["review_context"]["budget_date"] == "2026-12-01"


def test_current_review_decision_reopens_when_evidence_or_rules_change():
    source = pair()
    original = build_reconciliation_result(source, rules_version="1.0")
    link = original["links"][0]
    decision = {
        "link_id": link["link_id"],
        "action": "confirm",
        "evidence_digest": link["evidence_digest"],
        "rules_version": "1.0",
    }
    current = build_reconciliation_result(
        source, rules_version="1.0", decisions=[decision]
    )
    assert current["links"][0]["status"] == "confirmed_reviewed"
    changed = build_reconciliation_result(
        source, rules_version="1.1", decisions=[decision]
    )
    assert changed["links"][0]["status"] == "pending_re_review"
    source.observations[0]["parsed"]["description"] = "Another shop"
    changed = build_reconciliation_result(
        source, rules_version="1.0", decisions=[decision]
    )
    assert changed["links"][0]["status"] == "pending_re_review"


def test_identity_change_reopens_decision_for_the_same_observations():
    source = pair()
    original = build_reconciliation_result(source, rules_version="1.0")["links"][0]
    decision = {
        "link_id": original["link_id"],
        "action": "confirm",
        "evidence_digest": original["evidence_digest"],
        "rules_version": "1.0",
        "observation_ids": ["bank", "mp"],
    }
    source.observations[0]["source_identity"] = {
        "status": "confirmed",
        "key": "new-key",
        "basis": ["source_reference"],
    }
    current = build_reconciliation_result(
        source, rules_version="1.0", decisions=[decision]
    )["links"][0]
    assert current["link_id"] != original["link_id"]
    assert current["status"] == "pending_re_review"


def test_review_decision_reopens_when_alternatives_change():
    source = pair()
    original = build_reconciliation_result(source, rules_version="1.0")["links"][0]
    decision = {
        "link_id": original["link_id"],
        "action": "confirm",
        "evidence_digest": original["evidence_digest"],
        "rules_version": "1.0",
        "observation_ids": original["observation_ids"],
    }
    source = covered(
        *source.observations,
        row("bank-2", "macro_visa", "100", "2026-01-12", "Shop Alpha"),
    )
    current = build_reconciliation_result(
        source, rules_version="1.0", decisions=[decision]
    )
    link = next(
        item for item in current["links"] if item["link_id"] == original["link_id"]
    )
    assert len(link["alternatives"]["operation"]) == 2
    assert link["status"] == "pending_re_review"


def test_prior_review_blocks_auto_confirmation_when_counterpart_changes():
    original = build_reconciliation_result(pair(), rules_version="1.0")["links"][0]
    decision = {
        "link_id": original["link_id"],
        "action": "separate",
        "evidence_digest": original["evidence_digest"],
        "rules_version": "1.0",
        "observation_ids": original["observation_ids"],
    }
    source = covered(
        row("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha"),
        row(
            "mp-new",
            "mercado_pago_transactions",
            "-100",
            "2026-01-11",
            "Shop Alpha",
            native_ids={"SOURCE_ID": "new-operation"},
        ),
    )
    current = build_reconciliation_result(
        source, rules_version="1.0", decisions=[decision]
    )
    assert current["links"][0]["status"] == "pending_re_review"


def test_local_json_write_is_reproducible(tmp_path):
    result = build_reconciliation_result(pair(), rules_version="1.0")
    destination = tmp_path / "result.json"
    write_reconciliation_result(result, destination)
    first = destination.read_bytes()
    write_reconciliation_result(result, destination)
    assert destination.read_bytes() == first
    assert json.loads(first) == result
    assert list(tmp_path.iterdir()) == [destination]
