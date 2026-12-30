"""Pruebas del paso S3 con plata: presupuestos, resumen de cierre y adelantos de sueldo."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models.categoria import TipoCategoria
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
    RenovacionPresupuesto,
)
from app.models.tasa_entidad import TasaEntidad
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.cobros import CobroDichoIn, CobrosFormaRequest
from app.schemas.presupuesto import PresupuestoCategoriaInput, PresupuestoCreate
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    cobros_persona_service,
    dias_habiles_service,
    mes_persona_service,
    notificacion_scheduler_service,
    presupuesto_service,
    saldo_programado_service,
    transaccion_service,
)
from app.services.deudas.altas import crear_adelanto
from app.services.tasas_service import CLAVE_PRESTAMOS_PERSONALES, FUENTE_CREDITO_BCRA
from app.utils.fecha import TZ_ARGENTINA
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_mes_persona import COBROS_MARGEN, MILLON, _cat_sub, _crear_ingreso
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


def _persona_en_dic(db, monkeypatch) -> tuple[Persona, Transaccion]:  # noqa: F811
    """Persona día 5, margen -4..+5, con inicios [7/11, 4/12]."""
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    p.cobra(*[(f, MILLON) for f in COBROS_MARGEN], (date(2026, 11, 7), MILLON))
    cobros_persona_service.guardar_forma(
        db,
        p.u,
        CobrosFormaRequest(
            cobros=[CobroDichoIn(forma="mes", regla="5", arranca_mes=True)],
            mes="cuando_cobro",
        ),
        hoy=date(2026, 11, 10),
    )
    fijar_hoy(monkeypatch, date(2026, 12, 4))
    tx_dic = _crear_ingreso(db, p, date(2026, 12, 4), MILLON)
    db.expire(p.u, ["inicios_mes"])
    return p, tx_dic


def _crear_gasto(db, p: Persona, fecha: date, monto: D, cat: str = "Alimentación") -> Transaccion:  # noqa: F811
    cat_id, _ = _cat_sub(db, cat, tipo=TipoCategoria.EGRESO)
    return transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            fecha=fecha,
            descripcion="Compra",
            categoria_id=cat_id,
            billetera_id=p.cuenta.id,
            metodo_pago=MetodoPago.DEBITO,
        ),
    )


def _crear_presupuesto(
    db,
    p: Persona,
    nombre: str,
    monto: D = D("400000"),
    periodo: PeriodoPresupuestoTipo = PeriodoPresupuestoTipo.MENSUAL,
    renovacion: RenovacionPresupuesto = RenovacionPresupuesto.AUTOMATICA,
    estado: EstadoPresupuesto = EstadoPresupuesto.ACTIVO,
) -> Presupuesto:  # noqa: F811
    cat_id, _ = _cat_sub(db, "Alimentación", tipo=TipoCategoria.EGRESO)
    presu = presupuesto_service.crear_presupuesto(
        db,
        p.u.id,
        PresupuestoCreate(
            nombre=nombre,
            monto=monto,
            moneda="ARS",
            periodo=periodo.value,
            renovacion=renovacion.value,
            categorias=[PresupuestoCategoriaInput(categoria_id=cat_id)],
        ),
    )
    if estado != EstadoPresupuesto.ACTIVO:
        presu.estado = estado
        db.commit()
    return presu


def _periodos(db, presu_id) -> list[PeriodoPresupuesto]:  # noqa: F811
    return (
        db.execute(
            select(PeriodoPresupuesto)
            .where(PeriodoPresupuesto.presupuesto_id == presu_id)
            .order_by(PeriodoPresupuesto.fecha_inicio.asc())
        )
        .scalars()
        .all()
    )


# ------------------------------------------------------------------------------
# Presupuestos: atraso, fila corregida, cobro borrado, pausado/manual y quincenal
# ------------------------------------------------------------------------------


def test_presupuesto_cobro_6_dias_tarde_estira_y_no_duplica_gastos(db, monkeypatch):  # noqa: F811
    """$400k, cobro 6 días tarde (11/1) y un gasto diario: 1 período al esperar, nada doble."""
    p, _ = _persona_en_dic(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 4))
    presu = _crear_presupuesto(db, p, "Comida", D("400000"))

    dia = date(2026, 12, 4)
    total_gastos = D("0")
    while dia <= date(2027, 1, 12):
        fijar_hoy(monkeypatch, dia)
        if dia == date(2027, 1, 6):
            # Mutación 3: renovar_presupuestos antes de revisar tampoco crea período nuevo
            presupuesto_service.renovar_presupuestos(db)
            mes_persona_service.revisar(db, p.u, hoy=dia)
        elif dia == date(2027, 1, 11):
            _crear_ingreso(db, p, dia, MILLON)
            presupuesto_service.renovar_presupuestos(db)
        else:
            mes_persona_service.revisar(db, p.u, hoy=dia)
            presupuesto_service.renovar_presupuestos(db)
        _crear_gasto(db, p, dia, D("10000"))
        total_gastos += D("10000")

        if date(2027, 1, 5) <= dia <= date(2027, 1, 10):
            pers = _periodos(db, presu.id)
            assert len(pers) == 1
            assert (pers[0].fecha_inicio, pers[0].fecha_fin) == (date(2026, 12, 4), dia)
        dia += timedelta(days=1)

    pers = _periodos(db, presu.id)
    assert [(per.fecha_inicio, per.fecha_fin) for per in pers] == [
        (date(2026, 12, 4), date(2027, 1, 10)),
        (date(2027, 1, 11), date(2027, 2, 4)),
    ]
    usado_total = sum(
        (
            presupuesto_service.uso_periodo(
                db, presu, per, hoy=date(2027, 1, 12), usuario=p.u
            ).calculado
            for per in pers
        ),
        D("0"),
    )
    assert usado_total == total_gastos


def test_presupuesto_fila_corregida_cobro_borrado_pausado_manual_y_quincenal(db, monkeypatch):  # noqa: F811
    """Fila corregida 5/1->8/1, cobro borrado 4/12->5/12, pausado/manual y quincenal."""
    p, tx_dic = _persona_en_dic(db, monkeypatch)
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    presu_auto = _crear_presupuesto(db, p, "Auto")
    presu_pausado = _crear_presupuesto(db, p, "Pausado", estado=EstadoPresupuesto.PAUSADO)
    presu_manual = _crear_presupuesto(
        db, p, "Manual", renovacion=RenovacionPresupuesto.MANUAL
    )
    presu_quinc = _crear_presupuesto(
        db, p, "Quincenal", periodo=PeriodoPresupuestoTipo.QUINCENAL
    )
    quinc_antes = [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_quinc.id)]

    # Borra cobro del 4/12 el 20/12 -> período pasa a 5/12..4/1
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_dic.id)
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_auto.id)] == [
        (date(2026, 12, 5), date(2027, 1, 4))
    ]
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_quinc.id)] == quinc_antes

    # Recarga 4/12 y llega 18/1 (fila 5/1 'siempre'), luego 20/1 carga 8/1 -> corrige sin hueco
    _crear_ingreso(db, p, date(2026, 12, 4), MILLON)
    fijar_hoy(monkeypatch, date(2027, 1, 18))
    mes_persona_service.revisar(db, p.u, hoy=date(2027, 1, 18))
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_auto.id)] == [
        (date(2026, 12, 4), date(2027, 1, 4)),
        (date(2027, 1, 5), date(2027, 2, 4)),
    ]
    assert len(_periodos(db, presu_pausado.id)) == 1
    assert len(_periodos(db, presu_manual.id)) == 1

    fijar_hoy(monkeypatch, date(2027, 1, 20))
    _crear_ingreso(db, p, date(2027, 1, 8), MILLON)
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_auto.id)] == [
        (date(2026, 12, 4), date(2027, 1, 7)),
        (date(2027, 1, 8), date(2027, 2, 4)),
    ]
    assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu_quinc.id)] == quinc_antes


# ------------------------------------------------------------------------------
# Resumen de cierre: uno solo por mes aunque la fila se corrija después
# ------------------------------------------------------------------------------


def test_resumen_cierre_uno_solo_aunque_cobro_llegue_tarde(db, monkeypatch):  # noqa: F811
    """Mientras espera no manda; al cerrarse manda uno solo con mes_inicio; corregir no repite."""
    monkeypatch.setattr(
        notificacion_scheduler_service, "intentar_tomar_lock_job", lambda _db, _n: True
    )
    monkeypatch.setattr(
        notificacion_scheduler_service, "liberar_lock_job", lambda _db, _n: None
    )
    p, _ = _persona_en_dic(db, monkeypatch)
    p.u.telefono = "+5491155551234"
    p.u.telefono_verificado = True
    db.add(ConfiguracionNotificacion(usuario_id=p.u.id))
    db.commit()

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    _crear_gasto(db, p, date(2026, 12, 10), D("150000"))

    fab = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())

    def _contar_resumenes() -> list[Notificacion]:
        db.expire_all()
        return (
            db.execute(
                select(Notificacion).where(
                    Notificacion.usuario_id == p.u.id,
                    Notificacion.tipo == TipoNotificacion.RESUMEN_CICLO,
                )
            )
            .scalars()
            .all()
        )

    # Mientras espera el 6/1 no manda nada
    fijar_hoy(monkeypatch, date(2027, 1, 6))
    notificacion_scheduler_service._job_resumen_cierre_ciclo(fab)
    assert _contar_resumenes() == []

    # El 18/1 se escribe 5/1 'siempre' -> sale 1 resumen con mes_inicio 2026-12-04
    fijar_hoy(monkeypatch, date(2027, 1, 18))
    mes_persona_service.revisar(db, p.u, hoy=date(2027, 1, 18))
    notificacion_scheduler_service._job_resumen_cierre_ciclo(fab)
    resumenes = _contar_resumenes()
    assert len(resumenes) == 1
    assert resumenes[0].datos_template["mes_inicio"] == "2026-12-04"

    # El 20/1 llega cobro 8/1 y corrige la fila -> NO manda un segundo resumen
    fijar_hoy(monkeypatch, date(2027, 1, 20))
    _crear_ingreso(db, p, date(2027, 1, 8), MILLON)
    notificacion_scheduler_service._job_resumen_cierre_ciclo(fab)
    assert len(_contar_resumenes()) == 1


# ------------------------------------------------------------------------------
# Adelanto de sueldo: cobro tarde, sin cobro (sale a los 7 días) y cobro en fecha
# ------------------------------------------------------------------------------


def _preparar_adelanto(db, monkeypatch):  # noqa: F811
    """Persona con saldo 0, tasa BCRA 60% y adelanto de $100k tomado el 20/12 que vence el 5/1."""
    p, _ = _persona_en_dic(db, monkeypatch)
    # Dejar la cuenta en $0 con un gasto previo para mirar el saldo limpio del adelanto
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    saldo_prev = p.cuenta.saldo_actual
    if saldo_prev > D("0"):
        _crear_gasto(db, p, date(2026, 12, 15), saldo_prev)

    fijar_hoy(monkeypatch, date(2026, 12, 20))
    db.add(
        TasaEntidad(
            fuente=FUENTE_CREDITO_BCRA,
            clave=CLAVE_PRESTAMOS_PERSONALES,
            tna=D("60.00"),
            fecha_dato=date(2026, 12, 20),
            fecha_consulta=datetime.combine(
                date(2026, 12, 20), time(12, 0), tzinfo=TZ_ARGENTINA
            ),
        )
    )
    db.flush()
    deuda = crear_adelanto(
        db,
        p.u,
        nombre="Galicia",
        monto=D("100000"),
        billetera_id=p.cuenta.id,
        fecha=date(2026, 12, 20),
        fecha_cobro=date(2027, 1, 5),
        hoy=date(2026, 12, 20),
    )
    db.commit()
    db.refresh(p.cuenta)
    assert p.cuenta.saldo_actual == D("100000.00")
    return p, deuda


def _correr_dia_job(db, monkeypatch, dia: date) -> None:  # noqa: F811
    fijar_hoy(monkeypatch, dia)
    mes_persona_service.revisar_todos(db, hoy=dia)
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)


def test_adelanto_cobro_tarde_descuenta_al_cobrar(db, monkeypatch):  # noqa: F811
    """Cobro 4 días tarde (9/1): del 5 al 8 no se descuenta; al cobrar el 9/1 sale ese día."""
    p, deuda = _preparar_adelanto(db, monkeypatch)

    for dia_n in (5, 6, 7, 8, 9):
        _correr_dia_job(db, monkeypatch, date(2027, 1, dia_n))
        db.refresh(p.cuenta)
        assert p.cuenta.saldo_actual == D("100000.00")

    fijar_hoy(monkeypatch, date(2027, 1, 9))
    _crear_ingreso(db, p, date(2027, 1, 9), MILLON)
    db.refresh(p.cuenta)
    db.refresh(deuda)
    assert deuda.fecha_primer_vencimiento == date(2027, 1, 9)
    # Saldo = $100k + $1M - $100k capital - interés+IVA (> 0)
    assert p.cuenta.saldo_actual < MILLON
    assert p.cuenta.saldo_actual > D("990000.00")


def test_adelanto_sin_cobro_sale_a_los_7_dias(db, monkeypatch):  # noqa: F811
    """Sin cobro: del 5/1 al 11/1 no sale; el 12/1 (S + 7) se descuenta solo."""
    p, deuda = _preparar_adelanto(db, monkeypatch)

    for dia_n in range(5, 12):
        _correr_dia_job(db, monkeypatch, date(2027, 1, dia_n))
        db.refresh(p.cuenta)
        assert p.cuenta.saldo_actual == D("100000.00")

    _correr_dia_job(db, monkeypatch, date(2027, 1, 12))
    db.refresh(p.cuenta)
    db.refresh(deuda)
    assert deuda.fecha_primer_vencimiento == date(2027, 1, 12)
    assert p.cuenta.saldo_actual < D("0.00")


def test_adelanto_cobro_en_fecha_sale_ese_mismo_dia(db, monkeypatch):  # noqa: F811
    """Cobro en fecha (5/1): a las 00:05 espera, al entrar el cobro el 5/1 sale el 5/1."""
    p, deuda = _preparar_adelanto(db, monkeypatch)

    _correr_dia_job(db, monkeypatch, date(2027, 1, 5))
    db.refresh(p.cuenta)
    assert p.cuenta.saldo_actual == D("100000.00")

    fijar_hoy(monkeypatch, date(2027, 1, 5))
    _crear_ingreso(db, p, date(2027, 1, 5), MILLON)
    db.refresh(p.cuenta)
    db.refresh(deuda)
    assert deuda.fecha_primer_vencimiento == date(2027, 1, 5)
    assert p.cuenta.saldo_actual < MILLON
    assert p.cuenta.saldo_actual > D("990000.00")


def test_presupuesto_se_estira_con_la_revision_diaria_sola(db, monkeypatch):  # noqa: F811
    """Esperando el cobro y sin gastos nuevos, el período abierto llega a hoy con el trabajo diario."""
    p, _ = _persona_en_dic(db, monkeypatch)
    presu = _crear_presupuesto(db, p, "Comida")
    for dia in (6, 9, 15):
        hoy = date(2027, 1, dia)
        fijar_hoy(monkeypatch, hoy)
        assert not mes_persona_service.revisar(db, p.u, hoy=hoy)
        assert [(x.fecha_inicio, x.fecha_fin) for x in _periodos(db, presu.id)] == [
            (date(2026, 12, 4), hoy)
        ]
