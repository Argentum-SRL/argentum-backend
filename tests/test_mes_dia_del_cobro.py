# -*- coding: utf-8 -*-
"""Pruebas S6: elegir 'cuando cobro' guarda el día del cobro sin mover los meses anteriores."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
import uuid

from app.core.config import settings
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Sexo,
    Usuario,
)
from app.routers import onboarding as onboarding_router
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.schemas.onboarding import CicloFinancieroRequest
from app.services import cobros_persona_service, mes_persona_service
from app.services.dashboard_service import get_ciclo_fechas, get_date_by_rule
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import (  # noqa: F401
    MILLON,
    _crear_ingreso,
    _inicios,
    feriados_fijos,
)
from tests.test_mes_persona_plata import _crear_presupuesto, _periodos
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401


def _doce_meses_atras(usuario, hasta_anterior: date) -> list[tuple[date, date]]:
    """Recorre los 12 ciclos terminando en o antes de `hasta_anterior`, del más nuevo al más viejo."""
    resultado: list[tuple[date, date]] = []
    cursor = hasta_anterior
    for _ in range(12):
        ini, fin = get_ciclo_fechas(usuario, cursor)
        resultado.append((ini, fin))
        cursor = ini - timedelta(days=1)
    return resultado


def _assert_doce_meses_anteriores_quietos(
    usuario,
    primero_nuevo: date,
    antes: list[tuple[date, date]],
) -> None:
    """Verifica que los meses previos a `primero_nuevo` mantienen sus fechas (salvo el recorte en f0)."""
    despues = _doce_meses_atras(usuario, primero_nuevo - timedelta(days=1))
    ini_recortado, fin_recortado = despues[0]
    assert fin_recortado == primero_nuevo - timedelta(days=1)
    # El mes inmediatamente anterior a f0 puede ser el último o haberse unido al previo si < 16 días.
    idx_en_antes = next(
        i for i, (ini_a, _fin_a) in enumerate(antes) if ini_a == ini_recortado
    )
    assert idx_en_antes in (0, 1)
    restantes = len(antes) - (idx_en_antes + 1)
    assert despues[1 : 1 + restantes] == antes[idx_en_antes + 1 :]


# ------------------------------------------------------------------------------
# 1. Día 1, cobra el 20, elige 'cuando cobro' el 25/11 por editar_cobro
# ------------------------------------------------------------------------------


def test_dia_uno_cobra_el_20_editar_cobro_guarda_dia_y_fin_de_mes_no_suma_siguiente(
    db, monkeypatch  # noqa: F811
):
    """Día 1 -> cobra el 20 -> editar_cobro: ciclo dia_fijo 20, mes 20/11..19/12, fin de mes sin 20/12."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])

    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_ajuste_direccion is None
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert _inicios(db, p.u.id) == [(date(2026, 11, 20), "cobro")]
    assert get_ciclo_fechas(p.u, hoy) == (date(2026, 11, 20), date(2026, 12, 19))

    fdm = p.fin_de_mes(hoy)
    assert fdm.fin_ciclo == date(2026, 12, 19)
    assert fdm.ingreso_esperado == D("0")


# ------------------------------------------------------------------------------
# 2. (guarda) Los 12 meses anteriores no se mueven
# ------------------------------------------------------------------------------


def test_doce_meses_anteriores_identicos_antes_y_despues(db, monkeypatch):  # noqa: F811
    """Los 12 meses previos conservan las mismas fechas, salvo el que corta donde arranca el nuevo."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])

    antes = _doce_meses_atras(p.u, date(2026, 11, 19))

    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.expire(p.u, ["inicios_mes"])

    despues = _doce_meses_atras(p.u, date(2026, 11, 19))
    assert despues[0] == (date(2026, 11, 1), date(2026, 11, 19))
    assert despues[1:] == antes[1:]

    # También conserva ciclo_ajuste_direccion en ciclo_anterior (ej. día 10 hábil anterior).
    p_aj = Persona(db, ciclo=("dia_fijo", "10"), direccion="anterior")
    p_aj.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])
    antes_aj = _doce_meses_atras(p_aj.u, date(2026, 11, 19))
    cobro_aj = cobros_persona_service.obtener_cobros(db, p_aj.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p_aj.u, cobro_aj.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p_aj.u)
    assert p_aj.u.ciclo_anterior == "dia_fijo|10|anterior"
    _assert_doce_meses_anteriores_quietos(p_aj.u, date(2026, 11, 20), antes_aj)


# ------------------------------------------------------------------------------
# 3. Día hábil ('ultimo_dia_habil'), rango 28 al 3 (cruza de mes) y quincena 5 y 20
# ------------------------------------------------------------------------------


def test_ultimo_dia_habil_guarda_regla_y_conserva_meses_anteriores(
    db, monkeypatch  # noqa: F811
):
    """Día 1, cobra último día hábil: guarda regla ultimo_dia_habil y no suma el 31/12."""
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    cobros_uh = [(get_date_by_rule("ultimo_dia_habil", m, 2026), MILLON) for m in range(5, 12)]
    p.cobra(*cobros_uh)

    f0_esp = get_date_by_rule("ultimo_dia_habil", 11, 2026)  # 30/11/2026
    prox_uh = get_date_by_rule("ultimo_dia_habil", 12, 2026)  # 31/12/2026
    antes = _doce_meses_atras(p.u, f0_esp - timedelta(days=1))

    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.REGLA
    assert p.u.ciclo_valor == "ultimo_dia_habil"
    assert p.u.ciclo_ajuste_direccion is None
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert get_ciclo_fechas(p.u, hoy) == (f0_esp, prox_uh - timedelta(days=1))
    assert p.fin_de_mes(hoy).ingreso_esperado == D("0")
    _assert_doce_meses_anteriores_quietos(p.u, f0_esp, antes)


def test_rango_28_al_3_cruza_de_mes_guarda_dia_31_y_conserva_pasado(
    db, monkeypatch  # noqa: F811
):
    """Día 10, rango 28 al 3: guarda dia_fijo 31, mes 30/11..30/12, sin sumar 31/12."""
    hoy = date(2026, 12, 5)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "10"))
    p.cobra(
        (date(2026, 6, 29), MILLON),
        (date(2026, 8, 2), MILLON),
        (date(2026, 8, 30), MILLON),
        (date(2026, 10, 1), MILLON),
        (date(2026, 10, 29), MILLON),
        (date(2026, 11, 30), MILLON),
    )
    antes = _doce_meses_atras(p.u, date(2026, 11, 29))

    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", desde_dia=28, hasta_dia=3, arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "31"
    assert p.u.ciclo_ajuste_direccion is None
    assert p.u.ciclo_anterior == "dia_fijo|10|"
    assert _inicios(db, p.u.id) == [(date(2026, 11, 30), "cobro")]
    assert get_ciclo_fechas(p.u, hoy) == (date(2026, 11, 30), date(2026, 12, 30))
    assert p.fin_de_mes(hoy).ingreso_esperado == D("0")
    _assert_doce_meses_anteriores_quietos(p.u, date(2026, 11, 30), antes)


def test_quincena_5_y_20_guarda_dia_5_y_conserva_meses_anteriores(
    db, monkeypatch  # noqa: F811
):
    """Día 1, quincena 5 y 20: guarda dia_fijo 5, mes 5/11..4/12, sin sumar el 5/12."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(
        *[(date(2026, m, 5), D("500000")) for m in range(7, 12)],
        *[(date(2026, m, 20), D("500000")) for m in range(7, 12)],
    )
    antes = _doce_meses_atras(p.u, date(2026, 11, 4))

    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="quincena", desde_dia=5, hasta_dia=20, arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=hoy,
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "5"
    assert p.u.ciclo_ajuste_direccion is None
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert _inicios(db, p.u.id) == [(date(2026, 11, 5), "cobro")]
    assert get_ciclo_fechas(p.u, hoy) == (date(2026, 11, 5), date(2026, 12, 4))
    assert p.fin_de_mes(hoy).ingreso_esperado == D("0")
    _assert_doce_meses_anteriores_quietos(p.u, date(2026, 11, 5), antes)


# ------------------------------------------------------------------------------
# 4. Reactivar con otro día: intermedios con día viejo y 'persona', quietos siempre
# ------------------------------------------------------------------------------


def test_reactivar_con_otro_dia_conserva_meses_intermedios_tras_revision_e_ingreso(
    db, monkeypatch  # noqa: F811
):
    """Vuelve de 'fijo' a 'cobro' con otro día: intermedios quedan iguales y no los mueve revisar ni un ingreso."""
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    p.cobra(*[(date(2026, m, 5), MILLON) for m in range(7, 12)])
    r_ini = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5", arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 11, 10),
    )
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    _crear_ingreso(db, p, date(2026, 12, 5), MILLON)
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 5), "cobro"),
        (date(2026, 12, 5), "cobro"),
    ]

    # Pasa a 'fijo' el 10/12 y ve diciembre, enero y febrero con día 5.
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    cobros_persona_service.editar_cobro(
        db, p.u, r_ini.cobros[0].id, CobroPatchRequest(arranca_mes=False), hoy=date(2026, 12, 10)
    )
    dic_visto = get_ciclo_fechas(p.u, date(2026, 12, 15))
    ene_visto = get_ciclo_fechas(p.u, date(2027, 1, 15))
    feb_visto = get_ciclo_fechas(p.u, date(2027, 2, 15))
    assert dic_visto == (date(2026, 12, 5), date(2027, 1, 4))
    assert ene_visto == (date(2027, 1, 5), date(2027, 2, 4))
    assert feb_visto == (date(2027, 2, 5), date(2027, 3, 4))

    # Cambia a un trabajo que cobra el 21 y reactiva 'cobro' el 25/3.
    hoy_react = date(2027, 3, 25)
    fijar_hoy(monkeypatch, hoy_react)
    p.cobra(
        (date(2027, 1, 21), MILLON),
        (date(2027, 2, 21), MILLON),
        (date(2027, 3, 21), MILLON),
        sub="Bonos y extras",
    )
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="21", arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=hoy_react,
    )
    db.refresh(p.u)
    assert p.u.ciclo_valor == "21"
    assert p.u.ciclo_anterior == "dia_fijo|5|"

    filas_esperadas = [
        (date(2026, 11, 5), "cobro"),
        (date(2026, 12, 5), "cobro"),
        (date(2027, 1, 5), "persona"),
        (date(2027, 2, 5), "persona"),
        (date(2027, 3, 5), "persona"),
        (date(2027, 3, 21), "cobro"),
    ]
    assert _inicios(db, p.u.id) == filas_esperadas
    assert get_ciclo_fechas(p.u, date(2026, 12, 15)) == dic_visto
    assert get_ciclo_fechas(p.u, date(2027, 1, 15)) == ene_visto
    assert get_ciclo_fechas(p.u, date(2027, 2, 15)) == feb_visto
    assert get_ciclo_fechas(p.u, date(2027, 3, 10)) == (date(2027, 3, 5), date(2027, 3, 20))
    assert get_ciclo_fechas(p.u, hoy_react) == (date(2027, 3, 21), date(2027, 4, 20))

    # Otra revisión no mueve los meses intermedios.
    fijar_hoy(monkeypatch, date(2027, 3, 26))
    mes_persona_service.revisar(db, p.u, hoy=date(2027, 3, 26))
    assert _inicios(db, p.u.id) == filas_esperadas

    # Un ingreso nuevo en abril tampoco mueve los intermedios.
    fijar_hoy(monkeypatch, date(2027, 4, 21))
    _crear_ingreso(db, p, date(2027, 4, 21), MILLON, sub="Bonos y extras")
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == filas_esperadas + [(date(2027, 4, 21), "cobro")]
    assert get_ciclo_fechas(p.u, date(2026, 12, 15)) == dic_visto
    assert get_ciclo_fechas(p.u, date(2027, 1, 15)) == ene_visto
    assert get_ciclo_fechas(p.u, date(2027, 2, 15)) == feb_visto


# ------------------------------------------------------------------------------
# 5. Cambia el cobro que arranca estando en 'cobro' (del 5 al 20)
# ------------------------------------------------------------------------------


def test_cambiar_cobro_que_arranca_en_modo_cobro_guarda_dia_y_deja_cerrados_quietos(
    db, monkeypatch  # noqa: F811
):
    """Pasa de arrancar con el del 5 al del 20: día nuevo guardado y cerrados (incluso 'siempre') quietos."""
    fijar_hoy(monkeypatch, date(2026, 10, 10))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    p.cobra(*[(date(2026, m, 5), D("400000")) for m in (7, 8, 9, 10)])
    p.cobra(
        *[(date(2026, m, 20), D("700000")) for m in (7, 8, 9)],
        sub="Bonos y extras",
    )
    resp = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="A", forma="mes", regla="5", arranca_mes=True),
                CobroDichoIn(nombre="B", forma="mes", regla="20"),
            ],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 10, 10),
    )
    # Noviembre no entra el 5 -> el 18/11 queda 'siempre' el 5/11. Diciembre entra el 5 y el 20.
    fijar_hoy(monkeypatch, date(2026, 10, 20))
    _crear_ingreso(db, p, date(2026, 10, 20), D("700000"), sub="Bonos y extras")
    fijar_hoy(monkeypatch, date(2026, 11, 18))
    mes_persona_service.revisar(db, p.u, hoy=date(2026, 11, 18))
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    _crear_ingreso(db, p, date(2026, 11, 20), D("700000"), sub="Bonos y extras")
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    _crear_ingreso(db, p, date(2026, 12, 5), D("400000"))
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    _crear_ingreso(db, p, date(2026, 12, 20), D("700000"), sub="Bonos y extras")

    assert _inicios(db, p.u.id) == [
        (date(2026, 10, 5), "cobro"),
        (date(2026, 11, 5), "siempre"),
        (date(2026, 12, 5), "cobro"),
    ]
    sep_antes = get_ciclo_fechas(p.u, date(2026, 9, 15))
    oct_antes = get_ciclo_fechas(p.u, date(2026, 10, 15))

    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    cobro_b = next(c for c in resp.cobros if c.nombre == "B")
    cobros_persona_service.editar_cobro(
        db, p.u, cobro_b.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_anterior == "dia_fijo|5|"
    assert _inicios(db, p.u.id) == [
        (date(2026, 10, 5), "cobro"),
        (date(2026, 11, 5), "persona"),
        (date(2026, 12, 20), "cobro"),
    ]
    assert get_ciclo_fechas(p.u, hoy) == (date(2026, 12, 20), date(2027, 1, 19))
    assert get_ciclo_fechas(p.u, date(2026, 9, 15)) == sep_antes
    assert get_ciclo_fechas(p.u, date(2026, 10, 15)) == oct_antes

    # Otra revisión posterior mantiene quieto el 5/11 ('persona').
    fijar_hoy(monkeypatch, date(2026, 12, 26))
    mes_persona_service.revisar(db, p.u, hoy=date(2026, 12, 26))
    assert _inicios(db, p.u.id)[:2] == [
        (date(2026, 10, 5), "cobro"),
        (date(2026, 11, 5), "persona"),
    ]


# ------------------------------------------------------------------------------
# 6. 'El que más me paga' sin resolver no toca el día; al resolverse, sí
# ------------------------------------------------------------------------------


def test_el_que_mas_me_paga_sin_resolver_no_toca_dia_y_al_resolverse_si(
    db, monkeypatch  # noqa: F811
):
    """Con 1 solo mes no resuelve y conserva el día 1; al haber 2 meses resuelve y guarda el 20."""
    hoy1 = date(2026, 10, 25)
    fijar_hoy(monkeypatch, hoy1)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra((date(2026, 10, 5), D("300000")), sub="Sueldo")
    p.cobra((date(2026, 10, 20), D("600000")), sub="Bonos y extras")

    resp1 = cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="A", forma="mes", regla="5"),
                CobroDichoIn(nombre="B", forma="mes", regla="20"),
            ],
            mes="el_que_mas_paga",
        ),
        hoy=hoy1,
    )
    db.refresh(p.u)
    assert resp1.mes_modo == "cobro"
    assert not any(c.arranca_mes for c in resp1.cobros)
    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "1"
    assert p.u.ciclo_anterior is None

    # Entra el segundo mes y se resuelve el que más paga (el del 20).
    hoy2 = date(2026, 11, 22)
    fijar_hoy(monkeypatch, hoy2)
    p.cobra((date(2026, 11, 5), D("300000")), sub="Sueldo")
    p.cobra((date(2026, 11, 20), D("600000")), sub="Bonos y extras")

    elegida = cobros_persona_service.resolver_principal(db, p.u, hoy=hoy2)
    assert elegida is not None and elegida.regla == "20"
    db.refresh(p.u)
    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert get_ciclo_fechas(p.u, hoy2) == (date(2026, 11, 20), date(2026, 12, 19))


# ------------------------------------------------------------------------------
# 7. Presupuesto mensual activo termina el mismo día que el mes nuevo (incluso sin cambio de filas)
# ------------------------------------------------------------------------------


def test_presupuesto_mensual_activo_termina_igual_que_el_mes_nuevo(
    db, monkeypatch  # noqa: F811
):
    """El presupuesto mensual activo ajusta su fin al del mes nuevo, incluso si las filas no cambiaron."""
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 11)])
    presu = _crear_presupuesto(db, p, "Comida")
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu.id)] == [
        (date(2026, 11, 1), date(2026, 11, 30))
    ]

    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    _crear_ingreso(db, p, date(2026, 11, 20), MILLON)
    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    mes_ini, mes_fin = get_ciclo_fechas(p.u, hoy)
    assert (mes_ini, mes_fin) == (date(2026, 11, 20), date(2026, 12, 19))
    periodos = _periodos(db, presu.id)
    assert (periodos[-1].fecha_inicio, periodos[-1].fecha_fin) == (mes_ini, mes_fin)

    # Cambia la regla del cobro del 20 al 25: la fila 20/11 sigue igual (dentro del margen de 7 días),
    # pero el fin del mes pasa al 24/12 y el presupuesto igual se acomoda.
    hoy2 = date(2026, 11, 26)
    fijar_hoy(monkeypatch, hoy2)
    filas_antes = _inicios(db, p.u.id)
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(forma="mes", regla="25"), hoy=hoy2
    )
    assert _inicios(db, p.u.id) == filas_antes
    mes_ini2, mes_fin2 = get_ciclo_fechas(p.u, hoy2)
    assert (mes_ini2, mes_fin2) == (date(2026, 11, 20), date(2026, 12, 24))
    periodos2 = _periodos(db, presu.id)
    assert (periodos2[-1].fecha_inicio, periodos2[-1].fecha_fin) == (mes_ini2, mes_fin2)


# ------------------------------------------------------------------------------
# 8. (guarda) Alta con cobros: mismo resultado que hoy y ciclo_anterior vacía
# ------------------------------------------------------------------------------


def test_alta_con_cobros_conserva_resultado_y_deja_ciclo_anterior_vacia(
    db, monkeypatch  # noqa: F811
):
    """El alta por onboarding/ciclo-financiero guarda el día del cobro y deja ciclo_anterior en None."""
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    u = Usuario(
        id=uuid.uuid4(),
        email=f"alta_s6_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Lucía",
        apellido="Prueba",
        fecha_nacimiento=date(1994, 5, 10),
        sexo=Sexo.FEMENINO,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        onboarding_completo=False,
        ciclo_tipo=None,
        ciclo_valor=None,
        ciclo_ajuste_direccion=None,
    )
    db.add(u)
    db.commit()

    body = CicloFinancieroRequest.model_validate(
        {"cobros": [{"forma": "mes", "regla": "20"}], "mes": "cuando_cobro"}
    )
    resp = onboarding_router.post_ciclo_financiero(body, db=db, current_user=u)
    db.refresh(u)

    assert resp.completated is True
    assert resp.siguiente_paso == "moneda"
    assert u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert u.ciclo_valor == "20"
    assert u.ciclo_ajuste_direccion is None
    assert u.mes_modo == "cobro"
    assert u.ciclo_anterior is None


# ------------------------------------------------------------------------------
# 9. (guarda) Con MES_SIGUE_COBRO apagado no cambia nada
# ------------------------------------------------------------------------------


def test_con_flag_apagado_no_cambia_dia_ni_ciclo_anterior(db, monkeypatch):  # noqa: F811
    """Con MES_SIGUE_COBRO=False, editar_cobro no modifica ciclo ni ciclo_anterior ni inicios_mes."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", False)

    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])
    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p.u)

    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "1"
    assert p.u.ciclo_anterior is None
    assert _inicios(db, p.u.id) == []
    assert get_ciclo_fechas(p.u, hoy) == (date(2026, 11, 1), date(2026, 11, 30))


# ------------------------------------------------------------------------------
# 10. Volver a 'siempre' deja el último día guardado
# ------------------------------------------------------------------------------


def test_volver_a_siempre_deja_el_ultimo_dia_guardado(db, monkeypatch):  # noqa: F811
    """Pasar de 'cobro' (día 20) a 'fijo' no restaura el día 1: queda el 20 y pasado intacto."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])
    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]

    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=True), hoy=hoy
    )
    db.refresh(p.u)
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_anterior == "dia_fijo|1|"

    fijar_hoy(monkeypatch, date(2026, 11, 26))
    cobros_persona_service.editar_cobro(
        db, p.u, cobro.id, CobroPatchRequest(arranca_mes=False), hoy=date(2026, 11, 26)
    )
    db.refresh(p.u)

    assert p.u.mes_modo == "fijo"
    assert p.u.ciclo_tipo == CicloTipo.DIA_FIJO
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_ajuste_direccion is None
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert get_ciclo_fechas(p.u, date(2026, 12, 25)) == (date(2026, 12, 20), date(2027, 1, 19))
    assert get_ciclo_fechas(p.u, date(2026, 10, 15)) == (date(2026, 10, 1), date(2026, 10, 31))


# ------------------------------------------------------------------------------
# 11. commit=False no hace commit
# ------------------------------------------------------------------------------


def test_commit_false_no_hace_commit(db, monkeypatch):  # noqa: F811
    """editar_cobro y cambio_de_modo con commit=False hacen flush y nunca commit."""
    hoy = date(2026, 11, 25)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    p.cobra(*[(date(2026, m, 20), MILLON) for m in range(6, 12)])
    cobro = cobros_persona_service.obtener_cobros(db, p.u, hoy=hoy).cobros[0]

    def _prohibido():
        raise AssertionError("No debe llamar a db.commit() cuando commit=False")

    monkeypatch.setattr(db, "commit", _prohibido)

    cobros_persona_service.editar_cobro(
        db,
        p.u,
        cobro.id,
        CobroPatchRequest(arranca_mes=True),
        hoy=hoy,
        commit=False,
    )
    assert p.u.ciclo_valor == "20"
    assert p.u.ciclo_anterior == "dia_fijo|1|"
    assert _inicios(db, p.u.id) == [(date(2026, 11, 20), "cobro")]

    # Si se deshace la transacción, nada quedó commiteado en la base.
    db.rollback()
    db.refresh(p.u)
    assert p.u.mes_modo == "fijo"
    assert p.u.ciclo_valor == "1"
    assert p.u.ciclo_anterior is None
    assert _inicios(db, p.u.id) == []
