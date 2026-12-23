"""Apply explicitly approved import previews to a controlled spreadsheet copy."""

from collections import defaultdict
from datetime import date
from typing import Any, Protocol

from .historical import _decimal, _digest
from .import_preview import _review_inputs_digest, verify_import_preview
from .package import ReconciliationPackage


class SheetGateway(Protocol):
    def read(
        self,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[int]]: ...

    def sheet_ids(self) -> tuple[int, int]: ...

    def batch_update(self, requests: list[dict[str, Any]]) -> None: ...


def _cell(value: str, *, numeric: bool = False) -> dict[str, Any]:
    entered = {"numberValue": float(value)} if numeric else {"stringValue": value}
    return {"userEnteredValue": entered}


def _date_cell(value: str) -> dict[str, Any]:
    serial = (date.fromisoformat(value) - date(1899, 12, 30)).days
    return {"userEnteredValue": {"numberValue": serial}}


def _update(
    sheet_id: int, row: int, first_column: int, cells: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "updateCells": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": row - 1,
                "endRowIndex": row,
                "startColumnIndex": first_column,
                "endColumnIndex": first_column + len(cells),
            },
            "rows": [{"values": cells}],
            "fields": "userEnteredValue",
        }
    }


def _expected_create(item: dict[str, Any]) -> dict[str, str]:
    return {
        "A": item["budget_date"],
        "B": item["description"],
        "C": item["currency"],
        "D": item["budget_amount"],
        "E": item["instrument"],
        "G": item["cutoff"],
        "H": item["category"],
    }


def _create_rows(item: dict[str, Any]) -> dict[int, dict[str, str]]:
    return {
        part["target_row"]: _expected_create({**item, **part})
        for part in item.get("category_allocations", [item])
    }


def _same_row(actual: dict[str, Any], expected: dict[str, str]) -> bool:
    for column, value in expected.items():
        found = actual["cells"][column]
        if column in {"A", "D"} and found.get("value_type") != "numberValue":
            return False
        if column == "D":
            if "formula" in found or _decimal(found["effective"]) != _decimal(value):
                return False
        elif "formula" in found or str(found["effective"]) != value:
            return False
    return True


def _relations_for(relations: list[dict[str, Any]], key: str) -> dict[int, str]:
    selected = [entry for entry in relations if entry["import_key"] == key]
    if len(selected) != len({entry["row"] for entry in selected}):
        raise ValueError("conflicting duplicate control relation")
    return {entry["row"]: entry["allocation"] for entry in selected}


def apply_import_preview(
    sheet: SheetGateway,
    preview: dict[str, Any],
    package: ReconciliationPackage,
    result: dict[str, Any],
    *,
    rules_document: dict[str, Any],
    approved_digest: str,
    approved_keys: list[str],
    registry: dict[str, Any] | None = None,
    choices: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Write one approved batch, or recognize its exact prior effect on retry."""
    if approved_digest != preview.get("preview_digest"):
        raise ValueError("preview digest differs from approval")
    if (
        _digest(
            {key: value for key, value in preview.items() if key != "preview_digest"}
        )
        != approved_digest
    ):
        raise ValueError("preview content differs from its digest")
    if len(approved_keys) != len(set(approved_keys)) or not approved_keys:
        raise ValueError("approval must contain unique import keys")
    by_key = {item["import_key"]: item for item in preview["proposals"]}
    if (
        len(by_key) != len(preview["proposals"])
        or not set(approved_keys) <= by_key.keys()
    ):
        raise ValueError("approval refers to unknown or duplicate import key")
    selected = [by_key[key] for key in approved_keys]
    if any(
        item.get("paired_import_key", item["import_key"]) not in approved_keys
        for item in selected
    ):
        raise ValueError("approve both purchase and rebate together")
    if any(
        not set(item.get("required_import_keys", [])) <= set(approved_keys)
        for item in selected
    ):
        raise ValueError("approve the complete reimbursement group")
    if any(item["action"] == "pending" for item in selected):
        raise ValueError("pending proposals cannot be written")
    if any(item["action"] not in {"create", "link", "correction"} for item in selected):
        raise ValueError("unsupported import action")
    if any(
        item["action"] == "create" and type(item.get("target_row")) is not int
        for item in selected
    ):
        raise ValueError("create preview lacks a verified target row")
    if preview.get("review_inputs_digest") != _review_inputs_digest(
        package, result, rules_document, registry, choices
    ):
        raise ValueError("stale import preview review inputs")

    current, relations, free_rows = sheet.read()
    if current["sheet_id"] != preview["sheet_id"]:
        raise ValueError("destination differs from preview")
    rows = {item["row"]: item for item in current["rows"]}
    effect_columns = {
        effect["row"]: effect.get("column", "D") for effect in preview["row_effects"]
    }
    approved_rows: dict[str, list[int]] = {}
    already_applied = True
    for item in selected:
        key = item["import_key"]
        found = _relations_for(relations, key)
        if item["action"] == "create":
            targets = _create_rows(item)
            if any(
                relation["row"] in targets and relation["import_key"] != key
                for relation in relations
            ):
                raise ValueError("approved row has another import key")
            if found:
                if found.keys() != targets.keys():
                    raise ValueError("import key conflicts with approved target row")
                if found != {n: row["D"] for n, row in targets.items()}:
                    raise ValueError(
                        "import key conflicts with another row or allocation"
                    )
                if any(
                    n not in rows or not _same_row(rows[n], row)
                    for n, row in targets.items()
                ):
                    raise ValueError("uncertain prior write: destination row differs")
                approved_rows[key] = sorted(targets)
            else:
                already_applied = False
        else:
            expected = {
                entry["row"]: entry["allocation"] for entry in item["accepted_rows"]
            }
            if found and found != expected:
                raise ValueError("import key conflicts with another row or allocation")
            approved_rows[key] = sorted(expected)
            if found != expected:
                already_applied = False
            if found:
                for original in item["existing_rows"]:
                    number = original["row"]
                    if number not in expected:
                        continue
                    actual = rows.get(number)
                    if actual is None:
                        raise ValueError("uncertain prior write: row missing")
                    for column, prior in original.items():
                        if column in {"row", "fingerprint"}:
                            continue
                        letter = {
                            "date": "A",
                            "description": "B",
                            "currency": "C",
                            "amount": "D",
                            "instrument": "E",
                            "cutoff": "G",
                            "category": "H",
                        }[column]
                        if (
                            item["action"] == "correction"
                            and effect_columns.get(number) == letter
                        ):
                            continue
                        if actual["cells"][letter] != prior:
                            raise ValueError(
                                "uncertain prior write: manual field differs"
                            )
            if item["action"] == "correction":
                for effect in preview["row_effects"]:
                    if effect["row"] in expected:
                        actual = rows.get(effect["row"])
                        if actual is None:
                            raise ValueError("uncertain prior write: row missing")
                        if effect_columns[effect["row"]] == "G":
                            if found and actual["cells"]["G"] != {
                                "effective": effect["proposed"]
                            }:
                                raise ValueError(
                                    "uncertain prior write: corrected cutoff differs"
                                )
                            continue
                        amount = actual["cells"]["D"]
                        if found and (
                            amount.get("value_type") != "numberValue"
                            or "formula" in amount
                            or _decimal(amount["effective"])
                            != _decimal(effect["proposed"])
                        ):
                            raise ValueError(
                                "uncertain prior write: corrected amount differs"
                            )
    if already_applied:
        return {"status": "already_applied", "rows": approved_rows}

    verify_import_preview(
        preview,
        package,
        result,
        current,
        rules_document=rules_document,
        registry=registry,
        choices=choices,
        control_relations=relations,
        free_rows=free_rows if preview.get("free_rows_digest") is not None else None,
    )
    data_sheet, control_sheet = sheet.sheet_ids()
    requests: list[dict[str, Any]] = []
    control_row = len(relations) + 2
    available = set(free_rows)
    for item in selected:
        key = item["import_key"]
        if _relations_for(relations, key):
            raise ValueError(
                "uncertain prior write: relation exists before input change"
            )
        if item["action"] == "create":
            targets = _create_rows(item)
            for number, expected in targets.items():
                if number not in available:
                    raise ValueError("stale or unavailable approved target row")
                available.remove(number)
                requests.extend(
                    [
                        _update(
                            data_sheet,
                            number,
                            0,
                            [_date_cell(expected["A"])]
                            + [_cell(expected[c], numeric=c == "D") for c in "BCDE"],
                        ),
                        _update(
                            data_sheet, number, 6, [_cell(expected[c]) for c in "GH"]
                        ),
                    ]
                )
            allocations = {n: row["D"] for n, row in targets.items()}
        else:
            allocations = {
                entry["row"]: entry["allocation"] for entry in item["accepted_rows"]
            }
        approved_rows[key] = sorted(allocations)
        for number, allocation in sorted(allocations.items()):
            requests.append(
                _update(
                    control_sheet,
                    control_row,
                    0,
                    [_cell(key), _cell(str(number), numeric=True), _cell(allocation)],
                )
            )
            control_row += 1

    correction_rows: dict[int, list[str]] = defaultdict(list)
    for item in selected:
        if item["action"] == "correction":
            for entry in item["accepted_rows"]:
                correction_rows[entry["row"]].append(item["import_key"])
    for effect in preview["row_effects"]:
        number = effect["row"]
        if number not in correction_rows:
            continue
        all_keys = {
            item["import_key"]
            for item in preview["proposals"]
            if item["action"] == "correction"
            and any(entry["row"] == number for entry in item["accepted_rows"])
        }
        if set(correction_rows[number]) != all_keys:
            raise ValueError("shared-row correction needs every charge approval")
        if effect_columns[number] == "G":
            requests.append(_update(data_sheet, number, 6, [_cell(effect["proposed"])]))
        else:
            requests.append(
                _update(
                    data_sheet, number, 3, [_cell(effect["proposed"], numeric=True)]
                )
            )

    sheet.batch_update(requests)
    after, after_relations, _ = sheet.read()
    after_rows = {item["row"]: item for item in after["rows"]}
    for number, before in rows.items():
        current_row = after_rows.get(number)
        if current_row is None:
            raise ValueError("uncertain write result: existing row disappeared")
        for column, cell in before["cells"].items():
            if number in correction_rows and column == effect_columns.get(number):
                continue
            if current_row["cells"][column] != cell:
                raise ValueError("uncertain write result: manual field changed")
    for item in selected:
        key = item["import_key"]
        expected = (
            {n: row["D"] for n, row in _create_rows(item).items()}
            if item["action"] == "create"
            else {entry["row"]: entry["allocation"] for entry in item["accepted_rows"]}
        )
        if _relations_for(after_relations, key) != expected:
            raise ValueError("uncertain write result: control relation differs")
        if item["action"] == "create" and any(
            n not in after_rows or not _same_row(after_rows[n], row)
            for n, row in _create_rows(item).items()
        ):
            raise ValueError("uncertain write result: created row differs")
    for effect in preview["row_effects"]:
        if effect["row"] in correction_rows:
            if effect_columns[effect["row"]] == "G":
                if after_rows[effect["row"]]["cells"]["G"] != {
                    "effective": effect["proposed"]
                }:
                    raise ValueError("uncertain write result: corrected cutoff differs")
                continue
            amount = after_rows[effect["row"]]["cells"]["D"]
            if amount.get("value_type") != "numberValue" or _decimal(
                amount["effective"]
            ) != _decimal(effect["proposed"]):
                raise ValueError("uncertain write result: correction differs")
    return {"status": "applied", "rows": approved_rows}
