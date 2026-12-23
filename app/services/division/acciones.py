"""
Acciones completas sobre un grupo de división (7.14 D3): cambio del grupo + sincronización de
cuentas, con grupo y yo ya resueltos.

El router de división llama estas funciones (y la parte 3 las reutiliza para invitados sin
cuenta, donde yo.usuario_id es None). Todas hacen flush y nunca commit.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    PASE_CONFIRMADO,
    PASE_PERDON,
    PASE_RECHAZADO,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.acceso import pase_del_grupo, persona_del_grupo
from app.services.division.anotar_gastos import SIN_CAMBIO, sincronizar_gasto
from app.services.division.anotar_pases import fecha_de_transaccion_pase, sincronizar_pase
from app.services.division.borrar import borrar_grupo
from app.services.division.errores import ErrorDivision
from app.services.division.estados import aprobar_gasto, objetar_gasto, resolver_gasto
from app.services.division.gastos import (
    DatosGasto,
    cambiar_gasto,
    categoria_del_gasto,
    crear_gasto,
    eliminar_gasto,
    restaurar_gasto,
)
from app.services.division.grupos import archivar_grupo, cambiar_grupo, reabrir_grupo
from app.services.division.participantes import cambiar_persona, sacar_persona, sumar_persona
from app.services.division.pases_hechos import (
    confirmar_pase,
    crear_pase,
    eliminar_pase,
    rechazar_pase,
    restaurar_pase,
)
from app.services.division.perdones import crear_perdon
from app.services.division.reintegros import cargar_reintegro, quitar_reintegro


def accion_editar_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    version: int,
    *,
    nombre: Optional[str] = None,
    moneda: Optional[Moneda] = None,
    aprueba_dueno: Optional[bool] = None,
) -> GrupoDivision:
    return cambiar_grupo(
        db, grupo, yo, version, nombre=nombre, moneda=moneda, aprueba_dueno=aprueba_dueno
    )


def accion_archivar_grupo(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, version: int
) -> GrupoDivision:
    return archivar_grupo(db, grupo, yo, version)


def accion_reabrir_grupo(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, version: int
) -> GrupoDivision:
    return reabrir_grupo(db, grupo, yo, version)


def accion_borrar_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    version: int,
    anotado: Optional[str] = None,
) -> None:
    borrar_grupo(db, grupo, yo, version, anotado)


def accion_sumar_persona(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, nombre: str, peso: Decimal
) -> ParticipanteDivision:
    return sumar_persona(db, grupo, yo, nombre, peso)


def accion_editar_persona(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    persona_id: UUID,
    version: int,
    *,
    nombre: Optional[str] = None,
    peso: Optional[Decimal] = None,
    rol: Optional[str] = None,
) -> ParticipanteDivision:
    return cambiar_persona(db, grupo, yo, persona_id, version, nombre=nombre, peso=peso, rol=rol)


def accion_sacar_persona(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, persona_id: UUID, version: int
) -> None:
    sacar_persona(db, grupo, yo, persona_id, version)


def accion_crear_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    datos: DatosGasto,
    *,
    mi_pago: Any = None,
    mis_pagos: Any = None,
    resto_sin_anotar: bool = False,
    anotar: Optional[bool] = None,
) -> GastoDivision:
    gasto = crear_gasto(db, grupo, yo, datos)
    mp = mi_pago if mi_pago is not None else SIN_CAMBIO
    mps = mis_pagos if mis_pagos is not None else SIN_CAMBIO
    anot_val = anotar if anotar is not None else SIN_CAMBIO
    sincronizar_gasto(
        db, grupo, gasto, mi_pago=mp, mis_pagos=mps, resto_sin_anotar=resto_sin_anotar,
        usuario_pago_id=yo.usuario_id, anotar=anot_val,
    )
    return gasto


def accion_editar_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    datos: DatosGasto,
    *,
    mi_pago: Any = SIN_CAMBIO,
    mis_pagos: Any = SIN_CAMBIO,
    resto_sin_anotar: bool = False,
    anotar: Any = SIN_CAMBIO,
    mi_pago_vino: bool = False,
    anotar_vino: bool = False,
) -> GastoDivision:
    categoria_antes = categoria_del_gasto(db, grupo, gasto_id)
    gasto = cambiar_gasto(db, grupo, yo, gasto_id, version, datos)
    if gasto.version != version or mi_pago_vino or anotar_vino:
        sincronizar_gasto(
            db, grupo, gasto, mi_pago=mi_pago, mis_pagos=mis_pagos,
            resto_sin_anotar=resto_sin_anotar, usuario_pago_id=yo.usuario_id,
            categoria_antes=categoria_antes, anotar=anotar,
        )
    return gasto


def accion_eliminar_gasto(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    gasto = eliminar_gasto(db, grupo, yo, gasto_id, version)
    sincronizar_gasto(db, grupo, gasto, usuario_pago_id=yo.usuario_id)
    return gasto


def accion_restaurar_gasto(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    gasto = restaurar_gasto(db, grupo, yo, gasto_id, version)
    sincronizar_gasto(db, grupo, gasto, usuario_pago_id=yo.usuario_id, al_restaurar=True)
    return gasto


def accion_objetar_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    motivo: Optional[str] = None,
) -> GastoDivision:
    gasto = objetar_gasto(db, grupo, yo, gasto_id, version, motivo=motivo)
    sincronizar_gasto(db, grupo, gasto, usuario_pago_id=yo.usuario_id)
    return gasto


def accion_resolver_gasto(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    como: str,
) -> GastoDivision:
    gasto = resolver_gasto(db, grupo, yo, gasto_id, version, como)
    sincronizar_gasto(
        db, grupo, gasto, usuario_pago_id=yo.usuario_id, al_restaurar=(como == "queda")
    )
    return gasto


def accion_aprobar_gasto(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    gasto, cambio = aprobar_gasto(db, grupo, yo, gasto_id, version)
    if cambio:
        sincronizar_gasto(db, grupo, gasto, usuario_pago_id=yo.usuario_id, al_restaurar=True)
    return gasto


def accion_cargar_reintegro(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    monto: Decimal,
    *,
    repartido: bool = False,
    fecha: Optional[date] = None,
    participante_id: Optional[UUID] = None,
    transaccion_id: Optional[UUID] = None,
) -> GastoDivision:
    return cargar_reintegro(
        db, grupo, yo, gasto_id, version, monto, repartido=repartido, fecha=fecha,
        participante_id=participante_id, transaccion_id=transaccion_id,
    )


def accion_quitar_reintegro(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    return quitar_reintegro(db, grupo, yo, gasto_id, version)


def accion_crear_pase(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    de_id: UUID,
    a_id: UUID,
    monto: Decimal,
    moneda: Optional[Moneda] = None,
    fecha: Optional[date] = None,
    *,
    cuenta_id: Optional[UUID] = None,
    transaccion_id: Optional[UUID] = None,
    parte_de_transaccion: bool = False,
) -> PaseDivision:
    fecha_pase = fecha
    if fecha_pase is None and transaccion_id is not None and yo.usuario_id is not None:
        fecha_pase = fecha_de_transaccion_pase(db, yo.usuario_id, transaccion_id)
    pase = crear_pase(db, grupo, yo, de_id, a_id, monto, moneda, fecha_pase)
    sincronizar_pase(
        db, grupo, pase, cuenta_id=cuenta_id, transaccion_id=transaccion_id,
        parte_de_transaccion=parte_de_transaccion, usuario_pago_id=yo.usuario_id,
    )
    return pase


def accion_crear_perdon(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    de_id: UUID,
    a_id: UUID,
    monto: Optional[Decimal] = None,
    moneda: Optional[Moneda] = None,
    fecha: Optional[date] = None,
    *,
    familiar: bool = False,
) -> PaseDivision:
    pase = crear_perdon(db, grupo, yo, de_id, a_id, monto, moneda, fecha)
    sincronizar_pase(db, grupo, pase, usuario_pago_id=yo.usuario_id, familiar=familiar)
    return pase


def accion_eliminar_pase(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, pase_id: UUID
) -> PaseDivision:
    pase = eliminar_pase(db, grupo, yo, pase_id)
    sincronizar_pase(db, grupo, pase, usuario_pago_id=yo.usuario_id, conservar_datos=True)
    return pase


def accion_restaurar_pase(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, pase_id: UUID
) -> PaseDivision:
    pase = restaurar_pase(db, grupo, yo, pase_id)
    sincronizar_pase(
        db, grupo, pase, usuario_pago_id=yo.usuario_id, conservar_datos=True, al_restaurar=True
    )
    return pase


def accion_confirmar_pase(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    pase_id: UUID,
    *,
    cuenta_id: Optional[UUID] = None,
    transaccion_id: Optional[UUID] = None,
    parte_de_transaccion: bool = False,
) -> PaseDivision:
    pase, estado_antes = confirmar_pase(db, grupo, yo, pase_id)
    vino_cuenta = cuenta_id is not None or transaccion_id is not None
    a = persona_del_grupo(db, grupo.id, pase.a_id)
    if estado_antes == PASE_CONFIRMADO:
        if vino_cuenta:
            sincronizar_pase(
                db, grupo, pase, cuenta_id=cuenta_id, transaccion_id=transaccion_id,
                parte_de_transaccion=parte_de_transaccion, usuario_pago_id=yo.usuario_id,
                solo_usuario_id=yo.usuario_id,
            )
        return pase
    if estado_antes == PASE_RECHAZADO:
        de = persona_del_grupo(db, grupo.id, pase.de_id)
        if de.usuario_id is not None:
            sincronizar_pase(
                db, grupo, pase, usuario_pago_id=yo.usuario_id,
                conservar_datos=True, al_restaurar=True, solo_usuario_id=de.usuario_id,
            )
        if a.usuario_id is not None or vino_cuenta:
            objetivo = a.usuario_id if a.usuario_id is not None else yo.usuario_id
            sincronizar_pase(
                db, grupo, pase, cuenta_id=cuenta_id, transaccion_id=transaccion_id,
                parte_de_transaccion=parte_de_transaccion, usuario_pago_id=yo.usuario_id,
                conservar_datos=not vino_cuenta, al_restaurar=not vino_cuenta,
                solo_usuario_id=objetivo,
            )
        return pase
    if a.usuario_id is not None or vino_cuenta:
        objetivo = a.usuario_id if a.usuario_id is not None else yo.usuario_id
        sincronizar_pase(
            db, grupo, pase, cuenta_id=cuenta_id, transaccion_id=transaccion_id,
            parte_de_transaccion=parte_de_transaccion, usuario_pago_id=yo.usuario_id,
            conservar_datos=not vino_cuenta, solo_usuario_id=objetivo,
        )
    return pase


def accion_rechazar_pase(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, pase_id: UUID
) -> PaseDivision:
    pase, cambio = rechazar_pase(db, grupo, yo, pase_id)
    if cambio:
        sincronizar_pase(db, grupo, pase, usuario_pago_id=yo.usuario_id, conservar_datos=True)
    return pase


def accion_mi_anotacion_pase(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    pase_id: UUID,
    *,
    cuenta_id: Optional[UUID] = None,
    transaccion_id: Optional[UUID] = None,
    parte_de_transaccion: bool = False,
) -> PaseDivision:
    pase = pase_del_grupo(db, grupo.id, pase_id)
    if pase.borrado_en is not None:
        raise ErrorDivision(errores.NO_EXISTE_PASE, 404)
    if pase.tipo == PASE_PERDON:
        raise ErrorDivision(errores.ES_PERDON, 400)
    if yo.id not in (pase.de_id, pase.a_id):
        raise ErrorDivision(errores.PASE_AJENO, 400)
    if pase.estado == PASE_RECHAZADO:
        raise ErrorDivision(errores.GASTO_NO_CUENTA, 409)
    if yo.usuario_id is not None:
        sincronizar_pase(
            db, grupo, pase, cuenta_id=cuenta_id, transaccion_id=transaccion_id,
            parte_de_transaccion=parte_de_transaccion, usuario_pago_id=yo.usuario_id,
            conservar_datos=False, solo_usuario_id=yo.usuario_id,
        )
    return pase
