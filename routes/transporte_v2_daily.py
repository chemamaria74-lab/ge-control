"""Read-only daily review. SAT export remains blocked until measured records exist."""
from datetime import date
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Header, HTTPException, Query
from routes import transporte_v2 as tr
from services.transport_daily_review import summarize_days
from services.transport_lpg_composition import composition_for_month

router = APIRouter()


def _rows(query_factory):
    # Bound each response to avoid the default REST row cap or oversized XML responses.
    last = 0
    while True:
        batch = query_factory().gt("id", last).order("id").limit(100).execute().data or []
        if not batch:
            break
        yield from batch
        last = batch[-1]["id"]


@router.get("/tr-v2/control-volumetrico/diarios/revisar")
def review_transport_daily(
    anio: int = Query(..., ge=2024, le=2100),
    mes: int = Query(..., ge=1, le=12),
    num_permiso_cne: str = Query(...),
    dia: int | None = Query(default=None, ge=1, le=31),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = tr._auth(authorization)
    pid = tr._profile_id(None, x_perfil_id)
    tr._require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona la empresa activa.")
    permit = tr._normalize_permiso_value(num_permiso_cne)
    modality, installation, description = tr._covol_permit_identity(permit)
    if modality not in {"PER7", "PER48"}:
        raise HTTPException(400, "Esta revisión es exclusiva de permisos de transporte.")
    sb = tr._sb(token)
    permit_rows = (sb.table(tr.TBL_PROVEEDORES).select("id,metadata")
                   .eq("user_id", uid).eq("perfil_id", pid).eq("activo", True)
                   .eq("permiso_cre", permit).limit(1).execute().data or [])
    if not permit_rows:
        raise HTTPException(404, "Permiso activo no encontrado en esta empresa.")
    period = f"{anio:04d}-{mes:02d}"
    try:
        selected_day = date(anio, mes, dia).isoformat() if dia is not None else None
    except ValueError as exc:
        raise HTTPException(422, "Fecha inválida para el periodo.") from exc
    movements, issues = [], []

    # Review historical CFDI because issuance period is not necessarily movement period.
    # No estimated arrival, CFDI issue date or assumed zero volume is substituted.
    def invoice_query():
        return (sb.table(tr.TBL_FACT_SERV).select("id,status,uuid_carta_ingreso,uuid_sat,xml_content,periodo_carta_ingreso")
                .eq("user_id", uid).eq("perfil_id", pid).eq("tipo", "carta_ingreso")
                .eq("num_permiso_cne", permit))

    for invoice in _rows(invoice_query):
        if tr._status_cancelado(invoice.get("status")):
            continue
        uuid = str(invoice.get("uuid_carta_ingreso") or invoice.get("uuid_sat") or "").strip()
        xml = invoice.get("xml_content")
        if not xml or not uuid:
            if invoice.get("periodo_carta_ingreso") == period:
                issues.append(f"Carta Ingreso {invoice['id']}: XML o UUID ausente.")
            continue
        try:
            root = ET.fromstring(xml)
        except (ET.ParseError, ValueError, TypeError):
            if invoice.get("periodo_carta_ingreso") == period:
                issues.append(f"Carta Ingreso {invoice['id']}: XML inválido.")
            continue
        places = tr._xml_all(root, "Ubicacion")
        products = tr._xml_all(root, "Mercancia")
        dates = [str(p.get("FechaHoraSalidaLlegada") or "") for p in places]
        # Keep complete historical pairs, including voyages spanning month boundaries.
        documented_days = sorted(d[:10] for d in dates if len(d) >= 10)
        relevant = (bool(documented_days) and documented_days[0][:7] <= period <= documented_days[-1][:7]
                    or invoice.get("periodo_carta_ingreso") == period)
        origins = [p for p in places if p.get("TipoUbicacion") == "Origen"]
        destinations = [p for p in places if p.get("TipoUbicacion") == "Destino"]
        if len(origins) != 1 or len(destinations) != 1 or not products:
            if relevant:
                issues.append(f"Carta Ingreso {invoice['id']}: reparto de volumen por ubicaciones requiere conciliación.")
            continue
        if any(str(p.get("ClaveUnidad") or "").upper() != "LTR" for p in products):
            if relevant:
                issues.append(f"Carta Ingreso {invoice['id']}: unidad distinta de litros; revisar conversión documentada.")
            continue
        if len(products) != 1:
            if relevant:
                issues.append(f"Carta Ingreso {invoice['id']}: varias mercancías; revisar asignación individual.")
            continue
        product = products[0]
        for kind, place in (("carga", origins[0]), ("descarga", destinations[0])):
            timestamp = place.get("FechaHoraSalidaLlegada")
            if not timestamp:
                if relevant:
                    issues.append(f"Carta Ingreso {invoice['id']}: fecha de {kind} ausente.")
                continue
            movements.append({"uuid": uuid, "tipo": kind, "fecha_hora": timestamp,
                              "producto": product.get("Descripcion") or product.get("BienesTransp"),
                              "clave_producto": product.get("BienesTransp"),
                              "litros": product.get("Cantidad"), "fuente": "Carta Ingreso"})

    def external_query():
        return (sb.table(tr.TBL_COVOL_EXTERNOS).select("id,uuid_cfdi,tipo_movimiento,fecha_hora,producto,clave_producto,volumen_litros")
                .eq("user_id", uid).eq("perfil_id", pid).eq("num_permiso_cne", permit))

    internal_index = {}
    for movement in movements:
        internal_index.setdefault((str(movement["uuid"]).upper(), movement["tipo"]), []).append(movement)
    for ext in _rows(external_query):
        # External XML may duplicate an internal invoice. Prefer the original XML.
        matches = internal_index.get((str(ext.get("uuid_cfdi")).upper(), ext.get("tipo_movimiento")), [])
        if matches:
            if not any(str(m.get("fecha_hora"))[:10] == str(ext.get("fecha_hora"))[:10]
                       and str(m.get("litros")) == str(ext.get("volumen_litros"))
                       for m in matches):
                issues.append(f"XML externo {ext['id']}: coincide UUID/tipo con otro documento; verificar fecha y volumen.")
            continue
        movements.append({"uuid": ext.get("uuid_cfdi"), "tipo": ext.get("tipo_movimiento"),
                          "fecha_hora": ext.get("fecha_hora"),
                          "producto": ext.get("producto") or ext.get("clave_producto"),
                          "clave_producto": ext.get("clave_producto"),
                          "litros": ext.get("volumen_litros"), "fuente": "XML externo"})

    composition = None
    if modality == 'PER48':
        try:
            composition = composition_for_month(permit_rows[0].get('metadata'), period)
        except ValueError as exc:
            issues.append(str(exc))
    equipment = tr._covol_equipment_from_catalog(sb, uid, pid, permit)
    summary = summarize_days(anio, mes, movements, issues, modalidad=modality)
    if selected_day:
        summary["dias"] = [item for item in summary["dias"] if item["fecha"] == selected_day]
    return {"ok": True, "periodo": period, "fecha": selected_day, "permiso": permit,
            "modalidad": modality, "clave_instalacion": installation,
            "descripcion_instalacion": description,
            "equipo": equipment, **summary,
            "patron_nombre_sat": f"D_{{GUID}}_{{RFC_CONTRIBUYENTE}}_{{RFC_PROVEEDOR}}_AAAA-MM-DD_{installation}_TRA_JSON.zip",
            "tipo_revision": "documental_no_fiscal",
            "composicion_gas_lp": composition,
            "descarga_sat_disponible": False,
            "bloqueos": [
                "Falta integrar lecturas reales de existencias por tanque y producto.",
                "Falta verificar capacidades, calibraciones y medidores de los equipos.",
                "Falta validar el generador contra Diario.schema.json y Comp-Transporte.schema.json.",
            ]}
