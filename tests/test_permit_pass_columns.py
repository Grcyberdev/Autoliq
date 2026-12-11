import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import automation_utils


def test_detect_form1_doc_columns_standard_and_reordered():
    # Standard Assam Excise Form No. 1 layout (matching endorsed_trucks_1_12.xlsx + ProductCode)
    standard_headers = [
        ["S.No", "Supplier", "Pass Number", "Indent Number", "Permit Number", "Transporter", "Vehicle Number", "Pass Date", "Consignee", "Product Code", "Liquor Type", "Product Size", "Quantity"],
        ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13"],
    ]
    permit_idx, pass_idx, labels = automation_utils.detect_form1_doc_columns(standard_headers)
    assert permit_idx == 4, f"Expected permit col 4, got {permit_idx}"
    assert pass_idx == 2, f"Expected pass col 2, got {pass_idx}"

    # Reordered headers with date columns placed before number columns (must ignore date columns)
    reordered_headers = [
        ["Sl", "Supplier", "Permit Date", "Import Permit No.", "Pass Date", "Transport Pass No.", "Vehicle No", "Date"],
    ]
    permit_idx2, pass_idx2, _ = automation_utils.detect_form1_doc_columns(reordered_headers)
    assert permit_idx2 == 3, f"Expected permit col 3, got {permit_idx2}"
    assert pass_idx2 == 5, f"Expected pass col 5, got {pass_idx2}"

    # Empty / missing headers fallback safely to defaults (4, 2)
    permit_def, pass_def, _ = automation_utils.detect_form1_doc_columns([])
    assert (permit_def, pass_def) == (4, 2)


def test_sanitize_and_merge_doc_numbers():
    assert automation_utils.sanitize_excise_doc_number("  IP/2026/\n00123  ") == "IP/2026/00123"
    assert automation_utils.sanitize_excise_doc_number("11-Dec-2026") == ""
    assert automation_utils.sanitize_excise_doc_number("2026-12-11") == ""
    assert automation_utils.sanitize_excise_doc_number("N/A") == ""
    assert automation_utils.sanitize_excise_doc_number("-") == ""

    merged = automation_utils.merge_doc_numbers(
        "IP/2026/101, IP/2026/102",
        ["IP/2026/102", "IP/2026/103", "11-Dec-2026", ""]
    )
    assert merged == "IP/2026/101, IP/2026/102, IP/2026/103"


def test_sort_endorsements_sheet_spans_all_11_columns():
    mock_sheet = MagicMock()
    mock_sheet.title = "Truck Endorsements"
    mock_sheet.get_all_values.return_value = [
        ["DateofEndorsement", "Supplier", "TruckNumber", "LiqourTypes", "TotalQuantity", "Status", "DateArrived", "DateCompleted", "Bifurcation", "PermitNumber", "PassNumber"],
        ["10-Dec-2026", "BBBPL", "AS01MC8134", "Rum", "900", "Unloading", "11-Dec-2026", "", "Rum (Full: 900)", "IP/101", "TP/201"],
        ["11-Dec-2026", "JIL", "AS01UC8440", "Whisky", "800", "Not Arrived", "", "", "Whisky (Qtr: 800)", "IP/102", "TP/202"],
    ]
    automation_utils.sort_endorsements_sheet(mock_sheet)
    assert mock_sheet.sort.called
    assert mock_sheet.sort.call_args[1]["range"] == "A2:K3"


def test_generate_whatsapp_reports_supports_12_col_and_10_col_rows():
    checkpoint = {
        "11-Dec-2026": {
            "AS01MC8134": {
                "_TelegramSupplier": "United Spirits Limited",
                "McDowell's Rum": {"Full": 100}
            }
        }
    }
    row_12 = [
        "11-Dec-2026", "USL", "AS01MC8134", "McDowell's Rum", "100",
        "Not Arrived", "", "", "McDowell's Rum (Full: 100)",
        "IP/2026/9988", "TP/2026/4411", "United Spirits Limited"
    ]
    row_10 = [
        "11-Dec-2026", "USL", "AS01MC8134", "McDowell's Rum", "100",
        "Not Arrived", "", "", "McDowell's Rum (Full: 100)",
        "United Spirits Limited"
    ]

    rep_12 = automation_utils.generate_whatsapp_reports([row_12], checkpoint, "New Liqour Endorsement")
    rep_10 = automation_utils.generate_whatsapp_reports([row_10], checkpoint, "New Liqour Endorsement")

    assert len(rep_12) == 1 and len(rep_10) == 1
    assert "United Spirits Limited" in rep_12[0]
    assert "IP/2026/9988" not in rep_12[0].split("Supplier:")[1].splitlines()[0]
    assert rep_12[0] == rep_10[0]
