"""
Servicio para la aplicación automática de movimientos con fecha llegada.
"""
from __future__ import annotations

import logging
from typing import Optional
from sqlalchemy import select
from sqlalchemy.orm import Session
import structlog

from app.core.database import SessionLocal
from app.core.job_lock import intentar_tomar_lock_job, liberar_lock_job
from app.models.notificacion import TipoNotificacion, NivelNotificacion
from app.models.transaccion import Transaccion, TipoTransaccion, OrigenTransaccion
from app.services import (
    apartado_proposito_service,
    cuotas_sin_tarjeta_service,
    mes_persona_service,
)
from app.services.definiciones_service import cond_sin_padre_cuotas
from app.services.evento_service import emitir_evento_actualizacion
from app.services.notificacion_service import (
    obtener_configuracion,
    resolver_canales_notificacion,
    crear_notificacion,
)
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras
from app.services.textos_avisos_web import texto_billetera_sin_saldo
from app.services.transaccion_service import _afecta_saldo, _validar_moneda_coincide

logger = logging.getLogger(__name__)
struct_logger = structlog.get_logger(__name__)


def aplicar_movimientos_con_fecha_llegada(db: Session) -> int:
    """
    Toma las transacciones con saldo_aplicado=False para las que _afecta_saldo da True,
    mueve el saldo igual que crear_transaccion, marca saldo_aplicado=True,
    hace un solo commit y llama a emitir_evento_actualizacion por usuario.
    Es idempotente.
    """
    pendientes = db.execute(
        select(Transaccion)
        .where(Transaccion.saldo_aplicado.is_(False))
        # VG: el padre de una compra en cuotas nunca mueve el saldo (lo mueven sus cuotas)
        .where(cond_sin_padre_cuotas())
        .order_by(Transaccion.fecha, Transaccion.fecha_creacion)
    ).scalars().all()

    txs_a_aplicar = [tx for tx in pendientes if _afecta_saldo(tx)]
    billetera_ids = {tx.billetera_id for tx in txs_a_aplicar if tx.billetera_id is not None}
    billeteras = bloquear_billeteras(db, billetera_ids)

    aplicados_count = 0
    usuarios_afectados = set()

    for tx in txs_a_aplicar:
        billetera = billeteras.get(tx.billetera_id)
        if not billetera:
            logger.warning(
                "Billetera no encontrada para transacción pendiente de saldo",
                extra={"transaccion_id": str(tx.id), "billetera_id": str(tx.billetera_id)},
            )
            continue

        _validar_moneda_coincide(tx.moneda, billetera)

        # Mover saldo mediante la puerta única
        impacto = tx.monto if tx.tipo == TipoTransaccion.INGRESO else -tx.monto
        aplicar_impacto_saldo(billetera, impacto, tx.fecha)

        # Las filas con fecha futura que marca un grupo son pares de neto cero: no dejan sin saldo.
        es_relleno = tx.anotacion_division_id is not None
        if tx.tipo != TipoTransaccion.INGRESO and not es_relleno and billetera.saldo_actual <= 0:
                try:
                    config = obtener_configuracion(db, tx.usuario_id, commit=False)
                    canales = resolver_canales_notificacion(config, TipoNotificacion.SALDO_CERO)
                    if canales is not None:
                        canal_web, canal_whatsapp = canales
                        if tx.origen == OrigenTransaccion.IA_WPP:
                            canal_whatsapp = False
                        crear_notificacion(
                            db=db,
                            usuario_id=tx.usuario_id,
                            tipo=TipoNotificacion.SALDO_CERO,
                            nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                            mensaje=texto_billetera_sin_saldo(billetera.nombre_visible),
                            entidad_tipo="billetera",
                            entidad_id=billetera.id,
                            deep_link="/app/billeteras",
                            canal_web=canal_web,
                            canal_whatsapp=canal_whatsapp,
                            commit=False,
                            datos_template={"billetera_nombre": billetera.nombre_visible},
                        )
                except Exception:
                    logger.warning("No se pudo crear la notificación de saldo en cero al aplicar movimiento con fecha llegada", exc_info=True)

        tx.saldo_aplicado = True
        # VG: una cuota sin tarjeta que salió de la cuenta queda pagada
        cuotas_sin_tarjeta_service.marcar_cuota_debitada(db, tx)
        aplicados_count += 1
        usuarios_afectados.add(tx.usuario_id)

    if aplicados_count > 0:
        for u_id in usuarios_afectados:
            emitir_evento_actualizacion(db, u_id, "billeteras")
            emitir_evento_actualizacion(db, u_id, "transacciones")

        db.commit()
        logger.info(
            "Se aplicaron %d transacciones programadas para %d usuarios.",
            aplicados_count,
            len(usuarios_afectados),
        )

    return aplicados_count


def _job_aplicar_movimientos_con_fecha_llegada(db: Optional[Session] = None) -> int:
    """
    Job que corre todos los días a las 00:05 de Argentina.
    Después vuelve a deducir para qué es cada apartado (D-AP).
    Utiliza advisory lock para coordinar instancias y asegurar idempotencia.
    """
    sesion_propia = False
    if db is None:
        db = SessionLocal()
        sesion_propia = True

    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_aplicar_movimientos_con_fecha_llegada"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_aplicar_movimientos_con_fecha_llegada",
            )
            return 0
        lock_adquirido = True

        # S3: revisa comienzos de mes y adelantos antes de debitar lo que vence hoy
        try:
            mes_persona_service.revisar_todos(db)
        except Exception as exc:
            logger.warning(
                "No se pudo revisar inicios de mes en el job diario: %s",
                type(exc).__name__,
            )

        aplicados = aplicar_movimientos_con_fecha_llegada(db)
        # D-AP: cada día se vuelve a deducir para qué es cada apartado
        apartado_proposito_service.recalcular_todos(db)
        return aplicados
    except Exception as e:
        logger.exception("Error en job _job_aplicar_movimientos_con_fecha_llegada: %s", e)
        if sesion_propia:
            db.rollback()
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_aplicar_movimientos_con_fecha_llegada")
        if sesion_propia:
            db.close()
