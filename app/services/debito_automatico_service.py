"""
Débito automático del resumen de tarjeta de crédito.

Validación al configurar una tarjeta y corrida diaria que anota los pagos el día
del vencimiento y avisa en la campana web.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.models.billetera import Billetera, EstadoBilletera
from app.models.notificacion import NivelNotificacion, TipoNotificacion
from app.models.tarjeta_credito import TarjetaCredito
from app.models.usuario import Moneda
from app.services import (
    calendario_tarjeta_service,
    deuda_apartada_service,
    pago_resumen_service,
)
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.notificacion_service import crear_notificacion
from app.services.pesificacion_service import TIPO_ESTIMADO
from app.services.plazo_fijo_service import es_plazo_fijo
from app.services.resumen_tarjeta_service import (
    tiene_pago_confirmado_en_moneda,
    es_del_mismo_resumen,
    pago_minimo_estimado,
)
from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta
from app.services.tarjeta_service import get_info_transaccion
from app.services.textos_avisos_web import texto_debito_automatico
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina

logger = logging.getLogger(__name__)

CAMPOS_DEBITO_AUTOMATICO = {
    "debito_automatico",
    "debito_automatico_monto",
    "debito_automatico_billetera_id",
    "debito_automatico_dolares",
    "debito_automatico_billetera_usd_id",
}


def _obtener_cuenta_valida(
    db: Session,
    usuario_id: UUID,
    billetera_id: UUID | None,
    moneda: Moneda,
) -> Billetera | None:
    """Devuelve la cuenta si es del usuario, está activa, sirve para pagar y coincide la moneda."""
    if billetera_id is None:
        return None
    cuenta = db.get(Billetera, billetera_id)
    if cuenta is None or cuenta.usuario_id != usuario_id:
        return None
    if cuenta.estado != EstadoBilletera.ACTIVA:
        return None
    if es_billetera_de_inversion(cuenta) or es_plazo_fijo(cuenta):
        return None
    if cuenta.moneda != moneda:
        return None
    return cuenta


def validar_y_preparar(
    db: Session,
    tarjeta: TarjetaCredito,
    cambios: dict,
) -> bool:
    """
    Valida cómo quedaría el débito automático de la tarjeta y prepara sus fechas.
    Devuelve True si se está prendiendo o si dólares pasa de 'no' a otra opción estando prendido.
    """
    prendido_antes = bool(tarjeta.debito_automatico)
    prendido_despues = (
        bool(cambios["debito_automatico"])
        if cambios.get("debito_automatico") is not None
        else prendido_antes
    )
    if not prendido_despues:
        return False

    db.refresh(tarjeta, with_for_update={"key_share": True})
    prendido_antes = bool(tarjeta.debito_automatico)
    prendido_despues = (
        bool(cambios["debito_automatico"])
        if cambios.get("debito_automatico") is not None
        else prendido_antes
    )
    if not prendido_despues:
        return False

    billetera_ars_id = (
        cambios["debito_automatico_billetera_id"]
        if "debito_automatico_billetera_id" in cambios
        else tarjeta.debito_automatico_billetera_id
    )
    cuenta_ars_id = billetera_ars_id or tarjeta.billetera_id
    if _obtener_cuenta_valida(db, tarjeta.usuario_id, cuenta_ars_id, Moneda.ARS) is None:
        raise HTTPException(
            status_code=400,
            detail="Elegí de qué cuenta en pesos se paga la tarjeta.",
        )

    dolares_antes = tarjeta.debito_automatico_dolares
    dolares_modo = (
        cambios["debito_automatico_dolares"]
        if cambios.get("debito_automatico_dolares") is not None
        else dolares_antes
    )
    if dolares_modo == "dolares":
        billetera_usd_id = (
            cambios["debito_automatico_billetera_usd_id"]
            if "debito_automatico_billetera_usd_id" in cambios
            else tarjeta.debito_automatico_billetera_usd_id
        )
        cuenta_usd_id = billetera_usd_id
        if cuenta_usd_id is None:
            b_tarjeta = db.get(Billetera, tarjeta.billetera_id)
            if b_tarjeta is not None and b_tarjeta.moneda == Moneda.USD:
                cuenta_usd_id = b_tarjeta.id
        if _obtener_cuenta_valida(db, tarjeta.usuario_id, cuenta_usd_id, Moneda.USD) is None:
            raise HTTPException(
                status_code=400,
                detail="Elegí de qué cuenta en dólares se paga la tarjeta.",
            )

    hoy = hoy_argentina()
    se_prende = not prendido_antes
    prende_dolares = prendido_antes and dolares_antes == "no" and dolares_modo != "no"

    if se_prende:
        ayer = hoy - timedelta(days=1)
        ultimo = tarjeta.debito_automatico_ultimo
        tarjeta.debito_automatico_ultimo = max(ultimo, ayer) if ultimo is not None else ayer

    if se_prende or prende_dolares:
        tarjeta.debito_automatico_desde = hoy
        return True

    return False


def _cuenta_para_pago(
    db: Session,
    tarjeta: TarjetaCredito,
    moneda: Moneda,
) -> Billetera | None:
    """Resuelve la cuenta desde la que sale el débito automático para esa moneda."""
    if moneda == Moneda.ARS or tarjeta.debito_automatico_dolares == "pesos":
        cuenta_id = tarjeta.debito_automatico_billetera_id or tarjeta.billetera_id
        return _obtener_cuenta_valida(db, tarjeta.usuario_id, cuenta_id, Moneda.ARS)

    cuenta_id = tarjeta.debito_automatico_billetera_usd_id
    if cuenta_id is None:
        b_tarjeta = db.get(Billetera, tarjeta.billetera_id)
        if b_tarjeta is not None and b_tarjeta.moneda == Moneda.USD:
            cuenta_id = b_tarjeta.id
    return _obtener_cuenta_valida(db, tarjeta.usuario_id, cuenta_id, Moneda.USD)


def _monto_minimo_de_pendiente(
    tarjeta: TarjetaCredito,
    vencimiento: date,
    pendiente: pago_resumen_service._PendienteResumen,
) -> Decimal:
    """Calcula el pago mínimo estimado usando los datos de _pendiente_hasta."""
    cuotas_resumen = []
    deuda_vencida = Decimal("0")
    for c in pendiente.cuotas:
        monto_c = monto_efectivo_cuota(c)
        if es_del_mismo_resumen(tarjeta, c.fecha_vencimiento, vencimiento):
            desc, sub_nom = get_info_transaccion(c)
            total_c = c.grupo.cantidad_cuotas if c.grupo else 1
            cuotas_resumen.append((monto_c, total_c, desc, sub_nom))
        else:
            deuda_vencida += monto_c
    saldo_arr = sum(
        (s.monto_restante for s in pendiente.saldos_anteriores), Decimal("0")
    )
    if pendiente.saldo_actual is not None:
        saldo_arr += pendiente.saldo_actual.monto_restante
    return pago_minimo_estimado(cuotas_resumen, saldo_arr, deuda_vencida, pendiente.total)


def procesar_debitos_automaticos(db: Session, hoy: date | None = None) -> int:
    """
    Anota los pagos por débito automático de las tarjetas que vencen hasta hoy
    y crea un aviso web por cada vencimiento anotado. Devuelve la cantidad de pagos.
    """
    if hoy is None:
        hoy = hoy_argentina()

    tarjeta_ids = [
        fila[0]
        for fila in db.query(TarjetaCredito.id)
        .filter(
            TarjetaCredito.debito_automatico.is_(True),
            cond_tarjeta_que_cuenta(),
        )
        .all()
    ]
    if not tarjeta_ids:
        return 0

    pagos_anotados = 0
    for tid in tarjeta_ids:
        try:
            tarjeta = (
                db.query(TarjetaCredito)
                .filter(TarjetaCredito.id == tid)
                .with_for_update(key_share=True)  # como bloqueo_tarjeta_service: no traba a una compra nueva
                .first()
            )
            if tarjeta is None or not tarjeta.debito_automatico:
                continue

            ultimo = tarjeta.debito_automatico_ultimo or (hoy - timedelta(days=1))
            if ultimo >= hoy:
                continue

            resumenes = calendario_tarjeta_service.resumenes(
                tarjeta,
                ultimo - timedelta(days=45),
                hoy + timedelta(days=45),
            )
            vencimientos = sorted({v for _, v in resumenes if ultimo < v <= hoy})

            avisos_v: list[tuple[date, dict[str, Decimal], list[str], bool]] = []
            for venc in vencimientos:
                montos_v: dict[str, Decimal] = {}
                cuentas_v: list[str] = []
                estimado_v = False

                for moneda in (Moneda.ARS, Moneda.USD):
                    if moneda == Moneda.USD and tarjeta.debito_automatico_dolares == "no":
                        continue

                    if tarjeta.debito_automatico_desde is not None:
                        apartados = deuda_apartada_service.vencidos_sin_pagar(
                            db, tarjeta, moneda, tarjeta.debito_automatico_desde
                        )
                        sin_tocar = apartados.cuotas | set(apartados.saldos.keys())
                    else:
                        sin_tocar = set()

                    pendiente = pago_resumen_service._pendiente_hasta(
                        db, tarjeta, moneda, venc, sin_tocar=sin_tocar
                    )
                    if pendiente.total <= Decimal("0"):
                        continue

                    if tarjeta.debito_automatico_monto == "minimo":
                        if tiene_pago_confirmado_en_moneda(db, tarjeta.id, venc, moneda):
                            continue
                        monto = _monto_minimo_de_pendiente(tarjeta, venc, pendiente)
                        if monto <= Decimal("0"):
                            continue
                    else:
                        monto = pendiente.total

                    cuenta = _cuenta_para_pago(db, tarjeta, moneda)
                    if cuenta is None:
                        continue

                    nombre_cuenta = cuenta.nombre_visible
                    cuenta_id = cuenta.id
                    es_pesificar = (
                        moneda == Moneda.USD and tarjeta.debito_automatico_dolares == "pesos"
                    )

                    try:
                        tx = pago_resumen_service.pagar_resumen_tarjeta(
                            db,
                            tarjeta.usuario_id,
                            tarjeta.id,
                            fecha_pago=venc,
                            fecha_resumen=venc,
                            monto=monto,
                            moneda=moneda,
                            billetera_id=cuenta_id,
                            pesificar=es_pesificar,
                            sin_tocar=sin_tocar,
                            commit=True,
                        )
                    except HTTPException as exc:
                        logger.warning(
                            "Débito automático omitido para tarjeta %s (%s, %s): %s",
                            tarjeta.id,
                            venc,
                            moneda.value,
                            exc.detail,
                        )
                        continue

                    pagos_anotados += 1
                    mon_tx = tx.moneda.value if hasattr(tx.moneda, "value") else str(tx.moneda)
                    montos_v[mon_tx] = montos_v.get(mon_tx, Decimal("0")) + Decimal(str(tx.monto))
                    if nombre_cuenta not in cuentas_v:
                        cuentas_v.append(nombre_cuenta)
                    if tx.tipo_dolar_usado == TIPO_ESTIMADO:
                        estimado_v = True

                if montos_v:
                    avisos_v.append((venc, montos_v, cuentas_v, estimado_v))

            tarjeta.debito_automatico_ultimo = hoy
            deep_link = (
                f"/app/billeteras/{tarjeta.billetera_id}"
                f"?tab=credito&tarjeta_id={tarjeta.id}"
            )
            nombre_t = nombre_tarjeta_wpp(tarjeta)
            es_minimo = tarjeta.debito_automatico_monto == "minimo"

            for v_fecha, montos_v, cuentas_v, estimado_v in avisos_v:
                mensaje = texto_debito_automatico(
                    nombre_t,
                    montos_v,
                    cuentas_v,
                    minimo=es_minimo,
                    estimado=estimado_v,
                )
                crear_notificacion(
                    db=db,
                    usuario_id=tarjeta.usuario_id,
                    tipo=TipoNotificacion.CUOTA_VENCE,
                    nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                    mensaje=mensaje,
                    entidad_tipo="tarjeta",
                    entidad_id=tarjeta.id,
                    deep_link=deep_link,
                    canal_web=True,
                    canal_whatsapp=False,
                    canal_email=False,
                    grupo_agrupacion_override=f"DEBITO_AUTOMATICO_{tarjeta.id}_{v_fecha:%Y%m%d}",
                    commit=False,
                )

            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Error inesperado en débito automático de tarjeta %s", tid)

    return pagos_anotados


def vencidos_para_preguntar(
    db: Session,
    tarjeta: TarjetaCredito,
    dolares: str,
) -> list[deuda_apartada_service.VencidoSinPagar]:
    """Resúmenes ya vencidos sin pagar que se muestran al prender el débito automático."""
    hoy = hoy_argentina()
    items = list(
        deuda_apartada_service.vencidos_sin_pagar(db, tarjeta, Moneda.ARS, hoy).lista
    )
    if dolares != "no":
        items.extend(
            deuda_apartada_service.vencidos_sin_pagar(db, tarjeta, Moneda.USD, hoy).lista
        )
    items.sort(key=lambda v: (v.vencimiento, 0 if v.moneda == Moneda.ARS else 1))
    return items


def anotar_vencidos(db: Session, tarjeta: TarjetaCredito) -> int:
    """Anota como pagados los resúmenes ya vencidos sin pagar. Nunca hace commit ni avisa."""
    vencidos = vencidos_para_preguntar(db, tarjeta, tarjeta.debito_automatico_dolares)
    anotados = 0
    for item in vencidos:
        cuenta = _cuenta_para_pago(db, tarjeta, item.moneda)
        if cuenta is None:
            es_usd_en_usd = (
                item.moneda == Moneda.USD
                and tarjeta.debito_automatico_dolares == "dolares"
            )
            raise HTTPException(
                status_code=400,
                detail=(
                    "Elegí de qué cuenta en dólares se paga la tarjeta."
                    if es_usd_en_usd
                    else "Elegí de qué cuenta en pesos se paga la tarjeta."
                ),
            )
        es_pesificar = (
            item.moneda == Moneda.USD
            and tarjeta.debito_automatico_dolares == "pesos"
        )
        pago_resumen_service.pagar_resumen_tarjeta(
            db,
            tarjeta.usuario_id,
            tarjeta.id,
            fecha_pago=item.vencimiento,
            fecha_resumen=item.vencimiento,
            monto=item.monto,
            moneda=item.moneda,
            billetera_id=cuenta.id,
            pesificar=es_pesificar,
            commit=False,
        )
        anotados += 1
    return anotados
