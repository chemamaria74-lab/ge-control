from routes.internal_users_mod.conciliacion import _conciliacion_dashboard_breakdown


def test_dashboard_separates_instalaciones_ventas_traspasos_and_global_ppd():
    facilities = [
        {"id": 4, "nombre": "Planta", "tipo_instalacion": "planta"},
        {"id": 10, "nombre": "Estación", "tipo_instalacion": "estacion"},
    ]
    def invoice(id, facility, total, **kw):
        return {"id": id, "facility_id": facility, "total": total, "uuid_sat": str(id),
                "tipo_comprobante": "I", "status": "Vigente", "metodo_pago": "PUE", "volumen_litros": 10, **kw}
    rows = [
        invoice(1, 4, 100, descuento_confirmado=5),
        invoice(2, 10, 200),
        invoice(3, 4, 20, is_transfer=True),
        {**invoice(4, 4, 40), "status": "Cancelada fiscalmente"},
        invoice(5, 999, 50),
        {**invoice(6, 10, 60), "metodo_pago": "PPD", "saldo_insoluto": 60},
    ]
    pending = [rows[-1], {**invoice(7, 4, 80), "metodo_pago": "PPD", "saldo_insoluto": 80}]
    data = _conciliacion_dashboard_breakdown(rows, pending, facilities, {6: [{"saldo_insoluto": 20}]}, [], "2026-12-28")
    all_kpis = data["scopes"]["todas"]
    assert all_kpis["total_facturado"] == 410
    assert all_kpis["facturas"] == 4
    assert all_kpis["litros_facturados"] == 40
    assert all_kpis["litros_traspasos"] == 10
    assert all_kpis["ppd_facturado_periodo"] == 60
    assert all_kpis["ppd_litros_periodo"] == 10
    assert all_kpis["ppd_facturas_periodo"] == 1
    assert all_kpis["ppd_pendiente_periodo_actual"] == 20
    assert all_kpis["traspasos"] == 1 and all_kpis["total_traspasos"] == 20
    assert all_kpis["canceladas"] == 1
    assert all_kpis["descuentos_periodo"] == 5
    assert all_kpis["credito_estimado"] == 100
    assert data["scopes"]["plantas"]["total_facturado"] == 100
    assert data["scopes"]["estaciones"]["total_facturado"] == 260
    assert data["scopes"]["estaciones"]["credito_estimado"] == 20
    assert data["scopes"]["sin_clasificar"]["total_facturado"] == 50
    assert sum(f["kpis"]["total_facturado"] for f in data["facilities"]) == 410
