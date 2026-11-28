# -*- coding: utf-8 -*-
"""Router del perfil financiero (solo lectura en el momento)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario
from app.schemas.perfil_financiero import PerfilResumenRead
from app.services import perfil_financiero_service

router = APIRouter(prefix="/perfil-financiero", tags=["perfil-financiero"])


@router.get("", response_model=PerfilResumenRead)
def get_perfil_financiero(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Calcula y devuelve la tarjeta de perfil financiero del usuario autenticado."""
    return perfil_financiero_service.tarjeta_perfil(db, current_user)
