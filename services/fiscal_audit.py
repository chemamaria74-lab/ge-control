from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Optional

from supabase_config import get_supabase_admin

logger = logging.getLogger(__name__)


def pac_environment() -> str:
    raw = (os.environ.get("SW_ENV") or os.environ.get("PAC_ENV") or "sandbox").strip().lower() or "sandbox"
    return "production" if raw in {"prod", "production", "real"} else raw


def record_pac_request(
    *,
    module: str,
    operation: str,
    request_payload: Any,
    user_id: str = "",
    perfil_id: Optional[int] = None,
    tenant_id: Optional[str] = None,
    provider: str = "sw_sapien",
) -> Optional[int]:
    """Best-effort PAC audit. Never block stamping if audit storage fails."""
    try:
        sb = get_supabase_admin()
        raw = _json_dumps(request_payload)
        row = {
            "tenant_id": tenant_id,
            "user_id": user_id or None,
            "perfil_id": perfil_id,
            "module": module,
            "provider": provider,
            "environment": pac_environment(),
            "operation": operation,
            "request_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "request_payload": _safe_json(request_payload),
            "status": "sent",
        }
        res = sb.table("pac_requests").insert(row).execute()
        return (res.data or [{}])[0].get("id")
    except Exception as exc:
        logger.info("PAC request audit skipped: %s", exc)
        return None


def record_pac_response(
    *,
    request_id: Optional[int],
    response_payload: Any,
    provider: str = "sw_sapien",
    status: str = "",
    error_message: str = "",
    uuid_sat: str = "",
    xml_original: str = "",
    xml_timbrado: str = "",
    pdf_url: str = "",
    acuse_cancelacion: str = "",
) -> Optional[int]:
    """Best-effort PAC response audit. Accepts both SW JSON and XML wrappers."""
    try:
        sb = get_supabase_admin()
        parsed = _extract_sw_response(response_payload)
        row = {
            "request_id": request_id,
            "provider": provider,
            # El XML se conserva en su columna dedicada. Mantenerlo también
            # dentro del JSON del PAC triplicaba cada CFDI sin aportar evidencia.
            "response_payload": _compact_pac_response_payload(response_payload),
            "uuid_sat": uuid_sat or parsed["uuid_sat"],
            "xml_original": xml_original,
            "xml_timbrado": xml_timbrado or parsed["xml_timbrado"],
            "pdf_url": pdf_url or parsed["pdf_url"],
            "acuse_cancelacion": acuse_cancelacion,
            "status": status or parsed["status"],
            "error_message": error_message or parsed["error_message"],
        }
        res = sb.table("pac_responses").insert(row).execute()
        response_id = (res.data or [{}])[0].get("id")
        # Pilot is sandbox-only and never changes the existing database record.
        if response_id and request_id and pac_environment() == "sandbox":
            try:
                from services.fiscal_storage_pilot import enabled, copy_document
                if enabled():
                    requests = sb.table("pac_requests").select("id,tenant_id,environment").eq("id", request_id).limit(1).execute().data or []
                    if requests and requests[0].get("tenant_id") and requests[0].get("environment") == "sandbox":
                        for kind in ("xml_original", "xml_timbrado", "acuse_cancelacion"):
                            if row.get(kind):
                                copy_document(sb, tenant_id=requests[0]["tenant_id"], request_id=request_id, response_id=response_id, kind=kind, document=row[kind].encode("utf-8"))
                        copy_document(sb, tenant_id=requests[0]["tenant_id"], request_id=request_id, response_id=response_id, kind="response_payload", document=_json_dumps(response_payload).encode("utf-8"))
            except Exception:
                logger.warning("Fiscal archive pilot copy failed; database evidence retained")
        return response_id
    except Exception as exc:
        logger.info("PAC response audit skipped: %s", exc)
        return None


def version_xml(
    *,
    module: str,
    entity_type: str,
    entity_id: str,
    xml_content: str,
    uuid_sat: str = "",
    user_id: str = "",
    perfil_id: Optional[int] = None,
    tenant_id: Optional[str] = None,
    xml_kind: str = "timbrado",
    source: str = "sw_sapien",
) -> None:
    if not xml_content:
        return
    try:
        sb = get_supabase_admin()
        current = (
            sb.table("xml_versions")
            .select("version,xml_hash")
            .eq("module", module)
            .eq("entity_type", entity_type)
            .eq("entity_id", str(entity_id))
            .eq("xml_kind", xml_kind)
            .order("version", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
        xml_hash = hashlib.sha256(xml_content.encode("utf-8")).hexdigest()
        if current and str(current[0].get("xml_hash") or "") == xml_hash:
            return
        version = int(current[0].get("version") or 0) + 1 if current else 1
        sb.table("xml_versions").insert({
            "tenant_id": tenant_id,
            "user_id": user_id or None,
            "perfil_id": perfil_id,
            "module": module,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "uuid_sat": uuid_sat,
            "version": version,
            "xml_kind": xml_kind,
            "xml_content": xml_content,
            "xml_hash": xml_hash,
            "source": source,
            "created_by": user_id or None,
        }).execute()
    except Exception as exc:
        logger.info("XML version audit skipped: %s", exc)


_PAC_XML_KEYS = {"cfdi", "xml", "xml_original", "xml_timbrado", "xmlTimbrado"}


def _compact_pac_response_payload(value: Any) -> Any:
    """Retira XML duplicado del sobre PAC y conserva una huella verificable."""
    if isinstance(value, dict):
        compact = {}
        for key, item in value.items():
            if key in _PAC_XML_KEYS and isinstance(item, str) and item.lstrip().startswith("<"):
                raw = item.encode("utf-8")
                compact[key] = {
                    "stored_in_dedicated_xml_column": True,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                }
            else:
                compact[key] = _compact_pac_response_payload(item)
        return compact
    if isinstance(value, list):
        return [_compact_pac_response_payload(item) for item in value]
    return _safe_json(value)


def _extract_sw_response(payload: Any) -> dict[str, str]:
    data = payload if isinstance(payload, dict) else {}
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    ok = bool(data.get("ok")) or data.get("status") == "success" or (not data.get("error") and bool(data.get("uuid")))
    return {
        "uuid_sat": str(nested.get("uuid") or data.get("uuid") or ""),
        "xml_timbrado": str(nested.get("cfdi") or data.get("xml_timbrado") or ""),
        "pdf_url": str(nested.get("pdfUrl") or data.get("pdf_url") or ""),
        "status": "ok" if ok else "error",
        "error_message": str(data.get("error") or data.get("message") or data.get("messageDetail") or ""),
    }


def _json_dumps(value: Any) -> str:
    return json.dumps(_safe_json(value), ensure_ascii=False, sort_keys=True, default=str)


def _safe_json(value: Any) -> Any:
    try:
        json.dumps(value, default=str)
        return value
    except Exception:
        return json.loads(json.dumps(value, default=str))
