import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pypdf import PdfReader

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")

from routes import gastos_gas_lp as expenses
from services.expense_analytics_pdf import build_expense_analytics_pdf


@pytest.fixture
def batch_environment(monkeypatch):
    ctx = {"is_admin": True, "tenant_id": "tenant", "perfil_id": 7, "actor_id": "actor"}
    saved = []
    monkeypatch.setattr(expenses, "_ctx", lambda *args: ctx)

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def eq(self, field, value):
            self.rows = [r for r in self.rows if r.get(field) == value]
            return self

        def in_(self, field, values):
            self.rows = [r for r in self.rows if r.get(field) in values]
            return self

        def limit(self, count):
            return self

        def execute(self):
            return SimpleNamespace(data=self.rows)

    def query(scope, table):
        assert scope == ctx
        if table.endswith("suppliers"):
            return Query([{"id": i, "commercial_name": f"Proveedor {i}", "status": "active", "validation_status": "validated"} for i in (10, 20)])
        if table.endswith("concepts"):
            return Query([{"id": 1, "status": "active"}])
        if table.endswith("recipient_accounts"):
            return Query([{"id": 9, "recipient_id": 8, "status": "active"}])
        if table.endswith("recipients"):
            return Query([{"id": 8, "status": "active"}])
        raise AssertionError(table)

    def insert(scope, rows):
        saved.extend(rows)
        return [{**row, "id": i + 1} for i, row in enumerate(rows)], [False] * len(rows)

    monkeypatch.setattr(expenses, "_base_query", query)
    monkeypatch.setattr(expenses, "_insert_expense_invoices", insert)
    monkeypatch.setattr(expenses, "_invoice_alerts", lambda *args, **kwargs: [])
    monkeypatch.setattr(expenses, "_audit", lambda *args, **kwargs: None)
    return saved


def line(supplier_id=None, folio="123"):
    return dict(supplier_id=supplier_id, invoice_number=folio, invoice_date="2026-12-23", total_mxn=150)


def capture(lines, **kwargs):
    return expenses.create_direct_invoice_batch(expenses.DirectInvoiceBatchCreate(
        concept_id=1, invoices=lines, **kwargs
    ))


def test_different_suppliers_can_share_folio_and_reimbursement(batch_environment):
    response = capture([line(10), line(20)], payment_target="reimbursement",
                       reimbursement_recipient_id=8, reimbursement_account_id=9)
    assert response["count"] == 2
    assert [r["supplier_id"] for r in batch_environment] == [10, 20]
    assert all(r["profile_id"] == 7 and r["reimbursement_account_id"] == 9 for r in batch_environment)


def test_legacy_shared_supplier_still_works(batch_environment):
    assert capture([line(folio="123"), line(folio="456")], supplier_id=10)["count"] == 2
    assert [r["supplier_id"] for r in batch_environment] == [10, 10]


@pytest.mark.parametrize("lines", [[line(10), line(10)], [line(10), line(99)], [line(10), line()]])
def test_invalid_batch_is_rejected_before_writing(batch_environment, lines):
    with pytest.raises(HTTPException) as exc:
        capture(lines)
    assert exc.value.status_code == 400
    assert batch_environment == []


def test_existing_duplicate_identifies_supplier(batch_environment, monkeypatch):
    monkeypatch.setattr(expenses, "_invoice_alerts", lambda *args, **kw:
                        ["Número de factura repetido para este proveedor."] if kw["supplier_id"] == 10 else [])
    response = capture([line(10), line(20)])
    assert response["count"] == 1
    assert response["skipped_duplicates"][0]["supplier_id"] == 10
    assert batch_environment[0]["supplier_id"] == 20


def summary():
    return {
        "totals": {"all": 300, "paid": 150, "pending": 150}, "invoice_count": 2,
        "filter_labels": {"zone": "General", "supplier": "Todos", "concept": "Caja chica", "status": "Todos"},
        "by_concept": [{"label": "CAJA CHICA", "amount": 300}],
        "by_status": [{"label": "paid", "amount": 150}, {"label": "sent_to_accountant", "amount": 150}],
        "by_supplier": [{"label": "Proveedor A & B", "amount": 300}],
        "by_zone": [{"label": "General", "amount": 300}],
        "by_month": [{"label": "2026-12", "amount": 300}],
        "alerts": {"duplicate_invoice_numbers": 0},
        "detail": [{"invoice_number": "SECRET_DETAIL_123"}],
    }


def test_pdf_summary_contains_sections_not_individual_invoices():
    pdf = build_expense_analytics_pdf("2026-12", [({"nombre": "ALFA GAS", "rfc": "TEST"}, summary())])
    text = " ".join(p.extract_text() for p in PdfReader(pdf).pages)
    for expected in ("ALFA GAS", "2026-12", "Distribución por concepto", "Gasto por estado",
                     "Distribución por zona", "Comparación por proveedor", "Evolución del gasto",
                     "CAJA CHICA", "Proveedor A & B", "$300.00"):
        assert expected in text
    assert "SECRET_DETAIL_123" not in text


def test_export_multi_company_scope_is_authorized(monkeypatch):
    def ctx(auth, fleet, token, scope):
        if scope == "2|gas_lp":
            raise HTTPException(403, "Forbidden")
        return {"tenant_id": "tenant", "perfil_id": 1, "is_admin": True}

    monkeypatch.setattr(expenses, "_ctx", ctx)
    monkeypatch.setattr(expenses, "_profile", lambda _: {"nombre": "ALFA GAS"})
    monkeypatch.setattr(expenses, "_expense_analytics", lambda *args: summary())
    with pytest.raises(HTTPException) as exc:
        expenses.analytics_pdf("", "", "", "1|gas_lp", "2026-12", None, None, None, "", "1,2")
    assert exc.value.status_code == 403


def test_pdf_filename_is_company_month_year_and_header_safe():
    from services.expense_analytics_pdf import expense_pdf_filename
    assert expense_pdf_filename("2026-12", [({"nombre": "RUTH ORNELAS MUÑOZ"}, {})]) == "Ruth_Ornelas_Munoz_Diciembre_2026.pdf"
    unsafe = expense_pdf_filename("2026-12", [({"nombre": 'A/../ B\r\n"X'}, {})])
    assert unsafe == "A_B_X_Diciembre_2026.pdf"
    assert expense_pdf_filename("2026-12", [({}, {}), ({}, {})]) == "Consolidado_Diciembre_2026.pdf"


def test_pdf_can_embed_company_logo_and_render_signed_aggregates():
    import base64
    from pathlib import Path
    logo = Path(__file__).resolve().parents[1] / "static/img/ge-isotype.png"
    profile = {"nombre": "EMPRESA DE PRUEBA", "pdf_logo_data_url": "data:image/png;base64," + base64.b64encode(logo.read_bytes()).decode()}
    data = summary()
    data["by_concept"].append({"label": "NOTA DE CRÉDITO", "amount": -50})
    pdf = PdfReader(build_expense_analytics_pdf("2026-12", [(profile, data)]))
    text = " ".join(p.extract_text() for p in pdf.pages)
    assert "Diciembre 2026" in text and "Sin distribución porcentual" in text
    assert "NOTA DE CRÉDITO" in text
    assert len(pdf.pages[0].images) >= 2


def test_existing_payment_check_is_before_saving_invoice_and_uses_scoped_suppliers():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    script = (root / "static/js/gas_lp/gastos_admin.js").read_text()
    html = (root / "templates/gastos_gas_lp.html").read_text()
    assert "Pago sin factura" in html and "Pagos pendientes de factura" in html
    assert "Relacionar pago con esta factura" in script
    assert "Guardar sin relacionar" in script
    assert "if(await offerExistingPayments(shared,[attemptedInvoice]))return;d=await api('/invoices/direct'" in script
    assert "if(await offerExistingPayments(shared,invoices))return;const preview=await api('/invoices/direct/batch/preview'" in script
    assert script.index("await confirmBatchDuplicates(preview)") < script.index("d=await api('/invoices/direct/batch'")
    assert "supplier_ids=" in script
