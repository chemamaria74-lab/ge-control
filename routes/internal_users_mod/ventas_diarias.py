"""Pilot daily operating settlements; deliberately independent of fiscal stock."""
from .core import *
from .catalogos_clientes import _internal_cp_company_rows
from pydantic import Field
from typing import Literal
from services.gas_lp_weekly_prices import sales_zones, sales_week, sales_zone_price, sales_zone_catalog

TABLE = "gas_lp_ventas_diarias_piloto"
PAYMENT_KEYS = {"efectivo", "transferencia", "tarjeta", "cheque", "voucher", "credito"}
SECTOR_KEYS = {"residencial", "comercial", "industrial", "agricola", "electricidad", "estacion"}


class DailySalePilot(BaseModel):
    origen_tipo: Literal["vehiculo", "instalacion"]
    origen_id: int = Field(gt=0)
    producto: Literal["litros", "c10", "c20", "c30", "c45"] = "litros"
    chofer_id: int | None = None
    ayudante_id: int | None = None
    lectura_inicial: Decimal = Field(ge=0, max_digits=16, decimal_places=4)
    lectura_final: Decimal = Field(ge=0, max_digits=16, decimal_places=4)
    porcentaje_inicial: Decimal | None = Field(default=None, ge=0, le=100)
    porcentaje_final: Decimal | None = Field(default=None, ge=0, le=100)
    entradas: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=4)
    rubros: dict[str, Decimal]
    pagos: dict[str, Decimal]
    confirmado: bool = False
    municipio: str = ""
    precio_confirmado: Decimal | None = None
    ajustes: dict[str, Decimal] = Field(default_factory=dict)
    descuentos: dict[str, Decimal] = Field(default_factory=dict)
    depositos: dict[str, Decimal] = Field(default_factory=dict)


def _pilot_query(user):
    return (get_supabase_admin().table(TABLE).select("*")
            .eq("tenant_id", user["tenant_id"]).eq("perfil_id", user["perfil_id"]))


def _pilot_day():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Mexico_City")).date().isoformat()


def _pilot_amount(value):
    try:
        result = Decimal(str(value or 0))
        return result if result.is_finite() and result > 0 else Decimal("0")
    except Exception:
        return Decimal("0")


def _pilot_origin(user, kind, origin_id):
    if kind == "instalacion":
        rows = _gas_lp_admin_facilities(user)
    else:
        rows = _internal_cp_company_rows("gas_lp_vehiculos", user)
    row = next((r for r in rows if str(r.get("id")) == str(origin_id)), None)
    if not row:
        raise HTTPException(404, "La unidad o instalación no está disponible en esta empresa.")
    return row


def _pilot_previous(user, kind, origin_id, product, day):
    return (_pilot_query(user).eq("origen_tipo", kind).eq("origen_id", origin_id)
            .eq("producto", product).lt("fecha", day).order("fecha", desc=True)
            .limit(1).execute().data or [None])[0]


def _pilot_name(row):
    md = row.get("metadata") or {}
    return str(md.get("numero_economico") or row.get("numero_economico") or md.get("alias") or row.get("nombre") or row.get("placas") or row.get("id"))


def _pilot_validate_values(values, allowed, precision):
    if set(values) - allowed or any(not v.is_finite() or v < 0 or v != v.quantize(precision) for v in values.values()):
        raise HTTPException(400, "Verifica los importes y cantidades capturados.")


def _pilot_calculate(payload, previous, price):
    if not payload.confirmado:
        raise HTTPException(400, "Confirma la entrega y el desglose de la venta.")
    if previous and payload.lectura_inicial != Decimal(str(previous["lectura_final"])):
        raise HTTPException(409, "La lectura inicial cambió. Actualiza la unidad y vuelve a capturar.")
    if previous and previous.get("porcentaje_final") is not None and payload.porcentaje_inicial != Decimal(str(previous["porcentaje_final"])):
        raise HTTPException(409, "El porcentaje inicial debe coincidir con el cierre anterior.")
    if price <= 0:
        raise HTTPException(400, "No hay un precio registrado para este producto. Solicita su configuración.")
    if payload.producto == "litros":
        if payload.entradas:
            raise HTTPException(400, "Las recargas no modifican la lectura del medidor.")
        quantity = payload.lectura_final - payload.lectura_inicial
    else:
        if any(v != v.to_integral_value() for v in (payload.lectura_inicial, payload.lectura_final, payload.entradas)):
            raise HTTPException(400, "Captura piezas enteras de cilindros.")
        quantity = payload.lectura_inicial + payload.entradas - payload.lectura_final
    _pilot_validate_values(payload.ajustes, {"otras_salidas", "pruebas", "autoconsumo", "traspasos"}, Decimal("0.0001") if payload.producto == "litros" else Decimal("1"))
    quantity -= sum(payload.ajustes.values())
    if quantity <= 0:
        raise HTTPException(400, "La venta calculada debe ser mayor a cero. Revisa las lecturas o existencias.")
    if set(payload.rubros) - SECTOR_KEYS or set(payload.pagos) - PAYMENT_KEYS:
        raise HTTPException(400, "El rubro o método de pago no es válido.")
    if any(not v.is_finite() or v < 0 or v != v.quantize(Decimal("0.0001")) for v in payload.rubros.values()):
        raise HTTPException(400, "Verifica las cantidades por rubro.")
    if payload.producto != "litros" and any(v != v.to_integral_value() for v in payload.rubros.values()):
        raise HTTPException(400, "Clasifica piezas enteras de cilindros.")
    if sum(payload.rubros.values()) != quantity:
        raise HTTPException(400, "La suma de rubros debe coincidir con la cantidad vendida.")
    _pilot_validate_values(payload.descuentos, {"contado_cantidad", "credito_cantidad", "contado_monto", "credito_monto"}, Decimal("0.0001"))
    discount_qty = sum(payload.descuentos.get(f"{k}_cantidad", Decimal(0)) for k in ("contado", "credito"))
    if discount_qty > quantity:
        raise HTTPException(400, "La cantidad con descuento supera la venta.")
    for kind in ("contado", "credito"):
        units = payload.descuentos.get(f"{kind}_cantidad", Decimal(0))
        amount = payload.descuentos.get(f"{kind}_monto", Decimal(0))
        if amount != _money(amount) or amount > _money(units * price) or (payload.producto != "litros" and units != units.to_integral_value()):
            raise HTTPException(400, "Revisa las cantidades y montos de descuentos.")
    total = _money(quantity * price) - sum(payload.descuentos.get(f"{k}_monto", Decimal(0)) for k in ("contado", "credito"))
    if total <= 0:
        raise HTTPException(400, "La venta neta debe ser mayor a cero.")
    _pilot_validate_values(payload.depositos, {"efectivo_depositado", "gastos", "vale_retiro"}, Decimal("0.01"))
    if sum(payload.depositos.values()) > payload.pagos.get("efectivo", Decimal(0)):
        raise HTTPException(400, "Depósitos, gastos y retiros no pueden superar el efectivo recibido.")
    if any(not v.is_finite() or v < 0 or v != _money(v) for v in payload.pagos.values()):
        raise HTTPException(400, "Verifica los importes por forma de pago.")
    if sum(payload.pagos.values()) != total:
        raise HTTPException(400, "El efectivo, pagos electrónicos y crédito deben sumar la venta calculada.")
    return quantity, total


@router.get("/internal-auth/gas-lp/ventas-diarias-piloto")
async def gas_lp_daily_sales_pilot(token: str):
    user = _gas_lp_internal_context(token, write=True)["user"]
    rows = _pilot_query(user).eq("fecha", _pilot_day()).order("created_at", desc=True).limit(500).execute().data or []
    return {"ventas": rows}


@router.get("/internal-auth/gas-lp/ventas-diarias-piloto/zonas")
async def gas_lp_daily_sales_zones(token: str):
    user = _gas_lp_internal_context(token, write=True)["user"]
    sb = get_supabase_admin()
    owner, profile = user["owner_user_id"], user["perfil_id"]
    allowed = sales_zones(sb, owner, profile)
    week = sales_week(sb, owner, profile, _pilot_day())
    return {"zonas": [{**z, "precios": {p: str(sales_zone_price(week, z["municipio"], p)) for p in ("litros","c10","c20","c30","c45")}} for z in sales_zone_catalog() if z["municipio"] in allowed], "inicio": week["inicio"] if week else None, "fin": week["fin"] if week else None}


@router.get("/internal-auth/gas-lp/ventas-diarias-piloto/origen")
async def gas_lp_daily_sales_origin(token: str, origen_tipo: Literal["vehiculo","instalacion"],
                                   origen_id: int, producto: Literal["litros","c10","c20","c30","c45"]="litros"):
    user = _gas_lp_internal_context(token, write=True)["user"]
    origin = _pilot_origin(user, origen_tipo, origen_id)
    previous = _pilot_previous(user, origen_tipo, origen_id, producto, _pilot_day())
    md = origin.get("metadata") or {}
    return {
            "lectura_inicial": previous["lectura_final"] if previous else None,
            "porcentaje_inicial": previous.get("porcentaje_final") if previous else None,
            "fecha_anterior": previous.get("fecha") if previous else None,
            "chofer_id": (previous or {}).get("chofer_id") or origin.get("chofer_id") or md.get("chofer_default_id"),
            "ayudante_id": (previous or {}).get("ayudante_id") or origin.get("ayudante_id") or md.get("ayudante_default_id")}


@router.post("/internal-auth/gas-lp/ventas-diarias-piloto")
async def gas_lp_daily_sales_save(payload: DailySalePilot, token: str):
    user = _gas_lp_internal_context(token, write=True)["user"]
    day = _pilot_day()
    origin = _pilot_origin(user, payload.origen_tipo, payload.origen_id)
    previous = _pilot_previous(user, payload.origen_tipo, payload.origen_id, payload.producto, day)
    sb = get_supabase_admin()
    owner, profile = user["owner_user_id"], user["perfil_id"]
    allowed = sales_zones(sb, owner, profile)
    zone = next((z for z in sales_zone_catalog() if z["municipio"] == payload.municipio and z["municipio"] in allowed), None)
    if not zone:
        raise HTTPException(400, "Selecciona un municipio autorizado en Administración.")
    week = sales_week(sb, owner, profile, day)
    price = sales_zone_price(week, payload.municipio, payload.producto)
    if price <= 0:
        raise HTTPException(400, "No hay precio vigente para este municipio y producto. Solicita su publicación en Administración.")
    if payload.precio_confirmado != price:
        raise HTTPException(409, "El precio vigente cambió. Actualiza la captura y confirma nuevamente.")
    quantity, total = _pilot_calculate(payload, previous, price)
    names = {}
    for key, table in (("chofer_id", "gas_lp_choferes"), ("ayudante_id","gas_lp_ayudantes_carta_porte")):
        selected = getattr(payload, key)
        if selected:
            person = next((r for r in _internal_cp_company_rows(table, user) if str(r.get("id")) == str(selected)), None)
            if not person:
                raise HTTPException(400, "El vendedor o ayudante no pertenece al catálogo de esta empresa.")
            names[key] = person.get("nombre") or ""
    if payload.origen_tipo == "vehiculo" and not payload.chofer_id:
        raise HTTPException(400, "Selecciona al vendedor de la unidad.")
    row = {**payload.model_dump(mode="json", exclude={"precio_confirmado"}), "tenant_id": user["tenant_id"], "perfil_id": user["perfil_id"],
           "fecha": day, "origen_nombre": _pilot_name(origin), "precio": str(price), "cantidad": str(quantity),
           "total": str(total), "capturado_por": str(user["id"]), "capturado_nombre": user.get("display_name") or "",
           "base_inicial_manual": not bool(previous), "estado": zone["estado"],
           "precio_vigencia_inicio": week["inicio"], "precio_vigencia_fin": week["fin"],
           "venta_bruta": str(_money(quantity*price)), "vendedor_nombre": names.get("chofer_id"),
           "ayudante_nombre": names.get("ayudante_id")}
    try:
        saved = get_supabase_admin().table(TABLE).insert(row).execute().data or []
    except Exception as exc:
        if "23505" in str(exc) or "duplicate key" in str(exc).lower():
            raise HTTPException(409, "Ya existe un cierre de hoy para esta unidad y producto. No se duplicó.") from exc
        raise _safe_internal_error("gas_lp_daily_sales_pilot", exc)
    return {"venta": saved[0] if saved else row}
