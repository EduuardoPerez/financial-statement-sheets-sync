"""Read-only reconciliation of bank charges with manual budget rows."""

import fcntl
import hashlib
import json
import os
import tempfile
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .installment_cycles import verified_installment_date
from .package import CARD_SYSTEMS, ReconciliationPackage

INPUT_COLUMNS = ("A", "B", "C", "D", "E", "G", "H")
VERSION = "1.0"


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _decimal(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"invalid amount: {value!r}") from exc
    if not number.is_finite():
        raise ValueError("amount must be finite")
    return number


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(_canonical(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def load_historical_snapshot(path: Path) -> dict[str, Any]:
    """Load a local snapshot without contacting or changing the spreadsheet."""
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("schema_version") != VERSION:
        raise ValueError("unsupported historical snapshot version")
    if not isinstance(snapshot.get("sheet_id"), str) or not snapshot["sheet_id"]:
        raise ValueError("sheet_id is required")
    rows = snapshot.get("rows")
    if not isinstance(rows, list):
        raise ValueError("rows must be a list")
    seen: set[int] = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("row")) is not int
            or row["row"] < 3
        ):
            raise ValueError("invalid historical row number")
        if row["row"] in seen:
            raise ValueError("duplicate historical row number")
        seen.add(row["row"])
        cells = row.get("cells")
        if not isinstance(cells, dict) or set(cells) != set(INPUT_COLUMNS):
            raise ValueError("historical row must contain A:E and G:H")
        for cell in cells.values():
            if not isinstance(cell, dict) or "effective" not in cell:
                raise ValueError("each cell needs an effective value")
            if "formula" in cell and not isinstance(cell["formula"], str):
                raise ValueError("formula must be text")
        _decimal(cells["D"]["effective"])
        if cells["A"]["effective"]:
            date.fromisoformat(str(cells["A"]["effective"]))
    return snapshot


def _row_fingerprint(row: dict[str, Any]) -> str:
    return _digest(row["cells"])


def _charge_key(row: dict[str, Any]) -> str:
    identity = row["source_identity"]
    if identity["status"] == "confirmed":
        return f"source:{row['source']['system']}:{identity['key']}"
    return f"observation:{row['observation_id']}"


def _destination_amount(row: dict[str, Any]) -> Decimal:
    amount = _decimal(row["parsed"]["amount"])
    return -amount if row["source"]["system"] in CARD_SYSTEMS else amount


def _resolve_registry_row(
    item: dict[str, Any],
    current: dict[int, dict[str, Any]],
    fingerprints: dict[str, list[dict[str, Any]]],
) -> dict[str, Any] | None:
    row = current.get(item["row"])
    if row is not None and _row_fingerprint(row) == item["fingerprint"]:
        return row
    matches = fingerprints.get(item["fingerprint"], [])
    return matches[0] if len(matches) == 1 else None


def _overlap(left: str, right: str) -> bool:
    def words(value: str) -> set[str]:
        return {
            word.rstrip(":")
            for word in value.casefold().split()
            if len(word.rstrip(":")) > 3
        }

    return bool(words(left) & words(right))


def _verified_direct_date(
    charge: dict[str, Any],
    reviewed_date: str,
    files: dict[str, dict[str, Any]],
    *,
    rebate: bool = False,
    reimbursement: dict[str, Any] | None = None,
) -> str | None:
    source = charge["source"]
    parsed = charge["parsed"]
    if reimbursement is not None:
        if (
            source["system"] != "bbva_account"
            or source.get("record_type") != "export_transaction"
            or _decimal(parsed["amount"]) <= 0
            or charge["source_identity"]["status"] != "confirmed"
            or reimbursement.get("relationship") != "third_party"
            or not reimbursement.get("payer_reference")
            or charge["references"].get("payer_reference")
            != reimbursement["payer_reference"]
            or charge["references"].get("counterparty_type") == "self"
        ):
            return None
    elif rebate:
        if (
            source["system"] != "bbva_account"
            or source.get("record_type") != "export_transaction"
            or _decimal(parsed["amount"]) <= 0
            or not parsed["description"].upper().startswith("REINTEGRO PROMO BBVA.")
        ):
            return None
    elif (
        source["system"] not in CARD_SYSTEMS
        or source.get("record_type") != "statement_transaction"
        or _decimal(parsed["amount"]) <= 0
        or {"Cuota", "installment_number"} & charge["references"].keys()
    ):
        return None
    try:
        if date.fromisoformat(reviewed_date).isoformat() != reviewed_date:
            return None
    except ValueError:
        return None
    if not any(
        stamp["role"] in {"posted", "purchase", "transaction"}
        and stamp["value"] == reviewed_date
        for stamp in parsed["dates"]
    ):
        return None
    entry = files.get(source["file_id"], {})
    if entry.get("system") != source["system"] or entry.get("status") != "complete":
        return None
    if rebate or reimbursement is not None:
        return reviewed_date
    closes = {
        stamp["value"]
        for stamp in parsed["dates"]
        if stamp["role"] == "statement_close"
    }
    if any(
        interval["kind"] == "statement_cycle"
        and interval["end"] in closes
        and interval["start"] <= reviewed_date <= interval["end"]
        for interval in entry.get("observed_coverage", [])
    ):
        return reviewed_date
    return None


def build_historical_preview(
    package: ReconciliationPackage,
    result: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    registry: dict[str, Any] | None = None,
    direct_budget_dates: dict[str, str] | None = None,
    reviewed_installments: dict[str, dict[str, Any]] | None = None,
    reviewed_reimbursements: dict[str, dict[str, Any]] | None = None,
    rebate_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Propose historical actions; never change rows or accept candidate links."""
    if (
        snapshot.get("schema_version") != VERSION
        or result.get("schema_version") != VERSION
    ):
        raise ValueError("unsupported input version")
    sheet_id = snapshot.get("sheet_id")
    if not isinstance(sheet_id, str) or not sheet_id:
        raise ValueError("sheet_id is required")
    rows = snapshot.get("rows")
    if not isinstance(rows, list):
        raise ValueError("rows must be a list")
    if result.get("source_digest") != package.manifest.get("movements", {}).get(
        "sha256"
    ):
        raise ValueError("reconciliation result belongs to a different package")
    if result.get("source_manifest_digest") != _digest(package.manifest):
        raise ValueError("source manifest changed after reconciliation")
    registry = registry or {"schema_version": VERSION, "links": []}
    if registry.get("schema_version") != VERSION or not isinstance(
        registry.get("links"), list
    ):
        raise ValueError("invalid historical registry")
    current = {row["row"]: row for row in rows}
    fingerprints: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        fingerprints.setdefault(_row_fingerprint(row), []).append(row)
    bank_ids = {
        observation_id
        for link in result["links"]
        for observation_id in link["bank_observation_ids"]
    } | {
        case["subject_id"]
        for case in result["cases"]["bank"]
        if case["subject_id"] in {r["observation_id"] for r in package.observations}
    }
    direct_budget_dates = direct_budget_dates or {}
    linked_ids = {
        observation_id
        for link in result["links"]
        for observation_id in link["bank_observation_ids"]
    }
    files = {
        item["file_id"]: item for item in package.manifest.get("expected_files", [])
    }
    confirmed: dict[str, list[dict[str, Any]]] = {}
    for link in result["links"]:
        if link["status"] not in {"confirmed_auto", "confirmed_reviewed"}:
            continue
        for observation_id in link["bank_observation_ids"]:
            confirmed.setdefault(observation_id, []).append(link)
    selected_charge_keys = {
        _charge_key(row)
        for row in package.observations
        if row["observation_id"] in bank_ids or _charge_key(row) in direct_budget_dates
    }
    charges = [
        row
        for row in package.observations
        if not row["source"]["system"].startswith("mercado_pago")
        and _charge_key(row) in selected_charge_keys
    ]
    charge_groups: dict[str, list[dict[str, Any]]] = {}
    for charge in charges:
        charge_groups.setdefault(_charge_key(charge), []).append(charge)
    signatures: dict[str, list[str]] = {}
    group_signatures: dict[str, set[str]] = {}
    for key, grouped_charges in charge_groups.items():
        group_signatures[key] = set()
        for charge in grouped_charges:
            signature = _digest(
                {
                    "system": charge["source"]["system"],
                    "parsed": charge["parsed"],
                    "references": charge["references"],
                }
            )
            group_signatures[key].add(signature)
            signatures.setdefault(signature, []).append(key)
    decisions: dict[str, list[dict[str, Any]]] = {}
    for item in registry["links"]:
        decisions.setdefault(item["charge_key"], []).append(item)
    allocation_totals: dict[int, Decimal] = {}
    for item in registry["links"]:
        if item["sheet_id"] != sheet_id:
            continue
        resolved_row = _resolve_registry_row(item, current, fingerprints)
        if resolved_row is not None:
            row_number = resolved_row["row"]
            allocation_totals[row_number] = allocation_totals.get(
                row_number, Decimal()
            ) + _decimal(item["allocation"])
    proposals: list[dict[str, Any]] = []
    linked_rows: set[int] = set()
    for key, grouped_charges in sorted(charge_groups.items()):
        grouped_charges = sorted(
            grouped_charges, key=lambda item: item["observation_id"]
        )
        charge = grouped_charges[0]
        group_links = {
            link["link_id"]: link
            for item in grouped_charges
            for link in confirmed.get(item["observation_id"], [])
        }
        link = next(iter(group_links.values())) if len(group_links) == 1 else None
        amount = _decimal(charge["parsed"]["amount"])
        destination_amount = _destination_amount(charge)
        currency = charge["parsed"]["currency"]
        budget_date = link["review_context"].get("budget_date") if link else None
        direct_date = None
        if (
            key in direct_budget_dates
            and (len(grouped_charges) == 1 or key in (reviewed_reimbursements or {}))
            and not any(
                item["observation_id"] in linked_ids for item in grouped_charges
            )
            and package.manifest.get("complete") is True
        ):
            if key in (reviewed_installments or {}):
                assert reviewed_installments is not None
                direct_date = verified_installment_date(
                    charge, reviewed_installments[key], files
                )
                if direct_date != direct_budget_dates[key]:
                    direct_date = None
            else:
                direct_date = _verified_direct_date(
                    charge,
                    direct_budget_dates[key],
                    files,
                    rebate=key in (rebate_keys or set()),
                    reimbursement=(reviewed_reimbursements or {}).get(key),
                )
            if key in (reviewed_reimbursements or {}) and any(
                _verified_direct_date(
                    item,
                    direct_budget_dates[key],
                    files,
                    reimbursement=(reviewed_reimbursements or {}).get(key),
                )
                != direct_date
                for item in grouped_charges
            ):
                direct_date = None
            budget_date = direct_date
        indistinguishable_keys = {
            matching_key
            for signature in group_signatures[key]
            for matching_key in signatures[signature]
        }
        indistinguishable = sorted(
            item["observation_id"]
            for matching_key in indistinguishable_keys
            for item in charge_groups[matching_key]
        )
        candidate_rows: list[dict[str, Any]] = []
        for row in rows:
            cells = row["cells"]
            if cells["C"]["effective"] != currency:
                continue
            row_amount = _decimal(cells["D"]["effective"])
            date_match = (
                budget_date is not None and cells["A"]["effective"] == budget_date
            )
            amount_match = row_amount == destination_amount
            description_match = _overlap(
                str(cells["B"]["effective"]), charge["parsed"]["description"]
            )
            if (date_match and amount_match) or (
                description_match and (date_match or amount_match)
            ):
                candidate_rows.append(
                    {
                        "row": row["row"],
                        "fingerprint": _row_fingerprint(row),
                        "evidence": [
                            name
                            for name, yes in (
                                ("budget_date", date_match),
                                ("amount_equal", amount_match),
                                ("description_overlap", description_match),
                            )
                            if yes
                        ],
                    }
                )
        accepted = decisions.get(key, [])
        resolved: list[dict[str, Any]] = []
        stale = False
        for decision in accepted:
            if decision["sheet_id"] != sheet_id:
                stale = True
                continue
            row = _resolve_registry_row(decision, current, fingerprints)
            if row is None:
                stale = True
                continue
            linked_rows.add(row["row"])
            resolved.append({"row": row["row"], "allocation": decision["allocation"]})
        if len(group_signatures[key]) > 1 or len(group_links) > 1:
            action, reason = "pending", "conflicting_charge_observations"
        elif len(indistinguishable_keys) > 1:
            action, reason = "pending", "indistinguishable_charges"
        elif stale:
            action = "pending"
            reason = "stale_or_ambiguous_historical_link"
        elif resolved:
            allocated = sum(
                (_decimal(item["allocation"]) for item in resolved), Decimal()
            )
            if abs(allocated) > abs(amount):
                action, reason = "pending", "allocation_exceeds_charge"
            elif allocated != destination_amount:
                action, reason = "pending", "charge_allocation_incomplete"
            elif any(
                _decimal(current[item["row"]]["cells"]["D"]["effective"])
                != allocation_totals.get(item["row"], Decimal())
                for item in resolved
            ):
                action, reason = "correction", "manual_values_differ"
            else:
                action, reason = "link", "accepted_historical_link"
        elif not budget_date:
            action, reason = "pending", "unconfirmed_or_missing_budget_date"
        elif candidate_rows:
            action, reason = "pending", "historical_candidates_need_review"
        elif direct_date:
            action, reason = (
                "create",
                "reviewed_direct_charge_without_historical_candidate",
            )
        else:
            action, reason = "create", "confirmed_charge_without_historical_candidate"
        proposals.append(
            {
                "charge_key": key,
                "observation_id": charge["observation_id"],
                "observation_ids": [item["observation_id"] for item in grouped_charges],
                "link_id": link["link_id"] if link else None,
                "action": action,
                "reason": reason,
                "amount": str(amount),
                "destination_amount": str(destination_amount),
                "currency": currency,
                "description": charge["parsed"]["description"],
                "dates": charge["parsed"]["dates"],
                "references": charge["references"],
                "installment": link["review_context"].get("installment")
                if link
                else None,
                "budget_date": budget_date,
                "indistinguishable_observation_ids": indistinguishable,
                "candidates": candidate_rows,
                "accepted_rows": resolved,
                "provenance": [item["source"] for item in grouped_charges],
            }
        )
    counts = Counter(proposal["action"] for proposal in proposals)
    return {
        "schema_version": VERSION,
        "sheet_id": sheet_id,
        "source_digest": result["source_digest"],
        "proposals": proposals,
        "manual_only_rows": sorted(set(current) - linked_rows),
        "summary": dict(sorted(counts.items())),
    }


def record_historical_link(
    path: Path,
    snapshot: dict[str, Any],
    *,
    charge_key: str,
    row_number: int,
    allocation: str,
) -> None:
    """Persist an explicit reviewer allocation without editing the sheet."""
    if not charge_key or not isinstance(charge_key, str):
        raise ValueError("charge_key is required")
    row = next((item for item in snapshot["rows"] if item["row"] == row_number), None)
    if row is None:
        raise ValueError("historical row not found")
    amount = _decimal(allocation)
    if amount == 0:
        raise ValueError("allocation must be nonzero")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        registry: dict[str, Any] = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists()
            else {"schema_version": VERSION, "links": []}
        )
        if registry.get("schema_version") != VERSION or not isinstance(
            registry.get("links"), list
        ):
            raise ValueError("invalid historical registry")
        entry = {
            "charge_key": charge_key,
            "sheet_id": snapshot["sheet_id"],
            "row": row_number,
            "fingerprint": _row_fingerprint(row),
            "allocation": str(amount),
        }
        links = [
            item
            for item in registry["links"]
            if not (
                item["charge_key"] == charge_key
                and item["sheet_id"] == snapshot["sheet_id"]
                and item["row"] == row_number
            )
        ]
        links.append(entry)
        registry["links"] = sorted(
            links,
            key=lambda item: (item["charge_key"], item["sheet_id"], item["row"]),
        )
        _write_json(path, registry)
