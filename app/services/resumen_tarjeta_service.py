"""
Servicio para el cálculo y consulta del resumen de tarjetas de crédito.
"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Callable, Iterable, TypeVar
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, joinedload

from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import (
    EstadoSaldoArrastrado,
    SaldoArrastradoTarjeta,
)
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import EstadoVerificacionTransaccion, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.tarjeta_credito import (
    BloqueResumenMoneda,
    CuotaResumen,
    ItemSaldoArrastrado,
    ResumenAnterior,
    ResumenFuturo,
    ResumenTarjeta,
)
from app.services.tarjeta_service import (
    MESES_ES,
    get_info_transaccion,
)
from app.services import calendario_tarjeta_service
from app.services.pesificacion_service import cotizacion_pesificacion
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina

logger = logging.getLogger(__name__)


def _tabla_saldo_arrastrado_existe(db: Session) -> bool:
    try:
        from sqlalchemy import inspect
        return inspect(db.connection()).has_table("saldos_arrastrados_tarjeta")
    except Exception:
        # Se ignora: si la sesión o el motor de prueba no soporta inspección de tablas, se asume que no existe.
        return False



def _asignar_indice_resumen(
    f_cuota: date,
    lista_resumenes: list[tuple[date, date]],
) -> int:
    """
    Asigna una fecha de vencimiento de cuota al índice de resumen correspondiente
    dentro de lista_resumenes [(cierre, vencimiento)].

    Orden de prioridad:
    1. Coincidencia exacta con un vencimiento del calendario real (incluye regla
       dia_semana y excepciones puntuales de fechas_resumen_tarjeta).
    2. Mismo (año, mes) que el vencimiento del resumen (protege cuotas ya pagadas
       cuyo día de vencimiento quedó con una regla anterior tras cambiar las fechas
       de la tarjeta, evitando que se corran al resumen del mes siguiente).
    3. Resumen con vencimiento más cercano en días (respaldo ante corrimientos de
       fin de mes por feriados/fines de semana).
    """
    for idx, (_, venc) in enumerate(lista_resumenes):
        if f_cuota == venc:
            return idx

    mismo_mes = [
        (abs((f_cuota - venc).days), idx)
        for idx, (_, venc) in enumerate(lista_resumenes)
        if venc.year == f_cuota.year and venc.month == f_cuota.month
    ]
    if mismo_mes:
        mismo_mes.sort()
        return mismo_mes[0][1]

    mejor_idx = 0
    mejor_clave: tuple[int, int] | None = None
    for idx, (_, venc) in enumerate(lista_resumenes):
        dist = abs((f_cuota - venc).days)
        antes = 0 if venc >= f_cuota else 1
        clave = (dist, antes)
        if mejor_clave is None or clave < mejor_clave:
            mejor_clave = clave
            mejor_idx = idx
    return mejor_idx


_T = TypeVar("_T")


def filtrar_por_resumen_hasta(
    tarjeta: TarjetaCredito,
    limite_vencimiento: date,
    items: list[_T],
    obtener_fecha: Callable[[_T], date],
) -> list[_T]:
    """
    Filtra los ítems (cuotas o saldos arrastrados) cuyo resumen asignado según el
    calendario real de la tarjeta sea igual o anterior al de limite_vencimiento.

    Garantiza paridad 100% entre calcular_resumen_actual y pagar_resumen_tarjeta
    incluso cuando se cambió el día de vencimiento de la tarjeta y quedaron cuotas
    del mismo mes unos días después de limite_vencimiento (p.ej. cuota 11/12 en
    resumen con vencimiento 04/12).
    """
    if not items or not isinstance(limite_vencimiento, date):
        return items

    fechas_posteriores = [
        f
        for it in items
        if isinstance((f := obtener_fecha(it)), date) and f > limite_vencimiento
    ]
    if not fechas_posteriores:
        return items

    fechas_validas = [limite_vencimiento] + [
        f for it in items if isinstance((f := obtener_fecha(it)), date)
    ]
    min_f = min(fechas_validas)
    max_f = max(fechas_validas)
    desde_cal = date(min_f.year, min_f.month, 1) - relativedelta(months=2)
    hasta_cal = date(max_f.year, max_f.month, 1) + relativedelta(months=2)
    lista_resumenes = calendario_tarjeta_service.resumenes(tarjeta, desde_cal, hasta_cal)
    if not lista_resumenes:
        return [
            it
            for it in items
            if not isinstance((f := obtener_fecha(it)), date) or f <= limite_vencimiento
        ]

    idx_limite = next(
        (i for i, (_, v) in enumerate(lista_resumenes) if v == limite_vencimiento),
        None,
    )
    if idx_limite is None:
        idx_limite = _asignar_indice_resumen(limite_vencimiento, lista_resumenes)

    resultado: list[_T] = []
    for it in items:
        f = obtener_fecha(it)
        if not isinstance(f, date) or f <= limite_vencimiento:
            resultado.append(it)
        elif _asignar_indice_resumen(f, lista_resumenes) <= idx_limite:
            resultado.append(it)
    return resultado


def es_del_mismo_resumen(
    tarjeta: TarjetaCredito,
    fecha: date,
    vencimiento: date,
) -> bool:
    """
    Indica si fecha pertenece al mismo resumen que vencimiento según el
    calendario real de la tarjeta.

    Distingue dos resúmenes que vencen en el mismo mes (p.ej. 02/04 y 30/04)
    y también reconoce el mismo resumen cuando se cambió el día de vencimiento
    de la tarjeta (p.ej. saldo del 11/12 y resumen del 18/12).
    """
    if fecha == vencimiento:
        return True
    if fecha.year != vencimiento.year or fecha.month != vencimiento.month:
        return False

    inicio_mes = date(vencimiento.year, vencimiento.month, 1)
    desde_cal = inicio_mes - relativedelta(months=2)
    hasta_cal = inicio_mes + relativedelta(months=2)
    lista_resumenes = calendario_tarjeta_service.resumenes(tarjeta, desde_cal, hasta_cal)
    if not lista_resumenes:
        return True

    return _asignar_indice_resumen(fecha, lista_resumenes) == _asignar_indice_resumen(
        vencimiento, lista_resumenes
    )


def pago_minimo_estimado(
    cuotas: Iterable[tuple[Decimal, int, str | None, str | None]],
    saldo_arrastrado: Decimal,
    deuda_vencida: Decimal,
    total_a_pagar: Decimal,
) -> Decimal:
    """
    Calcula el pago mínimo estimado de una moneda en un resumen:
    10% consumos de un pago y del saldo financiado, 60% cuotas del período,
    y 100% de cargos, comisiones, intereses y deuda vencida impaga.
    """
    minimo = Decimal("0")
    for monto, total_cuotas, descripcion, subcategoria_nombre in cuotas:
        sub_nom = (subcategoria_nombre or "").lower()
        desc_nom = (descripcion or "").lower()
        es_cargo_interes = any(
            k in sub_nom or k in desc_nom
            for k in ["interes", "comision", "cargo", "impuesto"]
        )
        if es_cargo_interes:
            minimo += monto
        elif total_cuotas == 1:
            minimo += monto * Decimal("0.10")
        else:
            minimo += monto * Decimal("0.60")
    minimo += saldo_arrastrado * Decimal("0.10")
    minimo += deuda_vencida
    minimo = min(minimo, total_a_pagar)
    return max(Decimal("0"), minimo).quantize(Decimal("0.01"))


def calcular_resumen_actual(db: Session, tarjeta: TarjetaCredito, cuotas_preloaded: list[Cuota] = None) -> ResumenTarjeta:
    hoy = hoy_argentina()

    # ── Calcular fecha de vencimiento próximo (ajustada a día hábil) ─────────────
    fecha_vencimiento_proximo = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)

    # ── Calcular fecha de cierre próximo ──────────────────
    # El cierre debe corresponder al período de vencimiento próximo (sin ajuste hábil)
    fecha_cierre_proximo = calendario_tarjeta_service.cierre_de_vencimiento(
        tarjeta, fecha_vencimiento_proximo
    )

    # ── Obtener todas las cuotas de esta tarjeta (incluidas las del último año) ──
    one_year_ago = hoy - relativedelta(years=1)
    if cuotas_preloaded is not None:
        cuotas = cuotas_preloaded
    else:
        # Cuota -> GrupoCuotas (tarjeta_id) -> filtrar por tarjeta
        cuotas = (
            db.query(Cuota)
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .options(
                joinedload(Cuota.transaccion).joinedload(Transaccion.subcategoria),
                joinedload(Cuota.grupo)
            )
            .filter(
                GrupoCuotas.tarjeta_id == tarjeta.id,
                Cuota.fecha_vencimiento >= one_year_ago
            )
            .order_by(Cuota.fecha_vencimiento)
            .all()
        )

    # ── Agrupar cuotas por período usando el calendario real de la tarjeta ──
    fechas_ref = [one_year_ago, fecha_vencimiento_proximo]
    if cuotas:
        fechas_ref.append(min(c.fecha_vencimiento for c in cuotas))
        fechas_ref.append(max(c.fecha_vencimiento for c in cuotas))
    min_ref = min(fechas_ref)
    max_ref = max(fechas_ref)
    desde_cal = date(min_ref.year, min_ref.month, 1) - relativedelta(months=2)
    hasta_cal = date(max_ref.year, max_ref.month, 1) + relativedelta(months=2)
    lista_resumenes = calendario_tarjeta_service.resumenes(tarjeta, desde_cal, hasta_cal)

    idx_actual = next(
        (i for i, (_, v) in enumerate(lista_resumenes) if v == fecha_vencimiento_proximo),
        None,
    )
    if idx_actual is None:
        idx_actual = _asignar_indice_resumen(fecha_vencimiento_proximo, lista_resumenes)

    cuotas_actual = []
    cuotas_siguiente = []
    anteriores_dict: dict[str, dict] = {}
    futuros_dict: dict[str, dict] = {}

    for cuota in cuotas:
        grupo = cuota.grupo
        total_cuotas = grupo.cantidad_cuotas if grupo else 1

        desc_final, sub_nombre = get_info_transaccion(cuota)
        
        cuota_moneda = (
            grupo.moneda.value if hasattr(grupo.moneda, "value") else str(grupo.moneda)
        ) if (grupo and grupo.moneda) else (
            tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)
        )

        cuota_data = CuotaResumen(
            id=cuota.transaccion_id,
            descripcion=desc_final,
            subcategoria_nombre=sub_nombre,
            numero_cuota=cuota.numero_cuota,
            total_cuotas=total_cuotas,
            monto=monto_efectivo_cuota(cuota),
            moneda=cuota_moneda,
            fecha_vencimiento=cuota.fecha_vencimiento,
            pagada=cuota.pagada,
            suscripcion_id=cuota.transaccion.suscripcion_id if cuota.transaccion else None,
        )

        f_cuota = cuota.fecha_vencimiento
        idx_cuota = _asignar_indice_resumen(f_cuota, lista_resumenes)

        if idx_cuota == idx_actual:
            # Resumen actual: cae en el período propio del resumen actual
            cuotas_actual.append(cuota_data)
        elif idx_cuota == idx_actual + 1:
            # Resumen siguiente: cae en el período propio del próximo resumen
            cuotas_siguiente.append(cuota_data)
        elif idx_cuota < idx_actual:
            # Resumen anterior: usar cierre y vencimiento reales del calendario
            cierre_date, p_venc = lista_resumenes[idx_cuota]
            p_year, p_month = p_venc.year, p_venc.month
            venc_key = p_venc.isoformat()
            nombre_mes_es = MESES_ES.get(p_venc.strftime("%B"), p_venc.strftime("%B"))
            mes_label = f"{nombre_mes_es} {p_year}"

            if venc_key not in anteriores_dict:
                anteriores_dict[venc_key] = {
                    "mes": mes_label,
                    "fecha_vencimiento": p_venc,
                    "fecha_cierre": cierre_date,
                    "total": Decimal(0),
                    "moneda": tarjeta.moneda.value,
                    "pagado": True,
                    "cuotas": [],
                    "total_ars": Decimal(0),
                    "total_usd": Decimal(0),
                    "totales_por_moneda": {"ARS": Decimal(0), "USD": Decimal(0)}
                }

            # Tarea 2.3: Separar por moneda en resúmenes anteriores (no mezclar ARS + USD)
            if cuota_data.moneda == "ARS":
                anteriores_dict[venc_key]["total_ars"] += cuota_data.monto
                anteriores_dict[venc_key]["totales_por_moneda"]["ARS"] += cuota_data.monto
            elif cuota_data.moneda == "USD":
                anteriores_dict[venc_key]["total_usd"] += cuota_data.monto
                anteriores_dict[venc_key]["totales_por_moneda"]["USD"] += cuota_data.monto

            if cuota_data.moneda == tarjeta.moneda.value:
                anteriores_dict[venc_key]["total"] += cuota_data.monto

            if not cuota.pagada:
                anteriores_dict[venc_key]["pagado"] = False
            anteriores_dict[venc_key]["cuotas"].append(cuota_data)
        else:
            # Resumen futuro: usar vencimiento real del calendario
            _, p_venc = lista_resumenes[idx_cuota]
            p_year, p_month = p_venc.year, p_venc.month
            mes_key = p_venc.isoformat()
            nombre_mes_es = MESES_ES.get(p_venc.strftime("%B"), p_venc.strftime("%B"))
            mes_label = f"{nombre_mes_es} {p_year}"

            if mes_key not in futuros_dict:
                futuros_dict[mes_key] = {
                    "mes": mes_label,
                    "mes_fecha": date(p_year, p_month, 1),
                    "total": Decimal(0),
                    "moneda": tarjeta.moneda.value,
                    "cantidad_cuotas": 0,
                    "cuotas": [],
                    "total_ars": Decimal(0),
                    "total_usd": Decimal(0),
                    "totales_por_moneda": {"ARS": Decimal(0), "USD": Decimal(0)}
                }

            # Tarea 2.3: Separar por moneda en resúmenes futuros
            if cuota_data.moneda == "ARS":
                futuros_dict[mes_key]["total_ars"] += cuota_data.monto
                futuros_dict[mes_key]["totales_por_moneda"]["ARS"] += cuota_data.monto
            elif cuota_data.moneda == "USD":
                futuros_dict[mes_key]["total_usd"] += cuota_data.monto
                futuros_dict[mes_key]["totales_por_moneda"]["USD"] += cuota_data.monto

            if cuota_data.moneda == tarjeta.moneda.value:
                futuros_dict[mes_key]["total"] += cuota_data.monto

            futuros_dict[mes_key]["cantidad_cuotas"] += 1
            futuros_dict[mes_key]["cuotas"].append(cuota_data)

    resumenes_anteriores = [
        ResumenAnterior(**v)
        for v in sorted(anteriores_dict.values(), key=lambda x: x["fecha_vencimiento"])
    ]

    resumenes_futuros = [
        ResumenFuturo(**v)
        for v in sorted(futuros_dict.values(), key=lambda x: x["mes_fecha"])
    ]

    tarjeta_moneda_str = tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)
    # Excluir cuotas ya pagadas de los totales pendientes del resumen actual y siguiente
    total_actual_tarjeta = sum(c.monto for c in cuotas_actual if c.moneda == tarjeta_moneda_str and not c.pagada)
    total_sig_tarjeta = sum(c.monto for c in cuotas_siguiente if c.moneda == tarjeta_moneda_str and not c.pagada)
    total_actual_ars = sum(c.monto for c in cuotas_actual if c.moneda == "ARS" and not c.pagada)
    total_actual_usd = sum(c.monto for c in cuotas_actual if c.moneda == "USD" and not c.pagada)
    total_sig_ars = sum(c.monto for c in cuotas_siguiente if c.moneda == "ARS" and not c.pagada)
    total_sig_usd = sum(c.monto for c in cuotas_siguiente if c.moneda == "USD" and not c.pagada)

    # Totales originales completos (incluyendo pagadas) para referencia en UI
    total_orig_actual = sum(c.monto for c in cuotas_actual if c.moneda == tarjeta_moneda_str)
    total_orig_sig = sum(c.monto for c in cuotas_siguiente if c.moneda == tarjeta_moneda_str)
    total_orig_actual_ars = sum(c.monto for c in cuotas_actual if c.moneda == "ARS")
    total_orig_actual_usd = sum(c.monto for c in cuotas_actual if c.moneda == "USD")

    # Deuda vencida impaga de resúmenes anteriores desglosada por moneda
    total_deuda_vencida_ars = sum(
        c.monto
        for ra in resumenes_anteriores
        for c in ra.cuotas
        if not c.pagada and c.moneda == "ARS"
    )
    total_deuda_vencida_usd = sum(
        c.monto
        for ra in resumenes_anteriores
        for c in ra.cuotas
        if not c.pagada and c.moneda == "USD"
    )
    total_deuda_vencida_anterior = total_deuda_vencida_ars if tarjeta_moneda_str == "ARS" else total_deuda_vencida_usd

    # Saldos arrastrados (financiados) activos de resúmenes anteriores o del actual
    if _tabla_saldo_arrastrado_existe(db):
        saldos_activos = (
            db.query(SaldoArrastradoTarjeta)
            .filter(
                SaldoArrastradoTarjeta.tarjeta_id == tarjeta.id,
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
                SaldoArrastradoTarjeta.fecha_vencimiento_resumen <= fecha_vencimiento_proximo
            )
            .order_by(SaldoArrastradoTarjeta.fecha_vencimiento_resumen.asc())
            .all()
        )
    else:
        saldos_activos = []

    items_saldo: list[ItemSaldoArrastrado] = []
    items_saldo_ars: list[ItemSaldoArrastrado] = []
    items_saldo_usd: list[ItemSaldoArrastrado] = []
    total_saldo_arrastrado_ars = Decimal("0")
    total_saldo_arrastrado_usd = Decimal("0")

    for s in saldos_activos:
        s_moneda = s.moneda.value if hasattr(s.moneda, "value") else str(s.moneda)
        f_orig = s.fecha_vencimiento_resumen
        nombre_mes = MESES_ES.get(f_orig.strftime("%B"), f_orig.strftime("%B"))
        item = ItemSaldoArrastrado(
            id=s.id,
            fecha_vencimiento_origen=f_orig,
            monto_inicial=s.monto_inicial,
            monto_restante=s.monto_restante,
            moneda=s_moneda,
            descripcion=f"Saldo financiado resumen {nombre_mes} {f_orig.year}"
        )
        if s_moneda == "ARS":
            total_saldo_arrastrado_ars += s.monto_restante
            items_saldo_ars.append(item)
        elif s_moneda == "USD":
            total_saldo_arrastrado_usd += s.monto_restante
            items_saldo_usd.append(item)

        if s_moneda == tarjeta_moneda_str:
            items_saldo.append(item)

    total_saldo_arrastrado = total_saldo_arrastrado_ars if tarjeta_moneda_str == "ARS" else total_saldo_arrastrado_usd

    # Total a pagar del resumen actual por moneda
    total_a_pagar_ars = total_actual_ars + total_deuda_vencida_ars + total_saldo_arrastrado_ars
    total_a_pagar_usd = total_actual_usd + total_deuda_vencida_usd + total_saldo_arrastrado_usd
    total_a_pagar_resumen_actual = total_a_pagar_ars if tarjeta_moneda_str == "ARS" else total_a_pagar_usd

    # Fórmula estándar de pago mínimo estimado (Tarea 4.1)
    minimo_ars = pago_minimo_estimado(
        (
            (c.monto, c.total_cuotas, c.descripcion, c.subcategoria_nombre)
            for c in cuotas_actual
            if c.moneda == "ARS" and not c.pagada
        ),
        total_saldo_arrastrado_ars,
        total_deuda_vencida_ars,
        total_a_pagar_ars,
    )
    minimo_usd = pago_minimo_estimado(
        (
            (c.monto, c.total_cuotas, c.descripcion, c.subcategoria_nombre)
            for c in cuotas_actual
            if c.moneda == "USD" and not c.pagada
        ),
        total_saldo_arrastrado_usd,
        total_deuda_vencida_usd,
        total_a_pagar_usd,
    )

    pago_minimo_tarjeta = minimo_ars if tarjeta_moneda_str == "ARS" else minimo_usd

    # Tarea 2.5: Cotización oficial y percepción para el total en dólares
    cot_oficial_val, _ = cotizacion_pesificacion(db, hoy, fecha_vencimiento_proximo)

    porcentaje_percep = getattr(tarjeta, "percepcion_moneda_extranjera", Decimal("30.00"))
    total_estimado_ars = None
    if cot_oficial_val is not None and total_a_pagar_usd > Decimal("0"):
        monto_conv = total_a_pagar_usd * cot_oficial_val
        monto_percep = monto_conv * (porcentaje_percep / Decimal("100"))
        total_estimado_ars = (monto_conv + monto_percep).quantize(Decimal("0.01"))

    bloque_ars = BloqueResumenMoneda(
        moneda="ARS",
        total_cuotas_periodo=total_actual_ars,
        total_original_periodo=total_orig_actual_ars,
        total_deuda_vencida_anterior=total_deuda_vencida_ars,
        saldo_arrastrado_impago=total_saldo_arrastrado_ars,
        items_saldo_arrastrado=items_saldo_ars,
        total_a_pagar=total_a_pagar_ars,
        pago_minimo_estimado=minimo_ars
    )

    bloque_usd = BloqueResumenMoneda(
        moneda="USD",
        total_cuotas_periodo=total_actual_usd,
        total_original_periodo=total_orig_actual_usd,
        total_deuda_vencida_anterior=total_deuda_vencida_usd,
        saldo_arrastrado_impago=total_saldo_arrastrado_usd,
        items_saldo_arrastrado=items_saldo_usd,
        total_a_pagar=total_a_pagar_usd,
        pago_minimo_estimado=minimo_usd,
        cotizacion_oficial_estimada=cot_oficial_val,
        porcentaje_percepcion=porcentaje_percep,
        total_estimado_ars=total_estimado_ars
    )

    totales_por_moneda = {
        "ARS": bloque_ars,
        "USD": bloque_usd
    }

    return ResumenTarjeta(
        fecha_cierre_proximo=fecha_cierre_proximo,
        fecha_vencimiento_proximo=fecha_vencimiento_proximo,
        total_comprometido_resumen_actual=total_actual_tarjeta,
        total_comprometido_resumen_siguiente=total_sig_tarjeta,
        total_original_resumen_actual=total_orig_actual,
        total_original_resumen_siguiente=total_orig_sig,
        total_deuda_vencida_anterior=total_deuda_vencida_anterior,
        saldo_arrastrado_impago=total_saldo_arrastrado,
        items_saldo_arrastrado=items_saldo,
        total_a_pagar_resumen_actual=total_a_pagar_resumen_actual,
        pago_minimo_estimado=pago_minimo_tarjeta,
        pago_minimo_es_estimado=True,
        pago_minimo_aclaracion="Monto de referencia orientativo. El valor definitivo lo establece la entidad bancaria en el resumen de cuenta.",
        total_actual_ars=total_actual_ars,
        total_actual_usd=total_actual_usd,
        total_siguiente_ars=total_sig_ars,
        total_siguiente_usd=total_sig_usd,
        totales_moneda_actual={"ARS": total_actual_ars, "USD": total_actual_usd},
        totales_moneda_siguiente={"ARS": total_sig_ars, "USD": total_sig_usd},
        totales_por_moneda=totales_por_moneda,
        cuotas_resumen_actual=cuotas_actual,
        cuotas_resumen_siguiente=cuotas_siguiente,
        resumenes_futuros=resumenes_futuros,
        resumenes_anteriores=resumenes_anteriores
    )


def tiene_pago_confirmado_en_moneda(
    db: Session,
    tarjeta_id: UUID,
    vencimiento: date,
    moneda: Moneda,
) -> bool:
    """Indica si ese vencimiento y moneda ya tienen un pago confirmado."""
    return (
        db.query(Transaccion.id)
        .filter(
            Transaccion.tarjeta_id == tarjeta_id,
            Transaccion.pago_resumen_vencimiento == vencimiento,
            Transaccion.tipo == TipoTransaccion.EGRESO,
            or_(
                Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
            or_(
                Transaccion.moneda_original == moneda,
                and_(
                    Transaccion.moneda_original.is_(None),
                    Transaccion.moneda == moneda,
                ),
            ),
        )
        .first()
        is not None
    )


def tiene_impuesto_aparte(db: Session, pago_id: UUID) -> bool:
    """Pago viejo de dólares con pesos que guardó el impuesto en su propio renglón."""
    return (
        db.query(Transaccion.id).filter(Transaccion.pago_origen_id == pago_id).first() is not None
    )
