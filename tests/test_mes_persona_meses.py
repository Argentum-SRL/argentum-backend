# -*- coding: utf-8 -*-
"""S3: ningún mes se pierde ni se junta, los cerrados no se mueven y los que vienen no se enciman."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import CicloTipo, Moneda
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest
from app.services import (
    cobros_persona_service,
    mes_persona_service,
    perfil_financiero_service,
    permitirse_service,
    presupuesto_mes_service,
    presupuesto_service,
)
from app.services.analisis_proyeccion_service import _armar_buckets_proyeccion
from app.services.consejos_extra_datos import recolectar_extra
from app.services.dashboard_service import (
    fin_para_lo_que_viene,
    get_ciclo_fechas,
    siguiente_de_siempre,
)
from app.services.mes_persona_calculo import Arranque, FilaEscrita, armar_turno, calcular_inicios
from tests.reloj import fijar_hoy
from tests.test_mes_persona import MILLON, feriados_fijos  # noqa: F401
from tests.test_mes_persona_bordes import EL_5, Caso
from tests.test_mes_persona_plata import _crear_gasto, _crear_presupuesto, _periodos
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

UN_DIA = timedelta(days=1)
PAR = ("trabajo", "sueldo")


def _dia(anio: int, mes: int, dia: int) -> date:
    return date(anio, mes, min(dia, calendar.monthrange(anio, mes)[1]))


# ------------------------------------------------------------------------------
# Un mes sin cargar no desaparece
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("cobra_el", [2, 4, 5, 7])
@pytest.mark.parametrize("desde_mes", [9, 10, 11])
def test_un_mes_sin_cargar_no_se_borra(db, monkeypatch, cobra_el, desde_mes):  # noqa: F811
    """No carga diciembre y en enero cobra antes, justo o después del 5: diciembre sigue estando."""
    arranque = date(2026, desde_mes, 6)
    cobros = [(date(2026, m, 5), MILLON) for m in range(6, desde_mes + 1)]
    caso = Caso(db, monkeypatch, arranque, cobros, [EL_5])
    hoy = arranque
    while hoy < date(2027, 1, 12):
        hoy += UN_DIA
        cobra = hoy == date(2027, 1, cobra_el) or (hoy.day == 5 and hoy < date(2026, 12, 1))
        caso.dia(hoy, *([MILLON] if cobra else []))
    esperadas = [(date(2026, m, 5), "cobro") for m in range(desde_mes, 12)]
    esperadas += [(date(2026, 12, 5), "siempre"), (date(2027, 1, cobra_el), "cobro")]
    assert caso.filas() == esperadas


# ------------------------------------------------------------------------------
# Cualquier día de cobro contra cualquier día de siempre
# ------------------------------------------------------------------------------


def _comienzos(siempre: int, cobra: int, hasta: date) -> tuple[list[date], list[date]]:
    """Comienzos revisando todos los días y los cobros (puntuales) que tenían que arrancarlos."""
    usuario = SimpleNamespace(
        ciclo_tipo=CicloTipo.DIA_FIJO, ciclo_valor=str(siempre), ciclo_ajuste_direccion=None
    )
    esperados = [_dia(a, m, cobra) for a in (2025, 2026, 2027) for m in range(1, 13)]
    arranque = Arranque(
        "ARS", frozenset({PAR}), D(500000), tuple((f, MILLON) for f in esperados),
        lambda a, b: [armar_turno(f, 0, 0) for f in esperados if a <= f <= b], lambda a, b: [],
    )
    hoy = primero = _dia(2025, 11, cobra)
    filas = [(primero, "cobro")]
    while hoy < hasta:
        hoy += UN_DIA
        corte = -2 if len(filas) >= 3 else 1
        quietas, cola = filas[:corte], filas[corte:]
        escritas = [
            FilaEscrita(f, o, o == "cobro", PAR, "ARS", f == filas[-1][0]) for f, o in cola
        ]
        nuevas = calcular_inicios(
            quietas[-1][0], escritas, arranque, lambda d: siguiente_de_siempre(usuario, d), hoy
        )
        filas = quietas + [(i.fecha, i.origen) for i in nuevas]
    return [f for f, _ in filas], [f for f in esperados if primero <= f <= hoy]


@pytest.mark.parametrize("distancia", [13, 14, 15, 16, 17])
def test_un_mes_por_cobro_aunque_caiga_lejos_del_dia_de_siempre(distancia):
    """Cobra puntual a unos 15 días del día de siempre: un mes por cobro, sin juntar ninguno."""
    mal = {}
    for siempre in range(1, 32, 3):
        cobra = (siempre + distancia - 1) % 31 + 1
        salieron, tenian = _comienzos(siempre, cobra, date(2026, 6, 30))
        if salieron != tenian:
            mal[(siempre, cobra)] = salieron
    assert mal == {}


@pytest.mark.parametrize("siempre,cobra", [("1", 15), ("1", 16), ("5", 20)])
def test_cobra_a_mitad_del_mes_de_siempre(db, monkeypatch, siempre, cobra):  # noqa: F811
    """Lo mismo por el camino real: lo elige recién cobrado y cobra puntual siete meses."""
    cobros = [(date(2026, m, cobra), MILLON) for m in range(8, 12)]
    forma = [CobroDichoIn(forma="mes", regla=str(cobra), arranca_mes=True)]
    hoy = date(2026, 11, cobra)
    caso = Caso(db, monkeypatch, hoy, cobros, forma, siempre=siempre)
    while hoy < date(2027, 5, 28):
        hoy += UN_DIA
        caso.dia(hoy, *([MILLON] if hoy.day == cobra else []))
    esperadas = [date(2026, 11, cobra), date(2026, 12, cobra)]
    assert caso.fechas() == esperadas + [date(2027, m, cobra) for m in range(1, 6)]


# ------------------------------------------------------------------------------
# El mes cerrado no se mueve al día siguiente de cambiar el arranque
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("como", ["otro_cobro", "otro_dia"])
def test_el_mes_cerrado_de_siempre_no_se_mueve_al_cambiar(db, monkeypatch, como):  # noqa: F811
    """El sueldo de noviembre no entró el 5; el 20/12 pasa a arrancar el 14: el 5/11 queda quieto."""
    otro = como == "otro_cobro"
    sub = "Bonos y extras" if otro else "Sueldo"
    formas = [CobroDichoIn(forma="mes", regla="5", arranca_mes=True, nombre="A")]
    if otro:
        formas.append(CobroDichoIn(forma="mes", regla="14", nombre="B"))
    cobros = [(date(2026, m, 5), MILLON) for m in range(7, 11)]
    hoy = date(2026, 10, 6)
    caso = Caso(db, monkeypatch, hoy, cobros, formas)
    if otro:
        caso.p.cobra(*[(date(2026, m, 14), D("900000")) for m in (7, 8, 9)], sub=sub)
    while hoy < date(2026, 12, 20):
        hoy += UN_DIA
        if hoy == date(2026, 12, 5):
            caso.dia(hoy, MILLON)
        elif hoy == date(2026, 11, 14) or (otro and hoy.day == 14):
            caso.dia(hoy, D("900000"), sub=sub)
        else:
            caso.dia(hoy)
    cerrados = [(date(2026, 10, 5), "cobro"), (date(2026, 11, 5), "siempre")]
    assert caso.filas() == cerrados + [(date(2026, 12, 5), "cobro")]

    nombre, cambio = ("B", {"arranca_mes": True}) if otro else ("A", {"regla": "14"})
    cobro = next(
        c for c in cobros_persona_service.obtener_cobros(db, caso.p.u, hoy=hoy).cobros
        if c.nombre == nombre
    )
    cobros_persona_service.editar_cobro(
        db, caso.p.u, cobro.id, CobroPatchRequest(**cambio), hoy=hoy
    )
    for _ in range(10):
        assert caso.fechas()[:2] == [f for f, _ in cerrados], hoy
        hoy += UN_DIA
        caso.dia(hoy)


def test_cambiar_antes_de_que_entre_el_cobro_nuevo_no_mueve_el_cerrado(db, monkeypatch):  # noqa: F811
    """Cobra el 5 y el 12; el 8/12 pasa a arrancar el 12: noviembre sigue desde el 5 y diciembre, el 12."""
    formas = [
        CobroDichoIn(forma="mes", regla="5", arranca_mes=True, nombre="A"),
        CobroDichoIn(forma="mes", regla="12", nombre="B"),
    ]
    cobros = [(date(2026, m, 5), MILLON) for m in range(7, 11)]
    hoy = date(2026, 10, 6)
    caso = Caso(db, monkeypatch, hoy, cobros, formas)
    caso.p.cobra(*[(date(2026, m, 12), D("900000")) for m in (7, 8, 9)], sub="Bonos y extras")
    presu = _crear_presupuesto(db, caso.p, "Comida")
    while hoy < date(2027, 1, 13):
        hoy += UN_DIA
        if hoy.day == 5:
            caso.dia(hoy, MILLON)
        elif hoy.day == 12:
            caso.dia(hoy, D("900000"), sub="Bonos y extras")
        else:
            caso.dia(hoy)
        if hoy == date(2026, 12, 8):
            b = next(
                c for c in cobros_persona_service.obtener_cobros(db, caso.p.u, hoy=hoy).cobros
                if c.nombre == "B"
            )
            cobros_persona_service.editar_cobro(
                db, caso.p.u, b.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
            )
        if hoy >= date(2026, 12, 8):
            assert caso.fechas()[:2] == [date(2026, 10, 5), date(2026, 11, 5)], hoy
            db.expire_all()
            periodos = [(p.fecha_inicio, p.fecha_fin) for p in _periodos(db, presu.id)]
            for (_, fin), (ini, _) in zip(periodos, periodos[1:]):
                assert ini == fin + UN_DIA, hoy
    assert caso.fechas()[2:] == [date(2026, 12, 12), date(2027, 1, 12)]


def test_un_periodo_que_se_parte_en_dos_meses_no_deja_hueco(db, monkeypatch):  # noqa: F811
    """Donde había un período ahora hay dos meses: el presupuesto suma el del medio."""
    cobros = [(date(2026, m, 5), MILLON) for m in range(7, 11)]
    hoy = date(2026, 10, 6)
    caso = Caso(db, monkeypatch, hoy, cobros, [EL_5])
    presu = _crear_presupuesto(db, caso.p, "Comida")
    for mes in (11, 12):
        hoy = date(2026, mes, 5)
        caso.dia(hoy, MILLON)
    octubre, noviembre, _ = _periodos(db, presu.id)
    db.delete(noviembre)
    octubre.fecha_fin = date(2026, 11, 20)
    db.commit()

    presupuesto_mes_service.acomodar_periodos(db, caso.p.u, hoy)
    db.commit()
    assert [(p.fecha_inicio, p.fecha_fin) for p in _periodos(db, presu.id)] == [
        (date(2026, 10, 5), date(2026, 11, 4)),
        (date(2026, 11, 5), date(2026, 12, 4)),
        (date(2026, 12, 5), date(2027, 1, 4)),
    ]


# ------------------------------------------------------------------------------
# Esperando mucho: los meses que vienen no se enciman con lo que ya cuenta fin de mes
# ------------------------------------------------------------------------------

VENCEN = [date(2026, 12, 20), date(2027, 1, 20), date(2027, 2, 20)]


def _heladera(db, caso) -> None:  # noqa: F811
    """Una compra en 3 cuotas de $10.000 que vencen los 20."""
    u, cuenta = caso.p.u, caso.p.cuenta
    tarjeta = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=cuenta.id, nombre="Visa",
        red=RedTarjeta.VISA, dia_cierre=8, dia_vencimiento=20,
        moneda=Moneda.ARS, estado=EstadoTarjeta.ACTIVA,
    )
    db.add(tarjeta)
    db.flush()

    def gasto(fecha, monto, padre):
        tx = Transaccion(
            id=uuid4(), usuario_id=u.id, billetera_id=cuenta.id, tarjeta_id=tarjeta.id,
            tipo=TipoTransaccion.EGRESO, monto=monto, moneda=Moneda.ARS, fecha=fecha,
            descripcion="Heladera", metodo_pago=MetodoPago.CREDITO,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            es_padre_cuotas=padre, es_cuota_hija=not padre,
        )
        db.add(tx)
        db.flush()
        return tx

    grupo = GrupoCuotas(
        id=uuid4(), usuario_id=u.id,
        transaccion_padre_id=gasto(date(2026, 11, 10), D("30000"), True).id,
        tarjeta_id=tarjeta.id, descripcion="Heladera", monto_total=D("30000"), cantidad_cuotas=3,
        tiene_interes=False, total_financiado=D("30000"), moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO, primer_vencimiento=VENCEN[0],
    )
    db.add(grupo)
    db.flush()
    for numero, vence in enumerate(VENCEN, start=1):
        hija = gasto(vence, D("10000"), False)
        hija.grupo_cuotas_id = grupo.id
        db.add(Cuota(
            id=uuid4(), grupo_id=grupo.id, transaccion_id=hija.id,
            numero_cuota=numero, monto_proyectado=D("10000"), fecha_vencimiento=vence, pagada=False,
        ))
    db.commit()


@pytest.fixture
def esperando(db, monkeypatch):  # noqa: F811
    """Mes desde el 1, cobra del 1 al 10 y el 17/12 todavía no cobró."""
    cobros = [(date(2026, m, 5), MILLON) for m in range(8, 12)]
    rango = CobroDichoIn(forma="mes", desde_dia=1, hasta_dia=10, arranca_mes=True)
    caso = Caso(db, monkeypatch, date(2026, 11, 20), cobros, [rango], siempre="1")
    caso.p.u.ciclo_valor = "1"  # el día de siempre no coincide con el cobro
    db.commit()
    _heladera(db, caso)
    hoy = date(2026, 12, 17)
    assert caso.dia(hoy) == (date(2026, 11, 5), hoy)
    return caso, hoy


ENERO = (date(2027, 1, 1), date(2027, 1, 31))
FEBRERO = (date(2027, 2, 1), date(2027, 2, 28))


def test_esperando_los_meses_que_vienen_siguen_a_fin_de_mes(esperando):
    """El que viene es enero entero y no del 18/12 al 31/1; no quedan huecos."""
    caso, hoy = esperando
    u = caso.p.u
    fin = fin_para_lo_que_viene(u, hoy)
    assert fin == caso.p.fin_de_mes(hoy).fin_ciclo == date(2026, 12, 31)
    assert get_ciclo_fechas(u, fin + UN_DIA) == ENERO
    assert get_ciclo_fechas(u, date(2027, 2, 14)) == FEBRERO
    dia = hoy
    while dia < date(2027, 6, 30):
        ini, fin_c = get_ciclo_fechas(u, dia)
        assert ini <= dia <= fin_c and get_ciclo_fechas(u, fin_c) == (ini, fin_c)
        assert get_ciclo_fechas(u, fin_c + UN_DIA)[0] == fin_c + UN_DIA
        dia += UN_DIA


def test_esperando_cada_cuota_cuenta_en_un_solo_mes(esperando, db):  # noqa: F811
    """La cuota del 20/12 es de este mes; enero y febrero llevan una cada uno."""
    caso, hoy = esperando
    u, una = caso.p.u, D("10000")

    datos = permitirse_service.recolectar(db, u, hoy=hoy)
    assert datos.ciclos_futuros[:2] == [ENERO, FEBRERO]
    assert datos.liberaciones[:3] == [una, una, D("0")]

    ciclos = []
    real = perfil_financiero_service.calcular_cuotas

    def espia(planes, meses):
        ciclos.extend(meses)
        return real(planes, meses)

    perfil_financiero_service.calcular_cuotas = espia
    try:
        perfil_financiero_service._recolectar_cuotas(db, u, hoy, "ARS", None, None, 3)
    finally:
        perfil_financiero_service.calcular_cuotas = real
    assert ciclos[:3] == [(date(2026, 11, 5), date(2026, 12, 31)), ENERO, FEBRERO]

    fdm = caso.p.fin_de_mes(hoy)
    extra = recolectar_extra(db, u, hoy, [], (fdm.inicio_ciclo, fdm.fin_ciclo))
    assert [(ini, tot["ARS"]) for ini, tot in extra.cuotas_proximas] == [
        (ENERO[0], una), (FEBRERO[0], una)
    ]

    meses = _armar_buckets_proyeccion(u, hoy, 3)
    assert [(m["fecha_inicio"], m["fecha_fin"]) for m in meses] == [
        (date(2026, 11, 5), date(2026, 12, 31)), ENERO, FEBRERO
    ]


def test_mes_fijo_los_que_vienen_quedan_igual(db, monkeypatch):  # noqa: F811
    """Sin elegirlo, el mes en curso y los que vienen son los de siempre."""
    hoy = date(2026, 12, 17)
    caso = Caso(db, monkeypatch, hoy, [(date(2026, 11, 5), MILLON)], siempre="1")
    _heladera(db, caso)
    assert fin_para_lo_que_viene(caso.p.u, hoy) == date(2026, 12, 31)
    datos = permitirse_service.recolectar(db, caso.p.u, hoy=hoy)
    assert datos.ciclos_futuros[:2] == [ENERO, FEBRERO]
    meses = _armar_buckets_proyeccion(caso.p.u, hoy, 2)
    assert (meses[0]["fecha_inicio"], meses[0]["fecha_fin"]) == (
        date(2026, 12, 1), date(2026, 12, 31)
    )


# ------------------------------------------------------------------------------
# Apagar la función mientras alguien espera
# ------------------------------------------------------------------------------


def test_apagar_mientras_espera_no_encima_presupuestos(esperando, db, monkeypatch):  # noqa: F811
    """El período estirado se corta donde empieza el nuevo; al prender, vuelve a haber uno solo."""
    caso, hoy = esperando
    presu = _crear_presupuesto(db, caso.p, "Comida")
    _crear_gasto(db, caso.p, date(2026, 12, 10), D("5000"))

    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", False)
    hoy += UN_DIA
    fijar_hoy(monkeypatch, hoy)
    presupuesto_service.renovar_presupuestos(db)
    db.expire_all()
    periodos = [(p.fecha_inicio, p.fecha_fin) for p in _periodos(db, presu.id)]
    assert periodos == [
        (date(2026, 11, 5), date(2026, 11, 30)), (date(2026, 12, 1), date(2026, 12, 31))
    ]

    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    mes_persona_service.revisar(db, caso.p.u, hoy=hoy)
    presupuesto_service.renovar_presupuestos(db)
    db.expire_all()
    periodos = [(p.fecha_inicio, p.fecha_fin) for p in _periodos(db, presu.id)]
    for (_, fin), (ini, _) in zip(periodos, periodos[1:]):
        assert ini == fin + UN_DIA
    assert sum(a <= hoy <= b for a, b in periodos) == 1
