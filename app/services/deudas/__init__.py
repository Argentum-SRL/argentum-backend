"""
Deudas (bloque 7.1): préstamos de banco y billetera, deudas con personas, adelanto de sueldo,
descubierto, gastos compartidos y recordatorios.

Puerta pública (P5): el resto de la app lee deudas solo con resumen_deudas y sus tipos. Los
módulos internos (calculo, tasas, nombres, resumen y los que vengan) los usan solo este paquete,
app/routers/deudas.py y app/routers/whatsapp/deudas_wpp.py. Lo controla
tests/deudas/test_deudas_arquitectura_estatico.py.
"""
from app.services.deudas.resumen import (
    DeudaResumen,
    PagoPendiente,
    ResumenDeudas,
    resumen_deudas,
)

__all__ = ["DeudaResumen", "PagoPendiente", "ResumenDeudas", "resumen_deudas"]
