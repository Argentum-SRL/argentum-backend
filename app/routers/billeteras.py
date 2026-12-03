from __future__ import annotations

from typing import List
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update, delete, exists, or_
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario, Moneda
from app.models.billetera import Billetera, EstadoBilletera
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.ajuste_saldo import AjusteSaldo
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.tarjeta_credito import TarjetaCredito
from app.core.entidades import ENTIDADES, entidad_de_billetera, opciones_de_entidad
from app.schemas.tipos import DecimalJSON
from app.schemas.billetera import (
    BilleteraRead,
    BilleteraUpdate,
    RendimientoEstimadoResponse,
    ConfirmarRendimientoRequest,
    TotalesBilleterasResponse,
)
from app.schemas.entidades import EntidadResponse, OpcionTasaEntidad, EstimacionRendimientoResponse
from app.schemas.ajuste_saldo import (
    ActualizarSaldoRequest,
    AjusteSaldoRead,
    AjustesBilleteraResponse,
    BorradoControlResponse,
    CoberturaRead,
    ControlSaldoPreview,
)
from app.schemas.pregunta_saldo import PreguntaSaldoResponse
from app.services import usuario_service, rendimiento_billetera_service, ajuste_saldo_service, idempotencia_service, pregunta_saldo_service
from app.services.tasas_service import ultimas_tasas, tasa_efectiva, rendimiento_por_saldos
from app.utils.fecha import hoy_argentina


router = APIRouter(prefix="/billeteras", tags=["billeteras"])


class CrearBilleteraRequest(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=100)
    moneda: Moneda
    saldo_inicial: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2, max_digits=15)
    es_principal: bool = False
    es_efectivo: bool = False
    es_inversion: bool = False
    tna: Decimal | None = Field(default=None, ge=Decimal("0"), decimal_places=2, max_digits=6)
    bank_id: str | None = Field(default=None, max_length=50)
    fecha_saldo: date | None = None

    @field_validator("nombre")
    @classmethod
    def validate_nombre(cls, v: str) -> str:
        v_clean = v.strip()
        if not v_clean:
            raise ValueError("El nombre de la billetera no puede estar vacío.")
        return v_clean


class FechaSaldoBody(BaseModel):
    fecha_saldo: date


class PrevisualizarFechaSaldoResponse(BaseModel):
    saldo_actual: DecimalJSON
    saldo_nuevo: DecimalJSON
    cantidad_movimientos: int
    fecha_actual: date
    fecha_nueva: date


@router.get("", response_model=List[BilleteraRead])
def list_billeteras(
    db: Session = Depends(get_db), current_user: Usuario = Depends(get_current_user)
):
    """Devuelve las billeteras del usuario autenticado."""
    # Failsafe: asegurar que tenga las billeteras de efectivo default
    usuario_service.crear_billeteras_efectivo_default(db, current_user.id)
    
    # Optimización N+1: Usar subqueries correlacionadas para verificar transacciones, transferencias, rendimientos y ajustes
    exists_tx = exists().where(Transaccion.billetera_id == Billetera.id)
    exists_tr = exists().where(
        (TransferenciaInterna.billetera_origen_id == Billetera.id) | 
        (TransferenciaInterna.billetera_destino_id == Billetera.id)
    )
    exists_rend = exists().where(RendimientoBilletera.billetera_id == Billetera.id)
    exists_ajuste = exists().where(AjusteSaldo.billetera_id == Billetera.id)
    
    stmt = select(Billetera, (exists_tx | exists_tr | exists_rend | exists_ajuste).label("has_tx")).where(Billetera.usuario_id == current_user.id)
    rows = db.execute(stmt).all()
    
    results = []
    for b, has_tx in rows:
        b_read = BilleteraRead.model_validate(b)
        b_read.tiene_transacciones = has_tx
        results.append(b_read)

    return results


@router.get("/entidades", response_model=List[EntidadResponse])
def listar_entidades(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """
    Devuelve el catálogo de entidades financieras soportadas,
    con sus opciones de tasas, topes y condiciones actualizadas.
    """
    hoy = hoy_argentina()

    # Recolectar todas las claves de tasas requeridas
    todas_claves = set()
    for ent_id in ENTIDADES:
        _, _, claves = opciones_de_entidad(ent_id)
        todas_claves.update(claves)

    tasas_map = ultimas_tasas(db, list(todas_claves)) if todas_claves else {}

    resultado = []
    for ent_id, info in ENTIDADES.items():
        nombre = info["nombre"]
        fuente_info = info.get("fuente")

        if not fuente_info or not isinstance(fuente_info, dict):
            resultado.append(
                EntidadResponse(
                    id=ent_id,
                    nombre=nombre,
                    tipo_fuente=None,
                    clave_base=None,
                    opciones=[],
                )
            )
            continue

        tipo_fuente, clave_base, _ = opciones_de_entidad(ent_id)
        opciones = []
        for opt_cfg in fuente_info.get("opciones", []):
            clave = opt_cfg["clave"]
            tipo_opt = "cuenta" if opt_cfg.get("fuente") == "argentinadatos_cuentas" else "fci"
            etiqueta = opt_cfg.get("etiqueta", clave)
            tope_fijo = opt_cfg.get("tope")
            fila = tasas_map.get(clave)

            if fila:
                es_vieja = (hoy - fila.fecha_dato).days > 7
                tope_val = Decimal(str(tope_fijo)) if tope_fijo is not None else fila.tope
                opciones.append(
                    OpcionTasaEntidad(
                        clave=clave,
                        tipo=tipo_opt,
                        etiqueta=etiqueta,
                        tna=fila.tna,
                        tope=tope_val,
                        condiciones=fila.condiciones,
                        fecha_dato=fila.fecha_dato,
                        vieja=es_vieja,
                    )
                )
            else:
                tope_val = Decimal(str(tope_fijo)) if tope_fijo is not None else None
                opciones.append(
                    OpcionTasaEntidad(
                        clave=clave,
                        tipo=tipo_opt,
                        etiqueta=etiqueta,
                        tna=None,
                        tope=tope_val,
                        condiciones=None,
                        fecha_dato=None,
                        vieja=False,
                    )
                )

        resultado.append(
            EntidadResponse(
                id=ent_id,
                nombre=nombre,
                tipo_fuente=tipo_fuente,
                clave_base=clave_base,
                opciones=opciones,
            )
        )

    return resultado


@router.get("/estimar-rendimiento", response_model=EstimacionRendimientoResponse)
def estimar_rendimiento(
    saldo: Decimal = Query(..., ge=0, description="Saldo para la estimación"),
    entidad_id: str | None = Query(default=None),
    nivel: str | None = Query(default=None),
    tna: Decimal | None = Query(default=None, gt=0),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Estima el rendimiento diario y mensual para un saldo dado con tasa de catálogo o manual."""
    hoy = hoy_argentina()

    claves_buscar = []
    if entidad_id:
        _, _, claves_buscar = opciones_de_entidad(entidad_id)

    tasas_por_clave = ultimas_tasas(db, claves_buscar) if claves_buscar else {}

    billetera_mem = Billetera(
        es_efectivo=False,
        entidad_id=entidad_id,
        nivel_tasa=nivel,
        tna=tna,
        saldo_actual=saldo,
    )
    tasa_ef = tasa_efectiva(billetera_mem, tasas_por_clave, saldo, hoy)

    if tasa_ef.tna is not None and not tasa_ef.vieja and tasa_ef.tna > Decimal("0"):
        por_dia = rendimiento_por_saldos({hoy: saldo}, tasa_ef.tna, tasa_ef.tope)
        por_mes = rendimiento_por_saldos(
            {hoy - timedelta(days=i): saldo for i in range(30)}, tasa_ef.tna, tasa_ef.tope
        )
    else:
        por_dia = None
        por_mes = None

    return EstimacionRendimientoResponse(
        entidad_id=tasa_ef.entidad_id,
        tna=tasa_ef.tna,
        origen=tasa_ef.origen,
        clave=tasa_ef.clave,
        fecha_dato=tasa_ef.fecha_dato,
        vieja=tasa_ef.vieja,
        tope=tasa_ef.tope,
        por_dia=por_dia,
        por_mes=por_mes,
    )


@router.get("/pregunta-saldo", response_model=PreguntaSaldoResponse)
def obtener_pregunta_saldo(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Obtiene la billetera sugerida para la pregunta de saldo de un toque en el dashboard."""
    hoy = hoy_argentina()
    billetera = pregunta_saldo_service.elegir_billetera_pregunta(db, current_user.id, hoy)
    if not billetera:
        return PreguntaSaldoResponse(billetera=None)

    has_tx = db.query(exists().where(Transaccion.billetera_id == billetera.id)).scalar()
    has_tr = db.query(exists().where(or_(
        TransferenciaInterna.billetera_origen_id == billetera.id,
        TransferenciaInterna.billetera_destino_id == billetera.id
    ))).scalar()
    has_rend = db.query(exists().where(RendimientoBilletera.billetera_id == billetera.id)).scalar()
    has_ajuste = db.query(exists().where(AjusteSaldo.billetera_id == billetera.id)).scalar()

    b_read = BilleteraRead.model_validate(billetera)
    b_read.tiene_transacciones = bool(has_tx or has_tr or has_rend or has_ajuste)
    return PreguntaSaldoResponse(billetera=b_read)


@router.post("/{billetera_id}/pregunta-saldo/saltear", status_code=status.HTTP_204_NO_CONTENT)
def saltear_pregunta_saldo(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Pospone por 30 días la pregunta de saldo para una billetera."""
    hoy = hoy_argentina()
    pregunta_saldo_service.saltear_pregunta(db, current_user.id, billetera_id, hoy, commit=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/totales", response_model=TotalesBilleterasResponse)
def obtener_totales_billeteras(
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Suma saldos de billeteras activas por moneda y su equivalente en pesos."""
    from app.services import dashboard_service

    activas = db.execute(
        select(Billetera).where(
            Billetera.usuario_id == current_user.id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
    ).scalars().all()

    total_ars = Decimal("0.00")
    total_usd = Decimal("0.00")
    for b in activas:
        saldo = Decimal(str(b.saldo_actual or 0))
        if b.moneda == Moneda.USD:
            total_usd += saldo
        else:
            total_ars += saldo

    total_ars = total_ars.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_usd = total_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    cotizacion_usd: Decimal | None = None
    try:
        cot = dashboard_service.get_cotizacion_usuario(current_user)
        venta = cot.get("venta") if isinstance(cot, dict) else None
        if venta is not None and Decimal(str(venta)) > Decimal("0"):
            cotizacion_usd = Decimal(str(venta))
    except Exception:
        cotizacion_usd = None

    equivalente = total_ars
    if cotizacion_usd is not None:
        equivalente = (total_ars + total_usd * cotizacion_usd).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    return TotalesBilleterasResponse(
        total_ars=total_ars,
        total_usd=total_usd,
        cotizacion_usd=cotizacion_usd,
        equivalente_total=equivalente,
    )


@router.get("/{billetera_id}", response_model=BilleteraRead)
def get_billetera(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Obtiene una billetera específica por ID."""
    stmt = select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id)
    billetera = db.execute(stmt).scalars().one_or_none()
    
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    
    # Verificamos transacciones, transferencias, rendimientos y ajustes por separado para mayor seguridad
    has_tx = db.query(exists().where(Transaccion.billetera_id == billetera_id)).scalar()
    has_tr = db.query(exists().where(or_(
        TransferenciaInterna.billetera_origen_id == billetera_id,
        TransferenciaInterna.billetera_destino_id == billetera_id
    ))).scalar()
    has_rend = db.query(exists().where(RendimientoBilletera.billetera_id == billetera_id)).scalar()
    has_ajuste = db.query(exists().where(AjusteSaldo.billetera_id == billetera_id)).scalar()
    
    b_read = BilleteraRead.model_validate(billetera)
    b_read.tiene_transacciones = bool(has_tx or has_tr or has_rend or has_ajuste)
    return b_read


@router.get("/{billetera_id}/rendimiento-estimado", response_model=RendimientoEstimadoResponse)
def get_rendimiento_estimado(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Calcula y devuelve el rendimiento estimado de una billetera de inversión."""
    return rendimiento_billetera_service.calcular_rendimiento_estimado(db, current_user.id, billetera_id)


@router.post("/{billetera_id}/rendimiento", response_model=BilleteraRead)
def registrar_rendimiento(
    billetera_id: str,
    request: Request,
    body: ConfirmarRendimientoRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Registra y acredita un rendimiento manual en una billetera de inversión."""
    cuerpo = body.model_dump(mode="json")

    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=current_user.id,
        cuerpo=cuerpo,
        operar=lambda: rendimiento_billetera_service.confirmar_rendimiento(
            db, current_user.id, billetera_id, monto=body.monto, fecha=body.fecha, commit=False
        ),
        serializar=lambda b: BilleteraRead.model_validate(b).model_copy(update={
            "tiene_transacciones": bool(
                db.query(exists().where(Transaccion.billetera_id == b.id)).scalar()
                or db.query(exists().where(or_(TransferenciaInterna.billetera_origen_id == b.id, TransferenciaInterna.billetera_destino_id == b.id))).scalar()
                or db.query(exists().where(RendimientoBilletera.billetera_id == b.id)).scalar()
                or db.query(exists().where(AjusteSaldo.billetera_id == b.id)).scalar()
            )
        }).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )


@router.post("", response_model=BilleteraRead, status_code=status.HTTP_201_CREATED)
def create_billetera(
    body: CrearBilleteraRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    if body.es_efectivo and body.tna is not None:
        raise HTTPException(
            status_code=400,
            detail="Una billetera de efectivo no puede tener tasa.",
        )

    if body.saldo_inicial and body.saldo_inicial > Decimal("0"):
        tiene_punto_partida = True
        fecha_saldo_creacion = body.fecha_saldo
        if fecha_saldo_creacion is not None:
            hoy = hoy_argentina()
            if fecha_saldo_creacion > hoy:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={
                        "detail": "La fecha del saldo no puede ser futura.",
                        "error": {
                            "code": "UNPROCESSABLE",
                            "message": "La fecha del saldo no puede ser futura.",
                        },
                    },
                )
            if (hoy - fecha_saldo_creacion).days > 730:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={
                        "detail": "La fecha del saldo no puede ser de hace más de 2 años.",
                        "error": {
                            "code": "UNPROCESSABLE",
                            "message": "La fecha del saldo no puede ser de hace más de 2 años.",
                        },
                    },
                )
    else:
        tiene_punto_partida = False
        fecha_saldo_creacion = None

    if body.tna is not None:
        fecha_ultimo_rendimiento = datetime.now(timezone.utc)
    else:
        fecha_ultimo_rendimiento = None

    if body.es_principal:
        db.execute(
            update(Billetera).where(Billetera.usuario_id == current_user.id).values(es_principal=False)
        )

    entidad_id = body.bank_id if (body.bank_id and body.bank_id in ENTIDADES) else None

    b = Billetera(
        usuario_id=current_user.id,
        nombre=body.nombre,
        moneda=body.moneda,
        saldo_inicial=body.saldo_inicial,
        saldo_actual=body.saldo_inicial,
        es_principal=body.es_principal,
        es_efectivo=body.es_efectivo,
        es_inversion=body.es_inversion,
        tna=body.tna,
        entidad_id=entidad_id,
        fecha_ultimo_rendimiento=fecha_ultimo_rendimiento,
        fecha_saldo=fecha_saldo_creacion,
        tiene_punto_partida=tiene_punto_partida,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


@router.put("/{billetera_id}", response_model=BilleteraRead)
@router.patch("/{billetera_id}", response_model=BilleteraRead)
def update_billetera(
    billetera_id: str,
    body: BilleteraUpdate,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):

    stmt = select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id)
    billetera = db.execute(stmt).scalars().one_or_none()
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")

    es_efectivo_target = body.es_efectivo if body.es_efectivo is not None else billetera.es_efectivo
    if es_efectivo_target and body.tna is not None:
        raise HTTPException(
            status_code=400,
            detail="Una billetera de efectivo no puede tener tasa.",
        )
    if body.es_efectivo is True and billetera.tna is not None and body.tna is None and "tna" not in body.model_fields_set:
        raise HTTPException(
            status_code=400,
            detail="Una billetera de efectivo no puede tener tasa.",
        )

    # Validación de bank_id
    if "bank_id" in body.model_fields_set and body.bank_id is not None:
        if body.bank_id not in ENTIDADES:
            raise HTTPException(status_code=400, detail="Esa entidad no existe.")

    entidad_target = body.bank_id if "bank_id" in body.model_fields_set else entidad_de_billetera(billetera)

    # Validación de nivel_tasa
    if "nivel_tasa" in body.model_fields_set and body.nivel_tasa is not None:
        tipo, clave_base, valid_opts = opciones_de_entidad(entidad_target)
        if not valid_opts or body.nivel_tasa not in valid_opts:
            raise HTTPException(status_code=400, detail="Ese nivel no corresponde a esta billetera.")
        billetera.nivel_tasa = body.nivel_tasa
        if billetera.entidad_id is None and entidad_target is not None:
            billetera.entidad_id = entidad_target
    elif "nivel_tasa" in body.model_fields_set and body.nivel_tasa is None:
        billetera.nivel_tasa = None
    elif "bank_id" in body.model_fields_set and billetera.nivel_tasa is not None:
        # Si cambia la entidad y el nivel guardado deja de corresponder, el nivel pasa a None
        _, _, valid_opts = opciones_de_entidad(entidad_target)
        if billetera.nivel_tasa not in valid_opts:
            billetera.nivel_tasa = None

    if "bank_id" in body.model_fields_set:
        billetera.entidad_id = body.bank_id


    if "tna" in body.model_fields_set:
        if body.tna is not None:
            billetera.tna = body.tna
            if billetera.fecha_ultimo_rendimiento is None:
                billetera.fecha_ultimo_rendimiento = datetime.now(timezone.utc)
        else:
            billetera.tna = None
            # No borrar fecha_ultimo_rendimiento si tna pasa a None

    if body.es_principal:
        db.execute(
            update(Billetera).where(Billetera.usuario_id == current_user.id).values(es_principal=False)
        )

    if body.moneda is not None and body.moneda != billetera.moneda:
        has_tx = db.query(exists().where(Transaccion.billetera_id == billetera_id)).scalar()
        has_tr = db.query(exists().where(
            (TransferenciaInterna.billetera_origen_id == billetera_id) |
            (TransferenciaInterna.billetera_destino_id == billetera_id)
        )).scalar()
        has_rend = db.query(exists().where(RendimientoBilletera.billetera_id == billetera_id)).scalar()
        has_ajuste = db.query(exists().where(AjusteSaldo.billetera_id == billetera_id)).scalar()
        if has_tx or has_tr or has_rend or has_ajuste:
            raise HTTPException(
                status_code=400,
                detail=(
                    "No se puede cambiar la moneda de una billetera "
                    "con transacciones o transferencias."
                ),
            )

    if billetera.es_efectivo:
        # Solo se permite cambiar el nombre y el estado
        if body.nombre is not None:
            billetera.nombre = body.nombre
        if body.estado is not None:
            billetera.estado = body.estado
    else:
        for attr in ('nombre', 'moneda', 'es_principal', 'es_efectivo', 'es_inversion', 'estado'):
            val = getattr(body, attr, None)
            if val is not None:
                setattr(billetera, attr, val)

    db.commit()
    db.refresh(billetera)
    return billetera


@router.delete("/{billetera_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_billetera(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    stmt = select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id)
    billetera = db.execute(stmt).scalars().one_or_none()
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")

    if billetera.es_efectivo:
        raise HTTPException(
            status_code=400,
            detail="Las billeteras de efectivo no se pueden eliminar.",
        )

    # VERIFICACIÓN DE INTEGRIDAD
    from app.models.suscripcion import Suscripcion
    from app.models.grupo_cuotas import GrupoCuotas

    exists_tx = exists().where(Transaccion.billetera_id == billetera_id)
    exists_tr = exists().where(
        (TransferenciaInterna.billetera_origen_id == billetera_id) | 
        (TransferenciaInterna.billetera_destino_id == billetera_id)
    )
    exists_sub = exists().where(Suscripcion.billetera_id == billetera_id)
    exists_rend = exists().where(RendimientoBilletera.billetera_id == billetera_id)
    exists_ajuste = exists().where(AjusteSaldo.billetera_id == billetera_id)
    
    check_stmt = select(
        exists_tx.label("has_tx"),
        exists_tr.label("has_tr"),
        exists_sub.label("has_sub"),
        exists_rend.label("has_rend"),
        exists_ajuste.label("has_ajuste"),
    )
    check_res = db.execute(check_stmt).one()
    
    if check_res.has_tx:
        raise HTTPException(
            status_code=400,
            detail=(
                "Esta billetera tiene transacciones: no se puede eliminar. "
                "Archivala."
            ),
        )

    if check_res.has_tr:
        raise HTTPException(
            status_code=400,
            detail=(
                "Esta billetera tiene transferencias: no se puede eliminar. "
                "Archivala."
            ),
        )

    if check_res.has_sub:
        raise HTTPException(
            status_code=400,
            detail=(
                "Esta billetera tiene suscripciones activas: "
                "archivala o cancelá las suscripciones."
            ),
        )

    if check_res.has_rend:
        raise HTTPException(
            status_code=400,
            detail=(
                "Esta billetera tiene rendimientos: no se puede eliminar. "
                "Archivala."
            ),
        )

    if check_res.has_ajuste:
        raise HTTPException(
            status_code=400,
            detail=(
                "Esta billetera tiene ajustes de saldo: no se puede eliminar. "
                "Archivala."
            ),
        )

    # Chequear las tarjetas de crédito asociadas
    cards = db.execute(select(TarjetaCredito).where(TarjetaCredito.billetera_id == billetera_id)).scalars().all()
    if cards:
        tarjetas_bloqueantes = []
        for c in cards:
            has_tx = db.execute(select(exists().where(Transaccion.tarjeta_id == c.id))).scalar()
            has_cuotas = db.execute(select(exists().where(GrupoCuotas.tarjeta_id == c.id))).scalar()
            has_sub = db.execute(select(exists().where(Suscripcion.tarjeta_id == c.id))).scalar()
            if has_tx or has_cuotas or has_sub:
                tarjetas_bloqueantes.append(c)

        if tarjetas_bloqueantes:
            nombres = ", ".join(t.nombre for t in tarjetas_bloqueantes)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"La tarjeta {nombres} tiene transacciones. "
                    "Archivala o eliminala primero."
                    if len(tarjetas_bloqueantes) == 1
                    else f"Las tarjetas {nombres} tienen transacciones. "
                    "Archivalas o eliminalas primero."
                ),
            )
        
        # Si las tarjetas no tienen consumos ni dependencias, las eliminamos automáticamente
        db.execute(delete(TarjetaCredito).where(TarjetaCredito.billetera_id == billetera_id))

    from app.models.meta_cuenta import MetaCuenta
    from app.services.cuentas_service import limpiar_contenedor

    contenedor_id = billetera.contenedor_id
    db.execute(delete(MetaCuenta).where(MetaCuenta.billetera_id == billetera.id))
    res = db.execute(delete(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id))
    if res.rowcount > 0 and contenedor_id is not None:
        limpiar_contenedor(db, contenedor_id, commit=False)
    db.commit()
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    return


@router.post("/{billetera_id}/archivar", response_model=BilleteraRead)
def archivar_billetera(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    stmt = select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id)
    billetera = db.execute(stmt).scalars().one_or_none()
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    billetera.estado = EstadoBilletera.ARCHIVADA
    db.commit()
    db.refresh(billetera)
    return billetera


@router.post("/{billetera_id}/desarchivar", response_model=BilleteraRead)
def desarchivar_billetera(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    stmt = select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == current_user.id)
    billetera = db.execute(stmt).scalars().one_or_none()
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    billetera.estado = EstadoBilletera.ACTIVA
    db.commit()
    db.refresh(billetera)
    return billetera


@router.get("/{billetera_id}/control-saldo", response_model=ControlSaldoPreview)
def previsualizar_control_saldo(
    billetera_id: str,
    saldo: Decimal = Query(..., ge=0, description="Saldo declarado actual en la billetera"),
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Genera la vista previa de un control de saldo antes de su confirmación."""
    return ajuste_saldo_service.previsualizar_control(
        db, current_user.id, billetera_id, saldo_declarado=saldo
    )


@router.post("/{billetera_id}/ajustes", response_model=BilleteraRead)
def actualizar_saldo(
    billetera_id: str,
    request: Request,
    body: ActualizarSaldoRequest,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Registra un control de saldo ("Actualizar saldo") en la billetera."""
    cuerpo = body.model_dump(mode="json")

    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=current_user.id,
        cuerpo=cuerpo,
        operar=lambda: (
            ajuste_saldo_service.registrar_control(
                db,
                current_user.id,
                billetera_id,
                saldo_declarado=body.saldo_declarado,
                rendimiento=body.rendimiento,
                commit=False,
            ),
            db.get(Billetera, billetera_id)
        )[1],
        serializar=lambda b: BilleteraRead.model_validate(b).model_copy(update={
            "tiene_transacciones": bool(
                db.query(exists().where(Transaccion.billetera_id == b.id)).scalar()
                or db.query(exists().where(or_(TransferenciaInterna.billetera_origen_id == b.id, TransferenciaInterna.billetera_destino_id == b.id))).scalar()
                or db.query(exists().where(RendimientoBilletera.billetera_id == b.id)).scalar()
                or db.query(exists().where(AjusteSaldo.billetera_id == b.id)).scalar()
            )
        }).model_dump(mode="json"),
        codigo=status.HTTP_200_OK,
    )


@router.get("/{billetera_id}/ajustes", response_model=AjustesBilleteraResponse)
def listar_ajustes_billetera(
    billetera_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Lista el historial de ajustes de saldo y la cobertura para la billetera."""
    ajustes = ajuste_saldo_service.listar_ajustes(db, current_user.id, billetera_id)
    cobertura_dict = ajuste_saldo_service.calcular_cobertura(db, billetera_id)
    ultimo_id = ajustes[0].id if ajustes else None
    items = [
        AjusteSaldoRead.model_validate(a).model_copy(
            update={"se_puede_borrar": a.id == ultimo_id}
        )
        for a in ajustes
    ]
    return AjustesBilleteraResponse(
        ajustes=items,
        cobertura=CoberturaRead(**cobertura_dict),
    )


@router.get(
    "/{billetera_id}/ajustes/{ajuste_id}/borrado",
    response_model=BorradoControlResponse,
)
def previsualizar_borrado_ajuste_billetera(
    billetera_id: str,
    ajuste_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Previsualiza sin escribir el saldo resultante al borrar un control."""
    return ajuste_saldo_service.previsualizar_borrado(
        db, current_user.id, billetera_id, ajuste_id
    )


@router.delete("/{billetera_id}/ajustes/{ajuste_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_ajuste_billetera(
    billetera_id: str,
    ajuste_id: str,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Elimina y revierte un ajuste de saldo."""
    ajuste_saldo_service.eliminar_ajuste(
        db, current_user.id, ajuste_id, billetera_id=billetera_id, commit=True
    )
    return None


@router.post(
    "/{billetera_id}/fecha-saldo/previsualizar",
    response_model=PrevisualizarFechaSaldoResponse,
)
def previsualizar_cambio_fecha_endpoint(
    billetera_id: str,
    body: FechaSaldoBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Previsualiza el impacto de retroceder la fecha de saldo sin modificar datos."""
    from app.services.fecha_saldo_service import previsualizar_cambio_fecha
    return previsualizar_cambio_fecha(db, current_user.id, billetera_id, body.fecha_saldo)


@router.patch(
    "/{billetera_id}/fecha-saldo",
    response_model=BilleteraRead,
)
def cambiar_fecha_saldo_endpoint(
    billetera_id: str,
    body: FechaSaldoBody,
    db: Session = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
):
    """Cambia la fecha de saldo hacia atrás, actualizando saldo actual e inicial."""
    from app.services.fecha_saldo_service import cambiar_fecha_saldo
    return cambiar_fecha_saldo(db, current_user.id, billetera_id, body.fecha_saldo)
