"""Local OAuth access to a controlled Google Sheets copy."""

import secrets
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-untyped]

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
DATA_TAB = "Transacciones ARS"
CONTROL_TAB = "_Import Control"
HEADERS = ("import_key", "row", "allocation")
API = "https://sheets.googleapis.com/v4/spreadsheets"


def check_input_protections(
    sheet: dict[str, Any],
    *,
    start_row: int = 2,
    columns: tuple[tuple[int, int], ...] = ((0, 5), (6, 8)),
) -> None:
    """Stop when protected input columns overlap any importable row."""
    for protection in sheet.get("protectedRanges", []):
        if protection.get("warningOnly"):
            continue
        area = protection.get("range", {})
        if area.get("endRowIndex", float("inf")) <= start_row:
            continue
        start = area.get("startColumnIndex", 0)
        end = area.get("endColumnIndex", float("inf"))
        if any(start < right and end > left for left, right in columns):
            raise ValueError("protected input range needs a new write map")


def _value(cell: dict[str, Any]) -> str:
    effective = cell.get("effectiveValue", {})
    if "stringValue" in effective:
        return str(effective["stringValue"])
    if "numberValue" in effective:
        return str(effective["numberValue"])
    if "boolValue" in effective:
        return str(effective["boolValue"])
    return ""


def _input_cell(cell: dict[str, Any], column: str) -> dict[str, str]:
    if column == "A" and _value(cell):
        formatted = cell.get("formattedValue", "")
        date.fromisoformat(formatted)
        value = formatted
    else:
        value = _value(cell)
    result = {"effective": value}
    formula = cell.get("userEnteredValue", {}).get("formulaValue")
    if formula is not None:
        result["formula"] = formula
    if column in {"A", "D"}:
        entered = cell.get("userEnteredValue", {})
        if entered:
            result["value_type"] = next(iter(entered))
    return result


def parse_sheet_state(
    response: dict[str, Any], spreadsheet_id: str
) -> tuple[dict[str, Any], list[dict[str, Any]], list[int]]:
    """Convert bounded CellData into the preview's exact snapshot contract."""
    sheets = {item["properties"]["title"]: item for item in response["sheets"]}
    if DATA_TAB not in sheets or CONTROL_TAB not in sheets:
        raise ValueError("required data or control tab is missing")
    data = sheets[DATA_TAB]["data"][0]
    rows = []
    free = []
    for offset, item in enumerate(data.get("rowData", [])):
        number = data["startRow"] + offset + 1
        values = item.get("values", [])
        cells = [values[index] if index < len(values) else {} for index in range(11)]
        inputs = [cells[index] for index in (0, 1, 2, 3, 4, 6, 7)]
        if not any(_value(cell) or cell.get("userEnteredValue") for cell in inputs):
            validated = cells[0].get("userEnteredFormat", {}).get(
                "numberFormat", {}
            ).get("type") == "DATE" and all(
                cells[index].get("dataValidation", {}).get("condition", {}).get("type")
                == kind
                for index, kind in (
                    (2, "ONE_OF_LIST"),
                    (4, "ONE_OF_LIST"),
                    (6, "ONE_OF_LIST"),
                    (7, "ONE_OF_RANGE"),
                )
            )
            if validated and not any(cell.get("userEnteredValue") for cell in cells):
                free.append(number)
            continue
        record = {
            letter: _input_cell(cells[index], letter)
            for index, letter in (
                (0, "A"),
                (1, "B"),
                (2, "C"),
                (3, "D"),
                (4, "E"),
                (6, "G"),
                (7, "H"),
            )
        }
        if not record["A"]["effective"] or not record["D"]["effective"]:
            raise ValueError(f"incomplete input row {number}")
        rows.append({"row": number, "cells": record})
    control = sheets[CONTROL_TAB]["data"][0]
    control_rows = control.get("rowData", [])
    if (
        not control_rows
        or tuple(
            cell.get("userEnteredValue", {}).get("stringValue")
            for cell in control_rows[0].get("values", [])[:3]
        )
        != HEADERS
    ):
        raise ValueError("control tab headers differ from expected format")
    relations = []
    empty_control_row = False
    for offset, item in enumerate(control_rows[1:], 2):
        values = item.get("values", [])
        if any(
            "formulaValue" in cell.get("userEnteredValue", {}) for cell in values[:3]
        ):
            raise ValueError(f"control relation contains a formula on row {offset}")
        entries = [_value(values[i]) if i < len(values) else "" for i in range(3)]
        if not any(entries):
            if any(
                cell.get("userEnteredValue") or cell.get("effectiveValue")
                for cell in values[:3]
            ):
                raise ValueError(f"unexpected control value on row {offset}")
            empty_control_row = True
            continue
        if empty_control_row:
            raise ValueError("control relations contain a gap")
        if not all(entries) or not entries[1].removesuffix(".0").isdigit():
            raise ValueError(f"invalid control relation on row {offset}")
        relations.append(
            {
                "import_key": entries[0],
                "row": int(float(entries[1])),
                "allocation": entries[2],
            }
        )
    return (
        {"schema_version": "1.0", "sheet_id": spreadsheet_id, "rows": rows},
        relations,
        free,
    )


def local_oauth_session(client_secrets: Path, token_path: Path) -> AuthorizedSession:
    """Authenticate locally; keep secrets and refresh token outside Git."""
    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if credentials is None or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                str(client_secrets), SCOPES
            )
            credentials = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.touch(mode=0o600, exist_ok=True)
        token_path.chmod(0o600)
        token_path.write_text(credentials.to_json(), encoding="utf-8")
    return AuthorizedSession(credentials)


class GoogleSheetsGateway:
    """Read and update a single spreadsheet through the Sheets REST API."""

    def __init__(self, spreadsheet_id: str, session: AuthorizedSession):
        self.spreadsheet_id = spreadsheet_id
        self.session = session
        self._ids: tuple[int, int] | None = None

    def _request(self, method: str, suffix: str = "", **kwargs: Any) -> dict[str, Any]:
        url = f"{API}/{quote(self.spreadsheet_id, safe='')}{suffix}"
        response = self.session.request(method, url, timeout=60, **kwargs)
        response.raise_for_status()
        return response.json()

    def read(self) -> tuple[dict[str, Any], list[dict[str, Any]], list[int]]:
        metadata = self._request(
            "GET", params={"fields": "sheets(properties,protectedRanges)"}
        )
        sheets = {item["properties"]["title"]: item for item in metadata["sheets"]}
        if DATA_TAB not in sheets or CONTROL_TAB not in sheets:
            raise ValueError("required data or control tab is missing")
        data = sheets[DATA_TAB]
        control = sheets[CONTROL_TAB]
        check_input_protections(data)
        check_input_protections(control, start_row=1, columns=((0, 3),))
        self._ids = (data["properties"]["sheetId"], control["properties"]["sheetId"])
        end = data["properties"]["gridProperties"]["rowCount"]
        control_end = control["properties"]["gridProperties"]["rowCount"]
        response = self._request(
            "GET",
            params={
                "ranges": [
                    f"'{DATA_TAB}'!A3:K{end}",
                    f"'{CONTROL_TAB}'!A1:C{control_end}",
                ],
                "includeGridData": "true",
                "fields": (
                    "sheets(properties(sheetId,title),data(startRow,rowData(values("
                    "userEnteredValue,effectiveValue,formattedValue,dataValidation,"
                    "userEnteredFormat(numberFormat)))))"
                ),
            },
        )
        return parse_sheet_state(response, self.spreadsheet_id)

    def sheet_ids(self) -> tuple[int, int]:
        if self._ids is None:
            raise ValueError("read the destination before requesting sheet IDs")
        return self._ids

    def batch_update(self, requests: list[dict[str, Any]]) -> None:
        response = self._request("POST", ":batchUpdate", json={"requests": requests})
        if len(response.get("replies", [])) != len(requests):
            raise ValueError("uncertain write result: incomplete batch response")

    def initialize_control_tab(self) -> None:
        """Create the hidden control tab on a private copy before any import."""
        metadata = self._request(
            "GET",
            params={"fields": "sheets(properties(sheetId,title),protectedRanges)"},
        )
        if any(
            item["properties"]["title"] == CONTROL_TAB for item in metadata["sheets"]
        ):
            return
        data = next(
            item
            for item in metadata["sheets"]
            if item["properties"]["title"] == DATA_TAB
        )
        check_input_protections(data)
        used_ids = {item["properties"]["sheetId"] for item in metadata["sheets"]}
        sheet_id = secrets.randbelow(2**31 - 1)
        while sheet_id in used_ids:
            sheet_id = secrets.randbelow(2**31 - 1)
        header = {
            "updateCells": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": 0,
                    "endRowIndex": 1,
                    "startColumnIndex": 0,
                    "endColumnIndex": 3,
                },
                "rows": [
                    {
                        "values": [
                            {"userEnteredValue": {"stringValue": value}}
                            for value in HEADERS
                        ]
                    }
                ],
                "fields": "userEnteredValue",
            }
        }
        self.batch_update(
            [
                {
                    "addSheet": {
                        "properties": {
                            "sheetId": sheet_id,
                            "title": CONTROL_TAB,
                            "hidden": True,
                        }
                    }
                },
                header,
            ]
        )
        self.read()
