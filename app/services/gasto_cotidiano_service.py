# -*- coding: utf-8 -*-
"""
app/services/gasto_cotidiano_service.py — Gasto del día a día por ciclo, para estimar lo que falta
hasta el cierre.

Única cuenta para "¿Cómo llegás a fin de mes?" (web, WhatsApp y el aviso) y para "¿Me lo puedo
permitir?" de quien cobra en dólares: gasto en pesos, sin crédito, sin suscripciones, sin cuotas y
sin deudas, que ya están en lo que vence.

Los ciclos cerrados se pasan a precios de hoy con el IPC (utils/finanzas.deflactar_monto): lo que se
gastó hace diez meses no dice cuánto se va a gastar en los días que faltan si los precios subieron.
Sin índice de ese mes, el monto queda como está.

La factura de este ciclo ya se descuenta aparte (o ya se pagó): para estimar lo que falta gastar, lo
que se pagó de esa misma factura en cada ciclo anterior no cuenta, hasta el monto de la de ahora.
Solo lectura: sin commit, sin flush y sin llamadas de red.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.factura import Factura
from app.models.transaccion import MetodoPago, Transaccion
from app.models.usuario import Moneda, Usuario
from app.services.definiciones_service import cond_sin_espejo_de_cuotas, condicion_gasto
from app.services.factura_service import es_el_mismo_gasto, facturas_del_ciclo
from app.services.gasto_filas import ciclos_cerrados, indices_ipc
from app.utils.finanzas import deflactar_monto

CICLOS_MAXIMOS = 12
# Hasta cuántas veces más o menos puede diferir un gasto de una factura que solo tiene categoría
VECES_MONTO_PARECIDO = Decimal("2")


@dataclass(frozen=True)
class GastoCotidiano:
    """
    `ciclos`: (gasto a precios de hoy, días) de cada ciclo cerrado, del más nuevo al más viejo.
    `sin_facturas`: lo mismo sin lo que se pagó de las facturas que vencen en este ciclo.
    `actual`: lo gastado en el ciclo en curso, tal como se cargó.
    `a_precios_de_hoy`: True si la inflación cambió algún monto.
    """
    ciclos: tuple[tuple[Decimal, int], ...] = ()
    sin_facturas: tuple[tuple[Decimal, int], ...] = ()
    actual: Decimal = Decimal("0")
    a_precios_de_hoy: bool = False


def _condiciones(usuario: Usuario, desde: date, hasta: date, hoy: date) -> tuple[Any, ...]:
    """Qué es gasto del día a día en pesos."""
    return (
        condicion_gasto(usuario.id, desde, hasta, moneda="ARS", hoy=hoy),
        or_(Transaccion.metodo_pago.is_(None), Transaccion.metodo_pago != MetodoPago.CREDITO),
        Transaccion.suscripcion_id.is_(None),
        Transaccion.es_cuota_hija.is_(False),
        # 7.14 D2: la parte de otros de una compra con tarjeta no baja el gasto cotidiano.
        cond_sin_espejo_de_cuotas(),
        # 7.1 T4: el costo de una cuota ya está en lo que vence (pagos de deudas) y el
        # perdón no mueve plata: ninguno es gasto del día a día.
        Transaccion.rol_deuda.is_(None),
    )


def _es_de_la_factura(
    factura: Factura,
    categoria_id: UUID | None,
    subcategoria_id: UUID | None,
    descripcion: str | None,
    monto: Decimal,
) -> bool:
    """
    Dice si un gasto viejo (a precios de hoy) es de la misma factura. Si la factura tiene categoría
    pero no subcategoría, un gasto con subcategoría y otro nombre además tiene que ser de un monto
    parecido: la prepaga cargada solo como Salud no es la farmacia de todos los meses.
    """
    if not es_el_mismo_gasto(factura, categoria_id, subcategoria_id, descripcion):
        return False
    solo_por_categoria = (
        factura.subcategoria_id is None
        and subcategoria_id is not None
        and not es_el_mismo_gasto(factura, None, None, descripcion)
    )
    if not solo_por_categoria:
        return True
    de_ahora = Decimal(str(factura.monto))
    return de_ahora / VECES_MONTO_PARECIDO <= monto <= de_ahora * VECES_MONTO_PARECIDO


def _pagado_de_estas_facturas(
    db: Session,
    usuario: Usuario,
    facturas: list[Factura],
    cerrados: list[tuple[date, date]],
    hoy: date,
    ipc: dict[str, Decimal],
) -> list[Decimal]:
    """Por ciclo cerrado, lo que se pagó a precios de hoy de cada factura, hasta su monto de ahora."""
    if not facturas:
        return [Decimal("0")] * len(cerrados)
    filas = (
        db.query(
            Transaccion.fecha, Transaccion.monto, Transaccion.categoria_id,
            Transaccion.subcategoria_id, Transaccion.descripcion,
        )
        .filter(*_condiciones(usuario, cerrados[-1][0], cerrados[0][1], hoy))
        .all()
    )
    pagado: list[dict[UUID, Decimal]] = [{} for _ in cerrados]
    for fecha, monto, cat_id, subcat_id, descripcion in filas:
        de_hoy = deflactar_monto(Decimal(str(monto)), fecha, hoy, ipc, Moneda.ARS).monto
        coinciden = [
            f for f in facturas if _es_de_la_factura(f, cat_id, subcat_id, descripcion, de_hoy)
        ]
        factura = (
            min(coinciden, key=lambda f: abs(Decimal(str(f.monto)) - de_hoy))
            if coinciden
            else None
        )
        ciclo = next((i for i, (ini, fin) in enumerate(cerrados) if ini <= fecha <= fin), None)
        if factura is None or ciclo is None:
            continue
        pagado[ciclo][factura.id] = pagado[ciclo].get(factura.id, Decimal("0")) + de_hoy
    monto_por_id = {f.id: Decimal(str(f.monto)) for f in facturas}
    return [
        sum((max(Decimal("0"), min(m, monto_por_id[i])) for i, m in p.items()), Decimal("0"))
        for p in pagado
    ]


def gasto_cotidiano(
    db: Session, usuario: Usuario, inicio_ciclo: date, fin_ciclo: date, hoy: date
) -> GastoCotidiano:
    """Gasto del día a día de los ciclos cerrados (hasta 12) y del ciclo en curso."""
    primera = (
        db.query(func.min(Transaccion.fecha)).filter(Transaccion.usuario_id == usuario.id).scalar()
    )
    if primera is None:
        return GastoCotidiano()
    cerrados = ciclos_cerrados(usuario, inicio_ciclo, primera, hasta=CICLOS_MAXIMOS)
    if not cerrados:
        return GastoCotidiano()

    filas = (
        db.query(Transaccion.fecha, func.sum(Transaccion.monto))
        .filter(*_condiciones(usuario, cerrados[-1][0], hoy, hoy))
        .group_by(Transaccion.fecha)
        .all()
    )
    por_dia = {fecha: Decimal(str(monto)) for fecha, monto in filas if monto is not None}
    ipc = indices_ipc(db)
    de_hoy = {
        fecha: deflactar_monto(monto, fecha, hoy, ipc, Moneda.ARS).monto
        for fecha, monto in por_dia.items()
        if fecha < inicio_ciclo
    }

    ciclos = tuple(
        (
            sum((m for f, m in de_hoy.items() if inicio <= f <= fin), Decimal("0")),
            (fin - inicio).days + 1,
        )
        for inicio, fin in cerrados
    )
    facturas = facturas_del_ciclo(db, usuario.id, Moneda.ARS, inicio_ciclo, fin_ciclo)
    de_facturas = _pagado_de_estas_facturas(db, usuario, facturas, cerrados, hoy, ipc)

    return GastoCotidiano(
        ciclos=ciclos,
        sin_facturas=tuple(
            (max(Decimal("0"), gasto - pagado), dias)
            for (gasto, dias), pagado in zip(ciclos, de_facturas)
        ),
        actual=sum((m for f, m in por_dia.items() if inicio_ciclo <= f <= hoy), Decimal("0")),
        a_precios_de_hoy=any(m != por_dia[f] for f, m in de_hoy.items()),
    )
