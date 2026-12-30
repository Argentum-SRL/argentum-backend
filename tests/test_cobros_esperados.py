# -*- coding: utf-8 -*-
"""
tests/test_cobros_esperados.py — Qué cobros faltan entrar en el ciclo (auditoría de vida real, I1, I2, I3 y O1).

Cada persona cobra en fechas conocidas y fin de mes corre día por día. Lo esperado sale de esas
fechas, no del código: un día cualquiera falta lo que esa persona todavía cobra antes de que
termine su ciclo.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import uuid

import pytest

from app.models.categoria import Categoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import CicloAjusteDireccion, CicloTipo, Moneda
from app.services import dashboard_service, dias_habiles_service, fin_de_mes_service
from app.services.cobros_esperados_service import (
    _fechas_confiables,
    pendientes_de_fuente,
    turnos_mensuales,
)
from app.services.dashboard_service import get_date_by_rule
from tests.reloj import fijar_hoy
from tests.test_v7_personas_cuentas import _compat, _cuenta, _usuario, db  # noqa: F401

MILLON = D("1000000")

# Feriados nacionales de Argentina de 2026 (con los trasladables ya corridos).
FERIADOS_2026 = [
    date(2026, 1, 1), date(2026, 2, 16), date(2026, 2, 17), date(2026, 3, 23), date(2026, 3, 24),
    date(2026, 4, 2), date(2026, 4, 3), date(2026, 5, 1), date(2026, 5, 25), date(2026, 6, 15),
    date(2026, 6, 20), date(2026, 7, 9), date(2026, 7, 10), date(2026, 8, 17), date(2026, 10, 12),
    date(2026, 11, 23), date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 25),
]
FERIADOS_2027 = [date(2027, 1, 1), date(2027, 2, 8), date(2027, 2, 9)]


@pytest.fixture
def feriados(_compat):  # noqa: F811
    dias_habiles_service._feriados_cache[2026] = FERIADOS_2026
    dias_habiles_service._feriados_cache[2027] = FERIADOS_2027
    yield
    dias_habiles_service._feriados_cache[2026] = []
    dias_habiles_service._feriados_cache[2027] = []


class Persona:
    """Una persona con su cuenta en pesos y sus cobros cargados directo en la base."""

    def __init__(self, db, ciclo=("dia_fijo", "1"), direccion=None):  # noqa: F811
        self.db = db
        self.u = _usuario(db, "CE")
        self.u.ciclo_tipo = CicloTipo(ciclo[0])
        self.u.ciclo_valor = ciclo[1]
        if direccion:
            self.u.ciclo_ajuste_direccion = CicloAjusteDireccion(direccion)
        self.cuenta = _cuenta(db, self.u, "Galicia", Moneda.ARS, D("0"), es_principal=True)
        db.commit()

    def cobra(self, *cobros, cat="Trabajo", sub="Sueldo", moneda=Moneda.ARS):
        c = self.db.query(Categoria).filter(Categoria.nombre == cat).one()
        s = self.db.query(Subcategoria).filter(
            Subcategoria.categoria_id == c.id, Subcategoria.nombre == sub
        ).one() if sub else None
        for f, monto in cobros:
            self.db.add(Transaccion(
                id=uuid.uuid4(), usuario_id=self.u.id, billetera_id=self.cuenta.id,
                tipo=TipoTransaccion.INGRESO, monto=D(monto), moneda=moneda, fecha=f,
                descripcion=sub or cat, categoria_id=c.id, subcategoria_id=s.id if s else None,
                metodo_pago=MetodoPago.TRANSFERENCIA, origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            ))
        self.db.commit()
        return self

    def fin_de_mes(self, hoy):
        return fin_de_mes_service.calcular_fin_de_mes(self.db, self.u, hoy=hoy)

    def esperado(self, hoy):
        return self.fin_de_mes(hoy).ingreso_esperado


def dias(desde: date, hasta: date):
    while desde <= hasta:
        yield desde
        desde += timedelta(days=1)


def meses(desde: date, cuantos: int):
    y, m = desde.year, desde.month
    for _ in range(cuantos):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def recorrer(p: Persona, cobros, desde: date, hasta: date, **kw):
    """Corre fin de mes cada día, con los cobros entrando en su fecha, y junta los días que dan mal."""
    cargados = 0
    mal = []
    cobros = sorted(cobros)
    for hoy in dias(desde, hasta):
        nuevos = [c for c in cobros[cargados:] if c[0] <= hoy]
        p.cobra(*nuevos, **kw)
        cargados += len(nuevos)
        _, fin = dashboard_service.get_ciclo_fechas(p.u, hoy)
        real = sum((D(m) for f, m in cobros if hoy < f <= fin), D("0"))
        r = p.fin_de_mes(hoy)
        if r.ingreso_esperado != real:
            mal.append((str(hoy), str(fin), str(r.ingreso_esperado), str(real), str(r.proximo_ingreso)))
    return mal


# ------------------------------------------------------------------------------
# Cobros exactos, día por día: ni un sueldo de más ni uno de menos
# ------------------------------------------------------------------------------

REGLAS_HABILES = ["ultimo_dia_habil", "primer_dia_habil", "dia_habil_4"]


@pytest.mark.parametrize("ciclo", ["propio", "mes", "dia_10"])
@pytest.mark.parametrize("regla", REGLAS_HABILES)
def test_dia_habil_con_feriados(db, feriados, regla, ciclo):  # noqa: F811
    cobros = [(get_date_by_rule(regla, m, y), MILLON) for y, m in meses(date(2026, 3, 1), 12)]
    c = {"propio": ("regla", regla), "mes": ("dia_fijo", "1"), "dia_10": ("dia_fijo", "10")}[ciclo]
    p = Persona(db, ciclo=c)
    assert recorrer(p, cobros, date(2026, 8, 15), date(2026, 12, 31)) == []


@pytest.mark.parametrize("ciclo", ["1", "5", "28"])
@pytest.mark.parametrize("dia", [1, 5, 15, 28])
def test_dia_fijo(db, dia, ciclo):  # noqa: F811
    cobros = [(date(y, m, dia), MILLON) for y, m in meses(date(2026, 3, 1), 12)]
    p = Persona(db, ciclo=("dia_fijo", ciclo))
    assert recorrer(p, cobros, date(2026, 9, 1), date(2026, 12, 31)) == []


@pytest.mark.parametrize("pares", [(5, 20), (1, 15), (10, 25), (15, 30)])
def test_quincena_fija(db, pares):  # noqa: F811
    cobros = [(date(y, m, d), D("500000")) for y, m in meses(date(2026, 4, 1), 10) for d in pares
              if not (m == 2 and d > 28)]
    p = Persona(db)
    assert recorrer(p, cobros, date(2026, 9, 1), date(2026, 12, 31)) == []


def test_quincena_quince_y_ultimo_dia(db):  # noqa: F811
    from calendar import monthrange
    cobros = [(date(y, m, d), D("500000")) for y, m in meses(date(2026, 4, 1), 10)
              for d in (15, monthrange(y, m)[1])]
    p = Persona(db)
    assert recorrer(p, cobros, date(2026, 9, 1), date(2026, 12, 31)) == []


@pytest.mark.parametrize("ciclo", ["1", "10"])
@pytest.mark.parametrize("inicio,paso", [
    (date(2026, 5, 1), 7), (date(2026, 5, 6), 7), (date(2026, 5, 1), 14), (date(2026, 5, 8), 14),
])
def test_semanal_y_cada_catorce(db, inicio, paso, ciclo):  # noqa: F811
    cobros = [(inicio + timedelta(days=paso * i), D("250000")) for i in range(300 // paso)]
    p = Persona(db, ciclo=("dia_fijo", ciclo))
    assert recorrer(p, cobros, date(2026, 9, 1), date(2026, 12, 31)) == []


def test_sueldo_en_dos_partes_distintas(db):  # noqa: F811
    """Una parte a principio de mes y otra más chica dos semanas después."""
    cobros = [c for y, m in meses(date(2026, 4, 1), 10)
              for c in ((date(y, m, 3), D("700000")), (date(y, m, 17), D("300000")))]
    p = Persona(db)
    assert recorrer(p, cobros, date(2026, 9, 1), date(2026, 12, 31)) == []


# ------------------------------------------------------------------------------
# Atrasado y adelantado
# ------------------------------------------------------------------------------

def historia(dia, hasta_mes=11, monto=MILLON):
    return [(date(2026, m, dia), monto) for m in range(5, hasta_mes + 1)]


def test_sueldo_atrasado_se_espera_siete_dias(db):  # noqa: F811
    p = Persona(db).cobra(*historia(4))
    for hoy in dias(date(2026, 12, 1), date(2026, 12, 11)):
        r = p.fin_de_mes(hoy)
        assert (r.ingreso_esperado, r.proximo_ingreso) == (MILLON, date(2026, 12, 4)), hoy
        assert r.cobro_atrasado is (hoy > date(2026, 12, 4))
        if r.cobro_atrasado:
            assert r.libre_hasta_cobro is None
    r = p.fin_de_mes(date(2026, 12, 12))
    assert (r.ingreso_esperado, r.cobro_atrasado, r.proximo_ingreso) == (0, False, date(2027, 1, 4))


def test_sueldo_atrasado_entra_y_no_se_espera_otro(db):  # noqa: F811
    p = Persona(db).cobra(*historia(4), (date(2026, 12, 9), MILLON))
    for hoy in dias(date(2026, 12, 9), date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


@pytest.mark.parametrize("adelanto", [1, 2, 3, 5, 6])
def test_sueldo_adelantado_no_se_espera_dos_veces(db, adelanto):  # noqa: F811
    cobro = date(2026, 12, 8) - timedelta(days=adelanto)
    p = Persona(db).cobra(*historia(8), (cobro, MILLON))
    for hoy in dias(cobro, date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_sueldo_adelantado_al_ciclo_anterior(db):  # noqa: F811
    """El del 1/12 entró el 30/11: en diciembre no falta ninguno."""
    p = Persona(db).cobra(*[(date(2026, m, 1), MILLON) for m in range(6, 12)], (date(2026, 11, 30), MILLON))
    for hoy in dias(date(2026, 11, 30), date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_atrasado_que_entra_en_el_ciclo_siguiente_no_tapa_el_de_ese_ciclo(db):  # noqa: F811
    """El del 28/11 entró el 2/12: el del 28/12 se sigue esperando."""
    p = Persona(db).cobra(*historia(28, 10), (date(2026, 12, 2), MILLON))
    for hoy in dias(date(2026, 12, 2), date(2026, 12, 27)):
        assert p.esperado(hoy) == MILLON, hoy


@pytest.mark.parametrize("dias_reales", [(4, 9, 2, 7, 5, 10), (1, 8, 3, 10, 6, 2), (10, 10, 3, 9, 5, 8)])
def test_entre_el_uno_y_el_diez(db, dias_reales):  # noqa: F811
    """Cobra "del 1 al 10": después de cobrar no espera otro en el mes; antes de su día, uno solo."""
    cobros = [(date(2026, 7 + i, d), MILLON) for i, d in enumerate(dias_reales)]
    p = Persona(db).cobra(*cobros[:-1])
    ultimo = cobros[-1][0]
    assert p.esperado(date(2026, 12, 1)) == MILLON
    p.cobra(cobros[-1])
    for hoy in dias(ultimo, date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_primer_dia_habil_con_un_adelanto_en_la_historia(db, feriados):  # noqa: F811
    cobros = [(get_date_by_rule("primer_dia_habil", m, 2026), MILLON) for m in range(6, 13)]
    cobros[4] = (date(2026, 9, 30), MILLON)
    p = Persona(db, ciclo=("regla", "primer_dia_habil")).cobra(*cobros)
    for hoy in dias(date(2026, 12, 1), date(2027, 1, 3)):
        assert p.esperado(hoy) == 0, hoy


# ------------------------------------------------------------------------------
# Quincena y semana con una plata en camino
# ------------------------------------------------------------------------------

def test_quincena_atrasada(db):  # noqa: F811
    cobros = [(date(2026, m, d), D("500000")) for m in range(6, 12) for d in (5, 20)]
    p = Persona(db).cobra(*cobros)
    r = p.fin_de_mes(date(2026, 12, 3))
    assert (r.ingreso_esperado, r.cobros_en_ciclo, r.proximo_ingreso) == (MILLON, 2, date(2026, 12, 5))
    assert p.esperado(date(2026, 12, 10)) == MILLON
    p.cobra((date(2026, 12, 10), D("500000")))
    assert p.esperado(date(2026, 12, 10)) == D("500000")
    p.cobra((date(2026, 12, 18), D("500000")))
    assert p.esperado(date(2026, 12, 18)) == 0


def test_cobro_en_partes_descuenta_lo_que_ya_entro(db):  # noqa: F811
    p = Persona(db).cobra(*historia(5))
    p.cobra((date(2026, 12, 4), D("400000")))
    assert p.esperado(date(2026, 12, 4)) == D("600000")
    p.cobra((date(2026, 12, 9), D("600000")))
    assert p.esperado(date(2026, 12, 9)) == 0


def test_semanal_que_dejo_de_cobrar(db):  # noqa: F811
    cobros = [(date(2026, 7, 3) + timedelta(days=7 * i), D("250000")) for i in range(18)]
    ultimo = cobros[-1][0]
    p = Persona(db).cobra(*cobros)
    assert p.esperado(date(2026, 11, 2)) == D("1000000")
    assert p.esperado(ultimo + timedelta(days=25)) == 0


# ------------------------------------------------------------------------------
# Irregulares: no se inventa una fecha
# ------------------------------------------------------------------------------

def test_quincena_que_dejo_de_cobrar(db):  # noqa: F811
    """Último cobro el 20/10. Con dos quincenas sin cobrar no se espera más; con una sola, sí."""
    p = Persona(db).cobra(*[(date(2026, m, d), D("500000")) for m in range(5, 11) for d in (5, 20)])
    assert p.esperado(date(2026, 11, 14)) == D("500000")
    for hoy in dias(date(2026, 11, 28), date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_quincena_que_falto_una_vez(db):  # noqa: F811
    cobros = [(date(2026, m, d), D("500000")) for m in range(5, 12) for d in (5, 20) if (m, d) != (11, 20)]
    assert Persona(db).cobra(*cobros).esperado(date(2026, 12, 1)) == MILLON


def test_changas_sin_fecha_no_suman(db):  # noqa: F811
    fechas = [(8, 3), (8, 9), (8, 26), (9, 12), (9, 15), (9, 29), (10, 2), (10, 21), (10, 23),
              (11, 6), (11, 17), (11, 30), (12, 11)]
    montos = [30, 80, 15, 60, 25, 90, 40, 20, 70, 35, 55, 10, 45]
    p = Persona(db).cobra(*[(date(2026, m, d), D(x * 1000)) for (m, d), x in zip(fechas, montos)])
    for hoy in dias(date(2026, 12, 1), date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_cobra_casi_todos_los_dias(db):  # noqa: F811
    cobros = [(f, D("40000")) for f in dias(date(2026, 8, 1), date(2026, 12, 14)) if f.weekday() < 5]
    p = Persona(db).cobra(*cobros)
    r = p.fin_de_mes(date(2026, 12, 14))
    assert (r.ingreso_esperado, r.proximo_ingreso) == (0, None)


def test_sin_ingresos_y_un_solo_cobro(db):  # noqa: F811
    p = Persona(db)
    assert p.esperado(date(2026, 12, 14)) == 0
    p.cobra((date(2026, 12, 1), MILLON))
    assert p.esperado(date(2026, 12, 14)) == 0


def test_ingreso_en_dolares_no_suma_en_pesos(db):  # noqa: F811
    p = Persona(db).cobra(*[(date(2026, m, 20), D("1000")) for m in range(5, 12)], moneda=Moneda.USD)
    assert p.esperado(date(2026, 12, 14)) == 0


def test_dos_fuentes(db):  # noqa: F811
    p = Persona(db).cobra(*historia(5), (date(2026, 12, 5), MILLON))
    p.cobra(*historia(20, monto=D("200000")), cat="Inversiones", sub="Alquileres")
    r = p.fin_de_mes(date(2026, 12, 14))
    assert (r.ingreso_esperado, r.proximo_ingreso) == (D("200000"), date(2026, 12, 20))


# ------------------------------------------------------------------------------
# Aguinaldo
# ------------------------------------------------------------------------------

def con_aguinaldo(db, *aguinaldos):  # noqa: F811
    p = Persona(db).cobra(*historia(5, 12))
    return p.cobra(*[(f, D("500000")) for f in aguinaldos], sub="Aguinaldo")


def test_aguinaldo_que_falta_cobrar(db):  # noqa: F811
    p = con_aguinaldo(db, date(2026, 6, 30))
    r = p.fin_de_mes(date(2026, 12, 14))
    assert (r.ingreso_esperado, r.proximo_ingreso) == (D("500000"), date(2026, 12, 18))
    assert p.esperado(date(2026, 12, 25)) == D("500000")
    assert p.esperado(date(2026, 12, 26)) == 0


@pytest.mark.parametrize("cobro", [date(2026, 12, 10), date(2026, 12, 18), date(2026, 12, 22)])
def test_aguinaldo_ya_cobrado(db, cobro):  # noqa: F811
    p = con_aguinaldo(db, date(2026, 6, 30), cobro)
    for hoy in dias(cobro, date(2026, 12, 31)):
        assert p.esperado(hoy) == 0, hoy


def test_nunca_cobro_aguinaldo(db):  # noqa: F811
    assert con_aguinaldo(db).esperado(date(2026, 12, 14)) == 0


def test_aguinaldo_de_quien_cobra_por_quincena(db):  # noqa: F811
    cobros = [(date(2026, m, d), D("500000")) for m in range(6, 13) for d in (5, 20) if (m, d) != (12, 20)]
    p = Persona(db).cobra(*cobros)
    p.cobra((date(2026, 6, 30), D("500000")), sub="Aguinaldo")
    r = p.fin_de_mes(date(2026, 12, 14))
    assert (r.cobros_en_ciclo, r.ingreso_esperado) == (2, D("1000000"))


# ------------------------------------------------------------------------------
# Funciones de los turnos
# ------------------------------------------------------------------------------

def test_turnos_mensuales_elige_el_que_mas_se_acerca():
    ultimos_habiles = [date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 30)]
    dia_30 = [date(2026, 8, 30), date(2026, 9, 30), date(2026, 10, 30)]
    assert turnos_mensuales(ultimos_habiles, dia_30, ultimos_habiles) == ultimos_habiles
    del_10 = [date(2026, 8, 10), date(2026, 9, 10), date(2026, 10, 10)]
    assert turnos_mensuales(del_10, del_10, ultimos_habiles) == del_10
    assert turnos_mensuales(del_10, del_10, []) == del_10


@pytest.mark.parametrize("dias_reales, esperado", [
    ([10, 12, 8, 10], True),       # cerca de su día
    ([10, 12, 28, 10], True),      # uno de cuatro afuera
    ([10, 28, 29, 10], False),     # dos afuera: no hay fecha
])
def test_fechas_confiables(dias_reales, esperado):
    fechas = [date(2026, m, d) for m, d in zip(range(8, 12), dias_reales)]
    turnos = {10: [date(2026, m, 10) for m in range(7, 13)]}
    assert _fechas_confiables(fechas, turnos) is esperado


def test_ingreso_variable_no_espera_mas_que_lo_que_suele_entrar():
    cobros = [(date(2026, m, 10), D(x)) for m, x in ((9, 900000), (10, 600000), (11, 800000))]
    args = (cobros, date(2026, 12, 1), date(2026, 12, 31), False, None)
    assert [c.monto for c in pendientes_de_fuente(*args)] == [D("600000")]
    assert [c.monto for c in pendientes_de_fuente(*args, tope=D("500000"))] == [D("500000")]


# ------------------------------------------------------------------------------
# La plata de más o de menos llega bien a los otros números
# ------------------------------------------------------------------------------

def test_llega_a_libre_y_a_me_lo_puedo_permitir(db, monkeypatch):  # noqa: F811
    """Ya cobró el 4: ni la plata libre ni ¿Me lo puedo permitir? cambian el 7."""
    from app.services.permitirse_service import recolectar

    p = Persona(db).cobra(*historia(4, hasta_mes=12))
    datos = []
    for hoy in (date(2026, 12, 4), date(2026, 12, 7)):
        fijar_hoy(monkeypatch, hoy)
        r = p.fin_de_mes(hoy)
        assert r.ingreso_esperado == 0
        d = recolectar(db, p.u, hoy)
        assert d.libre == r.libre_ars
        assert d.finales == r.rango.finales
        datos.append(d.libre)
    assert datos[0] == datos[1]
