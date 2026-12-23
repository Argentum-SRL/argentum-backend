"""
Lo que le deben a la persona (7.1 T2, Te deben).

- Prestar: sale plata de una cuenta (no es gasto) y queda Te deben. Un solo saldo por persona y
  moneda (Splitwise): si ya te debía, crece la misma deuda. Puede tener fecha para devolver.
- Repartir un gasto (gasto compartido): pagaste por varios; solo tu parte queda como gasto (el
  gasto baja a tu parte) y la de cada persona sale de la misma cuenta como prestado y suma a su
  saldo. Un préstamo directo y un gasto compartido van al mismo saldo por persona.
- El cobro desde "¿Qué es esta plata?" está en cobros.py.
- Devoluciones mayores o menores a lo anotado no se frenan (P1): el saldo puede quedar negativo.
La devolución anotada desde Deudas (pagos.registrar_pago) y el perdón (perdon.py) sirven para
los dos lados.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import (
    ROL_PRESTADO,
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.transaccion import EstadoVerificacionTransaccion, Transaccion
from app.models.usuario import Moneda, Usuario
from app.schemas.transaccion import TransaccionUpdate
from app.services.definiciones_service import (
    Naturaleza,
    cond_espejo_de,
    es_billetera_de_inversion,
    naturaleza,
)
from app.services.deudas import errores
from app.services.deudas.altas import nota_limpia
from app.services.deudas.nombres import clave_de_persona
from app.services.deudas.vinculos import CERO, agregar_transaccion, cuenta_de
from app.utils.fecha import hoy_argentina

CENTAVO = Decimal("0.01")
PERSONAS_MAXIMAS = 20
NOTA_GASTO_COMPARTIDO = "Gasto compartido"


@dataclass(frozen=True)
class ParteGasto:
    """Una persona de un gasto compartido; sin monto, se reparte en partes iguales."""

    nombre: str
    monto: Optional[Decimal] = None


@dataclass(frozen=True)
class Reparto:
    """Cómo quedó un gasto compartido: tu parte y la deuda de cada persona."""

    transaccion_id: UUID
    mi_parte: Decimal
    deudas: tuple[UUID, ...]


def valor_de(enum_o_texto) -> str:
    return enum_o_texto.value if hasattr(enum_o_texto, "value") else str(enum_o_texto)


def _monto(valor) -> Decimal:
    monto = Decimal(str(valor)).quantize(CENTAVO)
    if monto <= CERO:
        raise errores.ErrorDeuda(errores.MONTO_CERO)
    return monto


def nombre_limpio(valor: Optional[str]) -> str:
    nombre = " ".join((valor or "").split())
    if not nombre:
        raise errores.ErrorDeuda(errores.FALTA_NOMBRE)
    if len(nombre) > 120:
        raise errores.ErrorDeuda(errores.NOMBRE_LARGO)
    return nombre


def deuda_activa_con(
    db: Session, usuario_id: UUID, sentido: SentidoDeuda, moneda, clave: str
) -> Optional[Deuda]:
    """La deuda activa con esa persona, de ese lado y en esa moneda (hay una como mucho)."""
    return db.execute(
        select(Deuda).where(
            Deuda.usuario_id == usuario_id,
            Deuda.sentido == sentido,
            Deuda.tipo == TipoDeuda.PERSONA,
            Deuda.estado == EstadoDeuda.ACTIVA,
            Deuda.moneda == moneda,
            Deuda.clave_persona == clave,
        )
    ).scalar_one_or_none()


def deuda_te_debe(
    db: Session, usuario_id: UUID, nombre: str, moneda, fecha: date,
    billetera_id: Optional[UUID], fecha_acordada: Optional[date] = None, nota: Optional[str] = None,
) -> Deuda:
    """La deuda de Te deben con esa persona: la que ya hay o una nueva."""
    clave = clave_de_persona(nombre)
    deuda = deuda_activa_con(db, usuario_id, SentidoDeuda.TE_DEBEN, moneda, clave)
    if deuda is None:
        deuda = Deuda(
            usuario_id=usuario_id, sentido=SentidoDeuda.TE_DEBEN, tipo=TipoDeuda.PERSONA,
            estado=EstadoDeuda.ACTIVA, nombre=nombre, clave_persona=clave, moneda=moneda,
            billetera_id=billetera_id, fecha_inicio=fecha, fecha_acordada=fecha_acordada,
            nota=nota,
        )
        db.add(deuda)
        db.flush()
        return deuda
    if fecha_acordada is not None:
        deuda.fecha_acordada = fecha_acordada
    if billetera_id is not None and deuda.billetera_id is None:
        deuda.billetera_id = billetera_id
    return deuda


def anotar_alta(
    db: Session, deuda: Deuda, monto: Decimal, fecha: date, nota: Optional[str]
) -> MovimientoDeuda:
    """Lo que te deben crece: movimiento de alta (sin transacción)."""
    mov = MovimientoDeuda(
        deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.ALTA,
        monto_capital=monto, fecha=fecha, nota=nota,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()
    return mov


def prestar(
    db: Session,
    usuario: Usuario,
    *,
    nombre: str,
    monto,
    moneda: Moneda = Moneda.ARS,
    billetera_id: Optional[UUID] = None,
    fecha: Optional[date] = None,
    fecha_acordada: Optional[date] = None,
    nota: Optional[str] = None,
    hoy: Optional[date] = None,
) -> Deuda:
    """
    Le prestaste plata a una persona: sale de la cuenta (no es gasto) y queda Te deben. Si ya
    te debía en esa moneda, crece la misma deuda.
    """
    hoy = hoy or hoy_argentina()
    nombre = nombre_limpio(nombre)
    capital = _monto(monto)
    fecha = fecha or hoy
    if fecha > hoy:
        raise errores.ErrorDeuda(errores.FECHA_PRESTADO_FUTURA)
    if fecha_acordada is not None and fecha_acordada < fecha:
        raise errores.ErrorDeuda(errores.ACORDADA_ANTES)
    billetera = cuenta_de(db, usuario.id, billetera_id, moneda) if billetera_id is not None else None
    deuda = deuda_te_debe(
        db, usuario.id, nombre, moneda, fecha, billetera.id if billetera else None,
        fecha_acordada, nota_limpia(nota),
    )
    mov = anotar_alta(db, deuda, capital, fecha, None)
    if billetera is not None:
        agregar_transaccion(
            db, deuda, mov, billetera, ROL_PRESTADO, capital, fecha,
            f"Le prestaste a {deuda.nombre}", hoy,
        )
    db.flush()
    return deuda


def transaccion_de(db: Session, usuario_id: UUID, transaccion_id: UUID) -> Transaccion:
    tx = db.execute(
        select(Transaccion).where(
            Transaccion.id == transaccion_id, Transaccion.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    if tx is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_MOVIMIENTO_CUENTA, 404)
    return tx


def confirmada(tx: Transaccion) -> bool:
    estado = tx.estado_verificacion
    return estado is None or valor_de(estado) == EstadoVerificacionTransaccion.CONFIRMADA.value


def gasto_repartible(db: Session, tx: Transaccion) -> None:
    """
    Un gasto común pagado desde una billetera: naturaleza egreso (no cuotas, resumen, meta,
    suscripción ni espejo), sin deuda, sin grupo, confirmado y sin reintegros.
    """
    if tx.anotacion_division_id is not None:
        raise errores.ErrorDeuda(errores.NO_SE_REPARTE)
    if tx.tarjeta_id is not None:
        raise errores.ErrorDeuda(errores.GASTO_CON_TARJETA)
    billetera = db.get(Billetera, tx.billetera_id)
    tiene_espejo = (
        bool(tx.espejos_reintegro)
        or db.execute(
            select(Transaccion.id).where(cond_espejo_de(tx.id)).limit(1)
        ).first()
        is not None
    )
    if (
        naturaleza(tx) != Naturaleza.EGRESO
        or tx.movimiento_deuda_id is not None
        or not confirmada(tx)
        or billetera is None
        or es_billetera_de_inversion(billetera)
        or tiene_espejo
    ):
        raise errores.ErrorDeuda(errores.NO_SE_REPARTE)


def partes_del_gasto(total: Decimal, partes: list[ParteGasto]) -> tuple[Decimal, list[Decimal]]:
    """
    Tu parte y la de cada persona. Sin montos, partes iguales entre las personas y vos (los
    centavos que sobran quedan en tu parte). Con montos, tu parte es lo que queda.
    """
    if not partes:
        raise errores.ErrorDeuda(errores.FALTAN_PERSONAS)
    if len(partes) > PERSONAS_MAXIMAS:
        raise errores.ErrorDeuda(errores.DEMASIADAS_PERSONAS)
    con_monto = [p.monto is not None for p in partes]
    if any(con_monto) and not all(con_monto):
        raise errores.ErrorDeuda(errores.MONTOS_INCOMPLETOS)
    if all(con_monto):
        montos = [_monto(p.monto) for p in partes]
    else:
        cada = (total / (len(partes) + 1)).quantize(CENTAVO, rounding=ROUND_DOWN)
        montos = [cada] * len(partes)
    mia = total - sum(montos, CERO)
    if mia <= CERO:
        raise errores.ErrorDeuda(errores.PARTE_PROPIA)
    return mia, montos


def nombres_del_reparto(partes: list[ParteGasto]) -> list[str]:
    """Los nombres prolijos de las personas del gasto; ninguna puede estar dos veces."""
    nombres = [nombre_limpio(p.nombre) for p in partes]
    if len({clave_de_persona(n) for n in nombres}) != len(nombres):
        raise errores.ErrorDeuda(errores.PERSONA_REPETIDA)
    return nombres


def vista_del_reparto(total, partes: list[ParteGasto]) -> tuple[Decimal, list[Decimal]]:
    """Cómo quedaría el gasto repartido, con los mismos controles que al guardar. Solo calcula."""
    nombres_del_reparto(partes)
    return partes_del_gasto(_monto(total), partes)


def repartir_gasto(
    db: Session,
    usuario: Usuario,
    transaccion_id: UUID,
    partes: list[ParteGasto],
    hoy: Optional[date] = None,
) -> Reparto:
    """
    Gasto compartido: el gasto queda en tu parte (cambia como cualquier gasto, con su saldo y
    presupuesto) y la parte de cada persona sale de la misma cuenta, el mismo día, como
    prestado: no es gasto y suma a lo que te debe.
    """
    from app.services.transaccion_service import actualizar_transaccion

    hoy = hoy or hoy_argentina()
    tx = transaccion_de(db, usuario.id, transaccion_id)
    gasto_repartible(db, tx)
    nombres = nombres_del_reparto(partes)
    total = Decimal(str(tx.monto)).quantize(CENTAVO)
    mia, montos = partes_del_gasto(total, partes)

    actualizar_transaccion(db, usuario.id, tx.id, TransaccionUpdate(monto=mia), commit=False)
    billetera = db.get(Billetera, tx.billetera_id)
    descripcion = (tx.descripcion or "").strip() or "gasto"
    nota = f"{NOTA_GASTO_COMPARTIDO}: {descripcion}"[:300]
    ids = []
    for nombre, monto in zip(nombres, montos):
        deuda = deuda_te_debe(db, usuario.id, nombre, tx.moneda, tx.fecha, billetera.id)
        mov = anotar_alta(db, deuda, monto, tx.fecha, nota)
        agregar_transaccion(
            db, deuda, mov, billetera, ROL_PRESTADO, monto, tx.fecha,
            f"Parte de {deuda.nombre}: {descripcion}", hoy,
        )
        ids.append(deuda.id)
    db.flush()
    return Reparto(transaccion_id=tx.id, mi_parte=mia, deudas=tuple(ids))
