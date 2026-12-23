"""
Alta, edición, archivo y reapertura de grupos de división de gastos (7.14 D1).

Los cambios de grupo o personas suben grupo.version en 1 y dejan un evento en el historial.
Los gastos y pases no cambian la versión del grupo. En D1 no se borra un grupo (llega en D2).
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models.division import (
    GRUPO_ACTIVO,
    GRUPO_ARCHIVADO,
    ROL_CARGA,
    ROL_DUENO,
    GrupoDivision,
    ParticipanteDivision,
)
from app.models.usuario import Moneda, Usuario
from app.services.division import errores
from app.services.division.anotar_cuentas import renombrar_grupo_en_finanzas
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.participantes import PERSONAS_MAXIMAS, limpiar_nombre


def _limpiar_nombre_grupo(nombre: str) -> str:
    limpio = " ".join((nombre or "").split())
    if not limpio:
        raise ErrorDivision(errores.FALTA_NOMBRE_GRUPO)
    return limpio


def crear_grupo(
    db: Session,
    usuario: Usuario,
    nombre: str,
    moneda: Moneda = Moneda.ARS,
    mi_nombre: Optional[str] = None,
    personas: Sequence[tuple[str, Decimal]] = (),
) -> tuple[GrupoDivision, ParticipanteDivision]:
    """Crea un grupo con el dueño primero y las demás personas en el orden recibido."""
    nombre_grupo = _limpiar_nombre_grupo(nombre)
    nombre_dueno_raw = mi_nombre if mi_nombre is not None else (usuario.nombre or "")
    nombre_dueno, clave_dueno = limpiar_nombre(nombre_dueno_raw)

    filas_personas: list[tuple[str, str, Decimal, str, Optional[object]]] = [
        (nombre_dueno, clave_dueno, Decimal("1.00"), ROL_DUENO, usuario.id)
    ]
    claves = {clave_dueno}
    for nombre_p, peso_p in personas:
        limpio_p, clave_p = limpiar_nombre(nombre_p)
        if clave_p in claves:
            raise ErrorDivision(errores.PERSONA_REPETIDA)
        claves.add(clave_p)
        filas_personas.append(
            (limpio_p, clave_p, Decimal(peso_p).quantize(CENTAVO), ROL_CARGA, None)
        )
    if len(filas_personas) > PERSONAS_MAXIMAS:
        raise ErrorDivision(errores.GRUPO_LLENO)

    grupo = GrupoDivision(dueno_id=usuario.id, nombre=nombre_grupo, moneda=moneda)
    db.add(grupo)
    db.flush()

    base = datetime.now(timezone.utc)
    participantes: list[ParticipanteDivision] = []
    for idx, (nom, clave, peso, rol, uid) in enumerate(filas_personas):
        participantes.append(
            ParticipanteDivision(
                grupo_id=grupo.id,
                usuario_id=uid,
                nombre=nom,
                clave_persona=clave,
                peso=peso,
                rol=rol,
                activo=True,
                fecha_creacion=base + timedelta(microseconds=idx),
            )
        )
    db.add_all(participantes)
    db.flush()
    anotar(
        db,
        grupo,
        participantes[0],
        "grupo_creado",
        "grupo",
        grupo.id,
        despues={"nombre": grupo.nombre, "moneda": grupo.moneda.value},
    )
    return grupo, participantes[0]


def cambiar_grupo(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    version: int,
    nombre: Optional[str] = None,
    moneda: Optional[Moneda] = None,
    aprueba_dueno: Optional[bool] = None,
    editan: Optional[str] = None,
    resuelven: Optional[str] = None,
) -> GrupoDivision:
    """Cambia nombre, moneda u opciones del grupo. Sin cambios reales, no sube versión."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)

    antes: dict[str, Any] = {}
    despues: dict[str, Any] = {}
    if nombre is not None:
        limpio = _limpiar_nombre_grupo(nombre)
        if limpio != grupo.nombre:
            antes["nombre"] = grupo.nombre
            despues["nombre"] = limpio
            grupo.nombre = limpio
    if moneda is not None and moneda != grupo.moneda:
        antes["moneda"] = grupo.moneda.value
        despues["moneda"] = moneda.value
        grupo.moneda = moneda
    if aprueba_dueno is not None and aprueba_dueno != grupo.aprueba_dueno:
        antes["aprueba_dueno"] = grupo.aprueba_dueno
        despues["aprueba_dueno"] = aprueba_dueno
        grupo.aprueba_dueno = aprueba_dueno
    if editan is not None and editan != grupo.editan:
        antes["editan"] = grupo.editan
        despues["editan"] = editan
        grupo.editan = editan
    if resuelven is not None and resuelven != grupo.resuelven:
        antes["resuelven"] = grupo.resuelven
        despues["resuelven"] = resuelven
        grupo.resuelven = resuelven

    if not despues:
        return grupo

    grupo.version += 1
    db.flush()
    if "nombre" in despues:
        renombrar_grupo_en_finanzas(db, grupo.id, antes["nombre"], despues["nombre"])
    anotar(
        db,
        grupo,
        quien,
        "grupo_cambiado",
        "grupo",
        grupo.id,
        antes=antes,
        despues=despues,
    )
    return grupo


def archivar_grupo(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    version: int,
) -> GrupoDivision:
    """Archiva el grupo (incluso con saldos sin saldar, P1). Si ya lo estaba, no hace nada."""
    if grupo.estado == GRUPO_ARCHIVADO:
        return grupo
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    grupo.estado = GRUPO_ARCHIVADO
    grupo.fecha_archivado = datetime.now(timezone.utc)
    grupo.version += 1
    db.flush()
    anotar(db, grupo, quien, "grupo_archivado", "grupo", grupo.id)
    return grupo


def reabrir_grupo(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    version: int,
) -> GrupoDivision:
    """Reabre un grupo archivado. Si ya estaba activo, no hace nada."""
    if grupo.estado == GRUPO_ACTIVO:
        return grupo
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    grupo.estado = GRUPO_ACTIVO
    grupo.fecha_archivado = None
    grupo.version += 1
    db.flush()
    anotar(db, grupo, quien, "grupo_reabierto", "grupo", grupo.id)
    return grupo
