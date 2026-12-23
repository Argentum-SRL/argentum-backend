"""
Deudas en Análisis (7.1 T4b).

- Línea propia con signo: lo que prestaste, te devolvieron, te prestaron y devolviste en la
  ventana de Análisis. No es gasto ni ingreso (definiciones_service), por eso no entra en los
  totales, en las categorías ni en el balance: se muestra aparte, con signo (lo que sale de tus
  cuentas, negativo; lo que entra, positivo). El costo de las cuotas ya está como gasto en
  Banco > Intereses y el perdón, como gasto o ingreso en Otros; el cierre del perdón no mueve
  plata y no aparece.
- Proyección de compromisos: las cuotas que faltan de cada préstamo o adelanto que debés, del
  resumen único de deudas (P5), van a las cuotas de cada ciclo (lo atrasado, al ciclo de hoy) y
  cada préstamo suma su plan a los planes activos. Lo que te deben nunca suma (P4).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models.deuda import (
    ROL_COBRADO,
    ROL_DEVUELTO,
    ROL_PEDIDO,
    ROL_PRESTADO,
    MovimientoDeuda,
    TipoMovimientoDeuda,
)
from app.models.division import PASE_PERDON, AnotacionDivision, PaseDivision
from app.models.transaccion import EstadoVerificacionTransaccion, Transaccion
from app.services.analisis_ciclos_service import MESES_CORTOS, convertir_movimiento, obtener_mapa_cotizaciones
from app.services.deudas import resumen_deudas
from app.services.excel_estilos import mes_corto
from app.services.perfil_financiero_textos import mes_txt

CERO = Decimal("0")

# Orden y signo de cada línea: lo que sale de tus cuentas resta, lo que entra suma.
LINEAS_DEUDAS: tuple[tuple[str, str, int], ...] = (
    (ROL_PRESTADO, "Prestaste", -1),
    (ROL_COBRADO, "Te devolvieron", 1),
    (ROL_PEDIDO, "Te prestaron", 1),
    (ROL_DEVUELTO, "Devolviste", -1),
)
ACLARACION_DEUDAS = "No es gasto ni ingreso: es plata prestada o devuelta."


def cond_movimientos_de_deudas(
    usuario_id: UUID,
    desde: date,
    hasta: date,
    billetera_id: Optional[UUID] = None,
) -> Any:
    """
    La parte de una deuda que movió plata entre `desde` y `hasta`: confirmada y sin el cierre de
    un perdón (ese cierre no mueve plata; lo perdonado ya cuenta como gasto o ingreso).
    """
    cierre_perdon = select(MovimientoDeuda.id).where(
        MovimientoDeuda.usuario_id == usuario_id,
        MovimientoDeuda.tipo == TipoMovimientoDeuda.PERDON,
    )
    cierre_perdon_grupo = (
        select(AnotacionDivision.id)
        .join(PaseDivision, AnotacionDivision.pase_id == PaseDivision.id)
        .where(
            AnotacionDivision.usuario_id == usuario_id,
            PaseDivision.tipo == PASE_PERDON,
        )
    )
    conds = [
        Transaccion.usuario_id == usuario_id,
        Transaccion.rol_deuda.in_([rol for rol, _e, _s in LINEAS_DEUDAS]),
        Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
        Transaccion.fecha >= desde,
        Transaccion.fecha <= hasta,
        or_(
            Transaccion.movimiento_deuda_id.is_(None),
            Transaccion.movimiento_deuda_id.not_in(cierre_perdon),
        ),
        # División de gastos (7.14 D2): "Te cubrieron" (pedido marcado) no entró plata real.
        or_(
            Transaccion.anotacion_division_id.is_(None),
            Transaccion.rol_deuda != ROL_PEDIDO,
        ),
        # División de gastos (7.14 D2): el cierre de un perdón del grupo no movió plata.
        or_(
            Transaccion.anotacion_division_id.is_(None),
            Transaccion.rol_deuda.not_in((ROL_COBRADO, ROL_DEVUELTO)),
            Transaccion.anotacion_division_id.not_in(cierre_perdon_grupo),
        ),
    ]
    if billetera_id is not None:
        conds.append(Transaccion.billetera_id == billetera_id)
    return and_(*conds)


def lineas_deudas(
    db: Session,
    usuario_id: UUID,
    desde: date,
    hasta: date,
    modo: str,
    billetera_id: Optional[UUID] = None,
    solo_gastos: bool = False,
    ref_hoy: Optional[date] = None,
    ipc_hoy: Optional[Dict[str, Decimal]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Línea propia de deudas de Análisis, con signo, en la moneda visual. None si la vista es
    solo de gastos (filtro por categoría, tarjeta o naturaleza) o si no hubo nada.
    """
    if solo_gastos or hasta < desde:
        return None
    filas = db.execute(
        select(
            Transaccion.rol_deuda,
            Transaccion.fecha,
            Transaccion.moneda,
            func.coalesce(func.sum(Transaccion.monto), 0),
            func.count(Transaccion.id),
        )
        .where(cond_movimientos_de_deudas(usuario_id, desde, hasta, billetera_id))
        .group_by(Transaccion.rol_deuda, Transaccion.fecha, Transaccion.moneda)
    ).all()
    if not filas:
        return None
    cotizaciones = obtener_mapa_cotizaciones(db, modo, {f[1] for f in filas})
    montos: Dict[str, Decimal] = {}
    cantidades: Dict[str, int] = {}
    for rol, fecha, moneda, monto, cant in filas:
        m_code = moneda.value if hasattr(moneda, "value") else str(moneda)
        conv, _falta = convertir_movimiento(
            Decimal(str(monto)), m_code, fecha, modo, cotizaciones, ipc_hoy=ipc_hoy, ref_hoy=ref_hoy
        )
        if conv is None:
            continue
        montos[rol] = montos.get(rol, CERO) + conv
        cantidades[rol] = cantidades.get(rol, 0) + int(cant or 0)

    lineas: List[Dict[str, Any]] = []
    neto = CERO
    for rol, etiqueta, signo in LINEAS_DEUDAS:
        monto = montos.get(rol, CERO)
        if monto <= CERO:
            continue
        con_signo = monto * signo
        neto += con_signo
        lineas.append({
            "rol": rol,
            "etiqueta": etiqueta,
            "monto": round(float(con_signo), 2),
            "cantidad_movimientos": cantidades.get(rol, 0),
        })
    if not lineas:
        return None
    return {
        "lineas": lineas,
        "neto": round(float(neto), 2),
        "aclaracion": ACLARACION_DEUDAS,
    }


def _convertir_proyeccion(monto: Decimal, moneda: str, modo: str, tc_oficial: Decimal) -> Optional[Decimal]:
    """Pasa una cuota a la moneda visual de la proyección (dólar oficial de hoy)."""
    mon = moneda.upper()
    if modo == "solo_ars":
        return monto if mon == "ARS" else None
    if modo == "solo_usd":
        return monto if mon == "USD" else None
    if modo == "consolidado_ars":
        return monto if mon == "ARS" else monto * tc_oficial
    if modo == "consolidado_usd":
        if mon == "USD":
            return monto
        return (monto / tc_oficial) if tc_oficial > 0 else CERO
    return monto


def _bucket(ciclos: List[Dict[str, Any]], fecha: date) -> Optional[Dict[str, Any]]:
    """Ciclo de la proyección donde cae una fecha; lo atrasado va al ciclo de hoy (el primero)."""
    if ciclos and fecha < ciclos[0]["fecha_inicio"]:
        return ciclos[0]
    for b in ciclos:
        if b["fecha_inicio"] <= fecha <= b["fecha_fin"]:
            return b
    return None


def cuotas_de_deudas_proyeccion(
    db: Session,
    usuario_id: UUID,
    ciclos: List[Dict[str, Any]],
    modo: str,
    tc_oficial_hoy: Decimal,
    billetera_id: Optional[UUID],
    tarjeta_id: Optional[UUID],
    ref_hoy: date,
) -> tuple[List[Dict[str, Any]], Decimal]:
    """
    Suma a cada ciclo de la proyección las cuotas que faltan de lo que debés (préstamos y
    adelantos: lo que tiene plan de cuotas) y devuelve sus planes y el total en la ventana.
    Con filtro de tarjeta no entra nada; con filtro de cuenta, solo las deudas de esa cuenta.
    """
    if tarjeta_id is not None or not ciclos:
        return [], CERO
    planes: List[Dict[str, Any]] = []
    total = CERO
    for deuda in resumen_deudas(db, usuario_id, hoy=ref_hoy).debes:
        pendientes = [p for p in deuda.pendientes if p.numero_cuota is not None and p.monto > CERO]
        if not pendientes:
            continue
        if billetera_id is not None and pendientes[0].billetera_id != billetera_id:
            continue
        saldo = CERO
        monto_cuota = CERO
        for p in pendientes:
            conv = _convertir_proyeccion(Decimal(str(p.monto)), deuda.moneda, modo, tc_oficial_hoy)
            if conv is None:
                continue
            saldo += conv
            if monto_cuota == CERO:
                monto_cuota = conv
            b = _bucket(ciclos, p.fecha)
            if b is None:
                continue
            b["cuotas_dec"] += conv
            b["deudas_dec"] += conv
            b["cantidad_cuotas"] += 1
            total += conv
        if saldo <= CERO:
            continue
        ultima = pendientes[-1].fecha
        b_fin = _bucket(ciclos, ultima)
        if b_fin is not None:
            b_fin["planes_que_finalizan"] += 1
            b_fin["liberacion_dec"] += monto_cuota
        cantidad = deuda.cantidad_cuotas or len(pendientes)
        pagas = max(0, cantidad - len(pendientes))
        planes.append({
            "id": str(deuda.id),
            "nombre": deuda.nombre,
            "descripcion": deuda.nombre,
            "tarjeta_nombre": pendientes[0].billetera_nombre or "Sin cuenta",
            "cuotas_restantes": len(pendientes),
            "cantidad_cuotas": cantidad,
            "monto_cuota": round(float(monto_cuota), 2),
            "saldo_pendiente": round(float(saldo), 2),
            "ultimo_vencimiento": ultima.isoformat(),
            "ultimo_mes_etiqueta": f"{MESES_CORTOS[ultima.month]} {str(ultima.year)[-2:]}",
            "ultimo_mes_texto": mes_txt(f"{ultima.year:04d}-{ultima.month:02d}", ref_hoy),
            "ultimo_mes_nombre_corto": mes_corto(f"{MESES_CORTOS[ultima.month]} {ultima.year}"),
            "progreso_pct": round((pagas / cantidad) * 100.0, 1) if cantidad > 0 else 0.0,
            "es_deuda": True,
            "es_estimado": deuda.es_estimado,
        })
    return planes, total
