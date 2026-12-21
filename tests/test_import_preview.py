"""Synthetic tests for the read-only import preview boundary."""

from copy import deepcopy

import pytest
from test_bank_candidates import row as source_row
from test_historical import result, row, snapshot
from test_result import RULES, covered, pair

from financial_statement_sheets_sync import build_import_preview, verify_import_preview


@pytest.mark.parametrize(
    "blocker",
    [
        None,
        "missing_choice",
        "different_source_date",
        "existing_row",
        "existing_control",
        "wallet_candidate",
        "incomplete_coverage",
        "missing_cycle",
        "installment",
    ],
)
def test_direct_charge_requires_reviewed_date_and_verified_cycle(blocker):
    charge = source_row("direct", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    charge["source"]["record_type"] = "statement_transaction"
    charge["parsed"]["dates"].append({"role": "statement_close", "value": "2026-01-30"})
    if blocker == "installment":
        charge["references"]["Cuota"] = "02/03"
    observations = [charge]
    if blocker == "wallet_candidate":
        observations.append(
            source_row(
                "mp", "mercado_pago_transactions", "-100", "2026-01-12", "Shop Alpha"
            )
        )
    source = covered(*observations)
    source.manifest["complete"] = blocker != "incomplete_coverage"
    if blocker != "missing_cycle":
        source.manifest["expected_files"][0]["observed_coverage"].append(
            {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
        )
    choice = {"category": "Food", "instrument": "Card", "cutoff": "January"}
    if blocker != "missing_choice":
        choice["direct_budget_date"] = (
            "2026-01-13" if blocker == "different_source_date" else "2026-01-12"
        )
    relations = (
        [{"import_key": "charge:observation:direct", "row": 3, "allocation": "-100"}]
        if blocker == "existing_control"
        else []
    )
    preview = build_import_preview(
        source,
        result(source),
        snapshot(row()) if blocker == "existing_row" else snapshot(),
        rules_document=RULES,
        choices={"observation:direct": choice},
        control_relations=relations,
        free_rows=[4],
    )
    creates = [item for item in preview["proposals"] if item["action"] == "create"]
    if blocker:
        assert creates == []
        assert preview["effects"] == []
    else:
        assert len(creates) == 1
        assert creates[0]["budget_date"] == "2026-01-12"
        assert creates[0]["target_row"] == 4
        assert creates[0]["link_id"] is None
        assert preview["effects"][0]["amount"] == "-100"


@pytest.mark.parametrize(
    ("system", "description", "reason"),
    [
        ("bbva_visa", "SU PAGO EN PESOS", "card_payment"),
        ("bbva_account", "Transferencia inmediata", "own_transfer"),
    ],
)
def test_excluded_movement_is_visible_and_never_allocated(system, description, reason):
    source = covered(source_row("item", system, "-25", "2026-01-12", description))
    reviewed = result(source)
    choice = {"exclude_from_budget": reason}
    options = {"rules_document": RULES, "choices": {"observation:item": choice}}
    preview = build_import_preview(
        source, reviewed, snapshot(), free_rows=[3], **options
    )
    assert preview["summary"] == {"excluded": 1}
    assert preview["effects"] == []
    (proposal,) = preview["proposals"]
    assert proposal["target_row"] is None
    assert proposal["reason"] == reason
    choice["direct_budget_date"] = "2026-01-12"
    with pytest.raises(ValueError, match="budget exclusion"):
        build_import_preview(source, reviewed, snapshot(), **options)


def test_create_requires_manual_fields_and_exposes_source_and_wallet_evidence():
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    preview = build_import_preview(source, reviewed, snapshot(), rules_document=RULES)
    item = preview["proposals"][0]
    assert item["import_key"] == "charge:observation:bank"
    assert item["action"] == "pending"
    assert "manual_fields_required" in item["conflicts"]
    assert item["source_amount"] == "100"
    assert item["budget_amount"] == "-100"
    assert item["source_sign"] == "positive"
    assert item["wallet_components"][0]["observation_ids"] == ["mp"]
    assert item["wallet_components"][0]["amount"] == "-100"
    assert preview["effects"] == []


def test_selected_create_has_exact_effect_and_rejects_drift():
    source = pair()
    reviewed = result(source)
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    destination = snapshot()
    choices = {
        "observation:bank": {
            "category": "Food",
            "instrument": "Card",
            "cutoff": "January",
        }
    }
    preview = build_import_preview(
        source, reviewed, destination, rules_document=RULES, choices=choices
    )
    assert preview["proposals"][0]["action"] == "create"
    assert preview["effects"] == [
        {
            "currency": "ARS",
            "budget_month": "2026-01",
            "cutoff": "January",
            "amount": "-100",
        }
    ]
    verify_import_preview(
        preview, source, reviewed, destination, rules_document=RULES, choices=choices
    )
    changed = deepcopy(destination)
    changed["rows"].append(row())
    with pytest.raises(ValueError, match="stale"):
        verify_import_preview(
            preview, source, reviewed, changed, rules_document=RULES, choices=choices
        )
    changed_result = deepcopy(reviewed)
    changed_result["rules_version"] = "2.0"
    with pytest.raises(ValueError, match="stale"):
        verify_import_preview(
            preview,
            source,
            changed_result,
            destination,
            rules_document=RULES,
            choices=choices,
        )
    changed_rules = deepcopy(RULES)
    changed_rules["date_policy"]["unknown_timestamp_timezone"] = "local"
    with pytest.raises(ValueError, match="stale"):
        verify_import_preview(
            preview,
            source,
            reviewed,
            destination,
            rules_document=changed_rules,
            choices=choices,
        )


def test_existing_formula_is_visible_and_correction_stays_pending(tmp_path):
    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    destination = snapshot(row(amount="-99.98", formula="=-50-49.98"))
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    import json

    registry = json.loads(path.read_text())
    preview = build_import_preview(
        source, result(source), destination, rules_document=RULES, registry=registry
    )
    item = preview["proposals"][0]
    assert item["action"] == "pending"
    assert "manual_amount_differs" in item["conflicts"]
    assert item["existing_rows"][0]["amount"] == {
        "effective": "-99.98",
        "formula": "=-50-49.98",
    }
    assert preview["effects"] == []


def test_fractional_cent_split_is_exact_but_not_importable(tmp_path):
    import json

    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    destination = snapshot(row(3, amount="-33.333"), row(4, amount="-66.667"))
    path = tmp_path / "links.json"
    for number, amount in ((3, "-33.333"), (4, "-66.667")):
        record_historical_link(
            path,
            destination,
            charge_key="observation:bank",
            row_number=number,
            allocation=amount,
        )
    preview = build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        registry=json.loads(path.read_text()),
    )
    item = preview["proposals"][0]
    assert item["action"] == "pending"
    assert "fractional_cent_allocation" in item["conflicts"]
    assert preview["effects"] == []


def test_combined_row_correction_counts_once_and_preserves_manual_fields(tmp_path):
    import json

    from test_bank_candidates import row as observation
    from test_result import covered

    from financial_statement_sheets_sync import record_historical_link

    source = covered(
        observation("bank-a", "bbva_visa", "40", "2026-01-12", "Shop Alpha"),
        observation("bank-b", "bbva_visa", "60", "2026-01-12", "Shop Beta"),
    )
    destination = snapshot(row(amount="-99", description="Combined", formula=None))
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
        result(source),
        destination,
        rules_document=RULES,
        registry=registry,
        choices=choices,
    )
    assert len(preview["proposals"]) == 2
    assert [item["action"] for item in preview["proposals"]] == [
        "correction",
        "correction",
    ]
    assert preview["effects"] == [
        {
            "currency": "ARS",
            "budget_month": "2026-01",
            "cutoff": "January",
            "amount": "-1",
        }
    ]
    assert preview["row_effects"] == [
        {"row": 3, "current": "-99", "proposed": "-100", "difference": "-1"}
    ]
    partial = build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        registry=registry,
        choices={"observation:bank-a": {"accept_correction": True}},
    )
    assert all(item["action"] == "pending" for item in partial["proposals"])
    assert partial["effects"] == []
    invalid_choice = build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        registry=registry,
        choices={
            "observation:bank-a": {"accept_correction": "false"},
            "observation:bank-b": {"accept_correction": True},
        },
    )
    assert all(item["action"] == "pending" for item in invalid_choice["proposals"])
    assert invalid_choice["effects"] == []


def test_wallet_adjustments_are_separate_and_hold_gross_net_choice():
    from test_bank_candidates import row as observation
    from test_result import covered

    source = covered(
        observation("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha"),
        observation(
            "csv",
            "mercado_pago_transactions",
            "-100",
            "2026-01-11",
            "Shop Alpha",
            native_ids={"SOURCE_ID": "op"},
        ),
        observation(
            "payment",
            "mercado_pago_balance",
            "-100",
            "2026-01-11",
            "Pago",
            native_ids={"Operación Relacionada": "op"},
        ),
        observation(
            "discount",
            "mercado_pago_balance",
            "10",
            "2026-01-11",
            "Descuento recibido",
            native_ids={"Operación Relacionada": "op"},
        ),
    )
    reviewed = result(source)
    assert reviewed["links"]
    for link in reviewed["links"]:
        link["status"] = "confirmed_reviewed"
        link["review_context"]["budget_date"] = "2026-01-12"
    preview = build_import_preview(
        source,
        reviewed,
        snapshot(),
        rules_document=RULES,
        choices={
            "observation:bank": {
                "category": "Food",
                "instrument": "Card",
                "cutoff": "January",
            }
        },
    )
    item = preview["proposals"][0]
    assert item["action"] == "pending"
    assert "gross_net_decision_required" in item["conflicts"]
    assert {part["role"]: part["amount"] for part in item["wallet_components"]} == {
        "transaction": "-100",
        "payment": "-100",
        "discount": "10",
    }
    assert preview["effects"] == []


def test_correction_with_missing_budget_dimensions_stays_pending(tmp_path):
    import json

    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    destination = snapshot(row(amount="-99"))
    destination["rows"][0]["cells"]["G"]["effective"] = ""
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    preview = build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        registry=json.loads(path.read_text()),
        choices={"observation:bank": {"accept_correction": True}},
    )
    assert preview["proposals"][0]["action"] == "pending"
    assert "missing_budget_dimensions" in preview["proposals"][0]["conflicts"]
    assert preview["effects"] == []


def test_incomplete_source_holds_even_an_accepted_historical_link(tmp_path):
    import json

    from financial_statement_sheets_sync import record_historical_link

    source = pair()
    source.manifest["complete"] = False
    destination = snapshot(row())
    path = tmp_path / "links.json"
    record_historical_link(
        path,
        destination,
        charge_key="observation:bank",
        row_number=3,
        allocation="-100",
    )
    preview = build_import_preview(
        source,
        result(source),
        destination,
        rules_document=RULES,
        registry=json.loads(path.read_text()),
    )
    assert preview["proposals"][0]["action"] == "pending"
    assert "incomplete_source_coverage" in preview["proposals"][0]["conflicts"]


def test_confirmed_funding_signal_cannot_be_imported_as_a_second_expense():
    from test_bank_candidates import row as observation
    from test_result import covered

    source = covered(
        observation("bank-funding", "bank_account", "-25", "2026-01-12", "Funding"),
        observation(
            "wallet-inflow",
            "mercado_pago_balance",
            "25",
            "2026-01-12",
            "Ingreso de dinero",
            native_ids={"Operación Relacionada": "funding-op"},
        ),
        observation(
            "wallet-payment",
            "mercado_pago_balance",
            "-25",
            "2026-01-12",
            "Pago",
            native_ids={"Operación Relacionada": "funding-op"},
        ),
    )
    reviewed = result(source)
    assert len(reviewed["links"]) == 1
    reviewed["links"][0]["status"] = "confirmed_reviewed"
    reviewed["links"][0]["review_context"]["budget_date"] = "2026-01-12"
    preview = build_import_preview(
        source,
        reviewed,
        snapshot(),
        rules_document=RULES,
        choices={
            "observation:bank-funding": {
                "category": "Transfer",
                "instrument": "Wallet",
                "cutoff": "January",
            }
        },
    )
    assert preview["proposals"][0]["action"] == "pending"
    assert "funding_signal_not_purchase" in preview["proposals"][0]["conflicts"]
    assert preview["effects"] == []


@pytest.mark.parametrize(
    "blocker",
    [None, "same_reference", "no_control", "changed_row", "wrong_cycle", "no_review"],
)
def test_reviewed_recurring_charge_distinguishes_prior_controlled_cycle(blocker):
    first = source_row(
        "prior",
        "bbva_visa",
        "100",
        "2026-01-12",
        "Shop Alpha",
        references={"source_reference": "123"},
    )
    second = source_row(
        "new",
        "bbva_visa",
        "100",
        "2026-02-12",
        "Shop Alpha",
        references={
            "source_reference": "123" if blocker == "same_reference" else "456"
        },
    )
    source = covered(first, second)
    for month, charge in enumerate((first, second), 1):
        close = f"2026-0{month}-25"
        charge["source"]["record_type"] = "statement_transaction"
        charge["parsed"]["dates"].append({"role": "statement_close", "value": close})
        source.manifest["expected_files"][month - 1]["observed_coverage"] = [
            {"kind": "statement_cycle", "start": f"2026-0{month}-01", "end": close}
        ]
    prior = row()
    prior["cells"]["E"]["effective"] = "BBVA Visa"
    if blocker == "changed_row":
        prior["cells"]["A"]["effective"] = "2026-01-13"
    if blocker == "wrong_cycle":
        first["parsed"]["dates"][-1]["value"] = "2026-02-25"
    key = "charge:observation:prior"
    choice = {
        "direct_budget_date": "2026-02-12",
        "instrument": "BBVA Visa",
        "category": "Food",
        "cutoff": "February",
    }
    if blocker != "no_review":
        choice["distinct_prior_import"] = key
    preview = build_import_preview(
        source,
        result(source),
        snapshot(prior),
        rules_document=RULES,
        control_relations=[]
        if blocker == "no_control"
        else [{"import_key": key, "row": 3, "allocation": "-100"}],
        choices={"observation:new": choice},
        free_rows=[4],
    )
    creates = [x for x in preview["proposals"] if x["action"] == "create"]
    assert [x["target_row"] for x in creates] == ([] if blocker else [4])


@pytest.mark.parametrize(
    "blocker",
    [
        None,
        "control",
        "existing",
        "other_reference",
        "other_credit",
        "extra",
        "same_line",
        "unreviewed",
        "other_cycle",
    ],
)
def test_reviewed_statement_reversal_keeps_one_net_charge(blocker):
    records = []
    for index, amount in enumerate(["100", "100", "-100"]):
        rec = source_row(
            str(index),
            "bbva_visa",
            amount,
            "2026-01-12",
            "Shop Alpha",
            references={"source_reference": "123*" if index < 2 else "123"},
        )
        rec["source"].update(
            record_type="statement_transaction",
            file_id="file-0",
            locator=f"line:{index}",
        )
        rec["parsed"]["dates"].append(
            {"role": "statement_close", "value": "2026-01-30"}
        )
        records.append(rec)
    if blocker == "other_reference":
        records[2]["references"]["source_reference"] = "456"
    if blocker == "other_credit":
        records[2]["parsed"]["amount"] = "-90"
    if blocker == "other_cycle":
        records[2]["parsed"]["dates"][1]["value"] = "2026-02-28"
    if blocker == "same_line":
        records[2]["source"]["locator"] = "line:1"
    if blocker == "extra":
        extra = deepcopy(records[1])
        extra["observation_id"] = "extra"
        extra["source"]["locator"] = "line:3"
        records.append(extra)
    source = covered(*records)
    source.manifest["expected_files"] = source.manifest["expected_files"][:1]
    source.manifest["expected_files"][0]["observed_coverage"] = [
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    ]
    choice = {
        "direct_budget_date": "2026-01-12",
        "category": "Food",
        "instrument": "BBVA Visa",
        "cutoff": "Enero",
    }
    if blocker != "unreviewed":
        choice["reviewed_reversal"] = ["observation:1", "observation:2"]
    preview = build_import_preview(
        source,
        result(source),
        snapshot(row()) if blocker == "existing" else snapshot(),
        rules_document=RULES,
        choices={"observation:0": choice},
        free_rows=[4],
        control_relations=[
            {"row": 3, "import_key": "charge:observation:2", "allocation": "100"}
        ]
        if blocker == "control"
        else [],
    )
    if blocker:
        assert preview["effects"] == []
        assert not any(x["action"] == "create" for x in preview["proposals"])
    else:
        assert preview["summary"] == {"create": 1, "excluded": 2}
        assert preview["effects"][0]["amount"] == "-100"
        assert preview["proposals"][0]["reversal_group"] == [
            "observation:0",
            "observation:1",
            "observation:2",
        ]


@pytest.mark.parametrize(
    "blocker",
    [
        None,
        "reference",
        "line",
        "missing",
        "extra",
        "changed",
        "total",
        "choice",
        "cutoff",
    ],
)
@pytest.mark.parametrize("split", [True, False])
def test_reviewed_distinct_same_day_coupon(blocker, split):
    records = []
    for index, (name, amount) in enumerate([("prior", "100"), ("new", "17")]):
        charge = source_row(
            name,
            "bbva_visa",
            amount,
            "2026-01-12",
            "Shop Alpha",
            references={"source_reference": str(100 + index)},
        )
        charge["source"].update(
            record_type="statement_transaction",
            file_id="file-0",
            locator=f"line:{index}",
        )
        charge["parsed"]["dates"].append(
            {"role": "statement_close", "value": "2026-01-30"}
        )
        records.append(charge)
    if blocker == "reference":
        records[1]["references"]["source_reference"] = "100"
    if blocker == "line":
        records[1]["source"]["locator"] = "line:0"
    source = covered(*records)
    source.manifest["expected_files"] = source.manifest["expected_files"][:1]
    source.manifest["expected_files"][0]["observed_coverage"] = [
        {"kind": "statement_cycle", "start": "2026-01-01", "end": "2026-01-30"}
    ]
    key = "charge:observation:prior"
    rows = [row(3, amount="-60"), row(4, amount="-41" if blocker == "total" else "-40")]
    if not split:
        rows = [row(3, amount="-101" if blocker == "total" else "-100")]
    controls = []
    for r in rows:
        r["cells"]["E"]["effective"] = "BBVA Visa"
        controls.append(
            {
                "row": r["row"],
                "import_key": key,
                "allocation": r["cells"]["D"]["effective"],
            }
        )
    if blocker == "missing":
        controls.pop()
    if blocker == "extra":
        controls.append({"row": 6, "import_key": key, "allocation": "-1"})
    if blocker == "changed":
        rows[-1]["cells"]["D"]["effective"] = "-39"
    if blocker == "cutoff":
        rows[-1]["cells"]["G"]["effective"] = "February"
    choice = {
        "instrument": "BBVA Visa",
        "cutoff": "January",
        "category": "Other",
        "direct_budget_date": "2026-01-12",
    }
    if blocker != "choice":
        choice["distinct_prior_import"] = key
    preview = build_import_preview(
        source,
        result(source),
        snapshot(*rows),
        rules_document=RULES,
        choices={"observation:new": choice},
        control_relations=controls,
        free_rows=[5],
    )
    assert [
        p["target_row"] for p in preview["proposals"] if p["action"] == "create"
    ] == ([] if blocker else [5])
