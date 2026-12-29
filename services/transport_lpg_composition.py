"""Persist verified LPG composition by permit and calendar month (not an estimate)."""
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


def validate_record(data):
    propano, butano = _percent(data.get("propano")), _percent(data.get("butano"))
    if propano + butano != Decimal("100"):
        raise ValueError("Propano y butano deben sumar 100%.")
    informe = str(data.get("dictamen") or "").strip()
    rfc = str(data.get("rfc_dictamen") or "").strip().upper()
    fecha = str(data.get("fecha_emision") or "")
    if not informe or len(informe) > 160 or not re.fullmatch(r"[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{3}", rfc):
        raise ValueError("Captura el identificador completo y RFC del dictamen.")
    try:
        if date.fromisoformat(fecha).isoformat() != fecha:
            raise ValueError
    except ValueError:
        raise ValueError("Captura la fecha de emisión del dictamen.") from None
    if data.get("confirmado") is not True:
        raise ValueError("Confirma que el dictamen respalda el producto y periodo del permiso.")
    return {"propano": str(propano), "butano": str(butano), "dictamen": informe,
            "rfc_dictamen": rfc, "fecha_emision": fecha, "confirmado": True}


def save_composition(metadata, data):
    start, end = _month(data.get("desde")), _month(data.get("hasta"))
    if end < start:
        raise ValueError("El periodo final no puede preceder al inicial.")
    record = validate_record(data)
    year, month = map(int, start.split("-"))
    last_y, last_m = map(int, end.split("-"))
    if (last_y - year) * 12 + last_m - month >= 24:
        raise ValueError("Selecciona como máximo 24 meses respaldados por el dictamen.")
    if record["fecha_emision"][:7] > end:
        raise ValueError("El dictamen no puede emitirse después de todos los periodos seleccionados.")
    result = dict(metadata or {})
    current = result.get(KEY)
    entries = dict(current) if isinstance(current, dict) else {}
    while (year, month) <= (last_y, last_m):
        key = f"{year:04d}-{month:02d}"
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
