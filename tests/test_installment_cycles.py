from copy import deepcopy

from test_bank_candidates import row as source_row
from test_historical import result, row, snapshot
from test_result import RULES, covered
from test_writer import FakeSheet, write

from financial_statement_sheets_sync import build_import_preview
from financial_statement_sheets_sync.installment_cycles import verified_installment_date


def charge(name, index, posting, close, value="33.33"):
    item = source_row(
        name,
        "bbva_visa",
        value,
        posting,
        "Synthetic Shop",
        references={"Cuota": f"{index:02}/03", "purchase_id": "series-a"},
    )
    item["source"]["record_type"] = "statement_transaction"
    item["parsed"]["dates"].extend(
        [
            {"role": "purchase", "value": "2026-01-25"},
            {"role": "statement_close", "value": close},
        ]
    )
    return item


def package(*rows):
    source = covered(*rows)
    for file, item in zip(source.manifest["expected_files"], rows, strict=True):
        close = item["parsed"]["dates"][-1]["value"]
        file["observed_coverage"].append(
            {"kind": "statement_cycle", "start": close[:8] + "01", "end": close}
        )
    return source


def test_cycle_review_next_month_and_late_posting():
    item = charge("first", 1, "2026-02-02", "2026-02-05")
    source = package(item)
    files = {file["file_id"]: file for file in source.manifest["expected_files"]}
    review = {
        "purchase_date": "2026-01-25",
        "statement_close": "2026-02-05",
        "number": 1,
        "total": 3,
    }
    assert verified_installment_date(item, review, files) == "2026-01-25"
    assert verified_installment_date(item, {**review, "number": 2}, files) is None
    changed = deepcopy(item)
    changed["parsed"]["dates"][0]["value"] = "2026-02-06"
    assert verified_installment_date(changed, review, files) is None


def test_series_missing_and_duplicate_index_precision():
    first = charge("first", 1, "2026-02-02", "2026-02-05")
    third = charge("third", 3, "2026-04-02", "2026-04-05", "33.34")
    report = result(package(first, third))["installment_series"][0]
    assert report["missing_between_observed"] == [2]
    assert report["observed_amount"] == "66.67"
    duplicate = charge("duplicate", 3, "2026-04-03", "2026-04-05", "33.34")
    report = result(package(first, third, duplicate))["installment_series"][0]
    assert report["duplicate_numbers"] == [3]
    assert report["status"] == "pending"


def test_later_installment_preserves_prior_row_and_retries_once():
    item = charge("second", 2, "2026-03-02", "2026-03-05")
    source = package(item)
    reviewed = result(source)
    original = row(description="Earlier installment", amount="-33.33")
    original["cells"]["A"]["effective"] = "2026-01-25"
    sheet = FakeSheet(snapshot(original))
    choices = {
        "observation:second": {
            "instrument": "BBVA Visa",
            "cutoff": "Marzo",
            "category": "Other",
            "direct_budget_date": "2026-02-01",
            "reviewed_installment": {
                "purchase_date": "2026-01-25",
                "statement_close": "2026-03-05",
                "number": 2,
                "total": 3,
            },
        }
    }
    preview = build_import_preview(
        source,
        reviewed,
        sheet.destination,
        rules_document=RULES,
        choices=choices,
        free_rows=sheet.free_rows,
    )
    assert preview["proposals"][0]["action"] == "create"
    assert preview["proposals"][0]["budget_date"] == "2026-02-01"
    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"
    assert sheet.destination["rows"][0] == original
    assert (
        write(sheet, source, reviewed, preview, choices)["status"] == "already_applied"
    )
    assert len(sheet.batches) == 1


def test_duplicate_index_blocks_new_allocation():
    first = charge("first", 1, "2026-02-02", "2026-02-05")
    duplicate = charge("duplicate", 1, "2026-02-03", "2026-02-05")
    source = package(first, duplicate)
    choices = {
        f"observation:{name}": {
            "instrument": "BBVA Visa",
            "cutoff": "Febrero",
            "category": "Other",
            "direct_budget_date": "2026-01-25",
            "reviewed_installment": {
                "purchase_date": "2026-01-25",
                "statement_close": "2026-02-05",
                "number": 1,
                "total": 3,
            },
        }
        for name in ("first", "duplicate")
    }
    preview = build_import_preview(
        source,
        result(source),
        snapshot(),
        rules_document=RULES,
        choices=choices,
        free_rows=[487, 488],
    )
    assert not preview["effects"]
    assert all(
        "duplicate_installment_index" in item["conflicts"]
        for item in preview["proposals"]
    )


def test_complete_series_residual_is_reported_without_rounding():
    rows = [
        charge("first", 1, "2026-02-02", "2026-02-05"),
        charge("second", 2, "2026-03-02", "2026-03-05"),
        charge("third", 3, "2026-04-02", "2026-04-05"),
    ]
    for item in rows:
        item["references"]["purchase_total"] = "100.00"
    report = result(package(*rows))["installment_series"][0]
    assert report["observed_amount"] == "99.99"
    assert report["purchase_total_difference"] == "0.01"
    assert report["status"] == "pending"
