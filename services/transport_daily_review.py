"""Documentary daily reconciliation for Transport. Not a SAT measurement report."""
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID
import re

from services.transport_transformer import transport_covol_product_key


def day_key(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        return None


def sat_daily_zip_name(day, rfc_contribuyente, rfc_proveedor, clave_instalacion, guid):
    """Apéndice 4: format a name for a validated report; this does not validate its contents."""
    parsed_day = date.fromisoformat(day).isoformat()
    if day != parsed_day:
        raise ValueError("La fecha debe ser AAAA-MM-DD.")
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", str(guid)):
        raise ValueError("GUID inválido.")
    for rfc in (rfc_contribuyente, rfc_proveedor):
        if not re.fullmatch(r"[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{3}", rfc):
            raise ValueError("RFC inválido.")
    if not re.fullmatch(r"TRA-[0-9]{4}", clave_instalacion):
        raise ValueError("Clave de instalación de transporte inválida.")
    return f"D_{str(guid).upper()}_{rfc_contribuyente}_{rfc_proveedor}_{day}_{clave_instalacion}_TRA_JSON.zip"


def summarize_days(year, month, movements, issues=(), modalidad=""):
    """Group documented movements and calculate transit from paired trips, not measurements."""
    count = monthrange(year, month)[1]
    days = {
        date(year, month, n).isoformat(): {
            "fecha": date(year, month, n).isoformat(),
            "recepciones_documentales": 0, "entregas_documentales": 0,
            "litros_recepcion_documental": Decimal(0),
            "litros_entrega_documental": Decimal(0),
            "estado": "sin_documentos", "movimientos": [], "productos": {},
            "existencias_iniciales_medidas": None, "existencias_finales_medidas": None,
            "descarga_sat_disponible": False,
        }
        for n in range(1, count + 1)
    }
    errors = list(issues)
    seen = {}
    pairs = {}
    conflicts = set()
    for movement in movements:
        day = day_key(movement.get("fecha_hora"))
        if not day:
            errors.append("Movimiento sin fecha válida.")
            continue
        in_period = day in days
        kind = movement.get("tipo")
        try:
            if kind not in {"carga", "descarga"}:
                raise ValueError
            uuid = str(UUID(str(movement.get("uuid")))).upper()
            volume = Decimal(str(movement.get("litros")))
            if not volume.is_finite() or volume <= 0:
                raise ValueError
        except (ValueError, TypeError, InvalidOperation):
            if in_period:
                errors.append(f"{day}: documento con identificador o volumen inválido.")
            continue
        product = str(movement.get("producto") or "").strip()
        if not product:
            if in_period:
                errors.append(f"{day}: documento sin producto.")
            continue
        raw_key = str(movement.get("clave_producto") or product)
        # Explicit legacy LPG repair also works on branches before PR12 was fixed.
        normalized = re.sub(r"[^A-Z0-9]", "", product.upper())
        if raw_key.upper() in {"PR12", "15111510"} or "GASLP" in normalized or "GASLICUADODEPETROLEO" in normalized:
            code = "PR12"
        elif raw_key.upper() == "PR14" or normalized == "PROPANO":
            code = "PR14"
        else:
            code = transport_covol_product_key(raw_key, product)
        if not re.fullmatch(r"PR[0-9]{2}", code):
            if in_period:
                errors.append(f"{day}: clave SAT pendiente de confirmar: {product}.")
            code = "PENDIENTE"
        if in_period and modalidad == "PER48" and code != "PR12":
            errors.append(f"{day}: producto {code} en permiso Gas LP; verificar clasificación y documentos.")
        if in_period and modalidad == "PER7" and code == "PR12":
            errors.append(f"{day}: Gas LP localizado en permiso de petrolíferos; verificar asignación.")
        key = (uuid, kind, code, product)
        pair_key = (uuid, code, product)
        timestamp = str(movement["fecha_hora"])
        old = seen.get(key)
        if old is not None:
            if old != (timestamp, volume):
                conflicts.add(pair_key)
                if in_period:
                    errors.append(f"{day}: documento duplicado con datos distintos: {uuid}.")
            continue
        seen[key] = (timestamp, volume)
        pairs.setdefault(pair_key, {})[kind] = (day, timestamp, volume)
        if not in_period:
            continue
        current = days[day]
        current["estado"] = "pendiente_mediciones"
        suffix = "recepcion" if kind == "carga" else "entrega"
        current["litros_" + suffix + "_documental"] += volume
        current["recepciones_documentales" if kind == "carga" else "entregas_documentales"] += 1
        group = current["productos"].setdefault(code, {
            "clave_producto": code, "litros_recepcion_documental": Decimal(0),
            "litros_entrega_documental": Decimal(0), "descripciones": [],
        })
        group["litros_" + suffix + "_documental"] += volume
        if product not in group["descripciones"]:
            group["descripciones"].append(product)
        current["movimientos"].append({
            "uuid": uuid, "tipo": kind, "producto": product, "clave_producto": code,
            "litros": str(volume), "fecha_hora": str(movement["fecha_hora"]),
            "fuente": movement.get("fuente", ""),
            "uuid_fiscal": movement.get("uuid_fiscal", uuid),
            "facturacion_pendiente": bool(movement.get("facturacion_pendiente", False)),
        })
    # A trip occupies the midnight boundary only between its documented load and unload.
    # Never infer missing timestamps or report a calculated amount as a meter reading.
    for item in days.values():
        day = item["fecha"]
        opening, closing = [], []
        uncertain = []
        for (uuid, code, product), pair in pairs.items():
            load, unload = pair.get("carga"), pair.get("descarga")
            valid = (
                load is not None and unload is not None
                and (uuid, code, product) not in conflicts
                and code != "PENDIENTE"
                and load[2] == unload[2]
                and datetime.fromisoformat(load[1].replace("Z", "+00:00")).replace(tzinfo=None)
                <= datetime.fromisoformat(unload[1].replace("Z", "+00:00")).replace(tzinfo=None)
            )
            if not valid:
                # Missing endpoints may affect a boundary until reconciliation.
                if (not load or load[0] <= day) and (not unload or unload[0] >= day):
                    uncertain.append(uuid)
                elif load and unload and min(load[0], unload[0]) <= day <= max(load[0], unload[0]):
                    uncertain.append(uuid)
                continue
            trip = {"uuid": uuid, "clave_producto": code, "producto": product,
                    "litros": str(load[2]), "fecha_carga": load[1], "fecha_descarga": unload[1]}
            if load[0] < day <= unload[0]:
                opening.append(trip)
            if load[0] <= day < unload[0]:
                closing.append(trip)
        item["transito_inicial_documentado"] = str(sum((Decimal(t["litros"]) for t in opening), Decimal(0)))
        item["transito_final_documentado"] = str(sum((Decimal(t["litros"]) for t in closing), Decimal(0)))
        item["viajes_transito_inicial"] = opening
        item["viajes_transito_final"] = closing
        item["viajes_pendientes_conciliacion"] = sorted(set(uncertain))
        item["balance_documental_cuadra"] = (not uncertain and
            Decimal(item["transito_inicial_documentado"]) + item["litros_recepcion_documental"]
            - item["litros_entrega_documental"] == Decimal(item["transito_final_documentado"]))
        for key in ("litros_recepcion_documental", "litros_entrega_documental"):
            item[key] = str(item[key])
        item["productos"] = list(item["productos"].values())
        for group in item["productos"]:
            for key in ("litros_recepcion_documental", "litros_entrega_documental"):
                group[key] = str(group[key])
    return {"dias": list(days.values()), "incidencias": sorted(set(errors))}
