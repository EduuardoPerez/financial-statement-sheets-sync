import pytest
from test_bank_candidates import row as source_row
from test_historical import result, snapshot
from test_result import RULES, covered
from test_writer import FakeSheet, write

from financial_statement_sheets_sync import build_import_preview


def case():
    purchase = source_row("purchase", "bbva_visa", "100", "2026-01-12", "Shop")
    purchase["source"]["record_type"] = "statement_transaction"
    purchase["parsed"]["dates"].append(
        {"role": "statement_close", "value": "2026-01-30"}
    )
    choices = {
        "observation:purchase": {
            "category": "Food",
            "instrument": "BBVA Visa",
            "cutoff": "January",
            "direct_budget_date": "2026-01-12",
        }
    }
    credits = []
    for name, day, amount in (("a", "2026-01-15", "20"), ("b", "2026-02-01", "30")):
        credit = source_row(
            name,
            "bbva_account",
            amount,
            day,
            "Third-party transfer",
            identity=name,
            references={"payer_reference": f"payer-{name}"},
        )
        credit["source"]["record_type"] = "export_transaction"
        credits.append(credit)
        choices[f"source:bbva_account:{name}"] = {
            "category": "Food",
            "instrument": "BBVA Account",
            "cutoff": "",
            "direct_budget_date": day,
            "reviewed_reimbursement": {
                "purchase_key": "observation:purchase",
                "relationship": "third_party",
                "payer_reference": f"payer-{name}",
            },
        }
    source = covered(purchase, *credits)
    source.manifest["expected_files"][0]["observed_coverage"].append(
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    )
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


def test_multiple_people_later_period_and_retry():
    source, choices = case()
    sheet = FakeSheet(snapshot())
    sheet.free_rows = [487, 488, 489]
    proposed = preview(source, choices, sheet)
    assert all(item["action"] == "create" for item in proposed["proposals"])
    assert proposed["proposals"][0]["reimbursement_group"]["net"] == "50"
    assert (
        write(sheet, source, result(source), proposed, choices)["status"] == "applied"
    )
    assert (
        write(sheet, source, result(source), proposed, choices)["status"]
        == "already_applied"
    )
    assert len(sheet.batches) == 1


@pytest.mark.parametrize("case_name", ["self", "payer", "over"])
def test_reimbursement_invalid_evidence(case_name):
    source, choices = case()
    if case_name == "self":
        source.observations[1]["references"]["counterparty_type"] = "self"
    elif case_name == "payer":
        choices["source:bbva_account:a"]["reviewed_reimbursement"][
            "payer_reference"
        ] = "wrong"
    else:
        source.observations[1]["parsed"]["amount"] = "90"
    sheet = FakeSheet(snapshot())
    sheet.free_rows = [487, 488, 489]
    with pytest.raises(ValueError, match="reimburse"):
        preview(source, choices, sheet)
    assert not sheet.batches


def test_duplicate_export_and_partial_approval():
    from copy import deepcopy

    from financial_statement_sheets_sync.writer import apply_import_preview

    source, choices = case()
    original = source.observations[1]
    duplicate = deepcopy(original)
    duplicate["observation_id"] = "duplicate-a"
    duplicate["source"]["file_id"] = "file-duplicate-a"
    declared_file = deepcopy(source.manifest["expected_files"][1])
    declared_file["file_id"] = "file-duplicate-a"
    source.manifest["expected_files"].append(declared_file)
    source = type(source)(source.manifest, (*source.observations, duplicate))
    sheet = FakeSheet(snapshot())
    sheet.free_rows = [487, 488, 489]
    proposed = preview(source, choices, sheet)
    assert len(proposed["proposals"]) == 3
    assert proposed["proposals"][0]["reimbursement_group"]["credits"] == "50"
    with pytest.raises(ValueError, match="complete reimbursement group"):
        apply_import_preview(
            sheet,
            proposed,
            source,
            result(source),
            rules_document=RULES,
            choices=choices,
            approved_digest=proposed["preview_digest"],
            approved_keys=[proposed["proposals"][0]["import_key"]],
        )
    assert not sheet.batches
    assert (
        write(sheet, source, result(source), proposed, choices)["status"] == "applied"
    )
