"""
Shared report-building logic used by both live endpoints and the Celery background task.
"""
import csv
import io
from datetime import datetime

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.credits_ledger import CreditLedger
from app.models.document import Document

_EXPORTABLE_STATUSES = ("DONE", "VERIFIED")


def apply_report_statement_timeout(db: Session) -> None:
    """
    Apply a per-transaction timeout for heavy report queries only.
    Uses SET LOCAL so it does not leak to unrelated requests.
    """
    if settings.REPORT_STATEMENT_TIMEOUT_MS > 0:
        db.execute(
            text("SET LOCAL statement_timeout = :timeout_ms"),
            {"timeout_ms": int(settings.REPORT_STATEMENT_TIMEOUT_MS)},
        )


def month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """
    Return the UTC [start, end) half-open interval for the given calendar month.

    Both datetimes are naive — the database stores TIMESTAMP WITHOUT TIME ZONE and
    all values are inserted in UTC by convention (datetime.utcnow / datetime.now(utc)).
    Using datetime(y, m, 1) with explicit hour/minute/second zeros makes the UTC
    intent clear without introducing a tz-strip that would obscure the intent.

    The half-open end avoids the precision ambiguity of "last moment of the month"
    and also lets the planner use the ix_documents_user_id_status_id index.
    """
    start = datetime(year, month, 1, 0, 0, 0)
    end = datetime(year + 1, 1, 1, 0, 0, 0) if month == 12 else datetime(year, month + 1, 1, 0, 0, 0)
    return start, end


def fetch_rows(db: Session, user_id, year: int, month: int) -> list:
    """
    Load all exportable documents for the month into memory.
    Used by the PDF endpoint and the background task — both need the full dataset
    before they can produce output.
    """
    start, end = month_bounds(year, month)
    apply_report_statement_timeout(db)
    return (
        db.query(Document.id, Document.created_at, Document.result_json, Document.status)
        .filter(
            Document.user_id == user_id,
            Document.status.in_(_EXPORTABLE_STATUSES),
            Document.created_at >= start,
            Document.created_at < end,
        )
        .order_by(Document.created_at)
        .all()
    )


def count_rows(db: Session, user_id, year: int, month: int) -> int:
    """Count exportable documents for the given month."""
    start, end = month_bounds(year, month)
    apply_report_statement_timeout(db)
    return (
        db.query(func.count(Document.id))
        .filter(
            Document.user_id == user_id,
            Document.status.in_(_EXPORTABLE_STATUSES),
            Document.created_at >= start,
            Document.created_at < end,
        )
        .scalar()
        or 0
    )


def get_credits_used(db: Session, user_id, year: int, month: int) -> int:
    """
    Sum the upload deltas for the month (always -1 each) and return the absolute value.
    """
    start, end = month_bounds(year, month)
    apply_report_statement_timeout(db)
    total = db.query(func.sum(CreditLedger.delta)).filter(
        CreditLedger.user_id == user_id,
        CreditLedger.reason == "upload",
        CreditLedger.created_at >= start,
        CreditLedger.created_at < end,
    ).scalar()
    return abs(total or 0)


def _safe_total(rj: dict | None) -> float:
    if not rj:
        return 0.0
    try:
        return float(rj.get("total") or 0)
    except (TypeError, ValueError):
        return 0.0


def build_csv_bytes(rows: list, credits_used: int) -> bytes:
    """
    Build a complete CSV as UTF-8 bytes with BOM and summary footer.
    Used by the background task which materialises the whole file before saving.
    """
    buf = io.StringIO()
    buf.write("﻿")  # UTF-8 BOM — Excel opens without a re-encoding prompt
    writer = csv.writer(buf)
    writer.writerow(["document_id", "created_at", "merchant", "total", "items_count", "status"])

    total_amount = 0.0
    for doc_id, created_at, rj, status in rows:
        rj = rj or {}
        items = rj.get("items", [])
        total_amount += _safe_total(rj)
        writer.writerow([
            str(doc_id),
            created_at.isoformat(),
            rj.get("merchant", ""),
            rj.get("total", ""),
            len(items) if isinstance(items, list) else 0,
            status,
        ])

    writer.writerow([])
    writer.writerow(["TOTAL DOCUMENTS", len(rows)])
    writer.writerow(["TOTAL AMOUNT", f"{total_amount:.2f}"])
    writer.writerow(["CREDITS USED", credits_used])
    return buf.getvalue().encode("utf-8")


def build_pdf(email: str, year: int, month: int, rows: list, credits_used: int) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        topMargin=2 * cm, bottomMargin=2 * cm,
        leftMargin=2 * cm, rightMargin=2 * cm,
    )
    styles = getSampleStyleSheet()
    story = []

    # Title 
    story.append(Paragraph(
        f"Monthly Receipt Report &mdash; {year:04d}-{month:02d}",
        styles["Title"],
    ))
    story.append(Spacer(1, 0.5 * cm))

    # Summary 
    total_amount = sum(_safe_total(rj) for _, _, rj, _ in rows)
    summary = Table(
        [
            ["User:", email],
            ["Period:", f"{year:04d}-{month:02d}"],
            ["Documents processed:", str(len(rows))],
            ["Total amount:", f"{total_amount:.2f}"],
            ["Credits used:", str(credits_used)],
        ],
        colWidths=[4.5 * cm, 11.5 * cm],
    )
    summary.setStyle(TableStyle([
        ("FONTNAME",      (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE",      (0, 0), (-1, -1), 10),
        ("TOPPADDING",    (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(summary)
    story.append(Spacer(1, 0.6 * cm))

    # Document table
    if not rows:
        story.append(Paragraph("No documents found for this period.", styles["Normal"]))
    else:
        table_data = [["Merchant", "Total", "Date", "Status"]]
        for _, created_at, rj, status in rows:
            rj = rj or {}
            table_data.append([
                str(rj.get("merchant") or "—"),
                str(rj.get("total") or "—"),
                created_at.strftime("%Y-%m-%d"),
                status,
            ])

        ts = [
            ("BACKGROUND",    (0, 0), (-1, 0), colors.HexColor("#2c3e50")),
            ("TEXTCOLOR",     (0, 0), (-1, 0), colors.white),
            ("FONTNAME",      (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE",      (0, 0), (-1, -1), 9),
            ("GRID",          (0, 0), (-1, -1), 0.4, colors.HexColor("#cccccc")),
            ("TOPPADDING",    (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING",   (0, 0), (-1, -1), 5),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 5),
        ]
        for i in range(2, len(table_data), 2):
            ts.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f0f4f8")))

        story.append(Table(
            table_data,
            colWidths=[7 * cm, 3 * cm, 3.5 * cm, 3 * cm],
            style=TableStyle(ts),
        ))

    doc.build(story)
    buf.seek(0)
    return buf.read()
