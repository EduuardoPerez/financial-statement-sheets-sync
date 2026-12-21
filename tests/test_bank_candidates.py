"""Synthetic bank and Mercado Pago candidate discovery."""

from financial_statement_sheets_sync import (
    ReconciliationPackage,
    find_bank_candidates,
)


def row(
    name: str,
    system: str,
    amount: str,
    day: str,
    description: str,
    *,
    references: dict[str, str] | None = None,
    native_ids: dict[str, str] | None = None,
    identity: str | None = None,
) -> dict:
    return {
        "observation_id": name,
        "source": {"system": system, "file_id": f"file-{name}"},
        "native_ids": native_ids or {},
        "source_identity": {
            "status": "confirmed" if identity else "unconfirmed",
            "key": identity,
            "basis": ["source_reference"] if identity else [],
        },
        "parsed": {
            "amount": amount,
            "currency": "ARS",
            "description": description,
            "dates": [{"role": "posted", "value": day}],
        },
        "references": references or {},
    }


def package(*rows: dict, complete: bool = True) -> ReconciliationPackage:
    return ReconciliationPackage({"complete": complete}, rows)


def test_candidates_are_visible_from_both_sides_and_never_confirmed() -> None:
    bank = row("bank", "bbva_visa", "100", "2026-01-12", "Shop Alpha")
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "-100",
        "2026-01-11",
        "Shop Alpha",
        native_ids={"SOURCE_ID": "op"},
    )
    result = find_bank_candidates(package(bank, mp))

    assert len(result.links) == 1
    link = result.links[0]
    assert link.bank_observation_ids == ("bank",)
    assert link.operation_observation_ids == ("mp",)
    assert "amount_equal" in link.evidence
    assert "nearby_date" in link.evidence
    assert link.confirmed is False
    assert result.bank_cases[0].alternatives == (link,)
    assert result.operation_cases[0].alternatives == (link,)


def test_card_compares_the_payment_regardless_of_funding_observation_ids() -> None:
    bank = row("card", "bbva_visa", "50", "2026-03-03", "Shop")
    for incoming, outgoing in (("a", "b"), ("b", "a")):
        ids = {"Operación Relacionada": "operation"}
        inflow = row(
            incoming,
            "mercado_pago_balance",
            "50",
            "2026-03-02",
            "Ingreso de dinero",
            native_ids=ids,
        )
        payment = row(
            outgoing,
            "mercado_pago_balance",
            "-50",
            "2026-03-03",
            "Pago",
            native_ids=ids,
        )
        (link,) = find_bank_candidates(package(bank, inflow, payment)).links
        assert link.operation_observation_ids == ("a", "b")
        assert "same_source_sign" not in link.conflicts
        assert not link.confirmed


def test_competing_candidates_and_sign_conflicts_remain_visible() -> None:
    first = row("bank-1", "bbva_visa", "40", "2026-02-02", "Market")
    second = row("bank-2", "macro_visa", "-40", "2026-02-02", "Market")
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "-40",
        "2026-02-02",
        "Market",
    )
    result = find_bank_candidates(package(first, second, mp))

    assert len(result.operation_cases[0].alternatives) == 2
    assert all("competing_bank_candidates" in x.conflicts for x in result.links)
    assert any("same_source_sign" in x.conflicts for x in result.links)
    assert all(not x.confirmed for x in result.links)


def test_installment_amount_can_differ_from_purchase_amount() -> None:
    charge = row(
        "charge",
        "bbva_visa",
        "30",
        "2026-04-02",
        "Shop Alpha",
        references={"Cuota": "02/03"},
    )
    purchase = row(
        "purchase",
        "mercado_pago_transactions",
        "-90",
        "2026-02-01",
        "Shop Alpha",
    )
    result = find_bank_candidates(package(charge, purchase))

    assert len(result.links) == 1
    assert "installment_total_equal" in result.links[0].evidence
    assert "amount_equal" not in result.links[0].evidence
    assert "installment" in result.links[0].evidence


def test_refund_and_discounted_payment_keep_conflicts() -> None:
    bank = row("bank", "bbva_visa", "80", "2026-01-04", "Market")
    purchase = row(
        "purchase",
        "mercado_pago_transactions",
        "-100",
        "2026-01-03",
        "Market",
        native_ids={"SOURCE_ID": "op"},
        references={"REAL_AMOUNT": "-80"},
    )
    discount = row(
        "discount",
        "mercado_pago_balance",
        "20",
        "2026-01-03",
        "Descuento recibido",
        native_ids={"Operación Relacionada": "op"},
    )
    result = find_bank_candidates(package(bank, purchase, discount))

    assert "real_amount_equal" in result.links[0].evidence
    assert "amount_mismatch" in result.links[0].conflicts
    refund = row("refund", "mercado_pago_balance", "80", "2026-01-04", "Devolución")
    result = find_bank_candidates(package(bank, refund))
    assert "refund_or_adjustment" in result.links[0].conflicts


def test_incomplete_coverage_keeps_unmatched_both_sides_pending() -> None:
    bank = row("bank", "bbva_visa", "10", "2026-01-01", "One")
    mp = row("mp", "mercado_pago_transactions", "20", "2026-09-01", "Two")
    result = find_bank_candidates(package(bank, mp, complete=False))

    assert result.links == ()
    assert result.bank_cases[0].status == "pending_incomplete_coverage"
    assert result.operation_cases[0].status == "pending_incomplete_coverage"
    assert result.bank_cases[0].alternatives == ()


def test_confirmed_bank_repeat_is_one_case_and_order_independent() -> None:
    bank1 = row("bank-1", "bbva_visa", "10", "2026-01-01", "One", identity="charge")
    bank2 = row("bank-2", "bbva_visa", "10", "2026-01-01", "One", identity="charge")
    mp = row("mp", "mercado_pago_transactions", "-10", "2026-01-01", "One")
    forward = find_bank_candidates(package(bank1, bank2, mp))
    reverse = find_bank_candidates(package(mp, bank2, bank1))

    assert forward == reverse
    assert len(forward.bank_cases) == 1
    assert forward.links[0].bank_observation_ids == ("bank-1", "bank-2")


def test_equal_amount_without_a_date_or_reference_is_not_proposed() -> None:
    bank = row("bank", "bbva_visa", "10", "2026-01-01", "One")
    bank["parsed"]["dates"] = []
    mp = row("mp", "mercado_pago_transactions", "-10", "2026-01-01", "One")

    result = find_bank_candidates(package(bank, mp))

    assert result.links == ()


def test_invalid_real_amount_remains_a_review_conflict() -> None:
    bank = row("bank", "bbva_visa", "10", "2026-01-01", "One")
    mp = row(
        "mp",
        "mercado_pago_transactions",
        "-10",
        "2026-01-01",
        "One",
        references={"REAL_AMOUNT": "unknown"},
    )

    result = find_bank_candidates(package(bank, mp))

    assert "invalid_real_amount" in result.links[0].conflicts


def test_confirmed_bank_identity_disagreement_is_visible() -> None:
    first = row("bank-1", "bbva_visa", "10", "2026-01-01", "One", identity="same")
    second = row("bank-2", "bbva_visa", "11", "2026-01-01", "One", identity="same")
    mp = row("mp", "mercado_pago_transactions", "-10", "2026-01-01", "One")

    result = find_bank_candidates(package(first, second, mp))

    assert "confirmed_bank_identity_disagreement" in result.links[0].conflicts
