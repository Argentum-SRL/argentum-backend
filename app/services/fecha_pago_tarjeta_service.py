"""
Fecha contable de las compras pagadas en un resumen de tarjeta de crédito.

Una compra cuenta el día que vence el resumen, o el día en que ese resumen termina de
pagarse entero si es antes. Un pago en parte no adelanta nada.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session, joinedload, object_session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services.resumen_tarjeta_service import (
    _tabla_saldo_arrastrado_existe,
    es_del_mismo_resumen,
)
from app.utils.cuotas import monto_efectivo_cuota


@dataclass
class _DatosResumenes:
    """Datos precargados para calcular fechas contables sin consultas por cuota."""

    tarjetas: dict[UUID, TarjetaCredito]
    cuotas_por_tarjeta: dict[UUID, list[Cuota]]
    cuotas_por_pago: dict[UUID, list[Cuota]]
    pagos_por_id: dict[UUID, Transaccion]
    saldos_por_origen: dict[UUID, list[SaldoArrastradoTarjeta]]
    pagos_de_saldo: dict[UUID, list[tuple[PagoSaldoArrastrado, Transaccion]]]


def _clave_dt(dt: datetime | None) -> datetime:
    """Normaliza una fecha y hora para ordenar sin mezclar naive y aware."""
    if dt is None:
        return datetime.min
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _moneda_cuota(cuota: Cuota, tarjeta: TarjetaCredito) -> Moneda:
    """Moneda efectiva de la cuota (la del grupo o, si falta, la de la tarjeta)."""
    if cuota.grupo is not None and cuota.grupo.moneda is not None:
        return cuota.grupo.moneda
    return tarjeta.moneda


def _es_posterior(tarjeta: TarjetaCredito, fecha: date, ref: date) -> bool:
    """Indica si fecha corresponde a un resumen estrictamente posterior a ref."""
    return fecha > ref and not es_del_mismo_resumen(tarjeta, fecha, ref)


def _es_hasta(tarjeta: TarjetaCredito, fecha: date, limite: date) -> bool:
    """Indica si fecha pertenece al resumen de limite o a uno anterior."""
    return fecha <= limite or es_del_mismo_resumen(tarjeta, fecha, limite)


def _restaurar_fecha_hija(cuota: Cuota) -> None:
    """Devuelve la fecha contable de la transacción hija al vencimiento de la cuota."""
    tx_hija = getattr(cuota, "transaccion", None)
    if (
        tx_hija is not None
        and isinstance(cuota.fecha_vencimiento, date)
        and getattr(tx_hija, "fecha", None) != cuota.fecha_vencimiento
    ):
        tx_hija.fecha = cuota.fecha_vencimiento


def fechar_cuota_pagada(cuota: Cuota, fecha_pago: date | None) -> bool:
    """
    Si el pago es anterior al vencimiento, adelanta la fecha contable de la hija; nunca a antes de la
    compra (el pago pudo cargarse con una fecha anterior). True si la adelantó. No avisa nada.
    """
    tx_hija = getattr(cuota, "transaccion", None)
    fecha_hija = getattr(tx_hija, "fecha", None)
    if not isinstance(fecha_hija, date) or not isinstance(fecha_pago, date):
        return False
    compra = getattr(getattr(cuota, "grupo", None), "transaccion_padre", None)
    if isinstance(compra, Transaccion) and compra.reintegro_de_id is not None:
        # Un reintegro cuenta con su compra, no con el día que llegó
        compra = object_session(compra).get(Transaccion, compra.reintegro_de_id)
    fecha_compra = getattr(compra, "fecha", None)
    if isinstance(fecha_compra, date):
        fecha_pago = max(fecha_pago, fecha_compra)
    if fecha_hija <= fecha_pago:
        return False
    tx_hija.fecha = fecha_pago
    return True


def pagos_en_parte_de_resumenes(db: Session, cuotas: list[Cuota]) -> set[UUID]:
    """
    Devuelve los pagos que originaron un saldo y pagaron cuotas del mismo resumen
    (misma tarjeta, misma moneda del grupo y mismo período) que alguna de las cuotas dadas.
    """
    if not cuotas or not _tabla_saldo_arrastrado_existe(db):
        return set()

    objetivos_por_tarjeta: dict[UUID, set[tuple[Moneda | None, date]]] = {}
    for c in cuotas:
        grupo = getattr(c, "grupo", None)
        if grupo is None or grupo.tarjeta_id is None:
            continue
        objetivos_por_tarjeta.setdefault(grupo.tarjeta_id, set()).add(
            (grupo.moneda, c.fecha_vencimiento)
        )
    if not objetivos_por_tarjeta:
        return set()

    tarjeta_ids = set(objetivos_por_tarjeta.keys())
    origenes_con_saldo = {
        fila[0]
        for fila in db.query(SaldoArrastradoTarjeta.transaccion_origen_id)
        .filter(SaldoArrastradoTarjeta.tarjeta_id.in_(tarjeta_ids))
        .all()
    }
    if not origenes_con_saldo:
        return set()

    tarjetas = {
        t.id: t
        for t in db.query(TarjetaCredito)
        .filter(TarjetaCredito.id.in_(tarjeta_ids))
        .all()
    }
    candidatas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(joinedload(Cuota.grupo))
        .filter(
            GrupoCuotas.tarjeta_id.in_(tarjeta_ids),
            Cuota.transaccion_pago_id.in_(origenes_con_saldo),
        )
        .all()
    )

    resultado: set[UUID] = set()
    for c in candidatas:
        t_id = c.grupo.tarjeta_id
        tarjeta = tarjetas.get(t_id)
        if tarjeta is None or c.transaccion_pago_id is None:
            continue
        moneda_c = _moneda_cuota(c, tarjeta)
        for moneda_obj, venc_obj in objetivos_por_tarjeta[t_id]:
            mon_ref = moneda_obj if moneda_obj is not None else tarjeta.moneda
            if moneda_c == mon_ref and es_del_mismo_resumen(tarjeta, c.fecha_vencimiento, venc_obj):
                resultado.add(c.transaccion_pago_id)
                break
    return resultado


def pagos_en_parte_relacionados(db: Session, pagos_ids: set[UUID]) -> set[UUID]:
    """
    Encuentra los pagos en parte que dependen de pagos_ids:
    (i) orígenes de saldos que esos pagos bajaron (transitivamente);
    (ii) pagos con saldo que pagaron cuotas del mismo resumen que alguna cuota de pagos_ids.
    """
    if not pagos_ids or not _tabla_saldo_arrastrado_existe(db):
        return set()

    conjunto = set(pagos_ids)
    while True:
        origenes = (
            db.query(SaldoArrastradoTarjeta.transaccion_origen_id)
            .join(
                PagoSaldoArrastrado,
                PagoSaldoArrastrado.saldo_arrastrado_id == SaldoArrastradoTarjeta.id,
            )
            .filter(PagoSaldoArrastrado.transaccion_pago_id.in_(conjunto))
            .all()
        )
        nuevos = {fila[0] for fila in origenes} - conjunto
        if not nuevos:
            break
        conjunto.update(nuevos)

    cuotas_pedidos = (
        db.query(Cuota)
        .options(joinedload(Cuota.grupo))
        .filter(Cuota.transaccion_pago_id.in_(pagos_ids))
        .all()
    )
    conjunto.update(pagos_en_parte_de_resumenes(db, cuotas_pedidos))
    return conjunto - set(pagos_ids)


def _cargar_datos_resumenes(
    db: Session,
    conjunto: set[UUID],
    cuotas_conjunto: list[Cuota],
) -> _DatosResumenes:
    """Precarga tarjetas, cuotas, pagos y saldos necesarios para fechar el conjunto."""
    saldos_conjunto = (
        db.query(SaldoArrastradoTarjeta)
        .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(conjunto))
        .all()
    )
    con_saldo = {s.transaccion_origen_id for s in saldos_conjunto}
    tarjeta_ids = {
        c.grupo.tarjeta_id
        for c in cuotas_conjunto
        if c.transaccion_pago_id in con_saldo and c.grupo is not None and c.grupo.tarjeta_id is not None
    }

    if not tarjeta_ids:
        pagos_por_id = {
            p.id: p
            for p in db.query(Transaccion).filter(Transaccion.id.in_(conjunto)).all()
        }
        return _DatosResumenes(
            tarjetas={},
            cuotas_por_tarjeta={},
            cuotas_por_pago={},
            pagos_por_id=pagos_por_id,
            saldos_por_origen={},
            pagos_de_saldo={},
        )

    tarjetas = {
        t.id: t
        for t in db.query(TarjetaCredito).filter(TarjetaCredito.id.in_(tarjeta_ids)).all()
    }
    cuotas_tarjetas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(joinedload(Cuota.grupo))
        .filter(GrupoCuotas.tarjeta_id.in_(tarjeta_ids))
        .all()
    )

    cuotas_por_tarjeta: dict[UUID, list[Cuota]] = {}
    cuotas_por_pago: dict[UUID, list[Cuota]] = {}
    for c in cuotas_tarjetas:
        if c.grupo is not None and c.grupo.tarjeta_id is not None:
            cuotas_por_tarjeta.setdefault(c.grupo.tarjeta_id, []).append(c)
        if c.transaccion_pago_id is not None:
            cuotas_por_pago.setdefault(c.transaccion_pago_id, []).append(c)

    todos_pagos_ids = set(conjunto) | set(cuotas_por_pago.keys())
    pagos_por_id = {
        p.id: p
        for p in db.query(Transaccion).filter(Transaccion.id.in_(todos_pagos_ids)).all()
    }

    saldos_todos = (
        db.query(SaldoArrastradoTarjeta)
        .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(todos_pagos_ids))
        .all()
    )
    saldos_por_origen: dict[UUID, list[SaldoArrastradoTarjeta]] = {}
    for s in saldos_todos:
        saldos_por_origen.setdefault(s.transaccion_origen_id, []).append(s)

    pagos_de_saldo: dict[UUID, list[tuple[PagoSaldoArrastrado, Transaccion]]] = {}
    saldos_ids = [s.id for s in saldos_todos]
    if saldos_ids:
        filas_ps = (
            db.query(PagoSaldoArrastrado)
            .options(joinedload(PagoSaldoArrastrado.transaccion_pago))
            .filter(PagoSaldoArrastrado.saldo_arrastrado_id.in_(saldos_ids))
            .all()
        )
        for ps in filas_ps:
            if ps.transaccion_pago is not None:
                pagos_de_saldo.setdefault(ps.saldo_arrastrado_id, []).append(
                    (ps, ps.transaccion_pago)
                )
        for lista in pagos_de_saldo.values():
            lista.sort(
                key=lambda item: (
                    item[1].fecha,
                    _clave_dt(item[1].fecha_creacion),
                    _clave_dt(item[0].fecha_creacion),
                )
            )

    return _DatosResumenes(
        tarjetas=tarjetas,
        cuotas_por_tarjeta=cuotas_por_tarjeta,
        cuotas_por_pago=cuotas_por_pago,
        pagos_por_id=pagos_por_id,
        saldos_por_origen=saldos_por_origen,
        pagos_de_saldo=pagos_de_saldo,
    )


def _saldo_para_resumen(
    saldos_q: list[SaldoArrastradoTarjeta],
    tarjeta: TarjetaCredito,
    moneda: Moneda,
    venc_r: date,
) -> SaldoArrastradoTarjeta | None:
    """Elige el saldo originado por un pago que corresponde a un resumen dado."""
    candidatos = [
        s for s in saldos_q if s.tarjeta_id == tarjeta.id and s.moneda == moneda
    ]
    for s in candidatos:
        if es_del_mismo_resumen(tarjeta, s.fecha_vencimiento_resumen, venc_r):
            return s
    posteriores = [
        s for s in candidatos if _es_posterior(tarjeta, s.fecha_vencimiento_resumen, venc_r)
    ]
    if not posteriores:
        return None
    return min(posteriores, key=lambda s: s.fecha_vencimiento_resumen)


def _dia_cubierto(
    pago_q: Transaccion,
    tarjeta: TarjetaCredito,
    moneda: Moneda,
    venc_r: date,
    datos: _DatosResumenes,
) -> date | None:
    """
    Día en que la parte que pagó Q del resumen r quedó completamente cubierta,
    o None si todavía falta pagar parte de ese saldo.
    """
    saldos_q = datos.saldos_por_origen.get(pago_q.id)
    if not saldos_q:
        return pago_q.fecha

    saldo = _saldo_para_resumen(saldos_q, tarjeta, moneda, venc_r)
    if saldo is None:
        return pago_q.fecha

    posteriores_sum = sum(
        (
            monto_efectivo_cuota(c)
            for c in datos.cuotas_por_pago.get(pago_q.id, [])
            if c.grupo is not None
            and c.grupo.tarjeta_id == tarjeta.id
            and _moneda_cuota(c, tarjeta) == moneda
            and _es_posterior(tarjeta, c.fecha_vencimiento, venc_r)
            and _es_hasta(tarjeta, c.fecha_vencimiento, saldo.fecha_vencimiento_resumen)
        ),
        Decimal("0"),
    )
    necesario = saldo.monto_inicial - posteriores_sum
    if necesario <= Decimal("0"):
        return pago_q.fecha

    acumulado = Decimal("0")
    for ps, tx_pago in datos.pagos_de_saldo.get(saldo.id, []):
        acumulado += ps.monto_aplicado
        if acumulado >= necesario:
            return max(pago_q.fecha, tx_pago.fecha)
    return None


def _dia_resumen(
    pago_p: Transaccion,
    tarjeta: TarjetaCredito,
    moneda: Moneda,
    venc_r: date,
    datos: _DatosResumenes,
) -> date | None:
    """Día en que el resumen r quedó pago entero para el pago P, o None si sigue abierto."""
    if pago_p.id not in datos.saldos_por_origen:
        return pago_p.fecha

    cuotas_r = [
        c
        for c in datos.cuotas_por_tarjeta.get(tarjeta.id, [])
        if _moneda_cuota(c, tarjeta) == moneda
        and es_del_mismo_resumen(tarjeta, c.fecha_vencimiento, venc_r)
    ]
    if any(not c.pagada and monto_efectivo_cuota(c) > Decimal("0") for c in cuotas_r):
        return None

    pagos_r_ids = {c.transaccion_pago_id for c in cuotas_r if c.transaccion_pago_id is not None}
    pagos_r_ids.add(pago_p.id)

    dia_max: date | None = None
    for q_id in pagos_r_ids:
        pago_q = datos.pagos_por_id.get(q_id)
        if pago_q is None:
            return None
        dia_q = _dia_cubierto(pago_q, tarjeta, moneda, venc_r, datos)
        if dia_q is None:
            return None
        dia_max = dia_q if dia_max is None else max(dia_max, dia_q)
    return dia_max


def fechar_lo_pagado(db: Session, pagos_ids: set[UUID]) -> None:
    """
    Vuelve a fechar las cuotas de pagos_ids y las de los pagos en parte de los que dependen.
    Nunca hace commit ni avisa del presupuesto.
    """
    from app.services.cuotas_de_grupo import seguir_a_las_cuotas

    db.flush()
    if not pagos_ids:
        return

    if not _tabla_saldo_arrastrado_existe(db):
        pagos_por_id = {
            p.id: p
            for p in db.query(Transaccion).filter(Transaccion.id.in_(pagos_ids)).all()
        }
        cuotas = (
            db.query(Cuota)
            .options(
                joinedload(Cuota.transaccion),
                joinedload(Cuota.grupo).joinedload(GrupoCuotas.transaccion_padre),
            )
            .filter(Cuota.transaccion_pago_id.in_(pagos_ids))
            .all()
        )
        for cuota in cuotas:
            _restaurar_fecha_hija(cuota)
            pago = pagos_por_id.get(cuota.transaccion_pago_id)
            if pago is not None:
                fechar_cuota_pagada(cuota, pago.fecha)
        from app.services.gasto_en_pesos_service import pasar_a_pesos_lo_pagado

        pasar_a_pesos_lo_pagado(db, pagos_ids)
        seguir_a_las_cuotas(db, cuotas)
        return

    conjunto = set(pagos_ids) | pagos_en_parte_relacionados(db, pagos_ids)
    cuotas_conjunto = (
        db.query(Cuota)
        .options(
            joinedload(Cuota.transaccion),
            joinedload(Cuota.grupo).joinedload(GrupoCuotas.transaccion_padre),
        )
        .filter(Cuota.transaccion_pago_id.in_(conjunto))
        .all()
    )
    if not cuotas_conjunto:
        return

    datos = _cargar_datos_resumenes(db, conjunto, cuotas_conjunto)
    cache_dias: dict[tuple[UUID, UUID, Moneda, date], date | None] = {}

    for cuota in cuotas_conjunto:
        _restaurar_fecha_hija(cuota)
        pago = datos.pagos_por_id.get(cuota.transaccion_pago_id)
        if pago is None:
            continue
        grupo = cuota.grupo
        tarjeta = datos.tarjetas.get(grupo.tarjeta_id) if (grupo and grupo.tarjeta_id) else None
        if tarjeta is None:
            fechar_cuota_pagada(cuota, pago.fecha)
            continue
        moneda = _moneda_cuota(cuota, tarjeta)
        clave = (pago.id, tarjeta.id, moneda, cuota.fecha_vencimiento)
        if clave not in cache_dias:
            cache_dias[clave] = _dia_resumen(pago, tarjeta, moneda, cuota.fecha_vencimiento, datos)
        dia = cache_dias[clave]
        if dia is not None:
            fechar_cuota_pagada(cuota, dia)

    from app.services.gasto_en_pesos_service import pasar_a_pesos_lo_pagado

    pasar_a_pesos_lo_pagado(db, conjunto)
    seguir_a_las_cuotas(db, cuotas_conjunto)


def avisar_compras_adelantadas(db: Session, pagos_ids: set[UUID]) -> None:
    """
    Avisa del presupuesto por las compras (en un pago o en cuotas) que esos pagos hicieron contar antes de vencer.
    Va aparte de aplicar el pago porque el aviso puede salir por WhatsApp: se llama una sola vez, con los
    pagos ya como quedan, y nunca al calcular cómo quedarían.
    """
    if not pagos_ids:
        return
    from app.services import presupuesto_service

    db.flush()
    todos_ids = set(pagos_ids) | pagos_en_parte_relacionados(db, pagos_ids)
    hijas = (
        db.query(Transaccion)
        .join(Cuota, Cuota.transaccion_id == Transaccion.id)
        .filter(
            Cuota.transaccion_pago_id.in_(todos_ids),
            Transaccion.fecha < Cuota.fecha_vencimiento,
        )
        .all()
    )
    for hija in hijas:
        presupuesto_service.registrar_impacto_presupuesto(db, hija, revertir=False, commit=False)
