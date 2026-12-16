# -*- coding: utf-8 -*-
"""
Plazo fijo vencido: renovarlo o pasar la plata a la cuenta (decisión 7A, fase_vc4d).

Al vencer, el banco paga el capital más el interés. Si la persona lo renovó, el plazo
fijo sigue con el total (capital más interés) desde el día que venció y por los mismos
días (o los que diga). Si volvió a la cuenta, el total pasa a la cuenta de día a día de
la misma billetera en esa moneda y el plazo fijo queda archivado.
El interés se anota como rendimiento de la cuenta del plazo fijo, igual que en la web.
Lo usan WhatsApp y la web (V6).

V6 (decisiones 3A y 4A del 10/12/2026):
- Al renovar sin decir la tasa, un plazo fijo tradicional en pesos toma la tasa de hoy de su
  banco (el banco renueva a la tasa del día); sin ese dato, o UVA o en dólares, sigue la de antes.
  Los días van de 30 a 10 años, como al crearlo.
- Un plazo fijo que respalda una meta: si se renueva, sigue en la meta sin preguntar; si vuelve
  a la cuenta, hay que saber si sigue siendo para la meta. Sí: el total pasa a un apartado con
  el nombre de la meta en esa billetera, unido a la meta en lugar del plazo fijo (la meta no
  pierde avance). No: pasa a la cuenta del día a día y la meta se separa (como antes).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera, ModalidadPlazoFijo
from app.models.meta import Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.usuario import Moneda
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    contenedores_service,
    cuentas_service,
    plazo_fijo_service,
    rendimiento_billetera_service,
    transferencia_service,
)
from app.services.billetera_alta_service import crear_apartado_wpp, crear_cuenta_wpp
from app.utils.fecha import TZ_ARGENTINA

CERO = Decimal("0")
DIAS_MINIMO = 30
DIAS_MAXIMO = 3650
TEXTO_DIAS_RENOVAR = "El plazo fijo va de 30 días a 10 años. Elegí otro plazo."
TEXTO_FALTA_META = "Falta saber si la plata sigue siendo para la meta."


class FaltaSaberMeta(ValueError):
    """El plazo fijo respalda una meta y no se dijo si la plata sigue siendo para ella."""


def meta_del_plazo_fijo(db: Session, pf: Billetera) -> Meta | None:
    """La meta que respalda el plazo fijo (o None)."""
    mc = db.execute(
        select(MetaCuenta).where(MetaCuenta.billetera_id == pf.id)
    ).scalar_one_or_none()
    return db.get(Meta, mc.meta_id) if mc is not None else None


def tasa_de_renovacion(db: Session, pf: Billetera, hoy: date) -> Decimal | None:
    """
    Tasa de hoy del banco para renovar (3A): solo plazo fijo tradicional en pesos y con dato
    vigente (tasas_service.tasa_plazo_fijo, la misma que se propone al crearlo). Si no, None.
    """
    from app.services.tasas_service import tasa_plazo_fijo

    if pf.moneda != Moneda.ARS or pf.pf_modalidad == ModalidadPlazoFijo.UVA:
        return None
    tasa = tasa_plazo_fijo(db, pf.entidad_id, hoy)
    return Decimal(str(tasa.tna)) if tasa is not None else None


def total_al_vencer(db: Session, pf: Billetera, hoy: date) -> Decimal:
    """Lo que paga el plazo fijo al vencer (capital más interés); sin dato, el saldo."""
    saldo = Decimal(str(pf.saldo_actual or 0))
    res = plazo_fijo_service.cobro_de_cuenta(db, pf, hoy)
    if res is None or res.total < saldo:
        return saldo
    return res.total


def _cobrar_interes(
    db: Session, usuario_id: UUID, pf: Billetera, total: Decimal
) -> Decimal:
    """Anota como rendimiento la diferencia entre el total y el saldo (si es mayor)."""
    interes = Decimal(str(total)) - Decimal(str(pf.saldo_actual or 0))
    if interes <= CERO:
        return CERO
    fecha = datetime.combine(pf.pf_fecha_vencimiento, time(12, 0), tzinfo=TZ_ARGENTINA)
    rendimiento_billetera_service.confirmar_rendimiento(
        db, usuario_id, pf.id, monto=interes, fecha=fecha, commit=False
    )
    return interes


def renovar(
    db: Session,
    usuario_id: UUID,
    pf: Billetera,
    hoy: date,
    dias: int | None = None,
    tna: Decimal | None = None,
    commit: bool = True,
) -> Billetera:
    """
    Renueva un plazo fijo vencido con el total cobrado: empieza el día que venció y
    dura los mismos días (o los que se pasen, de 30 a 3.650). Sin tasa, toma la de hoy del
    banco (tasa_de_renovacion) y, si no hay, sigue la de antes. Si respalda una meta, sigue
    en la meta.
    """
    if not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
        raise ValueError("El plazo fijo todavía no venció.")
    if dias is not None and not DIAS_MINIMO <= dias <= DIAS_MAXIMO:
        raise ValueError(TEXTO_DIAS_RENOVAR)
    if tna is None:
        tna = tasa_de_renovacion(db, pf, hoy)
    _cobrar_interes(db, usuario_id, pf, total_al_vencer(db, pf, hoy))
    vencio = pf.pf_fecha_vencimiento
    dias_antes = (vencio - pf.pf_fecha_constitucion).days
    pf.pf_monto = Decimal(str(pf.saldo_actual))
    pf.pf_fecha_constitucion = vencio
    pf.pf_fecha_vencimiento = vencio + timedelta(days=dias or dias_antes)
    if tna is not None:
        pf.tna = Decimal(str(tna))
    if commit:
        db.commit()
        db.refresh(pf)
    else:
        db.flush()
    return pf


def cuenta_de_vuelta(
    db: Session, usuario_id: UUID, pf: Billetera, commit: bool = False
) -> Billetera:
    """
    Cuenta de día a día de la misma billetera y moneda que recibe la plata; si no hay,
    la crea sin saldo (el banco siempre tiene una caja de ahorro para el plazo fijo).
    """
    destino = cuentas_service.cuenta_para_movimiento(
        db, usuario_id, pf.contenedor_id, pf.moneda
    )
    if destino is not None:
        return destino
    nombre = "Dólares" if pf.moneda == Moneda.USD else "Pesos"
    return crear_cuenta_wpp(
        db,
        usuario_id,
        nombre,
        pf.moneda,
        pf.entidad_id,
        contenedor_id=pf.contenedor_id,
        commit=commit,
    )


def pasar_a_cuenta(
    db: Session,
    usuario_id: UUID,
    pf: Billetera,
    hoy: date,
    total: Decimal | None = None,
    commit: bool = True,
    sigue_para_meta: bool | None = None,
) -> tuple[Billetera, Decimal]:
    """
    El plazo fijo volvió a la cuenta: anota el interés, pasa el total a la cuenta de día
    a día de esa billetera (el día que venció) y archiva el plazo fijo. Si la persona dice
    cuánto le volvió y es más que el saldo, se usa ese total.
    Si respalda una meta (4A): sigue_para_meta None lanza FaltaSaberMeta sin tocar nada;
    True pasa el total a un apartado nuevo con el nombre de la meta, unido a la meta en lugar
    del plazo fijo; False hace lo de siempre (día a día y la meta se separa).
    """
    if not plazo_fijo_service.plazo_fijo_vencido(pf, hoy):
        raise ValueError("El plazo fijo todavía no venció.")
    meta = meta_del_plazo_fijo(db, pf)
    if meta is not None and sigue_para_meta is None:
        raise FaltaSaberMeta(TEXTO_FALTA_META)
    calculado = total_al_vencer(db, pf, hoy)
    final = Decimal(str(total)) if total is not None and total > calculado else calculado
    _cobrar_interes(db, usuario_id, pf, final)
    if meta is not None and sigue_para_meta:
        destino = _apartado_para_meta(db, usuario_id, pf, meta)
    else:
        destino = cuenta_de_vuelta(db, usuario_id, pf)
    monto = Decimal(str(pf.saldo_actual))
    transferencia_service.crear_transferencia(
        db,
        usuario_id,
        TransferenciaInternaCreate(
            billetera_origen_id=pf.id,
            billetera_destino_id=destino.id,
            monto=monto,
            moneda=pf.moneda,
            fecha=pf.pf_fecha_vencimiento,
            notas=None,
        ),
        commit=False,
    )
    if meta is not None and sigue_para_meta:
        vinculo = db.execute(
            select(MetaCuenta).where(MetaCuenta.billetera_id == pf.id)
        ).scalar_one()
        vinculo.billetera_id = destino.id
    else:
        contenedores_service.separar_meta_si_corresponde(db, usuario_id, pf.id)
    pf.estado = EstadoBilletera.ARCHIVADA
    if commit:
        db.commit()
        db.refresh(destino)
    else:
        db.flush()
    return destino, monto


def _apartado_para_meta(
    db: Session, usuario_id: UUID, pf: Billetera, meta: Meta
) -> Billetera:
    """Apartado nuevo con el nombre de la meta en la billetera del plazo fijo (sin saldo)."""
    from app.models.contenedor import Contenedor

    cont = db.get(Contenedor, pf.contenedor_id)
    return crear_apartado_wpp(
        db,
        usuario_id,
        cont,
        meta.nombre[:90],
        pf.moneda,
        CERO,
        commit=False,
        sin_punto_partida=True,
    )


def vencidos_para_web(db: Session, usuario_id: UUID, hoy: date) -> list[dict]:
    """
    Plazos fijos vencidos para la tarjeta de la web (3A): total al vencer, días, tasa de
    antes y de hoy, meta que respalda y la cuenta que recibiría la plata. Solo lectura.
    """
    from app.models.contenedor import Contenedor

    res = []
    for pf in plazo_fijo_service.plazos_fijos_vencidos(db, usuario_id, hoy):
        cont = db.get(Contenedor, pf.contenedor_id) if pf.contenedor_id else None
        meta = meta_del_plazo_fijo(db, pf)
        destino = (
            cuentas_service.cuenta_para_movimiento(db, usuario_id, pf.contenedor_id, pf.moneda)
            if pf.contenedor_id
            else None
        )
        res.append(
            {
                "billetera_id": pf.id,
                "nombre_visible": pf.nombre_visible,
                "billetera_nombre": cont.nombre if cont is not None else pf.nombre,
                "moneda": pf.moneda.value if hasattr(pf.moneda, "value") else str(pf.moneda),
                "fecha_vencimiento": pf.pf_fecha_vencimiento,
                "total": total_al_vencer(db, pf, hoy),
                "dias": (pf.pf_fecha_vencimiento - pf.pf_fecha_constitucion).days,
                "tna": pf.tna,
                "tna_hoy": tasa_de_renovacion(db, pf, hoy),
                "meta_id": meta.id if meta is not None else None,
                "meta_nombre": meta.nombre if meta is not None else None,
                "cuenta_destino": destino.nombre_visible if destino is not None else None,
            }
        )
    return res
