# -*- coding: utf-8 -*-
"""Pruebas del paso S2 de sueldos y ciclos: servicio, aprendizaje, textos y motor."""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D
import uuid

import pytest
from sqlalchemy import select, text

from app.core.reglas_texto_web import problemas_texto_web
from app.models.categoria import Categoria
from app.models.cobro_persona import CobroPersona
from app.models.patron_persona import PatronPersona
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
from app.schemas.transaccion import TransaccionCreate, TransaccionUpdate
from app.services import (
    cobros_persona_service,
    dias_habiles_service,
    transaccion_service,
)
from app.services.cobros_aprender_service import (
    CobroAprendido,
    aprendido_a_datos,
    datos_a_aprendido,
)
from app.services.cobros_dichos_service import estimados_sin_decir
from app.services.cobros_textos_service import texto_de_cobro
from app.services.cobros_esperados_service import cobros_pendientes, techo_de_cobros
from app.services.dashboard_service import get_date_by_rule
from app.services.fin_de_mes_textos import textos_tarjeta
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from tests.personas_cobro import FERIADOS, P
from tests.personas_cobro3 import P3
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, _cuenta, db  # noqa: F401

MILLON = D("1000000")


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


def _cat_y_sub(db, sub_nombre: str, cat_nombre: str = "Trabajo"):  # noqa: F811
    sub = (
        db.query(Subcategoria)
        .join(Categoria, Categoria.id == Subcategoria.categoria_id)
        .filter(Categoria.nombre == cat_nombre, Subcategoria.nombre == sub_nombre)
        .one()
    )
    return sub.categoria_id, sub.id


# ------------------------------------------------------------------------------
# B. Textos exactos de cobros y serialización ida y vuelta
# ------------------------------------------------------------------------------


def test_textos_exactos_de_cobro():
    """Cada forma y regla arma su texto exacto según la sección B."""
    assert texto_de_cobro("mes", regla="5") == "El 5 de cada mes"
    assert texto_de_cobro("mes", regla="5", ajuste="anterior") == "El 5 o el día hábil anterior"
    assert texto_de_cobro("mes", regla="5", ajuste="posterior") == "El 5 o el día hábil siguiente"
    assert texto_de_cobro("mes", regla="ultimo_dia_habil") == "Último día hábil"
    assert texto_de_cobro("mes", regla="primer_dia_habil") == "Primer día hábil"
    for n in range(2, 11):
        assert texto_de_cobro("mes", regla=f"dia_habil_{n}") == f"{n}.º día hábil"
    assert texto_de_cobro("mes", regla="ultimo_viernes") == "Último viernes"
    assert texto_de_cobro("mes", desde_dia=1, hasta_dia=10) == "Entre el 1 y el 10"
    assert texto_de_cobro("mes") == "Una vez por mes"
    assert texto_de_cobro("quincena", desde_dia=5, hasta_dia=20) == "El 5 y el 20"
    assert texto_de_cobro("quincena") == "Por quincena"
    assert texto_de_cobro("semana", dia_semana=0) == "Todos los lunes"
    assert texto_de_cobro("semana", dia_semana=4) == "Todos los viernes"
    assert texto_de_cobro("semana", dia_semana=5) == "Todos los sábados"
    assert texto_de_cobro("semana", dia_semana=6) == "Todos los domingos"
    assert texto_de_cobro("semana") == "Por semana"
    assert texto_de_cobro("cada_14", dia_semana=4) == "Cada 14 días, los viernes"
    assert texto_de_cobro("cada_14", dia_semana=5) == "Cada 14 días, los sábados"
    assert texto_de_cobro("cada_14") == "Cada 14 días"
    assert texto_de_cobro("dia_o_trabajo") == "Por día o por trabajo"
    assert texto_de_cobro("sin_fecha") == "Sin fecha fija"


def test_ida_y_vuelta_cobro_aprendido():
    """Serializar a JSON de patrones_persona y leer de vuelta da el mismo CobroAprendido."""
    original = CobroAprendido(
        clave="ARS|cat1|sub1|mes1",
        moneda="ARS",
        par=("cat1", "sub1"),
        forma="mes",
        regla="5",
        ajuste="anterior",
        antes=-2,
        despues=1,
        dia_semana=None,
        primer_dia=3,
        ultimo_dia=6,
        piso=D("900000.00"),
        tipico=D("1000000.00"),
        techo=D("1100000.00"),
        casos=6,
        ultima=date(2026, 11, 5),
    )
    datos = aprendido_a_datos(original, huella="abc123", dia=date(2026, 12, 2))
    assert datos["piso"] == "900000.00"
    assert datos["ultima"] == "2026-11-05"
    reconstruido = datos_a_aprendido(original.clave, datos, original.casos, original.ultima)
    assert reconstruido == original


# ------------------------------------------------------------------------------
# Un cobro dicho vs sin decir nada, nota y supuesto estimado
# ------------------------------------------------------------------------------


def test_un_cobro_con_fecha_dicha_espera_estimado_y_sin_decir_nada_cero(db, monkeypatch):  # noqa: F811
    """5/11 de $1M y 'una vez por mes, el 5': el 2/12 espera $1M estimado; sin decir nada, 0."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)

    p_sin = Persona(db).cobra((date(2026, 11, 5), MILLON))
    res_sin = p_sin.fin_de_mes(hoy)
    assert res_sin.ingreso_esperado == D("0")
    assert res_sin.cobro_estimado is False

    p_con = Persona(db).cobra((date(2026, 11, 5), MILLON))
    # Ciclos cerrados con gastos y uno reciente, para poder ver la tarjeta y las notas
    cat_eg = db.query(Categoria).filter(Categoria.nombre == "Alimentación").one()
    sub_eg = db.query(Subcategoria).filter(Subcategoria.nombre == "Supermercado").one()
    for f_gasto in (*(date(2026, m, 15) for m in (7, 8, 9, 10, 11)), date(2026, 12, 1)):
        db.add(
            Transaccion(
                id=uuid.uuid4(),
                usuario_id=p_con.u.id,
                billetera_id=p_con.cuenta.id,
                tipo=TipoTransaccion.EGRESO,
                monto=D("200000"),
                moneda=Moneda.ARS,
                fecha=f_gasto,
                descripcion="Super",
                categoria_id=cat_eg.id,
                subcategoria_id=sub_eg.id,
                metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            )
        )
    db.commit()

    cobros_persona_service.guardar_forma(
        db,
        p_con.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5")],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    res_con = p_con.fin_de_mes(hoy)
    assert res_con.ingreso_esperado == MILLON
    assert res_con.proximo_ingreso == date(2026, 12, 5)
    assert res_con.cobro_estimado is True
    assert "Tu próximo cobro es estimado: hay pocos anotados." in res_con.contrato.supuestos

    tarjeta = textos_tarjeta(res_con)
    assert tarjeta is not None
    notas = tarjeta["filas"][0]["notas"]
    assert "Suma tu cobro habitual del 05/12: +$1.000.000 (estimado)." in notas


def test_dos_cobros_parecidos_sin_decir_nada_espera_y_dispares_no(db, monkeypatch):  # noqa: F811
    """Dos cobros parecidos a 30 días sin decir nada esperan estimado; 600k y 1M no."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)

    p_ok = Persona(db).cobra((date(2026, 10, 5), D("900000")), (date(2026, 11, 5), MILLON))
    res_ok = p_ok.fin_de_mes(hoy)
    assert res_ok.ingreso_esperado == D("900000")
    assert res_ok.proximo_ingreso == date(2026, 12, 5)
    assert res_ok.cobro_estimado is True

    p_no = Persona(db).cobra((date(2026, 10, 5), D("600000")), (date(2026, 11, 5), MILLON))
    res_no = p_no.fin_de_mes(hoy)
    assert res_no.ingreso_esperado == D("0")


# ------------------------------------------------------------------------------
# Rango 1 a 10, quincena, semana, dólares por separado
# ------------------------------------------------------------------------------


def test_rango_uno_a_diez_pendiente_tolerancia_y_cobros_ars(db, monkeypatch):  # noqa: F811
    """Rango 1 a 10 espera el 5, sigue pendiente el 15, ya no el 18, y en cobros_ars cuenta el 10."""
    p = Persona(db).cobra((date(2026, 11, 5), MILLON))
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", desde_dia=1, hasta_dia=10)],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 12, 2),
    )

    fijar_hoy(monkeypatch, date(2026, 12, 2))
    r2 = p.fin_de_mes(date(2026, 12, 2))
    assert r2.ingreso_esperado == MILLON
    assert r2.proximo_ingreso == date(2026, 12, 5)
    assert r2.cobros_ars == ((date(2026, 12, 10), MILLON),)

    fijar_hoy(monkeypatch, date(2026, 12, 15))
    r15 = p.fin_de_mes(date(2026, 12, 15))
    assert r15.ingreso_esperado == MILLON

    fijar_hoy(monkeypatch, date(2026, 12, 18))
    r18 = p.fin_de_mes(date(2026, 12, 18))
    assert r18.ingreso_esperado == D("0")


def test_quincena_con_un_cobro_de_cada_una_espera_las_dos(db, monkeypatch):  # noqa: F811
    """Quincena 5 y 20 con un cobro de cada una espera el 5 y el 20."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(
        (date(2026, 11, 5), D("500000")),
        (date(2026, 11, 20), D("500000")),
    )
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="quincena", desde_dia=5, hasta_dia=20)],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    res_ing = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS")
    pends = cobros_pendientes(
        db, p.u, res_ing, hoy, date(2026, 12, 31), moneda="ARS", con_estimados=True
    )
    assert [(c.fecha, c.monto, c.estimado) for c in pends] == [
        (date(2026, 12, 5), D("500000"), True),
        (date(2026, 12, 20), D("500000"), True),
    ]


def test_semana_los_viernes_con_un_cobro(db, monkeypatch):  # noqa: F811
    """Semana los viernes con un cobro el viernes 27/11 espera los viernes de diciembre."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra((date(2026, 11, 27), D("200000")))
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="semana", dia_semana=4)],
            mes="siempre",
        ),
        hoy=hoy,
    )
    res_ing = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS")
    pends = cobros_pendientes(
        db, p.u, res_ing, hoy, date(2026, 12, 31), moneda="ARS", con_estimados=True
    )
    assert [c.fecha for c in pends] == [
        date(2026, 12, 4),
        date(2026, 12, 11),
        date(2026, 12, 18),
        date(2026, 12, 25),
    ]
    assert all(c.monto == D("200000") and c.estimado for c in pends)


def test_dolares_dichos_por_separado(db, monkeypatch):  # noqa: F811
    """Un cobro en USD dicho con 1 cobro se espera solo en USD y no altera ARS."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db)
    cta_usd = _cuenta(db, p.u, "Galicia USD", Moneda.USD, D("0"))
    cat_id, sub_id = _cat_y_sub(db, "Sueldo")
    db.add(
        Transaccion(
            id=uuid.uuid4(),
            usuario_id=p.u.id,
            billetera_id=cta_usd.id,
            tipo=TipoTransaccion.INGRESO,
            monto=D("1200"),
            moneda=Moneda.USD,
            fecha=date(2026, 11, 5),
            descripcion="Sueldo USD",
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        )
    )
    db.commit()

    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5", moneda="USD")],
            mes="siempre",
        ),
        hoy=hoy,
    )
    res_usd = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="USD")
    res_ars = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS")
    pends_usd = cobros_pendientes(
        db, p.u, res_usd, hoy, date(2026, 12, 31), moneda="USD", con_estimados=True
    )
    pends_ars = cobros_pendientes(
        db, p.u, res_ars, hoy, date(2026, 12, 31), moneda="ARS", con_estimados=True
    )
    assert [(c.fecha, c.monto, c.estimado) for c in pends_usd] == [
        (date(2026, 12, 5), D("1200"), True)
    ]
    assert pends_ars == []


# ------------------------------------------------------------------------------
# Mutaciones críticas: lo dicho manda sobre lo aprendido; principal no cambia solo
# ------------------------------------------------------------------------------


def test_corregir_ultimo_habil_a_el_5_manda_lo_dicho(db, monkeypatch):  # noqa: F811
    """Corregir 'último hábil' a 'el 5' y seguir cobrando último hábil: manda 'el 5'."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    cobros_uh = [(get_date_by_rule("ultimo_dia_habil", m, 2026), MILLON) for m in range(5, 12)]
    p = Persona(db).cobra(*cobros_uh)

    resp_ini = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert len(resp_ini.cobros) == 1
    assert resp_ini.cobros[0].origen == "app"
    assert resp_ini.cobros[0].texto == "Último día hábil"

    cobro_id = resp_ini.cobros[0].id
    resp_edit = cobros_persona_service.editar_cobro(
        db, p.u, cobro_id, CobroPatchRequest(forma="mes", regla="5"), hoy=hoy
    )
    assert resp_edit.cobros[0].origen == "persona"
    assert resp_edit.cobros[0].texto == "El 5 de cada mes"
    assert resp_edit.cobros[0].regla == "5"

    # Sigue cobrando el último día hábil en diciembre: lo dicho sigue mandando
    p.cobra((get_date_by_rule("ultimo_dia_habil", 12, 2026), MILLON))
    hoy2 = date(2027, 1, 20)
    fijar_hoy(monkeypatch, hoy2)
    resp_despues = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy2)
    assert resp_despues.cobros[0].origen == "persona"
    assert resp_despues.cobros[0].texto == "El 5 de cada mes"
    assert resp_despues.cobros[0].regla == "5"
    # El 20/1 el próximo turno esperado es el 5/2 (no el 29/1 último hábil)
    assert p.fin_de_mes(hoy2).proximo_ingreso == date(2027, 2, 5)


def test_el_que_mas_paga_elige_el_del_12_y_no_recalcula_solo(db, monkeypatch):  # noqa: F811
    """300 el 5 y 400 el 12, 'el que más me paga': arranca el 12; luego 500 el 5 y sigue el 12."""
    hoy1 = date(2026, 11, 15)
    fijar_hoy(monkeypatch, hoy1)
    p = Persona(db).cobra(
        (date(2026, 9, 5), D("300000")),
        (date(2026, 9, 12), D("400000")),
        (date(2026, 10, 5), D("300000")),
        (date(2026, 10, 12), D("400000")),
        (date(2026, 11, 5), D("300000")),
        (date(2026, 11, 12), D("400000")),
    )
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Trabajo A", forma="mes", regla="5"),
                CobroDichoIn(nombre="Trabajo B", forma="mes", regla="12"),
            ],
            mes="el_que_mas_paga",
        ),
        hoy=hoy1,
    )
    r1 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy1)
    assert r1.mes_modo == "cobro"
    assert r1.mes_texto == "Tu mes arranca cuando cobrás."
    arrancan_1 = [c for c in r1.cobros if c.arranca_mes]
    assert len(arrancan_1) == 1
    assert arrancan_1[0].regla == "12"

    # Al mes siguiente el del 5 paga 500 (más que el del 12) y el del 12 sigue en 400
    p.cobra((date(2026, 12, 5), D("500000")), (date(2026, 12, 12), D("400000")))
    p.cobra((date(2027, 1, 5), D("500000")), (date(2027, 1, 12), D("400000")))
    hoy2 = date(2027, 1, 15)
    fijar_hoy(monkeypatch, hoy2)
    r2 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy2)
    arrancan_2 = [c for c in r2.cobros if c.arranca_mes]
    assert len(arrancan_2) == 1
    assert arrancan_2[0].regla == "12"


# ------------------------------------------------------------------------------
# Terminado, dos trabajos misma subcategoría, no_es_fijo, juntar y separar
# ------------------------------------------------------------------------------


def test_terminado_no_se_espera_y_vuelve_al_entrar_nuevo_cobro(db, monkeypatch):  # noqa: F811
    """Terminado no se espera ni suma en el techo; al entrar otro cobro vuelve a activo."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(6, 12)])
    r_ini = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cid = r_ini.cobros[0].id

    # Marcar terminado el 2/12
    r_term = cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    assert r_term.cobros == []
    assert len(r_term.terminados) == 1
    assert p.esperado(hoy) == D("0")
    assert techo_de_cobros(db, p.u, hoy, date(2026, 12, 31)) == D("0")

    # Entra otro cobro el 5/12 -> vuelve a activo automáticamente
    p.cobra((date(2026, 12, 5), MILLON))
    hoy_desp = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy_desp)
    r_vuelve = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy_desp)
    assert len(r_vuelve.cobros) == 1
    assert r_vuelve.cobros[0].estado == "activo"
    assert r_vuelve.terminados == []


def test_dos_trabajos_misma_subcategoria_terminado_el_del_12(db, monkeypatch):  # noqa: F811
    """Dos trabajos en Sueldo (5 y 12): terminado el del 12, se sigue esperando el del 5."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(
        *[(date(2026, m, 5), D("300000")) for m in range(6, 12)],
        *[(date(2026, m, 12), D("400000")) for m in range(6, 12)],
    )
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    c12 = next(c for c in resp.cobros if c.regla == "12")
    cobros_persona_service.editar_cobro(
        db, p.u, c12.id, CobroPatchRequest(estado="terminado"), hoy=hoy
    )
    r_fdm = p.fin_de_mes(hoy)
    assert r_fdm.ingreso_esperado == D("300000")
    assert r_fdm.proximo_ingreso == date(2026, 12, 5)


def test_no_es_fijo_no_vuelve_y_sigue_en_el_numero_alto(db, monkeypatch):  # noqa: F811
    """no_es_fijo no se espera, no vuelve al entrar otro cobro y sigue contando en el techo."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(*[(date(2026, m, 5), D("400000")) for m in range(6, 12)])
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    cid = resp.cobros[0].id

    cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(estado="no_es_fijo"), hoy=hoy
    )
    assert p.esperado(hoy) == D("0")
    assert techo_de_cobros(db, p.u, hoy, date(2026, 12, 31)) == D("400000.00")

    # Entra un nuevo cobro después: no_es_fijo NO vuelve a activo
    p.cobra((date(2026, 12, 5), D("400000")))
    hoy2 = date(2026, 12, 6)
    fijar_hoy(monkeypatch, hoy2)
    r2 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy2)
    assert r2.cobros == []
    assert len(r2.terminados) == 1
    assert r2.terminados[0].estado == "no_es_fijo"
    # Y al mes siguiente tampoco lo espera el cálculo
    hoy3 = date(2027, 1, 2)
    fijar_hoy(monkeypatch, hoy3)
    assert p.esperado(hoy3) == D("0")


def test_juntar_y_separar_deja_todo_como_estaba(db, monkeypatch):  # noqa: F811
    """Juntar dos cobros suma su monto_texto y los agrupa; separar vuelve todo atrás."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(
        *[(date(2026, m, 5), D("600000")) for m in range(6, 12)],
    )
    p.cobra(
        *[(date(2026, m, 10), D("400000")) for m in range(6, 12)],
        sub="Bonos y extras",
    )

    r0 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert len(r0.cobros) == 2
    ids = [c.id for c in r0.cobros]

    r_junto = cobros_persona_service.juntar_cobros(db, p.u, ids, hoy=hoy)
    assert len(r_junto.cobros) == 1
    principal = r_junto.cobros[0]
    assert len(principal.partes) == 1
    assert principal.monto_texto == "Suele ser unos $1.000.000."

    r_sep = cobros_persona_service.separar_cobro(db, p.u, principal.id, hoy=hoy)
    assert len(r_sep.cobros) == 2
    assert all(c.partes == [] for c in r_sep.cobros)
    assert sorted(c.monto_texto for c in r_sep.cobros) == [
        "Suele ser unos $400.000.",
        "Suele ser unos $600.000.",
    ]


# ------------------------------------------------------------------------------
# patrones_persona: borrar, DROP TABLE, editar y borrar ingreso
# ------------------------------------------------------------------------------


def test_patrones_borrados_y_drop_table_no_rompen_get_ni_alta_ingreso(db, monkeypatch):  # noqa: F811
    """DELETE y DROP TABLE de patrones_persona: GET da lo mismo y crear_transaccion anda igual."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(6, 12)])

    r1 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert db.execute(select(PatronPersona)).scalars().all()

    # 1. DELETE de toda la tabla patrones_persona
    db.execute(text("DELETE FROM patrones_persona"))
    db.commit()
    r2 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert r2.model_dump() == r1.model_dump()

    # 2. DROP TABLE patrones_persona
    db.execute(text("DROP TABLE patrones_persona"))
    db.commit()
    r3 = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy)
    assert r3.model_dump() == r1.model_dump()

    # Alta de un ingreso con patrones_persona rota se guarda igual
    cat_id, sub_id = _cat_y_sub(db, "Sueldo")
    tx = transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=MILLON,
            moneda=Moneda.ARS,
            fecha=hoy,
            descripcion="Sueldo diciembre",
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            billetera_id=p.cuenta.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )
    assert tx.id is not None
    assert db.get(Transaccion, tx.id) is not None


def test_editar_y_borrar_ingreso_cambian_lo_aprendido(db, monkeypatch):  # noqa: F811
    """Editar o borrar un ingreso cambia la huella y rehace lo aprendido al pedirlo."""
    hoy = date(2026, 12, 10)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db).cobra(*[(date(2026, m, 5), MILLON) for m in range(8, 12)])
    cat_id, sub_id = _cat_y_sub(db, "Sueldo")
    tx_dic = transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=MILLON,
            moneda=Moneda.ARS,
            fecha=date(2026, 12, 5),
            descripcion="Sueldo",
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            billetera_id=p.cuenta.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )
    ap1 = cobros_persona_service.aprendidos(db, p.u, hoy=hoy)
    assert len(ap1) == 1 and ap1[0].tipico == D("1000000.00")

    # Editar el monto de los últimos dos cobros a $1.300.000 cambia lo aprendido
    txs_recientes = (
        db.query(Transaccion)
        .filter(Transaccion.usuario_id == p.u.id)
        .order_by(Transaccion.fecha.desc())
        .limit(2)
        .all()
    )
    for tx in txs_recientes:
        transaccion_service.actualizar_transaccion(
            db, p.u.id, tx.id, TransaccionUpdate(monto=D("1300000"))
        )
    ap2 = cobros_persona_service.aprendidos(db, p.u, hoy=hoy)
    assert ap2[0].tipico == D("1300000.00")

    # Borrar el ingreso de diciembre cambia casos y ultima
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_dic.id)
    ap3 = cobros_persona_service.aprendidos(db, p.u, hoy=hoy)
    assert ap3[0].ultima == date(2026, 11, 5)
    assert ap3[0].casos == ap2[0].casos - 1


# ------------------------------------------------------------------------------
# Regresión sin dichos: P05, P17 y P50 sin con_estimados dan lo mismo que antes
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("codigo", "hoy", "esperados"),
    [
        ("05", date(2026, 10, 1), [(date(2026, m, 7), D("700000")) for m in (10, 11, 12)]),
        ("17", date(2026, 12, 1), [(date(2026, 12, 1), D("1350000"))]),
        (
            "50",
            date(2026, 12, 2),
            [(date(2026, 12, 5), D("300000")), (date(2026, 12, 12), D("400000"))],
        ),
    ],
)
def test_sin_dichos_personas_cobro_sin_cambios(db, monkeypatch, codigo, hoy, esperados):  # noqa: F811
    """Sin dichos, cobros_pendientes sin con_estimados mantiene los resultados de P05, P17 y P50."""
    fijar_hoy(monkeypatch, hoy)
    todas = {**P(), **P3()[0]}
    clave = next(k for k in todas if k.startswith(codigo))
    tipo_c, valor_c, lista = todas[clave]
    p = Persona(db, ciclo=(tipo_c, valor_c))
    for item in lista:
        if item[0] < hoy:
            p.cobra((item[0], item[1]), sub=item[2])
    assert db.execute(select(CobroPersona)).scalars().all() == []

    res_ing = obtener_ingreso_habitual(db, p.u, hoy=hoy, moneda="ARS")
    pends = cobros_pendientes(
        db, p.u, res_ing, hoy, date(2026, 12, 31), moneda="ARS", con_estimados=False
    )
    assert [(c.fecha, c.monto) for c in pends] == esperados
    assert all(c.estimado is False for c in pends)


def test_textos_mes_cumplen_reglas_web():
    """Todos los textos de modo de mes cumplen REGLAS_TEXTOS_WEB."""
    textos = [
        "Tu mes arranca siempre el mismo día.",
        "Tu mes arranca cuando cobrás.",
        "Tu mes va a arrancar con el cobro que más te pague, cuando haya dos meses anotados.",
        "Elegí con qué cobro arranca tu mes.",
        "Según lo que anotaste.",
        "Suele ser unos $1.000.000.",
    ]
    for txt in textos:
        assert problemas_texto_web(txt) == [], txt


def test_sacar_arranca_mes_de_otro_no_cambia_el_modo(db, monkeypatch):  # noqa: F811
    """arranca_mes False en un cobro que no arranca el mes deja el modo y el elegido como estaban."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db)
    r = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Uno", forma="mes", regla="5", arranca_mes=True),
                CobroDichoIn(nombre="Dos", forma="mes", regla="12"),
            ],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    uno, dos = r.cobros
    r = cobros_persona_service.editar_cobro(
        db, p.u, dos.id, CobroPatchRequest(nombre="Dos bis", arranca_mes=False), hoy=hoy
    )
    assert r.mes_modo == "cobro"
    assert [(c.nombre, c.arranca_mes) for c in r.cobros] == [("Uno", True), ("Dos bis", False)]
    r = cobros_persona_service.editar_cobro(
        db, p.u, uno.id, CobroPatchRequest(arranca_mes=False), hoy=hoy
    )
    assert r.mes_modo == "fijo"
    assert not any(c.arranca_mes for c in r.cobros)


def test_juntar_con_una_parte_como_principal_no_pierde_cobros(db, monkeypatch):  # noqa: F811
    """Volver a juntar eligiendo como principal a quien era parte: siguen todos, sin apuntarse solo."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db)
    r = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(nombre=str(d), forma="mes", regla=str(d)) for d in (5, 12, 20)]
        ),
        hoy=hoy,
    )
    a, b, c = (x.id for x in r.cobros)
    cobros_persona_service.juntar_cobros(db, p.u, [a, b, c], hoy=hoy)
    r = cobros_persona_service.juntar_cobros(db, p.u, [b, a], hoy=hoy)
    assert [x.id for x in r.cobros] == [b]
    assert {x.id for x in r.cobros[0].partes} == {a, c}
    db.expire_all()
    assert db.get(CobroPersona, b).junto_con_id is None


def test_sin_decir_nada_se_estima_solo_con_dos_cobros(_compat):  # noqa: F811
    """Dos cobros parecidos se esperan; con tres o más decide el ingreso habitual."""
    hoy, hasta, par = date(2026, 12, 2), date(2026, 12, 31), ("cat", "sub")
    dos = [(date(2026, 10, 5), MILLON), (date(2026, 11, 5), MILLON)]
    [(par_dado, pendientes)] = estimados_sin_decir({par: dos}, set(), [], hoy, hasta)
    assert par_dado == par
    assert [(p.fecha, p.monto, p.estimado) for p in pendientes] == [(date(2026, 12, 5), MILLON, True)]
    tres = [(date(2026, 9, 5), MILLON), *dos]
    assert estimados_sin_decir({par: tres}, set(), [], hoy, hasta) == []
