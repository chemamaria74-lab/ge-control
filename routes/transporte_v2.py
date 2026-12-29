"""Transporte v2 API.

Isla de UI/API: expone /api/tr-v2/*, no llama PAC y no usa /api/tr/* legacy.
La fase hibrida lee catálogos reales desde tablas tr_* sin escribir en ellas.
"""

from __future__ import annotations

import logging
import os
import io
import json
import re
import secrets
import hashlib
import zlib
import base64
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from routes.auth import require_profile_access, verify_token
from services.transport_lpg_composition import KEY as LPG_COMPOSITION_KEY, save_composition, composition_for_month
from supabase_config import get_supabase_admin, get_supabase_for_user
from models.transport_schemas import GenerarCovolCatalogoRequest, ProductoTransporte, ViajeCreate
from services.carta_porte_validation import validar_xml_carta_porte_transporte
from services.carta_porte_pdf import extraer_info_pdf, generar_pdf_carta_porte_desde_xml, resumen_carta_porte_desde_xml
from services.carta_porte_permisos import TIPOS_PERMISO_SAT
from services.cfdi_cancellation import cancel_cfdi_universal
from services.fiscal_audit import version_xml
from services.sw_sapien import emitir_timbrar_json, sw_runtime_config, timbrar_cfdi
from services.transport_builder import build_cfdi_transporte, build_cfdi_transporte_xml
from services.transport_transformer import RFC_PROVEEDOR_DEFAULT, build_transport_covol, save_transport_covol, transport_covol_permit_identity, transport_covol_equipment_summary, transport_covol_product_key, transport_covol_subproduct_key, transport_product_family, transport_products_match_permit
from services.observability import set_scope
from services.security import client_ip, enforce_rate_limit

logger = logging.getLogger(__name__)
router = APIRouter()

MODULO = "transporte"
DOCUMENT_BUCKET = "transporte-v2-documents"

TBL_VIAJES = "tr_viajes"
TBL_DOCUMENTOS = "tr_viaje_documentos"
TBL_CLIENTES = "tr_clientes"
TBL_OPERADORES = "tr_choferes"
TBL_VEHICULOS = "tr_vehiculos"
TBL_PRODUCTOS = "tr_productos_operacion"
TBL_RUTAS = "tr_rutas"
TBL_ORIGENES = "tr_origenes"
TBL_DESTINOS = "tr_destinos"
TBL_REMOLQUES = "tr_remolques"
TBL_PROVEEDORES = "tr_proveedores_operacion"
TBL_TARIFAS = "tr_tarifas"
TBL_TARIFAS_OPERADOR = "tr_tarifas_operador"
TBL_FACT_SERV = "tr_facturas_servicio"
TBL_FACT_SERV_CARTAS = "tr_facturas_servicio_cartas"
TBL_SETTINGS = "tr_settings"
TBL_OPERADOR_ACCESOS = "tr_operador_accesos"
TBL_AUDITORIA = "transporte_v2_auditoria"
TBL_CFDI = "tr_cfdi"
TBL_COVOL = "tr_covol_reports"
TBL_COVOL_CIERRES = "tr_covol_month_closures"
TBL_COVOL_EXTERNOS = "tr_covol_external_movements"
TBL_TRIMESTRALES = "tr_reportes_trimestrales"
TBL_COMPANY_REQUESTS = "tr_company_activation_requests"
TRV2_LIST_LIMIT_DEFAULT = 100
TRV2_LIST_LIMIT_MAX = 1000
TRV2_CFDI_LIST_SELECT = ",".join([
    "id",
    "user_id",
    "perfil_id",
    "viaje_id",
    "tipo_cfdi",
    "uuid_sat",
    "id_ccp",
    "pdf_url",
    "status",
    "fecha_timbrado",
    "rfc_receptor",
    "volumen_total",
    "importe_total",
    "cancelacion_status",
    "cancelacion_resultado",
    "created_at",
])
VEHICLE_DB_FIELDS = {
    "alias",
    "numero_economico",
    "placas",
    "modelo",
    "anio",
    "config_vehicular",
    "aseguradora",
    "poliza_seguro",
    "permiso_sct",
    "num_permiso_sct",
    "id_cre",
    "capacidad_litros",
    "num_ejes",
    "activo",
    "aseguradora_medio_ambiente",
    "poliza_medio_ambiente",
    "vin",
    "vin_niv",
    "numero_motor",
    "motor",
    "peso_bruto_vehicular",
    "metadata",
}


def _commercial_entitlements_enabled() -> bool:
    return str(os.getenv("COMMERCIAL_ENTITLEMENTS_ENFORCE", "")).strip().lower() in {"1", "true", "yes", "on"}


def _commercial_subscription_for_profile(perfil_id: int) -> dict:
    admin = get_supabase_admin()
    taxes = admin.table("commercial_tax_entities").select("id").eq("perfil_id", perfil_id).limit(1).execute().data or []
    if not taxes:
        raise HTTPException(409, "El RFC no tiene suscripción comercial conciliada.")
    rows = (
        admin.table("commercial_subscriptions").select("id,tax_entity_id,status")
        .eq("tax_entity_id", taxes[0]["id"]).in_("status", ["trialing", "active"])
        .limit(1).execute().data or []
    )
    if not rows:
        raise HTTPException(409, "El RFC no tiene una suscripción activa.")
    return rows[0]


def _commercial_plan_summary_for_profile(perfil_id: int) -> dict[str, Any] | None:
    """Read the effective commercial contract owned by Super Admin."""
    admin = get_supabase_admin()
    taxes = admin.table("commercial_tax_entities").select("id").eq("perfil_id", perfil_id).limit(1).execute().data or []
    if not taxes:
        return None
    rows = (
        admin.table("commercial_subscriptions")
        .select("id,plan_version_id,status,billing_period,starts_on,renews_on,legacy,grandfathered")
        .eq("tax_entity_id", taxes[0]["id"])
        .in_("status", ["pending_activation", "trialing", "active", "suspended"])
        .order("created_at", desc=True).limit(1).execute().data or []
    )
    if not rows:
        return None
    subscription = rows[0]
    versions = (
        admin.table("commercial_plan_versions")
        .select("id,plan_id,version_number,vehicle_limit,monthly_fiscal_trip_limit,administrator_limit,limits_snapshot")
        .eq("id", subscription["plan_version_id"]).limit(1).execute().data or []
    )
    if not versions:
        return None
    version = versions[0]
    plans = admin.table("commercial_plans").select("id,code,name").eq("id", version["plan_id"]).limit(1).execute().data or []
    if not plans:
        return None
    terms = (
        admin.table("subscription_term_versions")
        .select("vehicle_limit,monthly_fiscal_trip_limit,administrator_limit,effective_from,effective_until,status")
        .eq("subscription_id", subscription["id"]).in_("status", ["accepted", "active"])
        .order("version_number", desc=True).limit(1).execute().data or []
    )
    return {"subscription": subscription, "plan": plans[0], "version": version, "terms": terms[0] if terms else version}


def _require_commercial_fiscal_capacity(perfil_id: int) -> dict | None:
    if not _commercial_entitlements_enabled():
        return None
    subscription = _commercial_subscription_for_profile(perfil_id)
    capacity = get_supabase_admin().rpc("commercial_fiscal_trip_capacity", {
        "p_subscription_id": subscription["id"], "p_at": _now_iso(),
    }).execute().data or {}
    if not capacity.get("can_stamp"):
        raise HTTPException(409, {
            "message": "Límite mensual de viajes fiscales alcanzado.",
            "capacity": capacity,
        })
    return {**subscription, "capacity": capacity}

OPERATOR_DB_FIELDS = {
    "nombre",
    "rfc",
    "licencia",
    "tipo_licencia",
    "telefono",
    "curp",
    "activo",
    "vehiculo_frecuente_id",
    "comision_default",
    "foto_url",
    "licencia_pdf_url",
    "metadata",
}

PRODUCT_DB_FIELDS = {
    "nombre",
    "clave_producto",
    "clave_subproducto",
    "clave_prodserv_cfdi",
    "unidad",
    "densidad_kg_l",
    "material_peligroso",
    "cve_material_peligroso",
    "embalaje",
    "permiso_requerido",
    "activo",
    "metadata",
}

CATALOG_CONFIG: dict[str, dict[str, Any]] = {
    "clientes": {
        "table": TBL_CLIENTES,
        "required": ["nombre", "rfc", "cp"],
        "allowed": ["nombre", "rfc", "cp", "regimen_fiscal", "uso_cfdi", "email", "email_facturacion", "metodo_pago_default", "forma_pago_default", "activo", "metadata"],
        "defaults": {"activo": True, "metodo_pago_default": "PUE", "forma_pago_default": "03"},
    },
    "operadores": {
        "table": TBL_OPERADORES,
        "required": ["nombre"],
        "allowed": [
            "nombre", "rfc_figura", "rfc", "licencia", "tipo_licencia", "vencimiento_licencia",
            "telefono", "cp", "domicilio", "estado_sat", "municipio_sat", "localidad_sat",
            "vehiculo_frecuente_id", "vehiculo_asignado_id", "activo", "metadata",
        ],
        "defaults": {"activo": True},
    },
    "vehiculos": {
        "table": TBL_VEHICULOS,
        "required": ["alias", "placas", "config_vehicular", "permiso_sct", "num_permiso_sct", "aseguradora", "poliza_seguro"],
        "allowed": [
            "alias", "numero_economico", "unidad", "placas", "config_vehicular", "configuracion_vehicular", "modelo", "anio",
            "vin", "vin_niv", "niv", "numero_motor", "motor",
            "permiso_sct", "num_permiso_sct", "id_cre", "aseguradora_rc", "poliza_rc",
            "aseguradora", "poliza_seguro",
            "aseguradora_medio_ambiente", "poliza_medio_ambiente", "peso_bruto_vehicular",
            "remolque_id", "remolque2_id", "activo",
            "remolque_subtipo", "remolque_placas", "remolque_numero_economico",
            "remolque_aseguradora", "remolque_poliza", "remolque_peso_bruto",
            "remolque2_subtipo", "remolque2_placas", "remolque2_numero_economico", "metadata",
        ],
        "defaults": {"activo": True},
    },
    "productos": {
        "table": TBL_PRODUCTOS,
        "required": ["nombre", "clave_producto", "unidad"],
        "allowed": [
            "descripcion", "nombre", "clave_producto", "clave_subproducto", "unidad",
            "material_peligroso", "clave_material_peligroso", "embalaje", "factor_kg_l",
            "tipo_producto", "activo",
        ],
        "defaults": {"activo": True, "unidad": "LTR", "material_peligroso": False},
    },
    "origenes": {
        "table": TBL_ORIGENES,
        "required": ["nombre", "cp", "permiso_cre"],
        "allowed": [
            "nombre", "rfc", "cp", "direccion", "tipo", "tipo_carta_porte",
            "proveedor_id", "proveedor_nombre", "cliente_id", "cliente_nombre",
            "permiso_cre", "clave_instalacion", "id_ubicacion_carta_porte",
            "clasificacion_trimestral_glp", "nombre_instalacion_cne",
            "estado_sat", "municipio_sat", "localidad_sat", "referencia", "activo", "metadata",
        ],
        "defaults": {"activo": True, "tipo": "terminal"},
    },
    "destinos": {
        "table": TBL_DESTINOS,
        "required": ["nombre", "cp", "permiso_cre"],
        "allowed": [
            "nombre", "rfc", "cp", "direccion", "tipo", "tipo_carta_porte", "cliente_id",
            "cliente_nombre", "proveedor_id", "proveedor_nombre",
            "permiso_cre", "clave_instalacion", "id_ubicacion_carta_porte",
            "estado_sat", "municipio_sat", "localidad_sat", "referencia", "activo", "metadata",
        ],
        "defaults": {"activo": True, "tipo": "cliente"},
    },
    "rutas": {
        "table": TBL_RUTAS,
        "required": ["nombre", "origen_id", "destino_id", "cp_origen", "cp_destino", "distancia_km", "duracion_estimada_min"],
        "allowed": [
            "nombre", "origen", "nombre_origen", "cp_origen", "destino", "nombre_destino",
            "cp_destino", "distancia_km", "duracion_estimada_min", "origen_id", "destino_id",
            "operador_predeterminado_id", "activo", "metadata",
        ],
        "defaults": {"activo": True, "distancia_km": 0},
    },
    "remolques": {
        "table": TBL_REMOLQUES,
        "required": ["placas", "subtipo_remolque"],
        "allowed": [
            "alias", "numero_economico", "placas", "subtipo_remolque",
            "subtipo_remolque_sat", "subtipo", "subtipo_rem", "permiso", "aseguradora",
            "aseguradora_rc", "poliza", "poliza_rc", "poliza_seguro", "peso_bruto",
            "peso_bruto_toneladas", "capacidad_litros", "activo", "metadata",
        ],
        "defaults": {"activo": True},
    },
}

CATALOG_READ_ONLY = False

VIAJE_ALLOWED_FIELDS = {
    "cliente_id", "operador_id", "vehiculo_id", "producto_id", "ruta_id",
    "permiso_operacion_id", "num_permiso_cne",
    "origen", "destino", "volumen_litros", "peso_kg", "fecha_salida",
    "fecha_llegada_estimada", "estatus", "observaciones", "metadata",
}


class TransporteV2ViajeCreate(BaseModel):
    perfil_id: Optional[int] = None
    cliente_id: Optional[int] = None
    operador_id: Optional[int] = None
    vehiculo_id: Optional[int] = None
    producto_id: Optional[int] = None
    permiso_operacion_id: Optional[int] = None
    num_permiso_cne: str = ""
    ruta_id: Optional[int] = None
    cliente_nombre: str = ""
    origen: str = ""
    destino: str = ""
    operador_nombre: str = ""
    vehiculo_alias: str = ""
    producto_descripcion: str = ""
    volumen_litros: float = 0.0
    peso_kg: float = 0.0
    fecha_salida: str = ""
    fecha_llegada_estimada: str = ""
    estatus: str = "borrador"
    observaciones: str = ""
    metadata: dict[str, Any] = {}


class TransporteV2CatalogoCreate(BaseModel):
    perfil_id: Optional[int] = None
    data: dict[str, Any] = {}


class TransporteV2ViajePatch(BaseModel):
    perfil_id: Optional[int] = None
    data: dict[str, Any] = {}


class TransporteV2DocumentoMetadata(BaseModel):
    perfil_id: Optional[int] = None
    viaje_id: Optional[int] = None
    tipo_documento: str = "factura_cliente"
    nombre_archivo: str = "Documento pendiente"
    storage_bucket: str = ""
    storage_path: str = ""
    content_type: str = ""
    size_bytes: int = 0
    metadata: dict[str, Any] = {}


class TransporteV2CartaPortePreviewRequest(BaseModel):
    perfil_id: Optional[int] = None
    viaje_id: Optional[int] = None
    viaje: Optional[dict[str, Any]] = None
    tipo_cfdi: str = ""


class TransporteV2CartaPorteTimbrarRequest(BaseModel):
    perfil_id: Optional[int] = None
    viaje_id: int
    confirmar: bool = False


class TransporteV2CartaPorteCancelRequest(BaseModel):
    perfil_id: Optional[int] = None
    motivo: str = "02"
    uuid_sustitucion: str = ""
    notas: str = ""
    solo_operativo: bool = False


class TransporteV2CovolCloseRequest(BaseModel):
    perfil_id: Optional[int] = None
    anio: int
    mes: int
    num_permiso_cne: str
    clave_instalacion: str = ""
    descripcion_instalacion: str = ""


class TransporteV2OperatorAccessCreate(BaseModel):
    perfil_id: Optional[int] = None
    chofer_id: int
    usuario: str = ""
    token: str = ""
    activo: bool = True


class TransporteV2OperatorLoginRequest(BaseModel):
    usuario: str = ""
    pin: str = ""
    token: str = ""


class TransporteV2OperatorPasswordReset(BaseModel):
    perfil_id: Optional[int] = None
    password: str = ""


class TransporteV2SettingsPayload(BaseModel):
    perfil_id: Optional[int] = None
    data: dict[str, Any] = {}


class TransporteV2PermisoPayload(BaseModel):
    perfil_id: Optional[int] = None
    data: dict[str, Any] = {}


class TransporteV2TrimestralRequest(BaseModel):
    perfil_id: Optional[int] = None
    permiso_operacion_id: int
    anio: int
    trimestre: int
    datos_petroliferos: dict[str, Any] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _periodo_month_bounds(periodo: str) -> tuple[str, str]:
    if not re.match(r"^\d{4}-\d{2}$", str(periodo or "")):
        raise HTTPException(400, "Periodo inválido. Usa formato YYYY-MM.")
    year = int(periodo[:4])
    month = int(periodo[5:7])
    if month < 1 or month > 12:
        raise HTTPException(400, "Mes inválido.")
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return start.isoformat(), end.isoformat()


def _status_cancelado(*values: Any) -> bool:
    text = " ".join(str(value or "") for value in values).lower()
    return "cancel" in text


def _strip_tr_viajes_legacy_columns(row: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(row or {})
    # Estos nombres son aliases del modelo/UI de Transporte v2, no columnas de
    # la tabla legacy ``tr_viajes``. Antes el insert tolerante los descubría de
    # uno en uno mediante respuestas 400 de PostgREST (diez warnings por alta).
    for column in (
        "cliente_id", "operador_id", "producto_id", "origen", "destino",
        "fecha_salida", "fecha_llegada_estimada", "volumen_litros", "peso_kg",
        "estatus", "metadata",
    ):
        cleaned.pop(column, None)
    return cleaned


def _cancelacion_fiscal_confirmada(row: dict[str, Any] | None = None, meta: dict[str, Any] | None = None) -> bool:
    row = row or {}
    meta = meta or {}
    result = row.get("cancelacion_resultado") or meta.get("cancelacion_carta_porte") or {}
    status = _first_text(row.get("cancelacion_status"), result.get("status")).lower() if isinstance(result, dict) else _first_text(row.get("cancelacion_status")).lower()
    if isinstance(result, dict) and (result.get("operativa") is True or result.get("warning")):
        return False
    if isinstance(result, dict) and result.get("ok") is True:
        return True
    if status in {"cancelled", "cancelado", "cancelada", "ok"}:
        return True
    if _status_cancelado(row.get("status"), row.get("estatus"), row.get("carta_porte_status")) and status not in {"error", "rechazada", "rejected"}:
        return True
    return False


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _xml_first(root: Any, name: str):
    for node in root.iter():
        if _local_name(str(node.tag)) == name:
            return node
    return None


def _xml_all(root: Any, name: str) -> list[Any]:
    return [node for node in root.iter() if _local_name(str(node.tag)) == name]


def _to_float(value: Any) -> float:
    raw = str(value or "").strip().replace(" ", "")
    if not raw:
        return 0.0
    if "," in raw and "." in raw:
        raw = raw.replace(",", "")
    elif "," in raw:
        raw = raw.replace(",", ".")
    raw = re.sub(r"[^0-9.\-]", "", raw)
    try:
        return float(raw or 0)
    except ValueError:
        return 0.0


def _parse_short_date(value: str) -> str:
    text = str(value or "").strip()
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if iso_match:
        return iso_match.group(1)
    match = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", text)
    if not match:
        return text
    day, month, year = match.groups()
    year_int = int(year)
    if year_int < 100:
        year_int += 2000
    try:
        return datetime(year_int, int(month), int(day)).date().isoformat()
    except ValueError:
        return text


def _parse_trip_datetime(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if iso_match:
        date, hour, minute, second = iso_match.groups()
        return f"{date}T{int(hour):02d}:{minute}:{second or '00'}"
    match = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4}).*?(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if not match:
        return text
    day, month, year, hour, minute, second = match.groups()
    year_int = int(year)
    if year_int < 100:
        year_int += 2000
    try:
        return datetime(year_int, int(month), int(day), int(hour), int(minute), int(second or 0)).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return text


def _manual_document_fields() -> list[str]:
    return ["vehiculo_id", "operador_id", "ruta_id", "fecha_salida", "fecha_llegada"]


def _detect_xml_document(content: bytes) -> dict[str, Any]:
    root = ET.fromstring(content)
    emisor = _xml_first(root, "Emisor")
    receptor = _xml_first(root, "Receptor")
    timbre = _xml_first(root, "TimbreFiscalDigital")
    conceptos = _xml_all(root, "Concepto")
    first_concept = conceptos[0] if conceptos else None
    cantidad = _to_float(first_concept.get("Cantidad") if first_concept is not None else 0)
    clave_sat = first_concept.get("ClaveProdServ") if first_concept is not None else ""
    unidad = (first_concept.get("ClaveUnidad") or first_concept.get("Unidad") or "") if first_concept is not None else ""
    producto = first_concept.get("Descripcion") if first_concept is not None else ""
    detected = {
        "emisor_nombre": emisor.get("Nombre", "") if emisor is not None else "",
        "emisor_rfc": emisor.get("Rfc", "") if emisor is not None else "",
        "proveedor_nombre": emisor.get("Nombre", "") if emisor is not None else "",
        "proveedor_rfc": emisor.get("Rfc", "") if emisor is not None else "",
        "receptor_nombre": receptor.get("Nombre", "") if receptor is not None else "",
        "receptor_rfc": receptor.get("Rfc", "") if receptor is not None else "",
        "cliente_nombre": receptor.get("Nombre", "") if receptor is not None else "",
        "cliente_rfc": receptor.get("Rfc", "") if receptor is not None else "",
        "folio": " ".join(x for x in [root.get("Serie", ""), root.get("Folio", "")] if x).strip(),
        "uuid": timbre.get("UUID", "") if timbre is not None else "",
        "producto": producto or "",
        "clave_sat": clave_sat or "",
        "cantidad_litros": cantidad if str(unidad).upper() in {"LTR", "LITRO", "LITROS"} else cantidad,
        "litros": cantidad if str(unidad).upper() in {"LTR", "LITRO", "LITROS"} else cantidad,
        "peso_kg": 0,
        "kilos": 0,
        "peso_kg_detectado_explicito": False,
        "peso_kg_estimado": False,
        "permiso": "",
        "origen_sugerido": "",
        "destino_sugerido": receptor.get("Nombre", "") if receptor is not None else "",
        "fecha_factura": (root.get("Fecha") or "")[:10],
        "tipo_cfdi_sugerido": root.get("TipoDeComprobante", ""),
    }
    if detected["emisor_rfc"].upper() == "GLU760309457" and clave_sat == "15111510":
        total = _to_float(root.get("Total"))
        detected.update(total=total, importe_carga=total, valor_mercancia=total,
                        precio_unitario=_to_float(first_concept.get("ValorUnitario")))
    warnings = []
    if not detected["uuid"]:
        warnings.append("El XML no incluye TimbreFiscalDigital/UUID.")
    if not detected["producto"]:
        warnings.append("No se detectó concepto de mercancía.")
    return {"source": "xml_cfdi", "confidence": "alta", "detected": detected, "warnings": warnings}


def _extract_pdf_text(content: bytes) -> tuple[str, list[str]]:
    warnings: list[str] = []
    extractor_notes: list[str] = []
    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        if text.strip():
            return text, warnings
    except Exception as exc:
        extractor_notes.append(f"pdfplumber no disponible o sin texto: {exc}")
    try:
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(io.BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if text.strip():
            return text, warnings
    except Exception as exc:
        extractor_notes.append(f"pypdf no disponible o sin texto: {exc}")
    try:
        from PyPDF2 import PdfReader  # type: ignore
        reader = PdfReader(io.BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
        if text.strip():
            return text, warnings
    except Exception as exc:
        extractor_notes.append(f"PyPDF2 no disponible o sin texto: {exc}")
    stream_text = _extract_pdf_text_from_flate_streams(content)
    if stream_text.strip():
        warnings.append("Extracción PDF por streams internos; confirma visualmente datos sensibles.")
        return stream_text, warnings
    fallback = content.decode("latin-1", errors="ignore")
    readable = re.sub(r"[^A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9@&./:\-_,\s]", " ", fallback)
    readable = re.sub(r"\s+", " ", readable)
    if len(readable.strip()) > 80:
        warnings.append("Extracción PDF básica desde bytes; confirma manualmente los datos.")
        return readable, warnings
    warnings.extend(extractor_notes)
    warnings.append("El PDF no tiene texto seleccionable disponible para extracción sin OCR.")
    return "", warnings


def _pdf_unescape(value: bytes) -> str:
    value = (
        value
        .replace(rb"\\(", b"(")
        .replace(rb"\\)", b")")
        .replace(rb"\\\\", b"\\")
        .replace(rb"\n", b"\n")
        .replace(rb"\r", b"\n")
        .replace(rb"\t", b"\t")
    )
    return value.decode("latin-1", errors="ignore")


def _extract_pdf_text_from_flate_streams(content: bytes) -> str:
    chunks: list[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", content, re.S):
        raw = match.group(1)
        try:
            data = zlib.decompress(raw)
        except Exception:
            continue
        for arr in re.findall(rb"\[(.*?)\]\s*TJ", data, re.S):
            pieces = re.findall(rb"\((?:\\.|[^\\)])*\)", arr, re.S)
            text = "".join(_pdf_unescape(piece[1:-1]) for piece in pieces)
            if text.strip():
                chunks.append(text)
        for piece in re.findall(rb"\((?:\\.|[^\\)])*\)\s*Tj", data, re.S):
            text = _pdf_unescape(piece[1:-3] if piece.endswith(b") Tj") else piece[1:-1])
            if text.strip():
                chunks.append(text)
    return "\n".join(chunks)


def _regex_first(pattern: str, text: str, flags: int = re.I) -> str:
    match = re.search(pattern, text, flags)
    return match.group(1).strip() if match else ""


def _clean_pdf_text(text: str) -> str:
    text = (text or "").replace("\xa0", " ")
    text = text.replace(r"\(", "(").replace(r"\)", ")")
    text = re.sub(r"(C\.?P\.?\s*\d{3})\s+(\d{2})\b", r"\1\2", text, flags=re.I)
    text = re.sub(r"[ \t]+", " ", text)
    return text


def _clean_uuid(value: str) -> str:
    raw = re.sub(r"\s+", "", str(value or "").upper())
    return raw if re.fullmatch(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", raw) else ""


def _pdf_uuid(text: str) -> str:
    folio_block = _regex_first(r"(FOLIO\s+FISCAL.*?)(?:SELLOS|CADENA\s+ORIGINAL|$)", text, re.I | re.S)
    if folio_block:
        prefix = _regex_first(r"([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-)", folio_block)
        suffixes = re.findall(r"\b([0-9A-F]{12})\b", folio_block, re.I)
        suffix = next((value for value in suffixes if not value.startswith("000010")), "")
        uuid = _clean_uuid(f"{prefix}{suffix}") if prefix and suffix else ""
        if uuid:
            return uuid
    patterns = [
        r"FOLIO\s+FISCAL:.*?([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})",
        r"FOLIO\s+FISCAL[:\s]+([0-9A-F][0-9A-F\-\s]{34,70}[0-9A-F])",
        r"FOLIO\s+FISCAL.*?([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-\s*[0-9A-F]{12})",
        r"\|\|1\.1\|([0-9A-F][0-9A-F\-\s]{34,70}[0-9A-F])\|",
        r"\b([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-\s*[0-9A-F]{12})\b",
        r"\b([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})\b",
    ]
    for pattern in patterns:
        value = _regex_first(pattern, text, re.I | re.S)
        uuid = _clean_uuid(value)
        if uuid:
            return uuid
    return ""


def _money_after(label: str, text: str) -> float:
    matches = re.findall(rf"{label}\s+([\d,]+\.\d{{2}})", text, re.I)
    return _to_float(matches[-1]) if matches else 0.0


def _invoice_totals_block(text: str) -> tuple[float, float, float]:
    match = re.search(
        r"SUB-?TOTAL\s+IVA\s+TOTAL\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})",
        text,
        re.I,
    )
    if not match:
        return 0.0, 0.0, 0.0
    return _to_float(match.group(1)), _to_float(match.group(2)), _to_float(match.group(3))


def _propane_fop_totals_block(text: str) -> tuple[float, float, float]:
    """Extrae los totales del formato CFDI generado por Apache FOP de Propane.

    Ese formato separa las etiquetas y los importes en posiciones distintas del
    flujo de texto. Acotamos la búsqueda a la línea de totales para no confundir
    BaseImp o el valor unitario con el total de la factura.
    """
    match = re.search(
        r"SUB\s+TOTAL\s*\+\s*IMPUESTOS\s+TRASLADADOS\s*-\s*DESCUENTO\s*=\s*TOTAL"
        r"\s*\$\s*([\d,]+\.\d{2}).*?IVA\s+16\s*%\s*\$\s*([\d,]+\.\d{2})"
        r"\s*\$\s*[\d,]+\.\d{2}\s*\$\s*([\d,]+\.\d{2})",
        text,
        re.I | re.S,
    )
    if not match:
        return 0.0, 0.0, 0.0
    return _to_float(match.group(1)), _to_float(match.group(2)), _to_float(match.group(3))


def _pdf_invoice_total(text: str) -> float:
    patterns = [
        r"TOTAL\s+[\d,]+(?:\.\d+)?\s+L\s+([\d,]+\.\d{2})\s*MXN",
        r"\$\s*([\d,]+\.\d{2})\s*TOTAL\s*:",
        r"\|\|4\.0\|(?:[^|]*\|){8}([\d,]+\.\d{2})\|I\|",
        r"CADENA\s+ORIGINAL.*?\|\|4\.0\|(?:[^|]*\|){8}([\d,]+\.\d{2})\|I\|",
    ]
    for pattern in patterns:
        value = _regex_first(pattern, text, re.I | re.S)
        if value:
            return _to_float(value)
    return _money_after("TOTAL", text)


def _pdf_mgc_customer_block(text: str) -> tuple[str, str, str, str]:
    match = re.search(
        r"FACTURADO\s+A\s+FECHA\s+DE\s+LA\s+FACTURA\s+(.+?)\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})",
        text,
        re.I | re.S,
    )
    if not match:
        return "", "", "", ""
    block = re.sub(r"\s+", " ", match.group(1)).strip()
    rfc = _regex_first(r"\b([A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3})\b", block)
    name = block.split(rfc, 1)[0].strip() if rfc else block
    cp = _regex_first(r"C\.?\s*P\.?\s*(\d{5})", block)
    return name, rfc, cp, match.group(2)


def _pdf_mgc_operational_fields(text: str) -> dict[str, str]:
    upper = text.upper()
    vehicle_block = _regex_first(
        r"COMPA[NÑ]IA\s+TRANSPORTISTA\s*VEHICULO\s+PLACAS\s+CERTIFICADO\s+(.+?)\s+DE\s+FECHA",
        upper,
        re.I | re.S,
    )
    vehicle_match = re.search(
        r"RUTH\s+ORNELAS\s+MUNOZ\s*([A-Z0-9-]+)\s+([A-Z0-9-]+)\s+([A-Z0-9/-]+)",
        vehicle_block,
        re.I,
    )
    operator_block = _regex_first(
        r"NOMBRE\s+DEL\s+OPERADOR\s+NO\.\s+DE\s+ORDEN\s*.*?\n?(.+?)\s+DATOS\s+OPERATIVOS",
        upper,
        re.I | re.S,
    )
    operator_match = re.search(r"([A-ZÁÉÍÓÚÜÑ]+(?:\s+[A-ZÁÉÍÓÚÜÑ]+){2,5})\s+(\d{4,})\s+\d{2}\s+\d{2}\s+\d{4}", operator_block, re.I)
    if not operator_match:
        operator_match = re.search(
            r"NOMBRE\s+DEL\s+OPERADOR\s+NO\.\s+DE\s+ORDEN.*?\b\d{2}\s+\d{2}\s+\d{4}\s+([A-ZÁÉÍÓÚÜÑ]+(?:\s+[A-ZÁÉÍÓÚÜÑ]+){2,5})\s+(\d{4,})\s+\d{2}\s+\d{2}\s+\d{4}",
            upper,
            re.I | re.S,
        )
    order = _regex_first(r"NO\.\s+ORDEN\s+([A-Z0-9/-]+)", upper)
    if not order:
        order = _regex_first(r"\b(RP-\d+-\d+-\d{2}/\d{2}/\d{4}-\d+)\b", upper)
    return {
        "vehiculo_alias": vehicle_match.group(1).strip() if vehicle_match else "",
        "vehiculo_placas": vehicle_match.group(2).strip() if vehicle_match else "",
        "certificado_carga": vehicle_match.group(3).strip() if vehicle_match else "",
        "operador_nombre": operator_match.group(1).strip() if operator_match else "",
        "remolque_placas": _regex_first(r"PLACAS\s+TONEL\s*:\s*([A-Z0-9-]+)", upper),
        "orden": order,
    }


def _pdf_pemex_fl_fields(text: str) -> dict[str, Any]:
    folio = _regex_first(r"FACTURA\s+N[ÚU]MERO\s*:\s*FOLIO\s+FL\s+(\d+)\b", text)
    if not folio or not re.search(r"R\.\s*F\.\s*C\.\s*:?\s*PME380607P35\b", text):
        return {}

    amount = r"([\d,]+\.\d{2})\b"
    subtotal = _to_float(_regex_first(r"TOTAL PRODUCTO\s+[^\n]*?LITROS\s+[^\n]*?" + amount, text))
    iva = _to_float(_regex_first(r"IVA\s+TASA\s+\d+\.\d+\s+" + amount, text))
    total = _to_float(_regex_first(r"/100\s*M\.?\s*N\.?\s*\)\s*" + amount, text))
    date = r"(\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}:\d{2})"
    issue = _regex_first(r"FECHA DE DOCUMENTO\s+LUGAR DE EXPEDICI[ÓO]N\s+" + date, text)
    stamp = _regex_first(r"FECHA Y HORA DE CERTIFICACI[ÓO]N\s*:\s*" + date, text)
    customer = _regex_first(r"(?:^|\n)\s*CLIENTE[^\S\n]*\n\s*([^\n]+)", text)
    customer_block = _regex_first(r"(?:^|\n)\s*CLIENTE[^\S\n]*\n(.*?)R\.\s*F\.\s*C\.", text, re.S)
    receiver_cp = _regex_first(r"\bC\.?\s*P\.?\s*(\d{5})\b", customer_block)

    return {
        "emisor_nombre": "PETROLEOS MEXICANOS",
        "proveedor_nombre": "PETROLEOS MEXICANOS",
        "serie": "FL",
        "folio_numero": folio,
        "folio": f"FL {folio}",
        "folio_display": f"FL {folio}",
        "fecha_factura": issue.replace(".", "/"),
        "fecha_certificacion": stamp.replace(".", "/"),
        "subtotal": subtotal,
        "iva": iva,
        "total": total,
        "importe_carga": total or subtotal,
        "valor_mercancia": total or subtotal,
        "peso_kg": 0,
        "kilos": 0,
        "peso_kg_detectado_explicito": False,
        **({"cliente_nombre": customer, "receptor_nombre": customer, "destino_sugerido": customer} if customer else {}),
        **({"cp_receptor": receiver_cp} if receiver_cp else {}),
    }


def _detect_lux_transport_pdf(text: str) -> dict[str, Any]:
    rfc_pattern = r"([A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3})\b"
    uuid_pattern = r"([0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12})\b"
    supplier = _regex_first(r"RFC PROVEEDOR:\s*" + rfc_pattern, text)
    customer = _regex_first(r"RFC CLIENTE:\s*" + rfc_pattern, text)
    liters = _to_float(_regex_first(r"LITROS DE GAS LP:\s*(\d+(?:\.\d+)?)", text))
    uuid = _regex_first(r"UUID DE LA VENTA:\s*" + uuid_pattern, text)
    name = _regex_first(r"CLIENTE DE LA VENTA:[^\S\n]*([^\n]+)", text)
    price = _regex_first(r"PRECIO POR LITRO:\s*(\d+(?:\.\d+)?)", text)
    if not supplier:
        supplier = _regex_first(r"DATOS DEL EMISOR\s+NOMBRE\s+GAS LUX\s+RFC\s+" + rfc_pattern, text)
        receiver = re.search(r"DATOS DEL RECEPTOR\s+NOMBRE\s+(.+?)\s+RFC\s+" + rfc_pattern, text, re.S)
        concept = re.search(
            r"(?m)^[ \t]*([\d,]+(?:\.\d+)?)\s+LITRO\s+15111510\s+LITRO DE GAS LP\s+\$\s*([\d,]+\.\d+)", text,
        )
        if receiver and concept:
            name = " ".join(receiver[1].split())
            customer = receiver[2]
            liters = _to_float(concept[1])
            price = concept[2]
        uuid = _regex_first(r"\bUUID:\s*" + uuid_pattern, text)
    if supplier != "GLU760309457" or not customer or not liters or not uuid:
        return {}
    folio = _regex_first(r"\bFOLIO\s+([A-Z]{1,6}-\d+)\b", text)
    fecha = _regex_first(r"FECHA\s+EMISI[ÓO]N\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", text)
    total = _to_float(_regex_first(r"(?m)^\s*TOTAL[ \t]*\n[ \t]*\$\s*([\d,]+\.\d{2})\b", text))
    return {
        "emisor_nombre": "GAS LUX",
        "proveedor_nombre": "GAS LUX",
        "emisor_rfc": supplier,
        "proveedor_rfc": supplier,
        "receptor_rfc": customer,
        "cliente_rfc": customer,
        "receptor_nombre": name,
        "cliente_nombre": name,
        "destino_sugerido": name,
        "uuid": uuid,
        **({"serie": folio.split("-")[0], "folio_numero": folio.split("-")[1],
            "folio": folio, "folio_display": folio} if folio else {}),
        **({"fecha_factura": fecha} if fecha else {}),
        **({"total": total, "importe_carga": total, "valor_mercancia": total} if total else {}),
        "producto": "GAS LP",
        "clave_sat": "15111510",
        "unidad": "LTR",
        "cantidad_litros": liters,
        "litros": liters,
        "precio_unitario": _to_float(price),
    }


def _detect_pdf_document(content: bytes) -> dict[str, Any]:
    text, warnings = _extract_pdf_text(content)
    text = _clean_pdf_text(text)
    upper = text.upper()
    lux_transport = _detect_lux_transport_pdf(upper)
    # INTERSIM imprime el RFC del receptor con separadores (GLU-760309-457).
    # Si se ignora, el siguiente RFC continuo suele ser el del PAC dentro de la
    # cadena original y termina atribuyéndose erróneamente al cliente.
    intersim_receptor_rfc = _regex_first(
        r"FACTURADO\s+A\s+RFC\s*:[^\S\n]*[^\n]*\n[^\n]*\n\s*([A-ZÑ&]{3,4}[\s-]?\d{6}[\s-]?[A-Z0-9]{3})\b",
        upper,
    )
    intersim_receptor_rfc = re.sub(r"[^A-ZÑ0-9&]", "", intersim_receptor_rfc)
    emisor_rfc = _regex_first(r"REG\.?\s*FED\.?\s*DE\s*CONT\.?\s*([A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3})", upper)
    receptor_rfc = intersim_receptor_rfc or _regex_first(r"R\.?\s*F\.?\s*C\.?\s*\.?\s*([A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3})", upper)
    rfcs = re.findall(r"\b[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}\b", upper)
    if not emisor_rfc and rfcs:
        emisor_rfc = rfcs[0]
    if not receptor_rfc and len(rfcs) > 1:
        receptor_rfc = next((rfc for rfc in rfcs if rfc != emisor_rfc), "")
    if receptor_rfc and emisor_rfc and receptor_rfc == emisor_rfc and len(rfcs) > 1:
        receptor_rfc = next((rfc for rfc in rfcs if rfc != emisor_rfc), receptor_rfc)

    propane_fop_layout = bool(
        "PROPANE SERVICES" in upper
        and re.search(r"SERIE\s+FOLIO\s+\d{3,}", upper, re.I)
        and "BASEIMP" in upper
    )
    intersim_folio = _regex_first(r"TIPO\s+COMP\.?\s*:\s*I(A\d+)\s*FACTURA", upper) if intersim_receptor_rfc else ""
    folio_match = re.search(r"\b(FE)\s+(\d{3,})\b", upper, re.I)
    propane_folio = _regex_first(r"SERIE\s+FOLIO\s+(\d{3,})\b", upper) if propane_fop_layout else ""
    if not folio_match:
        folio_match = re.search(
            r"FOLIO\s+FISCAL.*?\b([A-Z]{1,6})\s+(\d{3,})\s+FECHA\s+FACTURA",
            upper,
            re.I | re.S,
        )
    if not folio_match:
        folio_match = re.search(r"FACTURA\s+FOLIO.*?\b([A-Z]{1,6})\s+(\d{3,})\b", upper, re.I | re.S)
    if not folio_match:
        folio_match = re.search(r"CADENA\s+ORIGINAL.*?\|\|4\.0\|([A-Z]{1,6})\|(\d{3,})\|", upper, re.I | re.S)
    serie = folio_match.group(1).strip() if folio_match else ("" if propane_folio or intersim_folio else _regex_first(r"\b([A-Z]{1,6})\s+\d{3,}\b", upper))
    folio_numero = folio_match.group(2).strip() if folio_match else (intersim_folio or propane_folio or _regex_first(r"\b[A-Z]{1,6}\s+(\d{3,})\b", upper))
    folio = f"{serie} {folio_numero}".strip()

    concept_match = re.search(
        r"([\d,]+\.\d{2})\s*(1511\d{4})\s*([A-ZÁÉÍÓÚÜÑ0-9 .]+?)\s*(LP/\d+/[A-Z]+/\d{4})\s*(LTR)\s*[A-Z]?\s*([\d.]+)\s*02\s*([\d,]+\.\d{2})",
        upper,
        re.I | re.S,
    )
    liters = concept_match.group(1) if concept_match else _regex_first(r"([\d,]+(?:\.\d+)?)\s*(?:LITROS|LTR)\b", upper)
    if not liters and "PEMEX" in upper:
        liters = _regex_first(r"ENTREGA/REFERENCIA\s+ENTRADA.*?\n?\d+\s+([\d,]+(?:\.\d+)?)\s+L\s+PEMEX", upper, re.I | re.S)
    if not liters:
        liters = _regex_first(r"CANTIDAD\s+A\s+20[°º]?\s+.*?\b([\d,]+(?:\.\d+)?)\s+RUTH\s+ORNELAS", upper, re.I | re.S)
    if not liters:
        liters = _regex_first(r"CANTIDAD\s+AL\s+NATURAL\s*CANTIDAD\s+A\s+20[°º]?.*?\b[\d,]+(?:\.\d+)?\s+([\d,]+(?:\.\d+)?)\s+RUTH\s+ORNELAS", upper, re.I | re.S)
    if not liters:
        liters = _regex_first(r"TOTAL\s+([\d,]+(?:\.\d+)?)\s+L\b", upper)
    if not liters and intersim_receptor_rfc:
        liters = _regex_first(r"15111510[^\n]*?([\d,]+(?:\.\d+)?)\s+02\s*$", upper, re.M)
    if intersim_receptor_rfc:
        intersim_kilos = _to_float(_regex_first(r"EQUIVALENCIA\s+EN\s+KILOS\s*:\s*([\d,]+(?:\.\d+)?)", upper))
        intersim_density = _to_float(_regex_first(r"DENSIDAD\s*:?\s*([\d,]+(?:\.\d+)?)", upper))
        if intersim_kilos and intersim_density:
            liters = str(intersim_kilos / intersim_density)
    intersim_importe_carga = _to_float(_regex_first(
        r"15111510\s+LT\s+GAS\s+L\.?P\.?\s+\$\s*[\d,]+(?:\.\d+)?\s+\$\s*([\d,]+\.\d{2})",
        upper,
    )) if intersim_receptor_rfc else 0.0
    if not liters and propane_fop_layout:
        # pypdf coloca Cantidad antes de ``BaseImp``; pdfplumber la conserva
        # junto a GAS LP. Ambas variantes provienen del mismo PDF.
        liters = _regex_first(
            r"OBJETO\s+IMPUESTO:.*?([\d,]+(?:\.\d+)?)\s+BASEIMP\s*:",
            upper,
            re.I | re.S,
        ) or _regex_first(
            r"LP/\d+/COM/\d{4}\s+GAS\s+L\.?P?\.?\s+([\d,]+(?:\.\d+)?)\s+LTR\b",
            upper,
            re.I | re.S,
        )
    clave_sat = concept_match.group(2) if concept_match else ("15111510" if "15111510" in upper else _regex_first(r"\b(1511\d{4})\b", upper))
    if not clave_sat and "PEMEX MAGNA" in upper:
        clave_sat = "15101514"
    if not clave_sat and "PEMEX PREMIUM" in upper:
        clave_sat = "15101515"
    producto_detectado = concept_match.group(3).strip() if concept_match else ""
    permiso = concept_match.group(4) if concept_match else _regex_first(r"\b([A-Z]/\d+/[A-Z]+/\d{4})\b", upper)
    unidad = concept_match.group(5) if concept_match else ("LTR" if re.search(r"\bLTR\b", upper) else "")
    if not unidad and re.search(r"\bL\b", upper):
        unidad = "LTR"
    precio_unitario = _to_float(concept_match.group(6)) if concept_match else 0.0
    subtotal = _to_float(concept_match.group(7)) if concept_match else (_money_after("SUB-?TOTAL", upper) or _money_after("SUBTOTAL", upper))
    iva = (
        _to_float(_regex_first(r"TASA\s*002\s*0\.160000\s*[\d,]+\.\d{2}\s*([\d,]+\.\d{2})", upper))
        or _to_float(_regex_first(r"IMPUESTO\s+TRASLADADO\s+IVA\s+TASA\s+0\.160000\s+([\d,]+\.\d{2})", upper))
        or _money_after("IVA", upper)
    )
    total = _pdf_invoice_total(upper)
    block_subtotal, block_iva, block_total = _invoice_totals_block(upper)
    if propane_fop_layout and not block_total:
        block_subtotal, block_iva, block_total = _propane_fop_totals_block(upper)
    subtotal = subtotal or block_subtotal
    iva = iva or block_iva
    total = block_total or total
    if intersim_receptor_rfc:
        subtotal = _to_float(_regex_first(r"SUBTOTAL\s*:\s*\$\s*([\d,]+\.\d{2})", upper)) or subtotal
        iva = _to_float(_regex_first(r"\$\s*([\d,]+\.\d{2})\s*IVA\s+16%\s*:", upper)) or iva

    # Algunos proveedores imprimen el peso operativo como ``KG: 21,300`` en
    # una línea separada del concepto. Debe prevalecer sobre la conversión del
    # catálogo porque es el peso declarado expresamente en la factura.
    kilos = _regex_first(r"\b(?:KILOS?|KGS?|KGM)\s*:?\s*([\d,]+(?:\.\d+)?)\b", upper)
    if not kilos:
        kilos = _regex_first(r"(?:KILOS|PESO|KGM)\D{0,20}([\d,]+(?:\.\d+)?)", upper)
    # En estos comprobantes la coma separa millares (21,300), no decimales.
    kilos_normalizados = kilos.replace(",", "") if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", kilos or "") else kilos
    peso_detectado_explicito = bool(_to_float(kilos_normalizados))
    permiso = permiso or _regex_first(r"PERMISO(?:\s+DE\s+COMERCIALIZACI[ÓO]N(?:\s+GAS\s+LUX)?|\s+GAS\s+LUX):\s*((?:H|LP)/\d+/COM/\d{4})", upper)
    permiso = permiso or _regex_first(r"([A-Z]/\d+/[A-Z]+/\d{4})", upper)
    mgc_operational = _pdf_mgc_operational_fields(text)
    pg = _regex_first(r"\bPG\s*:\s*(\d+)", upper)
    producto = ""
    if producto_detectado:
        producto = re.sub(r"\s+", " ", producto_detectado).strip()
    elif "PEMEX PREMIUM" in upper:
        producto = "PEMEX PREMIUM"
    elif "PEMEX MAGNA" in upper:
        producto = "PEMEX MAGNA"
    elif "GAS LICUADO" in upper:
        producto = "GAS LICUADO DE PETROLEO"
    elif "GAS L.P" in upper or "GAS LP" in upper:
        producto = "GAS L.P"
    elif "DIESEL" in upper or "DIÉSEL" in upper:
        producto = "DIESEL"
    origen_raw = _regex_first(r"ORIGEN\s*:\s*([A-ZÁÉÍÓÚÜÑ0-9 ._-]+)", upper)
    origen = origen_raw.splitlines()[0].strip() if origen_raw else ""
    if not origen:
        origen_raw = _regex_first(r"\bTDGL\s+([A-ZÁÉÍÓÚÜÑ0-9 ._-]+)", upper)
        origen = origen_raw.splitlines()[0].strip() if origen_raw else ""
    if not origen and "ZAPOTLANEJO" in upper:
        origen = "ZAPOTLANEJO"
    if not origen:
        origen = _regex_first(r"LUGAR\s+DE\s+CARGA/DESCARGA\s+CONDICIONES\s+DE\s+PAGO\s+.*?\b(TAD\s+[A-ZÁÉÍÓÚÜÑ ,.]+?)\s+VENCIMIENTO", upper, re.I | re.S)
    if not origen:
        origen = _regex_first(r"DETERMINADO\s*(TAD\s+[A-ZÁÉÍÓÚÜÑ ,.]+?)\s+VENCIMIENTO", upper, re.I | re.S)
    if not origen:
        origen = _regex_first(r"\b(TAD\s+[A-ZÁÉÍÓÚÜÑ ,\.]+?)\s+VENCIMIENTO", upper, re.I | re.S)
    mgc_cliente, mgc_rfc, mgc_cp, mgc_fecha = _pdf_mgc_customer_block(text)
    if not receptor_rfc and mgc_rfc:
        receptor_rfc = mgc_rfc
    emisor_nombre = "MGC MEXICO" if emisor_rfc == "MME141110IJ9" or "MGC MEXICO" in upper else ("PROPANE SERVICES" if "PROPANE SERVICES" in upper else ("INTERSIM" if intersim_receptor_rfc and "INTERSIM" in upper else _regex_first(r"EMISOR\D{0,40}([A-ZÁÉÍÓÚÜÑ& .]{5,80})", upper)))
    propane_cliente = _regex_first(
        r"INFORMACI[ÓO]N\s+DEL\s+CLIENTE.*?\n\s*([A-ZÁÉÍÓÚÜÑ& .]+?)\s+G0[1-3]\s*-",
        text,
        re.I | re.S,
    ) if propane_fop_layout else ""
    receptor_nombre = mgc_cliente or propane_cliente or ("DISTRIBUIDORA DE GAS DEL CAÑON" if "DISTRIBUIDORA DE GAS DEL CA" in upper else _regex_first(r"SR\.?\s*\(?ES\)?\s*([A-ZÁÉÍÓÚÜÑ& .]{3,80})", upper))
    if not receptor_nombre and intersim_receptor_rfc:
        receptor_nombre = _regex_first(r"FACTURADO\s+A\s+RFC\s*:[^\S\n]*[^\n]*\n\s*([^\n]+)", upper)
    if not receptor_nombre:
        receptor_nombre = _regex_first(r"RECEPTOR\D{0,40}([A-ZÁÉÍÓÚÜÑ& .]{5,80})", upper)
    domicilio_receptor = _regex_first(r"DOM\.\s+(.+?C\.P\.?\s*\d{5})", text, re.I | re.S)
    domicilio_receptor = re.sub(r"\s+", " ", domicilio_receptor).strip()
    cp_receptor = _regex_first(r"DOMICILIO\s+FISCAL:\s*(\d{5})", upper) or _regex_first(r"C\.?\s*P\s*\.?\s*(\d{5})", domicilio_receptor.upper())
    cp_receptor = cp_receptor or mgc_cp
    if not cp_receptor and receptor_rfc:
        after_receptor = upper.split(receptor_rfc, 1)[-1]
        cp_receptor = _regex_first(r"C\.?\s*P\s*\.?\s*(\d{5})", after_receptor)
    if not cp_receptor:
        cp_receptor = _regex_first(r"DOMICILIO\s+FISCAL:\s*(\d{3})\s*(\d{2})", upper)
        if cp_receptor and len(cp_receptor) == 3:
            cp_tail = _regex_first(r"DOMICILIO\s+FISCAL:\s*\d{3}\s*(\d{2})", upper)
            cp_receptor = f"{cp_receptor}{cp_tail}" if cp_tail else cp_receptor
    regimen_emisor = _regex_first(r"R[ÉE]GIMEN(?:\s+FISCAL)?\s*:?[ ]*(\d{3})", upper)
    if not regimen_emisor and propane_fop_layout:
        regimen_emisor = _regex_first(r"\b(\d{3})\s+R[ÉE]GIMEN\s+GENERAL", upper)
    regimen_receptor = _regex_first(r"DOMICILIO\s+FISCAL:\s*\d{5}\s+REGIMEN\s+FISCAL:\s*(\d{3})", upper)
    regimen_receptor = regimen_receptor or _regex_first(r"R[ÉE]GIMEN\s+FISCAL\s+DEL\s+RECEPTOR\s+.*?\b(\d{3})\b", upper, re.I | re.S)
    lugar_expedicion = _regex_first(r"LUGAR\s+Y\s+FECHA\s+DE\s+EXP\.?\s*(\d{5})", upper) or _regex_first(r"REGIMEN\s+FISCAL:\s*\d{3}\s+(\d{5})", upper)
    lugar_expedicion = lugar_expedicion or _regex_first(r"LUGAR\s+DE\s+EXPEDICI[ÓO]N\s*:\s*(\d{5})", upper)
    lugar_expedicion = lugar_expedicion or _regex_first(r"LUGAR\s+DE\s+EXPEDICI[ÓO]N\s+.*?\b(\d{5})\b", upper, re.I | re.S)
    if intersim_receptor_rfc:
        lugar_expedicion = _regex_first(r"\b(\d{5})\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2}", upper) or lugar_expedicion
    fecha_factura = mgc_fecha or _regex_first(r"FECHA\s+FACTURA:\s*([0-9T:\-]+)", upper) or _regex_first(r"\b\d{5}(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2})", text) or _regex_first(r"FECHA\s+Y\s+HORA\s+DE\s+EMISI[ÓO]N\s+(\d{1,2}/\d{1,2}/\d{4}\s+\d{2}:\d{2}:\d{2})", text, re.I) or _regex_first(r"(\d{1,2}/[A-ZÁÉÍÓÚÜÑ]+/\d{4}\s+\d{2}:\d{2}:\d{2})", text, re.I)
    fecha_certificacion = _regex_first(r"FECHA\s+Y\s+HORA\s+DE\s+CERTIFICACI[ÓO]N:\s*([0-9T:\-]+)", upper)
    forma_pago = _regex_first(r"FORMA\s+DE\s+PAGO:\s*(\d{2})", upper) or _regex_first(r"R[ÉE]GIMEN\s+FISCAL\s+M[ÉE]TODO\s+DE\s+PAGO\s+FORMA\s+DE\s+PAGO\s+LUGAR\s+DE\s+EXPEDICI[ÓO]N\s+\d{3}\s+[A-Z]{3}\s+(\d{2})", upper)
    metodo_pago = _regex_first(r"M[ÉE]TODO\s+DE\s+PAGO:\s*([A-Z]{3})", upper) or _regex_first(r"R[ÉE]GIMEN\s+FISCAL\s+M[ÉE]TODO\s+DE\s+PAGO\s+FORMA\s+DE\s+PAGO\s+LUGAR\s+DE\s+EXPEDICI[ÓO]N\s+\d{3}\s+([A-Z]{3})", upper)
    uso_cfdi = _regex_first(r"USO\s+DE(?:L)?\s+CFDI(?:\s+INFORMACI[ÓO]N\s+ADICIONAL)?\s+.*?\b([A-Z]\d{2})\b", upper, re.I | re.S) or _regex_first(r"USO\s+DEL\s+CFDI:\s*([A-Z0-9]{3})", upper)
    tipo_comprobante = _regex_first(r"TIPO\s+DE\s+COMPROBANT\s*E:\s*([A-Z])", upper)
    detected = {
        "emisor_nombre": emisor_nombre,
        "emisor_rfc": emisor_rfc,
        "regimen_emisor": regimen_emisor,
        "proveedor_nombre": emisor_nombre,
        "proveedor_rfc": emisor_rfc,
        "proveedor_permiso": permiso,
        "cliente_nombre": receptor_nombre,
        "cliente_rfc": receptor_rfc,
        "receptor_nombre": receptor_nombre,
        "receptor_rfc": receptor_rfc,
        "domicilio_receptor": domicilio_receptor,
        "cp_receptor": cp_receptor,
        "regimen_receptor": regimen_receptor,
        "serie": serie,
        "folio_numero": folio_numero,
        "folio": folio,
        "folio_display": folio,
        "lugar_expedicion": lugar_expedicion,
        "fecha_factura": fecha_factura,
        "fecha_certificacion": fecha_certificacion,
        "uuid": _pdf_uuid(upper),
        "producto": producto,
        "clave_sat": clave_sat,
        "cantidad_litros": _to_float(liters),
        "litros": _to_float(liters),
        "peso_kg": _to_float(kilos_normalizados),
        "kilos": _to_float(kilos_normalizados),
        "peso_kg_detectado_explicito": peso_detectado_explicito,
        "peso_kg_estimado": False,
        "permiso": permiso,
        "unidad": unidad,
        "precio_unitario": precio_unitario,
        # La conversión pertenece al catálogo de productos de cada empresa.
        # No inferir aquí una densidad global ni reutilizable entre perfiles.
        "factor_kg_l": 0,
        "subtotal": subtotal,
        "iva": iva,
        "total": total,
        "importe_carga": intersim_importe_carga or total or subtotal,
        "valor_mercancia": intersim_importe_carga or total or subtotal,
        "origen_sugerido": origen,
        "destino_sugerido": receptor_nombre,
        "destino_estacion": _regex_first(
            r"\bPRODUCTO\s+DESTINO\s+FECHA\s+DE\s+CARGA\b[^\f]{0,240}?\b(ES\s*\d{5})\b\s+\d{2}/\d{2}/\d{4}\b",
            upper,
        ),
        "orden": mgc_operational.get("orden", ""),
        "operador_nombre": mgc_operational.get("operador_nombre", ""),
        "vehiculo_alias": mgc_operational.get("vehiculo_alias", ""),
        "vehiculo_placas": mgc_operational.get("vehiculo_placas", ""),
        "remolque_placas": mgc_operational.get("remolque_placas", ""),
        "certificado_carga": mgc_operational.get("certificado_carga", ""),
        "pg": pg,
        "tipo_cfdi_sugerido": tipo_comprobante or "I",
        "tipo_comprobante": tipo_comprobante or "I",
        "metodo_pago": metodo_pago,
        "forma_pago": forma_pago,
        "uso_cfdi": uso_cfdi,
    }
    detected.update(_pdf_pemex_fl_fields(upper))
    toneladas = _regex_first(
        r"\b(?:EQUIVALENCIA\s+EN\s+TONELADAS\s*:?\s*|TONELADAS\s*:\s*)"
        r"(\d+(?:\.\d+)?)\s+(?=DENSIDAD\b)",
        upper,
    )
    if toneladas and _to_float(toneladas) > 0:
        kilos_declarados = round(_to_float(toneladas) * 1000, 3)
        detected.update(peso_kg=kilos_declarados, kilos=kilos_declarados, peso_kg_detectado_explicito=True)
    if (
        detected["factor_kg_l"]
        and detected["cantidad_litros"] > 1000
        and 0 < detected["peso_kg"] < (float(detected["cantidad_litros"]) * 0.2)
    ):
        detected["peso_kg"] = 0
        detected["kilos"] = 0
        detected["peso_kg_detectado_explicito"] = False
    if not detected["peso_kg"] and detected["cantidad_litros"] and detected["factor_kg_l"]:
        estimated_kg = round(float(detected["cantidad_litros"]) * float(detected["factor_kg_l"]), 3)
        detected["peso_kg"] = estimated_kg
        detected["kilos"] = estimated_kg
        detected["peso_kg_estimado"] = True
        warnings.append(
            f"PDF sin kilos explícitos; se estimaron con factor {detected['factor_kg_l']} kg/L. Revisa antes de guardar."
        )
    detected.update(lux_transport)
    missing_core = [key for key in ("uuid", "emisor_rfc", "receptor_rfc", "producto", "cantidad_litros", "peso_kg") if not detected.get(key)]
    if missing_core:
        warnings.append("PDF requiere captura manual asistida para: " + ", ".join(missing_core))
    return {
        "source": "pdf_text" if text else "manual",
        "confidence": "media" if text and not missing_core else "baja",
        "detected": detected,
        "warnings": warnings,
        "diagnostics": {
            "pdf_text_chars": len(text or ""),
            "pdf_text_preview": text[:500],
        },
    }


def _detect_document_metadata(content: bytes, filename: str, content_type: str) -> dict[str, Any]:
    lower = (filename or "").lower()
    ctype = (content_type or "").lower()
    head = (content or b"")[:512].lstrip()
    if lower.endswith(".xml") or "xml" in ctype or head.startswith(b"<?xml") or head.startswith(b"<cfdi:") or head.startswith(b"<Comprobante"):
        return _detect_xml_document(content)
    if lower.endswith(".pdf") or "pdf" in ctype or head.startswith(b"%PDF"):
        return _detect_pdf_document(content)
    return {
        "source": "manual",
        "confidence": "baja",
        "detected": {},
        "warnings": ["Tipo de archivo no soportado para extracción automática. Usa captura manual asistida."],
    }


_SPANISH_MONTHS = {
    "ENE": 1, "ENERO": 1,
    "FEB": 2, "FEBRERO": 2,
    "MAR": 3, "MARZO": 3,
    "ABR": 4, "ABRIL": 4,
    "MAY": 5, "MAYO": 5,
    "JUN": 6, "JUNIO": 6,
    "JUL": 7, "JULIO": 7,
    "AGO": 8, "AGOSTO": 8,
    "SEP": 9, "SEPT": 9, "SEPTIEMBRE": 9,
    "OCT": 10, "OCTUBRE": 10,
    "NOV": 11, "NOVIEMBRE": 11,
    "DIC": 12, "DICIEMBRE": 12,
}


def _business_today() -> datetime.date:
    try:
        return datetime.now(ZoneInfo("America/Mexico_City")).date()
    except Exception:
        return datetime.now().date()


def _parse_detected_document_date(value: Any) -> Optional[datetime.date]:
    text = _first_text(value)
    if not text:
        return None
    text = text.strip()
    iso_match = re.search(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?:[T\s]\d{2}:\d{2}(?::\d{2})?)?", text)
    if iso_match:
        try:
            return datetime(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))).date()
        except ValueError:
            return None
    numeric_match = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", text)
    if numeric_match:
        day = int(numeric_match.group(1))
        month = int(numeric_match.group(2))
        year = int(numeric_match.group(3))
        if year < 100:
            year += 2000
        try:
            return datetime(year, month, day).date()
        except ValueError:
            return None
    month_match = re.search(r"\b(\d{1,2})/([A-ZÁÉÍÓÚÜÑ]{3,12})/(\d{4})\b", text.upper())
    if month_match:
        month_key = unicodedata.normalize("NFD", month_match.group(2)).encode("ascii", "ignore").decode("ascii")
        month = _SPANISH_MONTHS.get(month_key)
        if month:
            try:
                return datetime(int(month_match.group(3)), month, int(month_match.group(1))).date()
            except ValueError:
                return None
    return None


def _document_date_validation(detected: dict[str, Any]) -> dict[str, Any]:
    source_fields = [
        ("fecha_factura", "fecha de factura"),
        ("fecha_certificacion", "fecha de certificación"),
    ]
    raw = ""
    field = ""
    label = ""
    parsed: Optional[datetime.date] = None
    for candidate, candidate_label in source_fields:
        raw = _first_text(detected.get(candidate))
        parsed = _parse_detected_document_date(raw)
        if parsed:
            field = candidate
            label = candidate_label
            break
    if not parsed:
        return {
            "ok": True,
            "bloqueante": False,
            "nivel": "advertencia",
            "campo": "",
            "fecha": "",
            "message": "No se detectó fecha de factura; revisa manualmente antes de crear la Carta Porte.",
        }
    today = _business_today()
    delta = (parsed - today).days
    payload = {
        "campo": field,
        "campo_label": label,
        "fecha": parsed.isoformat(),
        "hoy": today.isoformat(),
        "diferencia_dias": delta,
    }
    if delta in {-1, 0}:
        return {
            **payload,
            "ok": True,
            "bloqueante": False,
            "nivel": "ok",
            "message": f"La {label} ({parsed.isoformat()}) corresponde a hoy o ayer.",
        }
    if delta == 1:
        return {
            **payload,
            "ok": True,
            "bloqueante": False,
            "nivel": "advertencia",
            "message": f"La {label} es de mañana ({parsed.isoformat()}). Confirma que no sea una factura equivocada.",
        }
    direction = "anterior" if delta < -1 else "posterior"
    return {
        **payload,
        "ok": False,
        "bloqueante": True,
        "nivel": "error",
        "message": f"La {label} ({parsed.isoformat()}) es {direction} a la ventana permitida. Usa factura de hoy o ayer.",
    }


def _enforce_document_date_validation(validation: dict[str, Any]) -> None:
    if validation.get("bloqueante"):
        raise HTTPException(400, {
            "message": validation.get("message") or "La fecha de la factura no corresponde a hoy o ayer.",
            "validacion_fecha_factura": validation,
        })


def _auth(authorization: str) -> tuple[str, str]:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "No autenticado.")
    token = authorization[7:]
    uid = verify_token(token)
    if not uid:
        raise HTTPException(401, "Token inválido o expirado.")
    return uid, token


def _profile_id(perfil_id: Optional[int], x_perfil_id: str = "") -> Optional[int]:
    raw = perfil_id if perfil_id is not None else x_perfil_id
    try:
        value = int(str(raw or "").strip())
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _sb(token: str):
    return get_supabase_for_user(token)


def _hash_operator_token(token_plain: str) -> str:
    return hashlib.sha256(str(token_plain or "").encode("utf-8")).hexdigest()


OPERATOR_PASSWORD_ITERATIONS = 210_000
OPERATOR_MAX_FAILED_LOGINS = 5
OPERATOR_LOCK_MINUTES = 15


def _normalize_operator_username(value: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "", str(value or "").strip().lower())


def _hash_operator_password(password: str, *, salt: bytes | None = None) -> str:
    raw = str(password or "")
    if len(raw) < 8:
        raise HTTPException(400, "La contraseña debe tener al menos 8 caracteres.")
    actual_salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        raw.encode("utf-8"),
        actual_salt,
        OPERATOR_PASSWORD_ITERATIONS,
    )
    return "pbkdf2_sha256${}${}${}".format(
        OPERATOR_PASSWORD_ITERATIONS,
        base64.urlsafe_b64encode(actual_salt).decode("ascii").rstrip("="),
        base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
    )


def _verify_operator_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations_text, salt_text, digest_text = str(encoded or "").split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_text)
        salt = base64.urlsafe_b64decode(salt_text + "=" * (-len(salt_text) % 4))
        expected = base64.urlsafe_b64decode(digest_text + "=" * (-len(digest_text) % 4))
        actual = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), salt, iterations)
        return secrets.compare_digest(actual, expected)
    except (TypeError, ValueError):
        return False


def _operator_locked_until(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _suggest_operator_username(name: str, chofer_id: int) -> str:
    normalized = unicodedata.normalize("NFKD", str(name or "operador"))
    ascii_name = "".join(char for char in normalized if not unicodedata.combining(char))
    parts = re.findall(r"[a-z0-9]+", ascii_name.lower())
    base = ".".join(parts[:2]) or "operador"
    return f"{base}.{int(chofer_id)}"


def _operator_token_from_header(authorization: str = "") -> str:
    if authorization.startswith("Bearer "):
        return authorization[7:].strip()
    return ""


def _operator_context(token_plain: str, usuario: str = "") -> tuple[Any, dict[str, Any]]:
    if not token_plain:
        raise HTTPException(401, "Token de operador requerido.")
    sb = get_supabase_admin()
    token_hash = _hash_operator_token(token_plain)
    rows = []
    # Formal sessions use a random session secret, separate from the password.
    # The fallback below remains active until the deferred production migration
    # adds session_hash/password_hash.
    try:
        rows = (
            sb.table(TBL_OPERADOR_ACCESOS)
            .select("*")
            .eq("session_hash", token_hash)
            .eq("status", "activo")
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        if _missing_column_from_error(exc) != "session_hash":
            raise
    if usuario:
        try:
            rows = (
                sb.table(TBL_OPERADOR_ACCESOS)
                .select("*")
                .eq("usuario", usuario.strip())
                .eq("pin_hash", token_hash)
                .eq("status", "activo")
                .limit(1)
                .execute()
                .data
                or []
            )
        except Exception as exc:
            if _missing_column_from_error(exc) in {"usuario", "pin_hash"}:
                raise HTTPException(409, "Migración pendiente: ejecuta transporte_v2_admin_operador_settings_20260616.sql.")
            raise
    if not rows:
        rows = (
            sb.table(TBL_OPERADOR_ACCESOS)
            .select("*")
            .eq("token_hash", token_hash)
            .eq("status", "activo")
            .limit(1)
            .execute()
            .data
            or []
        )
    if not rows:
        raise HTTPException(401, "Acceso de operador inválido.")
    acc = rows[0]
    if not acc.get("perfil_id") or not acc.get("chofer_id") or not acc.get("user_id"):
        raise HTTPException(403, "Acceso de operador incompleto.")
    set_scope(tenant_id=acc.get("tenant_id"), company_id=acc.get("perfil_id"), actor_type="operator")
    chofer_rows = (
        sb.table(TBL_OPERADORES)
        .select("*")
        .eq("id", acc.get("chofer_id"))
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .limit(1)
        .execute()
        .data
        or []
    )
    if not chofer_rows or chofer_rows[0].get("activo") is False:
        raise HTTPException(403, "El operador no pertenece al perfil activo o está inactivo.")
    # Operator fields that are not present as physical columns in older
    # installations (notably license expiry) live in metadata.  Keep the
    # operator portal on the same normalized catalog contract as Admin.
    acc["chofer"] = _normalize_catalog_row("operadores", chofer_rows[0])
    try:
        sb.table(TBL_OPERADOR_ACCESOS).update({"last_used_at": _now_iso()}).eq("id", acc["id"]).execute()
    except Exception:
        pass
    return sb, acc


def _operator_password_login(usuario: str, password: str) -> tuple[Any, dict[str, Any], str] | None:
    normalized_user = _normalize_operator_username(usuario)
    if not normalized_user or not password:
        return None
    sb = get_supabase_admin()
    rows = (
        sb.table(TBL_OPERADOR_ACCESOS)
        .select("*")
        .eq("usuario_normalizado", normalized_user)
        .eq("status", "activo")
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        raise HTTPException(401, "Usuario o contraseña incorrectos.")
    row = rows[0]
    password_hash = row.get("password_hash")
    if not password_hash:
        return None
    now = datetime.now(timezone.utc)
    locked_until = _operator_locked_until(row.get("locked_until"))
    if locked_until and locked_until > now:
        raise HTTPException(423, "Acceso bloqueado temporalmente. Intenta nuevamente en 15 minutos o solicita desbloqueo a Administración.")
    if not _verify_operator_password(password, password_hash):
        failures = int(row.get("failed_login_attempts") or 0) + 1
        update: dict[str, Any] = {"failed_login_attempts": failures, "updated_at": _now_iso()}
        if failures >= OPERATOR_MAX_FAILED_LOGINS:
            update["locked_until"] = (now + timedelta(minutes=OPERATOR_LOCK_MINUTES)).isoformat()
        sb.table(TBL_OPERADOR_ACCESOS).update(update).eq("id", row.get("id")).execute()
        if failures >= OPERATOR_MAX_FAILED_LOGINS:
            raise HTTPException(423, "Acceso bloqueado durante 15 minutos por cinco intentos fallidos.")
        raise HTTPException(401, "Usuario o contraseña incorrectos.")
    session_plain = secrets.token_urlsafe(32)
    sb.table(TBL_OPERADOR_ACCESOS).update({
        "session_hash": _hash_operator_token(session_plain),
        "failed_login_attempts": 0,
        "locked_until": None,
        "last_login_at": _now_iso(),
        "last_used_at": _now_iso(),
        "updated_at": _now_iso(),
    }).eq("id", row.get("id")).execute()
    session_sb, access = _operator_context(session_plain)
    return session_sb, access, session_plain


def _operator_trip_bitacora(row: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(row)
    value = meta.get("bitacora_operador")
    return value if isinstance(value, dict) else {}


def _operator_bitacora_was_started(bitacora: dict[str, Any]) -> bool:
    state = _first_text(bitacora.get("estado")).upper()
    if state in {"EN_CURSO", "DESCANSO", "FINALIZADO"}:
        return True
    events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
    return any(_first_text(event.get("accion")).upper() == "INICIAR" for event in events)


def _operator_trip_scheduled_end(row: dict[str, Any]) -> datetime | None:
    meta = _meta(row)
    carta_porte = meta.get("carta_porte") if isinstance(meta.get("carta_porte"), dict) else {}
    fechas = meta.get("fechas") if isinstance(meta.get("fechas"), dict) else {}
    candidates = (
        row.get("fecha_hora_llegada"),
        row.get("fecha_llegada_estimada"),
        meta.get("fecha_hora_llegada"),
        meta.get("fecha_llegada_estimada"),
        meta.get("fecha_llegada"),
        carta_porte.get("fecha_hora_llegada"),
        carta_porte.get("fecha_llegada_estimada"),
        fechas.get("llegada_estimada"),
    )
    local_tz = ZoneInfo("America/Mexico_City")
    for value in candidates:
        normalized = _parse_trip_datetime(value)
        if not normalized:
            continue
        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=local_tz)
        else:
            parsed = parsed.astimezone(local_tz)
        return parsed
    return None


def _operator_trip_expired_without_started_bitacora(
    row: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    bitacora = _operator_trip_bitacora(row)
    if _operator_bitacora_was_started(bitacora):
        return False
    scheduled_end = _operator_trip_scheduled_end(row)
    if scheduled_end is None:
        return False
    local_tz = ZoneInfo("America/Mexico_City")
    current = now or datetime.now(local_tz)
    if current.tzinfo is None:
        current = current.replace(tzinfo=local_tz)
    else:
        current = current.astimezone(local_tz)
    return current >= scheduled_end


def _close_operator_trip_on_schedule(sb: Any, row: dict[str, Any]) -> None:
    scheduled_end = _operator_trip_scheduled_end(row)
    closed_at = (scheduled_end or datetime.now(ZoneInfo("America/Mexico_City"))).isoformat()
    metadata = _meta(row)
    metadata["finalizado_programado_at"] = closed_at
    metadata["finalizado_programado_source"] = "carta_porte_fecha_fin"
    payload = {
        "defaults_json": metadata,
        "operacion_status": "cerrado",
        "closed_at": closed_at,
        "updated_at": _now_iso(),
    }
    try:
        query = sb.table(TBL_VIAJES).update(payload).eq("id", row.get("id")).eq("user_id", row.get("user_id"))
        if row.get("perfil_id"):
            query = query.eq("perfil_id", row.get("perfil_id"))
        query.execute()
    except Exception as exc:
        logger.info("No se pudo persistir cierre programado viaje=%s: %s", row.get("id"), exc)


def _operator_assigned_trip(sb: Any, acc: dict[str, Any]) -> dict[str, Any]:
    rows = (
        sb.table(TBL_VIAJES)
        .select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("chofer_id", acc.get("chofer_id"))
        .order("fecha_hora_salida", desc=True)
        .limit(25)
        .execute()
        .data
        or []
    )
    active_rows = []
    for row in rows:
        meta = _meta(row)
        bitacora = _operator_trip_bitacora(row)
        bitacora_state = _first_text(bitacora.get("estado")).upper()
        status_text = _first_text(row.get("status"), row.get("estatus"), row.get("operacion_status")).lower()
        if _first_text(row.get("status")).lower() == "eliminado":
            continue
        if bitacora_state == "FINALIZADO":
            continue
        if meta.get("eliminado_transporte_v2"):
            continue
        # Una bitácora iniciada manda sobre el horario estimado y cualquier cierre
        # administrativo: el operador conserva el viaje hasta pulsar FINALIZAR.
        if _operator_bitacora_was_started(bitacora):
            active_rows.append(row)
            continue
        if status_text in {"finalizado", "cerrado", "entregado"}:
            continue
        # Si nunca inició bitácora, la llegada de Carta Porte cierra su vista.
        if _operator_trip_expired_without_started_bitacora(row):
            _close_operator_trip_on_schedule(sb, row)
            continue
        active_rows.append(row)
    # Si hubiera otra asignación más reciente, conservar primero el viaje cuya
    # bitácora ya inició para que nunca sea desplazado antes del cierre manual.
    rows = sorted(active_rows, key=lambda item: 0 if _operator_bitacora_was_started(_operator_trip_bitacora(item)) else 1)
    if not rows:
        raise HTTPException(404, "Sin viaje asignado.")
    trip = dict(rows[0])
    trip_meta = _meta(trip)
    status = _first_text(trip.get("status"), trip.get("operacion_status")).lower()
    if trip_meta.get("source") == "portal_operador" and status in {"", "borrador", "draft", "programado"}:
        try:
            healed = (
                sb.table(TBL_VIAJES)
                .update({"status": "borrador", "operacion_status": "asignado", "updated_at": _now_iso()})
                .eq("id", trip.get("id"))
                .eq("user_id", trip.get("user_id"))
                .execute()
                .data
                or []
            )
            if healed:
                trip = dict(healed[0])
                trip_meta = _meta(trip)
        except Exception as exc:
            logger.info("No se pudo normalizar el estado del viaje operador=%s: %s", trip.get("id"), exc)
    if not trip.get("vehiculo_id"):
        chofer = acc.get("chofer") or {}
        assigned_vehicle = chofer.get("vehiculo_frecuente_id") or _meta(chofer).get("vehiculo_frecuente_id") or _meta(chofer).get("vehiculo_asignado_id")
        if assigned_vehicle:
            trip["vehiculo_id"] = assigned_vehicle
            trip_meta["vehiculo_default_operador_id"] = assigned_vehicle
            try:
                healed = (
                    sb.table(TBL_VIAJES)
                    .update({"vehiculo_id": assigned_vehicle, "defaults_json": trip_meta, "updated_at": _now_iso()})
                    .eq("id", trip.get("id"))
                    .eq("user_id", trip.get("user_id"))
                    .execute()
                    .data
                    or []
                )
                if healed:
                    trip = dict(healed[0])
            except Exception as exc:
                logger.info("No se pudo persistir vehículo frecuente viaje=%s: %s", trip.get("id"), exc)
    return trip


def _operator_trip_by_id(sb: Any, acc: dict[str, Any], viaje_id: int) -> dict[str, Any]:
    rows = (
        sb.table(TBL_VIAJES)
        .select("*")
        .eq("id", viaje_id)
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("chofer_id", acc.get("chofer_id"))
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        raise HTTPException(404, "Viaje no encontrado para este operador.")
    return dict(rows[0])


def _operator_trip_catalog_row(sb: Any, table: str, row_id: Any, acc: dict[str, Any]) -> dict[str, Any]:
    if not row_id:
        return {}
    rows = (
        sb.table(table)
        .select("*")
        .eq("id", row_id)
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .limit(1)
        .execute()
        .data
        or []
    )
    return dict(rows[0]) if rows else {}


def _operator_cfdi_row(sb: Any, acc: dict[str, Any], trip: dict[str, Any]) -> dict[str, Any]:
    rows = (
        sb.table(TBL_CFDI)
        .select("id,viaje_id,uuid_sat,id_ccp,xml_content,pdf_url,status,fecha_timbrado")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("viaje_id", trip.get("id"))
        .eq("status", "Vigente")
        .eq("tipo_cfdi", "T")
        .order("fecha_timbrado", desc=True)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        raise HTTPException(404, "Este viaje todavía no tiene Carta Porte timbrada.")
    return dict(rows[0])


def _operator_carta_porte_links(stamped: dict[str, Any] | None = None) -> dict[str, str]:
    return {
        "pdf_url": "/api/tr-v2/operator/carta-porte/pdf",
        "pdf_download_url": "/api/tr-v2/operator/carta-porte/pdf?download=true",
        "xml_url": "",
        "xml_download_url": "",
        "pac_pdf_url": _first_text((stamped or {}).get("pdf_url")),
    }


def _operator_carta_porte_payload(
    sb: Any,
    acc: dict[str, Any],
    trip: dict[str, Any],
    stamped: dict[str, Any] | None = None,
) -> dict[str, Any]:
    uuid = _first_text(
        (stamped or {}).get("uuid_sat"),
        (stamped or {}).get("uuid_cfdi"),
        trip.get("uuid_cfdi"),
        _meta(trip).get("uuid_carta_porte"),
        _meta(trip).get("cfdi_uuid"),
    )
    if not stamped and uuid:
        try:
            stamped = _operator_cfdi_row(sb, acc, trip)
        except HTTPException:
            stamped = {}
    return {
        "uuid_sat": uuid or _first_text((stamped or {}).get("uuid_sat")),
        "uuid_cfdi": uuid or _first_text((stamped or {}).get("uuid_sat")),
        "id_ccp": _first_text((stamped or {}).get("id_ccp"), trip.get("id_ccp"), _meta(trip).get("id_ccp")),
        "fecha_timbrado": _first_text((stamped or {}).get("fecha_timbrado"), _meta(trip).get("fecha_timbrado")),
        **_operator_carta_porte_links(stamped),
    }


def _route_provider_match_score(route: dict[str, Any], origin: dict[str, Any], detected: dict[str, Any]) -> int:
    meta = _meta(route)
    origin_meta = _meta(origin)
    score = 0
    provider_rfc = _normalize_rfc_value(_first_text(detected.get("proveedor_rfc"), detected.get("emisor_rfc")))
    route_rfc = _normalize_rfc_value(_first_text(route.get("rfc_origen"), meta.get("rfc_origen"), origin.get("rfc"), origin_meta.get("rfc")))
    if provider_rfc and route_rfc and provider_rfc == route_rfc:
        score += 100
    provider_permiso = _normalize_permiso_value(_first_text(detected.get("proveedor_permiso"), detected.get("permiso")))
    route_permiso = _normalize_permiso_value(_first_text(route.get("permiso_cre"), meta.get("permiso_cre"), origin.get("permiso_cre"), origin_meta.get("permiso_cre")))
    if provider_permiso and route_permiso and provider_permiso == route_permiso:
        score += 80
    provider_text = _normalize_match_text(_first_text(detected.get("proveedor_nombre"), detected.get("emisor_nombre")))
    route_text = _normalize_match_text(" ".join(str(value or "") for value in [
        route.get("nombre"),
        route.get("origen"),
        route.get("nombre_origen"),
        meta.get("nombre_origen"),
        meta.get("origen_nombre"),
        origin.get("nombre"),
        origin.get("proveedor_nombre"),
        origin_meta.get("nombre"),
        origin_meta.get("proveedor_nombre"),
    ]))
    if provider_text and route_text and (provider_text in route_text or route_text in provider_text):
        score += 50
    provider_tokens = {token for token in provider_text.split() if len(token) >= 4}
    route_tokens = {token for token in route_text.split() if len(token) >= 4}
    score += len(provider_tokens & route_tokens) * 25
    return score


def _operator_prepare_trip(sb: Any, acc: dict[str, Any], detected: dict[str, Any]) -> dict[str, Any]:
    provider_rfc = _normalize_rfc_value(_first_text(detected.get("proveedor_rfc"), detected.get("emisor_rfc")))
    client_rfc = _normalize_rfc_value(_first_text(detected.get("cliente_rfc"), detected.get("receptor_rfc")))
    product_key = _first_text(detected.get("clave_sat"), detected.get("clave_producto"))

    client_rows = (
        sb.table(TBL_CLIENTES).select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("activo", True)
        .execute().data or []
    )
    client, client_match = _resolve_client_match(client_rows, {
        **detected,
        "cliente_rfc": client_rfc,
    })

    product_rows = (
        sb.table(TBL_PRODUCTOS).select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("activo", True)
        .execute().data or []
    )
    product, product_match = _resolve_product_match(product_rows, {
        **detected,
        "clave_sat": product_key,
    })

    destination_rows = (
        sb.table(TBL_DESTINOS).select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("activo", True)
        .execute().data or []
    )
    destination_ids = {
        int(row.get("id")) for row in destination_rows
        if client.get("id") and int(row.get("cliente_id") or 0) == int(client.get("id"))
    }
    if not destination_ids and client:
        client_text = _normalize_match_text(_first_text(client.get("nombre"), detected.get("cliente_nombre"), detected.get("receptor_nombre")))
        client_tokens = {token for token in client_text.split() if len(token) >= 3}
        client_cp = _first_text(client.get("cp"), detected.get("cp_receptor"))
        for row in destination_rows:
            row_norm = _normalize_catalog_row("destinos", row)
            dest_text = _normalize_match_text(_first_text(row_norm.get("nombre"), row_norm.get("cliente_nombre")))
            dest_tokens = {token for token in dest_text.split() if len(token) >= 3}
            if (
                (_normalize_rfc_value(row_norm.get("rfc")) and _normalize_rfc_value(row_norm.get("rfc")) == client_rfc)
                or (client_cp and _first_text(row_norm.get("cp")) == client_cp)
                or (client_tokens and dest_tokens and client_tokens & dest_tokens)
            ):
                destination_ids.add(int(row_norm.get("id") or 0))
    origin_rows = (
        sb.table(TBL_ORIGENES).select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("activo", True)
        .execute().data or []
    )
    origins_by_id = {int(row.get("id") or 0): _normalize_catalog_row("origenes", row) for row in origin_rows}
    route_rows = (
        sb.table(TBL_RUTAS).select("*")
        .eq("user_id", acc.get("user_id"))
        .eq("perfil_id", acc.get("perfil_id"))
        .eq("activo", True)
        .execute().data or []
    )
    expanded_routes = [_stamp_expand_route_locations(sb, acc.get("user_id"), acc.get("perfil_id"), row) for row in route_rows]
    routes = [row for row in expanded_routes if int(row.get("destino_id") or 0) in destination_ids]
    if not routes and len(route_rows) == 1:
        routes = expanded_routes
    routes = sorted(
        routes,
        key=lambda row: _route_provider_match_score(row, origins_by_id.get(int(row.get("origen_id") or 0), {}), detected),
        reverse=True,
    )
    suggested_route = routes[0] if routes else {}

    vehicle_id = acc.get("vehiculo_id") or (acc.get("chofer") or {}).get("vehiculo_frecuente_id")
    vehicle = _operator_trip_catalog_row(sb, TBL_VEHICULOS, vehicle_id, acc)
    errors: list[str] = []
    if not client:
        errors.append(f"No se encontró el cliente con RFC {client_rfc or 'detectado'} en Catálogos.")
    if not product:
        errors.append(f"No se encontró el producto {product_key or 'detectado'} en Catálogos.")
    if not routes:
        errors.append("No hay una ruta configurada para el cliente detectado.")
    if not vehicle:
        errors.append("El operador no tiene vehículo asignado.")
    if _num(detected.get("cantidad_litros") or detected.get("litros")) <= 0:
        errors.append("La factura no contiene litros válidos.")
    if _num(detected.get("peso_kg") or detected.get("kilos")) <= 0:
        errors.append("La factura no contiene kilos válidos.")
    return {
        "detected": detected,
        "client": client,
        "product": product,
        "vehicle": vehicle,
        "routes": routes,
        "suggested_route_id": suggested_route.get("id"),
        "provider_rfc": provider_rfc,
        "client_match": client_match,
        "product_match": product_match,
        "errors": errors,
        "ready": not errors,
    }


def _safe_storage_filename(filename: str) -> str:
    base = (filename or "factura-carga.pdf").strip().replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return base or "factura-carga.pdf"


def _factura_carga_metadata(
    *,
    sb: Any,
    uid: str,
    pid: Optional[int],
    viaje_id: int,
    filename: str,
    content_type: str,
    content: bytes,
    uploaded_by: Any,
) -> dict[str, Any]:
    safe_name = _safe_storage_filename(filename)
    mime = content_type or ("application/xml" if safe_name.lower().endswith(".xml") else "application/pdf")
    factura = {
        "nombre": filename or safe_name,
        "content_type": mime,
        "size_bytes": len(content or b""),
        "uploaded_at": _now_iso(),
        "uploaded_by": uploaded_by,
        "storage_bucket": "",
        "storage_path": "",
        "url": f"/api/tr-v2/viajes/{viaje_id}/factura-carga",
        "download_url": f"/api/tr-v2/viajes/{viaje_id}/factura-carga?download=true",
        "operator_url": "/api/tr-v2/operator/factura/pdf",
        "operator_download_url": "/api/tr-v2/operator/factura/pdf?download=true",
    }
    if content:
        path = f"{uid}/{pid or 'sin-perfil'}/{viaje_id}/factura-carga/{secrets.token_hex(6)}-{safe_name}"
        storage_error: Exception | None = None
        for bucket in ("transport-documents", DOCUMENT_BUCKET):
            try:
                sb.storage.from_(bucket).upload(path, content, {"content-type": mime, "upsert": "true"})
                factura["storage_bucket"] = bucket
                factura["storage_path"] = path
                storage_error = None
                break
            except Exception as exc:
                storage_error = exc
        if storage_error:
            logger.info("Factura carga sin Storage; se guarda respaldo inline viaje=%s: %s", viaje_id, storage_error)
            factura["data_url"] = f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"
    return factura


def _sync_factura_carga_to_trip(sb: Any, trip: dict[str, Any], factura: dict[str, Any]) -> dict[str, Any]:
    metadata = _meta(trip)
    metadata["factura_operador"] = factura
    metadata["factura_carga"] = factura
    metadata["factura_carga_nombre"] = factura.get("nombre") or ""
    base_update = {"defaults_json": metadata}
    update = {**base_update, "documentos_status": "registrado", "updated_at": _now_iso()}
    optional_url = factura.get("url") or factura.get("data_url") or ""
    payloads = [
        {**update, "factura_carga_pdf_url": optional_url},
        update,
        {**base_update, "updated_at": _now_iso()},
        base_update,
    ]
    updated: list[dict[str, Any]] = []
    for payload in payloads:
        pending = dict(payload)
        removed: set[str] = set()
        while True:
            try:
                updated = (
                    sb.table(TBL_VIAJES)
                    .update(pending)
                    .eq("id", trip.get("id"))
                    .eq("user_id", trip.get("user_id"))
                    .execute()
                    .data
                    or []
                )
                return updated[0] if updated else {**trip, "defaults_json": metadata, "metadata": metadata}
            except Exception as exc:
                column = _missing_column_from_error(exc)
                if column and column in pending and column not in removed:
                    logger.info("Transporte v2 omitió columna no migrada %s.%s al sincronizar factura.", TBL_VIAJES, column)
                    removed.add(column)
                    pending.pop(column, None)
                    continue
                logger.info("No se pudo sincronizar factura carga con payload %s viaje=%s: %s", sorted(payload.keys()), trip.get("id"), exc)
                break
    logger.warning("Viaje operador creado sin sincronizar metadata de factura viaje=%s", trip.get("id"))
    return updated[0] if updated else {**trip, "defaults_json": metadata, "metadata": metadata}


def _insert_factura_carga_document(
    sb: Any,
    trip: dict[str, Any],
    factura: dict[str, Any],
    detected: Optional[dict[str, Any]] = None,
) -> None:
    try:
        sb.table(TBL_DOCUMENTOS).insert({
            "user_id": trip.get("user_id"),
            "perfil_id": trip.get("perfil_id"),
            "viaje_id": trip.get("id"),
            "tipo": "factura_carga_pdf",
            "nombre": factura.get("nombre") or "Factura carga",
            "storage_bucket": factura.get("storage_bucket") or "",
            "storage_path": factura.get("storage_path") or "",
            "mime_type": factura.get("content_type") or "application/pdf",
            "size_bytes": int(factura.get("size_bytes") or 0),
            "uuid_sat": _first_text((detected or {}).get("uuid")),
            "status": "vigente",
            "metadata": {"source": "portal_operador", "factura_carga": factura, "detected": detected or {}},
            "created_by": str(factura.get("uploaded_by") or ""),
        }).execute()
    except Exception as exc:
        logger.info("No se pudo registrar tr_viaje_documentos factura carga viaje=%s: %s", trip.get("id"), exc)


def _operator_create_trip(
    sb: Any,
    acc: dict[str, Any],
    detected: dict[str, Any],
    route_id: int,
    *,
    invoice_filename: str = "",
    invoice_content_type: str = "",
    invoice_content: bytes = b"",
    invoice_sha256: str = "",
) -> dict[str, Any]:
    pretrip = _parse_json_value(acc.get("pretrip_json"), {})
    if _first_text(pretrip.get("estado")).upper() == "FINALIZADO_SIN_CARGA":
        raise HTTPException(409, "Este recorrido fue finalizado sin carga. Inicia otro recorrido antes de crear un viaje.")
    if invoice_sha256:
        recent: list[dict[str, Any]] = []
        try:
            recent = (
                sb.table(TBL_VIAJES)
                .select("*")
                .eq("user_id", acc.get("user_id"))
                .eq("perfil_id", acc.get("perfil_id"))
                .eq("chofer_id", acc.get("chofer_id"))
                .order("created_at", desc=True)
                .limit(20)
                .execute()
                .data
                or []
            )
        except Exception as exc:
            logger.info("Se omitió revisión de duplicado operador antes de crear viaje: %s", exc)
        duplicate = next(
            (
                row for row in recent
                if _meta(row).get("source") == "portal_operador"
                and _first_text(_meta(row).get("factura_sha256")) == invoice_sha256
                and _first_text(row.get("status")).lower() != "eliminado"
            ),
            None,
        )
        if duplicate:
            return dict(duplicate)
    prepared = _operator_prepare_trip(sb, acc, detected)
    if prepared["errors"]:
        raise HTTPException(400, {"message": "No se puede crear el viaje.", "errors": prepared["errors"]})
    route = next((row for row in prepared["routes"] if int(row.get("id") or 0) == int(route_id or 0)), None)
    if not route:
        raise HTTPException(400, "Selecciona una ruta válida para el cliente detectado.")
    now = datetime.now().astimezone()
    duration = int(_num(route.get("duracion_estimada_min")) or 0)
    arrival = now + timedelta(minutes=duration)
    client = prepared["client"]
    product = prepared["product"]
    vehicle = _stamp_expand_vehicle_trailers(sb, acc.get("user_id"), acc.get("perfil_id"), prepared["vehicle"])
    liters = _num(detected.get("cantidad_litros") or detected.get("litros"))
    kilos = _num(detected.get("peso_kg") or detected.get("kilos"))
    factura_subtotal = _num(detected.get("subtotal"))
    factura_iva = _num(detected.get("iva"))
    factura_total = _num(detected.get("total"))
    valor_mercancia = factura_total or factura_subtotal
    product_name = _first_text(product.get("nombre"), detected.get("producto"))
    permiso_operacion = _resolve_trip_transport_permit(
        sb,
        acc.get("user_id"),
        acc.get("perfil_id"),
        _first_text(product.get("tipo_producto"), product.get("descripcion"), product_name),
        requested_number=_first_text(detected.get("permiso_transportista"), detected.get("num_permiso_cne")),
    )
    permiso_operacion_id = int(_num(permiso_operacion.get("id")) or 0)
    num_permiso_cne = _first_text(permiso_operacion.get("permiso_cre"))
    pretrip_events = pretrip.get("eventos") if isinstance(pretrip.get("eventos"), list) else []
    bitacora = {}
    if pretrip_events:
        transferred_at = _now_iso()
        bitacora = {
            "estado": "EN_CURSO",
            "etapa": "TRASLADO_CON_CARGA",
            "eventos": [
                *pretrip_events,
                {
                    "accion": "LLEGADA_CARGA",
                    "estado": "EN_CURSO",
                    "etapa": "TRASLADO_CON_CARGA",
                    "nota": "Factura recibida; inicia el tramo con carga.",
                    "created_at": transferred_at,
                    "operador_id": acc.get("chofer_id"),
                },
            ],
        }
    metadata = {
        "source": "portal_operador",
        "cliente_id": client.get("id"),
        "cliente_nombre": client.get("nombre"),
        "operador_nombre": (acc.get("chofer") or {}).get("nombre"),
        "vehiculo_alias": _first_text(vehicle.get("numero_economico"), vehicle.get("alias"), vehicle.get("placas")),
        "placas": _first_text(vehicle.get("placas")),
        "remolque_id": vehicle.get("remolque_id") or _meta(vehicle).get("remolque_id"),
        "remolque_placas": _first_text(vehicle.get("remolque_placas"), _meta(vehicle).get("remolque_placas")),
        "remolque_subtipo": _first_text(vehicle.get("remolque_subtipo"), _meta(vehicle).get("remolque_subtipo")),
        "remolque2_id": vehicle.get("remolque2_id") or _meta(vehicle).get("remolque2_id"),
        "remolque2_placas": _first_text(vehicle.get("remolque2_placas"), _meta(vehicle).get("remolque2_placas")),
        "remolque2_subtipo": _first_text(vehicle.get("remolque2_subtipo"), _meta(vehicle).get("remolque2_subtipo")),
        "producto": product_name,
        "producto_descripcion": product_name,
        "permiso_operacion_id": permiso_operacion_id,
        "num_permiso_cne": num_permiso_cne,
        "familia_producto": transport_product_family(_first_text(product.get("tipo_producto"), product_name)),
        "peso_kg": kilos,
        "subtotal": factura_subtotal,
        "iva": factura_iva,
        "total": factura_total,
        "valor_mercancia": valor_mercancia,
        "proveedor_nombre": _first_text(detected.get("proveedor_nombre"), detected.get("emisor_nombre")),
        "proveedor_rfc": prepared["provider_rfc"],
        "proveedor_permiso": _first_text(detected.get("permiso"), detected.get("proveedor_permiso")),
        "factura_sha256": invoice_sha256,
        "documento_detectado": detected,
    }
    if bitacora:
        metadata["bitacora_operador"] = bitacora
        metadata["pretrip_transferido_at"] = _now_iso()
    row = {
        "user_id": acc.get("user_id"),
        "perfil_id": acc.get("perfil_id"),
        "cliente_id": client.get("id"),
        "chofer_id": acc.get("chofer_id"),
        "operador_id": acc.get("chofer_id"),
        "vehiculo_id": vehicle.get("id"),
        "ruta_id": route.get("id"),
        "origen_id": route.get("origen_id"),
        "proveedor_id": route.get("proveedor_id"),
        "destino_id": route.get("destino_id"),
        "producto_operacion_id": product.get("id"),
        "permiso_operacion_id": permiso_operacion_id,
        "num_permiso_cne": num_permiso_cne,
        "producto_id": product.get("id"),
        "cp_origen": route.get("cp_origen") or "",
        "nombre_origen": route.get("nombre_origen") or "",
        "origen": route.get("nombre_origen") or "",
        "cp_destino": route.get("cp_destino") or client.get("cp") or "",
        "nombre_destino": route.get("nombre_destino") or client.get("nombre") or "",
        "destino": route.get("nombre_destino") or client.get("nombre") or "",
        "fecha_hora_salida": now.isoformat(timespec="minutes"),
        "fecha_hora_llegada": arrival.isoformat(timespec="minutes"),
        "fecha_salida": now.isoformat(timespec="minutes"),
        "fecha_llegada_estimada": arrival.isoformat(timespec="minutes"),
        "productos_json": json.dumps([{
            "producto_id": product.get("id"), "descripcion": product_name,
            "clave_producto": _first_text(product.get("clave_producto"), product.get("clave_prodserv_cfdi")),
            "unidad": _first_text(product.get("unidad"), "LTR"),
            "cantidad_litros": liters, "peso_kg": kilos,
            "valor_mercancia": valor_mercancia,
            "material_peligroso": bool(product.get("material_peligroso")),
            "clave_material_peligroso": _first_text(product.get("cve_material_peligroso")),
            "embalaje": _first_text(product.get("embalaje")),
        }], ensure_ascii=False),
        "volumen_total_litros": liters,
        "volumen_litros": liters,
        "peso_kg": kilos,
        "tipo_cfdi": "T",
        "rfc_receptor": client.get("rfc") or "",
        "nombre_receptor": client.get("nombre") or "",
        "cp_receptor": client.get("cp") or "",
        "uso_cfdi": "S01",
        "regimen_fiscal_receptor": client.get("regimen_fiscal") or "601",
        "distancia_km": _num(route.get("distancia_km")),
        "duracion_estimada_min": duration,
        "status": "borrador",
        "estatus": "asignado",
        "operacion_status": "asignado",
        "carta_porte_status": "pendiente",
        "factura_status": "pendiente",
        "liquidacion_status": "pendiente",
        "documentos_status": "pendiente",
        "defaults_json": metadata,
        "metadata": metadata,
        "updated_at": _now_iso(),
    }
    try:
        inserted = _insert_table_row_tolerant(sb, TBL_VIAJES, row)
    except Exception as exc:
        logger.exception("No se pudo crear viaje operador")
        raise HTTPException(500, f"No se pudo crear el viaje del operador: {exc}")
    if not inserted:
        raise HTTPException(500, "No se pudo crear el viaje del operador.")
    trip = dict(inserted[0])
    if invoice_content:
        try:
            factura = _factura_carga_metadata(
                sb=sb,
                uid=acc.get("user_id"),
                pid=acc.get("perfil_id"),
                viaje_id=int(trip.get("id")),
                filename=invoice_filename,
                content_type=invoice_content_type,
                content=invoice_content,
                uploaded_by=acc.get("chofer_id"),
            )
            trip = _sync_factura_carga_to_trip(sb, trip, factura)
            _insert_factura_carga_document(sb, trip, factura, detected)
        except Exception as exc:
            logger.warning("Viaje operador creado, pero no se pudo adjuntar factura viaje=%s: %s", trip.get("id"), exc)
    return trip


def _clear_operator_pretrip(sb: Any, acc: dict[str, Any]) -> None:
    if not _parse_json_value(acc.get("pretrip_json"), {}).get("eventos"):
        return
    try:
        sb.table(TBL_OPERADOR_ACCESOS).update({
            "pretrip_json": {},
            "updated_at": _now_iso(),
        }).eq("id", acc.get("id")).execute()
        acc["pretrip_json"] = {}
    except Exception as exc:
        logger.warning("No se pudo limpiar prebitácora transferida acceso=%s: %s", acc.get("id"), exc)


def _update_operator_trip_metadata(sb: Any, trip: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    payloads = [
        {"defaults_json": metadata, "metadata": metadata, "updated_at": _now_iso()},
        {"defaults_json": metadata, "updated_at": _now_iso()},
        {"defaults_json": metadata},
    ]
    updated: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for payload in payloads:
        try:
            updated = (
                sb.table(TBL_VIAJES)
                .update(payload)
                .eq("id", trip.get("id"))
                .eq("user_id", trip.get("user_id"))
                .execute()
                .data
                or []
            )
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            continue
    if last_error:
        raise last_error
    return updated[0] if updated else {**trip, "defaults_json": metadata, "metadata": metadata}


def _pdf_escape(value: Any) -> str:
    text = str(value or "")
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _simple_pdf_bytes(title: str, lines: list[str]) -> bytes:
    y = 760
    stream_lines = ["BT", "/F1 14 Tf", f"50 {y} Td", f"({_pdf_escape(title)}) Tj"]
    y_step = 16
    stream_lines.append("/F1 10 Tf")
    for line in lines[:42]:
        stream_lines.append(f"0 -{y_step} Td")
        stream_lines.append(f"({_pdf_escape(line)}) Tj")
    stream_lines.append("ET")
    stream = "\n".join(stream_lines).encode("latin-1", "replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode("ascii"))
        pdf.extend(obj)
        pdf.extend(b"\nendobj\n")
    xref_at = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii")
    )
    return bytes(pdf)


def _format_mx_datetime(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        local = parsed.astimezone(ZoneInfo("America/Mexico_City"))
        return local.strftime("%d/%m/%Y %I:%M %p").replace("AM", "a.m.").replace("PM", "p.m.")
    except Exception:
        return text


def _operator_trip_quantity_summary(trip: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(trip)
    product = _first_product(trip)
    producto = _first_text(
        trip.get("producto_descripcion"),
        trip.get("producto"),
        product.get("descripcion"),
        product.get("nombre"),
        product.get("producto"),
        meta.get("producto_descripcion"),
        meta.get("producto"),
    )
    litros = _num(
        trip.get("volumen_litros")
        or trip.get("volumen_total_litros")
        or product.get("cantidad_litros")
        or product.get("volumen_litros")
        or product.get("litros")
        or meta.get("volumen_litros")
        or meta.get("volumen_total_litros")
        or meta.get("litros")
    )
    kilos = _num(
        trip.get("peso_kg")
        or trip.get("peso_total_kg")
        or product.get("peso_kg")
        or product.get("peso_total_kg")
        or product.get("peso_total")
        or product.get("kilos")
        or meta.get("peso_kg")
        or meta.get("peso_total_kg")
        or meta.get("peso_total")
        or meta.get("kilos")
    )
    return {"producto": producto, "litros": litros, "kilos": kilos}


def _operator_event_location_text(event: dict[str, Any]) -> str:
    location = event.get("ubicacion") if isinstance(event.get("ubicacion"), dict) else {}
    if not location:
        return ""
    lat = location.get("lat")
    lng = location.get("lng")
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except Exception:
        return ""
    acc = _num(location.get("accuracy_m"))
    suffix = f" ±{acc:.0f} m" if acc else ""
    return f"{lat_f:.5f}, {lng_f:.5f}{suffix}"


def _operator_dashboard_elapsed(value: Any, now: Optional[datetime] = None) -> str:
    text = _first_text(value)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("America/Mexico_City"))
        current = now or datetime.now(ZoneInfo("America/Mexico_City"))
        seconds = max(0, int((current - parsed.astimezone(current.tzinfo)).total_seconds()))
    except Exception:
        return ""
    minutes = seconds // 60
    hours = minutes // 60
    days = hours // 24
    if days:
        return f"{days} d {hours % 24} h"
    if hours:
        return f"{hours} h {minutes % 60} min"
    return f"{minutes} min"


def _operator_dashboard_event_time(value: Any) -> str:
    return _format_mx_datetime(value) if _first_text(value) else ""


def _operator_bitacora_pdf_bytes(trip: dict[str, Any], acc: dict[str, Any], bitacora: dict[str, Any]) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except Exception:
        lines = [
            "GE Control - Bitacora Transporte",
            f"Viaje: #{trip.get('id') or ''}",
            f"Operador: {(acc.get('chofer') or {}).get('nombre') or ''}",
            f"Origen: {_first_text(trip.get('origen'), trip.get('nombre_origen'), _meta(trip).get('origen_sugerido'))}",
            f"Destino: {_first_text(trip.get('destino'), trip.get('nombre_destino'), _meta(trip).get('destino_sugerido'))}",
            f"Estado bitacora: {_first_text(bitacora.get('estado'), 'SIN_INICIAR')}",
            "",
            "Historial:",
        ]
        for event in bitacora.get("eventos", []):
            lines.append(f"- {_format_mx_datetime(event.get('created_at'))} {event.get('accion')} {event.get('nota') or ''}".strip())
        return _simple_pdf_bytes("Bitacora Transporte", lines)

    meta = _meta(trip)
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter, leftMargin=0.55 * inch, rightMargin=0.55 * inch, topMargin=0.42 * inch, bottomMargin=0.45 * inch, title="Bitacora Transporte")
    styles = getSampleStyleSheet()
    accent = colors.HexColor("#6B7280")
    title_color = colors.HexColor("#4B5563")
    line = colors.HexColor("#DED7CE")
    cream = colors.HexColor("#F8F6F2")
    ink = colors.HexColor("#1F2933")
    muted = colors.HexColor("#67717D")
    styles.add(ParagraphStyle(name="BitTitle", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=title_color, alignment=TA_CENTER))
    styles.add(ParagraphStyle(name="BitMeta", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=10, textColor=muted, alignment=TA_CENTER))
    styles.add(ParagraphStyle(name="BitHead", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.8, leading=10.2, textColor=colors.white))
    styles.add(ParagraphStyle(name="BitLabel", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.2, leading=8.6, textColor=muted))
    styles.add(ParagraphStyle(name="BitValue", parent=styles["Normal"], fontName="Helvetica", fontSize=8.4, leading=10, textColor=ink))
    styles.add(ParagraphStyle(name="BitValueBold", parent=styles["BitValue"], fontName="Helvetica-Bold"))

    def p(value: Any, style: str = "BitValue"):
        return Paragraph(xml_escape(str(value or "")), styles[style])

    def card(title: str, rows: list[tuple[str, Any]], width: float):
        data = [[Paragraph(title, styles["BitHead"]), ""]]
        data += [[Paragraph(label.upper(), styles["BitLabel"]), p(value)] for label, value in rows]
        table = Table(data, colWidths=[1.05 * inch, (width - 1.05) * inch])
        table.setStyle(TableStyle([
            ("SPAN", (0, 0), (-1, 0)),
            ("BACKGROUND", (0, 0), (-1, 0), accent),
            ("BOX", (0, 0), (-1, -1), 0.45, line),
            ("GRID", (0, 1), (-1, -1), 0.18, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return table

    operador = (acc.get("chofer") or {}).get("nombre") or meta.get("operador_nombre") or trip.get("operador_nombre") or ""
    vehiculo = _first_text(meta.get("vehiculo_alias"), trip.get("vehiculo_alias"), trip.get("placas"), meta.get("placas"))
    placas = _first_text(meta.get("placas"), trip.get("placas"))
    remolque = _first_text(meta.get("remolque_placas"), trip.get("remolque_placas"))
    origen = _first_text(trip.get("origen"), trip.get("nombre_origen"), meta.get("origen_sugerido"), meta.get("origen"))
    destino = _first_text(trip.get("destino"), trip.get("nombre_destino"), meta.get("destino_sugerido"), meta.get("destino"))
    quantity = _operator_trip_quantity_summary(trip)
    producto = quantity["producto"]
    litros = quantity["litros"]
    kilos = quantity["kilos"]
    chofer = acc.get("chofer") or {}
    tipo_licencia = _first_text(chofer.get("tipo_licencia"), meta.get("operador_tipo_licencia"), meta.get("tipo_licencia"))
    vigencia_licencia = _first_text(chofer.get("vencimiento_licencia"), chofer.get("vigencia_licencia"), meta.get("operador_vencimiento_licencia"), meta.get("vencimiento_licencia"))

    story = [
        Paragraph("BITACORA DE VIAJE", styles["BitTitle"]),
        Paragraph(f"GE Control Transporte · Viaje #{trip.get('id') or ''} · Estado: {_first_text(bitacora.get('estado'), 'SIN_INICIAR')}", styles["BitMeta"]),
        Spacer(1, 10),
        Table([[
            card("Viaje", [("Origen", origen), ("Destino", destino), ("Producto", producto), ("Litros", f"{litros:,.2f} L" if litros else "No capturado"), ("Kilos", f"{kilos:,.2f} kg" if kilos else "No capturado")], 3.55),
            "",
            card("Operador y unidad", [("Operador", operador), ("Licencia", _first_text(chofer.get("licencia"), meta.get("operador_licencia"), "No capturado")), ("Tipo licencia", tipo_licencia or "No capturado"), ("Vigencia licencia", _format_mx_datetime(vigencia_licencia) if vigencia_licencia else "No capturado"), ("Vehiculo", vehiculo), ("Placas", placas), ("Remolque", remolque or "No capturado"), ("Salida", _format_mx_datetime(trip.get("fecha_salida") or trip.get("fecha_hora_salida")))], 3.55),
        ]], colWidths=[3.55 * inch, 0.20 * inch, 3.55 * inch]),
        Spacer(1, 12),
    ]
    history_rows = [[Paragraph("FECHA/HORA", styles["BitHead"]), Paragraph("ACCION", styles["BitHead"]), Paragraph("DESCRIPCION", styles["BitHead"]), Paragraph("LOCALIZACION", styles["BitHead"])]]
    events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
    for event in events:
        history_rows.append([
            p(_format_mx_datetime(event.get("created_at"))),
            p(event.get("accion"), "BitValueBold"),
            p(_first_text(event.get("nota"), event.get("estado"), "")),
            p(_operator_event_location_text(event)),
        ])
    if len(history_rows) == 1:
        history_rows.append([p("Sin registros"), p(""), p(""), p("")])
    history = Table(history_rows, colWidths=[1.45 * inch, 1.05 * inch, 3.25 * inch, 1.55 * inch], repeatRows=1)
    history.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), accent),
        ("BOX", (0, 0), (-1, -1), 0.45, line),
        ("GRID", (0, 1), (-1, -1), 0.18, line),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, cream]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(history)
    doc.build(story)
    return buffer.getvalue()


def _is_missing_table_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        "does not exist" in text
        or "relation" in text and "not found" in text
        or "pgrst205" in text
        or "schema cache" in text
    )


def _missing_schema_payload(table_name: str) -> dict[str, Any]:
    return {
        "ok": False,
        "needs_schema": True,
        "table": table_name,
        "message": (
            f"Tabla {table_name} no encontrada. Ejecuta el SQL no destructivo "
            "de docs/transporte_v2_schema.sql antes de usar esta función."
        ),
        "items": [],
    }


def _parse_json_value(value: Any, fallback: Any = None) -> Any:
    if value is None:
        return fallback if fallback is not None else {}
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return fallback if fallback is not None else {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return fallback if fallback is not None else {}
    return fallback if fallback is not None else {}


def _require_profile_if_present(uid: str, token: str, perfil_id: Optional[int]) -> None:
    if not perfil_id:
        raise HTTPException(400, "Selecciona una empresa activa antes de continuar.")
    require_profile_access(uid, MODULO, perfil_id, access_token=token)


TRV2_CLEARABLE_EMPTY_FIELDS = {"email", "email_facturacion", "permiso_cre"}


def _clean_payload(data: dict[str, Any], allowed: list[str], defaults: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    cleaned: dict[str, Any] = dict(defaults or {})
    for key in allowed:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str):
            value = value.strip()
            if value == "" and key not in TRV2_CLEARABLE_EMPTY_FIELDS:
                continue
        cleaned[key] = value
    return cleaned


def _expand_client_contact_metadata(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    email_was_cleared = any(key in expanded and not str(expanded.get(key) or "").strip() for key in ("email", "email_facturacion"))
    if email_was_cleared:
        expanded["email_facturacion"] = ""
        expanded["email"] = ""
        metadata["email_facturacion"] = ""
        metadata["email"] = ""
        expanded["metadata"] = metadata
        email = ""
    else:
        email = _first_text(expanded.get("email_facturacion"), expanded.get("email"), metadata.get("email_facturacion"), metadata.get("email"))
    if email:
        expanded["email_facturacion"] = email
        expanded["email"] = _first_text(expanded.get("email"), email)
        metadata["email_facturacion"] = email
        metadata["email"] = email
    metodo_pago = _first_text(expanded.get("metodo_pago_default"), metadata.get("metodo_pago_default"), metadata.get("metodo_pago"), "PUE").upper()
    forma_pago = _first_text(expanded.get("forma_pago_default"), metadata.get("forma_pago_default"), metadata.get("forma_pago"), "03")
    if metodo_pago not in {"PUE", "PPD"}:
        raise HTTPException(400, "Método de pago de flete inválido. Usa PUE o PPD.")
    if not re.fullmatch(r"\d{2}", forma_pago):
        raise HTTPException(400, "Forma de pago de flete inválida. Usa clave SAT de 2 dígitos.")
    expanded["metodo_pago_default"] = metodo_pago
    expanded["forma_pago_default"] = forma_pago
    metadata["metodo_pago_default"] = metodo_pago
    metadata["forma_pago_default"] = forma_pago
    if metadata:
        expanded["metadata"] = metadata
    return expanded


def _expand_vehicle_aliases(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    alias = _first_text(expanded.get("alias"), expanded.get("numero_economico"), expanded.get("unidad"))
    if alias:
        expanded["alias"] = alias
        expanded["numero_economico"] = _first_text(expanded.get("numero_economico"), alias)
    vin = _first_text(expanded.get("vin"), expanded.get("vin_niv"), expanded.get("niv"))
    if vin:
        expanded["vin"] = vin
        expanded["vin_niv"] = _first_text(expanded.get("vin_niv"), vin)
    motor = _first_text(expanded.get("numero_motor"), expanded.get("motor"))
    if motor:
        expanded["numero_motor"] = motor
        expanded["motor"] = _first_text(expanded.get("motor"), motor)
    config = _first_text(expanded.get("config_vehicular"), expanded.get("configuracion_vehicular"))
    if config:
        expanded["config_vehicular"] = config
    aseguradora = _first_text(expanded.get("aseguradora_rc"), expanded.get("aseguradora"))
    if aseguradora:
        expanded["aseguradora"] = aseguradora
    poliza = _first_text(expanded.get("poliza_rc"), expanded.get("poliza_seguro"))
    if poliza:
        expanded["poliza_seguro"] = poliza
    for key in (
        "alias", "numero_economico", "unidad", "placas", "modelo", "anio",
        "vin", "vin_niv", "niv", "numero_motor", "motor",
        "config_vehicular", "configuracion_vehicular", "permiso_sct", "id_cre",
        "num_permiso_sct", "aseguradora_rc", "aseguradora", "poliza_rc", "poliza_seguro",
        "aseguradora_medio_ambiente", "poliza_medio_ambiente",
        "peso_bruto_vehicular", "remolque_id", "remolque2_id",
    ):
        if _first_text(expanded.get(key)):
            metadata[key] = expanded.get(key)
    trailer_keys = [
        "remolque_subtipo", "remolque_placas", "remolque_numero_economico",
        "remolque_aseguradora", "remolque_poliza", "remolque_peso_bruto",
        "remolque2_subtipo", "remolque2_placas", "remolque2_numero_economico",
    ]
    trailer_data = {key: expanded.get(key) for key in trailer_keys if _first_text(expanded.get(key))}
    if trailer_data:
        metadata.update(trailer_data)
        metadata["remolques"] = [
            {
                "subtipo": trailer_data.get("remolque_subtipo", ""),
                "placas": trailer_data.get("remolque_placas", ""),
                "numero_economico": trailer_data.get("remolque_numero_economico", ""),
                "aseguradora": trailer_data.get("remolque_aseguradora", ""),
                "poliza": trailer_data.get("remolque_poliza", ""),
                "peso_bruto": trailer_data.get("remolque_peso_bruto", ""),
            },
            {
                "subtipo": trailer_data.get("remolque2_subtipo", ""),
                "placas": trailer_data.get("remolque2_placas", ""),
                "numero_economico": trailer_data.get("remolque2_numero_economico", ""),
            },
        ]
        expanded["metadata"] = metadata
    elif metadata:
        expanded["metadata"] = metadata
    return {key: value for key, value in expanded.items() if key in VEHICLE_DB_FIELDS}


def _expand_installation_metadata(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    for key in (
        "nombre", "rfc", "cp", "direccion", "tipo", "tipo_carta_porte",
        "permiso_cre", "clave_instalacion", "id_ubicacion_carta_porte",
        "estado_sat", "municipio_sat", "localidad_sat", "referencia",
        "proveedor_id", "proveedor_nombre", "cliente_id", "cliente_nombre",
    ):
        if _first_text(expanded.get(key)):
            metadata[key] = expanded.get(key)
    if metadata:
        expanded["metadata"] = metadata
    return expanded


def _coerce_installation_scope(catalogo: str, row: dict[str, Any]) -> dict[str, Any]:
    scoped = dict(row)
    metadata = _parse_json_value(scoped.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    if catalogo == "origenes":
        scoped["tipo"] = _first_text(scoped.get("tipo"), "terminal")
        scoped["tipo_carta_porte"] = "Origen"
        scoped["cliente_id"] = None
        scoped["cliente_nombre"] = ""
        for key in ("tipo", "tipo_carta_porte", "cliente_id", "cliente_nombre"):
            metadata[key] = scoped.get(key)
    elif catalogo == "destinos":
        scoped["tipo"] = _first_text(scoped.get("tipo"), "cliente")
        scoped["tipo_carta_porte"] = "Destino"
        scoped["proveedor_id"] = None
        scoped["proveedor_nombre"] = ""
        for key in ("tipo", "tipo_carta_porte", "proveedor_id", "proveedor_nombre", "permiso_cre"):
            metadata[key] = scoped.get(key)
    if metadata:
        scoped["metadata"] = metadata
    return scoped


def _expand_trailer_metadata(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    alias = _first_text(expanded.get("alias"), expanded.get("numero_economico"), expanded.get("placas"))
    if alias:
        expanded["alias"] = alias
        expanded.setdefault("numero_economico", alias)
    subtipo = _first_text(expanded.get("subtipo_remolque"), expanded.get("subtipo_remolque_sat"), expanded.get("subtipo_rem"), expanded.get("subtipo"))
    if subtipo:
        expanded["subtipo_remolque"] = subtipo
        expanded.setdefault("subtipo_remolque_sat", subtipo)
        expanded.setdefault("subtipo_rem", subtipo)
        expanded.setdefault("subtipo", subtipo)
    poliza = _first_text(expanded.get("poliza"), expanded.get("poliza_rc"), expanded.get("poliza_seguro"))
    if poliza:
        expanded["poliza"] = poliza
        expanded.setdefault("poliza_rc", poliza)
        expanded.setdefault("poliza_seguro", poliza)
    for key in (
        "alias", "numero_economico", "placas", "subtipo_remolque",
        "subtipo_remolque_sat", "subtipo_rem", "subtipo", "permiso", "aseguradora",
        "aseguradora_rc", "poliza", "poliza_rc", "poliza_seguro", "peso_bruto",
        "peso_bruto_toneladas",
    ):
        if _first_text(expanded.get(key)):
            metadata[key] = expanded.get(key)
    if metadata:
        expanded["metadata"] = metadata
    return expanded


def _expand_operator_vehicle_assignment(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    rfc = _first_text(expanded.get("rfc"), expanded.get("rfc_figura"))
    if rfc:
        expanded["rfc"] = rfc.upper().replace(" ", "")
    if "vehiculo_asignado_id" in expanded and "vehiculo_frecuente_id" not in expanded:
        expanded["vehiculo_frecuente_id"] = expanded.get("vehiculo_asignado_id")
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    for key in (
        "rfc", "rfc_figura", "tipo_licencia", "vencimiento_licencia",
        "cp", "domicilio", "estado_sat", "municipio_sat", "localidad_sat",
        "vehiculo_frecuente_id", "vehiculo_asignado_id",
    ):
        if _first_text(expanded.get(key)):
            metadata[key] = expanded.get(key)
    if "vehiculo_frecuente_id" in expanded:
        metadata["vehiculo_frecuente_id"] = expanded.get("vehiculo_frecuente_id")
        metadata["vehiculo_asignado_id"] = expanded.get("vehiculo_frecuente_id")
    if metadata:
        expanded["metadata"] = metadata
    return {key: value for key, value in expanded.items() if key in OPERATOR_DB_FIELDS}


def _expand_product_aliases(row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    nombre = _first_text(expanded.get("nombre"), expanded.get("descripcion"))
    if nombre:
        expanded["nombre"] = nombre
    clave_producto = _first_text(expanded.get("clave_producto"), expanded.get("clave_prodserv_cfdi"))
    if clave_producto:
        expanded["clave_producto"] = clave_producto
        expanded["clave_prodserv_cfdi"] = _first_text(expanded.get("clave_prodserv_cfdi"), clave_producto)
    material = _first_text(expanded.get("cve_material_peligroso"), expanded.get("clave_material_peligroso"))
    if material:
        expanded["cve_material_peligroso"] = material
    factor = expanded.get("densidad_kg_l")
    if factor in (None, ""):
        factor = expanded.get("factor_kg_l")
    if factor not in (None, ""):
        expanded["densidad_kg_l"] = _num(factor)
    for key in (
        "descripcion", "nombre", "clave_producto", "clave_subproducto",
        "clave_prodserv_cfdi", "unidad", "material_peligroso",
        "clave_material_peligroso", "cve_material_peligroso", "embalaje",
        "factor_kg_l", "densidad_kg_l", "tipo_producto",
    ):
        if expanded.get(key) not in (None, ""):
            metadata[key] = expanded.get(key)
    if metadata:
        expanded["metadata"] = metadata
    return {key: value for key, value in expanded.items() if key in PRODUCT_DB_FIELDS}


def _product_billing_base(product: dict[str, Any]) -> str:
    meta = _meta(product)
    text = " ".join(str(value or "") for value in [
        product.get("tipo_producto"),
        product.get("nombre"),
        product.get("descripcion"),
        product.get("producto"),
        meta.get("tipo_producto"),
    ]).upper()
    if "GAS LP" in text or "GAS L.P" in text or "GAS L P" in text:
        return "KG"
    if "MAGNA" in text or "PREMIUM" in text or "DIESEL" in text or "DIÉSEL" in text or "GASOLINA" in text:
        return "litros"
    return "kilos"


def _normalize_tariff_rule(value: Any, product: Optional[dict[str, Any]] = None) -> str:
    raw = str(value or "").strip().lower()
    aliases = {
        "litro": "litros",
        "litros": "litros",
        "l": "litros",
        "kg": "kilos",
        "kilo": "kilos",
        "kilos": "kilos",
        "viaje": "viaje",
        "distancia": "distancia",
        "km": "distancia",
        "manual": "manual",
    }
    if raw in aliases:
        return aliases[raw]
    return _product_billing_base(product or {})


def _tariff_quantity_for_rule(rule: str, viaje: dict[str, Any], ruta: dict[str, Any]) -> float:
    normalized = _normalize_tariff_rule(rule)
    if normalized == "litros":
        return _num(viaje.get("volumen_total_litros") or viaje.get("volumen_litros"))
    if normalized == "kilos":
        return _num(viaje.get("peso_kg") or _meta(viaje).get("peso_kg"))
    if normalized == "distancia":
        return _num(viaje.get("distancia_km") or ruta.get("distancia_km"))
    if normalized == "viaje":
        return 1.0
    return 1.0


def _normalize_tariff_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row or {})
    meta = _meta(item)
    item["ruta_id"] = item.get("ruta_id") or meta.get("ruta_id")
    item["producto_id"] = meta.get("producto_id") or item.get("producto_id")
    item["proveedor_id"] = meta.get("proveedor_id") or meta.get("proveedor_origen_id")
    item["proveedor"] = _first_text(meta.get("proveedor_nombre"), meta.get("proveedor"), item.get("origen"))
    item["cliente_id"] = item.get("cliente_id") or meta.get("cliente_id")
    item["cliente"] = _first_text(meta.get("cliente_nombre"), meta.get("cliente"), item.get("destino"))
    item["producto_nombre"] = _first_text(meta.get("producto_nombre"), meta.get("producto"), item.get("producto"))
    item["origen"] = _first_text(item.get("origen"), meta.get("origen"))
    item["destino"] = _first_text(item.get("destino"), meta.get("destino"))
    item["base_calculo"] = _normalize_tariff_rule(_first_text(meta.get("base_calculo"), item.get("regla_calculo")), {})
    item["regla_calculo"] = item["base_calculo"]
    item["tarifa"] = _num(item.get("tarifa"))
    return item


def _route_product_tariff_payload(token: str, uid: str, perfil_id: int, data: dict[str, Any]) -> dict[str, Any]:
    try:
        ruta_id = int(str(data.get("ruta_id") or "").strip())
    except (TypeError, ValueError):
        raise HTTPException(400, "Selecciona una ruta para guardar tarifa.")
    producto_id = None
    if data.get("producto_id") not in (None, ""):
        try:
            producto_id = int(str(data.get("producto_id")).strip())
        except (TypeError, ValueError):
            producto_id = None
    tarifa = _num(data.get("tarifa"))
    if tarifa <= 0:
        raise HTTPException(400, "La tarifa debe ser mayor a cero.")
    sb = _sb(token)
    route_rows = (
        sb.table(TBL_RUTAS)
        .select("*")
        .eq("id", ruta_id)
        .eq("user_id", uid)
        .eq("perfil_id", perfil_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not route_rows:
        raise HTTPException(404, "Ruta no encontrada para este perfil.")
    product_rows = []
    if producto_id:
        product_rows = (
            sb.table(TBL_PRODUCTOS).select("*").eq("id", producto_id)
            .eq("user_id", uid).eq("perfil_id", perfil_id).limit(1).execute().data or []
        )
    ruta = _normalize_catalog_row("rutas", route_rows[0])
    producto = _normalize_catalog_row("productos", product_rows[0]) if product_rows else {}
    origen = _normalize_catalog_row("origenes", _fetch_catalog_row_for_route(token, uid, perfil_id, TBL_ORIGENES, ruta.get("origen_id"), "origen")) if ruta.get("origen_id") else {}
    destino = _normalize_catalog_row("destinos", _fetch_catalog_row_for_route(token, uid, perfil_id, TBL_DESTINOS, ruta.get("destino_id"), "destino")) if ruta.get("destino_id") else {}
    cliente_id = destino.get("cliente_id") or data.get("cliente_id")
    base_calculo = _normalize_tariff_rule(data.get("regla_calculo") or data.get("base_calculo"), producto)
    familia = _first_text(
        data.get("familia_producto"),
        data.get("familia"),
        "gas_lp" if base_calculo == "kilos" else "petroliferos",
    )
    metadata = {
        "ruta_id": ruta_id,
        "producto_id": producto_id,
        "producto_nombre": "Gas LP" if str(familia).lower() == "gas_lp" else "Petrolíferos",
        "familia_producto": familia,
        "base_calculo": base_calculo,
        "proveedor_id": origen.get("proveedor_id"),
        "proveedor_nombre": origen.get("proveedor_nombre"),
        "cliente_id": cliente_id,
        "cliente_nombre": destino.get("cliente_nombre"),
        "iva_tasa": _num(data.get("iva_tasa")) if data.get("iva_tasa") not in (None, "") else 0.16,
        "retencion_tasa": _num(data.get("retencion_tasa")) if data.get("retencion_tasa") not in (None, "") else 0.04,
        "aplica_iva": bool(data.get("aplica_iva", True)),
        "aplica_retencion": bool(data.get("aplica_retencion", True)),
        "origen_instalacion_id": ruta.get("origen_id"),
        "destino_instalacion_id": ruta.get("destino_id"),
        "origen": ruta.get("origen") or ruta.get("nombre_origen"),
        "destino": ruta.get("destino") or ruta.get("nombre_destino"),
    }
    return {
        "user_id": uid,
        "perfil_id": perfil_id,
        "cliente_id": cliente_id,
        "ruta_id": ruta_id,
        "producto_id": None,
        "origen": metadata["origen"],
        "destino": metadata["destino"],
        "producto": metadata["producto_nombre"],
        "regla_calculo": base_calculo,
        "tarifa": tarifa,
        "iva_tasa": metadata["iva_tasa"],
        "retencion_tasa": metadata["retencion_tasa"],
        "aplica_iva": metadata["aplica_iva"],
        "aplica_retencion": metadata["aplica_retencion"],
        "moneda": "MXN",
        "activo": data.get("activo", data.get("tarifa_activo", True)) is not False,
        "metadata": metadata,
        "updated_at": _now_iso(),
    }


def _upsert_route_tariff_from_payload(token: str, uid: str, perfil_id: int, route_id: int, data: dict[str, Any]) -> dict[str, Any]:
    producto_id = data.get("tarifa_producto_id") or data.get("producto_id")
    tarifa = _num(data.get("tarifa"))
    if not producto_id or tarifa <= 0:
        return {}
    payload = {
        **data,
        "ruta_id": route_id,
        "producto_id": producto_id,
        "activo": data.get("tarifa_activo", data.get("activo", True)),
    }
    row = _route_product_tariff_payload(token, uid, perfil_id, payload)
    sb = _sb(token)
    existing = (
        sb.table(TBL_TARIFAS)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", perfil_id)
        .eq("ruta_id", route_id)
        .eq("activo", True)
        .order("updated_at", desc=True)
        .limit(1)
        .execute()
        .data
        or []
    )
    if existing:
        updated = (
            sb.table(TBL_TARIFAS)
            .update(row)
            .eq("id", existing[0]["id"])
            .eq("user_id", uid)
            .eq("perfil_id", perfil_id)
            .execute()
            .data
            or []
        )
        item = updated[0] if updated else {**existing[0], **row}
        action = "actualizar_tarifa_ruta"
    else:
        insert_row = {**row, "created_at": _now_iso()}
        inserted = sb.table(TBL_TARIFAS).insert(insert_row).execute().data or []
        item = inserted[0] if inserted else insert_row
        action = "crear_tarifa_ruta"
    _audit(uid, token, perfil_id, TBL_TARIFAS, item.get("id"), action, {"ruta_id": route_id, "tarifa_por_ruta": True})
    return _normalize_tariff_row(item)


def _resolve_tariff_calculation(
    token: str,
    uid: str,
    perfil_id: Optional[int],
    *,
    cliente_id: Optional[int],
    ruta: dict[str, Any],
    producto: dict[str, Any],
    volumen_litros: float,
    peso_kg: float,
    sb_client: Any = None,
    usar_impuestos_perfil: bool = False,
) -> dict[str, Any]:
    ruta_id = ruta.get("id")
    producto_id = producto.get("id")
    if not perfil_id or not ruta_id or not producto_id:
        return {}
    try:
        rows = (
            (sb_client or _sb(token))
            .table(TBL_TARIFAS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", perfil_id)
            .eq("ruta_id", int(ruta_id))
            .eq("activo", True)
            .order("updated_at", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.info("No se pudo resolver tarifa de flete Transporte v2: %s", exc)
        return {}
    normalized = [_normalize_tariff_row(row) for row in rows]
    exact = next((row for row in normalized if cliente_id and int(row.get("cliente_id") or 0) == int(cliente_id)), None)
    generic = next((row for row in normalized if not row.get("cliente_id")), None)
    tariff = exact or generic or (normalized[0] if normalized else None)
    if not tariff:
        return {}
    if usar_impuestos_perfil:
        facturacion = _load_settings(token, uid, perfil_id)["facturacion"]
        iva_tasa = _num(facturacion.get("iva_flete_pct", 16)) / 100
        retencion_tasa = _num(facturacion.get("retencion_flete_pct", 4)) / 100
        tariff.update(
            iva_tasa=iva_tasa, retencion_tasa=retencion_tasa,
            aplica_iva=iva_tasa > 0, aplica_retencion=retencion_tasa > 0,
        )
    rule = _normalize_tariff_rule(tariff.get("regla_calculo") or tariff.get("base_calculo"), producto)
    trip_data = {"volumen_total_litros": volumen_litros, "peso_kg": peso_kg}
    quantity = _tariff_quantity_for_rule(rule, trip_data, ruta)
    subtotal = round(_num(tariff.get("tarifa")) * quantity, 2)
    iva = round(subtotal * (_num(tariff.get("iva_tasa")) if tariff.get("aplica_iva") is not False else 0), 2)
    retencion = round(subtotal * (_num(tariff.get("retencion_tasa")) if tariff.get("aplica_retencion") is not False else 0), 2)
    total = round(subtotal + iva - retencion, 2)
    return {
        "tarifa_id": tariff.get("id"),
        "tarifa": _num(tariff.get("tarifa")),
        "regla_calculo": rule,
        "cantidad_base": quantity,
        "subtotal_flete": subtotal,
        "iva": iva,
        "retencion": retencion,
        "total": total,
        "iva_tasa": _num(tariff.get("iva_tasa")) if usar_impuestos_perfil else (_num(tariff.get("iva_tasa")) or 0.16),
        "retencion_tasa": _num(tariff.get("retencion_tasa")) if usar_impuestos_perfil else (_num(tariff.get("retencion_tasa")) or 0.04),
        "aplica_iva": tariff.get("aplica_iva") is not False,
        "aplica_retencion": tariff.get("aplica_retencion") is not False,
    }


def _fetch_catalog_row_for_route(token: str, uid: str, perfil_id: Optional[int], table: str, row_id: Any, label: str) -> dict[str, Any]:
    try:
        rid = int(str(row_id or "").strip())
    except (TypeError, ValueError):
        raise HTTPException(400, f"Selecciona instalación {label}.")
    query = _sb(token).table(table).select("*").eq("id", rid).eq("user_id", uid).limit(1)
    if perfil_id:
        query = query.eq("perfil_id", perfil_id)
    rows = query.execute().data or []
    if not rows:
        raise HTTPException(404, f"Instalación {label} no encontrada para este perfil.")
    return rows[0]


def _expand_route_with_installations(
    row: dict[str, Any],
    origen: dict[str, Any],
    destino: dict[str, Any],
) -> dict[str, Any]:
    expanded = dict(row)
    if not _first_text(origen.get("cp")):
        raise HTTPException(400, "La instalación origen no tiene CP configurado.")
    if not _first_text(destino.get("cp")):
        raise HTTPException(400, "La instalación destino no tiene CP configurado.")
    expanded["nombre_origen"] = _first_text(origen.get("nombre"), origen.get("origen"))
    expanded["origen"] = expanded["nombre_origen"]
    expanded["cp_origen"] = _first_text(origen.get("cp"))
    expanded["nombre_destino"] = _first_text(destino.get("nombre"), destino.get("destino"))
    expanded["destino"] = expanded["nombre_destino"]
    expanded["cp_destino"] = _first_text(destino.get("cp"))
    metadata = _parse_json_value(expanded.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    metadata["origen_instalacion"] = {
        "id": origen.get("id"),
        "nombre": expanded["nombre_origen"],
        "rfc": origen.get("rfc"),
        "cp": expanded["cp_origen"],
        "estado_sat": origen.get("estado_sat"),
        "municipio_sat": origen.get("municipio_sat"),
        "localidad_sat": origen.get("localidad_sat"),
        "direccion": origen.get("direccion"),
        "id_ubicacion_carta_porte": origen.get("id_ubicacion_carta_porte"),
        "proveedor_id": origen.get("proveedor_id"),
        "proveedor_nombre": origen.get("proveedor_nombre"),
    }
    metadata["destino_instalacion"] = {
        "id": destino.get("id"),
        "clave_instalacion": _first_text(destino.get("clave_instalacion"), _meta(destino).get("clave_instalacion")),
        "nombre": expanded["nombre_destino"],
        "rfc": destino.get("rfc"),
        "cp": expanded["cp_destino"],
        "estado_sat": destino.get("estado_sat"),
        "municipio_sat": destino.get("municipio_sat"),
        "localidad_sat": destino.get("localidad_sat"),
        "direccion": destino.get("direccion"),
        "id_ubicacion_carta_porte": destino.get("id_ubicacion_carta_porte"),
        "cliente_id": destino.get("cliente_id"),
        "cliente_nombre": destino.get("cliente_nombre"),
    }
    metadata.update({
        "id_ubicacion_origen": _first_text(origen.get("id_ubicacion_carta_porte")),
        "rfc_origen": _first_text(origen.get("rfc")),
        "nombre_origen": expanded["nombre_origen"],
        "estado_origen": _first_text(origen.get("estado_sat")),
        "municipio_origen": _first_text(origen.get("municipio_sat")),
        "localidad_origen": _first_text(origen.get("localidad_sat")),
        "calle_origen": _first_text(origen.get("direccion")),
        "id_ubicacion_destino": _first_text(destino.get("id_ubicacion_carta_porte")),
        "rfc_destino": _first_text(destino.get("rfc")),
        "nombre_destino": expanded["nombre_destino"],
        "estado_destino": _first_text(destino.get("estado_sat")),
        "municipio_destino": _first_text(destino.get("municipio_sat")),
        "localidad_destino": _first_text(destino.get("localidad_sat")),
        "calle_destino": _first_text(destino.get("direccion")),
    })
    expanded["metadata"] = metadata
    return expanded


def _expand_route_from_installations(token: str, uid: str, perfil_id: Optional[int], row: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(row)
    if not expanded.get("origen_id") or not expanded.get("destino_id"):
        return expanded
    origen = _normalize_catalog_row("origenes", _fetch_catalog_row_for_route(token, uid, perfil_id, TBL_ORIGENES, expanded.get("origen_id"), "origen"))
    destino = _normalize_catalog_row("destinos", _fetch_catalog_row_for_route(token, uid, perfil_id, TBL_DESTINOS, expanded.get("destino_id"), "destino"))
    return _expand_route_with_installations(expanded, origen, destino)


def _valid_rfc(value: str) -> bool:
    rfc = str(value or "").strip().upper()
    if rfc == "XAXX010101000":
        return True
    return bool(re.fullmatch(r"[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}", rfc)) and len(rfc) in {12, 13}


def _valid_cp(value: Any) -> bool:
    return bool(re.fullmatch(r"\d{5}", str(value or "").strip()))


def _validate_covol_catalog_assignment(token: str, uid: str, pid: Optional[int],
                                       catalogo: str, row: dict[str, Any],
                                       item_id: Optional[int] = None) -> None:
    if catalogo not in {"vehiculos", "remolques"}:
        return
    meta = row.get("metadata")
    if not isinstance(meta, dict) or not any(key.startswith("covol_") for key in meta):
        return
    if not pid:
        raise HTTPException(400, "Selecciona la empresa antes de guardar equipos volumétricos.")
    kind = str(meta.get("covol_tipo") or "").strip().upper()
    if kind in {"", "NO_APLICA"}:
        for field in ("covol_clave", "covol_permiso", "covol_ductos"):
            meta[field] = ""
        meta["covol_tipo"] = kind
        return
    expected = "ATQ" if catalogo == "vehiculos" else "SMR"
    code = str(meta.get("covol_clave") or "").strip().upper()
    permit = _normalize_permiso_value(meta.get("covol_permiso"))
    count = str(meta.get("covol_ductos") if meta.get("covol_ductos") is not None else "").strip()
    if (kind != expected or not re.fullmatch(rf"{expected}-TRA-[0-9]{{4}}", code)
            or (count and not re.fullmatch(r"[0-9]+", count))):
        raise HTTPException(400, "Configura tipo, clave SAT individual y ductos físicos válidos.")
    if catalogo == "vehiculos" and re.match(r"^T[0-9]", str(row.get("config_vehicular") or "").upper()):
        raise HTTPException(400, "El tractocamión no es el tanque: asigna la clave al semirremolque.")
    try:
        transport_covol_permit_identity(permit)
    except ValueError as exc:
        raise HTTPException(400, "Selecciona un permiso de transporte válido.") from exc
    sb = _sb(token)
    matches = (sb.table(TBL_PROVEEDORES).select("*").eq("user_id", uid)
               .eq("perfil_id", pid).eq("activo", True).eq("permiso_cre", permit)
               .limit(20).execute().data or [])
    allowed_types = {"TRANSPORTISTA", "CLIENTE", "PERMISIONARIO", "RAZONSOCIAL", "RAZON_SOCIAL"}
    if not any(_normalize_producto_value(_normalize_permiso_row(p).get("tipo")) in allowed_types for p in matches):
        raise HTTPException(400, "El permiso no está registrado como transportista de esta empresa.")
    table = CATALOG_CONFIG[catalogo]["table"]
    query = (sb.table(table).select("id").eq("user_id", uid).eq("perfil_id", pid)
             .contains("metadata", {"covol_clave": code}))
    if item_id is not None:
        query = query.neq("id", item_id)
    if query.limit(1).execute().data:
        raise HTTPException(409, f"La clave {code} ya está asignada a otro equipo de la empresa.")
    meta.update(covol_tipo=kind, covol_clave=code, covol_permiso=permit, covol_ductos=count)


def _validate_catalog_payload(catalogo: str, row: dict[str, Any]) -> None:
    if catalogo == "clientes":
        if "rfc" in row and not _valid_rfc(str(row.get("rfc") or "")):
            raise HTTPException(400, f"Cliente {row.get('nombre') or ''} tiene RFC inválido.")
        if "cp" in row and not _valid_cp(row.get("cp")):
            raise HTTPException(400, f"Cliente {row.get('nombre') or ''} no tiene CP fiscal válido de 5 dígitos.")
    if catalogo in {"origenes", "destinos"}:
        if row.get("cp") and not _valid_cp(row.get("cp")):
            raise HTTPException(400, f"Instalación {row.get('nombre') or ''} no tiene CP válido de 5 dígitos.")
        if "permiso_cre" in row:
            permit = _first_text(row.get("permiso_cre")).upper()
            if not permit:
                raise HTTPException(400, f"Instalación {row.get('nombre') or ''} requiere permiso CRE.")
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9./_-]{5,79}", permit):
                raise HTTPException(400, f"Instalación {row.get('nombre') or ''} tiene permiso CRE con formato inválido.")
    if catalogo == "operadores":
        meta = _meta(row)
        operador_cp = _first_text(row.get("cp"), meta.get("cp"))
        if operador_cp and not _valid_cp(operador_cp):
            raise HTTPException(400, f"Operador {row.get('nombre') or ''} no tiene CP de domicilio válido de 5 dígitos.")
    if catalogo == "vehiculos" and not _first_text(row.get("id_cre"), _meta(row).get("id_cre"), _meta(row).get("id_cre_vehiculo")):
        raise HTTPException(400, f"Vehículo {row.get('alias') or row.get('placas') or ''} no tiene ID CRE.")
    if catalogo == "productos":
        if "clave_producto" in row and not row.get("clave_producto"):
            raise HTTPException(400, f"Mercancía {row.get('descripcion') or ''} no tiene clave producto SAT.")
        if "unidad" in row and not row.get("unidad"):
            raise HTTPException(400, f"Mercancía {row.get('descripcion') or ''} no tiene unidad SAT.")
        material_key = _first_text(row.get("clave_material_peligroso"), row.get("cve_material_peligroso"))
        if row.get("material_peligroso") and not material_key:
            raise HTTPException(400, f"Mercancía {row.get('descripcion') or ''} no tiene clave material peligroso.")
        if row.get("material_peligroso") and not row.get("embalaje"):
            raise HTTPException(400, f"Mercancía {row.get('descripcion') or ''} no tiene embalaje.")
        factor_value = row.get("factor_kg_l") if row.get("factor_kg_l") not in (None, "") else row.get("densidad_kg_l")
        if factor_value not in (None, "") and _num(factor_value) <= 0:
            raise HTTPException(400, f"Mercancía {row.get('descripcion') or ''} tiene factor kg/L inválido.")


def _missing_column_from_error(exc: Exception) -> str:
    text = str(exc)
    patterns = [
        r"Could not find the '([^']+)' column",
        r"column ['\"]?([A-Za-z0-9_]+)['\"]? does not exist",
        r"null value in column ['\"]?([A-Za-z0-9_]+)['\"]?",
        r"record has no field ['\"]?([A-Za-z0-9_]+)['\"]?",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return match.group(1)
    lower = text.lower()
    if "violates foreign key constraint" in lower:
        for field in (
            "producto_operacion_id", "producto_id", "cliente_id", "operador_id",
            "chofer_id", "vehiculo_id", "ruta_id", "origen_id", "destino_id",
            "tarifa_id", "proveedor_id",
        ):
            if field in lower:
                return field
    return ""


def _insert_catalog_row(token: str, table: str, row: dict[str, Any]) -> list[dict[str, Any]]:
    pending = dict(row)
    removed: set[str] = set()
    while True:
        try:
            return _sb(token).table(table).insert(pending).execute().data or []
        except Exception as exc:
            column = _missing_column_from_error(exc)
            if not column or column in {"user_id", "perfil_id"} or column in removed or column not in pending:
                raise
            if column == "metadata" and isinstance(pending.get("metadata"), dict) and any(
                key.startswith("covol_") for key in pending["metadata"]
            ):
                raise
            removed.add(column)
            pending.pop(column, None)


def _insert_table_row_tolerant(sb: Any, table: str, row: dict[str, Any]) -> list[dict[str, Any]]:
    if table == TBL_VIAJES:
        row = _strip_tr_viajes_legacy_columns(row)
    pending = {key: value for key, value in row.items() if value is not None}
    removed: set[str] = set()
    while True:
        try:
            return sb.table(table).insert(pending).execute().data or []
        except Exception as exc:
            column = _missing_column_from_error(exc)
            text = str(exc).lower()
            if "null value in column" in text:
                raise
            if table == TBL_VIAJES and column in {"permiso_operacion_id", "num_permiso_cne"}:
                raise HTTPException(
                    409,
                    "Falta aplicar la migración de permiso canónico en tr_viajes; no se guardó el viaje sin su permiso.",
                ) from exc
            if not column or column == "user_id" or column in removed or column not in pending:
                raise
            logger.info("Transporte v2 omitió columna no migrada %s.%s al insertar.", table, column)
            removed.add(column)
            pending.pop(column, None)


def _update_catalog_row(token: str, table: str, row: dict[str, Any], item_id: int, uid: str, pid: Optional[int]) -> list[dict[str, Any]]:
    pending = dict(row)
    removed: set[str] = set()
    while True:
        try:
            query = _sb(token).table(table).update(pending).eq("id", item_id).eq("user_id", uid)
            if pid:
                query = query.eq("perfil_id", pid)
            return query.execute().data or []
        except Exception as exc:
            column = _missing_column_from_error(exc)
            if not column or column in removed or column not in pending:
                raise
            if column == "metadata" and isinstance(pending.get("metadata"), dict) and any(
                key.startswith("covol_") for key in pending["metadata"]
            ):
                raise
            removed.add(column)
            pending.pop(column, None)


def _ensure_required(row: dict[str, Any], required: list[str], label: str) -> None:
    missing = [key for key in required if not str(row.get(key) or "").strip()]
    if missing:
        raise HTTPException(400, f"Faltan campos requeridos en {label}: {', '.join(missing)}.")


def _audit(uid: str, token: str, perfil_id: Optional[int], entidad: str, entidad_id: Any, accion: str, detalle: dict[str, Any]) -> None:
    try:
        _sb(token).table(TBL_AUDITORIA).insert({
            "user_id": uid,
            "perfil_id": perfil_id,
            "entidad": entidad,
            "entidad_id": entidad_id,
            "accion": accion,
            "detalle": detalle,
            "created_at": _now_iso(),
        }).execute()
    except Exception as exc:
        logger.info("Auditoria Transporte v2 omitida entidad=%s accion=%s: %s", entidad, accion, exc)


def _normalize_catalog_row(catalogo: str, row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row or {})
    if catalogo == "clientes":
        item["nombre"] = _first_text(item.get("nombre"), item.get("razon_social"), item.get("rfc"))
        item["rfc"] = _first_text(item.get("rfc"))
        item["cp"] = _first_text(item.get("cp"), item.get("codigo_postal"), item.get("domicilio_fiscal_cp"))
        item["regimen_fiscal"] = _first_text(item.get("regimen_fiscal"), item.get("regimen"))
        item["uso_cfdi"] = _first_text(item.get("uso_cfdi"), item.get("uso_cfdi_default"))
        client_meta = _meta(item)
        item.pop("permiso_cre", None)
        client_meta.pop("permiso_cre", None)
        client_meta.pop("permiso_destino", None)
        item["metadata"] = client_meta
        item["email_facturacion"] = _first_text(item.get("email_facturacion"), item.get("email"), client_meta.get("email_facturacion"), client_meta.get("email"))
        item["email"] = _first_text(item.get("email"), item["email_facturacion"])
        item["metodo_pago_default"] = _first_text(item.get("metodo_pago_default"), client_meta.get("metodo_pago_default"), client_meta.get("metodo_pago"), "PUE").upper()
        item["forma_pago_default"] = _first_text(item.get("forma_pago_default"), client_meta.get("forma_pago_default"), client_meta.get("forma_pago"), "03")
    elif catalogo == "operadores":
        operator_meta = _meta(item)
        item["nombre"] = _first_text(item.get("nombre"))
        item["rfc_figura"] = _first_text(item.get("rfc_figura"), item.get("rfc"))
        item["licencia"] = _first_text(item.get("licencia"))
        item["tipo_licencia"] = _first_text(item.get("tipo_licencia"), operator_meta.get("tipo_licencia"))
        item["vencimiento_licencia"] = _parse_short_date(_first_text(item.get("vencimiento_licencia"), operator_meta.get("vencimiento_licencia"), operator_meta.get("licencia_vencimiento")))
        item["cp"] = _first_text(item.get("cp"), operator_meta.get("cp"))
        item["domicilio"] = _first_text(item.get("domicilio"), item.get("direccion"), operator_meta.get("domicilio"), operator_meta.get("direccion"))
        item["estado_sat"] = _first_text(item.get("estado_sat"), operator_meta.get("estado_sat"))
        item["municipio_sat"] = _first_text(item.get("municipio_sat"), operator_meta.get("municipio_sat"))
        item["localidad_sat"] = _first_text(item.get("localidad_sat"), operator_meta.get("localidad_sat"))
        item["vehiculo_frecuente_id"] = item.get("vehiculo_frecuente_id") or item.get("vehiculo_asignado_id") or operator_meta.get("vehiculo_frecuente_id") or operator_meta.get("vehiculo_asignado_id")
        item["vehiculo_asignado_id"] = item.get("vehiculo_asignado_id") or item["vehiculo_frecuente_id"]
    elif catalogo == "vehiculos":
        vehicle_meta = _meta(item)
        item["alias"] = _first_text(item.get("alias"), item.get("numero_economico"), item.get("unidad"), vehicle_meta.get("alias"), vehicle_meta.get("numero_economico"), vehicle_meta.get("unidad"), item.get("placas"))
        item["numero_economico"] = _first_text(item.get("numero_economico"), item.get("unidad"), vehicle_meta.get("numero_economico"), vehicle_meta.get("unidad"), item["alias"])
        item["placas"] = _first_text(item.get("placas"), item.get("placa"))
        item["modelo"] = _first_text(item.get("modelo"), item.get("marca_modelo"), vehicle_meta.get("modelo"))
        item["vin"] = _first_text(item.get("vin"), item.get("vin_niv"), item.get("niv"), vehicle_meta.get("vin"), vehicle_meta.get("vin_niv"), vehicle_meta.get("niv"))
        item["vin_niv"] = _first_text(item.get("vin_niv"), item.get("vin"), item.get("niv"), vehicle_meta.get("vin_niv"), vehicle_meta.get("vin"), vehicle_meta.get("niv"))
        item["numero_motor"] = _first_text(item.get("numero_motor"), item.get("motor"), vehicle_meta.get("numero_motor"), vehicle_meta.get("motor"))
        item["motor"] = _first_text(item.get("motor"), item.get("numero_motor"), vehicle_meta.get("motor"), vehicle_meta.get("numero_motor"))
        item["config_vehicular"] = _first_text(item.get("config_vehicular"), item.get("configuracion_vehicular"), vehicle_meta.get("config_vehicular"), vehicle_meta.get("configuracion_vehicular"), "C2")
        item["configuracion_vehicular"] = _first_text(item.get("configuracion_vehicular"), item["config_vehicular"])
        item["anio"] = item.get("anio") or item.get("anio_modelo") or vehicle_meta.get("anio")
        item["permiso_sct"] = _first_text(item.get("permiso_sct"), vehicle_meta.get("permiso_sct"))
        item["num_permiso_sct"] = _first_text(item.get("num_permiso_sct"), vehicle_meta.get("num_permiso_sct"))
        item["id_cre"] = _first_text(item.get("id_cre"), vehicle_meta.get("id_cre"), vehicle_meta.get("id_cre_vehiculo"))
        item["id_cne"] = item["id_cre"]
        item["aseguradora_rc"] = _first_text(item.get("aseguradora_rc"), item.get("aseguradora"), item.get("nombre_asegurador"), vehicle_meta.get("aseguradora_rc"))
        item["poliza_rc"] = _first_text(item.get("poliza_rc"), item.get("poliza_seguro"), vehicle_meta.get("poliza_rc"))
        item["peso_bruto_vehicular"] = _num(item.get("peso_bruto_vehicular") or vehicle_meta.get("peso_bruto_vehicular"))
        item["remolque_id"] = item.get("remolque_id") or vehicle_meta.get("remolque_id")
        item["remolque2_id"] = item.get("remolque2_id") or vehicle_meta.get("remolque2_id")
        for trailer_key in (
            "remolque_subtipo", "remolque_placas", "remolque_numero_economico",
            "remolque_aseguradora", "remolque_poliza", "remolque_peso_bruto",
            "remolque2_subtipo", "remolque2_placas", "remolque2_numero_economico",
        ):
            item[trailer_key] = _first_text(item.get(trailer_key), vehicle_meta.get(trailer_key))
    elif catalogo == "productos":
        item["descripcion"] = _first_text(item.get("descripcion"), item.get("nombre"), item.get("clave_producto"))
        item["nombre"] = _first_text(item.get("nombre"), item["descripcion"])
        item["clave_producto"] = _first_text(item.get("clave_producto"), item.get("clave_prodserv_cfdi"))
        item["clave_subproducto"] = _first_text(item.get("clave_subproducto"))
        item["unidad"] = _first_text(item.get("unidad"), "LTR")
        item["material_peligroso"] = bool(item.get("material_peligroso", True))
        item["clave_material_peligroso"] = _first_text(item.get("clave_material_peligroso"), item.get("cve_material_peligroso"))
        item["embalaje"] = _first_text(item.get("embalaje"), "Z01")
        item["factor_kg_l"] = _num(item.get("factor_kg_l") or item.get("densidad_kg_l"))
        item["tipo_producto"] = _first_text(item.get("tipo_producto"), _parse_json_value(item.get("metadata"), {}).get("tipo_producto"))
    elif catalogo == "origenes":
        install_meta = _meta(item)
        item["nombre"] = _first_text(item.get("nombre"))
        item["rfc"] = _first_text(item.get("rfc"))
        item["cp"] = _first_text(item.get("cp"), item.get("codigo_postal"), install_meta.get("cp"))
        item["direccion"] = _first_text(item.get("direccion"), install_meta.get("direccion"))
        item["tipo"] = _first_text(item.get("tipo"), install_meta.get("tipo"), "terminal")
        item["tipo_carta_porte"] = _first_text(item.get("tipo_carta_porte"), install_meta.get("tipo_carta_porte"), "Origen")
        item["permiso_cre"] = _first_text(item.get("permiso_cre"), install_meta.get("permiso_cre"))
        item["proveedor_id"] = item.get("proveedor_id") or install_meta.get("proveedor_id")
        item["proveedor_nombre"] = _first_text(item.get("proveedor_nombre"), install_meta.get("proveedor_nombre"))
        item["cliente_id"] = item.get("cliente_id") or install_meta.get("cliente_id")
        item["cliente_nombre"] = _first_text(item.get("cliente_nombre"), install_meta.get("cliente_nombre"))
        item["clave_instalacion"] = _first_text(item.get("clave_instalacion"), install_meta.get("clave_instalacion"))
        item["id_ubicacion_carta_porte"] = _first_text(item.get("id_ubicacion_carta_porte"), item.get("id_ubicacion"), install_meta.get("id_ubicacion_carta_porte"))
        item["estado_sat"] = _first_text(item.get("estado_sat"), install_meta.get("estado_sat"))
        item["municipio_sat"] = _first_text(item.get("municipio_sat"), install_meta.get("municipio_sat"))
        item["localidad_sat"] = _first_text(item.get("localidad_sat"), install_meta.get("localidad_sat"))
        item["referencia"] = _first_text(item.get("referencia"), install_meta.get("referencia"))
        item["clasificacion_trimestral_glp"] = _first_text(item.get("clasificacion_trimestral_glp"))
        item["nombre_instalacion_cne"] = _first_text(item.get("nombre_instalacion_cne"))
    elif catalogo == "destinos":
        install_meta = _meta(item)
        item["nombre"] = _first_text(item.get("nombre"))
        item["rfc"] = _first_text(item.get("rfc"))
        item["cp"] = _first_text(item.get("cp"), item.get("codigo_postal"), install_meta.get("cp"))
        item["direccion"] = _first_text(item.get("direccion"), install_meta.get("direccion"))
        item["tipo"] = _first_text(item.get("tipo"), install_meta.get("tipo"), "cliente")
        item["tipo_carta_porte"] = _first_text(item.get("tipo_carta_porte"), install_meta.get("tipo_carta_porte"), "Destino")
        item["permiso_cre"] = _first_text(item.get("permiso_cre"), install_meta.get("permiso_cre"))
        item["proveedor_id"] = item.get("proveedor_id") or install_meta.get("proveedor_id")
        item["proveedor_nombre"] = _first_text(item.get("proveedor_nombre"), install_meta.get("proveedor_nombre"))
        item["cliente_id"] = item.get("cliente_id") or install_meta.get("cliente_id")
        item["cliente_nombre"] = _first_text(item.get("cliente_nombre"), install_meta.get("cliente_nombre"))
        item["clave_instalacion"] = _first_text(item.get("clave_instalacion"), install_meta.get("clave_instalacion"))
        item["id_ubicacion_carta_porte"] = _first_text(item.get("id_ubicacion_carta_porte"), item.get("id_ubicacion"), install_meta.get("id_ubicacion_carta_porte"))
        item["estado_sat"] = _first_text(item.get("estado_sat"), install_meta.get("estado_sat"))
        item["municipio_sat"] = _first_text(item.get("municipio_sat"), install_meta.get("municipio_sat"))
        item["localidad_sat"] = _first_text(item.get("localidad_sat"), install_meta.get("localidad_sat"))
        item["referencia"] = _first_text(item.get("referencia"), install_meta.get("referencia"))
    elif catalogo == "rutas":
        route_meta = _meta(item)
        item["nombre"] = _first_text(item.get("nombre"), f"{item.get('nombre_origen') or 'Origen'} -> {item.get('nombre_destino') or 'Destino'}")
        item["origen"] = _first_text(item.get("origen"), item.get("nombre_origen"))
        item["destino"] = _first_text(item.get("destino"), item.get("nombre_destino"))
        item["cp_origen"] = _first_text(item.get("cp_origen"))
        item["cp_destino"] = _first_text(item.get("cp_destino"))
        item["distancia_km"] = _num(item.get("distancia_km"))
        item["duracion_estimada_min"] = int(_num(item.get("duracion_estimada_min")) or 0)
        item["operador_predeterminado_id"] = item.get("operador_predeterminado_id") or route_meta.get("operador_predeterminado_id") or route_meta.get("operador_id")
    elif catalogo == "remolques":
        trailer_meta = _meta(item)
        item["id_cre"] = _first_text(item.get("id_cre"), trailer_meta.get("id_cne"), trailer_meta.get("id_cre"))
        item["id_cne"] = item["id_cre"]
        item["alias"] = _first_text(item.get("alias"), item.get("numero_economico"), trailer_meta.get("alias"), trailer_meta.get("numero_economico"), item.get("placas"))
        item["numero_economico"] = _first_text(item.get("numero_economico"), trailer_meta.get("numero_economico"), item["alias"])
        item["placas"] = _first_text(item.get("placas"), item.get("placa"), trailer_meta.get("placas"))
        item["subtipo_remolque"] = _first_text(item.get("subtipo_remolque"), item.get("subtipo_remolque_sat"), item.get("subtipo_rem"), item.get("subtipo"), trailer_meta.get("subtipo_remolque"), trailer_meta.get("subtipo_remolque_sat"), trailer_meta.get("subtipo_rem"), trailer_meta.get("subtipo"))
        item["subtipo_remolque_sat"] = _first_text(item.get("subtipo_remolque_sat"), item["subtipo_remolque"])
        item["subtipo_rem"] = _first_text(item.get("subtipo_rem"), item["subtipo_remolque"])
        item["permiso"] = _first_text(item.get("permiso"), trailer_meta.get("permiso"))
        item["aseguradora"] = _first_text(item.get("aseguradora"), item.get("aseguradora_rc"), trailer_meta.get("aseguradora"), trailer_meta.get("aseguradora_rc"))
        item["aseguradora_rc"] = _first_text(item.get("aseguradora_rc"), item["aseguradora"])
        item["poliza"] = _first_text(item.get("poliza"), item.get("poliza_rc"), item.get("poliza_seguro"), trailer_meta.get("poliza"), trailer_meta.get("poliza_rc"), trailer_meta.get("poliza_seguro"))
        item["poliza_rc"] = _first_text(item.get("poliza_rc"), item["poliza"])
        item["poliza_seguro"] = _first_text(item.get("poliza_seguro"), item["poliza"])
        item["peso_bruto"] = _num(item.get("peso_bruto") or item.get("peso_bruto_toneladas") or trailer_meta.get("peso_bruto") or trailer_meta.get("peso_bruto_toneladas"))
        item["peso_bruto_toneladas"] = _num(item.get("peso_bruto_toneladas") or item["peso_bruto"])
        item["capacidad_litros"] = _num(item.get("capacidad_litros") or trailer_meta.get("capacidad_litros"))
        item["fabricante"] = _first_text(item.get("fabricante"), trailer_meta.get("fabricante"), trailer_meta.get("marca"))
        item["modelo"] = _first_text(item.get("modelo"), trailer_meta.get("modelo"))
        item["anio"] = item.get("anio") or trailer_meta.get("anio")
        item["numero_serie"] = _first_text(item.get("numero_serie"), trailer_meta.get("numero_serie"), trailer_meta.get("serie"))
    if catalogo in {"vehiculos", "remolques"}:
        covol_meta = _meta(item)
        for key in ("covol_tipo", "covol_permiso", "covol_clave", "covol_ductos"):
            item[key] = covol_meta.get(key, "")
    item["source_table"] = CATALOG_CONFIG.get(catalogo, {}).get("table")
    return item


def _select_catalog(
    token: str,
    uid: str,
    catalogo: str,
    perfil_id: Optional[int],
    *,
    expand_routes: bool = True,
) -> dict[str, Any]:
    config = CATALOG_CONFIG.get(catalogo)
    if not config:
        raise HTTPException(404, "Catálogo Transporte v2 no encontrado.")
    if not perfil_id:
        raise HTTPException(400, "perfil_id requerido para escribir catálogos Transporte.")
    table_name = config["table"]
    try:
        query = (
            _sb(token)
            .table(table_name)
            .select("*")
            .eq("user_id", uid)
            .eq("activo", True)
            .order("created_at", desc=True)
            .limit(100)
        )
        if perfil_id:
            query = query.eq("perfil_id", perfil_id)
        rows = query.execute().data or []
        items = []
        for row in rows:
            if catalogo == "rutas" and expand_routes:
                try:
                    row = _expand_route_from_installations(token, uid, perfil_id, row)
                except HTTPException:
                    pass
            items.append(_normalize_catalog_row(catalogo, row))
        return {
            "ok": True,
            "items": items,
            "needs_schema": False,
            "source": "tr_legacy",
            "table": table_name,
            "read_only": CATALOG_READ_ONLY,
        }
    except Exception as exc:
        if _is_missing_table_error(exc):
            return _missing_schema_payload(table_name)
        logger.exception("Transporte v2 catalogo error table=%s", table_name)
        raise HTTPException(500, f"No se pudo cargar {table_name}: {exc}")


def _create_catalog_item(
    token: str,
    uid: str,
    perfil_id: Optional[int],
    catalogo: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if CATALOG_READ_ONLY:
        raise HTTPException(405, "Catálogos Transporte v2 están en modo lectura desde tr_*; alta/edición se habilitará después de validar escritura segura.")
    config = CATALOG_CONFIG.get(catalogo)
    if not config:
        raise HTTPException(404, "Catálogo Transporte v2 no encontrado.")
    if not perfil_id:
        raise HTTPException(400, "perfil_id requerido para actualizar catálogos Transporte.")
    row = _clean_payload(payload, config["allowed"], config.get("defaults") or {})
    if catalogo == "clientes":
        row = _expand_client_contact_metadata(row)
    if catalogo == "operadores":
        row = _expand_operator_vehicle_assignment(row)
    if catalogo == "vehiculos":
        row = _expand_vehicle_aliases(row)
    if catalogo == "remolques":
        row = _expand_trailer_metadata(row)
    if catalogo == "productos":
        row = _expand_product_aliases(row)
    if catalogo in {"origenes", "destinos"}:
        row = _expand_installation_metadata(row)
        row = _coerce_installation_scope(catalogo, row)
    if catalogo == "rutas":
        row = _expand_route_from_installations(token, uid, perfil_id, row)
    _ensure_required(row, config["required"], catalogo)
    _validate_catalog_payload(catalogo, row)
    _validate_covol_catalog_assignment(token, uid, perfil_id, catalogo, row)
    if catalogo in {"clientes", "operadores", "origenes", "destinos"}:
        rfc_value = _first_text(row.get("rfc"), row.get("rfc_figura"))
        if rfc_value and not _valid_rfc(rfc_value):
            raise HTTPException(400, f"RFC inválido en {catalogo}. Debe tener 12 o 13 caracteres fiscales.")
    row.update({"user_id": uid, "perfil_id": perfil_id, "created_at": _now_iso()})
    try:
        inserted = _insert_catalog_row(token, config["table"], row)
        item = inserted[0] if inserted else row
        if catalogo == "rutas":
            tariff = _upsert_route_tariff_from_payload(token, uid, int(perfil_id), int(item.get("id")), payload)
            if tariff:
                item["tarifa"] = tariff
        _audit(uid, token, perfil_id, config["table"], item.get("id"), "crear", {"catalogo": catalogo})
        return {"ok": True, "item": _normalize_catalog_row(catalogo, item)}
    except Exception as exc:
        missing_col = _missing_column_from_error(exc)
        if missing_col:
            return JSONResponse({
                "ok": False,
                "needs_schema": True,
                "message": f"Columna pendiente en {config['table']}: {missing_col}. Guarda el registro sin ese campo o aplica migración no destructiva.",
                "missing_column": missing_col,
            }, status_code=409)
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(config["table"]), status_code=409)
        logger.exception("Transporte v2 crear catalogo error catalogo=%s", catalogo)
        raise HTTPException(500, f"No se pudo guardar {catalogo}: {exc}")


def _update_catalog_item(
    token: str,
    uid: str,
    perfil_id: Optional[int],
    catalogo: str,
    item_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    config = CATALOG_CONFIG.get(catalogo)
    if not config:
        raise HTTPException(404, "Catálogo Transporte v2 no encontrado.")
    row = _clean_payload(payload, config["allowed"], {})
    if catalogo == "clientes" and any(key in row and not str(row.get(key) or "").strip() for key in ("email", "email_facturacion")):
        try:
            existing_q = _sb(token).table(config["table"]).select("metadata").eq("id", item_id).eq("user_id", uid).limit(1)
            if perfil_id:
                existing_q = existing_q.eq("perfil_id", perfil_id)
            existing = existing_q.execute().data or []
            existing_meta = _parse_json_value((existing[0] if existing else {}).get("metadata"), {})
            if isinstance(existing_meta, dict):
                row["metadata"] = {**existing_meta, **(_parse_json_value(row.get("metadata"), {}) if isinstance(_parse_json_value(row.get("metadata"), {}), dict) else {})}
        except Exception:
            pass
    if catalogo == "clientes":
        row = _expand_client_contact_metadata(row)
    if catalogo == "operadores":
        row = _expand_operator_vehicle_assignment(row)
    if catalogo == "vehiculos":
        row = _expand_vehicle_aliases(row)
    if catalogo == "remolques":
        row = _expand_trailer_metadata(row)
    if catalogo == "productos":
        row = _expand_product_aliases(row)
    if catalogo in {"origenes", "destinos"}:
        row = _expand_installation_metadata(row)
        row = _coerce_installation_scope(catalogo, row)
    if catalogo == "rutas":
        row = _expand_route_from_installations(token, uid, perfil_id, row)
    if not row:
        raise HTTPException(400, "No hay campos para actualizar.")
    _validate_catalog_payload(catalogo, row)
    _validate_covol_catalog_assignment(token, uid, perfil_id, catalogo, row, item_id)
    if catalogo in {"clientes", "operadores", "origenes", "destinos"}:
        rfc_value = _first_text(row.get("rfc"), row.get("rfc_figura"))
        if rfc_value and not _valid_rfc(rfc_value):
            raise HTTPException(400, f"RFC inválido en {catalogo}. Debe tener 12 o 13 caracteres fiscales.")
    row["updated_at"] = _now_iso()
    try:
        updated = _update_catalog_row(token, config["table"], row, item_id, uid, perfil_id)
        if not updated:
            raise HTTPException(404, "Registro no encontrado para este perfil.")
        item = updated[0]
        if catalogo == "rutas":
            tariff = _upsert_route_tariff_from_payload(token, uid, int(perfil_id or 0), item_id, payload)
            if tariff:
                item["tarifa"] = tariff
        _audit(uid, token, perfil_id, config["table"], item_id, "actualizar", {"catalogo": catalogo, "fields": sorted(row.keys())})
        return {"ok": True, "item": _normalize_catalog_row(catalogo, item)}
    except HTTPException:
        raise
    except Exception as exc:
        missing_col = _missing_column_from_error(exc)
        if missing_col:
            return JSONResponse({
                "ok": False,
                "needs_schema": True,
                "message": f"Columna pendiente en {config['table']}: {missing_col}. Guarda el registro sin ese campo o aplica migración no destructiva.",
                "missing_column": missing_col,
            }, status_code=409)
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(config["table"]), status_code=409)
        logger.exception("Transporte v2 actualizar catalogo error catalogo=%s id=%s", catalogo, item_id)
        raise HTTPException(500, f"No se pudo actualizar {catalogo}: {exc}")


def _deactivate_catalog_item(
    token: str,
    uid: str,
    perfil_id: Optional[int],
    catalogo: str,
    item_id: int,
) -> dict[str, Any]:
    result = _update_catalog_item(token, uid, perfil_id, catalogo, item_id, {"activo": False})
    if catalogo != "operadores":
        return result

    # Dar de baja a un operador también debe cerrar y revocar cualquier acceso
    # al portal. El historial se conserva; sólo se invalida la credencial.
    revoked_at = _now_iso()
    update = {"status": "eliminado", "session_hash": None, "updated_at": revoked_at}
    query = (
        _sb(token).table(TBL_OPERADOR_ACCESOS).update(update)
        .eq("user_id", uid).eq("chofer_id", item_id)
    )
    if perfil_id:
        query = query.eq("perfil_id", perfil_id)
    try:
        query.execute()
    except Exception as exc:
        if _missing_column_from_error(exc) != "session_hash":
            raise
        fallback = (
            _sb(token).table(TBL_OPERADOR_ACCESOS)
            .update({"status": "eliminado", "updated_at": revoked_at})
            .eq("user_id", uid).eq("chofer_id", item_id)
        )
        if perfil_id:
            fallback = fallback.eq("perfil_id", perfil_id)
        fallback.execute()
    return result


def _catalog_usage_error(token: str, uid: str, perfil_id: Optional[int], catalogo: str, item_id: int) -> str:
    checks = {
        "clientes": [(TBL_VIAJES, "cliente_id", "viajes")],
        "operadores": [(TBL_VIAJES, "chofer_id", "viajes"), (TBL_VIAJES, "operador_id", "viajes")],
        "vehiculos": [(TBL_VIAJES, "vehiculo_id", "viajes")],
        "productos": [(TBL_VIAJES, "producto_operacion_id", "viajes"), (TBL_VIAJES, "producto_id", "viajes")],
        "rutas": [(TBL_VIAJES, "ruta_id", "viajes")],
        "origenes": [(TBL_RUTAS, "origen_id", "rutas")],
        "destinos": [(TBL_RUTAS, "destino_id", "rutas")],
    }.get(catalogo, [])
    for table, field, label in checks:
        try:
            # Use only the stable primary key here. Selecting optional legacy
            # columns made this guard fail open and the physical DELETE then
            # surfaced a confusing foreign-key error.
            query = _sb(token).table(table).select("id").eq("user_id", uid).eq(field, item_id).limit(5)
            if perfil_id:
                query = query.eq("perfil_id", perfil_id)
            rows = query.execute().data or []
        except Exception:
            continue
        if not rows:
            continue
        if catalogo == "operadores":
            return (
                "Este chofer tiene historial y no puede eliminarse. "
                "Usa Dar de baja para conservar sus viajes, pagos y bitácoras."
            )
        if catalogo in {"origenes", "destinos"} and table == TBL_RUTAS:
            route_ids = [int(row["id"]) for row in rows if row.get("id")]
            if not route_ids:
                continue
            try:
                trip_query = (
                    _sb(token).table(TBL_VIAJES)
                    .select("id,uuid_cfdi,defaults_json")
                    .eq("user_id", uid)
                    .in_("ruta_id", route_ids)
                    .limit(25)
                )
                if perfil_id:
                    trip_query = trip_query.eq("perfil_id", perfil_id)
                trips = trip_query.execute().data or []
            except Exception:
                trips = []
            if any(_first_text(row.get("uuid_cfdi"), _meta(row).get("uuid_carta_porte")) for row in trips):
                return "No se puede eliminar: la instalación está usada por una Carta Porte timbrada."
            # tr_rutas.origen_id/destino_id usan ON DELETE SET NULL. La ruta conserva
            # sus snapshots de nombre y CP, pero deja de apuntar a la instalación borrada.
            continue
        if table == TBL_VIAJES and any(_first_text(row.get("uuid_cfdi"), _meta(row).get("uuid_carta_porte")) for row in rows):
            return f"No se puede eliminar: está usado por Carta Porte timbrada en {label}."
        return f"No se puede eliminar: está usado por {label}. Desactívalo o cambia la referencia primero."
    return ""


def _delete_catalog_item(token: str, uid: str, perfil_id: Optional[int], catalogo: str, item_id: int) -> dict[str, Any]:
    config = CATALOG_CONFIG.get(catalogo)
    if not config:
        raise HTTPException(404, "Catálogo Transporte v2 no encontrado.")
    usage = _catalog_usage_error(token, uid, perfil_id, catalogo, item_id)
    if usage:
        raise HTTPException(409, usage)
    detached_routes = 0
    try:
        if catalogo in {"origenes", "destinos"}:
            relation_field = "origen_id" if catalogo == "origenes" else "destino_id"
            detach_query = (
                _sb(token).table(TBL_RUTAS)
                .update({relation_field: None, "updated_at": _now_iso()})
                .eq("user_id", uid)
                .eq(relation_field, item_id)
            )
            if perfil_id:
                detach_query = detach_query.eq("perfil_id", perfil_id)
            try:
                detached_routes = len(detach_query.execute().data or [])
            except Exception as exc:
                if "updated_at" not in str(exc).lower():
                    raise
                fallback_query = (
                    _sb(token).table(TBL_RUTAS)
                    .update({relation_field: None})
                    .eq("user_id", uid)
                    .eq(relation_field, item_id)
                )
                if perfil_id:
                    fallback_query = fallback_query.eq("perfil_id", perfil_id)
                detached_routes = len(fallback_query.execute().data or [])
        query = _sb(token).table(config["table"]).delete().eq("id", item_id).eq("user_id", uid)
        if perfil_id:
            query = query.eq("perfil_id", perfil_id)
        deleted = query.execute().data or []
        if not deleted:
            raise HTTPException(404, "Registro no encontrado para este perfil.")
        _audit(uid, token, perfil_id, config["table"], item_id, "eliminar_seguro", {
            "catalogo": catalogo,
            "rutas_desvinculadas": detached_routes,
        })
        return {"ok": True, "item": _normalize_catalog_row(catalogo, deleted[0])}
    except HTTPException:
        raise
    except Exception as exc:
        if catalogo == "operadores" and "foreign key" in str(exc).lower():
            raise HTTPException(
                409,
                "Este chofer tiene historial y no puede eliminarse. "
                "Usa Dar de baja para conservar sus viajes, pagos y bitácoras.",
            ) from exc
        logger.exception("Transporte v2 eliminar catalogo error catalogo=%s id=%s", catalogo, item_id)
        raise HTTPException(500, f"No se pudo eliminar {catalogo}: {exc}")


def _settings_defaults() -> dict[str, Any]:
    return {
        "perfil_fiscal": {
            "rfc_contribuyente": "",
            "nombre_fiscal": "",
            "cp_fiscal": "",
            "regimen_fiscal": "",
            "rfc_representante_legal": "",
            "logo_url": "",
            "logo_data_url": "",
            "pdf_header_color": "#6B7280",
            "pdf_header_text_color": "#FFFFFF",
            "pdf_title_color": "#4B5563",
            "pdf_declaration_contact_phones": "",
        },
        "productos_habilitados": {
            "gas_lp": True,
            "magna": False,
            "premium": False,
            "diesel": False,
        },
        "parametros_sat": {
            "json_por_permiso": True,
            "validar_permiso_producto": True,
            "permitir_operador_solicitar_carta_porte": True,
            "permitir_operador_generar_carta_porte": False,
        },
        "facturacion": {
            "clave_prodserv_carta_ingreso": "78101802",
            "iva_flete_pct": 16,
            "retencion_flete_pct": 4,
        },
        "pago_operadores": {
            "periodo_predeterminado": "quincenal",
        },
    }


def _deep_merge(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base or {})
    for key, value in (updates or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_settings(token: str, uid: str, pid: Optional[int]) -> dict[str, Any]:
    defaults = _settings_defaults()
    if not pid:
        return defaults
    try:
        rows = (
            _sb(token)
            .table(TBL_SETTINGS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not rows:
            return defaults
        data = _parse_json_value(rows[0].get("data"), {})
        return _deep_merge(defaults, data if isinstance(data, dict) else {})
    except Exception as exc:
        if _is_missing_table_error(exc):
            raise HTTPException(409, _missing_schema_payload(TBL_SETTINGS)["message"])
        raise HTTPException(500, f"No se pudo cargar configuración Transporte: {exc}")


def _load_settings_admin(uid: str, pid: Optional[int]) -> dict[str, Any]:
    defaults = _settings_defaults()
    if not pid:
        return defaults
    try:
        rows = (
            get_supabase_admin()
            .table(TBL_SETTINGS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not rows:
            return defaults
        data = _parse_json_value(rows[0].get("data"), {})
        return _deep_merge(defaults, data if isinstance(data, dict) else {})
    except Exception:
        return defaults


def _save_settings(token: str, uid: str, pid: Optional[int], data: dict[str, Any]) -> dict[str, Any]:
    if not pid:
        raise HTTPException(400, "perfil_id requerido para guardar configuración.")
    settings = _deep_merge(_load_settings(token, uid, pid), data or {})
    facturacion = settings.get("facturacion")
    if not isinstance(facturacion, dict):
        raise HTTPException(400, "Configuración de facturación inválida.")
    for campo, predeterminado in (("iva_flete_pct", 16), ("retencion_flete_pct", 4)):
        tasa = facturacion.get(campo, predeterminado)
        if type(tasa) not in (int, float) or not 0 <= tasa <= 100:
            raise HTTPException(400, "Las tasas de flete deben estar entre 0% y 100%.")
        facturacion[campo] = tasa
    row = {"user_id": uid, "perfil_id": pid, "data": settings}
    try:
        existing = (
            _sb(token)
            .table(TBL_SETTINGS)
            .select("id")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .limit(1)
            .execute()
            .data
            or []
        )
        if existing:
            _sb(token).table(TBL_SETTINGS).update(row).eq("id", existing[0]["id"]).eq("user_id", uid).eq("perfil_id", pid).execute()
        else:
            _sb(token).table(TBL_SETTINGS).insert(row).execute()
        return settings
    except Exception as exc:
        if _missing_column_from_error(exc) in {"data", "perfil_id"}:
            raise HTTPException(409, "Migración pendiente: ejecuta transporte_v2_admin_operador_settings_20260616.sql.")
        if _is_missing_table_error(exc):
            raise HTTPException(409, _missing_schema_payload(TBL_SETTINGS)["message"])
        raise HTTPException(500, f"No se pudo guardar configuración Transporte: {exc}")


def _operator_payment_dates(fecha_desde: str, fecha_hasta: str) -> tuple[datetime, datetime]:
    try:
        start = datetime.strptime(str(fecha_desde or ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        end_day = datetime.strptime(str(fecha_hasta or ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HTTPException(400, "Selecciona fechas válidas en formato YYYY-MM-DD.") from exc
    if end_day < start:
        raise HTTPException(400, "La fecha final no puede ser anterior a la inicial.")
    if (end_day - start).days > 366:
        raise HTTPException(400, "El rango máximo para liquidaciones es de 366 días.")
    return start, end_day + timedelta(days=1)


def _operator_payment_catalog_map(sb: Any, table: str, ids: set[int], uid: str, pid: int) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = (
        sb.table(table)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .in_("id", sorted(ids))
        .execute()
        .data
        or []
    )
    return {int(row["id"]): row for row in rows if row.get("id") is not None}


def _operator_payment_trip_date(row: dict[str, Any]) -> str:
    return _first_text(row.get("fecha_hora_salida"), row.get("fecha_salida"), row.get("created_at"))[:10]


def _operator_payment_tariff_for_trip(
    tariffs: list[dict[str, Any]],
    operador_id: int,
    ruta_id: int,
    trip_date: str,
) -> Optional[dict[str, Any]]:
    matches = []
    for tariff in tariffs:
        if int(tariff.get("ruta_id") or 0) != ruta_id:
            continue
        assigned = int(tariff.get("operador_id") or 0)
        if assigned not in {0, operador_id}:
            continue
        matches.append(tariff)
    matches.sort(key=lambda item: (
        1 if int(item.get("operador_id") or 0) == operador_id else 0,
        int(item.get("id") or 0),
    ), reverse=True)
    return matches[0] if matches else None


def _operator_payment_hours(row: dict[str, Any], route: dict[str, Any], tariff: dict[str, Any]) -> tuple[float, str]:
    meta = _parse_json_value(row.get("defaults_json") or row.get("metadata"), {})
    start_text = _first_text(row.get("fecha_inicio_real"), meta.get("fecha_inicio_real"), meta.get("inicio_viaje_at"))
    end_text = _first_text(row.get("fecha_fin_real"), row.get("fecha_entrega_confirmada"), meta.get("fecha_fin_real"), meta.get("finalizado_at"))
    if start_text and end_text:
        try:
            started = datetime.fromisoformat(start_text.replace("Z", "+00:00"))
            ended = datetime.fromisoformat(end_text.replace("Z", "+00:00"))
            hours = (ended - started).total_seconds() / 3600
            if hours > 0:
                return round(hours, 4), "horas reales"
        except ValueError:
            pass
    configured = _num(tariff.get("horas"))
    if configured > 0:
        return round(configured, 4), "horas configuradas en tarifa"
    minutes = _num(row.get("duracion_estimada_min") or route.get("duracion_estimada_min"))
    return round(minutes / 60, 4), "duración estimada de ruta"


def _operator_load_invoice_folio(row: dict[str, Any], meta: dict[str, Any]) -> str:
    """Return the merchandise invoice folio, never a Carta Porte UUID/IdCCP."""
    detected = meta.get("documento_detectado") if isinstance(meta.get("documento_detectado"), dict) else {}
    factura = meta.get("factura_carga") if isinstance(meta.get("factura_carga"), dict) else {}
    serie = _first_text(detected.get("serie"), meta.get("serie_factura_carga"))
    number = _first_text(detected.get("folio_numero"), meta.get("numero_factura_carga"))
    serie_number = " ".join(value for value in (serie, number) if value).strip()
    return _first_text(
        serie_number,
        row.get("folio_factura_carga"),
        row.get("folio_factura"),
        row.get("folio_carga"),
        meta.get("folio_factura_carga"),
        meta.get("folio_factura"),
        meta.get("folio_carga"),
        detected.get("folio_display"),
        detected.get("folio"),
        factura.get("folio_display"),
        factura.get("folio"),
        "Sin folio de factura",
    )


def _operator_payment_preview(
    token: str,
    uid: str,
    pid: int,
    fecha_desde: str,
    fecha_hasta: str,
    operador_id: int = 0,
) -> dict[str, Any]:
    start, end = _operator_payment_dates(fecha_desde, fecha_hasta)
    sb = _sb(token)
    trips: list[dict[str, Any]] = []
    page_size = min(TRV2_LIST_LIMIT_MAX, 1000)
    max_rows = 20_000
    while len(trips) < max_rows:
        query = (
            sb.table(TBL_VIAJES)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .gte("fecha_hora_salida", start.isoformat())
            .lt("fecha_hora_salida", end.isoformat())
            .order("fecha_hora_salida")
            .range(len(trips), len(trips) + page_size - 1)
        )
        if operador_id:
            query = query.eq("chofer_id", operador_id)
        page = query.execute().data or []
        trips.extend(page)
        if len(page) < page_size:
            break
    if len(trips) >= max_rows:
        raise HTTPException(
            422,
            "Hay más de 20,000 viajes en el rango. Reduce las fechas o filtra por operador para calcular la nómina completa.",
        )
    payable = []
    for row in trips:
        meta = _parse_json_value(row.get("defaults_json") or row.get("metadata"), {})
        status = _first_text(row.get("status"), row.get("estatus"), row.get("operacion_status"), meta.get("status")).lower()
        if any(word in status for word in ("cancel", "elimin")) or meta.get("eliminado_transporte_v2"):
            continue
        if int(row.get("chofer_id") or row.get("operador_id") or 0) <= 0:
            continue
        payable.append(row)

    operator_ids = {int(row.get("chofer_id") or row.get("operador_id") or 0) for row in payable}
    route_ids = {int(row.get("ruta_id") or 0) for row in payable if row.get("ruta_id")}
    client_ids = {int(row.get("cliente_id") or 0) for row in payable if row.get("cliente_id")}
    operators = _operator_payment_catalog_map(sb, TBL_OPERADORES, operator_ids, uid, pid)
    routes = _operator_payment_catalog_map(sb, TBL_RUTAS, route_ids, uid, pid)
    clients = _operator_payment_catalog_map(sb, TBL_CLIENTES, client_ids, uid, pid)
    tariffs = (
        sb.table(TBL_TARIFAS_OPERADOR)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("activo", True)
        .order("created_at", desc=True)
        .execute()
        .data
        or []
    )
    trip_ids = [int(row["id"]) for row in payable if row.get("id")]
    liquidated_ids: set[int] = set()
    liquidation_by_trip: dict[int, dict[str, Any]] = {}
    if trip_ids:
        existing = (
            sb.table("tr_liquidacion_items")
            .select("viaje_id,subtotal,gastos,metadata")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .in_("viaje_id", trip_ids)
            .execute()
            .data
            or []
        )
        liquidated_ids = {int(item["viaje_id"]) for item in existing if item.get("viaje_id")}
        liquidation_by_trip = {int(item["viaje_id"]): item for item in existing if item.get("viaje_id")}

    items = []
    for row in payable:
        trip_id = int(row.get("id") or 0)
        trip_meta = _parse_json_value(row.get("defaults_json") or row.get("metadata"), {})
        operational_expense = trip_meta.get("gasto_operativo") if isinstance(trip_meta.get("gasto_operativo"), dict) else {}
        liquidation_item = liquidation_by_trip.get(trip_id, {})
        liquidation_meta = _parse_json_value(liquidation_item.get("metadata"), {})
        op_id = int(row.get("chofer_id") or row.get("operador_id") or 0)
        route_id = int(row.get("ruta_id") or 0)
        client_id = int(row.get("cliente_id") or 0)
        route = routes.get(route_id, {})
        operator = operators.get(op_id, {})
        client = clients.get(client_id, {})
        trip_date = _operator_payment_trip_date(row)
        quantity_summary = _operator_trip_quantity_summary(row)
        route_meta = _meta(route)
        route_product_text = " ".join(str(value or "") for value in (
            route.get("nombre"), route.get("origen"), route.get("destino"), route.get("producto"),
            route_meta.get("familia_producto"), route_meta.get("producto"), route_meta.get("productos_permitidos"),
        )).lower()
        is_gas_lp_route = any(value in route_product_text for value in ("gas_lp", "gas lp", "gas l.p", "propane"))
        tariff = _operator_payment_tariff_for_trip(tariffs, op_id, route_id, trip_date)
        modality = _first_text((tariff or {}).get("modalidad"), "viaje").lower()
        quantity = 0.0
        base_label = ""
        if tariff:
            if modality == "viaje":
                quantity, base_label = 1.0, "viaje"
            elif modality == "kilometro":
                quantity = _num((tariff or {}).get("distancia_km") or row.get("distancia_km") or route.get("distancia_km"))
                base_label = "km"
            elif modality == "hora":
                quantity, base_label = _operator_payment_hours(row, route, tariff)
        rate = _num((tariff or {}).get("tarifa"))
        amount = round(rate * quantity, 2) if tariff and quantity > 0 else 0.0
        route_name = _first_text(
            route.get("nombre"),
            f"{_first_text(route.get('origen'), route.get('nombre_origen'), 'Origen')} → {_first_text(route.get('destino'), route.get('nombre_destino'), 'Destino')}",
        )
        items.append({
            "viaje_id": trip_id,
            "fecha": trip_date,
            "operador_id": op_id,
            "operador": _first_text(operator.get("nombre"), f"Operador #{op_id}"),
            "ruta_id": route_id or None,
            "ruta": route_name if route_id else "Sin ruta",
            "cliente_id": client_id or None,
            "cliente": _first_text(client.get("nombre"), row.get("cliente_nombre"), "Sin cliente"),
            "folio": _operator_load_invoice_folio(row, trip_meta),
            "origen": _first_text(route.get("origen"), route.get("nombre_origen"), row.get("origen"), trip_meta.get("origen")),
            "destino": _first_text(route.get("destino"), route.get("nombre_destino"), row.get("destino"), trip_meta.get("destino")),
            "producto": "Gas LP" if is_gas_lp_route else _first_text(quantity_summary.get("producto"), trip_meta.get("producto_nombre"), "Petrolífero"),
            "modalidad": modality if tariff else "sin_tarifa",
            "tarifa_id": (tariff or {}).get("id"),
            "tarifa": round(rate, 4),
            "cantidad_base": round(quantity, 4),
            "base": base_label,
            "total": amount,
            "sin_tarifa": tariff is None or quantity <= 0,
            "ya_liquidado": trip_id in liquidated_ids,
            "litros": _num(quantity_summary.get("litros")),
            "kilos": _num(quantity_summary.get("kilos")),
            "kilometros": _num(row.get("distancia_km") or trip_meta.get("distancia_km") or route.get("distancia_km")),
            "gasto": _num(liquidation_item.get("gastos")) if liquidation_item else _num(operational_expense.get("monto")),
            "gasto_descripcion": _first_text(liquidation_meta.get("gasto_descripcion"), operational_expense.get("descripcion")),
            "pagado_total": _num(liquidation_item.get("subtotal")) if liquidation_item else 0,
        })
    pending_items = [item for item in items if not item["ya_liquidado"]]
    return {
        "ok": True,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "items": items,
        "summary": {
            "viajes": len(pending_items),
            "operadores": len({item["operador_id"] for item in pending_items}),
            "rutas": len({item["ruta_id"] for item in pending_items if item["ruta_id"]}),
            "sin_tarifa": sum(1 for item in pending_items if item["sin_tarifa"]),
            "ya_liquidados": sum(1 for item in items if item["ya_liquidado"]),
            "total_estimado": round(sum(item["total"] for item in pending_items if not item["sin_tarifa"]), 2),
        },
    }


def _normalize_permiso_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row or {})
    metadata = _parse_json_value(item.get("metadata"), {})
    item["tipo"] = _first_text(item.get("tipo"), metadata.get("tipo"), "Proveedor")
    familias_raw = _parse_json_value(item.get("familias_producto"), metadata.get("familias_producto") or [])
    if isinstance(familias_raw, str):
        familias_raw = [familias_raw]
    productos_raw = _parse_json_value(item.get("productos_permitidos"), metadata.get("productos_permitidos") or [])
    if isinstance(productos_raw, str):
        productos_raw = [productos_raw]
    fallback_producto = (familias_raw or productos_raw or [""])[0]
    item["producto"] = _producto_permiso_label(_first_text(item.get("producto"), metadata.get("producto"), fallback_producto))
    producto_family = _producto_permiso_family(item["producto"])
    producto_norm = _normalize_producto_value(item["producto"])
    item["familias_producto"] = [producto_family] if producto_family else familias_raw
    item["productos_permitidos"] = (
        ["Magna", "Premium", "Diésel"]
        if producto_norm in {"PETROLIFEROS", "GASOLINA", "GASOLINAS"}
        else ([item["producto"]] if producto_family else productos_raw)
    )
    item["permiso_cre"] = _first_text(item.get("permiso_cre"), metadata.get("permiso_cre"), metadata.get("permiso"), item.get("permiso"))
    item["permiso_almacenamiento_terminal"] = _first_text(
        item.get("permiso_almacenamiento_terminal"),
        metadata.get("permiso_almacenamiento_terminal"),
    )
    item["rfc"] = _first_text(item.get("rfc")).upper()
    item["nombre"] = _first_text(item.get("nombre"))
    item["activo"] = item.get("activo") is not False
    item["metadata"] = metadata
    return item


def _normalize_permiso_value(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().upper())


def _normalize_rfc_value(value: Any) -> str:
    return re.sub(r"[^A-ZÑ&0-9]", "", str(value or "").strip().upper())


def _normalize_match_text(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.upper().replace("&", " Y ")
    text = re.sub(r"\b(S\.?\s*A\.?|DE|C\.?\s*V\.?|SAPI|S\.?\s*DE\s*R\.?\s*L\.?|RL|MI|SOCIEDAD|ANONIMA|CAPITAL|VARIABLE)\b", " ", text)
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_producto_value(value: Any) -> str:
    text = str(value or "").strip().upper()
    text = (
        text.replace("Á", "A")
        .replace("É", "E")
        .replace("Í", "I")
        .replace("Ó", "O")
        .replace("Ú", "U")
        .replace(".", "")
    )
    compact = re.sub(r"\s+", "", text)
    if compact == "15111510":
        return "GASLP"
    if compact.startswith("151015"):
        return "PETROLIFEROS"
    if "PETROLIF" in compact:
        return "PETROLIFEROS"
    if ("GAS" in compact and "LP" in compact) or "GASLICUADODEPETROLEO" in compact:
        return "GASLP"
    if "DIESEL" in compact:
        return "DIESEL"
    if "MAGNA" in compact:
        return "MAGNA"
    if "PREMIUM" in compact:
        return "PREMIUM"
    return compact


def _producto_permiso_family(value: Any) -> str:
    return transport_product_family(value)


def _producto_permiso_label(value: Any) -> str:
    family = _producto_permiso_family(value)
    if family == "gas_lp":
        return "Gas LP"
    if family == "petroliferos":
        return "Petrolíferos"
    return _first_text(value)


def _permiso_product_family_match(row: dict[str, Any], producto_text: Any) -> bool:
    metadata = _parse_json_value(row.get("metadata"), {})
    familias = _parse_json_value(row.get("familias_producto"), [])
    productos = _parse_json_value(row.get("productos_permitidos"), [])
    if isinstance(metadata, dict):
        familias = familias or _parse_json_value(metadata.get("familias_producto"), [])
        productos = productos or _parse_json_value(metadata.get("productos_permitidos"), [])
    if isinstance(familias, str):
        familias = [familias]
    if isinstance(productos, str):
        productos = [productos]
    return transport_products_match_permit(producto_text, productos or [], familias or [], row.get("producto"))


def _resolve_client_match(client_rows: list[dict[str, Any]], detected: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    detected_rfc = _normalize_rfc_value(_first_text(
        detected.get("cliente_rfc"),
        detected.get("receptor_rfc"),
        detected.get("rfc_receptor"),
    ))
    detected_name = _normalize_match_text(_first_text(
        detected.get("cliente_nombre"),
        detected.get("receptor_nombre"),
        detected.get("nombre_receptor"),
    ))
    detected_cp = re.sub(r"\D+", "", _first_text(detected.get("cp_receptor"), detected.get("domicilio_fiscal_receptor")))
    active_rows = [row for row in client_rows if row.get("activo") is not False]
    diagnostics: dict[str, Any] = {
        "detected_rfc": detected_rfc,
        "detected_name": detected_name,
        "detected_cp": detected_cp,
        "method": "",
    }
    if detected_rfc:
        exact = next((row for row in active_rows if _normalize_rfc_value(row.get("rfc")) == detected_rfc), None)
        if exact:
            diagnostics["method"] = "rfc_exact"
            return exact, diagnostics
    if detected_cp and detected_name:
        cp_name = next((
            row for row in active_rows
            if re.sub(r"\D+", "", _first_text(row.get("cp"))) == detected_cp
            and (
                _normalize_match_text(row.get("nombre")) == detected_name
                or detected_name in _normalize_match_text(row.get("nombre"))
                or _normalize_match_text(row.get("nombre")) in detected_name
            )
        ), None)
        if cp_name:
            diagnostics["method"] = "cp_name"
            return cp_name, diagnostics
    if detected_name:
        name_match = next((
            row for row in active_rows
            if _normalize_match_text(row.get("nombre")) == detected_name
            or detected_name in _normalize_match_text(row.get("nombre"))
            or _normalize_match_text(row.get("nombre")) in detected_name
        ), None)
        if name_match:
            diagnostics["method"] = "name"
            return name_match, diagnostics
    diagnostics["method"] = "not_found"
    diagnostics["catalog_count"] = len(active_rows)
    return {}, diagnostics


def _resolve_product_match(product_rows: list[dict[str, Any]], detected: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    clave = _first_text(detected.get("clave_sat"), detected.get("clave_producto"), detected.get("clave_prodserv_cfdi"))
    producto_text = _first_text(detected.get("producto"), detected.get("descripcion"))
    producto_norm = _normalize_producto_value(producto_text)
    active_rows = [row for row in product_rows if row.get("activo") is not False]
    diagnostics: dict[str, Any] = {
        "detected_clave": clave,
        "detected_producto": producto_text,
        "detected_producto_norm": producto_norm,
        "method": "",
    }
    if clave:
        exact = next((
            row for row in active_rows
            if clave in {
                _first_text(row.get("clave_producto")),
                _first_text(row.get("clave_prodserv_cfdi")),
            }
        ), None)
        if exact:
            diagnostics["method"] = "clave_sat"
            return exact, diagnostics
    if producto_norm:
        exact_name = next((
            row for row in active_rows
            if producto_norm in {
                _normalize_producto_value(row.get("nombre")),
                _normalize_producto_value(row.get("descripcion")),
                _normalize_producto_value(_parse_json_value(row.get("metadata"), {}).get("tipo_producto")),
            }
        ), None)
        if exact_name:
            diagnostics["method"] = "producto_norm"
            return exact_name, diagnostics
    if len(active_rows) == 1:
        diagnostics["method"] = "single_product_fallback"
        return active_rows[0], diagnostics
    diagnostics["method"] = "not_found"
    diagnostics["catalog_count"] = len(active_rows)
    return {}, diagnostics


def _permiso_payload(data: dict[str, Any], settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    fiscal = ((settings or {}).get("perfil_fiscal") or {}) if isinstance(settings, dict) else {}
    rfc = str(data.get("rfc") or fiscal.get("rfc_contribuyente") or "").strip().upper()
    if not _valid_rfc(rfc):
        raise HTTPException(400, "RFC inválido o faltante en Configuración. Guarda el RFC del contribuyente antes de registrar el permiso.")
    nombre = str(data.get("nombre") or fiscal.get("nombre_fiscal") or "").strip()
    tipo = str(data.get("tipo") or "Transportista").strip()
    producto = _producto_permiso_label(data.get("producto") or "")
    producto_family = _producto_permiso_family(producto)
    producto_norm = _normalize_producto_value(producto)
    permiso_cre = str(data.get("permiso_cre") or data.get("permiso") or "").strip()
    if not nombre or not tipo or not producto or not permiso_cre:
        raise HTTPException(400, "Faltan campos requeridos: producto, permiso CRE o nombre fiscal en Configuración.")
    metadata = _parse_json_value(data.get("metadata"), {})
    if not isinstance(metadata, dict):
        metadata = {}
    metadata.pop(LPG_COMPOSITION_KEY, None)  # Only the dedicated audited endpoint may set composition.
    metadata.update({
        "tipo": tipo,
        "producto": producto,
        "familias_producto": [producto_family] if producto_family else [],
        "productos_permitidos": (
            ["Magna", "Premium", "Diésel"]
            if producto_norm in {"PETROLIFEROS", "GASOLINA", "GASOLINAS"}
            else [producto]
        ),
        "permiso_cre": permiso_cre,
        "permiso_almacenamiento_terminal": str(data.get("permiso_almacenamiento_terminal") or "").strip(),
    })
    return {
        "rfc": rfc,
        "nombre": nombre,
        "tipo": tipo,
        "producto": producto,
        "permiso_cre": permiso_cre,
        "permiso_almacenamiento_terminal": str(data.get("permiso_almacenamiento_terminal") or "").strip(),
        "producto_default_id": data.get("producto_default_id") or None,
        "origen_default_id": data.get("origen_default_id") or None,
        "activo": data.get("activo") is not False,
        "metadata": metadata,
    }


def _migration_pending_response(message: str = "Migración pendiente: ejecuta transporte_v2_admin_operador_settings_20260616.sql.") -> JSONResponse:
    return JSONResponse({"ok": False, "needs_schema": True, "message": message}, status_code=409)


def _lookup_permiso_rfc(token: str, uid: str, pid: Optional[int], detected: dict[str, Any]) -> dict[str, Any]:
    rfc = _normalize_rfc_value(_first_text(detected.get("proveedor_rfc"), detected.get("emisor_rfc")))
    permiso_detectado = _first_text(detected.get("permiso"), detected.get("proveedor_permiso"))
    producto_detectado = _first_text(detected.get("producto"))
    if not rfc:
        return {"status": "sin_rfc", "message": "No se detectó RFC proveedor para validar permiso."}
    try:
        q = _sb(token).table(TBL_PROVEEDORES).select("*").eq("user_id", uid).eq("activo", True)
        if pid:
            q = q.eq("perfil_id", pid)
        rows = q.limit(200).execute().data or []
    except Exception as exc:
        if _is_missing_table_error(exc):
            return {"status": "schema_missing", "message": _missing_schema_payload(TBL_PROVEEDORES)["message"]}
        logger.info("Permiso/RFC lookup omitido rfc=%s: %s", rfc, exc)
        return {"status": "error", "message": "No se pudo validar permiso/RFC en este momento."}
    normalized = [
        _normalize_permiso_row(row)
        for row in rows
        if _normalize_rfc_value(row.get("rfc")) == rfc
    ]
    if not normalized:
        return {
            "status": "no_registrado",
            "message": "Proveedor sin permiso registrado. Agrega este RFC/permiso en Administración > Permisos / RFC antes de generar reportes SAT.",
            "rfc": rfc,
            "permiso_detectado": permiso_detectado,
            "producto_detectado": producto_detectado,
        }
    permiso_norm = _normalize_permiso_value(permiso_detectado)
    producto_norm = _normalize_producto_value(producto_detectado)
    exact = next((
        row for row in normalized
        if permiso_norm
        and _normalize_permiso_value(row.get("permiso_cre")) == permiso_norm
        and (not producto_norm or _permiso_product_family_match(row, producto_detectado))
    ), None)
    if not exact:
        exact = next((row for row in normalized if permiso_norm and _normalize_permiso_value(row.get("permiso_cre")) == permiso_norm), None)
    if exact:
        return {"status": "registrado", "message": "Permiso registrado.", "item": exact}
    if not permiso_norm:
        with_permiso = next((row for row in normalized if _normalize_permiso_value(row.get("permiso_cre"))), None)
        if with_permiso:
            return {
                "status": "registrado",
                "message": "Permiso registrado.",
                "item": with_permiso,
                "permiso_detectado": with_permiso.get("permiso_cre"),
                "producto_detectado": producto_detectado,
            }
    if any(not _normalize_permiso_value(row.get("permiso_cre")) for row in normalized):
        return {
            "status": "permiso_faltante",
            "message": "RFC registrado, falta permiso CRE.",
            "items": normalized,
            "permiso_detectado": permiso_detectado,
            "producto_detectado": producto_detectado,
        }
    return {
        "status": "permiso_difiere",
        "message": "RFC registrado, permiso distinto.",
        "items": normalized,
        "permiso_detectado": permiso_detectado,
        "producto_detectado": producto_detectado,
    }


def _meta(row: dict[str, Any]) -> dict[str, Any]:
    defaults = _parse_json_value(row.get("defaults_json"), {})
    legacy = _parse_json_value(row.get("metadata"), {})
    merged: dict[str, Any] = {}
    if isinstance(legacy, dict):
        merged.update(legacy)
    if isinstance(defaults, dict):
        merged.update(defaults)
    return merged


def _first_product(row: dict[str, Any]) -> dict[str, Any]:
    productos = _parse_json_value(row.get("productos_json"), [])
    if isinstance(productos, list) and productos:
        first = productos[0]
        return first if isinstance(first, dict) else {}
    return {}


def _normalize_viaje_row(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row or {})
    meta = _meta(item)
    product = _first_product(item)
    item["metadata"] = meta
    item["cliente_id"] = item.get("cliente_id") or meta.get("cliente_id")
    item["operador_id"] = item.get("operador_id") or item.get("chofer_id")
    item["producto_id"] = item.get("producto_id") or item.get("producto_operacion_id") or product.get("producto_id")
    item["origen"] = _first_text(item.get("origen"), item.get("nombre_origen"), meta.get("origen_sugerido"))
    item["destino"] = _first_text(item.get("destino"), item.get("nombre_destino"), meta.get("destino_sugerido"))
    item["volumen_litros"] = _num(item.get("volumen_litros") or item.get("volumen_total_litros") or product.get("cantidad_litros"))
    item["peso_kg"] = _num(item.get("peso_kg") or product.get("peso_kg") or meta.get("peso_kg"))
    item["fecha_salida"] = _first_text(item.get("fecha_salida"), item.get("fecha_hora_salida"))
    item["fecha_llegada_estimada"] = _first_text(item.get("fecha_llegada_estimada"), item.get("fecha_hora_llegada"))
    item["estatus"] = _first_text(item.get("estatus"), item.get("status"), item.get("operacion_status"), "borrador")
    item["cliente_nombre"] = _first_text(item.get("nombre_receptor"), meta.get("cliente_nombre"), meta.get("receptor_nombre"))
    item["producto_descripcion"] = _first_text(product.get("descripcion"), meta.get("producto_descripcion"), meta.get("producto"))
    item["uuid_cfdi"] = _first_text(item.get("uuid_cfdi"), meta.get("uuid_carta_porte"), meta.get("carta_porte_uuid"), meta.get("cfdi_uuid"))
    item["id_ccp"] = _first_text(item.get("id_ccp"), meta.get("id_ccp"))
    item["carta_porte_status"] = _first_text(item.get("carta_porte_status"), meta.get("carta_porte_status"))
    item["vehiculo_alias"] = _first_text(item.get("vehiculo_alias"), meta.get("vehiculo_alias"))
    item["placas"] = _first_text(item.get("placas"), meta.get("placas"))
    item["remolque_placas"] = _first_text(item.get("remolque_placas"), meta.get("remolque_placas"))
    item["remolque_subtipo"] = _first_text(item.get("remolque_subtipo"), meta.get("remolque_subtipo"))
    item["factura_carga_pdf_url"] = _first_text(item.get("factura_carga_pdf_url"), meta.get("factura_carga", {}).get("url") if isinstance(meta.get("factura_carga"), dict) else "", meta.get("factura_operador", {}).get("url") if isinstance(meta.get("factura_operador"), dict) else "")
    item["factura_carga_nombre"] = _first_text(meta.get("factura_carga_nombre"), meta.get("factura_carga", {}).get("nombre") if isinstance(meta.get("factura_carga"), dict) else "", meta.get("factura_operador", {}).get("nombre") if isinstance(meta.get("factura_operador"), dict) else "")
    return item


def _apply_cfdi_cancelacion_to_viajes(
    token: str,
    uid: str,
    pid: Optional[int],
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    trip_ids = [int(item.get("id") or 0) for item in items if item.get("id")]
    if not trip_ids:
        return items
    try:
        query = (
            _sb(token)
            .table(TBL_CFDI)
            .select("viaje_id,status,cancelacion_status,cancelacion_resultado")
            .eq("user_id", uid)
            .eq("tipo_cfdi", "T")
            .in_("viaje_id", trip_ids)
        )
        if pid:
            query = query.eq("perfil_id", pid)
        cfdi_rows = query.execute().data or []
    except Exception as exc:
        logger.info("No se pudo cruzar cancelaciones CFDI para viajes Transporte v2: %s", exc)
        return items
    cancelled_trip_ids = {
        int(row.get("viaje_id") or 0)
        for row in cfdi_rows
        if row.get("viaje_id") and _cancelacion_fiscal_confirmada(row)
    }
    if not cancelled_trip_ids:
        return items
    for item in items:
        if int(item.get("id") or 0) not in cancelled_trip_ids:
            continue
        meta = dict(item.get("metadata") or {})
        meta["carta_porte_status"] = "cancelada"
        meta["carta_porte_cancelada"] = True
        item["metadata"] = meta
        item["carta_porte_status"] = "cancelada"
        item["carta_porte_cancelada"] = True
        item["status"] = "cancelado"
        item["estatus"] = "cancelado"
    return items


def _first_text(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _validation(validaciones: list[dict[str, str]], nivel: str, campo: str, mensaje: str) -> None:
    validaciones.append({"nivel": nivel, "campo": campo, "mensaje": mensaje})


def _req(validaciones: list[dict[str, str]], campo: str, value: Any, mensaje: str) -> None:
    if not _first_text(value):
        _validation(validaciones, "error", campo, mensaje)


def _warn(validaciones: list[dict[str, str]], campo: str, value: Any, mensaje: str) -> None:
    if not _first_text(value):
        _validation(validaciones, "warning", campo, mensaje)


def _catalog_row(token: str, uid: str, table_name: str, row_id: Optional[int], perfil_id: Optional[int]) -> dict[str, Any]:
    if not row_id:
        return {}
    try:
        query = _sb(token).table(table_name).select("*").eq("id", row_id).eq("user_id", uid).limit(1)
        if perfil_id:
            query = query.eq("perfil_id", perfil_id)
        rows = query.execute().data or []
        row = rows[0] if rows else {}
        table_to_catalog = {
            TBL_CLIENTES: "clientes",
            TBL_OPERADORES: "operadores",
            TBL_VEHICULOS: "vehiculos",
            TBL_PRODUCTOS: "productos",
            TBL_RUTAS: "rutas",
            TBL_ORIGENES: "origenes",
            TBL_DESTINOS: "destinos",
        }
        catalogo = table_to_catalog.get(table_name)
        return _normalize_catalog_row(catalogo, row) if catalogo and row else row
    except Exception as exc:
        if _is_missing_table_error(exc):
            return {}
        logger.info("Transporte v2 lookup opcional omitido table=%s id=%s: %s", table_name, row_id, exc)
        return {}


def _legacy_trip_required_id(value: Optional[int], field: str, label: str) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    if number <= 0:
        raise HTTPException(400, f"Para guardar en tr_viajes falta {label} ({field}).")
    return number


def _resolve_legacy_trip_row(uid: str, token: str, pid: Optional[int], payload: TransporteV2ViajeCreate) -> dict[str, Any]:
    chofer_id = _legacy_trip_required_id(payload.operador_id, "operador_id", "operador/chofer")
    vehiculo_id = _legacy_trip_required_id(payload.vehiculo_id, "vehiculo_id", "vehículo")
    fecha_salida = _parse_trip_datetime(payload.fecha_salida)
    fecha_llegada = _parse_trip_datetime(payload.fecha_llegada_estimada)
    if not fecha_salida:
        raise HTTPException(400, "Para guardar en tr_viajes falta fecha_salida.")

    cliente = _catalog_row(token, uid, TBL_CLIENTES, payload.cliente_id, pid)
    operador = _catalog_row(token, uid, TBL_OPERADORES, chofer_id, pid)
    vehiculo = _catalog_row(token, uid, TBL_VEHICULOS, vehiculo_id, pid)
    if vehiculo:
        vehiculo = _stamp_expand_vehicle_trailers(_sb(token), uid, pid, vehiculo)
    producto = _catalog_row(token, uid, TBL_PRODUCTOS, payload.producto_id, pid)
    ruta = _catalog_row(token, uid, TBL_RUTAS, payload.ruta_id, pid)
    if ruta:
        ruta = _stamp_expand_route_locations(_sb(token), uid, pid, ruta)

    if not cliente:
        raise HTTPException(400, "Cliente no encontrado para el perfil activo. Revisa RFC/nombre detectado antes de guardar.")
    if not operador:
        raise HTTPException(400, "Operador/chofer no encontrado para el perfil activo.")
    if not vehiculo:
        raise HTTPException(400, "Vehículo no encontrado para el perfil activo.")
    if not producto:
        raise HTTPException(400, "Producto no encontrado para el perfil activo. Revisa clave SAT/producto detectado antes de guardar.")

    origen = _first_text(ruta.get("nombre_origen"), ruta.get("origen"), payload.origen)
    destino = _first_text(ruta.get("nombre_destino"), ruta.get("destino"), payload.destino)
    cp_origen = _first_text(ruta.get("cp_origen"))
    cp_destino = _first_text(ruta.get("cp_destino"), cliente.get("cp"))
    producto_nombre = _first_text(producto.get("descripcion"), payload.producto_descripcion)
    clave_producto = _first_text(producto.get("clave_producto"), producto.get("clave_prodserv_cfdi"))
    permiso_operacion = _resolve_trip_transport_permit(
        _sb(token),
        uid,
        pid,
        _first_text(producto.get("tipo_producto"), producto_nombre),
        requested_id=payload.permiso_operacion_id,
        requested_number=payload.num_permiso_cne,
    )
    permiso_operacion_id = int(_num(permiso_operacion.get("id")) or 0)
    num_permiso_cne = _first_text(permiso_operacion.get("permiso_cre"))
    familia_producto = transport_product_family(_first_text(producto.get("tipo_producto"), producto_nombre))
    peso_kg = _num(payload.peso_kg)
    volumen = _num(payload.volumen_litros)
    tipo_cfdi = "T"
    payload_metadata = payload.metadata if isinstance(payload.metadata, dict) else {}
    doc_detected = payload_metadata.get("documento_detectado") if isinstance(payload_metadata.get("documento_detectado"), dict) else {}
    valor_mercancia = _num(
        payload_metadata.get("valor_mercancia")
        or payload_metadata.get("importe_carga")
        or payload_metadata.get("total")
        or doc_detected.get("valor_mercancia")
        or doc_detected.get("importe_carga")
        or doc_detected.get("total")
        or doc_detected.get("subtotal")
    )
    tarifa_calc = _resolve_tariff_calculation(
        token,
        uid,
        pid,
        cliente_id=payload.cliente_id,
        ruta=ruta,
        producto=producto,
        volumen_litros=volumen,
        peso_kg=peso_kg,
        usar_impuestos_perfil=True,
    )

    productos_json = [{
        "producto_id": payload.producto_id,
        "descripcion": producto_nombre,
        "clave_producto": clave_producto,
        "clave_subproducto": _first_text(producto.get("clave_subproducto")),
        "unidad": _first_text(producto.get("unidad"), "LTR"),
        "cantidad_litros": volumen,
        "peso_kg": peso_kg,
        "valor_mercancia": valor_mercancia,
        "material_peligroso": bool(producto.get("material_peligroso", False)),
        "clave_material_peligroso": _first_text(producto.get("clave_material_peligroso")),
        "embalaje": _first_text(producto.get("embalaje")),
    }]
    metadata = {
        "fase": "transporte_v2_fase_3",
        "source": "transporte_v2",
        "cliente_id": payload.cliente_id,
        "cliente_nombre": _first_text(cliente.get("nombre"), payload.cliente_nombre),
        "operador_nombre": _first_text(operador.get("nombre"), payload.operador_nombre),
        "vehiculo_alias": _first_text(vehiculo.get("alias"), payload.vehiculo_alias),
        "placas": _first_text(vehiculo.get("placas")),
        "remolque_id": vehiculo.get("remolque_id") or _meta(vehiculo).get("remolque_id"),
        "remolque_placas": _first_text(vehiculo.get("remolque_placas"), _meta(vehiculo).get("remolque_placas")),
        "remolque_subtipo": _first_text(vehiculo.get("remolque_subtipo"), _meta(vehiculo).get("remolque_subtipo")),
        "remolque2_id": vehiculo.get("remolque2_id") or _meta(vehiculo).get("remolque2_id"),
        "remolque2_placas": _first_text(vehiculo.get("remolque2_placas"), _meta(vehiculo).get("remolque2_placas")),
        "remolque2_subtipo": _first_text(vehiculo.get("remolque2_subtipo"), _meta(vehiculo).get("remolque2_subtipo")),
        "producto_descripcion": producto_nombre,
        "producto": producto_nombre,
        "permiso_operacion_id": permiso_operacion_id,
        "num_permiso_cne": num_permiso_cne,
        "familia_producto": familia_producto,
        "peso_kg": peso_kg,
        "valor_mercancia": valor_mercancia,
        "origen_sugerido": origen,
        "destino_sugerido": destino,
        "tarifa_calculo": tarifa_calc,
        "subtotal_flete": tarifa_calc.get("subtotal_flete", 0),
        "iva_flete": tarifa_calc.get("iva", 0),
        "retencion_flete": tarifa_calc.get("retencion", 0),
        "total_flete": tarifa_calc.get("total", 0),
        "observaciones_v2": payload.observaciones.strip(),
        **payload_metadata,
    }

    requested_status = _first_text(payload.estatus, "borrador").lower()
    if requested_status in {"draft"}:
        requested_status = "borrador"
    if requested_status not in {"borrador", "programado", "en_ruta", "timbrado", "cancelado", "error"}:
        requested_status = "borrador"

    return {
        "user_id": uid,
        "perfil_id": pid,
        "cliente_id": payload.cliente_id,
        "chofer_id": chofer_id,
        "operador_id": chofer_id,
        "vehiculo_id": vehiculo_id,
        "ruta_id": payload.ruta_id,
        "origen_id": ruta.get("origen_id") if ruta else None,
        "proveedor_id": ruta.get("proveedor_id"),
        "destino_id": ruta.get("destino_id") if ruta else None,
        "producto_operacion_id": payload.producto_id,
        "permiso_operacion_id": permiso_operacion_id,
        "num_permiso_cne": num_permiso_cne,
        "producto_id": payload.producto_id,
        "cp_origen": cp_origen,
        "nombre_origen": origen,
        "origen": origen,
        "cp_destino": cp_destino,
        "nombre_destino": destino,
        "destino": destino,
        "fecha_hora_salida": fecha_salida,
        "fecha_hora_llegada": fecha_llegada or None,
        "fecha_salida": fecha_salida,
        "fecha_llegada_estimada": fecha_llegada or None,
        "productos_json": json.dumps(productos_json, ensure_ascii=False),
        "volumen_total_litros": volumen,
        "volumen_litros": volumen,
        "peso_kg": peso_kg,
        "tipo_cfdi": tipo_cfdi,
        "tarifa_id": tarifa_calc.get("tarifa_id"),
        "subtotal_flete": tarifa_calc.get("subtotal_flete", 0),
        "retencion": tarifa_calc.get("retencion", 0),
        "rfc_receptor": _first_text(cliente.get("rfc")),
        "nombre_receptor": _first_text(cliente.get("nombre"), payload.cliente_nombre),
        "cp_receptor": _first_text(cliente.get("cp"), "20000"),
        "uso_cfdi": "S01",
        "regimen_fiscal_receptor": _first_text(cliente.get("regimen_fiscal"), "601"),
        "distancia_km": _num(ruta.get("distancia_km")) or 1,
        "duracion_estimada_min": int(_num(ruta.get("duracion_estimada_min")) or 0),
        "status": requested_status,
        "estatus": requested_status,
        "operacion_status": "asignado" if requested_status == "borrador" else requested_status,
        "carta_porte_status": "pendiente",
        "factura_status": "pendiente",
        "liquidacion_status": "pendiente",
        "documentos_status": "pendiente",
        "observaciones": payload.observaciones.strip(),
        "defaults_json": metadata,
        "metadata": metadata,
        "updated_at": _now_iso(),
    }


def _legacy_trip_patch_row(data: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    mapping = {
        "operador_id": "chofer_id",
        "vehiculo_id": "vehiculo_id",
        "ruta_id": "ruta_id",
        "producto_id": "producto_operacion_id",
        "origen": "nombre_origen",
        "destino": "nombre_destino",
        "volumen_litros": "volumen_total_litros",
        "fecha_salida": "fecha_hora_salida",
        "fecha_llegada_estimada": "fecha_hora_llegada",
        "estatus": "status",
        "observaciones": "observaciones",
        "metadata": "defaults_json",
    }
    for key, column in mapping.items():
        if key in data:
            value = data[key]
            if isinstance(value, str):
                value = value.strip()
            # `status` es el estado fiscal/documental y está restringido por
            # tr_viajes_status_check. Los cierres pertenecen al estado operativo.
            if key == "estatus" and str(value).lower() in {"finalizado", "cerrado", "entregado"}:
                row["operacion_status"] = "cerrado"
                continue
            row[column] = value
    return row


def _tipo_cfdi_sugerido(viaje: dict[str, Any], cliente: dict[str, Any], requested: str = "") -> str:
    # En la pestaña Carta Porte se emite únicamente CFDI Traslado con total cero.
    return "T"


def _is_hidrocarburo(text: str) -> bool:
    lower = (text or "").lower()
    needles = ("magna", "premium", "diesel", "diésel", "gasolina", "petrol", "hidrocarb", "combustible")
    return any(n in lower for n in needles)


def _requires_hidroypetro_subproducto(text: str) -> bool:
    """HidroYPetro se prepara para gasolina Magna/Premium/Diésel.

    SW Sapiens documenta el complemento concepto HidroYPetro v1.0 con
    Version, TipoPermiso, NumeroPermiso, ClaveHYP y SubProductoHYP.
    Gas LP no se fuerza aquí por default porque el flujo Gas LP actual no lo
    usa y debe confirmarse por caso fiscal antes de timbrar.
    """
    lower = (text or "").lower()
    return any(word in lower for word in ("magna", "premium", "diesel", "diésel", "gasolina"))


def _vehicle_config_requires_trailer(config: str) -> bool:
    return bool(re.search(r"[SR]", str(config or ""), re.I))


def _build_carta_porte_preview(
    viaje: dict[str, Any],
    cliente: dict[str, Any],
    operador: dict[str, Any],
    vehiculo: dict[str, Any],
    producto: dict[str, Any],
    ruta: dict[str, Any],
    tipo_cfdi: str = "",
    settings: Optional[dict[str, Any]] = None,
    permiso_transportista: Optional[dict[str, Any]] = None,
    pac_ready: bool = False,
    pac_message: str = "",
) -> dict[str, Any]:
    meta = _meta(viaje)
    route_meta = _meta(ruta)
    vehiculo_meta = _meta(vehiculo)
    producto_nombre = _first_text(producto.get("descripcion"), meta.get("producto_descripcion"))
    material_peligroso = bool(producto.get("material_peligroso")) or _is_hidrocarburo(producto_nombre)
    tipo = _tipo_cfdi_sugerido(viaje, cliente, tipo_cfdi)
    emisor = _emisor_from_settings(settings or _settings_defaults())
    emisor["num_permiso_cne"] = _first_text(viaje.get("num_permiso_cne"), (permiso_transportista or {}).get("permiso_cre"))

    preview = {
        "emisor": emisor,
        "receptor": {
            "nombre": _first_text(cliente.get("nombre"), meta.get("cliente_nombre")),
            "rfc": _first_text(cliente.get("rfc")),
            "cp": _first_text(cliente.get("cp")),
            "regimen_fiscal": _first_text(cliente.get("regimen_fiscal")),
            "uso_cfdi": _first_text(cliente.get("uso_cfdi"), "S01" if tipo == "T" else ""),
        },
        "origen": {
            "nombre": _first_text(ruta.get("nombre_origen"), ruta.get("origen"), viaje.get("nombre_origen"), viaje.get("origen")),
            "rfc": _first_text(route_meta.get("rfc_origen"), meta.get("rfc_origen"), meta.get("origen_rfc")),
            "cp": _first_text(ruta.get("cp_origen"), meta.get("cp_origen")),
            "estado": _first_text(route_meta.get("estado_origen"), meta.get("estado_origen")),
            "municipio": _first_text(route_meta.get("municipio_origen"), meta.get("municipio_origen")),
            "localidad": _first_text(route_meta.get("localidad_origen"), meta.get("localidad_origen")),
            "pais": _first_text(meta.get("pais_origen"), "MEX"),
            "calle": _first_text(route_meta.get("calle_origen"), meta.get("calle_origen")),
            "id_ubicacion": _first_text(route_meta.get("id_ubicacion_origen"), meta.get("id_ubicacion_origen")),
        },
        "destino": {
            "nombre": _first_text(ruta.get("nombre_destino"), ruta.get("destino"), viaje.get("nombre_destino"), viaje.get("destino")),
            "rfc": _first_text(route_meta.get("rfc_destino"), meta.get("rfc_destino"), meta.get("destino_rfc"), cliente.get("rfc")),
            "cp": _first_text(ruta.get("cp_destino"), meta.get("cp_destino")),
            "estado": _first_text(route_meta.get("estado_destino"), meta.get("estado_destino")),
            "municipio": _first_text(route_meta.get("municipio_destino"), meta.get("municipio_destino")),
            "localidad": _first_text(route_meta.get("localidad_destino"), meta.get("localidad_destino")),
            "pais": _first_text(meta.get("pais_destino"), "MEX"),
            "calle": _first_text(route_meta.get("calle_destino"), meta.get("calle_destino")),
            "id_ubicacion": _first_text(route_meta.get("id_ubicacion_destino"), meta.get("id_ubicacion_destino")),
        },
        "mercancia": {
            "descripcion": producto_nombre,
            "clave_producto_sat": _first_text(producto.get("clave_producto")),
            "clave_subproducto": _first_text(producto.get("clave_subproducto")),
            "cantidad": _num(viaje.get("volumen_litros")),
            "unidad": _first_text(producto.get("unidad"), "LTR"),
            "peso_kg": _num(viaje.get("peso_kg")),
            "material_peligroso": material_peligroso,
            "clave_material_peligroso": _first_text(producto.get("clave_material_peligroso"), meta.get("clave_material_peligroso")),
            "embalaje": _first_text(producto.get("embalaje"), meta.get("embalaje")),
        },
        "autotransporte": {
            "vehiculo": _first_text(vehiculo.get("alias"), meta.get("vehiculo_alias")),
            "placas": _first_text(vehiculo.get("placas"), meta.get("placas")),
            "config_vehicular": _first_text(vehiculo.get("config_vehicular"), meta.get("config_vehicular")),
            "anio_modelo": _first_text(vehiculo.get("anio"), meta.get("anio")),
            "peso_bruto_vehicular": _first_text(vehiculo.get("peso_bruto_vehicular"), meta.get("peso_bruto_vehicular")),
            "permiso_sct": _first_text(vehiculo.get("permiso_sct"), meta.get("permiso_sct")),
            "num_permiso_sct": _first_text(vehiculo.get("num_permiso_sct"), meta.get("num_permiso_sct")),
            "aseguradora_rc": _first_text(vehiculo.get("aseguradora_rc"), vehiculo.get("aseguradora"), meta.get("aseguradora_rc")),
            "poliza_rc": _first_text(vehiculo.get("poliza_rc"), vehiculo.get("poliza_seguro"), meta.get("poliza_rc")),
            "aseguradora_medio_ambiente": _first_text(vehiculo.get("aseguradora_medio_ambiente"), meta.get("aseguradora_medio_ambiente")),
            "poliza_medio_ambiente": _first_text(vehiculo.get("poliza_medio_ambiente"), meta.get("poliza_medio_ambiente")),
            "remolque_subtipo": _first_text(vehiculo.get("remolque_subtipo"), vehiculo_meta.get("remolque_subtipo"), meta.get("remolque_subtipo")),
            "remolque_placas": _first_text(vehiculo.get("remolque_placas"), vehiculo_meta.get("remolque_placas"), meta.get("remolque_placas")),
        },
        "figura_transporte": {
            "tipo_figura": "01",
            "nombre": _first_text(operador.get("nombre"), meta.get("operador_nombre")),
            "rfc": _first_text(operador.get("rfc_figura"), operador.get("rfc"), meta.get("operador_rfc")),
            "licencia": _first_text(operador.get("licencia"), meta.get("operador_licencia")),
            "cp": _first_text(operador.get("cp")),
            "estado": _first_text(operador.get("estado_sat")),
            "municipio": _first_text(operador.get("municipio_sat")),
            "localidad": _first_text(operador.get("localidad_sat")),
            "calle": _first_text(operador.get("domicilio")),
        },
        "fechas": {
            "salida": _first_text(viaje.get("fecha_salida")),
            "llegada_estimada": _first_text(viaje.get("fecha_llegada_estimada")),
        },
        "ruta": {
            "distancia_km": _num(ruta.get("distancia_km") or meta.get("distancia_km")),
        },
        "control_volumetrico_futuro": {
            "producto": producto_nombre,
            "volumen": _num(viaje.get("volumen_litros")),
            "unidad": _first_text(producto.get("unidad"), "LTR"),
            "origen": _first_text(ruta.get("nombre_origen"), ruta.get("origen"), viaje.get("nombre_origen"), viaje.get("origen")),
            "destino": _first_text(ruta.get("nombre_destino"), ruta.get("destino"), viaje.get("nombre_destino"), viaje.get("destino")),
            "vehiculo": _first_text(vehiculo.get("alias"), meta.get("vehiculo_alias")),
            "fecha_hora": _first_text(viaje.get("fecha_salida")),
            "uuid_cfdi": "Disponible después del timbrado.",
            "contraparte": _first_text(cliente.get("nombre"), meta.get("cliente_nombre")),
        },
    }

    validaciones: list[dict[str, str]] = []
    _req(validaciones, "viaje.cliente", preview["receptor"]["nombre"], "Falta cliente/receptor del viaje.")
    _req(validaciones, "viaje.origen", preview["origen"]["nombre"], "Falta origen del viaje.")
    _req(validaciones, "viaje.destino", preview["destino"]["nombre"], "Falta destino del viaje.")
    _req(validaciones, "viaje.fecha_salida", preview["fechas"]["salida"], "Falta fecha de salida.")
    _req(validaciones, "viaje.fecha_llegada_estimada", preview["fechas"]["llegada_estimada"], "Falta fecha de llegada estimada.")
    if preview["ruta"]["distancia_km"] <= 0:
        _validation(validaciones, "error", "ruta.distancia_km", "Falta distancia mayor a cero.")
    _req(validaciones, "mercancia.descripcion", preview["mercancia"]["descripcion"], "Falta producto/mercancía.")
    if preview["mercancia"]["cantidad"] <= 0:
        _validation(validaciones, "error", "mercancia.cantidad", "Falta volumen/cantidad mayor a cero.")
    if preview["mercancia"]["peso_kg"] <= 0:
        _validation(validaciones, "error", "mercancia.peso_kg", "Falta peso mayor a cero.")

    _warn(validaciones, "receptor.rfc", preview["receptor"]["rfc"], "Para CFDI Traslado el receptor fiscal será el mismo emisor con Uso CFDI S01.")

    _req(validaciones, "origen.cp", preview["origen"]["cp"], "Falta CP del origen.")
    _req(validaciones, "origen.id_ubicacion", preview["origen"]["id_ubicacion"], "Falta ID ubicación Carta Porte del origen.")
    _req(validaciones, "origen.rfc", preview["origen"]["rfc"], "Falta RFC remitente/destinatario del origen.")
    _warn(validaciones, "origen.estado", preview["origen"]["estado"], "Falta estado del origen.")
    _warn(validaciones, "origen.municipio", preview["origen"]["municipio"], "Falta municipio del origen.")
    _warn(validaciones, "origen.calle", preview["origen"]["calle"], "Falta calle del origen.")
    _req(validaciones, "destino.cp", preview["destino"]["cp"], "Falta CP del destino.")
    _req(validaciones, "destino.id_ubicacion", preview["destino"]["id_ubicacion"], "Falta ID ubicación Carta Porte del destino.")
    _req(validaciones, "destino.rfc", preview["destino"]["rfc"], "Falta RFC remitente/destinatario del destino.")
    _warn(validaciones, "destino.estado", preview["destino"]["estado"], "Falta estado del destino.")
    _warn(validaciones, "destino.municipio", preview["destino"]["municipio"], "Falta municipio del destino.")
    _warn(validaciones, "destino.calle", preview["destino"]["calle"], "Falta calle del destino.")

    _req(validaciones, "vehiculo.placas", preview["autotransporte"]["placas"], "Faltan placas del vehículo.")
    _req(validaciones, "vehiculo.config_vehicular", preview["autotransporte"]["config_vehicular"], "Falta configuración vehicular.")
    _req(validaciones, "vehiculo.anio_modelo", preview["autotransporte"]["anio_modelo"], "Falta año/modelo del vehículo.")
    _req(validaciones, "vehiculo.peso_bruto_vehicular", preview["autotransporte"]["peso_bruto_vehicular"], "Falta peso bruto vehicular.")
    _req(validaciones, "vehiculo.permiso_sct", preview["autotransporte"]["permiso_sct"], "Falta permiso SCT/SICT.")
    _req(validaciones, "vehiculo.num_permiso_sct", preview["autotransporte"]["num_permiso_sct"], "Falta número de permiso SCT/SICT.")
    _req(validaciones, "vehiculo.seguro_rc", preview["autotransporte"]["aseguradora_rc"], "Falta aseguradora de responsabilidad civil.")
    _req(validaciones, "vehiculo.poliza_rc", preview["autotransporte"]["poliza_rc"], "Falta póliza de responsabilidad civil.")
    if _vehicle_config_requires_trailer(preview["autotransporte"]["config_vehicular"]):
        _req(validaciones, "vehiculo.remolque_subtipo", preview["autotransporte"].get("remolque_subtipo"), f"El vehículo {preview['autotransporte']['config_vehicular']} requiere subtipo de remolque/semirremolque.")
        _req(validaciones, "vehiculo.remolque_placas", preview["autotransporte"].get("remolque_placas"), f"El vehículo {preview['autotransporte']['config_vehicular']} requiere placas de remolque/semirremolque.")

    _req(validaciones, "operador.nombre", preview["figura_transporte"]["nombre"], "Falta nombre del operador.")
    _req(validaciones, "operador.rfc", preview["figura_transporte"]["rfc"], "Falta RFC Figura del operador.")
    _req(validaciones, "operador.licencia", preview["figura_transporte"]["licencia"], "Falta licencia federal del operador.")

    _req(validaciones, "mercancia.clave_producto_sat", preview["mercancia"]["clave_producto_sat"], "Falta clave producto SAT de la mercancía.")
    if material_peligroso:
        _req(validaciones, "mercancia.clave_material_peligroso", preview["mercancia"]["clave_material_peligroso"], "Falta clave de material peligroso.")
        _req(validaciones, "mercancia.embalaje", preview["mercancia"]["embalaje"], "Falta embalaje de material peligroso.")
        _req(validaciones, "vehiculo.seguro_medio_ambiente", preview["autotransporte"]["aseguradora_medio_ambiente"], "Material peligroso requiere aseguradora medio ambiente.")
        _req(validaciones, "vehiculo.poliza_medio_ambiente", preview["autotransporte"]["poliza_medio_ambiente"], "Material peligroso requiere póliza medio ambiente.")
    if _requires_hidroypetro_subproducto(producto_nombre) and not preview["mercancia"]["clave_subproducto"]:
        _validation(
            validaciones,
            "warning",
            "mercancia.clave_subproducto",
            "Magna/Premium/Diésel requieren revisar SubProductoHYP para Complemento Hidrocarburos/Petrolíferos antes de timbrar CFDI Ingreso.",
        )

    errors = [item for item in validaciones if item["nivel"] == "error"]
    _append_emisor_errors(errors, preview["emisor"])
    if not preview["emisor"].get("num_permiso_cne"):
        errors.append({"nivel": "error", "campo": "emisor.permiso_transportista", "mensaje": "Falta permiso CRE transportista para el producto en Administración."})
    if not pac_ready:
        errors.append({"nivel": "error", "campo": "pac.sw_sapiens", "mensaje": pac_message or "SW Sapiens no está listo para timbrado."})
    validaciones = validaciones + [item for item in errors if item not in validaciones]
    ready_to_stamp = not errors
    return {
        "ok": True,
        "ready_to_stamp": ready_to_stamp,
        "datos_completos_para_fase_3": ready_to_stamp,
        "timbrado_habilitado": ready_to_stamp,
        "pac_configurado": pac_ready,
        "pac_mensaje": pac_message,
        "tipo_cfdi_sugerido": tipo,
        "preview": preview,
        "validaciones": validaciones,
        "resumen": {
            "cliente": preview["receptor"]["nombre"],
            "origen": preview["origen"]["nombre"],
            "destino": preview["destino"]["nombre"],
            "mercancia": preview["mercancia"]["descripcion"],
            "vehiculo": preview["autotransporte"]["vehiculo"] or preview["autotransporte"]["placas"],
            "operador": preview["figura_transporte"]["nombre"],
            "distancia_km": preview["ruta"]["distancia_km"],
            "volumen_litros": preview["mercancia"]["cantidad"],
            "peso_kg": preview["mercancia"]["peso_kg"],
            "tipo_cfdi_sugerido": tipo,
        },
    }


def _stamp_sb() -> Any:
    return get_supabase_admin()


def _stamp_row(sb: Any, table: str, row_id: Any, uid: str, pid: Optional[int]) -> dict[str, Any]:
    if not row_id:
        return {}
    q = sb.table(table).select("*").eq("id", row_id).eq("user_id", uid).limit(1)
    if pid:
        q = q.eq("perfil_id", pid)
    rows = q.execute().data or []
    return rows[0] if rows else {}


def _carta_porte_pdf_operational_context(
    sb: Any,
    uid: str,
    pid: Optional[int],
    viaje: dict[str, Any],
) -> dict[str, Any]:
    """Enriquece la representación impresa con Catálogos sin alterar el XML timbrado."""
    trip_meta = _meta(viaje)

    def catalog(table: str, catalog_name: str, row_id: Any) -> dict[str, Any]:
        try:
            return _normalize_catalog_row(catalog_name, _stamp_row(sb, table, row_id, uid, pid))
        except Exception as exc:
            logger.info("Catálogo %s no disponible para PDF Carta Porte: %s", catalog_name, exc)
            return {}

    vehicle_id = viaje.get("vehiculo_id") or trip_meta.get("vehiculo_id")
    vehicle = catalog(TBL_VEHICULOS, "vehiculos", vehicle_id)
    vehicle_meta = _meta(vehicle)
    trailers: list[dict[str, Any]] = []
    seen_trailer_ids: set[str] = set()
    for trailer_id in [
        vehicle.get("remolque_id") or vehicle_meta.get("remolque_id"),
        vehicle.get("remolque2_id") or vehicle_meta.get("remolque2_id"),
    ]:
        key = str(trailer_id or "").strip()
        if not key or key in seen_trailer_ids:
            continue
        seen_trailer_ids.add(key)
        trailer = catalog(TBL_REMOLQUES, "remolques", trailer_id)
        if trailer:
            trailers.append(trailer)

    route = catalog(TBL_RUTAS, "rutas", viaje.get("ruta_id") or trip_meta.get("ruta_id"))
    route_meta = _meta(route)
    origin_id = viaje.get("origen_id") or trip_meta.get("origen_id") or route.get("origen_id") or route_meta.get("origen_id")
    destination_id = viaje.get("destino_id") or trip_meta.get("destino_id") or route.get("destino_id") or route_meta.get("destino_id")
    origin = catalog(TBL_ORIGENES, "origenes", origin_id)
    destination = catalog(TBL_DESTINOS, "destinos", destination_id)

    return {
        "num_permiso_cne": _first_text(viaje.get("num_permiso_cne"), trip_meta.get("num_permiso_cne"), trip_meta.get("permiso_transportista")),
        "vehicle": vehicle,
        "trailers": trailers,
        "locations": {
            "origin": origin,
            "destination": destination,
        },
    }


def _build_carta_porte_location_id(row: dict[str, Any], target: str) -> str:
    prefix = "DE" if target == "destinos" else "OR"
    existing = _first_text(row.get("id_ubicacion_carta_porte"), row.get("id_ubicacion")).upper()
    if existing:
        match = re.search(r"(\d{1,6})$", existing)
        if re.fullmatch(r"(OR|DE)\d{6}", existing) and existing.startswith(prefix):
            return existing
        if match:
            return f"{prefix}{match.group(1)[-6:].zfill(6)}"
    try:
        row_id = int(row.get("id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    if row_id > 0:
        return f"{prefix}{row_id:06d}"
    base = _normalize_match_text(_first_text(row.get("nombre"), row.get("cp"), target))
    checksum = sum(ord(ch) for ch in base if ch.isalnum())
    return f"{prefix}{str(abs(checksum))[-6:].zfill(6)}"


def _ensure_stamp_location_id(
    sb: Any,
    table: str,
    row: dict[str, Any],
    uid: str,
    pid: Optional[int],
    target: str,
) -> str:
    if not row:
        return ""
    location_id = _build_carta_porte_location_id(row, target)
    current = _first_text(row.get("id_ubicacion_carta_porte"), row.get("id_ubicacion")).upper()
    if current == location_id or not row.get("id"):
        return location_id
    try:
        query = sb.table(table).update({
            "id_ubicacion_carta_porte": location_id,
            "updated_at": _now_iso(),
        }).eq("id", row.get("id")).eq("user_id", uid)
        if pid:
            query = query.eq("perfil_id", pid)
        query.execute()
    except Exception as exc:
        logger.info("No se pudo autocompletar IDUbicacion Carta Porte table=%s id=%s: %s", table, row.get("id"), exc)
    row["id_ubicacion_carta_porte"] = location_id
    return location_id


def _stamp_expand_route_locations(sb: Any, uid: str, pid: Optional[int], route: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(route or {})
    if not expanded.get("origen_id"):
        return expanded
    origen_raw = _stamp_row(sb, TBL_ORIGENES, expanded["origen_id"], uid, pid)
    if not origen_raw:
        return expanded
    origen = _normalize_catalog_row("origenes", origen_raw)
    expanded["proveedor_id"] = origen.get("proveedor_id")
    if not expanded.get("destino_id"):
        return expanded
    destino_raw = _stamp_row(sb, TBL_DESTINOS, expanded["destino_id"], uid, pid)
    if not destino_raw:
        return expanded
    meta = _meta(expanded)
    destino = _normalize_catalog_row("destinos", destino_raw)
    id_origen = _ensure_stamp_location_id(sb, TBL_ORIGENES, origen, uid, pid, "origenes")
    id_destino = _ensure_stamp_location_id(sb, TBL_DESTINOS, destino, uid, pid, "destinos")
    expanded["origen"] = _first_text(origen.get("nombre"), expanded.get("nombre_origen"), expanded.get("origen"))
    expanded["nombre_origen"] = _first_text(origen.get("nombre"), expanded.get("nombre_origen"), expanded.get("origen"))
    expanded["cp_origen"] = _first_text(origen.get("cp"), expanded.get("cp_origen"))
    expanded["destino"] = _first_text(destino.get("nombre"), expanded.get("nombre_destino"), expanded.get("destino"))
    expanded["nombre_destino"] = _first_text(destino.get("nombre"), expanded.get("nombre_destino"), expanded.get("destino"))
    expanded["cp_destino"] = _first_text(destino.get("cp"), expanded.get("cp_destino"))
    expanded["id_ubicacion_origen"] = _first_text(id_origen, expanded.get("id_ubicacion_origen"), meta.get("id_ubicacion_origen"))
    expanded["id_ubicacion_destino"] = _first_text(id_destino, expanded.get("id_ubicacion_destino"), meta.get("id_ubicacion_destino"))
    expanded["rfc_origen"] = _first_text(origen.get("rfc"), expanded.get("rfc_origen"), meta.get("rfc_origen"))
    expanded["rfc_destino"] = _first_text(destino.get("rfc"), expanded.get("rfc_destino"), meta.get("rfc_destino"))
    meta.update({
        "id_ubicacion_origen": expanded["id_ubicacion_origen"],
        "rfc_origen": expanded["rfc_origen"],
        "estado_origen": _first_text(origen.get("estado_sat"), meta.get("estado_origen")),
        "municipio_origen": _first_text(origen.get("municipio_sat"), meta.get("municipio_origen")),
        "localidad_origen": _first_text(origen.get("localidad_sat"), meta.get("localidad_origen")),
        "calle_origen": _first_text(origen.get("direccion"), meta.get("calle_origen")),
        "id_ubicacion_destino": expanded["id_ubicacion_destino"],
        "rfc_destino": expanded["rfc_destino"],
        "estado_destino": _first_text(destino.get("estado_sat"), meta.get("estado_destino")),
        "municipio_destino": _first_text(destino.get("municipio_sat"), meta.get("municipio_destino")),
        "localidad_destino": _first_text(destino.get("localidad_sat"), meta.get("localidad_destino")),
        "calle_destino": _first_text(destino.get("direccion"), meta.get("calle_destino")),
    })
    expanded["metadata"] = meta
    return expanded


def _stamp_expand_vehicle_trailers(sb: Any, uid: str, pid: Optional[int], vehiculo: dict[str, Any]) -> dict[str, Any]:
    expanded = dict(vehiculo or {})
    if not expanded:
        return expanded
    meta = _meta(expanded)
    trailer_specs = [
        ("remolque_id", "remolque"),
        ("remolque2_id", "remolque2"),
    ]
    for id_key, prefix in trailer_specs:
        trailer_id = expanded.get(id_key) or meta.get(id_key)
        if not trailer_id:
            continue
        trailer = _normalize_catalog_row("remolques", _stamp_row(sb, TBL_REMOLQUES, trailer_id, uid, pid))
        if not trailer:
            continue
        subtipo = _first_text(
            trailer.get("subtipo_remolque"),
            trailer.get("subtipo_remolque_sat"),
            trailer.get("subtipo_rem"),
            trailer.get("subtipo"),
        )
        placas = _first_text(trailer.get("placas"), trailer.get("placa"))
        economico = _first_text(trailer.get("alias"), trailer.get("numero_economico"))
        aseguradora = _first_text(trailer.get("aseguradora"), trailer.get("aseguradora_rc"))
        poliza = _first_text(trailer.get("poliza"), trailer.get("poliza_rc"), trailer.get("poliza_seguro"))
        if subtipo:
            expanded[f"{prefix}_subtipo"] = _first_text(expanded.get(f"{prefix}_subtipo"), meta.get(f"{prefix}_subtipo"), subtipo)
            meta[f"{prefix}_subtipo"] = expanded[f"{prefix}_subtipo"]
        if placas:
            expanded[f"{prefix}_placas"] = _first_text(expanded.get(f"{prefix}_placas"), meta.get(f"{prefix}_placas"), placas)
            meta[f"{prefix}_placas"] = expanded[f"{prefix}_placas"]
        if economico:
            expanded[f"{prefix}_numero_economico"] = _first_text(expanded.get(f"{prefix}_numero_economico"), meta.get(f"{prefix}_numero_economico"), economico)
            meta[f"{prefix}_numero_economico"] = expanded[f"{prefix}_numero_economico"]
        if aseguradora:
            meta[f"{prefix}_aseguradora"] = _first_text(meta.get(f"{prefix}_aseguradora"), aseguradora)
        if poliza:
            meta[f"{prefix}_poliza"] = _first_text(meta.get(f"{prefix}_poliza"), poliza)
        meta[id_key] = trailer_id
    if meta:
        expanded["metadata"] = meta
    return expanded


def _trip_transport_permit_candidates(
    sb: Any,
    uid: str,
    pid: Optional[int],
    producto_text: str,
) -> list[dict[str, Any]]:
    try:
        q = sb.table(TBL_PROVEEDORES).select("*").eq("user_id", uid).eq("activo", True)
        if pid:
            q = q.eq("perfil_id", pid)
        rows = [_normalize_permiso_row(row) for row in (q.limit(200).execute().data or [])]
    except Exception as exc:
        logger.info("Permisos transportista no disponibles para timbrado Transporte v2: %s", exc)
        return []
    transportista_tipos = {"TRANSPORTISTA", "CLIENTE", "PERMISIONARIO", "RAZONSOCIAL", "RAZON_SOCIAL"}
    return [
        row for row in rows
        if _normalize_producto_value(row.get("tipo")) in transportista_tipos
        and _normalize_permiso_value(row.get("permiso_cre"))
        and _permiso_product_family_match(row, producto_text)
    ]


def _resolve_trip_transport_permit(
    sb: Any,
    uid: str,
    pid: Optional[int],
    producto_text: str,
    *,
    requested_id: Any = None,
    requested_number: Any = "",
) -> dict[str, Any]:
    candidates = _trip_transport_permit_candidates(sb, uid, pid, producto_text)
    permit_id = int(_num(requested_id) or 0)
    permit_number = _normalize_permiso_value(requested_number)
    if permit_id:
        selected = next((row for row in candidates if int(_num(row.get("id")) or 0) == permit_id), None)
        if selected:
            return selected
        raise HTTPException(400, "El permiso seleccionado no existe, está inactivo o no corresponde a la familia del producto.")
    if permit_number:
        matches = [row for row in candidates if _normalize_permiso_value(row.get("permiso_cre")) == permit_number]
        if len(matches) == 1:
            return matches[0]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise HTTPException(400, "No hay un permiso CNE de transportista activo compatible con el producto del viaje.")
    raise HTTPException(409, {
        "code": "transport_permit_required",
        "message": "Hay varios permisos CNE compatibles. Selecciona el permiso exacto para este viaje.",
        "items": [
            {
                "id": row.get("id"),
                "num_permiso_cne": _first_text(row.get("permiso_cre")),
                "producto": _first_text(row.get("producto")),
            }
            for row in candidates
        ],
    })


def _stamp_transportista_permiso(sb: Any, uid: str, pid: Optional[int], producto_text: str) -> dict[str, Any]:
    """Compatibilidad para análisis: sólo infiere cuando la respuesta es inequívoca."""
    candidates = _trip_transport_permit_candidates(sb, uid, pid, producto_text)
    return candidates[0] if len(candidates) == 1 else {}


def _emisor_from_settings(settings: dict[str, Any]) -> dict[str, str]:
    fiscal = settings.get("perfil_fiscal") or {}
    return {
        "rfc": _first_text(fiscal.get("rfc_contribuyente")),
        "nombre": _first_text(fiscal.get("nombre_fiscal")),
        "regimen_fiscal": _first_text(fiscal.get("regimen_fiscal")),
        "cp": _first_text(fiscal.get("cp_fiscal")),
        "domicilio_fiscal": _first_text(fiscal.get("cp_fiscal")),
        "rfc_representante_legal": _first_text(fiscal.get("rfc_representante_legal")),
        "num_permiso_cne": "",
    }


def _sw_ready_state() -> tuple[bool, str, dict[str, Any]]:
    try:
        cfg = sw_runtime_config()
    except Exception as exc:
        return False, f"No se pudo leer configuración SW Sapiens: {exc}", {}
    if not cfg.get("has_credentials"):
        return False, "SW Sapiens sin credenciales configuradas."
    if not cfg.get("real_stamping_allowed"):
        return False, "SW Sapiens configurado, pero timbrado real bloqueado por variables de entorno."
    return True, "SW Sapiens listo para timbrado.", cfg


def _append_emisor_errors(errors: list[dict[str, str]], emisor: dict[str, Any]) -> None:
    for field, label in [
        ("rfc", "RFC emisor Transporte"),
        ("nombre", "Nombre fiscal emisor Transporte"),
        ("regimen_fiscal", "Régimen fiscal emisor"),
        ("domicilio_fiscal", "CP/lugar de expedición emisor"),
    ]:
        if not emisor.get(field):
            errors.append({"nivel": "error", "campo": f"emisor.{field}", "mensaje": f"Falta {label} en Administración > Configuración."})


def _stamp_internal_product_keys(producto: dict[str, Any], raw: dict[str, Any]) -> tuple[str, str, str]:
    text = " ".join(str(value or "") for value in [
        producto.get("tipo_producto"), producto.get("descripcion"), producto.get("nombre"),
        producto.get("clave_producto"), raw.get("clave_producto"), raw.get("descripcion"),
    ]).upper()
    sat_key = _first_text(producto.get("clave_producto"), raw.get("clave_prodserv_cfdi"), raw.get("clave_producto"))
    sub = _first_text(producto.get("clave_subproducto"), raw.get("clave_subproducto"))
    if str(sat_key).upper().startswith("PR"):
        internal = str(sat_key).upper()
    elif "151115" in text or "GAS L" in text or "GASLP" in text or "GAS LP" in text:
        internal = "PR12"
        sub = sub or "SP46"
        sat_key = sat_key if str(sat_key).isdigit() else "15111510"
    elif "15101515" in text or "PREMIUM" in text:
        internal = "PR07"
        sub = sub or "SP16"
        sat_key = sat_key if str(sat_key).isdigit() else "15101515"
    elif "15101514" in text or "MAGNA" in text or "REGULAR" in text:
        internal = "PR06"
        sub = sub or "SP1"
        sat_key = sat_key if str(sat_key).isdigit() else "15101514"
    elif "15101505" in text or "15101507" in text or "DIESEL" in text or "DIÉSEL" in text:
        internal = "PR05"
        sub = sub or "SP6"
        sat_key = sat_key if str(sat_key).isdigit() else "15101505"
    else:
        internal = "PR12"
        sub = sub or "SP46"
        sat_key = sat_key if str(sat_key).isdigit() else "15111510"
    return internal, sub, sat_key


def _stamp_make_producto(viaje: dict[str, Any], producto: dict[str, Any], settings: dict[str, Any]) -> ProductoTransporte:
    raw = _first_product(viaje)
    volumen = _num(viaje.get("volumen_total_litros") or viaje.get("volumen_litros") or raw.get("cantidad_litros"))
    peso = _num(viaje.get("peso_kg") or raw.get("peso_kg") or _meta(viaje).get("peso_kg"))
    product_factor = _num(producto.get("factor_kg_l") or producto.get("densidad_kg_l"))
    detected = _meta(viaje).get("documento_detectado") if isinstance(_meta(viaje).get("documento_detectado"), dict) else {}
    if volumen > 0 and detected.get("peso_kg_estimado") and product_factor:
        densidad = product_factor
    elif volumen > 0 and peso > 0:
        densidad = round(peso / volumen, 12)
    else:
        densidad = product_factor
    if densidad <= 0:
        raise HTTPException(
            422,
            "El producto no tiene conversión litros a kilos. Configúrala en Catálogos > Productos.",
        )
    internal_key, sub_key, sat_key = _stamp_internal_product_keys(producto, raw)
    importe = _num(
        viaje.get("subtotal_flete")
        or _meta(viaje).get("subtotal_flete")
        or _meta(viaje).get("importe_flete")
        or _meta(viaje).get("importe")
    )
    return ProductoTransporte(
        producto_operacion_id=viaje.get("producto_operacion_id") or viaje.get("producto_id") or producto.get("id"),
        clave_producto=internal_key,
        clave_subproducto=sub_key,
        volumen_litros=volumen,
        valor_mercancia=_num(raw.get("valor_mercancia") or _meta(viaje).get("valor_mercancia") or _meta(viaje).get("importe_carga") or _meta(viaje).get("total") or 0),
        importe=importe,
        descripcion=_first_text(producto.get("descripcion"), raw.get("descripcion"), _meta(viaje).get("producto")),
        clave_prodserv_cfdi=sat_key,
        unidad=_first_text(producto.get("unidad"), raw.get("unidad"), "LTR"),
        densidad_kg_l=densidad,
        material_peligroso=producto.get("material_peligroso") is not False,
        cve_material_peligroso=_first_text(producto.get("clave_material_peligroso"), raw.get("clave_material_peligroso")),
        embalaje=_first_text(producto.get("embalaje"), raw.get("embalaje"), "Z01"),
    )


def _stamp_vehicle_payload(vehiculo: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(vehiculo)
    remolques = []
    subtipo = _first_text(vehiculo.get("remolque_subtipo"), meta.get("remolque_subtipo"))
    placas = _first_text(vehiculo.get("remolque_placas"), meta.get("remolque_placas"))
    if subtipo and placas:
        remolques.append({"subtipo_rem": subtipo, "placas": placas})
    subtipo2 = _first_text(vehiculo.get("remolque2_subtipo"), meta.get("remolque2_subtipo"))
    placas2 = _first_text(vehiculo.get("remolque2_placas"), meta.get("remolque2_placas"))
    if subtipo2 and placas2:
        remolques.append({"subtipo_rem": subtipo2, "placas": placas2})
    seguros = []
    if _first_text(vehiculo.get("aseguradora_rc"), vehiculo.get("aseguradora")) and _first_text(vehiculo.get("poliza_rc"), vehiculo.get("poliza_seguro")):
        seguros.append({
            "tipo": "responsabilidad civil",
            "aseguradora": _first_text(vehiculo.get("aseguradora_rc"), vehiculo.get("aseguradora")),
            "poliza": _first_text(vehiculo.get("poliza_rc"), vehiculo.get("poliza_seguro")),
        })
    if _first_text(vehiculo.get("aseguradora_medio_ambiente")) and _first_text(vehiculo.get("poliza_medio_ambiente")):
        seguros.append({
            "tipo": "medio ambiente",
            "aseguradora": vehiculo.get("aseguradora_medio_ambiente"),
            "poliza": vehiculo.get("poliza_medio_ambiente"),
        })
    return {
        **vehiculo,
        "config_vehicular": _first_text(vehiculo.get("config_vehicular"), vehiculo.get("configuracion_vehicular"), "C2"),
        "aseguradora": _first_text(vehiculo.get("aseguradora_rc"), vehiculo.get("aseguradora")),
        "poliza_seguro": _first_text(vehiculo.get("poliza_rc"), vehiculo.get("poliza_seguro")),
        "num_permiso_sct": _first_text(vehiculo.get("num_permiso_sct"), vehiculo.get("numero_permiso_sct"), vehiculo.get("num_permiso")),
        "remolques": remolques,
        "seguros_operacion": seguros,
    }


def _vehicle_carta_porte_permit(vehiculo: dict[str, Any]) -> dict[str, Any]:
    tipo = _first_text(
        vehiculo.get("permiso_sct"),
        vehiculo.get("permiso_cre"),
        vehiculo.get("perm_sct"),
        _meta(vehiculo).get("permiso_sct"),
        _meta(vehiculo).get("permiso_cre"),
    ).upper()
    numero = _first_text(
        vehiculo.get("num_permiso_sct"),
        vehiculo.get("numero_permiso"),
        vehiculo.get("numero_permiso_sct"),
        _meta(vehiculo).get("num_permiso_sct"),
        _meta(vehiculo).get("numero_permiso"),
    )
    if not tipo or not numero:
        return {"ok": False, "error": "Vehículo sin PermSCT/NumPermisoSCT configurado."}
    if tipo not in TIPOS_PERMISO_SAT:
        return {"ok": False, "error": "Tipo de permiso SCT/SICT del vehículo fuera del catálogo SAT c_TipoPermiso."}
    return {
        "ok": True,
        "tipo_permiso": tipo,
        "numero_permiso": numero,
        "source": "vehiculo",
    }


def _retired_carta_porte_permits_catalog() -> None:
    raise HTTPException(
        410,
        "Catálogo Permisos Carta Porte retirado. Usa PermSCT/NumPermisoSCT en Vehículos y Permisos CRE del transportista en Administración.",
    )


def _stamp_build_context(
    *,
    uid: str,
    pid: Optional[int],
    viaje_id: int,
    actor: str,
    operador_id: Optional[int] = None,
) -> dict[str, Any]:
    sb = _stamp_sb()
    rows = (
        sb.table(TBL_VIAJES)
        .select("*")
        .eq("id", viaje_id)
        .eq("user_id", uid)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not rows:
        raise HTTPException(404, "Movimiento no encontrado para timbrar Carta Porte.")
    viaje_row = rows[0]
    if pid and int(viaje_row.get("perfil_id") or 0) != int(pid):
        raise HTTPException(403, "El movimiento no pertenece a la empresa activa.")
    pid = _profile_id(viaje_row.get("perfil_id") or pid)
    if operador_id and int(viaje_row.get("chofer_id") or 0) != int(operador_id):
        raise HTTPException(403, "El operador solo puede timbrar su viaje asignado.")
    if _first_text(viaje_row.get("uuid_cfdi"), _meta(viaje_row).get("uuid_carta_porte")) or str(viaje_row.get("status") or "").lower() == "timbrado":
        raise HTTPException(409, "Carta Porte ya timbrada")
    existing = (
        sb.table(TBL_CFDI)
        .select("id,uuid_sat,status")
        .eq("user_id", uid)
        .eq("viaje_id", viaje_id)
        .limit(1)
        .execute()
        .data
        or []
    )
    if any(_first_text(row.get("uuid_sat")) and str(row.get("status") or "").lower() != "cancelada" for row in existing):
        raise HTTPException(409, "Carta Porte ya timbrada")

    cliente = _normalize_catalog_row("clientes", _stamp_row(sb, TBL_CLIENTES, _meta(viaje_row).get("cliente_id"), uid, pid))
    operador = _normalize_catalog_row("operadores", _stamp_row(sb, TBL_OPERADORES, viaje_row.get("chofer_id"), uid, pid))
    vehiculo = _stamp_expand_vehicle_trailers(
        sb,
        uid,
        pid,
        _normalize_catalog_row("vehiculos", _stamp_row(sb, TBL_VEHICULOS, viaje_row.get("vehiculo_id"), uid, pid)),
    )
    producto = _normalize_catalog_row("productos", _stamp_row(sb, TBL_PRODUCTOS, viaje_row.get("producto_operacion_id"), uid, pid))
    ruta = _stamp_expand_route_locations(
        sb,
        uid,
        pid,
        _normalize_catalog_row("rutas", _stamp_row(sb, TBL_RUTAS, viaje_row.get("ruta_id"), uid, pid)),
    )
    settings = _load_settings("", uid, pid) if False else _deep_merge(_settings_defaults(), {})
    try:
        rows_settings = (
            sb.table(TBL_SETTINGS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .limit(1)
            .execute()
            .data
            or []
        )
        if rows_settings:
            data = _parse_json_value(rows_settings[0].get("data"), {})
            settings = _deep_merge(_settings_defaults(), data if isinstance(data, dict) else {})
    except Exception as exc:
        raise HTTPException(409, f"No se pudo cargar configuración fiscal Transporte: {exc}") from exc

    normalized_viaje = _normalize_viaje_row(viaje_row)
    if _num(viaje_row.get("subtotal_flete") or _meta(viaje_row).get("subtotal_flete")) <= 0:
        tarifa_calc = _resolve_tariff_calculation(
            "",
            uid,
            pid,
            cliente_id=_meta(viaje_row).get("cliente_id"),
            ruta=ruta,
            producto=producto,
            volumen_litros=_num(viaje_row.get("volumen_total_litros") or viaje_row.get("volumen_litros")),
            peso_kg=_num(viaje_row.get("peso_kg") or _meta(viaje_row).get("peso_kg")),
            sb_client=sb,
        )
        if tarifa_calc:
            viaje_row = dict(viaje_row)
            viaje_row["tarifa_id"] = tarifa_calc.get("tarifa_id")
            viaje_row["subtotal_flete"] = tarifa_calc.get("subtotal_flete", 0)
            viaje_row["retencion"] = tarifa_calc.get("retencion", 0)
            meta_tarifa = _meta(viaje_row)
            meta_tarifa["tarifa_calculo"] = tarifa_calc
            meta_tarifa["subtotal_flete"] = tarifa_calc.get("subtotal_flete", 0)
            meta_tarifa["iva_flete"] = tarifa_calc.get("iva", 0)
            meta_tarifa["retencion_flete"] = tarifa_calc.get("retencion", 0)
            meta_tarifa["total_flete"] = tarifa_calc.get("total", 0)
            viaje_row["defaults_json"] = meta_tarifa
            normalized_viaje = _normalize_viaje_row(viaje_row)
    product_text = _first_text(producto.get("tipo_producto"), producto.get("descripcion"), _meta(viaje_row).get("producto"))
    viaje_meta = _meta(viaje_row)
    permiso_transportista = _resolve_trip_transport_permit(
        sb,
        uid,
        pid,
        product_text,
        requested_id=viaje_row.get("permiso_operacion_id") or viaje_meta.get("permiso_operacion_id"),
        requested_number=viaje_row.get("num_permiso_cne") or viaje_meta.get("num_permiso_cne"),
    )
    emisor = _emisor_from_settings(settings)
    permiso_vehiculo = _vehicle_carta_porte_permit(vehiculo)
    if not permiso_vehiculo["ok"]:
        raise HTTPException(400, permiso_vehiculo["error"])
    vehiculo["productos_carta_porte"] = [producto]
    pac_ready, pac_message, _pac_cfg = _sw_ready_state()
    preview = _build_carta_porte_preview(
        normalized_viaje,
        cliente,
        operador,
        vehiculo,
        producto,
        ruta,
        "T",
        settings=settings,
        permiso_transportista=permiso_transportista,
        pac_ready=pac_ready,
        pac_message=pac_message,
    )
    errors = [item for item in preview.get("validaciones", []) if item.get("nivel") == "error"]
    emisor["num_permiso_cne"] = _first_text(viaje_row.get("num_permiso_cne"), permiso_transportista.get("permiso_cre"))

    producto_obj: Optional[ProductoTransporte] = None
    try:
        producto_obj = _stamp_make_producto(viaje_row, producto, settings)
    except Exception as exc:
        errors.append({"nivel": "error", "campo": "mercancia", "mensaje": f"Mercancía inválida para timbrar: {exc}"})

    if errors:
        raise HTTPException(400, {
            "ok": False,
            "message": "Faltan datos obligatorios para timbrar Carta Porte.",
            "errors": errors,
            "validaciones": preview.get("validaciones", []),
        })
    assert producto_obj is not None
    receptor_rfc = _first_text(viaje_row.get("rfc_receptor"), cliente.get("rfc"))
    receptor_nombre = _first_text(viaje_row.get("nombre_receptor"), cliente.get("nombre"))
    receptor_cp = _first_text(viaje_row.get("cp_receptor"), cliente.get("cp"))
    receptor_regimen = _first_text(viaje_row.get("regimen_fiscal_receptor"), cliente.get("regimen_fiscal"))
    route_meta = _meta(ruta)
    viaje_meta = _meta(viaje_row)
    origen_catalog = _normalize_catalog_row(
        "origenes",
        _stamp_row(sb, TBL_ORIGENES, viaje_row.get("origen_id") or ruta.get("origen_id"), uid, pid),
    )
    destino_catalog = _normalize_catalog_row(
        "destinos",
        _stamp_row(sb, TBL_DESTINOS, viaje_row.get("destino_id") or ruta.get("destino_id"), uid, pid),
    )
    origen_location_id = _ensure_stamp_location_id(sb, TBL_ORIGENES, origen_catalog, uid, pid, "origenes")
    destino_location_id = _ensure_stamp_location_id(sb, TBL_DESTINOS, destino_catalog, uid, pid, "destinos")
    id_ubicacion_origen = _first_text(
        route_meta.get("id_ubicacion_origen"),
        ruta.get("id_ubicacion_origen"),
        viaje_meta.get("id_ubicacion_origen"),
        origen_location_id,
        origen_catalog.get("id_ubicacion_carta_porte"),
    )
    id_ubicacion_destino = _first_text(
        route_meta.get("id_ubicacion_destino"),
        ruta.get("id_ubicacion_destino"),
        viaje_meta.get("id_ubicacion_destino"),
        destino_location_id,
        destino_catalog.get("id_ubicacion_carta_porte"),
    )
    tarifa_meta = viaje_meta.get("tarifa_calculo") if isinstance(viaje_meta.get("tarifa_calculo"), dict) else {}
    viaje_obj = ViajeCreate(
        perfil_id=pid,
        chofer_id=int(viaje_row.get("chofer_id")),
        vehiculo_id=int(viaje_row.get("vehiculo_id")),
        ruta_id=viaje_row.get("ruta_id"),
        origen_id=viaje_row.get("origen_id"),
        destino_id=viaje_row.get("destino_id"),
        producto_operacion_id=viaje_row.get("producto_operacion_id"),
        cp_origen=_first_text(viaje_row.get("cp_origen"), ruta.get("cp_origen")),
        nombre_origen=_first_text(viaje_row.get("nombre_origen"), ruta.get("nombre_origen"), ruta.get("origen")),
        rfc_origen=_first_text(route_meta.get("rfc_origen"), ruta.get("rfc_origen"), viaje_meta.get("rfc_origen"), origen_catalog.get("rfc")),
        id_ubicacion_origen=id_ubicacion_origen,
        estado_origen=_first_text(route_meta.get("estado_origen"), viaje_meta.get("estado_origen"), origen_catalog.get("estado_sat")),
        municipio_origen=_first_text(route_meta.get("municipio_origen"), viaje_meta.get("municipio_origen"), origen_catalog.get("municipio_sat")),
        localidad_origen=_first_text(route_meta.get("localidad_origen"), viaje_meta.get("localidad_origen"), origen_catalog.get("localidad_sat")),
        calle_origen=_first_text(route_meta.get("calle_origen"), viaje_meta.get("calle_origen"), origen_catalog.get("direccion")),
        cp_destino=_first_text(viaje_row.get("cp_destino"), ruta.get("cp_destino")),
        nombre_destino=_first_text(viaje_row.get("nombre_destino"), ruta.get("nombre_destino"), ruta.get("destino")),
        rfc_destino=_first_text(route_meta.get("rfc_destino"), ruta.get("rfc_destino"), viaje_meta.get("rfc_destino"), destino_catalog.get("rfc"), receptor_rfc),
        id_ubicacion_destino=id_ubicacion_destino,
        estado_destino=_first_text(route_meta.get("estado_destino"), viaje_meta.get("estado_destino"), destino_catalog.get("estado_sat")),
        municipio_destino=_first_text(route_meta.get("municipio_destino"), viaje_meta.get("municipio_destino"), destino_catalog.get("municipio_sat")),
        localidad_destino=_first_text(route_meta.get("localidad_destino"), viaje_meta.get("localidad_destino"), destino_catalog.get("localidad_sat")),
        calle_destino=_first_text(route_meta.get("calle_destino"), viaje_meta.get("calle_destino"), destino_catalog.get("direccion")),
        fecha_hora_salida=_first_text(viaje_row.get("fecha_hora_salida"), normalized_viaje.get("fecha_salida")),
        fecha_hora_llegada=_first_text(viaje_row.get("fecha_hora_llegada"), normalized_viaje.get("fecha_llegada_estimada")),
        productos=[producto_obj],
        tipo_cfdi="T",
        rfc_receptor=receptor_rfc,
        nombre_receptor=receptor_nombre,
        cp_receptor=receptor_cp,
        regimen_fiscal_receptor=receptor_regimen,
        uso_cfdi="S01",
        num_permiso_cne=emisor["num_permiso_cne"],
        iva_tasa=_num(tarifa_meta.get("iva_tasa") or 0.16),
        retencion_tasa=_num(tarifa_meta.get("retencion_tasa") or 0.04),
        aplica_iva=tarifa_meta.get("aplica_iva") is not False,
        aplica_retencion=tarifa_meta.get("aplica_retencion") is not False,
        distancia_km=_num(viaje_row.get("distancia_km") or ruta.get("distancia_km")) or 1.0,
        duracion_estimada_min=int(_num(viaje_row.get("duracion_estimada_min") or ruta.get("duracion_estimada_min"))),
    )
    return {
        "sb": sb,
        "uid": uid,
        "pid": pid,
        "viaje_row": viaje_row,
        "viaje_obj": viaje_obj,
        "emisor": emisor,
        "operador": {
            "nombre": operador.get("nombre"),
            "rfc": _first_text(operador.get("rfc_figura"), operador.get("rfc")),
            "licencia": operador.get("licencia"),
            "cp": operador.get("cp"),
            "estado": operador.get("estado_sat"),
            "municipio": operador.get("municipio_sat"),
            "localidad": operador.get("localidad_sat"),
            "calle": operador.get("domicilio"),
        },
        "vehiculo": _stamp_vehicle_payload(vehiculo),
        "productos": [producto_obj],
        "producto_dicts": [producto_obj.model_dump()],
        "actor": actor,
        "operador_actor_id": operador_id,
    }


def _stamp_update_viaje(sb: Any, uid: str, pid: Optional[int], viaje_id: int, payload: dict[str, Any]) -> None:
    payload = _strip_tr_viajes_legacy_columns(payload)
    attempts = [dict(payload), {k: v for k, v in payload.items() if k != "updated_at"}]
    last_error: Exception | None = None
    for attempt in attempts:
        try:
            q = sb.table(TBL_VIAJES).update(attempt).eq("id", viaje_id).eq("user_id", uid)
            if pid:
                q = q.eq("perfil_id", pid)
            q.execute()
            return
        except Exception as exc:
            last_error = exc
            if "updated_at" not in str(exc).lower():
                raise
    if last_error:
        raise last_error


def _try_delete_transport_rows(sb: Any, table: str, uid: str, pid: Optional[int], viaje_id: int, *, only_unstamped_cfdi: bool = False) -> int:
    try:
        query = sb.table(table).delete().eq("user_id", uid).eq("viaje_id", viaje_id)
        if pid:
            query = query.eq("perfil_id", pid)
        if only_unstamped_cfdi:
            query = query.or_("uuid_sat.is.null,uuid_sat.eq.")
        return len(query.execute().data or [])
    except Exception as exc:
        if _is_missing_table_error(exc):
            return 0
        raise


def _delete_unstamped_operator_trip(sb: Any, acc: dict[str, Any], trip: dict[str, Any]) -> bool:
    uid = acc.get("user_id")
    pid = _profile_id(acc.get("perfil_id"))
    viaje_id = int(trip.get("id") or 0)
    if not uid or not viaje_id:
        return False
    if _first_text(trip.get("uuid_cfdi"), _meta(trip).get("uuid_carta_porte"), _meta(trip).get("cfdi_uuid")):
        return False
    cfdi_query = (
        sb.table(TBL_CFDI)
        .select("id,uuid_sat,status")
        .eq("user_id", uid)
        .eq("viaje_id", viaje_id)
        .limit(25)
    )
    if pid:
        cfdi_query = cfdi_query.eq("perfil_id", pid)
    cfdi_rows = cfdi_query.execute().data or []
    if any(_first_text(row.get("uuid_sat")) and _first_text(row.get("status")).lower() != "cancelada" for row in cfdi_rows):
        return False
    for client in (sb, get_supabase_admin()):
        try:
            _try_delete_transport_rows(client, TBL_DOCUMENTOS, uid, pid, viaje_id)
            _try_delete_transport_rows(client, TBL_CFDI, uid, pid, viaje_id, only_unstamped_cfdi=True)
            query = client.table(TBL_VIAJES).delete().eq("id", viaje_id).eq("user_id", uid)
            if pid:
                query = query.eq("perfil_id", pid)
            deleted = query.execute().data or []
            if deleted:
                return True
        except Exception as exc:
            logger.info("No se pudo eliminar viaje operador sin timbrar con cliente actual viaje=%s: %s", viaje_id, exc)
    return False


def _ensure_operator_trip_deletable(trip: dict[str, Any]) -> None:
    meta = _meta(trip)
    status = _first_text(trip.get("status"), trip.get("estatus"), trip.get("operacion_status")).lower()
    if meta.get("source") != "portal_operador":
        raise HTTPException(409, "Solo puedes borrar cargas creadas desde el portal de operador.")
    if status not in {"", "borrador", "draft", "programado", "asignado", "pendiente", "error"}:
        raise HTTPException(409, "Este viaje ya avanzó de estado y no se puede borrar desde el portal.")
    if _first_text(trip.get("uuid_cfdi"), meta.get("uuid_carta_porte"), meta.get("cfdi_uuid")):
        raise HTTPException(409, "No se puede borrar una carga con Carta Porte timbrada.")


def _xml_local_name(tag: str) -> str:
    if "}" in tag:
        tag = tag.rsplit("}", 1)[1]
    if ":" in tag:
        tag = tag.rsplit(":", 1)[1]
    return tag


def _carta_porte_xml_ubicaciones(xml_pre_sw: str) -> list[dict[str, str]]:
    try:
        root = ET.fromstring(xml_pre_sw.encode("utf-8"))
    except Exception:
        return []
    ubicaciones: list[dict[str, str]] = []
    for ubicacion in root.iter():
        if _xml_local_name(ubicacion.tag) != "Ubicacion":
            continue
        domicilio = next((node for node in list(ubicacion) if _xml_local_name(node.tag) == "Domicilio"), None)
        ubicaciones.append({
            "tipo": _first_text(ubicacion.get("TipoUbicacion")),
            "id_ubicacion": _first_text(ubicacion.get("IDUbicacion")),
            "nombre": _first_text(ubicacion.get("NombreRemitenteDestinatario")),
            "rfc": _first_text(ubicacion.get("RFCRemitenteDestinatario")),
            "codigo_postal": _first_text(domicilio.get("CodigoPostal") if domicilio is not None else ""),
            "estado": _first_text(domicilio.get("Estado") if domicilio is not None else ""),
            "pais": _first_text(domicilio.get("Pais") if domicilio is not None else ""),
            "calle": _first_text(domicilio.get("Calle") if domicilio is not None else ""),
        })
    return ubicaciones


def _validate_carta_porte_xml_locations(xml_pre_sw: str) -> None:
    try:
        root = ET.fromstring(xml_pre_sw.encode("utf-8"))
    except Exception as exc:
        raise HTTPException(400, f"El XML previo a SW no se pudo leer: {exc}") from exc

    ubicaciones = [node for node in root.iter() if _xml_local_name(node.tag) == "Ubicacion"]
    cantidades = [node for node in root.iter() if _xml_local_name(node.tag) == "CantidadTransporta"]
    ids_por_tipo: dict[str, set[str]] = {"origen": set(), "destino": set()}
    errores: list[dict[str, str]] = []

    for idx, ubicacion in enumerate(ubicaciones, start=1):
        tipo = _first_text(ubicacion.get("TipoUbicacion")).lower()
        id_ubicacion = _first_text(ubicacion.get("IDUbicacion")).upper()
        domicilio = next((node for node in list(ubicacion) if _xml_local_name(node.tag) == "Domicilio"), None)
        if not id_ubicacion:
            errores.append({
                "nivel": "error",
                "campo": f"ubicaciones[{idx}].IDUbicacion",
                "mensaje": "Falta IDUbicacion en una ubicación Carta Porte.",
            })
            continue
        if not re.fullmatch(r"(OR|DE)\d{6}", id_ubicacion):
            errores.append({
                "nivel": "error",
                "campo": f"ubicaciones[{idx}].IDUbicacion",
                "mensaje": f"IDUbicacion inválido: {id_ubicacion}. Debe ser OR/DE + 6 dígitos.",
            })
        if tipo.startswith("origen"):
            if id_ubicacion and not id_ubicacion.startswith("OR"):
                errores.append({
                    "nivel": "error",
                    "campo": f"ubicaciones[{idx}].IDUbicacion",
                    "mensaje": f"IDUbicacion de origen debe iniciar con OR: {id_ubicacion}.",
                })
            ids_por_tipo["origen"].add(id_ubicacion)
        elif tipo.startswith("destino"):
            if id_ubicacion and not id_ubicacion.startswith("DE"):
                errores.append({
                    "nivel": "error",
                    "campo": f"ubicaciones[{idx}].IDUbicacion",
                    "mensaje": f"IDUbicacion de destino debe iniciar con DE: {id_ubicacion}.",
                })
            ids_por_tipo["destino"].add(id_ubicacion)
        if domicilio is None:
            errores.append({
                "nivel": "error",
                "campo": f"ubicaciones[{idx}].Domicilio",
                "mensaje": "Falta Domicilio en una ubicación Carta Porte.",
            })
            continue
        cp = _first_text(domicilio.get("CodigoPostal"))
        estado = _first_text(domicilio.get("Estado")).upper()
        if not re.fullmatch(r"\d{5}", cp):
            errores.append({
                "nivel": "error",
                "campo": f"ubicaciones[{idx}].Domicilio.CodigoPostal",
                "mensaje": f"CodigoPostal inválido para Carta Porte: {cp or 'vacío'}.",
            })
        if not re.fullmatch(r"[A-Z]{3}", estado):
            errores.append({
                "nivel": "error",
                "campo": f"ubicaciones[{idx}].Domicilio.Estado",
                "mensaje": f"Estado SAT inválido para Carta Porte: {estado or 'vacío'}. Usa clave SAT de 3 letras.",
            })

    for idx, cantidad in enumerate(cantidades, start=1):
        id_origen = _first_text(cantidad.get("IDOrigen")).upper()
        id_destino = _first_text(cantidad.get("IDDestino")).upper()
        if not id_origen:
            errores.append({
                "nivel": "error",
                "campo": f"cantidad_transporta[{idx}].IDOrigen",
                "mensaje": "Falta IDOrigen en CantidadTransporta.",
            })
        elif id_origen not in ids_por_tipo["origen"]:
            errores.append({
                "nivel": "error",
                "campo": f"cantidad_transporta[{idx}].IDOrigen",
                "mensaje": f"IDOrigen {id_origen} no coincide con una ubicación origen del XML.",
            })
        if not id_destino:
            errores.append({
                "nivel": "error",
                "campo": f"cantidad_transporta[{idx}].IDDestino",
                "mensaje": "Falta IDDestino en CantidadTransporta.",
            })
        elif id_destino not in ids_por_tipo["destino"]:
            errores.append({
                "nivel": "error",
                "campo": f"cantidad_transporta[{idx}].IDDestino",
                "mensaje": f"IDDestino {id_destino} no coincide con una ubicación destino del XML.",
            })

    if errores:
        raise HTTPException(400, {
            "ok": False,
            "message": "Falta configurar ID ubicación Carta Porte en el origen o destino de la ruta. Revisa la instalación del proveedor y la instalación del cliente.",
            "errors": errores,
            "validaciones": errores,
            "ubicaciones_xml": _carta_porte_xml_ubicaciones(xml_pre_sw),
        })


def _invoice_duplicate_signature(viaje: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(viaje)
    detected = meta.get("documento_detectado") if isinstance(meta.get("documento_detectado"), dict) else {}
    raw = _first_product(viaje)
    uuid_factura = _first_text(
        detected.get("uuid"),
        detected.get("uuid_factura"),
        detected.get("uuid_cfdi"),
        meta.get("uuid_factura"),
        meta.get("factura_uuid"),
    ).lower()
    fecha = _first_text(
        detected.get("fecha_factura"),
        detected.get("fecha"),
        meta.get("fecha_factura"),
    )[:10]
    litros = round(_num(
        detected.get("cantidad_litros")
        or detected.get("litros")
        or viaje.get("volumen_total_litros")
        or viaje.get("volumen_litros")
        or raw.get("cantidad_litros")
    ), 3)
    valor = round(_num(
        detected.get("valor_mercancia")
        or detected.get("importe_carga")
        or detected.get("total")
        or detected.get("subtotal")
        or meta.get("valor_mercancia")
        or meta.get("total")
        or raw.get("valor_mercancia")
    ), 2)
    return {"uuid": uuid_factura, "fecha": fecha, "litros": litros, "valor": valor}


def _same_invoice_signature(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("uuid") and right.get("uuid"):
        return left["uuid"] == right["uuid"]
    if not left.get("fecha") or not right.get("fecha") or left["fecha"] != right["fecha"]:
        return False
    if not left.get("litros") or not right.get("litros"):
        return False
    if abs(float(left["litros"]) - float(right["litros"])) > 0.01:
        return False
    if left.get("valor") and right.get("valor"):
        return abs(float(left["valor"]) - float(right["valor"])) <= 0.01
    return True


def _find_duplicate_carta_porte_invoice(
    sb: Any,
    uid: str,
    pid: Optional[int],
    viaje_row: dict[str, Any],
    viaje_id: int,
) -> Optional[dict[str, Any]]:
    signature = _invoice_duplicate_signature(viaje_row)
    if not signature.get("uuid") and not (signature.get("fecha") and signature.get("litros")):
        return None
    try:
        query = (
            sb.table(TBL_VIAJES)
            .select("id,status,uuid_cfdi,volumen_total_litros,productos_json,defaults_json,carta_porte_status,created_at")
            .eq("user_id", uid)
            .order("created_at", desc=True)
            .limit(250)
        )
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.execute().data or []
    except Exception as exc:
        logger.info("No se pudo revisar duplicado de factura Carta Porte viaje=%s: %s", viaje_id, exc)
        return None
    for row in rows:
        if int(row.get("id") or 0) == viaje_id:
            continue
        status = _first_text(row.get("status"), row.get("estatus"), row.get("carta_porte_status"), _meta(row).get("carta_porte_status")).lower()
        if status in {"eliminado", "cancelado"} or _meta(row).get("eliminado_transporte_v2"):
            continue
        if not (
            _first_text(row.get("uuid_cfdi"), row.get("uuid_sat"), _meta(row).get("uuid_carta_porte"))
            or "timbr" in status
            or status in {"programado", "borrador", "asignado"}
        ):
            continue
        if _same_invoice_signature(signature, _invoice_duplicate_signature(row)):
            return row
    return None


def _carta_porte_folio_number(value: object) -> int:
    text = str(value or "").strip().upper()
    if not text:
        return 0
    if text.startswith("T"):
        text = text[1:]
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits else 0


def _carta_porte_xml_serie_folio(xml_content: object) -> tuple[str, str]:
    raw = _first_text(xml_content)
    if not raw:
        return "", ""
    try:
        root = ET.fromstring(raw.encode("utf-8"))
        return _first_text(root.get("Serie")).upper(), _first_text(root.get("Folio")).upper()
    except Exception:
        return "", ""


def _carta_porte_download_piece(value: object) -> str:
    text = unicodedata.normalize("NFD", _first_text(value))
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").upper()
    return text


def _carta_porte_download_filename(xml_content: object, viaje: dict[str, Any] | None = None, fallback: str = "") -> str:
    serie, folio = _carta_porte_xml_serie_folio(xml_content)
    folio_label = _carta_porte_download_piece(f"{serie}{folio}" if (serie or folio) else "")
    meta = _meta(viaje or {}) if viaje else {}
    operador = _carta_porte_download_piece(
        _first_text(
            (viaje or {}).get("operador_nombre"),
            (viaje or {}).get("chofer_nombre"),
            meta.get("operador_nombre"),
            meta.get("chofer_nombre"),
            meta.get("operador"),
            meta.get("chofer"),
        )
    )
    if not operador:
        operador = _carta_porte_download_piece(fallback).replace("CARTA_PORTE_", "", 1)
    pieces = ["CARTA_PORTE", folio_label, operador]
    filename = "_".join(piece for piece in pieces if piece)
    return f"{filename or _carta_porte_download_piece(fallback) or 'CARTA_PORTE'}.pdf"


def _next_carta_porte_traslado_folio(sb: Any, uid: str, pid: Optional[int]) -> tuple[str, str]:
    serie = "T"
    max_number = 0
    try:
        query = (
            sb.table(TBL_CFDI)
            .select("metadata,created_at")
            .eq("user_id", uid)
            .eq("tipo_cfdi", "T")
            .order("fecha_timbrado", desc=True)
            .limit(1000)
        )
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.execute().data or []
        for row in rows:
            meta = _meta(row)
            row_serie = _first_text(meta.get("serie_carta_porte"), meta.get("serie")).upper()
            row_folio = _first_text(meta.get("folio_carta_porte"), meta.get("folio")).upper()
            if row_serie == serie:
                max_number = max(max_number, _carta_porte_folio_number(row_folio))
        if not max_number:
            fallback_query = (
                sb.table(TBL_CFDI)
                .select("xml_content")
                .eq("user_id", uid)
                .eq("tipo_cfdi", "T")
                .order("fecha_timbrado", desc=True)
                .limit(50)
            )
            if pid:
                fallback_query = fallback_query.eq("perfil_id", pid)
            for row in fallback_query.execute().data or []:
                row_serie, row_folio = _carta_porte_xml_serie_folio(row.get("xml_content"))
                if row_serie == serie:
                    max_number = max(max_number, _carta_porte_folio_number(row_folio))
    except Exception as exc:
        logger.info("No se pudo calcular consecutivo Carta Porte; se usara folio inicial: %s", exc)
    return serie, f"{max_number + 1:02d}"


def _stamp_carta_porte_context(context: dict[str, Any]) -> dict[str, Any]:
    sb = context["sb"]
    uid = context["uid"]
    pid = context["pid"]
    viaje_row = context["viaje_row"]
    viaje_id = int(viaje_row.get("id"))
    duplicate = _find_duplicate_carta_porte_invoice(sb, uid, pid, viaje_row, viaje_id)
    if duplicate:
        dup_uuid = _first_text(duplicate.get("uuid_cfdi"), duplicate.get("uuid_sat"), _meta(duplicate).get("uuid_carta_porte"))
        dup_msg = (
            "Esta factura ya tiene Carta Porte timbrada"
            if dup_uuid
            else "Esta factura ya fue usada para crear una Carta Porte"
        )
        raise HTTPException(409, {
            "ok": False,
            "message": f"{dup_msg}: viaje {duplicate.get('id')}.",
            "error": f"{dup_msg}: viaje {duplicate.get('id')}.",
            "duplicate": True,
            "duplicate_viaje_id": duplicate.get("id"),
            "uuid_sat": dup_uuid,
        })
    previous_error = _meta(viaje_row).get("ultimo_error_timbrado") or {}
    previous_uuid = _first_text(previous_error.get("uuid_sat"))
    if previous_uuid:
        previous_errors = previous_error.get("errors") if isinstance(previous_error.get("errors"), list) else []
        previous_message = _first_text(
            previous_error.get("message"),
            "SW Sapiens ya timbró un CFDI para este viaje, pero GE CONTROL no lo guardó como Carta Porte válida.",
        )
        raise HTTPException(409, {
            "ok": False,
            "message": previous_message,
            "error": previous_message,
            "uuid_sat": previous_uuid,
            "errors": previous_errors,
            "blocked_retry": True,
        })
    try:
        existing_rows = (
            sb.table(TBL_CFDI)
            .select("id,uuid_sat,id_ccp,pdf_url,fecha_timbrado")
            .eq("user_id", uid)
            .eq("viaje_id", viaje_id)
            .eq("status", "Vigente")
            .eq("tipo_cfdi", "T")
            .limit(1)
            .execute()
            .data
            or []
        )
        if existing_rows:
            existing = existing_rows[0]
            return {
                "ok": True,
                "idempotent": True,
                "viaje_id": viaje_id,
                "cfdi_id": existing.get("id"),
                "uuid_sat": existing.get("uuid_sat"),
                "uuid_cfdi": existing.get("uuid_sat"),
                "id_ccp": existing.get("id_ccp"),
                "pdf_url": existing.get("pdf_url"),
                "xml_url": f"/api/tr-v2/carta-porte/{viaje_id}/xml",
                "status": "Vigente",
                "fecha_timbrado": existing.get("fecha_timbrado"),
            }
    except Exception as exc:
        logger.info("No se pudo validar idempotencia Carta Porte viaje=%s: %s", viaje_id, exc)
    commercial_scope = _require_commercial_fiscal_capacity(pid) if pid else None
    try:
        serie_cp, folio_cp = _next_carta_porte_traslado_folio(sb, uid, pid)
        cfdi_dict, id_ccp = build_cfdi_transporte(
            context["viaje_obj"],
            context["emisor"],
            context["operador"],
            context["vehiculo"],
            serie=serie_cp,
            folio=folio_cp,
        )
        carta_payload = (cfdi_dict.get("Complemento") or {}).get("cartaporte31:CartaPorte") or {}
        if carta_payload.get("Version") != "3.1" or not carta_payload.get("IdCCP"):
            raise ValueError("El payload fiscal no contiene Complemento Carta Porte 3.1 válido.")
    except Exception as exc:
        raise HTTPException(400, f"Error al construir CFDI Carta Porte: {exc}") from exc

    try:
        xml_pre_sw = build_cfdi_transporte_xml(cfdi_dict)
        if "cartaporte31:CartaPorte" not in xml_pre_sw:
            raise ValueError("El XML fiscal no contiene Complemento Carta Porte 3.1 antes de enviar a SW Sapiens.")
        ubicaciones_xml = _carta_porte_xml_ubicaciones(xml_pre_sw)
        _validate_carta_porte_xml_locations(xml_pre_sw)
        resultado_xml = timbrar_cfdi(xml_pre_sw)
        resultado_sw = {
            "ok": not bool(resultado_xml.get("error")),
            "data": {
                "uuid": resultado_xml.get("uuid"),
                "cfdi": resultado_xml.get("xml_timbrado"),
                "pdfUrl": resultado_xml.get("pdf_url"),
            },
            "error": resultado_xml.get("error"),
            "pac_response": resultado_xml.get("pac_response") or {},
            "raw": {k: v for k, v in resultado_xml.items() if k != "xml_timbrado"},
        }
    except HTTPException:
        raise
    except Exception as exc:
        error_payload = {
            "message": str(exc),
            "type": type(exc).__name__,
            "fecha": _now_iso(),
            "ubicaciones_xml": locals().get("ubicaciones_xml") or [],
        }
        _audit(uid, "", pid, TBL_VIAJES, viaje_id, "timbrado_sw_exception", error_payload)
        raise HTTPException(502, f"SW Sapiens no respondió correctamente: {exc}") from exc

    if not resultado_sw.get("ok"):
        pac_response = resultado_sw.get("pac_response") or {}
        raw_response = resultado_sw.get("raw") or {}
        pac_detail = _first_text(
            pac_response.get("messageDetail"),
            pac_response.get("message"),
            raw_response.get("messageDetail") if isinstance(raw_response, dict) else "",
            raw_response.get("message") if isinstance(raw_response, dict) else "",
            resultado_sw.get("error"),
        )
        error_payload = {
            "message": resultado_sw.get("error") or pac_detail or "SW Sapiens rechazó la Carta Porte.",
            "pac_detail": pac_detail,
            "pac_response": pac_response,
            "raw": resultado_sw,
            "ubicaciones_xml": ubicaciones_xml,
            "fecha": _now_iso(),
        }
        try:
            metadata = _meta(viaje_row)
            metadata["ultimo_error_timbrado"] = error_payload
            _stamp_update_viaje(sb, uid, pid, viaje_id, {"defaults_json": metadata, "carta_porte_status": "error", "updated_at": _now_iso()})
        except Exception as exc:
            logger.warning("No se pudo guardar error de timbrado Transporte v2 viaje=%s: %s", viaje_id, exc)
        _audit(uid, "", pid, TBL_VIAJES, viaje_id, "timbrado_sw_error", error_payload)
        raise HTTPException(400, {
            "ok": False,
            "message": error_payload["message"],
            "error": error_payload["message"],
            "pac_detail": pac_detail,
            "pac_response": pac_response,
            "raw": resultado_sw,
            "ubicaciones_xml": ubicaciones_xml,
        })

    data = resultado_sw.get("data") or {}
    uuid_sat = _first_text(data.get("uuid"))
    xml_timbrado = _first_text(data.get("cfdi"))
    pdf_url = _first_text(data.get("pdfUrl"), data.get("pdf_url"))
    if not uuid_sat or not xml_timbrado:
        raise HTTPException(502, "SW Sapiens respondió sin UUID o XML timbrado; no se marcó la Carta Porte como emitida.")
    now_iso = _now_iso()
    validacion = validar_xml_carta_porte_transporte(xml_timbrado, context["producto_dicts"]) if xml_timbrado else None
    carta_ok = bool(validacion and validacion.ok)
    if not carta_ok:
        validation_errors = validacion.errors if validacion else ["XML vacío o inválido"]
        validation_metadata = validacion.metadata if validacion else {}
        if validation_metadata.get("tipo_cfdi") == "T" and not validation_metadata.get("has_carta_porte"):
            error_message = (
                "SW Sapiens sí timbró un CFDI Traslado, pero el XML no trae complemento Carta Porte 3.1. "
                "No se guardó como Carta Porte y no se debe reintentar hasta corregir/cancelar ese CFDI."
            )
        else:
            error_message = "SW Sapiens timbró un CFDI, pero no cumple como Carta Porte Traslado. No se guardó como Carta Porte."
        error_payload = {
            "message": error_message,
            "uuid_sat": uuid_sat,
            "id_ccp_generado": id_ccp,
            "validacion": validation_metadata,
            "errors": validation_errors,
            "fecha": now_iso,
        }
        try:
            metadata = _meta(viaje_row)
            metadata["ultimo_error_timbrado"] = error_payload
            metadata["validacion_carta_porte"] = {
                "ok": False,
                "errors": validation_errors,
                "warnings": validacion.warnings if validacion else [],
                "metadata": validacion.metadata if validacion else {},
            }
            _stamp_update_viaje(
                sb,
                uid,
                pid,
                viaje_id,
                {"status": "error", "carta_porte_status": "error", "defaults_json": metadata, "updated_at": now_iso},
            )
        except Exception as exc:
            logger.warning("No se pudo guardar invalidación Carta Porte Transporte v2 viaje=%s: %s", viaje_id, exc)
        _audit(uid, "", pid, TBL_VIAJES, viaje_id, "cfdi_rechazado_como_carta_porte", error_payload)
        raise HTTPException(409, {
            "ok": False,
            "message": error_message,
            "error": error_message,
            "uuid_sat": uuid_sat,
            "id_ccp": id_ccp,
            "validacion_carta_porte": {
                "ok": False,
                "errors": validation_errors,
                "warnings": validacion.warnings if validacion else [],
                "metadata": validacion.metadata if validacion else {},
            },
        })
    cfdi_row = {
        "user_id": uid,
        "perfil_id": pid,
        "viaje_id": viaje_id,
        "tipo_cfdi": "T",
        "uuid_sat": uuid_sat,
        "id_ccp": id_ccp,
        "xml_content": xml_timbrado,
        "pdf_url": pdf_url,
        "status": "Vigente",
        "fecha_timbrado": now_iso,
        "rfc_receptor": context["viaje_obj"].rfc_receptor,
        "volumen_total": float(viaje_row.get("volumen_total_litros") or context["viaje_obj"].volumen_total_litros or 0),
        "importe_total": 0,
        "num_permiso_cne": context["viaje_obj"].num_permiso_cne,
        "created_at": now_iso,
    }
    cfdi_saved = {}
    try:
        inserted = sb.table(TBL_CFDI).insert(cfdi_row).execute()
        cfdi_saved = (inserted.data or [{}])[0]
        try:
            sb.table(TBL_CFDI).update({
                "documento_fiscal_tipo": "carta_porte_traslado",
                "idempotency_key": f"{viaje_id}:carta_porte_traslado",
            }).eq("id", cfdi_saved.get("id")).eq("user_id", uid).execute()
        except Exception as exc:
            logger.info("Columnas idempotency tr_cfdi aun no disponibles cfdi=%s: %s", cfdi_saved.get("id"), exc)
    except Exception as exc:
        logger.exception("Carta Porte Transporte v2 timbrada pero no se pudo guardar tr_cfdi viaje=%s", viaje_id)
        return {
            "ok": True,
            "warning": f"CFDI timbrado pero no se pudo guardar en tr_cfdi: {exc}",
            "viaje_id": viaje_id,
            "uuid_sat": uuid_sat,
            "id_ccp": id_ccp,
            "pdf_url": pdf_url,
            "xml_url": f"/api/tr-v2/carta-porte/{viaje_id}/xml",
            "fecha_timbrado": now_iso,
        }
    ledger_warning = None
    if commercial_scope:
        try:
            get_supabase_admin().rpc("commercial_record_fiscal_trip", {
                "p_subscription_id": commercial_scope["id"],
                "p_tax_entity_id": commercial_scope["tax_entity_id"],
                "p_cfdi_id": cfdi_saved.get("id"),
                "p_trip_id": viaje_id,
                "p_uuid_sat": uuid_sat,
                "p_event_type": "carta_porte_stamped",
                "p_occurred_at": now_iso,
                "p_actor_user_id": uid,
                "p_reason": "Carta Porte timbrada",
                "p_metadata": {"source": "tr_cfdi", "perfil_id": pid},
            }).execute()
        except Exception as exc:
            ledger_warning = "Carta Porte timbrada; el ledger comercial requiere conciliación inmediata."
            logger.exception("No se pudo registrar viaje fiscal uuid=%s: %s", uuid_sat, exc)
    try:
        if xml_timbrado:
            version_xml(
                module="transporte_v2",
                entity_type="carta_porte",
                entity_id=cfdi_saved.get("id"),
                uuid_sat=uuid_sat,
                xml_content=xml_timbrado,
                user_id=uid,
                perfil_id=pid,
                source="sw_sapien",
            )
    except Exception as exc:
        logger.info("Versionado XML Transporte v2 omitido cfdi=%s: %s", cfdi_saved.get("id"), exc)

    metadata = _meta(viaje_row)
    resolved_num_permiso = _first_text(context["viaje_obj"].num_permiso_cne, viaje_row.get("num_permiso_cne"))
    metadata.update({
        "uuid_carta_porte": uuid_sat,
        "id_ccp": id_ccp,
        "num_permiso_cne": resolved_num_permiso,
        "permiso_transportista": resolved_num_permiso,
        "serie_carta_porte": cfdi_dict.get("Serie"),
        "folio_carta_porte": cfdi_dict.get("Folio"),
        "fecha_timbrado": now_iso,
        "cfdi_id": cfdi_saved.get("id"),
        "actor_timbrado": context.get("actor"),
        "operador_actor_id": context.get("operador_actor_id"),
        "validacion_carta_porte": {
            "ok": carta_ok,
            "errors": validacion.errors if validacion else ["XML vacío o inválido"],
            "warnings": validacion.warnings if validacion else [],
            "metadata": validacion.metadata if validacion else {},
        },
        "carta_porte_status": "timbrado" if carta_ok else "error",
    })
    update = {
        "uuid_cfdi": uuid_sat,
        "id_ccp": id_ccp,
        "num_permiso_cne": resolved_num_permiso,
        "status": "timbrado" if carta_ok else "error",
        "carta_porte_status": "timbrado" if carta_ok else "error",
        "defaults_json": metadata,
        "updated_at": now_iso,
    }
    _stamp_update_viaje(sb, uid, pid, viaje_id, update)
    try:
        optional_update = {
            "carta_porte_uuid": uuid_sat,
            "carta_porte_pdf_url": f"/api/tr-v2/carta-porte/{viaje_id}/pdf?download=1",
            "carta_porte_xml_url": f"/api/tr-v2/carta-porte/{viaje_id}/xml",
        }
        q = sb.table(TBL_VIAJES).update(optional_update).eq("id", viaje_id).eq("user_id", uid)
        if pid:
            q = q.eq("perfil_id", pid)
        q.execute()
    except Exception as exc:
        logger.info("Columnas separadas Carta Porte aun no disponibles viaje=%s: %s", viaje_id, exc)
    _audit(uid, "", pid, TBL_VIAJES, viaje_id, "carta_porte_timbrada", {
        "viaje_id": viaje_id,
        "uuid_cfdi": uuid_sat,
        "id_ccp": id_ccp,
        "fecha_timbrado": now_iso,
        "usuario": uid,
        "operador": context.get("operador_actor_id"),
        "cfdi_id": cfdi_saved.get("id"),
        "xml_valido_carta_porte": carta_ok,
    })
    return {
        "ok": True,
        "viaje_id": viaje_id,
        "cfdi_id": cfdi_saved.get("id"),
        "uuid_sat": uuid_sat,
        "uuid_cfdi": uuid_sat,
        "id_ccp": id_ccp,
        "pdf_url": pdf_url,
        "xml_url": f"/api/tr-v2/carta-porte/{viaje_id}/xml",
        "status": "Vigente" if carta_ok else "ErrorValidacion",
        "fecha_timbrado": now_iso,
        "validacion_carta_porte": {
            "ok": carta_ok,
            "errors": validacion.errors if validacion else ["XML vacío o inválido"],
            "warnings": validacion.warnings if validacion else [],
            "metadata": validacion.metadata if validacion else {},
        },
        "warning": ledger_warning or (None if carta_ok else "CFDI timbrado, pero XML no validó como Carta Porte de carretera."),
    }


def _covol_month_closed(sb: Any, uid: str, pid: int, periodo: str, permiso: str) -> dict[str, Any] | None:
    try:
        rows = (
            sb.table(TBL_COVOL_CIERRES)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .eq("periodo", periodo)
            .eq("num_permiso_cne", permiso)
            .eq("status", "cerrado")
            .limit(1)
            .execute()
            .data
            or []
        )
        return rows[0] if rows else None
    except Exception as exc:
        logger.warning("No se pudo consultar cierre COVOL Transporte: %s", exc)
        raise HTTPException(409, "Falta aplicar la migración de cierre mensual Transporte.")


def _covol_validate_rows(
    selected_permit: dict[str, Any],
    trip_rows: list[dict[str, Any]],
    external_rows: list[dict[str, Any]],
    permit_number: str,
) -> dict[str, Any]:
    errors: list[str] = []
    movement_count = 0
    seen: set[tuple[str, str]] = set()
    if not selected_permit:
        errors.append("El permiso seleccionado no existe o no está activo para esta empresa.")
    elif not _producto_permiso_family(selected_permit.get("producto")):
        errors.append("El permiso seleccionado no tiene una familia de producto válida.")

    for row in trip_rows:
        meta = _meta(row)
        if _status_cancelado(row.get("status"), row.get("estatus"), meta.get("carta_porte_status")) and _cancelacion_fiscal_confirmada(row, meta):
            continue
        row_permit = _first_text(row.get("num_permiso_cne"), meta.get("num_permiso_cne"), meta.get("permiso_transportista"))
        if row_permit != permit_number:
            continue
        movement_count += 1
        uuid = _first_text(row.get("uuid_cfdi"), meta.get("uuid_carta_porte"))
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid or ""):
            errors.append(f"Viaje {row.get('id')}: UUID Carta Porte inválido o faltante.")
        key = ("sistema", uuid.lower())
        if uuid and key in seen:
            errors.append(f"UUID duplicado en viajes del sistema: {uuid}.")
        seen.add(key)
        products = _parse_json_value(row.get("productos_json"), [])
        descriptions = [
            _first_text(item.get("descripcion"), item.get("producto"), item.get("clave_subproducto"), item.get("clave_producto"))
            for item in (products if isinstance(products, list) else [])
            if isinstance(item, dict)
        ]
        descriptions.extend([
            _first_text(row.get("producto_descripcion")),
            _first_text(row.get("producto")),
            _first_text(meta.get("producto_descripcion")),
            _first_text(meta.get("producto")),
        ])
        descriptions = [value for value in descriptions if value]
        if not descriptions or not all(_permiso_product_family_match(selected_permit, value) for value in descriptions):
            errors.append(f"Viaje {row.get('id')}: producto incompatible con el permiso {permit_number}.")
        volume = sum(
            _num(item.get("volumen_litros") or item.get("cantidad_litros"))
            for item in (products if isinstance(products, list) else [])
            if isinstance(item, dict)
        ) or _num(row.get("volumen_total_litros") or row.get("volumen_litros"))
        if volume <= 0:
            errors.append(f"Viaje {row.get('id')}: volumen inválido o faltante.")
        if not _first_text(row.get("fecha_hora_salida"), row.get("fecha_salida")):
            errors.append(f"Viaje {row.get('id')}: falta fecha de carga.")
        # El generador SAT usa la salida como fecha de descarga cuando el viaje
        # timbrado no guardó una llegada separada. El cierre debe aceptar el
        # mismo fallback para no aprobar en pantalla y rechazar en el servidor.
        if not _first_text(
            row.get("fecha_hora_llegada"),
            row.get("fecha_llegada_estimada"),
            row.get("fecha_hora_salida"),
            row.get("fecha_salida"),
        ):
            errors.append(f"Viaje {row.get('id')}: falta fecha de descarga.")

    for row in external_rows:
        if _first_text(row.get("num_permiso_cne")) != permit_number:
            continue
        movement_count += 1
        movement_type = _first_text(row.get("tipo_movimiento")).lower()
        uuid = _first_text(row.get("uuid_cfdi"))
        if movement_type not in {"carga", "descarga"}:
            errors.append(f"Movimiento externo {row.get('id')}: tipo inválido.")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", uuid or ""):
            errors.append(f"Movimiento externo {row.get('id')}: UUID inválido o faltante.")
        key = (movement_type or "externo", uuid.lower())
        if uuid and key in seen:
            errors.append(f"UUID externo duplicado para {movement_type}: {uuid}.")
        seen.add(key)
        product_text = _first_text(row.get("producto"), row.get("clave_producto"), row.get("clave_subproducto"))
        if not product_text or not _permiso_product_family_match(selected_permit, product_text):
            errors.append(f"Movimiento externo {row.get('id')}: producto incompatible con el permiso {permit_number}.")
        if _num(row.get("volumen_litros")) <= 0:
            errors.append(f"Movimiento externo {row.get('id')}: volumen inválido o faltante.")
        if not _first_text(row.get("fecha_hora")):
            errors.append(f"Movimiento externo {row.get('id')}: fecha faltante.")

    if movement_count == 0:
        errors.append("No hay movimientos válidos para el permiso y periodo seleccionados.")
    return {"ok": not errors, "errors": errors, "movement_count": movement_count}


def _covol_external_from_xml(content: bytes, filename: str, tipo_movimiento: str, permiso: str) -> dict[str, Any]:
    root = ET.fromstring(content)
    detected = _detect_xml_document(content).get("detected") or {}
    mercancías = _xml_all(root, "Mercancia")
    mercancia = mercancías[0] if mercancías else None
    uuid_cfdi = _first_text(detected.get("uuid"))
    if not uuid_cfdi:
        raise HTTPException(400, f"{filename}: el XML no contiene UUID timbrado.")
    bienes_transp = _first_text(
        mercancia.get("BienesTransp") if mercancia is not None else "",
        detected.get("clave_sat"),
    )
    producto = _first_text(
        mercancia.get("Descripcion") if mercancia is not None else "",
        detected.get("producto"),
    )
    clave_producto = transport_covol_product_key(bienes_transp, producto)
    clave_subproducto = transport_covol_subproduct_key(clave_producto, "", producto)
    volumen = _num(
        mercancia.get("Cantidad") if mercancia is not None else 0
    ) or _num(detected.get("cantidad_litros"))
    if not clave_producto or volumen <= 0:
        raise HTTPException(400, f"{filename}: no se detectó producto y volumen en litros.")
    ubicaciones = _xml_all(root, "Ubicacion")
    expected_location_type = "Origen" if tipo_movimiento == "carga" else "Destino"
    ubicacion = next(
        (
            item for item in ubicaciones
            if _first_text(item.get("TipoUbicacion")).lower() == expected_location_type.lower()
        ),
        None,
    )
    fecha_hora = _first_text(
        ubicacion.get("FechaHoraSalidaLlegada") if ubicacion is not None else "",
        root.get("Fecha"),
        detected.get("fecha_factura"),
    )
    if not fecha_hora:
        raise HTTPException(400, f"{filename}: no se detectó la fecha del CFDI.")
    contraparte_rfc = _first_text(
        ubicacion.get("RFCRemitenteDestinatario") if ubicacion is not None else "",
        detected.get("proveedor_rfc") if tipo_movimiento == "carga" else detected.get("receptor_rfc")
    )
    contraparte_nombre = _first_text(
        ubicacion.get("NombreRemitenteDestinatario") if ubicacion is not None else "",
        detected.get("proveedor_nombre") if tipo_movimiento == "carga" else detected.get("receptor_nombre")
    )
    carta_porte = _xml_first(root, "CartaPorte")
    return {
        "periodo": fecha_hora[:7],
        "tipo_movimiento": tipo_movimiento,
        "num_permiso_cne": permiso,
        "fecha_hora": fecha_hora,
        "uuid_cfdi": uuid_cfdi.upper(),
        "id_ccp": _first_text(carta_porte.get("IdCCP") if carta_porte is not None else ""),
        "clave_producto": clave_producto,
        "clave_subproducto": clave_subproducto,
        "producto": producto,
        "volumen_litros": volumen,
        "importe": _num(root.get("Total")) or _num(mercancia.get("ValorMercancia") if mercancia is not None else 0),
        "rfc_contraparte": contraparte_rfc,
        "nombre_contraparte": contraparte_nombre,
        "filename": filename,
        "metadata": {"source": "xml_externo", "tipo_comprobante": root.get("TipoDeComprobante", ""), "bienes_transp": bienes_transp},
    }


def _covol_movements_from_ingreso_xml(
    content: bytes,
    filename: str,
    periodo: str,
    permiso: str,
    selected_permit: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build both SAT movements directly from a stamped Carta Ingreso XML.

    The income CFDI already embeds Carta Porte, so report generation must not
    depend on the operational viaje/factura relation being present.
    """
    root = ET.fromstring(content)
    if _first_text(root.get("TipoDeComprobante")).upper() != "I":
        return []
    if _xml_first(root, "CartaPorte") is None:
        return []
    invoice_period = _first_text(root.get("Fecha"))[:7]
    if invoice_period != periodo:
        return []

    movements: list[dict[str, Any]] = []
    for movement_type in ("carga", "descarga"):
        parsed = _covol_external_from_xml(content, filename, movement_type, permiso)
        product_text = _first_text(parsed.get("producto"), parsed.get("clave_producto"), parsed.get("clave_subproducto"))
        if selected_permit and not _permiso_product_family_match(selected_permit, product_text):
            continue
        movements.append({
            "uuid_cfdi": parsed.get("uuid_cfdi") or "",
            "id_ccp": parsed.get("id_ccp") or "",
            "num_permiso_cne": permiso,
            "tipo_movimiento": movement_type,
            "tipo_cfdi": "Ingreso",
            "fecha_hora_salida": parsed.get("fecha_hora") or "",
            "fecha_transaccion": _first_text(root.get("Fecha"), parsed.get("fecha_hora")),
            "rfc_receptor": parsed.get("rfc_contraparte") or "",
            "nombre_receptor": parsed.get("nombre_contraparte") or "",
            "productos": [{
                "clave_producto": parsed.get("clave_producto") or "",
                "clave_subproducto": parsed.get("clave_subproducto") or "",
                "descripcion": parsed.get("producto") or "",
                "cantidad_litros": parsed.get("volumen_litros") or 0,
                "importe": parsed.get("importe") or 0,
            }],
        })
    return movements


def _covol_ingreso_invoices_for_permit(
    sb: Any, uid: str, perfil_id: int, permit_number: str, periodo: str,
) -> list[dict[str, Any]]:
    """Load Carta Ingreso from its canonical fiscal period and permit."""
    invoices = (
        sb.table(TBL_FACT_SERV)
        .select("id,status,uuid_carta_ingreso,uuid_sat,xml_content,metadata,viaje_ids,cfdi_relacionados,num_permiso_cne,fecha_carta_ingreso,periodo_carta_ingreso")
        .eq("user_id", uid).eq("perfil_id", perfil_id)
        .eq("tipo", "carta_ingreso")
        .eq("num_permiso_cne", permit_number)
        .eq("periodo_carta_ingreso", periodo)
        .order("created_at", desc=True).limit(5000).execute().data or []
    )
    active = [row for row in invoices if not _status_cancelado(row.get("status"))]
    for invoice in active:
        stored_ids = invoice.get("viaje_ids") or []
        if not isinstance(stored_ids, list):
            stored_ids = [stored_ids]
        raw_ids = [*stored_ids, *[
            rel.get("viaje_id") for rel in (invoice.get("cfdi_relacionados") or []) if isinstance(rel, dict)
        ]]
        normalized = []
        for raw_id in raw_ids:
            try:
                trip_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if trip_id and trip_id not in normalized:
                normalized.append(trip_id)
        invoice["_covol_viaje_ids"] = normalized
    return active


def _covol_permit_identity(permit_number: str) -> tuple[str, str, str]:
    """HTTP adapter for the shared SAT permit identity validator."""
    try:
        return transport_covol_permit_identity(permit_number)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _covol_external_ingreso_from_xml(content: bytes, filename: str) -> dict[str, Any]:
    root = ET.fromstring(content)
    detected = _detect_xml_document(content).get("detected") or {}
    invoice_uuid = _first_text(detected.get("uuid"))
    related = _xml_first(root, "CfdiRelacionado")
    related_uuid = _first_text(related.get("UUID") if related is not None else "")
    if not invoice_uuid:
        raise HTTPException(400, f"{filename}: la Carta Ingreso no contiene UUID timbrado.")
    if not related_uuid:
        raise HTTPException(
            400,
            f"{filename}: la Carta Ingreso debe relacionar el UUID de la Carta Porte externa.",
        )
    return {
        "invoice_uuid": invoice_uuid.upper(),
        "related_uuid": related_uuid.upper(),
        "importe": _num(root.get("Total")),
        "fecha": _first_text(root.get("Fecha"), detected.get("fecha_factura")),
        "filename": filename,
    }


@router.get("/tr-v2/control-volumetrico/externos")
async def transporte_v2_listar_covol_externos(
    periodo: str = Query(default=""),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido.")
    try:
        query = _sb(token).table(TBL_COVOL_EXTERNOS).select("*").eq("user_id", uid).eq("perfil_id", pid)
        if periodo:
            query = query.eq("periodo", periodo[:7])
        rows = query.order("fecha_hora").execute().data or []
    except Exception as exc:
        raise HTTPException(409, f"Falta aplicar la migración de movimientos externos Transporte: {exc}") from exc
    return {"ok": True, "movimientos": rows}


@router.get("/tr-v2/control-volumetrico/cartas-ingreso")
async def transporte_v2_listar_covol_cartas_ingreso(
    periodo: str = Query(default=""),
    num_permiso_cne: str = Query(default=""),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    """Return the stamped income CFDIs that the monthly export can consume.

    This endpoint intentionally uses the same relationship and XML checks as
    the generator so the review screen never counts Carta Porte documents that
    will later be omitted from the SAT file.
    """
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    selected_permiso = _first_text(num_permiso_cne)
    selected_periodo = _first_text(periodo)[:7]
    if not pid or not selected_permiso or not re.fullmatch(r"\d{4}-\d{2}", selected_periodo):
        raise HTTPException(400, "perfil_id, permiso y periodo son requeridos.")
    sb = _sb(token)
    permit_rows = (
        sb.table(TBL_PROVEEDORES).select("*")
        .eq("user_id", uid).eq("perfil_id", pid).eq("activo", True)
        .eq("permiso_cre", selected_permiso).limit(1).execute().data or []
    )
    selected_permit = _normalize_permiso_row(permit_rows[0]) if permit_rows else {}
    invoices = _covol_ingreso_invoices_for_permit(sb, uid, pid, selected_permiso, selected_periodo)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for invoice in invoices:
        if _status_cancelado(invoice.get("status")):
            continue
        xml_content = invoice.get("xml_content") or ""
        uuid = _first_text(invoice.get("uuid_carta_ingreso"), invoice.get("uuid_sat")).upper()
        if not xml_content or not uuid:
            continue
        try:
            movements = _covol_movements_from_ingreso_xml(
                xml_content.encode("utf-8") if isinstance(xml_content, str) else xml_content,
                f"Carta Ingreso {invoice.get('id')}", selected_periodo,
                selected_permiso, selected_permit,
            )
        except Exception:
            continue
        parsed_uuid = _first_text((movements[0] if movements else {}).get("uuid_cfdi"), uuid).upper()
        if len(movements) != 2 or parsed_uuid in seen:
            continue
        seen.add(parsed_uuid)
        result.append({
            "factura_servicio_id": invoice.get("id"),
            "uuid_carta_ingreso": parsed_uuid,
            "viaje_ids": invoice.get("_covol_viaje_ids", []),
            "num_permiso_cne": selected_permiso,
            "fecha_hora_salida": movements[0].get("fecha_hora_salida") or "",
            "fecha_hora_llegada": movements[1].get("fecha_hora_salida") or "",
            "nombre_origen": movements[0].get("nombre_receptor") or "",
            "nombre_destino": movements[1].get("nombre_receptor") or "",
            "productos": movements[0].get("productos") or [],
        })
    return {"ok": True, "cartas_ingreso": result, "total": len(result)}


@router.post("/tr-v2/control-volumetrico/externos")
async def transporte_v2_subir_covol_externos(
    tipo_documento: str = Form(default="carta_ingreso"),
    tipo_movimiento: str = Form(default=""),
    num_permiso_cne: str = Form(default=""),
    files: list[UploadFile] = File(...),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido.")
    document_type = _first_text(tipo_documento).lower()
    if document_type != "carta_ingreso":
        raise HTTPException(400, "En JSON mensual sólo se importan Cartas Ingreso con complemento Carta Porte.")
    selected_permiso = _first_text(num_permiso_cne)
    if not selected_permiso:
        raise HTTPException(400, "Selecciona un permiso CRE/CNE antes de subir movimientos externos.")
    sb = _sb(token)
    permit_rows = (
        sb.table(TBL_PROVEEDORES)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("activo", True)
        .eq("permiso_cre", selected_permiso)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not permit_rows:
        raise HTTPException(400, "El permiso seleccionado no existe o no está activo para esta empresa.")
    selected_permit = _normalize_permiso_row(permit_rows[0])
    xml_files: list[tuple[str, bytes]] = []
    for uploaded in files:
        content = await uploaded.read()
        if len(content) > 16 * 1024 * 1024:
            raise HTTPException(413, f"{uploaded.filename}: excede 16 MB.")
        filename = uploaded.filename or "documento.xml"
        if filename.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(content)) as archive:
                    for name in archive.namelist():
                        if name.lower().endswith(".xml") and not name.startswith("__MACOSX/"):
                            xml_files.append((name, archive.read(name)))
            except zipfile.BadZipFile as exc:
                raise HTTPException(400, f"{filename}: ZIP inválido.") from exc
        elif filename.lower().endswith(".xml"):
            xml_files.append((filename, content))
    if not xml_files:
        raise HTTPException(400, "Selecciona al menos un XML o ZIP con XML.")
    if len(xml_files) > 100:
        raise HTTPException(413, "El ZIP contiene más de 100 XML; divídelo en varios archivos.")
    rows = []
    imported_documents = 0
    errors = []
    for filename, content in xml_files:
        try:
            xml_root = ET.fromstring(content)
            tipo_comprobante = _first_text(xml_root.get("TipoDeComprobante")).upper()
            carta_porte_node = _xml_first(xml_root, "CartaPorte")
            expected_type = "I" if document_type == "carta_ingreso" else "T"
            if tipo_comprobante != expected_type:
                label = "Carta Ingreso" if document_type == "carta_ingreso" else "Carta Porte"
                raise HTTPException(400, f"{filename}: el XML seleccionado como {label} debe ser CFDI tipo {expected_type}.")
            if carta_porte_node is None:
                raise HTTPException(400, f"{filename}: el CFDI no contiene el complemento Carta Porte.")
            saved_document_rows = []
            for movement_type in ("carga", "descarga"):
                row = _covol_external_from_xml(content, filename, movement_type, selected_permiso)
                product_text = _first_text(row.get("producto"), row.get("clave_producto"), row.get("clave_subproducto"))
                if not _permiso_product_family_match(selected_permit, product_text):
                    raise HTTPException(400, f"{filename}: el producto no corresponde al permiso {selected_permiso}.")
                row["metadata"].update({
                    "document_type": document_type,
                    "fiscal_role": "servicio_transporte" if document_type == "carta_ingreso" else "traslado_sin_cobro",
                })
                row.update({"user_id": uid, "perfil_id": pid, "updated_at": _now_iso()})
                existing_query = (
                    sb.table(TBL_COVOL_EXTERNOS)
                    .select("*")
                    .eq("user_id", uid)
                    .eq("perfil_id", pid)
                    .eq("num_permiso_cne", selected_permiso)
                    .eq("tipo_movimiento", movement_type)
                    .eq("id_ccp", row.get("id_ccp") or "")
                    .eq("clave_producto", row.get("clave_producto") or "")
                )
                existing_rows = existing_query.execute().data or []
                existing = existing_rows[0] if existing_rows else None
                existing_meta = _parse_json_value((existing or {}).get("metadata"), {})
                # La Carta Ingreso con complemento Carta Porte reemplaza al CFDI
                # de traslado del mismo IdCCP; subir después la Carta Porte no
                # debe degradar ni duplicar el movimiento ya facturado.
                if existing and document_type == "carta_porte" and existing_meta.get("document_type") == "carta_ingreso":
                    saved = [existing]
                elif existing:
                    update_values = {key: value for key, value in row.items() if key not in {"user_id", "perfil_id"}}
                    saved = (
                        sb.table(TBL_COVOL_EXTERNOS)
                        .update(update_values)
                        .eq("id", existing.get("id"))
                        .eq("user_id", uid)
                        .eq("perfil_id", pid)
                        .execute()
                        .data
                        or []
                    )
                else:
                    saved = sb.table(TBL_COVOL_EXTERNOS).upsert(
                        row,
                        on_conflict="user_id,perfil_id,tipo_movimiento,uuid_cfdi,clave_producto",
                    ).execute().data or []
                saved_document_rows.extend(saved)
            if saved_document_rows:
                rows.extend(saved_document_rows)
                imported_documents += 1
        except HTTPException as exc:
            errors.append(str(exc.detail))
        except Exception as exc:
            errors.append(f"{filename}: {exc}")
    if not rows:
        raise HTTPException(400, {"message": "No se importó ningún XML.", "errors": errors})
    _audit(uid, token, pid, TBL_COVOL_EXTERNOS, None, "importar_xml_covol", {
        "tipo_documento": document_type,
        "documentos": imported_documents,
        "movimientos": len(rows),
    })
    return {
        "ok": True,
        "importados": imported_documents,
        "movimientos_importados": len(rows),
        "movimientos": rows,
        "errors": errors,
    }


@router.post("/tr-v2/control-volumetrico/cerrar-mes")
async def transporte_v2_cerrar_mes_control_volumetrico(
    payload: TransporteV2CovolCloseRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    header_pid = _profile_id(None, x_perfil_id)
    payload_pid = _profile_id(payload.perfil_id)
    if header_pid and payload_pid and header_pid != payload_pid:
        raise HTTPException(409, "La empresa activa no coincide entre el formulario y X-Perfil-Id.")
    pid = header_pid or payload_pid
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para cerrar mes.")
    periodo = f"{payload.anio:04d}-{payload.mes:02d}"
    selected_permiso = _first_text(payload.num_permiso_cne)
    if not selected_permiso:
        raise HTTPException(400, "Selecciona permiso CRE/CNE transportista.")
    sb = _sb(token)
    permit_rows = (
        sb.table(TBL_PROVEEDORES)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("activo", True)
        .eq("permiso_cre", selected_permiso)
        .limit(1)
        .execute()
        .data
        or []
    )
    trip_rows = (
        sb.table(TBL_VIAJES)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .in_("status", ["timbrado", "cancelado"])
        .like("fecha_hora_salida", f"{periodo}%")
        .execute()
        .data
        or []
    )
    try:
        external_rows = (
            sb.table(TBL_COVOL_EXTERNOS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .eq("periodo", periodo)
            .execute()
            .data
            or []
        )
    except Exception:
        external_rows = []
    validation = _covol_validate_rows(
        _normalize_permiso_row(permit_rows[0]) if permit_rows else {},
        trip_rows,
        external_rows,
        selected_permiso,
    )
    if not validation["ok"]:
        raise HTTPException(409, {
            "message": "No se puede cerrar el mes hasta corregir los movimientos.",
            "errors": validation["errors"],
        })
    now = _now_iso()
    metadata = {
        "descripcion_instalacion": _first_text(payload.descripcion_instalacion),
        "cerrado_desde": "transporte_v2",
    }
    row = {
        "user_id": uid,
        "perfil_id": pid,
        "periodo": periodo,
        "num_permiso_cne": selected_permiso,
        "clave_instalacion": _first_text(payload.clave_instalacion),
        "tipo_reporte": "TRA",
        "status": "cerrado",
        "metadata": metadata,
        "closed_at": now,
        "closed_by": uid,
        "updated_at": now,
    }
    try:
        sb.table(TBL_COVOL_CIERRES).upsert(
            row,
            on_conflict="user_id,perfil_id,periodo,num_permiso_cne",
        ).execute()
    except Exception as exc:
        raise HTTPException(409, f"No se pudo cerrar el mes. Verifica la migración de cierre mensual: {exc}") from exc
    _audit(uid, token, pid, TBL_COVOL_CIERRES, None, "cerrar_mes_covol", {
        "periodo": periodo,
        "num_permiso_cne": selected_permiso,
    })
    return {"ok": True, "closed": True, "periodo": periodo, "num_permiso_cne": selected_permiso}


def _record_covol_download(sb: Any, report: dict[str, Any]) -> None:
    try:
        sb.table(TBL_COVOL).insert(report).execute()
    except Exception:
        logger.exception("No se pudo registrar COVOL Transporte v2.")


def _covol_equipment_from_catalog(sb: Any, uid: str, pid: int, permit: str) -> dict[str, Any]:
    """Consult the current, profile-scoped equipment catalog on every download."""
    def active_rows(table):
        rows = []
        last_id = 0
        while True:
            batch = (sb.table(table).select("*")
                     .eq("user_id", uid).eq("perfil_id", pid).eq("activo", True)
                     .gt("id", last_id).order("id").limit(500).execute().data or [])
            if not batch:
                break
            rows.extend(batch)
            last_id = batch[-1]["id"]
        return rows
    return transport_covol_equipment_summary(
        active_rows(TBL_VEHICULOS), active_rows(TBL_REMOLQUES), permit)


def _covol_required_equipment_counts(sb: Any, uid: str, pid: int, permit: str) -> dict[str, Any]:
    equipment = _covol_equipment_from_catalog(sb, uid, pid, permit)
    if not equipment["completo"]:
        pending = equipment["pendientes"]
        labels = "; ".join(
            f"{item.get('unidad') or item.get('placas') or item.get('id')}: {item.get('motivo', 'datos pendientes')}"
            for item in pending[:8]
        )
        if len(pending) > 8:
            labels += f"; y {len(pending) - 8} más"
        suffix = f" ({labels})" if labels else " (sin tanques activos asociados al permiso)"
        raise HTTPException(409, "Completa Control Volumétrico en Catálogos → Vehículos / Remolques" + suffix + ".")
    return equipment


@router.get("/tr-v2/control-volumetrico/equipos")
def transporte_v2_covol_equipos(
    num_permiso_cne: str = Query(...),
    perfil_id: Optional[int] = Query(default=None),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona la empresa activa.")
    permit = _normalize_permiso_value(num_permiso_cne)
    _covol_permit_identity(permit)
    sb = _sb(token)
    return {"ok": True, **_covol_equipment_from_catalog(sb, uid, pid, permit)}


@router.post("/tr-v2/control-volumetrico/generar")
def transporte_v2_generar_control_volumetrico(
    payload: GenerarCovolCatalogoRequest,
    background_tasks: BackgroundTasks,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    header_pid = _profile_id(None, x_perfil_id)
    payload_pid = _profile_id(payload.perfil_id)
    if header_pid and payload_pid and header_pid != payload_pid:
        raise HTTPException(409, "La empresa activa no coincide entre el formulario y X-Perfil-Id.")
    pid = header_pid or payload_pid
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para Control Volumétrico Transporte.")
    periodo = f"{payload.anio:04d}-{payload.mes:02d}"
    selected_permiso = _normalize_permiso_value(payload.num_permiso_cne)
    if not selected_permiso:
        raise HTTPException(400, "Selecciona permiso CRE/CNE transportista.")
    modalidad_permiso, clave_instalacion_default, descripcion_instalacion_default = _covol_permit_identity(selected_permiso)
    sb = _sb(token)
    equipment = _covol_required_equipment_counts(sb, uid, pid, selected_permiso)
    # La descarga es una generación reproducible, no un bloqueo contable.
    # Conservamos metadatos de cierres históricos si existen, pero no son requisito.
    cierre = _covol_month_closed(sb, uid, pid, periodo, selected_permiso) or {}
    settings = _load_settings(token, uid, pid)
    fiscal = settings.get("perfil_fiscal") or {}
    rfc_contribuyente = _first_text(fiscal.get("rfc_contribuyente"))
    if not rfc_contribuyente:
        raise HTTPException(400, "Configura RFC fiscal de Transporte en Administración.")
    rows = (
        sb.table(TBL_VIAJES)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .in_("status", ["timbrado", "cancelado"])
        .like("fecha_hora_salida", f"{periodo}%")
        .execute()
        .data
        or []
    )
    selected_permiso_row: dict[str, Any] = {}
    try:
        permiso_rows = (
            sb.table(TBL_PROVEEDORES)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .eq("activo", True)
            .eq("permiso_cre", selected_permiso)
            .limit(1)
            .execute()
            .data
            or []
        )
        selected_permiso_row = _normalize_permiso_row(permiso_rows[0]) if permiso_rows else {}
    except Exception:
        selected_permiso_row = {}

    viajes_para_covol: list[dict[str, Any]] = []
    seen_movements: set[tuple[str, str]] = set()
    try:
        invoice_rows = _covol_ingreso_invoices_for_permit(sb, uid, pid, selected_permiso, periodo)
        if invoice_rows:
            for invoice in invoice_rows:
                xml_content = invoice.get("xml_content") or ""
                if not xml_content or not _first_text(invoice.get("uuid_carta_ingreso"), invoice.get("uuid_sat")):
                    continue
                try:
                    invoice_movements = _covol_movements_from_ingreso_xml(
                        xml_content.encode("utf-8") if isinstance(xml_content, str) else xml_content,
                        f"Carta Ingreso {invoice.get('id')}",
                        periodo,
                        selected_permiso,
                        selected_permiso_row,
                    )
                except Exception as exc:
                    logger.info("COVOL Transporte omitió Carta Ingreso %s inválida: %s", invoice.get("id"), exc)
                    continue
                for movement in invoice_movements:
                    key = (_first_text(movement.get("uuid_cfdi")).upper(), _first_text(movement.get("tipo_movimiento")).lower())
                    if key in seen_movements:
                        continue
                    seen_movements.add(key)
                    viajes_para_covol.append(movement)
    except Exception as exc:
        raise HTTPException(500, f"No se pudieron consultar las Cartas Ingreso timbradas: {exc}") from exc

    permisos_detectados: set[str] = set()
    for row in rows:
        meta = _meta(row)
        if _status_cancelado(row.get("status"), row.get("estatus"), row.get("carta_porte_status"), meta.get("carta_porte_status")) and _cancelacion_fiscal_confirmada(row, meta):
            continue
        permiso_viaje = _first_text(row.get("num_permiso_cne"), meta.get("num_permiso_cne"), meta.get("permiso_transportista"))
        if permiso_viaje:
            permisos_detectados.add(permiso_viaje)
    try:
        external_rows = (
            sb.table(TBL_COVOL_EXTERNOS)
            .select("*")
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .eq("periodo", periodo)
            .execute()
            .data
            or []
        )
        for external in external_rows:
            external_permit = _first_text(external.get("num_permiso_cne"))
            if external_permit != selected_permiso:
                continue
            external_product = _first_text(external.get("producto"), external.get("clave_producto"), external.get("clave_subproducto"))
            if not selected_permiso_row or not _permiso_product_family_match(selected_permiso_row, external_product):
                continue
            external_movement = {
                "uuid_cfdi": external.get("uuid_cfdi") or "",
                "id_ccp": external.get("id_ccp") or "",
                "num_permiso_cne": selected_permiso,
                "tipo_movimiento": external.get("tipo_movimiento") or "descarga",
                "tipo_cfdi": "Ingreso",
                "fecha_hora_salida": external.get("fecha_hora") or "",
                "fecha_transaccion": (
                    (_parse_json_value(external.get("metadata"), {}) or {}).get("carta_ingreso_fecha")
                    or external.get("fecha_hora")
                    or ""
                ),
                "rfc_receptor": external.get("rfc_contraparte") or "",
                "nombre_receptor": external.get("nombre_contraparte") or "",
                "productos": [{
                    "clave_producto": external.get("clave_producto") or "",
                    "clave_subproducto": external.get("clave_subproducto") or "",
                    "descripcion": external.get("producto") or "",
                    "cantidad_litros": external.get("volumen_litros") or 0,
                    "importe": external.get("importe") or 0,
                }],
            }
            key = (_first_text(external_movement.get("uuid_cfdi")).upper(), _first_text(external_movement.get("tipo_movimiento")).lower())
            if key not in seen_movements:
                seen_movements.add(key)
                viajes_para_covol.append(external_movement)
    except Exception as exc:
        logger.info("COVOL Transporte sin movimientos externos: %s", exc)
    if not viajes_para_covol:
        detalle = f" Permisos detectados: {', '.join(sorted(permisos_detectados))}." if permisos_detectados else ""
        raise HTTPException(404, f"No hay Cartas Ingreso timbradas para el permiso {selected_permiso} en {periodo}.{detalle}")

    composition = {}
    if modalidad_permiso in {"PER48", "PER51"}:
        try:
            composition = composition_for_month(selected_permiso_row.get("metadata"), periodo)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    covol_settings = {
        "RfcContribuyente": rfc_contribuyente,
        "NombreContribuyente": _first_text(fiscal.get("nombre_fiscal")),
        "RfcProveedor": RFC_PROVEEDOR_DEFAULT,
        "NumeroAutotanques": equipment["numero_autotanques"],
        "NumeroDuctosEntradaSalida": equipment["numero_ductos_entrada_salida"],
        "ComposDePropanoEnGasLP": composition.get("propano"),
        "ComposDeButanoEnGasLP": composition.get("butano"),
        "DictamenComposicionGasLP": composition,
        "NumPermiso": selected_permiso,
        "ClaveInstalacion": clave_instalacion_default,
        "DescripcionInstalacion": payload.descripcion_instalacion or (cierre.get("metadata") or {}).get("descripcion_instalacion") or fiscal.get("descripcion_instalacion") or descripcion_instalacion_default,
        "ModalidadPermiso": modalidad_permiso,
        "display_name": _first_text(fiscal.get("nombre_fiscal"), "GE Control Transporte"),
    }
    try:
        sat_dict, meta = build_transport_covol(
            viajes=viajes_para_covol,
            settings=covol_settings,
            anio=payload.anio,
            mes=payload.mes,
            inventario_inicial_litros=payload.inventario_inicial_litros,
        )
        with TemporaryDirectory(prefix="transporte-covol-") as output_dir:
            archivos = save_transport_covol(sat_dict, meta, covol_settings, output_dir)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"Error al generar JSON SAT Transporte: {exc}") from exc

    background_tasks.add_task(_record_covol_download, sb, {
        "user_id": uid,
        "perfil_id": pid,
        "periodo": periodo,
        "filename_base": meta.get("first_uuid", "")[:8],
        "json_name": archivos["json_name"],
        "zip_name": archivos["zip_name"],
        "json_content": archivos["json_content"],
        "zip_b64": archivos["zip_b64"],
        "total_cargas": meta.get("total_cargas", 0),
        "total_descargas": meta.get("total_descargas", 0),
        "num_productos": meta.get("num_productos", 0),
        "created_at": _now_iso(),
    })
    return {
        "ok": True,
        "periodo": periodo,
        "json_name": archivos["json_name"],
        "xml_name": archivos.get("xml_name"),
        "zip_name": archivos["zip_name"],
        "json_content": archivos["json_content"],
        "xml_content": archivos.get("xml_content"),
        "zip_b64": archivos["zip_b64"],
        "num_permiso_cne": selected_permiso,
        "permisos_detectados": sorted(permisos_detectados),
        "meta": {**meta, "num_permiso_cne": selected_permiso, "permisos_detectados": sorted(permisos_detectados),
                 "dictamen_composicion_gas_lp": composition or None},
    }


def _quarter_bounds(anio: int, trimestre: int) -> tuple[datetime, datetime]:
    if anio < 2000 or anio > 2100 or trimestre not in {1, 2, 3, 4}:
        raise HTTPException(400, "Año o trimestre inválido.")
    start_month = (trimestre - 1) * 3 + 1
    start = datetime(anio, start_month, 1, tzinfo=timezone.utc)
    end = datetime(anio + (1 if trimestre == 4 else 0), 1 if trimestre == 4 else start_month + 3, 1, tzinfo=timezone.utc)
    return start, end


def _quarterly_permit(sb: Any, uid: str, pid: int, permit_id: int) -> tuple[dict[str, Any], str]:
    rows = (
        sb.table(TBL_PROVEEDORES).select("*")
        .eq("id", permit_id).eq("user_id", uid).eq("perfil_id", pid).eq("activo", True)
        .limit(1).execute().data or []
    )
    if not rows:
        raise HTTPException(404, "Permiso de operación no encontrado para la empresa activa.")
    permit = _normalize_permiso_row(rows[0])
    if _normalize_producto_value(permit.get("tipo")) not in {"TRANSPORTISTA", "CLIENTE", "PERMISIONARIO", "RAZONSOCIAL", "RAZON_SOCIAL"}:
        raise HTTPException(400, "El registro seleccionado no es un permiso de transportista.")
    family = transport_product_family(permit.get("producto"))
    if family not in {"gas_lp", "petroliferos"}:
        raise HTTPException(400, "El permiso debe estar clasificado como Gas LP o Petrolíferos.")
    return permit, family


def _quarterly_catalog_map(sb: Any, table: str, uid: str, pid: int) -> dict[int, dict[str, Any]]:
    try:
        rows = sb.table(table).select("*").eq("user_id", uid).eq("perfil_id", pid).limit(2000).execute().data or []
        return {int(row["id"]): row for row in rows if row.get("id")}
    except Exception:
        return {}


def _quarterly_trip_rows(sb: Any, uid: str, pid: int, permit_id: int, anio: int, trimestre: int) -> list[dict[str, Any]]:
    start, end = _quarter_bounds(anio, trimestre)
    start_value = start.replace(tzinfo=None).isoformat()
    end_value = end.replace(tzinfo=None).isoformat()

    def base_query() -> Any:
        return (
            sb.table(TBL_VIAJES).select("*")
            .eq("user_id", uid).eq("perfil_id", pid).eq("permiso_operacion_id", permit_id)
        )

    # La plantilla define Fecha del Servicio como la descarga. Por eso el viaje
    # pertenece al trimestre de llegada; la salida sólo es respaldo si no se
    # capturó llegada. Usar la salida para filtrar y la llegada para exportar
    # podía introducir un 1 de octubre dentro de T3.
    arrived = (
        base_query().gte("fecha_hora_llegada", start_value).lt("fecha_hora_llegada", end_value)
        .order("fecha_hora_llegada").limit(5000).execute().data or []
    )
    without_arrival = (
        base_query().is_("fecha_hora_llegada", "null")
        .gte("fecha_hora_salida", start_value).lt("fecha_hora_salida", end_value)
        .order("fecha_hora_salida").limit(5000).execute().data or []
    )
    rows_by_id = {int(row["id"]): row for row in [*arrived, *without_arrival] if row.get("id")}
    rows = sorted(
        rows_by_id.values(),
        key=lambda row: _first_text(row.get("fecha_hora_llegada"), row.get("fecha_hora_salida")),
    )
    return [row for row in rows if not _status_cancelado(row.get("status"), row.get("estatus"), row.get("operacion_status"))]


def _glp_origin_type(origin: dict[str, Any]) -> str:
    return {
        "recepcion_entrega": "Instalación de Recepción y Entrega",
        "almacenamiento": "Sistema de almacenamiento",
        "centro_procesador_gas": "Centro Procesador de Gas",
        "refineria": "Refinería",
        "planta_distribucion": "Planta de Distribución",
        "transporte_ferreo": "Sistema de transporte férreo",
        "sistema_transporte": "Sistema de transporte",
    }.get(_first_text(origin.get("clasificacion_trimestral_glp")), "")


def _quarterly_destination_for_trip(
    trip: dict[str, Any], destinations: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    direct = destinations.get(int(trip.get("destino_id") or 0), {})
    if direct:
        return direct
    client_id = int(_meta(trip).get("cliente_id") or 0)
    if not client_id:
        return {}
    matches = [row for row in destinations.values() if int(row.get("cliente_id") or 0) == client_id]
    return matches[0] if len(matches) == 1 else {}


def _quarterly_glp_data(
    trips: list[dict[str, Any]],
    vehicles: dict[int, dict[str, Any]],
    origins: dict[int, dict[str, Any]],
    destinations: dict[int, dict[str, Any]],
) -> tuple[list[list[Any]], list[dict[str, Any]]]:
    output: list[list[Any]] = []
    errors: list[dict[str, Any]] = []
    for trip in trips:
        meta = _meta(trip)
        vehicle = _normalize_catalog_row("vehiculos", vehicles.get(int(trip.get("vehiculo_id") or 0), {}))
        origin = _normalize_catalog_row("origenes", origins.get(int(trip.get("origen_id") or 0), {}))
        destination = _normalize_catalog_row("destinos", _quarterly_destination_for_trip(trip, destinations))
        point_type = _glp_origin_type(origin)
        installation_name = _first_text(origin.get("nombre_instalacion_cne"), origin.get("nombre")) if point_type == "Instalación de Recepción y Entrega" else ""
        date_value = _first_text(trip.get("fecha_hora_llegada"), trip.get("fecha_hora_salida"))
        total = _num(meta.get("total_flete") or meta.get("importe_servicio_iva") or trip.get("importe_total"))
        values = [
            date_value,
            _first_text(vehicle.get("id_cre")),
            _first_text(meta.get("permiso_comercializacion"), meta.get("proveedor_permiso"), (meta.get("documento_detectado") or {}).get("permiso") if isinstance(meta.get("documento_detectado"), dict) else ""),
            _num(trip.get("peso_kg") or meta.get("peso_kg") or _first_product(trip).get("peso_kg")),
            total,
            point_type,
            installation_name,
            _first_text(origin.get("permiso_cre")),
            _first_text(destination.get("permiso_cre")),
        ]
        required = {
            "fecha_servicio": values[0], "id_cre": values[1], "glp_transportado_kg": values[3],
            "punto_origen": values[5], "permiso_origen": values[7], "permiso_destinatario": values[8],
        }
        if point_type == "Instalación de Recepción y Entrega":
            required["nombre_instalacion"] = values[6]
        missing = [field for field, value in required.items() if value in {None, "", 0}]
        if missing:
            errors.append({
                "viaje_id": trip.get("id"), "faltantes": missing,
                "origen_id": trip.get("origen_id"), "origen": _first_text(origin.get("nombre")),
                "destino_id": trip.get("destino_id"), "destino": _first_text(destination.get("nombre")),
                "vehiculo_id": trip.get("vehiculo_id"),
            })
        output.append(values)
    return output, errors


def _build_glp_quarterly_xls(rows: list[list[Any]]) -> bytes:
    try:
        import xlwt
    except ImportError as exc:
        raise HTTPException(503, "Falta instalar xlwt para generar la plantilla .xls de Gas LP.") from exc
    book = xlwt.Workbook(encoding="utf-8")
    headers = [
        "Fecha del Servicio\n(Fecha en la que se realiza la descarga del GLP)", "ID asignado por la CRE",
        "No. de Permiso de comercialización\n(en su caso)", "Volumen de GLP transportado (kg)",
        "Importe del servicio\n*Incluyendo IVA", "Punto de Origen",
        "Nombre de la Instalación de Recepción y Entrega\n(en su caso)", "No. de Permiso del punto de origen",
        "No. de Permiso del Destinatario",
    ]
    header_style = xlwt.easyxf("font: bold on, colour white; pattern: pattern solid, fore_colour dark_blue; align: wrap on, vert centre, horiz centre;")
    date_style = xlwt.easyxf(num_format_str="DD/MM/YYYY")
    money_style = xlwt.easyxf(num_format_str='#,##0.00')
    for sheet_name, normalized_headers in (("Informe de Compra", headers), ("Layout", ["FechaServ", "IdCre", "NoPermisoComercializacion", "GLPTransportado", "Precio", "PuntoOrigen", "NombreInstalacion", "PermisoPuntoOrigen", "PermisoDestinatario"])):
        sheet = book.add_sheet(sheet_name)
        for col, header in enumerate(normalized_headers):
            sheet.write(0, col, header, header_style)
            sheet.col(col).width = 5200
        sheet.row(0).height = 1000
        for row_index, values in enumerate(rows, start=1):
            for col, value in enumerate(values):
                if col == 0 and value:
                    try:
                        value = datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
                        sheet.write(row_index, col, value, date_style)
                        continue
                    except Exception:
                        pass
                sheet.write(row_index, col, value, money_style if col in {3, 4} else xlwt.Style.default_style)
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def _build_petroliferos_quarterly_xlsx(
    trips: list[dict[str, Any]],
    vehicles: dict[int, dict[str, Any]],
    origins: dict[int, dict[str, Any]],
    destinations: dict[int, dict[str, Any]],
    products: dict[int, dict[str, Any]],
    trailers: Optional[dict[int, dict[str, Any]]] = None,
) -> tuple[bytes, list[dict[str, Any]]]:
    import xlsxwriter
    stream = io.BytesIO()
    book = xlsxwriter.Workbook(stream, {"in_memory": True})
    header = book.add_format({"bold": True, "font_color": "white", "bg_color": "#17365D", "text_wrap": True, "align": "center", "valign": "vcenter"})
    date_fmt = book.add_format({"num_format": "dd/mm/yyyy"})
    number_fmt = book.add_format({"num_format": "#,##0.00"})
    errors: list[dict[str, Any]] = []
    detail: list[dict[str, Any]] = []
    trailers = trailers or {}
    for trip in trips:
        meta = _meta(trip)
        vehicle = _normalize_catalog_row("vehiculos", vehicles.get(int(trip.get("vehiculo_id") or 0), {}))
        origin = _normalize_catalog_row("origenes", origins.get(int(trip.get("origen_id") or 0), {}))
        destination = _normalize_catalog_row("destinos", _quarterly_destination_for_trip(trip, destinations))
        product = _normalize_catalog_row("productos", products.get(int(trip.get("producto_operacion_id") or trip.get("producto_id") or 0), {}))
        vehicle_meta = _meta(vehicle)
        trailer_id = int(trip.get("remolque_id") or meta.get("remolque_id") or vehicle.get("remolque_id") or vehicle_meta.get("remolque_id") or 0)
        trailer = _normalize_catalog_row("remolques", trailers.get(trailer_id, {}))
        item = {
            "id": trip.get("id"), "fecha": _first_text(trip.get("fecha_hora_llegada"), trip.get("fecha_hora_salida")),
            "id_cre": _first_text(vehicle.get("id_cre")), "placas": _first_text(vehicle.get("placas")),
            "capacidad": _num(trailer.get("capacidad_litros") or _meta(trailer).get("capacidad_litros") or vehicle.get("capacidad_litros") or _meta(vehicle).get("capacidad_litros")),
            "producto": _first_text(product.get("descripcion"), _first_product(trip).get("descripcion")),
            "volumen": _num(trip.get("volumen_total_litros") or trip.get("volumen_litros") or _first_product(trip).get("cantidad_litros")),
            "origen": _first_text(origin.get("nombre"), trip.get("nombre_origen")), "permiso_origen": _first_text(origin.get("permiso_cre")),
            "destino": _first_text(destination.get("nombre"), trip.get("nombre_destino")), "permiso_destino": _first_text(destination.get("permiso_cre")),
            "subtotal": _num(trip.get("subtotal_flete") or meta.get("subtotal_flete")), "iva": _num(meta.get("iva_flete")),
            "retencion": _num(trip.get("retencion") or meta.get("retencion_flete")), "total": _num(meta.get("total_flete")),
            "tarifa": _num((meta.get("tarifa_calculo") or {}).get("tarifa") if isinstance(meta.get("tarifa_calculo"), dict) else 0),
            "regla": _first_text((meta.get("tarifa_calculo") or {}).get("regla_calculo") if isinstance(meta.get("tarifa_calculo"), dict) else ""),
        }
        missing = [key for key in ("fecha", "id_cre", "capacidad", "producto", "volumen", "origen", "permiso_origen", "destino", "permiso_destino") if item[key] in {None, "", 0}]
        if missing:
            errors.append({"viaje_id": trip.get("id"), "faltantes": missing})
        detail.append(item)
    sheets = {
        "Volumenes": (["Fecha", "Producto", "Volumen (L)"], [[d["fecha"], d["producto"], d["volumen"]] for d in detail]),
        "Capacidad": (["ID CNE/CRE de unidad", "Placas", "Capacidad (L)"], [[d["id_cre"], d["placas"], d["capacidad"]] for d in detail]),
        "Procedencia": (["Producto", "Origen", "Permiso origen", "Destino", "Permiso destino"], [[d["producto"], d["origen"], d["permiso_origen"], d["destino"], d["permiso_destino"]] for d in detail]),
        "Fletes": (["Fecha", "ID unidad", "Producto", "Origen", "Destino", "Volumen (L)"], [[d["fecha"], d["id_cre"], d["producto"], d["origen"], d["destino"], d["volumen"]] for d in detail]),
        "Tarifas y cargos": (["Viaje", "Regla", "Tarifa", "Subtotal", "IVA", "Retención", "Total"], [[d["id"], d["regla"], d["tarifa"], d["subtotal"], d["iva"], d["retencion"], d["total"]] for d in detail]),
        "Ingresos tarifa": (["Concepto", "Importe"], [["Subtotal", sum(d["subtotal"] for d in detail)], ["IVA", sum(d["iva"] for d in detail)], ["Retención", sum(d["retencion"] for d in detail)], ["Ingresos por tarifa", sum(d["total"] for d in detail)]]),
    }
    for name, (columns, data) in sheets.items():
        ws = book.add_worksheet(name)
        ws.hide_gridlines(2)
        ws.freeze_panes(1, 0)
        ws.set_row(0, 32)
        ws.set_column(0, len(columns) - 1, 22)
        for col, value in enumerate(columns):
            ws.write(0, col, value, header)
        for row_index, values in enumerate(data, start=1):
            for col, value in enumerate(values):
                if col == 0 and name in {"Volumenes", "Fletes"} and value:
                    try:
                        ws.write_datetime(row_index, col, datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None), date_fmt)
                        continue
                    except Exception:
                        pass
                ws.write(row_index, col, value, number_fmt if isinstance(value, (int, float)) else None)
    book.close()
    return stream.getvalue(), errors


def _quarterly_safe_permit(value: str) -> str:
    return re.sub(r"[^A-Z0-9-]+", "-", str(value or "").upper().replace("/", "-")).strip("-")


@router.get("/tr-v2/reportes/trimestrales/historial")
async def transporte_v2_trimestral_history(
    authorization: str = Header(default=""), perfil_id: Optional[int] = Query(default=None),
    permiso_operacion_id: Optional[int] = Query(default=None, gt=0), x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona empresa.")
    try:
        sb = _sb(token)
        query = (
            sb.table(TBL_TRIMESTRALES).select("*")
            .eq("user_id", uid).eq("perfil_id", pid).neq("status", "eliminado")
        )
        if permiso_operacion_id:
            _quarterly_permit(sb, uid, pid, permiso_operacion_id)
            query = query.eq("permiso_operacion_id", permiso_operacion_id)
        rows = query.order("generated_at", desc=True).limit(100).execute().data or []
        return {"ok": True, "items": rows}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_TRIMESTRALES), status_code=409)
        raise HTTPException(500, f"No se pudo cargar el historial trimestral: {exc}")


@router.get("/tr-v2/reportes/trimestrales/preparar")
async def transporte_v2_prepare_quarterly(
    permiso_operacion_id: int = Query(..., gt=0), anio: int = Query(..., ge=2024, le=2100),
    trimestre: int = Query(..., ge=1, le=4), perfil_id: Optional[int] = Query(default=None),
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona empresa.")
    sb = _sb(token)
    permit, family = _quarterly_permit(sb, uid, pid, permiso_operacion_id)
    trips = _quarterly_trip_rows(sb, uid, pid, permiso_operacion_id, anio, trimestre)
    vehicles = _quarterly_catalog_map(sb, TBL_VEHICULOS, uid, pid)
    origins = _quarterly_catalog_map(sb, TBL_ORIGENES, uid, pid)
    destinations = _quarterly_catalog_map(sb, TBL_DESTINOS, uid, pid)
    products = _quarterly_catalog_map(sb, TBL_PRODUCTOS, uid, pid)
    trailers = _quarterly_catalog_map(sb, TBL_REMOLQUES, uid, pid)
    if family == "gas_lp":
        _, errors = _quarterly_glp_data(trips, vehicles, origins, destinations)
        sections = ["Informe de Compra", "Layout de nueve columnas Gas LP"]
    else:
        _, errors = _build_petroliferos_quarterly_xlsx(trips, vehicles, origins, destinations, products, trailers)
        sections = ["Volúmenes", "Capacidad", "Procedencia", "Fletes", "Tarifas y cargos", "Ingresos por tarifa"]
    return {
        "ok": True, "ready": bool(trips) and not errors, "family": family,
        "family_label": "Gas LP" if family == "gas_lp" else "Petrolíferos",
        "permiso_operacion_id": permiso_operacion_id, "num_permiso_cne": _first_text(permit.get("permiso_cre")),
        "trip_count": len(trips), "errors": errors, "sections": sections,
    }


@router.post("/tr-v2/reportes/trimestrales/generar")
async def transporte_v2_generate_quarterly(
    payload: TransporteV2TrimestralRequest, authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona empresa.")
    sb = _sb(token)
    permit, family = _quarterly_permit(sb, uid, pid, payload.permiso_operacion_id)
    trips = _quarterly_trip_rows(sb, uid, pid, payload.permiso_operacion_id, payload.anio, payload.trimestre)
    if not trips:
        raise HTTPException(404, "No hay viajes de este permiso en el trimestre seleccionado.")
    vehicles = _quarterly_catalog_map(sb, TBL_VEHICULOS, uid, pid)
    origins = _quarterly_catalog_map(sb, TBL_ORIGENES, uid, pid)
    destinations = _quarterly_catalog_map(sb, TBL_DESTINOS, uid, pid)
    products = _quarterly_catalog_map(sb, TBL_PRODUCTOS, uid, pid)
    trailers = _quarterly_catalog_map(sb, TBL_REMOLQUES, uid, pid)
    if family == "gas_lp":
        data, errors = _quarterly_glp_data(trips, vehicles, origins, destinations)
        if errors:
            raise HTTPException(422, {"code": "quarterly_missing_regulatory_data", "family": family, "message": "Completa los datos regulatorios de Gas LP antes de generar.", "items": errors})
        content = _build_glp_quarterly_xls(data)
        extension, mime, prefix = "xls", "application/vnd.ms-excel", "CNE_GLPT"
    else:
        content, errors = _build_petroliferos_quarterly_xlsx(trips, vehicles, origins, destinations, products, trailers)
        if errors:
            raise HTTPException(422, {"code": "quarterly_missing_regulatory_data", "family": family, "message": "Completa los datos regulatorios de Petrolíferos antes de generar.", "items": errors})
        extension, mime, prefix = "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "CNE_PETROLIFEROS"
    permit_number = _first_text(permit.get("permiso_cre"))
    filename = f"{prefix}_{payload.anio}_T{payload.trimestre}_{_quarterly_safe_permit(permit_number)}.{extension}"
    digest = hashlib.sha256(content).hexdigest()
    folio = f"GEC-{payload.anio}T{payload.trimestre}-{secrets.token_hex(4).upper()}"
    storage_path = f"trimestrales/{uid}/{pid}/{payload.anio}/T{payload.trimestre}/{folio}/{filename}"
    stored = False
    try:
        sb.storage.from_(DOCUMENT_BUCKET).upload(storage_path, content, {"content-type": mime, "upsert": "false"})
        stored = True
    except Exception as exc:
        logger.warning("No se pudo almacenar reporte trimestral %s: %s", folio, exc)
        storage_path = ""
    history_row = {
        "user_id": uid, "perfil_id": pid, "permiso_operacion_id": payload.permiso_operacion_id,
        "num_permiso_cne": permit_number, "familia_producto": family, "anio": payload.anio,
        "trimestre": payload.trimestre, "folio_interno": folio, "nombre_archivo": filename,
        "mime_type": mime, "sha256": digest, "size_bytes": len(content),
        "storage_bucket": DOCUMENT_BUCKET if stored else "", "storage_path": storage_path,
        "generated_by": uid, "generated_at": _now_iso(), "status": "generado",
        "metadata": {"viaje_ids": [row.get("id") for row in trips], "viajes": len(trips), "template": "FE83_Informe_Viajes_V4" if family == "gas_lp" else "CNE_petroliferos_secciones_2026"},
    }
    try:
        inserted = sb.table(TBL_TRIMESTRALES).insert(history_row).execute().data or []
    except Exception as exc:
        if _is_missing_table_error(exc):
            raise HTTPException(409, _missing_schema_payload(TBL_TRIMESTRALES)) from exc
        raise HTTPException(500, f"El archivo se generó, pero no pudo registrarse en el historial: {exc}") from exc
    _audit(uid, token, pid, TBL_TRIMESTRALES, (inserted[0] if inserted else {}).get("id"), "generar_trimestral", {"folio": folio, "sha256": digest, "familia": family})
    return {"ok": True, "item": inserted[0] if inserted else history_row, "filename": filename, "mime_type": mime, "file_b64": base64.b64encode(content).decode("ascii")}


@router.post("/tr-v2/reportes/trimestrales/{report_id}/acuse")
async def transporte_v2_upload_quarterly_ack(
    report_id: int, file: UploadFile = File(...), acuse_folio: str = Form(default=""),
    authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona empresa.")
    content = await file.read()
    if not content or len(content) > 10_000_000:
        raise HTTPException(400, "El acuse debe contener datos y pesar menos de 10 MB.")
    sb = _sb(token)
    rows = sb.table(TBL_TRIMESTRALES).select("*").eq("id", report_id).eq("user_id", uid).eq("perfil_id", pid).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Reporte trimestral no encontrado.")
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", file.filename or "acuse.pdf")
    path = f"trimestrales/{uid}/{pid}/acuses/{report_id}/{safe_name}"
    sb.storage.from_(DOCUMENT_BUCKET).upload(path, content, {"content-type": file.content_type or "application/pdf", "upsert": "true"})
    update = {
        "status": "presentado", "acuse_folio": acuse_folio.strip(), "acuse_fecha": _now_iso(),
        "acuse_sha256": hashlib.sha256(content).hexdigest(), "acuse_nombre": safe_name,
        "acuse_storage_bucket": DOCUMENT_BUCKET, "acuse_storage_path": path, "updated_at": _now_iso(),
    }
    updated = sb.table(TBL_TRIMESTRALES).update(update).eq("id", report_id).eq("user_id", uid).eq("perfil_id", pid).execute().data or []
    _audit(uid, token, pid, TBL_TRIMESTRALES, report_id, "adjuntar_acuse_trimestral", {"acuse_folio": acuse_folio.strip(), "sha256": update["acuse_sha256"]})
    return {"ok": True, "item": updated[0] if updated else {**rows[0], **update}}


@router.post("/tr-v2/reportes/trimestrales/{report_id}/eliminar")
async def transporte_v2_delete_quarterly_draft(
    report_id: int, authorization: str = Header(default=""), x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "Selecciona empresa.")
    sb = _sb(token)
    rows = (
        sb.table(TBL_TRIMESTRALES).select("*")
        .eq("id", report_id).eq("user_id", uid).eq("perfil_id", pid)
        .limit(1).execute().data or []
    )
    if not rows or rows[0].get("status") == "eliminado":
        raise HTTPException(404, "Reporte trimestral no encontrado.")
    report = rows[0]
    if report.get("status") == "presentado" or report.get("acuse_nombre"):
        raise HTTPException(409, "No se puede eliminar un reporte que ya tiene acuse. Debe conservarse como evidencia.")
    storage_bucket = _first_text(report.get("storage_bucket"))
    storage_path = _first_text(report.get("storage_path"))
    if storage_bucket and storage_path:
        try:
            sb.storage.from_(storage_bucket).remove([storage_path])
        except Exception as exc:
            logger.warning("No se pudo retirar archivo trimestral %s: %s", report_id, exc)
            raise HTTPException(500, "No se pudo retirar el archivo almacenado; el registro se conservó.") from exc
    update = {"status": "eliminado", "deleted_at": _now_iso(), "deleted_by": uid, "updated_at": _now_iso()}
    updated = (
        sb.table(TBL_TRIMESTRALES).update(update)
        .eq("id", report_id).eq("user_id", uid).eq("perfil_id", pid).eq("status", "generado")
        .execute().data or []
    )
    if not updated:
        raise HTTPException(409, "El reporte cambió de estado y ya no puede eliminarse.")
    _audit(uid, token, pid, TBL_TRIMESTRALES, report_id, "eliminar_borrador_trimestral", {
        "folio": report.get("folio_interno"), "sha256": report.get("sha256"),
    })
    return {"ok": True, "id": report_id}


@router.get("/tr-v2/health")
async def transporte_v2_health():
    return {
        "ok": True,
        "module": "transporte_v2",
        "phase": "fase_2_preview_carta_porte",
        "pac_enabled": True,
        "timbrado_enabled": True,
        "json_sat_enabled": True,
    }


@router.get("/tr-v2/operator/accesses")
async def transporte_v2_operator_accesses(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        q = _sb(token).table(TBL_OPERADOR_ACCESOS).select("*").eq("user_id", uid).order("created_at", desc=True)
        if pid:
            q = q.eq("perfil_id", pid)
        rows = q.limit(100).execute().data or []
        chofer_ids = sorted({int(row.get("chofer_id")) for row in rows if row.get("chofer_id")})
        choferes: dict[int, dict[str, Any]] = {}
        if chofer_ids:
            cq = _sb(token).table(TBL_OPERADORES).select("id,nombre,licencia,telefono,activo").eq("user_id", uid).in_("id", chofer_ids)
            if pid:
                cq = cq.eq("perfil_id", pid)
            chofer_rows = cq.execute().data or []
            choferes = {int(row.get("id")): row for row in chofer_rows if row.get("id")}
        items = []
        for row in rows:
            chofer = choferes.get(int(row.get("chofer_id") or 0), {})
            if not chofer or chofer.get("activo") is False or str(row.get("status") or "").lower() in {"eliminado", "reemplazado"}:
                continue
            items.append({
                "id": row.get("id"),
                "perfil_id": row.get("perfil_id"),
                "chofer_id": row.get("chofer_id"),
                "chofer_nombre": chofer.get("nombre") or f"Operador #{row.get('chofer_id')}",
                "usuario": row.get("usuario") or "",
                "status": row.get("status") or "",
                "expires_at": row.get("expires_at"),
                "last_used_at": row.get("last_used_at"),
                "locked_until": row.get("locked_until"),
                "failed_login_attempts": row.get("failed_login_attempts") or 0,
                "created_at": row.get("created_at"),
            })
        formal_enabled = any("password_hash" in row for row in rows)
        return {"ok": True, "items": items, "mode": "usuario_password" if formal_enabled else "compatibilidad_hasta_migracion"}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_OPERADOR_ACCESOS), status_code=409)
        raise HTTPException(500, f"No se pudieron cargar accesos operador: {exc}")


def _operator_dashboard_state(row: dict, now: datetime) -> str:
    meta = _meta(row)
    bitacora = meta.get("bitacora_operador") or {}
    state = _first_text(bitacora.get("estado")).upper() if isinstance(bitacora, dict) else ""
    if state in {"EN_CURSO", "DESCANSO"}:
        return state
    statuses = [_first_text(value).lower() for value in (
        row.get("status"), row.get("operacion_status"), row.get("carta_porte_status"),
        meta.get("carta_porte_status"),
    )]
    if state not in {"", "SIN_INICIAR"} or any(
        value.startswith("cancel") or value in {"finalizado", "entregado", "cerrado", "eliminado"}
        for value in statuses
    ) or meta.get("eliminado_transporte_v2") or meta.get("finalizado_at") or meta.get("fecha_fin_real"):
        return ""
    if not _first_text(row.get("uuid_cfdi"), meta.get("uuid_carta_porte")):
        return ""
    try:
        dates = [
            datetime.fromisoformat(_first_text(value).replace("Z", "+00:00"))
            for value in (row.get("fecha_hora_salida"), row.get("fecha_hora_llegada"))
        ]
    except ValueError:
        return ""
    start, end = (value if value.tzinfo else value.replace(tzinfo=now.tzinfo) for value in dates)
    return "EN_RUTA_ESTIMADA" if start <= now < end else ""


@router.get("/tr-v2/operator/dashboard")
async def transporte_v2_operator_dashboard(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        select_attempts = [
            "id,perfil_id,chofer_id,vehiculo_id,nombre_origen,nombre_destino,fecha_hora_salida,fecha_hora_llegada,uuid_cfdi,carta_porte_status,status,operacion_status,defaults_json,created_at",
            "id,perfil_id,chofer_id,vehiculo_id,nombre_origen,nombre_destino,fecha_hora_salida,status,operacion_status,defaults_json,created_at",
            "id,perfil_id,chofer_id,vehiculo_id,nombre_origen,nombre_destino,fecha_hora_salida,status,defaults_json,created_at",
            "id,perfil_id,chofer_id,vehiculo_id,defaults_json,created_at",
            "id,perfil_id,defaults_json,created_at",
        ]
        rows = []
        for select_cols in select_attempts:
            try:
                q = (
                    _sb(token)
                    .table(TBL_VIAJES)
                    .select(select_cols)
                    .eq("user_id", uid)
                    .order("fecha_hora_salida", desc=True)
                    .limit(120)
                )
                if pid:
                    q = q.eq("perfil_id", pid)
                rows = q.execute().data or []
                break
            except Exception as select_exc:
                if _missing_column_from_error(select_exc):
                    continue
                raise
    except Exception as exc:
        raise HTTPException(500, f"No se pudo cargar dashboard operador: {exc}") from exc

    now = datetime.now(ZoneInfo("America/Mexico_City"))
    active_rows: list[dict[str, Any]] = []
    for row in rows:
        estado = _operator_dashboard_state(row, now)
        if estado:
            active_rows.append({**row, "dashboard_estado": estado})

    pretrip_rows: list[dict[str, Any]] = []
    try:
        aq = (
            _sb(token).table(TBL_OPERADOR_ACCESOS)
            .select("id,perfil_id,chofer_id,pretrip_json")
            .eq("user_id", uid)
            .eq("status", "activo")
        )
        if pid:
            aq = aq.eq("perfil_id", pid)
        for access in aq.limit(250).execute().data or []:
            pretrip = _parse_json_value(access.get("pretrip_json"), {})
            if _first_text(pretrip.get("estado")).upper() in {"EN_RUTA_VACIO", "EN_TERMINAL"}:
                pretrip_rows.append({**access, "pretrip": pretrip})
    except Exception as exc:
        if _missing_column_from_error(exc) != "pretrip_json":
            logger.info("Dashboard operador continuará sin recorridos vacíos: %s", exc)

    chofer_ids = sorted({
        *{int(_first_text(row.get("chofer_id"), row.get("operador_id")) or 0) for row in active_rows if _first_text(row.get("chofer_id"), row.get("operador_id"))},
        *{int(row.get("chofer_id") or 0) for row in pretrip_rows if row.get("chofer_id")},
    })
    vehiculo_ids = sorted({int(row.get("vehiculo_id")) for row in active_rows if row.get("vehiculo_id")})
    choferes: dict[int, dict[str, Any]] = {}
    vehiculos: dict[int, dict[str, Any]] = {}
    if chofer_ids:
        try:
            cq = _sb(token).table(TBL_OPERADORES).select("id,nombre,licencia,tipo_licencia,metadata").eq("user_id", uid).in_("id", chofer_ids)
            if pid:
                cq = cq.eq("perfil_id", pid)
            normalized_choferes = [
                _normalize_catalog_row("operadores", row)
                for row in (cq.execute().data or [])
                if row.get("id")
            ]
            choferes = {int(row.get("id")): row for row in normalized_choferes}
        except Exception as exc:
            logger.info("Dashboard operador continuará sin detalle de choferes: %s", exc)
    if vehiculo_ids:
        try:
            vq = _sb(token).table(TBL_VEHICULOS).select("id,alias,numero_economico,placas").eq("user_id", uid).in_("id", vehiculo_ids)
            if pid:
                vq = vq.eq("perfil_id", pid)
            vehiculos = {int(row.get("id")): row for row in (vq.execute().data or []) if row.get("id")}
        except Exception as exc:
            logger.info("Dashboard operador continuará sin detalle de vehículos: %s", exc)

    summary = {"en_ruta": 0, "en_descanso": 0, "incidencias": 0}
    items: list[dict[str, Any]] = []
    for row in active_rows:
        meta = _meta(row)
        bitacora = meta.get("bitacora_operador") if isinstance(meta.get("bitacora_operador"), dict) else {}
        estado = row["dashboard_estado"]
        events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
        start_event = next((
            event for event in events
            if _first_text(event.get("accion")).upper() in {"INICIAR", "INICIAR_VACIO"}
        ), None)
        last_event = events[-1] if events else {}
        descansos = sum(1 for event in events if _first_text(event.get("accion")).upper() == "DESCANSO")
        incidencias = sum(1 for event in events if _first_text(event.get("accion")).upper() == "INCIDENCIA")
        summary["incidencias"] += incidencias
        if estado == "DESCANSO":
            summary["en_descanso"] += 1
        else:
            summary["en_ruta"] += 1
        chofer_id = int(_first_text(row.get("chofer_id"), row.get("operador_id")) or 0)
        vehiculo_id = int(row.get("vehiculo_id") or 0)
        chofer = choferes.get(chofer_id, {})
        vehiculo = vehiculos.get(vehiculo_id, {})
        vehicle_name = _first_text(vehiculo.get("alias"), vehiculo.get("numero_economico"), meta.get("vehiculo_alias"))
        vehicle_plates = _first_text(vehiculo.get("placas"), meta.get("placas"))
        vehicle_label = " · ".join(part for part in [vehicle_name, vehicle_plates] if part)
        items.append({
            "viaje_id": row.get("id"),
            "estado": estado,
            "operador_id": chofer_id,
            "operador_nombre": _first_text(chofer.get("nombre"), meta.get("operador_nombre"), row.get("operador_nombre"), f"Operador #{chofer_id or ''}"),
            "licencia": _first_text(chofer.get("licencia")),
            "tipo_licencia": _first_text(chofer.get("tipo_licencia")),
            "vencimiento_licencia": _first_text(chofer.get("vencimiento_licencia")),
            "origen": _first_text(row.get("origen"), row.get("nombre_origen"), meta.get("origen_sugerido"), meta.get("origen")),
            "destino": _first_text(row.get("destino"), row.get("nombre_destino"), meta.get("destino_sugerido"), meta.get("destino")),
            "producto": _operator_trip_quantity_summary(row).get("producto") or "No capturado",
            "vehiculo": vehicle_label or "No capturado",
            "tiempo_ruta": _operator_dashboard_elapsed((start_event or {}).get("created_at") or row.get("fecha_hora_salida") or row.get("created_at"), now),
            "tiempo_estado": _operator_dashboard_elapsed(last_event.get("created_at"), now),
            "descansos": descansos,
            "incidencias": incidencias,
            "ultimo_evento": _operator_dashboard_event_time(last_event.get("created_at")),
            "eventos": [
                {
                    "fecha": _operator_dashboard_event_time(event.get("created_at")),
                    "accion": _first_text(event.get("accion")),
                    "descripcion": _first_text(event.get("nota"), event.get("estado")),
                    "etapa": _first_text(event.get("etapa"), "TRASLADO_CON_CARGA"),
                    "ubicacion": event.get("ubicacion") if isinstance(event.get("ubicacion"), dict) else {},
                }
                for event in events[-8:]
            ],
        })
    for access in pretrip_rows:
        pretrip = access["pretrip"]
        events = pretrip.get("eventos") if isinstance(pretrip.get("eventos"), list) else []
        last_event = events[-1] if events else {}
        chofer_id = int(access.get("chofer_id") or 0)
        estado = _first_text(pretrip.get("estado")).upper()
        incidencias = sum(1 for event in events if _first_text(event.get("accion")).upper() == "INCIDENCIA")
        summary["incidencias"] += incidencias
        summary["en_ruta"] += 1
        items.append({
            "viaje_id": 0,
            "access_id": access.get("id"),
            "recorrido_iniciado_at": (events[0] if events else {}).get("created_at"),
            "estado": estado,
            "operador_id": chofer_id,
            "operador_nombre": _first_text(choferes.get(chofer_id, {}).get("nombre"), f"Operador #{chofer_id}"),
            "origen": "Salida de base",
            "destino": "Terminal de carga",
            "producto": "Unidad vacía",
            "vehiculo": "Asignación del operador",
            "tiempo_ruta": _operator_dashboard_elapsed((events[0] if events else {}).get("created_at"), now),
            "tiempo_estado": _operator_dashboard_elapsed(last_event.get("created_at"), now),
            "descansos": 0,
            "incidencias": incidencias,
            "ultimo_evento": _operator_dashboard_event_time(last_event.get("created_at")),
            "etapa": "TRASLADO_VACIO",
            "eventos": [{
                "fecha": _operator_dashboard_event_time(event.get("created_at")),
                "accion": _first_text(event.get("accion")),
                "descripcion": _first_text(event.get("nota"), event.get("estado")),
                "etapa": "TRASLADO_VACIO",
                "ubicacion": event.get("ubicacion") if isinstance(event.get("ubicacion"), dict) else {},
            } for event in events[-8:]],
        })
    return {"ok": True, "summary": summary, "items": items}


def _save_operator_pretrip(sb: Any, access: dict[str, Any], pretrip: dict[str, Any]) -> None:
    query = (
        sb.table(TBL_OPERADOR_ACCESOS)
        .update({"pretrip_json": pretrip, "updated_at": _now_iso()})
        .eq("id", access["id"])
        .eq("status", "activo")
    )
    if access.get("updated_at"):
        query = query.eq("updated_at", access["updated_at"])
    else:
        query = query.is_("updated_at", "null")
    if not query.execute().data:
        raise HTTPException(409, "El recorrido cambió. Actualiza la pantalla e inténtalo de nuevo.")


@router.post("/tr-v2/operator/dashboard/pretrip/{access_id}/stop")
async def transporte_v2_operator_dashboard_stop_pretrip(
    access_id: int,
    payload: dict[str, Any],
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    note = _first_text(payload.get("nota"))
    if not note or len(note) > 500:
        raise HTTPException(400, "Indica un motivo de hasta 500 caracteres.")
    sb = _sb(token)
    rows = (
        sb.table(TBL_OPERADOR_ACCESOS)
        .select("id,chofer_id,pretrip_json,updated_at")
        .eq("id", access_id)
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("status", "activo")
        .limit(1).execute().data or []
    )
    if not rows:
        raise HTTPException(404, "Recorrido no encontrado para esta empresa.")
    access = rows[0]
    pretrip = _parse_json_value(access.get("pretrip_json"), {})
    events = pretrip.get("eventos") if isinstance(pretrip.get("eventos"), list) else []
    started_at = _first_text((events[0] if events else {}).get("created_at"))
    if (
        _first_text(pretrip.get("estado")).upper() not in {"EN_RUTA_VACIO", "EN_TERMINAL"}
        or started_at != _first_text(payload.get("recorrido_iniciado_at"))
    ):
        raise HTTPException(409, "El recorrido mostrado ya no está activo. Actualiza la pantalla.")
    state = "FINALIZADO_SIN_CARGA"
    event = {
        "accion": "DETENER_ADMINISTRACION",
        "estado": state,
        "etapa": "TRASLADO_VACIO",
        "nota": note,
        "created_at": _now_iso(),
        "operador_id": access.get("chofer_id"),
        "origen_evento": "ADMINISTRACION",
        "administrador_id": uid,
    }
    _save_operator_pretrip(sb, access, {**pretrip, "estado": state, "eventos": [*events, event]})
    return {"ok": True}


@router.post("/tr-v2/operator/dashboard/{viaje_id}/finalize")
async def transporte_v2_operator_dashboard_finalize(
    viaje_id: int,
    payload: dict[str, Any],
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _sb(token)
    try:
        query = sb.table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid)
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.limit(1).execute().data or []
    except Exception as exc:
        raise HTTPException(500, f"No se pudo consultar el viaje: {exc}") from exc
    if not rows:
        raise HTTPException(404, "Viaje no encontrado para esta empresa.")

    trip = rows[0]
    metadata = _meta(trip)
    bitacora = metadata.get("bitacora_operador") if isinstance(metadata.get("bitacora_operador"), dict) else {}
    current = _first_text(bitacora.get("estado"), "SIN_INICIAR").upper()
    if current not in {"EN_CURSO", "DESCANSO"}:
        raise HTTPException(409, f"El viaje ya no está activo (estado {current}).")

    finalized_at = _now_iso()
    events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
    events.append({
        "accion": "FINALIZAR",
        "estado": "FINALIZADO",
        "nota": _first_text(payload.get("nota"), "Finalizado por administración."),
        "created_at": finalized_at,
        "origen_evento": "ADMINISTRACION",
        "administrador_id": uid,
    })
    bitacora["estado"] = "FINALIZADO"
    bitacora["eventos"] = events
    metadata["bitacora_operador"] = bitacora
    metadata["finalizado_operador_at"] = finalized_at
    metadata["finalizado_administracion_at"] = finalized_at
    metadata["finalizado_administracion_por"] = uid
    update_payload = {
        "defaults_json": metadata,
        "operacion_status": "cerrado",
        "closed_at": finalized_at,
        "updated_at": finalized_at,
    }
    try:
        update_query = sb.table(TBL_VIAJES).update(update_payload).eq("id", viaje_id).eq("user_id", uid)
        if pid:
            update_query = update_query.eq("perfil_id", pid)
        updated_rows = update_query.execute().data or []
        updated = updated_rows[0] if updated_rows else {**trip, **update_payload}
    except Exception as exc:
        logger.info("Cierre administrativo continuará sólo en metadata viaje=%s: %s", viaje_id, exc)
        updated = _update_operator_trip_metadata(sb, trip, metadata)
    return {
        "ok": True,
        "message": "Viaje finalizado por administración.",
        "bitacora": bitacora,
        "viaje": _normalize_viaje_row(updated),
    }


@router.post("/tr-v2/operator/accesses")
async def transporte_v2_operator_access_create(
    payload: TransporteV2OperatorAccessCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    if not pid:
        raise HTTPException(400, "perfil_id requerido.")
    _require_profile_if_present(uid, token, pid)
    if not payload.chofer_id:
        raise HTTPException(400, "chofer_id requerido.")
    chofer_rows = (
        _sb(token)
        .table(TBL_OPERADORES)
        .select("id,nombre,perfil_id,activo")
        .eq("id", payload.chofer_id)
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .limit(1)
        .execute()
        .data
        or []
    )
    if not chofer_rows:
        raise HTTPException(404, "Operador/chofer no encontrado para esta empresa.")
    if chofer_rows[0].get("activo") is False:
        raise HTTPException(400, "No puedes crear acceso para un operador inactivo.")
    password_plain = (payload.token or "").strip()
    if len(password_plain) < 8:
        raise HTTPException(400, "La contraseña debe tener al menos 8 caracteres.")
    usuario = _normalize_operator_username(payload.usuario) or _suggest_operator_username(
        chofer_rows[0].get("nombre") or "operador",
        payload.chofer_id,
    )
    if len(usuario) < 4:
        raise HTTPException(400, "El usuario debe tener al menos 4 caracteres.")
    try:
        _sb(token).table(TBL_OPERADOR_ACCESOS).update({"status": "reemplazado"}).eq("user_id", uid).eq("perfil_id", pid).eq("chofer_id", payload.chofer_id).eq("status", "activo").execute()
    except Exception as exc:
        logger.info("No se pudieron reemplazar accesos previos operador %s/%s: %s", pid, payload.chofer_id, exc)
    try:
        formal_row = {
            "user_id": uid,
            "perfil_id": pid,
            "chofer_id": payload.chofer_id,
            "usuario": usuario,
            "usuario_normalizado": usuario,
            "password_hash": _hash_operator_password(password_plain),
            "token_hash": "",
            "pin_hash": "",
            "session_hash": None,
            "failed_login_attempts": 0,
            "locked_until": None,
            "status": "activo" if payload.activo else "inactivo",
            "expires_at": None,
            "updated_at": _now_iso(),
        }
        try:
            inserted = (
                _sb(token)
                .table(TBL_OPERADOR_ACCESOS)
                .insert(formal_row)
                .execute()
                .data
                or []
            )
            mode = "usuario_password"
        except Exception as formal_exc:
            missing = _missing_column_from_error(formal_exc)
            if missing not in {
                "usuario_normalizado", "password_hash", "session_hash",
                "failed_login_attempts", "locked_until",
            }:
                raise
            # Production-safe compatibility until the deferred migration is
            # explicitly applied after the seven phases.
            inserted = (
                _sb(token)
                .table(TBL_OPERADOR_ACCESOS)
                .insert({
                    "user_id": uid,
                    "perfil_id": pid,
                    "chofer_id": payload.chofer_id,
                    "usuario": usuario,
                    "token_hash": _hash_operator_token(password_plain),
                    "pin_hash": _hash_operator_token(password_plain),
                    "status": "activo" if payload.activo else "inactivo",
                    "expires_at": None,
                    "updated_at": _now_iso(),
                })
                .execute()
                .data
                or []
            )
            mode = "compatibilidad_hasta_migracion"
        item = inserted[0] if inserted else {}
        return {
            "ok": True,
            "item": {
                "id": item.get("id"),
                "perfil_id": pid,
                "chofer_id": payload.chofer_id,
                "chofer_nombre": chofer_rows[0].get("nombre"),
                "usuario": item.get("usuario") or usuario,
                "status": item.get("status") or ("activo" if payload.activo else "inactivo"),
                "expires_at": item.get("expires_at"),
            },
            "password": password_plain,
            "operator_url": "/transporte-v2/login-operador?next=/transporte-v2/operador",
            "mode": mode,
        }
    except Exception as exc:
        if _missing_column_from_error(exc) in {"usuario", "pin_hash", "updated_at"}:
            return _migration_pending_response()
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_OPERADOR_ACCESOS), status_code=409)
        raise HTTPException(500, f"No se pudo crear acceso operador: {exc}")


@router.post("/tr-v2/operator/accesses/{access_id}/deactivate")
async def transporte_v2_operator_access_deactivate(
    access_id: int,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    q = _sb(token).table(TBL_OPERADOR_ACCESOS).update({"status": "inactivo"}).eq("id", access_id).eq("user_id", uid)
    if pid:
        q = q.eq("perfil_id", pid)
    q.execute()
    return {"ok": True}


@router.post("/tr-v2/operator/accesses/{access_id}/unlock")
async def transporte_v2_operator_access_unlock(
    access_id: int,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    query = (
        _sb(token).table(TBL_OPERADOR_ACCESOS)
        .update({"failed_login_attempts": 0, "locked_until": None, "updated_at": _now_iso()})
        .eq("id", access_id).eq("user_id", uid).eq("perfil_id", pid)
    )
    try:
        rows = query.execute().data or []
    except Exception as exc:
        if _missing_column_from_error(exc) in {"failed_login_attempts", "locked_until"}:
            return _migration_pending_response()
        raise
    if not rows:
        raise HTTPException(404, "Acceso operador no encontrado.")
    _audit(uid, token, pid, TBL_OPERADOR_ACCESOS, access_id, "desbloquear_acceso_operador", {})
    return {"ok": True}


@router.post("/tr-v2/operator/accesses/{access_id}/reset-password")
async def transporte_v2_operator_access_reset_password(
    access_id: int,
    payload: TransporteV2OperatorPasswordReset,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    password = str(payload.password or "")
    password_hash = _hash_operator_password(password)
    update = {
        "password_hash": password_hash,
        "session_hash": None,
        "failed_login_attempts": 0,
        "locked_until": None,
        "updated_at": _now_iso(),
    }
    query = (
        _sb(token).table(TBL_OPERADOR_ACCESOS).update(update)
        .eq("id", access_id).eq("user_id", uid).eq("perfil_id", pid)
    )
    try:
        rows = query.execute().data or []
    except Exception as exc:
        if _missing_column_from_error(exc) in {"password_hash", "session_hash", "failed_login_attempts", "locked_until"}:
            return _migration_pending_response()
        raise
    if not rows:
        raise HTTPException(404, "Acceso operador no encontrado.")
    _audit(uid, token, pid, TBL_OPERADOR_ACCESOS, access_id, "restablecer_password_operador", {})
    return {"ok": True, "password": password}


@router.post("/tr-v2/operator/accesses/{access_id}/eliminar")
async def transporte_v2_operator_access_delete(
    access_id: int,
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    query = _sb(token).table(TBL_OPERADOR_ACCESOS).select("id,chofer_id,status").eq("id", access_id).eq("user_id", uid).limit(1)
    if pid:
        query = query.eq("perfil_id", pid)
    rows = query.execute().data or []
    if not rows:
        raise HTTPException(404, "Acceso operador no encontrado para este perfil.")
    row = rows[0]
    chofer_id = row.get("chofer_id")
    revoked_at = _now_iso()
    update = {
        "status": "eliminado",
        "session_hash": None,
        "updated_at": revoked_at,
    }
    try:
        revoked = _sb(token).table(TBL_OPERADOR_ACCESOS).update(update).eq("id", access_id).eq("user_id", uid)
        if pid:
            revoked = revoked.eq("perfil_id", pid)
        result = revoked.execute().data or []
    except Exception as exc:
        if _missing_column_from_error(exc) != "session_hash":
            raise
        fallback = _sb(token).table(TBL_OPERADOR_ACCESOS).update({
            "status": "eliminado",
            "updated_at": revoked_at,
        }).eq("id", access_id).eq("user_id", uid)
        if pid:
            fallback = fallback.eq("perfil_id", pid)
        result = fallback.execute().data or []
    if not result:
        raise HTTPException(404, "Acceso operador no encontrado para revocar.")
    _audit(uid, token, pid, TBL_OPERADOR_ACCESOS, access_id, "revocar_acceso_operador", {
        "chofer_id": chofer_id,
        "retention_days": 365,
        "physical_delete": False,
    })
    return {
        "ok": True,
        "item": result[0],
        "message": "Acceso revocado. El historial operativo se conserva al menos 365 días.",
    }


@router.post("/tr-v2/operator/login")
async def transporte_v2_operator_login(payload: TransporteV2OperatorLoginRequest, request: Request):
    token_plain = (payload.token or payload.pin or "").strip()
    usuario = (payload.usuario or "").strip()
    credential_key = hashlib.sha256(f"{usuario.lower()}:{token_plain}".encode("utf-8")).hexdigest()[:20]
    enforce_rate_limit(
        f"operator-login:ip:{client_ip(request)}",
        limit=20,
        window_seconds=300,
    )
    formal_login = None
    if usuario and token_plain:
        try:
            formal_login = _operator_password_login(usuario, token_plain)
        except Exception as exc:
            if _missing_column_from_error(exc) not in {"usuario_normalizado", "password_hash"}:
                raise
    if formal_login:
        sb, acc, session_plain = formal_login
    else:
        try:
            sb, acc = _operator_context(token_plain, usuario)
        except HTTPException as exc:
            if exc.status_code == 401:
                enforce_rate_limit(
                    f"operator-login:credential:{credential_key}",
                    limit=5,
                    window_seconds=900,
                )
            raise
        session_plain = token_plain
    empresa = {}
    try:
        rows = sb.table("perfiles_empresa").select("id,nombre,rfc").eq("id", acc.get("perfil_id")).limit(1).execute().data or []
        empresa = rows[0] if rows else {}
    except Exception:
        empresa = {}
    return {
        "ok": True,
        "token": session_plain,
        "operator": {
            "access_id": acc.get("id"),
            "perfil_id": acc.get("perfil_id"),
            "chofer_id": acc.get("chofer_id"),
            "nombre": (acc.get("chofer") or {}).get("nombre") or "Operador",
            "licencia": (acc.get("chofer") or {}).get("licencia") or "",
            "empresa": empresa,
            "expires_at": acc.get("expires_at"),
        },
    }


@router.post("/tr-v2/operator/logout")
async def transporte_v2_operator_logout(authorization: str = Header(default="")):
    session_plain = _operator_token_from_header(authorization)
    if not session_plain:
        return {"ok": True}
    sb, acc = _operator_context(session_plain)
    try:
        sb.table(TBL_OPERADOR_ACCESOS).update({
            "session_hash": None,
            "updated_at": _now_iso(),
        }).eq("id", acc.get("id")).execute()
    except Exception as exc:
        if _missing_column_from_error(exc) != "session_hash":
            raise
    return {"ok": True}


@router.get("/tr-v2/operator/me")
async def transporte_v2_operator_me(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    empresa = {}
    try:
        rows = sb.table("perfiles_empresa").select("id,nombre,rfc").eq("id", acc.get("perfil_id")).limit(1).execute().data or []
        empresa = rows[0] if rows else {}
    except Exception:
        empresa = {}
    return {
        "ok": True,
        "operator": {
            "access_id": acc.get("id"),
            "perfil_id": acc.get("perfil_id"),
            "chofer_id": acc.get("chofer_id"),
            "nombre": (acc.get("chofer") or {}).get("nombre") or "Operador",
            "licencia": (acc.get("chofer") or {}).get("licencia") or "",
            "empresa": empresa,
            "expires_at": acc.get("expires_at"),
            "privacy_notice_version": acc.get("privacy_notice_version"),
            "privacy_accepted_at": acc.get("privacy_accepted_at"),
            "pretrip": _parse_json_value(acc.get("pretrip_json"), {}),
        },
    }


@router.post("/tr-v2/operator/privacy/accept")
async def transporte_v2_operator_privacy_accept(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    accepted_at = _now_iso()
    try:
        sb.table(TBL_OPERADOR_ACCESOS).update({
            "privacy_notice_version": "transport-location-v1",
            "privacy_accepted_at": accepted_at,
            "updated_at": accepted_at,
        }).eq("id", acc.get("id")).execute()
    except Exception as exc:
        if _missing_column_from_error(exc) in {"privacy_notice_version", "privacy_accepted_at"}:
            raise HTTPException(409, "La migración diferida de autenticación y aviso de ubicación aún no ha sido aplicada.") from exc
        raise
    return {"ok": True, "version": "transport-location-v1", "accepted_at": accepted_at}


@router.post("/tr-v2/operator/pretrip")
async def transporte_v2_operator_pretrip(payload: dict[str, Any], authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    try:
        _operator_assigned_trip(sb, acc)
        raise HTTPException(409, "Ya existe un viaje asignado; registra el evento en su bitácora.")
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    action = _first_text(payload.get("action")).upper()
    if action not in {"INICIAR_VACIO", "LLEGADA_TERMINAL", "INCIDENCIA", "FINALIZAR_SIN_CARGA", "NUEVO_RECORRIDO"}:
        raise HTTPException(400, "Acción de prebitácora inválida.")
    pretrip = _parse_json_value(acc.get("pretrip_json"), {})
    current = _first_text(pretrip.get("estado"), "SIN_INICIAR").upper()
    if action == "NUEVO_RECORRIDO":
        if current != "FINALIZADO_SIN_CARGA":
            raise HTTPException(409, "Sólo puedes iniciar otro recorrido después de finalizar el actual.")
        history = pretrip.get("historial") if isinstance(pretrip.get("historial"), list) else []
        history.append({
            "estado": current,
            "etapa": "TRASLADO_VACIO",
            "eventos": pretrip.get("eventos") if isinstance(pretrip.get("eventos"), list) else [],
            "archivado_at": _now_iso(),
        })
        pretrip = {"estado": "SIN_INICIAR", "etapa": "TRASLADO_VACIO", "eventos": [], "historial": history[-25:]}
        try:
            _save_operator_pretrip(sb, acc, pretrip)
        except Exception as exc:
            if _missing_column_from_error(exc) == "pretrip_json":
                raise HTTPException(409, "La migración diferida de prebitácora aún no ha sido aplicada.") from exc
            raise
        return {"ok": True, "pretrip": pretrip}
    if action == "INICIAR_VACIO":
        if current != "SIN_INICIAR":
            raise HTTPException(409, "El recorrido vacío ya fue iniciado.")
        new_state = "EN_RUTA_VACIO"
    elif action == "LLEGADA_TERMINAL":
        if current != "EN_RUTA_VACIO":
            raise HTTPException(409, "Primero inicia el recorrido vacío.")
        new_state = "EN_TERMINAL"
    elif action == "FINALIZAR_SIN_CARGA":
        if current not in {"EN_RUTA_VACIO", "EN_TERMINAL"}:
            raise HTTPException(409, "El recorrido vacío no está activo.")
        if not _first_text(payload.get("nota")):
            raise HTTPException(400, "Indica el motivo por el que se finaliza sin carga.")
        new_state = "FINALIZADO_SIN_CARGA"
    else:
        if current not in {"EN_RUTA_VACIO", "EN_TERMINAL"}:
            raise HTTPException(409, "Primero inicia el recorrido vacío.")
        new_state = current
    location_payload = payload.get("ubicacion") if isinstance(payload.get("ubicacion"), dict) else {}
    location: dict[str, Any] = {}
    try:
        if location_payload:
            location = {
                "lat": float(location_payload.get("lat")),
                "lng": float(location_payload.get("lng")),
                "accuracy_m": _num(location_payload.get("accuracy_m")),
            }
    except (TypeError, ValueError):
        location = {}
    event = {
        "accion": action,
        "estado": new_state,
        "etapa": "TRASLADO_VACIO",
        "nota": _first_text(payload.get("nota")),
        "created_at": _now_iso(),
        "operador_id": acc.get("chofer_id"),
    }
    if location:
        event["ubicacion"] = location
    events = pretrip.get("eventos") if isinstance(pretrip.get("eventos"), list) else []
    events.append(event)
    pretrip = {**pretrip, "estado": new_state, "etapa": "TRASLADO_VACIO", "eventos": events}
    try:
        _save_operator_pretrip(sb, acc, pretrip)
    except Exception as exc:
        if _missing_column_from_error(exc) == "pretrip_json":
            raise HTTPException(409, "La migración diferida de prebitácora aún no ha sido aplicada.") from exc
        raise
    return {"ok": True, "pretrip": pretrip}


@router.get("/tr-v2/operator/mi-viaje")
async def transporte_v2_operator_mi_viaje(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    try:
        viaje = _operator_assigned_trip(sb, acc)
    except HTTPException:
        return {"ok": True, "viaje": None, "has_trip": False}
    meta = _meta(viaje)
    vehicle = _operator_trip_catalog_row(sb, TBL_VEHICULOS, viaje.get("vehiculo_id"), acc)
    meta.setdefault("operador_nombre", (acc.get("chofer") or {}).get("nombre") or "")
    meta.setdefault("vehiculo_alias", _first_text(vehicle.get("numero_economico"), vehicle.get("alias"), vehicle.get("placas")))
    meta.setdefault("placas", vehicle.get("placas") or "")
    factura = _factura_carga_from_trip(viaje)
    if factura:
        meta.setdefault("factura_carga", factura)
        meta.setdefault("factura_carga_nombre", factura.get("nombre") or "")
    viaje["defaults_json"] = meta
    carta_porte = _operator_carta_porte_payload(sb, acc, viaje) if _first_text(viaje.get("uuid_cfdi"), meta.get("uuid_carta_porte"), meta.get("cfdi_uuid")) else {}
    return {"ok": True, "viaje": _normalize_viaje_row(viaje), "metadata": meta, "carta_porte": carta_porte, "has_trip": True}


@router.post("/tr-v2/operator/preparar-viaje")
async def transporte_v2_operator_preparar_viaje(
    file: UploadFile = File(...),
    authorization: str = Header(default=""),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    if _first_text(_parse_json_value(acc.get("pretrip_json"), {}).get("estado")).upper() == "FINALIZADO_SIN_CARGA":
        raise HTTPException(409, "Este recorrido fue finalizado sin carga. Inicia otro recorrido antes de subir una factura.")
    filename = file.filename or "factura"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in {"pdf", "xml"}:
        raise HTTPException(400, "Solo se aceptan archivos PDF o XML.")
    content = await file.read()
    if not content:
        raise HTTPException(400, "El archivo está vacío.")
    if len(content) > 2_500_000:
        raise HTTPException(400, "La factura excede el tamaño permitido de 2.5 MB.")
    try:
        analysis = _detect_document_metadata(content, filename, file.content_type or "")
    except Exception as exc:
        logger.exception("No se pudo analizar factura del operador")
        raise HTTPException(400, f"No se pudo analizar la factura: {exc}")
    detected = analysis.get("detected") if isinstance(analysis.get("detected"), dict) else {}
    date_validation = _document_date_validation(detected)
    prepared = _operator_prepare_trip(sb, acc, detected)
    return {
        "ok": True,
        "source": analysis.get("source"),
        "warnings": analysis.get("warnings") or [],
        "validacion_fecha_factura": date_validation,
        "detected": detected,
        "ready": prepared["ready"],
        "errors": prepared["errors"],
        "cliente": {"id": prepared["client"].get("id"), "nombre": prepared["client"].get("nombre"), "rfc": prepared["client"].get("rfc")},
        "producto": {"id": prepared["product"].get("id"), "nombre": prepared["product"].get("nombre")},
        "vehiculo": {
            "id": prepared["vehicle"].get("id"),
            "nombre": _first_text(prepared["vehicle"].get("numero_economico"), prepared["vehicle"].get("alias"), prepared["vehicle"].get("placas")),
            "placas": prepared["vehicle"].get("placas") or "",
        },
        "ruta_id_sugerida": prepared.get("suggested_route_id"),
        "rutas": [{
            "id": row.get("id"), "nombre": row.get("nombre"),
            "origen": row.get("nombre_origen"), "destino": row.get("nombre_destino"),
            "distancia_km": row.get("distancia_km"), "duracion_estimada_min": row.get("duracion_estimada_min"),
        } for row in prepared["routes"]],
    }


@router.post("/tr-v2/operator/crear-viaje")
async def transporte_v2_operator_crear_viaje(
    file: UploadFile = File(...),
    ruta_id: int = Form(...),
    authorization: str = Header(default=""),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    content = await file.read()
    if not content:
        raise HTTPException(400, "El archivo está vacío.")
    if len(content) > 2_500_000:
        raise HTTPException(400, "La factura excede el tamaño permitido de 2.5 MB.")
    try:
        analysis = _detect_document_metadata(content, file.filename or "factura", file.content_type or "")
    except Exception as exc:
        logger.exception("No se pudo validar factura al crear viaje operador")
        raise HTTPException(400, f"No se pudo validar la factura: {exc}")
    detected = analysis.get("detected") if isinstance(analysis.get("detected"), dict) else {}
    _enforce_document_date_validation(_document_date_validation(detected))
    try:
        trip = _operator_create_trip(
            sb,
            acc,
            detected,
            ruta_id,
            invoice_filename=file.filename or "factura",
            invoice_content_type=file.content_type or "",
            invoice_content=content,
            invoice_sha256=hashlib.sha256(content).hexdigest(),
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("No se pudo crear viaje operador antes de timbrar")
        raise HTTPException(500, {
            "ok": False,
            "message": f"No se pudo crear el viaje antes de timbrar Carta Porte: {exc}",
        }) from exc
    _clear_operator_pretrip(sb, acc)
    return {"ok": True, "viaje": _normalize_viaje_row(trip), "metadata": _meta(trip), "has_trip": True}


@router.post("/tr-v2/operator/crear-y-timbrar")
async def transporte_v2_operator_crear_y_timbrar(
    file: UploadFile = File(...),
    ruta_id: int = Form(...),
    authorization: str = Header(default=""),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    content = await file.read()
    if not content:
        raise HTTPException(400, "El archivo está vacío.")
    if len(content) > 2_500_000:
        raise HTTPException(400, "La factura excede el tamaño permitido de 2.5 MB.")
    try:
        analysis = _detect_document_metadata(content, file.filename or "factura", file.content_type or "")
    except Exception as exc:
        logger.exception("No se pudo validar factura al crear y timbrar viaje operador")
        raise HTTPException(400, f"No se pudo validar la factura: {exc}")
    detected = analysis.get("detected") if isinstance(analysis.get("detected"), dict) else {}
    _enforce_document_date_validation(_document_date_validation(detected))
    trip = _operator_create_trip(
        sb,
        acc,
        detected,
        ruta_id,
        invoice_filename=file.filename or "factura",
        invoice_content_type=file.content_type or "",
        invoice_content=content,
        invoice_sha256=hashlib.sha256(content).hexdigest(),
    )
    trip_id = int(trip.get("id") or 0)
    existing_uuid = _first_text(trip.get("uuid_cfdi"), _meta(trip).get("uuid_carta_porte"), _meta(trip).get("cfdi_uuid"))
    if existing_uuid:
        _clear_operator_pretrip(sb, acc)
        refreshed = _operator_trip_by_id(sb, acc, trip_id)
        carta_porte = _operator_carta_porte_payload(sb, acc, refreshed)
        return {
            "ok": True,
            "has_trip": True,
            "idempotent": True,
            "viaje": _normalize_viaje_row(refreshed),
            "metadata": _meta(refreshed),
            "carta_porte": carta_porte,
            "uuid_sat": carta_porte.get("uuid_sat"),
            "id_ccp": carta_porte.get("id_ccp"),
            "pdf_url": carta_porte.get("pdf_url"),
            "pdf_download_url": carta_porte.get("pdf_download_url"),
        }
    try:
        context = _stamp_build_context(
            uid=acc.get("user_id"),
            pid=_profile_id(acc.get("perfil_id")),
            viaje_id=trip_id,
            actor="operador",
            operador_id=int(acc.get("chofer_id") or 0),
        )
        stamped = _stamp_carta_porte_context(context)
        refreshed = _operator_trip_by_id(sb, acc, trip_id)
        _clear_operator_pretrip(sb, acc)
        meta = _meta(refreshed)
        carta_porte = _operator_carta_porte_payload(sb, acc, refreshed, stamped)
        return {
            "ok": True,
            "has_trip": True,
            "viaje": _normalize_viaje_row(refreshed),
            "metadata": meta,
            "carta_porte": {**stamped, **carta_porte},
            "uuid_sat": carta_porte.get("uuid_sat"),
            "id_ccp": carta_porte.get("id_ccp"),
            "pdf_url": carta_porte.get("pdf_url"),
            "pdf_download_url": carta_porte.get("pdf_download_url"),
        }
    except HTTPException as exc:
        detail = exc.detail
        uuid = ""
        if isinstance(detail, dict):
            uuid = _first_text(detail.get("uuid_sat"), detail.get("uuid_cfdi"))
        deleted = False
        if not uuid:
            try:
                deleted = _delete_unstamped_operator_trip(sb, acc, trip)
            except Exception as cleanup_exc:
                logger.warning("No se pudo limpiar viaje operador sin timbrar %s: %s", trip_id, cleanup_exc)
        raise HTTPException(exc.status_code, {
            "ok": False,
            "message": detail.get("message") if isinstance(detail, dict) else str(detail),
            "detail": detail,
            "viaje_eliminado": deleted,
        }) from exc
    except Exception as exc:
        deleted = False
        try:
            deleted = _delete_unstamped_operator_trip(sb, acc, trip)
        except Exception as cleanup_exc:
            logger.warning("No se pudo limpiar viaje operador sin timbrar %s: %s", trip_id, cleanup_exc)
        logger.exception("No se pudo crear y timbrar viaje operador")
        raise HTTPException(500, {
            "ok": False,
            "message": f"No se pudo crear y timbrar Carta Porte: {exc}",
            "viaje_eliminado": deleted,
        }) from exc


@router.post("/tr-v2/operator/factura")
async def transporte_v2_operator_factura(
    file: UploadFile = File(...),
    authorization: str = Header(default=""),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    trip_meta = _meta(trip)
    bitacora = trip_meta.get("bitacora_operador") if isinstance(trip_meta.get("bitacora_operador"), dict) else {}
    bitacora_estado = _first_text(bitacora.get("estado")).upper()
    if _first_text(trip.get("uuid_cfdi"), trip_meta.get("uuid_carta_porte")):
        raise HTTPException(409, "La factura no se puede reemplazar después de timbrar Carta Porte.")
    if bitacora_estado in {"EN_CURSO", "DESCANSO", "FINALIZADO"}:
        raise HTTPException(409, "La factura no se puede reemplazar después de iniciar el viaje.")
    filename = file.filename or "factura"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in {"pdf", "xml"}:
        raise HTTPException(400, "Solo se aceptan archivos PDF o XML.")
    content = await file.read()
    if len(content) > 2_500_000:
        raise HTTPException(400, "La factura excede el tamaño permitido de 2.5 MB.")
    factura = _factura_carga_metadata(
        sb=sb,
        uid=acc.get("user_id"),
        pid=acc.get("perfil_id"),
        viaje_id=int(trip.get("id")),
        filename=filename,
        content_type=file.content_type or ("application/xml" if extension == "xml" else "application/pdf"),
        content=content,
        uploaded_by=acc.get("chofer_id"),
    )
    updated = _sync_factura_carga_to_trip(sb, trip, factura)
    _insert_factura_carga_document(sb, updated, factura, _meta(updated).get("documento_detectado") if isinstance(_meta(updated).get("documento_detectado"), dict) else {})
    return {"ok": True, "factura": factura, "viaje": _normalize_viaje_row(updated)}


@router.post("/tr-v2/operator/factura/eliminar")
async def transporte_v2_operator_factura_eliminar(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    metadata = _meta(trip)
    bitacora = metadata.get("bitacora_operador") if isinstance(metadata.get("bitacora_operador"), dict) else {}
    if _first_text(trip.get("uuid_cfdi"), metadata.get("uuid_carta_porte")):
        raise HTTPException(409, "La factura no se puede eliminar después de timbrar Carta Porte.")
    if _first_text(bitacora.get("estado")).upper() in {"EN_CURSO", "DESCANSO", "FINALIZADO"}:
        raise HTTPException(409, "La factura no se puede eliminar después de iniciar el viaje.")
    if _first_text(trip.get("status")).lower() not in {"borrador", "pendiente"}:
        raise HTTPException(409, "La factura no se puede eliminar después de crear/asignar el viaje.")
    metadata.pop("factura_operador", None)
    metadata.pop("factura_carga", None)
    metadata.pop("factura_carga_nombre", None)
    updated = _update_operator_trip_metadata(sb, trip, metadata)
    return {"ok": True, "viaje": _normalize_viaje_row(updated)}


@router.post("/tr-v2/operator/viaje/eliminar")
async def transporte_v2_operator_viaje_eliminar(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    _ensure_operator_trip_deletable(trip)
    deleted = _delete_unstamped_operator_trip(sb, acc, trip)
    if not deleted:
        raise HTTPException(409, "No se pudo borrar la carga. Si ya fue timbrada, debe revisarla administración.")
    return {"ok": True, "has_trip": False, "message": "Carga borrada."}


def _factura_carga_from_trip(trip: dict[str, Any]) -> dict[str, Any]:
    meta = _meta(trip)
    factura = meta.get("factura_operador") if isinstance(meta.get("factura_operador"), dict) else {}
    if not factura:
        factura = meta.get("factura_carga") if isinstance(meta.get("factura_carga"), dict) else {}
    if not factura and _first_text(trip.get("factura_carga_pdf_url")):
        factura = {
            "nombre": meta.get("factura_carga_nombre") or "factura-carga.pdf",
            "url": trip.get("factura_carga_pdf_url"),
            "content_type": "application/pdf",
        }
    return factura or {}


def _factura_carga_response(sb: Any, trip: dict[str, Any], *, download: bool) -> Response:
    factura = _factura_carga_from_trip(trip)
    if not factura:
        raise HTTPException(404, "Este viaje no tiene factura de carga asociada.")
    filename = _safe_storage_filename(_first_text(factura.get("nombre"), "factura-carga.pdf"))
    mime = _first_text(factura.get("content_type"), "application/pdf")
    content: bytes | None = None
    if factura.get("storage_bucket") and factura.get("storage_path"):
        try:
            content = sb.storage.from_(factura.get("storage_bucket")).download(factura.get("storage_path"))
        except Exception as exc:
            raise HTTPException(404, f"No se pudo descargar la factura de carga desde Storage: {exc}") from exc
    elif _first_text(factura.get("data_url")).startswith("data:"):
        try:
            header, encoded = str(factura.get("data_url")).split(",", 1)
            content = base64.b64decode(encoded)
            mime = _first_text(header.split(";", 1)[0].replace("data:", ""), mime)
        except Exception as exc:
            raise HTTPException(404, f"No se pudo leer la factura de carga guardada: {exc}") from exc
    if content is None:
        raise HTTPException(404, "La factura de carga no tiene archivo descargable asociado.")
    disposition = "attachment" if download else "inline"
    return Response(
        content=content,
        media_type=mime,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.get("/tr-v2/operator/factura/pdf")
async def transporte_v2_operator_factura_pdf(
    authorization: str = Header(default=""),
    download: bool = Query(default=False),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    return _factura_carga_response(sb, trip, download=download)


@router.post("/tr-v2/operator/bitacora")
async def transporte_v2_operator_bitacora(payload: dict[str, Any], authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    action = _first_text(payload.get("action")).upper()
    allowed = {"INICIAR", "DESCANSO", "REANUDAR", "INCIDENCIA", "FINALIZAR"}
    if action not in allowed:
        raise HTTPException(400, "Acción de bitácora inválida.")
    metadata = _meta(trip)
    bitacora = metadata.get("bitacora_operador") if isinstance(metadata.get("bitacora_operador"), dict) else {}
    current = _first_text(bitacora.get("estado"), "SIN_INICIAR")
    transitions = {
        "INICIAR": ("SIN_INICIAR", "EN_CURSO"),
        "DESCANSO": ("EN_CURSO", "DESCANSO"),
        "REANUDAR": ("DESCANSO", "EN_CURSO"),
    }
    if action == "FINALIZAR":
        if current not in {"EN_CURSO", "DESCANSO"}:
            raise HTTPException(409, f"No se puede ejecutar {action} desde estado {current}.")
        bitacora["estado"] = "FINALIZADO"
    elif action in transitions:
        required, new_state = transitions[action]
        if current != required:
            raise HTTPException(409, f"No se puede ejecutar {action} desde estado {current}.")
        bitacora["estado"] = new_state
    elif action == "INCIDENCIA":
        bitacora["estado"] = current
    location_payload = payload.get("ubicacion") if isinstance(payload.get("ubicacion"), dict) else {}
    location = {}
    if location_payload:
        lat = location_payload.get("lat")
        lng = location_payload.get("lng")
        try:
            location = {
                "lat": float(lat),
                "lng": float(lng),
                "accuracy_m": _num(location_payload.get("accuracy_m")),
            }
        except Exception:
            location = {}
    events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
    event = {
        "accion": action,
        "estado": bitacora.get("estado", current),
        "nota": _first_text(payload.get("nota")),
        "created_at": _now_iso(),
        "operador_id": acc.get("chofer_id"),
    }
    if location:
        event["ubicacion"] = location
    events.append(event)
    bitacora["eventos"] = events
    metadata["bitacora_operador"] = bitacora
    update_payload = {"defaults_json": metadata, "updated_at": _now_iso()}
    if bitacora.get("estado") == "FINALIZADO":
        metadata["finalizado_operador_at"] = events[-1]["created_at"]
        update_payload.update({
            "operacion_status": "cerrado",
            "closed_at": events[-1]["created_at"],
        })
    try:
        query = sb.table(TBL_VIAJES).update(update_payload).eq("id", trip.get("id")).eq("user_id", trip.get("user_id"))
        if trip.get("perfil_id"):
            query = query.eq("perfil_id", trip.get("perfil_id"))
        updated_rows = query.execute().data or []
        updated = updated_rows[0] if updated_rows else {**trip, **update_payload}
    except Exception as exc:
        logger.info("No se pudo actualizar estado operativo de bitácora viaje=%s: %s", trip.get("id"), exc)
        updated = _update_operator_trip_metadata(sb, trip, metadata)
    return {"ok": True, "bitacora": bitacora, "viaje": _normalize_viaje_row(updated)}


@router.get("/tr-v2/operator/bitacora.pdf")
async def transporte_v2_operator_bitacora_pdf(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    is_pretrip = False
    try:
        trip = _operator_assigned_trip(sb, acc)
        meta = _meta(trip)
        bitacora = meta.get("bitacora_operador") if isinstance(meta.get("bitacora_operador"), dict) else {}
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        bitacora = _parse_json_value(acc.get("pretrip_json"), {})
        events = bitacora.get("eventos") if isinstance(bitacora.get("eventos"), list) else []
        if not events:
            raise HTTPException(404, "Todavía no hay eventos para generar la bitácora.")
        is_pretrip = True
        trip = {
            "id": None,
            "origen": "Salida sin carga",
            "destino": "Terminal de carga",
            "defaults_json": {"operador_nombre": (acc.get("chofer") or {}).get("nombre") or ""},
        }
    content = _operator_bitacora_pdf_bytes(trip, acc, bitacora)
    filename = "bitacora-recorrido-vacio.pdf" if is_pretrip else f"bitacora-viaje-{trip.get('id')}.pdf"
    return Response(
        content,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/tr-v2/operator/carta-porte/xml")
async def transporte_v2_operator_carta_porte_xml(
    authorization: str = Header(default=""),
    download: bool = Query(default=False),
):
    raise HTTPException(403, "El operador solo puede consultar el PDF de Carta Porte.")


@router.get("/tr-v2/operator/carta-porte/pdf")
async def transporte_v2_operator_carta_porte_pdf(
    authorization: str = Header(default=""),
    download: bool = Query(default=False),
):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    cfdi = _operator_cfdi_row(sb, acc, trip)
    xml_content = cfdi.get("xml_content")
    if not xml_content:
        raise HTTPException(404, "La Carta Porte no tiene XML guardado para generar el PDF.")
    settings = _load_settings_admin(acc.get("user_id"), _profile_id(acc.get("perfil_id")))
    fiscal = settings.get("perfil_fiscal") or {}
    logo = _first_text(settings.get("PdfLogoDataUrl"), fiscal.get("logo_data_url"), fiscal.get("logo_url"))
    pdf_theme = {
        "header_color": fiscal.get("pdf_header_color") or fiscal.get("color_encabezado_pdf"),
        "header_text_color": fiscal.get("pdf_header_text_color") or fiscal.get("color_texto_encabezado_pdf"),
        "title_color": fiscal.get("pdf_title_color") or fiscal.get("color_titulos_pdf"),
        "declaration_contact_phones": fiscal.get("pdf_declaration_contact_phones") or fiscal.get("declaration_contact_phones") or fiscal.get("telefono_contacto_carta_porte"),
    }
    operational_context = _carta_porte_pdf_operational_context(
        sb,
        str(acc.get("user_id") or ""),
        _profile_id(acc.get("perfil_id")),
        trip,
    )
    try:
        info = extraer_info_pdf(xml_content)
        pdf_bytes = generar_pdf_carta_porte_desde_xml(
            xml_content,
            logo,
            pdf_theme,
            operational_context=operational_context,
        )
    except Exception as exc:
        raise HTTPException(500, f"No se pudo generar el PDF de Carta Porte: {exc}") from exc
    disposition = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{info.filename}"'},
    )


@router.get("/tr-v2/dashboard")
async def transporte_v2_dashboard(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        query = _sb(token).table(TBL_VIAJES).select("id,status,volumen_total_litros").eq("user_id", uid)
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.limit(500).execute().data or []
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse({
                "ok": True,
                "needs_schema": True,
                "message": _missing_schema_payload(TBL_VIAJES)["message"],
                "summary": {
                    "viajes": 0,
                    "borradores": 0,
                    "programados": 0,
                    "documentos": 0,
                    "volumen_litros": 0,
                },
            })
        logger.exception("Transporte v2 dashboard error")
        raise HTTPException(500, f"No se pudo cargar dashboard Transporte v2: {exc}")

    estatus = [(row.get("status") or "borrador").lower() for row in rows]
    return {
        "ok": True,
        "needs_schema": False,
        "summary": {
            "viajes": len(rows),
            "borradores": estatus.count("borrador"),
            "programados": estatus.count("programado"),
            "documentos": 0,
            "volumen_litros": round(sum(float(row.get("volumen_total_litros") or 0) for row in rows), 3),
        },
    }


@router.get("/tr-v2/viajes")
async def transporte_v2_listar_viajes(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    periodo: Optional[str] = Query(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    x_perfil_id: str = Header(default=""),
    completo: bool = False,
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        sb = _sb(token)
        def page_query():
            query = sb.table(TBL_VIAJES).select("*").eq("user_id", uid).order("created_at", desc=True).order("id", desc=True)
            if pid:
                query = query.eq("perfil_id", pid)
            if periodo:
                year, month = map(int, periodo.split("-"))
                local_tz = ZoneInfo("America/Mexico_City")
                start = datetime(year, month, 1, tzinfo=local_tz)
                end = datetime(year + (month == 12), 1 if month == 12 else month + 1, 1, tzinfo=local_tz)
                query = query.gte("fecha_hora_salida", start.isoformat()).lt("fecha_hora_salida", end.isoformat())
            return query

        rows = []
        if periodo or completo:
            page_size = 500
            while True:
                page = page_query().range(len(rows), len(rows) + page_size - 1).execute().data or []
                rows.extend(page)
                if len(page) < page_size:
                    break
                if len(rows) >= 20_000:
                    raise HTTPException(422, "Demasiados viajes para una sola consulta. Selecciona un mes.")
        else:
            rows = page_query().limit(100).execute().data or []
        items = [
            _normalize_viaje_row(row)
            for row in rows
            if _first_text(row.get("status"), row.get("estatus"), _meta(row).get("status")).lower() != "eliminado"
            and not _meta(row).get("eliminado_transporte_v2")
        ]
        items = _apply_cfdi_cancelacion_to_viajes(token, uid, pid, items)
        return {"ok": True, "items": items, "needs_schema": False}
    except HTTPException:
        raise
    except Exception as exc:
        if _is_missing_table_error(exc):
            return _missing_schema_payload(TBL_VIAJES)
        logger.exception("Transporte v2 listar viajes error")
        raise HTTPException(500, f"No se pudieron cargar viajes Transporte v2: {exc}")


@router.post("/tr-v2/viajes")
async def transporte_v2_crear_viaje(
    payload: TransporteV2ViajeCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    metadata = payload.metadata if isinstance(payload.metadata, dict) else {}
    date_validation = metadata.get("validacion_fecha_factura") if isinstance(metadata.get("validacion_fecha_factura"), dict) else {}
    _enforce_document_date_validation(date_validation)
    periodo_factura = _first_text(
        metadata.get("fecha_factura"),
        metadata.get("factura_fecha"),
        metadata.get("fecha"),
        (metadata.get("detected") or {}).get("fecha") if isinstance(metadata.get("detected"), dict) else "",
        payload.fecha_salida,
    )[:7]
    permiso_factura = _first_text(
        metadata.get("num_permiso_cne"),
        metadata.get("permiso_transportista"),
        metadata.get("permiso_cre_transportista"),
        metadata.get("permiso"),
        (metadata.get("detected") or {}).get("permiso") if isinstance(metadata.get("detected"), dict) else "",
    )
    if pid and periodo_factura and permiso_factura:
        try:
            cierre_rows = (
                _sb(token).table(TBL_COVOL_CIERRES)
                .select("id")
                .eq("user_id", uid)
                .eq("perfil_id", pid)
                .eq("periodo", periodo_factura)
                .eq("num_permiso_cne", permiso_factura)
                .eq("status", "cerrado")
                .limit(1)
                .execute()
                .data
                or []
            )
            if cierre_rows:
                raise HTTPException(409, f"El mes {periodo_factura} ya está cerrado para el permiso {permiso_factura}. No se pueden agregar más facturas.")
        except HTTPException:
            raise
        except Exception:
            pass
    row = _resolve_legacy_trip_row(uid, token, pid, payload)
    try:
        inserted = _insert_table_row_tolerant(_sb(token), TBL_VIAJES, row)
        item = _normalize_viaje_row(inserted[0] if inserted else row)
        _audit(uid, token, pid, TBL_VIAJES, item.get("id"), "crear_borrador", {"source": "transporte_v2"})
        return {"ok": True, "item": item}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_VIAJES), status_code=409)
        logger.exception("Transporte v2 crear viaje error")
        raise HTTPException(500, f"No se pudo guardar el viaje Transporte v2: {exc}")


@router.get("/tr-v2/viajes/{viaje_id}")
async def transporte_v2_detalle_viaje(
    viaje_id: int,
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        query = _sb(token).table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid).limit(1)
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.execute().data or []
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_VIAJES), status_code=409)
        logger.exception("Transporte v2 detalle viaje error")
        raise HTTPException(500, f"No se pudo cargar el viaje Transporte v2: {exc}")
    if not rows:
        raise HTTPException(404, "Viaje Transporte v2 no encontrado.")
    return {"ok": True, "item": _normalize_viaje_row(rows[0])}


@router.get("/tr-v2/viajes/{viaje_id}/factura-carga")
async def transporte_v2_factura_carga_pdf(
    viaje_id: int,
    download: bool = Query(default=False),
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _sb(token)
    query = sb.table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid).limit(1)
    if pid:
        query = query.eq("perfil_id", pid)
    rows = query.execute().data or []
    if not rows:
        raise HTTPException(404, "Viaje Transporte v2 no encontrado.")
    return _factura_carga_response(sb, rows[0], download=download)


@router.patch("/tr-v2/viajes/{viaje_id}")
async def transporte_v2_actualizar_viaje(
    viaje_id: int,
    payload: TransporteV2ViajePatch,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    clean = {key: value for key, value in (payload.data or {}).items() if key in VIAJE_ALLOWED_FIELDS}
    row = _legacy_trip_patch_row(clean)
    if not row:
        raise HTTPException(400, "No hay campos válidos para actualizar el viaje.")
    row["updated_at"] = _now_iso()
    try:
        query = _sb(token).table(TBL_VIAJES).update(row).eq("id", viaje_id).eq("user_id", uid)
        if pid:
            query = query.eq("perfil_id", pid)
        updated = query.execute().data or []
        if not updated:
            raise HTTPException(404, "Viaje Transporte v2 no encontrado.")
        _audit(uid, token, pid, TBL_VIAJES, viaje_id, "actualizar", {"fields": sorted(row.keys())})
        return {"ok": True, "item": updated[0]}
    except HTTPException:
        raise
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_VIAJES), status_code=409)
        logger.exception("Transporte v2 actualizar viaje error")
        raise HTTPException(500, f"No se pudo actualizar el viaje Transporte v2: {exc}")


@router.post("/tr-v2/viajes/{viaje_id}/eliminar")
async def transporte_v2_eliminar_viaje(
    viaje_id: int,
    payload: TransporteV2ViajePatch,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        query = _sb(token).table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid).limit(1)
        if pid:
            query = query.eq("perfil_id", pid)
        rows = query.execute().data or []
        if not rows:
            raise HTTPException(404, "Movimiento Transporte v2 no encontrado.")
        row = rows[0]
        row_pid = row.get("perfil_id")
        metadata = _meta(row)
        status = _first_text(row.get("status"), row.get("estatus"), metadata.get("status")).lower()
        uuid = _first_text(row.get("uuid_cfdi"), metadata.get("uuid_carta_porte"), metadata.get("cfdi_uuid"))
        if uuid or "timbr" in status:
            raise HTTPException(409, "No se puede eliminar una Carta Porte timbrada desde esta acción. Cancela o revisa el CFDI fiscal.")
        sb = _sb(token)
        cfdi_query = (
            sb.table(TBL_CFDI)
            .select("id,uuid_sat,status")
            .eq("user_id", uid)
            .eq("viaje_id", viaje_id)
            .limit(25)
        )
        if row_pid:
            cfdi_query = cfdi_query.eq("perfil_id", row_pid)
        cfdi_rows = cfdi_query.execute().data or []
        if any(_first_text(item.get("uuid_sat")) and _first_text(item.get("status")).lower() != "cancelada" for item in cfdi_rows):
            raise HTTPException(409, "No se puede eliminar un movimiento con CFDI/UUID guardado. Cancela o revisa el documento fiscal.")
        try:
            docs_deleted = _try_delete_transport_rows(sb, TBL_DOCUMENTOS, uid, row_pid, viaje_id)
            cfdi_deleted = _try_delete_transport_rows(sb, TBL_CFDI, uid, row_pid, viaje_id, only_unstamped_cfdi=True)
            delete_query = sb.table(TBL_VIAJES).delete().eq("id", viaje_id).eq("user_id", uid)
            if row_pid:
                delete_query = delete_query.eq("perfil_id", row_pid)
            deleted = delete_query.execute().data or []
        except Exception:
            admin = get_supabase_admin()
            docs_deleted = _try_delete_transport_rows(admin, TBL_DOCUMENTOS, uid, row_pid, viaje_id)
            cfdi_deleted = _try_delete_transport_rows(admin, TBL_CFDI, uid, row_pid, viaje_id, only_unstamped_cfdi=True)
            delete_query = admin.table(TBL_VIAJES).delete().eq("id", viaje_id).eq("user_id", uid)
            if row_pid:
                delete_query = delete_query.eq("perfil_id", row_pid)
            deleted = delete_query.execute().data or []
        if not deleted:
            raise HTTPException(404, "Movimiento Transporte v2 no encontrado para eliminación física.")
        _audit(uid, token, pid, TBL_VIAJES, viaje_id, "eliminar_borrador", {
            "hard_delete": True,
            "documentos_eliminados": docs_deleted,
            "cfdi_borrador_eliminados": cfdi_deleted,
        })
        return {"ok": True, "deleted": True, "item": _normalize_viaje_row(row)}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Transporte v2 eliminar viaje error")
        raise HTTPException(500, f"No se pudo eliminar el movimiento Transporte v2: {exc}")


@router.get("/tr-v2/carta-porte/health")
async def transporte_v2_carta_porte_health():
    return {
        "ok": True,
        "module": "transporte_v2_carta_porte",
        "phase": "timbrado_sw_sapiens",
        "preview_enabled": True,
        "pac_enabled": True,
        "timbrado_enabled": True,
        "xml_timbrado_enabled": True,
    }


def _load_preview_context(
    uid: str,
    token: str,
    payload: TransporteV2CartaPortePreviewRequest,
    x_perfil_id: str = "",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], Optional[int]]:
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    viaje = dict(payload.viaje or {})
    if payload.viaje_id:
        try:
            query = _sb(token).table(TBL_VIAJES).select("*").eq("id", payload.viaje_id).eq("user_id", uid).limit(1)
            if pid:
                query = query.eq("perfil_id", pid)
            rows = query.execute().data or []
        except Exception as exc:
            if _is_missing_table_error(exc):
                raise HTTPException(409, _missing_schema_payload(TBL_VIAJES)["message"])
            raise
        if not rows:
            raise HTTPException(404, "Viaje Transporte v2 no encontrado para preview Carta Porte.")
        viaje = _normalize_viaje_row(rows[0])
    if not viaje:
        raise HTTPException(400, "Envía viaje_id o payload de viaje para generar preview Carta Porte.")
    viaje = _normalize_viaje_row(viaje)

    pid = _profile_id(viaje.get("perfil_id") or pid, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    cliente = _catalog_row(token, uid, TBL_CLIENTES, viaje.get("cliente_id"), pid)
    operador = _catalog_row(token, uid, TBL_OPERADORES, viaje.get("operador_id"), pid)
    vehiculo = _stamp_expand_vehicle_trailers(
        _sb(token),
        uid,
        pid,
        _catalog_row(token, uid, TBL_VEHICULOS, viaje.get("vehiculo_id"), pid),
    )
    producto = _catalog_row(token, uid, TBL_PRODUCTOS, viaje.get("producto_id"), pid)
    ruta = _catalog_row(token, uid, TBL_RUTAS, viaje.get("ruta_id"), pid)
    if ruta:
        ruta = _stamp_expand_route_locations(_sb(token), uid, pid, ruta)
    return viaje, cliente, operador, vehiculo, producto, ruta, pid


@router.post("/tr-v2/carta-porte/preview")
async def transporte_v2_carta_porte_preview(
    payload: TransporteV2CartaPortePreviewRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    try:
        viaje, cliente, operador, vehiculo, producto, ruta, _pid = _load_preview_context(uid, token, payload, x_perfil_id)
        settings = _load_settings(token, uid, _pid)
        product_text = _first_text(producto.get("tipo_producto"), producto.get("descripcion"), _meta(viaje).get("producto"))
        viaje_meta = _meta(viaje)
        permiso_transportista = _resolve_trip_transport_permit(
            _sb(token),
            uid,
            _pid,
            product_text,
            requested_id=viaje.get("permiso_operacion_id") or viaje_meta.get("permiso_operacion_id"),
            requested_number=viaje.get("num_permiso_cne") or viaje_meta.get("num_permiso_cne"),
        )
        permiso_vehiculo = _vehicle_carta_porte_permit(vehiculo)
        pac_ready, pac_message, _pac_cfg = _sw_ready_state()
        result = _build_carta_porte_preview(
            viaje,
            cliente,
            operador,
            vehiculo,
            producto,
            ruta,
            payload.tipo_cfdi,
            settings=settings,
            permiso_transportista=permiso_transportista,
            pac_ready=pac_ready,
            pac_message=pac_message,
        )
        result["permiso_vehiculo"] = permiso_vehiculo
        if not permiso_vehiculo["ok"]:
            result["validaciones"].append({"nivel": "error", "campo": "vehiculo.permiso_sct", "mensaje": permiso_vehiculo["error"]})
            result["ready_to_stamp"] = False
            result["datos_completos_para_fase_3"] = False
            result["timbrado_habilitado"] = False
        return result
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.exception("Transporte v2 preview Carta Porte error")
        raise HTTPException(500, f"No se pudo generar preview Carta Porte Transporte v2: {exc}")


@router.post("/tr-v2/carta-porte/validar")
async def transporte_v2_carta_porte_validar(
    payload: TransporteV2CartaPortePreviewRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    result = await transporte_v2_carta_porte_preview(payload, authorization, x_perfil_id)
    return {
        "ok": result["ok"],
        "ready_to_stamp": result["ready_to_stamp"],
        "datos_completos_para_fase_3": result["datos_completos_para_fase_3"],
        "tipo_cfdi_sugerido": result["tipo_cfdi_sugerido"],
        "validaciones": result["validaciones"],
        "resumen": result["resumen"],
    }


@router.post("/tr-v2/carta-porte/timbrar")
async def transporte_v2_carta_porte_timbrar(
    payload: TransporteV2CartaPorteTimbrarRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not payload.confirmar:
        raise HTTPException(400, "Confirma el resumen de Carta Porte antes de enviarlo a SW Sapiens.")
    context = _stamp_build_context(uid=uid, pid=pid, viaje_id=payload.viaje_id, actor="admin")
    return _stamp_carta_porte_context(context)


@router.get("/tr-v2/carta-porte/timbradas")
async def transporte_v2_carta_porte_timbradas(
    filtro: str = Query(default="hoy"),
    periodo: Optional[str] = Query(default=None),
    limit: int = Query(default=80, ge=1, le=TRV2_LIST_LIMIT_MAX),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _stamp_sb()
    mx_tz = timezone(timedelta(hours=-6))

    def _parse_fecha_timbrado(value: Any) -> datetime | None:
        text = _first_text(value)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(mx_tz)
        except Exception:
            return None

    def _matches_requested_period(row: dict[str, Any]) -> bool:
        stamped = _parse_fecha_timbrado(row.get("fecha_timbrado"))
        if filtro == "hoy":
            return bool(stamped and stamped.date() == datetime.now(mx_tz).date())
        if periodo:
            return bool(stamped and stamped.strftime("%Y-%m") == periodo)
        return True

    def _cfdi_timbradas_query(select_cols: str):
        query = (
            sb.table(TBL_CFDI)
            .select(select_cols)
            .eq("user_id", uid)
            .eq("tipo_cfdi", "T")
            .order("fecha_timbrado", desc=True)
            .limit(min(int(limit or TRV2_LIST_LIMIT_DEFAULT), TRV2_LIST_LIMIT_MAX))
        )
        if pid:
            query = query.eq("perfil_id", pid)
        return query

    rows = []
    cfdi_select_attempts = [
        TRV2_CFDI_LIST_SELECT,
        "id,viaje_id,tipo_cfdi,uuid_sat,id_ccp,pdf_url,status,fecha_timbrado,rfc_receptor",
        "id,viaje_id,tipo_cfdi,uuid_sat,id_ccp,status,fecha_timbrado",
        "id,viaje_id,uuid_sat,status,fecha_timbrado",
    ]
    last_cfdi_exc: Exception | None = None
    for select_cols in cfdi_select_attempts:
        try:
            rows = _cfdi_timbradas_query(select_cols).execute().data or []
            if select_cols != TRV2_CFDI_LIST_SELECT:
                logger.info("tr_cfdi timbradas usando select compatible: %s", select_cols)
            break
        except Exception as exc:
            last_cfdi_exc = exc
            logger.info("tr_cfdi timbradas select no disponible (%s): %s", select_cols, exc)
    else:
        logger.exception("No se pudieron cargar Cartas Porte timbradas Transporte v2")
        raise HTTPException(500, f"No se pudieron cargar Cartas Porte timbradas: {last_cfdi_exc}") from last_cfdi_exc
    rows = [row for row in rows if _matches_requested_period(row)]
    trip_ids = [int(row.get("viaje_id") or 0) for row in rows if row.get("viaje_id")]
    trips_by_id: dict[int, dict[str, Any]] = {}
    if trip_ids:
        def _viajes_timbradas_query(select_cols: str):
            query = (
                sb.table(TBL_VIAJES)
                .select(select_cols)
                .eq("user_id", uid)
                .in_("id", trip_ids)
            )
            if pid:
                query = query.eq("perfil_id", pid)
            return query
        trip_rows = []
        trip_select_attempts = [
            "id,nombre_receptor,rfc_receptor,ruta_id,proveedor_id,origen_id,destino_id,nombre_origen,nombre_destino,fecha_hora_salida,fecha_hora_llegada,volumen_total_litros,distancia_km,producto_operacion_id,productos_json,chofer_id,vehiculo_id,status,uuid_cfdi,id_ccp,defaults_json,created_at",
            "id,nombre_receptor,rfc_receptor,ruta_id,nombre_origen,nombre_destino,fecha_hora_salida,volumen_total_litros,distancia_km,producto_operacion_id,productos_json,chofer_id,vehiculo_id,defaults_json,created_at",
            "id,nombre_origen,nombre_destino,fecha_hora_salida,volumen_total_litros,productos_json,chofer_id,vehiculo_id,defaults_json",
            "id,defaults_json",
        ]
        for select_cols in trip_select_attempts:
            try:
                trip_rows = _viajes_timbradas_query(select_cols).execute().data or []
                if select_cols != trip_select_attempts[0]:
                    logger.info("tr_viajes timbradas usando select compatible: %s", select_cols)
                break
            except Exception as exc:
                logger.info("tr_viajes timbradas select no disponible (%s): %s", select_cols, exc)
        for trip in trip_rows:
            trips_by_id[int(trip.get("id") or 0)] = trip
    items: list[dict[str, Any]] = []
    for row in rows:
        viaje_id = int(row.get("viaje_id") or 0)
        trip = _normalize_viaje_row(trips_by_id.get(viaje_id, {})) if viaje_id in trips_by_id else {}
        meta = _meta(trip)
        product = _first_product(trip)
        xml_summary: dict[str, Any] = {}
        origen_xml = _first_text(xml_summary.get("origen_nombre"), xml_summary.get("origen_id"))
        destino_xml = _first_text(xml_summary.get("destino_nombre"), xml_summary.get("destino_id"))
        origen_nombre = _first_text(
            origen_xml,
            trip.get("origen_nombre"),
            trip.get("nombre_origen"),
            trip.get("origen"),
            meta.get("origen_nombre"),
            meta.get("nombre_origen"),
            meta.get("origen"),
            meta.get("origen_sugerido"),
            meta.get("proveedor_nombre"),
            meta.get("emisor_nombre"),
        )
        destino_nombre = _first_text(
            destino_xml,
            trip.get("destino_nombre"),
            trip.get("nombre_destino"),
            trip.get("destino"),
            meta.get("destino_nombre"),
            meta.get("nombre_destino"),
            meta.get("destino"),
            meta.get("destino_sugerido"),
            meta.get("cliente_nombre"),
            meta.get("receptor_nombre"),
        )
        ruta_xml = f"{origen_xml} -> {destino_xml}" if origen_xml or destino_xml else ""
        operador_nombre = _first_text(
            xml_summary.get("chofer"),
            trip.get("operador_nombre"),
            trip.get("chofer_nombre"),
            meta.get("operador_nombre"),
            meta.get("chofer_nombre"),
            meta.get("nombre_operador"),
        )
        vehiculo_alias = _first_text(
            xml_summary.get("vehiculo"),
            trip.get("vehiculo_alias"),
            trip.get("vehiculo_nombre"),
            trip.get("placas"),
            meta.get("vehiculo_alias"),
            meta.get("vehiculo_nombre"),
            meta.get("vehiculo"),
            meta.get("placas"),
        )
        producto_nombre = _first_text(
            xml_summary.get("producto"),
            trip.get("producto_descripcion"),
            trip.get("producto"),
            product.get("descripcion"),
            product.get("nombre"),
            meta.get("producto_descripcion"),
            meta.get("producto_nombre"),
            meta.get("producto"),
            meta.get("mercancia_nombre"),
        )
        volumen_litros = _num(
            xml_summary.get("litros")
            or row.get("volumen_total")
            or row.get("volumen_total_litros")
            or trip.get("volumen_litros")
            or trip.get("volumen_total_litros")
            or product.get("cantidad_litros")
            or meta.get("volumen_litros")
            or meta.get("volumen_total_litros")
            or meta.get("litros")
        )
        peso_kg = _num(
            xml_summary.get("peso_kg")
            or trip.get("peso_kg")
            or product.get("peso_kg")
            or product.get("kilos")
            or meta.get("peso_kg")
            or meta.get("kilos")
            or meta.get("peso")
        )
        items.append({
            "id": row.get("id"),
            "viaje_id": viaje_id,
            "cliente_id": trip.get("cliente_id") or meta.get("cliente_id"),
            "ruta_id": trip.get("ruta_id") or meta.get("ruta_id"),
            "producto_id": trip.get("producto_id") or trip.get("producto_operacion_id") or meta.get("producto_id"),
            "operador_id": trip.get("operador_id") or trip.get("chofer_id") or meta.get("operador_id") or meta.get("chofer_id"),
            "vehiculo_id": trip.get("vehiculo_id") or meta.get("vehiculo_id"),
            "tipo_cfdi": _first_text(xml_summary.get("tipo_cfdi"), row.get("tipo_cfdi"), "T"),
            "serie": _first_text(xml_summary.get("serie"), meta.get("serie_carta_porte"), meta.get("serie"), "T"),
            "folio": _first_text(xml_summary.get("folio"), meta.get("folio_carta_porte"), meta.get("folio")),
            "uuid_sat": _first_text(xml_summary.get("uuid_sat"), row.get("uuid_sat")),
            "id_ccp": _first_text(xml_summary.get("id_ccp"), row.get("id_ccp"), meta.get("id_ccp")),
            "status": _first_text(row.get("status"), "Vigente"),
            "cancelacion_status": _first_text(row.get("cancelacion_status")),
            "cancelacion_confirmada": _cancelacion_fiscal_confirmada(row, meta),
            "cancelacion_resultado": row.get("cancelacion_resultado") if isinstance(row.get("cancelacion_resultado"), dict) else {},
            "fecha_timbrado": _first_text(xml_summary.get("fecha_timbrado"), row.get("fecha_timbrado")),
            "fecha_emision": _first_text(xml_summary.get("fecha_emision")),
            "cliente_nombre": _first_text(xml_summary.get("receptor_nombre"), xml_summary.get("receptor_rfc"), trip.get("cliente_nombre"), meta.get("cliente_nombre"), row.get("rfc_receptor")),
            "ruta": _first_text(ruta_xml, f"{_first_text(origen_nombre, 'Origen')} -> {_first_text(destino_nombre, 'Destino')}"),
            "origen_nombre": origen_nombre,
            "destino_nombre": destino_nombre,
            "fecha_salida": _first_text(xml_summary.get("origen_fecha"), trip.get("fecha_salida"), trip.get("fecha_hora_salida")),
            "fecha_llegada": _first_text(xml_summary.get("destino_fecha")),
            "operador_nombre": operador_nombre,
            "vehiculo_alias": vehiculo_alias,
            "producto": producto_nombre,
            "producto_descripcion": producto_nombre,
            "volumen_litros": volumen_litros,
            "peso_kg": peso_kg,
            "distancia_km": _num(xml_summary.get("distancia_km") or meta.get("distancia_km")),
            "importe_total": _num(row.get("importe_total")),
            "pdf_url": f"/api/tr-v2/carta-porte/{viaje_id}/pdf?download=1",
            "xml_url": f"/api/tr-v2/carta-porte/{viaje_id}/xml",
            "pac_pdf_url": _first_text(row.get("pdf_url")),
            "fuente": "xml" if xml_summary else "viaje",
        })
    return {"ok": True, "items": items, "filtro": filtro, "periodo": periodo}


@router.get("/tr-v2/carta-porte/{viaje_id}/pdf")
async def transporte_v2_carta_porte_pdf(
    viaje_id: int,
    download: bool = Query(default=True),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    q = _stamp_sb().table(TBL_CFDI).select("*").eq("user_id", uid).eq("viaje_id", viaje_id).eq("tipo_cfdi", "T")
    if pid:
        q = q.eq("perfil_id", pid)
    rows = q.order("fecha_timbrado", desc=True).limit(1).execute().data or []
    if not rows or not rows[0].get("xml_content"):
        raise HTTPException(404, "XML Carta Porte no encontrado para generar PDF.")
    xml_content = rows[0]["xml_content"]
    viaje_rows: list[dict[str, Any]] = []
    try:
        trip_q = _sb(token).table(TBL_VIAJES).select("*").eq("user_id", uid).eq("id", viaje_id).limit(1)
        if pid:
            trip_q = trip_q.eq("perfil_id", pid)
        viaje_rows = trip_q.execute().data or []
    except Exception:
        viaje_rows = []
    try:
        settings = _load_settings(token, uid, pid)
    except Exception:
        settings = _settings_defaults()
    fiscal = settings.get("perfil_fiscal") or {}
    logo = _first_text(settings.get("PdfLogoDataUrl"), fiscal.get("logo_data_url"), fiscal.get("logo_url"))
    pdf_theme = {
        "header_color": fiscal.get("pdf_header_color") or fiscal.get("color_encabezado_pdf"),
        "header_text_color": fiscal.get("pdf_header_text_color") or fiscal.get("color_texto_encabezado_pdf"),
        "title_color": fiscal.get("pdf_title_color") or fiscal.get("color_titulos_pdf"),
        "declaration_contact_phones": fiscal.get("pdf_declaration_contact_phones") or fiscal.get("declaration_contact_phones") or fiscal.get("telefono_contacto_carta_porte"),
    }
    operational_context = _carta_porte_pdf_operational_context(
        _sb(token),
        uid,
        pid,
        viaje_rows[0] if viaje_rows else {},
    )
    try:
        info = extraer_info_pdf(xml_content)
        pdf_bytes = generar_pdf_carta_porte_desde_xml(
            xml_content,
            logo,
            pdf_theme,
            operational_context=operational_context,
        )
        filename = _carta_porte_download_filename(xml_content, viaje_rows[0] if viaje_rows else None, info.filename)
    except Exception as exc:
        raise HTTPException(500, f"No se pudo generar el PDF de Carta Porte: {exc}") from exc
    disposition = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.get("/tr-v2/carta-porte/{viaje_id}/xml")
async def transporte_v2_carta_porte_xml(
    viaje_id: int,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(None, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    q = _stamp_sb().table(TBL_CFDI).select("*").eq("user_id", uid).eq("viaje_id", viaje_id).eq("tipo_cfdi", "T")
    if pid:
        q = q.eq("perfil_id", pid)
    rows = q.order("fecha_timbrado", desc=True).limit(1).execute().data or []
    if not rows or not rows[0].get("xml_content"):
        raise HTTPException(404, "XML Carta Porte no encontrado.")
    try:
        info = extraer_info_pdf(rows[0]["xml_content"])
        trip_q = _sb(token).table(TBL_VIAJES).select("*").eq("user_id", uid).eq("id", viaje_id).limit(1)
        if pid:
            trip_q = trip_q.eq("perfil_id", pid)
        viaje_rows = trip_q.execute().data or []
        filename = _carta_porte_download_filename(
            rows[0]["xml_content"],
            viaje_rows[0] if viaje_rows else None,
            info.filename,
        ).replace(".pdf", ".xml")
    except Exception:
        filename = f"CARTA_PORTE_{rows[0].get('uuid_sat') or viaje_id}.xml"
    return Response(
        content=rows[0]["xml_content"],
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/tr-v2/carta-porte/{viaje_id}/cancelar")
async def transporte_v2_carta_porte_cancelar(
    viaje_id: int,
    payload: TransporteV2CartaPorteCancelRequest,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _stamp_sb()
    q = sb.table(TBL_CFDI).select("*").eq("user_id", uid).eq("viaje_id", viaje_id).eq("tipo_cfdi", "T")
    if pid:
        q = q.eq("perfil_id", pid)
    rows = q.order("fecha_timbrado", desc=True).limit(1).execute().data or []
    if not rows:
        raise HTTPException(404, "Carta Porte no encontrada para cancelar.")
    cfdi = rows[0]
    if _first_text(cfdi.get("status")).lower() == "cancelada" and _cancelacion_fiscal_confirmada(cfdi):
        return {"ok": True, "already_cancelled": True, "message": "La Carta Porte ya estaba cancelada."}

    now = _now_iso()
    motivo = _first_text(payload.motivo, "02")
    cancel_result: dict[str, Any] = {"ok": False}
    xml_content = _first_text(cfdi.get("xml_content"))
    if not xml_content:
        raise HTTPException(400, "No se puede cancelar en SW Sapiens porque la Carta Porte no tiene XML timbrado guardado.")
    if payload.solo_operativo:
        raise HTTPException(400, "La cancelación operativa local está deshabilitada. La Carta Porte solo se marca cancelada cuando SW Sapiens confirma la cancelación fiscal.")
    if xml_content:
        try:
            root = ET.fromstring(xml_content.encode("utf-8"))
            emisor = _xml_first(root, "Emisor")
            cancel_result = cancel_cfdi_universal(
                sb=sb,
                module="transporte",
                invoice_table=TBL_CFDI,
                invoice_id=cfdi.get("id"),
                uuid_sat=_first_text(cfdi.get("uuid_sat")),
                rfc_emisor=_first_text(emisor.get("Rfc") if emisor is not None else ""),
                motivo=motivo,
                uuid_sustitucion=_first_text(payload.uuid_sustitucion),
                user_id=uid,
                perfil_id=pid,
                requested_by=uid,
            )
        except Exception as exc:
            error_payload = getattr(exc, "detail", None) or str(exc)
            error_message = error_payload
            if isinstance(error_payload, dict):
                error_message = _first_text(
                    error_payload.get("message"),
                    error_payload.get("error"),
                    (error_payload.get("diagnostic") or {}).get("error") if isinstance(error_payload.get("diagnostic"), dict) else "",
                    str(error_payload),
                )
            try:
                error_query = sb.table(TBL_CFDI).update({
                    "cancelacion_status": "error",
                    "cancelacion_motivo": motivo,
                    "cancelacion_uuid_sustitucion": _first_text(payload.uuid_sustitucion),
                    "cancelacion_resultado": {"ok": False, "error": error_message, "diagnostic": error_payload},
                    "canceled_by": uid,
                }).eq("id", cfdi.get("id")).eq("user_id", uid)
                if pid:
                    error_query = error_query.eq("perfil_id", pid)
                error_query.execute()
            except Exception:
                pass
            raise HTTPException(400, {"message": f"SW Sapiens no aceptó la cancelación: {error_message}. La Carta Porte sigue vigente.", "diagnostic": error_payload}) from exc

    if not cancel_result.get("ok"):
        raise HTTPException(400, {"message": "SW Sapiens no confirmó la cancelación. La Carta Porte sigue vigente.", "diagnostic": cancel_result})

    cfdi_update = {
        "status": "Cancelada",
        "cancelacion_status": _first_text(cancel_result.get("status"), "cancelled"),
        "cancelacion_motivo": motivo,
        "cancelacion_uuid_sustitucion": _first_text(payload.uuid_sustitucion),
        "cancelacion_resultado": cancel_result,
        "canceled_at": now,
        "canceled_by": uid,
    }
    try:
        update_query = sb.table(TBL_CFDI).update(cfdi_update).eq("id", cfdi.get("id")).eq("user_id", uid)
        if pid:
            update_query = update_query.eq("perfil_id", pid)
        update_query.execute()
    except Exception as exc:
        logger.info("Columnas extendidas de cancelación no disponibles en tr_cfdi; usando status simple: %s", exc)
        try:
            fallback_query = sb.table(TBL_CFDI).update({"status": "Cancelada"}).eq("id", cfdi.get("id")).eq("user_id", uid)
            if pid:
                fallback_query = fallback_query.eq("perfil_id", pid)
            fallback_query.execute()
        except Exception as fallback_exc:
            raise HTTPException(500, f"No se pudo marcar Carta Porte como cancelada: {fallback_exc}") from fallback_exc

    try:
        trip_query = sb.table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid).limit(1)
        if pid:
            trip_query = trip_query.eq("perfil_id", pid)
        trip_rows = trip_query.execute().data or []
        trip = trip_rows[0] if trip_rows else {}
        metadata = _meta(trip)
        metadata.update({
            "carta_porte_status": "cancelada",
            "cancelada_at": now,
            "motivo_cancelacion": motivo,
            "notas_cancelacion": _first_text(payload.notas),
            "cancelacion_carta_porte": cancel_result,
        })
        _stamp_update_viaje(sb, uid, pid, viaje_id, {
            "status": "cancelado",
            "carta_porte_status": "cancelada",
            "defaults_json": metadata,
            "updated_at": now,
        })
    except Exception as exc:
        logger.info("Carta Porte cancelada en tr_cfdi pero no se pudo actualizar viaje=%s: %s", viaje_id, exc)
    _audit(uid, token, pid, TBL_CFDI, cfdi.get("id"), "cancelar_carta_porte", {
        "viaje_id": viaje_id,
        "uuid_sat": cfdi.get("uuid_sat"),
        "motivo": motivo,
        "resultado": cancel_result,
    })
    return {
        "ok": True,
        "message": "Carta Porte cancelada fiscalmente.",
        "cancelacion": cancel_result,
        "status": "Cancelada",
    }


@router.post("/tr-v2/operator/carta-porte/timbrar")
async def transporte_v2_operator_carta_porte_timbrar(authorization: str = Header(default="")):
    token_plain = _operator_token_from_header(authorization)
    sb, acc = _operator_context(token_plain)
    trip = _operator_assigned_trip(sb, acc)
    context = _stamp_build_context(
        uid=acc.get("user_id"),
        pid=_profile_id(acc.get("perfil_id")),
        viaje_id=int(trip.get("id")),
        actor="operador",
        operador_id=int(acc.get("chofer_id") or 0),
    )
    try:
        stamped = _stamp_carta_porte_context(context)
        refreshed = _operator_trip_by_id(sb, acc, int(trip.get("id")))
        carta_porte = _operator_carta_porte_payload(sb, acc, refreshed, stamped)
        return {**stamped, **carta_porte}
    except Exception:
        _stamp_update_viaje(
            sb,
            acc.get("user_id"),
            _profile_id(acc.get("perfil_id")),
            int(trip.get("id")),
            {"carta_porte_status": "error", "updated_at": _now_iso()},
        )
        raise


@router.post("/tr-v2/documentos/upload")
async def transporte_v2_documentos_upload(
    authorization: str = Header(default=""),
    viaje_id: Optional[int] = Form(default=None),
    perfil_id: Optional[int] = Form(default=None),
    tipo_documento: str = Form(default="factura_cliente"),
    file: UploadFile = File(...),
):
    _auth(authorization)
    _ = (viaje_id, perfil_id, tipo_documento, file)
    return JSONResponse(
        {
            "ok": False,
            "pending_configuration": True,
            "bucket": DOCUMENT_BUCKET,
            "message": "Carga documental pendiente de configurar bucket transporte-v2-documents.",
        },
        status_code=501,
    )


@router.post("/tr-v2/documentos/analizar")
async def transporte_v2_documentos_analizar(
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
    viaje_id: Optional[int] = Form(default=None),
    perfil_id: Optional[int] = Form(default=None),
    tipo_documento: str = Form(default="factura_cliente"),
    file: UploadFile = File(...),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    content = await file.read()
    if not content:
        raise HTTPException(400, "El archivo está vacío.")
    if len(content) > 8 * 1024 * 1024:
        raise HTTPException(413, "El archivo excede el límite de 8 MB para análisis preliminar.")
    try:
        result = _detect_document_metadata(content, file.filename or "documento", file.content_type or "")
    except ET.ParseError as exc:
        result = {
            "source": "manual",
            "confidence": "baja",
            "detected": {},
            "warnings": [f"XML inválido o no legible: {exc}. Usa captura manual asistida."],
        }
    except Exception as exc:
        logger.exception("Transporte v2 analizar documento error")
        result = {
            "source": "manual",
            "confidence": "baja",
            "detected": {},
            "warnings": [f"No se pudo extraer metadata automáticamente: {exc}. Usa captura manual asistida."],
        }
    detected_for_lookup = result.get("detected") if isinstance(result.get("detected"), dict) else {}
    date_validation = _document_date_validation(detected_for_lookup)
    result["validacion_fecha_factura"] = date_validation
    if date_validation.get("message") and date_validation.get("nivel") != "ok":
        result.setdefault("warnings", []).append(date_validation["message"])
    try:
        catalog_sb = _sb(token)
        client_query = catalog_sb.table(TBL_CLIENTES).select("*").eq("user_id", uid).eq("activo", True)
        product_query = catalog_sb.table(TBL_PRODUCTOS).select("*").eq("user_id", uid).eq("activo", True)
        if pid:
            client_query = client_query.eq("perfil_id", pid)
            product_query = product_query.eq("perfil_id", pid)
        client_rows = client_query.limit(300).execute().data or []
        product_rows = product_query.limit(300).execute().data or []
        client_match, client_diagnostics = _resolve_client_match(client_rows, detected_for_lookup)
        product_match, product_diagnostics = _resolve_product_match(product_rows, detected_for_lookup)
        if isinstance(result.get("detected"), dict):
            if client_match:
                result["detected"]["cliente_id"] = client_match.get("id")
                result["detected"]["cliente_nombre"] = _first_text(result["detected"].get("cliente_nombre"), client_match.get("nombre"))
                result["detected"]["receptor_nombre"] = _first_text(result["detected"].get("receptor_nombre"), client_match.get("nombre"))
                result["detected"]["cliente_rfc"] = _first_text(result["detected"].get("cliente_rfc"), client_match.get("rfc"))
                result["detected"]["receptor_rfc"] = _first_text(result["detected"].get("receptor_rfc"), client_match.get("rfc"))
                result["detected"]["cp_receptor"] = _first_text(result["detected"].get("cp_receptor"), client_match.get("cp"))
                result["detected"]["regimen_receptor"] = _first_text(result["detected"].get("regimen_receptor"), client_match.get("regimen_fiscal"))
            if product_match:
                result["detected"]["producto_id"] = product_match.get("id")
                result["detected"]["producto"] = _first_text(result["detected"].get("producto"), product_match.get("nombre"), product_match.get("descripcion"))
                result["detected"]["clave_sat"] = _first_text(result["detected"].get("clave_sat"), product_match.get("clave_producto"), product_match.get("clave_prodserv_cfdi"))
                catalog_factor = _num(product_match.get("factor_kg_l") or product_match.get("densidad_kg_l"))
                if catalog_factor:
                    result["detected"]["factor_kg_l"] = catalog_factor
                    litros_detectados = _num(result["detected"].get("cantidad_litros") or result["detected"].get("litros"))
                    peso_detectado = _num(result["detected"].get("peso_kg") or result["detected"].get("kilos"))
                    peso_estimado = bool(result["detected"].get("peso_kg_estimado"))
                    peso_explicito = bool(result["detected"].get("peso_kg_detectado_explicito"))
                    peso_esperado = litros_detectados * catalog_factor if litros_detectados else 0
                    # Algunos PDF colocan números de partida/folio junto a la unidad y el
                    # extractor los confunde con kilos. Si el supuesto peso no alcanza ni
                    # 20 % de la conversión configurada, no es físicamente compatible con
                    # el volumen y debe tratarse como un dato no explícito.
                    peso_inverosimil = bool(
                        peso_detectado
                        and peso_esperado
                        and peso_detectado < (peso_esperado * 0.2)
                    )
                    if litros_detectados and (peso_estimado or not peso_explicito or peso_inverosimil):
                        peso_recalculado = round(litros_detectados * catalog_factor, 3)
                        result["detected"]["peso_kg"] = peso_recalculado
                        result["detected"]["kilos"] = peso_recalculado
                        result["detected"]["peso_kg_estimado"] = True
                        if peso_inverosimil:
                            result["detected"]["peso_kg_detectado_explicito"] = False
        result["cliente_match"] = {
            "status": "registrado" if client_match else "no_encontrado",
            "item": _normalize_catalog_row("clientes", client_match) if client_match else None,
            "diagnostics": client_diagnostics,
        }
        result["producto_match"] = {
            "status": "registrado" if product_match else "no_encontrado",
            "item": _normalize_catalog_row("productos", product_match) if product_match else None,
            "diagnostics": product_diagnostics,
        }
    except Exception as exc:
        logger.info("Transporte v2 catalog match omitido en análisis documento: %s", exc)
        result["cliente_match"] = {"status": "error", "message": "No se pudo validar cliente contra catálogo."}
        result["producto_match"] = {"status": "error", "message": "No se pudo validar producto contra catálogo."}
    try:
        permiso_rfc = _lookup_permiso_rfc(token, uid, pid, detected_for_lookup)
    except Exception as exc:
        logger.exception("Transporte v2 permiso/RFC lookup falló en análisis documento")
        permiso_rfc = {
            "status": "error",
            "message": f"No se pudo validar permiso/RFC contra catálogo ({type(exc).__name__}). Revisa Administración > Permisos / RFC.",
        }
    if permiso_rfc.get("status") == "registrado" and isinstance(result.get("detected"), dict):
        item = permiso_rfc.get("item") or {}
        permiso_catalogo = _first_text(item.get("permiso_cre"), item.get("permiso"), permiso_rfc.get("permiso_detectado"))
        if permiso_catalogo:
            result["detected"]["permiso"] = _first_text(result["detected"].get("permiso"), permiso_catalogo)
            result["detected"]["proveedor_permiso"] = _first_text(result["detected"].get("proveedor_permiso"), permiso_catalogo)
    result["permiso_rfc"] = permiso_rfc
    producto_para_permiso = _first_text(
        (result.get("producto_match") or {}).get("item", {}).get("tipo_producto") if isinstance((result.get("producto_match") or {}).get("item"), dict) else "",
        (result.get("producto_match") or {}).get("item", {}).get("nombre") if isinstance((result.get("producto_match") or {}).get("item"), dict) else "",
        detected_for_lookup.get("producto"),
    )
    result["permiso_transportista"] = _stamp_transportista_permiso(_sb(token), uid, pid, producto_para_permiso)
    if permiso_rfc.get("status") in {"no_registrado", "producto_difiere", "permiso_difiere", "permiso_faltante", "advertencia"}:
        result.setdefault("warnings", []).append(permiso_rfc.get("message") or "Revisa permiso/RFC en Administración.")
    if not (result.get("cliente_match") or {}).get("item"):
        result.setdefault("warnings", []).append("No se encontró cliente activo en catálogo para RFC/nombre detectado.")
    if not (result.get("producto_match") or {}).get("item"):
        result.setdefault("warnings", []).append("No se encontró producto activo en catálogo para clave/producto detectado.")
    if not result.get("permiso_transportista"):
        result.setdefault("warnings", []).append("No se encontró permiso CRE transportista activo para el producto detectado.")
    metadata = {
        "fase": "transporte_v2_fase_2_8",
        "bucket_pendiente": True,
        "analisis": result,
        "validacion_fecha_factura": date_validation,
        "permiso_rfc": permiso_rfc,
        "filename": file.filename or "documento",
        "content_type": file.content_type or "",
        "size_bytes": len(content),
    }
    document_item: dict[str, Any] | None = None
    if viaje_id:
        try:
            inserted = _sb(token).table(TBL_DOCUMENTOS).insert({
                "user_id": uid,
                "perfil_id": pid,
                "viaje_id": viaje_id,
                "tipo": tipo_documento.strip() or "factura_cliente",
                "nombre": file.filename or "documento",
                "storage_bucket": "",
                "storage_path": "",
                "mime_type": file.content_type or "",
                "size_bytes": len(content),
                "uuid_sat": _first_text((result.get("detected") or {}).get("uuid")),
                "status": "vigente",
                "metadata": metadata,
                "created_by": uid,
            }).execute().data or []
            document_item = inserted[0] if inserted else None
        except Exception as exc:
            if _is_missing_table_error(exc):
                result.setdefault("warnings", []).append(_missing_schema_payload(TBL_DOCUMENTOS)["message"])
            else:
                logger.info("Transporte v2 analisis sin guardar documento: %s", exc)
                result.setdefault("warnings", []).append("No se pudo guardar metadata documental; el análisis se devolvió en memoria.")
    else:
        result.setdefault("warnings", []).append("Documento analizado en memoria; se registrará en tr_viaje_documentos al crear un viaje.")
    return {
        "ok": True,
        **result,
        "filename": file.filename or "documento",
        "content_type": file.content_type or "",
        "size_bytes": len(content),
        "documento": document_item,
        "manual_fields_required": _manual_document_fields(),
    }


@router.post("/tr-v2/documentos")
async def transporte_v2_documento_metadata(
    payload: TransporteV2DocumentoMetadata,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not payload.viaje_id:
        raise HTTPException(400, "tr_viaje_documentos requiere viaje_id para relacionar metadata documental.")
    payload_meta = payload.metadata or {}
    detected_meta = payload_meta.get("detected") if isinstance(payload_meta.get("detected"), dict) else {}
    row = {
        "user_id": uid,
        "perfil_id": pid,
        "viaje_id": payload.viaje_id,
        "tipo": payload.tipo_documento.strip() or "factura_cliente",
        "nombre": payload.nombre_archivo.strip() or "Documento pendiente",
        "storage_bucket": payload.storage_bucket.strip(),
        "storage_path": payload.storage_path.strip(),
        "mime_type": payload.content_type.strip(),
        "size_bytes": payload.size_bytes,
        "uuid_sat": _first_text(detected_meta.get("uuid"), payload_meta.get("uuid")),
        "status": "vigente",
        "metadata": {
            **payload_meta,
            "bucket_pendiente": not bool(payload.storage_bucket and payload.storage_path),
            "mensaje": "Carga documental pendiente de configurar bucket transporte-v2-documents.",
        },
        "created_by": uid,
    }
    try:
        inserted = _sb(token).table(TBL_DOCUMENTOS).insert(row).execute().data or []
        item = inserted[0] if inserted else row
        _audit(uid, token, pid, TBL_DOCUMENTOS, item.get("id"), "crear_metadata", {"viaje_id": payload.viaje_id})
        return {"ok": True, "item": item, "bucket_configurado": False}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_DOCUMENTOS), status_code=409)
        logger.exception("Transporte v2 documento metadata error")
        raise HTTPException(500, f"No se pudo guardar metadata documental Transporte v2: {exc}")


@router.get("/tr-v2/facturas-servicio/tarifas")
async def transporte_v2_tarifas_servicio(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para tarifas Transporte.")
    rows = (
        _sb(token)
        .table(TBL_TARIFAS)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("activo", True)
        .order("created_at", desc=True)
        .limit(300)
        .execute()
        .data
        or []
    )
    return {"ok": True, "perfil_id": pid, "items": [_normalize_tariff_row(row) for row in rows]}


@router.post("/tr-v2/facturas-servicio/tarifas")
async def transporte_v2_guardar_tarifa_servicio(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    payload_pid = _profile_id(payload.perfil_id)
    header_pid = _profile_id(None, x_perfil_id)
    if payload_pid and header_pid and payload_pid != header_pid:
        raise HTTPException(409, "La empresa activa no coincide entre el formulario y X-Perfil-Id.")
    pid = header_pid or payload_pid
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para tarifas Transporte.")
    row = _route_product_tariff_payload(token, uid, pid, payload.data or {})
    sb = _sb(token)
    existing = (
        sb.table(TBL_TARIFAS)
        .select("*")
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .eq("ruta_id", row["ruta_id"])
        .eq("activo", True)
        .limit(1)
        .execute()
        .data
        or []
    )
    if existing:
        updated = (
            sb.table(TBL_TARIFAS)
            .update(row)
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .eq("ruta_id", row["ruta_id"])
            .eq("activo", True)
            .execute()
            .data
            or []
        )
        item = updated[0] if updated else {**existing[0], **row}
        accion = "actualizar_tarifa"
    else:
        insert_row = {**row, "created_at": _now_iso()}
        inserted = sb.table(TBL_TARIFAS).insert(insert_row).execute().data or []
        item = inserted[0] if inserted else insert_row
        accion = "crear_tarifa"
    _audit(uid, token, pid, TBL_TARIFAS, item.get("id"), accion, {"ruta_id": row["ruta_id"], "producto": row["producto"]})
    normalized = _normalize_tariff_row(item)
    if str(normalized.get("user_id") or "") != str(uid) or int(normalized.get("perfil_id") or 0) != int(pid):
        raise HTTPException(409, "Supabase no confirmó la tarifa para el usuario y perfil activos.")
    return {"ok": True, "perfil_id": pid, "item": normalized}


@router.delete("/tr-v2/facturas-servicio/tarifas/{tarifa_id}")
async def transporte_v2_eliminar_tarifa_servicio(
    tarifa_id: int,
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para tarifas Transporte.")
    rows = (
        _sb(token)
        .table(TBL_TARIFAS)
        .update({"activo": False, "updated_at": _now_iso()})
        .eq("id", tarifa_id)
        .eq("user_id", uid)
        .eq("perfil_id", pid)
        .execute()
        .data
        or []
    )
    if not rows:
        raise HTTPException(404, "Tarifa no encontrada para este perfil.")
    _audit(uid, token, pid, TBL_TARIFAS, tarifa_id, "desactivar_tarifa", {})
    return {"ok": True, "item": _normalize_tariff_row(rows[0])}


@router.post("/tr-v2/facturas-servicio/viajes/{viaje_id}/omitir")
async def transporte_v2_omitir_factura_servicio_viaje(
    viaje_id: int,
    payload: TransporteV2ViajePatch,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _sb(token)
    query = sb.table(TBL_VIAJES).select("*").eq("id", viaje_id).eq("user_id", uid).limit(1)
    if pid:
        query = query.eq("perfil_id", pid)
    rows = query.execute().data or []
    if not rows:
        raise HTTPException(404, "Viaje Transporte v2 no encontrado.")
    row = rows[0]
    if not _first_text(row.get("uuid_cfdi"), _meta(row).get("uuid_carta_porte"), _meta(row).get("cfdi_uuid")):
        raise HTTPException(400, "Solo puedes omitir servicios con Carta Porte timbrada.")
    reason = _first_text((payload.data or {}).get("motivo"), (payload.data or {}).get("reason"), "Se facturará fuera de GE Control")
    meta = _meta(row)
    meta.update({
        "factura_servicio_omitida": True,
        "factura_servicio_status": "omitida",
        "factura_servicio_omitida_motivo": reason,
        "factura_servicio_omitida_at": _now_iso(),
        "factura_servicio_omitida_by": uid,
    })
    update = {
        "defaults_json": meta,
        "updated_at": _now_iso(),
    }
    try:
        update["factura_servicio_status"] = "omitida"
        updated = sb.table(TBL_VIAJES).update(update).eq("id", viaje_id).eq("user_id", uid).execute().data or []
    except Exception:
        update.pop("factura_servicio_status", None)
        updated = sb.table(TBL_VIAJES).update(update).eq("id", viaje_id).eq("user_id", uid).execute().data or []
    if not updated:
        raise HTTPException(404, "No se pudo actualizar el viaje.")
    _audit(uid, token, pid, TBL_VIAJES, viaje_id, "omitir_factura_servicio", {"motivo": reason})
    return {"ok": True, "item": _normalize_viaje_row(updated[0]), "message": "Servicio marcado como no facturable."}


@router.patch("/tr-v2/facturas-servicio/{factura_id}/pago")
async def transporte_v2_actualizar_pago_factura_servicio(
    factura_id: int,
    payload: TransporteV2ViajePatch,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    requested = _first_text((payload.data or {}).get("estatus"), (payload.data or {}).get("payment_status"), "pendiente_pago").lower()
    if requested not in {"pagada", "pendiente_pago"}:
        raise HTTPException(400, "Estatus de pago inválido.")
    sb = _sb(token)
    query = sb.table(TBL_FACT_SERV).select("*").eq("id", factura_id).eq("user_id", uid).limit(1)
    if pid:
        query = query.eq("perfil_id", pid)
    rows = query.execute().data or []
    if not rows:
        raise HTTPException(404, "Carta Ingreso no encontrada para este perfil.")
    row = rows[0]
    if _first_text(row.get("status")).lower() == "cancelada":
        raise HTTPException(400, "No puedes marcar pago en una Carta Ingreso cancelada.")
    meta = _meta(row)
    meta.update({
        "payment_status": requested,
        "payment_status_label": "Pagada" if requested == "pagada" else "Pendiente de pago",
        "payment_status_updated_at": _now_iso(),
        "payment_status_updated_by": uid,
    })
    attempts = [
        {"estatus": requested, "metadata": meta, "updated_at": _now_iso()},
        {"metadata": meta, "updated_at": _now_iso()},
        {"metadata": meta},
    ]
    updated: list[dict[str, Any]] = []
    last_exc: Exception | None = None
    for attempt in attempts:
        try:
            q = sb.table(TBL_FACT_SERV).update(attempt).eq("id", factura_id).eq("user_id", uid)
            if pid:
                q = q.eq("perfil_id", pid)
            updated = q.execute().data or []
            if updated:
                break
        except Exception as exc:
            last_exc = exc
            continue
    if not updated:
        if last_exc:
            raise HTTPException(500, f"No se pudo actualizar el pago de la Carta Ingreso: {last_exc}") from last_exc
        raise HTTPException(404, "No se pudo actualizar el pago de la Carta Ingreso.")
    _audit(uid, token, pid, TBL_FACT_SERV, factura_id, "actualizar_pago_factura_servicio", {"estatus": requested})
    return {"ok": True, "item": updated[0], "estatus": requested}


TRV2_BOOTSTRAP_CATALOGS = (
    "clientes",
    "operadores",
    "vehiculos",
    "remolques",
    "productos",
    "origenes",
    "destinos",
    "rutas",
)


@router.get("/tr-v2/catalogos/bootstrap")
def transporte_v2_catalogos_bootstrap(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    """Carga los catálogos base con una sola validación de sesión y empresa."""
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)

    def load_catalog(name: str) -> tuple[str, dict[str, Any]]:
        return name, _select_catalog(token, uid, name, pid, expand_routes=False)

    with ThreadPoolExecutor(max_workers=len(TRV2_BOOTSTRAP_CATALOGS)) as executor:
        catalogs = dict(executor.map(load_catalog, TRV2_BOOTSTRAP_CATALOGS))

    origenes = {
        str(item.get("id")): item
        for item in catalogs.get("origenes", {}).get("items", [])
        if item.get("id") is not None
    }
    destinos = {
        str(item.get("id")): item
        for item in catalogs.get("destinos", {}).get("items", [])
        if item.get("id") is not None
    }
    route_payload = catalogs.get("rutas", {})
    expanded_routes = []
    for route in route_payload.get("items", []):
        origen = origenes.get(str(route.get("origen_id")))
        destino = destinos.get(str(route.get("destino_id")))
        if origen and destino:
            try:
                route = _expand_route_with_installations(route, origen, destino)
            except HTTPException:
                pass
        expanded_routes.append(_normalize_catalog_row("rutas", route))
    route_payload["items"] = expanded_routes

    return {
        "ok": True,
        "catalogs": catalogs,
        "needs_schema": any(payload.get("needs_schema") for payload in catalogs.values()),
        "read_only": any(payload.get("read_only") for payload in catalogs.values()),
    }


@router.get("/tr-v2/catalogos/clientes")
async def transporte_v2_catalogo_clientes(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "clientes", pid)


@router.post("/tr-v2/catalogos/clientes")
async def transporte_v2_crear_cliente(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "clientes", payload.data)


@router.get("/tr-v2/catalogos/operadores")
async def transporte_v2_catalogo_operadores(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "operadores", pid)


@router.post("/tr-v2/catalogos/operadores")
async def transporte_v2_crear_operador(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "operadores", payload.data)


@router.get("/tr-v2/catalogos/vehiculos")
async def transporte_v2_catalogo_vehiculos(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "vehiculos", pid)


@router.post("/tr-v2/catalogos/vehiculos")
async def transporte_v2_crear_vehiculo(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "vehiculos", payload.data)


@router.get("/tr-v2/catalogos/remolques")
async def transporte_v2_catalogo_remolques(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "remolques", pid)


@router.post("/tr-v2/catalogos/remolques")
async def transporte_v2_crear_remolque(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "remolques", payload.data)


@router.get("/tr-v2/catalogos/productos")
async def transporte_v2_catalogo_productos(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "productos", pid)


@router.post("/tr-v2/catalogos/productos")
async def transporte_v2_crear_producto(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "productos", payload.data)


@router.get("/tr-v2/catalogos/permisos")
async def transporte_v2_catalogo_permisos(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    _retired_carta_porte_permits_catalog()


@router.post("/tr-v2/catalogos/permisos")
async def transporte_v2_crear_permiso(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    _retired_carta_porte_permits_catalog()


@router.get("/tr-v2/catalogos/rutas")
async def transporte_v2_catalogo_rutas(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "rutas", pid)


@router.post("/tr-v2/catalogos/rutas")
async def transporte_v2_crear_ruta(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "rutas", payload.data)


@router.get("/tr-v2/catalogos/origenes")
async def transporte_v2_catalogo_origenes(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "origenes", pid)


@router.post("/tr-v2/catalogos/origenes")
async def transporte_v2_crear_origen(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "origenes", payload.data)


@router.get("/tr-v2/catalogos/destinos")
async def transporte_v2_catalogo_destinos(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _select_catalog(token, uid, "destinos", pid)


@router.post("/tr-v2/catalogos/destinos")
async def transporte_v2_crear_destino(
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _create_catalog_item(token, uid, pid, "destinos", payload.data)


@router.get("/tr-v2/admin/settings")
async def transporte_v2_settings_get(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return {"ok": True, "data": _load_settings(token, uid, pid)}


@router.post("/tr-v2/admin/settings")
async def transporte_v2_settings_save(
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return {"ok": True, "data": _save_settings(token, uid, pid, payload.data)}


@router.get("/tr-v2/admin/subscription-summary")
async def transporte_v2_subscription_summary(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _sb(token)
    commercial = _commercial_plan_summary_for_profile(pid)
    tenant_rows = sb.table("user_sections").select("tenant_id").eq("user_id", uid).limit(1).execute().data or []
    tenant_id = (tenant_rows[0] if tenant_rows else {}).get("tenant_id")
    subscription: dict[str, Any] = {}
    if tenant_id:
        try:
            rows = (
                sb.table("subscriptions")
                .select("plan_name,status,expires_at,max_companies,limits_json")
                .eq("tenant_id", tenant_id).in_("status", ["active", "trialing"])
                .order("created_at", desc=True).limit(1).execute().data or []
            )
            subscription = rows[0] if rows else {}
        except Exception as exc:
            if _missing_column_from_error(exc) == "limits_json":
                rows = (
                    sb.table("subscriptions").select("plan_name,status,expires_at,max_companies")
                    .eq("tenant_id", tenant_id).in_("status", ["active", "trialing"])
                    .order("created_at", desc=True).limit(1).execute().data or []
                )
                subscription = rows[0] if rows else {}
            else:
                raise
    limits_json = _parse_json_value(subscription.get("limits_json"), {})
    transport_limits = limits_json.get("transporte") if isinstance(limits_json.get("transporte"), dict) else {}
    included_raw = transport_limits.get("timbres_included_monthly")
    try:
        timbres_included = max(0, int(included_raw)) if included_raw is not None else None
    except (TypeError, ValueError):
        timbres_included = None
    retention_days = max(365, int(transport_limits.get("retention_days") or 365))
    enforcement = _first_text(transport_limits.get("stamp_enforcement"), "meter_only").lower()
    if enforcement not in {"meter_only", "hard_limit"}:
        enforcement = "meter_only"

    local_now = datetime.now(ZoneInfo("America/Mexico_City"))
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    cfdi_rows: list[dict[str, Any]] = []
    while len(cfdi_rows) < 50_000:
        page = (
            sb.table(TBL_CFDI).select("id,uuid_sat,status")
            .eq("user_id", uid).eq("perfil_id", pid)
            .gte("created_at", month_start.astimezone(timezone.utc).isoformat())
            .range(len(cfdi_rows), len(cfdi_rows) + 999).execute().data or []
        )
        cfdi_rows.extend(page)
        if len(page) < 1000:
            break
    used_uuids = {
        _first_text(row.get("uuid_sat")).upper()
        for row in cfdi_rows
        if _first_text(row.get("uuid_sat"))
        and _first_text(row.get("status")).lower() not in {"cancelado", "cancelled", "eliminado"}
    }
    timbres_used = len(used_uuids)
    remaining = max(0, timbres_included - timbres_used) if timbres_included is not None else None
    commercial_plan = commercial.get("plan", {}) if commercial else {}
    commercial_subscription = commercial.get("subscription", {}) if commercial else {}
    commercial_terms = commercial.get("terms", {}) if commercial else {}
    if commercial:
        try:
            limit = commercial_terms.get("monthly_fiscal_trip_limit")
            timbres_included = max(0, int(limit)) if limit is not None else None
        except (TypeError, ValueError):
            timbres_included = None
        remaining = max(0, timbres_included - timbres_used) if timbres_included is not None else None

    settings = _load_settings(token, uid, pid)
    fiscal = settings.get("perfil_fiscal") if isinstance(settings.get("perfil_fiscal"), dict) else {}

    def has_row(table: str, filters: dict[str, Any]) -> bool:
        query = sb.table(table).select("id").eq("user_id", uid).eq("perfil_id", pid)
        for field, value in filters.items():
            query = query.eq(field, value)
        return bool(query.limit(1).execute().data or [])

    onboarding = [
        {
            "key": "fiscal",
            "label": "Datos fiscales",
            "complete": bool(_valid_rfc(fiscal.get("rfc_contribuyente")) and _valid_cp(fiscal.get("cp_fiscal")) and fiscal.get("regimen_fiscal")),
            "detail": "RFC, razón social, CP y régimen fiscal.",
        },
        {
            "key": "permit",
            "label": "Permiso CRE transportista",
            "complete": has_row(TBL_PROVEEDORES, {"activo": True}),
            "detail": "Al menos un permiso activo para el transportista.",
        },
        {
            "key": "catalogs",
            "label": "Catálogos operativos",
            "complete": all(has_row(table, {"activo": True}) for table in (TBL_OPERADORES, TBL_VEHICULOS, TBL_RUTAS)),
            "detail": "Operador, vehículo y ruta activos.",
        },
        {
            "key": "installations",
            "label": "Instalaciones con permiso",
            "complete": has_row(TBL_ORIGENES, {"activo": True}) and has_row(TBL_DESTINOS, {"activo": True}),
            "detail": "Origen y destino activos con permiso CRE.",
        },
        {
            "key": "operator_access",
            "label": "Acceso del operador",
            "complete": has_row(TBL_OPERADOR_ACCESOS, {"status": "activo"}),
            "detail": "Usuario y contraseña activos para al menos un chofer.",
        },
    ]
    return {
        "ok": True,
        "source": "commercial_superadmin" if commercial else "legacy",
        "sync_status": "synchronized" if commercial else "pending_reconciliation",
        "plan_name": commercial_plan.get("name") or subscription.get("plan_name") or "Sin plan asignado",
        "plan_code": commercial_plan.get("code"),
        "subscription_status": commercial_subscription.get("status") or subscription.get("status") or "pending",
        "billing_period": commercial_subscription.get("billing_period"),
        "starts_on": commercial_subscription.get("starts_on"),
        "renews_on": commercial_subscription.get("renews_on"),
        "expires_at": commercial_terms.get("effective_until") or subscription.get("expires_at"),
        "limits": {
            "companies": transport_limits.get("companies", subscription.get("max_companies")),
            "timbres_included_monthly": timbres_included,
            "vehicles": commercial_terms.get("vehicle_limit") if commercial else None,
            "administrators": commercial_terms.get("administrator_limit") if commercial else None,
            "retention_days": retention_days,
        },
        "usage": {
            "period": month_start.strftime("%Y-%m"),
            "timbres_used": timbres_used,
            "timbres_remaining": remaining,
        },
        "enforcement": enforcement,
        "onboarding": onboarding,
    }


@router.get("/tr-v2/admin/company-requests")
async def transporte_v2_company_requests_list(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        rows = (
            _sb(token).table(TBL_COMPANY_REQUESTS).select("id,nombre,rfc,status,validation_notes,created_at,updated_at")
            .eq("user_id", uid).order("created_at", desc=True).limit(50).execute().data or []
        )
        return {"ok": True, "items": rows}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_COMPANY_REQUESTS), status_code=409)
        raise


@router.post("/tr-v2/admin/company-requests")
async def transporte_v2_company_request_create(
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    nombre = _first_text(payload.data.get("nombre")).strip()
    rfc = _first_text(payload.data.get("rfc")).strip().upper()
    if len(nombre) < 3:
        raise HTTPException(400, "Captura la razón social completa.")
    if not _valid_rfc(rfc):
        raise HTTPException(400, "RFC inválido. Debe tener 12 o 13 caracteres fiscales.")
    sb = _sb(token)
    active = (
        sb.table("perfiles_empresa").select("id")
        .eq("user_id", uid).eq("rfc", rfc).eq("activo", True).limit(1).execute().data or []
    )
    if active:
        raise HTTPException(409, "Ese RFC ya está activo en tu cuenta.")
    try:
        pending = (
            sb.table(TBL_COMPANY_REQUESTS).select("id,status")
            .eq("user_id", uid).eq("rfc", rfc).in_("status", ["pendiente", "en_revision"]).limit(1).execute().data or []
        )
    except Exception as exc:
        if _is_missing_table_error(exc):
            raise HTTPException(409, "La migración diferida de solicitudes de empresa aún no ha sido aplicada.") from exc
        raise
    if pending:
        raise HTTPException(409, "Ese RFC ya tiene una solicitud pendiente de validación.")
    tenant_rows = sb.table("user_sections").select("tenant_id").eq("user_id", uid).limit(1).execute().data or []
    tenant_id = (tenant_rows[0] if tenant_rows else {}).get("tenant_id")
    try:
        inserted = sb.table(TBL_COMPANY_REQUESTS).insert({
            "user_id": uid,
            "tenant_id": tenant_id,
            "requested_from_perfil_id": pid,
            "nombre": nombre,
            "rfc": rfc,
            "status": "pendiente",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }).execute().data or []
    except Exception as exc:
        if _is_missing_table_error(exc):
            raise HTTPException(409, "La migración diferida de solicitudes de empresa aún no ha sido aplicada.") from exc
        raise
    item = inserted[0] if inserted else {"nombre": nombre, "rfc": rfc, "status": "pendiente"}
    _audit(uid, token, pid, TBL_COMPANY_REQUESTS, item.get("id"), "solicitar_empresa", {"rfc": rfc})
    return {
        "ok": True,
        "item": item,
        "message": "Solicitud enviada. GE Control activará la empresa después de validar RFC, contrato y suscripción.",
    }


@router.get("/tr-v2/operator-payments/tariffs")
def transporte_v2_operator_tariffs_list(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        rows = (
            _sb(token).table(TBL_TARIFAS_OPERADOR).select("*")
            .eq("user_id", uid).eq("perfil_id", pid)
            .order("created_at", desc=True).limit(500).execute().data or []
        )
        return {"ok": True, "items": rows}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_TARIFAS_OPERADOR), status_code=409)
        raise HTTPException(500, f"No se pudieron cargar tarifas de operadores: {exc}") from exc


def _operator_tariff_payload(data: dict[str, Any]) -> dict[str, Any]:
    route_id = int(data.get("ruta_id") or 0)
    operator_id = int(data.get("operador_id") or 0)
    modality = _first_text(data.get("modalidad"), "viaje").lower()
    rate = _num(data.get("tarifa"))
    if route_id <= 0:
        raise HTTPException(400, "Selecciona una ruta para la tarifa del operador.")
    if modality not in {"viaje", "kilometro", "hora"}:
        raise HTTPException(400, "La modalidad debe ser por viaje, kilómetro u hora.")
    if rate <= 0:
        raise HTTPException(400, "La tarifa del operador debe ser mayor a cero.")
    return {
        "operador_id": operator_id or None,
        "ruta_id": route_id,
        "modalidad": modality,
        "tarifa": round(rate, 4),
        "distancia_km": round(_num(data.get("distancia_km")), 4),
        "horas": round(_num(data.get("horas")), 4),
        "vigencia_desde": None,
        "vigencia_hasta": None,
        "notas": _first_text(data.get("notas")),
        "activo": data.get("activo") is not False,
        "updated_at": _now_iso(),
    }


@router.post("/tr-v2/operator-payments/tariffs")
def transporte_v2_operator_tariff_create(
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    row = _operator_tariff_payload(payload.data)
    row.update({"user_id": uid, "perfil_id": pid, "created_at": _now_iso()})
    try:
        created = _sb(token).table(TBL_TARIFAS_OPERADOR).insert(row).execute().data or []
        return {"ok": True, "item": created[0] if created else row}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_TARIFAS_OPERADOR), status_code=409)
        raise HTTPException(500, f"No se pudo guardar la tarifa del operador: {exc}") from exc


@router.put("/tr-v2/operator-payments/tariffs/{tariff_id}")
def transporte_v2_operator_tariff_update(
    tariff_id: int,
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    row = _operator_tariff_payload(payload.data)
    updated = (
        _sb(token).table(TBL_TARIFAS_OPERADOR).update(row)
        .eq("id", tariff_id).eq("user_id", uid).eq("perfil_id", pid)
        .execute().data or []
    )
    if not updated:
        raise HTTPException(404, "Tarifa de operador no encontrada.")
    return {"ok": True, "item": updated[0]}


@router.delete("/tr-v2/operator-payments/tariffs/{tariff_id}")
def transporte_v2_operator_tariff_delete(
    tariff_id: int,
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    updated = (
        _sb(token).table(TBL_TARIFAS_OPERADOR)
        .update({"activo": False, "updated_at": _now_iso()})
        .eq("id", tariff_id).eq("user_id", uid).eq("perfil_id", pid)
        .execute().data or []
    )
    if not updated:
        raise HTTPException(404, "Tarifa de operador no encontrada.")
    return {"ok": True}


@router.get("/tr-v2/operator-payments/preview")
def transporte_v2_operator_payments_preview(
    fecha_desde: str = Query(...),
    fecha_hasta: str = Query(...),
    operador_id: int = Query(default=0, ge=0),
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        return _operator_payment_preview(token, uid, pid, fecha_desde, fecha_hasta, operador_id)
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_TARIFAS_OPERADOR), status_code=409)
        raise


@router.get("/tr-v2/operator-payments/history")
def transporte_v2_operator_payments_history(
    fecha_desde: str = Query(default=""),
    fecha_hasta: str = Query(default=""),
    operador_id: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=250),
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    today = datetime.now(ZoneInfo("America/Mexico_City")).date()
    if not fecha_hasta:
        fecha_hasta = today.isoformat()
    if not fecha_desde:
        fecha_desde = (today - timedelta(days=59)).isoformat()
    try:
        start_date = datetime.strptime(fecha_desde, "%Y-%m-%d").date()
        end_date = datetime.strptime(fecha_hasta, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(400, "Las fechas del historial deben usar formato YYYY-MM-DD.") from exc
    if start_date > end_date:
        raise HTTPException(400, "La fecha inicial del historial no puede ser posterior a la final.")
    if (end_date - start_date).days > 366:
        raise HTTPException(400, "Consulta como máximo un año de pagos por búsqueda.")
    sb = _sb(token)
    query = (
        sb.table("tr_liquidaciones").select("*")
        .eq("user_id", uid).eq("perfil_id", pid)
        .order("created_at", desc=True).limit(500)
    )
    if operador_id:
        query = query.eq("chofer_id", operador_id)
    rows = [
        row for row in (query.execute().data or [])
        if _first_text(_parse_json_value(row.get("metadata"), {}).get("tipo")).lower() == "pago_operador"
    ]
    if fecha_desde:
        rows = [row for row in rows if _first_text(row.get("periodo_fin"), row.get("created_at"))[:10] >= fecha_desde]
    if fecha_hasta:
        rows = [row for row in rows if _first_text(row.get("periodo_inicio"), row.get("created_at"))[:10] <= fecha_hasta]
    rows = rows[:limit]
    operator_ids = {int(row.get("chofer_id") or 0) for row in rows if row.get("chofer_id")}
    operators = _operator_payment_catalog_map(sb, TBL_OPERADORES, operator_ids, uid, pid)
    liquidation_ids = [int(row["id"]) for row in rows if row.get("id")]
    item_rows = []
    if liquidation_ids:
        item_rows = (
            sb.table("tr_liquidacion_items").select("liquidacion_id,viaje_id,litros,kilos,subtotal,gastos,total,metadata")
            .eq("user_id", uid).eq("perfil_id", pid).in_("liquidacion_id", liquidation_ids)
            .execute().data or []
        )
    grouped_items: dict[int, list[dict[str, Any]]] = {}
    for item in item_rows:
        grouped_items.setdefault(int(item.get("liquidacion_id") or 0), []).append(item)
    history = []
    for row in rows:
        liquidation_id = int(row.get("id") or 0)
        metadata = _parse_json_value(row.get("metadata"), {})
        details = grouped_items.get(liquidation_id, [])
        history.append({
            "id": liquidation_id,
            "operador_id": int(row.get("chofer_id") or 0),
            "operador": _first_text(operators.get(int(row.get("chofer_id") or 0), {}).get("nombre"), f"Operador #{row.get('chofer_id')}"),
            "fecha_desde": _first_text(row.get("periodo_inicio"))[:10],
            "fecha_hasta": _first_text(row.get("periodo_fin"))[:10],
            "generado_en": row.get("created_at"),
            "pagado_en": row.get("paid_at") or row.get("created_at"),
            "status": "pagada",
            "viajes": len(details) or int(metadata.get("viajes") or 0),
            "comisiones": _num(metadata.get("total_comisiones") or row.get("subtotal")),
            "pago_banco": _num(metadata.get("pago_banco")),
            "infonavit": _num(metadata.get("descuento_infonavit") or row.get("descuentos")),
            "gastos": _num(row.get("gastos")),
            "pago_efectivo": _num(metadata.get("pago_efectivo")),
            "total": _num(row.get("total")),
        })
    return {"ok": True, "items": history}


@router.post("/tr-v2/operator-payments/generate")
def transporte_v2_operator_payment_generate(
    payload: TransporteV2SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    operator_id = int(payload.data.get("operador_id") or 0)
    if operator_id <= 0:
        raise HTTPException(400, "Selecciona un operador para generar su liquidación.")
    start = _first_text(payload.data.get("fecha_desde"))
    end = _first_text(payload.data.get("fecha_hasta"))
    preview = _operator_payment_preview(token, uid, pid, start, end, operator_id)
    items = [item for item in preview["items"] if not item["ya_liquidado"]]
    if not items:
        raise HTTPException(404, "No hay viajes pendientes de liquidar para ese operador y periodo.")
    missing = [item for item in items if item["sin_tarifa"]]
    if missing:
        routes = sorted({item["ruta"] for item in missing})
        raise HTTPException(400, f"Configura la tarifa de operador para: {', '.join(routes)}.")
    total = round(sum(item["total"] for item in items), 2)
    bank_payment = round(max(0, _num(payload.data.get("pago_banco"))), 2)
    infonavit = round(max(0, _num(payload.data.get("descuento_infonavit"))), 2)
    valid_trip_ids = {int(item["viaje_id"]) for item in items}
    expenses_by_trip: dict[int, dict[str, Any]] = {}
    raw_expenses = payload.data.get("gastos_por_viaje") if isinstance(payload.data.get("gastos_por_viaje"), list) else []
    for expense in raw_expenses:
        if not isinstance(expense, dict):
            continue
        trip_id = int(expense.get("viaje_id") or 0)
        if trip_id not in valid_trip_ids:
            continue
        expenses_by_trip[trip_id] = {
            "monto": round(max(0, _num(expense.get("monto"))), 2),
            "descripcion": _first_text(expense.get("descripcion")),
        }
    expenses = round(sum(expense["monto"] for expense in expenses_by_trip.values()), 2)
    cash_payment = round(total - bank_payment - infonavit + expenses, 2)
    if bank_payment + infonavit > total + expenses:
        raise HTTPException(400, "El pago por banco y el descuento INFONAVIT superan las comisiones más gastos.")
    sb = _sb(token)
    liquidation = {
        "user_id": uid,
        "perfil_id": pid,
        "chofer_id": operator_id,
        "periodo": f"{start}/{end}",
        "periodo_inicio": f"{start}T00:00:00+00:00",
        "periodo_fin": f"{end}T23:59:59+00:00",
        "subtotal": total,
        "iva": 0,
        "retencion": 0,
        "gastos": expenses,
        "anticipos": 0,
        "comision_extra": 0,
        "descuentos": infonavit,
        "total": round(total + expenses - infonavit, 2),
        "status": "pagada",
        "paid_at": _now_iso(),
        "notas": _first_text(payload.data.get("notas")),
        "metadata": {
            "tipo": "pago_operador", "viajes": len(items), "calculo_congelado": True,
            "total_comisiones": total, "pago_banco": bank_payment, "descuento_infonavit": infonavit,
            "pago_efectivo": cash_payment, "gastos_por_viaje": [
                {"viaje_id": trip_id, **expense} for trip_id, expense in expenses_by_trip.items()
            ],
        },
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    created = sb.table("tr_liquidaciones").insert(liquidation).execute().data or []
    if not created:
        raise HTTPException(500, "No se pudo crear la liquidación del operador.")
    liquidation_id = int(created[0]["id"])
    db_items = [{
        "user_id": uid,
        "perfil_id": pid,
        "liquidacion_id": liquidation_id,
        "viaje_id": item["viaje_id"],
        "concepto": f"{item['ruta']} · {item['modalidad']}",
        "litros": item["litros"],
        "kilos": item["kilos"],
        "tarifa": item["tarifa"],
        "subtotal": item["total"],
        "iva": 0,
        "retencion": 0,
        "gastos": expenses_by_trip.get(int(item["viaje_id"]), {}).get("monto", 0),
        "total": round(item["total"] + expenses_by_trip.get(int(item["viaje_id"]), {}).get("monto", 0), 2),
        "metadata": {**item, "gasto_descripcion": expenses_by_trip.get(int(item["viaje_id"]), {}).get("descripcion", "")},
    } for item in items]
    sb.table("tr_liquidacion_items").insert(db_items).execute()
    trip_ids = [item["viaje_id"] for item in items]
    try:
        sb.table(TBL_VIAJES).update({"liquidacion_status": "emitida"}).eq("user_id", uid).eq("perfil_id", pid).in_("id", trip_ids).execute()
    except Exception as exc:
        logger.info("No se pudo actualizar liquidacion_status de viajes %s: %s", trip_ids, exc)
    return {"ok": True, "liquidacion_id": liquidation_id, "viajes": len(items), "total": liquidation["total"], "pago_efectivo": cash_payment}


@router.get("/tr-v2/operator-payments/export.xlsx")
def transporte_v2_operator_payments_export(
    fecha_desde: str = Query(...),
    fecha_hasta: str = Query(...),
    operador_id: int = Query(default=0, ge=0),
    pago_banco: float = Query(default=0, ge=0),
    descuento_infonavit: float = Query(default=0, ge=0),
    gastos: float = Query(default=0, ge=0),
    gastos_json: str = Query(default=""),
    bases_json: str = Query(default=""),
    incluir_pagados: bool = Query(default=False),
    liquidacion_id: int = Query(default=0, ge=0),
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    historical_liquidation: dict[str, Any] = {}
    if liquidacion_id:
        sb = _sb(token)
        liquidation_rows = (
            sb.table("tr_liquidaciones").select("*").eq("id", liquidacion_id)
            .eq("user_id", uid).eq("perfil_id", pid).limit(1).execute().data or []
        )
        if not liquidation_rows:
            raise HTTPException(404, "Pago de operador no encontrado.")
        historical_liquidation = liquidation_rows[0]
        operator_id = int(historical_liquidation.get("chofer_id") or 0)
        stored_items = (
            sb.table("tr_liquidacion_items").select("*").eq("liquidacion_id", liquidacion_id)
            .eq("user_id", uid).eq("perfil_id", pid).order("id").execute().data or []
        )
        operator_map = _operator_payment_catalog_map(sb, TBL_OPERADORES, {operator_id}, uid, pid)
        operator_name = _first_text(operator_map.get(operator_id, {}).get("nombre"), f"Operador #{operator_id}")
        preview_items = []
        for stored in stored_items:
            metadata = _parse_json_value(stored.get("metadata"), {})
            preview_items.append({
                **metadata,
                "viaje_id": int(stored.get("viaje_id") or 0),
                "operador_id": operator_id,
                "operador": operator_name,
                "total": _num(stored.get("subtotal")),
                "litros": _num(stored.get("litros")),
                "kilos": _num(stored.get("kilos")),
                "gasto": _num(stored.get("gastos")),
                "gasto_descripcion": _first_text(metadata.get("gasto_descripcion")),
                "ya_liquidado": False,
            })
        preview = {"items": preview_items}
        liquidation_meta = _parse_json_value(historical_liquidation.get("metadata"), {})
        pago_banco = _num(liquidation_meta.get("pago_banco"))
        descuento_infonavit = _num(liquidation_meta.get("descuento_infonavit") or historical_liquidation.get("descuentos"))
    else:
        preview = _operator_payment_preview(token, uid, pid, fecha_desde, fecha_hasta, operador_id)
    export_expenses: dict[int, dict[str, Any]] = {}
    export_bases: dict[int, dict[str, float]] = {}
    try:
        raw_export_expenses = json.loads(gastos_json) if gastos_json else []
        if isinstance(raw_export_expenses, list):
            for expense in raw_export_expenses:
                if not isinstance(expense, dict):
                    continue
                trip_id = int(expense.get("viaje_id") or 0)
                if trip_id:
                    export_expenses[trip_id] = {"monto": round(max(0, _num(expense.get("monto"))), 2), "descripcion": _first_text(expense.get("descripcion"))}
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(400, "Los gastos por viaje no tienen un formato válido.")
    try:
        raw_export_bases = json.loads(bases_json) if bases_json else {}
        if isinstance(raw_export_bases, dict):
            for operator_key, base in raw_export_bases.items():
                if not isinstance(base, dict):
                    continue
                operator_key_int = int(operator_key or 0)
                if operator_key_int:
                    export_bases[operator_key_int] = {
                        "banco": round(max(0, _num(base.get("banco"))), 2),
                        "infonavit": round(max(0, _num(base.get("infonavit"))), 2),
                    }
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(400, "Las bases de nómina no tienen un formato válido.")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Prenómina operadores"
        sheet.sheet_view.showGridLines = False
        groups: dict[int, dict[str, Any]] = {}
        for item in preview["items"]:
            if item["ya_liquidado"] and not incluir_pagados:
                continue
            group = groups.setdefault(item["operador_id"], {"name": item["operador"], "items": []})
            group["items"].append(item)
        burgundy = "7A1E2C"
        blue = "2F80C9"
        pale = "F7F3EE"
        gold = "F4E66A"
        line = Side(style="thin", color="D8CFC4")
        headers = ["FECHA VIAJE", "FLETE", "FOLIO FACT CARGA", "ORIGEN", "DESTINO", "PRODUCTO", "LITROS", "KG", "KM REC", "COMISIÓN O TARIFA", "DESCRIPCIÓN DE GASTOS X VIAJE", "GASTO"]
        row_cursor = 1
        for group_index, group in enumerate(groups.values()):
            items = group["items"]
            title_row = row_cursor
            sheet.merge_cells(start_row=title_row, start_column=1, end_row=title_row, end_column=12)
            title = sheet.cell(title_row, 1, f"PRENÓMINA DE OPERADORES · {fecha_desde} AL {fecha_hasta}")
            title.fill = PatternFill("solid", fgColor=burgundy)
            title.font = Font(color="FFFFFF", bold=True, size=13)
            title.alignment = Alignment(vertical="center")
            sheet.row_dimensions[title_row].height = 28
            operator_row = title_row + 1
            sheet.merge_cells(start_row=operator_row, start_column=1, end_row=operator_row, end_column=12)
            operator_cell = sheet.cell(operator_row, 1, f"OPERADOR: {group['name'].upper()}")
            operator_cell.fill = PatternFill("solid", fgColor="E9F2FB")
            operator_cell.font = Font(color="173A5E", bold=True, size=15)
            operator_cell.alignment = Alignment(vertical="center")
            operator_cell.border = Border(bottom=Side(style="medium", color=blue))
            sheet.row_dimensions[operator_row].height = 30
            header_row = operator_row + 1
            for column, label in enumerate(headers, start=1):
                cell = sheet.cell(header_row, column, label)
                cell.fill = PatternFill("solid", fgColor=blue)
                cell.font = Font(bold=True, color="FFFFFF", size=10)
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                cell.border = Border(bottom=line)
            sheet.row_dimensions[header_row].height = 31
            first_trip_row = header_row + 1
            for trip_number, item in enumerate(items, start=1):
                row_number = first_trip_row + trip_number - 1
                expense = export_expenses.get(int(item.get("viaje_id") or 0), {"monto": item.get("gasto", 0), "descripcion": item.get("gasto_descripcion", "")})
                trip_expense = expense.get("monto") or None
                values = [
                    item["fecha"], trip_number, item.get("folio"), item.get("origen"), item.get("destino"), item.get("producto"),
                    item.get("litros"), item.get("kilos"), item.get("kilometros"), item.get("total"),
                    expense.get("descripcion", "") if trip_expense or expense.get("descripcion") else "", trip_expense,
                ]
                for column, value in enumerate(values, start=1):
                    cell = sheet.cell(row_number, column, value)
                    cell.border = Border(bottom=line)
                    cell.alignment = Alignment(vertical="center", wrap_text=column in {3, 4, 5, 11})
                sheet.cell(row_number, 1).number_format = "dd/mm/yyyy"
                for column in (7, 8, 9):
                    sheet.cell(row_number, column).number_format = "#,##0.00"
                for column in (10, 12):
                    sheet.cell(row_number, column).number_format = '$#,##0.00'
                sheet.row_dimensions[row_number].height = 24
            last_trip_row = first_trip_row + len(items) - 1
            summary_start = last_trip_row + 2
            configured_base = export_bases.get(int(items[0].get("operador_id") or 0), {}) if items else {}
            bank = round(pago_banco, 2) if operador_id else _num(configured_base.get("banco"))
            discount = round(descuento_infonavit, 2) if operador_id else _num(configured_base.get("infonavit"))
            summary_rows = [
                ("TOTAL COMISIONES", f"=SUM(J{first_trip_row}:J{last_trip_row})"),
                ("PAGO POR BANCO", bank),
                ("INFONAVIT", discount),
                ("DIFERENCIA DE NÓMINA", f"=J{summary_start}-J{summary_start + 1}-J{summary_start + 2}"),
                ("GASTOS", f"=SUM(L{first_trip_row}:L{last_trip_row})"),
                ("PAGO EN EFECTIVO", f"=J{summary_start + 3}+J{summary_start + 4}"),
            ]
            for offset, (label, value) in enumerate(summary_rows):
                row_number = summary_start + offset
                label_cell = sheet.cell(row_number, 9, label)
                value_cell = sheet.cell(row_number, 10)
                label_cell.font = Font(bold=True, color=blue if label != "INFONAVIT" else "D90000")
                label_cell.alignment = Alignment(horizontal="right")
                value_cell.value = value
                value_cell.number_format = '$#,##0.00'
                value_cell.font = Font(bold=label in {"TOTAL COMISIONES", "PAGO EN EFECTIVO"})
                label_cell.border = value_cell.border = Border(bottom=line)
                if label == "PAGO EN EFECTIVO":
                    label_cell.fill = value_cell.fill = PatternFill("solid", fgColor=gold)
            row_cursor = summary_start + len(summary_rows) + 3
        widths = [13, 9, 21, 19, 22, 15, 14, 13, 24, 19, 42, 14]
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.freeze_panes = "A3"
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.fitToWidth = 1
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.print_options.horizontalCentered = True
        output = io.BytesIO()
        workbook.save(output)
    except Exception as exc:
        raise HTTPException(500, f"No se pudo generar el Excel de pago a operadores: {exc}") from exc
    filename = f"pago_operadores_{fecha_desde}_{fecha_hasta}.xlsx"
    return Response(
        content=output.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/tr-v2/admin/permisos-rfc")
async def transporte_v2_permisos_rfc_list(
    authorization: str = Header(default=""),
    perfil_id: Optional[int] = Query(default=None),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    try:
        q = _sb(token).table(TBL_PROVEEDORES).select("*").eq("user_id", uid).order("created_at", desc=True)
        if pid:
            q = q.eq("perfil_id", pid)
        rows = q.limit(200).execute().data or []
        return {"ok": True, "items": [_normalize_permiso_row(row) for row in rows], "table": TBL_PROVEEDORES}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_PROVEEDORES), status_code=409)
        raise HTTPException(500, f"No se pudieron cargar permisos/RFC Transporte: {exc}")


@router.post("/tr-v2/admin/permisos-rfc")
async def transporte_v2_permisos_rfc_create(
    payload: TransporteV2PermisoPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para guardar permisos/RFC.")
    settings = _load_settings(token, uid, pid)
    row = _permiso_payload(payload.data, settings)
    row.update({"user_id": uid, "perfil_id": pid, "created_at": _now_iso(), "updated_at": _now_iso()})
    try:
        inserted = _sb(token).table(TBL_PROVEEDORES).insert(row).execute().data or []
        item = inserted[0] if inserted else row
        _audit(uid, token, pid, TBL_PROVEEDORES, item.get("id"), "crear_permiso_rfc", {"rfc": row.get("rfc")})
        return {"ok": True, "item": _normalize_permiso_row(item)}
    except Exception as exc:
        if _missing_column_from_error(exc) in {"tipo", "producto", "permiso_cre", "permiso_almacenamiento_terminal"}:
            return _migration_pending_response()
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_PROVEEDORES), status_code=409)
        raise HTTPException(500, f"No se pudo guardar permiso/RFC Transporte: {exc}")


@router.put("/tr-v2/admin/permisos-rfc/{item_id}/composicion-gas-lp")
async def transporte_v2_guardar_composicion_gas_lp(
    item_id: int,
    payload: TransporteV2PermisoPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    sb = _sb(token)
    rows = (sb.table(TBL_PROVEEDORES).select("*").eq("id", item_id)
            .eq("user_id", uid).eq("perfil_id", pid).eq("activo", True).limit(1).execute().data or [])
    if not rows:
        raise HTTPException(404, "Permiso activo no encontrado en esta empresa.")
    item = _normalize_permiso_row(rows[0])
    modalidad, _, _ = _covol_permit_identity(item["permiso_cre"])
    if modalidad not in {"PER48", "PER51"} or _producto_permiso_family(item["producto"]) != "gas_lp":
        raise HTTPException(400, "La composición corresponde exclusivamente a permisos de Gas LP.")
    try:
        metadata = save_composition(item["metadata"], payload.data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    query = (sb.table(TBL_PROVEEDORES).update({"metadata": metadata, "updated_at": _now_iso()})
             .eq("id", item_id).eq("user_id", uid).eq("perfil_id", pid).eq("activo", True))
    if rows[0].get("updated_at"):
        query = query.eq("updated_at", rows[0]["updated_at"])
    updated = query.execute().data or []
    if not updated:
        raise HTTPException(409, "El permiso cambió. Recarga y vuelve a guardar.")
    _audit(uid, token, pid, TBL_PROVEEDORES, item_id, "composicion_gas_lp",
           {"desde": payload.data.get("desde"), "hasta": payload.data.get("hasta"),
            "dictamen": payload.data.get("dictamen"), "anterior": item["metadata"].get(LPG_COMPOSITION_KEY),
            "nueva": metadata.get(LPG_COMPOSITION_KEY)})
    return {"ok": True, "item": _normalize_permiso_row(updated[0])}


@router.patch("/tr-v2/admin/permisos-rfc/{item_id}")
async def transporte_v2_permisos_rfc_update(
    item_id: int,
    payload: TransporteV2PermisoPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    if not pid:
        raise HTTPException(400, "perfil_id requerido para actualizar permisos/RFC.")
    settings = _load_settings(token, uid, pid)
    row = _permiso_payload(payload.data, settings)
    row["updated_at"] = _now_iso()
    try:
        existing = (_sb(token).table(TBL_PROVEEDORES).select("*").eq("id", item_id)
                    .eq("user_id", uid).eq("perfil_id", pid).limit(1).execute().data or [])
        if not existing:
            raise HTTPException(404, "Permiso/RFC no encontrado para este perfil.")
        previous = _normalize_permiso_row(existing[0])
        old_meta = dict(previous["metadata"] or {})
        if (_normalize_permiso_value(previous["permiso_cre"]) != _normalize_permiso_value(row["permiso_cre"])
                or previous["rfc"] != row["rfc"] or _producto_permiso_family(row["producto"]) != "gas_lp"):
            old_meta.pop(LPG_COMPOSITION_KEY, None)
        row["metadata"] = {**old_meta, **row["metadata"]}
        updated = (
            _sb(token)
            .table(TBL_PROVEEDORES)
            .update(row)
            .eq("id", item_id)
            .eq("user_id", uid)
            .eq("perfil_id", pid)
            .execute()
            .data
            or []
        )
        if not updated:
            raise HTTPException(404, "Permiso/RFC no encontrado para este perfil.")
        _audit(uid, token, pid, TBL_PROVEEDORES, item_id, "actualizar_permiso_rfc", {"rfc": row.get("rfc")})
        return {"ok": True, "item": _normalize_permiso_row(updated[0])}
    except HTTPException:
        raise
    except Exception as exc:
        if _missing_column_from_error(exc) in {"tipo", "producto", "permiso_cre", "permiso_almacenamiento_terminal"}:
            return _migration_pending_response()
        if _is_missing_table_error(exc):
            return JSONResponse(_missing_schema_payload(TBL_PROVEEDORES), status_code=409)
        raise HTTPException(500, f"No se pudo actualizar permiso/RFC Transporte: {exc}")


@router.post("/tr-v2/admin/permisos-rfc/{item_id}/desactivar")
async def transporte_v2_permisos_rfc_deactivate(
    item_id: int,
    payload: TransporteV2PermisoPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    updated = _update_catalog_row(token, TBL_PROVEEDORES, {"activo": False, "updated_at": _now_iso()}, item_id, uid, pid)
    if not updated:
        raise HTTPException(404, "Permiso/RFC no encontrado para este perfil.")
    return {"ok": True, "item": _normalize_permiso_row(updated[0])}


@router.post("/tr-v2/admin/permisos-rfc/{item_id}/eliminar")
async def transporte_v2_permisos_rfc_delete(
    item_id: int,
    payload: TransporteV2PermisoPayload,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    query = _sb(token).table(TBL_PROVEEDORES).delete().eq("id", item_id).eq("user_id", uid)
    if pid:
        query = query.eq("perfil_id", pid)
    deleted = query.execute().data or []
    if not deleted:
        raise HTTPException(404, "Permiso/RFC no encontrado para este perfil.")
    item = _normalize_permiso_row(deleted[0])
    _audit(uid, token, pid, TBL_PROVEEDORES, item_id, "eliminar_permiso_rfc", {"rfc": item.get("rfc"), "tipo": item.get("tipo")})
    return {"ok": True, "item": item}


@router.patch("/tr-v2/catalogos/{catalogo}/{item_id}")
async def transporte_v2_actualizar_catalogo(
    catalogo: str,
    item_id: int,
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _update_catalog_item(token, uid, pid, catalogo, item_id, payload.data)


@router.post("/tr-v2/catalogos/{catalogo}/{item_id}/desactivar")
async def transporte_v2_desactivar_catalogo(
    catalogo: str,
    item_id: int,
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _deactivate_catalog_item(token, uid, pid, catalogo, item_id)


@router.post("/tr-v2/catalogos/{catalogo}/{item_id}/eliminar")
async def transporte_v2_eliminar_catalogo(
    catalogo: str,
    item_id: int,
    payload: TransporteV2CatalogoCreate,
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    uid, token = _auth(authorization)
    pid = _profile_id(payload.perfil_id, x_perfil_id)
    _require_profile_if_present(uid, token, pid)
    return _delete_catalog_item(token, uid, pid, catalogo, item_id)
