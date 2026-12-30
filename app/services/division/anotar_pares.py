"""
Pares de neto cero de una compra del grupo (7.14 D2): "Parte de otros" y "Les prestaste".

Con el par, el gasto queda en mi parte y Te deben sube por el resto, sin mover el saldo. Con
tarjeta va un par por cuota (uno solo si es en un pago) y cuenta el mismo día que ella; después lo
mantiene así cuotas_de_grupo.realinear_pares.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision, GastoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import TipoTransaccion, Transaccion
from app.services.cuotas_de_grupo import fecha_de_par, realinear_pares, seguir_lo_de_mas
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac
from app.services.division.calculo import CENTAVO, CERO
from app.services.fila_manual_service import crear_fila_manual
from app.utils.cuotas import monto_efectivo_cuota


def repartir_por_cuotas(total: Decimal, pesos: list[Decimal]) -> list[Decimal]:
    """Reparte `total` según `pesos` con redondeo acumulado para que la suma sea exacta."""
    suma = sum(pesos, CERO)
    if suma <= CERO or not pesos:
        return []
    partes: list[Decimal] = []
    acum_peso, asignado, ultimo = CERO, CERO, len(pesos) - 1
    for i, peso in enumerate(pesos):
        acum_peso += peso
        objetivo = (
            total
            if i == ultimo
            else (total * acum_peso / suma).quantize(CENTAVO, rounding=ROUND_HALF_UP)
        )
        partes.append(objetivo - asignado)
        asignado = objetivo
    return partes


def _billetera_de_par(
    db: Session, usuario_id: UUID, gasto: GastoDivision, compra: Transaccion, deuda
) -> Billetera | None:
    b_tc = db.get(Billetera, compra.billetera_id)
    if compra.tarjeta_id is None:
        return b_tc
    return (
        b_tc
        if ac.cuenta_operable(b_tc, usuario_id, gasto.moneda)
        else ac.cuenta_automatica(db, usuario_id, gasto.moneda, deuda)
    )


def _categoria_otros_ingreso(db: Session) -> UUID | None:
    return db.scalars(
        select(Categoria.id).where(
            func.lower(Categoria.nombre) == "otros",
            Categoria.tipo == TipoCategoria.INGRESO,
            Categoria.estado == EstadoCategoria.ACTIVA,
        )
    ).first()


def crear_descuento_de_mas(
    db: Session, usuario_id: UUID, gasto: GastoDivision, compra: Transaccion,
    deuda, mov, sobra: Decimal, anot0: AnotacionDivision, hoy: date,
) -> bool:
    """
    Si un descuento sin compartir pasa mi parte, crea dos filas marcadas de neto cero el día
    en que cuenta la compra: prestado ligado al movimiento e ingreso "Te quedó del descuento".
    """
    billetera = _billetera_de_par(db, usuario_id, gasto, compra, deuda)
    if billetera is None:
        return False
    ahora = datetime.now(timezone.utc)
    tx_p = deudas_de_grupo.agregar_fila(
        db, deuda, mov, billetera, ROL_PRESTADO, sobra, compra.fecha,
        f"Les prestaste: {gasto.descripcion}", hoy,
    )
    if tx_p is not None:
        tx_p.anotacion_division_id = anot0.id
        tx_p.fecha_creacion = ahora
    tx_ing = crear_fila_manual(
        db, usuario_id, billetera, tipo=TipoTransaccion.INGRESO, monto=sobra,
        moneda=gasto.moneda, fecha=compra.fecha,
        descripcion=f"Te quedó del descuento: {gasto.descripcion}",
        categoria_id=_categoria_otros_ingreso(db), subcategoria_id=None,
        hoy=hoy, anotacion_id=anot0.id, cuenta_como_gasto=False,
        fecha_creacion=ahora + timedelta(microseconds=1),
    )
    ids = [str(tx.id) for tx in (tx_p, tx_ing) if tx is not None]
    anot0.datos_pago = {**(anot0.datos_pago or {}), "descuento_de_mas": ids}
    db.flush()
    seguir_lo_de_mas(db, compra)
    return True


def crear_pares_prestado(
    db: Session, usuario_id: UUID, gasto: GastoDivision, compra: Transaccion,
    deuda, mov, delta_pos: Decimal, anot: AnotacionDivision, hoy: date,
) -> bool:
    """
    Crea el par (espejo + prestado); con tarjeta, uno por cuota (o el único pago), en el día en que
    cuenta: cuando vence el resumen o cuando se pagó, si fue antes. False si no hay cuenta.
    """
    billetera_par = _billetera_de_par(db, usuario_id, gasto, compra, deuda)
    if billetera_par is None:
        return False

    fechas_prepago = (anot.datos_pago or {}).get("fechas_prepago") or {}
    grupo_cuotas_id = compra.grupo_cuotas_id
    items_par: list[tuple[date, Decimal]] = []

    if grupo_cuotas_id is not None:
        gc = db.get(GrupoCuotas, grupo_cuotas_id)
        if gc is not None:
            cuotas = list(
                db.scalars(
                    select(Cuota).where(Cuota.grupo_id == gc.id).order_by(Cuota.numero_cuota)
                ).all()
            )
            pesos = [monto_efectivo_cuota(c).quantize(CENTAVO) for c in cuotas]
            for c, parte in zip(cuotas, repartir_por_cuotas(delta_pos, pesos)):
                items_par.append((fecha_de_par(c, fechas_prepago), parte))
    if not items_par:
        items_par = [(compra.fecha, delta_pos)]

    base_ts = datetime.now(timezone.utc)
    for idx, (fecha_par, parte) in enumerate(items_par):
        if parte <= CERO:
            continue
        crear_fila_manual(
            db, usuario_id, billetera_par, tipo=TipoTransaccion.EGRESO, monto=-parte,
            moneda=gasto.moneda, fecha=fecha_par, descripcion=f"Parte de otros: {gasto.descripcion}",
            categoria_id=compra.categoria_id, subcategoria_id=compra.subcategoria_id,
            hoy=hoy, anotacion_id=anot.id, reintegro_de_id=compra.id, tipo_espejo="parte",
            grupo_cuotas_id=grupo_cuotas_id, cuenta_como_gasto=True,
            fecha_creacion=base_ts + timedelta(microseconds=2 * idx),
            presupuesto_id=compra.presupuesto_id, excluir_presupuestos=compra.excluir_presupuestos,
        )
        tx_p = deudas_de_grupo.agregar_fila(
            db, deuda, mov, billetera_par, ROL_PRESTADO, parte, fecha_par,
            f"Les prestaste: {gasto.descripcion}", hoy,
        )
        if tx_p is not None:
            tx_p.anotacion_division_id = anot.id
            tx_p.fecha_creacion = base_ts + timedelta(microseconds=2 * idx + 1)
    realinear_pares(db, compra)
    return True
