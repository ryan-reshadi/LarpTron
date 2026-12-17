"""Read cached workbook values in a separate, time-limited process."""

import io
import json
import math
import re
import sys
import zipfile


def _value(value):
    if type(value) is float and math.isfinite(value):
        return str(int(value)) if value.is_integer() else str(value)
    if type(value) in (int, str):
        return str(value).strip()
    return ""


def read(body, year):
    from python_calamine import CalamineWorkbook, SheetTypeEnum, SheetVisibleEnum

    if body.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            files = archive.infolist()
            if (
                len(files) > 500
                or "xl/workbook.xml" not in archive.namelist()
                or sum(f.file_size for f in files) > 24_000_000
            ):
                return {}
    elif not body.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return {}
    sheets = []
    units = set()
    budget = 160_000
    chars = 1_500_000
    with CalamineWorkbook.from_filelike(io.BytesIO(body)) as book:
        if len(book.sheets_metadata) > 40:
            return {}
        for meta in book.sheets_metadata:
            if (
                meta.visible != SheetVisibleEnum.Visible
                or meta.typ != SheetTypeEnum.WorkSheet
            ):
                continue
            sheet = book.get_sheet_by_name(meta.name)
            if sheet.end is None:
                continue
            height, width = (x + 1 for x in sheet.end)
            budget -= height * width
            if budget < 0 or height > 12000 or width > 512:
                return {}
            rows = []
            present = False
            for row in sheet.to_python(skip_empty_area=False):
                values = [_value(v) for v in row]
                chars -= sum(map(len, values))
                if chars < 0:
                    return {}
                if year in values:
                    present = True
                for value in values:
                    if match := re.match(
                        r"^\*?\s*units?\s*:\s*([^.\n;]{1,55})(?:[.\n;]|$)", value, re.I
                    ):
                        units.add(match[1].strip())
                rows.append(values)
            if present:
                sheets.append([meta.name, rows])
    return {"units": sorted(units), "sheets": sheets}


if __name__ == "__main__":
    body = sys.stdin.buffer.read(5_000_000)
    if len(body) < 5_000_000:
        json.dump(read(body, sys.argv[1]), sys.stdout)
