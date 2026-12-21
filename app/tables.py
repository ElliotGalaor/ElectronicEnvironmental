"""Reading tabular files (CSV, TSV, TXT, XLSX, XLSM, XLSB, XLS) and detecting the columns of a BOM."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser

from .db import REACH_STATUSES, ROHS_STATUSES, ValidationError, clean_status, strip_accents


class TableError(ValueError):
    pass


class FileReadError(TableError):
    """The file itself cannot be read, or holds no line: choosing its columns cannot help."""


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise TableError("Unrecognised file encoding")


_ZIP = b"PK\x03\x04"
_OLE2 = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # compound document: Excel 97-2003 (.xls)


def _excel_format(data: bytes) -> str | None:
    """Excel format given by the content of the file, whatever its extension: "xlsx" (also .xlsm), "xlsb", "xls",
    or None for a text file (CSV, TSV, or an HTML table saved with the .xls extension by many web exports)."""
    if data.startswith(_ZIP):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = set(z.namelist())
        except zipfile.BadZipFile as exc:
            raise TableError("Unreadable Excel file: the file is damaged") from exc
        if "xl/workbook.bin" in names:
            return "xlsb"
        if "xl/workbook.xml" in names:
            return "xlsx"
        raise TableError("This file is a ZIP archive, not an Excel workbook")
    if data.startswith(_OLE2):
        return "xls"
    return None


def read_rows(data: bytes, filename: str) -> list[list[str]]:
    """Return every row of the file as a list of strings (for a workbook, the sheet holding the table)."""
    try:
        return _read_rows(data)
    except FileReadError:
        raise
    except TableError as exc:
        raise FileReadError(str(exc)) from exc


def _read_rows(data: bytes) -> list[list[str]]:
    fmt = _excel_format(data)
    if fmt == "xlsx":
        return _read_xlsx(data)
    if fmt == "xlsb":
        return _read_xlsb(data)
    if fmt == "xls":
        return _read_xls(data)

    text = _decode(data)
    if re.search(r"<table[\s>]", text[:200000], re.I):
        rows = _html_table(text)
        if rows:
            return rows
    if "\x00" in text[:20000]:
        raise TableError("This file is neither a text table (CSV, TXT) nor an Excel workbook")
    # Line endings of every system: CRLF (Windows), LF, and CR alone (Excel for Mac "CSV (Macintosh)")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    sample = text[:20000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        counts = {d: sample.count(d) for d in ";,\t|"}
        delimiter = max(counts, key=counts.get)
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    except csv.Error as exc:
        raise TableError(f"Unreadable text file: {exc}") from exc
    rows = [[c.strip() for c in r] for r in rows]
    while rows and not any(rows[-1]):
        rows.pop()
    if not rows:
        raise TableError("The file is empty")
    return rows


def _trim(rows: list[list[str]]) -> list[list[str]]:
    """Drop the empty rows at the end. Empty rows inside are kept, so that row numbers match the file."""
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    return rows


def _read_xlsx(data: bytes) -> list[list[str]]:
    """Excel workbook (.xlsx, .xlsm)."""
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise TableError("openpyxl is required to read Excel files") from exc
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise TableError(f"Unreadable Excel file: {exc}") from exc
    active = wb.active.title if wb.active is not None else None
    return _pick_sheet([
        (_trim([["" if v is None else _cell_str(v) for v in row] for row in ws.iter_rows(values_only=True)]),
         getattr(ws, "sheet_state", "visible") == "visible", ws.title == active)
        for ws in wb.worksheets
    ])


def _sheet_score(rows: list[list[str]]) -> int:
    """How much a sheet looks like a table of components: known column names in its first rows."""
    names = {s for synonyms in COLUMN_SYNONYMS.values() for s in synonyms}
    return sum(1 for row in rows[:25] for cell in row if norm_header(cell) in names)


def _pick_sheet(sheets: list[tuple[list[list[str]], bool, bool]]) -> list[list[str]]:
    """The sheet holding the table, among (rows, visible, active): a cover or revision sheet placed first, or a
    hidden list of values, is skipped. Visible sheets first; the one with the most known column names wins, then
    the active sheet, then the first one."""
    filled = [s for s in sheets if s[0]]
    if not filled:
        raise TableError("The Excel workbook is empty")
    candidates = [s for s in filled if s[1]] or filled
    return max(candidates, key=lambda s: (_sheet_score(s[0]), s[2]))[0]


def _read_xls(data: bytes) -> list[list[str]]:
    """Excel 97-2003 workbook (.xls)."""
    try:
        import xlrd
    except ImportError as exc:  # pragma: no cover
        raise TableError("xlrd is required to read .xls files") from exc
    try:
        wb = xlrd.open_workbook(file_contents=data)
    except Exception as exc:
        hint = " (a password-protected workbook cannot be read: remove the password)" if "encrypt" in str(exc).lower() else ""
        raise TableError(f"Unreadable Excel file: {exc}{hint}") from exc

    def value(cell) -> str:
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                return _cell_str(xlrd.xldate_as_datetime(cell.value, wb.datemode))
            except (ValueError, OverflowError):
                return _cell_str(cell.value)
        if cell.ctype == xlrd.XL_CELL_BOOLEAN:
            return "TRUE" if cell.value else "FALSE"
        if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
            return ""
        return _cell_str(cell.value)

    return _pick_sheet([
        (_trim([[value(c) for c in sheet.row(i)] for i in range(sheet.nrows)]), sheet.visibility == 0, False)
        for sheet in wb.sheets()
    ])


class _TableParser(HTMLParser):
    """Rows of the HTML tables of a page: [[cell, ...], ...] for each table."""

    def __init__(self):
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self.tables.append([])
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "table":
            self._depth = max(0, self._depth - 1)
        elif self._depth == 1 and tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif self._depth == 1 and tag == "tr" and self._row is not None:
            self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _html_table(text: str) -> list[list[str]]:
    """Largest table of an HTML page: many ".xls" exports from web applications are HTML tables."""
    parser = _TableParser()
    parser.feed(text)
    return _trim(max(parser.tables, key=len, default=[]))


def _read_xlsb(data: bytes) -> list[list[str]]:
    """Excel binary workbook (.xlsb)."""
    try:
        from pyxlsb import open_workbook
    except ImportError as exc:  # pragma: no cover
        raise TableError("pyxlsb is required to read .xlsb files") from exc
    try:
        sheets = []
        with open_workbook(io.BytesIO(data)) as wb:
            for sheet in wb.sheets:
                with wb.get_sheet(sheet) as ws:
                    sheets.append((_trim([["" if c.v is None else _cell_str(c.v) for c in row] for row in ws.rows()]), True, False))
    except Exception as exc:
        raise TableError(f"Unreadable Excel file: {exc}") from exc
    return _pick_sheet(sheets)


def _cell_str(v) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == datetime.min.time() else v.isoformat(sep=" ", timespec="minutes")
    if isinstance(v, date):
        return v.isoformat()
    return str(v).strip()


def norm_header(h: str) -> str:
    h = strip_accents(h or "").lower()
    h = re.sub(r"[^a-z0-9]+", " ", h)
    return re.sub(r"\s+", " ", h).strip()


# Header synonyms (already normalised: lower case, no accents, no punctuation).
# French synonyms are kept: BOMs exported by French-language tools must still be recognised.
COLUMN_SYNONYMS: dict[str, list[str]] = {
    "mpn": [
        "mpn", "manufacturer part number", "manufacturer part no", "manufacturer part", "mfr part number",
        "mfr part", "mfr part no", "mfg part number", "mfg part", "mfr pn", "mfg pn", "part number", "part no",
        "pn", "p n", "reference fabricant", "ref fabricant", "ref fab", "reference constructeur",
        "ref constructeur", "numero de piece", "manufacturer pn", "mfr p n", "mfr ref",
        "manufacturer part number 1", "mpn 1", "reference composant", "ref composant",
    ],
    "manufacturer": [
        "manufacturer", "manufacturer name", "mfr", "mfr name", "mfg", "mfg name", "manufacturer 1", "fabricant",
        "constructeur", "marque", "vendor", "brand", "make", "nom fabricant",
        "mf",  # EAGLE / Fusion attribute
    ],
    # Company part number (ERP / PLM), shown next to the manufacturer part number
    "internal_ref": [
        "internal ref", "internal reference", "internal part number", "internal part no", "internal pn", "internal p n",
        "internal code", "company part number", "company pn", "cpn", "customer part number", "customer pn",
        "erp code", "erp reference", "sap code", "sap number", "material number", "part code", "article number",
        "article no", "ref interne", "reference interne", "code interne", "code article", "ref article",
        "reference article", "numero article", "numero d article",
    ],
    "description": ["description", "designation", "desc", "libelle", "value description", "comment", "commentaire"],
    "quantity": ["qty", "quantity", "quantite", "qte", "qt", "nb", "nombre", "quantity per pcb", "qty per board",
                 "qnty"],  # KiCad's older BOM scripts
    "designator": [
        "designator", "designators", "refdes", "ref des", "reference designator", "reference designators",
        "repere", "reperes", "references", "repere topologique", "reperes topologiques", "position", "positions",
        "refs",  # KiCad 8+ BOM export
    ],
    "value": ["value", "valeur", "val"],
    "dnp": ["dnp", "do not populate", "fitted", "populate", "monte", "non monte", "mounted", "assembly"],
    # Environmental statuses declared in the BOM (distributor or PLM export...)
    "rohs2": ["rohs2", "rohs 2", "rohs ii", "rohs 2011 65 ue", "rohs 2011 65 eu", "statut rohs 2", "rohs 2 status"],
    # "RoHS" alone: since July 2019, a stated RoHS compliance refers to Directive (EU) 2015/863 (RoHS 3)
    "rohs3": ["rohs3", "rohs 3", "rohs iii", "rohs 2015 863", "rohs 2015 863 ue", "rohs 2015 863 eu", "statut rohs 3",
              "rohs", "rohs status", "statut rohs", "rohs compliant", "rohs compliance", "conformite rohs"],
    "reach": ["reach", "reach status", "statut reach", "reach compliant", "reach compliance", "conformite reach", "reach svhc"],
}

_AMBIGUOUS_REFERENCE = {"reference", "ref", "references"}
# EAGLE / Fusion lists the designators under "Parts" (or "Part"), a word other tools use for part numbers or
# names: read as designators only when the content looks like designators
_DESIGNATOR_IF_CONTENT = {"parts", "part"}
_DESIGNATOR_VALUE_RE = re.compile(r"^\s*[A-Z]{1,4}\d+[A-Z]?(\s*[,;/ -]\s*[A-Z]{1,4}\d+[A-Z]?)*\s*$", re.I)


@dataclass
class ColumnMapping:
    header_row: int  # index of the header row (0 = first row, -1 = file without a header)
    headers: list[str]  # headers as written in the file
    columns: dict[str, int] = field(default_factory=dict)  # role -> column index
    labels: list[str] = field(default_factory=list)  # unique column names (see column_labels)
    status_values: dict[str, dict[str, str]] = field(default_factory=dict)  # see status_choices

    def to_dict(self) -> dict:
        labels = self.labels or self.headers
        return {
            "header_row": self.header_row + 1,
            "headers": labels,
            "columns": {role: labels[idx] for role, idx in self.columns.items()},
            "status_values": self.status_values,
        }


# ------------------------------------------------------------------ manual column mapping
# The mapping sent by the interface is a dictionary {field: column name}.
# "__none__" removes a wrongly detected field; the HEADER_ROW_KEY key sets the header row
# (row number in the file, 1 = first row; 0 = the file has no header row).

HEADER_ROW_KEY = "_header_row"
# Meaning chosen by the user for the RoHS / REACH status values written in the file:
# {"rohs": {"Compliant(YES)": "compliant", "TBD": "unknown"}, "reach": {...}}. "rohs" applies to the RoHS 2 and
# RoHS 3 columns. "unknown" = value not accepted (as if no status were given).
STATUS_VALUES_KEY = "_status_values"
STATUS_GROUPS = {"rohs": ("rohs2", "rohs3"), "reach": ("reach",)}
STATUS_CHOICES = {"rohs": ROHS_STATUSES, "reach": REACH_STATUSES}


def _status_group(role: str) -> str:
    return "reach" if role == "reach" else "rohs"


def status_choices(overrides: dict | None) -> dict[str, dict[str, str]]:
    """Validated status values chosen by the user (see STATUS_VALUES_KEY)."""
    raw = (overrides or {}).get(STATUS_VALUES_KEY) or {}
    if not isinstance(raw, dict):
        raise TableError("Status values: a JSON object is expected")
    out: dict[str, dict[str, str]] = {}
    for group, values in raw.items():
        if group not in STATUS_CHOICES or not isinstance(values, dict):
            raise TableError(f"Status values: unknown group {group!r} (expected: rohs, reach)")
        for value, status in values.items():
            if status not in STATUS_CHOICES[group]:
                raise TableError(f"Status values: invalid status {status!r} for {value!r}")
        out[group] = {str(v).strip(): s for v, s in values.items() if str(v).strip()}
    return out


def apply_status_choice(value: str, role: str, choices: dict[str, dict[str, str]]) -> str:
    """Status chosen by the user for a value of the file (same value, case ignored), or the value unchanged."""
    table = choices.get(_status_group(role))
    v = (value or "").strip()
    if not table or not v:
        return value
    if v in table:
        return table[v]
    folded = v.casefold()
    return next((s for k, s in table.items() if k.casefold() == folded), value)


def auto_status(value: str, role: str) -> str | None:
    """Status recognised automatically for a value of the file, or None."""
    try:
        return clean_status(value, REACH_STATUSES if role == "reach" else ROHS_STATUSES, role)
    except ValidationError:
        return None


def status_value_summary(rows: list[list[str]], header_row: int, columns: dict[str, int],
                         choices: dict[str, dict[str, str]], limit: int = 60) -> dict:
    """Distinct RoHS / REACH status values of the file, for the column mapping dialog:
    {group: [{value, count, auto, chosen}]} (most frequent first)."""
    out = {}
    for group, roles in STATUS_GROUPS.items():
        counts: dict[str, int] = {}
        for role in roles:
            i = columns.get(role)
            if i is None:
                continue
            for row in rows[header_row + 1:]:
                v = row[i].strip() if i < len(row) else ""
                if v:
                    counts[v] = counts.get(v, 0) + 1
        if counts:
            table = choices.get(group, {})
            folded = {k.casefold(): s for k, s in table.items()}
            out[group] = [
                {"value": v, "count": n, "auto": auto_status(v, roles[0]),
                 "chosen": table.get(v) or folded.get(v.casefold())}
                for v, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))[:limit]
            ]
    return out
NO_COLUMN = "__none__"

# Fields offered in the column mapping dialog for a BOM: (key, label, required)
BOM_FIELDS = [
    ("mpn", "Manufacturer part number", True),
    ("internal_ref", "Internal reference", False),
    ("manufacturer", "Manufacturer", False),
    ("designator", "Designators", False),
    ("quantity", "Quantity", False),
    ("description", "Description", False),
    ("value", "Value", False),
    ("dnp", "Do not populate (DNP)", False),
    ("rohs2", "RoHS 2", False),
    ("rohs3", "RoHS 3", False),
    ("reach", "REACH", False),
]


def column_labels(headers: list[str]) -> list[str]:
    """Unique name of each column: the header, "Column N" if empty, numbered if duplicated."""
    labels: list[str] = []
    for i, h in enumerate(headers):
        label = (h or "").strip() or f"Column {i + 1}"
        if label in labels:
            label = f"{label} (column {i + 1})"
        labels.append(label)
    return labels


def resolve_header_row(rows: list[list[str]], overrides: dict | None, detect) -> int:
    """Header row chosen by the user, otherwise detected. Returns an index (-1 = no header)."""
    raw = (overrides or {}).get(HEADER_ROW_KEY)
    if raw is None or raw == "":
        return detect(rows)
    try:
        n = int(raw)
    except (TypeError, ValueError) as exc:
        raise TableError(f"Invalid header row: {raw!r}") from exc
    if not 0 <= n <= len(rows):
        raise TableError(f"Header row {n} is outside the file (1 to {len(rows)}, or 0 if there is no header)")
    return n - 1


def table_headers(rows: list[list[str]], header_row: int) -> tuple[list[str], list[str]]:
    """Raw headers (padded to the table width) and unique column names."""
    width = max((len(r) for r in rows[: max(header_row, 0) + 200]), default=0)
    headers = [h.strip() for h in rows[header_row]] if header_row >= 0 else []
    headers += [""] * (width - len(headers))
    return headers, column_labels(headers)


def apply_overrides(columns: dict[str, int], labels: list[str], overrides: dict | None, allowed) -> None:
    """Apply the manual mapping {field: column name} on top of the detected columns."""
    allowed = set(allowed)
    for role, name in (overrides or {}).items():
        if role in (HEADER_ROW_KEY, STATUS_VALUES_KEY) or not name:
            continue
        if role not in allowed:
            raise TableError(f"Unknown field in the column mapping: {role!r}")
        if not isinstance(name, str):
            raise TableError(f"Column mapping: invalid column name for {role!r}")
        if name == NO_COLUMN:
            columns.pop(role, None)
            continue
        try:
            idx = labels.index(name)
        except ValueError as exc:
            raise TableError(f"Column {name!r} not found in the file") from exc
        for other, i in list(columns.items()):
            if i == idx and other != role:
                columns.pop(other)
        columns[role] = idx


def table_preview(rows: list[list[str]], header_row: int, labels: list[str], columns: dict[str, int],
                  fields: list[tuple[str, str, bool]], max_rows: int = 12) -> dict:
    """Preview of the file for the column mapping dialog."""
    width = len(labels)
    shown = max(max_rows, header_row + 6)
    return {
        "header_row": header_row + 1,
        "total_rows": len(rows),
        "headers": labels,
        "rows": [(r + [""] * (width - len(r)))[:width] for r in rows[:shown]],
        "columns": {role: labels[idx] for role, idx in columns.items()},
        "fields": [{"key": k, "label": label, "required": req} for k, label, req in fields],
        "missing": [k for k, _, req in fields if req and k not in columns],
    }


def _match_role(header: str) -> list[tuple[str, int]]:
    """Return the possible roles for a header, with a score (higher = better)."""
    h = norm_header(header)
    found = []
    for role, syns in COLUMN_SYNONYMS.items():
        if h in syns:
            found.append((role, 3))
        elif any(h.startswith(s + " ") or h.endswith(" " + s) for s in syns if len(s) > 3):
            found.append((role, 1))
    return found


def detect_header_row(rows: list[list[str]], max_scan: int = 25) -> int:
    best, best_score = 0, -1
    for i, row in enumerate(rows[:max_scan]):
        score = 0
        for cell in row:
            roles = _match_role(cell)
            if roles:
                score += max(s for _, s in roles)
            elif norm_header(cell) in _AMBIGUOUS_REFERENCE | _DESIGNATOR_IF_CONTENT:
                score += 2
        if score > best_score:
            best, best_score = i, score
    return best


def detect_columns(rows: list[list[str]], overrides: dict[str, str] | None = None, require_mpn: bool = True) -> ColumnMapping:
    if not rows:
        raise FileReadError("The file is empty")
    hr = resolve_header_row(rows, overrides, detect_header_row)
    headers, labels = table_headers(rows, hr)
    data = rows[hr + 1 : hr + 51]
    mapping = ColumnMapping(header_row=hr, headers=headers, labels=labels, status_values=status_choices(overrides))

    # Scores per role
    candidates: dict[str, list[tuple[int, int]]] = {}
    for idx, h in enumerate(headers):
        nh = norm_header(h)
        if nh in _AMBIGUOUS_REFERENCE | _DESIGNATOR_IF_CONTENT:
            # "Reference": designator (R1, C2) or manufacturer part number? Look at the content.
            values = [r[idx] for r in data if idx < len(r) and r[idx]]
            looks_designator = values and sum(bool(_DESIGNATOR_VALUE_RE.match(v)) for v in values) / len(values) > 0.6
            if looks_designator or nh in _AMBIGUOUS_REFERENCE:
                candidates.setdefault("designator" if looks_designator else "mpn", []).append((2, idx))
            continue
        for role, score in _match_role(h):
            candidates.setdefault(role, []).append((score, idx))

    # Two passes: exactly recognised headers first, then partial matches
    # (otherwise "RoHS 2" could be taken by RoHS 3, which accepts "RoHS" at the start of a header).
    used: set[int] = set()
    for min_score in (2, 1):
        for role in ("mpn", "internal_ref", "manufacturer", "designator", "quantity", "description", "value", "dnp",
                     "rohs3", "rohs2", "reach"):
            if role in mapping.columns:
                continue
            for score, idx in sorted(candidates.get(role, []), key=lambda t: (-t[0], t[1])):
                if score >= min_score and idx not in used:
                    mapping.columns[role] = idx
                    used.add(idx)
                    break

    # Manual mapping: {role: column name}
    apply_overrides(mapping.columns, labels, overrides, COLUMN_SYNONYMS)

    if require_mpn and "mpn" not in mapping.columns:
        raise TableError(
            "Could not find the manufacturer part number (MPN) column. "
            "Select it in the column mapping. Columns in the file: " + ", ".join(labels)
        )
    return mapping


@dataclass
class BomLine:
    line: int  # row number in the file (1-based)
    mpn: str
    internal_ref: str = ""          # company part number
    original_mpn: str = ""          # set when the line was replaced by an equivalent
    original_manufacturer: str = ""
    manufacturer: str = ""
    description: str = ""
    quantity: str = ""
    designator: str = ""
    value: str = ""
    dnp: bool = False
    # Statuses declared in the BOM (raw values, normalised by the analysis)
    rohs2: str = ""
    rohs3: str = ""
    reach: str = ""


_YES = {"yes", "oui", "y", "o", "1", "true", "x"}
_NO = {"no", "non", "n", "0", "false"}
_DNP_WORDS = {"dnp", "dnf", "nm", "not fitted", "non monte", "do not populate"}


def _is_dnp(header: str, value: str) -> bool:
    """Interpret the DNP column according to its meaning: "DNP = yes" or "Fitted = no"."""
    v = norm_header(value)
    if not v:
        return False
    if v in _DNP_WORDS:
        return True
    h = norm_header(header)
    if h in ("fitted", "populate", "monte", "mounted", "assembly"):
        return v in _NO
    return v in _YES


def parse_bom(data: bytes, filename: str, overrides: dict[str, str] | None = None) -> tuple[list[BomLine], ColumnMapping]:
    rows = read_rows(data, filename)
    mapping = detect_columns(rows, overrides)
    lines = bom_lines(rows, mapping)
    if not lines:
        # Nothing below the header: a read error. Rows without a part number: perhaps the wrong column was chosen
        error = FileReadError if len(rows) <= mapping.header_row + 1 else TableError
        raise error("No component line found below the header")
    return lines, mapping


def bom_lines(rows: list[list[str]], mapping: ColumnMapping) -> list[BomLine]:
    """Component lines read below the header, according to the column mapping."""
    c = mapping.columns

    def cell(row: list[str], role: str) -> str:
        i = c.get(role)
        return row[i].strip() if i is not None and i < len(row) else ""

    lines: list[BomLine] = []
    for offset, row in enumerate(rows[mapping.header_row + 1 :], start=mapping.header_row + 2):
        mpn = cell(row, "mpn")
        if not mpn and not cell(row, "designator") and not cell(row, "description"):
            continue  # empty or separator row
        dnp = False
        if "dnp" in c:
            dnp = _is_dnp(mapping.headers[c["dnp"]], cell(row, "dnp"))
        if norm_header(cell(row, "value")) in ("dnp", "dnf", "nm") or norm_header(mpn) in ("dnp", "dnf"):
            dnp = True
        lines.append(
            BomLine(
                line=offset,
                mpn=mpn,
                internal_ref=cell(row, "internal_ref"),
                manufacturer=cell(row, "manufacturer"),
                description=cell(row, "description"),
                quantity=cell(row, "quantity"),
                designator=cell(row, "designator"),
                value=cell(row, "value"),
                dnp=dnp,
                # Values read with the meaning chosen in the column mapping dialog, if any
                rohs2=apply_status_choice(cell(row, "rohs2"), "rohs2", mapping.status_values),
                rohs3=apply_status_choice(cell(row, "rohs3"), "rohs3", mapping.status_values),
                reach=apply_status_choice(cell(row, "reach"), "reach", mapping.status_values),
            )
        )
    return lines


# ------------------------------------------------------------------ replacement by equivalents

def apply_substitutions(conn, lines: list[BomLine], subs: dict[int, int]) -> dict[int, dict]:
    """Replace the part number and manufacturer of the given lines with those of a database component.

    subs: {line number: component id}. Returns {line number: component} for the export. A component deleted from
    the database since the replacement was chosen (saved BOM reopened) is left out: its line keeps the BOM's part.
    """
    from .db import ValidationError, get

    by_line = {l.line: l for l in lines}
    replaced = {}
    for line_no, comp_id in subs.items():
        line = by_line.get(line_no)
        comp = get(conn, comp_id)
        if line is None:
            raise ValidationError(f"Replacement: line {line_no} does not exist in the BOM")
        if comp is None:
            continue
        line.original_mpn, line.original_manufacturer = line.mpn, line.manufacturer
        line.mpn, line.manufacturer = comp["mpn"], comp["manufacturer"]
        if comp.get("description"):
            line.description = comp["description"]
        # The RoHS / REACH statuses written in the BOM described the replaced part, not this one
        line.rohs2 = line.rohs3 = line.reach = ""
        replaced[line_no] = comp
    return replaced


def modified_bom_csv(data: bytes, filename: str, overrides, mapping: ColumnMapping, replaced: dict[int, dict]) -> bytes:
    """The original BOM (all its columns) with the replacements applied, as CSV (";" separator).

    A "Replaces" column gives the original part number of the modified lines ("Replaces (2)" if the BOM already
    has a "Replaces" column).
    """
    from .reports import csv_safe

    rows = read_rows(data, filename)
    c = mapping.columns
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")

    changed: set[int] = set()  # columns the app wrote in the current row: they get the full protection

    def safe(i: int, v):
        # Cells of the user's own file come back as they were, except those that start with = or @ (a formula
        # in Excel and others); a leading + or - is kept (-5V, +3.3V). Cells written by the app are protected fully.
        if i in changed:
            return csv_safe(v)
        return csv_safe(v) if isinstance(v, str) and v.startswith(("=", "@", "\t", "\r")) else v

    def write(cells: list) -> None:  # no cell is left to be read as a spreadsheet formula
        writer.writerow([safe(i, v) for i, v in enumerate(cells)])

    # The column added by the tool gets a name the BOM does not use yet ("Replaces (2)" if it has a "Replaces")
    header = (mapping.labels or mapping.headers) if mapping.header_row < 0 else (
        rows[mapping.header_row] if mapping.header_row < len(rows) else [])
    taken = {str(h).strip().casefold() for h in header}
    added, n = "Replaces", 1
    while added.casefold() in taken:
        n += 1
        added = f"Replaces ({n})"

    if mapping.header_row < 0:  # file without a header: add one
        write((mapping.labels or mapping.headers) + [added])
    for idx, row in enumerate(rows, start=1):
        row = list(row) + [""] * (len(mapping.headers) - len(row))
        if idx - 1 < mapping.header_row:
            write(row)
            continue
        if idx - 1 == mapping.header_row:
            write(row + [added])
            continue
        comp = replaced.get(idx)
        note = ""
        changed.clear()
        if comp:
            old_mpn = row[c["mpn"]]
            old_mfr = row[c["manufacturer"]] if "manufacturer" in c else ""
            row[c["mpn"]] = comp["mpn"]
            changed.add(c["mpn"])
            if "manufacturer" in c:
                row[c["manufacturer"]] = comp["manufacturer"]
                changed.add(c["manufacturer"])
            if "description" in c and comp.get("description"):
                row[c["description"]] = comp["description"]
                changed.add(c["description"])
            for role in ("rohs2", "rohs3", "reach"):  # they described the replaced part
                if role in c:
                    row[c[role]] = ""
            note = f"{old_mpn} ({old_mfr})" if old_mfr else old_mpn
            changed.add(len(row))  # the "Replaces" column
        write(row + [note])
    return out.getvalue().encode("utf-8-sig")
