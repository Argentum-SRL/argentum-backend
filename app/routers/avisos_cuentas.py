# -*- coding: utf-8 -*-
"""
Avisos de las cuentas (paso V6, decisiones 16A, 1A y 2A del 10/12/2026). Solo web.

GET /avisos-cuentas: los avisos de todas las cuentas de la persona (plata que no rinde nada,
por encima del tope, que rinde menos que la inflación y comisiones del banco). El detalle de
cada cuenta muestra los suyos. Las reglas viven en avisos_cuentas_service. Solo lectura.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario
from app.schemas.plazo_fijo_vencido import AvisoCuentaRead
from app.services import avisos_cuentas_service
from app.utils.fecha import hoy_argentina

router = APIRouter(prefix="/avisos-cuentas", tags=["avisos-cuentas"])


@router.get("", response_model=list[AvisoCuentaRead])
def listar_avisos(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Avisos de cada cuenta de la persona, calculados hoy."""
    avisos = avisos_cuentas_service.avisos_de_usuario(db, usuario, hoy_argentina())
    return [
        AvisoCuentaRead(
            billetera_id=a.billetera_id,
            tipo=a.tipo,
            texto=a.texto,
            monto=a.monto,
            moneda=a.moneda,
        )
        for a in avisos
    ]
