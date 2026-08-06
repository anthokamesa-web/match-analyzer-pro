"""
Prediction exports — CSV / XLSX / JSON / PDF.
No auth required, called from /api/predictions/export.
"""

import io
import json
import csv
from datetime import datetime
from typing import List, Dict


def _flatten(predictions: List[Dict]) -> List[Dict]:
    """Turn nested prediction docs into one flat row per market."""
    rows = []
    for item in predictions:
        match = item.get("match", {})
        league = match.get("league", {}) or {}
        home = match.get("home_team", {}) or {}
        away = match.get("away_team", {}) or {}
        date = match.get("date", "")
        for tp in item.get("top_predictions", []) or []:
            rows.append(
                {
                    "date": date,
                    "league": league.get("name", ""),
                    "country": league.get("country", ""),
                    "home_team": home.get("name", ""),
                    "away_team": away.get("name", ""),
                    "market": tp.get("market_type", ""),
                    "prediction": tp.get("prediction", ""),
                    "confidence": tp.get("confidence", ""),
                    "risk": tp.get("risk_level", ""),
                    "odds": tp.get("odds", ""),
                    "edge_pct": tp.get("edge", ""),
                    "rationale": tp.get("rationale", ""),
                }
            )
    return rows


def export_csv(predictions: List[Dict]) -> bytes:
    rows = _flatten(predictions)
    if not rows:
        rows = [{"info": "No predictions available"}]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def export_json(predictions: List[Dict]) -> bytes:
    payload = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "count": len(predictions),
        "predictions": predictions,
    }
    return json.dumps(payload, indent=2, default=str).encode("utf-8")


def export_xlsx(predictions: List[Dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    rows = _flatten(predictions)
    wb = Workbook()
    ws = wb.active
    ws.title = "Predictions"

    headers = [
        "date", "league", "country", "home_team", "away_team",
        "market", "prediction", "confidence", "risk", "odds", "edge_pct", "rationale",
    ]
    ws.append(headers)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F2A48")
    for col_idx, _ in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center")

    for r in rows:
        ws.append([r.get(h, "") for h in headers])

    # Column widths
    widths = [20, 24, 14, 22, 22, 22, 28, 12, 10, 8, 10, 60]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + i) if i <= 26 else f"A{chr(64 + i - 26)}"].width = w

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_pdf(predictions: List[Dict], title: str = "NDAKUBET Predictions") -> bytes:
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib import colors

    rows = _flatten(predictions)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), title=title)
    styles = getSampleStyleSheet()
    story = []
    story.append(Paragraph(f"<b>{title}</b>", styles["Title"]))
    story.append(Paragraph(
        f"Generated {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')} — {len(predictions)} matches",
        styles["Normal"],
    ))
    story.append(Spacer(1, 12))

    if not rows:
        story.append(Paragraph("No predictions available.", styles["Normal"]))
    else:
        headers = ["Date", "League", "Match", "Market", "Pick", "Conf", "Risk", "Odds"]
        data = [headers]
        for r in rows:
            data.append([
                (r["date"] or "")[:16],
                (r["league"] or "")[:22],
                f"{r['home_team']} vs {r['away_team']}"[:42],
                (r["market"] or "")[:24],
                (r["prediction"] or "")[:24],
                str(r["confidence"]),
                r["risk"] or "",
                str(r["odds"]) if r["odds"] not in (None, "") else "-",
            ])

        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2A48")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 9),
            ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F4F8")]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(table)

    doc.build(story)
    return buf.getvalue()
