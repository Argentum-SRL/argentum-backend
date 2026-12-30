"""
Deuda vencida anterior a debito_automatico_desde que queda apartada.

Solo lectura: nunca modifica la base de datos.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy.orm import Session, joinedload

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Moneda
from app.services import calendario_tarjeta_service
from app.services.resumen_tarjeta_service import (
    _asignar_indice_resumen,
    _tabla_saldo_arrastrado_existe,
)
from app.utils.cuotas import monto_efectivo_cuota


@dataclass(frozen=True)
class VencidoSinPagar:
    """Resumen ya vencido que quedó con deuda sin pagar."""

    vencimiento: date
    moneda: Moneda
    monto: Decimal


@dataclass
class Vencidos:
    """Resúmenes vencidos sin pagar junto con sus cuotas y saldos apartados."""

    lista: list[VencidoSinPagar]
    cuotas: set[UUID]
    saldos: dict[UUID, Decimal]


def _moneda_texto(moneda: Moneda | str) -> str:
    return moneda.value if hasattr(moneda, "value") else str(moneda)


def vencidos_sin_pagar(
    db: Session,
    tarjeta: TarjetaCredito,
    moneda: Moneda,
    antes_de: date,
) -> Vencidos:
    """
    Calcula los resúmenes de una moneda con vencimiento estricto anterior a antes_de
    que quedaron con deuda sin pagar, del más viejo al más nuevo.
    """
    moneda_enum = moneda if isinstance(moneda, Moneda) else Moneda(moneda)
    moneda_str = _moneda_texto(moneda_enum)
    tarjeta_moneda_str = _moneda_texto(tarjeta.moneda)

    cuotas_raw = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(joinedload(Cuota.grupo))
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Cuota.pagada == False,
        )
        .all()
    )
    cuotas_moneda: list[Cuota] = []
    for c in cuotas_raw:
        c_mon = (
            _moneda_texto(c.grupo.moneda)
            if (c.grupo is not None and c.grupo.moneda is not None)
            else tarjeta_moneda_str
        )
        if c_mon == moneda_str:
            cuotas_moneda.append(c)

    if _tabla_saldo_arrastrado_existe(db):
        saldos_moneda = (
            db.query(SaldoArrastradoTarjeta)
            .filter(
                SaldoArrastradoTarjeta.tarjeta_id == tarjeta.id,
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
                SaldoArrastradoTarjeta.moneda == moneda_enum,
            )
            .all()
        )
    else:
        saldos_moneda = []

    if not cuotas_moneda and not saldos_moneda:
        return Vencidos(lista=[], cuotas=set(), saldos={})

    fechas = [c.fecha_vencimiento for c in cuotas_moneda] + [
        s.fecha_vencimiento_resumen for s in saldos_moneda
    ]
    min_f = min(fechas)
    max_f = max(max(fechas), antes_de)
    desde_cal = date(min_f.year, min_f.month, 1) - relativedelta(months=2)
    hasta_cal = date(max_f.year, max_f.month, 1) + relativedelta(months=2)
    lista_resumenes = calendario_tarjeta_service.resumenes(tarjeta, desde_cal, hasta_cal)
    if not lista_resumenes:
        return Vencidos(lista=[], cuotas=set(), saldos={})

    por_resumen: dict[int, tuple[list[Cuota], list[SaldoArrastradoTarjeta]]] = {}
    for c in cuotas_moneda:
        idx = _asignar_indice_resumen(c.fecha_vencimiento, lista_resumenes)
        if lista_resumenes[idx][1] < antes_de:
            por_resumen.setdefault(idx, ([], []))[0].append(c)

    for s in saldos_moneda:
        idx = _asignar_indice_resumen(s.fecha_vencimiento_resumen, lista_resumenes)
        if lista_resumenes[idx][1] < antes_de:
            por_resumen.setdefault(idx, ([], []))[1].append(s)

    if not por_resumen:
        return Vencidos(lista=[], cuotas=set(), saldos={})

    lista: list[VencidoSinPagar] = []
    cuotas_apartadas: set[UUID] = set()
    saldos_apartados: dict[UUID, Decimal] = {}

    acumulado = Decimal("0")
    cuotas_acum: set[UUID] = set()
    saldos_acum: dict[UUID, Decimal] = {}

    indices_ordenados = sorted(por_resumen.keys(), key=lambda i: (lista_resumenes[i][1], i))
    for idx in indices_ordenados:
        cuotas_r, saldos_r = por_resumen[idx]
        venc = lista_resumenes[idx][1]

        for c in cuotas_r:
            acumulado += monto_efectivo_cuota(c)
            cuotas_acum.add(c.id)
        for s in saldos_r:
            restante = Decimal(str(s.monto_restante))
            acumulado += restante
            saldos_acum[s.id] = restante

        if acumulado > Decimal("0"):
            lista.append(
                VencidoSinPagar(
                    vencimiento=venc,
                    moneda=moneda_enum,
                    monto=acumulado,
                )
            )
            cuotas_apartadas.update(cuotas_acum)
            saldos_apartados.update(saldos_acum)
            acumulado = Decimal("0")
            cuotas_acum = set()
            saldos_acum = {}

    return Vencidos(lista=lista, cuotas=cuotas_apartadas, saldos=saldos_apartados)


def deuda_apartada(db: Session, tarjeta_id: UUID | None) -> Vencidos:
    """
    Devuelve la deuda vencida anterior a debito_automatico_desde en pesos y dólares.
    Vale también si el débito automático ya fue apagado.
    """
    if tarjeta_id is None:
        return Vencidos(lista=[], cuotas=set(), saldos={})
    tarjeta = db.get(TarjetaCredito, tarjeta_id)
    if tarjeta is None or tarjeta.debito_automatico_desde is None:
        return Vencidos(lista=[], cuotas=set(), saldos={})

    desde = tarjeta.debito_automatico_desde
    ars = vencidos_sin_pagar(db, tarjeta, Moneda.ARS, desde)
    usd = vencidos_sin_pagar(db, tarjeta, Moneda.USD, desde)
    return Vencidos(
        lista=ars.lista + usd.lista,
        cuotas=ars.cuotas | usd.cuotas,
        saldos={**ars.saldos, **usd.saldos},
    )


def sigue_apartada(db: Session, apartada: Vencidos) -> set[UUID]:
    """
    Devuelve los IDs de cuotas de apartada que siguen impagas y de saldos que siguen
    ACTIVO con el mismo monto_restante que tenían antes de deshacer pagos.
    """
    resultado: set[UUID] = set()
    if apartada.cuotas:
        filas_c = (
            db.query(Cuota.id)
            .filter(
                Cuota.id.in_(apartada.cuotas),
                Cuota.pagada == False,
            )
            .all()
        )
        resultado.update(fila[0] for fila in filas_c)

    if apartada.saldos and _tabla_saldo_arrastrado_existe(db):
        filas_s = (
            db.query(SaldoArrastradoTarjeta.id, SaldoArrastradoTarjeta.monto_restante)
            .filter(
                SaldoArrastradoTarjeta.id.in_(apartada.saldos.keys()),
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
            )
            .all()
        )
        for s_id, monto_rest in filas_s:
            if Decimal(str(monto_rest)) == apartada.saldos[s_id]:
                resultado.add(s_id)

    return resultado
