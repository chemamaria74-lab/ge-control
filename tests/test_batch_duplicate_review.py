"""Tests for batch invoice duplicate review and saving the remaining invoice."""
import os
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import ValidationError

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")

from routes import gastos_gas_lp as gastos


class Query:
    def __init__(self, rows):
        self.rows = list(rows)

    def eq(self, key, value):
        self.rows = [row for row in self.rows if row.get(key) == value]
        return self

    def in_(self, key, values):
        self.rows = [row for row in self.rows if row.get(key) in values]
        return self

    def limit(self, amount):
        self.rows = self.rows[:amount]
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class BatchDuplicateReviewTests(unittest.TestCase):
    def setUp(self):
        self.ctx = {"is_admin": True, "tenant_id": "test", "perfil_id": 5, "actor_id": "admin"}
        self.tables = {
            "gas_lp_expense_suppliers": [{"id": 8, "commercial_name": "Proveedor de prueba",
                                           "validation_status": "validated", "status": "active"}],
            "gas_lp_expense_concepts": [{"id": 3, "status": "active"}],
            "gas_lp_expense_invoices": [
                {"id": 11, "supplier_id": 8, "invoice_number": "A-1", "invoice_date": "2026-01-02",
                 "total_mxn": 120, "status": "paid", "paid_on": "2026-02-03"},
                {"id": 12, "supplier_id": 8, "invoice_number": "A-2", "invoice_date": "2026-01-03",
                 "total_mxn": 80, "status": "sent_to_accountant"},
                {"id": 13, "supplier_id": 9, "invoice_number": "A-3", "status": "paid"},
            ],
        }

    def batch(self, folios, preview=False):
        return gastos.DirectInvoiceBatchCreate(
            supplier_id=8, concept_id=3, preview_only=preview,
            invoices=[{"invoice_number": folio, "invoice_date": date(2026, 1, 4), "total_mxn": 100}
                      for folio in folios],
        )

    def run_batch(self, payload, insert):
        with patch.object(gastos, "_ctx", return_value=self.ctx), \
             patch.object(gastos, "_base_query", side_effect=lambda ctx, name: Query(self.tables[name])), \
             patch.object(gastos, "_insert_expense_invoices", side_effect=insert), \
             patch.object(gastos, "_audit"):
            return gastos.create_direct_invoice_batch(payload, "", "", "", "")

    def test_preview_returns_actual_paid_and_pending_records(self):
        result = self.run_batch(self.batch(["a-1", "A-2", "A-3"], preview=True),
                                lambda *_: self.fail("Preview must not insert"))
        self.assertEqual([item["index"] for item in result["eligible"]], [2])
        paid, pending = [item["registered_invoices"][0] for item in result["skipped_duplicates"]]
        self.assertEqual((paid["id"], paid["status"], paid["paid_on"]), (11, "paid", "2026-02-03"))
        self.assertEqual((pending["id"], pending["status"]), (12, "sent_to_accountant"))
        self.assertEqual(paid["invoice_date"], "2026-01-02")
        self.assertEqual(paid["total_mxn"], 120)

    def test_one_eligible_invoice_can_be_saved_using_same_batch_path(self):
        def insert(ctx, rows):
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["invoice_number"], "A-3")
            return [{**rows[0], "id": 50}], [False]

        result = self.run_batch(self.batch(["A-3"]), insert)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["id"], 50)

    def test_all_duplicates_never_insert_and_empty_batch_still_invalid(self):
        result = self.run_batch(self.batch(["A-1", "A-2"]),
                                lambda *_: self.fail("Duplicates must not insert"))
        self.assertEqual(result["count"], 0)
        self.assertEqual(len(result["skipped_duplicates"]), 2)
        with self.assertRaises(ValidationError):
            self.batch([])
