"""
Resumen único de deudas (7.1 T0). Es la única fuente de todo número de deudas (P5): Inicio,
fin de mes, ¿me lo puedo permitir?, compromisos, Análisis, recordatorios y WhatsApp lo leen
de acá (app.services.deudas.resumen_deudas) y nunca recalculan por su cuenta.

Reglas (base de conocimiento, sección F):
- Solo deudas activas. Lo que se debe o se cobra sale de lo anotado: altas suman, pagos y
  perdón restan, y solo cuenta lo que tiene fecha de hoy o anterior. El saldo puede quedar
  negativo si devolvieron más de lo anotado (P1): se muestra, no se corrige.
- Préstamo y adelanto: plan de cuotas (calculo.py). Una cuota está paga si hay un pago con su
  número; las que vencieron antes de hoy sin pago están atrasadas. Si ya no queda nada por
  devolver, no queda ninguna cuota pendiente y la deuda ya terminó: no aparece (T1).
- Persona: sin interés. Si quedaron en una fecha y falta plata, esa fecha es el próximo pago
  (o el atraso, si ya pasó). Las personas no van a la Central de Deudores.
- Totales por moneda, sin convertir (P8). Lo que te deben no es plata disponible (P4): este
  resumen lo informa aparte y no lo suma a nada.
- Descubierto (T3): no tiene movimientos. Lo que se debe es lo usado, el saldo negativo de su
  billetera hoy (descubierto.usado_de), con el costo estimado de un mes. Sin nada usado, no
  aparece. Ese negativo ya está en el saldo de la billetera: quien sume plata disponible no lo
  tiene que restar otra vez.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.deuda import (
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    OrigenTasaDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.services.deudas.calculo import (
    CuotaPlan,
    costo_descubierto_mensual,
    plan_de_deuda,
    situacion_central_deudores,
)
from app.services.deudas.descubierto import usado_de
from app.utils.fecha import hoy_argentina

CERO = Decimal("0.00")
HORIZONTE_DIAS = 30
# Deudas con entidades: las que informa el banco o la billetera a la Central de Deudores.
_TIPOS_CON_ENTIDAD = (TipoDeuda.PRESTAMO, TipoDeuda.ADELANTO_SUELDO, TipoDeuda.DESCUBIERTO)


@dataclass(frozen=True)
class PagoPendiente:
    """Un pago o cobro que falta: una cuota o lo que quedó en devolver una persona."""

    deuda_id: UUID
    nombre: str
    sentido: str
    tipo: str
    moneda: str
    numero_cuota: Optional[int]
    fecha: date
    monto: Decimal
    es_estimado: bool
    atrasado: bool
    dias_atraso: int
    # T4: la cuenta de la que sale o a la que entra (None si la deuda no tiene cuenta).
    billetera_id: Optional[UUID] = None
    billetera_nombre: Optional[str] = None
    grupo_id: Optional[UUID] = None


@dataclass(frozen=True)
class DeudaResumen:
    """Cómo está una deuda hoy, según lo anotado."""

    id: UUID
    sentido: str
    tipo: str
    nombre: str
    moneda: str
    saldo: Decimal
    falta_pagar: Optional[Decimal]
    cantidad_cuotas: Optional[int]
    cuotas_pagas: int
    proximo: Optional[PagoPendiente]
    cuotas_atrasadas: int
    dias_atraso: int
    situacion_bcra: Optional[int]
    es_estimado: bool
    tna: Optional[Decimal]
    pendientes: tuple[PagoPendiente, ...] = field(default_factory=tuple)
    # Descubierto (T3): costo estimado de un mes con lo usado hoy (None en las demás o sin tasa).
    costo_mensual: Optional[Decimal] = None
    grupo_id: Optional[UUID] = None


@dataclass(frozen=True)
class ResumenDeudas:
    """Todo lo que la persona debe y le deben, con los pagos que vienen."""

    hoy: date
    debes: list[DeudaResumen]
    te_deben: list[DeudaResumen]
    total_debes: dict[str, Decimal]
    total_te_deben: dict[str, Decimal]
    pagos_proximos: list[PagoPendiente]
    con_atraso: int


def _valor(enum_o_texto) -> str:
    """Texto de un enum o de una cadena."""
    return enum_o_texto.value if hasattr(enum_o_texto, "value") else str(enum_o_texto)


def _saldo(movimientos: list[MovimientoDeuda], hoy: date) -> Decimal:
    """Altas menos pagos y perdón (solo lo que tiene fecha de hoy o anterior)."""
    saldo = CERO
    for mov in movimientos:
        if mov.fecha > hoy:
            continue
        if mov.tipo == TipoMovimientoDeuda.ALTA:
            saldo += mov.monto_capital
        else:
            saldo -= mov.monto_capital
    return saldo


def _cuotas_pagas(movimientos: list[MovimientoDeuda], hoy: date) -> set[int]:
    """Números de cuota con un pago anotado (de hoy o antes)."""
    return {
        mov.numero_cuota
        for mov in movimientos
        if mov.tipo == TipoMovimientoDeuda.PAGO
        and mov.numero_cuota is not None
        and mov.fecha <= hoy
    }


def _plan(deuda: Deuda) -> list[CuotaPlan]:
    """Plan de cuotas de un préstamo o adelanto; vacío si le faltan datos."""
    return plan_de_deuda(deuda)


def _lado_y_saldo(deuda: Deuda, saldo_raw: Decimal) -> tuple[str, Decimal]:
    """Decide el lado y el saldo visible: en un grupo, negativo va a debes con valor absoluto."""
    if deuda.grupo_division_id is None:
        return _valor(deuda.sentido), saldo_raw
    if saldo_raw < CERO:
        return SentidoDeuda.DEBES.value, -saldo_raw
    return SentidoDeuda.TE_DEBEN.value, saldo_raw


def _pendiente(
    deuda: Deuda,
    numero: Optional[int],
    fecha: date,
    monto: Decimal,
    estimado: bool,
    hoy: date,
    sentido: Optional[str] = None,
) -> PagoPendiente:
    """Arma un pago pendiente con su atraso (vencido = fecha anterior a hoy)."""
    atraso = max((hoy - fecha).days, 0)
    cuenta = deuda.billetera
    return PagoPendiente(
        deuda_id=deuda.id,
        nombre=deuda.nombre,
        sentido=sentido if sentido is not None else _valor(deuda.sentido),
        tipo=_valor(deuda.tipo),
        moneda=_valor(deuda.moneda),
        numero_cuota=numero,
        fecha=fecha,
        monto=monto,
        es_estimado=estimado,
        atrasado=atraso > 0,
        dias_atraso=atraso,
        billetera_id=cuenta.id if cuenta is not None else None,
        billetera_nombre=cuenta.nombre_visible if cuenta is not None else None,
        grupo_id=deuda.grupo_division_id,
    )


def _resumir(deuda: Deuda, hoy: date) -> DeudaResumen:
    """Resumen de una deuda activa."""
    if deuda.tipo == TipoDeuda.DESCUBIERTO:
        return _resumir_descubierto(deuda)
    movimientos = list(deuda.movimientos)
    sentido, saldo = _lado_y_saldo(deuda, _saldo(movimientos, hoy))
    plan = _plan(deuda)
    estimado = deuda.origen_tasa in (None, OrigenTasaDeuda.ESTIMADA) and bool(plan)
    pendientes: list[PagoPendiente] = []
    pagas = _cuotas_pagas(movimientos, hoy)

    if plan and saldo > CERO:
        for cuota in plan:
            if cuota.numero in pagas or cuota.fecha_vencimiento is None:
                continue
            pendientes.append(
                _pendiente(
                    deuda, cuota.numero, cuota.fecha_vencimiento, cuota.total, estimado, hoy,
                    sentido=sentido,
                )
            )
    elif not plan and deuda.fecha_acordada is not None and saldo > CERO:
        pendientes.append(
            _pendiente(deuda, None, deuda.fecha_acordada, saldo, False, hoy, sentido=sentido)
        )

    atrasadas = [p for p in pendientes if p.atrasado]
    dias_atraso = max((p.dias_atraso for p in atrasadas), default=0)
    con_entidad = sentido == SentidoDeuda.DEBES.value and deuda.tipo in _TIPOS_CON_ENTIDAD
    return DeudaResumen(
        id=deuda.id,
        sentido=sentido,
        tipo=_valor(deuda.tipo),
        nombre=deuda.nombre,
        moneda=_valor(deuda.moneda),
        saldo=saldo,
        falta_pagar=sum((p.monto for p in pendientes), CERO) if plan else None,
        cantidad_cuotas=len(plan) if plan else None,
        cuotas_pagas=len(pagas),
        proximo=pendientes[0] if pendientes else None,
        cuotas_atrasadas=len(atrasadas),
        dias_atraso=dias_atraso,
        situacion_bcra=situacion_central_deudores(dias_atraso) if con_entidad else None,
        es_estimado=estimado,
        tna=deuda.tna,
        pendientes=tuple(pendientes),
        grupo_id=deuda.grupo_division_id,
    )


def _resumir_descubierto(deuda: Deuda) -> DeudaResumen:
    """Descubierto: lo usado es el negativo de su billetera hoy; sin cuotas ni atraso."""
    usado = usado_de(deuda.billetera)
    return DeudaResumen(
        id=deuda.id,
        sentido=_valor(deuda.sentido),
        tipo=_valor(deuda.tipo),
        nombre=deuda.nombre,
        moneda=_valor(deuda.moneda),
        saldo=usado,
        falta_pagar=None,
        cantidad_cuotas=None,
        cuotas_pagas=0,
        proximo=None,
        cuotas_atrasadas=0,
        dias_atraso=0,
        situacion_bcra=situacion_central_deudores(0),
        es_estimado=True,
        tna=deuda.tna,
        costo_mensual=costo_descubierto_mensual(usado, deuda.tna),
    )


def resumir_deuda(deuda: Deuda, hoy: date) -> DeudaResumen:
    """Resumen de una sola deuda (para el detalle; uso interno del paquete)."""
    return _resumir(deuda, hoy)


def terminada(res: DeudaResumen) -> bool:
    """
    Un préstamo o adelanto con todas las cuotas pagas y nada por devolver ya terminó (T1): no
    aparece en Debés aunque su estado siga activo. Una persona nunca termina sola (P1). Un
    descubierto sin nada usado tampoco aparece (T3), ni un grupo con saldo en cero (7.14 D2).
    """
    if res.grupo_id is not None:
        return res.saldo == CERO
    if res.tipo == TipoDeuda.DESCUBIERTO.value:
        return res.saldo <= CERO
    return (
        res.cantidad_cuotas is not None
        and not res.pendientes
        and res.saldo <= CERO
    )


def resumen_deudas(
    db: Session,
    usuario_id: UUID,
    hoy: Optional[date] = None,
    horizonte_dias: int = HORIZONTE_DIAS,
) -> ResumenDeudas:
    """
    Resumen único de las deudas activas de la persona: lo que debe y le deben (por moneda),
    los pagos y cobros que vencen hasta `horizonte_dias` desde hoy (con los atrasados) y
    cuántas deudas tienen algo atrasado. Solo lee la base.
    """
    ref_hoy = hoy or hoy_argentina()
    deudas = db.execute(
        select(Deuda)
        .where(Deuda.usuario_id == usuario_id, Deuda.estado == EstadoDeuda.ACTIVA)
        .options(selectinload(Deuda.movimientos), selectinload(Deuda.billetera))
        .order_by(Deuda.fecha_inicio, Deuda.fecha_creacion)
    ).scalars().all()

    debes: list[DeudaResumen] = []
    te_deben: list[DeudaResumen] = []
    total_debes: dict[str, Decimal] = defaultdict(lambda: CERO)
    total_te_deben: dict[str, Decimal] = defaultdict(lambda: CERO)
    proximos: list[PagoPendiente] = []
    limite = ref_hoy + timedelta(days=horizonte_dias)

    for deuda in deudas:
        res = _resumir(deuda, ref_hoy)
        if terminada(res):
            continue
        if res.sentido == SentidoDeuda.DEBES.value:
            debes.append(res)
            total_debes[res.moneda] += max(res.saldo, CERO)
        else:
            te_deben.append(res)
            total_te_deben[res.moneda] += max(res.saldo, CERO)
        proximos.extend(p for p in res.pendientes if p.fecha <= limite)

    proximos.sort(key=lambda p: (p.fecha, p.nombre, p.numero_cuota or 0))
    return ResumenDeudas(
        hoy=ref_hoy,
        debes=debes,
        te_deben=te_deben,
        total_debes=dict(total_debes),
        total_te_deben=dict(total_te_deben),
        pagos_proximos=proximos,
        con_atraso=sum(1 for r in debes + te_deben if r.cuotas_atrasadas > 0),
    )
