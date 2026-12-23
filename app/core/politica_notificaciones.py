"""
Política de notificaciones y despacho por canal de mensajería (WhatsApp).
Define qué notificaciones son inmediatas o programadas, las plantillas permitidas
y las funciones de validación para entrega.
"""
from __future__ import annotations

from collections.abc import Collection
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.notificacion import TipoNotificacion

# Avisos de seguridad: nunca se pueden apagar desde Perfil > Notificaciones.
SEGURIDAD: frozenset[TipoNotificacion] = frozenset({
    TipoNotificacion.CAMBIO_CONTRASENA,
    TipoNotificacion.CAMBIO_EMAIL,
    TipoNotificacion.NUEVO_DISPOSITIVO,
    TipoNotificacion.INTENTOS_LOGIN_FALLIDOS,
    TipoNotificacion.WHATSAPP_NUEVO_VINCULADO,
})

# Mapa único de cada tipo apagable a su columna *_activo en configuracion_notificaciones.
MAPA_INTERRUPTOR: dict[TipoNotificacion, str] = {
    TipoNotificacion.CUOTA_VENCE: "cuota_vence_activo",
    TipoNotificacion.PROYECCION_NEGATIVA: "proyeccion_negativa_activo",
    TipoNotificacion.SALDO_CERO: "saldo_cero_activo",
    TipoNotificacion.SUSCRIPCION_HOY: "suscripcion_hoy_activo",
    TipoNotificacion.FACTURA_VENCE: "factura_vence_activo",
    TipoNotificacion.RESUMEN_IMPAGO: "resumen_impago_activo",
    TipoNotificacion.REINTEGRO_PENDIENTE: "reintegro_pendiente_activo",
    TipoNotificacion.PRESUPUESTO_LIMITE: "presupuestos_activo",
    TipoNotificacion.PRESUPUESTO_AGOTADO: "presupuestos_activo",
    TipoNotificacion.SUSCRIPCION_PROXIMA: "suscripcion_recordatorio_activo",
    TipoNotificacion.META_ALCANZADA: "meta_alcanzada_activo",
    TipoNotificacion.INACTIVIDAD: "inactividad_activo",
    TipoNotificacion.GASTO_INUSUAL: "gasto_inusual_activo",
    TipoNotificacion.RESUMEN_SEMANAL: "resumen_semanal_activo",
    TipoNotificacion.RESUMEN_CICLO: "resumen_ciclo_activo",
    # V6: el aviso del mes de una cuenta se apaga junto con los consejos del Inicio
    TipoNotificacion.AVISO_CUENTA: "consejos_activo",
    # 7.14 D3: apaga los de todos los grupos; cada grupo tiene además su propia opción
    TipoNotificacion.GRUPO_DIVISION: "grupos_activo",
}

# Subconjunto de tipos cuyos emisores consultan aviso_activo desde fase_k1.
TIPOS_CONTROLADOS_K1: frozenset[TipoNotificacion] = frozenset({
    TipoNotificacion.CUOTA_VENCE,
    TipoNotificacion.PROYECCION_NEGATIVA,
    TipoNotificacion.SALDO_CERO,
    TipoNotificacion.SUSCRIPCION_HOY,
    TipoNotificacion.FACTURA_VENCE,
    TipoNotificacion.RESUMEN_IMPAGO,
    TipoNotificacion.REINTEGRO_PENDIENTE,
    TipoNotificacion.PRESUPUESTO_LIMITE,
    TipoNotificacion.PRESUPUESTO_AGOTADO,
    TipoNotificacion.AVISO_CUENTA,
    TipoNotificacion.GRUPO_DIVISION,
})


def aviso_activo(db: Session, usuario_id: Any, tipo: TipoNotificacion) -> bool:
    """Decide si un aviso está prendido para el usuario (seguridad siempre True)."""
    if tipo in SEGURIDAD:
        return True
    columna = MAPA_INTERRUPTOR.get(tipo)
    if columna is None:
        return True
    col_attr = getattr(ConfiguracionNotificacion, columna, None)
    if col_attr is None:
        return True
    fila = (
        db.query(col_attr)
        .filter(ConfiguracionNotificacion.usuario_id == usuario_id)
        .first()
    )
    if fila is None:
        return True
    return True if fila[0] is None else bool(fila[0])


def usuarios_con_aviso_apagado(
    db: Session, usuario_ids: Collection[Any], tipo: TipoNotificacion
) -> set[Any]:
    """De esas personas, las que apagaron ese aviso (una sola consulta; seguridad, nadie)."""
    columna = None if tipo in SEGURIDAD else MAPA_INTERRUPTOR.get(tipo)
    if columna is None or not usuario_ids:
        return set()
    filas = (
        db.query(ConfiguracionNotificacion.usuario_id)
        .filter(
            ConfiguracionNotificacion.usuario_id.in_(usuario_ids),
            getattr(ConfiguracionNotificacion, columna).is_(False),
        )
        .all()
    )
    return {fila[0] for fila in filas}


def consejos_activos(db: Session, usuario_id: Any) -> bool:
    """Indica si el usuario tiene prendidos los consejos en el Inicio."""
    fila = (
        db.query(ConfiguracionNotificacion.consejos_activo)
        .filter(ConfiguracionNotificacion.usuario_id == usuario_id)
        .first()
    )
    if fila is None:
        return True
    return True if fila[0] is None else bool(fila[0])

# Clasificación de tipos de notificación para el canal WhatsApp
POLITICA_WHATSAPP: dict[TipoNotificacion, str] = {
    TipoNotificacion.CAMBIO_CONTRASENA: "inmediata",
    TipoNotificacion.CAMBIO_EMAIL: "inmediata",
    TipoNotificacion.RESUMEN_CICLO: "programada",
    TipoNotificacion.RESUMEN_SEMANAL: "programada",
    TipoNotificacion.INACTIVIDAD: "programada",
    TipoNotificacion.SUSCRIPCION_HOY: "programada",
    TipoNotificacion.SUSCRIPCION_PROXIMA: "programada",
    TipoNotificacion.CUOTA_VENCE: "programada",
    TipoNotificacion.PRESUPUESTO_LIMITE: "programada",
    TipoNotificacion.PRESUPUESTO_AGOTADO: "programada",
    TipoNotificacion.SALDO_CERO: "programada",
}

# Constantes de antigüedad y ventanas de despacho
MAX_EDAD_PROGRAMADA = timedelta(hours=72)
VENTANA_REINTENTO_INMEDIATA_MAX = timedelta(minutes=15)
VENTANA_REINTENTO_INMEDIATA_MIN = timedelta(seconds=90)
VENTANA_ALERTA_ADMIN_MAX = timedelta(minutes=17)
VENTANA_ALERTA_ADMIN_MIN = timedelta(minutes=15)


def plantilla_y_valores(notif: Any) -> tuple[str, list[str]] | None:
    """
    Determina el nombre de la plantilla de WhatsApp y los parámetros de reemplazo
    a partir de la notificación y sus datos estructurados.
    """
    dt = getattr(notif, "datos_template", None)
    template_name = None
    valores = None

    if dt is not None and isinstance(dt, dict):
        tipo = notif.tipo
        if tipo == TipoNotificacion.SALDO_CERO and "billetera_nombre" in dt:
            template_name = "alerta_saldo_cero"
            valores = [dt.get("billetera_nombre")]
        elif tipo == TipoNotificacion.PRESUPUESTO_LIMITE and all(k in dt for k in ("gastado_fmt", "limite_fmt", "nombre_pres")):
            template_name = "alerta_presupuesto_limite"
            valores = [dt.get("gastado_fmt"), dt.get("limite_fmt"), dt.get("nombre_pres")]
        elif tipo == TipoNotificacion.PRESUPUESTO_AGOTADO and all(k in dt for k in ("nombre_pres", "gastado_fmt", "limite_fmt")):
            template_name = "alerta_presupuesto_agotado"
            valores = [dt.get("nombre_pres"), dt.get("gastado_fmt"), dt.get("limite_fmt")]
        elif tipo == TipoNotificacion.CUOTA_VENCE:
            if "cuota_progreso" in dt and all(k in dt for k in ("cuota_progreso", "descripcion", "fecha", "monto_fmt")):
                template_name = "alerta_cuota_vence"
                valores = [dt.get("cuota_progreso"), dt.get("descripcion"), dt.get("fecha"), dt.get("monto_fmt")]
            elif "tarjeta_nombre" in dt and all(k in dt for k in ("tarjeta_nombre", "fecha_cierre", "fecha_vencimiento")):
                template_name = "alerta_resumen_tarjeta"
                valores = [dt.get("tarjeta_nombre"), dt.get("fecha_cierre"), dt.get("fecha_vencimiento")]
        elif tipo in (TipoNotificacion.SUSCRIPCION_HOY, TipoNotificacion.SUSCRIPCION_PROXIMA) and all(k in dt for k in ("nombre", "cuando", "monto_fmt")):
            template_name = "alerta_suscripcion_cobro"
            valores = [dt.get("nombre"), dt.get("cuando"), dt.get("monto_fmt")]
        elif tipo == TipoNotificacion.INACTIVIDAD and "dias" in dt:
            template_name = "alerta_inactividad"
            valores = [str(dt.get("dias"))]
        elif tipo == TipoNotificacion.RESUMEN_SEMANAL and all(k in dt for k in ("ingresos", "egresos", "balance", "top_categoria")):
            template_name = "resumen_semanal"
            valores = [dt.get("ingresos"), dt.get("egresos"), dt.get("balance"), dt.get("top_categoria")]
        elif tipo == TipoNotificacion.RESUMEN_CICLO and all(k in dt for k in ("ingresos", "egresos", "balance", "top_categoria")):
            template_name = "resumen_ciclo"
            valores = [dt.get("ingresos"), dt.get("egresos"), dt.get("balance"), dt.get("top_categoria")]
        elif tipo == TipoNotificacion.CAMBIO_CONTRASENA:
            template_name = "alerta_cambio_contrasena"
            valores = []
        elif tipo == TipoNotificacion.CAMBIO_EMAIL and "email" in dt:
            template_name = "alerta_cambio_email"
            valores = [dt.get("email")]
    elif getattr(notif, "tipo", None) == TipoNotificacion.CAMBIO_CONTRASENA:
        template_name = "alerta_cambio_contrasena"
        valores = []

    if template_name is not None and valores is not None:
        return template_name, [str(v) for v in valores]
    return None


def plantillas_activas() -> set[str]:
    """
    Retorna el conjunto de nombres de plantillas habilitadas según la variable
    de configuración WHATSAPP_PLANTILLAS_ACTIVAS.
    """
    raw = getattr(settings, "WHATSAPP_PLANTILLAS_ACTIVAS", "") or ""
    return {p.strip() for p in raw.split(",") if p.strip()}


def puede_salir_por_whatsapp(notif: Any) -> bool:
    """
    Indica si una notificación califica para ser enviada por WhatsApp:
    el tipo debe estar en POLITICA_WHATSAPP, debe poseer plantilla/valores válidos,
    y la plantilla resultante debe estar activa en la configuración.
    """
    if getattr(notif, "tipo", None) not in POLITICA_WHATSAPP:
        return False
    pv = plantilla_y_valores(notif)
    if pv is None:
        return False
    template_name, _ = pv
    return template_name in plantillas_activas()


def componentes(valores: list[str] | list[Any] | None) -> list[dict[str, Any]]:
    """
    Construye la lista de componentes de parámetros para la plantilla de Meta Graph API.
    """
    if not valores:
        return []
    return [
        {
            "type": "body",
            "parameters": [{"type": "text", "text": str(v)} for v in valores],
        }
    ]
