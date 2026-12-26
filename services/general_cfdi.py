"""Núcleo general para construir y validar CFDI 4.0 antes de SW Sapien."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal, Optional, Union
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _money(value: Decimal | int | float | str) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _money_decimal(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _unit_value(value: Decimal | int | float | str) -> str:
    """Precio unitario con precisión SAT, conservando al menos dos decimales."""
    whole, fraction = format(
        Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), "f"
    ).split(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"


def _sat_rate(value: Decimal | int | float | str) -> str:
    """SAT c_TasaOCuota values are serialized with exactly six decimals."""
    return format(Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), "f")


def _cfdi_issue_time() -> str:
    """CFDI Fecha is local wall time at the Mexican place of expedition."""
    return datetime.now(ZoneInfo("America/Mexico_City")).strftime("%Y-%m-%dT%H:%M:%S")


class CfdiParty(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rfc: str = Field(min_length=12, max_length=13)
    nombre: str = Field(min_length=1, max_length=254)
    codigo_postal: str = Field(pattern=r"^\d{5}$")
    regimen_fiscal: str = Field(pattern=r"^\d{3}$")
    uso_cfdi: Optional[str] = Field(default=None, pattern=r"^[A-Z0-9]{3}$")

    @field_validator("rfc", "nombre", "codigo_postal", "regimen_fiscal", "uso_cfdi", mode="before")
    @classmethod
    def strip_values(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class CfdiConcept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clave_prod_serv: str = Field(pattern=r"^\d{8}$")
    cantidad: Decimal = Field(gt=0)
    clave_unidad: str = Field(min_length=2, max_length=3)
    unidad: Optional[str] = Field(default=None, max_length=20)
    descripcion: str = Field(min_length=1, max_length=1000)
    no_identificacion: Optional[str] = Field(default=None, max_length=100)
    cuenta_predial: Optional[str] = Field(default=None, pattern=r"^\d{1,150}$")
    valor_unitario: Decimal = Field(ge=0)
    objeto_imp: Literal["01", "02", "03", "04"] = "02"
    iva_tasa: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    iva_incluido: bool = False

    @field_validator("clave_prod_serv", "clave_unidad", "unidad", "descripcion", "no_identificacion", "cuenta_predial", mode="before")
    @classmethod
    def strip_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class GeneralCfdiRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    emisor: CfdiParty
    receptor: CfdiParty
    conceptos: list[CfdiConcept] = Field(min_length=1)
    tipo_comprobante: Literal["I", "E", "T", "N", "P"] = "I"
    moneda: str = Field(default="MXN", pattern=r"^[A-Z]{3}$")
    tipo_cambio: Optional[Decimal] = Field(default=None, gt=0)
    forma_pago: Optional[str] = Field(default="99", pattern=r"^\d{2}$")
    metodo_pago: Optional[Literal["PUE", "PPD"]] = "PPD"
    lugar_expedicion: str = Field(pattern=r"^\d{5}$")
    exportacion: Literal["01", "02", "03", "04"] = "01"
    serie: Optional[str] = Field(default=None, max_length=25)
    folio: Optional[str] = Field(default=None, max_length=40)
    retencion_isr_tasa: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    retencion_iva_tasa: Decimal = Field(default=Decimal("0"), ge=0, le=1)
    descuento_porcentaje: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    informacion_global_periodicidad: Optional[str] = Field(default=None, pattern=r"^(01|02|03|04|05)$")
    informacion_global_meses: Optional[str] = Field(default=None, pattern=r"^(0[1-9]|1[0-2])$")
    informacion_global_anio: Optional[int] = Field(default=None, ge=2021, le=2100)
    fecha_emision: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$")
    notas: Optional[str] = Field(default=None, max_length=1000)

    @field_validator("moneda", "lugar_expedicion", "serie", "folio", mode="before")
    @classmethod
    def strip_values(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    def validate_business_rules(self) -> list[str]:
        errors: list[str] = []
        if self.tipo_comprobante in {"I", "E"} and not self.receptor.uso_cfdi:
            errors.append("Receptor.UsoCFDI es obligatorio para CFDI de ingreso o egreso.")
        if self.metodo_pago == "PPD" and self.forma_pago != "99":
            errors.append("Un CFDI PPD debe usar FormaPago 99 por definir.")
        if self.metodo_pago == "PUE" and self.forma_pago == "99":
            errors.append("Un CFDI PUE debe indicar la forma de pago real, no 99.")
        if self.moneda != "MXN" and self.tipo_cambio is None:
            errors.append("TipoCambio es obligatorio cuando la moneda no es MXN.")
        if self.tipo_comprobante == "P":
            errors.extend([
                "El CFDI de pago requiere Complemento para recepción de pagos 2.0.",
                "El CFDI de pago no se emite con conceptos comerciales generales.",
            ])
        return errors


def _resolve_cfdi_issue_time(payload: GeneralCfdiRequest) -> str:
    current = _cfdi_issue_time()
    if payload.fecha_emision is None:
        return current
    if (
        payload.tipo_comprobante != "I"
        or payload.receptor.rfc != "XAXX010101000"
        or payload.receptor.nombre != "PUBLICO EN GENERAL"
        or not payload.informacion_global_periodicidad
    ):
        raise ValueError("La fecha de emisión manual solo aplica a facturas globales de Público en general.")
    try:
        requested = datetime.fromisoformat(payload.fecha_emision)
    except ValueError as exc:
        raise ValueError("Captura una fecha y hora de emisión válida.") from exc
    now = datetime.fromisoformat(current)
    if not now - timedelta(hours=72) <= requested <= now:
        raise ValueError("La fecha de emisión debe estar dentro de las últimas 72 horas y no puede ser futura.")
    return requested.isoformat(timespec="seconds")


def build_general_cfdi(payload: GeneralCfdiRequest) -> dict:
    """Convierte el modelo validado al contrato JSON usado por SW Sapien."""
    errors = payload.validate_business_rules()
    if errors:
        raise ValueError("; ".join(errors))
    bases = [
        Decimal(str(
            item.valor_unitario / (Decimal("1") + item.iva_tasa)
            if item.iva_incluido and item.iva_tasa > 0 else item.valor_unitario
        )).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        for item in payload.conceptos
    ]
    receptor = {
        "Rfc": payload.receptor.rfc,
        "Nombre": payload.receptor.nombre,
        "DomicilioFiscalReceptor": payload.receptor.codigo_postal,
        "RegimenFiscalReceptor": payload.receptor.regimen_fiscal,
    }
    if payload.receptor.uso_cfdi:
        receptor["UsoCFDI"] = payload.receptor.uso_cfdi
    importes = [_money_decimal(item.cantidad * base) for item, base in zip(payload.conceptos, bases)]
    subtotal_objetivo = sum(importes, Decimal("0"))
    descuento_objetivo = _money_decimal(subtotal_objetivo * payload.descuento_porcentaje / Decimal("100"))
    descuentos = [
        _money_decimal(importe * payload.descuento_porcentaje / Decimal("100"))
        for importe in importes
    ]
    # El descuento solicitado es sobre el subtotal completo. Si el redondeo por
    # concepto deja un centavo de diferencia, se ajusta en el último concepto
    # con importe para que el comprobante conserve exactamente ese porcentaje.
    diferencia = descuento_objetivo - sum(descuentos, Decimal("0"))
    if diferencia:
        ultimo = next((index for index in range(len(importes) - 1, -1, -1) if importes[index] > 0), None)
        if ultimo is not None:
            descuentos[ultimo] += diferencia

    conceptos = []
    for item, base, importe, descuento in zip(payload.conceptos, bases, importes, descuentos):
        # Toda la aritmética posterior parte de los mismos centavos serializados
        # en el CFDI. Esto evita diferencias entre pantalla, JSON y validación SAT.
        base_gravable = importe - descuento
        concepto = {
            "ClaveProdServ": item.clave_prod_serv,
            "Cantidad": str(item.cantidad),
            "ClaveUnidad": item.clave_unidad,
            "Unidad": item.unidad or "",
            "Descripcion": item.descripcion,
            **({"NoIdentificacion": item.no_identificacion} if item.no_identificacion else {}),
            # SW representa los nodos repetibles del XSD como arreglos JSON.
            **({"CuentaPredial": [{"Numero": item.cuenta_predial}]} if item.cuenta_predial else {}),
            "ValorUnitario": _unit_value(base),
            "Importe": _money(importe),
            **({"Descuento": _money(descuento)} if descuento > 0 else {}),
            "ObjetoImp": item.objeto_imp,
        }
        if item.iva_tasa > 0:
            iva = base_gravable * item.iva_tasa
            if item.iva_incluido and not descuento_objetivo:
                # Preserve the captured gross price after rounding the net amount.
                iva = _money_decimal(item.cantidad * item.valor_unitario) - importe
            concepto["Impuestos"] = {"Traslados": [{
                "Base": _money(base_gravable),
                "Impuesto": "002",
                "TipoFactor": "Tasa",
                "TasaOCuota": _sat_rate(item.iva_tasa),
                "Importe": _money(iva),
            }]}
        conceptos.append(concepto)
    # SAT valida Total contra los importes monetarios ya redondeados que viajan
    # en el CFDI. Usar esos mismos centavos evita rechazos CFDI40119.
    subtotal = sum((Decimal(item["Importe"]) for item in conceptos), Decimal("0"))
    descuento_total = sum((Decimal(item.get("Descuento") or 0) for item in conceptos), Decimal("0"))
    iva_total = sum((
        Decimal(tax["Importe"])
        for item in conceptos
        for tax in (item.get("Impuestos") or {}).get("Traslados", [])
    ), Decimal("0"))
    isr_total = sum((_money_decimal((Decimal(item["Importe"]) - Decimal(item.get("Descuento") or 0)) * payload.retencion_isr_tasa) for item in conceptos), Decimal("0"))
    iva_retenido_total = sum((_money_decimal((Decimal(item["Importe"]) - Decimal(item.get("Descuento") or 0)) * payload.retencion_iva_tasa) for item in conceptos), Decimal("0"))
    result = {
        "Version": "4.0",
        "Serie": payload.serie or "",
        "Folio": payload.folio or "",
        "Fecha": _resolve_cfdi_issue_time(payload),
        "FormaPago": payload.forma_pago or "",
        "MetodoPago": payload.metodo_pago or "",
        "SubTotal": _money(subtotal),
        **({"Descuento": _money(descuento_total)} if descuento_total > 0 else {}),
        "Moneda": payload.moneda,
        "Total": _money(subtotal - descuento_total + iva_total - isr_total - iva_retenido_total),
        "TipoDeComprobante": payload.tipo_comprobante,
        "Exportacion": payload.exportacion,
        "LugarExpedicion": payload.lugar_expedicion,
        "Emisor": {
            "Rfc": payload.emisor.rfc,
            "Nombre": payload.emisor.nombre,
            "RegimenFiscal": payload.emisor.regimen_fiscal,
        },
        "Receptor": receptor,
        "Conceptos": conceptos,
    }
    if payload.tipo_cambio is not None:
        result["TipoCambio"] = str(payload.tipo_cambio)
    if payload.informacion_global_periodicidad:
        if not payload.informacion_global_meses or not payload.informacion_global_anio:
            raise ValueError("La factura global requiere mes y año.")
        result["InformacionGlobal"] = {
            "Periodicidad": payload.informacion_global_periodicidad,
            "Meses": payload.informacion_global_meses,
            "Año": str(payload.informacion_global_anio),
        }
    if iva_total > 0 or isr_total > 0 or iva_retenido_total > 0:
        result["Impuestos"] = {}
        if iva_total > 0:
            iva_rates = {item.iva_tasa for item in payload.conceptos if item.iva_tasa > 0}
            result["Impuestos"].update({
                "TotalImpuestosTrasladados": _money(iva_total),
                "Traslados": [
                    {
                        "Impuesto": "002", "TipoFactor": "Tasa", "TasaOCuota": _sat_rate(rate),
                        "Base": _money(sum(
                            Decimal(concept["Importe"]) - Decimal(concept.get("Descuento") or 0)
                            for item, concept in zip(payload.conceptos, conceptos)
                            if item.iva_tasa == rate
                        )),
                        "Importe": _money(sum(
                            Decimal(((concept.get("Impuestos") or {}).get("Traslados") or [{}])[0].get("Importe") or 0)
                            for item, concept in zip(payload.conceptos, conceptos)
                            if item.iva_tasa == rate
                        )),
                    }
                    for rate in sorted(iva_rates)
                ],
            })
        if isr_total > 0 or iva_retenido_total > 0:
            summary_retenciones = []
            if isr_total > 0:
                summary_retenciones.append({"Impuesto": "001", "Importe": _money(isr_total)})
            if iva_retenido_total > 0:
                summary_retenciones.append({"Impuesto": "002", "Importe": _money(iva_retenido_total)})
            result["Impuestos"].update({
                "TotalImpuestosRetenidos": _money(isr_total + iva_retenido_total),
                "Retenciones": summary_retenciones,
            })
            for concept in conceptos:
                taxes = concept.setdefault("Impuestos", {})
                base = Decimal(concept["Importe"]) - Decimal(concept.get("Descuento") or 0)
                concept_retenciones = []
                if payload.retencion_isr_tasa > 0:
                    concept_retenciones.append({"Base": _money(base), "Impuesto": "001", "TipoFactor": "Tasa", "TasaOCuota": _sat_rate(payload.retencion_isr_tasa), "Importe": _money(base * payload.retencion_isr_tasa)})
                if payload.retencion_iva_tasa > 0:
                    concept_retenciones.append({"Base": _money(base), "Impuesto": "002", "TipoFactor": "Tasa", "TasaOCuota": _sat_rate(payload.retencion_iva_tasa), "Importe": _money(base * payload.retencion_iva_tasa)})
                taxes["Retenciones"] = concept_retenciones
    return result


def select_issuer_regime(config: dict, selected: str | None = None) -> str:
    primary = config.get("regimen_fiscal")
    regime = selected or primary
    if not regime or regime not in {primary, config.get("regimen_fiscal_secundario")}:
        raise ValueError("Selecciona un régimen fiscal configurado para el emisor.")
    return regime
