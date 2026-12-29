"""Publish verified CNE weekly prices for explicitly opted-in companies."""
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from services.gas_lp_weekly_prices import _price_period, fetch_weekly_prices

logger = logging.getLogger(__name__)
TZ = ZoneInfo("America/Mexico_City")


def target_week(now: datetime):
    local = now.astimezone(TZ)
    sunday = local.date() - timedelta(days=(local.weekday() + 1) % 7)
    if local.weekday() == 5 and local.hour >= 10:
        sunday += timedelta(days=7)
    return sunday


def run_weekly_price_sync(sb=None, *, now=None, fetcher=None):
    if sb is None:
        from supabase_config import get_supabase_admin
        sb = get_supabase_admin()
    now = now or datetime.now(TZ)
    start = target_week(now)
    key = str(start)
    claims = sb.rpc("gas_lp_auto_precios_claim", {"p_inicio": key}).execute().data or []
    if not claims:
        return []
    try:
        result = (fetcher or fetch_weekly_prices)(start)
        if _price_period(result["vigencia"]) != (start, start + timedelta(days=6)) or not result.get("fuente_url"):
            raise ValueError("La vigencia oficial no coincide con la semana solicitada.")
    except Exception as exc:
        if isinstance(exc, LookupError):
            state, detail = "pendiente_cne", "No se encontró el PDF oficial de esa semana. Se reintentará; no se arrastran precios sin verificar."
        elif isinstance(exc, httpx.HTTPError):
            state, detail = "error_conexion", "No se pudo consultar CNE. Se reintentará automáticamente."
        else:
            state, detail = "error_validacion", "El archivo oficial no pudo validarse. Se reintentará o puede publicarse manualmente."
        logger.warning("CNE %s: %s", state, exc)
        for item in claims:
            sb.table("gas_lp_zonas_venta").update({"auto_estado":state,"auto_detalle":detail}).eq("user_id",item["user_id"]).eq("perfil_id",item["perfil_id"]).eq("auto_semana",key).eq("auto_publicar",True).execute()
        return [{"estado": state, "semana": key}]
    output = []
    for item in claims:
        try:
            response = sb.rpc("gas_lp_auto_precios_publicar", {
                "p_user_id":item["user_id"],"p_perfil_id":item["perfil_id"],
                "p_inicio":key,"p_filas":result["filas"],"p_fuente":result["fuente_url"]
            }).execute()
            output.append({"perfil_id":item["perfil_id"],"publicado":bool(response.data),"semana":key})
        except Exception:
            logger.exception("No se pudo guardar semana CNE para perfil %s",item["perfil_id"])
            sb.table("gas_lp_zonas_venta").update({"auto_estado":"error_guardado","auto_detalle":"No se pudo guardar el precio. Se reintentará."}).eq("user_id",item["user_id"]).eq("perfil_id",item["perfil_id"]).eq("auto_semana",key).eq("auto_publicar",True).execute()
    return output
