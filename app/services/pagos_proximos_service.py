"""
app/services/pagos_proximos_service.py — Servicio de pagos próximos y disponible libre del ciclo actual.

Calcula la lista de pagos próximos hasta el fin del ciclo actual del usuario (suscripciones, cuotas,
resúmenes de tarjetas y facturas) y el disponible libre resultante (saldo total - compromisos impagos).
No importa dashboard_service ni contexto_financiero_service.
Deudas (7.1 T4): lo que debés con fecha (cuotas de préstamos, adelanto de sueldo y lo que quedaste
en devolverle a una persona) entra como tipo "deuda", leído del resumen único de deudas (P5). Lo
que te deben no es plata disponible (P4) y el descubierto ya está en el saldo de su cuenta: ninguno
de los dos se descuenta.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import and_, cast, desc, func, literal, or_, select, String
from sqlalchemy.orm import joinedload, Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.subcategoria import Subcategoria
from app.models.suscripcion import EstadoSuscripcion, Suscripcion
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import TipoTransaccion, Transaccion, EstadoVerificacionTransaccion
from app.models.usuario import Usuario
from app.services import calendario_tarjeta_service, factura_service
from app.services.definiciones_service import cond_plata_para_gastar
from app.services.deudas import PagoPendiente, resumen_deudas
from app.services.dolar_service import obtener_cotizacion_por_fecha
from app.services.resumen_tarjeta_service import calcular_resumen_actual
from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta
from app.utils.cuotas import monto_efectivo_cuota_sql
from app.utils.fecha import hoy_argentina

logger = logging.getLogger(__name__)


def _nombre_billetera_tarjeta(tarjeta) -> str | None:
    """Nombre visible de la cuenta de la tarjeta, o None si no tiene."""
    return tarjeta.billetera.nombre_visible if tarjeta.billetera else None


def listar_pagos_proximos(
    db: Session,
    usuario: Usuario,
    fecha_fin_ciclo: date,
    hoy: Optional[date] = None,
    billetera_ids: Optional[List[UUID]] = None,
) -> List[Dict[str, Any]]:
    """
    Lista todos los pagos y cobros comprometidos hasta el fin del ciclo actual (sin recorte).
    Incluye:
    a. Suscripciones activas con próximo cobro <= fecha_fin_ciclo (incluye vencidas impagas);
       si tienen tarjeta, solo si el resumen en que cae el cobro vence <= fecha_fin_ciclo.
    b. Cuotas sueltas (sin tarjeta) impagas con vencimiento <= fecha_fin_ciclo.
    c. Por tarjeta activa, el resumen de calcular_resumen_actual si su vencimiento <= fecha_fin_ciclo,
       descontando cuotas cubiertas por pagos de resumen registrados de su misma moneda
       (o moneda original si fue pesificado).
    d. Si el resumen de una tarjeta vence después del fin del ciclo pero quedan cuotas de resúmenes anteriores
       vencidas y sin pagar (no cubiertas), o lo que falta de uno pagado en parte, incluye un ítem
       'Resumen •••• XXXX' vencido.
    e. Facturas de items_proximos_pagos con límite = fecha_fin_ciclo.
    f. Lo que debés con fecha hasta fecha_fin_ciclo (incluye lo atrasado), tipo "deuda" (7.1 T4).
    """
    if hoy is None:
        hoy = hoy_argentina()

    moneda_p = usuario.moneda_principal.value if usuario.moneda_principal else "ARS"
    proximos_pagos: List[Dict[str, Any]] = []

    # 1. Subqueries de precio y moneda vigente para suscripciones
    latest_monto_sq = (
        select(HistorialSuscripcion.monto)
        .where(HistorialSuscripcion.suscripcion_id == Suscripcion.id)
        .order_by(desc(HistorialSuscripcion.vigente_desde))
        .limit(1)
        .scalar_subquery()
    )
    latest_moneda_sq = (
        select(cast(HistorialSuscripcion.moneda, String))
        .where(HistorialSuscripcion.suscripcion_id == Suscripcion.id)
        .order_by(desc(HistorialSuscripcion.vigente_desde))
        .limit(1)
        .scalar_subquery()
    )

    # 2. Suscripciones activas con próximo cobro hasta el fin del ciclo
    s_stmt_where = and_(
        Suscripcion.usuario_id == usuario.id,
        Suscripcion.estado == EstadoSuscripcion.ACTIVA,
        Suscripcion.proximo_cobro <= fecha_fin_ciclo,
    )
    if billetera_ids:
        tarjeta_ids_stmt = select(TarjetaCredito.id).where(TarjetaCredito.billetera_id.in_(billetera_ids))
        s_stmt_where = and_(
            s_stmt_where,
            or_(
                Suscripcion.billetera_id.in_(billetera_ids),
                Suscripcion.tarjeta_id.in_(tarjeta_ids_stmt),
            ),
        )

    s_stmt = select(
        literal("suscripcion").label("item_tipo"),
        cast(Suscripcion.id, String).label("id"),
        Suscripcion.nombre.label("nombre"),
        latest_monto_sq.label("monto"),
        func.coalesce(latest_moneda_sq, cast(literal(moneda_p), String)).label("moneda"),
        Suscripcion.proximo_cobro.label("fecha"),
        Suscripcion.tarjeta_id.label("tarjeta_id"),
        Suscripcion.billetera_id.label("billetera_id"),
    ).where(s_stmt_where)

    subs_rows = db.execute(s_stmt).all()
    subs_tarjeta_ids = {r.tarjeta_id for r in subs_rows if r.tarjeta_id is not None}
    tarjetas_subs: Dict[UUID, TarjetaCredito] = {}
    if subs_tarjeta_ids:
        tarjetas_subs = {
            t.id: t
            for t in db.query(TarjetaCredito)
            .filter(TarjetaCredito.id.in_(subs_tarjeta_ids))
            .all()
        }
    subs_billetera_ids = {
        r.billetera_id
        for r in subs_rows
        if r.billetera_id is not None and r.tarjeta_id is None
    }
    billeteras_subs: Dict[UUID, Billetera] = {}
    if subs_billetera_ids:
        billeteras_subs = {
            b.id: b
            for b in db.query(Billetera)
            .filter(Billetera.id.in_(subs_billetera_ids))
            .all()
        }

    for r in subs_rows:
        con_tarjeta = r.tarjeta_id is not None
        tarjeta_sub = tarjetas_subs.get(r.tarjeta_id) if con_tarjeta else None
        # Una suscripción con tarjeta sale de la cuenta al vencer su resumen, no el día del cobro
        if tarjeta_sub is not None:
            _, venc_resumen = calendario_tarjeta_service.resumen_de_compra(
                tarjeta_sub, r.fecha
            )
            if venc_resumen > fecha_fin_ciclo:
                continue
        se_cobra_en_pesos = False
        if not con_tarjeta and str(r.moneda).upper() == "USD" and r.billetera_id is not None:
            b_sub = billeteras_subs.get(r.billetera_id)
            if b_sub is not None:
                b_mon = b_sub.moneda.value if hasattr(b_sub.moneda, "value") else str(b_sub.moneda)
                se_cobra_en_pesos = b_mon.upper() == "ARS"
        dias_rest = (r.fecha - hoy).days
        item_sub: Dict[str, Any] = {
            "id": r.id,
            "nombre": r.nombre,
            "monto": float(Decimal(str(r.monto or 0))),
            "moneda": r.moneda,
            "fecha_cobro": r.fecha.isoformat(),
            "dias_restantes": dias_rest,
            "tipo": "suscripcion",
            "color": None,
            "red": None,
            "billetera_nombre": None,
            "billetera_id": None,
            "es_vencido": dias_rest < 0,
            "factura_id": None,
            "estado_factura": None,
            "se_cobra_en_pesos": se_cobra_en_pesos,
            "con_tarjeta": con_tarjeta,
        }
        if con_tarjeta:
            percep_sub = (
                getattr(tarjeta_sub, "percepcion_moneda_extranjera", Decimal("30.00"))
                if tarjeta_sub is not None
                else Decimal("30.00")
            )
            item_sub["percepcion"] = float(percep_sub)
        proximos_pagos.append(item_sub)

    # 3. Cuotas sueltas impagas (sin tarjeta de crédito) con vencimiento hasta el fin del ciclo
    c_stmt_where = and_(
        GrupoCuotas.usuario_id == usuario.id,
        GrupoCuotas.tarjeta_id == None,
        Cuota.pagada == False,
        Cuota.fecha_vencimiento <= fecha_fin_ciclo,
    )
    if billetera_ids:
        parent_tx_stmt = select(Transaccion.id).where(
            Transaccion.usuario_id == usuario.id,
            Transaccion.billetera_id.in_(billetera_ids),
        )
        c_stmt_where = and_(c_stmt_where, GrupoCuotas.transaccion_padre_id.in_(parent_tx_stmt))

    c_stmt = (
        select(
            cast(Cuota.id, String).label("id"),
            func.coalesce(
                GrupoCuotas.descripcion,
                Subcategoria.nombre,
                Categoria.nombre,
                literal("Cuota"),
            ).label("nombre"),
            monto_efectivo_cuota_sql().label("monto"),
            cast(GrupoCuotas.moneda, String).label("moneda"),
            Cuota.fecha_vencimiento.label("fecha"),
            Transaccion.billetera_id.label("billetera_id"),
        )
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .join(Transaccion, GrupoCuotas.transaccion_padre_id == Transaccion.id)
        .join(Categoria, Transaccion.categoria_id == Categoria.id, isouter=True)
        .join(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id, isouter=True)
        .where(c_stmt_where)
    )

    cuotas_rows = db.execute(c_stmt).all()
    # VG: la cuenta de la que sale cada cuota sin tarjeta
    cuentas_cuotas = {
        bid: db.get(Billetera, bid) for bid in {r.billetera_id for r in cuotas_rows if r.billetera_id}
    }
    for r in cuotas_rows:
        dias_rest = (r.fecha - hoy).days
        cuenta_cuota = cuentas_cuotas.get(r.billetera_id)
        proximos_pagos.append({
            "id": r.id,
            "nombre": r.nombre,
            "monto": float(Decimal(str(r.monto or 0))),
            "moneda": r.moneda,
            "fecha_cobro": r.fecha.isoformat(),
            "dias_restantes": dias_rest,
            "tipo": "cuota",
            "color": None,
            "red": None,
            "billetera_nombre": cuenta_cuota.nombre_visible if cuenta_cuota else None,
            "billetera_id": str(cuenta_cuota.id) if cuenta_cuota else None,
            "es_vencido": dias_rest < 0,
            "factura_id": None,
            "estado_factura": None,
        })

    # 4. Tarjetas de crédito activas o archivadas con deuda pendiente
    tarjetas_query = (
        db.query(TarjetaCredito)
        .options(joinedload(TarjetaCredito.billetera))
        .filter(
            TarjetaCredito.usuario_id == usuario.id,
            cond_tarjeta_que_cuenta(),
        )
    )
    if billetera_ids:
        tarjetas_query = tarjetas_query.filter(TarjetaCredito.billetera_id.in_(billetera_ids))
    tarjetas = tarjetas_query.all()

    # Pre-cargar cuotas para calcular resúmenes
    tarjetas_ids = [t.id for t in tarjetas]
    limite_futuro = fecha_fin_ciclo + timedelta(days=365)
    all_cuotas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(
            joinedload(Cuota.transaccion).joinedload(Transaccion.subcategoria),
            joinedload(Cuota.grupo),
        )
        .filter(
            GrupoCuotas.usuario_id == usuario.id,
            GrupoCuotas.tarjeta_id.in_(tarjetas_ids) if tarjetas_ids else False,
            Cuota.pagada == False,
            Cuota.fecha_vencimiento <= limite_futuro,
        )
        .order_by(Cuota.fecha_vencimiento)
        .all()
    )

    cuotas_por_tarjeta: Dict[UUID, List[Cuota]] = {}
    for c in all_cuotas:
        tid = c.grupo.tarjeta_id if c.grupo else None
        if tid:
            cuotas_por_tarjeta.setdefault(tid, []).append(c)

    # Identificar pagos de resumen registrados por tarjeta y moneda cubierta (solo confirmada o nulo)
    pago_resumen_stmt = select(
        Transaccion.tarjeta_id,
        Transaccion.pago_resumen_vencimiento,
        Transaccion.moneda,
        Transaccion.moneda_original,
    ).where(
        Transaccion.usuario_id == usuario.id,
        Transaccion.tipo == TipoTransaccion.EGRESO,
        Transaccion.tarjeta_id.isnot(None),
        Transaccion.pago_resumen_vencimiento.isnot(None),
        or_(
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
            Transaccion.estado_verificacion.is_(None),
        ),
    )
    pagos_resumen = db.execute(pago_resumen_stmt).all()
    max_pago_por_tarjeta: Dict[tuple[UUID, str], date] = {}
    for tid, f_venc, m_pago, m_orig in pagos_resumen:
        if f_venc and tid:
            m_cubierta = m_orig if m_orig is not None else m_pago
            m_cubierta_val = (
                m_cubierta.value if hasattr(m_cubierta, "value") else str(m_cubierta)
            ).upper()
            clave = (tid, m_cubierta_val)
            if clave not in max_pago_por_tarjeta or f_venc > max_pago_por_tarjeta[clave]:
                max_pago_por_tarjeta[clave] = f_venc

    for tarjeta in tarjetas:
        resumen_t = calcular_resumen_actual(db, tarjeta, cuotas_preloaded=cuotas_por_tarjeta.get(tarjeta.id, []))
        d_venc = resumen_t.fecha_vencimiento_proximo
        if not d_venc:
            continue

        tarjeta_moneda_val = tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)
        otra_moneda = "USD" if tarjeta_moneda_val == "ARS" else "ARS"
        otra_sufijo = "-usd" if otra_moneda == "USD" else "-ars"
        otra_nombre_moneda = "(en dólares)" if otra_moneda == "USD" else "(en pesos)"
        percepcion_tarjeta = getattr(tarjeta, "percepcion_moneda_extranjera", Decimal("30.00"))
        if tarjeta.debito_automatico_desde is not None:
            max_pago = None
            max_pago_otra = None
        else:
            max_pago = max_pago_por_tarjeta.get((tarjeta.id, tarjeta_moneda_val))
            max_pago_otra = max_pago_por_tarjeta.get((tarjeta.id, otra_moneda))

        # Caso 2c: El resumen vence dentro del ciclo actual
        if d_venc <= fecha_fin_ciclo:
            total_t = Decimal(str(getattr(resumen_t, "total_a_pagar_resumen_actual", resumen_t.total_comprometido_resumen_actual)))

            # Descontar cuotas cubiertas por pagos de resumen registrados (misma regla que saldo disponible)
            cuotas_cubiertas_monto = Decimal("0.00")
            if max_pago:
                for ra in resumen_t.resumenes_anteriores:
                    for c_ant in ra.cuotas:
                        if not c_ant.pagada and c_ant.fecha_vencimiento <= max_pago and c_ant.moneda == tarjeta_moneda_val:
                            cuotas_cubiertas_monto += Decimal(str(c_ant.monto))
                for c_act in resumen_t.cuotas_resumen_actual:
                    if not c_act.pagada and c_act.fecha_vencimiento <= max_pago and c_act.moneda == tarjeta_moneda_val:
                        cuotas_cubiertas_monto += Decimal(str(c_act.monto))

            monto_resumen_final = max(Decimal("0.00"), total_t - cuotas_cubiertas_monto)

            if monto_resumen_final > Decimal("0.00"):
                dias_rest = (d_venc - hoy).days
                proximos_pagos.append({
                    "id": str(tarjeta.id),
                    "nombre": f"Resumen {tarjeta.nombre}",
                    "monto": float(monto_resumen_final),
                    "moneda": tarjeta_moneda_val,
                    "fecha_cobro": d_venc.isoformat(),
                    "dias_restantes": dias_rest,
                    "tipo": "resumen_tarjeta",
                    "color": tarjeta.color,
                    "red": tarjeta.red.value if hasattr(tarjeta.red, "value") else str(tarjeta.red),
                    "billetera_nombre": _nombre_billetera_tarjeta(tarjeta),
                    "billetera_id": str(tarjeta.billetera_id),
                    "es_vencido": dias_rest < 0,
                    "factura_id": None,
                    "estado_factura": None,
                    "percepcion": float(percepcion_tarjeta),
                })

            # Además del ítem en la moneda de la tarjeta, si ese resumen tiene cuotas sin pagar en otra moneda:
            total_otra = Decimal("0.00")
            if hasattr(resumen_t, "totales_por_moneda") and resumen_t.totales_por_moneda and otra_moneda in resumen_t.totales_por_moneda:
                bloque_otra = resumen_t.totales_por_moneda[otra_moneda]
                total_otra = Decimal(str(getattr(bloque_otra, "total_a_pagar", 0) or 0))
            else:
                if otra_moneda == "USD":
                    total_otra = Decimal(str(getattr(resumen_t, "total_actual_usd", 0) or 0))
                else:
                    total_otra = Decimal(str(getattr(resumen_t, "total_actual_ars", 0) or 0))

            cuotas_cubiertas_otra = Decimal("0.00")
            if max_pago_otra:
                for ra in getattr(resumen_t, "resumenes_anteriores", []):
                    for c_ant in ra.cuotas:
                        if not c_ant.pagada and c_ant.fecha_vencimiento <= max_pago_otra and c_ant.moneda == otra_moneda:
                            cuotas_cubiertas_otra += Decimal(str(c_ant.monto))
                for c_act in getattr(resumen_t, "cuotas_resumen_actual", []):
                    if not c_act.pagada and c_act.fecha_vencimiento <= max_pago_otra and c_act.moneda == otra_moneda:
                        cuotas_cubiertas_otra += Decimal(str(c_act.monto))

            monto_otra_final = max(Decimal("0.00"), total_otra - cuotas_cubiertas_otra)

            if monto_otra_final > Decimal("0.00"):
                dias_rest = (d_venc - hoy).days
                proximos_pagos.append({
                    "id": f"{tarjeta.id}{otra_sufijo}",
                    "nombre": f"Resumen {tarjeta.nombre} {otra_nombre_moneda}",
                    "monto": float(monto_otra_final),
                    "moneda": otra_moneda,
                    "fecha_cobro": d_venc.isoformat(),
                    "dias_restantes": dias_rest,
                    "tipo": "resumen_tarjeta",
                    "color": tarjeta.color,
                    "red": tarjeta.red.value if hasattr(tarjeta.red, "value") else str(tarjeta.red),
                    "billetera_nombre": _nombre_billetera_tarjeta(tarjeta),
                    "billetera_id": str(tarjeta.billetera_id),
                    "es_vencido": dias_rest < 0,
                    "factura_id": None,
                    "estado_factura": None,
                    "percepcion": float(percepcion_tarjeta),
                })

        # Caso 2d: El resumen vence después del fin del ciclo, pero quedan cuotas de resúmenes anteriores vencidas y sin pagar
        else:
            cuotas_vencidas_impagas = []
            for ra in getattr(resumen_t, "resumenes_anteriores", []):
                for c_ant in ra.cuotas:
                    if not c_ant.pagada and c_ant.moneda == tarjeta_moneda_val:
                        # Una cuota cubierta por pago de resumen registrado cuenta como pagada
                        if max_pago and c_ant.fecha_vencimiento <= max_pago:
                            continue
                        cuotas_vencidas_impagas.append(c_ant)

            saldos_en_parte = _saldos_de_resumenes_vencidos(resumen_t, tarjeta_moneda_val, fecha_fin_ciclo)
            if cuotas_vencidas_impagas or saldos_en_parte:
                monto_total_vencido = sum(
                    (Decimal(str(c.monto)) for c in cuotas_vencidas_impagas), Decimal("0.00")
                ) + sum((m for _, m in saldos_en_parte), Decimal("0.00"))
                venc_mas_viejo = min(
                    [c.fecha_vencimiento for c in cuotas_vencidas_impagas] + [f for f, _ in saldos_en_parte]
                )
                dias_rest = (venc_mas_viejo - hoy).days

                proximos_pagos.append({
                    "id": str(tarjeta.id),
                    "nombre": f"Resumen {tarjeta.nombre}",
                    "monto": float(monto_total_vencido),
                    "moneda": tarjeta_moneda_val,
                    "fecha_cobro": venc_mas_viejo.isoformat(),
                    "dias_restantes": dias_rest,
                    "tipo": "resumen_tarjeta",
                    "color": tarjeta.color,
                    "red": tarjeta.red.value if hasattr(tarjeta.red, "value") else str(tarjeta.red),
                    "billetera_nombre": _nombre_billetera_tarjeta(tarjeta),
                    "billetera_id": str(tarjeta.billetera_id),
                    "es_vencido": True,
                    "factura_id": None,
                    "estado_factura": None,
                    "percepcion": float(percepcion_tarjeta),
                })

            cuotas_vencidas_impagas_otra = []
            for ra in getattr(resumen_t, "resumenes_anteriores", []):
                for c_ant in ra.cuotas:
                    if not c_ant.pagada and c_ant.moneda == otra_moneda:
                        if max_pago_otra and c_ant.fecha_vencimiento <= max_pago_otra:
                            continue
                        cuotas_vencidas_impagas_otra.append(c_ant)

            saldos_en_parte_otra = _saldos_de_resumenes_vencidos(resumen_t, otra_moneda, fecha_fin_ciclo)
            if cuotas_vencidas_impagas_otra or saldos_en_parte_otra:
                monto_total_vencido_otra = sum(
                    (Decimal(str(c.monto)) for c in cuotas_vencidas_impagas_otra), Decimal("0.00")
                ) + sum((m for _, m in saldos_en_parte_otra), Decimal("0.00"))
                venc_mas_viejo_otra = min(
                    [c.fecha_vencimiento for c in cuotas_vencidas_impagas_otra]
                    + [f for f, _ in saldos_en_parte_otra]
                )
                dias_rest_otra = (venc_mas_viejo_otra - hoy).days

                proximos_pagos.append({
                    "id": f"{tarjeta.id}{otra_sufijo}",
                    "nombre": f"Resumen {tarjeta.nombre} {otra_nombre_moneda}",
                    "monto": float(monto_total_vencido_otra),
                    "moneda": otra_moneda,
                    "fecha_cobro": venc_mas_viejo_otra.isoformat(),
                    "dias_restantes": dias_rest_otra,
                    "tipo": "resumen_tarjeta",
                    "color": tarjeta.color,
                    "red": tarjeta.red.value if hasattr(tarjeta.red, "value") else str(tarjeta.red),
                    "billetera_nombre": _nombre_billetera_tarjeta(tarjeta),
                    "billetera_id": str(tarjeta.billetera_id),
                    "es_vencido": True,
                    "factura_id": None,
                    "estado_factura": None,
                    "percepcion": float(percepcion_tarjeta),
                })

    # 5. Facturas de items_proximos_pagos con límite = fecha_fin_ciclo
    facturas_items = factura_service.items_proximos_pagos(db, usuario.id, hoy, fecha_fin_ciclo)
    proximos_pagos.extend(facturas_items)

    # 5b. Deudas (7.1 T4): lo que debés con fecha hasta el fin del ciclo
    proximos_pagos.extend(
        pagos_de_deudas(db, usuario, fecha_fin_ciclo, hoy, billetera_ids=billetera_ids)
    )

    # 6. Ordenar lista completa: primero vencidos (por fecha ascendente), luego próximos (por fecha ascendente)
    proximos_pagos.sort(
        key=lambda x: (0 if x["dias_restantes"] < 0 else 1, x["fecha_cobro"])
    )

    # 7. No mostrar restos menores a $1 en pesos ni a US$0,01 en dólares (8.26 d).
    proximos_pagos = [
        p
        for p in proximos_pagos
        if Decimal(str(p.get("monto") or 0))
        >= (Decimal("0.01") if str(p.get("moneda") or "").upper() == "USD" else Decimal("1"))
    ]

    return proximos_pagos


def _saldos_de_resumenes_vencidos(
    resumen: Any, moneda: str, hasta: date
) -> List[tuple[date, Decimal]]:
    """
    Lo que falta de los resúmenes pagados en parte que vencen hasta `hasta`, con su vencimiento.
    Se debe igual que un resumen sin pagar: no vuelve a ser plata libre al pasar la fecha.
    """
    bloque = (getattr(resumen, "totales_por_moneda", None) or {}).get(moneda)
    return [
        (s.fecha_vencimiento_origen, Decimal(str(s.monto_restante)))
        for s in getattr(bloque, "items_saldo_arrastrado", None) or []
        if s.fecha_vencimiento_origen <= hasta and s.monto_restante > 0
    ]


def _nombre_pago_deuda(p: PagoPendiente) -> str:
    """Cómo se llama el pago en la lista: la cuota, el adelanto o lo que quedó en devolver."""
    if p.tipo == "prestamo" and p.numero_cuota is not None:
        return f"Cuota {p.numero_cuota} de {p.nombre}"
    if p.tipo == "adelanto_sueldo":
        return f"Adelanto de sueldo de {p.nombre}"
    if p.tipo == "persona":
        return f"Devolverle a {p.nombre}"
    return p.nombre


def pagos_de_deudas(
    db: Session,
    usuario: Usuario,
    fecha_fin_ciclo: date,
    hoy: date,
    billetera_ids: Optional[List[UUID]] = None,
) -> List[Dict[str, Any]]:
    """
    Lo que debés con fecha hasta fecha_fin_ciclo, con lo atrasado (7.1 T4), sacado del resumen
    único de deudas (P5). Solo el lado Debés: lo que te deben no es plata disponible (P4). Con
    filtro de cuentas, solo las deudas atadas a esas cuentas.
    """
    resumen = resumen_deudas(db, usuario.id, hoy=hoy, horizonte_dias=max((fecha_fin_ciclo - hoy).days, 0))
    filtro = {str(b) for b in billetera_ids} if billetera_ids else None
    items: List[Dict[str, Any]] = []
    for p in resumen.pagos_proximos:
        if p.sentido != "debes" or p.fecha > fecha_fin_ciclo or p.monto <= Decimal("0"):
            continue
        cuenta = str(p.billetera_id) if p.billetera_id is not None else None
        if filtro is not None and cuenta not in filtro:
            continue
        dias_rest = (p.fecha - hoy).days
        items.append({
            "id": f"{p.deuda_id}-{p.numero_cuota or 0}",
            "nombre": _nombre_pago_deuda(p),
            "monto": float(p.monto),
            "moneda": p.moneda,
            "fecha_cobro": p.fecha.isoformat(),
            "dias_restantes": dias_rest,
            "tipo": "deuda",
            "color": None,
            "red": None,
            "billetera_nombre": p.billetera_nombre,
            "billetera_id": cuenta,
            "es_vencido": dias_rest < 0,
            "factura_id": None,
            "estado_factura": None,
            "deuda_id": str(p.deuda_id),
            "numero_cuota": p.numero_cuota,
            "es_estimado": p.es_estimado,
        })
    return items


def calcular_disponible_libre(
    db: Session,
    usuario: Usuario,
    fecha_fin_ciclo: date,
    hoy: Optional[date] = None,
    billetera_ids: Optional[List[UUID]] = None,
    total_billeteras_override: Optional[Dict[str, Decimal]] = None,
    pagos: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Calcula el disponible libre por moneda a partir del saldo total y todos los pagos próximos sin pagar
    (usando la lista completa, sin recorte a 5).
    """
    if hoy is None:
        hoy = hoy_argentina()

    if pagos is None:
        pagos = listar_pagos_proximos(
            db=db,
            usuario=usuario,
            fecha_fin_ciclo=fecha_fin_ciclo,
            hoy=hoy,
            billetera_ids=billetera_ids,
        )

    # 1. Saldo total en cuentas con plata para gastar
    saldo_total = {"ars": Decimal("0.00"), "usd": Decimal("0.00")}
    if total_billeteras_override:
        saldo_total["ars"] = Decimal(str(total_billeteras_override.get("ars", Decimal("0.00"))))
        saldo_total["usd"] = Decimal(str(total_billeteras_override.get("usd", Decimal("0.00"))))
    else:
        b_stmt = select(Billetera.moneda, func.sum(Billetera.saldo_actual)).where(
            Billetera.usuario_id == usuario.id,
            Billetera.estado == EstadoBilletera.ACTIVA,
            cond_plata_para_gastar(),
        )
        if billetera_ids:
            b_stmt = b_stmt.where(Billetera.id.in_(billetera_ids))
        b_stmt = b_stmt.group_by(Billetera.moneda)
        for m, s in db.execute(b_stmt).all():
            m_key = m.value.lower() if hasattr(m, "value") else str(m).lower()
            if m_key in saldo_total:
                saldo_total[m_key] = Decimal(str(s or Decimal("0.00")))

    # 2. Desglose de compromisos impagos por moneda
    pagos_validos = [
        p for p in pagos
        if not (p.get("tipo") == "factura" and p.get("estado_factura") == "pagada")
    ]

    # Procesar compromisos en dólares
    pagos_usd = [p for p in pagos_validos if str(p.get("moneda", "")).lower() == "usd"]

    saldo_usd_restante = saldo_total["usd"]
    cubierto_usd_total = Decimal("0.00")
    no_convertible_usd_total = Decimal("0.00")
    items_dolares_con_pesos: List[Dict[str, Any]] = []
    total_pesos_de_usd = Decimal("0.00")
    total_usd_pesificado = Decimal("0.00")
    suscripciones_pesos_de_usd = Decimal("0.00")
    suscripciones_usd_pesificadas = Decimal("0.00")

    cot_oficial_venta: Optional[Decimal] = None
    cot_consultada = False

    def _obtener_cot_oficial() -> Optional[Decimal]:
        nonlocal cot_oficial_venta, cot_consultada
        if cot_consultada:
            return cot_oficial_venta
        cot_consultada = True
        cot_obj = obtener_cotizacion_por_fecha(db, "oficial", hoy)
        if cot_obj and cot_obj.venta is not None:
            cot_oficial_venta = Decimal(str(cot_obj.venta))
            return cot_oficial_venta
        # Si no hay del día, la última disponible
        stmt_last = (
            select(CotizacionDolar)
            .where(CotizacionDolar.tipo == "oficial", CotizacionDolar.venta.isnot(None))
            .order_by(desc(CotizacionDolar.fecha))
            .limit(1)
        )
        cot_last = db.execute(stmt_last).scalar_one_or_none()
        if cot_last and cot_last.venta is not None:
            cot_oficial_venta = Decimal(str(cot_last.venta))
            return cot_oficial_venta
        logger.warning("No se encontró cotización oficial (venta) para pesificar compromisos en dólares.")
        return None

    compromisos_usd: List[Dict[str, Any]] = []
    pagos_usd_para_saldo: List[Dict[str, Any]] = []
    cuotas_pendientes_usd = Decimal("0.00")
    suscripciones_pendientes_usd = Decimal("0.00")
    facturas_pendientes_usd = Decimal("0.00")
    deudas_pendientes_usd = Decimal("0.00")

    for p in pagos_usd:
        monto_dec = Decimal(str(p.get("monto") or 0))
        if p.get("tipo") == "suscripcion" and p.get("se_cobra_en_pesos"):
            from app.services.cobro_suscripcion_service import _resolver_monto_y_conversion

            conv = _resolver_monto_y_conversion(db, monto_dec, "USD", "ARS", hoy)
            if conv is not None:
                monto_final, _, _, _, cot_aplicada, _ = conv
                suscripciones_pesos_de_usd += monto_final
                monto_usd_val = int(monto_dec) if monto_dec == int(monto_dec) else monto_dec
                cot_val = (
                    int(cot_aplicada)
                    if cot_aplicada is not None and cot_aplicada == int(cot_aplicada)
                    else cot_aplicada
                )
                items_dolares_con_pesos.append({
                    "id": f"{p.get('id')}-pesificado",
                    "tipo": "dolares_con_pesos",
                    "nombre": str(p.get("nombre", "")),
                    "monto": monto_final,
                    "fecha_cobro": str(p.get("fecha_cobro")),
                    "monto_usd": monto_usd_val,
                    "cotizacion": cot_val,
                    "percepcion": None,  # ya viene adentro del monto
                })
                continue

        pagos_usd_para_saldo.append(p)
        if p.get("tipo") in ("cuota", "resumen_tarjeta"):
            cuotas_pendientes_usd += monto_dec
        elif p.get("tipo") == "suscripcion":
            suscripciones_pendientes_usd += monto_dec
        elif p.get("tipo") == "factura":
            facturas_pendientes_usd += monto_dec
        elif p.get("tipo") == "deuda":
            deudas_pendientes_usd += monto_dec

        compromisos_usd.append({
            "id": str(p.get("id")),
            "tipo": str(p.get("tipo")),
            "nombre": str(p.get("nombre")),
            "monto": monto_dec,
            "fecha_cobro": str(p.get("fecha_cobro")),
        })

    # Los compromisos en dólares se cubren primero con el saldo en dólares (billeteras activas sin inversión), por fecha_cobro ascendente
    pagos_usd_sorted = sorted(pagos_usd_para_saldo, key=lambda x: str(x.get("fecha_cobro", "")))

    for p in pagos_usd_sorted:
        monto_p = Decimal(str(p.get("monto") or 0))
        if monto_p <= Decimal("0.00"):
            continue

        cubierto = min(max(saldo_usd_restante, Decimal("0.00")), monto_p)
        saldo_usd_restante -= cubierto
        cubierto_usd_total += cubierto
        faltante = monto_p - cubierto

        if faltante > Decimal("0.00"):
            es_resumen = p.get("tipo") == "resumen_tarjeta"
            es_sub_tarjeta = p.get("tipo") == "suscripcion" and bool(p.get("con_tarjeta"))
            if es_resumen or es_sub_tarjeta:
                cot = _obtener_cot_oficial()
                if cot is None:
                    no_convertible_usd_total += faltante
                else:
                    percep_raw = p.get("percepcion", Decimal("30.00"))
                    percep = Decimal(str(percep_raw if percep_raw is not None else 30.00))
                    # faltante × cotización oficial venta de hoy × (1 + percepcion/100)
                    monto_en_pesos = (
                        faltante * cot * (Decimal("1") + (percep / Decimal("100")))
                    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

                    nom_orig = str(p.get("nombre", ""))
                    if es_resumen:
                        total_pesos_de_usd += monto_en_pesos
                        total_usd_pesificado += faltante
                        nom_base = re.sub(
                            r"\s*\(en d[oó]lares\)", "", nom_orig, flags=re.IGNORECASE
                        ).strip()
                    else:
                        suscripciones_pesos_de_usd += monto_en_pesos
                        suscripciones_usd_pesificadas += faltante
                        nom_base = nom_orig.strip()
                    nom_pesificado = f"Parte en dólares de {nom_base} que se paga con pesos"

                    monto_usd_val = int(faltante) if faltante == int(faltante) else faltante
                    cot_val = int(cot) if cot == int(cot) else cot
                    percep_val = int(percep) if percep == int(percep) else percep

                    items_dolares_con_pesos.append({
                        "id": f"{p.get('id')}-pesificado",
                        "tipo": "dolares_con_pesos",
                        "nombre": nom_pesificado,
                        "monto": monto_en_pesos,
                        "fecha_cobro": str(p.get("fecha_cobro")),
                        "monto_usd": monto_usd_val,
                        "cotizacion": cot_val,
                        "percepcion": percep_val or None,
                    })
            else:
                no_convertible_usd_total += faltante

    # El libre en dólares es saldo_usd − lo cubierto con dólares − lo no convertible.
    libre_usd = saldo_total["usd"] - cubierto_usd_total - no_convertible_usd_total
    cuotas_pendientes_usd = max(Decimal("0.00"), cuotas_pendientes_usd - total_usd_pesificado)
    suscripciones_pendientes_usd = max(
        Decimal("0.00"), suscripciones_pendientes_usd - suscripciones_usd_pesificadas
    )

    # Procesar compromisos en pesos
    pagos_ars = [p for p in pagos_validos if str(p.get("moneda", "")).lower() == "ars"]
    compromisos_ars: List[Dict[str, Any]] = []
    cuotas_pendientes_ars = Decimal("0.00")
    suscripciones_pendientes_ars = Decimal("0.00")
    facturas_pendientes_ars = Decimal("0.00")
    deudas_pendientes_ars = Decimal("0.00")

    for p in pagos_ars:
        monto_dec = Decimal(str(p.get("monto") or 0))
        if p.get("tipo") in ("cuota", "resumen_tarjeta"):
            cuotas_pendientes_ars += monto_dec
        elif p.get("tipo") == "suscripcion":
            suscripciones_pendientes_ars += monto_dec
        elif p.get("tipo") == "factura":
            facturas_pendientes_ars += monto_dec
        elif p.get("tipo") == "deuda":
            deudas_pendientes_ars += monto_dec

        compromisos_ars.append({
            "id": str(p.get("id")),
            "tipo": str(p.get("tipo")),
            "nombre": str(p.get("nombre")),
            "monto": monto_dec,
            "fecha_cobro": str(p.get("fecha_cobro")),
        })

    for item_dolar in items_dolares_con_pesos:
        compromisos_ars.append(item_dolar)

    cuotas_pendientes_ars += total_pesos_de_usd
    suscripciones_pendientes_ars += suscripciones_pesos_de_usd
    libre_ars = (
        saldo_total["ars"] - cuotas_pendientes_ars - suscripciones_pendientes_ars
        - facturas_pendientes_ars - deudas_pendientes_ars
    )

    return {
        "ars": {
            "saldo_total": saldo_total["ars"],
            "cuotas_pendientes": cuotas_pendientes_ars,
            "suscripciones_pendientes": suscripciones_pendientes_ars,
            "facturas_pendientes": facturas_pendientes_ars,
            "deudas_pendientes": deudas_pendientes_ars,
            "saldo_disponible": libre_ars,
            "compromisos": compromisos_ars,
        },
        "usd": {
            "saldo_total": saldo_total["usd"],
            "cuotas_pendientes": cuotas_pendientes_usd,
            "suscripciones_pendientes": suscripciones_pendientes_usd,
            "facturas_pendientes": facturas_pendientes_usd,
            "deudas_pendientes": deudas_pendientes_usd,
            "saldo_disponible": libre_usd,
            "compromisos": compromisos_usd,
        },
    }
