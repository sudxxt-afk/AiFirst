from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

BARCODE_HEADERS = {"баркод", "barcode", "sku", "штрихкод", "штрих-код"}
AMOUNT_HEADERS = {"остаток", "amount", "quantity", "количество", "stock"}


@dataclass
class CsvRow:
    line_no: int
    barcode: str
    amount: int


@dataclass
class CsvProblem:
    line_no: int
    barcode: str
    raw_amount: str
    reason: str

    def to_dict(self) -> dict:
        return {
            "line": self.line_no,
            "barcode": self.barcode,
            "raw_amount": self.raw_amount,
            "reason": self.reason,
        }


@dataclass
class CsvSnapshot:
    rows: list[CsvRow] = field(default_factory=list)
    problems: list[CsvProblem] = field(default_factory=list)
    total_rows: int = 0
    content_hash: str = ""
    missing: bool = False
    empty: bool = False


class CsvChangedDuringRead(Exception):
    pass


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _parse_amount(raw: str) -> int:
    """Accept only non-negative integers. 12,5 / -3 / empty / н/д are errors."""
    value = raw.strip().replace("\u00a0", "").replace(" ", "")
    if not value:
        raise ValueError("empty amount")
    if re.fullmatch(r"\d+", value):
        return int(value)
    if re.fullmatch(r"\d+[.,]0+", value):
        return int(re.split(r"[.,]", value)[0])
    if value.startswith("-"):
        raise ValueError("negative amount")
    raise ValueError("amount is not a non-negative integer")


def read_stocks_csv(path: Path) -> CsvSnapshot:
    if not path.is_file():
        return CsvSnapshot(missing=True, empty=True)

    before = path.stat()
    data = path.read_bytes()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise CsvChangedDuringRead(f"{path} changed while reading")

    snapshot = CsvSnapshot(content_hash=hashlib.sha256(data).hexdigest())
    text = _decode(data)
    if not text.strip():
        snapshot.empty = True
        return snapshot

    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        snapshot.empty = True
        return snapshot

    header = [cell.strip().lower() for cell in rows[0]]
    barcode_idx, amount_idx, start = 0, 1, 0
    if any(cell in BARCODE_HEADERS | AMOUNT_HEADERS for cell in header):
        start = 1
        for idx, cell in enumerate(header):
            if cell in BARCODE_HEADERS:
                barcode_idx = idx
            elif cell in AMOUNT_HEADERS:
                amount_idx = idx

    for offset, row in enumerate(rows[start:], start=start + 1):
        snapshot.total_rows += 1
        barcode = row[barcode_idx].strip() if barcode_idx < len(row) else ""
        raw_amount = row[amount_idx].strip() if amount_idx < len(row) else ""
        if not barcode:
            snapshot.problems.append(
                CsvProblem(offset, barcode, raw_amount, "empty barcode")
            )
            continue
        try:
            amount = _parse_amount(raw_amount)
        except ValueError as exc:
            snapshot.problems.append(CsvProblem(offset, barcode, raw_amount, str(exc)))
            continue
        snapshot.rows.append(CsvRow(offset, barcode, amount))

    if snapshot.total_rows == 0:
        snapshot.empty = True
    return snapshot


def aggregate_by_chrt(
    rows: list[CsvRow], barcode_to_chrt: dict[str, int]
) -> tuple[dict[int, int], list[CsvProblem]]:
    """
    Sum amounts per chrtId.

    One size can have several barcodes and the same physical stock lies
    together in the warehouse, so amounts for one chrtId are summed.
    This also covers a barcode repeated in the file.
    """
    totals: dict[int, int] = {}
    unknown: list[CsvProblem] = []
    for row in rows:
        chrt_id = barcode_to_chrt.get(row.barcode)
        if chrt_id is None:
            unknown.append(
                CsvProblem(row.line_no, row.barcode, str(row.amount), "barcode not found in WB cards")
            )
            continue
        totals[chrt_id] = totals.get(chrt_id, 0) + row.amount
    return totals, unknown
