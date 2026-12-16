"""Rutas API para gestión de billeteras (contenedores) y sus cuentas (fase V3a)."""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario
from app.schemas.contenedor import (
    ContenedorNombreBody,
    ContenedorRead,
    MoverCuentaBody,
    OrdenBody,
    PrincipalBody,
)
from app.services import contenedores_service, cuentas_service, usuario_service

router = APIRouter(prefix="/contenedores", tags=["contenedores"])


def _contenedor_read_por_id(
    db: Session, usuario_id: UUID, contenedor_id: UUID
) -> ContenedorRead:
    """Obtiene un ContenedorRead desde listar_contenedores filtrando por id."""
    for item in contenedores_service.listar_contenedores(db, usuario_id):
        if item.id == contenedor_id:
            return item
    raise HTTPException(
        status_code=404, detail="No se encontró esa billetera."
    )


@router.get("", response_model=list[ContenedorRead])
def listar_contenedores(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Devuelve las billeteras de la persona con sus cuentas y totales por moneda."""
    usuario_service.crear_billeteras_efectivo_default(db, current_user.id)
    return contenedores_service.listar_contenedores(db, current_user.id)


@router.put("/orden", response_model=list[ContenedorRead])
def ordenar_contenedores(
    body: OrdenBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Reordena las billeteras del usuario y devuelve la lista actualizada."""
    contenedores_service.ordenar_contenedores(
        db, current_user.id, body.ids, commit=True
    )
    return contenedores_service.listar_contenedores(db, current_user.id)


@router.post("/mover-cuenta", response_model=list[ContenedorRead])
def mover_cuenta(
    body: MoverCuentaBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Mueve una cuenta a otra billetera o a una billetera nueva."""
    contenedores_service.mover_cuenta(
        db,
        current_user.id,
        body.billetera_id,
        body.contenedor_id,
        body.nombre,
        commit=True,
    )
    return contenedores_service.listar_contenedores(db, current_user.id)


@router.patch("/{contenedor_id}", response_model=ContenedorRead)
def renombrar_contenedor(
    contenedor_id: UUID,
    body: ContenedorNombreBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Renombra una billetera y devuelve su representación actualizada."""
    cont = contenedores_service.renombrar_contenedor(
        db, current_user.id, contenedor_id, body.nombre, commit=True
    )
    return _contenedor_read_por_id(db, current_user.id, cont.id)


@router.put("/{contenedor_id}/orden-cuentas", response_model=ContenedorRead)
def ordenar_cuentas(
    contenedor_id: UUID,
    body: OrdenBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Reordena las cuentas dentro de una billetera."""
    cont = contenedores_service.ordenar_cuentas(
        db, current_user.id, contenedor_id, body.ids, commit=True
    )
    return _contenedor_read_por_id(db, current_user.id, cont.id)


@router.post("/{contenedor_id}/principal", response_model=ContenedorRead)
def elegir_principal(
    contenedor_id: UUID,
    body: PrincipalBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Elige la cuenta principal de su moneda dentro de una billetera."""
    cont = contenedores_service.elegir_principal(
        db, current_user.id, contenedor_id, body.billetera_id, commit=True
    )
    return _contenedor_read_por_id(db, current_user.id, cont.id)


@router.post("/{contenedor_id}/separar", response_model=list[ContenedorRead])
def separar_contenedor(
    contenedor_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Separa una billetera unida automáticamente en billeteras individuales."""
    try:
        cuentas_service.separar_contenedor(
            db, current_user.id, contenedor_id, commit=True
        )
    except LookupError:
        raise HTTPException(
            status_code=404, detail="No se encontró esa billetera."
        )
    except ValueError:
        raise HTTPException(
            status_code=400, detail="Esta billetera no se puede separar."
        )
    return contenedores_service.listar_contenedores(db, current_user.id)


@router.post("/{contenedor_id}/aviso-visto", response_model=ContenedorRead)
def marcar_aviso_visto(
    contenedor_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Marca como visto el aviso de unión automática de una billetera."""
    try:
        cont = cuentas_service.marcar_aviso_union_visto(
            db, current_user.id, contenedor_id, commit=True
        )
    except LookupError:
        raise HTTPException(
            status_code=404, detail="No se encontró esa billetera."
        )
    return _contenedor_read_por_id(db, current_user.id, cont.id)


@router.post("/{contenedor_id}/archivar", response_model=ContenedorRead)
def archivar_contenedor(
    contenedor_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Archiva todas las cuentas activas de una billetera."""
    cont = contenedores_service.archivar_contenedor(
        db, current_user.id, contenedor_id, commit=True
    )
    return _contenedor_read_por_id(db, current_user.id, cont.id)


@router.post("/{contenedor_id}/desarchivar", response_model=ContenedorRead)
def desarchivar_contenedor(
    contenedor_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Desarchiva todas las cuentas de una billetera."""
    cont = contenedores_service.desarchivar_contenedor(
        db, current_user.id, contenedor_id, commit=True
    )
    return _contenedor_read_por_id(db, current_user.id, cont.id)
