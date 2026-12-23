"""One synthetic document for each upload path of the app.

Data only, with no test or browser imports: the tooling contracts read it too.
The statement facts are those the generator of each fixture declares. They feed the
review envelope; no journey compares the model's reading with them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

_PDF_FIXTURES = "tests/fixtures/pdf/generated"

CSV_STATEMENT = (
    "Statement Currency,Statement Period Start,Statement Period End,Statement Opening Balance,"
    "Statement Closing Balance,Date,Description,Amount\n"
    "SGD,2026-03-01,2026-03-31,1000.00,4500.00,2026-03-05,Salary Credit ACME,5000.00\n"
    "SGD,2026-03-01,2026-03-31,1000.00,4500.00,2026-03-20,Rent Payment Landlord,-1500.00\n"
)


@dataclass(frozen=True)
class DocumentCase:
    """One upload path. ``source`` is None for the CSV, which the journey writes."""

    case_id: str
    filename: str
    content_type: str
    institution: str
    source: str | None
    currency: str
    period_start: date
    period_end: date
    opening_balance: Decimal
    closing_balance: Decimal
    rows: int
    brokerage: bool = False


DOCUMENT_CASES: tuple[DocumentCase, ...] = (
    DocumentCase(
        "bank_statement_pdf",
        "gxs_statement.pdf",
        "application/pdf",
        "GXS",
        f"{_PDF_FIXTURES}/gxs_statement_fixture.pdf",
        "SGD",
        date(2025, 3, 1),
        date(2025, 3, 31),
        Decimal("8500.00"),
        Decimal("8709.21"),
        8,
    ),
    DocumentCase(
        "credit_card_pdf",
        "credit_card_statement.pdf",
        "application/pdf",
        "Citi SG Card",
        f"{_PDF_FIXTURES}/sg_credit_card_sgd.pdf",
        "SGD",
        date(2025, 4, 1),
        date(2025, 4, 30),
        Decimal("-1200.00"),
        Decimal("-650.00"),
        5,
    ),
    DocumentCase(
        "brokerage_pdf",
        "moomoo_statement.pdf",
        "application/pdf",
        "Moomoo",
        f"{_PDF_FIXTURES}/moomoo_statement_fixture.pdf",
        "USD",
        date(2025, 3, 1),
        date(2025, 3, 31),
        Decimal("10000.00"),
        Decimal("11325.50"),
        5,
        brokerage=True,
    ),
    DocumentCase(
        "csv_export",
        "bank_export.csv",
        "text/csv",
        "CSV Export Bank",
        None,
        "SGD",
        date(2026, 3, 1),
        date(2026, 3, 31),
        Decimal("1000.00"),
        Decimal("4500.00"),
        2,
    ),
    # A picture of a statement page: the MariBank fixture, rendered to PNG with
    # ``pdftoppm -r 90 -png -singlefile``.
    DocumentCase(
        "photo_image",
        "statement_photo.png",
        "image/png",
        "MariBank",
        "tests/e2e/fixtures/maribank_statement_photo.png",
        "SGD",
        date(2025, 4, 1),
        date(2025, 4, 30),
        Decimal("4200.00"),
        Decimal("3114.29"),
        7,
    ),
)
