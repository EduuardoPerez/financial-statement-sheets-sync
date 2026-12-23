"""Optional provider-neutral receipt checks for reviewed budget proposals."""

from datetime import date
from decimal import Decimal
from typing import Any

from .historical import _decimal, _digest


def receipt_report(
    historical: dict[str, Any], evidence: dict[str, Any]
) -> dict[str, Any]:
    request = evidence["request"]
    artifact = evidence["artifact"]
    if (
        request.get("schema_version") != "1.0"
        or artifact.get("schema_version") != "1.0"
        or artifact.get("artifact_kind") != "receipt_candidates"
        or artifact.get("owner") != "gmail"
        or artifact.get("request_sha256") != _digest(request)
        or set(evidence["observation_ids"]) != set(historical["observation_ids"])
    ):
        raise ValueError("receipt evidence binding mismatch")
    status = artifact["status"]
    if status not in {"available", "partial", "conflicting", "unavailable", "no_match"}:
        raise ValueError("invalid receipt status")
    candidates = artifact["candidates"]
    if not isinstance(candidates, list):
        raise ValueError("invalid receipt candidates")
    if status in {"unavailable", "no_match"} and candidates:
        raise ValueError("unexpected receipt candidates")
    ids = [candidate["evidence_id"] for candidate in candidates]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate receipt evidence identity")
    selected = evidence.get("evidence_id")
    candidate = next(
        (item for item in candidates if item["evidence_id"] == selected), None
    )
    report: dict[str, Any] = {
        "status": status,
        "artifact_sha256": _digest(artifact),
        "evidence_id": selected,
        "identity": "unresolved",
        "amount": "unavailable",
        "difference": None,
        "item_difference": None,
        "limitations": list(artifact["limitations"]),
    }
    if not candidate:
        if selected is not None:
            raise ValueError("selected receipt is absent")
        return report
    if candidate["provider"] != request["provider"]:
        raise ValueError("receipt provider mismatch")
    if candidate.get("receipt_date") is not None:
        receipt_day = date.fromisoformat(candidate["receipt_date"])
        if (
            not date.fromisoformat(request["start"])
            <= receipt_day
            <= date.fromisoformat(request["end"])
        ):
            report["limitations"].append("receipt_outside_request")
    report["limitations"].extend(candidate["limitations"])
    refs = {
        value
        for key, value in historical["references"].items()
        if key.casefold()
        in {
            "order_id",
            "order number",
            "pedido",
            "orden",
            "operation_id",
            "operación",
            "cupón",
            "cupon",
            "coupon",
            "comprobante",
        }
    }
    candidate_refs = {
        record[field]
        for record in candidate.get("commerce", {}).get("records", [])
        for field in ("order_id", "operation_id")
        if record.get(field) is not None
    }
    for extension, field in (("delivery", "order_id"), ("pharmacy", "coupon")):
        value = candidate.get(extension, {}).get(field)
        if value is not None:
            candidate_refs.add(value)
    if candidate_refs.intersection(refs):
        report["identity"] = "reference_match"
    elif candidate_refs and refs:
        report["identity"] = "unresolved"
    if candidate["currency"] != historical["currency"]:
        report["amount"] = "currency_mismatch"
    elif candidate["total"] is not None:
        total = _decimal(candidate["total"])
        difference = total - abs(_decimal(historical["destination_amount"]))
        report["difference"] = str(difference)
        report["amount"] = "matched" if not difference else "different"
        funding = [
            leg
            for record in candidate.get("commerce", {}).get("records", [])
            for leg in record.get("funding", [])
        ]
        if funding:
            amounts = [
                leg["amount"]
                for leg in funding
                if leg["currency"] == historical["currency"]
            ]
            if len(amounts) != len(funding) or None in amounts:
                report["limitations"].append("receipt_funding_incomplete")
            else:
                total_funding = sum((_decimal(value) for value in amounts), Decimal())
                report["funding_difference"] = str(total - total_funding)
                if total_funding != total:
                    report["limitations"].append("receipt_funding_discrepancy")
                if difference and any(
                    _decimal(value) == abs(_decimal(historical["destination_amount"]))
                    for value in amounts
                ):
                    report["amount"] = "possible_partial_funding"
                    report["limitations"].append("receipt_funding_needs_review")
        if request["currency"] != historical["currency"] or abs(
            _decimal(request["amount"])
        ) != abs(_decimal(historical["destination_amount"])):
            report["limitations"].append("receipt_request_amount_mismatch")
        items = candidate["items"]
        if items and all(item["total"] is not None for item in items):
            subtotal = sum((_decimal(item["total"]) for item in items), Decimal())
            report["item_difference"] = str(total - subtotal)
        if not items or any(item["total"] is None for item in items):
            report["limitations"].append("unknown_item_amounts")
        for extension in ("delivery", "pharmacy"):
            if extension in candidate:
                check = candidate[extension]["reconciliation"]
                report["component_check"] = check
                if extension == "delivery":
                    component = candidate[extension]["lines"]
                    values = [
                        line["total"] for line in component if line["included"] is True
                    ]
                    unknown = any(line["included"] is None for line in component)
                else:
                    invoice = candidate[extension]
                    values = [line["charged"] for line in invoice["lines"]]
                    adjustments = invoice["invoice_adjustments"].values()
                    unknown = any(value is None for value in adjustments)
                    values.extend(
                        str(-_decimal(value)) if value is not None else None
                        for value in adjustments
                    )
                residual = (
                    None
                    if unknown or None in values or not values
                    else total - sum((_decimal(value) for value in values), Decimal())
                )
                report["component_difference"] = (
                    str(residual) if residual is not None else None
                )
                if check["state"] != "balanced" or residual != 0:
                    report["limitations"].append("receipt_components_unresolved")
    if (
        "component_check" not in report
        and report["item_difference"] is not None
        and _decimal(report["item_difference"]) != 0
    ):
        report["limitations"].append("unallocated_receipt_residual")
    return report
