"""Deterministic, read-only proposals for budget import review."""

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from re import fullmatch
from typing import Any

from .adjustment_cycles import audit_adjustments
from .budget_policy import scoped_category, unpack_choices
from .historical import (
    _decimal,
    _digest,
    _resolve_registry_row,
    _row_fingerprint,
    _verified_direct_date,
    build_historical_preview,
)
from .operations import OperationCandidate, group_operations
from .package import ReconciliationPackage
from .receipt_evidence import receipt_report

VERSION = "1.0"
BBVA_CARDS = {"bbva_visa": "BBVA Visa", "bbva_mastercard": "BBVA Mastercard"}
CARD_LABELS = {**BBVA_CARDS, "macro_visa": "Macro Visa"}
STATEMENT_CUTOFFS = frozenset(
    "Enero Febrero Marzo Abril Mayo Junio Julio Agosto "
    "Septiembre Octubre Noviembre Diciembre".split()
)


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


def _verified_cutoff(
    charge: dict[str, Any],
    choice: dict[str, Any],
    cells: dict[str, Any],
    files: dict[str, dict[str, Any]],
) -> bool:
    source = charge["provenance"][0]
    entry = files.get(source["file_id"], {})
    cycles = [
        period["end"]
        for period in entry.get("observed_coverage", [])
        if period["kind"] == "statement_cycle"
    ]
    closes = [d["value"] for d in charge["dates"] if d["role"] == "statement_close"]
    cutoff = choice["reviewed_cutoff"]
    return (
        set(choice) == {"reviewed_cutoff", "statement_close"}
        and isinstance(cutoff, str)
        and cutoff in STATEMENT_CUTOFFS
        and cutoff != cells["G"]["effective"]
        and "formula" not in cells["G"]
        and source.get("record_type") == "statement_transaction"
        and source["system"] in CARD_LABELS
        and cells["E"]["effective"] == CARD_LABELS[source["system"]]
        and cells["C"]["effective"] == charge["currency"]
        and entry.get("system") == source["system"]
        and entry.get("status") == "complete"
        and entry.get("rows_discarded") == 0
        and cycles == closes == [choice["statement_close"]]
    )


def _distinct_prior_import(
    current: dict[str, Any],
    choice: dict[str, Any],
    existing: list[dict[str, Any]],
    controls: list[dict[str, Any]],
    observations: dict[str, dict[str, Any]],
    files: dict[str, dict[str, Any]],
) -> bool:
    prior_key = choice["distinct_prior_import"]
    if not isinstance(prior_key, str) or not prior_key.startswith(
        "charge:observation:"
    ):
        return False
    prior = observations.get(prior_key.removeprefix("charge:observation:"))
    if prior is None or not existing or len(current["observation_ids"]) != 1:
        return False
    if existing[0]["date"]["effective"] == current["budget_date"]:
        source = prior["source"]
        new_source = current["provenance"][0]
        day = current["budget_date"]
        old_ref = prior["references"].get("source_reference")
        new_ref = current["references"].get("source_reference")
        numbers = {r["row"] for r in existing}
        prior_controls = [
            r for r in controls if r["row"] in numbers or r["import_key"] == prior_key
        ]
        allocations = {
            r["row"]: _decimal(r["allocation"])
            for r in prior_controls
            if r["import_key"] == prior_key
        }
        return bool(
            old_ref
            and new_ref
            and old_ref != new_ref
            and source["system"] in CARD_LABELS
            and source["system"] == new_source["system"]
            and source["file_id"] == new_source["file_id"]
            and source.get("locator")
            and new_source.get("locator")
            and source["locator"] != new_source["locator"]
            and _verified_direct_date(prior, day, files) == day
            and prior["parsed"]["description"] == current["description"]
            and prior["parsed"]["currency"] == current["currency"]
            and len(prior_controls) == len(existing) == len(numbers)
            and allocations.keys() == numbers
            and sum(allocations.values())
            == -_decimal(prior["parsed"]["amount"])
            != _decimal(current["destination_amount"])
            and all(
                r["date"]["effective"] == day
                and r["description"]["effective"] == current["description"]
                and r["currency"]["effective"] == current["currency"]
                and r["instrument"]["effective"]
                == choice.get("instrument")
                == CARD_LABELS[source["system"]]
                and r["cutoff"]["effective"] == choice.get("cutoff")
                and "formula" not in r["amount"]
                and _decimal(r["amount"]["effective"]) == allocations[r["row"]] < 0
                for r in existing
            )
        )
    if len(existing) != 1:
        return False
    row = existing[0]
    related = [
        r for r in controls if r["row"] == row["row"] or r["import_key"] == prior_key
    ]
    if (
        len(related) != 1
        or related[0]["row"] != row["row"]
        or related[0]["import_key"] != prior_key
    ):
        return False
    system = prior["source"]["system"]
    old_ref = prior["references"].get("source_reference")
    new_ref = current["references"].get("source_reference")
    old_day = row["date"]["effective"]
    closes = [
        d["value"] for d in prior["parsed"]["dates"] if d["role"] == "statement_close"
    ]
    return bool(
        old_ref
        and new_ref
        and old_ref != new_ref
        and system in CARD_LABELS
        and current["provenance"][0]["system"] == system
        and row["instrument"]["effective"]
        == choice.get("instrument")
        == CARD_LABELS[system]
        and row["currency"]["effective"]
        == prior["parsed"]["currency"]
        == current["currency"]
        and row["description"]["effective"] == prior["parsed"]["description"]
        and row["cutoff"]["effective"] != choice.get("cutoff")
        and _decimal(row["amount"]["effective"])
        == _decimal(related[0]["allocation"])
        == -_decimal(prior["parsed"]["amount"])
        == _decimal(current["destination_amount"])
        and isinstance(old_day, str)
        and _verified_direct_date(prior, old_day, files) == old_day
        and len(closes) == 1
        and closes[0] < current["budget_date"]
    )


def _reviewed_reversals(
    history: list[dict[str, Any]],
    choices: dict[str, dict[str, Any]],
    allocated_keys: set[str],
    linked: set[str],
) -> dict[str, list[str]]:
    """Keep one charge from two identical debits and one matching reversal."""
    by_key = {p["charge_key"]: p for p in history}
    groups: dict[str, list[str]] = {}
    for key, choice in choices.items():
        if not isinstance(choice, dict) or "reviewed_reversal" not in choice:
            continue
        others = choice["reviewed_reversal"]
        if (
            not isinstance(others, list)
            or len(others) != 2
            or not all(
                isinstance(k, str) and k in by_key and k not in choices for k in others
            )
            or key not in by_key
        ):
            continue
        charge, duplicate, credit = (by_key[k] for k in [key, *others])
        group = [charge, duplicate, credit]
        source = charge["provenance"][0]
        ref = str(charge["references"].get("source_reference") or "").removesuffix("*")
        if (
            not ref
            or source["system"] not in CARD_LABELS
            or choice.get("instrument") != CARD_LABELS[source["system"]]
            or not charge["budget_date"]
            or charge["budget_date"] != choice.get("direct_budget_date")
            or _decimal(charge["amount"]) != -_decimal(credit["amount"])
            or charge["reason"] != "indistinguishable_charges"
            or credit["reason"] != "unconfirmed_or_missing_budget_date"
            or set(charge["indistinguishable_observation_ids"])
            != {charge["observation_id"], duplicate["observation_id"]}
        ):
            continue
        if any(
            len(p["observation_ids"]) != 1
            or p["observation_id"] in linked
            or p["charge_key"] in groups
            or f"charge:{p['charge_key']}" in allocated_keys
            or p["accepted_rows"]
            or p["candidates"]
            or p["provenance"][0]["file_id"] != source["file_id"]
            or p["provenance"][0].get("record_type") != "statement_transaction"
            or p["dates"] != charge["dates"]
            or p["currency"] != charge["currency"]
            or p["description"] != charge["description"]
            for p in group
        ):
            continue
        locators = {p["provenance"][0].get("locator") for p in group}
        matching = {
            p["charge_key"]
            for p in history
            if p["provenance"][0]["file_id"] == source["file_id"]
            and str(p["references"].get("source_reference") or "").removesuffix("*")
            == ref
        }
        if len(locators) == 3 and all(locators) and matching == {key, *others}:
            for member in matching:
                groups[member] = [key, *others]
    return groups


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
    raw_choices = choices or {}
    choices, policy_decisions = unpack_choices(package, raw_choices)
    direct_dates = {
        key: choice["direct_budget_date"]
        for key, choice in choices.items()
        if isinstance(choice, dict)
        and isinstance(choice.get("direct_budget_date"), str)
    }
    rebates = {
        key: choice["rebate_for"]
        for key, choice in choices.items()
        if isinstance(choice, dict) and "rebate_for" in choice
    }
    reimbursements = {
        key: choice["reviewed_reimbursement"]
        for key, choice in choices.items()
        if isinstance(choice, dict) and "reviewed_reimbursement" in choice
    }
    history = build_historical_preview(
        package,
        result,
        snapshot,
        registry=registry,
        direct_budget_dates=direct_dates,
        reviewed_installments={
            key: choice["reviewed_installment"]
            for key, choice in choices.items()
            if isinstance(choice, dict) and "reviewed_installment" in choice
        },
        rebate_keys=set(rebates),
        reviewed_reimbursements=reimbursements,
    )
    controlled_keys = {relation["import_key"] for relation in (control_relations or [])}
    reversals = _reviewed_reversals(
        history["proposals"],
        choices,
        controlled_keys
        | {f"charge:{r['charge_key']}" for r in (registry or {}).get("links", [])},
        {oid for link in result["links"] for oid in link["bank_observation_ids"]},
    )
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
    duplicate_installments = {
        oid
        for series in result.get("installment_series", [])
        for oid in series.get("duplicate_observation_ids", [])
    }
    proposals = []
    observations = {entry["observation_id"]: entry for entry in package.observations}
    files = {
        entry["file_id"]: entry for entry in package.manifest.get("expected_files", [])
    }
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
        reason = historical["reason"]
        if key in reversals:
            if key == reversals[key][0]:
                action, reason = "create", "reviewed_net_charge"
            else:
                action, reason = "excluded", "offsetting_reversal"
        elif "reviewed_reversal" in choice:
            action, reason = "pending", "unverified_reversal"
        if (
            reason == "historical_candidates_need_review"
            and key in direct_dates
            and key not in rebates
            and historical["link_id"] is None
            and historical["budget_date"] == direct_dates[key]
            and "distinct_prior_import" in choice
            and _distinct_prior_import(
                historical,
                choice,
                existing,
                control_relations or [],
                observations,
                files,
            )
        ):
            action, reason = "create", "reviewed_distinct_statement_charge"
        if action == "pending":
            conflicts.append(reason)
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
        receipt = None
        if "receipt_evidence" in choice:
            receipt = receipt_report(historical, choice["receipt_evidence"])
            if choice["receipt_evidence"].get("required_for_allocation") is True and (
                receipt["status"] != "available"
                or receipt["identity"] != "reference_match"
                or receipt["amount"] != "matched"
                or receipt["limitations"]
            ):
                conflicts.append("receipt_evidence_unresolved")
                action = "pending"
        policy_outcomes: list[dict[str, Any]] = []
        if action == "create" and "exclude_from_budget" not in choice:
            choice, policy_conflict, policy_outcomes = scoped_category(
                historical, choice, policy_decisions
            )
            if policy_conflict:
                conflicts.append(policy_conflict)
                action = "pending"
        if action == "create" and duplicate_installments.intersection(
            historical["observation_ids"]
        ):
            conflicts.append("duplicate_installment_index")
            action = "pending"
        if action == "create":
            if key in direct_dates and f"charge:{key}" in controlled_keys:
                conflicts.append("existing_control_allocation")
                action = "pending"
            required: tuple[str, ...] = ("category", "instrument", "cutoff")
            if "category_allocations" in choice:
                required = ("instrument", "cutoff")
            if key in rebates or key in reimbursements:
                required = ("category", "instrument")
            if not all(
                isinstance(choice.get(field), str) and choice[field].strip()
                for field in required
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
        if "exclude_from_budget" in choice:
            exclusion = choice["exclude_from_budget"]
            if (
                exclusion not in ("card_payment", "own_transfer")
                or len(choice) != 1
                or historical["accepted_rows"]
                or f"charge:{key}" in controlled_keys
                or reason
                in {
                    "stale_or_ambiguous_historical_link",
                    "conflicting_charge_observations",
                    "indistinguishable_charges",
                }
            ):
                raise ValueError("invalid or conflicting budget exclusion")
            action = "excluded"
            reason = exclusion
            conflicts = [
                c for c in conflicts if c != "unconfirmed_or_missing_budget_date"
            ]
        proposed_cutoff = choice.get("cutoff") if action == "create" else None
        if "reviewed_cutoff" in choice:
            accepted = historical["accepted_rows"]
            if (
                action == "link"
                and not conflicts
                and len(accepted) == len(historical["observation_ids"]) == 1
                and row_charge_keys[accepted[0]["row"]] == {key}
                and not any(
                    r["row"] == accepted[0]["row"] for r in control_relations or []
                )
                and _has_budget_dimensions(
                    next(r for r in existing if r["row"] == accepted[0]["row"])
                )
                and _verified_cutoff(
                    historical, choice, rows[accepted[0]["row"]]["cells"], files
                )
            ):
                action, reason = "correction", "reviewed_statement_cutoff"
                proposed_cutoff = choice["reviewed_cutoff"]
            else:
                action = "pending"
                conflicts.append("unverified_cutoff_correction")
        proposals.append(
            {
                "import_key": f"charge:{key}",
                "charge_key": key,
                "action": action,
                "reason": reason,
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
                "cutoff": proposed_cutoff,
                "target_row": None,
            }
        )
        if policy_outcomes:
            proposals[-1]["source_category_decisions"] = policy_outcomes
        if receipt is not None:
            proposals[-1]["receipt_evidence"] = receipt
    by_key = {item["charge_key"]: item for item in proposals}
    for key, group in reversals.items():
        item = by_key[key]
        item["reversal_group"] = group
        if by_key[group[0]]["action"] != "create":
            item["action"] = "pending"
            item["conflicts"].append("unresolved_reversal")
    paired = set()
    for credit_key, purchase_key in rebates.items():
        credit = by_key.get(credit_key)
        purchase = by_key.get(purchase_key) if isinstance(purchase_key, str) else None
        if (
            not credit
            or not purchase
            or purchase_key in paired
            or credit["action"] != "create"
            or purchase["action"] != "create"
            or credit["link_id"]
            or purchase["link_id"]
            or credit_key not in direct_dates
            or purchase["instrument"]
            != BBVA_CARDS.get(purchase["provenance"][0]["system"])
            or credit["instrument"] != "BBVA Account"
            or credit["cutoff"] != ""
            or credit["currency"] != purchase["currency"]
            or credit["category"] != purchase["category"]
            or credit["budget_date"] < purchase["budget_date"]
            or not 0
            < _decimal(credit["budget_amount"])
            <= -_decimal(purchase["budget_amount"])
        ):
            raise ValueError("invalid or unresolved reviewed rebate pair")
        paired.add(purchase_key)
        credit["paired_import_key"] = purchase["import_key"]
        purchase["paired_import_key"] = credit["import_key"]
    reimbursement_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, review in reimbursements.items():
        if key not in by_key or not isinstance(review, dict):
            raise ValueError("invalid reimbursement review")
        reimbursement_groups[review["purchase_key"]].append(by_key[key])
    for purchase_key, credits in reimbursement_groups.items():
        purchase = by_key.get(purchase_key)
        if not purchase or purchase["action"] not in {"create", "link", "correction"}:
            raise ValueError("reimbursement purchase requires verified gross expense")
        if any(
            "paired_import_key" in item or "reversal_group" in item
            for item in [purchase, *credits]
        ):
            raise ValueError("overlapping reimbursement allocation")
        gross = -_decimal(purchase["budget_amount"])
        credit_total = sum(
            (_decimal(item["budget_amount"]) for item in credits), Decimal()
        )
        if gross <= 0 or credit_total > gross:
            raise ValueError("reimbursements exceed original gross expense")
        category = purchase["category"]
        if purchase["action"] in {"link", "correction"}:
            categories = {
                item["category"]["effective"] for item in purchase["existing_rows"]
            }
            category = next(iter(categories)) if len(categories) == 1 else None
        for credit in credits:
            if (
                credit["action"] not in {"create", "link", "correction"}
                or credit["currency"] != purchase["currency"]
                or _decimal(credit["budget_amount"]) <= 0
                or credit["budget_date"] is None
                or purchase["budget_date"] is None
                or credit["budget_date"] < purchase["budget_date"]
                or not category
                or (
                    credit["action"] == "create"
                    and (
                        credit["category"] != category
                        or credit["instrument"] != "BBVA Account"
                        or credit["cutoff"] != ""
                    )
                )
                or (
                    credit["action"] in {"link", "correction"}
                    and any(
                        item["category"]["effective"] != category
                        for item in credit["existing_rows"]
                    )
                )
            ):
                raise ValueError("invalid or unresolved reimbursement")
        pending_keys = [
            item["import_key"]
            for item in [purchase, *credits]
            if item["action"] in {"create", "correction"}
        ]
        for item in [purchase, *credits]:
            item["reimbursement_group"] = {
                "purchase_key": purchase["import_key"],
                "credit_keys": sorted(credit["import_key"] for credit in credits),
                "gross": str(gross),
                "credits": str(credit_total),
                "net": str(gross - credit_total),
            }
            if item["action"] in {"create", "correction"}:
                item["required_import_keys"] = sorted(pending_keys)
    for item in proposals:
        if item["action"] == "create":
            choice = choices.get(item["charge_key"], {})
            if "category_allocations" in choice:
                parts = choice["category_allocations"]
                if (
                    item["charge_key"] not in direct_dates
                    or item["link_id"]
                    or "paired_import_key" in item
                    or "reimbursement_group" in item
                    or "reversal_group" in item
                    or "category" in choice
                    or free_rows is None
                    or not isinstance(parts, dict)
                    or len(parts) < 2
                    or any(
                        not isinstance(name, str)
                        or not name
                        or name.strip() != name
                        or not isinstance(amount, str)
                        or not fullmatch(r"-[0-9]+(?:[.][0-9]{1,2})?", amount)
                        or _decimal(amount) >= 0
                        for name, amount in parts.items()
                    )
                    or sum(map(_decimal, parts.values()))
                    != _decimal(item["budget_amount"])
                ):
                    raise ValueError("invalid category allocation")
                item["category_allocations"] = [
                    {"category": name, "budget_amount": amount}
                    for name, amount in sorted(parts.items())
                ]
            if not isinstance(item["budget_date"], str):
                raise ValueError("create requires budget date")
            month = date.fromisoformat(item["budget_date"]).strftime("%Y-%m")
            effects[(item["currency"], month, item["cutoff"])] += _decimal(
                item["budget_amount"]
            )
    if free_rows is not None:
        available = iter(sorted(free_rows))
        for item in sorted(
            (item for item in proposals if item["action"] == "create"),
            key=lambda item: item["import_key"],
        ):
            if "category_allocations" in item:
                for part in item["category_allocations"]:
                    part["target_row"] = next(available, None)
                    if part["target_row"] is None:
                        raise ValueError("insufficient rows for category allocation")
                item["target_row"] = item["category_allocations"][0]["target_row"]
            else:
                item["target_row"] = next(available, None)
        if any(
            "paired_import_key" in item and item["target_row"] is None
            for item in proposals
        ):
            raise ValueError("insufficient free rows for reviewed rebate pair")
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
        month = date.fromisoformat(str(current["A"]["effective"])).strftime("%Y-%m")
        currency = str(current["C"]["effective"])
        cutoff = str(current["G"]["effective"])
        if not difference:
            new_cutoff = by_key[next(iter(present))]["cutoff"]
            if new_cutoff is not None:
                effects[(currency, month, cutoff)] -= existing_amount
                effects[(currency, month, new_cutoff)] += existing_amount
                row_effects.append(
                    {
                        "row": row_number,
                        "column": "G",
                        "current": cutoff,
                        "proposed": new_cutoff,
                    }
                )
            continue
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
            package, result, rules_document, registry, raw_choices
        ),
        "inputs_digest": _digest(
            {
                "manifest": package.manifest,
                "observations": package.observations,
                "result": result,
                "rules_document": rules_document,
                "registry": registry or {"schema_version": VERSION, "links": []},
                "choices": raw_choices,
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
    adjustment_audit = audit_adjustments(
        package, proposals, snapshot, control_relations or []
    )
    if adjustment_audit:
        preview["adjustment_audit"] = adjustment_audit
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
