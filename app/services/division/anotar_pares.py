"""
Pares de neto cero de una compra del grupo (7.14 D2): "Parte de otros" y "Les prestaste".

Con el par, el gasto queda en mi parte y Te deben sube por el resto, sin mover el saldo. En una
compra en cuotas va un par por cuota, con la fecha de cada una.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision, GastoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import TipoTransaccion, Transaccion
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


def crear_pares_prestado(
    db: Session, usuario_id: UUID, gasto: GastoDivision, compra: Transaccion,
    deuda, mov, delta_pos: Decimal, anot: AnotacionDivision, hoy: date,
) -> bool:
    """Crea el par (espejo + prestado) en 1 pago o uno por cuota. False si no hay cuenta."""
    b_tc = db.get(Billetera, compra.billetera_id)
    if compra.tarjeta_id is None:
        billetera_par = b_tc
    else:
        billetera_par = (
            b_tc
            if ac.cuenta_operable(b_tc, usuario_id, gasto.moneda)
            else ac.cuenta_automatica(db, usuario_id, gasto.moneda, deuda)
        )
    if billetera_par is None:
        return False

    fechas_prepago = (anot.datos_pago or {}).get("fechas_prepago") or {}
    grupo_cuotas_id = compra.grupo_cuotas_id
    items_par: list[tuple[date, Decimal]] = []

    if grupo_cuotas_id is not None:
        gc = db.get(GrupoCuotas, grupo_cuotas_id)
        if gc is not None and gc.cantidad_cuotas > 1:
            cuotas = list(
                db.scalars(
                    select(Cuota).where(Cuota.grupo_id == gc.id).order_by(Cuota.numero_cuota)
                ).all()
            )
            pesos = [monto_efectivo_cuota(c).quantize(CENTAVO) for c in cuotas]
            for c, parte in zip(cuotas, repartir_por_cuotas(delta_pos, pesos)):
                clave = str(c.numero_cuota)
                fecha_par = (
                    date.fromisoformat(fechas_prepago[clave])
                    if clave in fechas_prepago
                    else c.fecha_vencimiento
                )
                items_par.append((fecha_par, parte))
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
        )
        tx_p = deudas_de_grupo.agregar_fila(
            db, deuda, mov, billetera_par, ROL_PRESTADO, parte, fecha_par,
            f"Les prestaste: {gasto.descripcion}", hoy,
        )
        if tx_p is not None:
            tx_p.anotacion_division_id = anot.id
            tx_p.fecha_creacion = base_ts + timedelta(microseconds=2 * idx + 1)
    db.flush()
    return True
