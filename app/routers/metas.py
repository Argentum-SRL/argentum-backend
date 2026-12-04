from decimal import Decimal
from uuid import UUID
from typing import List, Optional
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.auth import get_current_user
from app.models.meta import Meta
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.usuario import Usuario
from app.schemas.meta import (
    MetaCreate,
    MetaUpdate,
    MetaRead,
    SimularMovimientoMetaResponse,
    TotalesMetasResponse,
)
from app.schemas.meta_cuentas import CuentasParaUnirRead, MetaPaseBody, UnirCuentaBody
from app.schemas.movimiento_meta import (
    MovimientoMetaCreate,
    MovimientoMetaRead
)
from app.services import (
    idempotencia_service,
    meta_service,
    metas_cuentas_service,
)

router = APIRouter(tags=["metas"])

@router.get("", response_model=List[MetaRead])
def listar_metas(
    activas_solo: bool = False,
    skip: int = Query(default=0, ge=0, description="Registros a saltear"),
    limit: int = Query(default=50, ge=1, le=200, description="Máximo de registros a devolver"),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    metas = meta_service.obtener_metas(
        db, usuario.id, activas_solo, skip=skip, limit=limit
    )
    if metas_cuentas_service.sincronizar_metas(db, metas) > 0:
        db.commit()
    return [metas_cuentas_service.meta_read(db, m) for m in metas]

@router.post("", response_model=MetaRead)
def crear_meta(
    data: MetaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    meta = meta_service.crear_meta(db, usuario.id, data)
    return metas_cuentas_service.meta_read(db, meta)

@router.get("/totales", response_model=TotalesMetasResponse)
def obtener_totales(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Devuelve totales de metas activas por moneda."""
    metas = list(
        db.execute(select(Meta).where(Meta.usuario_id == usuario.id))
        .scalars()
        .all()
    )
    if metas_cuentas_service.sincronizar_metas(db, metas) > 0:
        db.commit()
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
    meta = meta_service.obtener_meta(db, usuario.id, id)
    if metas_cuentas_service.sincronizar_estado(db, meta):
        db.commit()
    return metas_cuentas_service.meta_read(db, meta)

@router.patch("/{id}", response_model=MetaRead)
def actualizar_meta(
    id: UUID,
    data: MetaUpdate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    meta = meta_service.actualizar_meta(db, usuario.id, id, data)
    return metas_cuentas_service.meta_read(db, meta)

@router.delete("/{id}")
def eliminar_meta(
    id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    meta_service.eliminar_meta(db, usuario.id, id)
    return {"detail": "Meta eliminada."}


@router.get("/{id}/cuentas-para-unir", response_model=CuentasParaUnirRead)
def cuentas_para_unir_meta(
    id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lista las cuentas elegibles para unir a la meta."""
    return metas_cuentas_service.cuentas_para_unir(db, usuario.id, id)


@router.post("/{id}/cuentas", response_model=MetaRead)
def unir_cuenta_meta(
    id: UUID,
    body: UnirCuentaBody,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Une una cuenta de ahorro o inversión a la meta."""
    metas_cuentas_service.unir_cuenta(
        db,
        usuario.id,
        id,
        body.billetera_id,
        body.plata_ya_en_cuenta,
        commit=True,
    )
    meta = meta_service.obtener_meta(db, usuario.id, id)
    return metas_cuentas_service.meta_read(db, meta)


@router.delete("/{id}/cuentas/{billetera_id}", response_model=MetaRead)
def separar_cuenta_meta(
    id: UUID,
    billetera_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Separa una cuenta de la meta sin tocar su saldo ni aportes previos."""
    metas_cuentas_service.separar_cuenta(
        db, usuario.id, id, billetera_id, commit=True
    )
    meta = meta_service.obtener_meta(db, usuario.id, id)
    return metas_cuentas_service.meta_read(db, meta)

@router.post("/{id}/pase", response_model=MetaRead)
def registrar_pase_meta(
    id: UUID,
    request: Request,
    body: MetaPaseBody,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Registra un pase de plata entre una cuenta del usuario y la meta."""
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=body.model_dump(mode="json"),
        operar=lambda: metas_cuentas_service.pase_meta(
            db, usuario.id, id, body, commit=False
        ),
        serializar=lambda meta: metas_cuentas_service.meta_read(
            db, meta
        ).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )


@router.post("/{id}/movimientos", response_model=MovimientoMetaRead)
def registrar_movimiento(
    id: UUID,
    request: Request,
    data: MovimientoMetaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user)
):
    metas_cuentas_service.validar_movimiento_web(db, usuario.id, id, data)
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
