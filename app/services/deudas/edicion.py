"""
Editar y borrar una deuda (7.1 T1).

- Nombre y nota en cualquier deuda (el nombre también cambia en sus transacciones). En una
  persona, el nombre nuevo no puede chocar con otra deuda activa con esa persona.
- Fecha para devolver: solo persona (puede quedar sin fecha).
- Fecha de cobro: solo adelanto de sueldo que todavía no se descontó; se rearma el débito.
- Cuenta: las cuotas que faltan salir pasan a la cuenta nueva (las que ya salieron quedan).
- Cuota real (préstamo): con la cuota que dice la persona (o la del primer débito) se deduce la
  tasa y se rearma el plan: el préstamo deja de ser estimado (P2, la tasa nunca se pide).
- Borrar: se borran sus movimientos y transacciones, devolviendo el saldo que movieron.
- Descubierto (T3): solo nombre y nota; lo demás se cambia desde la billetera.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import Deuda, EstadoDeuda, OrigenTasaDeuda, TipoDeuda
from app.services.deudas import errores
from app.services.deudas.altas import nota_limpia, validar_fecha_cobro
from app.services.deudas.calculo import tna_desde_cuota
from app.services.deudas.descubierto import frenar_si_es_descubierto
from app.services.deudas.deudas_de_grupo import frenar_si_es_de_grupo
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.pagos import NOTA_CANCELACION
from app.services.deudas.programa import reprogramar
from app.services.deudas.vinculos import (
    borrar_movimiento,
    cuenta_de,
    renombrar_transacciones,
    transacciones_de,
)
from app.utils.fecha import hoy_argentina

CENTAVO = Decimal("0.01")


def _cuenta_actual(db: Session, deuda: Deuda) -> Optional[Billetera]:
    return db.get(Billetera, deuda.billetera_id) if deuda.billetera_id is not None else None


def _cambiar_nombre(db: Session, deuda: Deuda, valor: Optional[str]) -> None:
    nombre = " ".join((valor or "").split())
    if not nombre:
        raise errores.ErrorDeuda(errores.FALTA_NOMBRE)
    if len(nombre) > 120:
        raise errores.ErrorDeuda(errores.NOMBRE_LARGO)
    if deuda.tipo == TipoDeuda.PERSONA:
        clave = clave_de_persona(nombre)
        choca = db.execute(
            select(Deuda.id).where(
                Deuda.usuario_id == deuda.usuario_id,
                Deuda.sentido == deuda.sentido,
                Deuda.tipo == TipoDeuda.PERSONA,
                Deuda.estado == EstadoDeuda.ACTIVA,
                Deuda.moneda == deuda.moneda,
                Deuda.clave_persona == clave,
                Deuda.id != deuda.id,
            )
        ).first()
        if choca is not None and deuda.estado == EstadoDeuda.ACTIVA:
            raise errores.ErrorDeuda(errores.OTRA_CON_ESE_NOMBRE)
        deuda.clave_persona = clave
    renombrar_transacciones(db, deuda, deuda.nombre, nombre)
    deuda.nombre = nombre


def _cambiar_cuenta(db: Session, deuda: Deuda, billetera_id, hoy: date) -> None:
    """Las cuotas que faltan salir (y los pagos futuros) pasan a la cuenta nueva."""
    billetera = (
        cuenta_de(db, deuda.usuario_id, billetera_id, deuda.moneda)
        if billetera_id is not None
        else None
    )
    deuda.billetera_id = billetera.id if billetera else None
    if deuda.grupo_division_id is not None:
        return
    if deuda.tipo in (TipoDeuda.PRESTAMO, TipoDeuda.ADELANTO_SUELDO):
        reprogramar(db, deuda, billetera, hoy)
        return
    for mov in deuda.movimientos:
        for tx in transacciones_de(db, mov):
            if not tx.saldo_aplicado and billetera is not None:
                tx.billetera_id = billetera.id


def _cambiar_fecha_cobro(db: Session, deuda: Deuda, fecha_cobro: date, hoy: date) -> None:
    if deuda.tipo != TipoDeuda.ADELANTO_SUELDO:
        raise errores.ErrorDeuda(errores.SOLO_ADELANTO)
    pagos = [m for m in deuda.movimientos if m.numero_cuota is not None]
    if any(m.fecha <= hoy for m in pagos) or any(
        m.nota == NOTA_CANCELACION for m in deuda.movimientos
    ):
        raise errores.ErrorDeuda(errores.ADELANTO_YA_COBRADO)
    validar_fecha_cobro(fecha_cobro, deuda.fecha_inicio)
    if fecha_cobro <= hoy:
        raise errores.ErrorDeuda(errores.COBRO_ANTES)
    deuda.fecha_primer_vencimiento = fecha_cobro
    reprogramar(db, deuda, _cuenta_actual(db, deuda), hoy)


def editar_deuda(
    db: Session, deuda: Deuda, cambios: dict[str, Any], hoy: Optional[date] = None
) -> Deuda:
    """Aplica los cambios que vinieron (solo las claves presentes)."""
    hoy = hoy or hoy_argentina()
    if set(cambios) - {"nota", "fecha_acordada", "billetera_id"}:
        frenar_si_es_de_grupo(deuda)
    if set(cambios) - {"nombre", "nota"}:
        frenar_si_es_descubierto(deuda)
    if deuda.estado != EstadoDeuda.ACTIVA and set(cambios) - {"nombre", "nota"}:
        raise errores.ErrorDeuda(errores.YA_CERRADA)
    if "nombre" in cambios:
        _cambiar_nombre(db, deuda, cambios["nombre"])
    if "nota" in cambios:
        deuda.nota = nota_limpia(cambios["nota"])
    if "fecha_acordada" in cambios:
        if deuda.tipo != TipoDeuda.PERSONA:
            raise errores.ErrorDeuda(errores.SOLO_PERSONA)
        nueva = cambios["fecha_acordada"]
        if nueva is not None and nueva < deuda.fecha_inicio:
            raise errores.ErrorDeuda(errores.ACORDADA_ANTES)
        deuda.fecha_acordada = nueva
    if cambios.get("fecha_cobro") is not None:
        _cambiar_fecha_cobro(db, deuda, cambios["fecha_cobro"], hoy)
    if "billetera_id" in cambios and cambios["billetera_id"] != deuda.billetera_id:
        _cambiar_cuenta(db, deuda, cambios["billetera_id"], hoy)
    db.flush()
    return deuda


def informar_cuota_real(db: Session, deuda: Deuda, cuota, hoy: Optional[date] = None) -> Deuda:
    """
    La cuota real de un préstamo (la del primer débito o la que dice la persona): se deduce la
    tasa y se rearman las cuotas. Los débitos automáticos que ya salieron quedan con el monto del
    plan nuevo (se mueve la diferencia de saldo).
    """
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    if deuda.tipo != TipoDeuda.PRESTAMO:
        raise errores.ErrorDeuda(errores.SOLO_PRESTAMO)
    if deuda.estado != EstadoDeuda.ACTIVA:
        raise errores.ErrorDeuda(errores.YA_CERRADA)
    real = Decimal(str(cuota)).quantize(CENTAVO)
    if real <= Decimal("0"):
        raise errores.ErrorDeuda(errores.MONTO_CERO)
    tna = tna_desde_cuota(deuda.capital, deuda.cantidad_cuotas, real)
    if tna is None:
        raise errores.ErrorDeuda(errores.CUOTA_IMPOSIBLE)
    deuda.cuota_informada = real
    deuda.tna = tna
    deuda.origen_tasa = OrigenTasaDeuda.SIN_COSTO if tna == 0 else OrigenTasaDeuda.DEDUCIDA
    reprogramar(db, deuda, _cuenta_actual(db, deuda), hoy)
    return deuda


def borrar_deuda(db: Session, deuda: Deuda) -> None:
    """Borra la deuda con todo lo anotado, devolviendo el saldo que movió en las cuentas."""
    frenar_si_es_de_grupo(deuda)
    frenar_si_es_descubierto(deuda)
    for mov in list(deuda.movimientos):
        borrar_movimiento(db, mov)
    db.delete(deuda)
    db.flush()
