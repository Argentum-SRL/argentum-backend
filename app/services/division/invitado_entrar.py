"""
Entrada, salida y migración a cuenta de invitados sin cuenta en división (7.14 D3 parte 3).

- ver_link_invitado: vista previa mínima (nombre del grupo, rol y, si es de cargar, personas libres).
- entrar_invitado: verifica Turnstile fuera del bloqueo, valida link y crea sesión de invitado.
- salir_invitado: cierra la sesión manteniendo a la persona en el grupo con su nombre libre.
- pasar_a_mi_cuenta: vincula la persona del invitado a una cuenta de Argentum, resincroniza
  sus cuentas y cierra sus sesiones de invitado.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import secrets
from typing import Any, Callable, Optional
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTAR_SIEMPRE,
    GRUPO_ARCHIVADO,
    GRUPO_BORRADO,
    ROL_CARGA,
    ROL_MIRA,
    GrupoDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.models.usuario import Usuario
from app.services import turnstile_service
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_del_grupo
from app.services.division import avisos, errores
from app.services.division.acceso import (
    persona_del_grupo,
    personas_con_acceso,
    tiene_sesion_viva,
)
from app.services.division.anotar_resincronizar import resincronizar_persona
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar as anotar_evento
from app.services.division.invitaciones import invitacion_por_token
from app.services.division.invitado_acceso import (
    DURACION_SESION_DIAS,
    buscar_sesion_valida,
    hash_token_sesion,
)
from app.services.division.participantes import (
    PERSONAS_MAXIMAS,
    _siguiente_fecha_persona,
    limpiar_nombre,
    personas_del_grupo,
)
from app.services.division.unirse import _me_saco_el_dueno

MAX_SESIONES_VIVAS = 200


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _dec(valor: Decimal) -> str:
    return str(Decimal(valor).quantize(CENTAVO))


def ver_link_invitado(db: Session, token: str) -> dict[str, Any]:
    """Vista previa pública del link: nombre del grupo, rol y personas libres si es de cargar."""
    inv, grupo = invitacion_por_token(db, token)
    libres: list[dict[str, Any]] = []
    if inv.rol == ROL_CARGA:
        ocupados = personas_con_acceso(db, grupo.id)
        libres = [
            {"id": p.id, "nombre": p.nombre}
            for p in personas_del_grupo(db, grupo.id)
            if p.activo and not p.es_pozo and p.id not in ocupados
        ]
    return {
        "nombre_grupo": grupo.nombre,
        "rol": inv.rol,
        "personas_libres": libres,
    }


def _resolver_participante_carga(
    db: Session,
    grupo: GrupoDivision,
    participante_id: Optional[UUID],
    nombre: Optional[str],
) -> ParticipanteDivision:
    """Elige una persona libre existente o crea/reactiva una nueva con las reglas de unirse."""
    if (participante_id is None) == (nombre is None):
        raise ErrorDivision(errores.ELEGI_NOMBRE, 400)

    if participante_id is not None:
        persona = persona_del_grupo(db, grupo.id, participante_id)
        if not persona.activo or persona.es_pozo or persona.usuario_id is not None:
            raise ErrorDivision(errores.NOMBRE_OCUPADO, 409)
        if tiene_sesion_viva(db, persona):
            raise ErrorDivision(errores.NOMBRE_EN_USO, 409)
        persona.alias_cobro = None
        return persona

    limpio, clave = limpiar_nombre(nombre or "")
    personas = personas_del_grupo(db, grupo.id)
    existente = next((p for p in personas if p.clave_persona == clave), None)
    if existente is not None and existente.activo:
        raise ErrorDivision(errores.PERSONA_REPETIDA)
    if sum(1 for p in personas if p.activo) >= PERSONAS_MAXIMAS:
        raise ErrorDivision(errores.GRUPO_LLENO)
    if existente is not None:
        if existente.usuario_id is not None:
            raise ErrorDivision(errores.NOMBRE_OCUPADO, 409)
        if tiene_sesion_viva(db, existente):
            raise ErrorDivision(errores.NOMBRE_EN_USO, 409)
        existente.activo = True
        existente.nombre = limpio
        existente.alias_cobro = None
        return existente

    nueva = ParticipanteDivision(
        grupo_id=grupo.id,
        usuario_id=None,
        nombre=limpio,
        clave_persona=clave,
        peso=Decimal("1.00"),
        rol=ROL_CARGA,
        activo=True,
        fecha_creacion=_siguiente_fecha_persona(personas),
    )
    db.add(nueva)
    db.flush()
    return nueva


def entrar_invitado(
    db: Session,
    token: str,
    turnstile_token: str,
    ip: Optional[str],
    *,
    cookie_de_grupo: Callable[[UUID], Optional[str]],
    participante_id: Optional[UUID] = None,
    nombre: Optional[str] = None,
) -> tuple[GrupoDivision, SesionInvitadoDivision, Optional[ParticipanteDivision], Optional[str]]:
    """
    Abre una sesión de invitado desde un link vigente.
    Devuelve (grupo, sesion, yo, token_nuevo); token_nuevo es None si reutilizó la sesión viva.
    """
    # Turnstile siempre fuera de cualquier transacción con bloqueo.
    if not turnstile_service.verificar_turnstile_token(turnstile_token, ip):
        raise ErrorDivision(errores.NO_VERIFICADO, 400)

    inv, grupo_ref = invitacion_por_token(db, token)
    grupo = db.scalar(
        select(GrupoDivision)
        .where(GrupoDivision.id == grupo_ref.id, GrupoDivision.estado != GRUPO_BORRADO)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    db.refresh(inv)
    ahora = datetime.now(timezone.utc)
    if (
        grupo is None
        or inv.revocada_en is not None
        or _utc(inv.vence_en) <= ahora
    ):
        raise ErrorDivision(errores.LINK_NO_SIRVE, 404)
    bloquear_tarjetas_del_grupo(db, grupo.id)

    # Si ya trae cookie válida de este grupo, reutiliza salvo mejora de mirar -> cargar.
    actual = buscar_sesion_valida(db, grupo.id, cookie_de_grupo(grupo.id))
    if actual is not None:
        ses_act, _gr_act, yo_act = actual
        if not (ses_act.rol == ROL_MIRA and inv.rol == ROL_CARGA):
            return grupo, ses_act, yo_act, None
        ses_act.cerrada_en = ahora
        db.flush()

    if grupo.estado == GRUPO_ARCHIVADO and inv.rol == ROL_CARGA:
        raise ErrorDivision(errores.GRUPO_CERRADO, 409)

    vencimientos = db.scalars(
        select(SesionInvitadoDivision.vence_en).where(
            SesionInvitadoDivision.grupo_id == grupo.id,
            SesionInvitadoDivision.cerrada_en.is_(None),
        )
    ).all()
    if sum(1 for v in vencimientos if _utc(v) > ahora) >= MAX_SESIONES_VIVAS:
        raise ErrorDivision(errores.DEMASIADAS_ENTRADAS, 409)

    if inv.rol == ROL_MIRA:
        if participante_id is not None or nombre is not None:
            raise ErrorDivision(errores.LINK_SOLO_MIRA, 403)
        token_sesion = secrets.token_urlsafe(32)
        sesion = SesionInvitadoDivision(
            grupo_id=grupo.id,
            invitacion_id=inv.id,
            participante_id=None,
            token_hmac=hash_token_sesion(token_sesion),
            rol=ROL_MIRA,
            vence_en=ahora + timedelta(days=DURACION_SESION_DIAS),
        )
        db.add(sesion)
        inv.usos += 1
        db.flush()
        return grupo, sesion, None, token_sesion

    persona = _resolver_participante_carga(db, grupo, participante_id, nombre)
    token_sesion = secrets.token_urlsafe(32)
    sesion = SesionInvitadoDivision(
        grupo_id=grupo.id,
        invitacion_id=inv.id,
        participante_id=persona.id,
        token_hmac=hash_token_sesion(token_sesion),
        rol=ROL_CARGA,
        vence_en=ahora + timedelta(days=DURACION_SESION_DIAS),
    )
    db.add(sesion)
    inv.usos += 1
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        persona,
        "persona_entro",
        "persona",
        persona.id,
        despues={"nombre": persona.nombre, "peso": _dec(persona.peso)},
    )
    avisos.avisar(db, grupo, persona, ev)
    return grupo, sesion, persona, token_sesion


def salir_invitado(db: Session, sesion: SesionInvitadoDivision) -> None:
    """Cierra la sesión de invitado y borra el alias; la persona sigue con su nombre libre."""
    sesion.cerrada_en = datetime.now(timezone.utc)
    if sesion.participante_id is not None:
        persona = db.get(ParticipanteDivision, sesion.participante_id)
        if persona is not None:
            persona.alias_cobro = None
    db.flush()


def pasar_a_mi_cuenta(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    usuario: Usuario,
    *,
    anotar: Optional[str] = None,
) -> ParticipanteDivision:
    """Vincula la persona del invitado a la cuenta de Argentum y cierra sus sesiones."""
    ya = db.scalar(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id == usuario.id,
        )
    )
    if ya is not None:
        if not ya.activo:
            if _me_saco_el_dueno(db, grupo.id, ya.id):
                raise ErrorDivision(errores.TE_SACARON, 403)
            raise ErrorDivision(errores.YA_ESTUVISTE, 409)
        raise ErrorDivision(errores.YA_ESTAS, 409)

    yo.usuario_id = usuario.id
    yo.anotar = anotar if anotar is not None else ANOTAR_SIEMPRE
    ahora = datetime.now(timezone.utc)
    db.execute(
        update(SesionInvitadoDivision)
        .where(
            SesionInvitadoDivision.grupo_id == grupo.id,
            SesionInvitadoDivision.participante_id == yo.id,
            SesionInvitadoDivision.cerrada_en.is_(None),
        )
        .values(cerrada_en=ahora),
        execution_options={"synchronize_session": False},
    )
    grupo.version += 1
    db.flush()
    ev = anotar_evento(
        db,
        grupo,
        yo,
        "persona_entro",
        "persona",
        yo.id,
        despues={"nombre": yo.nombre, "peso": _dec(yo.peso)},
    )
    resincronizar_persona(db, grupo, yo)
    avisos.avisar(db, grupo, yo, ev)
    return yo
