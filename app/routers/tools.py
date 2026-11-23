from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.limiter import limiter
from app.models.usuario import Usuario
from app.schemas.tools import (
    CanAffordRequest,
    CanAffordResponse,
    FinancialContextResponse,
    InflacionEsperadaResponse,
    InstallmentConvenienceRequest,
)
from app.services import tools_service
from app.services.cotizacion_reciente import (
    TEXTO_SIN_DOLAR,
    CotizacionNoDisponibleError,
)
from app.services.uso_service import registrar_evento

router = APIRouter()


@router.get("/ipc/current")
def get_current_ipc_endpoint(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Devuelve el IPC mensual actual de Argentina para pre-cargar en el frontend.
    """
    ipc_cache = tools_service.get_current_ipc(db)
    if not ipc_cache or ipc_cache.valor_mensual is None:
        return {
            "success": False,
            "data": None,
            "mensaje": "Falta el dato de inflación oficial y no se pudo calcular. Por favor, intentalo más tarde."
        }
    return {
        "success": True,
        "data": {
            "valor_mensual": ipc_cache.valor_mensual,
            "fecha_dato": ipc_cache.fecha_dato,
            "es_estimado": ipc_cache.es_estimado,
            "fuente": ipc_cache.fuente,
            "ultima_actualizacion": ipc_cache.fecha_actualizacion.isoformat()
        }
    }


@router.post("/installment-convenience")
@limiter.limit("30/minute")
def calculate_convenience_endpoint(
    request: Request,
    body: InstallmentConvenienceRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Calcula si conviene pagar en cuotas o de contado bajo la inflación provista.
    """
    try:
        result = tools_service.calcular_conveniencia_cuotas(body, db=db)
    except CotizacionNoDisponibleError as exc:
        raise HTTPException(status_code=422, detail=TEXTO_SIN_DOLAR) from exc
    registrar_evento(db, current_user.id, "calculadora_cuotas")
    return {
        "success": True,
        "data": result,
    }


@router.get("/financial-context", response_model=FinancialContextResponse)
def get_financial_context_endpoint(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Devuelve el contexto financiero del usuario necesario para pre-cargar la calculadora.
    """
    ctx = tools_service.obtener_contexto_financiero(current_user.id, db)
    return {
        "success": True,
        "data": ctx
    }


@router.post("/can-afford", response_model=CanAffordResponse)
@limiter.limit("30/minute")
def can_afford_endpoint(
    request: Request,
    body: CanAffordRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Calcula si el usuario puede permitirse una compra y con qué impacto.
    """
    try:
        result = tools_service.calcular_puede_permitirse(
            user_id=current_user.id,
            precio_total=body.precio_total,
            modo=body.modo,
            cantidad_cuotas=body.cantidad_cuotas,
            tiene_interes=body.tiene_interes,
            tna=body.tna,
            ingreso_manual=body.ingreso_manual,
            db=db,
            moneda=body.moneda,
        )
    except CotizacionNoDisponibleError as exc:
        raise HTTPException(status_code=422, detail=TEXTO_SIN_DOLAR) from exc
    registrar_evento(db, current_user.id, "permitirse")
    return {
        "success": True,
        "data": result
    }

@router.get("/inflacion-esperada", response_model=InflacionEsperadaResponse)
def get_inflacion_esperada_endpoint(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Devuelve la inflación mensual esperada (REM del BCRA o respaldo INDEC).
    """
    from app.services.inflacion_esperada_service import inflacion_esperada
    res = inflacion_esperada(db, hoy=None, meses=12)
    if res is None:
        return {"success": True, "data": None}

    tasas_12 = [round(float(t), 2) for t in res.tasas[:12]]
    valor_mensual = tasas_12[0] if tasas_12 else 0.0

    return {
        "success": True,
        "data": {
            "valor_mensual": valor_mensual,
            "meses": tasas_12,
            "fuente_texto": res.fuente_texto,
            "es_respaldo": res.es_respaldo,
        }
    }

