import copy
import hashlib
import logging
import os
from io import BytesIO
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
import re
from typing import Optional
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field, field_validator

from services.general_cfdi import GeneralCfdiRequest, build_general_cfdi, select_issuer_regime
from services.general_bank_reconciliation import extract_bank_statement
from services.general_cfdi_preview import general_cfdi_preview_xml
from services.general_document_names import general_invoice_filename
from services.general_payment_details import invoice_pdf_notes
from services.sw_sapien import consultar_estatus_cfdi, emitir_timbrar_json, sw_runtime_config, timbrar_cfdi
from services.cfdi_cancellation import cancel_cfdi_universal
from services.email_delivery import retrieve_resend_email_status, send_gas_lp_invoice_email
from services.resend_webhooks import delivery_update, verify_resend_webhook
from services.fiscal_pdf import generar_pdf_cfdi_desde_xml, generar_pdf_ingreso_desde_xml
from services.general_schedule_worker import (acquire_general_stamp_slot, activation_schedule_values,
                                                cfdi_for_execution, execute_schedule, next_execution,
                                                next_execution_after_period,
                                                release_general_stamp_slot, reserve_general_folio,
                                                selected_general_logo)
from supabase_config import get_supabase_admin
from routes.transporte_mod.core import _scope, _require_supabase_scope, _scope_row, _sb_delete, _sb_get, _sb_insert, _sb_list, _sb_query, _sb_update

router = APIRouter(prefix="/general-facturacion", tags=["Facturación general"])
logger = logging.getLogger(__name__)

CONFIG = "general_fiscal_config"
CLIENTES = "general_facturacion_clientes"
PRODUCTOS = "general_facturacion_productos"
FACTURAS = "general_facturas"
PROGRAMACIONES = "general_facturacion_programaciones"
EJECUCIONES = "general_facturacion_ejecuciones"
COMPLEMENTOS = "general_facturacion_complementos_pago"
COMPLEMENTO_FACTURAS = "general_facturacion_complementos_facturas"
BANK_IMPORTS = "general_bank_statement_imports"
BANK_MOVEMENTS = "general_bank_movements"
BANK_AUDIT = "general_bank_reconciliation_audit"


@router.post("/webhooks/resend", include_in_schema=False)
async def resend_delivery_webhook(request: Request):
    secret = os.environ.get("RESEND_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Webhook de Resend no configurado.")
    raw_payload = await request.body()
    try:
        event = verify_resend_webhook(raw_payload, request.headers, secret)
    except ValueError as exc:
        raise HTTPException(401, str(exc)) from exc
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    email_id = str(data.get("email_id") or "")
    if not email_id:
        return {"ok": True, "updated": 0}
    sb = get_supabase_admin()
    rows = (sb.table(FACTURAS).select("id,email_delivery")
            .filter("email_delivery->>message_id", "eq", email_id).execute().data or [])
    updated = 0
    for row in rows:
        current = row.get("email_delivery") if isinstance(row.get("email_delivery"), dict) else {}
        merged = delivery_update(event, current)
        if merged is None:
            continue
        sb.table(FACTURAS).update({"email_delivery": merged}).eq("id", row["id"]).execute()
        updated += 1
    return {"ok": True, "updated": updated}


class FiscalConfig(BaseModel):
    banco: str = Field(default='', max_length=100)
    titular_cuenta: str = Field(default='', max_length=180)
    clabe: str = Field(default="", pattern=r"^(?:[0-9]{18})?$")
    rfc: str = Field(min_length=12, max_length=13)
    nombre_razon_social: str = Field(min_length=1, max_length=254)
    codigo_postal: str = Field(pattern=r"^\d{5}$")
    lugar_expedicion: Optional[str] = Field(default=None, pattern=r"^\d{5}$")
    regimen_fiscal: str = Field(pattern=r"^\d{3}$")
    regimen_fiscal_secundario: Optional[str] = Field(default=None, pattern=r"^\d{3}$")
    serie: str = Field(default="", max_length=25)
    email_envio: Optional[EmailStr] = None
    logo_data_url: str = Field(default="", max_length=500_000)
    logo_1_nombre: str = Field(default="Principal", min_length=1, max_length=60)
    logo_1_data_url: str = Field(default="", max_length=500_000)
    logo_2_nombre: str = Field(default="Alternativo", min_length=1, max_length=60)
    logo_2_data_url: str = Field(default="", max_length=500_000)
    pdf_header_color: str = Field(default="#7A1E2C", pattern=r"^#[0-9A-Fa-f]{6}$")
    pdf_header_text_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    pdf_title_color: str = Field(default="#4E111C", pattern=r"^#[0-9A-Fa-f]{6}$")

    @field_validator("logo_data_url", "logo_1_data_url", "logo_2_data_url")
    @classmethod
    def validate_logo_data_url(cls, value: str) -> str:
        value = str(value or "").strip()
        if value and not value.startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")):
            raise ValueError("El logo debe ser PNG, JPG o WebP.")
        return value


class GeneralCliente(BaseModel):
    rfc: str = Field(min_length=12, max_length=13)
    nombre: str = Field(min_length=1, max_length=254)
    codigo_postal: str = Field(pattern=r"^\d{5}$")
    regimen_fiscal: str = Field(pattern=r"^\d{3}$")
    uso_cfdi: str = Field(pattern=r"^[A-Z0-9]{3}$")
    email: Optional[EmailStr] = None
    metodo_pago_default: str = Field(default="PUE", pattern=r"^(PUE|PPD)$")
    forma_pago_default: str = Field(default="99", pattern=r"^\d{2}$")
    retencion_isr: bool = False
    retencion_isr_tasa: Decimal = Field(default=Decimal("0.0125"), ge=0, le=1)
    retencion_iva: bool = False
    retencion_iva_tasa: Decimal = Field(default=Decimal("0.106667"), ge=0, le=1)
    dias_credito: int = Field(default=0, ge=0, le=365)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_optional_email(cls, value):
        """HTML forms submit an optional empty email as ``""``; store it as absent."""
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None


def _client_due_date(scope: dict, receptor_rfc: str) -> str:
    """Calcula el vencimiento administrativo usando el plazo del receptor."""
    target = str(receptor_rfc or "").strip().upper()
    client = next((row for row in _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
                   if str(row.get("rfc") or "").strip().upper() == target), {})
    days = max(0, min(365, int(client.get("dias_credito") or 0)))
    return (date.today() + timedelta(days=days)).isoformat()


def _client_email(scope: dict, receptor_rfc: str) -> str:
    """Obtiene el correo fiscal vigente del receptor de una factura manual."""
    target = str(receptor_rfc or "").strip().upper()
    client = next((row for row in _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
                   if str(row.get("rfc") or "").strip().upper() == target), {})
    return str(client.get("email") or "").strip()


def _document_filename(factura: dict, extension: str) -> str:
    return general_invoice_filename(factura, extension)


def _invoice_pdf_branding(factura: dict, scope: dict) -> tuple[str, dict]:
    """Regenera la representación impresa con la marca vigente de la empresa."""
    theme_keys = ("pdf_header_color", "pdf_header_text_color", "pdf_title_color")
    config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
    _logo_name, current_logo = selected_general_logo(config, int(factura.get("logo_slot") or 1))
    logo_data = str(current_logo or factura.get("logo_data_url") or "")
    theme = {key: config.get(key) or factura.get(key) for key in theme_keys}
    return logo_data, theme


def _deliver_general_invoice_email(
    factura: dict, scope: dict, recipient: str, *, automatic: bool = False,
) -> dict:
    """Genera los adjuntos, envía el CFDI y conserva evidencia del intento."""
    recipient = str(recipient or "").strip()
    attempted_at = datetime.now(timezone.utc).isoformat()
    if not recipient:
        delivery = {
            "status": "no_enviado", "ok": False, "skipped": True,
            "recipient": "", "message_id": "",
            "error": "El cliente no tiene un correo fiscal configurado.",
            "attempted_at": attempted_at, "automatic": automatic,
        }
        _profile_update(FACTURAS, int(factura["id"]), scope, {"email_delivery": delivery})
        return delivery

    # Esta marca se escribe antes de llamar al proveedor. Si el proceso se
    # interrumpe después del envío, un reintento de timbrado no duplica correo.
    preparing = {
        "status": "preparando", "ok": False, "automatic": automatic,
        "recipient": recipient, "message_id": "", "attempted_at": attempted_at,
    }
    _profile_update(FACTURAS, int(factura["id"]), scope, {"email_delivery": preparing})
    try:
        cfdi = factura.get("cfdi_json") or {}
        concepts = cfdi.get("Conceptos") or []
        units = {str(item.get("Unidad") or item.get("ClaveUnidad") or "Unidad") for item in concepts}
        if len(units) == 1:
            quantity = sum(Decimal(str(item.get("Cantidad") or 0)) for item in concepts)
            unit_label = next(iter(units))
        else:
            quantity = len(concepts)
            unit_label = "conceptos"
        logo_data, pdf_theme = _invoice_pdf_branding(factura, scope)
        pdf = generar_pdf_ingreso_desde_xml(
            factura["xml_content"],
            logo_data_url=logo_data,
            observaciones=str(factura.get("notas") or ""),
            pdf_theme=pdf_theme,
        )
        result = send_gas_lp_invoice_email(
            to_email=recipient,
            issuer_name=str((cfdi.get("Emisor") or {}).get("Nombre") or "GE Control"),
            customer_name=str((cfdi.get("Receptor") or {}).get("Nombre") or "Cliente"),
            uuid_sat=str(factura.get("uuid_sat") or ""),
            total=cfdi.get("Total") or "0",
            xml_content=str(factura["xml_content"]),
            pdf_bytes=pdf,
            pdf_filename=_document_filename(factura, "pdf"),
            serie_folio="".join(filter(None, (str(factura.get("serie") or ""), str(factura.get("folio") or "")))),
            quantity=quantity,
            unit_label=unit_label,
        )
        delivery = {
            **result.as_metadata(),
            "status": "procesando" if result.ok else "error",
            "recipient": recipient,
            "automatic": automatic,
            "attempted_at": attempted_at,
        }
    except Exception as exc:
        delivery = {
            "status": "error", "ok": False, "recipient": recipient,
            "message_id": "", "error": str(exc), "attempted_at": attempted_at,
            "automatic": automatic,
        }
    _profile_update(FACTURAS, int(factura["id"]), scope, {"email_delivery": delivery})
    return delivery


class GeneralProducto(BaseModel):
    clave_prod_serv: str = Field(pattern=r"^\d{8}$")
    clave_unidad: str = Field(min_length=2, max_length=3)
    unidad: str = Field(default="", max_length=20)
    descripcion: str = Field(min_length=1, max_length=1000)
    no_identificacion: str = Field(default="", max_length=100)
    cuenta_predial: str = Field(default="", pattern=r"^$|^\d{1,150}$")
    valor_unitario: Decimal = Field(ge=0)
    iva_tasa: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    objeto_imp: str = Field(default="02", pattern=r"^(01|02|03|04)$")
    precio_incluye_iva: bool = False


class PaymentStatusUpdate(BaseModel):
    estado_pago: str = Field(pattern=r"^(pendiente|pagada)$")
    fecha_pago: Optional[datetime] = None


class BankMovementReview(BaseModel):
    action: str = Field(pattern=r"^(conciliar|sin_factura|ignorar|reabrir)$")
    factura_id: Optional[int] = None


class DueDateUpdate(BaseModel):
    fecha_vencimiento: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class InvoiceEmailRequest(BaseModel):
    email: EmailStr


class ComplementInvoice(BaseModel):
    factura_id: int
    monto: Decimal = Field(gt=0)


class PaymentComplementRequest(BaseModel):
    fecha_pago: datetime
    forma_pago: str = Field(default="03", pattern=r"^\d{2}$")
    facturas: list[ComplementInvoice] = Field(min_length=1)


class CancelGeneralRequest(BaseModel):
    motivo: str = Field(default="02", pattern=r"^(01|02|03|04)$")
    uuid_sustitucion: str = ""


def _scope_required(authorization: str, x_perfil_id: str) -> dict:
    scope = _scope(authorization, x_perfil_id)
    _require_supabase_scope(scope)
    return scope


def _profile_table_query(table: str, scope: dict, select: str = "*"):
    """Limita la operación al perfil empresarial verificado."""
    query = (
        get_supabase_admin()
        .table(table)
        .select(select)
        .eq("perfil_id", scope["perfil_id"])
    )
    if scope.get("tenant_id"):
        query = query.eq("tenant_id", scope["tenant_id"])
    return query


def _bank_scope_row(scope: dict) -> dict:
    """Campos comunes que existen en las tablas de conciliación bancaria.

    No reutilizar ``_scope_row``: esa función incorpora ``source`` y
    ``updated_at`` para tablas operativas, pero la importación y la bitácora
    bancaria no tienen esas columnas.
    """
    return {
        "user_id": scope["user_id"],
        "tenant_id": scope.get("tenant_id"),
        "perfil_id": scope.get("perfil_id"),
    }


def _bank_audit_scope_row(scope: dict) -> dict:
    """Campos que existen específicamente en la bitácora bancaria.

    La bitácora identifica a quien realizó la acción mediante
    ``actor_user_id``. A diferencia de importaciones y movimientos no tiene
    la columna ``user_id``; enviarla a PostgREST hace que toda la operación
    sea rechazada.
    """
    return {
        "tenant_id": scope.get("tenant_id"),
        "perfil_id": scope.get("perfil_id"),
    }


def _profile_invoice_query(scope: dict, select: str = "*"):
    return _profile_table_query(FACTURAS, scope, select)


def _profile_update(table: str, row_id: int, scope: dict, values: dict) -> bool:
    """Actualiza un registro que pertenece al perfil empresarial verificado."""
    existing = _profile_table_query(table, scope, "id").eq("id", row_id).limit(1).execute().data or []
    if not existing:
        return False
    query = (
        get_supabase_admin()
        .table(table)
        .update({**values, "updated_at": datetime.now(timezone.utc).isoformat()})
        .eq("perfil_id", scope["perfil_id"])
        .eq("id", row_id)
    )
    if scope.get("tenant_id"):
        query = query.eq("tenant_id", scope["tenant_id"])
    query.execute()
    return True


def _profile_delete(table: str, row_id: int, scope: dict) -> bool:
    """Elimina un registro perteneciente al perfil empresarial verificado."""
    existing = _profile_table_query(table, scope, "id").eq("id", row_id).limit(1).execute().data or []
    if not existing:
        return False
    query = get_supabase_admin().table(table).delete().eq("perfil_id", scope["perfil_id"]).eq("id", row_id)
    if scope.get("tenant_id"):
        query = query.eq("tenant_id", scope["tenant_id"])
    query.execute()
    return True


def _pac_recovery_description(value: object) -> str:
    """Normaliza la parte variable del periodo sin borrar la identidad del concepto."""
    text = " ".join(str(value or "").strip().upper().split())
    text = re.sub(r"\{(?:MES|AÑO|ANIO|PERIODO)\}", " ", text)
    text = re.sub(
        r"\b(?:ENERO|FEBRERO|MARZO|ABRIL|MAYO|JUNIO|JULIO|AGOSTO|SEPTIEMBRE|OCTUBRE|NOVIEMBRE|DICIEMBRE)\s+20\d{2}\b",
        " ",
        text,
    )
    return " ".join(text.replace("—", " ").strip(" -").split())


def _pac_recovery_signature(cfdi: dict) -> tuple:
    """Identifica un CFDI programado por receptor, importe y conceptos fiscales."""
    concepts = []
    for concept in cfdi.get("Conceptos") or []:
        predial = concept.get("CuentaPredial") or []
        if isinstance(predial, dict):
            predial = [predial]
        predial_numero = next((
            str(item.get("Numero") or "").strip()
            for item in predial
            if isinstance(item, dict) and item.get("Numero")
        ), "")
        concepts.append((
            str(concept.get("ClaveProdServ") or "").strip(),
            str(concept.get("NoIdentificacion") or "").strip().upper(),
            predial_numero,
            _pac_recovery_description(concept.get("Descripcion")),
        ))
    return (
        str(((cfdi.get("Receptor") or {}).get("Rfc") or "")).strip().upper(),
        Decimal(str(cfdi.get("Total") or 0)).quantize(Decimal("0.01")),
        tuple(concepts),
    )


def _recover_profile_pac_invoices(scope: dict) -> dict:
    """Recupera CFDI timbrados auditados que no alcanzaron a guardarse localmente."""
    sb = get_supabase_admin()
    config = (_profile_table_query(CONFIG, scope).eq("activo", True).order("updated_at", desc=True).limit(1).execute().data or [{}])[0]
    issuer_rfc = str(config.get("rfc") or "").strip().upper()
    if not issuer_rfc:
        raise HTTPException(409, "Configura el RFC emisor antes de sincronizar con el PAC.")
    schedules = _profile_table_query(PROGRAMACIONES, scope).order("created_at", desc=True).execute().data or []
    scheduled_signatures = {_pac_recovery_signature(item.get("payload_json") or {}) for item in schedules}
    clients = _profile_table_query(CLIENTES, scope, "rfc").execute().data or []
    client_rfcs = {str(item.get("rfc") or "").strip().upper() for item in clients}
    # Público en General es un receptor virtual y no vive en general_clientes.
    # Se recupera solo si sus conceptos pertenecen al catálogo de la empresa.
    client_rfcs.add("XAXX010101000")
    products = _profile_table_query(
        PRODUCTOS, scope, "clave_prod_serv,no_identificacion,descripcion"
    ).execute().data or []
    product_signatures = {
        (
            str(item.get("clave_prod_serv") or "").strip(),
            str(item.get("no_identificacion") or "").strip().upper(),
            _pac_recovery_description(item.get("descripcion")),
        )
        for item in products
    }

    def belongs_to_manual_catalog(cfdi: dict) -> bool:
        """Reconoce facturas manuales del módulo sin confundir otros timbrados del RFC."""
        receiver = str(((cfdi.get("Receptor") or {}).get("Rfc") or "")).strip().upper()
        concepts = cfdi.get("Conceptos") or []
        if receiver not in client_rfcs or not concepts:
            return False
        return all((
            str(concept.get("ClaveProdServ") or "").strip(),
            str(concept.get("NoIdentificacion") or "").strip().upper(),
            _pac_recovery_description(concept.get("Descripcion")),
        ) in product_signatures for concept in concepts)

    requests_rows = (
        sb.table("pac_requests")
        .select("id,request_payload,created_at")
        .eq("operation", "stamp_json")
        .order("created_at", desc=True)
        .limit(1000)
        .execute().data or []
    )
    matching_requests = {}
    for row in requests_rows:
        cfdi = row.get("request_payload") or {}
        emitter = str(((cfdi.get("Emisor") or {}).get("Rfc") or "")).strip().upper()
        signature = _pac_recovery_signature(cfdi)
        if emitter == issuer_rfc and (
            signature in scheduled_signatures or belongs_to_manual_catalog(cfdi)
        ):
            matching_requests[int(row["id"])] = row
    if not matching_requests:
        return {"recovered": 0, "existing": 0, "execution_updates": 0}

    responses = (
        sb.table("pac_responses")
        .select("request_id,uuid_sat,xml_timbrado,pdf_url,response_payload,created_at,status")
        .in_("request_id", list(matching_requests))
        .eq("status", "ok")
        .order("created_at", desc=False)
        .execute().data or []
    )
    current = _profile_invoice_query(scope, "id,uuid_sat,cfdi_json,created_at").execute().data or []
    known_uuids = {str(row.get("uuid_sat") or "").strip().upper() for row in current}
    recovered_rows = []
    already_existing = 0
    for response in responses:
        uuid_sat = str(response.get("uuid_sat") or "").strip().upper()
        xml_content = str(response.get("xml_timbrado") or "").strip()
        request_row = matching_requests.get(int(response.get("request_id") or 0)) or {}
        cfdi = request_row.get("request_payload") or {}
        if not uuid_sat or not xml_content or uuid_sat in known_uuids:
            already_existing += bool(uuid_sat in known_uuids)
            continue
        method = str(cfdi.get("MetodoPago") or "").upper()
        total = float(Decimal(str(cfdi.get("Total") or 0)))
        created_at = response.get("created_at") or request_row.get("created_at") or datetime.now(timezone.utc).isoformat()
        signature = _pac_recovery_signature(cfdi)
        matching_schedule = next((item for item in schedules if
                                  _pac_recovery_signature(item.get("payload_json") or {}) == signature), {})
        logo_slot = 2 if int(matching_schedule.get("logo_slot") or 1) == 2 else 1
        logo_name, _logo_data = selected_general_logo(config, logo_slot)
        row = _sb_insert(FACTURAS, _scope_row(scope, {
            "status": "timbrada",
            "idempotency_key": f"pac-recovery:{uuid_sat}",
            "tipo_comprobante": cfdi.get("TipoDeComprobante") or "I",
            "serie": cfdi.get("Serie") or "",
            "folio": cfdi.get("Folio") or "",
            "uuid_sat": uuid_sat,
            "xml_content": xml_content,
            "pdf_url": response.get("pdf_url") or "",
            "cfdi_json": cfdi,
            "pac_response": response.get("response_payload") or {},
            "logo_slot": logo_slot,
            "logo_nombre": logo_name,
            # El archivo vive una sola vez en la configuración. El PDF resuelve
            # este slot al descargarse y evita duplicar cientos de KB por CFDI.
            "logo_data_url": "",
            "pdf_header_color": config.get("pdf_header_color") or "#7A1E2C",
            "pdf_header_text_color": config.get("pdf_header_text_color") or "#FFFFFF",
            "pdf_title_color": config.get("pdf_title_color") or "#4E111C",
            "estado_pago": "pendiente",
            "fecha_pago": None,
            "fecha_vencimiento": str(created_at)[:10],
            "saldo_pendiente": total,
            "email_delivery": {
                "status": "no_enviado", "ok": False, "skipped": True,
                "recipient": "", "message_id": "",
                "error": "Factura recuperada del PAC; no existe evidencia de envío previo.",
            },
            "created_at": created_at,
        }))
        if row:
            known_uuids.add(uuid_sat)
            recovered_rows.append(row)

    all_invoices = current + recovered_rows
    executions = _profile_table_query(EJECUCIONES, scope).order("created_at", desc=True).execute().data or []
    execution_updates = 0
    for execution in executions:
        if execution.get("status") not in {"error", "rechazada", "pac_timbrada", "procesando"}:
            continue
        schedule = next((item for item in schedules if int(item.get("id") or 0) == int(execution.get("programacion_id") or 0)), None)
        if not schedule:
            continue
        target = schedule.get("payload_json") or {}
        target_signature = _pac_recovery_signature(target)
        candidates = [row for row in all_invoices if
                      _pac_recovery_signature(row.get("cfdi_json") or {}) == target_signature
                      and str(row.get("created_at") or "")[:7] == str(execution.get("periodo") or "")]
        if not candidates:
            continue
        invoice = sorted(candidates, key=lambda item: str(item.get("created_at") or ""))[0]
        completed_at = datetime.now(timezone.utc).isoformat()
        update = sb.table(EJECUCIONES).update({
            "status": "completada", "factura_id": invoice["id"], "error": "",
            "updated_at": completed_at,
        }).eq("id", execution["id"]).eq("perfil_id", scope["perfil_id"])
        if scope.get("tenant_id"):
            update = update.eq("tenant_id", scope["tenant_id"])
        update.execute()
        execution.update({"status": "completada", "factura_id": invoice["id"], "updated_at": completed_at})
        execution_updates += 1
    # Un timbrado recuperado también debe cerrar el calendario de la
    # programación. Esto repara fechas antiguas de "Próxima" sin volver a PAC.
    schedule_updates = 0
    completed_by_schedule = {}
    for execution in executions:
        if execution.get("status") == "completada":
            completed_by_schedule.setdefault(str(execution.get("programacion_id")), execution)
    for schedule in schedules:
        completed = completed_by_schedule.get(str(schedule.get("id")))
        if not completed:
            continue
        completed_at = datetime.fromisoformat(
            str(completed.get("updated_at") or completed.get("created_at") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
        )
        current_next = datetime.fromisoformat(str(schedule.get("proxima_ejecucion_at") or "1970-01-01T00:00:00+00:00").replace("Z", "+00:00"))
        if current_next > completed_at:
            continue
        next_at = next_execution_after_period(schedule, str(completed.get("periodo") or "")).isoformat()
        if _sb_update(PROGRAMACIONES, schedule["id"], scope, {
            "ultima_ejecucion_at": completed_at.isoformat(),
            "proxima_ejecucion_at": next_at,
        }):
            schedule["proxima_ejecucion_at"] = next_at
            schedule_updates += 1
    return {"recovered": len(recovered_rows), "existing": already_existing, "execution_updates": execution_updates, "schedule_updates": schedule_updates}


def _sync_profile_cancellation_states(scope: dict) -> dict:
    """Actualiza estados fiscales sin emitir ni cancelar CFDI."""
    rows = _profile_invoice_query(
        scope, "id,uuid_sat,xml_content,cfdi_json,cancelacion_status"
    ).execute().data or []
    checked = updated = errors = 0
    for row in rows:
        uuid_sat = str(row.get("uuid_sat") or "").strip()
        if not uuid_sat:
            continue
        cfdi = row.get("cfdi_json") or {}
        sello = str(cfdi.get("Sello") or "")
        if not sello and row.get("xml_content"):
            try:
                root = ET.fromstring(row["xml_content"])
                sello = root.attrib.get("Sello", "")
            except Exception:
                sello = ""
        result = consultar_estatus_cfdi(
            uuid_sat=uuid_sat,
            rfc_emisor=(cfdi.get("Emisor") or {}).get("Rfc") or "",
            rfc_receptor=(cfdi.get("Receptor") or {}).get("Rfc") or "",
            total=cfdi.get("Total") or 0,
            sello_cfdi=sello,
        )
        checked += 1
        if not result.get("ok"):
            errors += 1
            continue
        estado = str(result.get("estado") or "").lower()
        cancel_detail = str(result.get("estatus_cancelacion") or "").lower()
        if "cancelado" in estado:
            status = "cancelada"
        elif any(token in cancel_detail for token in ("proceso", "solicitud", "pendiente")):
            status = "en_proceso"
        else:
            status = ""
        canonical_status = "cancelada" if status == "cancelada" else ("cancelacion_en_proceso" if status == "en_proceso" else "timbrada")
        if status != str(row.get("cancelacion_status") or "") or canonical_status != str(row.get("status") or ""):
            _sb_update(FACTURAS, row["id"], scope, {
                "status": canonical_status,
                "cancelacion_status": status,
                "cancelacion_resultado": {"consulta_sat": result},
            })
            updated += 1
    return {"cancellation_checked": checked, "cancellation_updated": updated, "cancellation_errors": errors}


@router.get("/configuracion-fiscal")
async def get_fiscal_config(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    rows = _sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True)
    return {"ok": True, "configuracion": rows[0] if rows else None}


@router.put("/configuracion-fiscal")
async def put_fiscal_config(payload: FiscalConfig, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    existing = _sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True)
    values = payload.model_dump(mode="json", exclude_none=True)
    if "regimen_fiscal_secundario" in payload.model_fields_set:
        values["regimen_fiscal_secundario"] = payload.regimen_fiscal_secundario
    secondary = values.get("regimen_fiscal_secundario", (existing[0] if existing else {}).get("regimen_fiscal_secundario"))
    if secondary == payload.regimen_fiscal:
        raise HTTPException(422, "El segundo régimen debe ser distinto del principal.")
    if existing and {payload.regimen_fiscal, secondary} != {existing[0].get("regimen_fiscal"), existing[0].get("regimen_fiscal_secundario")}:
        schedules = _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True)
        if any(row.get("regimen_emisor") and row.get("status") != "cancelada"
               and row["regimen_emisor"] not in {payload.regimen_fiscal, secondary} for row in schedules):
            raise HTTPException(409, "Cambia primero el régimen de las programaciones que todavía lo usan.")
    for field in ("banco", "titular_cuenta", "clabe"):
        if field not in payload.model_fields_set:
            values.pop(field, None)
    values["email_envio"] = str(payload.email_envio or "")
    if existing and _sb_update(CONFIG, existing[0]["id"], scope, values):
        return {"ok": True, "configuracion": {**existing[0], **values}}
    row = _sb_insert(CONFIG, _scope_row(scope, values))
    if not row:
        raise HTTPException(500, "No se pudo guardar la configuración fiscal.")
    return {"ok": True, "configuracion": row}


@router.get("/clientes")
async def list_general_clients(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    return {"ok": True, "clientes": _sb_list(CLIENTES, _scope_required(authorization, x_perfil_id), active_only=True, order="nombre", desc=False)}


@router.post("/clientes")
async def create_general_client(payload: GeneralCliente, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    duplicate = next(
        (
            client for client in _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
            if str(client.get("rfc") or "").strip().upper() == payload.rfc.strip().upper()
        ),
        None,
    )
    if duplicate:
        raise HTTPException(
            409,
            detail={
                "message": "Este cliente ya está guardado.",
                "cliente_id": duplicate.get("id"),
            },
        )
    row = _sb_insert(CLIENTES, _scope_row(scope, {**payload.model_dump(mode="json", exclude_none=True), "email": str(payload.email or "")}))
    if not row:
        raise HTTPException(500, "No se pudo guardar el cliente.")
    return {"ok": True, "cliente": row}


@router.put("/clientes/{cliente_id}")
async def update_general_client(cliente_id: int, payload: GeneralCliente, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    values = {**payload.model_dump(mode="json", exclude_none=True), "email": str(payload.email or "")}
    if not _sb_update(CLIENTES, cliente_id, scope, values):
        raise HTTPException(404, "Cliente no encontrado.")
    for schedule in _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True):
        receptor_rfc = str(((schedule.get("payload_json") or {}).get("Receptor") or {}).get("Rfc") or "")
        same_client = int(schedule.get("cliente_id") or 0) == cliente_id
        if same_client or receptor_rfc.strip().upper() == payload.rfc.strip().upper():
            schedule_values = {"email_destino": str(payload.email or "")}
            if schedule.get("producto_id"):
                cfdi, email_destino = _schedule_cfdi_from_catalogs(
                    scope, cliente_id, int(schedule["producto_id"]), schedule.get("regimen_emisor")
                )
                schedule_values.update({
                    "cliente_id": cliente_id,
                    "payload_json": cfdi,
                    "email_destino": email_destino,
                })
            _sb_update(PROGRAMACIONES, schedule["id"], scope, schedule_values)
    return {"ok": True, "cliente_id": cliente_id}


@router.delete("/clientes/{cliente_id}")
async def delete_general_client(cliente_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    if not _sb_delete(CLIENTES, cliente_id, _scope_required(authorization, x_perfil_id)):
        raise HTTPException(404, "Cliente no encontrado.")
    return {"ok": True, "cliente_id": cliente_id}


@router.get("/productos")
async def list_general_products(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    return {"ok": True, "productos": _sb_list(PRODUCTOS, _scope_required(authorization, x_perfil_id), active_only=True, order="descripcion", desc=False)}


@router.post("/productos")
async def create_general_product(payload: GeneralProducto, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    row = _sb_insert(PRODUCTOS, _scope_row(scope, payload.model_dump(mode="json")))
    if not row:
        raise HTTPException(500, "No se pudo guardar el producto o servicio.")
    return {"ok": True, "producto": row}


@router.put("/productos/{producto_id}")
async def update_general_product(producto_id: int, payload: GeneralProducto, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    if not _profile_update(PRODUCTOS, producto_id, scope, payload.model_dump(mode="json")):
        raise HTTPException(404, "Producto o servicio no encontrado.")
    refreshed_schedules = 0
    schedules = (
        _profile_table_query(PROGRAMACIONES, scope)
        .eq("producto_id", producto_id)
        .execute()
        .data
        or []
    )
    for schedule in schedules:
        cliente_id = schedule.get("cliente_id")
        if not cliente_id:
            continue
        cfdi, email_destino = _schedule_cfdi_from_catalogs(
            scope, int(cliente_id), producto_id, schedule.get("regimen_emisor")
        )
        if _profile_update(PROGRAMACIONES, int(schedule["id"]), scope, {
            "payload_json": cfdi,
            "email_destino": email_destino,
        }):
            refreshed_schedules += 1
    return {
        "ok": True,
        "producto_id": producto_id,
        "programaciones_actualizadas": refreshed_schedules,
    }


@router.delete("/productos/{producto_id}")
async def delete_general_product(producto_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    linked = (
        _profile_table_query(PROGRAMACIONES, scope, "id,nombre,status")
        .eq("producto_id", producto_id)
        .limit(5)
        .execute()
        .data
        or []
    )
    if linked:
        names = ", ".join(str(item.get("nombre") or f"Programación {item['id']}") for item in linked)
        raise HTTPException(
            409,
            f"No puedes eliminar este producto porque está relacionado con: {names}. "
            "Cambia el producto de esas programaciones antes de eliminarlo.",
        )
    if not _profile_delete(PRODUCTOS, producto_id, scope):
        raise HTTPException(404, "Producto o servicio no encontrado.")
    return {"ok": True, "producto_id": producto_id}


@router.post("/validar")
async def validar_factura_general(payload: GeneralCfdiRequest):
    try:
        cfdi = build_general_cfdi(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "timbrado": False, "cfdi": cfdi, "provider": "sw_sapien"}


@router.post("/facturas/preparar")
async def preparar_factura_general(payload: GeneralCfdiRequest):
    """Primera operación de Fase 3: prepara factura manual sin timbrar."""
    try:
        cfdi = build_general_cfdi(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "status": "preparada", "timbrado": False, "cfdi": cfdi}


class StampRequest(BaseModel):
    factura: GeneralCfdiRequest
    idempotency_key: str = Field(min_length=8, max_length=120)
    logo_slot: int = Field(default=1, ge=1, le=2)


@router.post("/facturas/timbrar")
async def timbrar_factura_general(
    payload: StampRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Timbra una factura general mediante SW Sapien con idempotencia por empresa."""
    scope = _scope_required(authorization, x_perfil_id)
    existing = _sb_list(FACTURAS, scope, active_only=False, order="created_at", desc=True)
    previous = next((row for row in existing if row.get("idempotency_key") == payload.idempotency_key), None)
    if previous:
        if (previous.get("status") == "timbrada" and previous.get("xml_content")
                and not previous.get("email_delivery")):
            recipient = _client_email(scope, ((previous.get("cfdi_json") or {}).get("Receptor") or {}).get("Rfc") or "")
            previous["email_delivery"] = _deliver_general_invoice_email(
                previous, scope, recipient, automatic=True,
            )
        return {"ok": previous.get("status") == "timbrada", "reused": True, "factura": previous}

    try:
        config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
        select_issuer_regime(config, payload.factura.emisor.regimen_fiscal)
        cfdi = build_general_cfdi(payload.factura)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    sb = get_supabase_admin()
    stamp_slot = acquire_general_stamp_slot(
        sb, tenant_id=scope["tenant_id"], perfil_id=scope["perfil_id"]
    )
    if not stamp_slot.get("adquirido"):
        raise HTTPException(409, {
            "message": "Hay otra factura de esta empresa en turno. Intenta nuevamente después de la hora indicada.",
            "retry_at": stamp_slot.get("proximo_timbrado_at"),
        })

    cfdi = reserve_general_folio(
        sb,
        tenant_id=scope["tenant_id"],
        perfil_id=scope["perfil_id"],
        cfdi=cfdi,
    )
    config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
    logo_name, logo_data = selected_general_logo(config, payload.logo_slot)

    result = emitir_timbrar_json(cfdi)
    if not result.get("ok"):
        row = _sb_insert(FACTURAS, _scope_row(scope, {
            "status": "rechazada",
            "idempotency_key": payload.idempotency_key,
            "tipo_comprobante": payload.factura.tipo_comprobante,
            "serie": cfdi.get("Serie") or "",
            "folio": cfdi.get("Folio") or "",
            "cfdi_json": cfdi,
            "notas": str(payload.factura.notas or ""),
            "pac_response": result.get("pac_response") or {"error": result.get("error")},
            "logo_slot": payload.logo_slot, "logo_nombre": logo_name, "logo_data_url": logo_data,
            "pdf_header_color": config.get("pdf_header_color") or "#7A1E2C", "pdf_header_text_color": config.get("pdf_header_text_color") or "#FFFFFF", "pdf_title_color": config.get("pdf_title_color") or "#4E111C",
        }))
        release_general_stamp_slot(
            sb, tenant_id=scope["tenant_id"], perfil_id=scope["perfil_id"],
            lease_until=stamp_slot.get("proximo_timbrado_at"),
        )
        raise HTTPException(422, {"message": result.get("error") or "SW Sapien rechazó el CFDI.", "factura": row})

    data = result.get("data") or {}
    row = _sb_insert(FACTURAS, _scope_row(scope, {
        "status": "timbrada",
        "idempotency_key": payload.idempotency_key,
        "tipo_comprobante": payload.factura.tipo_comprobante,
        "serie": cfdi.get("Serie") or "",
        "folio": cfdi.get("Folio") or "",
        "uuid_sat": data.get("uuid") or "",
        "xml_content": data.get("cfdi") or "",
        "pdf_url": data.get("pdfUrl") or "",
        "cfdi_json": cfdi,
        "notas": invoice_pdf_notes(config, payload.factura.notas),
        "pac_response": result.get("raw") or {},
        "logo_slot": payload.logo_slot, "logo_nombre": logo_name, "logo_data_url": logo_data,
        "pdf_header_color": config.get("pdf_header_color") or "#7A1E2C", "pdf_header_text_color": config.get("pdf_header_text_color") or "#FFFFFF", "pdf_title_color": config.get("pdf_title_color") or "#4E111C",
        # PUE no es evidencia de cobro. La cobranza se confirma por separado.
        "estado_pago": "pendiente",
        "fecha_pago": None,
        "fecha_vencimiento": _client_due_date(scope, (cfdi.get("Receptor") or {}).get("Rfc") or ""),
        # Supabase serializa el cuerpo como JSON. Decimal no es serializable y,
        # si se envía aquí, el PAC ya timbró pero el registro local no llega a
        # insertarse. Conservamos dos decimales en la base numeric(18,2) y
        # enviamos un número JSON, igual que en el timbrado programado.
        "saldo_pendiente": float(Decimal(str(cfdi.get("Total") or 0))),
    }))
    if not row:
        # El PAC ya respondió con UUID/XML; jamás se vuelve a timbrar para
        # resolver un fallo local. Reconciliamos desde la auditoría del PAC y
        # devolvemos el mismo comprobante si el segundo guardado tuvo éxito.
        _recover_profile_pac_invoices(scope)
        uuid_sat = str(data.get("uuid") or "").strip()
        recovered = (
            _profile_invoice_query(scope, "*")
            .eq("uuid_sat", uuid_sat)
            .limit(1)
            .execute().data or []
        ) if uuid_sat else []
        if recovered:
            release_general_stamp_slot(
                sb, tenant_id=scope["tenant_id"], perfil_id=scope["perfil_id"],
                lease_until=stamp_slot.get("proximo_timbrado_at"),
            )
            return {"ok": True, "reused": True, "recovered": True, "factura": recovered[0]}
        raise HTTPException(500, {
            "message": "SW Sapien timbró el CFDI, pero no se pudo guardar el resultado. Sincroniza las facturas del PAC; no vuelvas a timbrar.",
            "uuid_sat": uuid_sat,
        })
    recipient = _client_email(scope, ((cfdi.get("Receptor") or {}).get("Rfc") or ""))
    row["email_delivery"] = _deliver_general_invoice_email(row, scope, recipient, automatic=True)
    release_general_stamp_slot(
        sb, tenant_id=scope["tenant_id"], perfil_id=scope["perfil_id"],
        lease_until=stamp_slot.get("proximo_timbrado_at"),
    )
    return {"ok": True, "reused": False, "factura": row}


def _filter_invoice_issue_month(query, period: str):
    year, month = map(int, period.split("-"))
    mexico = ZoneInfo("America/Mexico_City")
    start = datetime(year, month, 1, tzinfo=mexico).astimezone(timezone.utc).isoformat()
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=mexico).astimezone(timezone.utc).isoformat()
    issue_date = "cfdi_json->>Fecha"
    return query.or_(
        f"{issue_date}.like.{period}-*,"
        f"and({issue_date}.is.null,created_at.gte.{start},created_at.lt.{end}),"
        f'and({issue_date}.eq."",created_at.gte.{start},created_at.lt.{end})'
    )


@router.get("/facturas")
async def listar_facturas_generales(
    mes: Optional[str] = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    estado: str = Query(default="vigentes", pattern=r"^(vigentes|todas|canceladas|cancelacion_en_proceso)$"),
    buscar: str = Query(default="", max_length=120),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    scope = _scope_required(authorization, x_perfil_id)
    query = _profile_invoice_query(
        scope,
        "id,status,tipo_comprobante,serie,folio,uuid_sat,cfdi_json,created_at,updated_at,estado_pago,fecha_pago,fecha_vencimiento,saldo_pendiente,cancelacion_status,email_delivery,pago_verificado_banco,pago_verificado_at,pago_referencia_bancaria,pago_movimiento_id"
    )
    if mes:
        query = _filter_invoice_issue_month(query, mes)
    status_map = {"vigentes": "timbrada", "canceladas": "cancelada", "cancelacion_en_proceso": "cancelacion_en_proceso"}
    if estado in status_map:
        query = query.eq("status", status_map[estado])
    rows = (query.order("created_at", desc=True).limit(1000).execute().data or [])
    if not rows and not mes and not buscar:
        _recover_profile_pac_invoices(scope)
        query = _profile_invoice_query(
            scope,
            "id,status,tipo_comprobante,serie,folio,uuid_sat,cfdi_json,created_at,updated_at,estado_pago,fecha_pago,fecha_vencimiento,saldo_pendiente,cancelacion_status,email_delivery,pago_verificado_banco,pago_verificado_at,pago_referencia_bancaria,pago_movimiento_id"
        )
        if estado in status_map:
            query = query.eq("status", status_map[estado])
        rows = (query.order("created_at", desc=True).limit(1000).execute().data or [])
    needle = buscar.strip().casefold()
    if needle:
        rows = [row for row in rows if needle in " ".join((
            str(row.get("uuid_sat") or ""), str(row.get("serie") or ""), str(row.get("folio") or ""),
            str(((row.get("cfdi_json") or {}).get("Receptor") or {}).get("Nombre") or ""),
        )).casefold()]
    for row in rows:
        if row.get("status") == "timbrada" and not str(row.get("uuid_sat") or "").strip():
            _sb_update(FACTURAS, row["id"], scope, {"status": "rechazada"})
            row["status"] = "rechazada"
    # Recupera estados históricos o webhooks perdidos sin consultar masivamente
    # a Resend: solo facturas visibles que continúan pendientes de confirmación.
    pending_delivery = [row for row in rows if str((row.get("email_delivery") or {}).get("status") or "").lower() in {"procesando", "enviado"} and (row.get("email_delivery") or {}).get("message_id")][:25]
    for row in pending_delivery:
        current = row.get("email_delivery") or {}
        provider = retrieve_resend_email_status(current.get("message_id"))
        if not provider or provider.get("status") == current.get("status"):
            continue
        merged = {**current, **provider, "ok": provider.get("status") == "entregado", "error": ""}
        _profile_update(FACTURAS, row["id"], scope, {"email_delivery": merged})
        row["email_delivery"] = merged
    return {"ok": True, "facturas": rows}


def _bank_movement_suggestions(scope: dict, movements: list[dict]) -> list[dict]:
    invoices = (_profile_invoice_query(
        scope, "id,status,serie,folio,cfdi_json,created_at,estado_pago,pago_verificado_banco"
    ).eq("status", "timbrada").order("created_at", desc=True).limit(2000).execute().data or [])
    for movement in movements:
        amount = Decimal(str(movement.get("amount") or 0)).quantize(Decimal("0.01"))
        movement_day = date.fromisoformat(str(movement["movement_date"])[:10])
        candidates = []
        for invoice in invoices:
            total = Decimal(str((invoice.get("cfdi_json") or {}).get("Total") or 0)).quantize(Decimal("0.01"))
            difference = abs(total - amount)
            # Una diferencia de uno o dos centavos suele provenir del banco o
            # de redondeo fiscal. Importes más alejados no son una sugerencia
            # confiable y nunca deben aparecer como si coincidieran.
            if difference > Decimal("0.02"):
                continue
            issued = datetime.fromisoformat(str(invoice.get("created_at") or "").replace("Z", "+00:00")).date()
            days = (movement_day - issued).days
            if (issued.year, issued.month) != (movement_day.year, movement_day.month):
                continue
            confidence = Decimal("1.00") if difference == 0 else Decimal("0.98")
            if abs(days) <= 3:
                confidence += Decimal("0.03")
            elif abs(days) <= 15:
                confidence += Decimal("0.02")
            if invoice.get("estado_pago") == "pagada":
                confidence -= Decimal("0.50")
            candidates.append({
                "factura_id": invoice["id"], "serie": invoice.get("serie") or "", "folio": invoice.get("folio") or "",
                "receptor": ((invoice.get("cfdi_json") or {}).get("Receptor") or {}).get("Nombre") or "",
                "total": float(total), "difference": float(amount - total), "confidence": float(confidence),
                "issued_at": issued.isoformat(),
                "already_paid": invoice.get("estado_pago") == "pagada",
            })
        candidates = sorted(candidates, key=lambda item: (-item["confidence"], abs(item["difference"])))[:5]
        movement["suggestions"] = candidates
        # Solo hay sugerencia automática cuando el monto identifica una única
        # factura. Si varias suscripciones cuestan lo mismo, el usuario debe
        # elegir: evita marcar por accidente la primera de la lista.
        movement["requires_selection"] = len(candidates) > 1
    return movements


@router.post("/conciliacion-bancaria/importar")
async def importar_estado_cuenta(
    file: UploadFile = File(...),
    periodo: str = Form(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    scope = _scope_required(authorization, x_perfil_id)
    content = await file.read()
    if not content:
        raise HTTPException(400, "El archivo está vacío.")
    if len(content) > 12 * 1024 * 1024:
        raise HTTPException(413, "El estado de cuenta excede el límite de 12 MB.")
    digest = hashlib.sha256(content).hexdigest()
    sb = get_supabase_admin()
    existing = (_profile_table_query(BANK_IMPORTS, scope).eq("file_sha256", digest).limit(1).execute().data or [])
    if existing:
        rows = (_profile_table_query(BANK_MOVEMENTS, scope).eq("import_id", existing[0]["id"])
                .order("movement_date", desc=True).execute().data or [])
        return {"ok": True, "reused": True, "import": existing[0], "movements": _bank_movement_suggestions(scope, rows)}
    try:
        detected = extract_bank_statement(content, file.filename or "estado-cuenta.pdf", int(periodo[:4]))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        logger.exception("Conciliación bancaria: OCR no pudo analizar el PDF")
        raise HTTPException(500, "No se pudo leer el PDF del banco. Intenta subirlo otra vez o descarga el estado de cuenta como PDF desde el banco.") from exc
    import_row = {
        **_bank_scope_row(scope), "bank_name": detected["bank"], "account_number": detected["account"],
        "period": periodo, "filename": (file.filename or "estado-cuenta.pdf")[:255],
        "file_sha256": digest, "movement_count": len(detected["movements"]),
    }
    try:
        created = (sb.table(BANK_IMPORTS).insert(import_row).execute().data or [import_row])[0]
    except Exception as exc:
        logger.exception("Conciliación bancaria: no fue posible guardar la importación")
        raise HTTPException(500, "No se pudo guardar el análisis bancario. Actualiza la página y vuelve a intentarlo.") from exc
    stored = []
    for movement in detected["movements"]:
        payload = {**_bank_scope_row(scope), **movement, "import_id": created["id"], "status": "por_revisar"}
        try:
            result = sb.table(BANK_MOVEMENTS).insert(payload).execute().data or []
            if result:
                stored.append(result[0])
        except Exception:
            duplicate = (_profile_table_query(BANK_MOVEMENTS, scope).eq("fingerprint", movement["fingerprint"]).limit(1).execute().data or [])
            if duplicate:
                stored.append(duplicate[0])
    return {"ok": True, "reused": False, "import": created, "movements": _bank_movement_suggestions(scope, stored)}


@router.get("/conciliacion-bancaria")
async def listar_conciliacion_bancaria(
    mes: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    scope = _scope_required(authorization, x_perfil_id)
    year, month = map(int, mes.split("-"))
    start = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1)
    rows = (_profile_table_query(BANK_MOVEMENTS, scope).gte("movement_date", start.isoformat())
            .lt("movement_date", end.isoformat()).order("movement_date", desc=True).limit(2000).execute().data or [])
    return {"ok": True, "movements": _bank_movement_suggestions(scope, rows)}


@router.delete("/conciliacion-bancaria/importaciones")
async def eliminar_analisis_bancario(
    mes: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    """Elimina un análisis no confirmado para poder importar otro PDF.

    El PDF nunca se persiste; se eliminan los movimientos extraídos y la
    referencia de su importación. Por integridad, un pago ya verificado debe
    reabrirse antes de borrar el análisis que lo contiene.
    """
    scope = _scope_required(authorization, x_perfil_id)
    imports = (_profile_table_query(BANK_IMPORTS, scope).eq("period", mes).execute().data or [])
    if not imports:
        return {"ok": True, "deleted": 0}
    import_ids = [row["id"] for row in imports]
    reconciled = (_profile_table_query(BANK_MOVEMENTS, scope).in_("import_id", import_ids)
                  .eq("status", "conciliada").limit(1).execute().data or [])
    if reconciled:
        raise HTTPException(409, "No se puede borrar este análisis porque ya tiene pagos verificados. Reabre esos movimientos primero.")
    query = get_supabase_admin().table(BANK_IMPORTS).delete().eq("perfil_id", scope["perfil_id"]).eq("period", mes)
    if scope.get("tenant_id"):
        query = query.eq("tenant_id", scope["tenant_id"])
    query.execute()
    return {"ok": True, "deleted": len(imports)}


@router.get("/conciliacion-bancaria/export.xlsx")
async def exportar_conciliacion_bancaria_excel(
    mes: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    scope = _scope_required(authorization, x_perfil_id)
    year, month = map(int, mes.split("-"))
    start = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1)
    movements = (_profile_table_query(BANK_MOVEMENTS, scope).gte("movement_date", start.isoformat())
                 .lt("movement_date", end.isoformat()).order("movement_date").limit(5000).execute().data or [])
    if not movements:
        raise HTTPException(404, "No hay movimientos bancarios analizados para este mes.")
    invoice_ids = sorted({int(row["factura_id"]) for row in movements if row.get("factura_id")})
    invoices = {}
    if invoice_ids:
        invoice_rows = _profile_invoice_query(scope, "id,serie,folio,cfdi_json,estado_pago,pago_verificado_banco").in_("id", invoice_ids).execute().data or []
        invoices = {int(row["id"]): row for row in invoice_rows}
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Conciliación bancaria"
    headers = ["FECHA", "CONCEPTO BANCARIO", "ABONO", "FACTURA", "ESTADO"]
    sheet.append(headers)
    wine, thin = "7A1E2C", Side(style="thin", color="E5DFD7")
    labels = {"por_revisar": "Por revisar", "sugerida": "Coincidencia sugerida", "conciliada": "Pago verificado", "sin_factura": "Falta facturar", "ignorada": "Ignorada"}
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=wine)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for movement in movements:
        invoice = invoices.get(int(movement["factura_id"])) if movement.get("factura_id") else {}
        factura = ""
        if invoice:
            factura = " ".join(str(value) for value in (invoice.get("serie"), invoice.get("folio")) if value not in (None, ""))
        sheet.append([
            date.fromisoformat(str(movement["movement_date"])[:10]), movement.get("description") or movement.get("reference_note") or "",
            float(movement.get("amount") or 0), factura,
            labels.get(str(movement.get("status") or ""), movement.get("status") or ""),
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:E{sheet.max_row}"
    sheet.sheet_view.showGridLines = False
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.border = Border(bottom=thin)
            cell.alignment = Alignment(vertical="top")
        row[0].number_format = "dd/mm/yyyy"
        row[2].number_format = '$#,##0.00'
    for index, width in enumerate((14, 54, 16, 18, 22), 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    output = BytesIO(); workbook.save(output); output.seek(0)
    return StreamingResponse(output, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="conciliacion-bancaria-{mes}.xlsx"'})


@router.post("/conciliacion-bancaria/{movement_id}/revisar")
async def revisar_movimiento_bancario(
    movement_id: int, payload: BankMovementReview,
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    scope = _scope_required(authorization, x_perfil_id)
    rows = (_profile_table_query(BANK_MOVEMENTS, scope).eq("id", movement_id).limit(1).execute().data or [])
    if not rows:
        raise HTTPException(404, "El movimiento bancario no existe para esta empresa.")
    movement = rows[0]
    now = datetime.now(timezone.utc).isoformat()
    status = {"conciliar": "conciliada", "sin_factura": "sin_factura", "ignorar": "ignorada", "reabrir": "por_revisar"}[payload.action]
    factura_id = payload.factura_id if payload.action == "conciliar" else None
    invoice_to_reopen = None
    if payload.action == "reabrir" and movement.get("factura_id"):
        # Revertir la marca que hizo esta conciliación sin modificar una
        # factura que después haya sido vinculada a otro movimiento.
        linked = (_profile_invoice_query(scope, "id,pago_movimiento_id,pago_verificado_banco")
                  .eq("id", movement["factura_id"]).limit(1).execute().data or [])
        if linked and int(linked[0].get("pago_movimiento_id") or 0) == movement_id:
            invoice_to_reopen = int(movement["factura_id"])
    invoice_to_confirm = None
    if payload.action == "conciliar":
        if not factura_id:
            raise HTTPException(400, "Selecciona la factura que corresponde al abono.")
        invoice_rows = (_profile_invoice_query(scope, "id,cfdi_json,status").eq("id", factura_id).limit(1).execute().data or [])
        if not invoice_rows or invoice_rows[0].get("status") != "timbrada":
            raise HTTPException(404, "La factura seleccionada no está vigente para conciliación.")
        total = Decimal(str((invoice_rows[0].get("cfdi_json") or {}).get("Total") or 0)).quantize(Decimal("0.01"))
        amount = Decimal(str(movement.get("amount") or 0)).quantize(Decimal("0.01"))
        if abs(total - amount) > Decimal("0.02"):
            raise HTTPException(409, "El abono difiere más de $0.02 del total de la factura; revisa antes de conciliar.")
        payment_at = datetime.combine(date.fromisoformat(str(movement["movement_date"])[:10]), datetime.min.time(), tzinfo=ZoneInfo("America/Mexico_City")).astimezone(timezone.utc).isoformat()
        invoice_to_confirm = {
            "estado_pago": "pagada", "fecha_pago": payment_at, "saldo_pendiente": 0.0,
            "pago_verificado_banco": True, "pago_verificado_at": now,
            "pago_referencia_bancaria": movement.get("reference_note") or movement.get("description") or "",
            "pago_movimiento_id": movement_id,
        }
    # Registrar primero. Si la bitácora no acepta la acción, no tocamos ni la
    # factura ni el movimiento: se evita el estado parcial que confundía la UI.
    get_supabase_admin().table(BANK_AUDIT).insert({
        **_bank_audit_scope_row(scope), "movement_id": movement_id, "factura_id": factura_id,
        "actor_user_id": scope.get("user_id"), "action": payload.action,
        "details": {"previous_status": movement.get("status"), "new_status": status},
    }).execute()
    if invoice_to_reopen:
        _profile_update(FACTURAS, invoice_to_reopen, scope, {
            "estado_pago": "pendiente", "fecha_pago": None, "saldo_pendiente": None,
            "pago_verificado_banco": False, "pago_verificado_at": None,
            "pago_referencia_bancaria": "", "pago_movimiento_id": None,
        })
    if invoice_to_confirm:
        _profile_update(FACTURAS, factura_id, scope, invoice_to_confirm)
    _profile_update(BANK_MOVEMENTS, movement_id, scope, {
        "status": status, "factura_id": factura_id,
        "confirmed_by": scope.get("user_id") if status in {"conciliada", "sin_factura", "ignorada"} else None,
        "confirmed_at": now if status in {"conciliada", "sin_factura", "ignorada"} else None,
    })
    return {"ok": True, "status": status, "factura_id": factura_id}


@router.get("/facturas/export.xlsx")
async def exportar_facturas_generales_excel(
    mes: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    estado: str = Query(default="vigentes", pattern=r"^(vigentes|todas|canceladas|cancelacion_en_proceso)$"),
    buscar: str = Query(default="", max_length=120),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Genera el corte mensual de ingresos para revisión contable."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    scope = _scope_required(authorization, x_perfil_id)
    fields = "id,status,serie,folio,uuid_sat,cfdi_json,created_at,estado_pago,fecha_pago,fecha_vencimiento,saldo_pendiente"
    query = _filter_invoice_issue_month(_profile_invoice_query(scope, fields), mes)
    status_map = {"vigentes": "timbrada", "canceladas": "cancelada", "cancelacion_en_proceso": "cancelacion_en_proceso"}
    if estado in status_map:
        query = query.eq("status", status_map[estado])
    rows = query.order("created_at").limit(5000).execute().data or []
    needle = buscar.strip().casefold()
    if needle:
        rows = [row for row in rows if needle in " ".join((
            str(row.get("uuid_sat") or ""), str(row.get("serie") or ""), str(row.get("folio") or ""),
            str(((row.get("cfdi_json") or {}).get("Receptor") or {}).get("Nombre") or ""),
        )).casefold()]
    if not rows:
        raise HTTPException(404, "No hay facturas en el periodo y filtros seleccionados para generar el Excel.")

    wb = Workbook()
    detail = wb.active
    detail.title = "Facturas"
    wine = "7A1E2C"
    thin = Side(style="thin", color="E5DFD7")

    detail_headers = [
        "SERIE", "FOLIO", "RFC RECEPTOR", "RECEPTOR", "SUBTOTAL", "DESCUENTO", "IVA",
        "ISR RETENIDO", "IVA RETENIDO", "TOTAL", "ESTADO DE COBRO",
    ]
    detail.append(detail_headers)
    for cell in detail[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=wine)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in rows:
        cfdi = row.get("cfdi_json") if isinstance(row.get("cfdi_json"), dict) else {}
        receptor = cfdi.get("Receptor") if isinstance(cfdi.get("Receptor"), dict) else {}
        taxes = cfdi.get("Impuestos") if isinstance(cfdi.get("Impuestos"), dict) else {}
        retentions = taxes.get("Retenciones") if isinstance(taxes.get("Retenciones"), list) else []
        retained = {str(item.get("Impuesto") or ""): float(item.get("Importe") or 0) for item in retentions if isinstance(item, dict)}
        detail.append([
            row.get("serie") or cfdi.get("Serie") or "", row.get("folio") or cfdi.get("Folio") or "",
            receptor.get("Rfc") or "", receptor.get("Nombre") or "", float(cfdi.get("SubTotal") or 0),
            float(cfdi.get("Descuento") or 0), float(taxes.get("TotalImpuestosTrasladados") or 0),
            retained.get("001", 0.0), retained.get("002", 0.0), float(cfdi.get("Total") or 0),
            row.get("estado_pago") or "pendiente",
        ])
    detail.freeze_panes = "A2"
    detail.auto_filter.ref = f"A1:K{detail.max_row}"
    detail.sheet_view.showGridLines = False
    for row in detail.iter_rows(min_row=2):
        for cell in row:
            cell.border = Border(bottom=thin)
            cell.alignment = Alignment(vertical="top")
        for index in range(4, 10):
            row[index].number_format = '$#,##0.00'
    widths = (10, 12, 20, 36, 16, 16, 16, 16, 16, 16, 20)
    for index, width in enumerate(widths, 1): detail.column_dimensions[get_column_letter(index)].width = width

    output = BytesIO(); wb.save(output); output.seek(0)
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="corte-ingresos-{mes}.xlsx"'},
    )


@router.post("/facturas/sincronizar-pac")
async def sincronizar_facturas_pac(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    """Importa timbres y consulta cancelaciones sin emitir documentos nuevos."""
    scope = _scope_required(authorization, x_perfil_id)
    result = _recover_profile_pac_invoices(scope)
    cancellation = _sync_profile_cancellation_states(scope)
    return {"ok": True, **result, **cancellation}


@router.get("/facturas/ppd-pendientes")
async def listar_facturas_ppd_pendientes(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    """Lista toda la cartera PPD pendiente del perfil, sin limitarla al mes visible."""
    scope = _scope_required(authorization, x_perfil_id)
    fields = "id,status,serie,folio,uuid_sat,cfdi_json,created_at,estado_pago,fecha_vencimiento,saldo_pendiente"
    rows: list[dict] = []
    page_size = 1000
    start = 0
    while True:
        page = (
            _profile_invoice_query(scope, fields)
            .eq("status", "timbrada")
            .order("created_at")
            .range(start, start + page_size - 1)
            .execute().data or []
        )
        rows.extend(page)
        if len(page) < page_size:
            break
        start += page_size
    pending = []
    for row in rows:
        cfdi = row.get("cfdi_json") if isinstance(row.get("cfdi_json"), dict) else {}
        if str(cfdi.get("MetodoPago") or "").upper() != "PPD" or not str(row.get("uuid_sat") or "").strip():
            continue
        total = Decimal(str(cfdi.get("Total") or 0))
        balance = Decimal(str(row.get("saldo_pendiente") if row.get("saldo_pendiente") is not None else total))
        if balance > 0 and row.get("estado_pago") != "pagada":
            row["saldo_pendiente"] = float(balance)
            pending.append(row)
    return {"ok": True, "facturas": pending}


@router.patch("/facturas/{factura_id}/pago")
async def actualizar_pago_factura(
    factura_id: int,
    payload: PaymentStatusUpdate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Actualiza sólo el control administrativo de cobro; no cambia el CFDI ante el SAT."""
    scope = _scope_required(authorization, x_perfil_id)
    try:
        rows = (
            _profile_invoice_query(
                scope, "id,status,uuid_sat,cfdi_json,estado_pago,saldo_pendiente"
            )
            .eq("id", factura_id)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception:
        rows = []
    factura = rows[0] if rows else None
    if not factura:
        raise HTTPException(404, "Factura no encontrada.")
    if factura.get("status") != "timbrada" or not str(factura.get("uuid_sat") or "").strip():
        raise HTTPException(409, "El cobro solo puede cambiarse en una factura timbrada ante el SAT.")
    total = Decimal(str(((factura.get("cfdi_json") or {}).get("Total") or 0)))
    values = {
        "estado_pago": payload.estado_pago,
        "fecha_pago": (
            (payload.fecha_pago or datetime.now(timezone.utc)).isoformat()
            if payload.estado_pago == "pagada" else None
        ),
        # supabase-py serializa el cuerpo como JSON; Decimal no es serializable.
        # Enviar un número JSON evita que una factura encontrada falle al guardar.
        "saldo_pendiente": 0.0 if payload.estado_pago == "pagada" else float(total),
        # Un cambio manual nunca debe conservar una verificación bancaria anterior.
        "pago_verificado_banco": False,
        "pago_verificado_at": None,
        "pago_referencia_bancaria": "",
        "pago_movimiento_id": None,
    }
    try:
        update = (
            get_supabase_admin()
            .table(FACTURAS)
            .update({**values, "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("perfil_id", scope["perfil_id"])
            .eq("id", factura_id)
        )
        if scope.get("tenant_id"):
            update = update.eq("tenant_id", scope["tenant_id"])
        update.execute()
    except Exception as exc:
        raise HTTPException(500, "No se pudo actualizar el estado de cobro.") from exc
    return {"ok": True, "factura_id": factura_id, **values}


@router.patch("/facturas/{factura_id}/vencimiento")
async def actualizar_vencimiento(factura_id: int, payload: DueDateUpdate, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    if not _sb_update(FACTURAS, factura_id, scope, {"fecha_vencimiento": payload.fecha_vencimiento}):
        raise HTTPException(404, "Factura no encontrada.")
    return {"ok": True, "factura_id": factura_id, "fecha_vencimiento": payload.fecha_vencimiento}


@router.get("/facturas/{factura_id}/pdf")
async def descargar_pdf_factura_general(factura_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    invoices = _profile_invoice_query(scope).eq("id", factura_id).limit(1).execute().data or []
    factura = invoices[0] if invoices else None
    if not factura or not factura.get("xml_content"):
        raise HTTPException(404, "La factura o su XML timbrado no están disponibles.")
    logo_data, pdf_theme = _invoice_pdf_branding(factura, scope)
    pdf = generar_pdf_ingreso_desde_xml(factura["xml_content"], logo_data_url=logo_data, observaciones=str(factura.get("notas") or ""), pdf_theme=pdf_theme)
    filename = _document_filename(factura, "pdf")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{filename}"', "Cache-Control": "no-store"})


@router.get("/facturas/{factura_id}/xml")
async def descargar_xml_factura_general(factura_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    invoices = _profile_invoice_query(scope).eq("id", factura_id).limit(1).execute().data or []
    factura = invoices[0] if invoices else None
    if not factura or not factura.get("xml_content"):
        raise HTTPException(404, "El XML timbrado no está disponible.")
    filename = _document_filename(factura, "xml")
    return Response(str(factura["xml_content"]), media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "private, max-age=300"})


@router.post("/facturas/{factura_id}/enviar-correo")
async def enviar_factura_general_por_correo(
    factura_id: int,
    payload: InvoiceEmailRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Envía nuevamente el XML y la representación PDF; no vuelve a timbrar."""
    scope = _scope_required(authorization, x_perfil_id)
    invoices = _profile_invoice_query(scope).eq("id", factura_id).limit(1).execute().data or []
    factura = invoices[0] if invoices else None
    if not factura or factura.get("status") != "timbrada" or not factura.get("xml_content"):
        raise HTTPException(404, "La factura timbrada o sus archivos no están disponibles.")
    delivery = _deliver_general_invoice_email(factura, scope, str(payload.email))
    if not delivery.get("ok"):
        raise HTTPException(502, delivery.get("error") or "No se pudo enviar el correo.")
    return {
        "ok": True,
        "email": str(payload.email),
        "message_id": delivery.get("message_id") or "",
        "email_delivery": delivery,
    }


@router.post("/facturas/{factura_id}/cancelar")
async def cancelar_factura_general(factura_id: int, payload: CancelGeneralRequest, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    invoices = _profile_invoice_query(scope).eq("id", factura_id).limit(1).execute().data or []
    factura = invoices[0] if invoices else None
    if not factura:
        raise HTTPException(404, "Factura no encontrada.")
    if str(factura.get("cancelacion_status") or "").lower() in {"en_proceso", "cancelada"}:
        raise HTTPException(409, "Esta factura ya tiene una solicitud de cancelación registrada.")
    runtime = sw_runtime_config()
    if runtime.get("sw_env") != "production":
        raise HTTPException(400, "Cancelación fiscal bloqueada: SW no está en producción.")
    if not runtime.get("real_cancelacion_flag"):
        raise HTTPException(400, "Cancelación real bloqueada: falta SW_ALLOW_REAL_CANCELACION=true.")
    config = (_profile_table_query(CONFIG, scope).eq("activo", True).order("updated_at", desc=True).limit(1).execute().data or [{}])[0]
    cfdi = factura.get("cfdi_json") or {}
    invoice_issuer_rfc = str(((cfdi.get("Emisor") or {}).get("Rfc") or "")).strip().upper()
    configured_issuer_rfc = str(config.get("rfc") or "").strip().upper()
    issuer_rfc = invoice_issuer_rfc or configured_issuer_rfc
    if not issuer_rfc:
        raise HTTPException(400, "No se puede cancelar: la factura no tiene RFC emisor guardado.")
    update = get_supabase_admin().table(FACTURAS).update({
        "status": "cancelacion_en_proceso", "cancelacion_status": "en_proceso",
        "updated_at": datetime.now(timezone.utc).isoformat()
    }).eq("id", factura_id).eq("perfil_id", scope["perfil_id"])
    if scope.get("tenant_id"):
        update = update.eq("tenant_id", scope["tenant_id"])
    update.execute()
    try:
        result = cancel_cfdi_universal(sb=get_supabase_admin(), module="general_facturacion", invoice_table=FACTURAS, invoice_id=factura_id, uuid_sat=factura.get("uuid_sat") or "", rfc_emisor=issuer_rfc, motivo=payload.motivo, uuid_sustitucion=payload.uuid_sustitucion, user_id=scope["user_id"], perfil_id=scope.get("perfil_id"), tenant_id=scope.get("tenant_id"), requested_by=scope["user_id"])
    except HTTPException as exc:
        failed_update = get_supabase_admin().table(FACTURAS).update({
            "status": "cancelacion_error", "cancelacion_status": "error",
            "cancelacion_resultado": {"detail": exc.detail},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", factura_id).eq("perfil_id", scope["perfil_id"])
        if scope.get("tenant_id"):
            failed_update = failed_update.eq("tenant_id", scope["tenant_id"])
        failed_update.execute()
        raise
    raw_text = str(result.get("raw") or "").lower()
    pending = any(token in raw_text for token in ("pending", "pendiente", "proceso", "solicitud")) and not any(token in raw_text for token in ("cancelado", "cancelada"))
    values = {
        "status": "cancelacion_en_proceso" if pending else "cancelada",
        "cancelacion_status": "en_proceso" if pending else "cancelada",
        "cancelacion_resultado": result,
    }
    final_update = get_supabase_admin().table(FACTURAS).update({
        **values, "updated_at": datetime.now(timezone.utc).isoformat()
    }).eq("id", factura_id).eq("perfil_id", scope["perfil_id"])
    if scope.get("tenant_id"):
        final_update = final_update.eq("tenant_id", scope["tenant_id"])
    final_update.execute()
    return {"ok": True, **values}


@router.get("/complementos-pago")
async def listar_complementos_pago(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    rows = (_sb_query(COMPLEMENTOS, scope, "id,uuid_sat,status,fecha_pago,forma_pago,monto,metadata,created_at").order("created_at", desc=True).execute().data or [])
    return {"ok": True, "complementos": rows}


@router.post("/complementos-pago")
async def crear_complemento_pago(payload: PaymentComplementRequest, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    from routes.internal_users_mod.core import _build_gas_lp_pago20_multi_xml

    scope = _scope_required(authorization, x_perfil_id)
    requested = {item.factura_id: item.monto for item in payload.facturas}
    invoice_ids = sorted(requested)
    facturas = (_profile_invoice_query(scope, "*").in_("id", invoice_ids).execute().data or [])
    if len(facturas) != len(requested):
        raise HTTPException(404, "Una factura seleccionada no existe para esta empresa.")
    payment_links = (_sb_query(COMPLEMENTO_FACTURAS, scope, "factura_id").in_("factura_id", invoice_ids).execute().data or [])
    partialities: dict[int, int] = {}
    for link in payment_links:
        invoice_id = int(link.get("factura_id") or 0)
        partialities[invoice_id] = partialities.get(invoice_id, 0) + 1
    receptor_rfc = ""
    adapted = []
    for row in facturas:
        cfdi = row.get("cfdi_json") or {}
        if cfdi.get("MetodoPago") != "PPD" or row.get("status") != "timbrada":
            raise HTTPException(400, "Sólo se aceptan facturas PPD timbradas y vigentes.")
        rfc = str((cfdi.get("Receptor") or {}).get("Rfc") or "")
        if receptor_rfc and rfc != receptor_rfc:
            raise HTTPException(400, "Selecciona facturas del mismo cliente.")
        receptor_rfc = receptor_rfc or rfc
        total = Decimal(str(cfdi.get("Total") or 0))
        saldo = Decimal(str(row.get("saldo_pendiente") if row.get("saldo_pendiente") is not None else total))
        if requested[int(row["id"])] > saldo:
            raise HTTPException(400, "El pago no puede exceder el saldo pendiente.")
        adapted.append({**row, "total": total, "saldo_insoluto": saldo, "rfc_receptor": rfc, "numero_parcialidad": partialities.get(int(row["id"]), 0) + 1, "metadata": {"metodo_pago": "PPD", "saldo_insoluto": str(saldo)}})
    config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
    issuer = {"rfc": config.get("rfc") or "", "nombre": config.get("nombre_razon_social") or "", "regimen": config.get("regimen_fiscal") or "", "cp": config.get("codigo_postal") or ""}
    folio = str(int(datetime.now(timezone.utc).timestamp()))
    xml, totals = _build_gas_lp_pago20_multi_xml(facturas=adapted, issuer=issuer, fecha_pago=payload.fecha_pago.isoformat(), forma_pago=payload.forma_pago, pagos=requested, serie="P", folio=folio)
    result = timbrar_cfdi(xml)
    if result.get("error"):
        raise HTTPException(422, f"PAC rechazó el complemento: {result['error']}")
    xml_timbrado = result.get("xml_timbrado") or xml
    row = _sb_insert(COMPLEMENTOS, _scope_row(scope, {"uuid_sat": result.get("uuid") or "", "xml_content": xml_timbrado, "status": "timbrado", "fecha_pago": payload.fecha_pago.isoformat(), "forma_pago": payload.forma_pago, "monto": totals["monto"], "metadata": {"facturas": totals["facturas"], "serie": totals["serie"], "folio": totals["folio"]}}))
    if not row:
        raise HTTPException(500, "El complemento fue timbrado pero no se pudo guardar.")
    for doc in totals["facturas"]:
        _sb_insert(COMPLEMENTO_FACTURAS, _scope_row(scope, {"complemento_id": row["id"], "factura_id": doc["factura_id"], "uuid_relacionado": doc["uuid_relacionado"], "monto": doc["monto"], "saldo_anterior": doc["saldo_anterior"], "saldo_insoluto": doc["saldo_insoluto"]}))
        _sb_update(FACTURAS, doc["factura_id"], scope, {"saldo_pendiente": doc["saldo_insoluto"], "estado_pago": "pagada" if Decimal(str(doc["saldo_insoluto"])) <= 0 else "parcial", "fecha_pago": payload.fecha_pago.isoformat() if Decimal(str(doc["saldo_insoluto"])) <= 0 else None})
    return {"ok": True, "complemento": {k: v for k, v in row.items() if k != "xml_content"}}


@router.get("/complementos-pago/{complemento_id}/xml")
async def xml_complemento_pago(complemento_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    row = _sb_get(COMPLEMENTOS, complemento_id, _scope_required(authorization, x_perfil_id))
    if not row or not row.get("xml_content"):
        raise HTTPException(404, "Complemento no encontrado.")
    return Response(str(row["xml_content"]), media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="complemento_{row.get("uuid_sat") or complemento_id}.xml"', "Cache-Control": "private, max-age=300"})


@router.get("/complementos-pago/{complemento_id}/pdf")
async def pdf_complemento_pago(complemento_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    row = _sb_get(COMPLEMENTOS, complemento_id, _scope_required(authorization, x_perfil_id))
    if not row or not row.get("xml_content"):
        raise HTTPException(404, "Complemento no encontrado.")
    pdf = generar_pdf_cfdi_desde_xml(row["xml_content"], title="Complemento de pago", template="pago")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="complemento_{row.get("uuid_sat") or complemento_id}.pdf"', "Cache-Control": "private, max-age=300"})


class ScheduleRequest(BaseModel):
    regimen_emisor: Optional[str] = Field(default=None, pattern=r"^\d{3}$")
    nombre: str = Field(min_length=1, max_length=120)
    dia_mes: int = Field(ge=1, le=28)
    hora_local: str = Field(default="09:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(default="America/Mexico_City", min_length=3, max_length=64)
    factura: Optional[GeneralCfdiRequest] = None
    cliente_id: Optional[int] = Field(default=None, gt=0)
    producto_id: Optional[int] = Field(default=None, gt=0)
    email_destino: Optional[EmailStr] = None
    logo_slot: int = Field(default=1, ge=1, le=2)
    descripcion_concepto: Optional[str] = Field(default=None, max_length=1000)


def _schedule_cfdi_from_catalogs(scope: dict, cliente_id: int, producto_id: int, regimen_emisor: Optional[str] = None) -> tuple[dict, str]:
    """Construye la plantilla exclusivamente desde los catálogos de la empresa."""
    config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
    client = _sb_get(CLIENTES, cliente_id, scope)
    product = _sb_get(PRODUCTOS, producto_id, scope)
    if not client or not client.get("activo", True):
        raise HTTPException(422, "El cliente seleccionado ya no está disponible.")
    if not product or not product.get("activo", True):
        raise HTTPException(422, "El producto o servicio seleccionado ya no está disponible.")
    price = Decimal(str(product.get("valor_unitario") or "0"))
    if price <= 0:
        raise HTTPException(422, "El producto seleccionado necesita un precio mayor que cero en el catálogo.")
    payment_method = str(client.get("metodo_pago_default") or "PUE").upper()
    payment_form = "99" if payment_method == "PPD" else (client.get("forma_pago_default") or "99")
    try:
        regime = select_issuer_regime(config, regimen_emisor)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    request = GeneralCfdiRequest.model_validate({
        "emisor": {"rfc": config.get("rfc"), "nombre": config.get("nombre_razon_social"), "codigo_postal": config.get("codigo_postal"), "regimen_fiscal": regime},
        "receptor": {"rfc": client.get("rfc"), "nombre": client.get("nombre"), "codigo_postal": client.get("codigo_postal"), "regimen_fiscal": client.get("regimen_fiscal"), "uso_cfdi": client.get("uso_cfdi")},
        "conceptos": [{"clave_prod_serv": product.get("clave_prod_serv"), "cantidad": 1, "clave_unidad": product.get("clave_unidad"), "unidad": product.get("unidad") or None, "descripcion": f"{product.get('descripcion')} — {{mes}} {{año}}", "no_identificacion": product.get("no_identificacion") or None, "cuenta_predial": product.get("cuenta_predial") or None, "valor_unitario": price, "objeto_imp": product.get("objeto_imp") or "02", "iva_tasa": product.get("iva_tasa") or 0, "iva_incluido": bool(product.get("precio_incluye_iva"))}],
        "tipo_comprobante": "I", "moneda": "MXN", "forma_pago": payment_form, "metodo_pago": payment_method, "lugar_expedicion": config.get("lugar_expedicion") or config.get("codigo_postal"), "exportacion": "01", "serie": config.get("serie") or None,
        "retencion_isr_tasa": client.get("retencion_isr_tasa") if client.get("retencion_isr") else 0,
        "retencion_iva_tasa": client.get("retencion_iva_tasa") if client.get("retencion_iva") else 0,
    })
    return build_general_cfdi(request), str(client.get("email") or "").strip()


class ScheduleUpdate(BaseModel):
    regimen_emisor: Optional[str] = Field(default=None, pattern=r"^\d{3}$")
    nombre: str = Field(min_length=1, max_length=120)
    dia_mes: int = Field(ge=1, le=28)
    hora_local: str = Field(default="09:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(default="America/Mexico_City", min_length=3, max_length=64)
    cliente_id: Optional[int] = Field(default=None, gt=0)
    producto_id: Optional[int] = Field(default=None, gt=0)
    email_destino: Optional[EmailStr] = None
    logo_slot: int = Field(default=1, ge=1, le=2)
    descripcion_concepto: Optional[str] = Field(default=None, max_length=1000)
    cuenta_predial: Optional[str] = Field(default=None, pattern=r"^$|^\d{1,150}$")


def _validate_schedule_spacing(schedules: list[dict], *, day: int, local_time: str, exclude_id: int | None = None) -> None:
    """Evita que una empresa intente enviar dos CFDI al PAC casi al mismo tiempo."""
    hour, minute = (int(part) for part in local_time[:5].split(":"))
    requested = hour * 60 + minute
    for schedule in schedules:
        if exclude_id is not None and int(schedule.get("id") or 0) == exclude_id:
            continue
        if schedule.get("status") == "cancelada" or int(schedule.get("dia_mes") or 0) != day:
            continue
        existing_time = str(schedule.get("hora_local") or "")[:5]
        try:
            existing_hour, existing_minute = (int(part) for part in existing_time.split(":"))
        except (TypeError, ValueError):
            continue
        if abs(requested - (existing_hour * 60 + existing_minute)) < 5:
            suggested = (existing_hour * 60 + existing_minute + 5) % (24 * 60)
            raise HTTPException(
                409,
                f"Ese horario está demasiado cerca de otra programación ({existing_time}). "
                "Deja al menos 5 minutos entre facturas; por ejemplo, usa "
                f"{suggested // 60:02d}:{suggested % 60:02d}.",
            )


@router.get("/programaciones")
async def listar_programaciones(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    schedules = _profile_table_query(PROGRAMACIONES, scope).order("created_at", desc=True).execute().data or []
    clients = _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
    clients_by_rfc = {str(client.get("rfc") or "").strip().upper(): client for client in clients}
    executions = _profile_table_query(EJECUCIONES, scope).order("created_at", desc=True).execute().data or []
    latest_by_schedule = {}
    completed_by_schedule = {}
    for execution in executions:
        schedule_key = str(execution.get("programacion_id"))
        latest_by_schedule.setdefault(schedule_key, execution)
        if execution.get("status") == "completada":
            completed_by_schedule.setdefault(schedule_key, execution)
    for schedule in schedules:
        receptor_rfc = str(((schedule.get("payload_json") or {}).get("Receptor") or {}).get("Rfc") or "").strip().upper()
        client = clients_by_rfc.get(receptor_rfc) or {}
        client_email = str(client.get("email") or "").strip()
        if client_email:
            schedule["email_destino"] = client_email
        schedule["correo_cliente"] = client_email
        if schedule.get("cliente_id") and schedule.get("producto_id"):
            cfdi, current_email = _schedule_cfdi_from_catalogs(
                scope, int(schedule["cliente_id"]), int(schedule["producto_id"]), schedule.get("regimen_emisor")
            )
            schedule["payload_json"] = cfdi
            schedule["email_destino"] = current_email
            schedule["correo_cliente"] = current_email
        elif client:
            # Las programaciones heredadas sin referencias todavía muestran los
            # datos almacenados; se vinculan al guardarlas desde el editor.
            cfdi = copy.deepcopy(schedule.get("payload_json") or {})
            payment_method = str(client.get("metodo_pago_default") or "PUE").upper()
            cfdi["MetodoPago"] = payment_method
            cfdi["FormaPago"] = "99" if payment_method == "PPD" else str(client.get("forma_pago_default") or "99")
            schedule["payload_json"] = cfdi
        schedule_key = str(schedule.get("id"))
        current_period = datetime.now(timezone.utc).astimezone(
            ZoneInfo(str(schedule.get("timezone") or "America/Mexico_City"))
        ).strftime("%Y-%m")
        schedule["periodo_actual"] = current_period
        schedule["ejecucion_periodo_actual"] = next((execution for execution in executions
            if str(execution.get("programacion_id")) == schedule_key
            and str(execution.get("periodo") or "") == current_period), None)
        schedule["ultimo_timbrado"] = completed_by_schedule.get(schedule_key)
        schedule["ultima_ejecucion"] = latest_by_schedule.get(schedule_key)
        # Mantener calendario y estado mensual como una sola verdad. Una
        # ejecución completada anticipadamente cierra el mes aunque su día
        # programado todavía no haya llegado.
        completed = schedule["ejecucion_periodo_actual"]
        if completed and completed.get("status") == "completada":
            tz = ZoneInfo(str(schedule.get("timezone") or "America/Mexico_City"))
            next_value = str(schedule.get("proxima_ejecucion_at") or "")
            try:
                next_period = datetime.fromisoformat(next_value.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m")
            except (TypeError, ValueError):
                next_period = ""
            if not next_period or next_period <= current_period:
                repaired_next = next_execution_after_period(schedule, current_period).isoformat()
                if _sb_update(PROGRAMACIONES, int(schedule["id"]), scope, {
                    "ultima_ejecucion_at": completed.get("updated_at") or completed.get("created_at"),
                    "proxima_ejecucion_at": repaired_next,
                }):
                    schedule["proxima_ejecucion_at"] = repaired_next
    return {"ok": True, "programaciones": schedules}


@router.post("/programaciones")
async def crear_programacion(payload: ScheduleRequest, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    cliente_id, producto_id = payload.cliente_id, payload.producto_id
    if payload.factura is not None and (not cliente_id or not producto_id):
        receptor_rfc = payload.factura.receptor.rfc.strip().upper()
        concept = payload.factura.conceptos[0] if payload.factura.conceptos else None
        client = next((row for row in _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
                       if str(row.get("rfc") or "").strip().upper() == receptor_rfc), None)
        products = _sb_list(PRODUCTOS, scope, active_only=True, order="descripcion", desc=False)
        product = next((row for row in products if concept and (
            (concept.no_identificacion and str(row.get("no_identificacion") or "") == concept.no_identificacion)
            or (str(row.get("clave_prod_serv") or "") == concept.clave_prod_serv
                and str(row.get("descripcion") or "").strip() == concept.descripcion.split(" — ", 1)[0].strip())
        )), None)
        cliente_id = cliente_id or ((client or {}).get("id"))
        producto_id = producto_id or ((product or {}).get("id"))
    _validate_schedule_spacing(
        _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True),
        day=payload.dia_mes,
        local_time=payload.hora_local,
    )
    if cliente_id and producto_id:
        cfdi, email_destino = _schedule_cfdi_from_catalogs(scope, cliente_id, producto_id, payload.regimen_emisor)
    elif payload.factura is not None:
        # Compatibilidad temporal con clientes anteriores al catálogo vinculado.
        cfdi = build_general_cfdi(payload.factura)
        if payload.descripcion_concepto and cfdi.get("Conceptos"):
            cfdi["Conceptos"][0]["Descripcion"] = payload.descripcion_concepto.strip()
        email_destino = str(payload.email_destino or "")
    else:
        raise HTTPException(422, "Selecciona un cliente y un producto del catálogo.")
    if not email_destino:
        receptor_rfc = str((cfdi.get("Receptor") or {}).get("Rfc") or "").strip().upper()
        client = next((row for row in _sb_list(CLIENTES, scope, active_only=True, order="nombre", desc=False)
                       if str(row.get("rfc") or "").strip().upper() == receptor_rfc), None)
        email_destino = str((client or {}).get("email") or "")
    schedule_values = {
        "nombre": payload.nombre,
        "dia_mes": payload.dia_mes,
        "hora_local": payload.hora_local,
        "timezone": payload.timezone,
        "payload_json": cfdi,
        "regimen_emisor": cfdi["Emisor"]["RegimenFiscal"],
        "email_destino": email_destino,
        "status": "activa",
        "logo_slot": payload.logo_slot,
        "cliente_id": cliente_id,
        "producto_id": producto_id,
    }
    schedule_values["proxima_ejecucion_at"] = next_execution(
        schedule_values, after=datetime.now(timezone.utc)
    ).isoformat()
    row = _sb_insert(PROGRAMACIONES, _scope_row(scope, schedule_values))
    if not row:
        raise HTTPException(500, "No se pudo guardar la programación.")
    return {"ok": True, "programacion": row}


@router.put("/programaciones/{programacion_id}")
async def editar_programacion(programacion_id: int, payload: ScheduleUpdate, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    scope = _scope_required(authorization, x_perfil_id)
    schedules = _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True)
    schedule = next((row for row in schedules if int(row.get("id") or 0) == programacion_id), None)
    if not schedule:
        raise HTTPException(404, "Programación no encontrada.")
    _validate_schedule_spacing(
        schedules,
        day=payload.dia_mes,
        local_time=payload.hora_local,
        exclude_id=programacion_id,
    )
    values = {"nombre": payload.nombre, "dia_mes": payload.dia_mes, "hora_local": payload.hora_local, "timezone": payload.timezone, "email_destino": str(payload.email_destino or ""), "logo_slot": payload.logo_slot}
    if payload.cliente_id is not None or payload.producto_id is not None or payload.regimen_emisor is not None:
        cliente_id = payload.cliente_id or schedule.get("cliente_id")
        producto_id = payload.producto_id or schedule.get("producto_id")
        if not cliente_id or not producto_id:
            raise HTTPException(422, "Selecciona un cliente y un producto del catálogo.")
        cfdi, email_destino = _schedule_cfdi_from_catalogs(
            scope, int(cliente_id), int(producto_id), payload.regimen_emisor or schedule.get("regimen_emisor")
        )
        values.update({
            "cliente_id": int(cliente_id),
            "producto_id": int(producto_id),
            "payload_json": cfdi,
            "regimen_emisor": cfdi["Emisor"]["RegimenFiscal"],
            "email_destino": email_destino,
        })
    if payload.descripcion_concepto is not None:
        cfdi = copy.deepcopy(values.get("payload_json") or schedule.get("payload_json") or {})
        if cfdi.get("Conceptos"):
            cfdi["Conceptos"][0]["Descripcion"] = payload.descripcion_concepto.strip()
            if payload.cuenta_predial:
                cfdi["Conceptos"][0]["CuentaPredial"] = [{"Numero": payload.cuenta_predial}]
            elif payload.cuenta_predial == "":
                cfdi["Conceptos"][0].pop("CuentaPredial", None)
            values["payload_json"] = cfdi
    elif payload.cuenta_predial is not None:
        cfdi = copy.deepcopy(values.get("payload_json") or schedule.get("payload_json") or {})
        if cfdi.get("Conceptos"):
            if payload.cuenta_predial:
                cfdi["Conceptos"][0]["CuentaPredial"] = [{"Numero": payload.cuenta_predial}]
            else:
                cfdi["Conceptos"][0].pop("CuentaPredial", None)
            values["payload_json"] = cfdi
    values["proxima_ejecucion_at"] = next_execution(values, after=datetime.now(timezone.utc)).isoformat()
    if not _sb_update(PROGRAMACIONES, programacion_id, scope, values):
        raise HTTPException(404, "Programación no encontrada.")
    return {"ok": True, "programacion": {**schedule, **values}}


@router.patch("/programaciones/{programacion_id}/estado")
async def cambiar_estado_programacion(programacion_id: int, status: str, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    if status not in {"activa", "pausada", "cancelada"}:
        raise HTTPException(422, "Estado de programación inválido.")
    scope = _scope_required(authorization, x_perfil_id)
    values = {"status": status}
    if status == "activa":
        schedules = _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True)
        schedule = next((row for row in schedules if int(row.get("id") or 0) == programacion_id), None)
        if not schedule:
            raise HTTPException(404, "Programación no encontrada.")
        values = activation_schedule_values(schedule, now=datetime.now(timezone.utc))
    if not _sb_update(PROGRAMACIONES, programacion_id, scope, values):
        raise HTTPException(404, "Programación no encontrada.")
    return {"ok": True, "programacion_id": programacion_id, **values}


@router.get("/programaciones/{programacion_id}/vista-previa.pdf")
async def vista_previa_programacion_pdf(
    programacion_id: int,
    periodo: Optional[str] = None,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Genera el PDF programado sin reservar folio, persistir factura ni llamar al PAC."""
    scope = _scope_required(authorization, x_perfil_id)
    schedules = _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True)
    schedule = next((row for row in schedules if int(row.get("id") or 0) == programacion_id), None)
    if not schedule:
        raise HTTPException(404, "Programación no encontrada.")
    tz = ZoneInfo(str(schedule.get("timezone") or "America/Mexico_City"))
    if periodo is None:
        next_at = schedule.get("proxima_ejecucion_at")
        target = datetime.fromisoformat(str(next_at).replace("Z", "+00:00")).astimezone(tz) if next_at else datetime.now(tz)
        periodo = target.strftime("%Y-%m")
    if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", periodo or ""):
        raise HTTPException(422, "El periodo debe tener formato AAAA-MM.")
    year, month = (int(part) for part in periodo.split("-"))
    hour, minute = (int(part) for part in str(schedule.get("hora_local") or "09:00")[:5].split(":"))
    target = datetime(year, month, min(int(schedule.get("dia_mes") or 1), 28), hour, minute, tzinfo=tz)
    if schedule.get("cliente_id") and schedule.get("producto_id"):
        current_cfdi, _email = _schedule_cfdi_from_catalogs(
            scope, int(schedule["cliente_id"]), int(schedule["producto_id"]), schedule.get("regimen_emisor")
        )
        preview_schedule = {**schedule, "payload_json": current_cfdi}
    else:
        preview_schedule = schedule
    cfdi = cfdi_for_execution(preview_schedule, now=target.astimezone(timezone.utc))
    xml_preview = general_cfdi_preview_xml(cfdi)
    config = (_sb_list(CONFIG, scope, active_only=True, order="updated_at", desc=True) or [{}])[0]
    _logo_name, logo_data = selected_general_logo(config, int(schedule.get("logo_slot") or 1))
    pdf_theme = {key: config.get(key) for key in ("pdf_header_color", "pdf_header_text_color", "pdf_title_color")}
    pdf = generar_pdf_ingreso_desde_xml(
        xml_preview,
        logo_data_url=logo_data,
        observaciones=str(cfdi.get("Notas") or ""),
        pdf_theme=pdf_theme,
        preview=True,
    )
    safe_name = re.sub(r"[^A-Za-z0-9]+", "_", str(schedule.get("nombre") or "factura")).strip("_")
    filename = f"vista_previa_{safe_name}_{periodo}.pdf"
    return Response(
        pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"', "Cache-Control": "no-store"},
    )


@router.post("/programaciones/{programacion_id}/ejecutar")
async def ejecutar_programacion(
    programacion_id: int,
    periodo: str,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Ejecuta una programación para un periodo explícito; el cron/worker la invocará igual."""
    if not __import__("re").fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", periodo or ""):
        raise HTTPException(422, "El periodo debe tener formato AAAA-MM.")
    scope = _scope_required(authorization, x_perfil_id)
    schedules = _sb_list(PROGRAMACIONES, scope, active_only=False, order="created_at", desc=True)
    schedule = next((row for row in schedules if int(row.get("id") or 0) == programacion_id), None)
    if not schedule:
        raise HTTPException(404, "Programación no encontrada.")
    if schedule.get("status") == "cancelada":
        raise HTTPException(409, "La programación está cancelada.")
    execution_now = datetime.now(timezone.utc)
    actual_period = execution_now.astimezone(__import__("zoneinfo").ZoneInfo(schedule.get("timezone") or "America/Mexico_City")).strftime("%Y-%m")
    if periodo != actual_period:
        raise HTTPException(422, "La ejecución manual solo permite el periodo actual.")
    result = execute_schedule(schedule, now=execution_now, allow_retry_omitted=True)
    if not result.get("ok"):
        raise HTTPException(422, {"message": result.get("error") or "La programación no pudo completarse.", "ejecucion": result.get("ejecucion")})
    return result
