"""
routes/auth.py — v2 (thread-safe + require_section corregido)

CAMBIOS vs versión anterior:
- `obtener_seccion_usuario` ya NO muta el cliente global.
  Usa `get_supabase_for_user(token)` cuando hay token disponible,
  o el cliente de sistema cuando no lo hay (solo para endpoints internos).
- `verify_token` usa el cliente de sistema (solo verifica la firma JWT,
  no necesita RLS).
- `require_admin` usa `get_supabase_for_user` para no contaminar el singleton.
- Firma pública idéntica a v1: el resto del código no cambia.
"""
import hashlib
import logging
import base64
import json
import re
from typing import Optional, Literal

from fastapi import APIRouter, Header, HTTPException, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from supabase import create_client

from supabase_config import get_supabase, get_supabase_for_user, SUPABASE_URL, SUPABASE_KEY
from services.logout import revoke_supabase_session
from services.observability import set_scope
from services.security import client_ip, enforce_rate_limit

logger = logging.getLogger(__name__)
router = APIRouter()
REFRESH_COOKIE = "ge_refresh_token"
REFRESH_COOKIE_MAX_AGE = 24 * 60 * 60

Section = Literal["gas_lp", "transporte", "control_administrativo"]
SECCIONES_VALIDAS = {"gas_lp", "transporte", "control_administrativo"}
SECCIONES_OPERATIVAS = {"gas_lp", "transporte", "control_administrativo"}
ROLES_VALIDOS = {
    "admin",
    "user",
    "operador",
    "asistente_facturacion",
    "asistente_operativo",
    "conciliacion",
    "planta",
    "solo_lectura",
}


# ── Lookup de sección (multi-tenancy) ────────────────────────────────────────

def obtener_secciones_usuario(user_id: str, access_token: Optional[str] = None) -> list[str]:
    """
    Devuelve todas las secciones ('gas_lp' | 'transporte') asignadas al usuario.
    Usa un cliente fresco autenticado con el JWT para respetar RLS.
    NO muta el cliente global.
    """
    try:
        # Usar cliente con JWT del usuario para respetar RLS
        sb = get_supabase_for_user(access_token) if access_token else get_supabase()
        res = (
            sb.table("user_sections")
            .select("section")
            .eq("user_id", user_id)
            .execute()
        )
        rows = res.data or []
        secciones = []
        for row in rows:
            sec = (row.get("section") or "").strip().lower()
            if sec in SECCIONES_VALIDAS and sec not in secciones:
                secciones.append(sec)
        return secciones
    except Exception as e:
        logger.warning("obtener_seccion_usuario falló para %s: %s", user_id, e)
        return []


def obtener_accesos_usuario(user_id: str, access_token: Optional[str] = None) -> list[dict]:
    """
    Devuelve las filas activas de user_sections con sección, rol y empresa asignada.
    Es la fuente de verdad para flujos SaaS multiusuario.
    """
    try:
        sb = get_supabase_for_user(access_token) if access_token else get_supabase()
        rows = (
            sb.table("user_sections")
            .select("section, role, status, display_name, tenant_id, perfil_id")
            .eq("user_id", user_id)
            .execute()
            .data or []
        )
        accesos = []
        for row in rows:
            section = (row.get("section") or "").strip().lower()
            if section not in SECCIONES_VALIDAS:
                continue
            status = (row.get("status") or "active").strip().lower()
            if status and status != "active":
                continue
            role = (row.get("role") or "user").strip().lower()
            accesos.append({
                "section": section,
                "role": role if role in ROLES_VALIDOS else "user",
                "display_name": row.get("display_name") or "",
                "tenant_id": row.get("tenant_id"),
                "perfil_id": row.get("perfil_id"),
            })
        return accesos
    except Exception as e:
        logger.warning("obtener_accesos_usuario falló para %s: %s", user_id, e)
        return []


def obtener_acceso_modulo(user_id: str, section: str, access_token: Optional[str] = None) -> dict:
    section = (section or "").strip().lower()
    for acceso in obtener_accesos_usuario(user_id, access_token=access_token):
        if acceso["section"] == section:
            return acceso
    return {}


def _module_marker(section: str) -> str:
    return f"[module:{section}]"


def _module_requires_owner_scope(section: str) -> bool:
    return section == "gas_lp"


def _active_profile_exists(perfil_id: int, access_token: Optional[str] = None) -> Optional[dict]:
    try:
        sb = get_supabase_for_user(access_token) if access_token else get_supabase()
        rows = (
            sb.table("perfiles_empresa")
            .select("id,user_id,tenant_id,nombre,rfc,descripcion,activo")
            .eq("id", perfil_id)
            .eq("activo", True)
            .limit(1)
            .execute()
            .data
            or []
        )
        return rows[0] if rows else None
    except Exception as e:
        logger.warning("active profile lookup failed perfil=%s: %s", perfil_id, e)
        return None


def _active_profile_owned_by_user(user_id: str, perfil_id: int, access_token: Optional[str] = None) -> Optional[dict]:
    try:
        sb = get_supabase_for_user(access_token) if access_token else get_supabase()
        rows = (
            sb.table("perfiles_empresa")
            .select("id,user_id,tenant_id,nombre,rfc,descripcion,activo")
            .eq("id", perfil_id)
            .eq("user_id", user_id)
            .eq("activo", True)
            .limit(1)
            .execute()
            .data
            or []
        )
        return rows[0] if rows else None
    except Exception as e:
        logger.warning("active profile lookup failed user=%s perfil=%s: %s", user_id, perfil_id, e)
        return None


def _profile_has_module_marker(profile: Optional[dict], section: str) -> bool:
    if not profile:
        return False
    desc = str(profile.get("descripcion") or "").lower()
    return _module_marker(section).lower() in desc


def _active_profile_allowed_for_module(
    user_id: str,
    section: str,
    perfil_id: int,
    access_token: Optional[str] = None,
) -> Optional[dict]:
    if _module_requires_owner_scope(section):
        profile = _active_profile_owned_by_user(user_id, perfil_id, access_token=access_token)
        return profile if _profile_has_module_marker(profile, section) else None
    return _active_profile_exists(perfil_id, access_token=access_token)


def _first_marked_profile_for_module(user_id: str, section: str, access_token: Optional[str] = None) -> Optional[int]:
    try:
        sb = get_supabase_for_user(access_token) if access_token else get_supabase()
        rows = (
            sb.table("perfiles_empresa")
            .select("id")
            .eq("user_id", user_id)
            .eq("activo", True)
            .ilike("descripcion", f"%{_module_marker(section)}%")
            .order("nombre")
            .limit(1)
            .execute()
            .data
            or []
        )
        return rows[0].get("id") if rows else None
    except Exception as e:
        logger.info("marked profile lookup skipped user=%s section=%s: %s", user_id, section, e)
        return None


def _resolve_active_module_access(user_id: str, section: str, access_token: Optional[str] = None) -> dict:
    """
    Return the user's access row for a module, but only expose a perfil_id that
    is an active company owned by that user. Gas LP legacy routes still require
    user_id ownership, so leaking an inactive/cross-module perfil_id breaks the
    selector and downstream route guards.
    """
    section = (section or "").strip().lower()
    selected: dict = {}
    for acceso in obtener_accesos_usuario(user_id, access_token=access_token):
        if acceso.get("section") != section:
            continue
        candidate = dict(acceso)
        selected = selected or candidate
        perfil_id = candidate.get("perfil_id")
        if perfil_id:
            try:
                perfil_int = int(perfil_id)
            except (TypeError, ValueError):
                perfil_int = 0
            if perfil_int and _active_profile_allowed_for_module(user_id, section, perfil_int, access_token=access_token):
                set_scope(tenant_id=candidate.get("tenant_id"), company_id=perfil_int, actor_type="user")
                return candidate
    if selected:
        selected["perfil_id"] = _first_marked_profile_for_module(user_id, section, access_token=access_token)
    return selected


def usuario_tiene_acceso_perfil(
    user_id: str,
    section: str,
    perfil_id: int,
    access_token: Optional[str] = None,
) -> bool:
    """
    Valida que el usuario tenga una fila activa de `user_sections` para el
    módulo y perfil. Los admins de tenant sin `perfil_id` conservan acceso
    global dentro de su tenant.
    """
    section = (section or "").strip().lower()
    if section not in SECCIONES_VALIDAS or not perfil_id:
        return False
    for acceso in obtener_accesos_usuario(user_id, access_token=access_token):
        if acceso.get("section") != section:
            continue
        role = (acceso.get("role") or "user").lower()
        assigned = acceso.get("perfil_id")
        if assigned is not None and str(assigned) == str(perfil_id):
            return _active_profile_allowed_for_module(user_id, section, perfil_id, access_token=access_token) is not None
        if (
            role == "admin"
            and _module_requires_owner_scope(section)
            and _active_profile_allowed_for_module(user_id, section, perfil_id, access_token=access_token)
        ):
            return True
        if assigned is None and role == "admin":
            try:
                sb = get_supabase_for_user(access_token) if access_token else get_supabase()
                rows = (
                    sb.table("perfiles_empresa")
                    .select("id,tenant_id,activo")
                    .eq("id", perfil_id)
                    .eq("tenant_id", acceso.get("tenant_id"))
                    .eq("activo", True)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if rows:
                    return True
            except Exception as e:
                logger.warning("usuario_tiene_acceso_perfil falló user=%s section=%s perfil=%s: %s", user_id, section, perfil_id, e)
    return False


def require_profile_access(
    user_id: str,
    section: str,
    perfil_id: int,
    access_token: Optional[str] = None,
) -> None:
    if not usuario_tiene_acceso_perfil(user_id, section, perfil_id, access_token=access_token):
        raise HTTPException(403, "Tu usuario no tiene acceso a esta empresa/perfil.")


def resolve_profile_scope(
    user_id: str,
    section: str = "gas_lp",
    perfil_id: Optional[int] = None,
    access_token: Optional[str] = None,
) -> dict:
    """
    Compatibilidad para routers que necesitan resolver la empresa/perfil activo.
    Si llega perfil_id, valida acceso; si no, usa el perfil activo del acceso
    del módulo o el primer perfil marcado para ese módulo.
    """
    section = (section or "gas_lp").strip().lower()
    if section not in SECCIONES_VALIDAS:
        raise HTTPException(400, f"Módulo inválido: {section}")
    acceso = _resolve_active_module_access(user_id, section, access_token=access_token)
    selected = perfil_id or acceso.get("perfil_id")
    if selected:
        try:
            selected_int = int(selected)
        except (TypeError, ValueError):
            selected_int = 0
        if selected_int and usuario_tiene_acceso_perfil(user_id, section, selected_int, access_token=access_token):
            profile = _active_profile_allowed_for_module(user_id, section, selected_int, access_token=access_token) or {}
            data_user_id = profile.get("user_id") or user_id
            scope = {
                "user_id": data_user_id,
                "data_user_id": data_user_id,
                "owner_user_id": data_user_id,
                "auth_user_id": user_id,
                "tenant_id": profile.get("tenant_id") or acceso.get("tenant_id"),
                "perfil_id": selected_int,
                "profile": profile,
                "access": acceso,
            }
            set_scope(tenant_id=scope.get("tenant_id"), company_id=selected_int, actor_type="user")
            return scope
    raise HTTPException(403, "Selecciona una empresa/perfil activo para este módulo.")


def obtener_seccion_usuario(user_id: str, access_token: Optional[str] = None) -> Optional[str]:
    secciones = obtener_secciones_usuario(user_id, access_token=access_token)
    if not secciones:
        return None
    return secciones[0]


# ── Validación de token (Supabase JWT) ───────────────────────────────────────

_JWT_ACCESS_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _has_access_token_format(token: Optional[str]) -> bool:
    # Solo descarta valores que no pueden ser JWT firmados. Supabase autentica el resto.
    return bool(token and _JWT_ACCESS_TOKEN_FORMAT.fullmatch(token))


def verify_token(token: str) -> Optional[str]:
    """
    Valida un JWT de Supabase y devuelve el user_id si es válido.
    Usa el cliente de sistema (la validación JWT no requiere RLS).
    """
    if not _has_access_token_format(token):
        return None
    try:
        result = get_supabase().auth.get_user(token)
        user = getattr(result, "user", None)
        if not user:
            return None
        return user.id
    except Exception as e:
        logger.debug("verify_token rechazó token: %s", e)
        return None


def _hash_password(password: str) -> str:
    """Compatibilidad con admin.py (migración a Supabase Auth pendiente)."""
    import hashlib
    return hashlib.sha256(password.encode()).hexdigest()


def _extract_bearer(authorization: str) -> Optional[str]:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    return authorization[7:].strip() or None


def _jwt_subject_for_refresh(token: str) -> Optional[str]:
    """Read ``sub`` from an expired JWT only to bind it to the refresh cookie.

    The refresh token remains the credential and Supabase validates it.  This
    subject is never accepted as authentication on its own; it only prevents a
    refresh cookie from replacing a different user's browser session.
    """
    if not token or token.count(".") != 2:
        return None
    try:
        payload = token.split(".", 2)[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        subject = str(claims.get("sub") or "").strip()
        return subject or None
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None


def get_current_user(authorization: str = Header(default="")) -> Optional[str]:
    """FastAPI dependency: extrae user_id del header Authorization."""
    token = _extract_bearer(authorization)
    if not token:
        return None
    return verify_token(token)


def require_admin(authorization: str = Header(default="")) -> str:
    """
    Dependency: requiere token válido con app_metadata.role == 'admin'.
    Crea un cliente fresco para no contaminar el singleton.
    """
    token = _extract_bearer(authorization)
    if not _has_access_token_format(token):
        raise HTTPException(status_code=401, detail="No autenticado.")
    try:
        # Usar cliente fresco para la verificación de admin
        sb = get_supabase_for_user(token)
        result = sb.auth.get_user(token)
        user = getattr(result, "user", None)
        if not user:
            raise HTTPException(status_code=401, detail="Token inválido o expirado.")
        app_meta = getattr(user, "app_metadata", {}) or {}
        role = (app_meta.get("role") or "user").lower()
        if role != "admin":
            raise HTTPException(status_code=403, detail="Acceso restringido a administradores.")
        return user.id
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("require_admin error: %s", e)
        raise HTTPException(status_code=401, detail="Token inválido o expirado.")


def require_section(*allowed: Section):
    """
    Factory de dependency: exige que el usuario esté autenticado Y que su
    sección esté dentro de `allowed`.

    Uso:
        @router.post("/upload-gas")
        async def subir(user_id: str = Depends(require_section("gas_lp"))):
            ...
    """
    allowed_set = {s.lower() for s in allowed}
    if not allowed_set.issubset(SECCIONES_VALIDAS):
        raise ValueError(f"Secciones inválidas en require_section: {allowed}")

    async def _dep(authorization: str = Header(default="")) -> str:
        token = _extract_bearer(authorization)
        if not token:
            raise HTTPException(status_code=401, detail="No autenticado.")
        uid = verify_token(token)
        if not uid:
            raise HTTPException(status_code=401, detail="Token inválido o expirado.")
        secciones = obtener_secciones_usuario(uid, access_token=token)
        if not secciones:
            raise HTTPException(
                status_code=403,
                detail="Tu usuario no tiene una sección asignada. Contacta al administrador.",
            )
        if not allowed_set.intersection(secciones):
            raise HTTPException(
                status_code=403,
                detail="Tu usuario no tiene acceso a este módulo.",
            )
        return uid

    return _dep


# ── Endpoints ────────────────────────────────────────────────────────────────

class LoginPayload(BaseModel):
    username: str
    password: str
    modulo: Optional[str] = "gas_lp"


@router.post("/auth/login")
async def login(payload: LoginPayload, request: Request):
    """Login contra Supabase Auth con validación de sección."""
    email = payload.username.strip().lower()
    if not email or not payload.password:
        raise HTTPException(status_code=400, detail="Usuario y contraseña son obligatorios.")

    # Limit both the source and the account without retaining the email in the
    # in-memory limiter or application logs. This is intentionally enforced
    # before contacting the identity provider.
    account_key = hashlib.sha256(email.encode("utf-8")).hexdigest()[:20]
    enforce_rate_limit(
        f"login:ip:{client_ip(request)}",
        limit=20,
        window_seconds=300,
    )
    enforce_rate_limit(
        f"login:account:{account_key}",
        limit=8,
        window_seconds=300,
    )

    requested = (payload.modulo or "gas_lp").strip().lower()
    if requested not in SECCIONES_VALIDAS:
        raise HTTPException(status_code=400, detail=f"Módulo inválido: {payload.modulo}")
    if requested not in SECCIONES_OPERATIVAS:
        raise HTTPException(status_code=403, detail="Este módulo ya no está disponible en la experiencia de usuario.")

    sb = get_supabase()
    try:
        auth_resp = sb.auth.sign_in_with_password({"email": email, "password": payload.password})
    except Exception as e:
        logger.info("Login fallido account_hash=%s error_type=%s", account_key, type(e).__name__)
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")

    session = getattr(auth_resp, "session", None)
    user    = getattr(auth_resp, "user",    None)
    if not session or not user:
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")

    access_token = session.access_token
    user_id      = user.id

    # Validar sección con cliente fresco (no muta el singleton)
    secciones = obtener_secciones_usuario(user_id, access_token=access_token)
    if not secciones:
        raise HTTPException(
            status_code=403,
            detail="Tu usuario no tiene una sección asignada. Contacta al administrador.",
        )
    if requested not in secciones:
        raise HTTPException(
            status_code=403,
            detail=f"No tienes acceso al módulo '{requested}'.",
        )

    # Persiste preferencia de módulo (best-effort)
    try:
        from services.database import save_user_setting
        save_user_setting(user_id, "modulo", requested)
    except Exception as e:
        logger.debug("save_user_setting falló (ignorado): %s", e)

    user_meta    = getattr(user, "user_metadata", {}) or {}
    app_meta     = getattr(user, "app_metadata",  {}) or {}
    display_name = user_meta.get("full_name") or user_meta.get("name") or email.split("@")[0]
    acceso       = _resolve_active_module_access(user_id, requested, access_token=access_token)
    role         = (acceso.get("role") or app_meta.get("role") or "user").lower()

    response = JSONResponse(content={
        "success":      True,
        "token":        access_token,
        "user_id":      user_id,
        "display_name": display_name,
        "role":         role,
        "perfil_id":    acceso.get("perfil_id"),
        "modulo":       requested,
        "modulos":      secciones,
    })
    response.set_cookie(
        REFRESH_COOKIE,
        session.refresh_token,
        max_age=REFRESH_COOKIE_MAX_AGE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/api/auth",
    )
    return response


@router.post("/auth/refresh")
async def refresh(request: Request, authorization: str = Header(default="")):
    """Renueva el JWT sin exponer el refresh token a JavaScript."""
    current_token = _extract_bearer(authorization)
    # No llamar ``get_user`` aquí: el flujo de renovación se activa precisamente
    # cuando el access token está por vencer o ya venció, y esa consulta solo
    # genera un 403 esperado en Auth. El refresh token HttpOnly sigue siendo la
    # credencial que Supabase valida; ``sub`` únicamente enlaza ambas identidades
    # después de que la renovación fue aceptada.
    current_user_id = _jwt_subject_for_refresh(current_token) if current_token else None
    # Compatibilidad con tokens opacos de integraciones antiguas. Los JWT reales
    # (tres segmentos) nunca caen en esta consulta, estén vigentes o vencidos.
    if not current_user_id and current_token and current_token.count(".") != 2:
        current_user_id = verify_token(current_token)
    if not current_user_id:
        raise HTTPException(status_code=401, detail="La sesión actual no es válida para renovarse.")
    refresh_token = request.cookies.get(REFRESH_COOKIE, "")
    if not refresh_token:
        raise HTTPException(status_code=401, detail="No hay una sesión renovable.")
    try:
        auth_resp = get_supabase().auth.refresh_session(refresh_token)
        session = getattr(auth_resp, "session", None)
        user = getattr(auth_resp, "user", None)
        if not session or not user:
            raise HTTPException(status_code=401, detail="La sesión ya no se puede renovar.")
        if str(user.id) != str(current_user_id):
            logger.warning("Refresh bloqueado por cambio de identidad entre JWT y cookie.")
            response = JSONResponse(
                status_code=409,
                content={"detail": "La sesión renovable pertenece a otro usuario. Inicia sesión nuevamente."},
            )
            response.delete_cookie(REFRESH_COOKIE, path="/api/auth")
            return response
        response = JSONResponse(content={
            "success": True,
            "token": session.access_token,
            "user_id": user.id,
        })
        response.set_cookie(
            REFRESH_COOKIE,
            session.refresh_token or refresh_token,
            max_age=REFRESH_COOKIE_MAX_AGE,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            path="/api/auth",
        )
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.info("Refresh de sesión rechazado: %s", type(e).__name__)
        response = JSONResponse(
            status_code=401,
            content={"detail": "La sesión expiró; inicia sesión nuevamente."},
        )
        response.delete_cookie(REFRESH_COOKIE, path="/api/auth")
        return response


@router.get("/auth/me")
async def me(authorization: str = Header(default="")):
    token = _extract_bearer(authorization)
    if not _has_access_token_format(token):
        raise HTTPException(status_code=401, detail="No autenticado.")
    try:
        result = get_supabase().auth.get_user(token)
        user   = getattr(result, "user", None)
        if not user:
            raise HTTPException(status_code=401, detail="Token inválido o expirado.")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Token inválido o expirado.")

    secciones  = obtener_secciones_usuario(user.id, access_token=token)
    sec        = secciones[0] if secciones else None
    user_meta  = getattr(user, "user_metadata", {}) or {}
    app_meta   = getattr(user, "app_metadata",  {}) or {}
    display_name = (
        user_meta.get("full_name")
        or user_meta.get("name")
        or (user.email or "").split("@")[0]
    )
    accesos = []
    for acceso in obtener_accesos_usuario(user.id, access_token=token):
        normalized = dict(acceso)
        normalized["perfil_id"] = _resolve_active_module_access(
            user.id,
            normalized.get("section") or "",
            access_token=token,
        ).get("perfil_id")
        accesos.append(normalized)
    acceso_activo = accesos[0] if accesos else {}
    role = (acceso_activo.get("role") or app_meta.get("role") or "user").lower()

    return JSONResponse(content={
        "user_id":      user.id,
        "display_name": display_name,
        "role":         role,
        "perfil_id":    acceso_activo.get("perfil_id"),
        "accesos":      accesos,
        "modulo":       sec,
        "modulos":      secciones,
        "email":        user.email,
    })


@router.post("/auth/logout")
async def logout(authorization: str = Header(default="")):
    token = _extract_bearer(authorization)
    # El cliente global no contiene la sesión del navegador y llamar sign_out()
    # sobre él provoca ``session_not_found``. Revocar por el JWT recibido apunta
    # a la familia de refresh tokens correcta y conserva un logout idempotente.
    revoke_supabase_session(token or "")
    response = JSONResponse(content={"success": True})
    response.delete_cookie(REFRESH_COOKIE, path="/api/auth")
    return response
