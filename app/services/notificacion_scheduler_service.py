import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import func
import structlog
from app.models.notificacion import TipoNotificacion, NivelNotificacion, Notificacion
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.usuario import Usuario, Moneda
from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.services import cuotas_sin_tarjeta_service
from app.services.notificacion_service import crear_notificacion
from app.services.recordatorios_service import (
    ENLACES,
    fechas_de_recordatorio,
    recordatorios_de_deudas,
)
from app.services.textos_avisos_web import (
    texto_cuota_sin_tarjeta_vence,
    texto_inactividad,
    texto_resumen_ciclo,
    texto_resumen_semanal,
    texto_resumen_tarjeta_vence,
    texto_recordatorio_deuda,
    texto_resumen_tarjeta_vence_hoy,
    texto_suscripcion_hoy,
    texto_suscripcion_proxima,
)
from app.services.whatsapp_service import enviar_whatsapp_template
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import ahora_argentina, hoy_argentina
from app.utils.formato import formatear_monto
from app.core.job_lock import intentar_tomar_lock_job, liberar_lock_job
from app.services.definiciones_service import condicion_gasto, condicion_ingreso
from typing import Any
from app.core.politica_notificaciones import (
    POLITICA_WHATSAPP,
    MAX_EDAD_PROGRAMADA,
    aviso_activo,
    plantilla_y_valores,
    puede_salir_por_whatsapp,
    componentes,
)

# Registro en memoria de último intento de despacho para evitar reintentos continuos
_ultimo_intento_whatsapp: dict[Any, datetime] = {}

logger = logging.getLogger(__name__)
struct_logger = structlog.get_logger(__name__)


def _job_notificaciones_cuotas(db_session_factory):
    """
    Corre diariamente a las 07:00 UTC.
    Detecta cuotas próximas a vencer y notifica según corresponda:
    - Para cuotas con tarjeta: notifica por el resumen consolidado de la tarjeta.
    - Para cuotas sin tarjeta: notifica por la cuota individual.
    - 7.1 T5 (recordatorios): avisa los días antes que elige la persona y también el día
      (recordatorios_service.fechas_de_recordatorio), y suma las deudas: cuotas de préstamos,
      adelanto de sueldo, lo que quedaste en devolver y los cobros pactados de Te deben.
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_notificaciones_cuotas"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_notificaciones_cuotas",
            )
            return
        lock_adquirido = True
        from app.models.cuota import Cuota
        from app.models.grupo_cuotas import GrupoCuotas
        from app.models.tarjeta_credito import TarjetaCredito
        from app.services.resumen_tarjeta_service import calcular_resumen_actual
        from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta

        configs = db.query(
            ConfiguracionNotificacion.usuario_id,
            ConfiguracionNotificacion.cuota_vence_anticipacion_dias,
            ConfiguracionNotificacion.cuota_vence_web,
            ConfiguracionNotificacion.cuota_vence_whatsapp,
        ).all()

        hoy = hoy_argentina()

        for config in configs:
            usuario_id = config.usuario_id
            if not aviso_activo(db, usuario_id, TipoNotificacion.CUOTA_VENCE):
                continue
            dias = config.cuota_vence_anticipacion_dias
            fechas = fechas_de_recordatorio(hoy, dias)

            # ─────────────────────────────────────────────────────────────────
            # PARTE 1: Cuotas CON tarjeta → notificar por resumen de tarjeta
            # ─────────────────────────────────────────────────────────────────
            tarjetas = db.query(TarjetaCredito).filter(
                TarjetaCredito.usuario_id == usuario_id,
                cond_tarjeta_que_cuenta(),
            ).all()

            for tarjeta in tarjetas:
                resumen = calcular_resumen_actual(db, tarjeta)
                fecha_vencimiento_resumen = resumen.fecha_vencimiento_proximo

                if not fecha_vencimiento_resumen:
                    continue

                # El vencimiento del resumen cae dentro de N días o es hoy (7.1 T5)
                if fecha_vencimiento_resumen not in fechas:
                    continue

                # Pesos y dólares por separado: puede haber consumos en una moneda o en las dos
                montos_resumen = {
                    moneda: total
                    for moneda, total in (
                        ("ARS", resumen.total_actual_ars),
                        ("USD", resumen.total_actual_usd),
                    )
                    if total and total > 0
                }
                if not montos_resumen:
                    continue

                vencidos_resumen: dict[str, Decimal] = {}
                for mon, bloque in (getattr(resumen, "totales_por_moneda", None) or {}).items():
                    suma_venc = sum(
                        (
                            item.monto_restante
                            for item in getattr(bloque, "items_saldo_arrastrado", ())
                            if item.fecha_vencimiento_origen < hoy
                            and item.monto_restante > Decimal("0")
                        ),
                        Decimal("0"),
                    )
                    if suma_venc > Decimal("0"):
                        vencidos_resumen[mon] = suma_venc

                if fecha_vencimiento_resumen == hoy:
                    mensaje = texto_resumen_tarjeta_vence_hoy(
                        nombre_tarjeta_wpp(tarjeta),
                        montos_resumen,
                        vencidos=vencidos_resumen or None,
                    )
                else:
                    mensaje = texto_resumen_tarjeta_vence(
                        nombre_tarjeta_wpp(tarjeta),
                        resumen.fecha_cierre_proximo,
                        fecha_vencimiento_resumen,
                        vencidos=vencidos_resumen or None,
                    )

                grupo_override = f"RESUMEN_TARJETA_{tarjeta.id}_{hoy.strftime('%Y%m%d')}"

                crear_notificacion(
                    db=db,
                    usuario_id=usuario_id,
                    tipo=TipoNotificacion.CUOTA_VENCE,
                    nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                    mensaje=mensaje,
                    entidad_tipo="tarjeta",
                    entidad_id=tarjeta.id,
                    deep_link="/app/tarjetas",
                    canal_web=config.cuota_vence_web,
                    canal_whatsapp=config.cuota_vence_whatsapp,
                    grupo_agrupacion_override=grupo_override,
                    datos_template={
                        "tarjeta_nombre": tarjeta.nombre,
                        "fecha_cierre": resumen.fecha_cierre_proximo.strftime('%d/%m/%Y'),
                        "fecha_vencimiento": fecha_vencimiento_resumen.strftime('%d/%m/%Y'),
                        "recordatorio": {
                            "tipo": "resumen_tarjeta",
                            "nombre": nombre_tarjeta_wpp(tarjeta),
                            "montos": {moneda: str(total) for moneda, total in montos_resumen.items()},
                            "fecha": fecha_vencimiento_resumen.isoformat(),
                        },
                    },
                )

            # ─────────────────────────────────────────────────────────────────
            # PARTE 2: Cuotas SIN tarjeta → notificar por cuota individual
            # ─────────────────────────────────────────────────────────────────
            cuotas_sin_tarjeta = (
                db.query(Cuota)
                .options(joinedload(Cuota.grupo))
                .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
                .filter(
                    GrupoCuotas.usuario_id == usuario_id,
                    GrupoCuotas.tarjeta_id == None,
                    Cuota.fecha_vencimiento.in_(fechas),
                    Cuota.pagada == False,
                )
                .all()
            )

            for cuota in cuotas_sin_tarjeta:
                fecha_objetivo = cuota.fecha_vencimiento
                grupo = cuota.grupo
                descripcion = getattr(grupo, 'descripcion', 'Compra en cuotas') if grupo else 'Compra en cuotas'
                cantidad = getattr(grupo, 'cantidad_cuotas', '?') if grupo else '?'
                numero = getattr(cuota, 'numero_cuota', '?')
                monto = float(monto_efectivo_cuota(cuota))

                moneda_cuota = getattr(grupo, 'moneda', None) or getattr(cuota, 'moneda', None) or "ARS"
                monto_fmt = formatear_monto(monto, moneda_cuota)
                # V6: si la compra es sin tarjeta (Mercado Crédito...), el aviso dice de qué
                # cuenta sale la cuota y lleva a Compras en cuotas
                cuenta_cuota = (
                    cuotas_sin_tarjeta_service.nombre_cuenta(grupo)
                    if grupo is not None and cuotas_sin_tarjeta_service.es_grupo_sin_tarjeta(grupo)
                    else None
                )
                mensaje = texto_cuota_sin_tarjeta_vence(
                    numero,
                    cantidad,
                    descripcion,
                    fecha_objetivo,
                    monto,
                    moneda_cuota,
                    cuenta=cuenta_cuota,
                    hoy=hoy,
                )

                crear_notificacion(
                    db=db,
                    usuario_id=usuario_id,
                    tipo=TipoNotificacion.CUOTA_VENCE,
                    nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                    mensaje=mensaje,
                    entidad_tipo="cuota",
                    entidad_id=cuota.id,
                    deep_link="/app/transacciones?tab=cuotas" if cuenta_cuota else "/app/tarjetas",
                    canal_web=config.cuota_vence_web,
                    canal_whatsapp=config.cuota_vence_whatsapp,
                    datos_template={
                        "cuota_progreso": f"{numero}/{cantidad}",
                        "descripcion": descripcion,
                        "fecha": fecha_objetivo.strftime('%d/%m/%Y'),
                        "monto_fmt": monto_fmt,
                        "recordatorio": {
                            "tipo": "cuota",
                            "cuota_id": str(cuota.id),
                            "nombre": descripcion,
                            "numero_cuota": numero,
                            "monto": str(monto),
                            "moneda": getattr(moneda_cuota, "value", str(moneda_cuota)),
                            "fecha": fecha_objetivo.isoformat(),
                        },
                    },
                )

            # ─────────────────────────────────────────────────────────────────
            # PARTE 3 (7.1 T5): deudas y cobros pactados → un aviso por cuota o deuda
            # ─────────────────────────────────────────────────────────────────
            for rec in recordatorios_de_deudas(db, usuario_id, hoy, dias):
                mensaje = texto_recordatorio_deuda(
                    rec.tipo, rec.sentido, rec.nombre, rec.monto, rec.moneda, rec.fecha, hoy,
                    numero_cuota=rec.numero_cuota, cantidad_cuotas=rec.cantidad_cuotas,
                    es_estimado=rec.es_estimado, cuenta=rec.cuenta,
                )
                crear_notificacion(
                    db=db,
                    usuario_id=usuario_id,
                    tipo=TipoNotificacion.CUOTA_VENCE,
                    nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                    mensaje=mensaje,
                    entidad_tipo="deuda",
                    entidad_id=rec.deuda_id,
                    deep_link=ENLACES["cobro" if rec.sentido == "te_deben" else "deuda"],
                    canal_web=config.cuota_vence_web,
                    canal_whatsapp=config.cuota_vence_whatsapp,
                    grupo_agrupacion_override=f"{rec.grupo}_{hoy.strftime('%Y%m%d')}",
                    datos_template=rec.datos(),
                )

        logger.info("Job notificaciones_cuotas completado")

    except Exception:
        logger.exception("Error en _job_notificaciones_cuotas")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_notificaciones_cuotas")
        db.close()


def _job_notificaciones_presupuestos(db_session_factory):
    """
    Corre diariamente a las 07:05 UTC.
    Detecta presupuestos que alcanzaron los umbrales configurados.
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_notificaciones_presupuestos"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_notificaciones_presupuestos",
            )
            return
        lock_adquirido = True
        from app.services.presupuesto_service import (
            obtener_periodo_activo,
            uso_periodo,
            verificar_alertas_presupuesto,
        )
        from app.models.presupuesto import Presupuesto, EstadoPresupuesto

        hoy = hoy_argentina()
        presupuestos = (
            db.query(Presupuesto)
            .options(
                selectinload(Presupuesto.periodos),
                selectinload(Presupuesto.categorias),
                joinedload(Presupuesto.usuario),
            )
            .filter(
                Presupuesto.estado == EstadoPresupuesto.ACTIVO,
                Presupuesto.eliminado_en.is_(None),
            )
            .all()
        )

        total_presupuestos = len(presupuestos)
        fallados = 0

        for pres in presupuestos:
            try:
                periodo_activo = obtener_periodo_activo(db, pres, hoy=hoy)
                if not periodo_activo:
                    continue
                uso = uso_periodo(db, pres, periodo_activo, hoy=hoy, usuario=pres.usuario)
                verificar_alertas_presupuesto(
                    db,
                    pres,
                    periodo_activo,
                    uso.mostrado,
                    commit=True,
                    enviar_whatsapp_ya=False,
                )
            except Exception as e:
                fallados += 1
                logger.warning("No se pudo evaluar alertas del presupuesto %s: %s", pres.id, e)
                db.rollback()
                continue

        logger.info("Job notificaciones_presupuestos completado")
        if fallados > 0:
            raise RuntimeError(f"Presupuestos: {fallados} de {total_presupuestos} con error")

    except Exception:
        logger.exception("Error en _job_notificaciones_presupuestos")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_notificaciones_presupuestos")
        db.close()


def _job_notificaciones_suscripciones(db_session_factory):
    """
    Corre diariamente a las 07:10 UTC.
    Detecta suscripciones cobradas hoy o próximas a cobrar.
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_notificaciones_suscripciones"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_notificaciones_suscripciones",
            )
            return
        lock_adquirido = True
        from app.models.suscripcion import Suscripcion, EstadoSuscripcion
        from app.services.suscripcion_service import obtener_precio_vigente

        configs = db.query(ConfiguracionNotificacion).all()
        hoy = hoy_argentina()

        for config in configs:
            usuario_id = config.usuario_id
            suscripciones = (
                db.query(Suscripcion)
                .options(selectinload(Suscripcion.historial))
                .filter(
                    Suscripcion.usuario_id == usuario_id,
                    Suscripcion.estado == EstadoSuscripcion.ACTIVA,
                )
                .all()
            )

            for s in suscripciones:
                # Cobro hoy
                if s.proximo_cobro == hoy and aviso_activo(
                    db, usuario_id, TipoNotificacion.SUSCRIPCION_HOY
                ):
                    precio = obtener_precio_vigente(db, s.id, hoy)
                    monto = float(precio.monto) if precio else 0.0
                    moneda = precio.moneda if precio else "ARS"
                    monto_fmt = formatear_monto(monto, moneda)
                    mensaje = texto_suscripcion_hoy(s.nombre, monto, moneda)

                    crear_notificacion(
                        db=db,
                        usuario_id=usuario_id,
                        tipo=TipoNotificacion.SUSCRIPCION_HOY,
                        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                        mensaje=mensaje,
                        entidad_tipo="suscripcion",
                        entidad_id=s.id,
                        deep_link="/app/suscripciones",
                        canal_web=config.suscripcion_hoy_web,
                        canal_whatsapp=config.suscripcion_hoy_whatsapp,
                        datos_template={"nombre": s.nombre, "cuando": "hoy", "monto_fmt": monto_fmt},
                    )

                # Recordatorio anticipado
                if config.suscripcion_recordatorio_activo:
                    anticipacion = config.suscripcion_recordatorio_dias
                    if s.proximo_cobro == hoy + timedelta(days=anticipacion):
                        precio = obtener_precio_vigente(db, s.id, s.proximo_cobro)
                        monto = float(precio.monto) if precio else 0.0
                        moneda = precio.moneda if precio else "ARS"
                        monto_fmt = formatear_monto(monto, moneda)
                        mensaje = texto_suscripcion_proxima(
                            s.nombre, monto, moneda, s.proximo_cobro, hoy
                        )

                        crear_notificacion(
                            db=db,
                            usuario_id=usuario_id,
                            tipo=TipoNotificacion.SUSCRIPCION_PROXIMA,
                            nivel=NivelNotificacion.FINANCIERA_INFORMATIVA,
                            mensaje=mensaje,
                            entidad_tipo="suscripcion",
                            entidad_id=s.id,
                            deep_link="/app/suscripciones",
                            canal_web=config.suscripcion_recordatorio_web,
                            canal_whatsapp=config.suscripcion_recordatorio_whatsapp,
                            datos_template={"nombre": s.nombre, "cuando": f"en {anticipacion} días", "monto_fmt": monto_fmt},
                        )

        logger.info("Job notificaciones_suscripciones completado")

    except Exception:
        logger.exception("Error en _job_notificaciones_suscripciones")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_notificaciones_suscripciones")
        db.close()


def _job_notificaciones_inactividad(db_session_factory):
    """
    Corre diariamente a las 07:15 UTC.
    Detecta inactividad del usuario si no registró movimientos en los días configurados.
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_notificaciones_inactividad"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_notificaciones_inactividad",
            )
            return
        lock_adquirido = True
        from app.models.transaccion import Transaccion
        from app.models.transferencia_interna import TransferenciaInterna

        configs = db.query(ConfiguracionNotificacion).filter(
            ConfiguracionNotificacion.inactividad_activo == True
        ).all()

        hoy = hoy_argentina()

        for config in configs:
            usuario_id = config.usuario_id
            dias = config.inactividad_dias
            limite_fecha = hoy - timedelta(days=dias)

            # Verificar transacciones en ese periodo
            tx_count = db.query(Transaccion).filter(
                Transaccion.usuario_id == usuario_id,
                Transaccion.fecha >= limite_fecha
            ).count()

            # Verificar transferencias en ese periodo
            tf_count = db.query(TransferenciaInterna).filter(
                TransferenciaInterna.usuario_id == usuario_id,
                TransferenciaInterna.fecha >= limite_fecha
            ).count()

            if tx_count == 0 and tf_count == 0:
                # Comprobar si ya enviamos notificación de inactividad recientemente para evitar spam
                recent_notif = db.query(Notificacion).filter(
                    Notificacion.usuario_id == usuario_id,
                    Notificacion.tipo == TipoNotificacion.INACTIVIDAD,
                    Notificacion.created_at >= datetime.now(timezone.utc) - timedelta(days=dias)
                ).first()

                if not recent_notif:
                    mensaje = texto_inactividad(dias)
                    crear_notificacion(
                        db=db,
                        usuario_id=usuario_id,
                        tipo=TipoNotificacion.INACTIVIDAD,
                        nivel=NivelNotificacion.SOFT,
                        mensaje=mensaje,
                        deep_link="/app/transacciones",
                        canal_web=config.inactividad_web,
                        canal_whatsapp=config.inactividad_whatsapp,
                        datos_template={"dias": dias},
                    )

        logger.info("Job notificaciones_inactividad completado")

    except Exception:
        logger.exception("Error en _job_notificaciones_inactividad")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_notificaciones_inactividad")
        db.close()


def _job_entrega_whatsapp_batched(db_session_factory):
    """
    Corre cada minuto.
    Filtra configuraciones que correspondan a la hora y minuto local configurado del usuario.
    Huso local por defecto: UTC-3 (Argentina).
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_entrega_whatsapp_batched"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_entrega_whatsapp_batched",
            )
            return
        lock_adquirido = True
        # Calcular hora y minuto local actual en Argentina (UTC-3)
        tiempo_local = ahora_argentina()
        minutos_actuales = tiempo_local.hour * 60 + tiempo_local.minute
        ahora_utc = datetime.now(timezone.utc)

        # Obtener todos los usuarios con teléfono y configuración de horario
        usuarios_configs = (
            db.query(Usuario, ConfiguracionNotificacion)
            .join(ConfiguracionNotificacion, Usuario.id == ConfiguracionNotificacion.usuario_id)
            .filter(
                Usuario.telefono != None,
                Usuario.telefono != "",
            )
            .all()
        )

        # Usuario elegible si hora configurada (hora*60+minuto) <= hora actual y diferencia < 30 minutos
        usuarios = []
        for u, cfg in usuarios_configs:
            h = cfg.whatsapp_hora_envio if cfg.whatsapp_hora_envio is not None else 9
            m = cfg.whatsapp_minuto_envio if cfg.whatsapp_minuto_envio is not None else 0
            minutos_cfg = h * 60 + m
            diff = minutos_actuales - minutos_cfg
            if 0 <= diff < 30:
                usuarios.append(u)

        total_usuarios_evaluados = len(usuarios)
        total_notifs_pendientes = 0
        total_enviadas = 0
        total_fallidas = 0

        tipos_programados = [
            tipo for tipo, politica in POLITICA_WHATSAPP.items()
            if politica == "programada"
        ]

        for u in usuarios:
            # Solo notificaciones de tipo "programada", pendientes, no silenciadas
            notifs = (
                db.query(Notificacion)
                .filter(
                    Notificacion.usuario_id == u.id,
                    Notificacion.canal_whatsapp == True,
                    Notificacion.enviada_whatsapp == False,
                    Notificacion.tipo.in_(tipos_programados),
                    (Notificacion.silenciada_hasta == None) | (Notificacion.silenciada_hasta < ahora_utc),
                )
                .all()
            )

            if not notifs:
                continue

            total_notifs_pendientes += len(notifs)

            for notif in notifs:
                try:
                    # Antigüedad: created_at dentro de las últimas 72 horas
                    if notif.created_at.tzinfo is not None:
                        edad = tiempo_local - notif.created_at
                    else:
                        tiempo_naive = tiempo_local.replace(tzinfo=None)
                        edad = tiempo_naive - notif.created_at

                    if edad > MAX_EDAD_PROGRAMADA or edad < timedelta(0):
                        continue

                    # Si no puede salir por WhatsApp, se saltea, sigue pendiente, no cuenta como fallida
                    if not puede_salir_por_whatsapp(notif):
                        continue

                    # Para no reintentar cada minuto: dict en memoria notif_id -> último intento (mínimo 10 min)
                    ultimo_intento = _ultimo_intento_whatsapp.get(notif.id)
                    if ultimo_intento is not None:
                        diff_intento = tiempo_local - ultimo_intento
                        if diff_intento < timedelta(minutes=10):
                            continue

                    pv = plantilla_y_valores(notif)
                    if not pv:
                        continue
                    template_name, valores = pv

                    enviado = enviar_whatsapp_template(
                        u.telefono,
                        template_name,
                        "es",
                        componentes(valores),
                        max_intentos=1,
                    )

                    if enviado:
                        total_enviadas += 1
                        notif.enviada_whatsapp = True
                        db.commit()
                        _ultimo_intento_whatsapp.pop(notif.id, None)
                    else:
                        total_fallidas += 1
                        _ultimo_intento_whatsapp[notif.id] = tiempo_local
                        logger.warning(
                            "Fallo en entrega de notificación WhatsApp %s para usuario %s (template: %s)",
                            notif.id,
                            u.id,
                            template_name,
                        )
                except Exception as notif_err:
                    total_fallidas += 1
                    logger.error(
                        "Error entregando notificación %s a usuario %s: %s",
                        notif.id,
                        u.id,
                        notif_err,
                    )

        logger.info(
            "Job entrega_whatsapp_batched completado: usuarios_evaluados=%d, "
            "notificaciones_pendientes=%d, enviadas=%d, fallidas=%d",
            total_usuarios_evaluados,
            total_notifs_pendientes,
            total_enviadas,
            total_fallidas,
        )

    except Exception as e:
        logger.exception("Error en _job_entrega_whatsapp_batched")
        try:
            from app.services.alerta_service import enviar_alerta_admin
            enviar_alerta_admin(
                asunto="[Argentum] Falló el job _job_entrega_whatsapp_batched",
                cuerpo=f"Error en job _job_entrega_whatsapp_batched: {e}",
                clave="job:_job_entrega_whatsapp_batched",
            )
        except Exception as alerta_err:
            logger.error("Error enviando alerta para _job_entrega_whatsapp_batched: %s", alerta_err)
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_entrega_whatsapp_batched")
        db.close()


def _gastos_hormiga(
    db: Session,
    usuario_id: Any,
    desde: date,
    hasta: date,
    moneda: Moneda | str,
    hoy: date,
) -> list[dict]:
    """
    Calcula los gastos hormiga en el período según las reglas de C1.
    Retorna lista de dicts con categoria (nombre de la subcategoría), cantidad y total.
    """
    from app.services import gasto_filas

    mon = moneda.value if hasattr(moneda, "value") else str(moneda)
    mon = mon.upper()

    grupos = gasto_filas.hormiga_del_ciclo(db, usuario_id, desde, hasta, mon, hoy)
    return [
        {"categoria": g.subcategoria, "cantidad": g.cantidad, "total": float(g.total)}
        for g in grupos
    ]


def _job_resumen_cierre_ciclo(db_session_factory):
    """
    Corre diariamente a las 07:20 UTC.
    Detecta usuarios cuyo ciclo cerró ayer y les manda un resumen por WhatsApp.
    """
    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_resumen_cierre_ciclo"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_resumen_cierre_ciclo",
            )
            return
        lock_adquirido = True
        from app.models.transaccion import Transaccion
        from app.models.categoria import Categoria
        from app.services.dashboard_service import get_ciclo_fechas, sigue_al_cobro
        from app.services.definiciones_service import condicion_gasto, condicion_ingreso
        from app.services.mes_persona_service import mes_cerrado_para_avisar

        hoy = hoy_argentina()
        ayer = hoy - timedelta(days=1)

        # Obtener usuarios con WhatsApp verificado y configuración activa
        usuarios = (
            db.query(Usuario)
            .join(ConfiguracionNotificacion, Usuario.id == ConfiguracionNotificacion.usuario_id)
            .filter(
                Usuario.telefono != None,
                Usuario.telefono_verificado == True,
            )
            .all()
        )

        total_usuarios = len(usuarios)
        fallados = 0

        for usuario in usuarios:
            try:
                usa_cobro = sigue_al_cobro(usuario)
                if usa_cobro:
                    cerrado = mes_cerrado_para_avisar(db, usuario, hoy)
                    if cerrado is None:
                        continue
                    fecha_inicio, fecha_fin = cerrado
                else:
                    # Verificar si ayer fue el último día del ciclo del usuario
                    fecha_inicio, fecha_fin = get_ciclo_fechas(usuario, ayer)
                    if fecha_fin != ayer:
                        continue

                    # Verificar que no mandamos este resumen ya hoy
                    ya_enviado = db.query(Notificacion).filter(
                        Notificacion.usuario_id == usuario.id,
                        Notificacion.tipo == TipoNotificacion.RESUMEN_CICLO,
                        Notificacion.created_at >= datetime.now(timezone.utc) - timedelta(hours=24),
                    ).first()
                    if ya_enviado:
                        continue

                # Calcular totales del ciclo cerrado separados por moneda
                ingresos_ars = float(db.query(func.sum(Transaccion.monto)).filter(
                    condicion_ingreso(usuario.id, desde=fecha_inicio, hasta=fecha_fin, moneda=Moneda.ARS, hoy=hoy),
                ).scalar() or 0)

                egresos_ars = float(db.query(func.sum(Transaccion.monto)).filter(
                    condicion_gasto(usuario.id, desde=fecha_inicio, hasta=fecha_fin, moneda=Moneda.ARS, hoy=hoy),
                ).scalar() or 0)

                ingresos_usd = float(db.query(func.sum(Transaccion.monto)).filter(
                    condicion_ingreso(usuario.id, desde=fecha_inicio, hasta=fecha_fin, moneda=Moneda.USD, hoy=hoy),
                ).scalar() or 0)

                egresos_usd = float(db.query(func.sum(Transaccion.monto)).filter(
                    condicion_gasto(usuario.id, desde=fecha_inicio, hasta=fecha_fin, moneda=Moneda.USD, hoy=hoy),
                ).scalar() or 0)

                hay_ars = (ingresos_ars > 0 or egresos_ars > 0)
                hay_usd = (ingresos_usd > 0 or egresos_usd > 0)

                if not hay_ars and not hay_usd:
                    continue

                balance_ars = ingresos_ars - egresos_ars
                balance_usd = ingresos_usd - egresos_usd

                moneda_top = Moneda.USD if (hay_usd and not hay_ars) else Moneda.ARS

                # Categoría con más gasto en la moneda correspondiente
                cat_top = db.query(
                    Categoria.nombre,
                    func.sum(Transaccion.monto).label("total")
                ).join(Transaccion, Transaccion.categoria_id == Categoria.id).filter(
                    condicion_gasto(usuario.id, desde=fecha_inicio, hasta=fecha_fin, moneda=moneda_top, hoy=hoy),
                ).group_by(Categoria.nombre).order_by(func.sum(Transaccion.monto).desc()).first()

                # Gastos hormiga: categorías con muchas transacciones de monto bajo
                gastos_hormiga_lista = _gastos_hormiga(
                    db, usuario.id, fecha_inicio, fecha_fin, moneda_top, hoy
                )
                gastos_hormiga = gastos_hormiga_lista if gastos_hormiga_lista else None

                if hay_ars and not hay_usd:
                    signo_ars = "+" if balance_ars >= 0 else ""
                    str_ingresos = formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)
                    str_egresos = formatear_monto(egresos_ars, Moneda.ARS, con_decimales=False)
                    str_balance = f"{signo_ars}{formatear_monto(balance_ars, Moneda.ARS, con_decimales=False)}"
                elif hay_usd and not hay_ars:
                    signo_usd = "+" if balance_usd >= 0 else ""
                    str_ingresos = formatear_monto(ingresos_usd, Moneda.USD)
                    str_egresos = formatear_monto(egresos_usd, Moneda.USD)
                    str_balance = f"{signo_usd}{formatear_monto(balance_usd, Moneda.USD)}"
                else:
                    signo_ars = "+" if balance_ars >= 0 else ""
                    str_bal_ars = f"{signo_ars}{formatear_monto(balance_ars, Moneda.ARS, con_decimales=False)}"
                    signo_usd = "+" if balance_usd >= 0 else ""
                    str_bal_usd = f"{signo_usd}{formatear_monto(balance_usd, Moneda.USD)}"
                    str_ingresos = f"{formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)} + {formatear_monto(ingresos_usd, Moneda.USD)}"
                    str_egresos = f"{formatear_monto(egresos_ars, Moneda.ARS, con_decimales=False)} + {formatear_monto(egresos_usd, Moneda.USD)}"
                    str_balance = f"{str_bal_ars} y {str_bal_usd}"

                mensaje = texto_resumen_ciclo(
                    ingresos_ars=ingresos_ars if hay_ars else None,
                    gastos_ars=egresos_ars if hay_ars else None,
                    ingresos_usd=ingresos_usd if hay_usd else None,
                    gastos_usd=egresos_usd if hay_usd else None,
                    categoria_top=cat_top.nombre if cat_top else None,
                    monto_categoria_top=float(cat_top.total) if cat_top else None,
                    gastos_hormiga=gastos_hormiga,
                )

                datos_template = {
                    "ingresos": str_ingresos,
                    "egresos": str_egresos,
                    "balance": str_balance,
                    "top_categoria": cat_top.nombre if cat_top else "Varios",
                }
                if usa_cobro:
                    datos_template["mes_inicio"] = fecha_inicio.isoformat()

                from app.services.notificacion_service import obtener_configuracion, resolver_canales_notificacion
                config = obtener_configuracion(db, usuario.id)
                canales = resolver_canales_notificacion(config, TipoNotificacion.RESUMEN_CICLO)
                if canales is not None:
                    canal_web, canal_whatsapp = canales
                    crear_notificacion(
                        db=db,
                        usuario_id=usuario.id,
                        tipo=TipoNotificacion.RESUMEN_CICLO,
                        nivel=NivelNotificacion.FINANCIERA_INFORMATIVA,
                        mensaje=mensaje,
                        canal_web=canal_web,
                        canal_whatsapp=canal_whatsapp,
                        datos_template=datos_template,
                    )

            except Exception:
                fallados += 1
                logger.exception("Error generando resumen de ciclo para usuario %s", usuario.id)
                continue

        logger.info("Job resumen_cierre_ciclo completado")
        if fallados > 0:
            raise RuntimeError(f"Resumen de fin de mes: {fallados} de {total_usuarios} con error")

    except Exception:
        logger.exception("Error en _job_resumen_cierre_ciclo")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_resumen_cierre_ciclo")
        db.close()


def _job_resumen_semanal(db_session_factory):
    """
    Genera un resumen semanal de finanzas para cada usuario activo.
    Corre los lunes a las 08:00 UTC y resume la semana anterior (lunes a domingo).
    """
    from sqlalchemy import func as sa_func, select
    from app.models.usuario import EstadoUsuario
    from app.models.transaccion import Transaccion
    from app.models.categoria import Categoria

    hoy = hoy_argentina()
    # Semana anterior: lunes a domingo
    lunes_pasado = hoy - timedelta(days=hoy.weekday() + 7)
    domingo_pasado = lunes_pasado + timedelta(days=6)

    db: Session = db_session_factory()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_resumen_semanal"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_resumen_semanal",
            )
            return
        lock_adquirido = True
        usuarios = db.execute(
            select(Usuario).where(Usuario.estado == EstadoUsuario.ACTIVO)
        ).scalars().all()

        total_usuarios = len(usuarios)
        fallados = 0

        for usuario in usuarios:
            try:
                config = db.execute(
                    select(ConfiguracionNotificacion).where(
                        ConfiguracionNotificacion.usuario_id == usuario.id
                    )
                ).scalar_one_or_none()

                if config and getattr(config, 'resumen_semanal_activo', True) is False:
                    continue  # si el usuario desactivó el resumen, saltar
                
                # Calcular egresos e ingresos de la semana anterior separados por moneda
                hoy = hoy_argentina()
                egresos_ars = float(db.execute(
                    select(sa_func.sum(Transaccion.monto)).where(
                        condicion_gasto(usuario.id, desde=lunes_pasado, hasta=domingo_pasado, moneda=Moneda.ARS, hoy=hoy)
                    )
                ).scalar() or 0)

                ingresos_ars = float(db.execute(
                    select(sa_func.sum(Transaccion.monto)).where(
                        condicion_ingreso(usuario.id, desde=lunes_pasado, hasta=domingo_pasado, moneda=Moneda.ARS, hoy=hoy)
                    )
                ).scalar() or 0)

                egresos_usd = float(db.execute(
                    select(sa_func.sum(Transaccion.monto)).where(
                        condicion_gasto(usuario.id, desde=lunes_pasado, hasta=domingo_pasado, moneda=Moneda.USD, hoy=hoy)
                    )
                ).scalar() or 0)

                ingresos_usd = float(db.execute(
                    select(sa_func.sum(Transaccion.monto)).where(
                        condicion_ingreso(usuario.id, desde=lunes_pasado, hasta=domingo_pasado, moneda=Moneda.USD, hoy=hoy)
                    )
                ).scalar() or 0)

                hay_ars = (egresos_ars > 0 or ingresos_ars > 0)
                hay_usd = (egresos_usd > 0 or ingresos_usd > 0)

                # Si no hubo ningún movimiento en la semana, no notificar
                if not hay_ars and not hay_usd:
                    continue

                moneda_top = Moneda.USD if (hay_usd and not hay_ars) else Moneda.ARS

                # Top categoría de la semana por egresos en la moneda correspondiente
                top_categoria_result = db.execute(
                    select(Categoria.nombre, sa_func.sum(Transaccion.monto).label("total"))
                    .join(Categoria, Transaccion.categoria_id == Categoria.id)
                    .where(
                        condicion_gasto(usuario.id, desde=lunes_pasado, hasta=domingo_pasado, moneda=moneda_top, hoy=hoy),
                        Transaccion.categoria_id.isnot(None),
                    )
                    .group_by(Categoria.nombre)
                    .order_by(sa_func.sum(Transaccion.monto).desc())
                    .limit(1)
                ).first()

                top_categoria = top_categoria_result[0] if top_categoria_result else None

                balance_ars = ingresos_ars - egresos_ars
                balance_usd = ingresos_usd - egresos_usd

                if hay_ars and not hay_usd:
                    signo_ars = "+" if balance_ars >= 0 else ""
                    str_ingresos = formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)
                    str_egresos = formatear_monto(egresos_ars, Moneda.ARS, con_decimales=False)
                    str_balance = f"{signo_ars}{formatear_monto(balance_ars, Moneda.ARS, con_decimales=False)}"
                elif hay_usd and not hay_ars:
                    signo_usd = "+" if balance_usd >= 0 else ""
                    str_ingresos = formatear_monto(ingresos_usd, Moneda.USD)
                    str_egresos = formatear_monto(egresos_usd, Moneda.USD)
                    str_balance = f"{signo_usd}{formatear_monto(balance_usd, Moneda.USD)}"
                else:
                    signo_ars = "+" if balance_ars >= 0 else ""
                    str_bal_ars = f"{signo_ars}{formatear_monto(balance_ars, Moneda.ARS, con_decimales=False)}"
                    signo_usd = "+" if balance_usd >= 0 else ""
                    str_bal_usd = f"{signo_usd}{formatear_monto(balance_usd, Moneda.USD)}"
                    str_ingresos = f"{formatear_monto(ingresos_ars, Moneda.ARS, con_decimales=False)} + {formatear_monto(ingresos_usd, Moneda.USD)}"
                    str_egresos = f"{formatear_monto(egresos_ars, Moneda.ARS, con_decimales=False)} + {formatear_monto(egresos_usd, Moneda.USD)}"
                    str_balance = f"{str_bal_ars} y {str_bal_usd}"

                mensaje = texto_resumen_semanal(
                    ingresos_ars=ingresos_ars if hay_ars else None,
                    gastos_ars=egresos_ars if hay_ars else None,
                    ingresos_usd=ingresos_usd if hay_usd else None,
                    gastos_usd=egresos_usd if hay_usd else None,
                    categoria_top=top_categoria,
                )

                datos_template = {
                    "ingresos": str_ingresos,
                    "egresos": str_egresos,
                    "balance": str_balance,
                    "top_categoria": top_categoria if top_categoria else "Varios",
                }

                # Usar los canales configurados por el usuario si config existe
                canal_web = config.resumen_semanal_web if config else True
                canal_whatsapp = config.resumen_semanal_whatsapp if config else True

                crear_notificacion(
                    db=db,
                    usuario_id=usuario.id,
                    tipo=TipoNotificacion.RESUMEN_SEMANAL,
                    nivel=NivelNotificacion.SOFT,
                    mensaje=mensaje,
                    deep_link="/app/dashboard",
                    canal_web=canal_web,
                    canal_whatsapp=canal_whatsapp,
                    datos_template=datos_template,
                )

            except Exception as e:
                fallados += 1
                logger.error(f"[resumen_semanal] Error procesando usuario {usuario.id}: {e}")
                continue

        db.commit()
        logger.info("Job resumen_semanal completado")
        if fallados > 0:
            raise RuntimeError(f"Resumen semanal: {fallados} de {total_usuarios} con error")

    except Exception as e:
        logger.error(f"[resumen_semanal] Error general: {e}")
        db.rollback()
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_resumen_semanal")
        db.close()

