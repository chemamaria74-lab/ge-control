# routes/settings.py
# API para leer y guardar la configuración SAT persistente.
# Almacenamiento primario: Supabase (tabla zc_settings, columna data JSONB).
# Fallback local: config/settings.json (para desarrollo sin red).
# v2: soporte multi-empresa via header X-Perfil-Id.

import json
import os
import logging
from datetime import date
from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, TypeAdapter, field_validator
from typing import Optional, Any

from routes.auth import obtener_acceso_modulo, verify_token
from services.database import log_settings_audit

logger = logging.getLogger(__name__)
router = APIRouter()

SETTINGS_FILE = os.path.join(os.path.dirname(__file__), "..", "config", "settings.json")
LOCAL_SETTINGS_FALLBACK = (os.environ.get("GAS_LP_LOCAL_SETTINGS_FALLBACK") or "").strip().lower() in {"1", "true", "yes", "on", "si", "sí"}

DEFAULT_SETTINGS = {
    "RfcContribuyente":      "",
    "RfcRepresentanteLegal": "",
    "RfcProveedor":          "",
    "NumPermiso":            "",
    "PermisoAlmYDist":       "",
    "ClaveInstalacion":      "",
    "DescripcionInstalacion":"",
    "CodigoPostal":          "",
    "RegimenFiscal":         "601",
    "DomicilioFiscalCalle":  "",
    "DomicilioFiscalReferencia": "",
    "FiscalMunicipio":       "",
    "FiscalEstado":          "",
    "FiscalPais":            "México",
    "NumeroTanques":         1,
    "NumeroDispensarios":    0,
    "Caracter":              "permisionario",
    "ModalidadPermiso":      "PER40",
    "FactorDeConversionKgALitros": 0.542,
    "PdfLogoDataUrl":       "",
    # Destinatarios predeterminados del PDF/XML generado por traspasos.
    # Se guarda por empresa/perfil en zc_settings.data (Supabase).
    "transfer_email":       "",
    # Configuración Avanzada
    "adv_tanques":         None,
    "adv_medicion":        None,
    "adv_geolocalizacion": None,
    "adv_dictamen":        None,
    "adv_composicion_pr12": None,
}


def _parse_perfil_id(raw: str) -> Optional[int]:
    """Extrae el perfil_id entero del header X-Perfil-Id. None si inválido."""
    try:
        v = int((raw or "").strip())
        return v if v > 0 else None
    except (ValueError, TypeError):
        return None


def _auth(authorization: str) -> tuple[str, str]:
    """Extrae y valida el JWT; retorna user_id o lanza 401."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "No autenticado.")
    token = authorization[7:]
    uid = verify_token(token)
    if not uid:
        raise HTTPException(401, "Token inválido o expirado.")
    return uid, token


def _deny_assistant_config(user_id: str, token: str) -> None:
    role = (obtener_acceso_modulo(user_id, "gas_lp", access_token=token).get("role") or "user").lower()
    if role in {"asistente_facturacion", "asistente_operativo", "planta", "solo_lectura"}:
        raise HTTPException(403, "El rol Asistente de facturación no puede modificar configuración.")


def _require_perfil_id(raw: str) -> int:
    perfil_id = _parse_perfil_id(raw)
    if not perfil_id:
        raise HTTPException(400, "Selecciona una empresa activa antes de consultar configuración.")
    return perfil_id


def _require_active_profile(user_id: str, perfil_id: int) -> None:
    try:
        from supabase_config import get_supabase_admin
        rows = (
            get_supabase_admin()
            .table("perfiles_empresa")
            .select("id")
            .eq("id", perfil_id)
            .eq("user_id", user_id)
            .eq("activo", True)
            .limit(1)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.warning("settings profile check failed: user=%s perfil=%s err=%s", user_id, perfil_id, exc)
        raise HTTPException(500, "No se pudo validar la empresa activa.") from exc
    if not rows:
        raise HTTPException(403, "La empresa seleccionada no pertenece a tu usuario o está inactiva.")


def _supabase_load(user_id: str, perfil_id: Optional[int] = None) -> Optional[dict]:
    """
    Lee settings desde Supabase para el par exacto (user_id, perfil_id).
    NUNCA hace fallback al perfil global — cada perfil es completamente independiente.
    Retorna None si no hay fila (señal de fallo o perfil nuevo sin config aún).
    """
    try:
        from supabase_config import get_supabase_admin
        sb = get_supabase_admin()
        q = sb.table("zc_settings").select("data").eq("user_id", user_id)
        if perfil_id:
            q = q.eq("perfil_id", perfil_id)
        else:
            q = q.is_("perfil_id", "null")
        rows = q.limit(1).execute()
        if rows.data:
            stored = rows.data[0].get("data") or {}
            return {**DEFAULT_SETTINGS, **stored}
        # Sin fila para este perfil → retornar defaults limpios (perfil nuevo)
        if perfil_id:
            logger.info("settings: no hay fila para perfil_id=%s — devolviendo defaults vacíos", perfil_id)
            return DEFAULT_SETTINGS.copy()
        return None  # sin perfil_id y sin fila → fallo real
    except Exception as e:
        logger.warning("Supabase settings load: %s", e)
        return None


def _supabase_save(user_id: str, data: dict, perfil_id: Optional[int] = None) -> bool:
    """
    Guarda settings usando UPSERT con el constraint (user_id, perfil_id).
    Requiere que zc_settings tenga UNIQUE (user_id, perfil_id) — ver fix_zc_settings_v2.sql
    """
    try:
        from supabase_config import get_supabase_admin
        from datetime import datetime, timezone
        sb      = get_supabase_admin()
        now_iso = datetime.now(timezone.utc).isoformat()

        row = {"user_id": user_id, "data": data, "updated_at": now_iso}
        if perfil_id:
            row["perfil_id"] = perfil_id
            conflict_cols    = "user_id,perfil_id"
        else:
            conflict_cols    = "user_id"

        result = sb.table("zc_settings").upsert(row, on_conflict=conflict_cols).execute()
        ok     = bool(result.data)
        logger.info("_supabase_save: user=%s perfil=%s upsert ok=%s", user_id, perfil_id, ok)
        return ok
    except Exception as e:
        logger.error("_supabase_save FAILED: user=%s perfil=%s error=%s", user_id, perfil_id, e)
        return False


def _file_load(user_id: str) -> dict:
    """Fallback: lee desde config/settings_<user_id>.json (aislado por usuario)."""
    if not LOCAL_SETTINGS_FALLBACK:
        return DEFAULT_SETTINGS.copy()
    path = SETTINGS_FILE.replace(".json", f"_{user_id[:8]}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return {**DEFAULT_SETTINGS, **json.load(f)}
    except (FileNotFoundError, json.JSONDecodeError):
        return DEFAULT_SETTINGS.copy()


def _file_save(user_id: str, data: dict) -> None:
    """Fallback: guarda en config/settings_<user_id>.json."""
    if not LOCAL_SETTINGS_FALLBACK:
        return
    path = SETTINGS_FILE.replace(".json", f"_{user_id[:8]}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({**DEFAULT_SETTINGS, **data}, f, ensure_ascii=False, indent=2)


def _load(user_id: str, perfil_id: Optional[int] = None) -> dict:
    """
    Carga configuración: Supabase primero, JSON local solo si Supabase falla por red.
    Con perfil_id: devuelve defaults vacíos si el perfil no tiene config aún.
    Sin perfil_id: fallback local si no hay conexión.
    """
    result = _supabase_load(user_id, perfil_id)
    if result is not None:
        return result
    # Solo llegar aquí si Supabase lanzó excepción (fallo de red)
    if not perfil_id and LOCAL_SETTINGS_FALLBACK:
        logger.info("Usando fallback local para settings user=%s.", user_id)
        return _file_load(user_id)
    # Con perfil_id y Supabase caído → defaults limpios (no contaminar con otro perfil)
    logger.warning("Supabase caído: devolviendo defaults para perfil=%s", perfil_id)
    return DEFAULT_SETTINGS.copy()


def _save(user_id: str, data: dict, perfil_id: Optional[int] = None) -> None:
    """Guarda en Supabase; el JSON local solo existe si se habilita explicitamente."""
    merged = {**DEFAULT_SETTINGS, **data}
    ok = _supabase_save(user_id, merged, perfil_id)
    _file_save(user_id, merged)
    if not ok:
        if LOCAL_SETTINGS_FALLBACK:
            logger.warning("Settings guardados solo en local (Supabase no disponible).")
        else:
            raise HTTPException(500, "No se pudo guardar configuración en Supabase.")


class SettingsPayload(BaseModel):
    RfcContribuyente:      Optional[str]   = ""
    RfcRepresentanteLegal: Optional[str]   = ""
    RfcProveedor:          Optional[str]   = ""
    NumPermiso:            Optional[str]   = ""
    PermisoAlmYDist:       Optional[str]   = ""
    ClaveInstalacion:      Optional[str]   = ""
    DescripcionInstalacion:Optional[str]   = ""
    CodigoPostal:          Optional[str]   = ""
    RegimenFiscal:         Optional[str]   = "601"
    DomicilioFiscalCalle:  Optional[str]   = ""
    DomicilioFiscalReferencia: Optional[str] = ""
    FiscalMunicipio:       Optional[str]   = ""
    FiscalEstado:          Optional[str]   = ""
    FiscalPais:            Optional[str]   = "México"
    NumeroTanques:         Optional[int]   = 1
    NumeroDispensarios:    Optional[int]   = 0
    Caracter:              Optional[str]   = "permisionario"
    ModalidadPermiso:      Optional[str]   = "PER40"
    FactorDeConversionKgALitros: Optional[float] = 0.542
    PdfLogoDataUrl:        Optional[str]   = ""
    transfer_email:        Optional[str]   = ""
    # Configuración Avanzada — actualizaciones parciales
    adv_tanques:          Optional[Any] = None
    adv_medicion:         Optional[Any] = None
    adv_geolocalizacion:  Optional[Any] = None
    adv_dictamen:         Optional[Any] = None
    adv_composicion_pr12: Optional[Any] = None

    @field_validator("transfer_email")
    @classmethod
    def validate_transfer_email(cls, value: Optional[str]) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        recipients: list[str] = []
        adapter = TypeAdapter(EmailStr)
        for part in raw.split(","):
            email = str(adapter.validate_python(part.strip())).lower()
            if email not in recipients:
                recipients.append(email)
        if len(recipients) > 2:
            raise ValueError("Máximo 2 correos para los CFDI de traspasos.")
        return ", ".join(recipients)


@router.get("/settings", summary="Obtener configuración persistente")
async def get_settings(
    authorization: str = Header(default=""),
    x_perfil_id:   str = Header(default=""),
):
    user_id, _token = _auth(authorization)
    perfil_id = _require_perfil_id(x_perfil_id)
    _require_active_profile(user_id, perfil_id)
    return JSONResponse(content=_load(user_id, perfil_id))


@router.post("/settings", summary="Guardar configuración persistente")
async def save_settings(
    payload:       SettingsPayload,
    authorization: str = Header(default=""),
    x_perfil_id:   str = Header(default=""),
):
    user_id, token = _auth(authorization)
    _deny_assistant_config(user_id, token)
    perfil_id = _require_perfil_id(x_perfil_id)
    _require_active_profile(user_id, perfil_id)
    current   = _load(user_id, perfil_id)

    # exclude_unset=True: solo los campos que el cliente envió explícitamente
    new_data = payload.model_dump(exclude_unset=True)

    # MERGE: empezar con los datos existentes en Supabase y sobreescribir
    # solo los campos que vienen en este request. Esto evita que un guardado
    # parcial (ej: solo adv_tanques) borre el RFC u otros campos.
    merged = {**current, **new_data}

    _save(user_id, merged, perfil_id)

    if current.get("FactorDeConversionKgALitros") != merged.get("FactorDeConversionKgALitros"):
        log_settings_audit(
            user_id,
            "FactorDeConversionKgALitros",
            current.get("FactorDeConversionKgALitros"),
            merged.get("FactorDeConversionKgALitros"),
        )

    logger.info("Settings guardados: user=%s perfil=%s keys=%s",
                user_id, perfil_id, list(new_data.keys()))
    saved = _load(user_id, perfil_id)
    # No confirmar un guardado si una lectura posterior devuelve otra fila o
    # datos anteriores. Esto es especialmente importante para transfer_email:
    # la UI usa esta respuesta como fuente canónica y, de otro modo, podría
    # mostrar “Guardado” aunque al recargar reapareciera el valor previo.
    for key, expected in new_data.items():
        if saved.get(key) != expected:
            logger.error(
                "Settings verification FAILED: user=%s perfil=%s key=%s expected=%r actual=%r",
                user_id, perfil_id, key, expected, saved.get(key),
            )
            raise HTTPException(500, "La configuración no quedó guardada. Intenta nuevamente.")
    return JSONResponse(content={
        "success":   True,
        "perfil_id": perfil_id,
        "settings":  saved,
    })


@router.post("/settings/precios-gas-lp")
def preview_weekly_gas_lp_prices(
    archivo: UploadFile = File(...),
    publicar: bool = Form(False),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    from pypdf.errors import PdfReadError
    from services.gas_lp_weekly_prices import calculate_weekly_prices, publish_sales_week
    from supabase_config import get_supabase_admin

    user_id, token = _auth(authorization)
    _deny_assistant_config(user_id, token)
    perfil_id = _require_perfil_id(x_perfil_id)
    _require_active_profile(user_id, perfil_id)
    limit = 8 * 1024 * 1024
    content = archivo.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, "El PDF supera el límite de 8 MB.")
    if not content.startswith(b"%PDF-"):
        raise HTTPException(422, "Selecciona un archivo PDF válido.")
    try:
        result = calculate_weekly_prices(content)
        if publicar is True:
            result["publicado"] = publish_sales_week(get_supabase_admin(), user_id, perfil_id, result)
        return result
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except PdfReadError as exc:
        raise HTTPException(422, "No se pudo leer el PDF. Descarga de nuevo el archivo de la CNE.") from exc


@router.post("/settings/precios-gas-lp/cne")
def preview_cne_weekly_gas_lp_prices(
    fecha: date = Form(...),
    publicar: bool = Form(False),
    authorization: str = Header(default=""),
    x_perfil_id: str = Header(default=""),
):
    import httpx
    from pypdf.errors import PdfReadError
    from services.gas_lp_weekly_prices import fetch_weekly_prices, publish_sales_week
    from supabase_config import get_supabase_admin

    user_id, token = _auth(authorization)
    _deny_assistant_config(user_id, token)
    perfil_id = _require_perfil_id(x_perfil_id)
    _require_active_profile(user_id, perfil_id)
    try:
        result = fetch_weekly_prices(fecha)
        if publicar is True:
            result["publicado"] = publish_sales_week(get_supabase_admin(), user_id, perfil_id, result)
        return result
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "No se pudo consultar la CNE. Intenta de nuevo o carga el PDF.") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except PdfReadError as exc:
        raise HTTPException(422, "No se pudo leer el PDF publicado por la CNE.") from exc


class SalesZonesPayload(BaseModel):
    municipios: list[str]


@router.get("/settings/precios-gas-lp/zonas")
def read_sales_zones(authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    from services.gas_lp_weekly_prices import sales_zone_catalog, sales_zones
    from supabase_config import get_supabase_admin
    uid, token = _auth(authorization)
    _deny_assistant_config(uid, token)
    perfil = _require_perfil_id(x_perfil_id)
    _require_active_profile(uid, perfil)
    sb = get_supabase_admin()
    config = (sb.table("gas_lp_zonas_venta").select("municipios,auto_publicar,auto_ultima_consulta,auto_semana,auto_estado,auto_detalle")
              .eq("user_id",uid).eq("perfil_id",perfil).limit(1).execute().data or [{}])[0]
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("America/Mexico_City")).date()
    start = today - timedelta(days=(today.weekday()+1)%7)
    weeks = (sb.table("gas_lp_precios_venta_semana").select("inicio,fin,modo_publicacion,published_at,fuente_url")
             .eq("user_id",uid).eq("perfil_id",perfil).gte("inicio",str(start)).lte("inicio",str(start+timedelta(days=7)))
             .order("inicio").execute().data or [])
    return {"catalogo": sales_zone_catalog(), "municipios": config.get("municipios", []),
            "auto": {k:v for k,v in config.items() if k.startswith("auto_")}, "publicaciones":weeks,
            "semana_actual":str(start)}


@router.put("/settings/precios-gas-lp/zonas")
def save_sales_zones(payload: SalesZonesPayload, authorization: str = Header(default=""), x_perfil_id: str = Header(default="")):
    from services.gas_lp_weekly_prices import sales_zone_catalog
    from supabase_config import get_supabase_admin
    uid, token = _auth(authorization)
    _deny_assistant_config(uid, token)
    perfil = _require_perfil_id(x_perfil_id)
    _require_active_profile(uid, perfil)
    allowed = {r["municipio"] for r in sales_zone_catalog()}
    zones = sorted(set(payload.municipios))
    if not set(zones) <= allowed:
        raise HTTPException(400, "Selecciona municipios del catálogo disponible.")
    saved = get_supabase_admin().table("gas_lp_zonas_venta").upsert(
        {"user_id": uid, "perfil_id": perfil, "municipios": zones, **({"auto_publicar":False} if not zones else {})},
        on_conflict="user_id,perfil_id").execute().data or []
    if not saved:
        raise HTTPException(500, "No se pudieron guardar las zonas.")
    return {"municipios": zones}

    

class WeeklyAutoPayload(BaseModel):
    activo: bool


@router.put("/settings/precios-gas-lp/automatizacion")
def set_weekly_auto(payload: WeeklyAutoPayload, authorization: str=Header(default=""), x_perfil_id: str=Header(default="")):
    from supabase_config import get_supabase_admin
    from services.gas_lp_weekly_prices import sales_zones
    uid, token = _auth(authorization)
    _deny_assistant_config(uid, token)
    perfil = _require_perfil_id(x_perfil_id)
    _require_active_profile(uid, perfil)
    sb = get_supabase_admin()
    if payload.activo and not sales_zones(sb,uid,perfil):
        raise HTTPException(400,"Guarda al menos un municipio antes de activar la consulta.")
    row = {"user_id":uid,"perfil_id":perfil,"auto_publicar":payload.activo}
    if payload.activo:
        row.update({"auto_ultima_consulta":None,"auto_estado":None,"auto_detalle":None})
    saved = sb.table("gas_lp_zonas_venta").upsert(row,on_conflict="user_id,perfil_id").execute().data or []
    if not saved:
        raise HTTPException(500,"No se pudo guardar la automatización.")
    return {"activo":payload.activo}
