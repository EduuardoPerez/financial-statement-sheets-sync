"""Synthetic Mercado Pago operation evidence."""

from copy import deepcopy

from financial_statement_sheets_sync import ReconciliationPackage, group_operations


def observation(
    name: str,
    *,
    system: str,
    amount: str,
    description: str,
    native_ids: dict[str, str] | None = None,
    references: dict[str, str] | None = None,
    identity: str | None = None,
) -> dict:
    return {
        "observation_id": name,
        "source": {"system": system, "file_id": f"file-{name}"},
        "native_ids": native_ids or {},
        "source_identity": {
            "status": "confirmed" if identity else "unconfirmed",
            "key": identity,
            "basis": ["Número de Movimiento"] if identity else [],
        },
        "parsed": {"amount": amount, "currency": "ARS", "description": description},
        "references": references or {},
    }


def grouped(*rows: dict):
    return group_operations(ReconciliationPackage({}, rows))


def test_csv_balance_link_keeps_source_and_net_amounts_distinct() -> None:
    csv = observation(
        "csv",
        system="mercado_pago_transactions",
        amount="-100.00",
        description="SETTLEMENT",
        native_ids={"SOURCE_ID": "op-1"},
        references={"REAL_AMOUNT": "-90.00"},
    )
    payment = observation(
        "payment",
        system="mercado_pago_balance",
        amount="-100.00",
        description="Pago",
        native_ids={
            "Número de Movimiento": "movement-1",
            "Operación Relacionada": "op-1",
        },
    )
    discount = observation(
        "discount",
        system="mercado_pago_balance",
        amount="10.00",
        description="Descuento recibido",
        native_ids={
            "Número de Movimiento": "movement-2",
            "Operación Relacionada": "op-1",
        },
    )

    (candidate,) = grouped(csv, payment, discount)

    assert candidate.observation_ids == ("csv", "discount", "payment")
    assert candidate.evidence == ("SOURCE_ID=Operación Relacionada",)
    assert candidate.kind == "source_operation"
    assert candidate.amount_checks[0].source_amount == "-100.00"
    assert candidate.amount_checks[0].real_amount == "-90.00"
    assert candidate.amount_checks[0].balance_net == "-90.00"
    assert candidate.amount_checks[0].status == "match"
    assert len(candidate.movements) == 3
    assert {m.role for m in candidate.movements} == {
        "transaction",
        "payment",
        "discount",
    }


def test_unconfirmed_repeated_movement_is_retained_and_amount_pending() -> None:
    csv = observation(
        "csv",
        system="mercado_pago_transactions",
        amount="-10",
        description="SETTLEMENT",
        native_ids={"SOURCE_ID": "op"},
        references={"REAL_AMOUNT": "-10"},
    )
    first = observation(
        "first",
        system="mercado_pago_balance",
        amount="-10",
        description="Pago",
        native_ids={"Número de Movimiento": "m", "Operación Relacionada": "op"},
    )
    second = deepcopy(first)
    second["observation_id"] = "second"

    (candidate,) = grouped(csv, first, second)

    assert len(candidate.movements) == 3
    assert candidate.amount_checks[0].status == "pending_repeat"
    assert "possible_repeat" in candidate.conflicts
    assert candidate.observation_ids == ("csv", "first", "second")


def test_confirmed_repeated_movement_is_one_movement_with_two_observations() -> None:
    first = observation(
        "first",
        system="mercado_pago_balance",
        amount="-10",
        description="Pago",
        native_ids={"Número de Movimiento": "m", "Operación Relacionada": "op"},
        identity="balance:m",
    )
    second = deepcopy(first)
    second["observation_id"] = "second"

    (candidate,) = grouped(first, second)

    assert candidate.movements[0].observation_ids == ("first", "second")
    assert candidate.movements[0].identity_status == "confirmed"
    assert candidate.observation_ids == ("first", "second")


def test_balance_inflow_payment_pair_is_funding_signal_only() -> None:
    inflow = observation(
        "inflow",
        system="mercado_pago_balance",
        amount="25",
        description="Ingreso de dinero",
        native_ids={"Número de Movimiento": "m1", "Operación Relacionada": "op"},
    )
    payment = observation(
        "payment",
        system="mercado_pago_balance",
        amount="-25",
        description="Pago",
        native_ids={"Número de Movimiento": "m2", "Operación Relacionada": "op"},
    )

    (candidate,) = grouped(inflow, payment)

    assert candidate.kind == "funding_signal"
    assert "balance_related_operation" in candidate.evidence
    assert candidate.purchase_confirmed is False
    assert len(candidate.movements) == 2


def test_refund_adjustment_and_missing_references_remain_separate() -> None:
    refund = observation(
        "refund",
        system="mercado_pago_balance",
        amount="5",
        description="Devolución parcial de pago",
        native_ids={"Operación Relacionada": "op"},
    )
    adjustment = observation(
        "adjustment",
        system="mercado_pago_balance",
        amount="-1",
        description="Movimiento General",
        native_ids={"Operación Relacionada": "op"},
    )
    orphan = observation(
        "orphan", system="mercado_pago_balance", amount="8", description="Pago"
    )

    candidates = grouped(refund, adjustment, orphan)

    assert sorted(m.role for c in candidates for m in c.movements) == [
        "adjustment",
        "payment",
        "refund",
    ]
    assert next(
        c for c in candidates if c.observation_ids == ("orphan",)
    ).conflicts == ("missing_reference",)


def test_conflicting_amounts_and_competing_csv_rows_remain_pending() -> None:
    csv1 = observation(
        "csv1",
        system="mercado_pago_transactions",
        amount="-10",
        description="SETTLEMENT",
        native_ids={"SOURCE_ID": "op"},
        references={"REAL_AMOUNT": "-10"},
    )
    csv2 = observation(
        "csv2",
        system="mercado_pago_transactions",
        amount="-20",
        description="SETTLEMENT",
        native_ids={"SOURCE_ID": "op"},
        references={"REAL_AMOUNT": "-20"},
    )
    balance = observation(
        "balance",
        system="mercado_pago_balance",
        amount="-12",
        description="Pago",
        native_ids={"Operación Relacionada": "op"},
    )

    (candidate,) = grouped(csv1, csv2, balance)

    assert "competing_csv" in candidate.conflicts
    assert "amount_mismatch" in candidate.conflicts
    assert {check.status for check in candidate.amount_checks} == {"mismatch"}
    assert candidate.purchase_confirmed is False


def test_order_independent_and_non_mercado_rows_are_preserved() -> None:
    csv = observation(
        "csv",
        system="mercado_pago_transactions",
        amount="1",
        description="PAYOUTS",
        native_ids={"SOURCE_ID": "op"},
    )
    balance = observation(
        "balance",
        system="mercado_pago_balance",
        amount="1",
        description="Dinero recibido",
        native_ids={"Operación Relacionada": "op"},
    )
    other = observation("bank", system="bbva_visa", amount="1", description="Bank")

    forward = grouped(csv, balance, other)
    reverse = grouped(other, balance, csv)

    assert forward == reverse
    assert sorted(
        name for candidate in forward for name in candidate.observation_ids
    ) == ["balance", "bank", "csv"]


def test_confirmed_movement_with_conflicting_operation_references_is_flagged() -> None:
    first = observation(
        "first",
        system="mercado_pago_balance",
        amount="-10",
        description="Pago",
        native_ids={"Número de Movimiento": "m", "Operación Relacionada": "op-1"},
        identity="balance:m",
    )
    second = observation(
        "second",
        system="mercado_pago_balance",
        amount="-10",
        description="Pago",
        native_ids={"Número de Movimiento": "m", "Operación Relacionada": "op-2"},
        identity="balance:m",
    )

    candidates = grouped(first, second)

    assert all(
        "conflicting_operation_reference" in candidate.conflicts
        for candidate in candidates
    )
    assert sorted(
        name for candidate in candidates for name in candidate.observation_ids
    ) == ["first", "second"]
