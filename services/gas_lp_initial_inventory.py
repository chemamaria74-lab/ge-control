"""Resolución central de aperturas mensuales para controles volumétricos."""

from __future__ import annotations

import logging

from services.database import get_reports, report_is_closed
from services.gas_lp_inventory_control import build_station_ledger


logger = logging.getLogger(__name__)


def _next_month(month: str) -> str:
    year, number = map(int, month.split("-"))
    return f"{year + 1:04d}-01" if number == 12 else f"{year:04d}-{number + 1:02d}"


def resolve_initial_inventory(user: dict, month: str, facility_id: int | None) -> dict:
    """Arrastra la última apertura o cierre verificable de la misma instalación."""
    from routes.internal_users_mod.core import (
        _gas_lp_admin_facilities,
        _gas_lp_inventory_movements,
        _safe_int_id,
        get_supabase_admin,
    )

    owner = user.get("owner_user_id") or user.get("id")
    profile = user.get("perfil_id")
    pending = {"value": None, "source": "pending", "pending": True}
    if len(month) != 7 or not month[:4].isdigit() or month[4:] not in {f"-{n:02d}" for n in range(1, 13)}:
        return pending
    if not owner or not profile or not facility_id:
        return pending

    reports = get_reports(
        owner, facility_id=facility_id, perfil_id=profile,
        columns="periodo,status,closed_at,inventario_inicial,vol_existencias",
    )
    for report in reports:
        if report.get("periodo") == month and report.get("inventario_inicial") is not None:
            return {"value": float(report["inventario_inicial"]), "source": "current_report", "pending": False}

    history = sorted(
        (report for report in reports if report.get("periodo") and report["periodo"] < month),
        key=lambda report: (report["periodo"], report_is_closed(report)),
        reverse=True,
    )
    for report in history:
        anchor = report["periodo"]
        if report_is_closed(report) and report.get("vol_existencias") is not None:
            opening = float(report["vol_existencias"])
            start = _next_month(anchor)
        elif report.get("inventario_inicial") is not None:
            opening = float(report["inventario_inicial"])
            start = anchor
        else:
            continue

        if start == month:
            return {"value": opening, "source": "previous_closed_report", "source_month": anchor, "pending": False}

        try:
            inventory_user = {**user, "owner_user_id": owner, "perfil_id": profile}
            facility = next(
                (row for row in _gas_lp_admin_facilities(inventory_user)
                 if _safe_int_id(row.get("id")) == _safe_int_id(facility_id)),
                None,
            )
            if facility is None:
                return pending
            sb = get_supabase_admin()
            while start < month:
                ledger = build_station_ledger(
                    facility=facility,
                    invoices=[],
                    movements=_gas_lp_inventory_movements(sb, inventory_user, start, require_canonical=True),
                    initial_inventory=opening,
                )
                opening = float(ledger["current_inventory"])
                start = _next_month(start)
            return {"value": opening, "source": "previous_calculated_report", "source_month": anchor, "pending": False}
        except Exception:
            logger.exception("No se pudo arrastrar el inventario facility=%s month=%s", facility_id, month)
            return pending
    return pending
