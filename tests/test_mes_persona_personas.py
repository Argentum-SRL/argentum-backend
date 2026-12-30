# -*- coding: utf-8 -*-
"""S3: 39 personas distintas, día por día de febrero a diciembre, con el mes que sigue al cobro."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import sys

import pytest
from sqlalchemy import select

from app.models.inicio_mes import InicioMes
from app.schemas.cobros import CobroPatchRequest
from app.services import cobros_persona_service, dias_habiles_service, mes_persona_service
from app.services.dashboard_service import esperando_cobro, get_ciclo_fechas
from tests.personas_cobro import FERIADOS, P
from tests.personas_cobro2 import P2
from tests.personas_cobro3 import P3
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

ANOTADO = {**P(), **P2()[0], **P3()[0]}
REAL = {**P(), **P2()[1], **P3()[1]}
UN_DIA = timedelta(days=1)
DESDE, HASTA = date(2026, 2, 15), date(2026, 12, 31)

# Sin un cobro mensual que pueda arrancar el mes (semana, changas, clientes): quedan afuera.
FUERA = ("09", "10", "11", "21", "22", "34", "35", "36", "38", "39", "42")
# Con más de un cobro: cuál es el que arranca su mes (día aproximado y cómo reconocerlo).
PRINCIPAL = {
    "50": (12, lambda f, m: m >= 350000),
    "51": (7, lambda f, m: m >= 350000),
    "52": (3, lambda f, m: f.day < 10),
    "53": (1, lambda f, m: m >= 900000),
    "54": (5, lambda f, m: m >= 500000),
    "67": (1, lambda f, m: m >= 700000),
    "12": (1, lambda f, m: m >= 700000),
    "13": (1, lambda f, m: m >= 700000),
    "08": (1, lambda f, m: m >= 850000),
    "07": (3, lambda f, m: f.day < 10),
    "06": (5, lambda f, m: f.day < 12),
    "40": (2, lambda f, m: f.day < 8),
    "33": (4, lambda f, m: f.day <= 10 and m >= 400000),
    "37": (20, lambda f, m: m >= 800000),
    "14": (2, lambda f, m: m >= 450000),
}
# Meses con cero o dos cobros que se aceptan: suman 11 entre todas (diseño, 28/12/2026).
# 20 estuvo dos meses sin sueldo; 65 anota con la fecha del día en que carga; 67 junta dos trabajos.
MESES_MAL = {"20": 2, "65": 4, "67": 5}


@pytest.fixture
def reloj(monkeypatch, _compat):  # noqa: F811
    """Un reloj que avanza sin volver a parchear cada módulo, y los feriados fijos."""
    ahora = [DESDE]
    for nombre, modulo in list(sys.modules.items()):
        if not nombre.startswith("app."):
            continue
        for atributo in ("hoy_argentina", "_hoy_argentina"):
            if hasattr(modulo, atributo):
                monkeypatch.setattr(modulo, atributo, lambda: ahora[0])
    cache_anterior = dict(dias_habiles_service._feriados_cache)
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    yield ahora
    dias_habiles_service._feriados_cache.clear()
    dias_habiles_service._feriados_cache.update(cache_anterior)


def _dia(cobro) -> int:
    """Día aproximado en que cae un cobro de la lista."""
    regla = cobro.regla or ""
    if regla.isdigit():
        return int(regla)
    if regla == "ultimo_dia_habil":
        return 30
    if regla == "primer_dia_habil":
        return 1
    if regla[-1:].isdigit():
        return int(regla[-1])
    return cobro.desde_dia or 1


def _elegir(db, p: Persona, codigo: str, hoy: date) -> bool:  # noqa: F811
    """La persona elige con cuál arranca, apenas la app le muestra uno mensual."""
    lista = [c for c in cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros if c.forma == "mes"]
    if not lista:
        return False
    elegido = lista[0]
    if codigo in PRINCIPAL:
        ref = PRINCIPAL[codigo][0]

        def lejos(cobro) -> int:
            dif = abs(_dia(cobro) - ref) % 30
            return min(dif, 30 - dif)

        elegido = min(lista, key=lejos)
    cobros_persona_service.editar_cobro(db, p.u, elegido.id, CobroPatchRequest(arranca_mes=True), hoy=hoy)
    return True


def _inicios(db, p: Persona) -> list[date]:  # noqa: F811
    return list(
        db.execute(
            select(InicioMes.fecha).where(InicioMes.usuario_id == p.u.id).order_by(InicioMes.fecha)
        ).scalars()
    )


@pytest.mark.parametrize("nombre", [n for n in ANOTADO if n[:2] not in FUERA])
def test_un_cobro_por_mes(db, reloj, nombre):  # noqa: F811
    """Sin huecos, ni meses de menos de 16 días, ni meses viejos que se mueven; un cobro en cada mes."""
    codigo = nombre[:2]
    ciclo_tipo, ciclo_valor, cobros = ANOTADO[nombre]
    p = Persona(db, (ciclo_tipo, ciclo_valor))
    # (fecha, monto, subcategoría, día en que lo carga)
    pendientes = sorted(
        ((c[0], c[1], c[2], c[3] if len(c) == 4 else c[0]) for c in cobros),
        key=lambda c: (c[3], c[0]),
    )
    eligio = False
    antes: list[date] = []
    hoy = DESDE
    while hoy <= HASTA:
        reloj[0] = hoy
        cargo = False
        while pendientes and pendientes[0][3] <= hoy:
            fecha, monto, sub, _carga = pendientes.pop(0)
            categoria = "Jubilación y AUH" if sub.startswith(("Jubilación", "AUH")) else "Trabajo"
            p.cobra((fecha, D(monto)), cat=categoria, sub=sub)
            cargo = True
        if not eligio and cargo:
            eligio = _elegir(db, p, codigo, hoy)
        # El trabajo diario solo puede cambiar algo mientras espera el cobro.
        if eligio and (cargo or esperando_cobro(p.u)):
            mes_persona_service.revisar(db, p.u, hoy=hoy)
            inicios = _inicios(db, p)
            assert all((b - a).days >= 16 for a, b in zip(inicios, inicios[1:]))
            assert set(antes[:-2]) <= set(inicios), "se movió un mes viejo"
            antes = inicios
            inicio, fin = get_ciclo_fechas(p.u, hoy)
            assert inicio <= hoy <= fin
            assert get_ciclo_fechas(p.u, inicio - UN_DIA)[1] == inicio - UN_DIA
            assert get_ciclo_fechas(p.u, fin + UN_DIA)[0] == fin + UN_DIA
        hoy += UN_DIA
    assert eligio

    es_principal = PRINCIPAL.get(codigo, (0, lambda f, m: True))[1]
    reales = [c[0] for c in REAL[nombre][2] if es_principal(c[0], c[1])]
    mal = []
    inicio, fin = get_ciclo_fechas(p.u, date(2026, 1, 20))
    while fin < HASTA:
        cuantos = sum(inicio <= f <= fin for f in reales)
        if inicio >= date(2026, 1, 20) and cuantos != 1:
            mal.append((str(inicio), str(fin), cuantos))
        inicio, fin = get_ciclo_fechas(p.u, fin + UN_DIA)
    assert len(mal) <= MESES_MAL.get(codigo, 0), mal
