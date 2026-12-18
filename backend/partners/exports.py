import csv
import io
import re
from decimal import Decimal

from django.utils import timezone


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# Values this module writes itself and that are safe to leave as they are: amounts such as
# "-Rs. 1,234.50", plain or signed numbers and percentages, and "-" for an empty value.
_SAFE_VALUE = re.compile(r"^(-|-?Rs\. [0-9,]+(\.[0-9]{2})?|-?[0-9][0-9,]*(\.[0-9]+)?%?)$")
_MONEY = re.compile(r"^(-?)Rs\. ([0-9,]+(?:\.[0-9]{2})?)$")


def sanitize_cell(value):
    """Neutralize spreadsheet formula injection in CSV/XLSX exports."""
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)):
        return value
    s = str(value)
    if _SAFE_VALUE.match(s):
        return s
    if s and s[0] in _FORMULA_PREFIXES:
        return "'" + s
    return s


def _xlsx_value(value):
    """Money strings become numbers in Excel so they can be added up; everything else is sanitized text."""
    if isinstance(value, str):
        m = _MONEY.match(value)
        if m:
            amount = Decimal(m.group(2).replace(",", ""))
            return (-amount if m.group(1) else amount), True
    return sanitize_cell(value), False


def format_inr_paise(paise: int) -> str:
    sign = "-" if paise < 0 else ""
    amt = abs(int(paise))
    rupees = amt // 100
    rem = amt % 100
    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        parts = []
        while len(rest) > 2:
            parts.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.append(rest)
        s = ",".join(reversed(parts)) + "," + last3
    if rem:
        return f"{sign}Rs. {s}.{rem:02d}"
    return f"{sign}Rs. {s}"


def build_csv_bytes(columns: list[str], rows: list[list]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([sanitize_cell(c) for c in columns])
    for row in rows:
        writer.writerow([sanitize_cell(cell) for cell in row])
    return buf.getvalue().encode("utf-8-sig")


def build_xlsx_bytes(
    *,
    title: str,
    school_name: str,
    school_code: str,
    period_label: str,
    columns: list[str],
    rows: list[list],
    totals_row: list | None = None,
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Report"

    header_fill = PatternFill("solid", fgColor="0E5E3E")
    header_font = Font(bold=True, color="FFFFFF")
    bold_font = Font(bold=True)

    ws.append([sanitize_cell(f"SchoolStore: {title}")])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([sanitize_cell(f"School: {school_name} ({school_code})")])
    ws.append([sanitize_cell(f"Period: {period_label}")])
    ws.append([sanitize_cell(f"Generated: {timezone.now().strftime('%Y-%m-%d %H:%M IST')}")])
    ws.append([])

    ws.append([sanitize_cell(c) for c in columns])
    for cell in ws[ws.max_row]:
        cell.fill = header_fill
        cell.font = header_font

    def add_row(values):
        converted = [_xlsx_value(c) for c in values]
        ws.append([v for v, _ in converted])
        for cell, (_, is_money) in zip(ws[ws.max_row], converted):
            if is_money:
                cell.number_format = '"Rs." #,##0.00;-"Rs." #,##0.00'

    for row in rows:
        add_row(row)

    if totals_row:
        add_row(totals_row)
        for cell in ws[ws.max_row]:
            cell.font = bold_font

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf_bytes(
    *,
    title: str,
    school_name: str,
    school_code: str,
    period_label: str,
    columns: list[str],
    rows: list[list],
    totals_row: list | None = None,
) -> bytes:
    """
    Generate a clean, multi-page PDF 1.4 report with SchoolStore header,
    reporting period, timestamp, tabular rows, totals, and page numbers.
    """
    lines_per_page = 42
    all_lines: list[str] = []

    col_line = " | ".join(str(c)[:18] for c in columns)
    all_lines.append(col_line)
    all_lines.append("-" * min(len(col_line), 95))
    for r in rows:
        all_lines.append(" | ".join(str(c)[:18] for c in r))
    if totals_row:
        all_lines.append("-" * min(len(col_line), 95))
        all_lines.append(" | ".join(str(c)[:18] for c in totals_row))

    if not all_lines:
        all_lines.append("No records for the selected period.")

    chunks = [all_lines[i : i + lines_per_page] for i in range(0, len(all_lines), lines_per_page)]
    total_pages = len(chunks)
    generated_str = timezone.now().strftime("%Y-%m-%d %H:%M UTC")

    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # placeholder 1
    pages_id = add_obj(b"")    # placeholder 2
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")
    bold_font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")

    page_ids: list[int] = []
    for idx, chunk in enumerate(chunks, start=1):
        stream_ops = [
            "BT",
            "/F2 13 Tf 40 760 Td",
            f"({_pdf_escape(f'SchoolStore - {title}')}) Tj",
            "/F1 9 Tf 0 -16 Td",
            f"({_pdf_escape(f'School: {school_name} ({school_code})  |  Period: {period_label}')}) Tj",
            "0 -13 Td",
            f"({_pdf_escape(f'Generated: {generated_str}')}) Tj",
            "0 -20 Td",
        ]
        for line in chunk:
            stream_ops.append(f"({_pdf_escape(line[:98])}) Tj 0 -14 Td")
        stream_ops.append("ET")
        stream_ops.append(f"BT /F1 8 Tf 40 28 Td (Page {idx} of {total_pages}) Tj ET")
        stream_bytes = "\n".join(stream_ops).encode("latin-1", errors="replace")

        content_id = add_obj(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream"
        )
        page_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R /F2 {bold_font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{i} 0 obj\n".encode("ascii"))
        pdf.extend(obj)
        pdf.extend(b"\nendobj\n")

    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(pdf)
