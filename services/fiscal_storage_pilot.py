"""Server-side pilot adapter; never removes or replaces database evidence."""
import os
from uuid import UUID

from services.fiscal_storage import encode_document, decode_document

BUCKET = "fiscal-archive-pilot"


def enabled():
    return os.getenv("FISCAL_STORAGE_ENABLED", "false").strip().lower() == "true"


def copy_document(sb, *, tenant_id, request_id, response_id, kind, document):
    """Only call after verifying ownership against the persisted PAC request."""
    if not enabled():
        return None
    tenant = str(UUID(str(tenant_id)))
    request = int(request_id)
    response = int(response_id)
    if request <= 0 or response <= 0 or kind not in {"xml_original", "xml_timbrado", "acuse_cancelacion", "response_payload"}:
        raise ValueError("Invalid fiscal archive identity")
    compressed, digest = encode_document(document)
    path = f"{tenant}/{request}/{response}/{kind}/{digest}.gz"
    bucket = sb.storage.from_(BUCKET)
    bucket.upload(path, compressed, {"content-type": "application/gzip", "upsert": "false"})
    restored = decode_document(bucket.download(path), digest)
    if restored != document:
        raise ValueError("Fiscal archive roundtrip mismatch")
    return {"bucket": BUCKET, "path": path, "sha256": digest, "bytes": len(document)}
