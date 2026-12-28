from datetime import date, timedelta
from sqlalchemy.orm import Session
from app.models.tarjeta_credito import TarjetaCredito
from app.models.notificacion import (
    TipoNotificacion,
    NivelNotificacion,
)
from app.core.politica_notificaciones import aviso_activo
from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.services import calendario_tarjeta_service, tarjeta_service
from app.services.notificacion_service import crear_notificacion
from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta
from app.services.textos_avisos_web import texto_resumen_impago
from app.utils.fecha import hoy_argentina


def procesar_vencimientos_tarjetas(db: Session, hoy: date | None = None) -> None:
    """
    Job de vencimientos de resúmenes de tarjetas de crédito.
    Deja de crear transacciones automáticas.
    Para cada tarjeta activa y cada d en (0, 3, 7, 14, 21), toma el resumen cuyo
    vencimiento es hoy - d. Si en pesos o en dólares ese resumen no tiene ningún pago CONFIRMADO
    (egreso con tarjeta_id y pago_resumen_vencimiento = ese vencimiento, estado confirmada o nulo)
    y lo que queda sin pagar es > 0, crea una notificación RESUMEN_IMPAGO (solo canal web).
    """
    if hoy is None:
        hoy = hoy_argentina()

    tarjetas_activas = db.query(TarjetaCredito).filter(
        cond_tarjeta_que_cuenta()
    ).all()

    if not tarjetas_activas:
        return

    intervalos_dias = (0, 3, 7, 14, 21)

    for tarjeta in tarjetas_activas:
        if not aviso_activo(db, tarjeta.usuario_id, TipoNotificacion.RESUMEN_IMPAGO):
            continue
        # Obtener los resúmenes de la tarjeta en una ventana de fechas alrededor de hoy
        resumenes = calendario_tarjeta_service.resumenes(
            tarjeta,
            hoy - timedelta(days=90),
            hoy + timedelta(days=30),
        )

        for d in intervalos_dias:
            vencimiento_objetivo = hoy - timedelta(days=d)

            # Verificar si existe un resumen de esta tarjeta con ese vencimiento exacto
            tiene_resumen = any(venc == vencimiento_objetivo for _, venc in resumenes)
            if not tiene_resumen:
                continue

            # Lo que queda sin pagar, por moneda. Con un pago confirmado en esa moneda, aunque sea
            # parcial, no se avisa más de ella; pagar los pesos no da por pagados los dólares.
            detalle = tarjeta_service.obtener_detalle_resumen_vencimiento(db, tarjeta.id, vencimiento_objetivo)
            montos = tarjeta_service.montos_resumen_impago(detalle, tarjeta.moneda)
            if not montos:
                continue

            mensaje = texto_resumen_impago(
                nombre_tarjeta_wpp(tarjeta),
                vencimiento_objetivo,
                montos,
            )
            grupo = f"RESUMEN_IMPAGO_{tarjeta.id}_{vencimiento_objetivo:%Y%m%d}_{d}"
            deep_link = f"/app/billeteras/{tarjeta.billetera_id}?tab=credito&tarjeta_id={tarjeta.id}"

            crear_notificacion(
                db=db,
                usuario_id=tarjeta.usuario_id,
                tipo=TipoNotificacion.RESUMEN_IMPAGO,
                nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                mensaje=mensaje,
                entidad_tipo="tarjeta",
                entidad_id=tarjeta.id,
                deep_link=deep_link,
                canal_web=True,
                canal_whatsapp=False,
                canal_email=False,
                grupo_agrupacion_override=grupo,
                commit=False,
                datos_template={
                    "vencimiento": vencimiento_objetivo.isoformat(),
                    "montos": {moneda: str(monto) for moneda, monto in montos.items()},
                    "d": d,
                },
            )

    db.commit()
