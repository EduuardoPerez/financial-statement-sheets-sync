"""Independent installment cycle evidence and reviewed date validation."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

from .bank_candidates import _installment
from .package import CARD_SYSTEMS, ReconciliationPackage


def verified_installment_date(
    charge: dict[str, Any],
    review: dict[str, Any],
    files: dict[str, dict[str, Any]],
) -> str | None:
    installment = _installment(charge)
    source = charge["source"]
    if (
        not installment
        or source["system"] not in CARD_SYSTEMS
        or source.get("record_type") != "statement_transaction"
        or Decimal(charge["parsed"]["amount"]) <= 0
        or review.keys() != {"purchase_date", "statement_close", "number", "total"}
        or (review["number"], review["total"]) != installment
    ):
        return None
    stamps = charge["parsed"]["dates"]
    purchases = {stamp["value"] for stamp in stamps if stamp["role"] == "purchase"}
    closes = {stamp["value"] for stamp in stamps if stamp["role"] == "statement_close"}
    if purchases != {review["purchase_date"]} or closes != {review["statement_close"]}:
        return None
    entry = files.get(source["file_id"], {})
    cycles = [
        interval
        for interval in entry.get("observed_coverage", [])
        if interval["kind"] == "statement_cycle"
    ]
    if (
        entry.get("system") != source["system"]
        or entry.get("status") != "complete"
        or entry.get("rows_discarded")
        or len(cycles) != 1
        or cycles[0]["end"] != review["statement_close"]
    ):
        return None
    try:
        purchase = date.fromisoformat(review["purchase_date"])
        close = date.fromisoformat(review["statement_close"])
        cycle_start = date.fromisoformat(cycles[0]["start"])
        postings = [
            date.fromisoformat(stamp["value"])
            for stamp in stamps
            if stamp["role"] == "posted"
        ]
        if purchase > close or any(not cycle_start <= day <= close for day in postings):
            return None
        number = installment[0]
        if number == 1:
            return purchase.isoformat()
        index = purchase.year * 12 + purchase.month - 1 + number - 1
        return date(index // 12, index % 12 + 1, 1).isoformat()
    except ValueError, TypeError:
        return None


def audit_installment_series(package: ReconciliationPackage) -> list[dict[str, Any]]:
    """Report observed gaps and duplicate indexes only for explicit purchase refs."""
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in package.observations:
        installment = _installment(row)
        if row["source"]["system"] not in CARD_SYSTEMS or not installment:
            continue
        reference = row["references"].get("purchase_id")
        if not reference:
            continue
        groups[(row["source"]["system"], row["parsed"]["currency"], reference)].append(
            row
        )
    reports = []
    for (system, currency, reference), rows in sorted(groups.items()):
        indexes: dict[int, set[str]] = defaultdict(set)
        totals = set()
        purchase_totals = set()
        observation_indexes: dict[int, list[str]] = defaultdict(list)
        amounts: dict[str, Decimal] = {}
        for row in rows:
            parsed = _installment(row)
            assert parsed is not None
            number, total = parsed
            totals.add(total)
            if row["references"].get("purchase_total"):
                purchase_totals.add(Decimal(row["references"]["purchase_total"]))
            identity = row["source_identity"]
            key = (
                identity["key"]
                if identity["status"] == "confirmed"
                else row["observation_id"]
            )
            indexes[number].add(key)
            observation_indexes[number].append(row["observation_id"])
            amounts[key] = Decimal(row["parsed"]["amount"])
        missing = sorted(set(range(min(indexes), max(indexes) + 1)) - indexes.keys())
        duplicate = sorted(number for number, keys in indexes.items() if len(keys) > 1)
        complete = (
            len(totals) == 1
            and set(indexes) == set(range(1, next(iter(totals)) + 1))
            and not duplicate
        )
        residual = (
            next(iter(purchase_totals)) - sum(amounts.values(), Decimal())
            if complete and len(purchase_totals) == 1
            else None
        )
        reports.append(
            {
                "system": system,
                "currency": currency,
                "purchase_reference": reference,
                "observed_numbers": sorted(indexes),
                "missing_between_observed": missing,
                "duplicate_numbers": duplicate,
                "duplicate_observation_ids": sorted(
                    oid for number in duplicate for oid in observation_indexes[number]
                ),
                "declared_totals": sorted(totals),
                "observed_amount": str(sum(amounts.values(), Decimal())),
                "purchase_total_difference": str(residual)
                if residual is not None
                else None,
                "observation_ids": sorted(row["observation_id"] for row in rows),
                "status": "pending"
                if missing
                or duplicate
                or len(totals) != 1
                or len(purchase_totals) > 1
                or residual not in (None, Decimal(0))
                else "observed",
            }
        )
    return reports
