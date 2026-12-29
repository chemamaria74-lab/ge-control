from services.transport_operation_ledger import reconcile_operations, monthly_movements, xml_operation
from services.transport_daily_review import summarize_days

T = "11111111-1111-4111-8111-111111111111"
I = "22222222-2222-4222-8222-222222222222"


def pair(uuid, kind, start="2026-12-31T22:35:00", end="2027-01-01T01:35:00"):
    return xml_operation(f'''<Comprobante TipoDeComprobante="{kind}" Fecha="2027-01-03T10:00:00" Total="100">
      <Receptor Rfc="AAAA010101AAA" Nombre="CLIENTE"/><Complemento>
      <CartaPorte IdCCP="{uuid}"><Ubicaciones>
      <Ubicacion TipoUbicacion="Origen" FechaHoraSalidaLlegada="{start}"/>
      <Ubicacion TipoUbicacion="Destino" FechaHoraSalidaLlegada="{end}"/>
      </Ubicaciones><Mercancias><Mercancia BienesTransp="15111510" Descripcion="Gas LP" ClaveUnidad="LTR" Cantidad="36283.17"/></Mercancias></CartaPorte>
      <TimbreFiscalDigital UUID="{uuid}"/></Complemento></Comprobante>''', uuid, kind)


def test_unbilled_trip_visible_and_later_invoice_does_not_duplicate():
    cp = {"id": 1, "movimientos": pair(T, "T")}
    moves, issues = reconcile_operations([cp], [], [], "2026-12")
    assert not issues and moves[0]["facturacion_pendiente"]
    inv = {"viaje_ids": [1], "movimientos": pair(I, "I")}
    moves, issues = reconcile_operations([cp], [inv], [], "2026-12")
    assert not issues and len(moves) == 2
    assert moves[0]["uuid"] == T and moves[0]["uuid_fiscal"] == I
    assert not moves[0]["facturacion_pendiente"]
    december = summarize_days(2026, 12, moves)["dias"][-1]
    january = summarize_days(2027, 1, moves)["dias"][0]
    assert december["transito_final_documentado"] == january["transito_inicial_documentado"] == "36283.17"
    assert len(monthly_movements(moves, "2026-12")) == len(monthly_movements(moves, "2027-01")) == 1
    assert monthly_movements(moves, "2026-12")[0]["uuid_cfdi"] == I


def test_conflicting_invoice_not_counted_twice():
    cp = {"id": 1, "movimientos": pair(T, "T")}
    inv = {"viaje_ids": [1], "movimientos": pair(I, "I", end="2027-01-02T01:35:00")}
    moves, issues = reconcile_operations([cp], [inv], [], "2026-12")
    assert issues and len(moves) == 2 and moves[0]["facturacion_pendiente"]


def test_unlinked_identical_invoice_requires_reconciliation():
    moves, issues = reconcile_operations([{"id": 1, "movimientos": pair(T, "T")}],
        [{"movimientos": pair(I, "I")}], [], "2026-12")
    assert issues and len(moves) == 2
