"""
Anotación de un perdón del grupo en las finanzas propias de quien perdona o es perdonado (E1).

Perdonar no mueve plata: anota el movimiento en la deuda del grupo y, si hay cuenta automática,
dos filas marcadas de neto cero (lo perdonado en Otros > Regalos o Ayuda familiar, y el cierre
de la parte de la deuda). Sin cuenta automática queda en estado sin_cuenta.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Callable, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.deuda import ROL_COBRADO, ROL_DEVUELTO, ROL_PERDON
from app.models.division import (
    ANOTACION_ANOTADO,
    ANOTACION_NO_ANOTADO,
    ANOTACION_SIN_CUENTA,
    PASE_RECHAZADO,
    AnotacionDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.subcategoria import Subcategoria
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac
from app.services.division.calculo import CENTAVO


def _buscar_anotacion(
    db: Session, pase_id: UUID, participante_id: UUID, usuario_id: UUID
) -> Optional[AnotacionDivision]:
    return db.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.pase_id == pase_id,
            AnotacionDivision.participante_id == participante_id,
            AnotacionDivision.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()


def _categoria_perdon(
    db: Session, familiar: bool, tipo: TipoCategoria
) -> tuple[Optional[UUID], Optional[UUID]]:
    """Otros > Regalos o Ayuda familiar del lado pedido (egreso si perdono, ingreso si no)."""
    otros = db.execute(
        select(Categoria).where(
            func.lower(Categoria.nombre) == "otros",
            Categoria.tipo == tipo,
            Categoria.estado == EstadoCategoria.ACTIVA,
        )
    ).scalars().first()
    if otros is None:
        return None, None
    sub_nombre = "ayuda familiar" if familiar else "regalos"
    sub = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == otros.id,
            func.lower(Subcategoria.nombre) == sub_nombre,
        )
    ).scalars().first()
    return otros.id, (sub.id if sub is not None else None)


def sincronizar_perdon(
    db: Session,
    grupo: GrupoDivision,
    pase: PaseDivision,
    p: ParticipanteDivision,
    nombres: dict[UUID, str],
    familiar_entrada: Optional[bool],
    hoy: date,
    deshacer: Callable[[Session, AnotacionDivision], None],
) -> None:
    """Sincroniza un perdón en las finanzas del participante si es 'de' o 'a'."""
    usuario_id = p.usuario_id
    anot = _buscar_anotacion(db, pase.id, p.id, usuario_id)
    if anot is not None and anot.congelada:
        return
    cuenta = pase.borrado_en is None and pase.estado != PASE_RECHAZADO

    if not cuenta:
        if anot is not None:
            deshacer(db, anot)
            if pase.borrado_en is None:
                if anot.datos_pago is None:
                    db.delete(anot)
                else:
                    anot.estado = ANOTACION_NO_ANOTADO
                db.flush()
        return

    if familiar_entrada is None:
        familiar = bool((anot.datos_pago or {}).get("familiar")) if anot is not None else False
    else:
        familiar = bool(familiar_entrada)
    datos_pago = {"familiar": True} if familiar else None

    if anot is None:
        anot = AnotacionDivision(
            grupo_id=grupo.id,
            participante_id=p.id,
            usuario_id=usuario_id,
            pase_id=pase.id,
            estado=ANOTACION_SIN_CUENTA,
            anotar=True,
            datos_pago=datos_pago,
        )
        db.add(anot)
        db.flush()
    else:
        deshacer(db, anot)
        anot.datos_pago = datos_pago
        anot.anotar = True

    soy_de = p.id == pase.de_id
    monto = Decimal(str(pase.monto)).quantize(CENTAVO)
    delta = monto if soy_de else -monto
    persona = nombres[pase.a_id] if soy_de else nombres[pase.de_id]

    if not soy_de:
        desc_perdon = f"Le perdonaste a {persona} ({grupo.nombre})"
        desc_cierre = f"Cierre de lo que te debía {persona} ({grupo.nombre})"
        entra_perdon = False
        rol_cierre = ROL_COBRADO
        tipo_cat = TipoCategoria.EGRESO
    else:
        desc_perdon = f"{persona} te perdonó lo que le debías ({grupo.nombre})"
        desc_cierre = f"Cierre de lo que le debías a {persona} ({grupo.nombre})"
        entra_perdon = True
        rol_cierre = ROL_DEVUELTO
        tipo_cat = TipoCategoria.INGRESO

    deuda = deudas_de_grupo.deuda_de_grupo(
        db, usuario_id, grupo.id, grupo.nombre, pase.moneda, pase.fecha
    )
    mov = deudas_de_grupo.mover(db, deuda, delta, pase.fecha, nota=desc_perdon)
    anot.movimiento_deuda_id = mov.id if mov else None

    b_auto = ac.cuenta_automatica(db, usuario_id, pase.moneda, deuda)
    if b_auto is None:
        anot.estado = ANOTACION_SIN_CUENTA
        db.flush()
        return

    categoria = _categoria_perdon(db, familiar, tipo_cat)
    tx_perdon = deudas_de_grupo.agregar_fila(
        db, deuda, mov, b_auto, ROL_PERDON, monto, pase.fecha, desc_perdon, hoy,
        entra=entra_perdon, categoria=categoria,
    )
    tx_cierre = deudas_de_grupo.agregar_fila(
        db, deuda, mov, b_auto, rol_cierre, monto, pase.fecha, desc_cierre, hoy,
    )
    if tx_perdon is not None:
        tx_perdon.anotacion_division_id = anot.id
        anot.transaccion_id = tx_perdon.id
        anot.transaccion_creada = True
        anot.cuenta_id = b_auto.id
    if tx_cierre is not None:
        tx_cierre.anotacion_division_id = anot.id
    anot.estado = ANOTACION_ANOTADO
    db.flush()
