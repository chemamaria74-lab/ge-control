import json
import re
from io import BytesIO

from starlette.concurrency import run_in_threadpool
from pydantic import Field

from .core import *

_CONCILIACION_PUBLICO_RFC = "XAXX010101000"
_CONCILIACION_COMPACT_METADATA_KEYS = {
    "asistente_nombre",
    "cliente_id",
    "cliente_nombre",
    "cliente_real_nombre",
    "cliente_observado",
    "comentarios",
    "created_by",
    "created_by_area",
    "created_by_internal",
    "created_by_internal_name",
    "descuento",
    "descuento_capturado",
    "descuento_confirmado",
    "descuento_por_litro",
    "descuento_preview",
    "destino_facility_name",
    "destino_nombre",
    "empresa_asignada_nombre",
    "empresa_nombre",
    "fecha_cfdi",
    "fecha_emision",
    "folio",
    "folio_usuario",
    "forma_pago",
    "internal_user_id",
    "is_transfer",
    "iva",
    "litros",
    "metodo_pago",
    "observaciones",
    "operation_type",
    "origen_facility_name",
    "origen_nombre",
    "payment_status",
    "portal",
    "precio_unitario",
    "receptor_nombre",
    "saldo_insoluto",
    "subtotal",
    "tipo_descuento",
    "tipo_operacion",
    "total",
    "usuario_nombre",
}


def _conciliacion_clean_text(value) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:120]


def _conciliacion_public_name_key(value) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(value or "").upper()).strip()


def _conciliacion_extract_observed_client(text: str) -> tuple[str, str]:
    raw = _conciliacion_clean_text(text)
    if not raw:
        return "", ""
    patterns = (
        r"(?:cliente|clienta|nombre|para|referencia|observaci[oó]n|comentario)\s*[:=\-]\s*([^|;\n\r]{3,80})",
        r"(?:cliente|clienta)\s+([^|;\n\r]{3,80})",
    )
    for pattern in patterns:
        match = re.search(pattern, raw, flags=re.IGNORECASE)
        if match:
            candidate = _conciliacion_clean_text(match.group(1))
            if _conciliacion_public_name_key(candidate) not in {"", "PUBLICO EN GENERAL", "PUBLICO GENERAL"}:
                return candidate, "observaciones"
    if _conciliacion_public_name_key(raw) not in {"PUBLICO EN GENERAL", "PUBLICO GENERAL"} and len(raw.split()) >= 2:
        return raw, "observaciones"
    return "", ""


def _conciliacion_real_cliente(row: dict, metadata: dict) -> dict:
    is_public = str(row.get("rfc_receptor") or metadata.get("cliente_rfc") or "").upper() == _CONCILIACION_PUBLICO_RFC
    observed_fields = (
        "cliente_real_nombre",
        "cliente_observado",
        "nombre_cliente_real",
        "cliente_referencia",
        "nota",
        "referencia",
    )
    observed = ""
    source = ""
    if is_public:
        for key in observed_fields:
            candidate = _conciliacion_clean_text(metadata.get(key))
            if candidate and _conciliacion_public_name_key(candidate) not in {"PUBLICO EN GENERAL", "PUBLICO GENERAL"}:
                observed = candidate
                source = key
                break
        if not observed:
            for key in ("comentarios", "observaciones", "nota", "referencia"):
                observed, source = _conciliacion_extract_observed_client(metadata.get(key) or "")
                if observed:
                    break
    base = _conciliacion_clean_text(metadata.get("cliente_nombre") or row.get("nombre_receptor") or row.get("rfc_receptor") or "—")
    return {
        "nombre": observed or base,
        "fuente": source or ("metadata" if base else ""),
        "es_publico_general": is_public,
        "observaciones": _conciliacion_clean_text(metadata.get("observaciones") or metadata.get("comentarios")),
    }


def _conciliacion_discount_info(row: dict, metadata: dict, info: dict) -> dict:
    tipo = str(metadata.get("tipo_descuento") or "").strip()
    litros = float(_money(info.get("litros") or row.get("volumen_litros") or metadata.get("litros") or 0))
    por_litro = float(_money(metadata.get("descuento_por_litro") or 0))
    candidates = [float(_money(row.get("descuento_confirmado") or 0))]
    for key in ("descuento_confirmado", "descuento_preview", "descuento", "descuento_capturado"):
        value = metadata.get(key)
        if isinstance(value, dict):
            value = value.get("total") or value.get("monto") or value.get("descuento_total_aplicado")
        candidates.append(float(_money(value or 0)))
    if por_litro > 0 and litros > 0:
        candidates.append(round(por_litro * litros, 2))
    total_desc = round(max(candidates or [0.0]), 2)
    return {
        "tipo": tipo or ("por_litro" if por_litro > 0 else ""),
        "capturado": float(_money(metadata.get("descuento_capturado") or 0)),
        "por_litro": round(por_litro, 6),
        "total": total_desc,
        "tiene_descuento": total_desc > 0,
    }


def _conciliacion_compact_metadata(metadata: dict) -> dict:
    compact = {}
    for key in _CONCILIACION_COMPACT_METADATA_KEYS:
        if key in metadata:
            compact[key] = metadata.get(key)
    return compact


def _conciliacion_compact_cliente(cliente: dict) -> dict:
    credit = clienteCredit = cliente.get("credito_ppd") if isinstance(cliente.get("credito_ppd"), dict) else {}
    metadata = cliente.get("metadata") if isinstance(cliente.get("metadata"), dict) else {}
    if not credit:
        raw_credit = metadata.get("credito_ppd") or metadata.get("credito") or {}
        credit = raw_credit if isinstance(raw_credit, dict) else {}
    return {
        "id": cliente.get("id"),
        "rfc": cliente.get("rfc"),
        "nombre": cliente.get("nombre"),
        "credito_habilitado": cliente.get("credito_habilitado") or credit.get("credito_habilitado") or credit.get("habilitado") or False,
        "dias_credito": cliente.get("dias_credito") or credit.get("dias_credito") or credit.get("dias") or 0,
        "limite_credito": cliente.get("limite_credito") or credit.get("limite_credito") or credit.get("limite"),
        "credito_notas": cliente.get("credito_notas") or credit.get("credito_notas") or credit.get("notas") or "",
        "metadata": {"credito_ppd": clienteCredit or credit},
    }


def _conciliacion_compact_factura(row: dict) -> dict:
    keys = (
        "id", "user_id", "tenant_id", "perfil_id", "facility_id", "record_uuid", "uuid_sat", "status",
        "fecha_timbrado", "rfc_receptor", "tipo_comprobante", "created_at", "updated_at",
        "email_enviado", "email_destinatario", "email_error", "fecha_factura_key", "realizado_por",
    )
    compact = {key: row.get(key) for key in keys if key in row}
    compact["volumen_litros"] = float(_money(row.get("volumen_litros") or 0))
    compact["importe"] = float(_money(row.get("importe") or 0))
    compact["metadata"] = _conciliacion_compact_metadata(row.get("metadata") if isinstance(row.get("metadata"), dict) else {})
    for key in (
        "payment_info",
        "fiscal_status",
        "bank_reconciliation",
        "issuer_info",
        "complementos_pago",
        "latest_complemento_pago",
        "cliente_real",
        "cliente_display",
        "observaciones",
        "discount_info",
    ):
        if key in row:
            compact[key] = row.get(key)
    return compact

@router.get("/internal-auth/gas-lp/conciliacion/perfiles")
async def gas_lp_conciliacion_perfiles(token: str):
    if str(token or "").count(".") == 2:
        uid = verify_token(token)
        if not uid:
            raise HTTPException(401, "Sesión inválida o expirada.")
        access = _resolve_active_module_access(uid, "gas_lp", access_token=token)
        role = (access.get("role") or "").lower()
        if role not in {"admin", "conciliacion", "asistente_facturacion"}:
            raise HTTPException(403, "Tu usuario no tiene acceso a conciliación Gas LP.")
        perfiles = _gas_lp_conciliacion_visible_profiles(uid, access, token)
        perfil_id = None if role == "admin" else access.get("perfil_id")
        return JSONResponse({"ok": True, "perfil_id": perfil_id, "perfiles": perfiles})

    ctx = _gas_lp_conciliacion_context(token)
    user = ctx["user"]
    profile = _gas_lp_profile(user, require_module_marker=True)
    perfiles = [{"id": profile.get("id"), "nombre": profile.get("nombre"), "rfc": profile.get("rfc"), "descripcion": ""}]
    return JSONResponse({"ok": True, "perfil_id": user.get("perfil_id"), "perfiles": perfiles})


def _lux_pemex_purchase_pdf(content: bytes) -> dict:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(content))
    text = "\n".join(page.extract_text() or "" for page in reader.pages[:3]).upper()
    rfc_label = r"R\s*\.\s*F\s*\.\s*C\s*\.?\s*:?\s*"
    items = re.findall(
        r"([\d,]+(?:\.\d+)?)\s+LITROS\s+PRECIO DE VENTA DE GAS LP\s*\.?\s*"
        r"BASE DEL C[ÁA]LCULO\s*\[([\d,]+(?:\.\d+)?)\]",
        text,
    )
    supplier = re.search(rfc_label + r"PME380607P35\b", text)
    buyer = re.search(rfc_label + r"(?:CLAVE DE CLIENTE\s+)?GLU760309457\b", text)
    if len(items) != 1 or not supplier or not buyer:
        raise ValueError("No se encontró una línea de Gas LP en un PDF de Pemex a Gas Lux. Si es escaneado, usa el XML.")
    liters, cost = (value.replace(",", "") for value in items[0])
    weight = re.search(r"EQUIVALENCIA EN TONELADAS\s+([\d,.]+)", text)
    permit = re.search(r"PERMISO DE COMERCIALIZACI[ÓO]N\s*:?\s*([A-Z0-9/]+)", text)
    uuid = re.search(r"\b[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}\b", text)
    folio = re.search(r"FOLIO\s+FL\s+(\d+)", text)
    total = re.search(r"\([^()]*\bPESOS\s+\d{2}\s*/\s*100\s+M\.?N\.?\s*\)\s*\$?\s*([\d,]+\.\d{2})\b", text)
    return {
        "litros": liters, "costo": cost, "proveedor": "Petróleos Mexicanos",
        "total_compra": total[1].replace(",", "") if total else None,
        "rfc_proveedor": "PME380607P35",
        "rfc_receptor": "GLU760309457",
        "kilos": float(weight[1].replace(",", "")) * 1000 if weight else None,
        "permiso_proveedor": permit[1] if permit else "",
        "uuid": uuid[0] if uuid else "",
        "folio": f"FL {folio[1]}" if folio else "",
    }


@router.post("/internal-auth/gas-lp/conciliacion/mayoreo/leer-pdf")
async def gas_lp_mayoreo_leer_pdf(request: Request, token: str, perfil_id: int | None = None):
    ctx = _gas_lp_conciliacion_context(token, perfil_id=perfil_id)
    profile = _gas_lp_profile(ctx["user"], require_module_marker=True)
    if str(profile.get("rfc") or "").strip().upper() != "GLU760309457":
        raise HTTPException(403, "Mayoreo está habilitado para Gas Lux.")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > 2_000_000:
            raise HTTPException(413, "El PDF debe pesar hasta 2 MB.")
        content.extend(chunk)
    if not content.startswith(b"%PDF-"):
        raise HTTPException(400, "Selecciona un archivo PDF válido.")
    try:
        return await run_in_threadpool(_lux_pemex_purchase_pdf, bytes(content))
    except Exception as exc:
        raise HTTPException(422, "No se pudo leer el PDF de compra de Pemex a Gas Lux. Intenta con el XML.") from exc


def _lux_wholesale_write_context(token, perfil_id):
    ctx = _gas_lp_conciliacion_context(token, write=True, perfil_id=perfil_id)
    profile = _gas_lp_profile(ctx["user"], require_module_marker=True)
    if str(profile.get("rfc") or "").strip().upper() != "GLU760309457":
        raise HTTPException(403, "Mayoreo está habilitado para Gas Lux.")
    return ctx


LUX_COMMERCIALIZATION_PERMIT_PATTERN = r"^(?:H|LP)/[0-9]+/COM/[0-9]{4}$"


class LuxCommercializerSettings(BaseModel):
    permiso_lux: str = Field(pattern=LUX_COMMERCIALIZATION_PERMIT_PATTERN)
    domicilio_atencion: str = Field(default="", max_length=90, pattern=r"^[^\r\n]*$")
    telefono_atencion: str = Field(default="", max_length=24, pattern=r"^[+0-9() .\-]*$")
    correo_atencion: str = Field(default="", max_length=72, pattern=r"^(?:[^\s@]+@[^\s@]+\.[^\s@]+)?$")
    telefono_emergencias: str = Field(default="", max_length=24, pattern=r"^[+0-9() .\-]*$")
    instrucciones_pago: str = Field(default="", max_length=100, pattern=r"^[^\r\n]*$")


@router.get("/internal-auth/gas-lp/conciliacion/mayoreo/comercializador")
async def gas_lp_mayoreo_comercializador(token: str, perfil_id: int | None = None):
    user = _lux_wholesale_write_context(token, perfil_id)["user"]
    rows = (get_supabase_admin().table("zc_settings").select("data")
            .eq("user_id", user["owner_user_id"]).eq("perfil_id", user["perfil_id"])
            .limit(1).execute().data or [])
    data = (rows[0].get("data") or {}) if rows else {}
    printed = data.get("mayoreo_datos_impresos")
    printed = printed if isinstance(printed, dict) else {}
    return {
        **{key: str(printed.get(key) or "") for key in LuxCommercializerSettings.model_fields if key != "permiso_lux"},
        "permiso_lux": data.get("mayoreo_permiso_comercializacion") or "",
    }


@router.put("/internal-auth/gas-lp/conciliacion/mayoreo/comercializador")
async def gas_lp_mayoreo_guardar_comercializador(payload: LuxCommercializerSettings, token: str, perfil_id: int | None = None):
    user = _lux_wholesale_write_context(token, perfil_id)["user"]
    owner, profile = user["owner_user_id"], user["perfil_id"]
    sb = get_supabase_admin()
    rows = (sb.table("zc_settings").select("data,updated_at")
            .eq("user_id", owner).eq("perfil_id", profile).limit(1).execute().data or [])
    data = dict(rows[0].get("data") or {}) if rows else {}
    data["mayoreo_permiso_comercializacion"] = payload.permiso_lux
    data["mayoreo_datos_impresos"] = payload.model_dump(exclude={"permiso_lux"})
    values = {"data": data, "updated_at": datetime.now(timezone.utc).isoformat()}
    if rows:
        query = sb.table("zc_settings").update(values).eq("user_id", owner).eq("perfil_id", profile)
        version = rows[0].get("updated_at")
        query = query.eq("updated_at", version) if version else query.is_("updated_at", "null")
        if not query.execute().data:
            raise HTTPException(409, "La configuración cambió. Vuelve a cargar los datos antes de guardar.")
    else:
        sb.table("zc_settings").insert({**values, "user_id": owner, "perfil_id": profile}).execute()
    return payload.model_dump()


@router.get("/internal-auth/gas-lp/conciliacion/mayoreo/opciones")
async def gas_lp_mayoreo_opciones(token: str, perfil_id: int | None = None):
    user = _lux_wholesale_write_context(token, perfil_id)["user"]
    clients = _lux_wholesale_clients(user, "id,nombre,rfc,cp,regimen_fiscal,uso_cfdi,email_facturacion,metadata").contains("metadata", {"cliente_mayoreo": True}).order("nombre").execute().data or []
    for client in clients:
        metadata = client.pop("metadata", None) or {}
        client["email_adicional"] = metadata.get("email_adicional_1") or next(iter(metadata.get("invoice_email_additional") or []), "")
    return {"clientes": clients}


def _lux_wholesale_clients(user, columns):
    return (
        get_supabase_admin().table("gas_lp_clientes_facturacion").select(columns)
        .eq("user_id", user["owner_user_id"]).eq("tenant_id", user["tenant_id"])
        .eq("perfil_id", user["perfil_id"]).eq("activo", True).neq("rfc", "XAXX010101000")
    )


@router.post("/internal-auth/gas-lp/conciliacion/mayoreo/clientes")
async def gas_lp_mayoreo_agregar_cliente(payload: GasLpInternalClientePayload, token: str, perfil_id: int | None = None):
    user = _lux_wholesale_write_context(token, perfil_id)["user"]
    rfc = _clean_rfc(payload.rfc)
    if rfc in {"XAXX010101000", "XEXX010101000"}:
        raise HTTPException(422, "Captura el RFC propio del cliente de Mayoreo.")
    if not payload.email.strip():
        raise HTTPException(422, "Captura el correo principal del cliente.")
    row = _gas_lp_cliente_row(user, payload)
    if not row.get("email_facturacion"):
        raise HTTPException(422, "Captura un correo principal válido.")
    rows = _lux_wholesale_clients(user, "id,metadata").eq("rfc", rfc).limit(2).execute().data or []
    if len(rows) > 1:
        raise HTTPException(422, "El RFC debe corresponder a un solo cliente activo de Gas Lux.")
    if not rows:
        row["metadata"]["cliente_mayoreo"] = True
        get_supabase_admin().table("gas_lp_clientes_facturacion").insert(row).execute()
        return {"ok": True}
    client = rows[0]
    metadata = client.get("metadata") or {}
    fiscal_fields = ("nombre", "cp", "regimen_fiscal", "uso_cfdi", "email_facturacion")
    email_fields = ("email", "email_facturacion", "correo", "invoice_email_additional", "email_adicional_1", "email_adicional_2")
    updates = {key: row[key] for key in fiscal_fields}
    updates["metadata"] = {**metadata, **{key: row["metadata"][key] for key in email_fields}, "cliente_mayoreo": True}
    query = (get_supabase_admin().table("gas_lp_clientes_facturacion")
        .update(updates)
        .eq("id", client["id"]).eq("user_id", user["owner_user_id"])
        .eq("tenant_id", user["tenant_id"]).eq("perfil_id", user["perfil_id"]))
    query = query.eq("metadata", json.dumps(metadata)) if client.get("metadata") is not None else query.is_("metadata", "null")
    if not query.execute().data:
        raise HTTPException(409, "El cliente cambió. Vuelve a intentar.")
    return {"ok": True}


class LuxWholesaleSale(BaseModel):
    compra_uuid: str = Field(pattern=r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
    cliente_id: int = Field(gt=0)
    litros: float = Field(gt=0, allow_inf_nan=False)
    precio_con_iva: float = Field(gt=0, allow_inf_nan=False)
    metodo_pago: str = Field(pattern=r"^(PUE|PPD)$")
    forma_pago: str = Field(pattern=r"^(01|02|03|04|28|99)$")
    total_preview: float = Field(gt=0, allow_inf_nan=False)
    permiso_lux: str = Field(pattern=LUX_COMMERCIALIZATION_PERMIT_PATTERN)


@router.get("/internal-auth/gas-lp/conciliacion/mayoreo/facturas")
async def gas_lp_mayoreo_facturas(token: str, periodo: str, perfil_id: int | None = None):
    ctx = _gas_lp_conciliacion_context(token, perfil_id=perfil_id)
    user = ctx["user"]
    profile = _gas_lp_profile(user, require_module_marker=True)
    if str(profile.get("rfc") or "").strip().upper() != "GLU760309457":
        raise HTTPException(403, "Mayoreo está habilitado para Gas Lux.")
    bounds = _gas_lp_realized_month_range(periodo) if re.fullmatch(r"[0-9]{4}-[0-9]{2}", periodo) else None
    if not bounds:
        raise HTTPException(422, "Selecciona un mes válido.")
    query = (
        get_supabase_admin().table("gas_lp_facturas")
        .select("id,record_uuid,uuid_sat,fecha_timbrado,cliente_nombre,rfc_receptor,volumen_litros,total,metodo_pago,forma_pago,status,metadata")
        .eq("tenant_id", user["tenant_id"]).eq("perfil_id", user["perfil_id"])
        .or_("created_from.eq.wholesale_direct,metadata->>created_from.eq.wholesale_direct,metadata->>mayoreo_confirmado.eq.true")
        .gte("fecha_timbrado", bounds[0]).lt("fecha_timbrado", bounds[1])
        .order("fecha_timbrado", desc=True).order("id", desc=True)
    )
    invoices = []
    page_size = 500
    while True:
        rows = query.range(len(invoices), len(invoices) + page_size - 1).execute().data or []
        for row in rows:
            row["folio"] = _gas_lp_factura_folio_label(row)
            row.pop("metadata", None)
        invoices.extend(rows)
        if len(rows) < page_size:
            return {"facturas": invoices}


@router.post("/internal-auth/gas-lp/conciliacion/mayoreo/refacturar")
async def gas_lp_mayoreo_refacturar(payload: LuxWholesaleSale, token: str, perfil_id: int | None = None):
    from .timbrado import _gas_lp_internal_crear_factura_impl

    ctx = _lux_wholesale_write_context(token, perfil_id)
    config = await gas_lp_mayoreo_comercializador(token, perfil_id)
    permit = config["permiso_lux"]
    if not permit or permit != payload.permiso_lux:
        raise HTTPException(409, "El permiso de Gas Lux cambió o falta. Revisa Datos del comercializador y vuelve a verificar la venta.")
    client = (_lux_wholesale_clients(ctx["user"], "*")
        .eq("id", payload.cliente_id).contains("metadata", {"cliente_mayoreo": True}).limit(1).execute().data or [])
    if not client or not _customer_invoice_recipients(client[0]):
        raise HTTPException(422, "Selecciona un cliente de mayoreo con correo registrado.")
    if (payload.metodo_pago == "PPD") != (payload.forma_pago == "99"):
        raise HTTPException(400, "Revisa el método y la forma de pago.")
    printed_lines = [f"Permiso de comercialización Gas Lux: {permit}"]
    for key, label in (
        ("domicilio_atencion", "Domicilio de atención"),
        ("telefono_atencion", "Teléfono de atención"),
        ("correo_atencion", "Correo de atención"),
        ("telefono_emergencias", "Emergencias"),
        ("instrucciones_pago", "Instrucciones de pago"),
    ):
        if config[key]:
            printed_lines.append(f"{label}: {config[key]}")
    sale = GasLpInternalFacturaPayload(
        cliente_id=payload.cliente_id,
        litros=payload.litros,
        precio_unitario=payload.precio_con_iva,
        metodo_pago=payload.metodo_pago,
        forma_pago=payload.forma_pago,
        total_preview=payload.total_preview,
        comentarios="\n".join(printed_lines),
        enviar_correo=True,
    )
    return await _gas_lp_internal_crear_factura_impl(
        sale, token, authorized_context=ctx, wholesale_direct=True,
        wholesale_purchase_uuid=payload.compra_uuid.lower(),
    )


@router.get("/internal-auth/gas-lp/conciliacion/facilities")
async def gas_lp_conciliacion_facilities(token: str, perfil_id: int | None = None):
    ctx = _gas_lp_conciliacion_context(token, perfil_id=perfil_id)
    user = ctx["user"]
    rows = _gas_lp_admin_facilities(user)
    settings = _gas_lp_settings(user.get("owner_user_id"), int(user.get("perfil_id")))
    precio_venta_litro, precio_venta_litro_configurado = _configured_setting(
        settings,
        ("precio_venta_litro", "PrecioVentaLitro", "precio_default_litro", "precio_litro"),
    )
    return JSONResponse({
        "ok": True,
        "facilities": rows,
        "precio_venta_litro": precio_venta_litro,
        "precio_venta_litro_configurado": precio_venta_litro_configurado,
    })


def _conciliacion_dashboard_scope(row, facilities):
    """Classify by the recorded issuing installation, never by customer or series."""
    md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    fid = _safe_int_id(row.get("facility_id") or row.get("origen_facility_id") or md.get("origen_facility_id"))
    facility = facilities.get(fid, {})
    kind = str(facility.get("tipo_instalacion") or "").lower().strip()
    permit = str(facility.get("num_permiso") or "").upper()
    if kind in {"estacion", "estación", "expendio"} or "/EXP/" in permit:
        group = "estaciones"
    elif kind == "planta" or "/DIST/PLA/" in permit:
        group = "plantas"
    else:
        group = "sin_clasificar"
    name = facility.get("nombre") or (f"Instalación #{fid} sin clasificar" if fid else "Sin instalación registrada")
    return group, str(fid or 0), name


def _conciliacion_dashboard_breakdown(rows, pending_rows, facilities, complements, clients, today_key):
    def blank():
        return dict(facturas=0, total_facturado=Decimal("0"), litros_facturados=Decimal("0"), descuentos_periodo=Decimal("0"),
                    ppd_facturado_periodo=Decimal("0"), ppd_litros_periodo=Decimal("0"), ppd_facturas_periodo=0,
                    ppd_pendiente_periodo_actual=Decimal("0"),
                    credito_estimado=Decimal("0"), complementos_pendientes=0, facturas_vencidas=0,
                    facturas_vigentes=0, traspasos=0, total_traspasos=Decimal("0"), litros_traspasos=Decimal("0"), canceladas=0,
                    otros_documentos=0)
    groups = {key: blank() for key in ("todas", "plantas", "estaciones", "sin_clasificar")}
    detail = {}
    facilities = {_safe_int_id(f.get("id")): f for f in facilities if _safe_int_id(f.get("id"))}
    clients_by_id = {_safe_int_id(c.get("id")): c for c in clients if _safe_int_id(c.get("id"))}
    clients_by_rfc = {str(c.get("rfc") or "").upper(): c for c in clients if c.get("rfc")}
    period_ids = {_safe_int_id(r.get("id")) for r in rows}
    combined = { _safe_int_id(r.get("id")): r for r in pending_rows }
    combined.update({_safe_int_id(r.get("id")): r for r in rows})
    for rid, row in combined.items():
        if not rid:
            continue
        group, fid, name = _conciliacion_dashboard_scope(row, facilities)
        item = detail.setdefault(fid, {"id": fid, "nombre": name, "grupo": group, "kpis": blank()})
        targets = (groups["todas"], groups[group], item["kpis"])
        md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        in_period = rid in period_ids
        info = _factura_payment_info(row)
        amount = _money(info["total"])
        liters = info["litros"]
        cancelled = _gas_lp_factura_fiscal_status_info(row)["code"] == "cancelada" or _gas_lp_factura_cancelada(row)
        transfer = bool(row.get("is_transfer") or md.get("is_transfer") or
                        str(row.get("tipo_operacion") or md.get("tipo_operacion") or "").lower() == "traspaso" or
                        md.get("operation_type") == "transfer")
        kind = str(row.get("tipo_comprobante") or md.get("tipo_comprobante") or "").upper()
        if in_period:
            if cancelled:
                for target in targets:
                    target["canceladas"] += 1
            elif transfer:
                for target in targets:
                    target["traspasos"] += 1
                    target["total_traspasos"] += amount
                    target["litros_traspasos"] += liters
            elif kind not in {"I", ""} or not row.get("uuid_sat"):
                for target in targets:
                    target["otros_documentos"] += 1
            else:
                discount = _money(_conciliacion_discount_info(row, md, info)["total"])
                for target in targets:
                    target["facturas"] += 1
                    target["total_facturado"] += amount
                    target["litros_facturados"] += liters
                    target["descuentos_periodo"] += discount
                    if info["metodo_pago"] == "PPD":
                        target["ppd_facturado_periodo"] += amount
                        target["ppd_litros_periodo"] += liters
                        target["ppd_facturas_periodo"] += 1
        if cancelled or transfer or kind not in {"I", ""} or not row.get("uuid_sat") or info["metodo_pago"] != "PPD":
            continue
        comps = complements.get(rid, [])
        latest = comps[0] if comps else {}
        saldo = _money(latest["saldo_insoluto"] if latest.get("saldo_insoluto") not in (None, "") else info["saldo_insoluto"])
        if saldo <= 0:
            continue
        client = clients_by_id.get(_safe_int_id(row.get("cliente_id") or md.get("cliente_id"))) or clients_by_rfc.get(str(row.get("rfc_receptor") or "").upper()) or {}
        try:
            days = int(float(client.get("dias_credito") or 0))
            due = (datetime.strptime(_gas_lp_factura_date_key(row), "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d") if days > 0 else ""
        except (ValueError, TypeError):
            due = ""
        for target in targets:
            target["credito_estimado"] += saldo
            if in_period:
                target["ppd_pendiente_periodo_actual"] += saldo
            target["complementos_pendientes"] += 1
            target["facturas_vencidas" if due and due < today_key else "facturas_vigentes"] += 1
    def serialize(kpis):
        return {k: float(v.quantize(Decimal("0.01"))) if isinstance(v, Decimal) else v for k, v in kpis.items()}
    return {"scopes": {k: serialize(v) for k, v in groups.items()},
            "facilities": [{**item, "kpis": serialize(item["kpis"])} for item in sorted(detail.values(), key=lambda v: (v["grupo"], v["nombre"]))]}


def _conciliacion_dashboard_load(token, periodo, perfil_id, fecha_base):
    ctx = _gas_lp_conciliacion_context(token, perfil_id=perfil_id)
    user = ctx["user"]
    profile = _gas_lp_profile(user, require_module_marker=True)
    month = (periodo or datetime.now().strftime("%Y-%m"))[:7]
    if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", month):
        raise HTTPException(400, "Periodo inválido.")
    if fecha_base not in {"timbrado", "emision"}:
        raise HTTPException(400, "Fecha base inválida.")
    sb = get_supabase_admin()
    # The dashboard needs amounts and statuses, not PDFs, XML, bank links or full documents.
    projection = ("id,tenant_id,perfil_id,facility_id,origen_facility_id,rfc_receptor,uuid_sat,"
                  "fecha_timbrado,fecha_emision,created_at,status,tipo_comprobante,volumen_litros,"
                  "importe,total,subtotal,iva,descuento_total,descuento_confirmado,descuento_por_litro,"
                  "tipo_descuento,litros_confirmados,metodo_pago,forma_pago,saldo_insoluto,"
                  "payment_status,tipo_operacion,is_transfer,cliente_id,metadata,rfc_emisor,empresa_rfc")
    common = dict(limit=GAS_LP_LIST_LIMIT_MAX, include_carta_porte=False, select=projection,
                  company_fallback=False, visibility_log=False)
    rows = _gas_lp_company_facturas_rows(sb, user, profile, month=month, month_by_stamped=fecha_base == "timbrado", fetch_all=True, **common)
    pending = _gas_lp_company_facturas_rows(sb, user, profile, ppd_pending=True, ppd_prefilter=True, **common)
    rows = [r for r in rows if _gas_lp_factura_matches_company(r, user, profile)]
    pending = [r for r in pending if _gas_lp_factura_matches_company(r, user, profile)]
    comp_ids = list({_safe_int_id(r.get("id")) for r in pending + rows if _gas_lp_factura_metodo_pago(r) == "PPD"} - {None, 0})
    complements = _gas_lp_complementos_por_factura(sb, comp_ids, chunk_size=200)
    query = sb.table("gas_lp_clientes_facturacion").select(GAS_LP_CLIENTES_LIST_SELECT).eq("user_id", user.get("owner_user_id")).eq("perfil_id", user.get("perfil_id")).eq("activo", True)
    query = query.eq("tenant_id", user["tenant_id"]) if user.get("tenant_id") else query.is_("tenant_id", "null")
    clients = [_normalize_gas_lp_cliente_credit(c) for c in (query.execute().data or [])]
    result = _conciliacion_dashboard_breakdown(rows, pending, _gas_lp_admin_facilities(user), complements, clients, datetime.now().strftime("%Y-%m-%d"))
    return {"ok": True, "periodo": month, "fecha_base": fecha_base, **result}


@router.get("/internal-auth/gas-lp/conciliacion/dashboard")
async def gas_lp_conciliacion_dashboard(token: str, periodo: str | None = None, perfil_id: int | None = None, fecha_base: str = "timbrado"):
    return await run_in_threadpool(_conciliacion_dashboard_load, token, periodo, perfil_id, fecha_base)


@router.get("/internal-auth/gas-lp/conciliacion/summary")
async def gas_lp_conciliacion_summary(token: str, periodo: str | None = None, perfil_id: int | None = None):
    ctx = _gas_lp_conciliacion_context(token, perfil_id=perfil_id)
    user = ctx["user"]
    profile = _gas_lp_profile(user, require_module_marker=True)
    month = (periodo or datetime.now().strftime("%Y-%m"))[:7]
    sb = get_supabase_admin()
    try:
        rows = _gas_lp_company_facturas_rows(
            sb,
            user,
            profile,
            month=month,
            month_by_stamped=True,
            fetch_all=True,
            limit=GAS_LP_LIST_LIMIT_MAX,
            include_carta_porte=False,
            select=GAS_LP_FACTURAS_LIST_SELECT + ",xml_content",
            company_fallback=True,
            visibility_log=False,
        )
        ppd_pending_rows = _gas_lp_company_facturas_rows(
            sb,
            user,
            profile,
            month="",
            limit=GAS_LP_LIST_LIMIT_MAX,
            include_carta_porte=False,
            select=GAS_LP_FACTURAS_LIST_SELECT,
            company_fallback=True,
            visibility_log=False,
            ppd_pending=True,
        )
    except Exception as exc:
        raise _safe_internal_error("gas_lp_conciliacion_summary", exc)
    rows_by_id = {_safe_int_id(row.get("id")): row for row in rows if _safe_int_id(row.get("id"))}
    combined_rows = list(rows)
    for row in ppd_pending_rows:
        row_id = _safe_int_id(row.get("id"))
        if row_id and row_id not in rows_by_id:
            combined_rows.append(row)
            rows_by_id[row_id] = row
    _gas_lp_attach_internal_creators(sb, combined_rows)
    comp_by_factura = _gas_lp_complementos_por_factura(sb, [_safe_int_id(r.get("id")) for r in combined_rows if _safe_int_id(r.get("id"))])
    try:
        clientes_query = (
            sb.table("gas_lp_clientes_facturacion")
            .select(GAS_LP_CLIENTES_LIST_SELECT)
            .eq("user_id", user.get("owner_user_id"))
            .eq("perfil_id", user.get("perfil_id"))
            .eq("activo", True)
        )
        if user.get("tenant_id"):
            clientes_query = clientes_query.eq("tenant_id", user.get("tenant_id"))
        else:
            clientes_query = clientes_query.is_("tenant_id", "null")
        clientes = clientes_query.order("nombre", desc=False).execute().data or []
        clientes = [_normalize_gas_lp_cliente_credit(row) for row in clientes]
    except Exception as exc:
        logger.warning(
            "gas_lp_conciliacion_clientes_credito_skipped tenant=%s perfil=%s err=%s",
            user.get("tenant_id"),
            user.get("perfil_id"),
            exc,
        )
        clientes = []
    factura_ids = [_safe_int_id(r.get("id")) for r in combined_rows if _safe_int_id(r.get("id"))]
    try:
        bank_rows = (
            sb.table("gas_lp_invoice_bank_reconciliations")
            .select("id,factura_id,amount,difference,status,payment_detected_at,confirmed_by,confirmed_by_name,confirmed_at,reference_note,comment,updated_at")
            .in_("factura_id", factura_ids)
            .execute()
            .data
            or []
        ) if factura_ids else []
    except Exception as exc:
        logger.warning("gas_lp_conciliacion_bank_reconciliations_skipped perfil=%s err=%s", user.get("perfil_id"), exc)
        bank_rows = []
    bank_by_factura = {_safe_int_id(row.get("factura_id")): row for row in bank_rows}
    clientes_compactos = [_conciliacion_compact_cliente(row) for row in clientes]
    clientes_by_id = {_safe_int_id(c.get("id")): c for c in clientes_compactos if _safe_int_id(c.get("id"))}
    clientes_by_rfc = {str(c.get("rfc") or "").upper(): c for c in clientes_compactos if c.get("rfc")}
    total = credito = publico = complementos_pendientes = 0.0
    descuentos_periodo = facturas_con_descuento = publico_observado = 0
    credito_pagado = saldo_vencido = 0.0
    facturas_vencidas = facturas_vigentes = 0
    clientes_con_saldo = set()
    today_key = datetime.now().strftime("%Y-%m-%d")
    period_ids = {_safe_int_id(row.get("id")) for row in rows if _safe_int_id(row.get("id"))}
    for row in combined_rows:
        in_period = _safe_int_id(row.get("id")) in period_ids
        md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        info = _factura_payment_info(row)
        row["fecha_factura_key"] = str(row.get("fecha_timbrado") or row.get("created_at") or "")[:10]
        row["payment_info"] = _payment_info_json(info)
        row["fiscal_status"] = _gas_lp_factura_fiscal_status_info(row)
        bank_row = bank_by_factura.get(_safe_int_id(row.get("id"))) or {}
        row["bank_reconciliation"] = {
            "id": bank_row.get("id"),
            "factura_id": bank_row.get("factura_id") or row.get("id"),
            "amount": float(_money(bank_row.get("amount") or 0)),
            "difference": float(_money(bank_row.get("difference") or 0)),
            "status": str(bank_row.get("status") or "pendiente"),
            "payment_detected_at": bank_row.get("payment_detected_at") or "",
            "confirmed_by": bank_row.get("confirmed_by") or "",
            "confirmed_by_name": bank_row.get("confirmed_by_name") or "",
            "confirmed_at": bank_row.get("confirmed_at") or "",
            "reference_note": bank_row.get("reference_note") or "",
            "comment": bank_row.get("comment") or "",
            "updated_at": bank_row.get("updated_at") or "",
        }
        row["issuer_info"] = {
            "rfc": _gas_lp_factura_emisor_rfc(row),
            "nombre": _gas_lp_factura_emisor_nombre(row),
        }
        row["realizado_por"] = _gas_lp_factura_realizado_por(row)
        comps = comp_by_factura.get(_safe_int_id(row.get("id")), [])
        row["complementos_pago"] = comps
        if comps:
            row["latest_complemento_pago"] = comps[0]
            latest_saldo = comps[0].get("saldo_insoluto")
            if latest_saldo not in {None, ""}:
                info["saldo_insoluto"] = _money(latest_saldo)
                info["payment_status"] = "pagado_con_complemento" if _money(latest_saldo) <= 0 else "parcial_con_complemento"
                row["payment_info"] = _payment_info_json(info)
        cliente_real = _conciliacion_real_cliente(row, md)
        row["cliente_real"] = cliente_real
        row["cliente_display"] = cliente_real["nombre"]
        row["observaciones"] = cliente_real.get("observaciones") or ""
        discount_info = _conciliacion_discount_info(row, md, info)
        row["discount_info"] = discount_info
        if str(row.get("status") or "").lower().startswith("cancel"):
            continue
        amount = float(info["total"])
        if in_period:
            total += amount
        if in_period and discount_info["tiene_descuento"]:
            descuentos_periodo += discount_info["total"]
            facturas_con_descuento += 1
        if in_period and cliente_real["es_publico_general"]:
            publico += amount
            if cliente_real.get("fuente") and cliente_real.get("fuente") != "metadata":
                publico_observado += 1
        if info["metodo_pago"] == "PPD" or str(md.get("metodo_pago") or "").upper() == "PPD":
            saldo = float(info["saldo_insoluto"])
            if saldo > 0:
                credito += saldo
                complementos_pendientes += 1
                cliente = clientes_by_id.get(_safe_int_id(md.get("cliente_id"))) or clientes_by_rfc.get(str(row.get("rfc_receptor") or "").upper()) or {}
                cliente_key = str(cliente.get("id") or row.get("rfc_receptor") or cliente_real.get("nombre") or row.get("id"))
                clientes_con_saldo.add(cliente_key)
                dias_credito = int(float(cliente.get("dias_credito") or 0))
                vencimiento = ""
                if dias_credito > 0:
                    emision_key = row.get("fecha_factura_key") or ""
                    try:
                        venc = datetime.strptime(emision_key[:10], "%Y-%m-%d")
                        vencimiento = (venc + timedelta(days=dias_credito)).strftime("%Y-%m-%d")
                    except Exception:
                        vencimiento = ""
                if vencimiento and vencimiento < today_key:
                    facturas_vencidas += 1
                    saldo_vencido += saldo
                else:
                    facturas_vigentes += 1
            credito_pagado += max(0.0, amount - saldo)
    facturas_compactas = [_conciliacion_compact_factura(row) for row in rows]
    ppd_diagnostics = {}
    for row in combined_rows:
        reason = _gas_lp_factura_pending_ppd_reason(row)
        ppd_diagnostics[reason] = ppd_diagnostics.get(reason, 0) + 1
    ppd_pendientes_compactas = [_conciliacion_compact_factura(row) for row in combined_rows if _gas_lp_factura_is_pending_ppd(row)]
    return JSONResponse({
        "ok": True,
        "periodo": month,
        "company": {"id": profile.get("id"), "name": profile.get("nombre"), "rfc": profile.get("rfc")},
        "kpis": {
            "facturas": len(rows),
            "total_facturado": round(total, 2),
            "credito_estimado": round(credito, 2),
            "publico_general": round(publico, 2),
            "complementos_pendientes": int(complementos_pendientes),
            "credito_pendiente": round(credito, 2),
            "credito_pagado": round(credito_pagado, 2),
            "clientes_con_saldo": len(clientes_con_saldo),
            "facturas_ppd_pendientes": int(complementos_pendientes),
            "facturas_vencidas": int(facturas_vencidas),
            "facturas_vigentes": int(facturas_vigentes),
            "saldo_vencido": round(saldo_vencido, 2),
            "descuentos_periodo": round(descuentos_periodo, 2),
            "facturas_con_descuento": int(facturas_con_descuento),
            "publico_general_con_cliente_observado": int(publico_observado),
        },
        "credito_summary": {
            "pendiente": round(credito, 2),
            "pagado": round(credito_pagado, 2),
            "clientes_con_saldo": len(clientes_con_saldo),
            "facturas_vencidas": int(facturas_vencidas),
            "facturas_vigentes": int(facturas_vigentes),
            "saldo_vencido": round(saldo_vencido, 2),
        },
        "descuentos_summary": {
            "total": round(descuentos_periodo, 2),
            "facturas": int(facturas_con_descuento),
            "publico_general_observado": int(publico_observado),
        },
        "facturas": facturas_compactas,
        "ppd_pendientes": ppd_pendientes_compactas,
        "ppd_diagnostics": ppd_diagnostics,
        "clientes": clientes_compactos,
    })


@router.post("/internal-auth/gas-lp/conciliacion/facturar-publico-general")
async def gas_lp_conciliacion_facturar_publico_general(payload: GasLpConciliacionPublicoGeneralPayload, token: str, perfil_id: int | None = None):
    ctx = _gas_lp_conciliacion_context(token, write=True, perfil_id=perfil_id)
    user = ctx["user"]
    profile = _gas_lp_profile(user, require_module_marker=True)
    settings = _gas_lp_settings(user.get("owner_user_id"), int(user.get("perfil_id")))
    issuer = _require_gas_lp_issuer(profile, settings)
    receptor = _public_general_receptor(issuer["cp"])
    sb = get_supabase_admin()
    serie_factura = "F"
    folio_factura = _gas_lp_next_invoice_folio(sb, user, serie_factura)
    facilities_by_id = {
        int(f["id"]): f
        for f in _gas_lp_admin_facilities(user)
        if f.get("id") is not None
    }
    origen = facilities_by_id.get(int(payload.facility_id or 0), {})
    if not origen:
        raise HTTPException(400, "Selecciona la instalación origen para timbrar Público en General.")
    hyp_mode = _gas_lp_hyp_mode()
    hyp = {}
    if hyp_mode == "required":
        hyp = _gas_lp_hyp_from_facility(origen, GAS_LP_CLAVE_PROD_SERV)
    informacion_global = None
    if payload.factura_global:
        informacion_global = {
            "periodicidad": payload.informacion_global_periodicidad,
            "meses": payload.informacion_global_meses,
            "anio": payload.informacion_global_anio,
        }
    concepto_cfdi = "LITRO DE GAS LP" if hyp_mode == "disabled" else "Gas licuado de petróleo"
    xml, totals = _build_gas_lp_consumo_xml(
        issuer=issuer,
        receptor=receptor,
        litros=payload.litros,
        precio_unitario=payload.precio_unitario,
        concepto=concepto_cfdi,
        forma_pago=payload.forma_pago,
        metodo_pago=payload.metodo_pago,
        descuento=payload.descuento,
        descuento_total_base=payload.descuento_capturado if str(payload.tipo_descuento or "").strip().lower() == "total_pesos" else None,
        iva_rate=payload.iva_rate,
        serie=serie_factura,
        folio=folio_factura,
        comentarios=payload.comentarios,
        fecha=payload.fecha,
        clave_prod_serv=GAS_LP_CLAVE_PROD_SERV,
        no_identificacion="GLP-LTR",
        unidad="Litro",
        hyp=hyp,
        informacion_global=informacion_global,
    )
    _gas_lp_validate_invoice_preview_totals(
        payload,
        totals,
        context="conciliacion_publico_general",
        cliente_tipo="publico_general",
        cliente=receptor.get("nombre") or "",
        rfc=receptor.get("rfc") or "",
        instalacion=origen.get("nombre") or origen.get("clave_instalacion") or str(payload.facility_id),
    )
    sw_config = sw_runtime_config()
    if _sw_config_looks_like_sandbox(sw_config):
        raise HTTPException(400, "Este emisor está configurado en modo pruebas. Cambia a producción antes de timbrar CFDI real.")
    resultado = timbrar_cfdi(xml)
    if resultado.get("error"):
        raise HTTPException(400, f"PAC rechazó la factura: {resultado['error']}")
    now = _now_iso()
    created_by_name = str(user.get("display_name") or "").strip() or "Conciliación"
    row = {
        **_gas_lp_invoice_scope(user, profile),
        "facility_id": payload.facility_id,
        "rfc_emisor": issuer.get("rfc") or "",
        "empresa_rfc": profile.get("rfc") or issuer.get("rfc") or "",
        "empresa_nombre": profile.get("nombre") or issuer.get("nombre") or "",
        "record_uuid": totals["folio"],
        "uuid_sat": resultado.get("uuid") or "",
        "xml_content": resultado.get("xml_timbrado") or xml,
        "pdf_url": resultado.get("pdf_url") or "",
        "status": "Vigente",
        "fecha_timbrado": now,
        "fecha_emision": totals["fecha"],
        "rfc_receptor": receptor["rfc"],
        "volumen_litros": float(payload.litros),
        "importe": totals["subtotal"],
        "metodo_pago": payload.metodo_pago,
        "forma_pago": payload.forma_pago,
        "payment_status": "pendiente_complemento" if payload.metodo_pago.upper() == "PPD" else "pagado_pue",
        "saldo_insoluto": totals["total"] if payload.metodo_pago.upper() == "PPD" else 0,
        "total": totals["total"],
        "subtotal": totals["subtotal"],
        "iva": totals["iva"],
        "descuento_total": totals["descuento"],
        "tipo_operacion": "venta_publico_general",
        "is_transfer": False,
        "cliente_id": None,
        "cliente_nombre": receptor["nombre"],
        "receptor_nombre": receptor["nombre"],
        "origen_nombre": origen.get("nombre") or "",
        "serie": serie_factura,
        "folio_usuario": folio_factura,
        "tipo_descuento": payload.tipo_descuento,
        "descuento_confirmado": payload.descuento_preview,
        "descuento_por_litro": payload.descuento,
        "precio_unitario": payload.precio_unitario,
        "precio_unitario_original": payload.precio_unitario,
        "litros_confirmados": payload.litros,
        "clave_prod_serv": GAS_LP_CLAVE_PROD_SERV,
        "unidad": "Litro",
        "no_identificacion": "GLP-LTR",
        "created_from": "conciliacion_publico_general",
        "generar_carta_porte": False,
        "tipo_comprobante": "I",
        "distancia_km": 1,
        "metadata": {
            "portal": "conciliacion_gas_lp",
            "created_by_area": "conciliacion",
            "internal_user_id": user.get("id"),
            "created_by_internal_name": created_by_name,
            "created_by": created_by_name,
            "empresa_asignada_id": user.get("perfil_id"),
            "empresa_asignada_nombre": profile.get("nombre") or "",
            "empresa_rfc": profile.get("rfc") or "",
            "rfc_emisor": issuer.get("rfc") or "",
            "cliente_id": None,
            "cliente_nombre": receptor["nombre"],
            "cliente_email": "",
            "concepto": "LITRO DE GAS LP",
            "precio_unitario": payload.precio_unitario,
            "descuento_por_litro": payload.descuento,
            "tipo_descuento": payload.tipo_descuento,
            "descuento_capturado": payload.descuento_capturado,
            "subtotal_confirmado": payload.subtotal_preview,
            "descuento_confirmado": payload.descuento_preview,
            "iva_confirmado": payload.iva_preview,
            "total_confirmado": payload.total_preview,
            "precio_confirmado": payload.precio_unitario,
            "litros_confirmados": payload.litros,
            "tipo_descuento_confirmado": payload.tipo_descuento,
            "descuento_preview": payload.descuento_preview,
            "total_preview": payload.total_preview,
            "descuento": totals["descuento"],
            "iva_rate": payload.iva_rate,
            "serie": serie_factura,
            "folio_usuario": folio_factura,
            "comentarios": payload.comentarios,
            "fecha_emision": totals["fecha"],
            "clave_prod_serv": GAS_LP_CLAVE_PROD_SERV,
            "gas_lp_hyp_mode": hyp_mode,
            "hidrocarburos_petroliferos": hyp,
            "no_identificacion": "GLP-LTR",
            "unidad": "Litro",
            "metodo_pago": payload.metodo_pago,
            "forma_pago": payload.forma_pago,
            "tipo_operacion": "venta_publico_general",
            "facility_id": payload.facility_id,
            "origen_nombre": origen.get("nombre") or "",
            "payment_status": "pendiente_complemento" if payload.metodo_pago.upper() == "PPD" else "pagado_pue",
            "saldo_insoluto": totals["total"] if payload.metodo_pago.upper() == "PPD" else 0,
            "iva": totals["iva"],
            "total": totals["total"],
        },
        "created_at": now,
    }
    try:
        factura = (sb.table("gas_lp_facturas").insert(row).execute().data or [row])[0]
    except Exception as exc:
        raise _safe_internal_error("gas_lp_conciliacion_facturar_publico_general", exc)
    return JSONResponse({"ok": True, "factura": factura, "totals": totals})


@router.get("/internal-auth/gas-lp/conciliacion/export-excel")
async def gas_lp_conciliacion_export_excel(
    token: str,
    period: str | None = None,
    periodo: str | None = None,
    fecha: str | None = None,
    tipo: str | None = None,
    profile_id: int | None = None,
    perfil_id: int | None = None,
):
    selected_perfil_id = perfil_id if perfil_id is not None else profile_id
    ctx = _gas_lp_conciliacion_context(token, perfil_id=selected_perfil_id)
    user = ctx["user"]
    day = str(fecha or "").strip()[:10]
    month = str(periodo or period or "").strip()[:7]
    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "Selecciona una fecha válida para exportar.")
        month = day[:7]
    elif len(month) == 7 and month[4] == "-":
        try:
            datetime.strptime(f"{month}-01", "%Y-%m-%d")
        except ValueError:
            month = datetime.now().strftime("%Y-%m")
    else:
        month = datetime.now().strftime("%Y-%m")

    start = datetime.strptime(day or f"{month}-01", "%Y-%m-%d")
    if day:
        end = start + timedelta(days=1)
    elif start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)

    sb = get_supabase_admin()
    try:
        profile = _gas_lp_profile(user, require_module_marker=True)
        rows = _gas_lp_company_facturas_rows(
            sb,
            user,
            profile,
            month=month,
            month_by_stamped=True,
            fetch_all=True,
            limit=GAS_LP_LIST_LIMIT_MAX,
            include_carta_porte=False,
            select=GAS_LP_FACTURAS_LIST_SELECT,
        )
    except Exception as exc:
        logger.error(
            "conciliacion_export_excel_error profile_id=%s period=%s factura_id=%s exception=%s traceback=%s",
            selected_perfil_id or user.get("perfil_id"),
            month,
            None,
            exc,
            traceback.format_exc(),
        )
        raise _safe_internal_error("gas_lp_conciliacion_export_excel", exc)
    try:
        _gas_lp_attach_internal_creators(sb, rows)
    except Exception as exc:
        logger.error(
            "conciliacion_export_excel_error profile_id=%s period=%s factura_id=%s exception=%s traceback=%s",
            selected_perfil_id or user.get("perfil_id"),
            month,
            None,
            exc,
            traceback.format_exc(),
        )

    if day:
        rows = [row for row in rows if _gas_lp_fiscal_timestamp_parts(_gas_lp_factura_fiscal_timestamp(row))[0] == day]
    else:
        rows = [row for row in rows if _gas_lp_fiscal_timestamp_parts(_gas_lp_factura_fiscal_timestamp(row))[0].startswith(month)]
    tipo_filter = str(tipo or "").strip().lower()
    def _row_is_transfer(row: dict) -> bool:
        md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        return (
            str(row.get("tipo_operacion") or md.get("tipo_operacion") or "").strip().lower() == "traspaso"
            or bool(row.get("is_transfer"))
            or bool(md.get("is_transfer"))
        )
    if tipo_filter == "factura":
        rows = [row for row in rows if not _row_is_transfer(row)]
    elif tipo_filter == "traspaso":
        rows = [row for row in rows if _row_is_transfer(row)]
    elif tipo_filter == "complemento":
        rows = []

    complementos = []
    if tipo_filter in {"", "complemento"}:
        try:
            comp_q = (
                sb.table("gas_lp_complementos_pago")
                .select(GAS_LP_COMPLEMENTOS_LIST_SELECT)
                .eq("tenant_id", user.get("tenant_id"))
                .eq("perfil_id", user.get("perfil_id"))
                .gte("created_at", start.strftime("%Y-%m-%dT00:00:00"))
                .lt("created_at", end.strftime("%Y-%m-%dT00:00:00"))
                .order("created_at", desc=True)
                .limit(GAS_LP_LIST_LIMIT_MAX)
            )
            complementos = comp_q.execute().data or []
            _gas_lp_attach_complemento_creators(sb, complementos)
        except Exception as exc:
            logger.warning("conciliacion_export_complementos_failed profile_id=%s period=%s err=%s", user.get("perfil_id"), month, exc)
            complementos = []
    comp_ids = [_safe_int_id(c.get("id")) for c in complementos if _safe_int_id(c.get("id"))]
    comp_rels = []
    if comp_ids:
        try:
            comp_rels = (
                sb.table("gas_lp_complementos_pago_facturas")
                .select(GAS_LP_COMPLEMENTO_FACTURAS_LIST_SELECT)
                .in_("complemento_id", comp_ids)
                .execute()
                .data
                or []
            )
        except Exception:
            comp_rels = []
    comp_rels_by_id: dict[int, list[dict]] = {}
    comp_factura_ids: list[int] = []
    for rel in comp_rels:
        comp_id = _safe_int_id(rel.get("complemento_id"))
        comp_rels_by_id.setdefault(comp_id, []).append(rel)
        fid = _safe_int_id(rel.get("factura_id"))
        if fid:
            comp_factura_ids.append(fid)
    for comp in complementos:
        comp_factura_ids.extend(_gas_lp_complemento_factura_ids(comp))
    comp_facturas_by_id = _gas_lp_facturas_by_ids_for_company(sb, user, profile, list(dict.fromkeys(comp_factura_ids)))

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Documentos"
    headers = [
        "Fecha de timbrado",
        "Folio de fact",
        "UUID",
        "Cliente",
        "Monto",
        "Litros",
        "Método",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="7A1E2C")

    def _excel_text(value) -> str:
        if value is None:
            return ""
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        return str(value)

    def _excel_number(value) -> float:
        try:
            return float(_money(value))
        except Exception:
            return 0.0

    def _excel_liters(value) -> float:
        try:
            return float(Decimal(str(value or 0)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
        except Exception:
            return 0.0

    def _safe_total(row: dict):
        try:
            return _factura_payment_info(row).get("total")
        except Exception:
            try:
                return _gas_lp_factura_total_con_iva(row)
            except Exception:
                return 0

    def _safe_payment_info(row: dict) -> dict:
        try:
            return _factura_payment_info(row)
        except Exception:
            return {}

    def _safe_metodo_pago(row: dict) -> str:
        try:
            metodo = _gas_lp_factura_metodo_pago(row)
        except Exception:
            md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            metodo = md.get("metodo_pago") or ""
        metodo = str(metodo or "").upper()
        return metodo if metodo in {"PUE", "PPD"} else "PUE"

    for row in rows:
        factura_id = row.get("id")
        try:
            info = _safe_payment_info(row)
            ws.append([
                _excel_text(_gas_lp_excel_fiscal_timestamp(_gas_lp_factura_fiscal_timestamp(row))),
                _excel_text(_gas_lp_factura_folio_label(row)),
                _excel_text(row.get("uuid_sat") or ""),
                _excel_text(_gas_lp_factura_razon_social(row)),
                _excel_number(_safe_total(row)),
                _excel_liters(info.get("litros") or row.get("volumen_litros")),
                _excel_text(info.get("metodo_pago") or _safe_metodo_pago(row)),
            ])
        except Exception as exc:
            logger.error(
                "conciliacion_export_excel_error profile_id=%s period=%s factura_id=%s exception=%s traceback=%s",
                selected_perfil_id or user.get("perfil_id"),
                month,
                factura_id,
                exc,
                traceback.format_exc(),
            )
            ws.append(["", _excel_text(factura_id), "", "", 0.0, 0.0, ""])
    for comp in complementos:
        comp_id = _safe_int_id(comp.get("id"))
        rels = comp_rels_by_id.get(comp_id, [])
        ids = [*_gas_lp_complemento_factura_ids(comp), *[_safe_int_id(rel.get("factura_id")) for rel in rels]]
        ids = list(dict.fromkeys(fid for fid in ids if fid))
        facturas_comp = [comp_facturas_by_id[fid] for fid in ids if fid in comp_facturas_by_id]
        receptor = _gas_lp_complemento_receptor_info(comp, facturas_comp)
        refs = []
        for rel in rels:
            fid = _safe_int_id(rel.get("factura_id"))
            factura = comp_facturas_by_id.get(fid, {})
            refs.append(_gas_lp_factura_folio_label(factura) or rel.get("uuid_relacionado") or "")
        if not refs:
            refs = [_gas_lp_factura_folio_label(comp_facturas_by_id.get(fid, {})) for fid in ids]
        email_error = str(comp.get("email_error") or "")
        ws.append([
            _excel_text(_gas_lp_excel_fiscal_timestamp(comp.get("fecha_timbrado") or comp.get("created_at"))),
            "",
            _excel_text(comp.get("uuid_sat") or ""),
            _excel_text(receptor.get("nombre") or "Cliente"),
            _excel_number(comp.get("monto") or 0),
            0.0,
            "Complemento",
        ])
    for width, column in zip([14, 20, 40, 34, 16, 14, 12], "ABCDEFG"):
        ws.column_dimensions[column].width = width
    for column in ("E",):
        for cell in ws[column][1:]:
            cell.number_format = '$#,##0.00'
    for cell in ws["F"][1:]:
        cell.number_format = "#,##0.0000"

    stream = BytesIO()
    try:
        wb.save(stream)
    except Exception as exc:
        logger.error(
            "conciliacion_export_excel_error profile_id=%s period=%s factura_id=%s exception=%s traceback=%s",
            selected_perfil_id or user.get("perfil_id"),
            month,
            None,
            exc,
            traceback.format_exc(),
        )
        raise _safe_internal_error("gas_lp_conciliacion_export_excel", exc)
    stream.seek(0)
    suffix = day or month
    filename = f"conciliacion_gas_lp_{suffix}.xlsx"
    return Response(
        content=stream.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
