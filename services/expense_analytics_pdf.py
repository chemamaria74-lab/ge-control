"""Executive expense report, using the same aggregated data as the dashboard."""
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Drawing, Rect
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak

WINE = colors.HexColor("#7A1E2C")
INK = colors.HexColor("#253141")
MUTED = colors.HexColor("#646871")
PALE = colors.HexColor("#F5F2F0")
STATUS = {"paid": "Pagada", "pending": "Pendiente", "pending_review": "Pendiente de pago",
          "accepted": "Pendiente de pago", "sent_to_accountant": "Pendiente de pago",
          "observed": "Con observación"}


def build_expense_analytics_pdf(period, reports):
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=letter, leftMargin=42, rightMargin=42,
                            topMargin=63, bottomMargin=43, title=f"Análisis de gastos {period}")
    width = doc.width
    heading = ParagraphStyle("heading", fontName="Helvetica-Bold", fontSize=21, leading=25, textColor=INK)
    section = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=12, leading=15,
                             textColor=WINE, spaceBefore=13, spaceAfter=5, keepWithNext=True)
    body = ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=13, textColor=MUTED)
    item = ParagraphStyle("item", fontName="Helvetica", fontSize=9, leading=11, textColor=INK)
    kpi_label = ParagraphStyle("kpi_label", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=MUTED)
    kpi_value = ParagraphStyle("kpi_value", fontName="Helvetica-Bold", fontSize=12, leading=15, textColor=INK)
    story = []

    def para(value, style=body):
        return Paragraph(escape(str(value)), style)

    def money(value):
        return f"${float(value or 0):,.2f}"

    def kpis(totals, count):
        labels = ["GASTO TOTAL", "PAGADO", "PENDIENTE", "FACTURAS"]
        values = [money(totals.get(k)) for k in ("all", "paid", "pending")] + [f"{count:,}"]
        table = Table([[para(x, kpi_label) for x in labels], [para(x, kpi_value) for x in values]],
                      colWidths=[width / 4] * 4)
        table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), PALE),
                                   ("TOPPADDING", (0, 0), (-1, 0), 10),
                                   ("BOTTOMPADDING", (0, -1), (-1, -1), 10),
                                   ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.extend([Spacer(1, 12), table])

    def dimensional(title, data, status=False):
        if not data:
            story.append(para(title, section))
            story.append(para("Sin datos para los filtros seleccionados."))
            return
        maximum = max(abs(float(row["amount"])) for row in data) or 1
        bar_width = 145
        rows = [[para(title, section), "", ""], [para("Categoría", kpi_label), para("Importe relativo", kpi_label), para("MXN", kpi_label)]]
        for row in data:
            name = STATUS.get(row["label"], row["label"]) if status else row["label"]
            amount = float(row["amount"])
            drawing = Drawing(bar_width, 12)
            drawing.add(Rect(0, 3, bar_width, 6, fillColor=PALE, strokeColor=None))
            if amount:
                drawing.add(Rect(0, 3, bar_width * abs(amount) / maximum, 6,
                                 fillColor=WINE if amount > 0 else colors.HexColor("#527B72"), strokeColor=None))
            rows.append([para(name, item), drawing, money(amount)])
        table = Table(rows, colWidths=[width - bar_width - 105 - 12, bar_width + 12, 105], repeatRows=2)
        table.setStyle(TableStyle([("SPAN", (0, 0), (-1, 0)),
                                   ("BACKGROUND", (0, 1), (-1, 1), PALE),
                                   ("ALIGN", (-1, 2), (-1, -1), "RIGHT"),
                                   ("FONTNAME", (-1, 2), (-1, -1), "Helvetica-Bold"),
                                   ("FONTSIZE", (-1, 2), (-1, -1), 9),
                                   ("TEXTCOLOR", (-1, 2), (-1, -1), INK),
                                   ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                   ("LINEBELOW", (0, 2), (-1, -1), 0.25, PALE),
                                   ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                                   ("TOPPADDING", (0, 0), (-1, -1), 4)]))
        story.extend([Spacer(1, 7), table])

    if len(reports) > 1:
        story.extend([para("Análisis consolidado de gastos", heading), para(f"Periodo: {period} · {len(reports)} empresas · MXN")])
        totals = {k: sum(data["totals"][k] for _, data in reports) for k in ("all", "paid", "pending")}
        kpis(totals, sum(data["invoice_count"] for _, data in reports))
        dimensional("Gasto por empresa", [{"label": profile.get("nombre") or "Empresa", "amount": data["totals"]["all"]}
                                           for profile, data in reports])
        story.append(para("A continuación se incluye el análisis de cada empresa con los filtros aplicados."))
        story.append(PageBreak())

    for idx, (profile, data) in enumerate(reports):
        if idx:
            story.append(PageBreak())
        story.extend([para("Análisis de gastos", heading),
                      para(f'{profile.get("nombre") or "Empresa"} · {profile.get("rfc") or ""} · {period} · MXN')])
        filters = data.get("filter_labels", {})
        story.append(para("Filtros: " + " | ".join(f"{name}: {filters.get(key, 'Todos')}" for key, name in
                     [("zone", "Zona"), ("supplier", "Proveedor"), ("concept", "Concepto"), ("status", "Estado")])))
        kpis(data["totals"], data["invoice_count"])
        for title, key in [("Distribución por concepto", "concept"), ("Gasto por estado", "status"),
                           ("Distribución por zona", "zone"), ("Comparación por proveedor", "supplier"),
                           ("Evolución del gasto", "month")]:
            dimensional(title, data.get(f"by_{key}", []), status=key == "status")
        story.append(para("Alertas de control", section))
        labels = {"duplicate_invoice_numbers": "Facturas repetidas", "similar_invoices": "Posibles duplicados",
                  "pending_suppliers": "Proveedores por validar", "vouchers_without_amount": "Vales sin monto",
                  "vouchers_not_invoiced": "Vales sin factura", "accounting_payment_overdue": "Pagos atrasados"}
        story.append(para(" · ".join(f"{labels.get(key, key)}: {value}" for key, value in data.get("alerts", {}).items()) or "Sin alertas."))
        story.append(Spacer(1, 8))
        story.append(para("Resumen por fecha de factura. Los importes incluyen el efecto de las notas de crédito. Se muestran hasta 20 categorías por agrupación, al igual que en el análisis del sistema. No incluye el detalle de facturas."))

    def decorate(pdf, _doc):
        page_width, page_height = letter
        pdf.setFillColor(WINE)
        pdf.rect(0, page_height - 43, page_width, 43, fill=1, stroke=0)
        pdf.setFillColor(colors.white)
        pdf.setFont("Helvetica-Bold", 12)
        pdf.drawString(42, page_height - 27, "GE CONTROL")
        pdf.setFont("Helvetica", 9)
        pdf.drawRightString(page_width - 42, page_height - 27, "GASTOS Y PAGOS")
        pdf.setFillColor(MUTED)
        pdf.setFont("Helvetica", 8)
        pdf.drawString(42, 25, f"Análisis financiero · {period}")
        pdf.drawRightString(page_width - 42, 25, f"Página {pdf.getPageNumber()}")

    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    output.seek(0)
    return output
