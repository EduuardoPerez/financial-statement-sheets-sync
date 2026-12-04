"""Synthetic Google Sheets response parsing at the API boundary."""

import pytest

from financial_statement_sheets_sync.google_gateway import (
    check_input_protections,
    parse_sheet_state,
)


def test_parse_state_keeps_formula_and_finds_only_empty_input_rows():
    response = {
        "sheets": [
            {
                "properties": {"sheetId": 1, "title": "Transacciones ARS"},
                "data": [
                    {
                        "startRow": 2,
                        "rowData": [
                            {
                                "values": [
                                    {
                                        "formattedValue": "2026-01-12",
                                        "effectiveValue": {"numberValue": 46034},
                                    },
                                    {"effectiveValue": {"stringValue": "Synthetic"}},
                                    {"effectiveValue": {"stringValue": "ARS"}},
                                    {
                                        "userEnteredValue": {"formulaValue": "=-40-60"},
                                        "effectiveValue": {"numberValue": -100},
                                    },
                                    {"effectiveValue": {"stringValue": "Card"}},
                                    {},
                                    {"effectiveValue": {"stringValue": "January"}},
                                    {"effectiveValue": {"stringValue": "Food"}},
                                ]
                            },
                            {
                                "values": [
                                    {
                                        "userEnteredFormat": {
                                            "numberFormat": {"type": "DATE"}
                                        }
                                    },
                                    {},
                                    {
                                        "dataValidation": {
                                            "condition": {"type": "ONE_OF_LIST"}
                                        }
                                    },
                                    {},
                                    {
                                        "dataValidation": {
                                            "condition": {"type": "ONE_OF_LIST"}
                                        }
                                    },
                                    {},
                                    {
                                        "dataValidation": {
                                            "condition": {"type": "ONE_OF_LIST"}
                                        }
                                    },
                                    {
                                        "dataValidation": {
                                            "condition": {"type": "ONE_OF_RANGE"}
                                        }
                                    },
                                    {},
                                    {},
                                    {},
                                ]
                            },
                        ],
                    }
                ],
            },
            {
                "properties": {"sheetId": 2, "title": "_Import Control"},
                "data": [
                    {
                        "startRow": 0,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"stringValue": "import_key"}},
                                    {"userEnteredValue": {"stringValue": "row"}},
                                    {"userEnteredValue": {"stringValue": "allocation"}},
                                ]
                            },
                            {
                                "values": [
                                    {"effectiveValue": {"stringValue": "charge:a"}},
                                    {"effectiveValue": {"numberValue": 3}},
                                    {"effectiveValue": {"stringValue": "-100"}},
                                ]
                            },
                        ],
                    }
                ],
            },
        ]
    }
    destination, relations, free = parse_sheet_state(response, "copy-id")
    assert destination["sheet_id"] == "copy-id"
    assert destination["rows"][0]["cells"]["A"] == {"effective": "2026-01-12"}
    assert destination["rows"][0]["cells"]["D"] == {
        "effective": "-100",
        "formula": "=-40-60",
    }
    assert free == [4]
    assert relations == [{"import_key": "charge:a", "row": 3, "allocation": "-100"}]


def test_unvalidated_empty_row_is_not_available():
    response = {
        "sheets": [
            {
                "properties": {"title": "Transacciones ARS"},
                "data": [
                    {"startRow": 486, "rowData": [{"values": [{} for _ in range(11)]}]}
                ],
            },
            {
                "properties": {"title": "_Import Control"},
                "data": [
                    {
                        "startRow": 0,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"stringValue": name}}
                                    for name in ("import_key", "row", "allocation")
                                ]
                            }
                        ],
                    }
                ],
            },
        ]
    }
    assert parse_sheet_state(response, "copy-id")[2] == []


def test_control_formula_with_empty_result_is_not_treated_as_free():
    response = {
        "sheets": [
            {"properties": {"title": "Transacciones ARS"}, "data": [{"startRow": 2}]},
            {
                "properties": {"title": "_Import Control"},
                "data": [
                    {
                        "startRow": 0,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"stringValue": name}}
                                    for name in ("import_key", "row", "allocation")
                                ]
                            },
                            {
                                "values": [
                                    {
                                        "userEnteredValue": {
                                            "formulaValue": '=IF(TRUE,"","")'
                                        }
                                    }
                                ]
                            },
                        ],
                    }
                ],
            },
        ]
    }

    with pytest.raises(ValueError, match="control"):
        parse_sheet_state(response, "copy-id")


def test_control_formula_with_nonempty_result_is_not_a_literal_relation():
    response = {
        "sheets": [
            {"properties": {"title": "Transacciones ARS"}, "data": [{"startRow": 2}]},
            {
                "properties": {"title": "_Import Control"},
                "data": [
                    {
                        "startRow": 0,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"stringValue": name}}
                                    for name in ("import_key", "row", "allocation")
                                ]
                            },
                            {
                                "values": [
                                    {
                                        "userEnteredValue": {
                                            "formulaValue": '="charge:a"'
                                        },
                                        "effectiveValue": {"stringValue": "charge:a"},
                                    },
                                    {"effectiveValue": {"numberValue": 3}},
                                    {"effectiveValue": {"stringValue": "-100"}},
                                ]
                            },
                        ],
                    }
                ],
            },
        ]
    }

    with pytest.raises(ValueError, match="control"):
        parse_sheet_state(response, "copy-id")


def test_protected_input_columns_block_writer():
    sheet = {
        "protectedRanges": [
            {
                "range": {
                    "startRowIndex": 2,
                    "endRowIndex": 500,
                    "startColumnIndex": 3,
                    "endColumnIndex": 4,
                },
                "warningOnly": False,
            }
        ]
    }
    with pytest.raises(ValueError, match="protected"):
        check_input_protections(sheet)
    sheet["protectedRanges"][0]["warningOnly"] = True
    check_input_protections(sheet)
