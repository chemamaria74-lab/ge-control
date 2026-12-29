"""Pilot-only fiscal archive codec. No network or database side effects.

Callers must authorize tenant access before storing or retrieving documents.
This module is intentionally not wired into production routes.
"""
import gzip
import hashlib
import hmac
import io

MAX_DOCUMENT_BYTES = 32 * 1024 * 1024


def encode_document(document: bytes) -> tuple[bytes, str]:
    """Preserve exact original bytes and return compressed bytes and SHA-256."""
    if not isinstance(document, bytes) or not document:
        raise ValueError("Expected nonempty document bytes")
    if len(document) > MAX_DOCUMENT_BYTES:
        raise ValueError("Document exceeds pilot size limit")
    return gzip.compress(document, mtime=0), hashlib.sha256(document).hexdigest()


def decode_document(compressed: bytes, expected_sha256: str) -> bytes:
    """Bound decompression and reject any mismatch with the trusted manifest."""
    with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as stream:
        document = stream.read(MAX_DOCUMENT_BYTES + 1)
    if not document or len(document) > MAX_DOCUMENT_BYTES:
        raise ValueError("Invalid document size")
    actual = hashlib.sha256(document).hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        raise ValueError("Fiscal document integrity check failed")
    return document
