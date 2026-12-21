"""Synthetic writer behavior at the remote Sheets boundary."""

import json
from copy import deepcopy
from datetime import date, timedelta

import pytest
from test_bank_candidates import row as source_row
from test_historical import result, row, snapshot
from test_result import RULES, covered, pair

from financial_statement_sheets_sync import ReconciliationPackage, build_import_preview
from financial_statement_sheets_sync.writer import apply_import_preview


class FakeSheet:
    def __init__(self, destination):
        self.destination = deepcopy(destination)
        self.relations = []
        self.free_rows = [487, 488]
        self.batches = []

    def read(self):
        return (
            deepcopy(self.destination),
            deepcopy(self.relations),
            list(self.free_rows),
        )

    def batch_update(self, requests):
        self.batches.append(deepcopy(requests))
        for request in requests:
            if "updateCells" not in request:
                continue
            update = request["updateCells"]
            target = update["range"]
            if target["sheetId"] == 1:
                number = target["startRowIndex"] + 1
                current = next(
                    (r for r in self.destination["rows"] if r["row"] == number), None
                )
                if current is None:
                    current = row(number)
                    self.destination["rows"].append(current)
                    self.free_rows.remove(number)
                letters = "ABCDEFGH"
                for offset, cell in enumerate(update["rows"][0]["values"]):
                    letter = letters[target["startColumnIndex"] + offset]
                    if letter in current["cells"]:
                        value = cell["userEnteredValue"]
                        effective = next(iter(value.values()))
                        if letter == "A" and "numberValue" in value:
                            effective = (
                                date(1899, 12, 30) + timedelta(days=effective)
                            ).isoformat()
                        current["cells"][letter] = {"effective": str(effective)}
                        if letter in {"A", "D"}:
                            current["cells"][letter]["value_type"] = next(iter(value))
            elif target["sheetId"] == 2:
                values = update["rows"][0]["values"]
                self.relations.append(
                    {
                        "import_key": values[0]["userEnteredValue"]["stringValue"],
                        "row": int(values[1]["userEnteredValue"]["numberValue"]),
                        "allocation": values[2]["userEnteredValue"]["stringValue"],
                    }
                )

    def sheet_ids(self):
        return 1, 2


@pytest.mark.parametrize(
    "blocker",
    [
        None,
        "transfer",
        "category",
        "unverified",
        "wrong_date",
        "missing_credit_date",
        "existing_purchase",
        "existing_credit",
        "wrong_card",
        "one_free_row",
    ],
)
def test_reviewed_rebate_requires_its_purchase_and_retries_once(blocker):
    card = source_row("card", "bbva_visa", "100", "2026-01-12", "Shop")
    card["source"]["record_type"] = "statement_transaction"
    card["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-30"})
    credit = source_row(
        "credit",
        "bbva_account",
        "20",
        "2026-01-13",
        "Transfer" if blocker == "transfer" else "REINTEGRO PROMO BBVA. Shop",
    )
    credit["source"]["record_type"] = "export_transaction"
    source = covered(card, credit)
    if blocker != "unverified":
        source.manifest["expected_files"][0]["observed_coverage"].append(
            {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
        )
    choices = {
        "observation:card": {
            "direct_budget_date": "2026-01-12",
            "category": "Food",
            "instrument": "BBVA Visa",
            "cutoff": "January",
        },
        "observation:credit": {
            "direct_budget_date": "2026-01-14"
            if blocker == "wrong_date"
            else "2026-01-13",
            "category": "Other" if blocker == "category" else "Food",
            "instrument": "BBVA Account",
            "cutoff": "",
            "rebate_for": "observation:card",
        },
    }
    sheet = FakeSheet(snapshot())
    if blocker == "missing_credit_date":
        del choices["observation:credit"]["direct_budget_date"]
    if blocker == "existing_purchase":
        sheet = FakeSheet(snapshot(row(description="Shop: note")))
    if blocker == "existing_credit":
        existing = row(amount="20", description="REINTEGRO PROMO BBVA. Shop")
        existing["cells"]["A"]["effective"] = "2026-01-13"
        sheet = FakeSheet(snapshot(existing))
    if blocker == "wrong_card":
        choices["observation:card"]["instrument"] = "BBVA Mastercard"
    if blocker == "one_free_row":
        sheet.free_rows = [487]
    reviewed = result(source)

    def preview_pair():
        return build_import_preview(
            source,
            reviewed,
            sheet.destination,
            rules_document=RULES,
            choices=choices,
            free_rows=sheet.free_rows,
            control_relations=[],
        )

    if blocker:
        with pytest.raises(ValueError, match="rebate pair"):
            preview_pair()
        return
    preview = preview_pair()
    keys = [p["import_key"] for p in preview["proposals"]]

    def write(selected):
        return apply_import_preview(
            sheet,
            preview,
            source,
            reviewed,
            rules_document=RULES,
            choices=choices,
            approved_digest=preview["preview_digest"],
            approved_keys=selected,
        )

    for key in keys:
        with pytest.raises(ValueError, match="together"):
            write([key])
    assert write(keys)["status"] == "applied"
    assert write(keys)["status"] == "already_applied"
    assert {item["allocation"] for item in sheet.relations} == {"20", "-100"}
    sheet.relations.pop()
    with pytest.raises(ValueError):
        write(keys)
    assert len(sheet.batches) == 1
    assert len(sheet.destination["rows"]) == 2


def create_case():
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    destination = snapshot()
    choices = {
        "observation:bank": {
            "category": "Groceries",
            "instrument": "Card",
            "cutoff": "January",
        }
    }
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        choices=choices,
        free_rows=[487, 488],
    )
    return source, reviewed, destination, choices, preview


def write(sheet, source, reviewed, preview, choices=None, registry=None):
    return apply_import_preview(
        sheet,
        preview,
        source,
        reviewed,
        rules_document=RULES,
        registry=registry,
        choices=choices,
        approved_digest=preview["preview_digest"],
        approved_keys=[item["import_key"] for item in preview["proposals"]],
    )


def test_create_writes_only_inputs_and_control_in_one_batch():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    outcome = write(sheet, source, reviewed, preview, choices)
    assert outcome == {"status": "applied", "rows": {"charge:observation:bank": [487]}}
    assert len(sheet.batches) == 1
    updates = [r["updateCells"] for r in sheet.batches[0] if "updateCells" in r]
    assert [
        (
            u["range"]["sheetId"],
            u["range"]["startColumnIndex"],
            u["range"]["endColumnIndex"],
        )
        for u in updates
    ] == [(1, 0, 5), (1, 6, 8), (2, 0, 3)]
    assert updates[0]["rows"][0]["values"][0]["userEnteredValue"] == {
        "numberValue": 46034
    }
    assert sheet.relations == [
        {"import_key": "charge:observation:bank", "row": 487, "allocation": "-100"}
    ]
    assert (
        write(sheet, source, reviewed, preview, choices)["status"] == "already_applied"
    )
    assert len(sheet.batches) == 1
    altered = deepcopy(preview)
    altered["proposals"][0]["description"] = "Altered"
    with pytest.raises(ValueError, match="preview"):
        write(sheet, source, reviewed, altered, choices)


@pytest.mark.parametrize(
    "changed_input", ["category", "package", "result", "rules", "registry"]
)
def test_retry_rejects_changed_review_input(changed_input):
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"

    source = deepcopy(source)
    reviewed = deepcopy(reviewed)
    choices = deepcopy(choices)
    rules = deepcopy(RULES)
    registry = None
    if changed_input == "category":
        choices["observation:bank"]["category"] = "Transport"
    elif changed_input == "package":
        manifest = deepcopy(source.manifest)
        manifest["complete"] = False
        source = ReconciliationPackage(manifest, source.observations)
    elif changed_input == "result":
        reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-13"
    elif changed_input == "rules":
        rules["date_policy"]["unknown_timestamp_timezone"] = "review"
    else:
        registry = {"schema_version": "1.0", "links": [{"changed": True}]}

    with pytest.raises(ValueError, match="review inputs"):
        apply_import_preview(
            sheet,
            preview,
            source,
            reviewed,
            rules_document=rules,
            registry=registry,
            choices=choices,
            approved_digest=preview["preview_digest"],
            approved_keys=["charge:observation:bank"],
        )
    assert len(sheet.batches) == 1


def test_pending_and_modified_preview_never_write():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    changed = deepcopy(preview)
    changed["proposals"][0]["budget_amount"] = "-10"
    with pytest.raises(ValueError, match="preview"):
        write(sheet, source, reviewed, changed, choices)
    pending = build_import_preview(source, reviewed, destination, rules_document=RULES)
    with pytest.raises(ValueError, match="pending"):
        write(sheet, source, reviewed, pending)
    assert sheet.batches == []


def test_destination_drift_and_conflicting_key_never_write():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    sheet.destination["rows"].append(row())
    with pytest.raises(ValueError, match="stale"):
        write(sheet, source, reviewed, preview, choices)
    sheet.destination = destination
    sheet.relations.append(
        {"import_key": "charge:observation:bank", "row": 99, "allocation": "-100"}
    )
    with pytest.raises(ValueError, match="conflict|uncertain"):
        write(sheet, source, reviewed, preview, choices)
    assert sheet.batches == []


def test_new_control_relation_after_preview_rejects_unwritten_create():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    sheet.relations.append(
        {"import_key": "charge:unrelated", "row": 3, "allocation": "-1"}
    )

    with pytest.raises(ValueError, match="stale"):
        write(sheet, source, reviewed, preview, choices)

    assert sheet.batches == []


def test_controlled_free_row_cannot_be_assigned_to_another_charge():
    source, reviewed, destination, choices, _ = create_case()
    sheet = FakeSheet(destination)
    sheet.relations.append(
        {"import_key": "charge:another-charge", "row": 487, "allocation": "-23"}
    )
    with pytest.raises(ValueError, match="free row|control relation"):
        build_import_preview(
            source,
            reviewed,
            destination,
            rules_document=RULES,
            choices=choices,
            control_relations=sheet.relations,
            free_rows=sheet.free_rows,
        )
    assert sheet.batches == []


def test_retry_rejects_another_key_on_approved_row():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"
    sheet.relations.append(
        {"import_key": "charge:another-charge", "row": 487, "allocation": "-23"}
    )
    with pytest.raises(ValueError, match="another import key|control relation"):
        write(sheet, source, reviewed, preview, choices)
    assert len(sheet.batches) == 1


@pytest.mark.parametrize("column", ["A", "D"])
def test_retry_rejects_created_numeric_cell_replaced_with_text(column):
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"
    created = next(item for item in sheet.destination["rows"] if item["row"] == 487)
    created["cells"][column]["value_type"] = "stringValue"
    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices)
    assert len(sheet.batches) == 1


def test_current_control_relations_can_be_bound_into_a_new_preview():
    source, reviewed, destination, choices, _ = create_case()
    sheet = FakeSheet(destination)
    sheet.relations.append(
        {"import_key": "charge:unrelated", "row": 3, "allocation": "-1"}
    )
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        choices=choices,
        control_relations=sheet.relations,
        free_rows=sheet.free_rows,
    )

    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"
    assert len(sheet.relations) == 2


def test_create_rejects_changed_free_row_validation_after_preview():
    source, reviewed, destination, choices, _ = create_case()
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        choices=choices,
        free_rows=[487, 488],
    )
    sheet = FakeSheet(destination)
    sheet.free_rows.remove(487)

    with pytest.raises(ValueError, match="stale"):
        write(sheet, source, reviewed, preview, choices)

    assert sheet.batches == []


def test_reordering_approved_create_keys_keeps_previewed_physical_rows():
    from test_bank_candidates import row as observation
    from test_result import covered

    source = covered(
        observation("bank-a", "bbva_visa", "20", "2026-01-12", "Shop Alpha"),
        observation(
            "wallet-a",
            "mercado_pago_transactions",
            "-20",
            "2026-01-11",
            "Shop Alpha",
            native_ids={"SOURCE_ID": "a"},
        ),
        observation("bank-b", "bbva_visa", "30", "2026-03-12", "Shop Beta"),
        observation(
            "wallet-b",
            "mercado_pago_transactions",
            "-30",
            "2026-03-11",
            "Shop Beta",
            native_ids={"SOURCE_ID": "b"},
        ),
    )
    reviewed = result(source)
    for link in reviewed["links"]:
        link["review_context"]["budget_date"] = (
            "2026-01-12" if "bank-a" in link["bank_observation_ids"] else "2026-03-12"
        )
    choices = {
        key: {"category": "Groceries", "instrument": "Card", "cutoff": "January"}
        for key in ("observation:bank-a", "observation:bank-b")
    }
    destination = snapshot()
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        choices=choices,
        free_rows=[487, 488],
    )
    sheet = FakeSheet(destination)
    outcome = apply_import_preview(
        sheet,
        preview,
        source,
        reviewed,
        rules_document=RULES,
        choices=choices,
        approved_digest=preview["preview_digest"],
        approved_keys=["charge:observation:bank-b", "charge:observation:bank-a"],
    )

    assert outcome["rows"] == {
        "charge:observation:bank-a": [487],
        "charge:observation:bank-b": [488],
    }


def test_retry_rejects_formula_replacing_created_manual_value():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    write(sheet, source, reviewed, preview, choices)
    created = next(item for item in sheet.destination["rows"] if item["row"] == 487)
    created["cells"]["H"] = {"effective": "Groceries", "formula": '="Groceries"'}

    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices)

    assert len(sheet.batches) == 1


def test_retry_rejects_same_created_values_at_a_different_row():
    source, reviewed, destination, choices, preview = create_case()
    sheet = FakeSheet(destination)
    write(sheet, source, reviewed, preview, choices)
    moved = deepcopy(
        next(item for item in sheet.destination["rows"] if item["row"] == 487)
    )
    moved["row"] = 488
    sheet.destination["rows"].append(moved)
    sheet.relations[0]["row"] = 488

    with pytest.raises(ValueError, match="conflict|uncertain"):
        write(sheet, source, reviewed, preview, choices)

    assert len(sheet.batches) == 1


def test_correction_rejects_unreviewed_remote_allocation(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    reviewed = result(source)
    destination = snapshot(row(amount="-99"))
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    registry = json.loads(path.read_text())
    choices = {"observation:bank": {"accept_correction": True}}
    sheet = FakeSheet(destination)
    sheet.relations.append(
        {"import_key": "charge:another-charge", "row": 3, "allocation": "-20"}
    )
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
        control_relations=sheet.relations,
    )

    assert preview["proposals"][0]["action"] == "pending"
    assert "existing_control_allocation" in preview["proposals"][0]["conflicts"]
    with pytest.raises(ValueError, match="pending"):
        write(sheet, source, reviewed, preview, choices, registry)

    assert sheet.batches == []


def test_retry_rejects_changed_amount_on_split_row_without_effect(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    reviewed = result(source)
    destination = snapshot(row(3, amount="-40"), row(4, amount="-59"))
    path = tmp_path / "links.json"
    for number, allocation in ((3, "-40"), (4, "-60")):
        record_historical_link(
            path,
            destination,
            charge_key="observation:bank",
            row_number=number,
            allocation=allocation,
        )
    registry = json.loads(path.read_text())
    choices = {"observation:bank": {"accept_correction": True}}
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
    )
    sheet = FakeSheet(destination)
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "applied"
    )
    sheet.destination["rows"][0]["cells"]["D"]["effective"] = "-41"

    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices, registry)

    assert len(sheet.batches) == 1


def test_retry_rejects_corrected_numeric_amount_replaced_with_text(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    reviewed = result(source)
    destination = snapshot(row(amount="-99"))
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    registry = json.loads(path.read_text())
    choices = {"observation:bank": {"accept_correction": True}}
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
    )
    sheet = FakeSheet(destination)
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "applied"
    )
    sheet.destination["rows"][0]["cells"]["D"]["value_type"] = "stringValue"
    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices, registry)
    assert len(sheet.batches) == 1


def test_shared_row_correction_writes_d_once_and_preserves_other_fields(tmp_path):
    from test_bank_candidates import row as observation
    from test_result import covered

    from financial_statement_sheets_sync import record_historical_link

    source = covered(
        observation("bank-a", "bbva_visa", "40", "2026-01-12", "Shop Alpha"),
        observation("bank-b", "bbva_visa", "60", "2026-01-12", "Shop Beta"),
    )
    reviewed = result(source)
    destination = snapshot(row(amount="-99", description="Combined"))
    path = tmp_path / "links.json"
    for key, amount in (("observation:bank-a", "-40"), ("observation:bank-b", "-60")):
        record_historical_link(
            path, destination, charge_key=key, row_number=3, allocation=amount
        )
    registry = json.loads(path.read_text())
    choices = {
        key: {"accept_correction": True}
        for key in ("observation:bank-a", "observation:bank-b")
    }
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
    )
    sheet = FakeSheet(destination)
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "applied"
    )
    updates = [r["updateCells"] for r in sheet.batches[0] if "updateCells" in r]
    amount_updates = [u for u in updates if u["range"]["sheetId"] == 1]
    assert len(amount_updates) == 1
    assert amount_updates[0]["range"]["startColumnIndex"] == 3
    assert sheet.destination["rows"][0]["cells"]["B"]["effective"] == "Combined"
    assert sheet.destination["rows"][0]["cells"]["D"]["effective"] == "-100.0"
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "already_applied"
    )
    assert len(sheet.batches) == 1
    sheet.destination["rows"][0]["cells"]["H"]["effective"] = "Changed manually"
    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices, registry)


def test_link_records_relation_without_touching_formula_amount(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    reviewed = result(source)
    destination = snapshot(row(formula="=-50-50"))
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    registry = json.loads(path.read_text())
    preview = build_import_preview(
        source, reviewed, destination, rules_document=RULES, registry=registry
    )
    sheet = FakeSheet(destination)
    assert (
        write(sheet, source, reviewed, preview, registry=registry)["status"]
        == "applied"
    )
    assert all(r["updateCells"]["range"]["sheetId"] == 2 for r in sheet.batches[0])
    assert sheet.destination["rows"][0]["cells"]["D"]["formula"] == "=-50-50"


def test_readback_detects_manual_field_changed_after_batch(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    reviewed = result(source)
    destination = snapshot(row(formula="=-50-50"))
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    registry = json.loads(path.read_text())
    preview = build_import_preview(
        source, reviewed, destination, rules_document=RULES, registry=registry
    )

    class EditedDuringBatch(FakeSheet):
        def batch_update(self, requests):
            super().batch_update(requests)
            self.destination["rows"][0]["cells"]["H"]["effective"] = "Changed"

    with pytest.raises(ValueError, match="uncertain write result"):
        write(
            EditedDuringBatch(destination), source, reviewed, preview, registry=registry
        )


@pytest.mark.parametrize(
    "blocker",
    [
        None,
        "formula",
        "wrong_close",
        "control",
        "amount",
        "missing_cycle",
        "shared",
        "invalid_month",
        "wrong_card",
    ],
)
def test_reviewed_cutoff_only_changes_g_and_checks_retry(tmp_path, blocker):
    from financial_statement_sheets_sync import record_historical_link

    card = source_row("card", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    card["source"]["record_type"] = "statement_transaction"
    card["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-29"})
    source = covered(card)
    if blocker != "missing_cycle":
        source.manifest["expected_files"][0]["observed_coverage"] = [
            {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-29"}
        ]
    reviewed = result(source)
    destination = snapshot(row(amount="-99" if blocker == "amount" else "-100"))
    cells = destination["rows"][0]["cells"]
    cells["E"]["effective"] = "Macro Visa" if blocker == "wrong_card" else "BBVA Visa"
    cells["G"]["effective"] = "Diciembre"
    if blocker == "formula":
        cells["G"]["formula"] = "=B3"
    path = tmp_path / "registry.json"
    key = "observation:card"
    record_historical_link(
        path, destination, charge_key=key, row_number=3, allocation="-100"
    )
    if blocker == "shared":
        record_historical_link(
            path, destination, charge_key="other", row_number=3, allocation="-10"
        )
    registry = json.loads(path.read_text())
    choices = {
        key: {
            "reviewed_cutoff": "unknown" if blocker == "invalid_month" else "Enero",
            "statement_close": "2026-01-30"
            if blocker == "wrong_close"
            else "2026-01-29",
        }
    }
    sheet = FakeSheet(destination)
    if blocker == "control":
        sheet.relations = [{"row": 3, "import_key": "other", "allocation": "-100"}]
    preview = build_import_preview(
        source,
        reviewed,
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
        control_relations=sheet.relations,
    )
    if blocker:
        assert preview["summary"] == {"pending": 1}
        assert preview["effects"] == preview["row_effects"] == []
        return
    assert preview["summary"] == {"correction": 1}
    assert {e["cutoff"]: e["amount"] for e in preview["effects"]} == {
        "Diciembre": "100",
        "Enero": "-100",
    }
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "applied"
    )
    assert sheet.destination["rows"][0]["cells"] == {
        **cells,
        "G": {"effective": "Enero"},
    }
    assert (
        write(sheet, source, reviewed, preview, choices, registry)["status"]
        == "already_applied"
    )
    sheet.destination["rows"][0]["cells"]["G"]["effective"] = "Diciembre"
    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices, registry)
    assert len(sheet.batches) == 1


@pytest.mark.parametrize(
    "blocker", [None, "sum", "sign", "fraction", "space", "empty", "missing"]
)
def test_category_allocations_create_once_and_reject_partial_retry(blocker):
    card = source_row("card", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    card["source"]["record_type"] = "statement_transaction"
    card["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-30"})
    source = covered(card)
    source.manifest["expected_files"][0]["observed_coverage"].append(
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    )
    reviewed = result(source)
    allocations = {"Food": "-60.25", "Other": "-39.75"}
    if blocker == "sum":
        allocations["Food"] = "-60.26"
    if blocker == "sign":
        allocations = {"Food": "-101", "Other": "1"}
    if blocker == "fraction":
        allocations = {"Food": "-60.255", "Other": "-39.745"}
    if blocker == "empty":
        allocations = {"Food": "-60", " ": "-40"}
    choices = {
        "observation:card": {
            "instrument": "BBVA Visa",
            "cutoff": "January",
            "direct_budget_date": "2026-01-12",
            "category_allocations": allocations,
        }
    }
    sheet = FakeSheet(snapshot())

    def build():
        return build_import_preview(
            source,
            reviewed,
            sheet.destination,
            rules_document=RULES,
            choices=choices,
            free_rows=None
            if blocker == "missing"
            else [487]
            if blocker == "space"
            else sheet.free_rows,
        )

    if blocker:
        with pytest.raises(ValueError, match="allocation"):
            build()
        return
    preview = build()
    assert preview["effects"][0]["amount"] == "-100"
    assert write(sheet, source, reviewed, preview, choices)["status"] == "applied"
    assert [
        (r["cells"]["H"]["effective"], r["cells"]["D"]["effective"])
        for r in sheet.destination["rows"]
    ] == [("Food", "-60.25"), ("Other", "-39.75")]
    assert len({r["import_key"] for r in sheet.relations}) == 1
    assert (
        write(sheet, source, reviewed, preview, choices)["status"] == "already_applied"
    )
    sheet.destination["rows"][1]["cells"]["H"]["effective"] = "Changed"
    with pytest.raises(ValueError, match="uncertain"):
        write(sheet, source, reviewed, preview, choices)
    sheet.relations.pop()
    with pytest.raises(ValueError, match="conflict|uncertain"):
        write(sheet, source, reviewed, preview, choices)
    assert len(sheet.batches) == 1
