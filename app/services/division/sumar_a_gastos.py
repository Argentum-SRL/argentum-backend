"""
Sumar a una persona del grupo a gastos anteriores elegidos uno por uno (7.14 D3 parte 2).

Quien llega tarde entra solo en los gastos nuevos; con estas funciones se puede elegir en qué
gastos anteriores (iguales sin ajustes por persona o partes) sumarla con su peso actual. Es todo
o nada: si algún gasto falla, no cambia ninguno. Cada gasto se edita vía accion_editar_gasto.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.models.division import (
    EDITAN_PROPIOS,
    GASTO_EN_DUDA,
    ITEM_CONSUMO,
    ROL_DUENO,
    GastoDivision,
    GrupoDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.services.division import acciones, errores
from app.services.division.acceso import gasto_del_grupo, persona_del_grupo
from app.services.division.ajustes import SIN_CAMBIO_AJUSTE
from app.services.division.calculo import CENTAVO
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto
from app.services.division.reparto_gasto import ExtraEntrada, PagadorEntrada, ParteEntrada


def _utc(fecha: datetime) -> datetime:
    return fecha if fecha.tzinfo is not None else fecha.replace(tzinfo=timezone.utc)


def _q(valor: Decimal) -> Decimal:
    return Decimal(valor).quantize(CENTAVO)


def _persona_activa(db: Session, grupo_id: UUID, persona_id: UUID) -> ParticipanteDivision:
    persona = persona_del_grupo(db, grupo_id, persona_id)
    if not persona.activo:
        raise ErrorDivision(errores.NO_EXISTE_PERSONA, 404)
    return persona


def _partes_gasto(db: Session, gasto_id: UUID) -> list[tuple[UUID, Decimal, Optional[Decimal], bool]]:
    """Lee columnas de ParteGastoDivision sin cargar instancias ORM en el identity map."""
    return [
        (pid, Decimal(peso), Decimal(valor) if valor is not None else None, bool(no_paga))
        for pid, peso, valor, no_paga in db.execute(
            select(
                ParteGastoDivision.participante_id,
                ParteGastoDivision.peso,
                ParteGastoDivision.valor,
                ParteGastoDivision.no_paga,
            ).where(ParteGastoDivision.gasto_id == gasto_id)
        ).all()
    ]


def _motivo_error(
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto: GastoDivision,
    partes: Sequence[tuple[UUID, Decimal, Optional[Decimal], bool]],
    persona_id: UUID,
) -> Optional[tuple[str, int]]:
    """Devuelve (mensaje, codigo_http) si ese gasto no admite sumar a la persona; None si sí."""
    if gasto.borrado_en is not None:
        return errores.GASTO_ELIMINADO, 409
    if gasto.estado == GASTO_EN_DUDA:
        return errores.GASTO_NO_CUENTA, 409
    if grupo.editan == EDITAN_PROPIOS and yo.rol != ROL_DUENO and gasto.cargado_por_id != yo.id:
        return errores.EDITA_QUIEN_CARGO, 403
    if any(pid == persona_id and not no_paga for pid, _, _, no_paga in partes):
        return errores.YA_ESTA_EN_GASTO, 400
    if gasto.modo == ModoReparto.IGUALES.value:
        if any(valor is not None for _, _, valor, _ in partes):
            return errores.DIVIDIDO_A_MANO, 400
        return None
    if gasto.modo == ModoReparto.PARTES.value:
        return None
    return errores.DIVIDIDO_A_MANO, 400


def listar_gastos_anteriores(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    persona_id: UUID,
    *,
    limite: int = 50,
    desde: int = 0,
) -> dict[str, Any]:
    """Gastos sin eliminar donde esa persona activa no tiene parte, con se_puede y motivo."""
    persona = _persona_activa(db, grupo.id, persona_id)
    ya_tiene_parte = (
        select(ParteGastoDivision.gasto_id)
        .where(
            ParteGastoDivision.gasto_id == GastoDivision.id,
            ParteGastoDivision.participante_id == persona.id,
            ParteGastoDivision.no_paga.is_(False),
        )
        .exists()
    )
    cond = [
        GastoDivision.grupo_id == grupo.id,
        GastoDivision.borrado_en.is_(None),
        ~ya_tiene_parte,
    ]
    total = int(db.scalar(select(func.count(GastoDivision.id)).where(*cond)) or 0)
    gastos = list(
        db.scalars(
            select(GastoDivision)
            .where(*cond)
            .order_by(
                GastoDivision.fecha.desc(),
                GastoDivision.fecha_creacion.desc(),
                GastoDivision.id.desc(),
            )
            .offset(desde)
            .limit(limite)
        ).all()
    )
    if not gastos:
        return {"total": total, "gastos": []}

    gasto_ids = [g.id for g in gastos]
    partes_map: dict[UUID, list[tuple[UUID, Decimal, Optional[Decimal], bool]]] = {
        gid: [] for gid in gasto_ids
    }
    for gid, pid, peso, valor, no_paga in db.execute(
        select(
            ParteGastoDivision.gasto_id,
            ParteGastoDivision.participante_id,
            ParteGastoDivision.peso,
            ParteGastoDivision.valor,
            ParteGastoDivision.no_paga,
        ).where(ParteGastoDivision.gasto_id.in_(gasto_ids))
    ).all():
        partes_map[gid].append(
            (pid, Decimal(peso), Decimal(valor) if valor is not None else None, bool(no_paga))
        )

    items: list[dict[str, Any]] = []
    for g in gastos:
        motivo = _motivo_error(grupo, yo, g, partes_map[g.id], persona.id)
        items.append(
            {
                "id": g.id,
                "version": g.version,
                "descripcion": g.descripcion,
                "fecha": g.fecha,
                "moneda": g.moneda,
                "total": _q(g.total),
                "se_puede": motivo is None,
                "motivo": motivo[0] if motivo is not None else None,
            }
        )
    return {"total": total, "gastos": items}


def _armar_datos_con_persona(
    db: Session,
    gasto: GastoDivision,
    partes: Sequence[tuple[UUID, Decimal, Optional[Decimal], bool]],
    persona: ParticipanteDivision,
) -> DatosGasto:
    """Reconstruye DatosGasto desde la base sumando a `persona` con su peso del grupo."""
    pagadores = tuple(
        PagadorEntrada(pid, Decimal(monto))
        for pid, monto in db.execute(
            select(PagadorGastoDivision.participante_id, PagadorGastoDivision.monto).where(
                PagadorGastoDivision.gasto_id == gasto.id
            )
        ).all()
    )
    extras = tuple(
        ExtraEntrada(TipoExtra(tipo), Decimal(monto), FormaExtra(forma), desc)
        for tipo, monto, forma, desc in db.execute(
            select(
                ItemGastoDivision.tipo,
                ItemGastoDivision.monto,
                ItemGastoDivision.forma,
                ItemGastoDivision.descripcion,
            )
            .where(
                ItemGastoDivision.gasto_id == gasto.id,
                ItemGastoDivision.tipo != ITEM_CONSUMO,
            )
            .order_by(ItemGastoDivision.orden, ItemGastoDivision.id)
        ).all()
    )
    peso_persona = Decimal(persona.peso)
    partes_in: list[ParteEntrada] = []
    ya_estaba = False
    for pid, peso, valor, no_paga in partes:
        if pid == persona.id:
            partes_in.append(ParteEntrada(persona.id, peso_persona, None, False))
            ya_estaba = True
        else:
            partes_in.append(ParteEntrada(pid, peso, valor, no_paga))
    if not ya_estaba:
        partes_in.append(ParteEntrada(persona.id, peso_persona, None, False))

    return DatosGasto(
        descripcion=gasto.descripcion,
        categoria=gasto.categoria,
        subcategoria=gasto.subcategoria,
        fecha=gasto.fecha,
        moneda=gasto.moneda,
        total=Decimal(gasto.total),
        modo=ModoReparto(gasto.modo),
        pagadores=pagadores,
        partes=tuple(partes_in),
        consumos=(),
        extras=extras,
        ajuste=SIN_CAMBIO_AJUSTE,
    )


def sumar_persona_a_gastos(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    persona_id: UUID,
    gastos_version: Sequence[tuple[UUID, int]],
) -> None:
    """Valida todos los gastos (todo o nada) y luego suma a la persona del más viejo al más nuevo."""
    persona = _persona_activa(db, grupo.id, persona_id)
    validados: list[tuple[GastoDivision, list[tuple[UUID, Decimal, Optional[Decimal], bool]]]] = []
    for gasto_id, version in gastos_version:
        gasto = gasto_del_grupo(db, grupo.id, gasto_id)
        partes = _partes_gasto(db, gasto.id)
        motivo = _motivo_error(grupo, yo, gasto, partes, persona.id)
        if motivo is not None:
            raise ErrorDivision(motivo[0], motivo[1])
        if gasto.version != version:
            raise ErrorDivision(errores.GASTO_CAMBIO, 409)
        validados.append((gasto, partes))

    validados.sort(key=lambda par: (par[0].fecha, _utc(par[0].fecha_creacion), str(par[0].id)))
    for gasto, partes in validados:
        datos = _armar_datos_con_persona(db, gasto, partes, persona)
        acciones.accion_editar_gasto(db, grupo, yo, gasto.id, gasto.version, datos)
