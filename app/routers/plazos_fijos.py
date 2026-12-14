# -*- coding: utf-8 -*-
"""
Plazo fijo vencido en la web (paso V6, decisiones 3A y 4A del 10/12/2026).

GET /plazos-fijos/vencidos: los vencidos con su total, días, tasa de antes y de hoy, la meta
que respaldan y la cuenta que recibiría la plata (tarjeta en Inicio y en la cuenta).
POST /plazos-fijos/{id}/renovar: lo renueva (días y tasa; sin tasa, la de hoy del banco).
POST /plazos-fijos/{id}/volvio: el total pasa a la cuenta; si es de una meta hay que decir
si sigue siendo para ella (Sí: apartado de la meta; No: día a día).
Las dos operaciones mueven plata: van con idempotencia_service.ejecutar y commit=False.
Las reglas viven en plazo_fijo_vencimiento_service (las mismas que usa WhatsApp).
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.billetera import Billetera
from app.models.usuario import Usuario
from app.schemas.plazo_fijo_vencido import (
    PlazoFijoResultado,
    PlazoFijoVencidoRead,
    RenovarPlazoFijoBody,
    VolvioPlazoFijoBody,
)
from app.services import (
    idempotencia_service,
    plazo_fijo_service,
    plazo_fijo_vencimiento_service,
    reglas_cuenta_service,
)
from app.services.plazo_fijo_vencimiento_service import (
    DIAS_MAXIMO,
    DIAS_MINIMO,
    TEXTO_DIAS_RENOVAR,
    TEXTO_FALTA_META,
)
from app.utils.fecha import hoy_argentina

router = APIRouter(prefix="/plazos-fijos", tags=["plazos-fijos"])

TEXTO_NO_ENCONTRADO = "No se encontró ese plazo fijo."
TEXTO_NO_VENCIO = "Ese plazo fijo todavía no venció."


def _vencido(db: Session, usuario_id: UUID, billetera_id: UUID) -> Billetera:
    """El plazo fijo vencido de la persona (404 si no es suyo o no es plazo fijo)."""
    pf = db.get(Billetera, billetera_id)
    if pf is None or pf.usuario_id != usuario_id or not plazo_fijo_service.es_plazo_fijo(pf):
        raise HTTPException(status_code=404, detail=TEXTO_NO_ENCONTRADO)
    if not plazo_fijo_service.plazo_fijo_vencido(pf, hoy_argentina()):
        raise HTTPException(status_code=400, detail=TEXTO_NO_VENCIO)
    return pf


def _validar_dias(dias: int | None) -> None:
    """400 si los días no van de 30 a 3.650 (la misma regla que el servicio)."""
    if dias is not None and not DIAS_MINIMO <= dias <= DIAS_MAXIMO:
        raise HTTPException(status_code=400, detail=TEXTO_DIAS_RENOVAR)


@router.get("/vencidos", response_model=list[PlazoFijoVencidoRead])
def listar_vencidos(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Plazos fijos vencidos de la persona, del más viejo al más nuevo."""
    filas = plazo_fijo_vencimiento_service.vencidos_para_web(db, usuario.id, hoy_argentina())
    return [PlazoFijoVencidoRead(**f) for f in filas]


@router.post("/{billetera_id}/renovar", response_model=PlazoFijoResultado)
def renovar(
    billetera_id: UUID,
    request: Request,
    body: RenovarPlazoFijoBody,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Renueva el plazo fijo vencido con el total cobrado."""
    pf = _vencido(db, usuario.id, billetera_id)
    reglas_cuenta_service.validar_tasa(body.tna)
    _validar_dias(body.dias)
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=body.model_dump(mode="json"),
        operar=lambda: plazo_fijo_vencimiento_service.renovar(
            db,
            usuario.id,
            pf,
            hoy_argentina(),
            dias=body.dias,
            tna=body.tna,
            commit=False,
        ),
        serializar=lambda r: PlazoFijoResultado(
            accion="renovado",
            billetera_id=r.id,
            monto=r.pf_monto,
            fecha_vencimiento=r.pf_fecha_vencimiento,
            tna=r.tna,
        ).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )


@router.post("/{billetera_id}/volvio", response_model=PlazoFijoResultado)
def volvio(
    billetera_id: UUID,
    request: Request,
    body: VolvioPlazoFijoBody,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """El plazo fijo volvió a la cuenta: pasa el total y lo archiva."""
    pf = _vencido(db, usuario.id, billetera_id)
    if (
        body.sigue_para_meta is None
        and plazo_fijo_vencimiento_service.meta_del_plazo_fijo(db, pf) is not None
    ):
        raise HTTPException(status_code=400, detail=TEXTO_FALTA_META)
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=body.model_dump(mode="json"),
        operar=lambda: plazo_fijo_vencimiento_service.pasar_a_cuenta(
            db,
            usuario.id,
            pf,
            hoy_argentina(),
            total=body.total,
            commit=False,
            sigue_para_meta=body.sigue_para_meta,
        ),
        serializar=lambda r: PlazoFijoResultado(
            accion="volvio",
            billetera_id=pf.id,
            monto=r[1],
            destino_id=r[0].id,
            destino_nombre=r[0].nombre_visible,
        ).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )
