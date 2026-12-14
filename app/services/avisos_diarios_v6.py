# -*- coding: utf-8 -*-
"""
Tareas diarias de V6 para una persona (las corre _job_consejos_diarios).

1. Metas con cuentas: se pone al día su estado; si alguna se completó por el saldo de sus
   cuentas, sale el aviso "¡Completaste tu meta X!" (una sola vez por meta).
2. Aviso del mes de la campana sobre las cuentas (16A y 1A): como mucho uno por mes.
Cada parte hace su propio commit.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.usuario import Usuario
from app.services import avisos_cuentas_service, metas_cuentas_service


def sincronizar_metas_con_cuentas(db: Session, usuario: Usuario) -> int:
    """Pone al día el estado de las metas con cuentas (no pausadas); devuelve cuántas cambiaron."""
    metas = db.execute(
        select(Meta)
        .where(
            Meta.usuario_id == usuario.id,
            Meta.estado != EstadoMeta.PAUSADA,
            Meta.id.in_(select(MetaCuenta.meta_id)),
        )
        .order_by(Meta.id)
    ).scalars().all()
    return metas_cuentas_service.sincronizar_metas(db, metas)


def correr_avisos_v6(db: Session, usuario: Usuario, hoy: date) -> None:
    """Las dos tareas de arriba, con un commit cada una."""
    sincronizar_metas_con_cuentas(db, usuario)
    db.commit()
    avisos_cuentas_service.avisar_del_mes(db, usuario, hoy, commit=True)
