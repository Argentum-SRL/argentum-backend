# -*- coding: utf-8 -*-
"""
Servicio de alta rápida de billeteras para WhatsApp y operaciones automáticas.
Permite crear cuentas sin saldo cargado y sin punto de partida.
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.usuario import Moneda
from app.utils import fecha as fecha_utils


def crear_billetera_sin_saldo(
    db: Session,
    usuario_id: UUID,
    nombre: str,
    moneda: Moneda | str,
    entidad_id: str | None,
    commit: bool = True,
) -> Billetera:
    """
    Crea una billetera sin saldo inicial ni actual (0.00), sin fecha de saldo
    y con tiene_punto_partida=False, no principal, no efectivo, no inversión.
    """
    moneda_enum = (
        moneda if isinstance(moneda, Moneda)
        else (Moneda.USD if str(moneda).upper() == "USD" else Moneda.ARS)
    )

    nueva_billetera = Billetera(
        usuario_id=usuario_id,
        nombre=nombre.strip(),
        moneda=moneda_enum,
        saldo_inicial=Decimal("0"),
        saldo_actual=Decimal("0"),
        tiene_punto_partida=False,
        fecha_saldo=None,
        entidad_id=entidad_id,
        es_principal=False,
        es_efectivo=False,
        es_inversion=False,
        estado=EstadoBilletera.ACTIVA,
    )
    db.add(nueva_billetera)
    if commit:
        db.commit()
        db.refresh(nueva_billetera)
    else:
        db.flush()
    return nueva_billetera


def crear_cuenta_wpp(
    db: Session,
    usuario_id: UUID,
    nombre: str,
    moneda: Moneda | str,
    entidad_id: str | None,
    saldo: Decimal = Decimal("0"),
    contenedor_id: UUID | None = None,
    es_efectivo: bool = False,
    commit: bool = True,
) -> Billetera:
    """
    Crea una cuenta de día a día desde WhatsApp (decisiones 5A y 10A del bloque de
    varias cuentas). Con contenedor_id queda dentro de esa billetera, al final de sus
    cuentas; sin él, la puerta única la ubica (o crea su billetera). Con saldo mayor a
    cero, ese saldo es el punto de partida de hoy, igual que el alta de la web.
    """
    moneda_enum = (
        moneda if isinstance(moneda, Moneda)
        else (Moneda.USD if str(moneda).upper() == "USD" else Moneda.ARS)
    )
    saldo_dec = Decimal(str(saldo or 0))
    con_saldo = saldo_dec > Decimal("0")
    cuenta = Billetera(
        usuario_id=usuario_id,
        nombre=nombre.strip(),
        moneda=moneda_enum,
        saldo_inicial=saldo_dec,
        saldo_actual=saldo_dec,
        tiene_punto_partida=con_saldo,
        fecha_saldo=fecha_utils.hoy_argentina() if con_saldo else None,
        entidad_id=entidad_id,
        es_principal=False,
        es_efectivo=es_efectivo,
        es_inversion=False,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        estado=EstadoBilletera.ACTIVA,
    )
    if contenedor_id is not None:
        ordenes = db.execute(
            select(Billetera.orden_en_contenedor).where(
                Billetera.contenedor_id == contenedor_id
            )
        ).scalars().all()
        cuenta.contenedor_id = contenedor_id
        cuenta.orden_en_contenedor = (
            max(o for o in ordenes if o is not None) + 1
            if any(o is not None for o in ordenes)
            else 0
        )
    db.add(cuenta)
    if commit:
        db.commit()
        db.refresh(cuenta)
    else:
        db.flush()
    return cuenta
