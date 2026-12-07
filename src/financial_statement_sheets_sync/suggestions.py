"""Local, read-only suggestions from explicitly resolved review cases."""

import argparse
import hashlib
import json
import os
import tempfile
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _coverage_by_source(link: dict[str, Any]) -> tuple[tuple[str, bool], ...]:
    sources = {
        item["observation_id"]: item["system"] for item in link.get("provenance", ())
    }
    return tuple(
        sorted(
            (sources.get(observation_id, "unknown"), covered)
            for observation_id, covered in link["coverage"].items()
        )
    )


def _shape(case: dict[str, Any], link: dict[str, Any]) -> tuple[Any, ...]:
    context = link.get("review_context") or {}
    installment = context.get("installment")
    installment_condition = (
        None if installment is None else (installment["number"], installment["total"])
    )
    alternatives = link.get("alternatives") or {}
    return (
        case["rules_version"],
        link["relationship_type"],
        tuple(sorted(item["system"] for item in link.get("provenance", ()))),
        tuple(sorted(link["evidence"])),
        tuple(sorted(link["conflicts"])),
        _coverage_by_source(link),
        len(case["alternatives"]),
        len(alternatives.get("bank", ())),
        len(alternatives.get("operation", ())),
        installment_condition,
        "refund_or_adjustment" in link["conflicts"],
    )


def _safe_to_confirm(link: dict[str, Any], case: dict[str, Any]) -> bool:
    evidence = set(link["evidence"])
    alternatives = link.get("alternatives") or {}
    installment = (link.get("review_context") or {}).get("installment")
    observations = {
        item["observation_id"]: item
        for item in (link.get("review_context") or {}).get("observations", ())
    }
    provenance = link.get("provenance", ())
    transactions = [
        item["observation_id"]
        for item in provenance
        if item["system"] == "mercado_pago_transactions"
    ]
    banks = [
        item["observation_id"]
        for item in provenance
        if not item["system"].startswith("mercado_pago")
    ]
    try:
        valid_sign = (
            len(transactions) == 1
            and bool(banks)
            and all(
                Decimal(observations[bank]["amount"])
                * Decimal(observations[transactions[0]]["amount"])
                < 0
                for bank in banks
            )
        )
    except KeyError, InvalidOperation, TypeError:
        valid_sign = False
    return (
        len(case["alternatives"]) == 1
        and all(
            len(alternatives.get(side, (link["link_id"],))) == 1
            for side in ("bank", "operation")
        )
        and valid_sign
        and all(link["coverage"].values())
        and bool(link["coverage"])
        and not link["conflicts"]
        and (
            "amount_equal" in evidence
            or (
                installment is not None
                and {"installment_number_match", "installment_amount_relation"}
                <= evidence
            )
        )
        and (
            "exact_source_reference" in evidence
            or {"nearby_date", "merchant_overlap"} <= evidence
        )
        and (
            installment is None
            or {"installment_number_match", "installment_amount_relation"} <= evidence
        )
    )


def _current_cases(result: dict[str, Any]) -> list[dict[str, Any]]:
    if result.get("schema_version") != "1.0" or not result.get("rules_version"):
        raise ValueError("unsupported reconciliation result")
    links = {link["link_id"]: link for link in result["links"]}
    if len(links) != len(result["links"]):
        raise ValueError("duplicate link_id")
    output = []
    covered: set[str] = set()
    for side in ("bank", "operation"):
        for item in result["cases"].get(side, []):
            alternatives = sorted(set(item["alternatives"]))
            if any(link_id not in links for link_id in alternatives):
                raise ValueError("case references unknown link")
            if side == "operation" and set(alternatives) <= covered:
                continue
            output.append(
                {
                    "case_id": f"{side}:{item['subject_id']}",
                    "rules_version": result["rules_version"],
                    "alternatives": alternatives,
                    "links": [links[link_id] for link_id in alternatives],
                }
            )
            covered.update(alternatives)
    for link_id in sorted(links.keys() - covered):
        output.append(
            {
                "case_id": f"link:{link_id}",
                "rules_version": result["rules_version"],
                "alternatives": [link_id],
                "links": [links[link_id]],
            }
        )
    return output


def build_suggestions(
    result: dict[str, Any], history: dict[str, Any]
) -> dict[str, Any]:
    """Suggest only unanimous patterns with three independent human cases."""
    if history.get("schema_version") != "1.0" or not isinstance(
        history.get("cases"), list
    ):
        raise ValueError("unsupported review history")
    current = _current_cases(result)
    precedents: list[tuple[dict[str, Any], dict[str, Any], tuple[Any, ...]]] = []
    for item in history["cases"]:
        if item["action"] not in {"confirm", "separate"}:
            continue
        case = item["snapshot"]
        if (
            item["case_id"] != case["case_id"]
            or item["link_id"] not in case["alternatives"]
        ):
            raise ValueError("invalid review precedent")
        link = next(
            (link for link in case["links"] if link["link_id"] == item["link_id"]), None
        )
        if link is None:
            raise ValueError("precedent link missing from snapshot")
        precedents.append((item, link, _shape(case, link)))
    suggestions = []
    for case in current:
        for link in case["links"]:
            shape = _shape(case, link)
            matching = [(item, old) for item, old, key in precedents if key == shape]
            actions = {item["action"] for item, _ in matching}
            if len(actions) != 1:
                continue
            action = actions.pop()
            if action == "confirm" and not _safe_to_confirm(link, case):
                continue
            selected = []
            seen_cases = {case["case_id"]}
            seen_observations = set(link["observation_ids"])
            seen_participants = set(sum(link["participants"].values(), []))
            for item, old in sorted(matching, key=lambda pair: pair[0]["case_id"]):
                observations = set(old["observation_ids"])
                participants = set(sum(old["participants"].values(), []))
                if (
                    item["case_id"] in seen_cases
                    or observations & seen_observations
                    or participants & seen_participants
                ):
                    continue
                selected.append(item["case_id"])
                seen_cases.add(item["case_id"])
                seen_observations.update(observations)
                seen_participants.update(participants)
            if len(selected) >= 3:
                suggestions.append(
                    {
                        "case_id": case["case_id"],
                        "link_id": link["link_id"],
                        "action": action,
                        "precedents": selected,
                        "reason": "three independent matching decisions, none opposed",
                        "pattern": {
                            "rules_version": case["rules_version"],
                            "relationship_type": link["relationship_type"],
                            "source_systems": sorted(
                                item["system"] for item in link.get("provenance", ())
                            ),
                            "evidence": sorted(link["evidence"]),
                            "conflicts": sorted(link["conflicts"]),
                            "coverage_by_source": [
                                {"system": system, "covered": covered}
                                for system, covered in _coverage_by_source(link)
                            ],
                            "alternative_count": len(case["alternatives"]),
                            "installment": (link.get("review_context") or {}).get(
                                "installment"
                            ),
                        },
                    }
                )
    counts = Counter(item["case_id"] for item in suggestions)
    return {
        "schema_version": "1.1",
        "result_digest": hashlib.sha256(_canonical(result)).hexdigest(),
        "history_digest": hashlib.sha256(
            _canonical(sorted(history["cases"], key=lambda item: item["case_id"]))
        ).hexdigest(),
        "suggestions": sorted(
            (item for item in suggestions if counts[item["case_id"]] == 1),
            key=lambda item: (item["case_id"], item["link_id"]),
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate local review suggestions")
    parser.add_argument("result", type=Path)
    parser.add_argument("history", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    report = build_suggestions(
        json.loads(args.result.read_text(encoding="utf-8")),
        json.loads(args.history.read_text(encoding="utf-8")),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=args.output.parent, delete=False
        ) as stream:
            temporary = stream.name
            os.fchmod(stream.fileno(), 0o600)
            stream.write(_canonical(report) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, args.output)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
