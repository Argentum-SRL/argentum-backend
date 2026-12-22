# -*- coding: utf-8 -*-
"""
scripts/demo/deudas_demo.py — Deudas de Lucía Demo (paso T9 del bloque 7.1).

Suma a la demo un caso de cada cosa del módulo, con los servicios de deudas de la app:
- Debés: un préstamo del Galicia (la cuota sale sola todos los meses), plata que le prestó su
  mamá y va devolviendo, y un adelanto de sueldo en febrero de 2027.
- Te deben: plata prestada a Caro (devuelve en partes) y a Nico (en dólares), lo que le perdonó
  a su primo Tomi y gastos compartidos (el asado, un regalo y un fin de semana).

Los eventos son una lista fija con fecha: cada corrida anota, en orden y con la fecha de cada
uno, los que ya llegaron y todavía no están. --ponerse-al-dia sobre una demo vieja agrega lo que
falta y nada se crea dos veces. Todo arranca después del 24/10/2026 (los ciclos que controla el
oráculo de la demo no cambian). Si alguien que usa la demo borró o cerró una deuda, ese evento
se saltea.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Callable, ContextManager, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.deuda import (
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Usuario
from app.schemas.transaccion import TransaccionCreate
from app.services import transaccion_service
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.cobros import cobrar_con_transaccion
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.pagos import registrar_pago
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import ParteGasto, prestar, repartir_gasto
from scripts.demo.resumen import fecha_a_utc_12_argentina

logger = logging.getLogger(__name__)

INICIO_T9 = date(2026, 11, 1)
DEBES, TE_DEBEN = SentidoDeuda.DEBES, SentidoDeuda.TE_DEBEN

# Qué hace cada evento
PRESTAMO, ADELANTO, TE_PRESTO, PRESTASTE = "prestamo", "adelanto", "te_presto", "prestaste"
DEVOLUCION, COBRO, PERDON, COMPARTIDO = "devolucion", "cobro", "perdon", "compartido"


@dataclass(frozen=True)
class Evento:
    """Un paso del plan de deudas de la demo."""

    fecha: date
    que: str
    nombre: str  # la persona, el banco o el gasto compartido
    monto: Decimal
    sentido: SentidoDeuda = TE_DEBEN
    cuenta: str = "galicia"  # galicia o dolares
    acordada: Optional[date] = None
    cuotas: int = 0
    cuota: Optional[Decimal] = None
    con: tuple[str, ...] = ()
    subcategoria: tuple[str, str] = ("Alimentación", "Supermercado")


def _d(valor: str) -> Decimal:
    return Decimal(valor).quantize(Decimal("0.01"))


# Plan T9 (fechas y montos fijos: la demo es determinística). En orden de fecha.
EVENTOS: tuple[Evento, ...] = (
    Evento(date(2026, 11, 5), PRESTAMO, "Galicia", _d("600000"), DEBES, cuotas=6, cuota=_d("125000")),
    Evento(date(2026, 11, 10), PRESTASTE, "Caro", _d("120000"), acordada=date(2027, 1, 15)),
    Evento(date(2026, 11, 18), TE_PRESTO, "Mamá", _d("250000"), DEBES, acordada=date(2027, 1, 29)),
    Evento(date(2026, 11, 20), PRESTASTE, "Tomi", _d("20000")),
    Evento(date(2026, 12, 2), PRESTASTE, "Nico", _d("50"), cuenta="dolares", acordada=date(2027, 2, 26)),
    Evento(date(2026, 12, 6), COMPARTIDO, "Asado con amigos", _d("66000"), con=("Sofi", "Nico")),
    Evento(date(2026, 12, 8), COBRO, "Sofi", _d("22000")),
    Evento(date(2026, 12, 9), DEVOLUCION, "Caro", _d("40000")),
    Evento(date(2026, 12, 11), DEVOLUCION, "Mamá", _d("100000"), DEBES),
    Evento(date(2026, 12, 12), PERDON, "Tomi", _d("20000")),
    Evento(date(2027, 1, 8), COBRO, "Nico", _d("22000")),
    Evento(date(2027, 1, 20), DEVOLUCION, "Caro", _d("80000")),
    Evento(date(2027, 1, 28), DEVOLUCION, "Mamá", _d("150000"), DEBES),
    Evento(date(2027, 2, 16), ADELANTO, "Galicia", _d("300000"), DEBES),
    Evento(date(2027, 2, 26), DEVOLUCION, "Nico", _d("50"), cuenta="dolares"),
    Evento(
        date(2027, 3, 13), COMPARTIDO, "Regalo grupal para Ana", _d("80000"),
        con=("Sofi", "Caro", "Nico"), subcategoria=("Otros", "Regalos"),
    ),
    Evento(date(2027, 3, 16), COBRO, "Sofi", _d("20000")),
    Evento(date(2027, 3, 18), COBRO, "Caro", _d("20000")),
    Evento(date(2027, 4, 2), COBRO, "Nico", _d("20000")),
    Evento(date(2027, 4, 6), TE_PRESTO, "Mamá", _d("200000"), DEBES, acordada=date(2027, 6, 30)),
    Evento(date(2027, 5, 12), PRESTASTE, "Caro", _d("90000"), acordada=date(2027, 7, 15)),
    Evento(date(2027, 6, 8), PRESTAMO, "Banco Nación", _d("480000"), DEBES, cuotas=12, cuota=_d("62000")),
    Evento(date(2027, 6, 28), DEVOLUCION, "Mamá", _d("200000"), DEBES),
    Evento(
        date(2027, 7, 10), COMPARTIDO, "Finde en la costa", _d("240000"),
        con=("Sofi", "Nico"), subcategoria=("Ocio", "Viajes"),
    ),
    Evento(date(2027, 7, 13), DEVOLUCION, "Caro", _d("90000")),
    Evento(date(2027, 7, 14), COBRO, "Sofi", _d("80000")),
)


@dataclass
class _Contexto:
    db: Session
    usuario: Usuario
    cuentas: dict[str, Billetera]


def _movimiento(ctx: _Contexto, ev: Evento, nombre: str, tipo: TipoMovimientoDeuda, monto: Decimal) -> bool:
    """True si ese movimiento ya está anotado con esa persona, lado, moneda, fecha y monto."""
    return ctx.db.execute(
        select(MovimientoDeuda.id)
        .join(Deuda, MovimientoDeuda.deuda_id == Deuda.id)
        .where(
            Deuda.usuario_id == ctx.usuario.id,
            Deuda.tipo == TipoDeuda.PERSONA,
            Deuda.sentido == ev.sentido,
            Deuda.moneda == ctx.cuentas[ev.cuenta].moneda,
            Deuda.clave_persona == clave_de_persona(nombre),
            MovimientoDeuda.tipo == tipo,
            MovimientoDeuda.fecha == ev.fecha,
            MovimientoDeuda.monto_capital == monto,
        )
    ).first() is not None


def _con_entidad(ctx: _Contexto, ev: Evento, tipo: TipoDeuda) -> bool:
    """True si ya está anotado el préstamo o el adelanto de esa fecha."""
    return ctx.db.execute(
        select(Deuda.id).where(
            Deuda.usuario_id == ctx.usuario.id, Deuda.tipo == tipo,
            Deuda.fecha_inicio == ev.fecha, Deuda.capital == ev.monto,
        )
    ).first() is not None


def _activa(ctx: _Contexto, ev: Evento) -> Optional[Deuda]:
    """La deuda activa con esa persona (None si alguien que usa la demo la cerró o la borró)."""
    return ctx.db.execute(
        select(Deuda).where(
            Deuda.usuario_id == ctx.usuario.id,
            Deuda.tipo == TipoDeuda.PERSONA,
            Deuda.sentido == ev.sentido,
            Deuda.estado == EstadoDeuda.ACTIVA,
            Deuda.moneda == ctx.cuentas[ev.cuenta].moneda,
            Deuda.clave_persona == clave_de_persona(ev.nombre),
        )
    ).scalar_one_or_none()


def _subcategoria(db: Session, nombres: tuple[str, str], tipo: TipoCategoria) -> tuple:
    """Categoría y subcategoría del árbol de la app (sin subcategoría si no existe)."""
    cat = db.execute(
        select(Categoria).where(func.lower(Categoria.nombre) == nombres[0].lower(), Categoria.tipo == tipo)
    ).scalars().first()
    if cat is None:
        return None, None
    sub = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == cat.id, func.lower(Subcategoria.nombre) == nombres[1].lower()
        )
    ).scalars().first()
    return cat.id, sub.id if sub is not None else None


def _transaccion(ctx: _Contexto, ev: Evento, tipo: TipoTransaccion, descripcion: str) -> Transaccion:
    """El gasto o la plata que entró, si todavía no está; se anota como lo haría la persona."""
    existe = ctx.db.execute(
        select(Transaccion)
        .where(
            Transaccion.usuario_id == ctx.usuario.id, Transaccion.fecha == ev.fecha,
            Transaccion.tipo == tipo, Transaccion.descripcion == descripcion,
            Transaccion.movimiento_deuda_id.is_(None),
        )
        .order_by(Transaccion.fecha_creacion, Transaccion.id)
    ).scalars().first()
    if existe is not None:
        return existe
    gasto = tipo == TipoTransaccion.EGRESO
    cat_id, sub_id = _subcategoria(
        ctx.db, ev.subcategoria if gasto else ("Otros", "Cobros de personas"),
        TipoCategoria.EGRESO if gasto else TipoCategoria.INGRESO,
    )
    cuenta = ctx.cuentas[ev.cuenta]
    return transaccion_service.crear_transaccion(
        ctx.db, ctx.usuario.id,
        TransaccionCreate(
            tipo=tipo, monto=ev.monto, moneda=cuenta.moneda, fecha=ev.fecha, descripcion=descripcion,
            categoria_id=cat_id, subcategoria_id=sub_id,
            metodo_pago=MetodoPago.DEBITO if gasto else MetodoPago.TRANSFERENCIA,
            billetera_id=cuenta.id, origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        ),
    )


def _anotar(ctx: _Contexto, ev: Evento) -> bool:
    """Anota un evento con los servicios de la app; False si ya estaba o no corresponde."""
    db, usuario, cuenta = ctx.db, ctx.usuario, ctx.cuentas[ev.cuenta]
    comun = {"nombre": ev.nombre, "monto": ev.monto, "billetera_id": cuenta.id, "fecha": ev.fecha, "hoy": ev.fecha}
    if ev.que == PRESTAMO:
        if _con_entidad(ctx, ev, TipoDeuda.PRESTAMO):
            return False
        crear_prestamo(db, usuario, cuotas=ev.cuotas, cuota=ev.cuota, **comun)
    elif ev.que == ADELANTO:
        if _con_entidad(ctx, ev, TipoDeuda.ADELANTO_SUELDO):
            return False
        crear_adelanto(db, usuario, **comun)
    elif ev.que in (TE_PRESTO, PRESTASTE):
        if _movimiento(ctx, ev, ev.nombre, TipoMovimientoDeuda.ALTA, ev.monto):
            return False
        anotar = crear_deuda_persona if ev.que == TE_PRESTO else prestar
        anotar(db, usuario, moneda=cuenta.moneda, fecha_acordada=ev.acordada, **comun)
    elif ev.que == COMPARTIDO:
        parte = (ev.monto / (len(ev.con) + 1)).quantize(Decimal("0.01"))
        if any(_movimiento(ctx, ev, p, TipoMovimientoDeuda.ALTA, parte) for p in ev.con):
            return False
        gasto = _transaccion(ctx, ev, TipoTransaccion.EGRESO, ev.nombre)
        repartir_gasto(db, usuario, gasto.id, [ParteGasto(nombre=p) for p in ev.con], hoy=ev.fecha)
    else:
        tipo = TipoMovimientoDeuda.PERDON if ev.que == PERDON else TipoMovimientoDeuda.PAGO
        deuda = _activa(ctx, ev)
        if deuda is None or _movimiento(ctx, ev, ev.nombre, tipo, ev.monto):
            return False
        if ev.que == PERDON:
            perdonar(db, deuda, fecha=ev.fecha, familiar=True, hoy=ev.fecha)
        elif ev.que == COBRO:
            plata = _transaccion(ctx, ev, TipoTransaccion.INGRESO, f"Transferencia de {ev.nombre}")
            cobrar_con_transaccion(db, usuario, plata.id, deuda_id=deuda.id, hoy=ev.fecha)
        else:
            registrar_pago(
                db, deuda, monto=ev.monto, fecha=ev.fecha, billetera_id=cuenta.id, hoy=ev.fecha
            )
    db.flush()
    return True


def _fechas_de_carga(db: Session, usuario: Usuario) -> None:
    """Cada deuda y movimiento, cargado el día que pasó (una cuota futura, el día del alta)."""
    for deuda in db.execute(select(Deuda).where(Deuda.usuario_id == usuario.id)).scalars():
        inicio = fecha_a_utc_12_argentina(deuda.fecha_inicio)
        deuda.fecha_creacion = inicio
        for mov in deuda.movimientos:
            mov.fecha_creacion = (
                inicio if mov.numero_cuota is not None else fecha_a_utc_12_argentina(mov.fecha)
            )


def cargar_deudas_demo(
    db: Session,
    usuario: Usuario,
    galicia: Billetera,
    dolares: Billetera,
    hoy: date,
    fijar_hoy: Callable[[date], ContextManager],
) -> int:
    """Anota los eventos que ya llegaron y no están. Devuelve cuántos anotó."""
    if hoy < INICIO_T9 or galicia.estado != EstadoBilletera.ACTIVA:
        return 0
    ctx = _Contexto(db, usuario, {"galicia": galicia, "dolares": dolares})
    anotados = 0
    for ev in EVENTOS:
        if ev.fecha > hoy or ctx.cuentas[ev.cuenta].estado != EstadoBilletera.ACTIVA:
            continue
        with fijar_hoy(ev.fecha):
            try:
                anotados += _anotar(ctx, ev)
            except ErrorDeuda as e:
                logger.debug("Deuda de la demo sin anotar (%s, %s): %s", ev.que, ev.nombre, e)
    if anotados:
        _fechas_de_carga(db, usuario)
    db.flush()
    return anotados
