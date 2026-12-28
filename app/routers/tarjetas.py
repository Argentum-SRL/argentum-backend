from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.auth import get_current_user
from app.models.usuario import Usuario
from app.schemas.tarjeta_credito import (
    TarjetaCreditoCreate, 
    TarjetaCreditoUpdate, 
    TarjetaCreditoResponse,
    ResumenTarjeta,
    PagarTarjetaBody,
    PresionFuturaResponse,
    ResultadoPagoTarjeta,
    SimularPesificacionResponse,
    ResumenDeCompraResponse,
    FechasResumenBody,
    DeudaPendienteTarjeta,
    UltimoReintegroTarjeta,
    VencidoSinPagarRead,
)
from app.services import (
    calendario_tarjeta_service,
    debito_automatico_service,
    deuda_apartada_service,
    pago_resumen_service,
    reintegro_service,
    resumen_tarjeta_service,
    tarjeta_archivada_service,
    tarjeta_service,
    idempotencia_service,
)
from app.utils.fecha import hoy_argentina

router = APIRouter()

@router.get("", response_model=list[TarjetaCreditoResponse])
def listar_tarjetas(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.obtener_tarjetas(db, current_user.id)

@router.get("/billetera/{billetera_id}", response_model=list[TarjetaCreditoResponse])
def listar_tarjetas_por_billetera(
    billetera_id: UUID,
    con_deuda: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.obtener_tarjetas_por_billetera(
        db, current_user.id, billetera_id, con_deuda=con_deuda
    )

@router.post("", response_model=TarjetaCreditoResponse, status_code=status.HTTP_201_CREATED)
def crear_tarjeta(
    data: TarjetaCreditoCreate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.crear_tarjeta(db, current_user.id, data)

@router.put("/{tarjeta_id}", response_model=TarjetaCreditoResponse)
def actualizar_tarjeta(
    tarjeta_id: UUID,
    data: TarjetaCreditoUpdate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.actualizar_tarjeta(db, current_user.id, tarjeta_id, data)

@router.post("/{tarjeta_id}/archivar", response_model=TarjetaCreditoResponse)
def archivar_tarjeta(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.archivar_tarjeta(db, current_user.id, tarjeta_id)

@router.post("/{tarjeta_id}/desarchivar", response_model=TarjetaCreditoResponse)
def desarchivar_tarjeta(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return tarjeta_service.desarchivar_tarjeta(db, current_user.id, tarjeta_id)

@router.delete("/{tarjeta_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_tarjeta(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    tarjeta_service.eliminar_tarjeta(db, current_user.id, tarjeta_id)
    return None


@router.get("/presion-futura", response_model=PresionFuturaResponse)
def get_presion_futura(
    meses: int = Query(default=6, ge=1, le=12),
    tarjeta_id: UUID | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Devuelve el total comprometido en cuotas de tarjeta para los próximos N meses,
    desglosado por tarjeta y agrupado por mes de vencimiento del resumen.
    """
    resultado = tarjeta_service.calcular_presion_futura(
        db, current_user, meses, tarjeta_id=tarjeta_id
    )
    return {"success": True, "data": resultado}


@router.get("/{tarjeta_id}/deuda-pendiente", response_model=DeudaPendienteTarjeta)
def obtener_deuda_pendiente(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    tarjeta = db.query(tarjeta_service.TarjetaCredito).filter(
        tarjeta_service.TarjetaCredito.id == tarjeta_id,
        tarjeta_service.TarjetaCredito.usuario_id == current_user.id,
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    deuda = tarjeta_archivada_service.deuda_pendiente(db, tarjeta)
    suscripciones = tarjeta_archivada_service.suscripciones_activas(db, tarjeta)
    return DeudaPendienteTarjeta(
        ars=deuda["ARS"],
        usd=deuda["USD"],
        suscripciones=suscripciones,
    )


@router.get("/{tarjeta_id}/ultimo-reintegro", response_model=UltimoReintegroTarjeta)
def obtener_ultimo_reintegro(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Devuelve a dónde volvió el último reintegro de una compra con esta tarjeta."""
    tarjeta = db.query(tarjeta_service.TarjetaCredito).filter(
        tarjeta_service.TarjetaCredito.id == tarjeta_id,
        tarjeta_service.TarjetaCredito.usuario_id == current_user.id,
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    destino, cuenta = reintegro_service.destino_recordado(db, current_user.id, tarjeta_id)
    return UltimoReintegroTarjeta(destino=destino, billetera_id=cuenta.id if cuenta else None)


@router.get("/{tarjeta_id}/vencidos-sin-pagar", response_model=list[VencidoSinPagarRead])
def obtener_vencidos_sin_pagar(
    tarjeta_id: UUID,
    dolares: Literal["pesos", "dolares", "no"] = Query(default="pesos"),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Devuelve los resúmenes ya vencidos sin pagar de la tarjeta."""
    tarjeta = db.query(tarjeta_service.TarjetaCredito).filter(
        tarjeta_service.TarjetaCredito.id == tarjeta_id,
        tarjeta_service.TarjetaCredito.usuario_id == current_user.id,
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    vencidos = debito_automatico_service.vencidos_para_preguntar(db, tarjeta, dolares)
    return [
        VencidoSinPagarRead(
            vencimiento=v.vencimiento,
            moneda=v.moneda,
            monto=v.monto,
        )
        for v in vencidos
    ]


@router.get("/{tarjeta_id}/resumen", response_model=ResumenTarjeta)
def get_resumen_tarjeta(
    tarjeta_id: UUID,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    tarjeta = db.query(tarjeta_service.TarjetaCredito).filter(
        tarjeta_service.TarjetaCredito.id == tarjeta_id,
        tarjeta_service.TarjetaCredito.usuario_id == current_user.id
    ).first()
    
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")

    resumen = resumen_tarjeta_service.calcular_resumen_actual(db, tarjeta)
    if tarjeta.debito_automatico:
        # Marca si queda deuda vencida anterior al débito automático por pagar a mano.
        resumen.vencido_a_mano = bool(
            deuda_apartada_service.deuda_apartada(db, tarjeta.id).lista
        )
    return resumen


@router.get("/{tarjeta_id}/resumen-de-compra", response_model=ResumenDeCompraResponse)
def resumen_de_compra(
    tarjeta_id: UUID,
    fecha: date = Query(...),
    proximo_resumen: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    tarjeta = db.query(tarjeta_service.TarjetaCredito).filter(
        tarjeta_service.TarjetaCredito.id == tarjeta_id,
        tarjeta_service.TarjetaCredito.usuario_id == current_user.id
    ).first()

    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")

    fecha_cierre, fecha_vencimiento = calendario_tarjeta_service.resumen_de_compra(
        tarjeta=tarjeta,
        fecha_compra=fecha,
        proximo_resumen=proximo_resumen
    )

    return ResumenDeCompraResponse(
        fecha_cierre=fecha_cierre,
        fecha_vencimiento=fecha_vencimiento
    )


@router.post("/{tarjeta_id}/fechas-resumen")
def actualizar_fechas_resumen(
    tarjeta_id: UUID,
    body: FechasResumenBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    return tarjeta_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=current_user.id,
        tarjeta_id=tarjeta_id,
        vencimiento_actual=body.vencimiento_actual,
        fecha_cierre=body.fecha_cierre,
        fecha_vencimiento=body.fecha_vencimiento,
    )


@router.post("/{tarjeta_id}/pagar", response_model=ResultadoPagoTarjeta)
def pagar_tarjeta(
    tarjeta_id: UUID,
    request: Request,
    body: PagarTarjetaBody | None = None,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    fecha_pago = body.fecha_pago if body else None
    if fecha_pago is not None and fecha_pago > hoy_argentina():
        raise HTTPException(
            status_code=400,
            detail="La fecha del pago no puede ser futura.",
        )
    fecha_resumen = body.fecha_resumen if body else None
    monto = body.monto if body else None
    moneda = body.moneda if body else None
    billetera_id = body.billetera_id if body else None
    pesificar = body.pesificar if body else False
    cotizacion_personalizada = body.cotizacion_personalizada if body else None
    monto_pesos_personalizado = body.monto_pesos_personalizado if body else None
    monto_percepcion_personalizado = body.monto_percepcion_personalizado if body else None
    total_pesos = body.total_pesos if body else None
    diferencia_tipo = body.diferencia_tipo if body else "cargos_banco"
    diferencia_categoria_id = body.diferencia_categoria_id if body else None
    diferencia_subcategoria_id = body.diferencia_subcategoria_id if body else None

    cuerpo = body.model_dump(mode="json") if body is not None else None
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=current_user.id,
        cuerpo=cuerpo,
        operar=lambda: pago_resumen_service.pagar_resumen_tarjeta(
            db,
            current_user.id,
            tarjeta_id,
            fecha_pago=fecha_pago,
            fecha_resumen=fecha_resumen,
            monto=monto,
            moneda=moneda,
            billetera_id=billetera_id,
            pesificar=pesificar,
            cotizacion_personalizada=cotizacion_personalizada,
            monto_pesos_personalizado=monto_pesos_personalizado,
            monto_percepcion_personalizado=monto_percepcion_personalizado,
            total_pesos=total_pesos,
            diferencia_tipo=diferencia_tipo,
            diferencia_categoria_id=diferencia_categoria_id,
            diferencia_subcategoria_id=diferencia_subcategoria_id,
            commit=False,
        ),
        serializar=lambda obj: ResultadoPagoTarjeta.model_validate(obj).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )


@router.get("/{tarjeta_id}/simular-pesificacion", response_model=SimularPesificacionResponse)
def simular_pesificacion(
    tarjeta_id: UUID,
    fecha_resumen: date | None = None,
    monto_usd: Decimal | None = Query(default=None, gt=0),
    fecha_pago: date | None = None,
    cotizacion: Decimal | None = Query(default=None, gt=0),
    monto_pesos: Decimal | None = Query(default=None, gt=0),
    monto_percepcion: Decimal | None = Query(default=None, ge=0),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user)
):
    return pago_resumen_service.simular_pesificacion(
        db,
        current_user.id,
        tarjeta_id,
        fecha_resumen=fecha_resumen,
        monto_usd=monto_usd,
        fecha_pago=fecha_pago,
        cotizacion=cotizacion,
        monto_pesos=monto_pesos,
        monto_percepcion=monto_percepcion,
    )

