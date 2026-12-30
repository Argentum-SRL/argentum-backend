import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID
from calendar import monthrange
from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy import and_, extract, or_
from sqlalchemy.orm import Session, joinedload

logger = logging.getLogger(__name__)

from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina
from app.models.tarjeta_credito import TarjetaCredito, EstadoTarjeta
from app.models.billetera import Billetera
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.grupo_cuotas import GrupoCuotas
from app.models.cuota import Cuota
from app.models.saldo_arrastrado import SaldoArrastradoTarjeta, EstadoSaldoArrastrado
from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
from app.models.usuario import Moneda
from app.services import calendario_tarjeta_service, fechas_resumen_service
from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta
from app.services.textos_avisos_web import texto_resumen_impago
from app.schemas.tarjeta_credito import (
    TarjetaCreditoCreate,
    TarjetaCreditoUpdate,
)

MESES_ES = {
    "January": "Enero", "February": "Febrero", "March": "Marzo",
    "April": "Abril", "May": "Mayo", "June": "Junio",
    "July": "Julio", "August": "Agosto", "September": "Septiembre",
    "October": "Octubre", "November": "Noviembre", "December": "Diciembre"
}


def calcular_primer_vencimiento(
    fecha_compra: date,
    dia_cierre: int,
    dia_vencimiento: int,
    proximo_resumen: bool = False
) -> date:
    """
    Calcula la fecha del primer vencimiento de una compra con tarjeta.
    Si la compra es antes o el mismo día del cierre, entra en el cierre de ese mes.
    Si es después del cierre, entra en el cierre del mes siguiente.
    La fecha de vencimiento dependerá de si el vencimiento es en el mismo mes del cierre o al siguiente.

    DECISIÓN DE PRODUCTO:
    - El vencimiento de una tarjeta se ajusta al primer día hábil SIGUIENTE (posterior) cuando
      cae sábado, domingo o feriado bancario en Argentina.
    - El cierre NO se ajusta por día hábil: los bancos comerciales cierran sus ciclos en fecha fija.
    """
    # 1. Determinar el mes de cierre correspondiente a la compra
    if fecha_compra.day <= dia_cierre:
        mes_cierre = fecha_compra
    else:
        mes_cierre = fecha_compra + relativedelta(months=1)

    # 2. Determinar el mes de vencimiento a partir del mes de cierre
    if dia_vencimiento <= dia_cierre:
        mes_vencimiento = mes_cierre + relativedelta(months=1)
    else:
        mes_vencimiento = mes_cierre

    # 3. Sumar mes adicional si se solicita diferir al próximo resumen
    if proximo_resumen:
        mes_vencimiento = mes_vencimiento + relativedelta(months=1)

    ultimo_dia = monthrange(mes_vencimiento.year, mes_vencimiento.month)[1]
    dia_real = min(dia_vencimiento, ultimo_dia)
    fecha_nominal = mes_vencimiento.replace(day=dia_real)

    from app.services.dias_habiles_service import ajustar_fecha_habil_sync
    return ajustar_fecha_habil_sync(fecha_nominal, direccion="posterior")


def calcular_cierre_de_compra(
    fecha_compra: date,
    dia_cierre: int,
    proximo_resumen: bool = False
) -> date:
    """
    Calcula la fecha de cierre del resumen en el que entra una compra con tarjeta.
    El mes de cierre es el de la compra si el día es menor o igual al día de cierre,
    si no el siguiente; con proximo_resumen se suma un mes.
    El día es min(dia_cierre, último día del mes).
    Sin ajuste por día hábil.
    """
    if fecha_compra.day <= dia_cierre:
        mes_cierre = fecha_compra
    else:
        mes_cierre = fecha_compra + relativedelta(months=1)

    if proximo_resumen:
        mes_cierre = mes_cierre + relativedelta(months=1)

    ultimo_dia = monthrange(mes_cierre.year, mes_cierre.month)[1]
    dia_real = min(dia_cierre, ultimo_dia)
    return mes_cierre.replace(day=dia_real)


def calcular_fecha_vencimiento_proximo(tarjeta: TarjetaCredito, hoy: date | None = None) -> date:
    """Devuelve la fecha del próximo vencimiento de la tarjeta a partir de hoy delegando en el calendario."""
    return calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)


def resumen_tiene_pago(
    db: Session,
    tarjeta_id: UUID,
    vencimiento: date,
) -> bool:
    """Indica si hay un pago confirmado o sin estado para ese resumen de tarjeta."""
    from app.models.transaccion import (
        EstadoVerificacionTransaccion,
        TipoTransaccion,
    )
    from sqlalchemy import or_

    pago_confirmado = (
        db.query(Transaccion)
        .filter(
            Transaccion.tarjeta_id == tarjeta_id,
            Transaccion.pago_resumen_vencimiento == vencimiento,
            Transaccion.tipo == TipoTransaccion.EGRESO,
            or_(
                Transaccion.estado_verificacion
                == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
        )
        .first()
    )
    return pago_confirmado is not None


def mensaje_resumen_impago(db: Session, tarjeta: TarjetaCredito, vencimiento: date) -> str | None:
    """El aviso de lo que queda sin ningún pago en ese resumen. None si no queda nada."""
    detalle = obtener_detalle_resumen_vencimiento(db, tarjeta.id, vencimiento)
    montos = montos_resumen_impago(detalle, tarjeta.moneda)
    return texto_resumen_impago(nombre_tarjeta_wpp(tarjeta), vencimiento, montos) if montos else None


def obtener_resumen_impago(db: Session, tarjeta: TarjetaCredito) -> dict | None:
    """
    Si la tarjeta tiene un resumen vencido sin pago confirmado y con monto > 0,
    y hay una notificación RESUMEN_IMPAGO sin archivar para ese resumen,
    devuelve {vencimiento, monto, moneda, notificacion_id, mensaje}. En caso contrario, None.
    """
    from app.models.notificacion import Notificacion, TipoNotificacion

    notif = (
        db.query(Notificacion)
        .filter(
            Notificacion.usuario_id == tarjeta.usuario_id,
            Notificacion.entidad_id == tarjeta.id,
            Notificacion.tipo == TipoNotificacion.RESUMEN_IMPAGO,
            Notificacion.archivada == False,
        )
        .order_by(Notificacion.created_at.desc())
        .first()
    )
    if not notif:
        return None

    # Obtener fecha de vencimiento
    vencimiento: date | None = None
    if notif.datos_template and notif.datos_template.get("vencimiento"):
        try:
            vencimiento = date.fromisoformat(str(notif.datos_template["vencimiento"]))
        except Exception:
            logger.warning("No se pudo interpretar la fecha de vencimiento en datos_template de RESUMEN_IMPAGO", exc_info=True)

    if not vencimiento and notif.grupo_agrupacion:
        try:
            partes = notif.grupo_agrupacion.split("_")
            if len(partes) >= 4 and len(partes[3]) == 8:
                vencimiento = datetime.strptime(partes[3], "%Y%m%d").date()
        except Exception:
            logger.warning("No se pudo extraer la fecha de vencimiento del grupo_agrupacion de RESUMEN_IMPAGO", exc_info=True)

    if not vencimiento:
        return None

    detalle = obtener_detalle_resumen_vencimiento(db, tarjeta.id, vencimiento)
    montos = montos_resumen_impago(detalle, tarjeta.moneda)
    if not montos:
        return None

    # Se ofrece pagar de a una moneda: primero la de la tarjeta
    propia = _valor_moneda(tarjeta.moneda)
    moneda_str = propia if propia in montos else next(iter(montos))
    return {
        "vencimiento": vencimiento,
        "monto": montos[moneda_str],
        "moneda": moneda_str,
        "notificacion_id": notif.id,
        # Con lo que falta hoy: el aviso guardado puede nombrar una moneda que ya se pagó
        "mensaje": texto_resumen_impago(nombre_tarjeta_wpp(tarjeta), vencimiento, montos),
    }


def _paga_dolares_con_por_tarjeta(
    db: Session,
    tarjeta_ids: list[UUID],
) -> dict[UUID, Literal["pesos", "dolares"] | None]:
    """Con qué se pagó la última vez la parte en dólares de cada tarjeta ('pesos', 'dolares' o None)."""
    if not tarjeta_ids:
        return {}
    filas = (
        db.query(
            Transaccion.tarjeta_id,
            Transaccion.moneda_original,
        )
        .filter(
            Transaccion.tarjeta_id.in_(tarjeta_ids),
            Transaccion.pago_resumen_vencimiento.is_not(None),
            Transaccion.tipo == TipoTransaccion.EGRESO,
            or_(
                Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
            or_(
                Transaccion.moneda_original == Moneda.USD,
                and_(
                    Transaccion.moneda_original.is_(None),
                    Transaccion.moneda == Moneda.USD,
                ),
            ),
        )
        .order_by(Transaccion.fecha.desc(), Transaccion.fecha_creacion.desc())
        .all()
    )
    resultado: dict[UUID, Literal["pesos", "dolares"] | None] = {
        tid: None for tid in tarjeta_ids
    }
    for tid, mon_orig in filas:
        if tid in resultado and resultado[tid] is None:
            resultado[tid] = "pesos" if mon_orig == Moneda.USD else "dolares"
    return resultado


def obtener_tarjetas(db: Session, usuario_id: UUID) -> list[TarjetaCredito]:
    tarjetas = db.query(TarjetaCredito).filter(
        TarjetaCredito.usuario_id == usuario_id,
        TarjetaCredito.estado == EstadoTarjeta.ACTIVA
    ).all()
    modos_usd = _paga_dolares_con_por_tarjeta(db, [t.id for t in tarjetas])
    for t in tarjetas:
        t.resumen_impago = obtener_resumen_impago(db, t)
        t.paga_dolares_con = modos_usd.get(t.id)
    return tarjetas


def obtener_tarjetas_por_billetera(
    db: Session,
    usuario_id: UUID,
    billetera_id: UUID,
    con_deuda: bool = False,
) -> list[TarjetaCredito]:
    cond = (
        cond_tarjeta_que_cuenta()
        if con_deuda
        else TarjetaCredito.estado == EstadoTarjeta.ACTIVA
    )
    tarjetas = db.query(TarjetaCredito).filter(
        TarjetaCredito.usuario_id == usuario_id,
        TarjetaCredito.billetera_id == billetera_id,
        cond,
    ).all()
    if con_deuda:
        tarjetas.sort(key=lambda t: t.estado == EstadoTarjeta.ARCHIVADA)
    modos_usd = _paga_dolares_con_por_tarjeta(db, [t.id for t in tarjetas])
    for t in tarjetas:
        t.resumen_impago = obtener_resumen_impago(db, t)
        t.paga_dolares_con = modos_usd.get(t.id)
    return tarjetas


def obtener_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID) -> TarjetaCredito | None:
    t = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id,
    ).first()
    if t:
        t.resumen_impago = obtener_resumen_impago(db, t)
        t.paga_dolares_con = _paga_dolares_con_por_tarjeta(db, [t.id]).get(t.id)
    return t


def crear_tarjeta(db: Session, usuario_id: UUID, data: TarjetaCreditoCreate) -> TarjetaCredito:
    # Validar que la billetera pertenece al usuario
    billetera = db.query(Billetera).filter(
        Billetera.id == data.billetera_id,
        Billetera.usuario_id == usuario_id
    ).first()
    
    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    from app.services.plazo_fijo_service import controlar_plazo_fijo
    controlar_plazo_fijo(billetera)
    
    # Validar que la billetera no sea de efectivo
    if billetera.es_efectivo:
        raise HTTPException(
            status_code=400, 
            detail="Las billeteras de efectivo no pueden tener tarjetas."
        )

    # Validar que la moneda de la tarjeta coincida con la de la billetera
    if data.moneda != billetera.moneda:
        raise HTTPException(
            status_code=400,
            detail=(
                "La tarjeta tiene que estar en la misma moneda "
                "que su billetera."
            ),
        )

    # Deducir regla de cierre y vencimiento (Decisión 4)
    if data.proximo_cierre is not None and data.proximo_vencimiento is not None:
        regla_dict = calendario_tarjeta_service.deducir_regla_tarjeta(
            proximo_cierre=data.proximo_cierre,
            proximo_vencimiento=data.proximo_vencimiento,
            ultimo_cierre=data.ultimo_cierre
        )
    else:
        regla_dict = {
            "regla_cierre": "dia_fijo",
            "dia_cierre": data.dia_cierre or 1,
            "dia_vencimiento": data.dia_vencimiento or 1,
            "semana_cierre": None,
            "dia_semana_cierre": None,
            "dias_hasta_vencimiento": None,
        }

    nueva_tarjeta = TarjetaCredito(
        usuario_id=usuario_id,
        billetera_id=data.billetera_id,
        nombre=data.nombre,
        apodo=data.apodo,
        red=data.red,
        dia_cierre=regla_dict["dia_cierre"],
        dia_vencimiento=regla_dict["dia_vencimiento"],
        regla_cierre=regla_dict["regla_cierre"],
        semana_cierre=regla_dict["semana_cierre"],
        dia_semana_cierre=regla_dict["dia_semana_cierre"],
        dias_hasta_vencimiento=regla_dict["dias_hasta_vencimiento"],
        limite_credito=data.limite_credito,
        moneda=data.moneda,
        percepcion_moneda_extranjera=data.percepcion_moneda_extranjera,
        color=data.color
    )
    
    db.add(nueva_tarjeta)
    db.flush()

    # Siempre se guarda además una fila en fechas_resumen_tarjeta con proximo_cierre y proximo_vencimiento tal cual
    if data.proximo_cierre is not None and data.proximo_vencimiento is not None:
        fila_resumen = FechaResumenTarjeta(
            tarjeta_id=nueva_tarjeta.id,
            fecha_cierre=data.proximo_cierre,
            fecha_vencimiento=data.proximo_vencimiento
        )
        db.add(fila_resumen)

    db.commit()
    db.refresh(nueva_tarjeta)
    nueva_tarjeta.resumen_impago = obtener_resumen_impago(db, nueva_tarjeta)
    return nueva_tarjeta


def actualizar_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID, data: TarjetaCreditoUpdate) -> TarjetaCredito:
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    
    update_data = data.model_dump(exclude_unset=True)
    debito_vencidos = update_data.pop("debito_automatico_vencidos", None)

    if "moneda" in update_data and update_data["moneda"] is not None and update_data["moneda"] != tarjeta.moneda:
        if tarjeta.billetera and update_data["moneda"] != tarjeta.billetera.moneda:
            raise HTTPException(
                status_code=400,
                detail=(
                "La tarjeta tiene que estar en la misma moneda "
                "que su billetera."
            ),
            )
        tiene_tx = db.query(Transaccion).filter(Transaccion.tarjeta_id == tarjeta.id).first()
        if tiene_tx:
            raise HTTPException(
                status_code=400,
                detail="No podés cambiar la moneda de una tarjeta que ya tiene transacciones registradas."
            )

    from app.services import debito_automatico_service

    debe_anotar_vencidos = False
    if any(k in update_data for k in debito_automatico_service.CAMPOS_DEBITO_AUTOMATICO):
        debe_anotar_vencidos = debito_automatico_service.validar_y_preparar(
            db, tarjeta, update_data
        )

    fechas_cambiaron = False
    regla_dict = None

    if data.proximo_cierre is not None and data.proximo_vencimiento is not None:
        regla_dict = calendario_tarjeta_service.deducir_regla_tarjeta(
            proximo_cierre=data.proximo_cierre,
            proximo_vencimiento=data.proximo_vencimiento,
            ultimo_cierre=data.ultimo_cierre,
        )
        fechas_cambiaron = True
    else:
        cierre_cambio = (
            "dia_cierre" in update_data
            and update_data["dia_cierre"] != tarjeta.dia_cierre
        )
        venc_cambio = (
            "dia_vencimiento" in update_data
            and update_data["dia_vencimiento"] != tarjeta.dia_vencimiento
        )
        if cierre_cambio or venc_cambio:
            fechas_cambiaron = True

    hoy = hoy_argentina()
    cuotas_abiertas: list[Cuota] = []
    grupos_recalcular: list[tuple[GrupoCuotas, date]] = []
    if fechas_cambiaron:
        # J-1/J-2/J-3: leer calendario VIEJO antes de mutar la tarjeta
        (
            cuotas_abiertas,
            grupos_recalcular,
        ) = fechas_resumen_service.identificar_abiertos_para_cambio_tarjeta(
            db, tarjeta, hoy
        )

    cuotas_recalculadas = 0
    try:
        if regla_dict is not None:
            tarjeta.regla_cierre = regla_dict["regla_cierre"]
            tarjeta.semana_cierre = regla_dict["semana_cierre"]
            tarjeta.dia_semana_cierre = regla_dict["dia_semana_cierre"]
            tarjeta.dias_hasta_vencimiento = regla_dict["dias_hasta_vencimiento"]
            tarjeta.dia_cierre = regla_dict["dia_cierre"]
            tarjeta.dia_vencimiento = regla_dict["dia_vencimiento"]

        for key, value in update_data.items():
            if key in ("proximo_cierre", "proximo_vencimiento", "ultimo_cierre"):
                continue
            if (
                key in ("debito_automatico", "debito_automatico_monto", "debito_automatico_dolares")
                and value is None
            ):
                continue
            setattr(tarjeta, key, value)

        if fechas_cambiaron:
            # Decisión 2A: el banco cambió las fechas para siempre, así que se
            # borran las excepciones de un solo resumen (K6) abiertas y sin pago
            # de la regla vieja; las de resúmenes ya pagados quedan intactas.
            mes_nuevo = (
                (data.proximo_cierre.year, data.proximo_cierre.month)
                if data.proximo_cierre is not None
                else None
            )
            overrides_abiertos = (
                db.query(FechaResumenTarjeta)
                .filter(
                    FechaResumenTarjeta.tarjeta_id == tarjeta.id,
                    FechaResumenTarjeta.fecha_cierre >= hoy,
                )
                .all()
            )
            for ov in overrides_abiertos:
                if (ov.fecha_cierre.year, ov.fecha_cierre.month) == mes_nuevo:
                    continue
                if not resumen_tiene_pago(db, tarjeta.id, ov.fecha_vencimiento):
                    db.delete(ov)

            if (
                data.proximo_cierre is not None
                and data.proximo_vencimiento is not None
            ):
                override = (
                    db.query(FechaResumenTarjeta)
                    .filter(
                        FechaResumenTarjeta.tarjeta_id == tarjeta.id,
                        extract("year", FechaResumenTarjeta.fecha_cierre)
                        == data.proximo_cierre.year,
                        extract("month", FechaResumenTarjeta.fecha_cierre)
                        == data.proximo_cierre.month,
                    )
                    .first()
                )
                if override:
                    override.fecha_cierre = data.proximo_cierre
                    override.fecha_vencimiento = data.proximo_vencimiento
                else:
                    override = FechaResumenTarjeta(
                        tarjeta_id=tarjeta.id,
                        fecha_cierre=data.proximo_cierre,
                        fecha_vencimiento=data.proximo_vencimiento,
                    )
                    db.add(override)

            db.flush()
            db.expire(tarjeta, ["fechas_resumen"])

            cuotas_recalculadas = (
                fechas_resumen_service.recalcular_cuotas_cambio_tarjeta(
                    db,
                    tarjeta=tarjeta,
                    cuotas_abiertas=cuotas_abiertas,
                    grupos_recalcular=grupos_recalcular,
                )
            )

        if debe_anotar_vencidos and debito_vencidos == "cobrados":
            db.flush()
            debito_automatico_service.anotar_vencidos(db, tarjeta)

        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(tarjeta)
    setattr(tarjeta, "cuotas_recalculadas", cuotas_recalculadas)
    tarjeta.resumen_impago = obtener_resumen_impago(db, tarjeta)
    return tarjeta


def actualizar_fechas_resumen(
    db: Session,
    usuario_id: UUID,
    tarjeta_id: UUID,
    vencimiento_actual: date,
    fecha_cierre: date,
    fecha_vencimiento: date,
    hoy: date | None = None,
    commit: bool = True,
) -> dict:
    """Corrige las fechas de un solo resumen delegando en fechas_resumen_service."""
    return fechas_resumen_service.actualizar_fechas_resumen(
        db=db,
        usuario_id=usuario_id,
        tarjeta_id=tarjeta_id,
        vencimiento_actual=vencimiento_actual,
        fecha_cierre=fecha_cierre,
        fecha_vencimiento=fecha_vencimiento,
        hoy=hoy,
        commit=commit,
    )


def archivar_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID) -> TarjetaCredito:
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    
    tarjeta.estado = EstadoTarjeta.ARCHIVADA
    db.commit()
    db.refresh(tarjeta)
    tarjeta.resumen_impago = obtener_resumen_impago(db, tarjeta)
    return tarjeta


def desarchivar_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID) -> TarjetaCredito:
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    
    tarjeta.estado = EstadoTarjeta.ACTIVA
    db.commit()
    db.refresh(tarjeta)
    tarjeta.resumen_impago = obtener_resumen_impago(db, tarjeta)
    return tarjeta


def eliminar_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID) -> None:
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    
    # Verificar si tiene transacciones registradas
    tiene_transacciones = db.query(Transaccion).filter(Transaccion.tarjeta_id == tarjeta_id).first()
    if tiene_transacciones:
        raise HTTPException(
            status_code=400, 
            detail="Esta tarjeta tiene transacciones registradas. Podés archivarla pero no eliminarla."
        )
    
    db.delete(tarjeta)
    db.commit()


def calcular_fecha_cierre_de_vencimiento(vencimiento: date, dia_cierre: int, dia_vencimiento: int) -> date:
    """
    Calcula la fecha de cierre de tarjeta que corresponde a una fecha de vencimiento dada.
    Si el día de vencimiento es menor o igual al día de cierre, el cierre es el mes anterior.
    Si el día de vencimiento es mayor, el cierre es el mismo mes.
    """
    if dia_vencimiento <= dia_cierre:
        mes_cierre = vencimiento - relativedelta(months=1)
    else:
        mes_cierre = vencimiento

    ultimo_dia = monthrange(mes_cierre.year, mes_cierre.month)[1]
    dia_real = min(dia_cierre, ultimo_dia)
    return mes_cierre.replace(day=dia_real)


def get_info_transaccion(cuota: Cuota) -> tuple[str, str | None]:
    """Obtiene descripción limpia y nombre de subcategoría para una cuota."""
    tx = cuota.transaccion
    if not tx:
        return "Sin descripción", None

    sub_nombre = tx.subcategoria.nombre if tx.subcategoria else None

    desc_limpia = tx.descripcion or ""
    import re
    desc_limpia = re.sub(r'\s*\(Cuota\s*\d+/\d+\)\s*$', '', desc_limpia).strip()

    final_desc = desc_limpia or sub_nombre or "Transacción"

    return final_desc, sub_nombre










def obtener_detalle_resumen_vencimiento(
    db: Session,
    tarjeta_id: UUID,
    fecha_vencimiento: date
) -> dict:
    """
    Responde para cualquier resumen (Tarea 1.5):
    - cuánto se facturó
    - cuánto se pagó
    - cuánto quedó debiendo
    - qué transacciones lo pagaron
    """
    tarjeta = db.query(TarjetaCredito).filter(TarjetaCredito.id == tarjeta_id).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")

    from app.models.transaccion import TipoTransaccion, EstadoVerificacionTransaccion
    from sqlalchemy import or_
    transacciones_pago = db.query(Transaccion).filter(
        Transaccion.tarjeta_id == tarjeta_id,
        Transaccion.pago_resumen_vencimiento == fecha_vencimiento,
        Transaccion.tipo == TipoTransaccion.EGRESO,
        or_(
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
            Transaccion.estado_verificacion.is_(None),
        ),
    ).all()

    saldos: list[SaldoArrastradoTarjeta] = []
    from app.services.resumen_tarjeta_service import _tabla_saldo_arrastrado_existe
    if _tabla_saldo_arrastrado_existe(db):
        saldos = db.query(SaldoArrastradoTarjeta).filter(
            SaldoArrastradoTarjeta.tarjeta_id == tarjeta_id,
            SaldoArrastradoTarjeta.fecha_vencimiento_resumen == fecha_vencimiento
        ).all()

    cuotas = (
        db.query(Cuota)
        .options(joinedload(Cuota.grupo))
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta_id,
            Cuota.fecha_vencimiento == fecha_vencimiento
        )
        .all()
    )

    # Pesos y dólares nunca se suman: cada moneda tiene su detalle, y la de la tarjeta va además suelta
    por_moneda = {
        moneda: _detalle_resumen_en(moneda, tarjeta, transacciones_pago, saldos, cuotas)
        for moneda in (Moneda.ARS.value, Moneda.USD.value)
    }
    propia = por_moneda[_valor_moneda(tarjeta.moneda)]
    return {
        "monto_facturado": propia["monto_facturado"],
        "monto_pagado": propia["monto_pagado"],
        "monto_deuda_restante": propia["monto_deuda_restante"],
        "transacciones_pago": transacciones_pago,
        "saldo_arrastrado": propia["saldo_arrastrado"],
        "por_moneda": por_moneda,
    }


def _valor_moneda(moneda) -> str:
    return moneda.value if hasattr(moneda, "value") else str(moneda)


def _detalle_resumen_en(
    moneda: str,
    tarjeta: TarjetaCredito,
    pagos: list[Transaccion],
    saldos: list[SaldoArrastradoTarjeta],
    cuotas: list[Cuota],
) -> dict:
    """Lo facturado, lo pagado y lo que falta de un resumen en una sola moneda."""
    # Un pago en pesos de consumos en dólares cuenta por los dólares que pagó
    pagos_moneda = [
        p.monto_original if p.moneda_original is not None else p.monto
        for p in pagos
        if _valor_moneda(p.moneda_original or p.moneda) == moneda
    ]
    monto_pagado = sum(pagos_moneda, Decimal("0"))
    cuotas_moneda = [
        c for c in cuotas if _valor_moneda((c.grupo.moneda if c.grupo else None) or tarjeta.moneda) == moneda
    ]
    saldos_moneda = [s for s in saldos if _valor_moneda(s.moneda) == moneda]
    activo = next((s for s in saldos_moneda if s.estado == EstadoSaldoArrastrado.ACTIVO), None)
    saldo = activo or (saldos_moneda[0] if saldos_moneda else None)

    if saldo is not None:
        monto_facturado = monto_pagado + saldo.monto_restante
        monto_deuda_restante = activo.monto_restante if activo is not None else Decimal("0")
    else:
        monto_facturado = sum((monto_efectivo_cuota(c) for c in cuotas_moneda), Decimal("0"))
        monto_deuda_restante = sum(
            (monto_efectivo_cuota(c) for c in cuotas_moneda if not c.pagada), Decimal("0")
        )
    return {
        "monto_facturado": monto_facturado,
        "monto_pagado": monto_pagado,
        "monto_deuda_restante": monto_deuda_restante,
        "saldo_arrastrado": saldo,
        "tiene_pago": bool(pagos_moneda),
    }


def montos_resumen_impago(detalle: dict, moneda_tarjeta) -> dict[str, Decimal]:
    """
    Lo que falta pagar por moneda de un resumen que no tiene ningún pago en esa moneda.
    Pesos y dólares se pagan por separado: pagar los pesos no da por pagados los dólares.
    """
    por_moneda = detalle.get("por_moneda") or {
        _valor_moneda(moneda_tarjeta): {"monto_deuda_restante": detalle.get("monto_deuda_restante")}
    }
    montos = {
        moneda: Decimal(str(datos.get("monto_deuda_restante") or 0))
        for moneda, datos in por_moneda.items()
        if not datos.get("tiene_pago")
    }
    return {moneda: monto for moneda, monto in montos.items() if monto > Decimal("0")}


def calcular_presion_futura(
    db: Session,
    usuario,
    meses: int = 6,
    tarjeta_id: UUID | None = None,
) -> dict:
    """
    Calcula la presión financiera futura: cuánto debe el usuario en cuotas
    de tarjeta por cada mes de vencimiento, para los próximos N meses.
    Si viene tarjeta_id, filtra y totaliza solo para esa tarjeta.
    """
    from datetime import date
    from dateutil.relativedelta import relativedelta
    from decimal import Decimal
    from collections import defaultdict

    hoy = hoy_argentina()
    fecha_limite = hoy + relativedelta(months=meses)

    # Obtener tarjetas activas o archivadas con deuda del usuario (o una sola si viene tarjeta_id)
    query_tarjetas = db.query(TarjetaCredito).filter(
        TarjetaCredito.usuario_id == usuario.id,
        cond_tarjeta_que_cuenta(),
    )
    if tarjeta_id is not None:
        query_tarjetas = query_tarjetas.filter(TarjetaCredito.id == tarjeta_id)
    tarjetas = query_tarjetas.all()

    if not tarjetas:
        return {"meses": [], "total_comprometido": {"ars": 0.0, "usd": 0.0}}

    tarjeta_ids = [t.id for t in tarjetas]
    tarjeta_map = {t.id: t for t in tarjetas}

    # Obtener todas las cuotas no pagadas de las tarjetas del usuario
    # dentro del período de análisis, usando joinedload para evitar N+1
    cuotas = (
        db.query(Cuota)
        .options(joinedload(Cuota.grupo))
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id.in_(tarjeta_ids),
            Cuota.pagada == False,
            Cuota.fecha_vencimiento > hoy,
            Cuota.fecha_vencimiento <= fecha_limite,
        )
        .all()
    )

    # Agrupar por (año, mes) de vencimiento, luego por tarjeta y moneda de la compra
    por_mes = defaultdict(lambda: defaultdict(Decimal))

    for cuota in cuotas:
        grupo = cuota.grupo
        if not grupo or not grupo.tarjeta_id:
            continue

        mes_key = (cuota.fecha_vencimiento.year, cuota.fecha_vencimiento.month)
        monto = monto_efectivo_cuota(cuota)
        moneda = _valor_moneda(grupo.moneda or tarjeta_map[grupo.tarjeta_id].moneda)
        por_mes[mes_key][(grupo.tarjeta_id, moneda)] += monto

    # Construir la respuesta ordenada
    resultado_meses = []
    total_comprometido_ars = Decimal("0")
    total_comprometido_usd = Decimal("0")

    for mes_key in sorted(por_mes.keys()):
        año, mes = mes_key
        detalle_tarjetas = []
        total_mes_ars = Decimal("0")
        total_mes_usd = Decimal("0")

        for (tarjeta_id, moneda), monto in por_mes[mes_key].items():
            tarjeta = tarjeta_map.get(tarjeta_id)
            if not tarjeta:
                continue
            detalle_tarjetas.append({
                "tarjeta_id": str(tarjeta_id),
                "tarjeta_nombre": tarjeta.nombre,
                "total": float(monto),
                "moneda": moneda,
            })
            if moneda == Moneda.ARS.value:
                total_mes_ars += monto
            else:
                total_mes_usd += monto

        # Ordenar tarjetas por monto descendente
        detalle_tarjetas.sort(key=lambda x: x["total"], reverse=True)

        # Traducir mes a español y abreviar (e.g. Jun 2026)
        nombre_mes_en = date(año, mes, 1).strftime("%B")
        nombre_mes_es = MESES_ES.get(nombre_mes_en, nombre_mes_en)
        mes_abr = nombre_mes_es[:3].capitalize()

        resultado_meses.append({
            "anio": año,
            "mes": mes,
            "mes_label": f"{mes_abr} {año}",
            "total": {
                "ars": float(total_mes_ars),
                "usd": float(total_mes_usd),
            },
            "tarjetas": detalle_tarjetas,
        })
        total_comprometido_ars += total_mes_ars
        total_comprometido_usd += total_mes_usd

    return {
        "meses": resultado_meses,
        "total_comprometido": {
            "ars": float(total_comprometido_ars),
            "usd": float(total_comprometido_usd),
        },
    }

