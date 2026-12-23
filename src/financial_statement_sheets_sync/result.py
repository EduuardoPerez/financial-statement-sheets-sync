"""Versioned local reconciliation proposals and review decision projection."""

import hashlib
import json
import os
import tempfile
from collections import Counter
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .bank_candidates import _day, _installment, find_bank_candidates
from .installment_cycles import audit_installment_series
from .operations import group_operations
from .package import ReconciliationPackage

RESULT_VERSION = "1.0"


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _identity(row: dict[str, Any]) -> str:
    identity = row["source_identity"]
    if identity["status"] == "confirmed":
        return f"source:{row['source']['system']}:{identity['key']}"
    return f"observation:{row['observation_id']}"


def _covered(row: dict[str, Any], manifest: dict[str, Any]) -> bool:
    day = _day(row)
    if day is None:
        return False
    file_id = row["source"]["file_id"]
    for entry in manifest.get("expected_files", ()):
        if entry["file_id"] != file_id:
            continue
        if entry["status"] != "complete" or entry["rows_discarded"]:
            return False
        if row["source"].get("record_type") == "statement_transaction":
            closes = {
                stamp["value"]
                for stamp in row["parsed"]["dates"]
                if stamp["role"] == "statement_close"
            }
            cycles = [
                interval
                for interval in entry["observed_coverage"]
                if interval["kind"] == "statement_cycle"
            ]
            if cycles:
                return (
                    len(cycles) == 1
                    and closes == {cycles[0]["end"]}
                    and day.isoformat() <= cycles[0]["end"]
                )
        return any(
            interval["start"] <= day.isoformat() <= interval["end"]
            for interval in entry["observed_coverage"]
        )
    return False


def _budget_date(
    transaction: dict[str, Any] | None,
    installment: tuple[int, int] | None,
    rules_document: dict[str, Any] | None,
) -> str | None:
    policy = (rules_document or {}).get("date_policy", {})
    if (
        not installment
        or transaction is None
        or policy.get("installment_one") != "verified_purchase_date"
        or policy.get("later_installments")
        != "purchase_month_first_day_shifted_by_number_minus_one"
    ):
        return None
    purchase_dates = [
        item["value"]
        for item in transaction["parsed"]["dates"]
        if item["role"] == "purchase"
    ]
    if len(purchase_dates) != 1:
        return None
    try:
        purchase = date.fromisoformat(purchase_dates[0])
    except ValueError:
        return None
    number = installment[0]
    if number == 1:
        return purchase.isoformat()
    month_index = purchase.year * 12 + purchase.month - 1 + number - 1
    return date(month_index // 12, month_index % 12 + 1, 1).isoformat()


def build_reconciliation_result(
    package: ReconciliationPackage,
    *,
    rules_version: str,
    rules_document: dict[str, Any] | None = None,
    decisions: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Project source candidates into stable local links and reviewable cases."""
    if not rules_version:
        raise ValueError("rules_version is required")
    auto_rules = (rules_document or {}).get("auto_confirmation", {})
    rules_current = (
        rules_version == "1.0"
        and (rules_document or {}).get("version") == rules_version
        and auto_rules.get("unique_both_sides") is True
        and auto_rules.get("valid_sign") is True
        and auto_rules.get("no_conflicts") is True
        and auto_rules.get("case_coverage_verified") is True
        and auto_rules.get("exact_reference") == "exact_source_reference"
        and auto_rules.get("fallback_evidence")
        == ["amount_compatible", "merchant_overlap", "nearby_date"]
        and auto_rules.get("installment_evidence")
        == ["installment_number_match", "installment_amount_relation"]
    )
    candidates = find_bank_candidates(package)
    records = {row["observation_id"]: row for row in package.observations}
    operations = {item.candidate_id: item for item in group_operations(package)}
    bank_counts = Counter(link.bank_observation_ids for link in candidates.links)
    operation_counts = Counter(link.operation_candidate_id for link in candidates.links)
    by_candidate: dict[tuple[tuple[str, ...], str], str] = {}
    links: list[dict[str, Any]] = []
    decision_items = list(decisions)
    decision_map = {item["link_id"]: item for item in decision_items}
    for candidate in candidates.links:
        rows = [
            records[name]
            for name in (
                *candidate.bank_observation_ids,
                *candidate.operation_observation_ids,
            )
        ]
        operation = operations[candidate.operation_candidate_id]
        bank_participants = sorted(
            {_identity(records[name]) for name in candidate.bank_observation_ids}
        )
        operation_participants = sorted(
            {_identity(records[name]) for name in candidate.operation_observation_ids}
        )
        participants = {"bank": bank_participants, "operation": operation_participants}
        link_id = "link:" + _digest(
            {"type": "bank_operation", "participants": participants}
        )
        by_candidate[
            (candidate.bank_observation_ids, candidate.operation_candidate_id)
        ] = link_id
        coverage = {
            row["observation_id"]: _covered(row, package.manifest) for row in rows
        }
        evidence = set(candidate.evidence)
        installment = _installment(records[candidate.bank_observation_ids[0]])
        transaction = next(
            (
                records[name]
                for name in candidate.operation_observation_ids
                if records[name]["source"]["system"] == "mercado_pago_transactions"
            ),
            None,
        )
        if installment and transaction and _installment(transaction) == installment:
            evidence.add("installment_number_match")
        if installment and "installment_total_equal" in evidence:
            evidence.add("installment_amount_relation")
        evidence_digest = _digest(
            {
                "participants": participants,
                "observations": sorted(rows, key=lambda row: row["observation_id"]),
                "evidence": sorted(evidence),
                "conflicts": candidate.conflicts,
                "coverage": coverage,
            }
        )
        unique = (
            bank_counts[candidate.bank_observation_ids] == 1
            and operation_counts[candidate.operation_candidate_id] == 1
        )
        sign_valid = transaction is not None and (
            Decimal(records[candidate.bank_observation_ids[0]]["parsed"]["amount"])
            * Decimal(transaction["parsed"]["amount"])
            < 0
        )
        installment_verified = {
            "installment_number_match",
            "installment_amount_relation",
        } <= evidence
        amount_compatible = "amount_equal" in evidence or installment_verified
        if not all(coverage.values()):
            status = "pending_coverage"
        elif candidate.conflicts or not unique:
            status = "pending_review"
        elif (
            rules_current
            and sign_valid
            and amount_compatible
            and operation.kind == "source_operation"
            and ("installment" not in evidence or installment_verified)
            and (
                "exact_source_reference" in evidence
                or {"nearby_date", "merchant_overlap"} <= evidence
            )
        ):
            status = "confirmed_auto"
        else:
            status = "pending_review"
        observation_ids = sorted(row["observation_id"] for row in rows)
        links.append(
            {
                "link_id": link_id,
                "relationship_type": "bank_operation",
                "participants": participants,
                "bank_observation_ids": list(candidate.bank_observation_ids),
                "operation_candidate_id": candidate.operation_candidate_id,
                "operation_observation_ids": list(candidate.operation_observation_ids),
                "observation_ids": observation_ids,
                "provenance": [
                    {
                        "observation_id": row["observation_id"],
                        "system": row["source"]["system"],
                        "file_id": row["source"]["file_id"],
                        "locator": row["source"].get("locator"),
                        "source_identity": row["source_identity"],
                    }
                    for row in sorted(rows, key=lambda item: item["observation_id"])
                ],
                "review_context": {
                    "observations": [
                        {
                            "observation_id": row["observation_id"],
                            "amount": row["parsed"]["amount"],
                            "currency": row["parsed"]["currency"],
                            "description": row["parsed"]["description"],
                            "dates": row["parsed"]["dates"],
                        }
                        for row in sorted(rows, key=lambda item: item["observation_id"])
                    ],
                    "installment": (
                        {"number": installment[0], "total": installment[1]}
                        if installment
                        else None
                    ),
                    "installment_number": installment[0] if installment else None,
                    "budget_date": _budget_date(
                        transaction, installment, rules_document
                    ),
                },
                "evidence": sorted(evidence),
                "conflicts": list(candidate.conflicts),
                "coverage": coverage,
                "evidence_digest": evidence_digest,
                "status": status,
                "decision": None,
            }
        )
    unique_links: dict[str, dict[str, Any]] = {}
    for link in links:
        prior = unique_links.get(link["link_id"])
        if prior is None:
            unique_links[link["link_id"]] = link
            continue
        for field in ("observation_ids", "operation_observation_ids"):
            prior[field] = sorted(set(prior[field]) | set(link[field]))
        prior["provenance"] = sorted(
            {
                item["observation_id"]: item
                for item in (*prior["provenance"], *link["provenance"])
            }.values(),
            key=lambda item: item["observation_id"],
        )
        prior["review_context"]["observations"] = sorted(
            {
                item["observation_id"]: item
                for item in (
                    *prior["review_context"]["observations"],
                    *link["review_context"]["observations"],
                )
            }.values(),
            key=lambda item: item["observation_id"],
        )
        prior["evidence"] = sorted(set(prior["evidence"]) | set(link["evidence"]))
        prior["conflicts"] = sorted(
            set(prior["conflicts"])
            | set(link["conflicts"])
            | {"duplicate_relationship_identity"}
        )
        prior["coverage"].update(link["coverage"])
        prior["evidence_digest"] = _digest(
            sorted((prior["evidence_digest"], link["evidence_digest"]))
        )
        prior["status"] = "pending_re_review" if prior["decision"] else "pending_review"
    links = sorted(unique_links.values(), key=lambda item: item["link_id"])
    bank_alternatives: dict[tuple[str, ...], set[str]] = {}
    operation_alternatives: dict[str, set[str]] = {}
    for link in links:
        bank_alternatives.setdefault(tuple(link["bank_observation_ids"]), set()).add(
            link["link_id"]
        )
        operation_alternatives.setdefault(link["operation_candidate_id"], set()).add(
            link["link_id"]
        )
    for link in links:
        alternatives = {
            "bank": sorted(bank_alternatives[tuple(link["bank_observation_ids"])]),
            "operation": sorted(operation_alternatives[link["operation_candidate_id"]]),
        }
        link["alternatives"] = alternatives
        link["evidence_digest"] = _digest(
            {"evidence_digest": link["evidence_digest"], "alternatives": alternatives}
        )
        decision = decision_map.get(link["link_id"])
        if decision is None:
            if any(
                item.get("link_id") != link["link_id"]
                and set(item.get("observation_ids", ())) & set(link["observation_ids"])
                for item in decision_items
            ):
                link["status"] = "pending_re_review"
            continue
        link["decision"] = decision.get("action")
        if (
            decision.get("evidence_digest") != link["evidence_digest"]
            or decision.get("rules_version") != rules_version
        ):
            link["status"] = "pending_re_review"
        elif decision.get("action") == "confirm":
            link["status"] = "confirmed_reviewed"
        elif decision.get("action") == "separate":
            link["status"] = "separated_reviewed"
        elif decision.get("action") == "pending":
            link["status"] = "pending_review"

    def cases(items: tuple[Any, ...]) -> list[dict[str, Any]]:
        return [
            {
                "subject_id": case.subject_id,
                "alternatives": sorted(
                    {
                        by_candidate[
                            (link.bank_observation_ids, link.operation_candidate_id)
                        ]
                        for link in case.alternatives
                    }
                ),
                "status": case.status,
            }
            for case in items
        ]

    return {
        "schema_version": RESULT_VERSION,
        "source_schema_version": package.manifest.get("schema_version", "1.0"),
        "source_digest": package.manifest.get("movements", {}).get("sha256"),
        "source_manifest_digest": _digest(package.manifest),
        "rules_version": rules_version,
        "source_complete": package.manifest.get("complete", False),
        "links": links,
        "cases": {
            "bank": cases(candidates.bank_cases),
            "operation": cases(candidates.operation_cases),
        },
        "summary": dict(sorted(Counter(link["status"] for link in links).items())),
        **(
            {"installment_series": series}
            if (series := audit_installment_series(package))
            else {}
        ),
    }


def write_reconciliation_result(result: dict[str, Any], destination: Path) -> None:
    """Replace a local result atomically with deterministic UTF-8 JSON."""
    payload = _canonical(result) + b"\n"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, delete=False
        ) as stream:
            temporary = stream.name
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
