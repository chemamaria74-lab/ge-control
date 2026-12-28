"""Regression tests for operator payroll XLSX amounts."""
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import load_workbook

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-anon-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")

from routes import transporte_v2


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *_args):
        return self

    def eq(self, *_args):
        return self

    def limit(self, *_args):
        return self

    def order(self, *_args):
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


class OperatorPaymentExportTests(unittest.TestCase):
    def export(self, **kwargs):
        opts = dict(
            fecha_desde="2026-01-01", fecha_hasta="2026-01-07",
            operador_id=0, pago_banco=0, descuento_infonavit=0,
            gastos=0, gastos_json="", bases_json="", incluir_pagados=False,
            liquidacion_id=0, authorization="Bearer test", perfil_id=9,
            x_perfil_id="",
        )
        opts.update(kwargs)
        with patch.object(transporte_v2, "_auth", return_value=("user", "token")), \
             patch.object(transporte_v2, "_require_profile_if_present"):
            response = transporte_v2.transporte_v2_operator_payments_export(**opts)
        self.disposition = response.headers['content-disposition']
        return load_workbook(io.BytesIO(response.body)).active

    def historical(self, bank, infonavit, **kwargs):
        tables = {
            "tr_liquidaciones": [{
                "chofer_id": 7, "descuentos": infonavit,
                "periodo_inicio": "2026-01-01T00:00:00+00:00",
                "periodo_fin": "2026-01-07T23:59:59+00:00",
                "metadata": {
                    "tipo": "pago_operador",
                    "pago_banco": bank, "descuento_infonavit": infonavit,
                },
            }],
            "tr_liquidacion_items": [{
                "viaje_id": 1, "subtotal": 9000, "gastos": 80,
                "litros": 100, "kilos": 50,
                "metadata": {"fecha": "2026-01-01"},
            }],
        }
        sb = SimpleNamespace(table=lambda name: FakeQuery(tables[name]))
        with patch.object(transporte_v2, "_sb", return_value=sb), \
             patch.object(transporte_v2, "_operator_payment_catalog_map",
                          return_value={7: {"nombre": "José Núñez / de prueba"}}):
            return self.export(liquidacion_id=17, **kwargs)

    def test_history_without_operator_id_uses_frozen_amounts(self):
        # The history UI only sends liquidacion_id, not operador_id.
        sheet = self.historical(2800.25, 350.50)
        self.assertEqual(self.disposition, 'attachment; filename="Jose_Nunez_de_prueba_2026-01-01_al_2026-01-07.xlsx"')
        self.assertEqual(sheet["I7"].value, "PAGO POR BANCO")
        self.assertEqual(sheet["J7"].value, 2800.25)
        self.assertEqual(sheet["I8"].value, "INFONAVIT")
        self.assertEqual(sheet["J8"].value, 350.50)
        self.assertEqual(sheet["J6"].value, "=SUM(J4:J4)")
        self.assertEqual(sheet["J9"].value, "=J6-J7-J8")
        self.assertEqual(sheet["J10"].value, "=SUM(L4:L4)")
        self.assertEqual(sheet["J11"].value, "=J9+J10")
        self.assertEqual(sheet["J4"].value, 9000)
        self.assertEqual(sheet["L4"].value, 80)

    def test_history_with_zero_deductions_ignores_current_bases(self):
        sheet = self.historical(
            0, 0, pago_banco=999, descuento_infonavit=999,
            bases_json=json.dumps({"7": {"banco": 2000, "infonavit": 500}}),
        )
        self.assertEqual(sheet["J7"].value, 0)
        self.assertEqual(sheet["J8"].value, 0)

    def test_pending_individual_and_consolidated_amounts(self):
        item = {
            "viaje_id": 1, "operador_id": 7, "operador": "Operador de prueba",
            "fecha": "2026-01-01", "ya_liquidado": False, "total": 9000,
        }
        with patch.object(transporte_v2, "_operator_payment_preview",
                          return_value={"items": [item]}):
            sheet = self.export(operador_id=7, pago_banco=2500, descuento_infonavit=100)
            self.assertEqual(self.disposition, 'attachment; filename="Operador_de_prueba_2026-01-01_al_2026-01-07.xlsx"')
            self.assertEqual(sheet["J7"].value, 2500)
            self.assertEqual(sheet["J8"].value, 100)
            sheet = self.export(bases_json=json.dumps({"7": {"banco": 2100, "infonavit": 120}}))
            self.assertEqual(self.disposition, 'attachment; filename="pago_operadores_2026-01-01_2026-01-07.xlsx"')
            self.assertEqual(sheet["J7"].value, 2100)
            self.assertEqual(sheet["J8"].value, 120)
