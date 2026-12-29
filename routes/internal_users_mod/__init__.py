from . import core
from . import users_auth
from . import catalogos_clientes
from . import facturas
from . import conciliacion
from . import conciliacion_bancos
from . import complementos_cancelacion
from . import timbrado
from . import diagnostics_detected
from . import ventas_diarias

_MODULES = (
    core,
    users_auth,
    catalogos_clientes,
    facturas,
    conciliacion,
    conciliacion_bancos,
    complementos_cancelacion,
    timbrado,
    diagnostics_detected,
    ventas_diarias,
)

for _module in _MODULES:
    for _name, _value in _module.__dict__.items():
        if not _name.startswith("__"):
            globals()[_name] = _value

__all__ = [name for name in globals() if not name.startswith("__")]
