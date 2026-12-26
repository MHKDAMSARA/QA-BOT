"""Write an Excel file (.xlsx) with the standard library only: a zip of XML files.

The workbook of a run has four sheets, like the sheets of a manual QA team:
Summary, Test cases, Test run and Bugs. The header row is frozen and has a filter,
results have colours, and the Result column has a drop-down list.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Sequence
from xml.sax.saxutils import escape

Cell = str | int | float | None
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# style ids: 0 normal, 1 header, 2 passed, 3 failed, 4 other result, 5 wrapped text, 6 bold
_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="6"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF144489"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFDBE8FB"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFEE2E2"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFF2F4F7"/></patternFill></fill></fills>
<borders count="2"><border/><border><bottom style="thin"><color rgb="FFD0D5DD"/></bottom></border></borders>
<cellStyleXfs count="1"><xf/></cellStyleXfs>
<cellXfs count="7">
<xf fontId="0" fillId="0" borderId="0" applyAlignment="1"><alignment vertical="top"/></xf>
<xf fontId="1" fillId="2" borderId="1" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center"/></xf>
<xf fontId="2" fillId="3" borderId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf fontId="2" fillId="4" borderId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf fontId="0" fillId="5" borderId="0" applyFill="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf fontId="0" fillId="0" borderId="0" applyAlignment="1"><alignment wrapText="1" vertical="top"/></xf>
<xf fontId="2" fillId="0" borderId="0" applyFont="1" applyAlignment="1"><alignment vertical="top"/></xf>
</cellXfs></styleSheet>"""

RESULT_STYLE = {"Passed": 2, "Failed": 3}


class Sheet:
    def __init__(self, name: str, header: Sequence[str], widths: Sequence[int], *, results_column: int | None = None,
                 wrap: Sequence[int] = (), key_value: bool = False) -> None:
        self.name = name[:31]
        self.header = list(header)
        self.widths = list(widths)
        self.rows: list[list[Cell]] = []
        self.results_column = results_column  # 0-based column with Passed/Failed/...
        self.wrap = set(wrap)
        self.key_value = key_value  # a sheet of "name: value" rows, without a header row

    def add(self, *cells: Cell) -> None:
        self.rows.append(list(cells))


def _column(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _cell(ref: str, value: Cell, style: int) -> str:
    if value is None or value == "":
        return f'<c r="{ref}" s="{style}"/>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'
    text = escape(_BAD_XML.sub("", str(value)))[:32000]
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def _sheet_xml(sheet: Sheet) -> str:
    rows = [] if sheet.key_value else [sheet.header]
    body: list[str] = []
    for r, row in enumerate(rows + sheet.rows, start=1):
        cells = []
        for c, value in enumerate(row):
            if r == 1 and not sheet.key_value:
                style = 1
            elif sheet.key_value and c == 0:
                style = 6
            elif sheet.results_column == c:
                style = RESULT_STYLE.get(str(value), 4)
            elif c in sheet.wrap:
                style = 5
            else:
                style = 0
            cells.append(_cell(f"{_column(c)}{r}", value, style))
        body.append(f'<row r="{r}">{"".join(cells)}</row>')
    last = len(rows) + len(sheet.rows)
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(sheet.widths))
    view = ("<sheetViews><sheetView workbookViewId=\"0\"><pane ySplit=\"1\" topLeftCell=\"A2\" activePane=\"bottomLeft\" state=\"frozen\"/>"
            "</sheetView></sheetViews>") if not sheet.key_value else "<sheetViews><sheetView workbookViewId=\"0\"/></sheetViews>"
    extra = ""
    if not sheet.key_value and last > 1:
        extra += f'<autoFilter ref="A1:{_column(len(sheet.header) - 1)}{last}"/>'
    if sheet.results_column is not None and last > 1:
        col = _column(sheet.results_column)
        extra += (f'<dataValidations count="1"><dataValidation type="list" allowBlank="1" sqref="{col}2:{col}{last}">'
                  '<formula1>"Passed,Failed,Blocked,Not run"</formula1></dataValidation></dataValidations>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{view}<cols>{cols}</cols><sheetData>{''.join(body)}</sheetData>{extra}</worksheet>")


def workbook(sheets: Sequence[Sheet]) -> bytes:
    """The bytes of an .xlsx file with these sheets."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1))
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   f"{overrides}</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   "</Relationships>")
        names = "".join(f'<sheet name="{escape(s.name)}" sheetId="{i}" r:id="rId{i}"/>' for i, s in enumerate(sheets, start=1))
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   f"<sheets>{names}</sheets></workbook>")
        rels = "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1))
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'{rels}<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml", _STYLES)
        for i, sheet in enumerate(sheets, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _sheet_xml(sheet))
    return out.getvalue()
