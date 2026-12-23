"""Executive expense PDF, using the same aggregates as the expenses dashboard."""
import base64
import re
import unicodedata
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import (
    Flowable, SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, Image,
)
from reportlab.graphics.shapes import Drawing, Rect

WINE = colors.HexColor("#7A1E2C")
INK = colors.HexColor("#253141")
MUTED = colors.HexColor("#636D78")
PALE = colors.HexColor("#F5F3F1")
LINE = colors.HexColor("#E4E3E0")
TEAL = colors.HexColor("#357C71")
GOLD = colors.HexColor("#C18D44")
PALETTE = [WINE, TEAL, GOLD, colors.HexColor("#61748A"), colors.HexColor("#B6BCC2")]
MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre")
STATUS = {"paid": "Pagada", "pending": "Pendiente", "pending_review": "Pendiente de pago",
          "accepted": "Pendiente de pago", "sent_to_accountant": "Pendiente de pago",
          "observed": "Con observación"}


def period_label(period):
    return f"{MONTHS[int(period[5:7]) - 1].capitalize()} {period[:4]}"


def expense_pdf_filename(period, reports):
    company = (reports[0][0].get("nombre") or "Empresa") if len(reports) == 1 else "Consolidado"
    name = unicodedata.normalize("NFKD", str(company)).encode("ascii", "ignore").decode()
    name = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:100] or "Empresa"
    return f"{name.title()}_{period_label(period).replace(' ', '_')}.pdf"


def money(value):
    return f"${float(value or 0):,.2f}"


def _logo(profile):
    """Only use the authorized company's stored image, never a remote URL."""
    data = str(profile.get("pdf_logo_data_url") or "")
    if data.startswith("data:image/") and "," in data and len(data) <= 8_000_000:
        try:
            raw = BytesIO(base64.b64decode(data.split(",", 1)[1], validate=True))
            reader = ImageReader(raw)
            w, h = reader.getSize()
            if w <= 0 or h <= 0 or w * h > 25_000_000:
                return None
            reader.getRGBData()  # ensure the image can actually be rendered
            scale = min(106 / w, 48 / h)
            raw.seek(0)
            return Image(raw, width=w * scale, height=h * scale)
        except Exception:
            pass
    return None


def _fit(value, max_width, font="Helvetica", size=9):
    value = str(value)
    if stringWidth(value, font, size) <= max_width:
        return value
    while value and stringWidth(value + "…", font, size) > max_width:
        value = value[:-1]
    return value + "…"


class DonutCard(Flowable):
    """A proportional donut; signed aggregates receive a truthful fallback instead."""
    def __init__(self, width, title, entries, subtitle, center=None, signed=False):
        super().__init__()
        self.width, self.height = width, 230
        self.title, self.entries, self.subtitle, self.center = title, entries, subtitle, center
        self.signed = signed

    def draw(self):
        c, w, h = self.canv, self.width, self.height
        c.setFillColor(colors.white); c.setStrokeColor(LINE)
        c.roundRect(0, 0, w, h, 10, fill=1, stroke=1)
        c.setFillColor(INK); c.setFont("Helvetica-Bold", 11)
        c.drawString(13, h - 19, self.title)
        entries = self.entries
        total = sum(float(e[1]) for e in entries)
        valid = not self.signed and bool(entries) and total > 0 and all(e[1] >= 0 for e in entries)
        if valid:
            radius, x, y = 47, w / 2, h - 79
            angle = 90
            for label, amount, color in entries:
                sweep = amount / total * 360
                if sweep:
                    c.setFillColor(color); c.setStrokeColor(color)
                    c.wedge(x-radius, y-radius, x+radius, y+radius, angle, -sweep, fill=1, stroke=0)
                    angle -= sweep
            c.setFillColor(colors.white); c.circle(x, y, 32, fill=1, stroke=0)
            c.setFillColor(INK); c.setFont("Helvetica-Bold", 11)
            c.drawCentredString(x, y+2, self.center or f"{entries[0][1] / total:.0%}")
            c.setFillColor(MUTED); c.setFont("Helvetica", 7)
            c.drawCentredString(x, y-9, "del total agrupado" if not self.center else "pagado")
            start = h - 145
            for i, (label, amount, color) in enumerate(entries[:5]):
                yy = start - i*14
                c.setFillColor(color); c.roundRect(13, yy-2, 8, 8, 2, fill=1, stroke=0)
                c.setFillColor(INK); c.setFont("Helvetica", 8)
                c.drawString(26, yy, _fit(label, w-75, size=8))
                c.setFont("Helvetica-Bold", 8)
                c.drawRightString(w-13, yy, f"{amount/total:.1%}")
        else:
            c.setFillColor(MUTED); c.setFont("Helvetica", 9)
            c.drawCentredString(w/2, h-61, "Sin distribución porcentual")
            c.drawCentredString(w/2, h-76, "para importes netos con signo." if entries else "No hay datos.")
            maximum = max((abs(e[1]) for e in entries), default=0) or 1
            for i, (label, amount, color) in enumerate(entries[:5]):
                yy = h-104-i*22
                c.setFillColor(INK); c.setFont("Helvetica", 8)
                c.drawString(13, yy, _fit(label, w-105, size=8))
                c.drawRightString(w-13, yy, money(amount))
                c.setFillColor(PALE); c.rect(13, yy-10, w-26, 4, fill=1, stroke=0)
                c.setFillColor(color if amount >= 0 else GOLD)
                c.rect(13, yy-10, (w-26)*abs(amount)/maximum, 4, fill=1, stroke=0)
        c.setFillColor(MUTED); c.setFont("Helvetica", 7)
        c.drawString(13, 9, _fit(self.subtitle, w-26, size=7))


class RankingCard(Flowable):
    def __init__(self, width, title, rows):
        super().__init__()
        self.width, self.height, self.title, self.rows = width, 173, title, rows[:5]

    def draw(self):
        c, w, h = self.canv, self.width, self.height
        c.setStrokeColor(LINE); c.setFillColor(colors.white)
        c.roundRect(0, 0, w, h, 10, fill=1, stroke=1)
        c.setFillColor(INK); c.setFont("Helvetica-Bold", 11)
        c.drawString(13, h-19, self.title)
        if not self.rows:
            c.setFillColor(MUTED); c.setFont("Helvetica", 9)
            c.drawString(13, h-43, "Sin datos para los filtros seleccionados.")
            return
        maximum = max(abs(float(r["amount"])) for r in self.rows) or 1
        for i, row in enumerate(self.rows):
            y = h - 40 - i*26
            a = float(row["amount"])
            c.setFillColor(INK); c.setFont("Helvetica", 9)
            c.drawString(13, y, _fit(row["label"], w-116, size=9))
            c.setFont("Helvetica-Bold", 9); c.drawRightString(w-13, y, money(a))
            c.setFillColor(PALE); c.roundRect(13, y-13, w-26, 6, 3, fill=1, stroke=0)
            if a:
                c.setFillColor(WINE if a >= 0 else GOLD)
                c.roundRect(13, y-13, (w-26)*abs(a)/maximum, 6, 2, fill=1, stroke=0)


def build_expense_analytics_pdf(period, reports):
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=letter, leftMargin=42, rightMargin=42,
                            topMargin=63, bottomMargin=43, title=f"Análisis de gastos | {period_label(period)}")
    width = doc.width - 12  # BaseDocTemplate frame has six points of padding on each side.
    heading = ParagraphStyle("heading", fontName="Helvetica-Bold", fontSize=23, leading=27, textColor=INK)
    company_style = ParagraphStyle("company", fontName="Helvetica-Bold", fontSize=14, leading=18, textColor=WINE)
    section = ParagraphStyle("section", fontName="Helvetica-Bold", fontSize=12, leading=15,
                             textColor=WINE, spaceBefore=9, spaceAfter=5, keepWithNext=True)
    body = ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=12, textColor=MUTED)
    item = ParagraphStyle("item", fontName="Helvetica", fontSize=9, leading=11, textColor=INK)
    kpi_label = ParagraphStyle("kpi_label", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=MUTED)
    story = []

    def para(value, style=body):
        return Paragraph(escape(str(value)), style)

    def intro(profile, title="Análisis de gastos"):
        lines = [para(title, heading), para(profile.get("nombre") or "Empresa", company_style),
                 para(f"{period_label(period)} · {profile.get('rfc') or 'MXN'}" + (" · MXN" if profile.get("rfc") else ""))]
        logo = _logo(profile)
        if logo:
            t = Table([[lines, logo]], colWidths=[width-115, 115])
            t.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("ALIGN", (1,0), (1,0), "RIGHT"),
                                   ("LEFTPADDING", (0,0), (-1,-1), 0), ("RIGHTPADDING", (0,0), (-1,-1), 0)]))
            story.append(t)
        else:
            story.extend(lines)

    def kpis(totals, count):
        labels = ["GASTO TOTAL", "PAGADO", "PENDIENTE", "FACTURAS"]
        values = [money(totals.get(k)) for k in ("all", "paid", "pending")] + [f"{count:,}"]
        accents = [WINE, TEAL, GOLD, INK]
        cells = []
        cardw = (width-18)/4
        for label, val, color in zip(labels, values, accents):
            vsize = 15
            while stringWidth(val, "Helvetica-Bold", vsize) > cardw-16 and vsize > 7:
                vsize -= 0.5
            vstyle = ParagraphStyle("value", fontName="Helvetica-Bold", fontSize=vsize, leading=vsize+3, textColor=color)
            card = Table([[para(label, kpi_label)], [para(val, vstyle)]], colWidths=[cardw])
            card.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,-1), PALE), ("LINEABOVE", (0,0), (-1,0), 2, color),
                                      ("TOPPADDING", (0,0), (0,0), 9), ("BOTTOMPADDING", (0,1), (0,1), 9),
                                      ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8)]))
            cells.extend([card, ""])
        table = Table([cells[:-1]], colWidths=[cardw,6,cardw,6,cardw,6,cardw])
        table.setStyle(TableStyle([("LEFTPADDING", (0,0), (-1,-1), 0), ("RIGHTPADDING", (0,0), (-1,-1), 0),
                                   ("TOPPADDING", (0,0), (-1,-1), 0), ("BOTTOMPADDING", (0,0), (-1,-1), 0)]))
        story.extend([Spacer(1, 12), table, Spacer(1, 12)])

    def dashboard(totals, concepts, suppliers, supplier_title="Principales proveedores"):
        paid, pending = float(totals.get("paid") or 0), float(totals.get("pending") or 0)
        payment = [("Pagado", paid, TEAL), ("Pendiente", pending, GOLD)]
        center = f"{paid/(paid+pending):.0%}" if paid+pending > 0 and paid >= 0 and pending >= 0 else None
        ranked = [(str(row["label"]), float(row["amount"])) for row in concepts]
        signed = any(a < 0 for _, a in ranked)
        entries = [(name, a, PALETTE[i]) for i, (name, a) in enumerate(ranked[:5 if signed else 4])]
        if not signed and len(ranked) > 4:
            entries.append(("Otras categorías", sum(a for _,a in ranked[4:]), PALETTE[-1]))
        cardw = (width-10)/2
        pair = Table([[DonutCard(cardw, "Pagado vs. pendiente", payment if paid or pending else [],
                                "Saldo de las facturas seleccionadas", center),
                       "", DonutCard(cardw, "Distribución por concepto", entries,
                                     "Principales 5 partidas (importe neto)" if signed else "Participación de las categorías mostradas", signed=signed)]],
                     colWidths=[cardw,10,cardw])
        pair.setStyle(TableStyle([("LEFTPADDING", (0,0), (-1,-1), 0), ("RIGHTPADDING", (0,0), (-1,-1), 0),
                                  ("TOPPADDING", (0,0), (-1,-1), 0), ("BOTTOMPADDING", (0,0), (-1,-1), 0)]))
        story.extend([pair, Spacer(1, 10), RankingCard(width, supplier_title, suppliers), Spacer(1, 10)])

    def dimensional(title, data, status=False):
        if not data:
            story.extend([para(title, section), para("Sin datos para los filtros seleccionados.")])
            return
        maximum = max(abs(float(row["amount"])) for row in data) or 1
        bw = 115
        rows = [[para(title, section), "", ""], [para("Categoría", kpi_label), para("Importe relativo", kpi_label), para("MXN", kpi_label)]]
        for row in data:
            name = STATUS.get(row["label"], row["label"]) if status else row["label"]
            amount = float(row["amount"])
            drawing = Drawing(bw, 12)
            drawing.add(Rect(0, 3, bw, 6, fillColor=PALE, strokeColor=None))
            if amount:
                drawing.add(Rect(0, 3, bw * abs(amount) / maximum, 6,
                                 fillColor=TEAL if status and row["label"] == "paid" else (WINE if amount >= 0 else GOLD), strokeColor=None))
            rows.append([para(name, item), drawing, money(amount)])
        table = Table(rows, colWidths=[width-bw-117, bw+12, 105], repeatRows=2)
        table.setStyle(TableStyle([("SPAN", (0,0), (-1,0)), ("BACKGROUND", (0,1), (-1,1), PALE),
                                   ("ALIGN", (-1,2), (-1,-1), "RIGHT"), ("FONTNAME", (-1,2), (-1,-1), "Helvetica-Bold"),
                                   ("FONTSIZE", (-1,2), (-1,-1), 9), ("TEXTCOLOR", (-1,2), (-1,-1), INK),
                                   ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LINEBELOW", (0,2), (-1,-1), .3, LINE),
                                   ("TOPPADDING", (0,0), (-1,-1), 3), ("BOTTOMPADDING", (0,0), (-1,-1), 3)]))
        story.extend([Spacer(1, 6), table])

    def compact_dimension(title, data, col_width, status=False):
        rows = [[para(title, section), ""], [para("Categoría", kpi_label), para("MXN", kpi_label)]]
        for row in data:
            name = STATUS.get(row["label"], row["label"]) if status else row["label"]
            rows.append([para(name, item), money(row["amount"])])
        if not data:
            rows.append([para("Sin datos."), ""])
        table = Table(rows, colWidths=[col_width-85,85])
        table.setStyle(TableStyle([("SPAN",(0,0),(-1,0)), ("BACKGROUND",(0,1),(-1,1),PALE),
                                   ("ALIGN",(-1,2),(-1,-1),"RIGHT"), ("VALIGN",(0,0),(-1,-1),"TOP"),
                                   ("FONTNAME",(-1,2),(-1,-1),"Helvetica-Bold"), ("FONTSIZE",(-1,2),(-1,-1),8),
                                   ("LINEBELOW",(0,2),(-1,-1),.3,LINE), ("TOPPADDING",(0,0),(-1,-1),3),
                                   ("BOTTOMPADDING",(0,0),(-1,-1),3)]))
        return table

    def breakdown(data):
        groups = [("Distribución por concepto","concept"),("Gasto por estado","status"),
                  ("Distribución por zona","zone"),("Evolución del gasto","month")]
        col_width = (width-12)/2
        left = [compact_dimension(title, data.get(f"by_{key}",[]), col_width, key=="status") for title,key in groups]
        right = [compact_dimension("Comparación por proveedor",data.get("by_supplier",[]),col_width)]
        # Keep the two-column breakdown together only when its actual measured height fits.
        heights = [sum(t.wrap(col_width, 600)[1] for t in column) for column in (left,right)]
        if max(heights) <= 590:
            panel = Table([[left,"",right]], colWidths=[col_width,12,col_width])
            panel.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"), ("LEFTPADDING",(0,0),(-1,-1),0),
                                       ("RIGHTPADDING",(0,0),(-1,-1),0), ("TOPPADDING",(0,0),(-1,-1),0),
                                       ("BOTTOMPADDING",(0,0),(-1,-1),0)]))
            story.append(panel)
        else:
            for title,key in groups+[("Comparación por proveedor","supplier")]:
                dimensional(title, data.get(f"by_{key}",[]), status=key=="status")

    def alerts(data):
        labels = {"duplicate_invoice_numbers": "Facturas repetidas", "similar_invoices": "Posibles duplicados",
                  "pending_suppliers": "Proveedores por validar", "vouchers_without_amount": "Vales sin monto",
                  "vouchers_not_invoiced": "Vales sin factura", "accounting_payment_overdue": "Pagos atrasados"}
        story.append(para("Alertas de control", section))
        story.append(para(" · ".join(f"{labels.get(key,key)}: {value}" for key,value in data.get("alerts",{}).items()) or "Sin alertas."))

    if len(reports) > 1:
        intro({"nombre": f"Vista consolidada · {len(reports)} empresas"}, "Análisis consolidado de gastos")
        totals = {k: sum(d["totals"][k] for _,d in reports) for k in ("all","paid","pending")}
        kpis(totals, sum(d["invoice_count"] for _,d in reports))
        dimensional("Gasto por empresa", [{"label": p.get("nombre") or "Empresa", "amount": d["totals"]["all"]} for p,d in reports])
        story.append(para("A continuación se incluye el análisis por empresa con los filtros aplicados."))
        story.append(PageBreak())

    for idx, (profile, data) in enumerate(reports):
        if idx:
            story.append(PageBreak())
        intro(profile)
        filters = data.get("filter_labels", {})
        story.append(Spacer(1, 5))
        story.append(para("Filtros: " + " | ".join(f"{name}: {filters.get(key, 'Todos')}" for key,name in
                             [("zone","Zona"),("supplier","Proveedor"),("concept","Concepto"),("status","Estado")])))
        kpis(data["totals"], data["invoice_count"])
        dashboard(data["totals"], data.get("by_concept", []), data.get("by_supplier", []))
        alerts(data)
        story.append(Spacer(1, 7))
        story.append(para("Resumen ejecutivo · Importes netos de notas de crédito. Las gráficas muestran las principales categorías del mes seleccionado."))
        story.append(PageBreak())
        story.extend([para("Desglose financiero", heading), para(f'{profile.get("nombre") or "Empresa"} · {period_label(period)} · MXN')])
        breakdown(data)
        story.extend([Spacer(1,8), para("Resumen por fecha de factura. Hasta 20 categorías por agrupación, como en el sistema. No incluye el detalle individual de facturas.")])

    def decorate(pdf, _doc):
        pw, ph = letter
        pdf.setFillColor(WINE); pdf.rect(0, ph-43, pw, 43, fill=1, stroke=0)
        path = Path(__file__).resolve().parents[1]/"static"/"img"/"ge-isotype-light.png"
        if path.exists():
            pdf.drawImage(str(path), 42, ph-35, width=36, height=27, preserveAspectRatio=True, mask="auto")
            pdf.setFillColor(colors.white); pdf.setFont("Helvetica-Bold", 12); pdf.drawString(82, ph-27, "GE CONTROL")
        else:
            pdf.setFillColor(colors.white); pdf.setFont("Helvetica-Bold", 12); pdf.drawString(42, ph-27, "GE CONTROL")
        pdf.setFillColor(colors.white); pdf.setFont("Helvetica", 9)
        pdf.drawRightString(pw-42, ph-27, "GASTOS Y PAGOS  /  REPORTE FINANCIERO")
        pdf.setStrokeColor(LINE); pdf.line(42, 37, pw-42, 37)
        pdf.setFillColor(MUTED); pdf.setFont("Helvetica", 8)
        pdf.drawString(42, 25, f"Análisis financiero · {period_label(period)} · {period}")
        pdf.drawRightString(pw-42, 25, f"Página {pdf.getPageNumber()}")

    doc.build(story, onFirstPage=decorate, onLaterPages=decorate)
    output.seek(0)
    return output
