"""Extract stored XLSX cells and saved formula results without recalculating the workbook."""

import json
import math
from collections.abc import Generator
from io import BytesIO

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet._reader import FORMULA_TAG, VALUE_TAG, WorkSheetParser, _cast_number
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

from services.attachment_errors import AttachmentError
from services.local_work import check_local_cancelled


class _SpreadsheetCellParser(WorkSheetParser):
    """Read formulas and saved values from the same stored worksheet cells."""

    def parse_cell(self, element) -> dict:
        """Decode the saved value, then resolve the formula on the same XML node."""
        check_local_cancelled()
        formula_element = element.find(FORMULA_TAG)
        if formula_element is None:
            cell = super().parse_cell(element)
            if isinstance(cell["value"], float) and not math.isfinite(cell["value"]):
                raise ValueError("Spreadsheet contains a non-finite numeric cell.")
            return cell
        stored_type = element.get("t", "n")
        stored_value = element.find(VALUE_TAG)
        # openpyxl attempts integer conversion for these literals before returning the formula cache.
        if stored_type == "n" and stored_value is not None and stored_value.text:
            if stored_value.text.strip().lower() in {
                "nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity",
            }:
                stored_value.text = None
        cell = super().parse_cell(element)
        if element.get("r") is None and formula_element.get("t") == "shared":
            # The base parser infers coordinates for cells without an explicit reference.
            element.set("r", f"{get_column_letter(cell['column'])}{cell['row']}")
        formula = self.parse_formula(element)
        if isinstance(formula, ArrayFormula):
            result = {
                "formula": None if formula.text == "=" else formula.text,
                "formula_type": "array", "range": formula.ref,
            }
        elif isinstance(formula, DataTableFormula):
            result = {"formula": None, "formula_type": "data_table", "range": formula.ref}
        else:
            result = {"formula": None if formula == "=" else formula}
            if formula == "=" and formula_element.get("t") == "shared":
                result["formula_type"] = "shared"
        value = cell["value"]
        if stored_type == "str" and value is None and stored_value is not None:
            # An explicit empty string cache is distinct from an absent result.
            value = ""
        elif stored_type == "n" and cell["data_type"] == "e":
            # openpyxl reports a date conversion error for an out-of-range numeric serial.
            raw_value = stored_value.text if stored_value is not None else None
            if raw_value is None:
                value = None
            else:
                try:
                    value = _cast_number(raw_value)
                except (TypeError, ValueError):
                    value = None
        if isinstance(value, float) and not math.isfinite(value):
            value = None
        key = "saved_error" if stored_type == "e" and value is not None else "saved_value"
        result[key] = value
        cell["formula_result"] = result
        return cell


def spreadsheet_sections(
    path: str, data: bytes, notes: list[str], *, max_cells: int,
) -> Generator[str, None, None]:
    """Extract labelled cells with saved formula results and report missing or error values."""
    workbook = load_workbook(
        BytesIO(data), read_only=True, data_only=True, keep_links=False
    )
    cells = 0
    formula_cells = 0
    missing_results = errors = 0
    try:
        for sheet in workbook.worksheets:
            check_local_cancelled()
            yield f"Sheet: {sheet.title}"
            # The public row iterator pads gaps; inspect stored XML cells.
            with sheet._get_source() as source:
                parser = _SpreadsheetCellParser(
                    source, sheet._shared_strings, data_only=True,
                    epoch=workbook.epoch,
                    date_formats=workbook._date_formats,
                    timedelta_formats=workbook._timedelta_formats,
                )
                for _, row in parser.parse():
                    check_local_cancelled()
                    cells += len(row)
                    if cells > max_cells:
                        raise AttachmentError(
                            "attachment_too_large",
                            f"Spreadsheet exceeds the local limit of {max_cells} stored cells.",
                            path, 413,
                        )
                    values = []
                    for cell in row:
                        value = cell["value"]
                        result = cell.get("formula_result")
                        if result is not None:
                            if not formula_cells:
                                yield "Formula results are saved workbook data and may be out of date."
                            formula_cells += 1
                            if "saved_error" in result:
                                errors += 1
                            elif result["saved_value"] is None:
                                missing_results += 1
                            value = json.dumps(
                                result, ensure_ascii=False, allow_nan=False,
                                separators=(",", ":"), default=str,
                            )
                        if value is not None:
                            values.append(f"{get_column_letter(cell['column'])}{cell['row']}={value}")
                    if values:
                        yield "\t".join(values)
        if formula_cells > missing_results:
            notes.append("Saved formula results may be out of date.")
        issues = []
        if missing_results:
            noun = "value" if missing_results == 1 else "values"
            issues.append(f"{missing_results:,} missing {noun}")
        if errors:
            noun = "error" if errors == 1 else "errors"
            issues.append(f"{errors:,} saved {noun}")
        if issues:
            notes.append(f"Found {' and '.join(issues)} in formula results.")
    finally:
        workbook.close()
