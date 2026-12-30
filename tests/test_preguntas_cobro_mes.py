# -*- coding: utf-8 -*-
"""Pruebas S4: el mes con respuestas, 8.35 (estimado con 2 cobros) y 8.26 e (vencidos en N6)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.reglas_texto_web import problemas_texto_web
from app.models.categoria import Categoria, TipoCategoria
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.inicio_mes import InicioMes
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest, RespuestaPreguntaIn
from app.services import (
    cobros_persona_service,
    dias_habiles_service,
    mes_persona_service,
    notificacion_scheduler_service,
    preguntas_cobro_service,
)
from app.services.dashboard_service import get_ciclo_fechas
from app.services.fin_de_mes_textos import textos_tarjeta
from app.services.textos_avisos_web import (
    texto_resumen_tarjeta_vence,
    texto_resumen_tarjeta_vence_hoy,
)
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_preguntas_cobro import MILLON, _alta_ingreso
from tests.test_v7_personas_cuentas import _compat, db  # noqa: F401


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Carga los feriados fijos de prueba y restaura la caché al terminar."""
    prev = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2030):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(prev)


def _inicios(db, usuario_id) -> list[tuple[date, str]]:  # noqa: F811
    filas = (
        db.execute(
            select(InicioMes)
            .where(InicioMes.usuario_id == usuario_id)
            .order_by(InicioMes.fecha.asc())
        )
        .scalars()
        .all()
    )
    return [(f.fecha, f.origen) for f in filas]


def _persona_modo_cobro_dia_5(db, monkeypatch) -> Persona:  # noqa: F811
    """Persona día 5 en modo 'cobro' con inicios hasta el 5/11."""
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    for m in (6, 7, 8, 9, 10, 11):
        _alta_ingreso(db, p, date(2026, m, 5), MILLON)
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5", arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 11, 10),
    )
    return p


# ------------------------------------------------------------------------------
# El mes con 'Todavía no', 'Este mes no cobro' y 'Una parte'
# ------------------------------------------------------------------------------


def test_mes_con_todavia_no_abierto_el_25_y_arranca_al_entrar_tarde(db, monkeypatch):  # noqa: F811
    """Todavía no: el 25 el mes sigue abierto; cobro 10 días tarde (15/12) arranca el 15/12."""
    p = _persona_modo_cobro_dia_5(db, monkeypatch)

    fijar_hoy(monkeypatch, date(2026, 12, 8))
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg is not None
    preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )

    # El 25/12 el mes sigue abierto esperando el cobro (sin fila 'siempre')
    fijar_hoy(monkeypatch, date(2026, 12, 25))
    mes_persona_service.revisar(db, p.u, hoy=date(2026, 12, 25))
    assert _inicios(db, p.u.id) == [(date(2026, 11, 5), "cobro")]
    assert get_ciclo_fechas(p.u, date(2026, 12, 25)) == (date(2026, 11, 5), date(2026, 12, 25))

    # Otra persona: cobro 10 días tarde (15/12) -> arranca el 15/12 y lo habitual no baja
    p2 = _persona_modo_cobro_dia_5(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr2 = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2026, 12, 8))
    preguntas_cobro_service.responder(
        db, p2.u, pr2.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 12, 8)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    _alta_ingreso(db, p2, date(2026, 12, 15), MILLON)
    db.expire(p2.u, ["inicios_mes"])
    assert _inicios(db, p2.u.id) == [
        (date(2026, 11, 5), "cobro"),
        (date(2026, 12, 15), "cobro"),
    ]
    # Lo habitual no baja: el 6/1 se espera el de enero, entero y uno solo
    fijar_hoy(monkeypatch, date(2027, 1, 6))
    mes_persona_service.revisar(db, p2.u, hoy=date(2027, 1, 6))
    assert p2.esperado(date(2027, 1, 6)) == MILLON


def test_mes_con_este_mes_no_cobro_y_una_parte(db, monkeypatch):  # noqa: F811
    """Este mes no cobro corta la espera a 'siempre'; Una parte mantiene la espera abierta."""
    # 1. Este mes no cobro -> escribe fila 'siempre' el 5/12 inmediatamente el 8/12
    p = _persona_modo_cobro_dia_5(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    preg = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 12, 8))
    assert preg is not None
    preguntas_cobro_service.responder(
        db, p.u, preg.id, RespuestaPreguntaIn(respuesta="no_este_mes"), hoy=date(2026, 12, 8)
    )
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 5), "cobro"),
        (date(2026, 12, 5), "siempre"),
    ]
    assert get_ciclo_fechas(p.u, date(2026, 12, 8)) == (date(2026, 12, 5), date(2027, 1, 4))

    # 2. Una parte ($400k < mitad) -> sigue esperando el 25/12 y arranca cuando llega el resto
    p2 = _persona_modo_cobro_dia_5(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    _alta_ingreso(db, p2, date(2026, 12, 5), D("400000"))
    fijar_hoy(monkeypatch, date(2026, 12, 8))
    pr2 = preguntas_cobro_service.obtener_pregunta(db, p2.u, hoy=date(2026, 12, 8))
    assert pr2 is not None
    preguntas_cobro_service.responder(
        db, p2.u, pr2.id, RespuestaPreguntaIn(respuesta="una_parte"), hoy=date(2026, 12, 8)
    )
    fijar_hoy(monkeypatch, date(2026, 12, 25))
    mes_persona_service.revisar(db, p2.u, hoy=date(2026, 12, 25))
    assert _inicios(db, p2.u.id) == [(date(2026, 11, 5), "cobro")]


def test_mes_todavia_no_con_otro_trabajo_arranca_el_mes_siguiente(db, monkeypatch):  # noqa: F811
    """Noviembre nunca entró con 'todavía no' y hay trabajo el 20: el 5/12 arranca el mes."""
    fijar_hoy(monkeypatch, date(2026, 10, 25))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    for m in (7, 8, 9, 10):
        _alta_ingreso(db, p, date(2026, m, 5), MILLON, sub="Sueldo")
        _alta_ingreso(db, p, date(2026, m, 20), D("300000"), sub="Sueldo")
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[
                CobroDichoIn(nombre="Principal", forma="mes", regla="5", arranca_mes=True),
                CobroDichoIn(nombre="Otro", forma="mes", regla="20"),
            ],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 10, 25),
    )
    fijar_hoy(monkeypatch, date(2026, 11, 8))
    pr = preguntas_cobro_service.obtener_pregunta(db, p.u, hoy=date(2026, 11, 8))
    assert pr is not None
    preguntas_cobro_service.responder(
        db, p.u, pr.id, RespuestaPreguntaIn(respuesta="todavia_no"), hoy=date(2026, 11, 8)
    )
    fijar_hoy(monkeypatch, date(2026, 11, 20))
    _alta_ingreso(db, p, date(2026, 11, 20), D("300000"), sub="Sueldo")
    assert _inicios(db, p.u.id) == [(date(2026, 10, 5), "cobro")]

    fijar_hoy(monkeypatch, date(2026, 12, 5))
    _alta_ingreso(db, p, date(2026, 12, 5), MILLON, sub="Sueldo")
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == [
        (date(2026, 10, 5), "cobro"),
        (date(2026, 12, 5), "cobro"),
    ]


# ------------------------------------------------------------------------------
# 8.35: dos cobros pendientes en el ciclo y uno es estimado
# ------------------------------------------------------------------------------


def test_835_dos_pendientes_con_uno_estimado_mantiene_marca_y_supuesto(db, monkeypatch):  # noqa: F811
    """$500k de ventas habitual + $2M de primer sueldo dicho: marca estimado en nota y supuesto."""
    hoy = date(2026, 12, 2)
    fijar_hoy(monkeypatch, hoy)
    p = Persona(db, ciclo=("dia_fijo", "1"))
    # Ventas habitual (6 meses de $500k el día 15) + primer sueldo ($2M el 5/11)
    for m in (6, 7, 8, 9, 10, 11):
        p.cobra((date(2026, m, 15), D("500000")), cat="Trabajo", sub="Ventas")
    p.cobra((date(2026, 11, 5), D("2000000")), cat="Trabajo", sub="Sueldo")

    # Gastos cotidianos para estado completo de la tarjeta
    cat_eg = db.query(Categoria).filter(Categoria.nombre == "Alimentación").one()
    sub_eg = db.query(Subcategoria).filter(Subcategoria.nombre == "Supermercado").one()
    for f_g in (*(date(2026, m, 12) for m in (7, 8, 9, 10, 11)), date(2026, 12, 1)):
        db.add(
            Transaccion(
                id=uuid4(),
                usuario_id=p.u.id,
                billetera_id=p.cuenta.id,
                tipo=TipoTransaccion.EGRESO,
                monto=D("300000"),
                moneda=Moneda.ARS,
                fecha=f_g,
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
        p.u,
        CobrosFormaRequest(cobros=[CobroDichoIn(forma="mes", regla="5")], mes="siempre"),
        hoy=hoy,
    )
    res = p.fin_de_mes(hoy)
    assert res.cobros_en_ciclo == 2
    assert res.ingreso_esperado == D("2500000")
    assert res.cobro_estimado is True
    assert "Alguno de tus cobros es estimado: hay pocos anotados." in res.contrato.supuestos

    tarjeta = textos_tarjeta(res)
    assert tarjeta is not None
    notas = tarjeta["filas"][0]["notas"]
    assert "Suma los 2 cobros habituales que te faltan: +$2.500.000 (estimado)." in notas


# ------------------------------------------------------------------------------
# 8.26 e: recordatorio de resumen N6 con vencidos (dos textos y dos monedas)
# ------------------------------------------------------------------------------


def test_826e_textos_n6_con_vencidos_una_y_dos_monedas():
    """N6 antes y el día del vencimiento, sin vencidos, en 1 moneda y en 2 monedas."""
    t_sin = texto_resumen_tarjeta_vence("Visa Galicia", date(2026, 12, 20), date(2027, 1, 5))
    assert t_sin == "El resumen de tu Visa Galicia cierra el 20/12 y vence el 5/01."

    t_ars = texto_resumen_tarjeta_vence(
        "Visa", date(2026, 12, 20), date(2027, 1, 5), vencidos={"ARS": D("60000")}
    )
    assert (
        t_ars
        == "El resumen de tu Visa cierra el 20/12 y vence el 5/01 y te quedan $60.000 vencidos."
    )
    assert problemas_texto_web(t_ars) == []

    t_hoy_ars = texto_resumen_tarjeta_vence_hoy(
        "Visa", {"ARS": D("100000")}, vencidos={"ARS": D("60000")}
    )
    assert (
        t_hoy_ars
        == "El resumen de tu Visa vence hoy: $100.000 y te quedan $60.000 vencidos."
    )
    assert problemas_texto_web(t_hoy_ars) == []

    t_dos = texto_resumen_tarjeta_vence_hoy(
        "Visa",
        {"ARS": D("100000"), "USD": D("50")},
        vencidos={"ARS": D("60000"), "USD": D("100")},
    )
    assert (
        t_dos
        == "El resumen de tu Visa vence hoy: $100.000 y US$50 y te quedan $60.000 y US$100 vencidos."
    )


def test_826e_job_cuotas_agrega_vencidos_sin_cambiar_datos_template(db, monkeypatch):  # noqa: F811
    """_job_notificaciones_cuotas suma vencidos de items_saldo_arrastrado en las dos monedas."""
    monkeypatch.setattr(
        notificacion_scheduler_service, "intentar_tomar_lock_job", lambda _db, _n: True
    )
    monkeypatch.setattr(
        notificacion_scheduler_service, "liberar_lock_job", lambda _db, _n: None
    )
    hoy = date(2026, 12, 14)
    venc = date(2026, 12, 16)
    fijar_hoy(monkeypatch, hoy)

    p = Persona(db)
    db.add(
        ConfiguracionNotificacion(
            usuario_id=p.u.id,
            cuota_vence_activo=True,
            cuota_vence_anticipacion_dias=2,
            cuota_vence_web=True,
            cuota_vence_whatsapp=False,
        )
    )
    tarjeta = TarjetaCredito(
        id=uuid4(),
        usuario_id=p.u.id,
        billetera_id=p.cuenta.id,
        nombre="Visa",
        red=RedTarjeta.VISA,
        moneda=Moneda.ARS,
        dia_cierre=25,
        dia_vencimiento=16,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(tarjeta)
    db.flush()

    tx = Transaccion(
        id=uuid4(),
        usuario_id=p.u.id,
        billetera_id=p.cuenta.id,
        tarjeta_id=tarjeta.id,
        tipo=TipoTransaccion.EGRESO,
        monto=D("100000"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 20),
        descripcion="Compra",
        metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=True,
    )
    db.add(tx)
    db.flush()
    grupo = GrupoCuotas(
        id=uuid4(),
        usuario_id=p.u.id,
        transaccion_padre_id=tx.id,
        tarjeta_id=tarjeta.id,
        descripcion="Compra",
        monto_total=D("100000"),
        cantidad_cuotas=1,
        tiene_interes=False,
        total_financiado=D("100000"),
        moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
        primer_vencimiento=venc,
    )
    db.add(grupo)
    db.flush()
    db.add(
        Cuota(
            id=uuid4(),
            grupo_id=grupo.id,
            transaccion_id=tx.id,
            numero_cuota=1,
            monto_proyectado=D("100000"),
            fecha_vencimiento=venc,
            pagada=False,
        )
    )
    # Dos saldos arrastrados vencidos (ARS y USD) del mes anterior
    db.add_all(
        [
            SaldoArrastradoTarjeta(
                id=uuid4(),
                tarjeta_id=tarjeta.id,
                fecha_vencimiento_resumen=date(2026, 11, 16),
                monto_inicial=D("60000"),
                monto_restante=D("60000"),
                moneda=Moneda.ARS,
                transaccion_origen_id=tx.id,
                estado=EstadoSaldoArrastrado.ACTIVO,
            ),
            SaldoArrastradoTarjeta(
                id=uuid4(),
                tarjeta_id=tarjeta.id,
                fecha_vencimiento_resumen=date(2026, 11, 16),
                monto_inicial=D("100"),
                monto_restante=D("100"),
                moneda=Moneda.USD,
                transaccion_origen_id=tx.id,
                estado=EstadoSaldoArrastrado.ACTIVO,
            ),
        ]
    )
    db.commit()

    fab = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())
    notificacion_scheduler_service._job_notificaciones_cuotas(fab)

    notifs = (
        db.execute(
            select(Notificacion).where(
                Notificacion.usuario_id == p.u.id,
                Notificacion.tipo == TipoNotificacion.CUOTA_VENCE,
            )
        )
        .scalars()
        .all()
    )
    assert len(notifs) == 1
    assert notifs[0].mensaje.endswith(" y te quedan $60.000 y US$100 vencidos.")
    montos_tpl = notifs[0].datos_template["recordatorio"]["montos"]
    assert set(montos_tpl.keys()) == {"ARS"}
    assert D(montos_tpl["ARS"]) == D("100000")

    # El día del vencimiento (16/12) también agrega lo vencido
    fijar_hoy(monkeypatch, venc)
    notificacion_scheduler_service._job_notificaciones_cuotas(fab)
    notifs_hoy = (
        db.execute(
            select(Notificacion)
            .where(
                Notificacion.usuario_id == p.u.id,
                Notificacion.tipo == TipoNotificacion.CUOTA_VENCE,
            )
            .order_by(Notificacion.created_at.asc())
        )
        .scalars()
        .all()
    )
    assert len(notifs_hoy) == 2
    assert notifs_hoy[-1].mensaje == (
        "El resumen de tu Visa Galicia vence hoy: $100.000 y te quedan $60.000 y US$100 vencidos."
    )
