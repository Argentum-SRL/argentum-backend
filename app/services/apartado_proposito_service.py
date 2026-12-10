# -*- coding: utf-8 -*-
"""
Para qué es cada apartado, deducido por la app (decisión D-AP de Sebastián, 09/12/2026).

Un solo "Apartado", sin preguntar "¿Para qué es?". La app lo deduce:
  1. Unido a una meta -> para ahorrar.
  2. Si en los últimos 2 meses salieron gastos de ese apartado -> para gastos del mes
     (cuenta como plata para gastar). Los pases no son gastos, y la comisión de un
     pase tampoco cuenta acá: no es un gasto que la persona eligió pagar desde ahí.
  3. Si no -> para ahorrar.

proposito_apartado queda en la base como valor derivado (las reglas de definiciones_service
lo siguen leyendo igual). Se vuelve a deducir:
  - cada vez que se guarda un movimiento o un pase de ese apartado, o se une o separa
    de una meta (anotar_cambios + recalcular_anotados, desde los eventos de la sesión
    en core/database);
  - todos los días a las 00:05 (recalcular_todos, desde el job de movimientos con fecha
    llegada), para que un apartado sin gastos en 2 meses vuelva a ser de ahorro.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Optional
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.meta_cuenta import MetaCuenta
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.services.definiciones_service import condicion_gasto
from app.utils import fecha as fecha_utils

MESES_CON_GASTOS = 2
_CLAVE = "apartados_a_recalcular"


def desde_ventana(hoy: date) -> date:
    """Primer día que cuenta para "gastos en los últimos 2 meses"."""
    return hoy - relativedelta(months=MESES_CON_GASTOS)


def proposito_deducido(
    db: Session, cuenta: Billetera, hoy: Optional[date] = None
) -> PropositoApartado:
    """Para qué es el apartado según la regla D-AP (meta, gastos de 2 meses, ahorro)."""
    with db.no_autoflush:
        if cuenta.id is not None:
            unida = db.execute(
                select(exists().where(MetaCuenta.billetera_id == cuenta.id))
            ).scalar()
            if unida:
                return PropositoApartado.AHORRO
            ref = hoy or fecha_utils.hoy_argentina()
            comisiones = select(TransferenciaInterna.transaccion_comision_id).where(
                TransferenciaInterna.transaccion_comision_id.is_not(None)
            )
            con_gastos = db.execute(
                select(
                    exists().where(
                        Transaccion.billetera_id == cuenta.id,
                        condicion_gasto(cuenta.usuario_id, desde_ventana(ref), ref, hoy=ref),
                        Transaccion.id.not_in(comisiones),
                    )
                )
            ).scalar()
            if con_gastos:
                return PropositoApartado.GASTOS_MES
    return PropositoApartado.AHORRO


def recalcular(db: Session, cuenta: Billetera, hoy: Optional[date] = None) -> bool:
    """Vuelve a deducir el propósito de un apartado; devuelve True si cambió."""
    if cuenta is None or cuenta.tipo_cuenta != TipoCuenta.APARTADO:
        return False
    nuevo = proposito_deducido(db, cuenta, hoy)
    if cuenta.proposito_apartado == nuevo:
        return False
    cuenta.proposito_apartado = nuevo
    return True


def recalcular_ids(
    db: Session, ids: Iterable[UUID], hoy: Optional[date] = None
) -> int:
    """Recalcula los apartados de esa lista de cuentas; devuelve cuántos cambiaron."""
    lista = [i for i in set(ids) if i is not None]
    if not lista:
        return 0
    with db.no_autoflush:
        cuentas = db.execute(
            select(Billetera).where(
                Billetera.id.in_(lista),
                Billetera.tipo_cuenta == TipoCuenta.APARTADO,
            )
        ).scalars().all()
    return sum(1 for c in cuentas if recalcular(db, c, hoy))


def recalcular_todos(db: Session, hoy: Optional[date] = None) -> int:
    """Recalcula todos los apartados (job diario); hace commit si alguno cambió."""
    ids = db.execute(
        select(Billetera.id).where(Billetera.tipo_cuenta == TipoCuenta.APARTADO)
    ).scalars().all()
    cambiados = recalcular_ids(db, ids, hoy)
    if cambiados:
        db.commit()
    return cambiados


_CAMPOS_CUENTA = ("billetera_id", "billetera_origen_id", "billetera_destino_id")


def _ids_de(obj: Any) -> list[UUID]:
    """Cuentas que toca un movimiento, un pase o un vínculo con meta (y las anteriores)."""
    from sqlalchemy import inspect as sa_inspect

    estado = sa_inspect(obj, raiseerr=False)
    ids = []
    for campo in _CAMPOS_CUENTA:
        ids.append(getattr(obj, campo, None))
        if estado is not None and campo in estado.attrs:
            ids.extend(estado.attrs[campo].history.deleted or ())
    return [i for i in ids if i is not None]


def anotar_cambios(session: Session) -> None:
    """Después de guardar: anota las cuentas con movimientos, pases o metas que cambiaron."""
    anotados: set = session.info.setdefault(_CLAVE, set())
    for grupo in (session.new, session.dirty, session.deleted):
        for obj in grupo:
            if isinstance(obj, (Transaccion, TransferenciaInterna, MetaCuenta)):
                anotados.update(_ids_de(obj))


def recalcular_anotados(session: Session) -> None:
    """Vuelve a deducir los apartados anotados (el cambio se guarda en el próximo flush)."""
    anotados = session.info.pop(_CLAVE, None)
    if anotados:
        recalcular_ids(session, anotados)
