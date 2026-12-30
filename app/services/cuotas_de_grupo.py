"""Compras con tarjeta que anotó un grupo de División: sus cuotas y los pares de lo que es de otros."""
from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.transaccion import Transaccion
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services.transaccion_de_grupo import (
    TEXTO_GRUPO_EDITAR,
    TEXTO_GRUPO_ELIMINAR,
    _compra_corregible,
    corregir_monto_con_tarjeta,
    de_grupo_borrado,
    frenar_compra_suelta,
    mover_fila_de_par,
)
from app.utils.fecha import hoy_argentina


def es_grupo_de_division(db: Session, grupo: GrupoCuotas) -> bool:
    """True si la compra padre de este grupo de cuotas está marcada por un grupo de división."""
    if grupo.transaccion_padre_id is None:
        return False
    anot_id = db.execute(
        select(Transaccion.anotacion_division_id).where(
            Transaccion.id == grupo.transaccion_padre_id
        )
    ).scalar_one_or_none()
    return anot_id is not None


def frenar_cuotas_de_grupo(db: Session, grupo: GrupoCuotas, eliminar: bool) -> None:
    """Las cuotas de una compra de un grupo no se cambian sueltas, tampoco si el grupo se borró."""
    if not es_grupo_de_division(db, grupo):
        return
    compra = db.get(Transaccion, grupo.transaccion_padre_id)
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is not None and de_grupo_borrado(db, anot):
        frenar_compra_suelta(db, anot)
    if eliminar:
        raise HTTPException(status_code=400, detail=TEXTO_GRUPO_ELIMINAR)
    raise HTTPException(status_code=400, detail=TEXTO_GRUPO_EDITAR)


def corregir_monto_de_grupo_borrado(db: Session, grupo: GrupoCuotas, data: GrupoCuotasUpdate) -> bool:
    """El total de una compra con tarjeta de un grupo borrado se corrige igual que en Movimientos."""
    otros = (data.tarjeta_id, data.billetera_id, data.fecha_referencia)
    if data.monto_total_nuevo is None or any(v is not None for v in otros):
        return False
    if not es_grupo_de_division(db, grupo):
        return False
    compra = db.get(Transaccion, grupo.transaccion_padre_id)
    if not _compra_corregible(db, compra, {"monto": data.monto_total_nuevo}):
        return False
    corregir_monto_con_tarjeta(db, compra, data.monto_total_nuevo)
    return True


def recordar_prepago(db: Session, compra: Transaccion, prepago: Transaccion) -> None:
    """
    Guarda en la anotación qué movimiento prepagó una compra creada por un grupo: mientras exista,
    esa compra no se vuelve a crear (contaría dos veces).
    """
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is not None and anot.transaccion_creada:
        anot.datos_pago = {**(anot.datos_pago or {}), "prepago_id": str(prepago.id)}


def realinear_pares(db: Session, compra: Transaccion | None) -> None:
    """
    Acomoda las fechas de los pares (espejo + prestado) de una compra en cuotas marcada al
    adelantar o prepagar: cada par toma la fecha de su cuota y, en el prepago, los de cuotas
    prepagadas pasan a hoy moviendo saldo (neto cero) y guardando esa fecha en datos_pago.
    """
    if (
        compra is None
        or compra.anotacion_division_id is None
        or compra.grupo_cuotas_id is None
    ):
        return

    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    if anot is None or grupo is None:
        return

    cuotas = list(
        db.scalars(
            select(Cuota).where(Cuota.grupo_id == grupo.id).order_by(Cuota.numero_cuota)
        ).all()
    )
    espejos = list(
        db.scalars(
            select(Transaccion)
            .where(
                Transaccion.anotacion_division_id == anot.id,
                Transaccion.reintegro_de_id == compra.id,
                Transaccion.tipo_espejo == "parte",
            )
            .order_by(Transaccion.fecha_creacion, Transaccion.id)
        ).all()
    )
    descuento_mas = set((anot.datos_pago or {}).get("descuento_de_mas") or ())
    prestados = [
        p
        for p in db.scalars(
            select(Transaccion)
            .where(
                Transaccion.anotacion_division_id == anot.id,
                Transaccion.rol_deuda == ROL_PRESTADO,
            )
            .order_by(Transaccion.fecha_creacion, Transaccion.id)
        ).all()
        if str(p.id) not in descuento_mas
    ]
    if not cuotas or len(espejos) != len(cuotas) or len(prestados) != len(cuotas):
        return

    hoy = hoy_argentina()
    datos_pago = dict(anot.datos_pago or {})
    fechas_prepago = dict(datos_pago.get("fechas_prepago") or {})
    es_prepago = grupo.estado == EstadoGrupoCuotas.COMPLETADO

    for cuota, espejo, prestado in zip(cuotas, espejos, prestados):
        tx_hija = cuota.transaccion
        fue_prepagada = es_prepago and (
            (tx_hija is not None and "(Prepagada)" in (tx_hija.descripcion or ""))
            or cuota.fecha_vencimiento > hoy
        )
        clave = str(cuota.numero_cuota)
        if fue_prepagada:
            nueva_fecha = hoy
            fechas_prepago[clave] = hoy.isoformat()
        elif clave in fechas_prepago:
            nueva_fecha = date.fromisoformat(fechas_prepago[clave])
        else:
            nueva_fecha = cuota.fecha_vencimiento
        mover_fila_de_par(db, espejo, nueva_fecha, hoy, es_gasto=True)
        mover_fila_de_par(db, prestado, nueva_fecha, hoy, es_gasto=False)

    if fechas_prepago:
        datos_pago["fechas_prepago"] = fechas_prepago
        anot.datos_pago = datos_pago
    db.flush()
