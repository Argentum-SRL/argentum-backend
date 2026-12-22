"""
Detalle de una deuda (7.1 T1): cómo está hoy (del resumen único, P5), el plan de cuotas con el
estado de cada una y todo lo anotado. Solo lee.

Estado de cada cuota:
- paga: tiene pago con fecha de hoy o anterior (pagado = lo que salió).
- programada: sale sola de la cuenta en su vencimiento (débito automático futuro).
- atrasada: venció y no tiene pago (con días de atraso).
- pendiente: todavía no vence y no tiene pago anotado.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.deuda import Deuda, EstadoDeuda, MovimientoDeuda, TipoMovimientoDeuda
from app.services.deudas import errores
from app.services.deudas.atrasos import ExplicacionAtraso, explicar_atraso
from app.services.deudas.calculo import plan_de_deuda
from app.services.deudas.pagos import obtener_deuda
from app.services.deudas.programa import es_automatico
from app.services.deudas.resumen import DeudaResumen, resumir_deuda
from app.services.deudas.valor_hoy import valor_de_hoy
from app.utils.fecha import hoy_argentina


@dataclass(frozen=True)
class CuotaDetalle:
    numero: int
    fecha: Optional[date]
    total: Decimal
    capital: Decimal
    costo: Decimal
    estado: str
    pagado: Optional[Decimal]
    dias_atraso: int


@dataclass(frozen=True)
class MovimientoDetalle:
    id: UUID
    tipo: str
    fecha: date
    monto_capital: Decimal
    monto_costo: Decimal
    numero_cuota: Optional[int]
    nota: Optional[str]
    automatico: bool
    futuro: bool


@dataclass(frozen=True)
class DetalleDeuda:
    resumen: DeudaResumen
    estado: str
    billetera_id: Optional[UUID]
    entidad_id: Optional[str]
    capital: Optional[Decimal]
    cuota_informada: Optional[Decimal]
    origen_tasa: Optional[str]
    fecha_inicio: date
    fecha_primer_vencimiento: Optional[date]
    fecha_acordada: Optional[date]
    fecha_cierre: Optional[date]
    nota: Optional[str]
    cuotas: list[CuotaDetalle]
    movimientos: list[MovimientoDetalle]
    # T8a: qué significa el atraso (None si está al día) y lo que falta en pesos de hoy.
    atraso: Optional[ExplicacionAtraso] = None
    valor_hoy: Optional[Decimal] = None


def _plata(valor) -> Decimal:
    """Monto con dos decimales (igual antes y después de guardar)."""
    return Decimal(str(valor)).quantize(Decimal("0.01"))


def _valor(enum_o_texto) -> Optional[str]:
    if enum_o_texto is None:
        return None
    return enum_o_texto.value if hasattr(enum_o_texto, "value") else str(enum_o_texto)


def _cuotas(deuda: Deuda, hoy: date) -> list[CuotaDetalle]:
    pagos = {
        m.numero_cuota: m
        for m in deuda.movimientos
        if m.tipo == TipoMovimientoDeuda.PAGO and m.numero_cuota is not None
    }
    salida = []
    for cuota in plan_de_deuda(deuda):
        mov = pagos.get(cuota.numero)
        atraso = 0
        pagado = None
        if mov is not None and mov.fecha <= hoy:
            estado, pagado = "paga", _plata(mov.monto_capital + mov.monto_costo)
        elif mov is not None:
            estado = "programada"
        elif cuota.fecha_vencimiento is not None and cuota.fecha_vencimiento < hoy:
            estado, atraso = "atrasada", (hoy - cuota.fecha_vencimiento).days
        else:
            estado = "pendiente"
        salida.append(
            CuotaDetalle(
                numero=cuota.numero, fecha=cuota.fecha_vencimiento, total=cuota.total,
                capital=cuota.capital, costo=cuota.costo, estado=estado, pagado=pagado,
                dias_atraso=atraso,
            )
        )
    return salida


def deuda_del_movimiento(db: Session, usuario_id: UUID, movimiento_id: UUID) -> UUID:
    """De qué deuda es un movimiento (7.1 T7b: para abrirla desde Transacciones); 404 si no es suyo."""
    deuda_id = db.execute(
        select(MovimientoDeuda.deuda_id).where(
            MovimientoDeuda.id == movimiento_id, MovimientoDeuda.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    if deuda_id is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_MOVIMIENTO, 404)
    return deuda_id


def detalle_deuda(
    db: Session, usuario_id: UUID, deuda_id: UUID, hoy: Optional[date] = None
) -> DetalleDeuda:
    """Detalle de una deuda de la persona (activa o cerrada)."""
    hoy = hoy or hoy_argentina()
    deuda = obtener_deuda(db, usuario_id, deuda_id)
    movimientos = [
        MovimientoDetalle(
            id=m.id, tipo=_valor(m.tipo), fecha=m.fecha, monto_capital=_plata(m.monto_capital),
            monto_costo=_plata(m.monto_costo), numero_cuota=m.numero_cuota, nota=m.nota,
            automatico=es_automatico(m), futuro=m.fecha > hoy,
        )
        for m in sorted(deuda.movimientos, key=lambda m: (m.fecha, m.numero_cuota or 0))
    ]
    resumen = resumir_deuda(deuda, hoy)
    activa = deuda.estado == EstadoDeuda.ACTIVA
    return DetalleDeuda(
        resumen=resumen,
        estado=_valor(deuda.estado),
        billetera_id=deuda.billetera_id,
        entidad_id=deuda.entidad_id,
        capital=_plata(deuda.capital) if deuda.capital is not None else None,
        cuota_informada=_plata(deuda.cuota_informada) if deuda.cuota_informada is not None else None,
        origen_tasa=_valor(deuda.origen_tasa),
        fecha_inicio=deuda.fecha_inicio,
        fecha_primer_vencimiento=deuda.fecha_primer_vencimiento,
        fecha_acordada=deuda.fecha_acordada,
        fecha_cierre=deuda.fecha_cierre,
        nota=deuda.nota,
        cuotas=_cuotas(deuda, hoy),
        movimientos=movimientos,
        atraso=explicar_atraso(
            resumen.dias_atraso, resumen.situacion_bcra is not None, hoy,
            te_deben=resumen.sentido == "te_deben",
        ) if activa else None,
        valor_hoy=valor_de_hoy(db, deuda, resumen.saldo, hoy) if activa else None,
    )
