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
Solo lectura: sin commit, sin flush y sin llamadas de red.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.transaccion import MetodoPago, Transaccion
from app.models.usuario import Moneda, Usuario
from app.services.definiciones_service import condicion_gasto
from app.services.gasto_filas import ciclos_cerrados, indices_ipc
from app.utils.finanzas import deflactar_monto

CICLOS_MAXIMOS = 12


@dataclass(frozen=True)
class GastoCotidiano:
    """
    `ciclos`: (gasto a precios de hoy, días) de cada ciclo cerrado, del más nuevo al más viejo.
    `actual`: lo gastado en el ciclo en curso, tal como se cargó.
    `a_precios_de_hoy`: True si la inflación cambió algún monto.
    """
    ciclos: tuple[tuple[Decimal, int], ...] = ()
    actual: Decimal = Decimal("0")
    a_precios_de_hoy: bool = False


def gasto_cotidiano(
    db: Session, usuario: Usuario, inicio_ciclo: date, hoy: date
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
        .filter(
            condicion_gasto(usuario.id, cerrados[-1][0], hoy, moneda="ARS", hoy=hoy),
            or_(Transaccion.metodo_pago.is_(None), Transaccion.metodo_pago != MetodoPago.CREDITO),
            Transaccion.suscripcion_id.is_(None),
            Transaccion.es_cuota_hija.is_(False),
            # 7.1 T4: el costo de una cuota ya está en lo que vence (pagos de deudas) y el
            # perdón no mueve plata: ninguno es gasto del día a día.
            Transaccion.rol_deuda.is_(None),
        )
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

    return GastoCotidiano(
        ciclos=tuple(
            (
                sum((m for f, m in de_hoy.items() if inicio <= f <= fin), Decimal("0")),
                (fin - inicio).days + 1,
            )
            for inicio, fin in cerrados
        ),
        actual=sum((m for f, m in por_dia.items() if inicio_ciclo <= f <= hoy), Decimal("0")),
        a_precios_de_hoy=any(m != por_dia[f] for f, m in de_hoy.items()),
    )
