# -*- coding: utf-8 -*-
"""Pruebas de correcciones de S2: reparto único, historia, estados, dólares y aislamiento."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import uuid

import pytest
from sqlalchemy import select

from app.models.categoria import Categoria, TipoCategoria
from app.models.cobro_persona import CobroPersona
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.services import cobros_persona_service, dias_habiles_service
from app.services.cobros_dichos_service import CobroDicho
from app.services.cobros_esperados_service import cobros_pendientes, techo_de_cobros
from app.services.cobros_reparto_service import resolver_reparto
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401

MILLON = D("1000000")
HOY_DEFECTO = date(2026, 12, 2)


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Carga los feriados fijos de prueba en _feriados_cache y restaura al terminar."""
    cache_anterior = {
        anio: list(fechas)
        for anio, fechas in dias_habiles_service._feriados_cache.items()
    }
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [
            fecha for fecha in FERIADOS if fecha.year == anio
        ]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_anterior)


def _cargar_mensual(
    p: Persona,
    dia: int,
    monto: D,
    *,
    desde_mes: int = 6,
    hasta_mes: int = 11,
    cat: str = "Trabajo",
    sub: str = "Sueldo",
    moneda: Moneda = Moneda.ARS,
) -> Persona:
    cobros = [(date(2026, m, dia), monto) for m in range(desde_mes, hasta_mes + 1)]
    return p.cobra(*cobros, cat=cat, sub=sub, moneda=moneda)


def _ingresar_categoria_ingreso(
    p: Persona,
    fecha: date,
    monto: D,
    cat_nombre: str,
    sub_nombre: str,
    moneda: Moneda = Moneda.ARS,
) -> None:
    """Inserta un ingreso eligiendo explícitamente la categoría de tipo INGRESO."""
    sub = (
        p.db.query(Subcategoria)
        .join(Categoria, Categoria.id == Subcategoria.categoria_id)
        .filter(
            Categoria.nombre == cat_nombre,
            Categoria.tipo == TipoCategoria.INGRESO,
            Subcategoria.nombre == sub_nombre,
        )
        .one()
    )
    p.db.add(
        Transaccion(
            id=uuid.uuid4(),
            usuario_id=p.u.id,
            billetera_id=p.cuenta.id,
            tipo=TipoTransaccion.INGRESO,
            monto=monto,
            moneda=moneda,
            fecha=fecha,
            descripcion=sub_nombre,
            categoria_id=sub.categoria_id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        )
    )
    p.db.commit()


def _pendientes_mes(p: Persona, hoy: date, hasta: date) -> list:
    res_ing = obtener_ingreso_habitual(p.db, p.u, hoy=hoy, moneda="ARS")
    return cobros_pendientes(
        p.db, p.u, res_ing, hoy, hasta, moneda="ARS", con_estimados=True
    )


# ------------------------------------------------------------------------------
# Caso 1: plata grande única cerca de la fecha no desplaza al sueldo
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cat_extra", "sub_extra", "monto_extra", "dia_extra"),
    [
        ("Trabajo", "Bonos y extras", D("3500000"), 6),
        ("Trabajo", "Ventas", D("8000000"), 7),
        ("Otros", "Regalos", D("4000000"), 5),
        ("Otros", "Cobros de personas", D("4000000"), 5),
    ],
)
def test_caso1_ingreso_eventual_grande_no_tapa_el_sueldo(
    db, monkeypatch, cat_extra, sub_extra, monto_extra, dia_extra  # noqa: F811
):
    """Sueldo $500k el 5 + bono/venta/regalo/devolución grande en noviembre: espera $500k."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, D("500000"))
    _ingresar_categoria_ingreso(
        p, date(2026, 11, dia_extra), monto_extra, cat_extra, sub_extra
    )

    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5")],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    p.u.ciclo_valor = "1"  # el día de siempre no coincide con el cobro
    db.commit()
    assert p.fin_de_mes(hoy).ingreso_esperado == D("500000")
    assert len(resp.cobros) == 1
    assert resp.cobros[0].arranca_mes is True
    assert resp.cobros[0].monto_texto == "Suele ser unos $500.000."


def test_caso1_un_solo_sueldo_y_bono_unico_espera_sueldo(db, monkeypatch):  # noqa: F811
    """Con un solo sueldo ($500k el 5/11) y Bonos $3M el 6/11, PUT 'el 5' espera $500k."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra((date(2026, 11, 5), D("500000")))
    _ingresar_categoria_ingreso(
        p, date(2026, 11, 6), D("3000000"), "Trabajo", "Bonos y extras"
    )
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5")],
            mes="siempre",
        ),
        hoy=hoy,
    )
    assert p.fin_de_mes(hoy).ingreso_esperado == D("500000")


# ------------------------------------------------------------------------------
# Caso 2: cobro terminado no vuelve con cualquier plata ni frena un trabajo nuevo
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("dicho_por_put", [False, True])
def test_caso2a_terminado_no_vuelve_con_changa_chica(db, monkeypatch, dicho_por_put):  # noqa: F811
    """Terminado el 2/12 (aprendido o dicho), entran $40k el 8/12: espera 0 y sigue terminado."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    if dicho_por_put:
        resp = cobros_persona_service.guardar_forma(
            db,
            p.u,
            CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")]),
            hoy=hoy,
        )
    else:
        resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)

    cobros_persona_service.editar_cobro(
        db, p.u, resp.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra((date(2026, 12, 8), D("40000")))

    hoy_9 = date(2026, 12, 9)
    fijar_hoy(monkeypatch, hoy_9)
    assert p.fin_de_mes(hoy_9).ingreso_esperado == D("0")

    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    assert p.fin_de_mes(hoy_ene).ingreso_esperado == D("0")
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_ene)
    assert lista.cobros == []
    assert len(lista.terminados) == 1


@pytest.mark.parametrize("dia_nuevo", [15, 5, 8, 10])
def test_caso2b_terminado_y_trabajo_nuevo_por_put(db, monkeypatch, dia_nuevo):  # noqa: F811
    """Terminado el del 5 ($1M), PUT nuevo día y cobra $1.5M: el 3/1 espera $1.5M y viejo sigue terminado."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, resp.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(nombre="Nuevo", forma="mes", regla=str(dia_nuevo))],
            mes="siempre",
        ),
        hoy=hoy,
    )
    p.cobra((date(2026, 12, dia_nuevo), D("1500000")))

    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    assert p.fin_de_mes(hoy_ene).ingreso_esperado == D("1500000")
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_ene)
    assert len(lista.cobros) == 1
    assert lista.cobros[0].nombre == "Nuevo"
    assert len(lista.terminados) == 1


@pytest.mark.parametrize(
    ("dicho_por_put", "monto_12"),
    [
        (True, D("900000")),
        (False, D("900000")),
        (True, D("300000")),
        (False, D("300000")),
    ],
)
def test_caso2c_dos_trabajos_uno_termina_otro_se_atrasa_al_9(
    db, monkeypatch, dicho_por_put, monto_12  # noqa: F811
):
    """5 y 12, terminado el 12, el del 5 entra el 9/12: el 10/12 espera 0 y el 3/1 $300k."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("300000")), 12, monto_12)
    if dicho_por_put:
        resp = cobros_persona_service.guardar_forma(
            db,
            p.u,
            CobrosFormaRequest(
                cobros=[
                    CobroDichoIn(nombre="A", forma="mes", regla="5"),
                    CobroDichoIn(nombre="B", forma="mes", regla="12"),
                ]
            ),
            hoy=hoy,
        )
    else:
        resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)

    c12 = next(c for c in resp.cobros if c.regla == "12")
    cobros_persona_service.editar_cobro(
        db, p.u, c12.id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra((date(2026, 12, 9), D("300000")))

    hoy_10 = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy_10)
    assert p.fin_de_mes(hoy_10).ingreso_esperado == D("0")

    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    assert p.fin_de_mes(hoy_ene).ingreso_esperado == D("300000")
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_ene)
    assert len(lista.terminados) == 1


def test_caso2d_terminado_vuelve_con_monto_parecido(db, monkeypatch):  # noqa: F811
    """Terminado el 2/12 y entra $1M el 5/12: vuelve a activo y se vuelve a esperar."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, resp.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra((date(2026, 12, 5), MILLON))

    hoy_6 = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy_6)
    lista = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_6)
    assert len(lista.cobros) == 1
    assert lista.terminados == []

    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    assert p.fin_de_mes(hoy_ene).ingreso_esperado == MILLON


# ------------------------------------------------------------------------------
# Caso 3: corregir la fecha más de 7 días, sin fecha fija, por día y dos aprendidos
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dia_viejo", "dia_nuevo", "por_put"),
    [
        (5, 20, False),
        (1, 10, False),
        (5, 13, False),
        (5, 12, False),
        (5, 20, True),
    ],
)
def test_caso3_corregir_fecha_espera_en_fecha_nueva_y_un_solo_cobro(
    db, monkeypatch, dia_viejo, dia_nuevo, por_put  # noqa: F811
):
    """Corregir la fecha por PATCH o PUT espera solo la nueva fecha y muestra un cobro con monto."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), dia_viejo, MILLON)

    if por_put:
        resp = cobros_persona_service.guardar_forma(
            db,
            p.u,
            CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla=str(dia_nuevo))]),
            hoy=hoy,
        )
    else:
        r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
        resp = cobros_persona_service.editar_cobro(
            db,
            p.u,
            r0.cobros[0].id,
            CobroPatchRequest(forma="mes", regla=str(dia_nuevo)),
            hoy=hoy,
        )

    assert len(resp.cobros) == 1
    assert resp.cobros[0].monto_texto == "Suele ser unos $1.000.000."

    pends_2 = _pendientes_mes(p, hoy, date(2026, 12, 31))
    assert [(c.fecha, c.monto) for c in pends_2] == [(date(2026, 12, dia_nuevo), MILLON)]
    assert p.fin_de_mes(hoy).ingreso_esperado == MILLON

    hoy_14 = date(2026, 12, 14)
    fijar_hoy(monkeypatch, hoy_14)
    pends_14 = _pendientes_mes(p, hoy_14, date(2026, 12, 31))
    assert [(c.fecha, c.monto) for c in pends_14] == [(date(2026, 12, dia_nuevo), MILLON)]
    assert p.fin_de_mes(hoy_14).ingreso_esperado == MILLON

    p.cobra((date(2026, 12, dia_nuevo), MILLON))
    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    r_ene = p.fin_de_mes(hoy_ene)
    assert r_ene.ingreso_esperado == MILLON
    assert r_ene.proximo_ingreso == date(2027, 1, dia_nuevo)


def test_caso3_por_put_un_ingreso_suelto_cerca_de_la_fecha_nueva_no_gana(
    db, monkeypatch  # noqa: F811
):
    """Cobraba el 5, dice "el 20" y tuvo una venta única el 19/11: sigue esperando su sueldo."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    p.cobra((date(2026, 11, 19), D("300000")), sub="Ventas")
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="20")]),
        hoy=hoy,
    )
    assert [(c.fecha, c.monto) for c in _pendientes_mes(p, hoy, date(2026, 12, 31))] == [
        (date(2026, 12, 20), MILLON)
    ]


def test_caso3_cambiar_nombre_despues_de_corregir_da_igual(db, monkeypatch):  # noqa: F811
    """Cambiar el nombre después de corregir la fecha mantiene pendiente el 20/12 y un solo cobro."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cid = r0.cobros[0].id
    cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(forma="mes", regla="20"), hoy=hoy
    )
    resp = cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(nombre="Sueldo principal"), hoy=hoy
    )
    assert len(resp.cobros) == 1
    assert resp.cobros[0].nombre == "Sueldo principal"
    assert resp.cobros[0].monto_texto == "Suele ser unos $1.000.000."
    assert [(c.fecha, c.monto) for c in _pendientes_mes(p, hoy, date(2026, 12, 31))] == [
        (date(2026, 12, 20), MILLON)
    ]


def test_caso3_corregido_al_20_si_cobra_el_5_12_no_espera_otro(db, monkeypatch):  # noqa: F811
    """Cobraba el 5, corrige al 20, y el 5/12 le pagan una vez más: el 6/12 espera 0."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, r0.cobros[0].id, CobroPatchRequest(forma="mes", regla="20"), hoy=hoy
    )
    p.cobra((date(2026, 12, 5), MILLON))

    hoy_6 = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy_6)
    assert p.fin_de_mes(hoy_6).ingreso_esperado == D("0")


@pytest.mark.parametrize("forma", ["sin_fecha", "dia_o_trabajo"])
@pytest.mark.parametrize("por_put", [False, True])
def test_caso3_sin_fecha_y_por_dia_espera_cero_y_sigue_en_techo(
    db, monkeypatch, forma, por_put  # noqa: F811
):
    """PATCH y PUT a sin_fecha o dia_o_trabajo: espera 0 y techo_de_cobros sigue en $1M."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)

    if por_put:
        resp = cobros_persona_service.guardar_forma(
            db,
            p.u,
            CobrosFormaRequest(cobros=[CobroDichoIn(forma=forma)], mes="siempre"),
            hoy=hoy,
        )
    else:
        r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
        resp = cobros_persona_service.editar_cobro(
            db, p.u, r0.cobros[0].id, CobroPatchRequest(forma=forma), hoy=hoy
        )

    assert len(resp.cobros) == 1
    assert resp.cobros[0].forma == forma
    assert p.fin_de_mes(hoy).ingreso_esperado == D("0")
    assert techo_de_cobros(db, p.u, hoy, date(2026, 12, 31)) == D("1000000.00")


def test_caso3_dos_aprendidos_corrige_el_12_al_25(db, monkeypatch):  # noqa: F811
    """Aprendidos $300k el 5 y $900k el 12; corrige el 12 al 25: espera $300k el 5 y $900k el 25."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("300000")), 12, D("900000"))
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    c12 = next(c for c in r0.cobros if c.regla == "12")
    cobros_persona_service.editar_cobro(
        db, p.u, c12.id, CobroPatchRequest(forma="mes", regla="25"), hoy=hoy
    )

    pends = _pendientes_mes(p, hoy, date(2026, 12, 31))
    assert [(c.fecha, c.monto) for c in pends] == [
        (date(2026, 12, 5), D("300000")),
        (date(2026, 12, 25), D("900000")),
    ]
    assert p.fin_de_mes(hoy).ingreso_esperado == D("1200000")


# ------------------------------------------------------------------------------
# Caso 4: el que más paga con dólares y con mensual + semanal
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("monto_usd", "con_cotizacion", "moneda_ganadora"),
    [
        (D("2000"), True, "USD"),
        (D("100"), True, "ARS"),
        (D("2000"), False, None),
    ],
)
def test_caso4_el_que_mas_paga_con_dolares(
    db, monkeypatch, monto_usd, con_cotizacion, moneda_ganadora  # noqa: F811
):
    """Compara USD en pesos al oficial compra; sin cotización no elige todavía."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    db.query(CotizacionDolar).delete()
    db.commit()
    if con_cotizacion:
        db.add(
            CotizacionDolar(
                fecha=hoy,
                tipo="oficial",
                compra=D("1000"),
                venta=D("1050"),
                promedio=D("1025"),
            )
        )
        db.commit()

    p = _cargar_mensual(Persona(db), 10, D("500000"))
    _cargar_mensual(p, 3, monto_usd, moneda=Moneda.USD)

    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Dol", forma="mes", regla="3", moneda="USD"),
                CobroDichoIn(nombre="Pes", forma="mes", regla="10", moneda="ARS"),
            ],
            mes="el_que_mas_paga",
        ),
        hoy=hoy,
    )
    arrancan = [c for c in resp.cobros if c.arranca_mes]
    if moneda_ganadora is None:
        assert arrancan == []
    else:
        assert len(arrancan) == 1
        assert arrancan[0].moneda == moneda_ganadora


def test_caso4_mensual_y_semanal_elige_el_mensual(db, monkeypatch):  # noqa: F811
    """Mensual con 6 meses y otro semanal: los semanales no traban y elige el mensual."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, D("600000"))
    dia = date(2026, 9, 4)
    while dia < hoy:
        p.cobra((dia, D("80000")), sub="Freelance y changas")
        dia += timedelta(days=7)

    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Sueldo", forma="mes", regla="5"),
                CobroDichoIn(nombre="Changa", forma="semana", dia_semana=4),
            ],
            mes="el_que_mas_paga",
        ),
        hoy=hoy,
    )
    arrancan = [c for c in resp.cobros if c.arranca_mes]
    assert len(arrancan) == 1
    assert arrancan[0].nombre == "Sueldo"


# ------------------------------------------------------------------------------
# Casos A, B, C, D, F y adicionales
# ------------------------------------------------------------------------------


def test_casoA_quincena_dicha_un_solo_cobro_y_espera_un_millon(db, monkeypatch):  # noqa: F811
    """Quincena $500k el 5 y 20, PUT quincena 5 y 20: 1 cobro en lista y espera $1M."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("500000")), 20, D("500000"))
    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="quincena", desde_dia=5, hasta_dia=20)],
            mes="siempre",
        ),
        hoy=hoy,
    )
    assert len(resp.cobros) == 1
    assert resp.cobros[0].texto == "El 5 y el 20"
    assert p.fin_de_mes(hoy).ingreso_esperado == MILLON


def test_casoB_cruzado_1_2_espera_1200000(db, monkeypatch):  # noqa: F811
    """A $300k el 5 y B $900k el 8, con oct (7, 8) y nov (5, 6): A=$300k, B=$900k, espera $1.2M."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db)
    for mes, dia_a, dia_b in ((8, 5, 8), (9, 5, 8), (10, 7, 8), (11, 5, 6)):
        p.cobra((date(2026, mes, dia_a), D("300000")), (date(2026, mes, dia_b), D("900000")))

    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="A", forma="mes", regla="5"),
                CobroDichoIn(nombre="B", forma="mes", regla="8"),
            ]
        ),
        hoy=hoy,
    )
    por_nom = {c.nombre: c.monto_texto for c in resp.cobros}
    assert por_nom == {
        "A": "Suele ser unos $300.000.",
        "B": "Suele ser unos $900.000.",
    }
    assert p.fin_de_mes(hoy).ingreso_esperado == D("1200000")


def test_casoB_dos_mismo_dia_termina_900000_espera_300000(db, monkeypatch):  # noqa: F811
    """Dos el mismo día ($300k y $900k): termina el que muestra $900k y espera $300k."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("300000")), 5, D("900000"))
    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="A", forma="mes", regla="5"),
                CobroDichoIn(nombre="B", forma="mes", regla="5"),
            ]
        ),
        hoy=hoy,
    )
    de_900 = next(c for c in resp.cobros if c.monto_texto == "Suele ser unos $900.000.")
    cobros_persona_service.editar_cobro(
        db, p.u, de_900.id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    assert p.fin_de_mes(hoy).ingreso_esperado == D("300000")

    p.cobra((date(2026, 12, 5), D("300000")))
    fijar_hoy(monkeypatch, date(2026, 12, 6))
    assert p.fin_de_mes(date(2026, 12, 6)).ingreso_esperado == D("0")
    fijar_hoy(monkeypatch, date(2027, 1, 3))
    assert p.fin_de_mes(date(2027, 1, 3)).ingreso_esperado == D("300000")


def test_casoC_cada_14_con_extra_chico_mantiene_fechas_y_monto(db, monkeypatch):  # noqa: F811
    """Cada 14 días viernes $400k (9/10 al 20/11) + extra $20k el 8/12: 4/12 y 18/12 ($400k)."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db)
    dia = date(2026, 10, 9)
    while dia < hoy:
        p.cobra((dia, D("400000")))
        dia += timedelta(days=14)
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="cada_14", dia_semana=4)]),
        hoy=hoy,
    )
    p.cobra((date(2026, 12, 8), D("20000")))

    hoy_9 = date(2026, 12, 9)
    fijar_hoy(monkeypatch, hoy_9)
    pends = _pendientes_mes(p, hoy_9, date(2026, 12, 31))
    assert [c.fecha for c in pends] == [date(2026, 12, 4), date(2026, 12, 18)]
    assert pends[1].monto == D("400000")


def test_casoD_juntos_terminados_vuelven_juntos_y_arranca_en_parte_va_al_principal(
    db, monkeypatch  # noqa: F811
):
    """Dos juntos terminados: entra plata de la parte -> vuelve el grupo; arranca en parte -> principal."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, D("600000"))
    _cargar_mensual(p, 10, D("400000"), sub="Bonos y extras")

    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    sueldo = next(c for c in r0.cobros if c.nombre == "Sueldo")
    bono = next(c for c in r0.cobros if c.nombre == "Bonos y extras")
    rj = cobros_persona_service.juntar_cobros(db, p.u, [sueldo.id, bono.id], hoy=hoy)
    id_princ = rj.cobros[0].id
    id_parte = rj.cobros[0].partes[0].id

    # arranca_mes True en la parte pasa al principal; False en la parte no cambia nada
    r_arr = cobros_persona_service.editar_cobro(
        db, p.u, id_parte, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    assert r_arr.cobros[0].id == id_princ
    assert r_arr.cobros[0].arranca_mes is True
    fila_parte = db.get(CobroPersona, id_parte)
    assert fila_parte is not None and fila_parte.arranca_mes is False

    r_no = cobros_persona_service.editar_cobro(
        db, p.u, id_parte, CobroPatchRequest(arranca_mes=False), hoy=hoy
    )
    assert r_no.cobros[0].arranca_mes is True

    # Termina el principal -> se terminan los dos
    cobros_persona_service.editar_cobro(
        db, p.u, id_princ, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra((date(2026, 12, 10), D("400000")), sub="Bonos y extras")

    hoy_11 = date(2026, 12, 11)
    fijar_hoy(monkeypatch, hoy_11)
    r_vuelve = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_11)
    assert len(r_vuelve.cobros) == 1
    assert len(r_vuelve.cobros[0].partes) == 1
    assert r_vuelve.terminados == []

    hoy_ene = date(2027, 1, 3)
    fijar_hoy(monkeypatch, hoy_ene)
    p.u.ciclo_valor = "1"  # el día de siempre no coincide con el cobro
    db.commit()
    assert p.fin_de_mes(hoy_ene).ingreso_esperado == D("1000000")


def test_casoF_dos_personas_aisladas_en_lista_y_motor(db, monkeypatch):  # noqa: F811
    """Dos personas con cobros guardados e ingresos no se mezclan ni en GET ni en el motor."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)

    p_a = _cargar_mensual(Persona(db), 5, MILLON)
    p_b = _cargar_mensual(Persona(db), 5, D("700000"))

    ra = cobros_persona_service.guardar_forma(
        db,
        p_a.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(nombre="DeA", forma="mes", regla="5")]),
        hoy=hoy,
    )
    cobros_persona_service.editar_cobro(
        db, p_a.u, ra.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    cobros_persona_service.guardar_forma(
        db,
        p_b.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(nombre="DeB", forma="mes", regla="5")]),
        hoy=hoy,
    )

    get_a = cobros_persona_service.obtener_cobros(db, p_a.u, hoy=hoy)
    get_b = cobros_persona_service.obtener_cobros(db, p_b.u, hoy=hoy)
    assert [c.nombre for c in get_a.cobros] == []
    assert [c.nombre for c in get_a.terminados] == ["DeA"]
    assert [c.nombre for c in get_b.cobros] == ["DeB"]
    assert [c.nombre for c in get_b.terminados] == []

    assert p_a.fin_de_mes(hoy).ingreso_esperado == D("0")
    assert p_b.fin_de_mes(hoy).ingreso_esperado == D("700000")

    # Tercera persona sin filas en cobros_persona tampoco se ve afectada por el terminado de A
    p_c = _cargar_mensual(Persona(db), 5, D("700000"))
    assert p_c.fin_de_mes(hoy).ingreso_esperado == D("700000")


def test_sin_filas_en_cobros_persona_igual_que_antes(db, monkeypatch):  # noqa: F811
    """Sin filas en cobros_persona (o con fila en otra fuente), la cuenta queda intacta."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    assert db.execute(select(CobroPersona)).scalars().all() == []
    assert p.fin_de_mes(hoy).ingreso_esperado == MILLON

    # Una fila que no afecta a Sueldo (otra fuente sin cobros) deja Sueldo por el camino de hoy
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Sueldo", forma="mes", regla="5"),
                CobroDichoIn(nombre="Alquiler", forma="mes", regla="20"),
            ]
        ),
        hoy=hoy,
    )
    assert p.fin_de_mes(hoy).ingreso_esperado == MILLON


def test_dos_trabajos_con_fechas_separadas(db, monkeypatch):  # noqa: F811
    """Dos trabajos en fechas separadas (5 y 20) se reparten cada uno lo suyo."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, D("500000"))
    _cargar_mensual(p, 20, D("300000"), cat="Inversiones", sub="Alquileres")

    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Sueldo", forma="mes", regla="5"),
                CobroDichoIn(nombre="Alquiler", forma="mes", regla="20"),
            ]
        ),
        hoy=hoy,
    )
    pends = _pendientes_mes(p, hoy, date(2026, 12, 31))
    assert [(c.fecha, c.monto) for c in pends] == [
        (date(2026, 12, 5), D("500000")),
        (date(2026, 12, 20), D("300000")),
    ]
    assert p.fin_de_mes(hoy).ingreso_esperado == D("800000")


def test_turno_que_convive_5_aprendido_y_12_dicho_se_sigue_esperando(
    db, monkeypatch  # noqa: F811
):
    """5 aprendido y 12 dicho, los dos todos los meses: conviven y se esperan ambos."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("300000")), 12, D("900000"))

    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(nombre="Trabajo B", forma="mes", regla="12")]),
        hoy=hoy,
    )
    assert len(resp.cobros) == 2
    pends = _pendientes_mes(p, hoy, date(2026, 12, 31))
    assert [(c.fecha, c.monto) for c in pends] == [
        (date(2026, 12, 5), D("300000")),
        (date(2026, 12, 12), D("900000")),
    ]
    assert p.fin_de_mes(hoy).ingreso_esperado == D("1200000")


def test_terminado_conserva_su_fecha_aunque_entre_otra_plata(db, monkeypatch):  # noqa: F811
    """Terminado el del 5; después entran $40.000 el 18: en terminados sigue diciendo el 5."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, r0.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra((date(2026, 12, 18), D("40000")))
    fijar_hoy(monkeypatch, date(2026, 12, 19))
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=date(2026, 12, 19))
    assert resp.cobros == []
    assert [c.texto for c in resp.terminados] == ["El 5 de cada mes"]


def test_caso1_una_venta_no_le_gana_a_otra_fuente_aunque_caiga_justo(db, monkeypatch):  # noqa: F811
    """Changa fija el 7 y dos ventas grandes el 5: dice "el 5" y espera la changa."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 7, D("500000"), desde_mes=10, sub="Freelance y changas")
    _cargar_mensual(p, 5, D("8000000"), desde_mes=10, sub="Ventas")
    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")]),
        hoy=hoy,
    )
    dicho = next(c for c in resp.cobros if c.origen == "persona")
    assert dicho.nombre == "Freelance y changas"
    assert dicho.monto_texto == "Suele ser unos $500.000."


def test_casoB_un_mes_con_las_fechas_dadas_vuelta():
    """A $300.000 el 5 y B $900.000 el 8; en octubre B entró el 6 y A el 7: manda el monto."""
    par = ("trabajo", "sueldo")
    cobros = []
    for mes, dia_a, dia_b in ((8, 5, 8), (9, 5, 8), (10, 7, 6), (11, 5, 8)):
        cobros.append((date(2026, mes, dia_a), D("300000"), None))
        cobros.append((date(2026, mes, dia_b), D("900000"), None))
    reparto = resolver_reparto(
        [
            CobroDicho(id="A", forma="mes", regla="5"),
            CobroDicho(id="B", forma="mes", regla="8"),
        ],
        {par: cobros},
        {par: 0},
        "ARS",
        HOY_DEFECTO,
        date(2026, 12, 31),
    )
    assert {m for _, m, _ in reparto.propios_por_id["A"]} == {D("300000")}
    assert {m for _, m, _ in reparto.propios_por_id["B"]} == {D("900000")}
    assert len(reparto.propios_por_id["A"]) == len(reparto.propios_por_id["B"]) == 4


# ------------------------------------------------------------------------------
# Segunda revisión: trabajo nuevo sin cargar y ventas de todos los meses
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dia", "texto"), [(20, "El 20 de cada mes"), (5, "El 5 de cada mes")]
)
def test_trabajo_nuevo_sin_cargar_se_espera_y_se_ve(db, monkeypatch, dia, texto):  # noqa: F811
    """Terminó el del 5 ($1.000.000); cobra $1.600.000 en otro que no cargó: se cuenta y se ve."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, r0.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra(*[(f, D("1600000")) for f in (date(2026, 12, dia), date(2027, 1, dia), date(2027, 2, dia))])
    hoy_mar = date(2027, 3, 2)
    fijar_hoy(monkeypatch, hoy_mar)
    assert p.fin_de_mes(hoy_mar).ingreso_esperado == D("1600000")
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_mar)
    assert [(c.texto, c.monto_texto, c.origen) for c in resp.cobros] == [
        (texto, "Suele ser unos $1.600.000.", "app")
    ]
    assert [c.texto for c in resp.terminados] == ["El 5 de cada mes"]

    # Se puede tocar como cualquier otro: queda uno solo y se sigue esperando.
    resp = cobros_persona_service.editar_cobro(
        db, p.u, resp.cobros[0].id, CobroPatchRequest(nombre="Nuevo", arranca_mes=True), hoy=hoy_mar
    )
    assert [(c.nombre, c.texto, c.arranca_mes) for c in resp.cobros] == [("Nuevo", texto, True)]
    assert len(resp.terminados) == 1
    p.u.ciclo_valor = "1"  # el día de siempre no coincide con el cobro
    db.commit()
    assert p.fin_de_mes(hoy_mar).ingreso_esperado == D("1600000")


def test_trabajo_nuevo_sin_cargar_por_semana_se_ve(db, monkeypatch):  # noqa: F811
    """Terminó el sueldo y pasa a cobrar $200.000 todos los viernes sin cargarlo: aparece."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, MILLON)
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cobros_persona_service.editar_cobro(
        db, p.u, r0.cobros[0].id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra(*[(date(2026, 12, 4) + timedelta(days=7 * i), D("200000")) for i in range(13)])
    hoy_mar = date(2027, 3, 1)
    fijar_hoy(monkeypatch, hoy_mar)
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_mar)
    assert [(c.texto, c.monto_texto) for c in resp.cobros] == [
        ("Todos los viernes", "Suele ser unos $200.000.")
    ]
    assert len(resp.terminados) == 1


def test_termina_uno_de_dos_y_el_que_sigue_se_corre_solo(db, monkeypatch):  # noqa: F811
    """Cobraba el 5 y el 12, terminó el del 12 y el del 5 pasa al 20 sin avisar: se espera."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(_cargar_mensual(Persona(db), 5, D("300000")), 12, D("900000"))
    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    doce = next(c for c in r0.cobros if c.regla == "12")
    cobros_persona_service.editar_cobro(
        db, p.u, doce.id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    p.cobra(
        (date(2026, 12, 20), D("330000")),
        *[(date(2027, m, 20), D("330000")) for m in (1, 2, 3, 4)],
    )
    hoy_may = date(2027, 5, 2)
    fijar_hoy(monkeypatch, hoy_may)
    assert p.fin_de_mes(hoy_may).ingreso_esperado == D("330000")
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_may)
    assert ("El 20 de cada mes", "Suele ser unos $330.000.") in [
        (c.texto, c.monto_texto) for c in resp.cobros
    ]
    assert len(resp.terminados) == 1


@pytest.mark.parametrize("con_otro", [False, True])
def test_vive_de_ventas_y_una_changa_grande_suelta_no_gana(db, monkeypatch, con_otro):  # noqa: F811
    """Vende $500.000 todos los 5 y una sola changa de $2.000.000 el 6/11: espera $500.000."""
    hoy = HOY_DEFECTO
    fijar_hoy(monkeypatch, hoy)
    p = _cargar_mensual(Persona(db), 5, D("500000"), sub="Ventas")
    p.cobra((date(2026, 11, 6), D("2000000")), sub="Freelance y changas")
    cobros = [CobroDichoIn(nombre="Ventas mías", forma="mes", regla="5")]
    if con_otro:
        cobros.append(CobroDichoIn(nombre="Alquiler", forma="mes", regla="25"))
    resp = cobros_persona_service.guardar_forma(
        db, p.u, CobrosFormaRequest(cobros=cobros), hoy=hoy
    )
    assert p.fin_de_mes(hoy).ingreso_esperado == D("500000")
    ventas = next(c for c in resp.cobros if c.nombre == "Ventas mías")
    assert ventas.monto_texto == "Suele ser unos $500.000."
