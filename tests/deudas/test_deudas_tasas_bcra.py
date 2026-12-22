"""
7.1 T0 — El job diario de tasas guarda las de préstamos personales (variable 14) y adelantos
en cuenta corriente (variable 13) del BCRA (Estadísticas monetarias v4.0). Sin llamadas
reales: las respuestas del BCRA están armadas acá con su formato.
"""
from __future__ import annotations

from decimal import Decimal

import httpx
from sqlalchemy import select

from app.models.tasa_entidad import TasaEntidad
from app.services.tasas_service import FUENTE_CREDITO_BCRA, actualizar_tasas

RESPUESTAS = {
    14: [{"fecha": "2026-12-15", "valor": 62.96}, {"fecha": "2026-12-14", "valor": 66.12},
         {"fecha": "2026-12-11", "valor": 63.11}],
    13: [{"fecha": "2026-12-15", "valor": 29.57}, {"fecha": "2026-12-14", "valor": 29.4}],
}


def _cliente(bcra_ok: bool = True, respuestas: dict | None = None, pedidos: list | None = None):
    datos = respuestas or RESPUESTAS

    def handler(request: httpx.Request):
        url = str(request.url)
        if pedidos is not None:
            pedidos.append(url)
        if "fci/otros/ultimo" in url or "mercadoDinero" in url:
            return httpx.Response(200, json=[])
        if "estadisticas/v4.0/monetarias/" in url and bcra_ok:
            variable = int(url.split("/monetarias/")[1].split("?")[0])
            return httpx.Response(200, json={
                "status": 200,
                "metadata": {"resultset": {"count": 3, "offset": 0, "limit": 30}},
                "results": [{"idVariable": variable, "detalle": datos.get(variable, [])}],
            })
        return httpx.Response(500)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _filas(db):
    return {
        (f.clave, f.fecha_dato.isoformat()): f.tna
        for f in db.execute(
            select(TasaEntidad).where(TasaEntidad.fuente == FUENTE_CREDITO_BCRA)
        ).scalars()
    }


def test_t1_guarda_y_actualiza_las_tasas_de_credito(sdb):
    """T1: primera corrida guarda 5 días; la segunda los actualiza sin duplicar."""
    pedidos: list[str] = []
    res = actualizar_tasas(sdb, cliente=_cliente(pedidos=pedidos), commit=True)
    assert res["credito"] == {"nuevas": 5, "actualizadas": 0}
    assert _filas(sdb) == {
        ("prestamos_personales", "2026-12-15"): Decimal("62.9600"),
        ("prestamos_personales", "2026-12-14"): Decimal("66.1200"),
        ("prestamos_personales", "2026-12-11"): Decimal("63.1100"),
        ("adelantos_cuenta_corriente", "2026-12-15"): Decimal("29.5700"),
        ("adelantos_cuenta_corriente", "2026-12-14"): Decimal("29.4000"),
    }
    assert "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias/14?limit=30" in pedidos
    assert "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias/13?limit=30" in pedidos
    res2 = actualizar_tasas(sdb, cliente=_cliente(), commit=True)
    assert res2["credito"] == {"nuevas": 0, "actualizadas": 5}
    assert len(_filas(sdb)) == 5


def test_t2_sin_bcra_no_guarda_ni_falla(sdb):
    """T2: si el BCRA no responde, el job sigue con lo demás y no guarda tasas de crédito."""
    res = actualizar_tasas(sdb, cliente=_cliente(bcra_ok=False), commit=True)
    assert res["credito"] == {"nuevas": 0, "actualizadas": 0}
    assert _filas(sdb) == {}


def test_t3_saltea_datos_rotos(sdb):
    """T3: sin valor, con valor 0 o negativo, o con fecha rota no se guarda."""
    rotos = {
        14: [{"fecha": "2026-12-15", "valor": None}, {"fecha": "2026-12-14", "valor": -3},
             {"fecha": "ayer", "valor": 60}, {"fecha": "2026-12-11", "valor": 0},
             {"fecha": "2026-12-10", "valor": 61.5}, "texto"],
        13: [],
    }
    res = actualizar_tasas(sdb, cliente=_cliente(respuestas=rotos), commit=True)
    assert res["credito"] == {"nuevas": 1, "actualizadas": 0}
    assert _filas(sdb) == {("prestamos_personales", "2026-12-10"): Decimal("61.5000")}
