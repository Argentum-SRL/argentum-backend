"""
Salir de un grupo, liberar un nombre ocupado, pasar el grupo y editar lo mío (7.14 D3 parte 2).

Todas las funciones hacen flush y nunca commit. Al salir con 'dejar' o al liberar, la deuda de
esa persona pasa a común y sus anotaciones del grupo quedan congeladas para que ningún cambio
posterior del grupo las toque.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_SIEMPRE,
    AVISOS_TODOS,
    ROL_CARGA,
    ROL_DUENO,
    GrupoDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.services.division import avisos, errores
from app.services.division.acceso import persona_del_grupo
from app.services.division.anotar_borrado import (
    congelar_lo_anotado,
    sacar_lo_anotado,
    tiene_anotado,
)
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar as anotar_evento
from app.services.division.participantes import limpiar_nombre
from app.utils.fecha import hoy_argentina

DEJAR = "dejar"
SACAR = "sacar"


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def salir_del_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    anotado: Optional[str] = None,
) -> None:
    """Saca al propio participante con cuenta del grupo (nunca al dueño), dejando o sacando."""
    if yo.rol == ROL_DUENO or yo.usuario_id == grupo.dueno_id:
        raise ErrorDivision(errores.DUENO_SIGUE)
    hay = tiene_anotado(db, grupo.id, yo.usuario_id)
    if hay and anotado not in (DEJAR, SACAR):
        raise ErrorDivision(errores.ANOTADO_FALTA, 409)
    if anotado == DEJAR and hay:
        congelar_lo_anotado(db, grupo.id, yo.usuario_id, hoy_argentina())
    else:
        sacar_lo_anotado(db, grupo.id, yo.usuario_id)

    yo.activo = False
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        yo,
        "persona_se_fue",
        "persona",
        yo.id,
        antes={"nombre": yo.nombre, "peso": _dec(yo.peso)},
    )
    avisos.avisar(db, grupo, yo, ev)


def liberar_persona(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    persona_id: UUID,
    version: int,
) -> ParticipanteDivision:
    """Desvincula cuenta y sesiones de una persona dejándola activa y libre; congela lo anotado."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    persona = persona_del_grupo(db, grupo.id, persona_id)
    if persona.id == yo.id or persona.rol == ROL_DUENO or persona.usuario_id == grupo.dueno_id:
        raise ErrorDivision(errores.DUENO_SIGUE)

    ahora = datetime.now(timezone.utc)
    sesiones = list(
        db.scalars(
            select(SesionInvitadoDivision).where(
                SesionInvitadoDivision.grupo_id == grupo.id,
                SesionInvitadoDivision.participante_id == persona.id,
                SesionInvitadoDivision.cerrada_en.is_(None),
            )
        ).all()
    )
    tiene_vivas = any(_utc(s.vence_en) > ahora for s in sesiones)
    if persona.usuario_id is None and not tiene_vivas:
        return persona

    ex_uid = persona.usuario_id
    if ex_uid is not None:
        congelar_lo_anotado(db, grupo.id, ex_uid, hoy_argentina())
    for sesion in sesiones:
        sesion.cerrada_en = ahora

    persona.usuario_id = None
    persona.alias_cobro = None
    persona.rol = ROL_CARGA
    persona.anotar = ANOTAR_SIEMPRE
    persona.avisos = AVISOS_TODOS
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        yo,
        "persona_liberada",
        "persona",
        persona.id,
        despues={"nombre": persona.nombre},
    )
    avisos.avisar(db, grupo, yo, ev, {"extra_realtime_uid": ex_uid})
    return persona


def pasar_grupo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    persona_id: UUID,
    version: int,
) -> GrupoDivision:
    """Transfiere el rol de dueño a otra persona activa con cuenta; el dueño anterior queda 'carga'."""
    if grupo.version != version:
        raise ErrorDivision(errores.GRUPO_CAMBIO, 409)
    destino = persona_del_grupo(db, grupo.id, persona_id)
    if destino.id == yo.id:
        return grupo
    if not destino.activo or destino.usuario_id is None:
        raise ErrorDivision(errores.SIN_CUENTA_PARA_GRUPO)

    grupo.dueno_id = destino.usuario_id
    yo.rol = ROL_CARGA
    destino.rol = ROL_DUENO
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        yo,
        "grupo_pasado",
        "grupo",
        grupo.id,
        antes={"dueno_id": str(yo.id), "nombre": yo.nombre},
        despues={"dueno_id": str(destino.id), "nombre": destino.nombre},
    )
    avisos.avisar(db, grupo, yo, ev, {"destino_id": destino.id})
    return grupo


def actualizar_yo(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    *,
    nombre: Optional[str] = None,
    alias_cobro: Optional[str] = None,
    alias_vino: bool = False,
    avisos_pref: Optional[str] = None,
) -> ParticipanteDivision:
    """Actualiza nombre (con persona_cambiada y versión +1), alias de cobro y/o avisos propios."""
    if alias_vino:
        yo.alias_cobro = " ".join((alias_cobro or "").split()) or None
    if avisos_pref is not None:
        yo.avisos = avisos_pref

    ev = None
    if nombre is not None:
        nuevo_nombre, nueva_clave = limpiar_nombre(nombre)
        duplicada = db.scalar(
            select(ParticipanteDivision.id).where(
                ParticipanteDivision.grupo_id == grupo.id,
                ParticipanteDivision.clave_persona == nueva_clave,
                ParticipanteDivision.id != yo.id,
            )
        )
        if duplicada is not None:
            raise ErrorDivision(errores.PERSONA_REPETIDA)
        if nuevo_nombre != yo.nombre:
            antes = {"nombre": yo.nombre, "peso": _dec(yo.peso), "rol": yo.rol}
            yo.nombre = nuevo_nombre
            yo.clave_persona = nueva_clave
            grupo.version += 1
            db.flush()
            ev = anotar_evento(
                db,
                grupo,
                yo,
                "persona_cambiada",
                "persona",
                yo.id,
                antes=antes,
                despues={"nombre": yo.nombre, "peso": _dec(yo.peso), "rol": yo.rol},
            )

    db.flush()
    if ev is not None:
        avisos.avisar(db, grupo, yo, ev)
    return yo
