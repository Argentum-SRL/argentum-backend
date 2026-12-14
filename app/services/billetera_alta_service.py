# -*- coding: utf-8 -*-
"""
Servicio de alta rápida de billeteras para WhatsApp y operaciones automáticas.
Permite crear cuentas sin saldo cargado y sin punto de partida.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor, OrigenContenedor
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
        nombre=_nombre_libre(db, contenedor_id, nombre),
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


def _nombre_libre(db: Session, contenedor_id: UUID | None, nombre: str) -> str:
    """
    VD: las altas por WhatsApp nunca repiten el nombre de otra cuenta de la misma billetera
    (si ya existe, la nueva se llama "Pesos 2", "Apartado 2"...).
    """
    from app.services import contenedores_service

    return contenedores_service.nombre_libre(db, contenedor_id, nombre.strip())


def _orden_al_final(db: Session, contenedor_id: UUID) -> int:
    """Lugar de una cuenta nueva al final de las cuentas de su billetera."""
    ordenes = db.execute(
        select(Billetera.orden_en_contenedor).where(
            Billetera.contenedor_id == contenedor_id
        )
    ).scalars().all()
    usados = [o for o in ordenes if o is not None]
    return max(usados) + 1 if usados else 0


def billetera_nueva_wpp(
    db: Session, usuario_id: UUID, nombre: str, entidad_id: str | None
) -> Contenedor:
    """
    Billetera nueva (sin cuentas todavía) para un apartado o un plazo fijo que se carga
    por WhatsApp en una entidad que la persona no tiene: lleva el nombre de la entidad.
    """
    ordenes = db.execute(
        select(Contenedor.orden).where(Contenedor.usuario_id == usuario_id)
    ).scalars().all()
    cont = Contenedor(
        usuario_id=usuario_id,
        nombre=nombre.strip(),
        entidad_id=entidad_id,
        es_efectivo=False,
        orden=(max(ordenes) + 1) if ordenes else 0,
        origen=OrigenContenedor.ALTA,
        aviso_union_pendiente=False,
    )
    db.add(cont)
    db.flush()
    return cont


def crear_apartado_wpp(
    db: Session,
    usuario_id: UUID,
    contenedor: Contenedor,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    commit: bool = True,
    sin_punto_partida: bool = False,
) -> Billetera:
    """
    Crea un apartado desde WhatsApp (decisiones 10A y D-AP) dentro de la billetera dada,
    al final de sus cuentas. El saldo es el punto de partida de hoy, como en la web.
    Nace para ahorrar (sin gastos ni meta); después lo deduce la app (D-AP).
    La tasa no se guarda: sale sola del catálogo de la entidad (decisión 6A).
    V6: sin_punto_partida crea el apartado vacío y sin punto de partida, para que un pase
    con fecha anterior a hoy (el vencimiento de un plazo fijo) mueva su saldo.
    """
    saldo_dec = Decimal(str(saldo))
    con_punto = not sin_punto_partida
    cuenta = Billetera(
        usuario_id=usuario_id,
        nombre=_nombre_libre(db, contenedor.id, nombre),
        moneda=moneda,
        saldo_inicial=saldo_dec,
        saldo_actual=saldo_dec,
        tiene_punto_partida=con_punto,
        fecha_saldo=fecha_utils.hoy_argentina() if con_punto else None,
        entidad_id=contenedor.entidad_id,
        es_principal=False,
        es_efectivo=False,
        es_inversion=False,
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        estado=EstadoBilletera.ACTIVA,
        contenedor_id=contenedor.id,
        orden_en_contenedor=_orden_al_final(db, contenedor.id),
    )
    db.add(cuenta)
    if commit:
        db.commit()
        db.refresh(cuenta)
    else:
        db.flush()
    return cuenta


def crear_plazo_fijo_wpp(
    db: Session,
    usuario_id: UUID,
    contenedor: Contenedor,
    nombre: str,
    moneda: Moneda,
    monto: Decimal,
    tna: Decimal,
    vencimiento: date,
    modalidad: ModalidadPlazoFijo,
    commit: bool = True,
) -> Billetera:
    """
    Crea un plazo fijo desde WhatsApp (decisión 7A): cuenta de inversión con monto,
    tasa, inicio hoy y vencimiento. Entra con saldo igual al monto desde hoy, como el
    alta de la web (V3a).
    """
    monto_dec = Decimal(str(monto))
    hoy = fecha_utils.hoy_argentina()
    cuenta = Billetera(
        usuario_id=usuario_id,
        nombre=_nombre_libre(db, contenedor.id, nombre),
        moneda=moneda,
        saldo_inicial=monto_dec,
        saldo_actual=monto_dec,
        tiene_punto_partida=True,
        fecha_saldo=hoy,
        entidad_id=contenedor.entidad_id,
        es_principal=False,
        es_efectivo=False,
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        tna=Decimal(str(tna)),
        fecha_ultimo_rendimiento=datetime.now(timezone.utc),
        pf_monto=monto_dec,
        pf_fecha_constitucion=hoy,
        pf_fecha_vencimiento=vencimiento,
        pf_modalidad=modalidad,
        estado=EstadoBilletera.ACTIVA,
        contenedor_id=contenedor.id,
        orden_en_contenedor=_orden_al_final(db, contenedor.id),
    )
    db.add(cuenta)
    if commit:
        db.commit()
        db.refresh(cuenta)
    else:
        db.flush()
    return cuenta
