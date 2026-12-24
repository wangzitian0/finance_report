"""The household's statements as PDF files: what each page prints, the file, and its marker.

The product sends a model images of the pages, so a model stub can not read them. Each page
therefore carries a row of black and white squares that names the statement and the page. The
stub reads the squares from the image it was sent and answers with what that page prints.

The layout of an institution is format metadata in
``tests/fixtures/pdf/templates/household_<institution>.yaml``, and the document is built on the
base class of the repository's statement generators.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, Spacer, Table, TableStyle

from common.testing.household_ledger import Ledger, Position, Statement

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "pdf"
TEMPLATES = FIXTURES / "templates"
BASE_GENERATOR = FIXTURES / "generators" / "base_generator.py"


def _base_generator() -> type:
    """The statement generators' base class, loaded from its file.

    ``tests`` names two packages here, the repository's and the backend's, and which one an import
    finds depends on the order of ``sys.path``.
    """
    spec = spec_from_file_location("household_base_generator", BASE_GENERATOR)
    assert spec and spec.loader, f"{BASE_GENERATOR} can not be loaded"
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BasePDFGenerator


BasePDFGenerator = _base_generator()
NOTICES = (
    "Please check this statement and report any error within 14 days.",
    "Deposits are insured up to the limit set by the deposit insurance scheme.",
    "This is a computer generated statement and needs no signature.",
)

# The marker: squares of CELL points, PITCH points apart, at MARKER_X from the left and MARKER_Y from the top.
CELL, PITCH, MARKER_X, MARKER_Y = 10.0, 13.0, 40.0, 14.0
_SYNC = (1, 0, 1, 0)
_STATEMENT_BITS, _PAGE_BITS, _CHECK_BITS = 8, 6, 6
_PAGE_WIDTH, _PAGE_HEIGHT = 595.2756, 841.8898


@dataclass(frozen=True, slots=True)
class PrintedRow:
    day: date
    text: str
    # Signed, in the currency of the account: positive is money into the account.
    amount: Decimal
    balance_after: Decimal | None


@dataclass(frozen=True, slots=True)
class Page:
    """What one page prints. A balance that the page does not print is None."""

    number: int
    rows: tuple[PrintedRow, ...] = ()
    opening: Decimal | None = None
    closing: Decimal | None = None
    brought_forward: Decimal | None = None
    carried_forward: Decimal | None = None
    # A broker's page lists holdings where a bank's lists rows.
    positions: tuple[Position, ...] = ()


@dataclass(frozen=True, slots=True)
class Document:
    """One statement as printed. ``index`` is its position among the ledger's statements."""

    index: int
    statement: Statement
    institution: str
    account_number: str
    currency: str
    # A card prints what is owed, so its balances are the ledger's with the sign turned.
    debt: bool
    pages: tuple[Page, ...]

    @property
    def last4(self) -> str:
        return "".join(c for c in self.account_number if c.isalnum())[-4:]


@cache
def _layout(institution: str) -> dict[str, Any]:
    name = institution.lower().split()[0]
    return BasePDFGenerator(TEMPLATES / f"household_{name}.yaml").template


def document(ledger: Ledger, statement: Statement) -> Document:
    """What the pages of one statement print, from the ledger."""
    account = ledger.accounts[statement.account]
    layout = _layout(account.institution)

    def printed_document(pages: Sequence[Page], debt: bool = False) -> Document:
        return Document(
            index=ledger.statements.index(statement),
            statement=statement,
            institution=account.institution,
            account_number=account.number,
            currency=account.currency,
            debt=debt,
            pages=tuple(pages),
        )

    if account.brokerage:
        total = sum((p.market_value for p in statement.positions), Decimal("0"))
        return printed_document([Page(1, closing=total, positions=statement.positions)])
    debt = bool(layout.get("debt"))
    sign = -1 if debt else 1
    opening = ledger.balance(account.key, statement.start - timedelta(days=1))
    running, printed = opening, []
    for row, text in ledger.listed(statement):
        running += row.amount
        printed.append(PrintedRow(row.day, text, row.amount, None if debt else running))
    closing = running

    size = int(layout["rows_per_page"])
    chunks = [tuple(printed[start : start + size]) for start in range(0, len(printed), size)] or [()]
    pages: list[Page] = []
    if layout.get("summary_page"):
        pages.append(Page(1, opening=sign * opening, closing=sign * closing))
    before = opening
    for position, chunk in enumerate(chunks):
        after = before + sum((r.amount for r in chunk), Decimal("0"))
        first, last = position == 0, position == len(chunks) - 1
        carried = bool(layout.get("carried_forward"))
        pages.append(
            Page(
                len(pages) + 1,
                rows=chunk,
                opening=sign * opening if first else None,
                closing=sign * closing if last else None,
                brought_forward=sign * before if carried else None,
                carried_forward=sign * after if carried else None,
            )
        )
        before = after
    if layout.get("notices_page"):
        pages.append(Page(len(pages) + 1))
    return printed_document(pages, debt)


# --- The marker ----------------------------------------------------------------------------------


def _bits(value: int, count: int) -> list[int]:
    if not 0 <= value < 2**count:
        raise ValueError(f"{value} does not fit in {count} bits of the page marker")
    return [(value >> shift) & 1 for shift in range(count - 1, -1, -1)]


def _checksum(index: int, page: int) -> int:
    return (index * 7 + page * 11 + 5) % 2**_CHECK_BITS


def marker_bits(index: int, page: int) -> list[int]:
    return [
        *_SYNC,
        *_bits(index, _STATEMENT_BITS),
        *_bits(page, _PAGE_BITS),
        *_bits(_checksum(index, page), _CHECK_BITS),
    ]


def read_marker(image: bytes) -> tuple[int, int] | None:
    """(position of the statement, page) of one rendered page image, or None."""
    picture = fitz.Pixmap(image)
    count = len(_SYNC) + _STATEMENT_BITS + _PAGE_BITS + _CHECK_BITS
    y = int((MARKER_Y + CELL / 2) / _PAGE_HEIGHT * picture.height)
    bits = []
    for cell in range(count):
        x = int((MARKER_X + cell * PITCH + CELL / 2) / _PAGE_WIDTH * picture.width)
        pixel = picture.pixel(x, y)
        bits.append(int(sum(pixel[:3]) / len(pixel[:3]) < 128))
    if tuple(bits[: len(_SYNC)]) != _SYNC:
        return None

    def number(start: int, size: int) -> int:
        return int("".join(map(str, bits[start : start + size])), 2)

    index = number(len(_SYNC), _STATEMENT_BITS)
    page = number(len(_SYNC) + _STATEMENT_BITS, _PAGE_BITS)
    check = number(len(_SYNC) + _STATEMENT_BITS + _PAGE_BITS, _CHECK_BITS)
    return (index, page) if check == _checksum(index, page) else None


# --- The file ------------------------------------------------------------------------------------


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


def _cell(field: str, row: PrintedRow, layout: dict[str, Any]) -> str:
    if field == "date":
        return row.day.strftime(layout["date_format"])
    if field == "description":
        return row.text
    if field == "balance":
        return _money(row.balance_after) if row.balance_after is not None else ""
    if field == "out":
        return _money(-row.amount) if row.amount < 0 else ""
    if field == "in":
        return _money(row.amount) if row.amount > 0 else ""
    if layout["amounts"] == "credit_suffix":
        return _money(abs(row.amount)) + (" CR" if row.amount > 0 else "")
    return ("-" if row.amount < 0 else "") + _money(abs(row.amount))


def _holding(field: str, position: Position) -> str:
    if field == "symbol":
        return position.symbol
    if field == "quantity":
        return str(position.quantity)
    return _money(getattr(position, field))


class _Printer(BasePDFGenerator):
    """One institution's layout on the statement generators' base class."""

    def __init__(self, institution: str) -> None:
        super().__init__(TEMPLATES / f"household_{institution.lower().split()[0]}.yaml")

    def build(self, printed: Document) -> bytes:
        layout = self.template
        styles = getSampleStyleSheet()
        heading_font, heading_size = self._get_font("header")
        body_font, body_size = self._get_font("body")
        heading = ParagraphStyle("Heading", parent=styles["Heading1"], fontName=heading_font, fontSize=heading_size)
        body = ParagraphStyle("Body", parent=styles["Normal"], fontName=body_font, fontSize=body_size)
        statement = printed.statement
        elements: list[Any] = []

        def line(text: str) -> None:
            elements.append(Paragraph(text, body))
            elements.append(Spacer(1, 4))

        for position, page in enumerate(printed.pages):
            if position:
                elements.append(PageBreak())
            if position == 0:
                elements.append(Paragraph(layout["heading"], heading))
                line(f"Account Holder: {statement.holder}")
                line(f"{layout['number_label']}: {printed.account_number}")
                line(f"{layout['currency_label']}: {printed.currency}")
                line(f"Statement Period: {statement.start:%d %b %Y} to {statement.end:%d %b %Y}")
                for note in layout.get("notes", ()):
                    line(note)
            else:
                line(f"{layout['heading']} - {layout['number_label']}: {printed.account_number}")
            if page.opening is not None:
                line(f"{layout['opening_label']}: {printed.currency} {_money(page.opening)}")
            if page.brought_forward is not None:
                line(f"Brought Forward: {printed.currency} {_money(page.brought_forward)}")
            if page.rows:
                cells = [[_cell(c["field"], row, layout) for c in self._columns()] for row in page.rows]
                elements.append(self._table(cells, body_font, body_size))
            if page.positions:
                cells = [[_holding(c["field"], position) for c in self._columns()] for position in page.positions]
                elements.append(self._table(cells, body_font, body_size))
            if page.carried_forward is not None:
                line(f"Carried Forward: {printed.currency} {_money(page.carried_forward)}")
            if page.closing is not None:
                line(f"{layout['closing_label']}: {printed.currency} {_money(page.closing)}")
            if not page.rows and not page.positions and page.opening is None:
                for notice in NOTICES:
                    line(notice)

        out = BytesIO()
        built = self.create_document(Path("statement.pdf"))
        built.filename = out
        # The same ledger gives the same bytes, so a second upload is the same file.
        built.invariant = 1

        def draw_marker(canvas: Any, _doc: Any) -> None:
            canvas.saveState()
            canvas.setFillColor(colors.black)
            for cell, bit in enumerate(marker_bits(printed.index, canvas.getPageNumber())):
                if bit:
                    canvas.rect(MARKER_X + cell * PITCH, _PAGE_HEIGHT - MARKER_Y - CELL, CELL, CELL, stroke=0, fill=1)
            canvas.restoreState()

        built.build(elements, onFirstPage=draw_marker, onLaterPages=draw_marker)
        return out.getvalue()

    def _columns(self) -> list[dict[str, Any]]:
        return self.template["tables"]["transaction_details"]["columns"]

    def _table(self, cells: Sequence[list[str]], font: str, size: int) -> Table:
        config = self.template["tables"]["transaction_details"]
        data = [[column["name"] for column in self._columns()], *cells]
        table = Table(data, colWidths=self._get_column_widths(config))
        table.setStyle(self._create_table_style(config))
        table.setStyle(TableStyle([("FONTNAME", (0, 1), (-1, -1), font), ("FONTSIZE", (0, 1), (-1, -1), size)]))
        return table


def render(printed: Document) -> bytes:
    """The PDF file of one statement."""
    return _Printer(printed.institution).build(printed)
