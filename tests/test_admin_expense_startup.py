"""Regression tests for the administrative expenses startup path."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")

from routes import gastos_gas_lp, perfiles

ROOT = Path(__file__).resolve().parents[1]


def test_catalogs_use_one_authorization_and_scope_every_query(monkeypatch):
    calls, queries = [], []
    class Query:
        def __init__(self, table):
            self.name = table
            self.filters = {}
            queries.append(self)
        def select(self, *_): return self
        def eq(self, key, value):
            self.filters[key] = value
            return self
        def order(self, *_): return self
        def limit(self, *_): return self
        def in_(self, *_): return self
        def execute(self):
            return SimpleNamespace(data=[{"id": 17, "profile_id": 7, "recipient_id": 17}])
    ctx = {"sb": SimpleNamespace(table=Query), "tenant_id": "tenant1",
           "perfil_id": 7, "expense_module": "control_administrativo", "is_admin": True}
    def authorize(*args):
        calls.append(args)
        return ctx
    monkeypatch.setattr(gastos_gas_lp, "_ctx", authorize)
    result = gastos_gas_lp.administrative_expense_catalogs("Bearer example", "7|control_administrativo")
    assert calls == [("Bearer example", "", "", "7|control_administrativo")]
    assert len(queries) == 5
    assert all(q.filters["profile_id"] == 7 and q.filters["tenant_id"] == "tenant1" for q in queries)
    assert result["recipients"][0]["accounts"][0]["recipient_id"] == 17
    assert result["bootstrap"]["groups"] == []
    assert result["suppliers"] and result["concepts"]


@pytest.mark.parametrize("module,is_admin", [("gas_lp", True), ("control_administrativo", False)])
def test_catalogs_reject_wrong_module_or_role(monkeypatch, module, is_admin):
    monkeypatch.setattr(gastos_gas_lp, "_ctx", lambda *args: {"expense_module": module, "is_admin": is_admin})
    with pytest.raises(HTTPException) as exc:
        gastos_gas_lp.administrative_expense_catalogs("Bearer example", "7|control_administrativo")
    assert exc.value.status_code == 403


def test_profile_selector_can_skip_unused_subscription(monkeypatch):
    monkeypatch.setattr(perfiles, "_auth", lambda _: ("user", "token"))
    monkeypatch.setattr(perfiles, "get_perfiles_for_user", lambda *a, **kw: [{"id": 7}])
    def unexpected(*a, **kw):
        pytest.fail("Subscription should not be computed for the selector")
    monkeypatch.setattr(perfiles, "_subscription_usage", unexpected)
    result = asyncio.run(perfiles.list_perfiles("Bearer example", False, "control_administrativo", False))
    assert json.loads(result.body) == {"perfiles": [{"id": 7}]}


def test_navigation_transfers_company_and_uses_new_catalog_route():
    billing = (ROOT / "static/js/control_facturacion.js").read_text()
    expenses = (ROOT / "static/js/gas_lp/gastos_admin.js").read_text()
    assert "localStorage.setItem('ge_control_administrativo_gastos_perfil_id',state.profileId)" in billing
    assert "localStorage.setItem('ge_control_facturacion_perfil',activeProfile)" in expenses
    assert "api('/admin-catalogs',{},profile)" in expenses
    assert "if(profile!==activeProfile)return" in expenses
    assert "include_subscription=false" in billing and "include_subscription=false" in expenses
