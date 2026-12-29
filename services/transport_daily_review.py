"""Documentary daily reconciliation for Transport. Not a SAT measurement report."""
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID


def day_key(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        return None


def summarize_days(year, month, movements, issues=()):
    """Group by each documented load/unload date; never infer a reading or zero stock."""
    count = monthrange(year, month)[1]
    days = {
        date(year, month, n).isoformat(): {
            "fecha": date(year, month, n).isoformat(),
            "recepciones_documentales": 0, "entregas_documentales": 0,
            "litros_recepcion_documental": Decimal(0),
            "litros_entrega_documental": Decimal(0),
            "estado": "sin_documentos", "movimientos": [],
            "descarga_sat_disponible": False,
        }
        for n in range(1, count + 1)
    }
    errors = list(issues)
    seen = {}
    for movement in movements:
        day = day_key(movement.get("fecha_hora"))
        if not day:
            errors.append("Movimiento sin fecha válida.")
            continue
        if day not in days:
            continue
        kind = movement.get("tipo")
        try:
            if kind not in {"carga", "descarga"}:
                raise ValueError
            uuid = str(UUID(str(movement.get("uuid")))).upper()
            volume = Decimal(str(movement.get("litros")))
            if not volume.is_finite() or volume <= 0:
                raise ValueError
        except (ValueError, TypeError, InvalidOperation):
            errors.append(f"{day}: documento con identificador o volumen inválido.")
            continue
        product = str(movement.get("producto") or "").strip()
        if not product:
            errors.append(f"{day}: documento sin producto.")
            continue
        key = (uuid, kind, product)
        old = seen.get(key)
        if old is not None:
            if old != (day, volume):
                errors.append(f"{day}: documento duplicado con datos distintos: {uuid}.")
            continue
        seen[key] = (day, volume)
        current = days[day]
        current["estado"] = "pendiente_mediciones"
        suffix = "recepcion" if kind == "carga" else "entrega"
        current["litros_" + suffix + "_documental"] += volume
        current["recepciones_documentales" if kind == "carga" else "entregas_documentales"] += 1
        current["movimientos"].append({
            "uuid": uuid, "tipo": kind, "producto": product,
            "litros": str(volume), "fecha_hora": str(movement["fecha_hora"]),
            "fuente": movement.get("fuente", ""),
        })
    for item in days.values():
        for key in ("litros_recepcion_documental", "litros_entrega_documental"):
            item[key] = str(item[key])
    return {"dias": list(days.values()), "incidencias": sorted(set(errors))}
