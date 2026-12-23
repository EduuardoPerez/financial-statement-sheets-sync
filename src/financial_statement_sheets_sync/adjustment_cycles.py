"""Independent signed adjustment coverage, including zero-net pairs."""

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from .historical import _charge_key, _decimal, _destination_amount
from .package import CARD_SYSTEMS, ReconciliationPackage


def adjustment_kind(row: dict[str, Any]) -> str | None:
    explicit = row["references"].get("adjustment_type")
    if explicit in {"tax", "fee", "reversal", "refund"}:
        return explicit
    description = row["parsed"]["description"].casefold()
    for kind, pattern in (
        ("tax", r"\b(?:iva|impuesto|percepci[oó]n|iibb|tributo)\b"),
        ("fee", r"\b(?:comisi[oó]n|cargo financiero|mantenimiento|bonificaci[oó]n)\b"),
        ("reversal", r"\b(?:reversi[oó]n|anulaci[oó]n|contracargo)\b"),
        ("refund", r"\b(?:reintegro|devoluci[oó]n)\b"),
    ):
        if re.search(pattern, description):
            return kind
    return None


def audit_adjustments(
    package: ReconciliationPackage,
    proposals: list[dict[str, Any]],
    snapshot: dict[str, Any],
    control_relations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Account for every adjustment identity independently of the signed net."""
    files = {
        entry["file_id"]: entry for entry in package.manifest.get("expected_files", [])
    }
    by_key = {item["charge_key"]: item for item in proposals}
    cells = {item["row"]: item["cells"] for item in snapshot["rows"]}
    controls: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for relation in control_relations:
        controls[relation["import_key"]].append(relation)
    row_totals: dict[int, Decimal] = defaultdict(Decimal)
    for relation in control_relations:
        row_totals[relation["row"]] += _decimal(relation["allocation"])
    for proposal in proposals:
        if proposal["import_key"] not in controls:
            for allocation in proposal["accepted_rows"]:
                row_totals[allocation["row"]] += _decimal(allocation["allocation"])
    groups: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = defaultdict(
        list
    )
    seen: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in package.observations:
        system = row["source"]["system"]
        kind = adjustment_kind(row)
        if not kind or system not in CARD_SYSTEMS:
            continue
        key = _charge_key(row)
        file = files.get(row["source"]["file_id"], {})
        closes = {
            item["value"]
            for item in row["parsed"]["dates"]
            if item["role"] == "statement_close"
        }
        cycles = [
            item
            for item in file.get("observed_coverage", [])
            if item["kind"] == "statement_cycle"
        ]
        cycle = (
            cycles[0]["end"]
            if len(cycles) == 1
            and closes == {cycles[0]["end"]}
            and file.get("status") == "complete"
            and not file.get("rows_discarded")
            else "unknown"
        )
        source_ref = row["references"].get("source_reference")
        group_ref = row["references"].get("adjustment_group") or source_ref
        currency = row["parsed"]["currency"]
        signature = (system, key, cycle)
        if signature in seen:
            previous = seen[signature]
            previous["observation_ids"].append(row["observation_id"])
            if (
                previous["source_amount"] != str(row["parsed"]["amount"])
                or previous["source_reference"] != source_ref
            ):
                previous["coverage"] = "missing_or_unverified"
            continue
        group = (system, currency, cycle, kind, group_ref or key)
        expected = _destination_amount(row)
        proposal = by_key.get(key, {})
        relations = controls.get(f"charge:{key}", [])
        accepted = proposal.get("accepted_rows", [])
        allocations = relations or accepted
        accounted = sum(
            (_decimal(item["allocation"]) for item in allocations), Decimal()
        )
        verified = bool(allocations) and accounted == expected and cycle != "unknown"
        cutoff = None if cycle == "unknown" else date.fromisoformat(cycle).month
        spanish = (
            "enero febrero marzo abril mayo junio julio agosto "
            "septiembre octubre noviembre diciembre"
        ).split()
        english = (
            "january february march april may june july august "
            "september october november december"
        ).split()
        source_dates = {
            stamp["value"]
            for stamp in row["parsed"]["dates"]
            if stamp["role"] in {"posted", "purchase", "transaction"}
        }
        if proposal.get("budget_date"):
            source_dates = {proposal["budget_date"]}
        for item in allocations:
            destination = cells.get(item["row"])
            if (
                destination is None
                or destination["C"]["effective"] != currency
                or destination["A"]["effective"] not in source_dates
                or cutoff is None
                or str(destination["G"]["effective"]).casefold()
                not in {spanish[cutoff - 1], english[cutoff - 1]}
                or _decimal(destination["D"]["effective"]) != row_totals[item["row"]]
            ):
                verified = False
        member = {
            "charge_key": key,
            "observation_id": row["observation_id"],
            "observation_ids": [row["observation_id"]],
            "source_reference": source_ref,
            "source_amount": str(row["parsed"]["amount"]),
            "expected_budget_amount": str(expected),
            "allocated_amount": str(accounted),
            "coverage": "accounted" if verified else "missing_or_unverified",
            "proposal_action": proposal.get("action"),
            "allocation_rows": [item["row"] for item in allocations],
        }
        seen[signature] = member
        groups[group].append(member)
    reports = []
    for (system, currency, cycle, kind, group_ref), members in sorted(groups.items()):
        expected = sum(
            (_decimal(item["expected_budget_amount"]) for item in members), Decimal()
        )
        allocated = sum(
            (_decimal(item["allocated_amount"]) for item in members), Decimal()
        )
        missing = [
            oid
            for item in members
            if item["coverage"] != "accounted"
            for oid in item["observation_ids"]
        ]
        signs = {_decimal(item["expected_budget_amount"]) > 0 for item in members}
        reports.append(
            {
                "system": system,
                "currency": currency,
                "statement_close": cycle,
                "kind": kind,
                "group_reference": group_ref,
                "members": members,
                "source_net": str(expected),
                "allocated_net": str(allocated),
                "missing_observation_ids": missing,
                "pair_state": "offset"
                if len(signs) == 2 and expected == 0
                else "partial_offset"
                if len(signs) == 2
                else "single_side",
                "status": "pending" if missing or cycle == "unknown" else "accounted",
            }
        )
    return reports
