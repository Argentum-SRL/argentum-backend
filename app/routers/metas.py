from decimal import Decimal
from uuid import UUID
from typing import List, Optional
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.auth import get_current_user
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.usuario import Usuario
from app.schemas.meta import (
    MetaCreate,
    MetaUpdate,
    MetaRead,
    SimularMovimientoMetaResponse,
    TotalesMetasResponse,
)
from app.schemas.movimiento_meta import (
    MovimientoMetaCreate,
    MovimientoMetaRead
)
from app.services import meta_service, idempotencia_service

router = APIRouter(tags=["metas"])

@router.get("", response_model=List[MetaRead])
def listar_metas(
    activas_solo: bool = False,
    skip: int = Query(default=0, ge=0, description="Registros a saltear"),
    limit: int = Query(default=50, ge=1, le=200, description="Máximo de registros a devolver"),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    return meta_service.obtener_metas(db, usuario.id, activas_solo, skip=skip, limit=limit)

@router.post("", response_model=MetaRead)
def crear_meta(
    data: MetaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    return meta_service.crear_meta(db, usuario.id, data)

@router.get("/totales", response_model=TotalesMetasResponse)
def obtener_totales(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Devuelve totales de metas activas por moneda."""
    return meta_service.obtener_totales_metas(db, usuario.id)


@router.get("/{id}/simular-movimiento", response_model=SimularMovimientoMetaResponse)
def simular_movimiento_meta(
    id: UUID,
    monto: Decimal = Query(..., gt=Decimal("0")),
    billetera_id: UUID = Query(...),
    tipo: TipoMovimientoMeta = Query(...),
    cotizacion_usada: Optional[Decimal] = Query(default=None, gt=Decimal("0")),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Simula un aporte o retiro a una meta con la conversión oficial del servidor."""
    return meta_service.simular_movimiento(
        db,
        usuario.id,
        id,
        monto=monto,
        billetera_id=billetera_id,
        tipo=tipo,
        cotizacion_usada=cotizacion_usada,
    )


@router.get("/{id}", response_model=MetaRead)
def obtener_meta(
    id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    return meta_service.obtener_meta(db, usuario.id, id)

@router.patch("/{id}", response_model=MetaRead)
def actualizar_meta(
    id: UUID,
    data: MetaUpdate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    return meta_service.actualizar_meta(db, usuario.id, id, data)

@router.delete("/{id}")
def eliminar_meta(
    id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    meta_service.eliminar_meta(db, usuario.id, id)
    return {"detail": "Meta eliminada."}

@router.post("/{id}/movimientos", response_model=MovimientoMetaRead)
def registrar_movimiento(
    id: UUID,
    request: Request,
    data: MovimientoMetaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    cuerpo = data.model_dump(mode="json")
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=cuerpo,
        operar=lambda: meta_service.registrar_movimiento(db, usuario.id, id, data, commit=False),
        serializar=lambda obj: MovimientoMetaRead.model_validate(obj).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )

@router.delete("/{id}/movimientos/{movimiento_id}")
def eliminar_movimiento(
    id: UUID,
    movimiento_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    meta_service.eliminar_movimiento(db, usuario.id, id, movimiento_id)
    return {"detail": "Movimiento eliminado."}
