"""Rutas /cobros para ver, declarar, corregir, juntar y separar cobros (paso S2)."""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario
from app.schemas.cobros import (
    CobroPatchRequest,
    CobrosFormaRequest,
    CobrosJuntarRequest,
    CobrosResponse,
)
from app.services import cobros_persona_service

router = APIRouter(prefix="/cobros", tags=["cobros"])


@router.get("", response_model=CobrosResponse)
def get_cobros(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return cobros_persona_service.obtener_cobros(db, current_user)


@router.put("/forma", response_model=CobrosResponse)
def put_cobros_forma(
    body: CobrosFormaRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return cobros_persona_service.guardar_forma(db, current_user, body)


@router.patch("/{cobro_id}", response_model=CobrosResponse)
def patch_cobro(
    cobro_id: UUID,
    body: CobroPatchRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return cobros_persona_service.editar_cobro(db, current_user, cobro_id, body)


@router.post("/juntar", response_model=CobrosResponse)
def post_juntar_cobros(
    body: CobrosJuntarRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return cobros_persona_service.juntar_cobros(db, current_user, body.ids)


@router.post("/{cobro_id}/separar", response_model=CobrosResponse)
def post_separar_cobro(
    cobro_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return cobros_persona_service.separar_cobro(db, current_user, cobro_id)
