# -*- coding: utf-8 -*-
"""
Deudas (7.1). T0: lectura. T1: Debés (altas, pagos, atrasos, cambios y borrar).

GET /deudas/resumen: lo que la persona debe y le deben, con los pagos que vienen (resumen
único de app.services.deudas).
GET /deudas/cuota-estimada: cuánto sería la cuota de un préstamo en pesos con lo recibido y
la cantidad de cuotas, con la tasa promedio del BCRA (marcado como estimado). La persona
nunca carga una tasa (P2).
T1: POST /deudas/prestamos, /deudas/personas y /deudas/adelantos (altas); GET y PATCH
/deudas/{id}; POST /deudas/{id}/cuota-real, /pagos, /cuotas/{n}/no-pagada y /cancelar;
DELETE /deudas/{id}/movimientos/{mov} y DELETE /deudas/{id}. Las altas, pagos y la
cancelación aceptan Idempotency-Key. Los servicios frenan con ErrorDeuda (textos en
app/services/deudas/errores.py) y acá se pasa a la respuesta.
"""
from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.deuda import TipoDeuda
from app.models.usuario import Usuario
from app.schemas.deudas import (
    AdelantoCreate,
    CancelarDeudaIn,
    CuotaEstimadaRead,
    CuotaRealIn,
    DetalleDeudaRead,
    DeudaPersonaCreate,
    DeudaUpdate,
    PagoDeudaIn,
    PrestamoCreate,
    ResumenDeudasRead,
)
from app.services import idempotencia_service
from app.services.deudas import resumen_deudas
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import CANTIDAD_CUOTAS_MAXIMA, plan_prestamo
from app.services.deudas.detalle import detalle_deuda
from app.services.deudas.edicion import borrar_deuda, editar_deuda, informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import (
    borrar_movimiento_de_deuda,
    cancelar_antes,
    marcar_no_pagada,
    obtener_deuda,
    registrar_pago,
)
from app.services.deudas.tasas import tasa_estimada
from app.services.evento_service import emitir_evento_actualizacion
from app.utils.fecha import hoy_argentina

router = APIRouter(prefix="/deudas", tags=["deudas"])


def _hacer(operar: Callable[[], Any]) -> Any:
    """Corre una operación de deudas y pasa ErrorDeuda a la respuesta (mismo texto y código)."""
    try:
        return operar()
    except ErrorDeuda as e:
        raise HTTPException(status_code=e.codigo, detail=e.mensaje)


def _detalle(db: Session, usuario: Usuario, deuda_id: UUID) -> dict:
    detalle = detalle_deuda(db, usuario.id, deuda_id, hoy_argentina())
    return DetalleDeudaRead.model_validate(asdict(detalle)).model_dump(mode="json")


def _avisar(db: Session, usuario: Usuario) -> None:
    """Las cuentas y los movimientos cambiaron: la web vuelve a pedirlos."""
    emitir_evento_actualizacion(db, usuario.id, "billeteras")
    emitir_evento_actualizacion(db, usuario.id, "transacciones")


def _correr(db: Session, usuario: Usuario, operar: Callable[[], UUID], commit: bool) -> UUID:
    """Corre la operación y avisa a la web; commit=False deja el único commit a quien llama."""
    deuda_id = _hacer(operar)
    _avisar(db, usuario)
    if commit:
        db.commit()
    return deuda_id


def _financiera(
    db: Session, request: Request, usuario: Usuario, cuerpo: dict, operar: Callable[[], UUID],
    codigo: int,
):
    """Alta, pago o cancelación: idempotente, un solo commit, responde el detalle."""
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=cuerpo,
        operar=lambda: _correr(db, usuario, operar, commit=False),
        serializar=lambda deuda_id: _detalle(db, usuario, deuda_id),
        codigo=codigo,
    )


@router.get("/resumen", response_model=ResumenDeudasRead)
def ver_resumen(
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Resumen de las deudas activas de la persona, calculado hoy."""
    return resumen_deudas(db, usuario.id, hoy_argentina())


@router.get("/cuota-estimada", response_model=CuotaEstimadaRead)
def ver_cuota_estimada(
    monto: Decimal = Query(..., gt=0, le=Decimal("999999999999")),
    cuotas: int = Query(..., ge=1, le=CANTIDAD_CUOTAS_MAXIMA),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cuota estimada de un préstamo en pesos; sin dato del BCRA, hay_dato es False."""
    tna = tasa_estimada(db, TipoDeuda.PRESTAMO, hoy_argentina())
    if tna is None:
        return CuotaEstimadaRead(hay_dato=False)
    plan = plan_prestamo(monto, cuotas, tna)
    total = sum((c.total for c in plan), Decimal("0.00"))
    return CuotaEstimadaRead(
        hay_dato=True,
        cuota=plan[0].total,
        total=total,
        costo_total=sum((c.costo for c in plan), Decimal("0.00")),
        tna=tna,
        es_estimado=True,
    )


@router.post("/prestamos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_prestamo(
    request: Request,
    data: PrestamoCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Préstamo de banco o billetera: lo recibido entra a la cuenta y las cuotas salen solas."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_prestamo(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.post("/personas", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_deuda_persona(
    request: Request,
    data: DeudaPersonaCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Te prestó una persona (si ya le debías en esa moneda, crece la misma deuda)."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_deuda_persona(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.post("/adelantos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def alta_adelanto(
    request: Request,
    data: AdelantoCreate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Adelanto de sueldo: se descuenta solo el próximo día de cobro."""
    return _financiera(
        db, request, usuario, data.model_dump(mode="json"),
        lambda: crear_adelanto(db, usuario, **data.model_dump()).id,
        status.HTTP_201_CREATED,
    )


@router.get("/{deuda_id}", response_model=DetalleDeudaRead)
def ver_deuda(
    deuda_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Detalle de una deuda: cómo está, su plan de cuotas y lo anotado."""
    return _hacer(lambda: _detalle(db, usuario, deuda_id))


@router.patch("/{deuda_id}", response_model=DetalleDeudaRead)
def cambiar_deuda(
    deuda_id: UUID,
    data: DeudaUpdate,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia nombre, nota, fecha para devolver, fecha de cobro o cuenta."""
    cambios = data.model_dump(exclude_unset=True)

    def _operar() -> None:
        editar_deuda(db, obtener_deuda(db, usuario.id, deuda_id), cambios)

    _hacer(_operar)
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/cuota-real", response_model=DetalleDeudaRead)
def cuota_real(
    deuda_id: UUID,
    data: CuotaRealIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La cuota real de un préstamo: deja de ser estimado y se rearman las cuotas."""
    _hacer(lambda: informar_cuota_real(db, obtener_deuda(db, usuario.id, deuda_id), data.cuota))
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/pagos", response_model=DetalleDeudaRead, status_code=status.HTTP_201_CREATED)
def pagar(
    deuda_id: UUID,
    request: Request,
    data: PagoDeudaIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Devolución a una persona o pago de una cuota (atrasada o de un préstamo sin cuenta)."""

    def _operar() -> UUID:
        registrar_pago(db, obtener_deuda(db, usuario.id, deuda_id), **data.model_dump())
        return deuda_id

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar, status.HTTP_201_CREATED
    )


@router.post("/{deuda_id}/cuotas/{numero}/no-pagada", response_model=DetalleDeudaRead)
def cuota_no_pagada(
    deuda_id: UUID,
    numero: int,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """La cuota no se pagó: se saca su pago (vuelve la plata a la cuenta) y queda atrasada."""
    _hacer(lambda: marcar_no_pagada(db, obtener_deuda(db, usuario.id, deuda_id), numero))
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.post("/{deuda_id}/cancelar", response_model=DetalleDeudaRead)
def cancelar(
    deuda_id: UUID,
    request: Request,
    data: CancelarDeudaIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Terminar la deuda antes: se paga lo que falta y no salen más cuotas."""

    def _operar() -> UUID:
        cancelar_antes(db, obtener_deuda(db, usuario.id, deuda_id), **data.model_dump())
        return deuda_id

    return _financiera(
        db, request, usuario, data.model_dump(mode="json"), _operar, status.HTTP_200_OK
    )


@router.delete("/{deuda_id}/movimientos/{movimiento_id}", response_model=DetalleDeudaRead)
def borrar_movimiento(
    deuda_id: UUID,
    movimiento_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Borra un pago o un alta de la deuda (devuelve el saldo que movió)."""
    _hacer(
        lambda: borrar_movimiento_de_deuda(
            db, obtener_deuda(db, usuario.id, deuda_id), movimiento_id
        )
    )
    _avisar(db, usuario)
    db.commit()
    return _detalle(db, usuario, deuda_id)


@router.delete("/{deuda_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_deuda(
    deuda_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elimina la deuda con todo lo anotado (devuelve el saldo que movió en las cuentas)."""
    _hacer(lambda: borrar_deuda(db, obtener_deuda(db, usuario.id, deuda_id)))
    _avisar(db, usuario)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
