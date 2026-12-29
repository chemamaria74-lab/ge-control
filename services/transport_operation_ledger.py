"""Shared documentary source for daily and monthly transportation reports."""
from decimal import Decimal, InvalidOperation
from uuid import UUID
from xml.etree import ElementTree as ET
from services.transport_daily_review import day_key
from services.transport_transformer import transport_covol_product_key, transport_covol_subproduct_key


def _nodes(root, name):
    return [n for n in root.iter() if n.tag.split("}")[-1] == name]


def _uuid(value):
    return str(UUID(str(value))).upper()


def xml_operation(xml, expected_uuid, kind):
    root = ET.fromstring(xml)
    if root.get("TipoDeComprobante") != kind:
        raise ValueError("tipo CFDI inesperado")
    cp = _nodes(root, "CartaPorte")
    stamps = _nodes(root, "TimbreFiscalDigital")
    if len(cp) != 1 or len(stamps) != 1 or _uuid(stamps[0].get("UUID")) != _uuid(expected_uuid):
        raise ValueError("Carta Porte o UUID timbrado no verificable")
    places = _nodes(cp[0], "Ubicacion")
    products = _nodes(cp[0], "Mercancia")
    origins = [p for p in places if p.get("TipoUbicacion") == "Origen"]
    destinations = [p for p in places if p.get("TipoUbicacion") == "Destino"]
    if len(origins) != 1 or len(destinations) != 1 or len(products) != 1:
        raise ValueError("requiere asignación individual de ubicaciones y mercancías")
    product = products[0]
    if product.get("ClaveUnidad") != "LTR":
        raise ValueError("unidad distinta de litros")
    amount = Decimal(product.get("Cantidad") or "0")
    if not amount.is_finite() or amount <= 0:
        raise ValueError("volumen inválido")
    desc = product.get("Descripcion") or product.get("BienesTransp")
    code = transport_covol_product_key(product.get("BienesTransp"), desc)
    sub = transport_covol_subproduct_key(code, "", desc)
    if not code:
        raise ValueError("producto sin clave")
    receptor = _nodes(root, "Receptor")
    receiver = receptor[0] if receptor else None
    movements = []
    for direction, place in (("carga", origins[0]), ("descarga", destinations[0])):
        stamp = place.get("FechaHoraSalidaLlegada")
        if not day_key(stamp):
            raise ValueError("fecha de operación ausente")
        movements.append({"uuid": _uuid(expected_uuid), "tipo": direction, "fecha_hora": stamp,
            "producto": desc, "clave_producto": code, "clave_subproducto": sub, "litros": str(amount),
            "id_ccp": cp[0].get("IdCCP") or "", "uuid_fiscal": _uuid(expected_uuid),
            "tipo_cfdi": "Ingreso" if kind == "I" else "Traslado",
            "fecha_transaccion": root.get("Fecha"), "importe": root.get("Total") or "0",
            "rfc_receptor": receiver.get("Rfc") if receiver is not None else "",
            "nombre_receptor": receiver.get("Nombre") if receiver is not None else "",
            "fuente": "Carta Ingreso" if kind == "I" else "Carta Porte"})
    return movements


def signature(movements):
    return tuple(sorted((m["tipo"], m["fecha_hora"][:19], m["clave_producto"],
                         m.get("clave_subproducto") or "", Decimal(m["litros"])) for m in movements))


def relevant(movements, period):
    dates = [day_key(m["fecha_hora"]) for m in movements]
    return bool(dates and min(dates)[:7] <= period <= max(dates)[:7])


def reconcile_operations(trips, invoices, external, period):
    """Never duplicate a linked trip. Ambiguous matches block monthly release."""
    operations, issues = {}, []
    cp_to_trip, uuid_to_trip, signature_to_trips = {}, {}, {}
    for trip in trips:
        moves = trip["movimientos"]
        key = str(trip["id"])
        if key in operations:
            if relevant(moves, period) or relevant(operations[key], period):
                issues.append(f"Viaje {key}: más de una Carta Porte vigente.")
            continue
        operations[key] = moves
        for m in moves:
            if m["id_ccp"]:
                cp_to_trip.setdefault(m["id_ccp"].upper(), set()).add(key)
            uuid_to_trip.setdefault(m["uuid"].upper(), set()).add(key)
        signature_to_trips.setdefault(signature(moves), set()).add(key)
    standalone = {}
    billed = {}
    for invoice in invoices:
        moves = invoice["movimientos"]
        uuid = moves[0]["uuid"]
        links = set(str(x) for x in invoice.get("viaje_ids", []) if x)
        explicit = links | cp_to_trip.get(moves[0]["id_ccp"].upper(), set())
        for related in invoice.get("uuids_relacionados", []):
            explicit |= uuid_to_trip.get(str(related).upper(), set())
        if not explicit:
            candidates = signature_to_trips.get(signature(moves), set())
            if candidates:
                if relevant(moves, period):
                    issues.append(f"Carta Ingreso {uuid}: posible duplicado; falta vínculo con Carta Porte.")
                continue
            standalone.setdefault(uuid, moves)
            continue
        if len(explicit) != 1 or not explicit.issubset(operations):
            if relevant(moves, period) or any(relevant(operations[k], period) for k in explicit if k in operations):
                issues.append(f"Carta Ingreso {uuid}: relación de viajes incompleta o múltiple.")
            continue
        key = next(iter(explicit))
        if signature(moves) != signature(operations[key]) or (key in billed and billed[key] != uuid):
            if relevant(moves, period) or relevant(operations[key], period):
                issues.append(f"Viaje {key}: Carta Ingreso no coincide en fechas, producto o volumen, o hay doble facturación.")
            continue
        billed[key] = uuid
        for operation in operations[key]:
            fiscal = next(m for m in moves if m["tipo"] == operation["tipo"])
            for field in ("uuid_fiscal", "tipo_cfdi", "importe", "fecha_transaccion", "rfc_receptor", "nombre_receptor"):
                operation[field] = fiscal[field]
            operation["fuente"] = "Carta Porte + Carta Ingreso"
    result = []
    for key, moves in operations.items():
        for m in moves:
            m["viaje_id"] = key
            m["facturacion_pendiente"] = key not in billed
        result.extend(moves)
    for moves in standalone.values():
        result.extend(moves)
    indexed = {}
    for m in result:
        for identifier in {m["uuid"], m["uuid_fiscal"]}:
            indexed[(identifier, m["tipo"])] = m
    for m in external:
        key = (m["uuid"], m["tipo"])
        old = indexed.get(key)
        if old:
            if signature([old]) != signature([m]) and relevant([m], period):
                issues.append(f"XML externo {m['uuid']}: discrepancia con operación existente.")
            continue
        if any(signature([x]) == signature([m]) for x in result if x["tipo"] == m["tipo"]):
            if relevant([m], period):
                issues.append(f"XML externo {m['uuid']}: posible duplicado no vinculado.")
            continue
        indexed[key] = m
        result.append(m)
    return result, issues


def monthly_movements(movements, period):
    return [{"uuid_cfdi": m["uuid_fiscal"], "id_ccp": m.get("id_ccp"), "tipo_movimiento": m["tipo"],
             "tipo_cfdi": m["tipo_cfdi"], "fecha_hora_salida": m["fecha_hora"],
             "fecha_transaccion": m["fecha_transaccion"], "rfc_receptor": m.get("rfc_receptor"),
             "nombre_receptor": m.get("nombre_receptor"), "productos": [{
                "clave_producto": m["clave_producto"], "clave_subproducto": m.get("clave_subproducto"),
                "descripcion": m["producto"], "cantidad_litros": m["litros"], "importe": m["importe"]}]}
            for m in movements if day_key(m["fecha_hora"]) and day_key(m["fecha_hora"])[:7] == period]
