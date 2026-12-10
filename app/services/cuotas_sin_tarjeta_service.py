"""
Compras en cuotas sin tarjeta (D-CST, VG): Mercado Crédito, cuotas sin tarjeta de Naranja X,
Ualá y parecidos.

La compra queda atada a la cuenta que paga las cuotas (la billetera del padre). Cada cuota es una
transacción hija confirmada que sale sola de esa cuenta el día que vence:
- si la fecha de la cuota ya llegó al cargarla, mueve el saldo en ese momento y la cuota queda pagada;
- si es futura, la mueve el job de las 00:05 (saldo_programado_service) y ahí la cuota queda pagada.
Cada cuota cuenta como gasto en el mes en que sale (la misma regla que las cuotas con tarjeta),
así que el interés que trae la cuota también es gasto.
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.services.definiciones_service import Naturaleza, es_billetera_de_inversion, naturaleza
from app.services.saldo_billetera_service import aplicar_impacto_saldo
from app.utils.fecha import hoy_argentina

TEXTO_SOLO_GASTOS = "Las cuotas sin tarjeta son solo para gastos."
TEXTO_CUENTA_INVERSION = "Las cuotas no pueden salir de una cuenta de inversión. Elegí otra cuenta."
TEXTO_NO_USA_TARJETA = "Esta compra en cuotas no usa tarjeta. Elegí una cuenta."
TEXTO_YA_PAGADA = "Esta compra ya está completamente pagada, no se puede cambiar la cuenta."


def es_sin_tarjeta(tarjeta_id: object, metodo_pago: object) -> bool:
    """True si una compra en cuotas no usa tarjeta de crédito (sale de una cuenta)."""
    return tarjeta_id is None and metodo_pago != MetodoPago.CREDITO


def validar_cuenta(billetera: object, tipo: object) -> None:
    """Frena con 400 si la compra en cuotas sin tarjeta no es un gasto o sale de una cuenta de inversión."""
    if tipo != TipoTransaccion.EGRESO:
        raise HTTPException(status_code=400, detail=TEXTO_SOLO_GASTOS)
    if es_billetera_de_inversion(billetera):
        raise HTTPException(status_code=400, detail=TEXTO_CUENTA_INVERSION)


def preparar_cuota(hija: Transaccion, cuota: Cuota, billetera: object, hoy=None) -> None:
    """
    Deja lista una cuota sin tarjeta recién creada.
    Con fecha de hoy o pasada sale de la cuenta ahora (por la puerta única) y queda pagada;
    con fecha futura queda esperando al job de las 00:05.
    """
    if hoy is None:
        hoy = hoy_argentina()
    if hija.fecha <= hoy:
        aplicar_impacto_saldo(billetera, -Decimal(str(hija.monto)), hija.fecha)
        hija.saldo_aplicado = True
        cuota.pagada = True
        cuota.monto_real = hija.monto
    else:
        hija.saldo_aplicado = False


def marcar_cuota_debitada(db: Session, tx: Transaccion) -> None:
    """
    Después de que el job movió el saldo de una cuota hija sin tarjeta, marca su cuota pagada.
    Si era la última que faltaba, la compra queda pagada (COMPLETADO).
    """
    if naturaleza(tx) is not Naturaleza.CUOTA_HIJA or tx.metodo_pago == MetodoPago.CREDITO:
        return
    cuota = db.execute(select(Cuota).where(Cuota.transaccion_id == tx.id)).scalar_one_or_none()
    if cuota is None or cuota.pagada:
        return
    cuota.pagada = True
    cuota.monto_real = tx.monto
    grupo = db.get(GrupoCuotas, cuota.grupo_id)
    if grupo is None or grupo.tarjeta_id is not None or grupo.estado != EstadoGrupoCuotas.ACTIVO:
        return
    db.flush()
    quedan = db.execute(
        select(Cuota.id).where(Cuota.grupo_id == grupo.id, Cuota.pagada.is_(False))
    ).first()
    if quedan is None:
        grupo.estado = EstadoGrupoCuotas.COMPLETADO


def es_grupo_sin_tarjeta(grupo: GrupoCuotas) -> bool:
    """True si la compra en cuotas sale de una cuenta y no de una tarjeta."""
    padre = grupo.transaccion_padre
    return grupo.tarjeta_id is None and padre is not None and es_sin_tarjeta(None, padre.metodo_pago)


def cuenta_id(grupo: GrupoCuotas):
    """La cuenta de la que salen las cuotas sin tarjeta (None si tiene tarjeta)."""
    if grupo.tarjeta_id is not None or grupo.transaccion_padre is None:
        return None
    return grupo.transaccion_padre.billetera_id


def cambiar_cuenta(db: Session, grupo: GrupoCuotas, billetera_id) -> None:
    """
    VG2: las cuotas que faltan pasan a salir de otra cuenta, con las mismas fechas y montos.
    Las que ya salieron quedan en la cuenta de antes. No mueve ningún saldo (las que faltan
    todavía no salieron).
    """
    from app.models.billetera import Billetera
    from app.services.transaccion_service import _validar_moneda_coincide

    billetera = db.execute(
        select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == grupo.usuario_id)
    ).scalar_one_or_none()
    if billetera is None:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    validar_cuenta(billetera, TipoTransaccion.EGRESO)
    _validar_moneda_coincide(grupo.moneda, billetera)
    pendientes = [c for c in grupo.cuotas if not c.pagada]
    if not pendientes:
        raise HTTPException(status_code=400, detail=TEXTO_YA_PAGADA)
    grupo.transaccion_padre.billetera_id = billetera.id
    for c in pendientes:
        if c.transaccion is not None and not c.transaccion.saldo_aplicado:
            c.transaccion.billetera_id = billetera.id
    db.flush()


def editar_cuenta(db: Session, grupo: GrupoCuotas, data) -> bool:
    """
    VG2: al editar una compra sin tarjeta, frena el paso a una tarjeta y, si viene una cuenta
    nueva sin fecha de referencia, mueve ahí las cuotas que faltan. True si cambió la cuenta.
    """
    if data.tarjeta_id is not None:
        raise HTTPException(status_code=400, detail=TEXTO_NO_USA_TARJETA)
    if data.billetera_id is None or data.fecha_referencia is not None:
        return False
    cambiar_cuenta(db, grupo, data.billetera_id)
    return True


def nombre_cuenta(grupo: GrupoCuotas) -> str | None:
    """Nombre visible de la cuenta de la que salen las cuotas sin tarjeta (None si tiene tarjeta)."""
    if grupo.tarjeta_id is not None:
        return None
    padre = grupo.transaccion_padre
    billetera = padre.billetera if padre is not None else None
    if billetera is None:
        return None
    return getattr(billetera, "nombre_visible", None) or billetera.nombre
