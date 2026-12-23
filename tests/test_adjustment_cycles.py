from test_bank_candidates import row as source_row
from test_historical import result, row, snapshot
from test_result import RULES, covered

from financial_statement_sheets_sync import build_import_preview


def charge(name, amount, close, kind="tax", group="tax-a"):
    item = source_row(
        name,
        "bbva_visa",
        amount,
        close,
        "Synthetic adjustment",
        references={
            "adjustment_type": kind,
            "adjustment_group": group,
            "source_reference": name,
        },
    )
    item["source"]["record_type"] = "statement_transaction"
    item["parsed"]["dates"].append({"role": "statement_close", "value": close})
    return item


def package(*rows):
    source = covered(*rows)
    for file, item in zip(source.manifest["expected_files"], rows, strict=True):
        close = item["parsed"]["dates"][-1]["value"]
        file["observed_coverage"].append(
            {"kind": "statement_cycle", "start": close[:8] + "01", "end": close}
        )
    return source


def preview(source, destination, controls=()):
    return build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        control_relations=list(controls),
    )


def allocation(name, number, amount):
    return {
        "import_key": f"charge:observation:{name}",
        "row": number,
        "allocation": amount,
    }


def destination(number, amount, cutoff):
    item = row(number, amount=amount, description="Synthetic adjustment")
    item["cells"]["G"]["effective"] = cutoff
    item["cells"]["A"]["effective"] = "2026-01-30" if number < 5 else "2026-02-27"
    return item


def test_zero_net_missing_pair_and_wrong_cycle():
    source = package(
        charge("prior-debit", "25", "2026-01-30"),
        charge("prior-credit", "-25", "2026-01-30"),
        charge("debit", "25", "2026-02-27"),
        charge("credit", "-25", "2026-02-27"),
    )
    old_rows = snapshot(destination(3, "-25", "Enero"), destination(4, "25", "Enero"))
    controls = [
        allocation("prior-debit", 3, "-25"),
        allocation("prior-credit", 4, "25"),
    ]
    reports = preview(source, old_rows, controls)["adjustment_audit"]
    assert reports[0]["status"] == "accounted"
    assert reports[1]["source_net"] == reports[1]["allocated_net"] == "0"
    assert reports[1]["status"] == "pending"
    assert reports[1]["missing_observation_ids"] == ["debit", "credit"]
    wrong = snapshot(
        *old_rows["rows"], destination(5, "-25", "Enero"), destination(6, "25", "Enero")
    )
    controls += [allocation("debit", 5, "-25"), allocation("credit", 6, "25")]
    assert (
        preview(source, wrong, controls)["adjustment_audit"][1]["status"] == "pending"
    )
    correct = snapshot(
        *old_rows["rows"],
        destination(5, "-25", "Febrero"),
        destination(6, "25", "Febrero"),
    )
    assert (
        preview(source, correct, controls)["adjustment_audit"][1]["status"]
        == "accounted"
    )


def test_partial_reversal_and_unrelated_expense():
    source = package(
        charge("fee", "30", "2026-02-27", "fee", "fee-a"),
        charge("waiver", "-10", "2026-02-27", "fee", "fee-a"),
        charge("other", "-30", "2026-02-27", "refund", "other"),
    )
    audit = preview(source, snapshot())["adjustment_audit"]
    fee = next(item for item in audit if item["kind"] == "fee")
    assert fee["pair_state"] == "partial_offset"
    assert fee["source_net"] == "-20"
    assert len(fee["members"]) == 2
    assert all(item["status"] == "pending" for item in audit)
