"""Read-only, explainable bank and Mercado Pago reconciliation proposals."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .operations import OperationCandidate, group_operations
from .package import CARD_SYSTEMS, ReconciliationPackage


@dataclass(frozen=True)
class BankLink:
    bank_observation_ids: tuple[str, ...]
    operation_candidate_id: str
    operation_observation_ids: tuple[str, ...]
    evidence: tuple[str, ...]
    conflicts: tuple[str, ...]
    confirmed: bool = False


@dataclass(frozen=True)
class CandidateCase:
    subject_id: str
    alternatives: tuple[BankLink, ...]
    status: str


@dataclass(frozen=True)
class BankCandidateResult:
    links: tuple[BankLink, ...]
    bank_cases: tuple[CandidateCase, ...]
    operation_cases: tuple[CandidateCase, ...]


def _day(record: dict[str, Any]) -> date | None:
    dates = record["parsed"].get("dates", ())
    for role in ("purchase", "transaction", "posted"):
        for item in dates:
            if item["role"] == role:
                return date.fromisoformat(item["value"][:10])
    value = record["references"].get("purchase_date")
    return date.fromisoformat(value[:10]) if value else None


def _tokens(value: str | None) -> set[str]:
    if not value:
        return set()
    import re

    generic = {
        "pago",
        "payment",
        "mercado",
        "visa",
        "mastercard",
        "compra",
        "settlement",
    }
    return {
        word for word in re.findall(r"[\w]+", value.casefold()) if len(word) > 3
    } - generic


def _installment(record: dict[str, Any]) -> tuple[int, int] | None:
    import re

    value = record["references"].get("Cuota") or record["references"].get(
        "installment_number"
    )
    if not value:
        return None
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})", value)
    if not match:
        return None
    number, total = map(int, match.groups())
    return (number, total) if 0 < number <= total else None


def _bank_groups(
    records: tuple[dict[str, Any], ...],
) -> tuple[tuple[dict[str, Any], ...], ...]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        if row["source"]["system"].startswith("mercado_pago"):
            continue
        identity = row["source_identity"]
        key = (
            (row["source"]["system"], identity["key"])
            if identity["status"] == "confirmed"
            else ("observation", row["observation_id"])
        )
        groups[key].append(row)
    return tuple(
        tuple(sorted(group, key=lambda row: row["observation_id"]))
        for group in sorted(
            groups.values(), key=lambda rows: min(r["observation_id"] for r in rows)
        )
    )


def _proposal(
    bank_group: tuple[dict[str, Any], ...],
    operation: OperationCandidate,
    records: dict[str, dict[str, Any]],
) -> BankLink | None:
    bank = bank_group[0]
    mp_rows = [records[name] for name in operation.observation_ids]
    transaction = next(
        (
            row
            for row in mp_rows
            if row["source"]["system"] == "mercado_pago_transactions"
        ),
        None,
    )
    mp = transaction or mp_rows[0]
    if operation.kind == "funding_signal" and bank["source"]["system"] in CARD_SYSTEMS:
        # Compare the card charge with the payment, retaining both wallet legs.
        payment = next(m for m in operation.movements if m.role == "payment")
        mp = records[payment.observation_ids[0]]
    if bank["parsed"]["currency"] != mp["parsed"]["currency"]:
        return None

    bank_amount = Decimal(bank["parsed"]["amount"])
    mp_amount = Decimal(mp["parsed"]["amount"])
    evidence: set[str] = set()
    conflicts: set[str] = set(operation.conflicts)
    if (
        len(
            {
                (row["parsed"]["amount"], row["parsed"]["currency"], _day(row))
                for row in bank_group
            }
        )
        > 1
    ):
        conflicts.add("confirmed_bank_identity_disagreement")
    bank_day, mp_day = _day(bank), _day(mp)
    installment = _installment(bank)
    if installment:
        evidence.add("installment")
    if bank_day and mp_day:
        distance = abs((bank_day - mp_day).days)
        if distance <= 7:
            evidence.add("nearby_date")
        elif installment and distance <= 370:
            evidence.add("installment_date_window")

    bank_ref = bank["references"].get("source_reference") or bank["references"].get(
        "voucher"
    )
    mp_refs = {
        value
        for row in mp_rows
        for name, value in {**row["native_ids"], **row["references"]}.items()
        if name in {"EXTERNAL_REFERENCE", "receipt_operation", "voucher"}
    }
    if bank_ref and bank_ref in mp_refs:
        evidence.add("exact_source_reference")
    if "exact_source_reference" not in evidence and not evidence & {
        "nearby_date",
        "installment_date_window",
    }:
        return None
    if _tokens(bank["parsed"]["description"]) & _tokens(mp["parsed"]["description"]):
        evidence.add("merchant_overlap")
    if abs(bank_amount) == abs(mp_amount):
        evidence.add("amount_equal")
        if bank_amount * mp_amount > 0:
            conflicts.add("same_source_sign")
    real_amount = transaction and transaction["references"].get("REAL_AMOUNT")
    if real_amount:
        try:
            if abs(bank_amount) == abs(Decimal(real_amount)):
                evidence.add("real_amount_equal")
        except InvalidOperation:
            conflicts.add("invalid_real_amount")
    if (
        installment
        and installment[1] > 1
        and abs(bank_amount) * installment[1] == abs(mp_amount)
    ):
        evidence.add("installment_total_equal")
    if (
        not evidence
        & {
            "exact_source_reference",
            "amount_equal",
            "real_amount_equal",
            "installment_total_equal",
        }
        and not {"nearby_date", "merchant_overlap"} <= evidence
    ):
        return None
    if "amount_equal" not in evidence and "installment_total_equal" not in evidence:
        conflicts.add("amount_mismatch")
    if any(m.role in {"refund", "adjustment"} for m in operation.movements):
        conflicts.add("refund_or_adjustment")
    return BankLink(
        bank_observation_ids=tuple(row["observation_id"] for row in bank_group),
        operation_candidate_id=operation.candidate_id,
        operation_observation_ids=operation.observation_ids,
        evidence=tuple(sorted(evidence)),
        conflicts=tuple(sorted(conflicts)),
    )


def find_bank_candidates(package: ReconciliationPackage) -> BankCandidateResult:
    """Propose links in both directions without asserting purchase identity."""
    operations = tuple(
        candidate
        for candidate in group_operations(package)
        if any(
            row["source"]["system"].startswith("mercado_pago")
            for row in package.observations
            if row["observation_id"] in candidate.observation_ids
        )
    )
    records = {row["observation_id"]: row for row in package.observations}
    banks = _bank_groups(package.observations)
    proposed = [
        link
        for bank in banks
        for operation in operations
        if (link := _proposal(bank, operation, records)) is not None
    ]
    bank_counts: dict[tuple[str, ...], int] = defaultdict(int)
    operation_counts: dict[str, int] = defaultdict(int)
    for link in proposed:
        bank_counts[link.bank_observation_ids] += 1
        operation_counts[link.operation_candidate_id] += 1
    links = tuple(
        replace(
            link,
            conflicts=tuple(
                sorted(
                    set(link.conflicts)
                    | (
                        {"competing_operation_candidates"}
                        if bank_counts[link.bank_observation_ids] > 1
                        else set()
                    )
                    | (
                        {"competing_bank_candidates"}
                        if operation_counts[link.operation_candidate_id] > 1
                        else set()
                    )
                )
            ),
        )
        for link in sorted(
            proposed,
            key=lambda item: (item.bank_observation_ids, item.operation_candidate_id),
        )
    )
    pending = (
        "pending_incomplete_coverage"
        if not package.manifest.get("complete", False)
        else "pending_review"
    )
    bank_cases = tuple(
        CandidateCase(
            subject_id=bank[0]["observation_id"],
            alternatives=tuple(
                link
                for link in links
                if link.bank_observation_ids[0] == bank[0]["observation_id"]
            ),
            status="candidate_review"
            if bank_counts[tuple(row["observation_id"] for row in bank)]
            else pending,
        )
        for bank in banks
    )
    operation_cases = tuple(
        CandidateCase(
            subject_id=operation.candidate_id,
            alternatives=tuple(
                link
                for link in links
                if link.operation_candidate_id == operation.candidate_id
            ),
            status="candidate_review"
            if operation_counts[operation.candidate_id]
            else pending,
        )
        for operation in operations
    )
    return BankCandidateResult(links, bank_cases, operation_cases)
