import hashlib
import json

import pytest

from financial_statement_sheets_sync.suggestions import build_suggestions, main


def link(number, *, evidence=None, conflicts=None, coverage=True, installment=None):
    return {
        "link_id": f"link:{number}",
        "relationship_type": "bank_operation",
        "participants": {"bank": [f"bank:{number}"], "operation": [f"mp:{number}"]},
        "observation_ids": [f"bank-{number}", f"mp-{number}"],
        "provenance": [
            {"system": "bbva", "observation_id": f"bank-{number}"},
            {"system": "mercado_pago_transactions", "observation_id": f"mp-{number}"},
        ],
        "evidence": evidence or ["amount_equal", "merchant_overlap", "nearby_date"],
        "conflicts": conflicts or [],
        "coverage": {f"bank-{number}": coverage, f"mp-{number}": coverage},
        "review_context": {
            "installment": dict(installment) if installment else None,
            "observations": [
                {"observation_id": f"bank-{number}", "amount": "10.00"},
                {"observation_id": f"mp-{number}", "amount": "-10.00"},
            ],
        },
        "evidence_digest": f"digest:{number}",
    }


def result(target):
    return {
        "schema_version": "1.0",
        "rules_version": "1.0",
        "source_manifest_digest": "manifest",
        "links": [target],
        "cases": {
            "bank": [
                {
                    "subject_id": target["observation_ids"][0],
                    "alternatives": [target["link_id"]],
                }
            ],
            "operation": [],
        },
    }


def precedent(item, action="confirm", *, case_id=None):
    case_id = case_id or f"bank:{item['observation_ids'][0]}"
    return {
        "case_id": case_id,
        "action": action,
        "link_id": item["link_id"],
        "snapshot": {
            "case_id": case_id,
            "rules_version": "1.0",
            "alternatives": [item["link_id"]],
            "links": [item],
        },
    }


def history(*items):
    return {"schema_version": "1.0", "cases": list(items)}


def test_three_independent_precedents_suggest_but_two_do_not():
    target = result(link("target"))
    examples = [precedent(link(i)) for i in range(3)]
    assert build_suggestions(target, history(*examples[:2]))["suggestions"] == []
    report = build_suggestions(target, history(*examples))
    assert report["suggestions"][0]["action"] == "confirm"
    assert report["suggestions"][0]["pattern"]["evidence"] == [
        "amount_equal",
        "merchant_overlap",
        "nearby_date",
    ]
    assert report["suggestions"][0]["precedents"] == [
        item["case_id"] for item in examples
    ]
    assert report == build_suggestions(target, history(*reversed(examples)))


def test_opposite_action_and_duplicate_evidence_block_suggestion():
    target = result(link("target"))
    examples = [precedent(link(i)) for i in range(3)]
    assert (
        build_suggestions(target, history(*examples, precedent(link(4), "separate")))[
            "suggestions"
        ]
        == []
    )
    copied = precedent(link(0), case_id="bank:other")
    assert (
        build_suggestions(target, history(*examples[:2], copied))["suggestions"] == []
    )


@pytest.mark.parametrize(
    "change",
    [
        {"coverage": False},
        {"evidence": ["merchant_overlap"]},
        {"conflicts": ["refund_or_adjustment"]},
        {"installment": {"number": 2, "total": 3}},
    ],
)
def test_confirmation_requires_safe_evidence_and_coverage(change):
    target = result(link("target", **change))
    examples = [precedent(link(i, **change)) for i in range(3)]
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_separation_can_be_suggested_for_matching_refund_pattern():
    target = result(link("target", conflicts=["refund_or_adjustment"]))
    examples = [
        precedent(link(i, conflicts=["refund_or_adjustment"]), "separate")
        for i in range(3)
    ]
    assert (
        build_suggestions(target, history(*examples))["suggestions"][0]["action"]
        == "separate"
    )


def test_same_sign_cannot_be_suggested_for_confirmation():
    target = result(link("target"))
    target["links"][0]["review_context"]["observations"][1]["amount"] = "10.00"
    examples = [precedent(link(i)) for i in range(3)]
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_competing_counterpart_blocks_confirmation_suggestion():
    target_link = link("target")
    target_link["alternatives"] = {
        "bank": ["link:target", "link:other"],
        "operation": ["link:target"],
    }
    target = result(target_link)
    examples = []
    for index in range(3):
        old = link(index)
        old["alternatives"] = {
            "bank": [old["link_id"], "link:other"],
            "operation": [old["link_id"]],
        }
        examples.append(precedent(old))
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_installment_condition_must_match_and_be_verified():
    installment = {"number": 2, "total": 3}
    evidence = [
        "installment",
        "installment_number_match",
        "installment_amount_relation",
        "merchant_overlap",
        "nearby_date",
    ]
    target = result(link("target", evidence=evidence, installment=installment))
    examples = [
        precedent(link(i, evidence=evidence, installment=installment)) for i in range(3)
    ]
    assert (
        build_suggestions(target, history(*examples))["suggestions"][0]["action"]
        == "confirm"
    )
    examples[0]["snapshot"]["links"][0]["review_context"]["installment"]["number"] = 1
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_installment_total_is_part_of_precedent_pattern():
    target = result(link("target", installment={"number": 2, "total": 6}))
    examples = [
        precedent(link(i, installment={"number": 2, "total": 3}), "separate")
        for i in range(3)
    ]
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_coverage_pattern_distinguishes_source_side():
    target_link = link("target", coverage=False)
    target_link["coverage"]["bank-target"] = True
    target = result(target_link)
    examples = []
    for index in range(3):
        old = link(index, coverage=False)
        old["coverage"][f"mp-{index}"] = True
        examples.append(precedent(old, "separate"))
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_rules_and_alternatives_must_match():
    target = result(link("target"))
    examples = [precedent(link(i)) for i in range(3)]
    examples[0]["snapshot"]["rules_version"] = "2.0"
    assert build_suggestions(target, history(*examples))["suggestions"] == []
    target["cases"]["bank"][0]["alternatives"].append("link:missing")
    with pytest.raises(ValueError, match="unknown link"):
        build_suggestions(target, history(*examples))


def test_ambiguous_case_does_not_emit_two_suggestions():
    first = link("target-a")
    second = link("target-b")
    target = result(first)
    target["links"].append(second)
    target["cases"]["bank"][0]["alternatives"].append(second["link_id"])
    examples = [precedent(link(i), "separate") for i in range(3)]
    for item in examples:
        item["snapshot"]["alternatives"].append("link:other")
    assert build_suggestions(target, history(*examples))["suggestions"] == []


def test_cli_writes_deterministic_report(tmp_path):
    target = tmp_path / "result.json"
    target.write_text(json.dumps(result(link("target"))))
    precedents = tmp_path / "history.json"
    precedents.write_text(json.dumps(history(*(precedent(link(i)) for i in range(3)))))
    output = tmp_path / "suggestions.json"
    assert main([str(target), str(precedents), "--output", str(output)]) == 0
    first = output.read_bytes()
    assert json.loads(first)["suggestions"][0]["action"] == "confirm"
    assert main([str(target), str(precedents), "--output", str(output)]) == 0
    assert output.read_bytes() == first


def test_report_digest_tracks_canonical_effective_history():
    target = result(link("target"))
    examples = [precedent(link(i)) for i in range(3)]
    original = build_suggestions(target, history(*examples))
    expected = hashlib.sha256(
        json.dumps(
            examples, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    assert original["schema_version"] == "1.1"
    assert original["history_digest"] == expected
    assert (
        build_suggestions(target, history(*reversed(examples)))["history_digest"]
        == expected
    )
    assert (
        build_suggestions(target, history(*examples[:2]))["history_digest"] != expected
    )
