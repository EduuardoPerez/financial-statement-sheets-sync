"""Read-only reconciliation of bank charges with manual budget rows."""

import hashlib
import json
import os
import tempfile
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .package import ReconciliationPackage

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


def _overlap(left: str, right: str) -> bool:
    def words(value: str) -> set[str]:
        return {word for word in value.casefold().split() if len(word) > 3}

    return bool(words(left) & words(right))


def build_historical_preview(
    package: ReconciliationPackage,
    result: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    registry: dict[str, Any] | None = None,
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
    confirmed = {
        observation_id: link
        for link in result["links"]
        if link["status"] in {"confirmed_auto", "confirmed_reviewed"}
        for observation_id in link["bank_observation_ids"]
    }
    charges = [row for row in package.observations if row["observation_id"] in bank_ids]
    signatures: dict[str, list[str]] = {}
    for charge in charges:
        signature = _digest(
            {
                "system": charge["source"]["system"],
                "parsed": charge["parsed"],
                "references": charge["references"],
            }
        )
        signatures.setdefault(signature, []).append(charge["observation_id"])
    decisions: dict[str, list[dict[str, Any]]] = {}
    for item in registry["links"]:
        decisions.setdefault(item["charge_key"], []).append(item)
    proposals: list[dict[str, Any]] = []
    linked_rows: set[int] = set()
    for charge in sorted(charges, key=lambda item: item["observation_id"]):
        key = _charge_key(charge)
        link = confirmed.get(charge["observation_id"])
        amount = _decimal(charge["parsed"]["amount"])
        currency = charge["parsed"]["currency"]
        budget_date = link["review_context"].get("budget_date") if link else None
        signature = _digest(
            {
                "system": charge["source"]["system"],
                "parsed": charge["parsed"],
                "references": charge["references"],
            }
        )
        indistinguishable = sorted(signatures[signature])
        candidate_rows: list[dict[str, Any]] = []
        for row in rows:
            cells = row["cells"]
            if cells["C"]["effective"] != currency:
                continue
            row_amount = _decimal(cells["D"]["effective"])
            date_match = (
                budget_date is not None and cells["A"]["effective"] == budget_date
            )
            amount_match = row_amount == amount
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
            row = current.get(decision["row"])
            if row is None or _row_fingerprint(row) != decision["fingerprint"]:
                matches = fingerprints.get(decision["fingerprint"], [])
                if len(matches) != 1:
                    stale = True
                    continue
                row = matches[0]
            linked_rows.add(row["row"])
            resolved.append({"row": row["row"], "allocation": decision["allocation"]})
        if len(indistinguishable) > 1:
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
            elif allocated != amount:
                action, reason = "pending", "charge_allocation_incomplete"
            elif any(
                _decimal(current[item["row"]]["cells"]["D"]["effective"])
                != sum(
                    (
                        _decimal(decision["allocation"])
                        for decisions_for_charge in decisions.values()
                        for decision in decisions_for_charge
                        if decision["sheet_id"] == sheet_id
                        and decision["fingerprint"]
                        == _row_fingerprint(current[item["row"]])
                    ),
                    Decimal(),
                )
                for item in resolved
            ):
                action, reason = "correction", "manual_values_differ"
            else:
                action, reason = "link", "accepted_historical_link"
        elif link is None or not budget_date:
            action, reason = "pending", "unconfirmed_or_missing_budget_date"
        elif candidate_rows:
            action, reason = "pending", "historical_candidates_need_review"
        else:
            action, reason = "create", "confirmed_charge_without_historical_candidate"
        proposals.append(
            {
                "charge_key": key,
                "observation_id": charge["observation_id"],
                "link_id": link["link_id"] if link else None,
                "action": action,
                "reason": reason,
                "amount": str(amount),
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
                "provenance": charge["source"],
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
        links, key=lambda item: (item["charge_key"], item["sheet_id"], item["row"])
    )
    _write_json(path, registry)
