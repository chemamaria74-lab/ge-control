from datetime import datetime, date
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock
import httpx
from services.gas_lp_weekly_price_worker import target_week, run_weekly_price_sync

TZ = ZoneInfo("America/Mexico_City")

def test_saturday_switch_and_sunday():
    assert target_week(datetime(2027, 1, 2, 9, 59, tzinfo=TZ)) == date(2026, 12, 27)
    assert target_week(datetime(2027, 1, 2, 10, 0, tzinfo=TZ)) == date(2027, 1, 3)
    assert target_week(datetime(2027, 1, 3, 0, 0, tzinfo=TZ)) == date(2027, 1, 3)

def test_no_claim_does_not_fetch():
    sb = MagicMock()
    sb.rpc.return_value.execute.return_value.data = []
    fetcher = MagicMock()
    assert run_weekly_price_sync(sb, now=datetime(2027,1,2,10,tzinfo=TZ), fetcher=fetcher) == []
    fetcher.assert_not_called()

def test_missing_and_connection_failures_never_publish():
    for exc, expected in [(LookupError("missing"),"pendiente_cne"), (httpx.RequestError("timeout"),"error_conexion"),(ValueError("bad PDF"),"error_validacion")]:
        sb = MagicMock()
        sb.rpc.return_value.execute.return_value.data = [{"user_id":"test","perfil_id":7}]
        result = run_weekly_price_sync(sb,now=datetime(2027,1,2,10,tzinfo=TZ),fetcher=MagicMock(side_effect=exc))
        assert result[0]["estado"] == expected
        assert sb.rpc.call_count == 1
        sb.table.return_value.update.assert_called_once()

def test_verified_week_publishes_only_claimed_company():
    sb=MagicMock()
    sb.rpc.return_value.execute.side_effect=[SimpleNamespace(data=[{"user_id":"test","perfil_id":7}]),SimpleNamespace(data=True)]
    fetcher=MagicMock(return_value={"vigencia":"03 de enero de 2027 al 09 de enero de 2027","fuente_url":"https://www.gob.mx/test.pdf","filas":[{"municipio":"Jerez"}]})
    run_weekly_price_sync(sb, now=datetime(2027,1,2,10,tzinfo=TZ),fetcher=fetcher)
    assert sb.rpc.call_args.args[0] == "gas_lp_auto_precios_publicar"
    assert sb.rpc.call_args.args[1]["p_perfil_id"] == 7
