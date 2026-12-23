"""
Personas de un grupo de división de gastos (7.14 D1).

Ordenadas siempre por (fecha_creacion, id), que es el orden que recibe el motor para repartir
centavos. Sumar, cambiar o sacar una persona sube la versión del grupo y deja evento.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.division import (
    ROL_CARGA,
    ROL_DUENO,
    ConsumoItemDivision,
    EventoDivision,
    GastoDivision,
    GrupoDivision,
    InvitacionDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
    PaseDivision,
    SesionInvitadoDivision,
)
from app.services.division import errores
from app.services.division.acceso import persona_del_grupo
from app.services.division.anotar_borrado import congelar_lo_anotado
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.utils.fecha import hoy_argentina
from app.utils.nombres import clave_de_persona

PERSONAS_MAXIMAS = 50


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def limpiar_nombre(nombre: str) -> tuple[str, str]:
    """Junta espacios y arma la clave normalizada; falla si queda vacío."""
    limpio = " ".join((nombre or "").split())
    clave = clave_de_persona(limpio)
    if not clave:
        raise ErrorDivision(errores.FALTA_NOMBRE)
    return limpio, clave


def personas_del_grupo(db: Session, grupo_id: UUID) -> list[ParticipanteDivision]:
    """Todas las personas del grupo (activas e inactivas), en el orden que recibe el motor."""
    return list(
        db.scalars(
            select(ParticipanteDivision)
            .where(ParticipanteDivision.grupo_id == grupo_id)
            .order_by(ParticipanteDivision.fecha_creacion, ParticipanteDivision.id)
        ).all()
    )


def _siguiente_fecha_persona(personas: list[ParticipanteDivision]) -> datetime:
    """Fecha estrictamente posterior a todas las existentes en el grupo."""
    ahora = datetime.now(timezone.utc)
    if not personas:
        return ahora
    ultima = max(p.fecha_creacion for p in personas)
    if ultima.tzinfo is None:
        ultima = ultima.replace(tzinfo=timezone.utc)
    if ahora <= ultima:
        ahora = ultima + timedelta(microseconds=1)
    return ahora


def sumar_persona(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    nombre: str,
    peso: Decimal = Decimal("1"),
) -> ParticipanteDivision:
    """Suma una persona al grupo o reactiva a alguien que se había ido con esa misma clave."""
    limpio, clave = limpiar_nombre(nombre)
    personas = personas_del_grupo(db, grupo.id)
    existente = next((p for p in personas if p.clave_persona == clave), None)
    if existente is not None and existente.activo:
        raise ErrorDivision(errores.PERSONA_REPETIDA)
    activas = sum(1 for p in personas if p.activo)
    if activas >= PERSONAS_MAXIMAS:
        raise ErrorDivision(errores.GRUPO_LLENO)

    peso_q = Decimal(peso).quantize(CENTAVO)
    if existente is not None:
        if existente.usuario_id is not None and quien.rol != ROL_DUENO:
            raise ErrorDivision(errores.SOLO_DUENO, 403)
        antes = {"nombre": existente.nombre, "peso": _dec(existente.peso)}
        existente.activo = True
        existente.nombre = limpio
        existente.peso = peso_q
        grupo.version += 1
        db.flush()
        anotar(
            db,
            grupo,
            quien,
            "persona_vuelta",
            "persona",
            existente.id,
            antes=antes,
            despues={"nombre": existente.nombre, "peso": _dec(existente.peso)},
        )
        return existente

    nueva = ParticipanteDivision(
        grupo_id=grupo.id,
        nombre=limpio,
        clave_persona=clave,
        peso=peso_q,
        rol=ROL_CARGA,
        activo=True,
        fecha_creacion=_siguiente_fecha_persona(personas),
    )
    db.add(nueva)
    grupo.version += 1
    db.flush()
    anotar(
        db,
        grupo,
        quien,
        "persona_sumada",
        "persona",
        nueva.id,
        despues={"nombre": nueva.nombre, "peso": _dec(nueva.peso)},
    )
    return nueva


def cambiar_persona(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    persona_id: UUID,
    version: int,
    nombre: Optional[str] = None,
    peso: Optional[Decimal] = None,
    rol: Optional[str] = None,
) -> ParticipanteDivision:
    """Cambia nombre, peso y/o rol de una persona. El peso nuevo aplica solo a gastos futuros."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    persona = persona_del_grupo(db, grupo.id, persona_id)

    nuevo_rol = persona.rol
    if rol is not None:
        if persona.rol == ROL_DUENO or persona.usuario_id == grupo.dueno_id:
            raise ErrorDivision(errores.DUENO_SIGUE)
        nuevo_rol = rol

    nuevo_nombre = persona.nombre
    nueva_clave = persona.clave_persona
    if nombre is not None:
        nuevo_nombre, nueva_clave = limpiar_nombre(nombre)
        duplicada = db.scalar(
            select(ParticipanteDivision.id).where(
                ParticipanteDivision.grupo_id == grupo.id,
                ParticipanteDivision.clave_persona == nueva_clave,
                ParticipanteDivision.id != persona.id,
            )
        )
        if duplicada is not None:
            raise ErrorDivision(errores.PERSONA_REPETIDA)

    nuevo_peso = Decimal(persona.peso).quantize(CENTAVO)
    if peso is not None:
        nuevo_peso = Decimal(peso).quantize(CENTAVO)

    if (
        nuevo_nombre == persona.nombre
        and nuevo_peso == Decimal(persona.peso).quantize(CENTAVO)
        and nuevo_rol == persona.rol
    ):
        return persona

    antes = {"nombre": persona.nombre, "peso": _dec(persona.peso), "rol": persona.rol}
    persona.nombre = nuevo_nombre
    persona.clave_persona = nueva_clave
    persona.peso = nuevo_peso
    persona.rol = nuevo_rol
    grupo.version += 1
    db.flush()
    anotar(
        db,
        grupo,
        quien,
        "persona_cambiada",
        "persona",
        persona.id,
        antes=antes,
        despues={"nombre": persona.nombre, "peso": _dec(persona.peso), "rol": persona.rol},
    )
    return persona


def _tiene_referencias(db: Session, grupo_id: UUID, persona_id: UUID) -> bool:
    """True si la persona aparece en algún gasto (aun eliminado), pase, sesión, link o evento."""
    gastos_del_grupo = select(GastoDivision.id).where(GastoDivision.grupo_id == grupo_id)
    consultas = (
        select(GastoDivision.id).where(
            (GastoDivision.cargado_por_id == persona_id)
            | (GastoDivision.borrado_por_id == persona_id)
            | (GastoDivision.duda_por_id == persona_id)
        ),
        select(PagadorGastoDivision.gasto_id).where(
            PagadorGastoDivision.participante_id == persona_id,
            PagadorGastoDivision.gasto_id.in_(gastos_del_grupo),
        ),
        select(ParteGastoDivision.gasto_id).where(
            ParteGastoDivision.participante_id == persona_id,
            ParteGastoDivision.gasto_id.in_(gastos_del_grupo),
        ),
        select(ConsumoItemDivision.item_id).where(
            ConsumoItemDivision.participante_id == persona_id
        ),
        select(PaseDivision.id).where(
            (PaseDivision.de_id == persona_id)
            | (PaseDivision.a_id == persona_id)
            | (PaseDivision.cargado_por_id == persona_id)
            | (PaseDivision.borrado_por_id == persona_id)
        ),
        select(InvitacionDivision.id).where(InvitacionDivision.creada_por_id == persona_id),
        select(SesionInvitadoDivision.id).where(
            SesionInvitadoDivision.participante_id == persona_id
        ),
        select(EventoDivision.id).where(EventoDivision.participante_id == persona_id),
    )
    return any(db.scalar(q.limit(1)) is not None for q in consultas)


def sacar_persona(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    persona_id: UUID,
    version: int,
) -> None:
    """Saca a una persona del grupo: la borra si no tiene historia; si no, la marca inactiva."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    persona = persona_del_grupo(db, grupo.id, persona_id)
    if persona.rol == ROL_DUENO or persona.usuario_id == grupo.dueno_id:
        raise ErrorDivision(errores.DUENO_SIGUE)
    if not persona.activo:
        return

    antes = {"nombre": persona.nombre, "peso": _dec(persona.peso)}
    pid = persona.id
    ahora = datetime.now(timezone.utc)
    db.execute(
        update(SesionInvitadoDivision)
        .where(
            SesionInvitadoDivision.grupo_id == grupo.id,
            SesionInvitadoDivision.participante_id == pid,
            SesionInvitadoDivision.cerrada_en.is_(None),
        )
        .values(cerrada_en=ahora),
        execution_options={"synchronize_session": False},
    )
    if persona.usuario_id is not None:
        congelar_lo_anotado(db, grupo.id, persona.usuario_id, hoy_argentina())
        persona.activo = False
    elif _tiene_referencias(db, grupo.id, pid):
        persona.activo = False
    else:
        db.delete(persona)
    grupo.version += 1
    db.flush()
    anotar(db, grupo, quien, "persona_sacada", "persona", pid, antes=antes)
