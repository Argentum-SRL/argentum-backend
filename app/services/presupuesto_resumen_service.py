"""Servicio de lectura para el resumen superior de Presupuestos (Parte P)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto import (
    EstadoPresupuesto,
    PeriodoPresupuestoTipo,
    Presupuesto,
)
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services.definiciones_service import condicion_gasto
from app.services import presupuesto_service
from app.utils.fecha import hoy_argentina


def obtener_resumen_presupuestos(
    db: Session,
    usuario_id: UUID,
    hoy: Optional[date] = None,
) -> dict:
    """
    Calcula el resumen superior de Presupuestos sin crear ni modificar períodos.

    - Gastado, límite y porcentaje consideran solo presupuestos activos
      "De cobro a cobro" (periodo mensual) con período actual existente.
    - Por moneda, cada gasto que cae en algún presupuesto mensual cuenta una
      sola vez aunque coincida con varios presupuestos.
    - en_riesgo aplica sobre todos los activos (incluye semanales y quincenales)
      la misma regla portada de src/pages/app/presupuestos/resumenPresupuestos.ts.
    """
    ref_hoy = hoy or hoy_argentina()
    usuario = db.get(Usuario, usuario_id)

    stmt = (
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.categorias),
            selectinload(Presupuesto.periodos),
            joinedload(Presupuesto.usuario),
        )
        .where(
            Presupuesto.usuario_id == usuario_id,
            Presupuesto.estado == EstadoPresupuesto.ACTIVO,
        )
    )
    activos = list(db.execute(stmt).scalars().unique().all())

    # 1. En riesgo (regla portada exacta de resumenPresupuestos.ts:enRiesgo)
    en_riesgo = 0
    mensuales_por_moneda: dict[str, list[tuple[Presupuesto, PeriodoPresupuesto]]] = {}

    for p in activos:
        periodo = presupuesto_service.obtener_periodo_activo(db, p, hoy=ref_hoy)
        if periodo is None:
            continue

        limite_per = Decimal(str(periodo.monto_limite or 0))
        if limite_per > Decimal("0"):
            uso = presupuesto_service.uso_periodo(
                db, p, periodo, hoy=ref_hoy, usuario=usuario
            )
            avisos = p.alertas_porcentajes
            primer_aviso = min(avisos) if avisos else 80
            if uso.porcentaje >= primer_aviso:
                en_riesgo += 1

        if p.periodo == PeriodoPresupuestoTipo.MENSUAL:
            m_str = p.moneda.value if hasattr(p.moneda, "value") else str(p.moneda)
            mensuales_por_moneda.setdefault(m_str, []).append((p, periodo))

    orden_monedas = [
        m for m in ("ARS", "USD") if m in mensuales_por_moneda
    ] + sorted(m for m in mensuales_por_moneda if m not in ("ARS", "USD"))

    gastado_lista: list[dict] = []
    limite_lista: list[dict] = []
    totales_por_moneda: dict[str, tuple[Decimal, Decimal]] = {}

    for moneda_str in orden_monedas:
        pares = mensuales_por_moneda[moneda_str]
        limite_total = sum(
            (Decimal(str(per.monto_limite)) for _, per in pares),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        clausulas = []
        for p, per in pares:
            cond_cats = presupuesto_service.condiciones_categorias(p.categorias)
            if not cond_cats:
                continue
            cond_base = condicion_gasto(
                usuario_id,
                desde=per.fecha_inicio,
                hasta=per.fecha_fin,
                hoy=ref_hoy,
            )
            clausulas.append(and_(cond_base, or_(*cond_cats)))

        if clausulas:
            rows_raw = db.execute(
                select(
                    Transaccion.id,
                    Transaccion.monto,
                    Transaccion.moneda,
                    Transaccion.fecha,
                    Transaccion.cotizacion_aplicada,
                ).where(or_(*clausulas))
            ).all()
            vistos: set[UUID] = set()
            rows_unicas = []
            for r in rows_raw:
                if r.id not in vistos:
                    vistos.add(r.id)
                    rows_unicas.append(r)
            calculado = presupuesto_service._sumar_filas_gasto(
                db, rows_unicas, moneda_str, usuario_id, usuario
            )
            gastado_dec = (
                Decimal(str(calculado))
                if calculado >= Decimal("0")
                else Decimal("0.00")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            gastado_dec = Decimal("0.00")

        gastado_lista.append({"moneda": moneda_str, "monto": gastado_dec})
        limite_lista.append({"moneda": moneda_str, "monto": limite_total})
        totales_por_moneda[moneda_str] = (gastado_dec, limite_total)

    cantidad_cobro_a_cobro = sum(len(v) for v in mensuales_por_moneda.values())
    moneda_principal = "ARS"
    if usuario is not None and getattr(usuario, "moneda_principal", None) is not None:
        mp = usuario.moneda_principal
        moneda_principal = mp.value if hasattr(mp, "value") else str(mp)

    porcentaje: Optional[Decimal] = None
    if moneda_principal in totales_por_moneda:
        g_ppal, l_ppal = totales_por_moneda[moneda_principal]
        if l_ppal > Decimal("0"):
            porcentaje = (
                (g_ppal / l_ppal) * Decimal("100")
            ).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

    return {
        "cantidad_cobro_a_cobro": cantidad_cobro_a_cobro,
        "gastado": gastado_lista,
        "limite": limite_lista,
        "porcentaje": porcentaje,
        "en_riesgo": en_riesgo,
    }
