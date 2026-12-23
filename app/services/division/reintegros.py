"""
Reintegro del banco por un gasto del grupo (7.14 D2, decisión 3A).

Se elige cada vez y se puede cambiar: queda para quien pagó o se reparte; si no elige, queda para
quien pagó. Sin repartir es el reintegro de siempre en su compra, hasta el total, y el grupo no
cambia; lo que pasa su parte es un ingreso (reintegro_service.ajustar_reintegro_de_mas). Repartido, baja lo que le toca a cada persona en proporción a su
parte; los montos guardados de quienes pagaron y de las partes no cambian (los resta
liquidacion.py). Repetirlo reemplaza el anterior.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.division import ModoReparto
from app.models.division import (
    GastoDivision,
    GrupoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.services.division import errores
from app.services.division.acceso import gasto_del_grupo, persona_del_grupo
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.anotar_reintegro import (
    compra_anotada,
    poner_reintegro,
    sacar_reintegro,
)
from app.services.division.calculo import CENTAVO, CERO, Persona, repartir
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.participantes import personas_del_grupo
from app.utils.fecha import hoy_argentina


def partes_del_reintegro(
    monto: Decimal, partes: Mapping[UUID, Decimal], turno: int
) -> dict[UUID, Decimal]:
    """Cuánto de un reintegro le toca a cada persona, según lo que le tocó del gasto."""
    return repartir(
        monto, [Persona(pid) for pid in partes], ModoReparto.PARTES, valores=partes, turno=turno
    ).partes


def controlar_quien_recibio(
    monto: Decimal, quien_id: UUID, pagadores: Mapping[UUID, Decimal]
) -> None:
    """El reintegro es de alguien que pagó y no pasa lo que puso esa persona."""
    if quien_id not in pagadores:
        raise ErrorDivision(errores.REINTEGRO_DE_OTRO)
    if monto > Decimal(pagadores[quien_id]):
        raise ErrorDivision(errores.REINTEGRO_GRANDE)


def reintegro_con_partes_nuevas(
    gasto: GastoDivision, pagadores: Mapping[UUID, Decimal], partes: Mapping[UUID, Decimal]
) -> dict[UUID, Decimal]:
    """Al editar un gasto con reintegro repartido: cuánto le toca ahora a cada persona."""
    if gasto.reintegro_monto is None:
        return {}
    monto = Decimal(gasto.reintegro_monto)
    controlar_quien_recibio(monto, gasto.reintegro_participante_id, pagadores)
    return partes_del_reintegro(monto, partes, gasto.turno)


def _gasto_para_reintegro(
    db: Session, grupo: GrupoDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    gasto = gasto_del_grupo(db, grupo.id, gasto_id)
    if gasto.borrado_en is not None:
        raise ErrorDivision(errores.REINTEGRO_ELIMINADO, 409)
    if gasto.version != version:
        raise ErrorDivision(errores.GASTO_CAMBIO, 409)
    return gasto


def _pagadores(db: Session, gasto_id: UUID) -> dict[UUID, Decimal]:
    filas = db.execute(
        select(PagadorGastoDivision.participante_id, PagadorGastoDivision.monto).where(
            PagadorGastoDivision.gasto_id == gasto_id
        )
    ).all()
    return {pid: Decimal(monto) for pid, monto in filas}


def _partes_en_orden(
    db: Session, grupo_id: UUID, gasto_id: UUID
) -> tuple[list[ParteGastoDivision], dict[UUID, str]]:
    """Las partes del gasto en el orden de las personas del grupo, y los nombres."""
    por_persona = {
        pt.participante_id: pt
        for pt in db.scalars(
            select(ParteGastoDivision).where(ParteGastoDivision.gasto_id == gasto_id)
        ).all()
    }
    personas = personas_del_grupo(db, grupo_id)
    partes = [por_persona[p.id] for p in personas if p.id in por_persona]
    return partes, {p.id: p.nombre for p in personas}


def _foto(
    gasto: GastoDivision, partes: list[ParteGastoDivision], nombres: dict[UUID, str],
    fecha: Optional[date] = None,
) -> dict[str, Any]:
    quien = gasto.reintegro_participante_id
    foto = {
        "descripcion": gasto.descripcion,
        "monto": str(Decimal(gasto.reintegro_monto).quantize(CENTAVO)),
        "moneda": gasto.moneda.value,
        "quien": {"id": str(quien), "nombre": nombres[quien]},
        "partes": [
            {
                "id": str(pt.participante_id), "nombre": nombres[pt.participante_id],
                "monto": str(Decimal(pt.reintegro).quantize(CENTAVO)),
            }
            for pt in partes
        ],
    }
    if fecha is not None:
        foto["fecha"] = fecha.isoformat()
    return foto


def _sacar_reparto(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision
) -> None:
    """Vuelve el gasto a como estaba sin reintegro, también en la compra de quien lo recibió."""
    partes, nombres = _partes_en_orden(db, grupo.id, gasto.id)
    antes = _foto(gasto, partes, nombres)
    compra = compra_anotada(db, gasto.id, gasto.reintegro_participante_id)
    if compra is not None:
        sacar_reintegro(db, compra)
    for parte in partes:
        parte.reintegro = CERO
    gasto.reintegro_monto = None
    gasto.reintegro_participante_id = None
    gasto.version += 1
    db.flush()
    anotar(db, grupo, quien, "reintegro_quitado", "gasto", gasto.id, antes=antes)
    sincronizar_gasto(db, grupo, gasto)


def _repartir(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision,
    recibio_id: UUID, monto: Decimal, fecha: date,
) -> None:
    anterior_id = gasto.reintegro_participante_id
    if anterior_id is not None and anterior_id != recibio_id:
        compra = compra_anotada(db, gasto.id, anterior_id)
        if compra is not None:
            sacar_reintegro(db, compra)
    partes, nombres = _partes_en_orden(db, grupo.id, gasto.id)
    antes = _foto(gasto, partes, nombres) if anterior_id is not None else None
    montos = partes_del_reintegro(
        monto, {pt.participante_id: Decimal(pt.monto) for pt in partes}, gasto.turno
    )
    for parte in partes:
        parte.reintegro = montos[parte.participante_id]
    gasto.reintegro_monto = monto
    gasto.reintegro_participante_id = recibio_id
    gasto.version += 1
    db.flush()
    anotar(
        db, grupo, quien, "reintegro_repartido", "gasto", gasto.id,
        antes=antes, despues=_foto(gasto, partes, nombres, fecha),
    )
    sincronizar_gasto(db, grupo, gasto)


def cargar_reintegro(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int,
    monto: Decimal, *, repartido: bool = False, fecha: Optional[date] = None,
    participante_id: Optional[UUID] = None,
) -> GastoDivision:
    """Carga (o reemplaza) el reintegro de un gasto: mío, o repartido entre todos."""
    gasto = _gasto_para_reintegro(db, grupo, gasto_id, version)
    hoy = hoy_argentina()
    dia = fecha if fecha is not None else hoy
    if dia > hoy:
        raise ErrorDivision(errores.FECHA_FUTURA)
    recibio_id = yo.id
    if participante_id is not None:
        recibio_id = persona_del_grupo(db, grupo.id, participante_id).id
    if not repartido and recibio_id != yo.id:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    monto = Decimal(monto).quantize(CENTAVO)
    pagadores = _pagadores(db, gasto.id)
    if repartido:
        controlar_quien_recibio(monto, recibio_id, pagadores)
        _repartir(db, grupo, yo, gasto, recibio_id, monto, dia)
        return gasto

    if yo.id not in pagadores:
        raise ErrorDivision(errores.REINTEGRO_DE_OTRO)
    compra = compra_anotada(db, gasto.id, yo.id)
    if compra is None:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    if monto > compra.monto:
        raise ErrorDivision(errores.REINTEGRO_GRANDE)
    if gasto.reintegro_monto is not None:
        _sacar_reparto(db, grupo, yo, gasto)
    datos = {"monto": str(monto), "recibido": True, "fecha": dia.isoformat()}
    poner_reintegro(db, compra_anotada(db, gasto.id, yo.id), datos)
    return gasto


def quitar_reintegro(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int
) -> GastoDivision:
    """Quita el reparto del reintegro y el de mi compra. Sin reintegro, no hace nada."""
    gasto = _gasto_para_reintegro(db, grupo, gasto_id, version)
    if gasto.reintegro_monto is not None:
        _sacar_reparto(db, grupo, yo, gasto)
    compra = compra_anotada(db, gasto.id, yo.id)
    if compra is not None:
        sacar_reintegro(db, compra)
    return gasto
