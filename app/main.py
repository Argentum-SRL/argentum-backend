import logging
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor

import anyio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from slowapi.errors import RateLimitExceeded

from app.core.limiter import limiter
from app.core.origen import OrigenPermitidoMiddleware

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

from app.core.logging_config import configurar_structlog
configurar_structlog()

from app.core.config import settings

logger = logging.getLogger(__name__)
# Reducir ruido en la consola: ocultar mensajes informativos de APScheduler
# y de accesos HTTP para que veas solo lo esencial.
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# APScheduler — limpieza periódica de refresh tokens expirados/revocados
# ---------------------------------------------------------------------------
import time
from datetime import datetime, timezone
from app.core.database import SessionLocal, db_query_duration_var
from app.core.auth import limpiar_tokens_expirados
from app.services import cola_wpp_service
from app.services.admin_registro_service import purgar_acciones_admin
from app.services.evento_service import purgar_eventos_actualizacion
from app.services.rate_limit_service import (
    limpiar_codigos_y_rate_limits_expirados,
    purgar_conversaciones_wpp_antiguas,
    purgar_mensajes_whatsapp_procesados_antiguos,
)
from app.services.uso_ia_service import purgar_uso_ia_antiguo
from app.services.salientes_wpp_service import purgar_salientes_antiguos
from app.services.idempotencia_service import purgar_claves_idempotencia
from app.core.job_lock import intentar_tomar_lock_job, liberar_lock_job
import structlog

struct_logger = structlog.get_logger(__name__)

from app.services.vencimiento_tarjeta_service import procesar_vencimientos_tarjetas
from app.services.presupuesto_service import renovar_presupuestos
from app.services.cobro_suscripcion_service import procesar_cobros_suscripciones
from app.services.notificacion_scheduler_service import (
    _job_notificaciones_cuotas,
    _job_notificaciones_presupuestos,
    _job_notificaciones_suscripciones,
    _job_notificaciones_inactividad,
    _job_entrega_whatsapp_batched,
    _job_resumen_cierre_ciclo,
    _job_resumen_semanal,
)
from app.services.factura_avisos_service import _job_notificaciones_facturas
from app.services.notificacion_despacho_service import _job_reintentar_inmediatas
from app.services.saldo_programado_service import _job_aplicar_movimientos_con_fecha_llegada
from app.services.deriva_saldo_service import _job_vigilar_deriva_saldos
from app.services.reporte_uso_service import _job_reporte_uso_semanal
from app.core.registro_jobs import registrar_ejecucion, vigilar_tareas

# ---------------------------------------------------------------------------
# Inicialización automática de Base de Datos
# ---------------------------------------------------------------------------
from scripts.init_full_db import init_full_db

class SecurityHeadersMiddleware:
    """
    Middleware ASGI puro para agregar headers de seguridad HTTP en todas las respuestas.
    """
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        es_invitado = scope.get("path", "").startswith("/division/invitado")

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if es_invitado:
                    headers = [
                        (k, v)
                        for k, v in headers
                        if k.lower() not in (b"referrer-policy", b"cache-control", b"x-robots-tag")
                    ]
                    security_headers = [
                        (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"cache-control", b"no-store"),
                        (b"x-robots-tag", b"noindex, nofollow"),
                    ]
                else:
                    security_headers = [
                        (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    ]
                existing_keys = {h[0].lower() for h in headers}
                for k, v in security_headers:
                    if k not in existing_keys:
                        headers.append((k, v))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


class TimeoutMiddleware:
    """
    Middleware ASGI puro (no BaseHTTPMiddleware) para evitar el bug de Starlette
    donde BaseHTTPMiddleware interrumpe el pipeline antes de que CORSMiddleware
    pueda agregar los headers Access-Control-Allow-Origin.
    """
    def __init__(self, app: ASGIApp, timeout: float = 30.0):
        self.app = app
        self.timeout = timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # Excluir el endpoint SSE del timeout — es una conexión de larga duración
        path = scope.get("path", "")
        if path == "/notificaciones/sse":
            await self.app(scope, receive, send)
            return

        # Para las rutas bajo /importacion, permitimos hasta 100 segundos
        timeout = self.timeout
        if path.startswith("/importacion") or "/importacion" in path:
            timeout = 100.0

        try:
            with anyio.fail_after(timeout):
                await self.app(scope, receive, send)
        except TimeoutError:
            if scope["type"] == "http":
                await send({
                    "type": "http.response.start",
                    "status": 504,
                    "headers": [
                        [b"content-type", b"application/json"],
                    ],
                })
                await send({
                    "type": "http.response.body",
                    "body": b'{"success":false,"error":{"code":"TIMEOUT","message":"La solicitud tard\xc3\xb3 demasiado. Intent\xc3\xa1 de nuevo."}}',
                })
        except asyncio.CancelledError:
            # El cliente se desconectó — salir limpiamente sin loguear como error
            raise


class RequestTimingMiddleware:
    """
    Middleware ASGI puro para medir la duración total de cada solicitud HTTP
    y el tiempo total acumulado en queries de base de datos (db_duration_ms).
    """
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "")

        # Inicializar el acumulador mutable de tiempo de DB por request
        db_container = [0.0]
        db_query_duration_var.set(db_container)
        t_start = time.perf_counter()
        status_code = 500

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 200)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Excluir /notificaciones/sse de la métrica de duration_ms / slow_request (es un stream long-lived)
            if path != "/notificaciones/sse":
                duration_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                db_duration_ms = round(db_container[0], 2)

                if duration_ms > 800.0:
                    struct_logger.warning(
                        "slow_request",
                        method=method,
                        path=path,
                        status_code=status_code,
                        duration_ms=duration_ms,
                        db_duration_ms=db_duration_ms,
                    )
                else:
                    struct_logger.info(
                        "request_completed",
                        method=method,
                        path=path,
                        status_code=status_code,
                        duration_ms=duration_ms,
                        db_duration_ms=db_duration_ms,
                    )

def _job_limpiar_tokens():
    """Tarea programada: elimina refresh tokens, códigos de verificación y rate limits viejos cada 6 horas."""
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_limpiar_tokens"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_limpiar_tokens",
            )
            return
        lock_adquirido = True
        eliminados = limpiar_tokens_expirados(db)
        if eliminados:
            logger.info("Refresh tokens eliminados: %s", eliminados)

        res_limpieza = limpiar_codigos_y_rate_limits_expirados(db)
        if res_limpieza["codigos_verificacion_eliminados"] or res_limpieza["rate_limits_eliminados"]:
            logger.info(
                "Filas vencidas eliminadas: %s códigos, %s rate limits",
                res_limpieza["codigos_verificacion_eliminados"],
                res_limpieza["rate_limits_eliminados"],
            )

        conv_eliminadas = purgar_conversaciones_wpp_antiguas(db)
        if conv_eliminadas:
            logger.info("Conversaciones WhatsApp antiguas eliminadas: %s", conv_eliminadas)

        wamid_eliminados = purgar_mensajes_whatsapp_procesados_antiguos(db)
        if wamid_eliminados:
            logger.info("Mensajes WhatsApp procesados antiguos eliminados: %s", wamid_eliminados)

        uso_ia_eliminados = purgar_uso_ia_antiguo(db)
        if uso_ia_eliminados:
            logger.info("Registros de uso_ia antiguos eliminados: %s", uso_ia_eliminados)

        salientes_eliminados = purgar_salientes_antiguos(db)
        if salientes_eliminados:
            logger.info("Registros de mensajes_salientes_wpp antiguos eliminados: %s", salientes_eliminados)

        claves_eliminadas = purgar_claves_idempotencia(db)
        if claves_eliminadas:
            logger.info("Registros de claves_idempotencia antiguos eliminados: %s", claves_eliminadas)

        claves_inv_eliminadas = division_invitado.purgar_claves_invitado(db)
        if claves_inv_eliminadas:
            logger.info(
                "Registros de claves_invitado_division antiguos eliminados: %s",
                claves_inv_eliminadas,
            )

        eventos_borrados = purgar_eventos_actualizacion(db)
        if eventos_borrados:
            logger.info("Eventos de actualización antiguos eliminados: %s", eventos_borrados)

        acciones_borradas = purgar_acciones_admin(db, ahora=datetime.now(timezone.utc))
        if acciones_borradas:
            logger.info("Acciones de admin de más de 1 año eliminadas: %s", acciones_borradas)
    except Exception:
        logger.exception("Error en job limpiar_tokens")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_limpiar_tokens")
        db.close()


def _job_rescatar_mensajes_wpp():
    """Tarea programada cada 2 minutos: rescata mensajes de WhatsApp pendientes tras reinicios."""
    from app.routers import whatsapp_ia

    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_rescatar_mensajes_wpp"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_rescatar_mensajes_wpp",
            )
            return
        lock_adquirido = True
        res = cola_wpp_service.rescatar_pendientes(
            db,
            procesar=whatsapp_ia._procesar_mensaje_whatsapp_background,
            ahora=datetime.now(timezone.utc),
        )
        if any(v > 0 for v in res.values()):
            logger.info("Cola de WhatsApp: %s", res)
    except Exception:
        logger.exception("Error en job _job_rescatar_mensajes_wpp")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_rescatar_mensajes_wpp")
        db.close()



def _job_vencimientos_tarjetas():
    """Tarea programada: genera transacciones de vencimiento de tarjetas una vez al día."""
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_vencimientos_tarjetas"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_vencimientos_tarjetas",
            )
            return
        lock_adquirido = True
        try:
            from app.services.debito_automatico_service import procesar_debitos_automaticos
            procesar_debitos_automaticos(db)
        except Exception:
            logger.exception("Error al procesar débitos automáticos de tarjetas")
        procesar_vencimientos_tarjetas(db)
        try:
            from app.services.reintegro_service import notificar_reintegros_pendientes
            from app.utils.fecha import hoy_argentina
            notificar_reintegros_pendientes(db, hoy_argentina())
        except Exception as e_reintegro:
            logger.exception("Error al notificar reintegros pendientes: %s", e_reintegro)
        logger.info("Job de vencimientos de tarjetas ejecutado.")
    except Exception as e:
        logger.exception("Error en job vencimientos_tarjetas")
        try:
            from app.services.alerta_service import enviar_alerta_admin
            enviar_alerta_admin(
                asunto="[Argentum] Falló el job _job_vencimientos_tarjetas",
                cuerpo=f"Error en job _job_vencimientos_tarjetas: {e}",
                clave="job:_job_vencimientos_tarjetas",
            )
        except Exception as alerta_err:
            logger.error("Error enviando alerta para job vencimientos_tarjetas: %s", alerta_err)
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_vencimientos_tarjetas")
        db.close()


def _job_renovar_presupuestos():
    """Tarea programada: renueva presupuestos automáticamente una vez al día."""
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_renovar_presupuestos"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_renovar_presupuestos",
            )
            return
        lock_adquirido = True
        renovar_presupuestos(db)
        logger.info("Job de renovación de presupuestos ejecutado.")
    except Exception:
        logger.exception("Error en job renovar_presupuestos")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_renovar_presupuestos")
        db.close()


def _job_cobros_suscripciones():
    """Tarea programada: procesa cobros de suscripciones automáticamente una vez al día."""
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_cobros_suscripciones"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_cobros_suscripciones",
            )
            return
        lock_adquirido = True
        procesar_cobros_suscripciones(db)
        logger.info("Job de cobros de suscripciones ejecutado.")
    except Exception:
        logger.exception("Error en job cobros_suscripciones")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_cobros_suscripciones")
        db.close()


def job_notificaciones_cuotas():
    _job_notificaciones_cuotas(SessionLocal)


def job_notificaciones_presupuestos():
    _job_notificaciones_presupuestos(SessionLocal)


def job_notificaciones_suscripciones():
    _job_notificaciones_suscripciones(SessionLocal)


def job_notificaciones_inactividad():
    _job_notificaciones_inactividad(SessionLocal)


def job_entrega_whatsapp_batched():
    try:
        _job_entrega_whatsapp_batched(SessionLocal)
    except Exception as e:
        logger.exception("Error en job_entrega_whatsapp_batched")
        try:
            from app.services.alerta_service import enviar_alerta_admin
            enviar_alerta_admin(
                asunto="[Argentum] Falló el job _job_entrega_whatsapp_batched",
                cuerpo=f"Error en job _job_entrega_whatsapp_batched: {e}",
                clave="job:_job_entrega_whatsapp_batched",
            )
        except Exception as alerta_err:
            logger.error("Error enviando alerta para job entrega_whatsapp_batched: %s", alerta_err)
        raise


def job_resumen_cierre_ciclo():
    _job_resumen_cierre_ciclo(SessionLocal)


def job_resumen_semanal():
    _job_resumen_semanal(SessionLocal)


def job_notificaciones_facturas():
    _job_notificaciones_facturas(SessionLocal)


def _job_consejos_diarios():
    """Tarea programada diaria: elige el consejo del día de cada usuario activo, marca vencidos y mide."""
    from sqlalchemy import select
    from app.models.usuario import Usuario, EstadoUsuario
    from app.services.consejos_service import marcar_vencidos, emitir_si_corresponde, medir_pendientes
    from app.services.inflacion_esperada_service import inflacion_esperada
    from app.utils.fecha import hoy_argentina

    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_consejos_diarios"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_consejos_diarios",
            )
            return
        lock_adquirido = True
        hoy = hoy_argentina()
        inflacion = inflacion_esperada(db, hoy, 1)
        marcar_vencidos(db, hoy)

        usuarios_activos = db.execute(
            select(Usuario.id).where(
                Usuario.estado == EstadoUsuario.ACTIVO,
                Usuario.onboarding_completo == True,
            )
        ).scalars().all()

        total_usuarios = len(usuarios_activos)
        fallados = 0
        cant_emitidos = 0
        cant_medidos = 0
        cant_avisos = 0

        for uid in usuarios_activos:
            error_persona = False
            db_sub = SessionLocal()
            try:
                u_sub = db_sub.get(Usuario, uid)
                if u_sub:
                    try:
                        m = medir_pendientes(db_sub, u_sub, hoy)
                        cant_medidos += m
                        em = emitir_si_corresponde(db_sub, u_sub, hoy, inflacion)
                        if em is not None:
                            cant_emitidos += 1
                    except Exception as e:
                        error_persona = True
                        logger.error(f"Error procesando consejos para usuario {uid}: {e}")
                        db_sub.rollback()

                    try:
                        from app.services.aviso_fin_de_mes_service import avisar_fin_de_mes
                        cant_avisos += avisar_fin_de_mes(db_sub, u_sub, hoy)
                    except Exception as e_aviso:
                        error_persona = True
                        logger.error(f"Error procesando aviso fin de mes para usuario {uid}: {e_aviso}")
                        db_sub.rollback()

                    try:
                        # V6: meta completa por el saldo de sus cuentas y aviso del mes (16A)
                        from app.services.avisos_diarios_v6 import correr_avisos_v6
                        correr_avisos_v6(db_sub, u_sub, hoy)
                    except Exception as e_v6:
                        error_persona = True
                        logger.error(f"Error procesando avisos de cuentas para usuario {uid}: {e_v6}")
                        db_sub.rollback()
            finally:
                db_sub.close()
            if error_persona:
                fallados += 1

        logger.info(f"Job consejos_diarios finalizado: {cant_emitidos} emitidos, {cant_medidos} medidos, {cant_avisos} avisos de fin de mes.")
        if fallados > 0:
            raise RuntimeError(f"Consejos: {fallados} de {total_usuarios} con error")
    except Exception:
        logger.exception("Error en job _job_consejos_diarios")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_consejos_diarios")
        db.close()


async def _job_refresh_feriados():
    """Tarea programada diaria: verifica y asegura que los feriados estén persistidos y cacheados."""
    from app.services.dias_habiles_service import asegurar_feriados_cargados
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_refresh_feriados"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_refresh_feriados",
            )
            return
        lock_adquirido = True
        await asegurar_feriados_cargados()
    except Exception:
        logger.exception("Error en job _job_refresh_feriados")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_refresh_feriados")
        db.close()


def _job_guardar_cotizaciones_diarias():
    """Tarea programada horaria: persiste cotizaciones del dólar cada hora en el minuto 5."""
    from app.services.dolar_service import guardar_cotizaciones_del_dia
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_guardar_cotizaciones_diarias"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_guardar_cotizaciones_diarias",
            )
            return
        lock_adquirido = True
        guardadas = guardar_cotizaciones_del_dia(db)
        logger.info("Job guardar_cotizaciones_diarias ejecutado exitosamente (%d guardadas).", len(guardadas))
    except Exception:
        logger.exception("Error en job _job_guardar_cotizaciones_diarias")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_guardar_cotizaciones_diarias")
        db.close()


def _job_actualizar_rem():
    """Tarea programada diaria: baja una vez por mes la inflación esperada (REM del BCRA) a las 13:20 UTC (10:20 ART)."""
    from app.services.inflacion_esperada_service import bajar_rem
    from app.utils.fecha import hoy_argentina

    db = SessionLocal()
    lock_adquirido = False
    resultado_rem = None
    try:
        if not intentar_tomar_lock_job(db, "_job_actualizar_rem"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_actualizar_rem",
            )
            return
        lock_adquirido = True
        resultado_rem = bajar_rem(db, hoy_argentina())
        logger.info(f"Job actualizar_rem: {resultado_rem}")
    except Exception:
        logger.exception("Error en job _job_actualizar_rem")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_actualizar_rem")
        db.close()

    # Si no se pudo bajar el REM, que el Scheduler lo muestre como error con el motivo.
    if resultado_rem is not None and not resultado_rem.startswith("guardado") and not resultado_rem.startswith("ya estaba"):
        raise RuntimeError(resultado_rem)


def _job_actualizar_ipc():
    """Tarea programada diaria: actualiza la serie de IPC oficial a las 20:00 UTC (17:00 ART)."""
    from app.services.tools_service import get_current_ipc
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_actualizar_ipc"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_actualizar_ipc",
            )
            return
        lock_adquirido = True
        res = get_current_ipc(db)
        if res:
            logger.info("Job actualizar_ipc ejecutado exitosamente (mes: %s, valor: %s).", res.fecha_dato, res.valor_mensual)
        else:
            logger.warning("Job actualizar_ipc completado: sin datos de IPC disponibles.")

        if res is None:
            raise RuntimeError("IPC: no hay datos en la base ni respuesta de datos.gob.ar")
        if res.es_estimado is True:
            raise RuntimeError(f"IPC: datos.gob.ar no respondió; queda el dato de {res.fecha_dato}")
    except Exception:
        logger.exception("Error en job _job_actualizar_ipc")
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_actualizar_ipc")
        db.close()


def _job_actualizar_tasas():
    """Tarea programada: actualiza las tasas de entidades financieras públicas a las 10:00 y 19:00 ART."""
    from app.services.tasas_service import actualizar_tasas
    db = SessionLocal()
    lock_adquirido = False
    try:
        if not intentar_tomar_lock_job(db, "_job_actualizar_tasas"):
            struct_logger.info(
                "Job omitido: ya se está ejecutando en otra instancia",
                job="_job_actualizar_tasas",
            )
            return
        lock_adquirido = True
        res = actualizar_tasas(db, commit=True)
        logger.info("Job actualizar_tasas ejecutado exitosamente: %s", res)
    except Exception as e:
        logger.exception("Error en job _job_actualizar_tasas")
        try:
            from app.services.alerta_service import enviar_alerta_admin
            enviar_alerta_admin(
                asunto="[Argentum] Falló el job _job_actualizar_tasas",
                cuerpo=f"Error en job _job_actualizar_tasas: {e}",
                clave="job:_job_actualizar_tasas",
            )
        except Exception as alerta_err:
            logger.error("Error enviando alerta para job actualizar_tasas: %s", alerta_err)
        raise
    finally:
        if lock_adquirido:
            liberar_lock_job(db, "_job_actualizar_tasas")
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.claves import avisar_si_falta_clave_hmac
    avisar_si_falta_clave_hmac()
    if settings.ES_MODO_PC:
        from app.core.entorno import es_base_local
        if es_base_local(settings.DATABASE_URL):
            logger.info("Modo PC: base local, sin WhatsApp ni mails reales y sin tareas automáticas.")
        else:
            logger.info("Modo PC: PRODUCCIÓN CONFIRMADA, sin WhatsApp ni mails reales y sin tareas automáticas.")

    # Crear el scheduler y registrar jobs aquí para evitar que se
    # añadan en tiempo de import (evita duplicados con --reload)
    if settings.INICIALIZAR_BASE_AL_ARRANCAR:
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor() as pool:
            await loop.run_in_executor(pool, init_full_db)
    else:
        logger.info("Arranque sin inicializar la base ni precargar feriados (INICIALIZAR_BASE_AL_ARRANCAR=False).")

    scheduler = None
    if settings.ENABLE_SCHEDULER:
        from app.utils.fecha import TZ_ARGENTINA

        scheduler = AsyncIOScheduler(timezone="UTC")
        scheduler.add_job(
            registrar_ejecucion("limpiar_refresh_tokens", _job_limpiar_tokens),
            "interval",
            hours=6,
            id="limpiar_refresh_tokens",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("vencimientos_tarjetas", _job_vencimientos_tarjetas),
            "cron",
            hour=6,
            minute=0,
            id="vencimientos_tarjetas",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("renovar_presupuestos", _job_renovar_presupuestos),
            "cron",
            hour=0,
            minute=15,
            id="renovar_presupuestos",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("cobros_suscripciones", _job_cobros_suscripciones),
            "cron",
            hour=0,
            minute=20,
            id="cobros_suscripciones",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("notificaciones_cuotas", job_notificaciones_cuotas),
            "cron",
            hour=7,
            minute=0,
            id="notificaciones_cuotas",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("notificaciones_presupuestos", job_notificaciones_presupuestos),
            "cron",
            hour=7,
            minute=5,
            id="notificaciones_presupuestos",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("notificaciones_suscripciones", job_notificaciones_suscripciones),
            "cron",
            hour=7,
            minute=10,
            id="notificaciones_suscripciones",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("notificaciones_inactividad", job_notificaciones_inactividad),
            "cron",
            hour=7,
            minute=15,
            id="notificaciones_inactividad",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("resumen_cierre_ciclo", job_resumen_cierre_ciclo),
            "cron",
            hour=7,
            minute=20,
            id="resumen_cierre_ciclo",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("notificaciones_facturas", job_notificaciones_facturas),
            "cron",
            hour=7,
            minute=30,
            id="notificaciones_facturas",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("resumen_semanal", job_resumen_semanal),
            "cron",
            day_of_week="mon",
            hour=8,
            minute=0,
            id="resumen_semanal",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("entrega_whatsapp_batched", job_entrega_whatsapp_batched),
            "cron",
            minute="*",
            id="entrega_whatsapp_batched",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("reintentar_avisos_inmediatos", _job_reintentar_inmediatas),
            "interval",
            minutes=2,
            id="reintentar_avisos_inmediatos",
            misfire_grace_time=60,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("rescatar_mensajes_wpp", _job_rescatar_mensajes_wpp),
            "interval",
            minutes=2,
            id="rescatar_mensajes_wpp",
            misfire_grace_time=60,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("refresh_feriados_argentina", _job_refresh_feriados),
            "cron",
            hour=3,
            minute=0,
            id="refresh_feriados_argentina",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        # Actualiza las tasas de entidades financieras públicas a las 10:00 y a las 19:00 ART
        scheduler.add_job(
            registrar_ejecucion("actualizar_tasas_diarias", _job_actualizar_tasas),
            "cron",
            hour="10,19",
            minute=0,
            timezone=TZ_ARGENTINA,
            id="actualizar_tasas_diarias",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        # Aplica movimientos con fecha llegada todos los días a las 00:05 ART
        scheduler.add_job(
            registrar_ejecucion("aplicar_movimientos_con_fecha_llegada", _job_aplicar_movimientos_con_fecha_llegada),
            "cron",
            hour=0,
            minute=5,
            timezone=TZ_ARGENTINA,
            id="aplicar_movimientos_con_fecha_llegada",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        # Persiste cotizaciones del dólar cada hora en el minuto 5
        scheduler.add_job(
            registrar_ejecucion("guardar_cotizaciones_diarias", _job_guardar_cotizaciones_diarias),
            "cron",
            minute=5,
            id="guardar_cotizaciones_diarias",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("actualizar_rem", _job_actualizar_rem),
            "cron",
            hour=13,
            minute=20,
            id="actualizar_rem",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("actualizar_ipc_diario", _job_actualizar_ipc),
            "cron",
            hour=20,
            minute=0,
            id="actualizar_ipc_diario",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("vigilar_tareas", vigilar_tareas),
            "interval",
            minutes=60,
            id="vigilar_tareas",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("vigilar_deriva_saldos", _job_vigilar_deriva_saldos),
            "cron",
            hour=5,
            minute=30,
            timezone=TZ_ARGENTINA,
            id="vigilar_deriva_saldos",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("reporte_uso_semanal", _job_reporte_uso_semanal),
            "cron",
            day_of_week="mon",
            hour=9,
            minute=7,
            timezone=TZ_ARGENTINA,
            id="reporte_uso_semanal",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.add_job(
            registrar_ejecucion("consejos_diarios", _job_consejos_diarios),
            "cron",
            hour=8,
            minute=40,
            timezone=TZ_ARGENTINA,
            id="consejos_diarios",
            misfire_grace_time=300,
            max_instances=1,
            replace_existing=True,
        )
        scheduler.start()
    else:
        logger.info("Scheduler desactivado por configuración (ENABLE_SCHEDULER=False). No se programan tareas automáticas.")

    # Pre-cargar feriados argentinos en cache y BD
    if settings.INICIALIZAR_BASE_AL_ARRANCAR:
        from app.services.dias_habiles_service import obtener_feriados_argentina
        from app.utils.fecha import hoy_argentina
        anio_actual = hoy_argentina().year
        for anio in (anio_actual - 1, anio_actual, anio_actual + 1):
            try:
                feriados = await obtener_feriados_argentina(anio)
                if not feriados:
                    logger.error(
                        f"Fallo en la precarga de feriados para el año {anio}: lista vacía o API no disponible. "
                        f"El ciclo usará fechas nominales como fallback para {anio}."
                    )
                else:
                    logger.info(f"Feriados argentinos precargados para el año {anio} ({len(feriados)} feriados).")
            except Exception as e:
                logger.error(f"Excepción al precargar feriados para el año {anio}: {e}")

    app.state.scheduler = scheduler
    if scheduler:
        logger.info("Backend listo: servidor y tareas automáticas activas.")
    else:
        logger.info("Backend listo: servidor activo (scheduler apagado).")
    try:
        yield
    finally:
        if scheduler:
            scheduler.shutdown(wait=False)
        app.state.scheduler = None


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Argentum API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if settings.ENVIRONMENT == "production" else "/docs",
    redoc_url=None if settings.ENVIRONMENT == "production" else "/redoc",
    openapi_url=None if settings.ENVIRONMENT == "production" else "/openapi.json",
)
app.state.limiter = limiter
app.state.scheduler = None

# Starlette apila middlewares en orden inverso: el último en add_middleware
# es el outermost y ejecuta PRIMERO para cada request.
# Orden correcto de registro (el último = el primero en ejecutar):
#   1. GZipMiddleware
#   2. TimeoutMiddleware
#   3. RequestTimingMiddleware
#   4. SecurityHeadersMiddleware
#   5. CORSMiddleware  ← último registrado = primero en ejecutar
_frontend_url = settings.FRONTEND_URL.rstrip("/")
_origins = [_frontend_url]
if _frontend_url.startswith("https://"):
    if "://www." in _frontend_url:
        _origins.append(_frontend_url.replace("://www.", "://"))
    else:
        _origins.append(_frontend_url.replace("://", "://www."))

if settings.ENVIRONMENT == "development":
    _origins.extend([
        "http://localhost:5173", "http://localhost:3000", "http://localhost:5174",
        "http://127.0.0.1:5173", "http://127.0.0.1:3000", "http://127.0.0.1:5174"
    ])
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestTimingMiddleware)
app.add_middleware(TimeoutMiddleware, timeout=30.0)
app.add_middleware(GZipMiddleware, minimum_size=1000)
# OrigenPermitidoMiddleware se agrega antes de CORSMiddleware; al ejecutarse en orden inverso de la pila ASGI,
# CORSMiddleware es el primero en ejecutar para atender preflights OPTIONS y cabeceras CORS.
app.add_middleware(OrigenPermitidoMiddleware, origenes_permitidos=_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)



@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={
            "success": False,
            "error": {
                "code": "RATE_LIMIT_EXCEEDED",
                "message": (
                    "Hiciste muchos pedidos seguidos. "
                    "Esperá un momento y probá de nuevo."
                ),
            }
        }
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": "Hay datos con errores. Revisalos y probá de nuevo."}
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """
    Intercepta HTTPException de FastAPI/Starlette y las reformatea
    al contrato de error estandarizado del proyecto.
    Si el detail ya es un dict con el formato correcto, lo usa directamente.
    """
    # Si el detail ya tiene el formato correcto del proyecto, usarlo
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.detail
        )

    # Si es un string simple, formatearlo
    mensaje = (
        exc.detail
        if isinstance(exc.detail, str)
        else "No se pudo hacer el pedido. Probá de nuevo."
    )
    codigo = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        422: "UNPROCESSABLE",
    }.get(exc.status_code, "HTTP_ERROR")

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "error": {
                "code": codigo,
                "message": mensaje,
            }
        }
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, StarletteHTTPException):
        if exc.status_code in (401, 404, 422) or exc.status_code < 500:
            return await http_exception_handler(request, exc)
    if isinstance(exc, RequestValidationError):
        return await validation_exception_handler(request, exc)

    logger.exception(
        "Error no manejado",
        extra={
            "path": request.url.path,
            "method": request.method,
        }
    )

    try:
        import traceback
        from app.services.alerta_service import enviar_alerta_admin

        route_obj = request.scope.get("route")
        ruta = getattr(route_obj, "path", None) or request.url.path
        tipo_exc = type(exc).__name__
        tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        tb_resumen = "".join(tb_lines[:15]) if len(tb_lines) > 15 else "".join(tb_lines)

        asunto = f"[Argentum] Error 500 en {ruta}"
        cuerpo = (
            f"Error 500 no manejado:\n\n"
            f"Ruta: {request.method} {ruta}\n"
            f"Tipo de excepción: {tipo_exc}\n"
            f"Detalle: {str(exc)}\n\n"
            f"Traceback:\n{tb_resumen}"
        )
        clave = f"500:{tipo_exc}:{ruta}"
        enviar_alerta_admin(asunto=asunto, cuerpo=cuerpo, clave=clave)
    except Exception as alerta_err:
        logger.error("Error al procesar alerta para excepción 500: %s", alerta_err)

    return JSONResponse(
        status_code=500,
        content={
            "success": False,
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "Ocurrió un error inesperado. Intentá de nuevo."
            }
        }
    )



from app.routers import auth, onboarding, usuarios, billeteras, transacciones, transferencias, categorias, dashboard, tarjetas, presupuestos, suscripciones, metas, notificaciones, tools, grupos_cuotas, whatsapp_ia, admin, perfil_financiero, importacion, reporte_error, memoria_comercios, facturas, patrones, salud, movimientos, uso, consejos, analisis
from app.routers import contenedores
from app.routers import avisos_cuentas, plazos_fijos
from app.routers import deudas
from app.routers import division, division_invitado, division_ticket
from app.routers import cobros

app.include_router(salud.router)
app.include_router(auth.router)
app.include_router(onboarding.router)
app.include_router(usuarios.router)
app.include_router(billeteras.router)
app.include_router(contenedores.router)
app.include_router(tarjetas.router, prefix="/tarjetas", tags=["tarjetas"])
app.include_router(transacciones.router)
app.include_router(movimientos.router)
app.include_router(transferencias.router)
app.include_router(categorias.router)
app.include_router(memoria_comercios.router)
app.include_router(facturas.router)
app.include_router(patrones.router)
app.include_router(dashboard.router)
app.include_router(analisis.router)
app.include_router(presupuestos.router, prefix="/presupuestos")
app.include_router(suscripciones.router)
app.include_router(metas.router, prefix="/goals", tags=["goals"])
app.include_router(notificaciones.router)
app.include_router(tools.router, prefix="/api/v1/tools")
app.include_router(tools.router, prefix="/tools", include_in_schema=False)
app.include_router(grupos_cuotas.router)
app.include_router(whatsapp_ia.router, prefix="/api")
app.include_router(admin.router, prefix="/v1", tags=["admin"])
app.include_router(perfil_financiero.router, prefix="/api/v1", tags=["perfil"])
app.include_router(importacion.router)
app.include_router(reporte_error.router)
app.include_router(reporte_error.router, prefix="/api")
app.include_router(uso.router)
app.include_router(consejos.router)
app.include_router(plazos_fijos.router)
app.include_router(avisos_cuentas.router)
app.include_router(deudas.router)
app.include_router(division.router)
app.include_router(division_invitado.router)
app.include_router(division_ticket.router)
app.include_router(cobros.router)

# Servir archivos estáticos de media (Ignorado por git)
os.makedirs("media/fotos", exist_ok=True)
app.mount("/media", StaticFiles(directory="media"), name="media")
app.mount("/api/media", StaticFiles(directory="media"), name="api_media")


@app.get("/")
def root():
    return {"message": "Argentum API funcionando"}
