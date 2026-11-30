"""Explainable, read-only Mercado Pago source operation candidates."""

import hashlib
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .package import ReconciliationPackage


@dataclass(frozen=True)
class SourceMovement:
    observation_ids: tuple[str, ...]
    source_identity_key: str | None
    identity_status: str
    role: str
    amount: str
    currency: str | None


@dataclass(frozen=True)
class AmountCheck:
    csv_observation_id: str
    source_amount: str
    real_amount: str | None
    balance_net: str | None
    status: str


@dataclass(frozen=True)
class OperationCandidate:
    candidate_id: str
    kind: str
    observation_ids: tuple[str, ...]
    movements: tuple[SourceMovement, ...]
    evidence: tuple[str, ...]
    amount_checks: tuple[AmountCheck, ...]
    conflicts: tuple[str, ...]
    purchase_confirmed: bool = False


def _role(record: dict[str, Any]) -> str:
    if record["source"]["system"] == "mercado_pago_transactions":
        return "transaction"
    if record["source"]["system"] != "mercado_pago_balance":
        return "other"
    description = (record["parsed"]["description"] or "").casefold()
    if "devolución" in description or "devolucion" in description:
        return "refund"
    if "descuento" in description and not description.startswith("pago"):
        return "discount"
    if description == "ingreso de dinero":
        return "inflow"
    if description.startswith("pago"):
        return "payment"
    if description == "movimiento general":
        return "adjustment"
    return "balance"


def _movement_groups(records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        identity = record["source_identity"]
        if identity["status"] == "confirmed":
            key = (record["source"]["system"], identity["key"])
        else:
            key = ("observation", record["observation_id"])
        groups[key].append(record)
    return sorted(
        groups.values(), key=lambda group: min(r["observation_id"] for r in group)
    )


def _decimal(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _candidate_id(group_key: str) -> str:
    return hashlib.sha256(group_key.encode("utf-8")).hexdigest()


def group_operations(package: ReconciliationPackage) -> tuple[OperationCandidate, ...]:
    """Group exact source references while retaining every observation and uncertainty.

    The result includes singleton candidates for records without a usable reference
    and for non-Mercado Pago sources. It never confirms a purchase or a source
    identity. Amount comparisons are advisory and use base-10 arithmetic.
    """
    records = list(package.observations)
    if len({row["observation_id"] for row in records}) != len(records):
        raise ValueError("duplicate observation ID")
    by_operation: dict[str, list[dict[str, Any]]] = defaultdict(list)
    movement_numbers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    identity_operations: dict[tuple[str, str], set[str]] = defaultdict(set)
    for record in records:
        system = record["source"]["system"]
        ids = record["native_ids"]
        if system == "mercado_pago_transactions":
            reference = ids.get("SOURCE_ID")
        elif system == "mercado_pago_balance":
            reference = ids.get("Operación Relacionada")
            if ids.get("Número de Movimiento"):
                movement_numbers[ids["Número de Movimiento"]].append(record)
        else:
            reference = None
        key = (
            f"operation:{reference}"
            if reference
            else f"observation:{record['observation_id']}"
        )
        by_operation[key].append(record)
        identity = record["source_identity"]
        if identity["status"] == "confirmed":
            identity_operations[(system, identity["key"])].add(key)

    result = []
    for key, grouped in sorted(by_operation.items()):
        grouped.sort(key=lambda row: row["observation_id"])
        movement_groups = _movement_groups(grouped)
        movements = []
        conflicts: set[str] = set()
        repeated_unconfirmed = False
        for group in movement_groups:
            first = group[0]
            identity = first["source_identity"]
            signature = {
                (row["parsed"]["amount"], row["parsed"]["currency"], _role(row))
                for row in group
            }
            if len(signature) > 1:
                conflicts.add("confirmed_identity_disagreement")
            movements.append(
                SourceMovement(
                    observation_ids=tuple(
                        sorted(row["observation_id"] for row in group)
                    ),
                    source_identity_key=identity["key"]
                    if identity["status"] == "confirmed"
                    else None,
                    identity_status=identity["status"],
                    role=_role(first),
                    amount=first["parsed"]["amount"],
                    currency=first["parsed"]["currency"],
                )
            )
        for record in grouped:
            identity = record["source_identity"]
            if (
                identity["status"] == "confirmed"
                and len(
                    identity_operations[(record["source"]["system"], identity["key"])]
                )
                > 1
            ):
                conflicts.add("conflicting_operation_reference")
            if record["source"]["system"] != "mercado_pago_balance":
                continue
            number = record["native_ids"].get("Número de Movimiento")
            if number and len(movement_numbers[number]) > 1:
                identities = {
                    row["source_identity"]["key"] for row in movement_numbers[number]
                }
                if None in identities or len(identities) > 1:
                    conflicts.add("possible_repeat")
                    repeated_unconfirmed = True
        csv_rows = [
            row
            for row in grouped
            if row["source"]["system"] == "mercado_pago_transactions"
        ]
        balance_movements = [
            m for m in movements if m.role not in ("transaction", "other")
        ]
        if len(csv_rows) > 1:
            conflicts.add("competing_csv")
        if key.startswith("observation:") and grouped[0]["source"]["system"].startswith(
            "mercado_pago"
        ):
            conflicts.add("missing_reference")
        currencies = {m.currency for m in balance_movements}
        if len(currencies) > 1:
            conflicts.add("currency_mismatch")
        net = sum((Decimal(m.amount) for m in balance_movements), Decimal(0))
        checks = []
        for csv in csv_rows:
            real = csv["references"].get("REAL_AMOUNT")
            expected = _decimal(real)
            if not balance_movements or real is None:
                status = "pending"
            elif expected is None:
                status = "invalid_reference"
                conflicts.add("invalid_real_amount")
            elif csv["parsed"]["currency"] not in currencies or len(currencies) != 1:
                status = "currency_mismatch"
                conflicts.add("currency_mismatch")
            elif (
                repeated_unconfirmed
                or "confirmed_identity_disagreement" in conflicts
                or "conflicting_operation_reference" in conflicts
            ):
                status = "pending_repeat"
            elif expected == net:
                status = "match"
            else:
                status = "mismatch"
                conflicts.add("amount_mismatch")
            checks.append(
                AmountCheck(
                    csv_observation_id=csv["observation_id"],
                    source_amount=csv["parsed"]["amount"],
                    real_amount=real,
                    balance_net=format(net, "f") if balance_movements else None,
                    status=status,
                )
            )
        roles = [m.role for m in balance_movements]
        funding = (
            sorted(roles) == ["inflow", "payment"]
            and sum((Decimal(m.amount) for m in balance_movements), Decimal(0)) == 0
        )
        evidence = []
        if csv_rows and balance_movements:
            evidence.append("SOURCE_ID=Operación Relacionada")
        if funding or (not csv_rows and len(balance_movements) > 1):
            evidence.append("balance_related_operation")
        if funding:
            evidence.append("equal_opposite_inflow_payment")
        kind = (
            "source_operation"
            if csv_rows
            else "funding_signal"
            if funding
            else "balance_operation"
            if balance_movements
            else "other_source"
        )
        result.append(
            OperationCandidate(
                candidate_id=_candidate_id(key),
                kind=kind,
                observation_ids=tuple(row["observation_id"] for row in grouped),
                movements=tuple(movements),
                evidence=tuple(evidence),
                amount_checks=tuple(checks),
                conflicts=tuple(sorted(conflicts)),
            )
        )
    return tuple(sorted(result, key=lambda candidate: candidate.observation_ids))
