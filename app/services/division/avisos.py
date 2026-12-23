"""
Avisos de la campanita y eventos de actualización para grupos compartidos (7.14 D3 parte 2).

Solo campanita (canal_whatsapp=False y canal_email=False siempre), todo con commit=False.
Nunca avisa a quien hizo la acción; avisa solo a participantes activos con cuenta (y a quien
acaban de sacar en N27). Los eventos en tiempo real salen incluso con avisos en 'nunca'.
Un aviso que falla nunca frena la acción de la otra persona.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.politica_notificaciones import usuarios_con_aviso_apagado
from app.models.division import (
    AVISOS_MIOS,
    AVISOS_NUNCA,
    PASE_AVISADO,
    ROL_DUENO,
    EventoDivision,
    GrupoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.notificacion import NivelNotificacion, Notificacion, TipoNotificacion
from app.services.evento_service import emitir_evento_actualizacion
from app.services.notificacion_service import crear_notificacion
from app.services.textos_avisos_web import (
    texto_division_falta_pago,
    texto_division_gasto_en_duda,
    texto_division_gasto_pendiente,
    texto_division_grupo_borrado,
    texto_division_grupo_pasado,
    texto_division_novedades,
    texto_division_pase_avisado,
    texto_division_pase_rechazado,
    texto_division_persona_entro,
    texto_division_persona_sacada,
)
from app.utils.texto import limpiar_mensaje_web

logger = logging.getLogger(__name__)
ENTIDAD_TIPO = "grupo_division"


def deep_link_grupo(grupo_id: UUID) -> str:
    """Armado único del enlace interno a un grupo de división."""
    return f"/grupos/{grupo_id}"


def ultimo_evento(db: Session, grupo_id: UUID) -> Optional[EventoDivision]:
    """Último evento registrado en el grupo (None si no hay ninguno)."""
    return db.scalar(
        select(EventoDivision)
        .where(EventoDivision.grupo_id == grupo_id)
        .order_by(EventoDivision.fecha_creacion.desc(), EventoDivision.id.desc())
        .limit(1)
    )


def ultimo_evento_id(db: Session, grupo_id: UUID) -> Optional[UUID]:
    """ID del último evento del grupo para detectar si una acción registró uno nuevo."""
    ev = ultimo_evento(db, grupo_id)
    return ev.id if ev is not None else None


def avisar_si_nuevo(
    db: Session,
    grupo: GrupoDivision,
    yo: Optional[ParticipanteDivision],
    ev_antes: Optional[UUID],
    ctx: Optional[dict[str, Any]] = None,
) -> None:
    """Llama a avisar si el grupo registró un evento nuevo desde ev_antes."""
    ev = ultimo_evento(db, grupo.id)
    if ev is not None and ev.id != ev_antes:
        avisar(db, grupo, yo, ev, ctx)


def _extraer_ids_foto(datos: Optional[dict[str, Any]]) -> set[UUID]:
    """Extrae IDs de participantes presentes en una foto de gasto, pase o reintegro."""
    ids: set[UUID] = set()
    if not isinstance(datos, dict):
        return ids
    for clave in ("pagadores", "partes"):
        lista = datos.get(clave)
        if isinstance(lista, list):
            for item in lista:
                if isinstance(item, dict) and item.get("id"):
                    ids.add(UUID(str(item["id"])))
    for clave in ("de", "a", "quien"):
        obj = datos.get(clave)
        if isinstance(obj, dict) and obj.get("id"):
            ids.add(UUID(str(obj["id"])))
    return ids


def _tocados_evento(
    db: Session, evento: EventoDivision, ctx: dict[str, Any]
) -> set[UUID]:
    """Participantes tocados por el evento (para filtrar avisos='mios' en N28)."""
    tocados: set[UUID] = set(ctx.get("tocados") or ())
    tocados.update(_extraer_ids_foto(evento.antes))
    tocados.update(_extraer_ids_foto(evento.despues))
    if evento.entidad == "persona" and evento.entidad_id is not None:
        tocados.add(evento.entidad_id)
    if evento.entidad == "gasto" and evento.entidad_id is not None:
        pags = db.scalars(
            select(PagadorGastoDivision.participante_id).where(
                PagadorGastoDivision.gasto_id == evento.entidad_id
            )
        ).all()
        pars = db.scalars(
            select(ParteGastoDivision.participante_id).where(
                ParteGastoDivision.gasto_id == evento.entidad_id
            )
        ).all()
        tocados.update(pags)
        tocados.update(pars)
    return tocados


def _desc_gasto(evento: EventoDivision, ctx: dict[str, Any]) -> str:
    if ctx.get("gasto_desc"):
        return str(ctx["gasto_desc"])
    for fuente in (evento.despues, evento.antes):
        if isinstance(fuente, dict) and fuente.get("descripcion"):
            return str(fuente["descripcion"])
    return "un gasto"


def _monto_moneda_pase(evento: EventoDivision, ctx: dict[str, Any]) -> tuple[Decimal, str]:
    pase = ctx.get("pase")
    if pase is not None:
        mon = pase.moneda.value if hasattr(pase.moneda, "value") else str(pase.moneda)
        return Decimal(str(pase.monto)), mon
    datos = evento.despues or evento.antes or {}
    return Decimal(str(datos.get("monto", "0"))), str(datos.get("moneda", "ARS"))


def _sumar_novedad(
    db: Session, grupo: GrupoDivision, evento: EventoDivision, p: ParticipanteDivision
) -> None:
    """Crea o incrementa en 1 el aviso agrupado N28 sin leer de ese grupo para esa persona."""
    prefijo = f"GRUPO_DIVISION_NOV_{grupo.id}_"
    existente = db.scalar(
        select(Notificacion)
        .where(
            Notificacion.usuario_id == p.usuario_id,
            Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION,
            Notificacion.entidad_tipo == ENTIDAD_TIPO,
            Notificacion.entidad_id == grupo.id,
            Notificacion.leida.is_(False),
            Notificacion.archivada.is_(False),
            Notificacion.grupo_agrupacion.like(f"{prefijo}%"),
        )
        .order_by(Notificacion.created_at.desc())
        .limit(1)
    )
    if existente is not None:
        n = int((existente.datos_template or {}).get("n", 1)) + 1
        existente.datos_template = {"clase": "novedades", "n": n}
        existente.mensaje = limpiar_mensaje_web(texto_division_novedades(grupo.nombre, n))
        existente.created_at = datetime.now(timezone.utc)
        db.flush()
        return

    nueva = crear_notificacion(
        db=db,
        usuario_id=p.usuario_id,
        tipo=TipoNotificacion.GRUPO_DIVISION,
        nivel=NivelNotificacion.FINANCIERA_INFORMATIVA,
        mensaje=texto_division_novedades(grupo.nombre, 1),
        entidad_tipo=ENTIDAD_TIPO,
        entidad_id=grupo.id,
        deep_link=deep_link_grupo(grupo.id),
        canal_web=True,
        canal_whatsapp=False,
        canal_email=False,
        grupo_agrupacion_override=f"{prefijo}{evento.id}_{p.id}",
        commit=False,
        datos_template={"clase": "novedades", "n": 1},
    )
    if nueva is not None:
        nueva.created_at = datetime.now(timezone.utc)
        db.flush()


def _avisar_interno(
    db: Session,
    grupo: GrupoDivision,
    quien: Optional[ParticipanteDivision],
    evento: EventoDivision,
    ctx: dict[str, Any],
) -> None:
    con_cuenta = list(
        db.scalars(
            select(ParticipanteDivision).where(
                ParticipanteDivision.grupo_id == grupo.id,
                ParticipanteDivision.usuario_id.is_not(None),
            )
        ).all()
    )
    quien_id = quien.id if quien is not None else None
    activos = [p for p in con_cuenta if p.activo and p.id != quien_id]
    activos_por_id = {p.id: p for p in activos}
    dueno = next((p for p in activos if p.rol == ROL_DUENO), None)
    actor = quien.nombre if quien is not None else "Alguien"
    link = deep_link_grupo(grupo.id)

    # Eventos de actualización en tiempo real (van incluso con avisos='nunca').
    es_plata = evento.entidad in ("gasto", "pase")
    uids_rt = {p.usuario_id for p in activos if p.usuario_id is not None}
    extra_uid = ctx.get("extra_realtime_uid")
    if extra_uid is not None and (quien is None or extra_uid != quien.usuario_id):
        uids_rt.add(extra_uid)
    for uid in uids_rt:
        emitir_evento_actualizacion(db, uid, "division")
        if es_plata:
            emitir_evento_actualizacion(db, uid, "transacciones")
            emitir_evento_actualizacion(db, uid, "billeteras")

    # Perfil > Notificaciones apaga los de todos los grupos.
    uids = [p.usuario_id for p in con_cuenta]
    apagados = usuarios_con_aviso_apagado(db, uids, TipoNotificacion.GRUPO_DIVISION)
    sin_aviso = {p.id for p in con_cuenta if p.avisos == AVISOS_NUNCA or p.usuario_id in apagados}
    ya_avisados: set[UUID] = set()
    kw_comun = dict(
        db=db,
        tipo=TipoNotificacion.GRUPO_DIVISION,
        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
        entidad_tipo=ENTIDAD_TIPO,
        entidad_id=grupo.id,
        deep_link=link,
        canal_web=True,
        canal_whatsapp=False,
        canal_email=False,
        commit=False,
    )

    # N21: quien quedó en falta_pago por un cambio hecho por otro.
    desc_g = _desc_gasto(evento, ctx)
    for pf in ctx.get("pasaron_falta") or ():
        dest = activos_por_id.get(pf.id)
        if dest is not None and dest.id not in sin_aviso:
            crear_notificacion(
                usuario_id=dest.usuario_id,
                mensaje=texto_division_falta_pago(desc_g, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N21_{evento.id}_{dest.id}",
                **kw_comun,
            )
            ya_avisados.add(dest.id)

    # N22: quien recibe un pase avisado.
    pase = ctx.get("pase")
    if (
        evento.tipo in ("pase_cargado", "pase_restaurado")
        and pase is not None
        and pase.estado == PASE_AVISADO
    ):
        dest = activos_por_id.get(pase.a_id)
        if dest is not None and dest.id not in sin_aviso:
            monto, moneda = _monto_moneda_pase(evento, ctx)
            crear_notificacion(
                usuario_id=dest.usuario_id,
                mensaje=texto_division_pase_avisado(actor, monto, moneda, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N22_{evento.id}_{dest.id}",
                **kw_comun,
            )
            ya_avisados.add(dest.id)

    # N23: quien pagó un pase rechazado.
    if evento.tipo == "pase_rechazado" and pase is not None:
        dest = activos_por_id.get(pase.de_id)
        if dest is not None and dest.id not in sin_aviso:
            monto, moneda = _monto_moneda_pase(evento, ctx)
            crear_notificacion(
                usuario_id=dest.usuario_id,
                mensaje=texto_division_pase_rechazado(actor, monto, moneda, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N23_{evento.id}_{dest.id}",
                **kw_comun,
            )
            ya_avisados.add(dest.id)

    # N24: quien cargó el gasto y dueño, por una duda.
    gasto = ctx.get("gasto")
    if evento.tipo == "gasto_en_duda":
        objetivos: list[ParticipanteDivision] = []
        if gasto is not None and gasto.cargado_por_id in activos_por_id:
            objetivos.append(activos_por_id[gasto.cargado_por_id])
        if dueno is not None and all(o.id != dueno.id for o in objetivos):
            objetivos.append(dueno)
        for dest in objetivos:
            if dest.id not in sin_aviso:
                crear_notificacion(
                    usuario_id=dest.usuario_id,
                    mensaje=texto_division_gasto_en_duda(actor, desc_g, grupo.nombre),
                    grupo_agrupacion_override=f"GRUPO_DIVISION_N24_{evento.id}_{dest.id}",
                    **kw_comun,
                )
                ya_avisados.add(dest.id)

    # N25: al dueño, por un gasto pendiente.
    if evento.tipo in ("gasto_cargado", "gasto_cambiado") and ctx.get("pendiente_nuevo"):
        if dueno is not None and dueno.id not in sin_aviso:
            crear_notificacion(
                usuario_id=dueno.usuario_id,
                mensaje=texto_division_gasto_pendiente(actor, desc_g, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N25_{evento.id}_{dueno.id}",
                **kw_comun,
            )
            ya_avisados.add(dueno.id)

    # N26: al dueño, cuando alguien entra por link.
    if evento.tipo == "persona_entro" or (
        evento.tipo == "persona_vuelta" and ctx.get("por_link")
    ):
        if dueno is not None and dueno.id not in sin_aviso:
            crear_notificacion(
                usuario_id=dueno.usuario_id,
                mensaje=texto_division_persona_entro(actor, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N26_{evento.id}_{dueno.id}",
                **kw_comun,
            )
            ya_avisados.add(dueno.id)

    # N27: a quien sacaron (incluso aunque ya quedó inactivo).
    if evento.tipo == "persona_sacada" and evento.entidad_id is not None:
        sacada = next(
            (p for p in con_cuenta if p.id == evento.entidad_id and p.id != quien_id), None
        )
        if sacada is not None and sacada.usuario_id is not None:
            emitir_evento_actualizacion(db, sacada.usuario_id, "division")
            if sacada.id not in sin_aviso:
                crear_notificacion(
                    usuario_id=sacada.usuario_id,
                    mensaje=texto_division_persona_sacada(grupo.nombre),
                    grupo_agrupacion_override=f"GRUPO_DIVISION_N27_{evento.id}_{sacada.id}",
                    **kw_comun,
                )
                ya_avisados.add(sacada.id)

    # N29: a quien le pasaron el grupo.
    if evento.tipo == "grupo_pasado":
        destino_id = ctx.get("destino_id")
        dest = activos_por_id.get(destino_id) if destino_id is not None else dueno
        if dest is not None and dest.id not in sin_aviso:
            crear_notificacion(
                usuario_id=dest.usuario_id,
                mensaje=texto_division_grupo_pasado(actor, grupo.nombre),
                grupo_agrupacion_override=f"GRUPO_DIVISION_N29_{evento.id}_{dest.id}",
                **kw_comun,
            )
            ya_avisados.add(dest.id)

    # N30: a todos los demás activos con cuenta cuando se borra el grupo.
    if evento.tipo == "grupo_borrado":
        for dest in activos:
            if dest.id not in sin_aviso:
                crear_notificacion(
                    usuario_id=dest.usuario_id,
                    mensaje=texto_division_grupo_borrado(actor, grupo.nombre),
                    grupo_agrupacion_override=f"GRUPO_DIVISION_N30_{evento.id}_{dest.id}",
                    **kw_comun,
                )
                ya_avisados.add(dest.id)
        return

    # N28: lo demás, agrupado en un solo aviso sin leer por grupo y persona.
    tocados = _tocados_evento(db, evento, ctx)
    for dest in activos:
        if dest.id in ya_avisados or dest.id in sin_aviso:
            continue
        if dest.avisos == AVISOS_MIOS and dest.id not in tocados:
            continue
        _sumar_novedad(db, grupo, evento, dest)


def avisar(
    db: Session,
    grupo: GrupoDivision,
    quien: Optional[ParticipanteDivision],
    evento: Optional[EventoDivision],
    contexto: Optional[dict[str, Any]] = None,
) -> None:
    """Emite los avisos de campanita y eventos de actualización sin frenar la acción principal."""
    if evento is None:
        return
    try:
        with db.begin_nested():
            _avisar_interno(db, grupo, quien, evento, contexto or {})
    except Exception:
        logger.warning("No se pudo emitir aviso de división para evento %s", evento.id, exc_info=True)
