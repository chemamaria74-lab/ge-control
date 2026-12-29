"""Read-only daily review. SAT export remains blocked until measured records exist."""
from datetime import date
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Header, HTTPException, Query
from routes import transporte_v2 as tr
from services.transport_daily_review import summarize_days, day_key
from services.transport_operation_ledger import xml_operation, reconcile_operations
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


def load_operation_ledger(sb, uid, pid, permit, period):
    from services.transport_transformer import transport_covol_product_key, transport_covol_subproduct_key

    trips, invoices, external, issues = [], [], [], []
    def scoped(table, columns):
        return (sb.table(table).select(columns).eq("user_id", uid).eq("perfil_id", pid)
                .eq("num_permiso_cne", permit))

    def cp_query():
        return scoped(tr.TBL_CFDI, "id,viaje_id,status,uuid_sat,xml_content,fecha_timbrado").eq("tipo_cfdi", "T")

    for row in _rows(cp_query):
        if tr._status_cancelado(row.get("status")) or not row.get("uuid_sat"):
            continue
        try:
            movements = xml_operation(row.get("xml_content"), row["uuid_sat"], "T")
            trips.append({"id": row["viaje_id"], "movimientos": movements})
        except (ET.ParseError, TypeError, ValueError, InvalidOperation) as exc:
            if str(row.get("fecha_timbrado") or "")[:7] == period:
                issues.append(f"Carta Porte {row['id']}: {exc}.")

    def invoice_query():
        return scoped(tr.TBL_FACT_SERV, "id,status,uuid_carta_ingreso,uuid_sat,xml_content,periodo_carta_ingreso,viaje_ids,cfdi_relacionados").eq("tipo", "carta_ingreso")
    for row in _rows(invoice_query):
        if tr._status_cancelado(row.get("status")):
            continue
        uuid = row.get("uuid_carta_ingreso") or row.get("uuid_sat")
        if not uuid:
            continue
        try:
            movements = xml_operation(row.get("xml_content"), uuid, "I")
            related = row.get("cfdi_relacionados") or []
            if not isinstance(related, list):
                related = []
            ids = row.get("viaje_ids") or []
            if not isinstance(ids, list):
                ids = [ids]
            ids = ids + [r.get("viaje_id") for r in related if isinstance(r, dict)]
            root = ET.fromstring(row["xml_content"])
            uuids = [n.get("UUID") for n in root.iter() if n.tag.split("}")[-1] == "CfdiRelacionado"]
            invoices.append({"movimientos": movements, "viaje_ids": ids, "uuids_relacionados": uuids})
        except (ET.ParseError, TypeError, ValueError, InvalidOperation) as exc:
            if row.get("periodo_carta_ingreso") == period:
                issues.append(f"Carta Ingreso {row['id']}: {exc}.")

    def external_query():
        return scoped(tr.TBL_COVOL_EXTERNOS, "*")
    from uuid import UUID
    for row in _rows(external_query):
        try:
            uuid = str(UUID(str(row["uuid_cfdi"]))).upper()
            desc = row.get("producto") or row.get("clave_producto")
            code = transport_covol_product_key(row.get("clave_producto"), desc)
            vol = Decimal(str(row.get("volumen_litros")))
            if not vol.is_finite() or vol <= 0 or not code or not day_key(row.get("fecha_hora")) or row.get("tipo_movimiento") not in {"carga", "descarga"}:
                raise ValueError("registro externo incompleto")
            meta = row.get("metadata") or {}
            external.append({"uuid": uuid, "uuid_fiscal": uuid, "tipo": row["tipo_movimiento"],
                "fecha_hora": row["fecha_hora"], "producto": desc, "clave_producto": code,
                "clave_subproducto": transport_covol_subproduct_key(code, row.get("clave_subproducto"), desc),
                "litros": str(vol), "fuente": "XML externo", "tipo_cfdi": "Ingreso",
                "fecha_transaccion": meta.get("carta_ingreso_fecha") or row["fecha_hora"],
                "importe": row.get("importe") or 0, "id_ccp": row.get("id_ccp"),
                "rfc_receptor": row.get("rfc_contraparte"), "nombre_receptor": row.get("nombre_contraparte")})
        except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
            if row.get("periodo") == period:
                issues.append(f"XML externo {row['id']}: {exc}.")
    movements, reconciliation_issues = reconcile_operations(trips, invoices, external, period)
    return movements, issues + reconciliation_issues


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
    movements, issues = load_operation_ledger(sb, uid, pid, permit, period)
    composition = None
    if modality == 'PER48':
        try:
            composition = composition_for_month(permit_rows[0].get('metadata'), period)
        except ValueError as exc:
            issues.append(str(exc))
    equipment = tr._covol_equipment_from_catalog(sb, uid, pid, permit)
    summary = summarize_days(anio, mes, movements, issues, modalidad=modality)
    all_days = summary["dias"]
    pending = sorted({m["uuid"] for day in all_days for m in day["movimientos"] if m.get("facturacion_pendiente")})
    summary["conciliacion_mes"] = {
        "entradas": str(sum(Decimal(d["litros_recepcion_documental"]) for d in all_days)),
        "salidas": str(sum(Decimal(d["litros_entrega_documental"]) for d in all_days)),
        "transito_inicial": all_days[0]["transito_inicial_documentado"],
        "transito_final": all_days[-1]["transito_final_documentado"],
        "pendientes_facturacion": pending,
        "cuadra": not summary["incidencias"] and all(d["balance_documental_cuadra"] for d in all_days),
    }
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
