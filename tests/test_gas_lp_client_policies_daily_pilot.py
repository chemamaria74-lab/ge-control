import os
from decimal import Decimal

import pytest
from fastapi import HTTPException
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-key")

from routes.internal_users_mod import core, timbrado, ventas_diarias as daily


def invoice(**kwargs):
    return core.GasLpInternalFacturaPayload(litros=100, precio_unitario=12, **kwargs)


def customer(*, credit=False, days=0, discount=None):
    return {"metadata": {"credito_ppd":{"credito_habilitado":credit,"dias_credito":days},
                         "descuento_facturacion": discount or {}}}


def test_policy_blocks_ppd_without_credit_and_days():
    receptor = {"rfc":"ABC123456ABC"}
    with pytest.raises(HTTPException) as exc:
        timbrado._validate_assistant_customer_policy(invoice(metodo_pago="PPD"), customer(), receptor)
    assert exc.value.detail["code"] == "gas_lp_cliente_credito_requerido"
    with pytest.raises(HTTPException):
        timbrado._validate_assistant_customer_policy(invoice(metodo_pago="PPD"), customer(credit=True), receptor)
    timbrado._validate_assistant_customer_policy(invoice(metodo_pago="PPD"), customer(credit=True,days=15), receptor)


def test_discount_requires_customer_policy_and_caps_amount():
    receptor = {"rfc":"ABC123456ABC"}
    payload = invoice(descuento=1, tipo_descuento="por_litro", descuento_capturado=1)
    with pytest.raises(HTTPException):
        timbrado._validate_assistant_customer_policy(payload, customer(), receptor)
    timbrado._validate_assistant_customer_policy(payload, customer(discount={"activo":True,"tipo":"por_litro","valor":1}), receptor)
    with pytest.raises(HTTPException):
        timbrado._validate_assistant_customer_policy(payload, customer(discount={"activo":True,"tipo":"por_litro","valor":.5}), receptor)


def test_lower_manual_price_cannot_bypass_discount():
    payload = invoice()
    receptor = {"rfc":"ABC123456ABC"}
    facility = {"precio_litro":"13.50"}
    with pytest.raises(HTTPException):
        timbrado._validate_assistant_customer_policy(payload, customer(), receptor, facility, {})
    timbrado._validate_assistant_customer_policy(payload, customer(discount={"activo":True,"tipo":"precio_especial","precio_especial_litro":12}), receptor, facility, {})


@pytest.mark.parametrize("method", ["PUE", "PPD"])
def test_public_general_is_exempt_from_individual_customer_policies(method):
    payload = invoice(metodo_pago=method, descuento=1)
    for row in (None, customer()):
        timbrado._validate_assistant_customer_policy(payload, row, {"rfc":"XAXX010101000"})


def test_non_fiscal_customer_uses_existing_catalog_without_generic_rfc():
    item = core._gas_lp_cliente_row({"owner_user_id":"u","tenant_id":"t","perfil_id":1}, core.GasLpInternalClientePayload(
        requiere_factura=False, nombre="Cliente operativo", rfc="", telefono="5551234567", direccion="Calle 1"))
    assert item["rfc"] == ""
    assert item["metadata"]["requiere_factura"] is False
    assert item["metadata"]["telefono"] == "5551234567"
    assert core._normalize_gas_lp_cliente_credit(item)["direccion"] == "Calle 1"


def sale(**updates):
    values = dict(origen_tipo="vehiculo",origen_id=1,lectura_inicial="1000",lectura_final="1100",
                  rubros={"residencial":60,"comercial":40},pagos={"efectivo":800,"transferencia":400},confirmado=True)
    values.update(updates)
    return daily.DailySalePilot(**values)


def test_daily_calculation_matches_meter_price_breakdown():
    qty, total = daily._pilot_calculate(sale(), {"lectura_final":"1000"}, Decimal("12"))
    assert qty == 100 and total == 1200


@pytest.mark.parametrize("updates,previous", [
    ({"pagos":{"efectivo":500}},None),
    ({"rubros":{"residencial":80}},None),
    ({"lectura_final":999},None),
    ({"confirmado":False},None),
    ({},{"lectura_final":"999"}),
])
def test_daily_rejects_inconsistent_close(updates,previous):
    with pytest.raises(HTTPException):
        daily._pilot_calculate(sale(**updates), previous, Decimal("12"))


def test_cylinder_stock_not_meter():
    qty,total = daily._pilot_calculate(sale(producto="c20",lectura_inicial=20,entradas=10,lectura_final=25,
        rubros={"residencial":5},pagos={"efectivo":1000}),None,Decimal("200"))
    assert qty == 5 and total == 1000
    with pytest.raises(HTTPException):
        daily._pilot_calculate(sale(),None,Decimal("0"))


def test_stamp_request_id_is_reserved_once():
    from types import SimpleNamespace
    from uuid import uuid4
    class ReservationTable:
        def __init__(self):
            self.keys = set()
        def table(self, name):
            assert name == "gas_lp_solicitudes_timbrado"
            return self
        def upsert(self, row, on_conflict, ignore_duplicates):
            assert on_conflict == "tenant_id,perfil_id,solicitud_id"
            assert ignore_duplicates is True
            self.key = tuple(row[k] for k in ("tenant_id", "perfil_id", "solicitud_id"))
            return self
        def execute(self):
            if self.key in self.keys:
                return SimpleNamespace(data=[])
            self.keys.add(self.key)
            return SimpleNamespace(data=[{}])
    sb = ReservationTable()
    user = {"tenant_id": str(uuid4()), "perfil_id": 1}
    req = str(uuid4())
    timbrado._reserve_sale_stamp_attempt(sb, user, req)
    with pytest.raises(HTTPException) as exc:
        timbrado._reserve_sale_stamp_attempt(sb, user, req)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "gas_lp_invoice_attempt_exists"
    timbrado._reserve_sale_stamp_attempt(sb, {**user, "perfil_id": 2}, req)
    timbrado._reserve_sale_stamp_attempt(sb, user, str(uuid4()))


def test_stamp_reservation_is_before_pac_and_after_policy():
    import inspect
    source = inspect.getsource(timbrado._gas_lp_internal_crear_factura_impl)
    assert source.index("_validate_assistant_customer_policy(") < source.index("_reserve_sale_stamp_attempt(")
    assert source.index("_reserve_sale_stamp_attempt(") < source.index("resultado = timbrar_cfdi(xml)")


def test_daily_adjustments_discounts_and_deposit():
    payload = sale(lectura_final=2000, ajustes={"otras_salidas":20,"traspasos":30},
        descuentos={"contado_cantidad":100,"contado_monto":100,"credito_cantidad":50,"credito_monto":50},
        rubros={"residencial":950}, pagos={"efectivo":"8955.50","credito":2000},
        depositos={"efectivo_depositado":8000,"gastos":100,"vale_retiro":50})
    assert daily._pilot_calculate(payload,None,Decimal("11.69")) == (Decimal("950"),Decimal("10955.50"))


@pytest.mark.parametrize("changes", [
    {"ajustes":{"otras_salidas":-5}}, {"ajustes":{"traspasos":101}},
    {"descuentos":{"contado_cantidad":1,"contado_monto":20}},
    {"depositos":{"efectivo_depositado":801}},
    {"descuentos":{"credito_cantidad":101}},
])
def test_daily_rejects_unbalanced_adjustments(changes):
    with pytest.raises(HTTPException):
        daily._pilot_calculate(sale(**changes),None,Decimal("12"))


def test_week_price_by_municipality_and_product():
    from services.gas_lp_weekly_prices import sales_zone_price
    week={"filas":[{"municipio":"Jerez","litro":"11.69","kilo":"21.65"}]}
    assert sales_zone_price(week,"Jerez","litros")==Decimal("11.69")
    assert sales_zone_price(week,"Jerez","c30")==Decimal("649.50")
    assert sales_zone_price(week,"Fresnillo","litros")==0
