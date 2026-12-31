"""Persist LPG composition drafts and verified records by permit and month."""
from datetime import date
from decimal import Decimal, InvalidOperation
import re

KEY = "covol_composiciones_gas_lp"


def _month(value):
    value = str(value or "")
    if not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
        raise ValueError("Periodo requerido en formato AAAA-MM.")
    date.fromisoformat(value + "-01")
    return value


def _percent(value):
    try:
        v = Decimal(str(value))
        if not v.is_finite() or not Decimal("0.01") <= v <= Decimal("99.99") or v != v.quantize(Decimal("0.01")):
            raise ValueError
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Porcentaje entre 0.01 y 99.99, máximo dos decimales.") from None
    return v


def validate_record(data, *, require_verified=True):
    propano, butano = _percent(data.get("propano")), _percent(data.get("butano"))
    if propano + butano != Decimal("100"):
        raise ValueError("Propano y butano deben sumar 100%.")
    informe = str(data.get("dictamen") or "").strip()
    rfc = str(data.get("rfc_dictamen") or "").strip().upper()
    fecha = str(data.get("fecha_emision") or "")
    confirmado = data.get("confirmado") is True
    if len(informe) > 160 or (rfc and not re.fullmatch(r"[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{3}", rfc)):
        raise ValueError("Revisa el identificador y RFC del dictamen.")
    if fecha:
        try:
            if date.fromisoformat(fecha).isoformat() != fecha:
                raise ValueError
        except ValueError:
            raise ValueError("Captura una fecha de emisión válida.") from None
    if confirmado and not (informe and rfc and fecha):
        raise ValueError("Para confirmar el respaldo, captura folio, RFC y fecha; o guarda sin confirmar como pendiente.")
    if require_verified and not confirmado:
        raise ValueError("Composición Gas LP pendiente de respaldo. Completa y confirma el dictamen antes de generar el JSON definitivo.")
    return {"propano": str(propano), "butano": str(butano), "dictamen": informe,
            "rfc_dictamen": rfc, "fecha_emision": fecha, "confirmado": confirmado}


def save_composition(metadata, data):
    start, end = _month(data.get("desde")), _month(data.get("hasta"))
    if end < start:
        raise ValueError("El periodo final no puede preceder al inicial.")
    record = validate_record(data, require_verified=False)
    year, month = map(int, start.split("-"))
    last_y, last_m = map(int, end.split("-"))
    if (last_y - year) * 12 + last_m - month >= 24:
        raise ValueError("Selecciona como máximo 24 meses.")
    if record["fecha_emision"] and record["fecha_emision"][:7] > end:
        raise ValueError("El dictamen no puede emitirse después de todos los periodos seleccionados.")
    result = dict(metadata or {})
    current = result.get(KEY)
    entries = dict(current) if isinstance(current, dict) else {}
    while (year, month) <= (last_y, last_m):
        key = f"{year:04d}-{month:02d}"
        previous = entries.get(key)
        if isinstance(previous, dict) and previous.get("confirmado") is True and not record["confirmado"]:
            raise ValueError(f"{key} ya tiene composición confirmada; no se puede sustituir por un respaldo pendiente.")
        entries[key] = dict(record)
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    result[KEY] = entries
    return result


def composition_for_month(metadata, periodo):
    entries = (metadata or {}).get(KEY)
    record = entries.get(_month(periodo)) if isinstance(entries, dict) else None
    if not isinstance(record, dict):
        raise ValueError(f"Configura la composición de Gas LP respaldada por dictamen para {periodo} en Administración → Permisos CRE → Composición Gas LP.")
    return validate_record(record)
