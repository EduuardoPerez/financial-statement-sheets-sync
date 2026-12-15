"""Deterministic, read-only proposals for budget import review."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from .historical import (
    _decimal,
    _digest,
    _resolve_registry_row,
    _row_fingerprint,
    build_historical_preview,
)
from .operations import OperationCandidate, group_operations
from .package import ReconciliationPackage

VERSION = "1.0"


def _review_inputs_digest(
    package: ReconciliationPackage,
    result: dict[str, Any],
    rules_document: dict[str, Any],
    registry: dict[str, Any] | None,
    choices: dict[str, dict[str, Any]] | None,
) -> str:
    return _digest(
        {
            "manifest": package.manifest,
            "observations": package.observations,
            "result": result,
            "rules_document": rules_document,
            "registry": registry or {"schema_version": VERSION, "links": []},
            "choices": choices or {},
        }
    )


def _wallet_components(
    operations: dict[str, OperationCandidate], link: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if link is None:
        return []
    ids = set(link["operation_observation_ids"])
    components = []
    operation = operations[link["operation_candidate_id"]]
    for movement in operation.movements:
        if not ids.intersection(movement.observation_ids):
            continue
        components.append(
            {
                "observation_ids": list(movement.observation_ids),
                "role": movement.role,
                "amount": movement.amount,
                "currency": movement.currency,
                "identity_status": movement.identity_status,
            }
        )
    return sorted(components, key=lambda item: item["observation_ids"])


def _existing_rows(
    proposal: dict[str, Any], rows: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    numbers = sorted(
        {item["row"] for item in (*proposal["accepted_rows"], *proposal["candidates"])}
    )
    return [
        {
            "row": number,
            "fingerprint": _digest(rows[number]["cells"]),
            "date": rows[number]["cells"]["A"],
            "description": rows[number]["cells"]["B"],
            "currency": rows[number]["cells"]["C"],
            "amount": rows[number]["cells"]["D"],
            "instrument": rows[number]["cells"]["E"],
            "cutoff": rows[number]["cells"]["G"],
            "category": rows[number]["cells"]["H"],
        }
        for number in numbers
    ]


def _has_budget_dimensions(row: dict[str, Any]) -> bool:
    if not all(
        isinstance(row[field]["effective"], str) and row[field]["effective"]
        for field in ("date", "currency", "cutoff")
    ):
        return False
    try:
        date.fromisoformat(row["date"]["effective"])
    except ValueError:
        return False
    return True


def build_import_preview(
    package: ReconciliationPackage,
    result: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    rules_document: dict[str, Any],
    registry: dict[str, Any] | None = None,
    choices: dict[str, dict[str, Any]] | None = None,
    control_relations: list[dict[str, Any]] | None = None,
    free_rows: list[int] | None = None,
) -> dict[str, Any]:
    """Build a review artifact; no approval state or spreadsheet write occurs."""
    if rules_document.get("version") != result.get("rules_version"):
        raise ValueError("rules document version differs from reconciliation result")
    if free_rows is not None and (
        len(free_rows) != len(set(free_rows))
        or any(type(number) is not int or number < 3 for number in free_rows)
    ):
        raise ValueError("invalid free row inventory")
    if free_rows is not None and any(
        relation["row"] in free_rows for relation in (control_relations or [])
    ):
        raise ValueError("free row conflicts with a control relation")
    choices = choices or {}
    direct_dates = {
        key: choice["direct_budget_date"]
        for key, choice in choices.items()
        if isinstance(choice, dict)
        and isinstance(choice.get("direct_budget_date"), str)
    }
    history = build_historical_preview(
        package, result, snapshot, registry=registry, direct_budget_dates=direct_dates
    )
    controlled_keys = {relation["import_key"] for relation in (control_relations or [])}
    links = {item["link_id"]: item for item in result["links"]}
    operations = {item.candidate_id: item for item in group_operations(package)}
    rows = {item["row"]: item for item in snapshot["rows"]}
    fingerprints: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in snapshot["rows"]:
        fingerprints[_row_fingerprint(row)].append(row)
    row_allocations: dict[int, Decimal] = defaultdict(Decimal)
    row_charge_keys: dict[int, set[str]] = defaultdict(set)
    for allocation in (registry or {}).get("links", []):
        if allocation["sheet_id"] != snapshot["sheet_id"]:
            continue
        resolved = _resolve_registry_row(allocation, rows, fingerprints)
        if resolved is not None:
            row_allocations[resolved["row"]] += _decimal(allocation["allocation"])
            row_charge_keys[resolved["row"]].add(allocation["charge_key"])
    proposals = []
    effects: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    for historical in history["proposals"]:
        key = historical["charge_key"]
        choice = choices.get(key, {})
        if not isinstance(choice, dict):
            raise ValueError("invalid import choice")
        link = links.get(historical["link_id"])
        existing = _existing_rows(historical, rows)
        conflicts = []
        action = historical["action"]
        if action == "pending":
            conflicts.append(historical["reason"])
        if not package.manifest.get("complete", False):
            conflicts.append("incomplete_source_coverage")
            action = "pending"
        if action == "correction":
            accepted_numbers = {entry["row"] for entry in historical["accepted_rows"]}
            if any(
                relation["row"] in accepted_numbers
                for relation in (control_relations or [])
            ):
                conflicts.append("existing_control_allocation")
                action = "pending"
            if any(
                not _has_budget_dimensions(item)
                for item in existing
                if item["row"]
                in {accepted["row"] for accepted in historical["accepted_rows"]}
            ):
                conflicts.append("missing_budget_dimensions")
                action = "pending"
            if choice.get("accept_correction") is not True or any(
                "formula" in item["amount"]
                for item in existing
                if item["row"]
                in {accepted["row"] for accepted in historical["accepted_rows"]}
            ):
                conflicts.append("manual_amount_differs")
                action = "pending"
        if action == "create":
            if key in direct_dates and f"charge:{key}" in controlled_keys:
                conflicts.append("existing_control_allocation")
                action = "pending"
            if not all(
                isinstance(choice.get(field), str) and choice[field].strip()
                for field in ("category", "instrument", "cutoff")
            ):
                conflicts.append("manual_fields_required")
                action = "pending"
        components = _wallet_components(operations, link)
        if (
            link is not None
            and operations[link["operation_candidate_id"]].kind == "funding_signal"
        ):
            conflicts.append("funding_signal_not_purchase")
            action = "pending"
        if any(item["currency"] != historical["currency"] for item in components):
            conflicts.append("wallet_currency_conflict")
            action = "pending"
        if components and any(
            item["role"] in {"discount", "refund", "adjustment"} for item in components
        ):
            conflicts.append("gross_net_decision_required")
            action = "pending"
        amount = _decimal(historical["destination_amount"])
        if amount % Decimal("0.01") or any(
            _decimal(item["allocation"]) % Decimal("0.01")
            for item in historical["accepted_rows"]
        ):
            conflicts.append("fractional_cent_allocation")
            action = "pending"
        if action == "create":
            budget_date = historical["budget_date"]
            if not isinstance(budget_date, str):
                raise ValueError("create requires budget date")
            month = date.fromisoformat(budget_date).strftime("%Y-%m")
            effects[(historical["currency"], month, choice["cutoff"])] += amount
        proposals.append(
            {
                "import_key": f"charge:{key}",
                "charge_key": key,
                "action": action,
                "reason": historical["reason"],
                "conflicts": sorted(set(conflicts)),
                "source_amount": historical["amount"],
                "source_sign": "positive"
                if _decimal(historical["amount"]) > 0
                else "negative",
                "budget_amount": historical["destination_amount"],
                "currency": historical["currency"],
                "description": historical["description"],
                "dates": historical["dates"],
                "budget_date": historical["budget_date"],
                "installment": historical["installment"],
                "references": historical["references"],
                "provenance": historical["provenance"],
                "observation_ids": historical["observation_ids"],
                "link_id": historical["link_id"],
                "wallet_components": components,
                "candidates": historical["candidates"],
                "accepted_rows": historical["accepted_rows"],
                "existing_rows": existing,
                "category": choice.get("category") if action == "create" else None,
                "instrument": choice.get("instrument") if action == "create" else None,
                "cutoff": choice.get("cutoff") if action == "create" else None,
                "target_row": None,
            }
        )
    if free_rows is not None:
        for item, number in zip(
            sorted(
                (item for item in proposals if item["action"] == "create"),
                key=lambda item: item["import_key"],
            ),
            sorted(free_rows),
        ):
            item["target_row"] = number
    by_key = {item["charge_key"]: item for item in proposals}
    for row_number, charge_keys in row_charge_keys.items():
        if any(
            key not in by_key or by_key[key]["action"] != "correction"
            for key in charge_keys
        ):
            for key in charge_keys & by_key.keys():
                if by_key[key]["action"] == "correction":
                    by_key[key]["action"] = "pending"
                    by_key[key]["conflicts"].append("shared_row_decision_required")
    row_effects = []
    for row_number, desired in sorted(row_allocations.items()):
        current = rows[row_number]["cells"]
        present = set(by_key) & row_charge_keys[row_number]
        if not present or present != row_charge_keys[row_number]:
            continue
        if any(by_key[key]["action"] != "correction" for key in present):
            continue
        existing_amount = _decimal(current["D"]["effective"])
        difference = desired - existing_amount
        if not difference:
            continue
        month = date.fromisoformat(str(current["A"]["effective"])).strftime("%Y-%m")
        currency = str(current["C"]["effective"])
        cutoff = str(current["G"]["effective"])
        effects[(currency, month, cutoff)] += difference
        row_effects.append(
            {
                "row": row_number,
                "current": str(existing_amount),
                "proposed": str(desired),
                "difference": str(difference),
            }
        )
    rendered_effects = [
        {
            "currency": currency,
            "budget_month": month,
            "cutoff": cutoff,
            "amount": str(amount),
        }
        for (currency, month, cutoff), amount in sorted(effects.items())
    ]
    preview = {
        "schema_version": VERSION,
        "sheet_id": snapshot["sheet_id"],
        "review_inputs_digest": _review_inputs_digest(
            package, result, rules_document, registry, choices
        ),
        "inputs_digest": _digest(
            {
                "manifest": package.manifest,
                "observations": package.observations,
                "result": result,
                "rules_document": rules_document,
                "registry": registry or {"schema_version": VERSION, "links": []},
                "choices": choices,
                "snapshot": snapshot,
                "control_relations": control_relations or [],
                "free_rows": free_rows,
            }
        ),
        "control_relations_digest": _digest(control_relations or []),
        "free_rows_digest": _digest(free_rows) if free_rows is not None else None,
        "proposals": proposals,
        "effects": rendered_effects,
        "row_effects": row_effects,
        "summary": dict(sorted(Counter(item["action"] for item in proposals).items())),
    }
    preview["preview_digest"] = _digest(preview)
    return preview


def verify_import_preview(
    preview: dict[str, Any],
    package: ReconciliationPackage,
    result: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    rules_document: dict[str, Any],
    registry: dict[str, Any] | None = None,
    choices: dict[str, dict[str, Any]] | None = None,
    control_relations: list[dict[str, Any]] | None = None,
    free_rows: list[int] | None = None,
) -> None:
    """Reject an artifact if source, choices, cells, or control state drifted."""
    try:
        fresh = build_import_preview(
            package,
            result,
            snapshot,
            rules_document=rules_document,
            registry=registry,
            choices=choices,
            control_relations=control_relations,
            free_rows=free_rows,
        )
    except ValueError as exc:
        raise ValueError("stale or invalid import preview inputs") from exc
    if preview != fresh:
        raise ValueError("stale or modified import preview")
