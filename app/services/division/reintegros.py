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
    GASTO_FIRME,
    AnotacionDivision,
    GastoDivision,
    GrupoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import Transaccion
from app.services import reintegro_service
from app.services.division import aprobacion, errores
from app.services.division.acceso import (
    controlar_en_nombre_de,
    gasto_del_grupo,
    persona_del_grupo,
)
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.anotar_reintegro import (
    compras_anotadas,
    disponible_de,
    elegir_compra_reintegro,
    poner_reintegro,
    sacar_reintegro,
)
from app.services.division.calculo import CENTAVO, CERO, Persona, repartir
from app.services.division.errores import ErrorDivision
from app.services.division.eventos import anotar
from app.services.division.participantes import personas_del_grupo
from app.utils.fecha import hoy_argentina


def _pagadores_reales(
    gasto: GastoDivision, pagadores: Mapping[UUID, Decimal]
) -> dict[UUID, Decimal]:
    """Lo que puso de verdad cada pagador (sumando descuento/recargo si le corresponde)."""
    reales = {pid: Decimal(m).quantize(CENTAVO) for pid, m in pagadores.items()}
    if gasto.ajuste_monto is not None and gasto.ajuste_participante_id in reales:
        pid = gasto.ajuste_participante_id
        reales[pid] = (reales[pid] + Decimal(gasto.ajuste_monto)).quantize(CENTAVO)
    return reales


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
    if gasto.estado != GASTO_FIRME:
        raise ErrorDivision(errores.GASTO_NO_CUENTA, 409)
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


def _sacar_reintegros_de(db: Session, gasto_id: UUID, participante_id: UUID) -> None:
    """Quita el reintegro de todas las compras de esa persona y limpia recibe_reintegro."""
    for anot, compra in compras_anotadas(db, gasto_id, participante_id):
        sacar_reintegro(db, compra)
        if anot.datos_pago and "recibe_reintegro" in anot.datos_pago:
            dp = dict(anot.datos_pago)
            dp.pop("recibe_reintegro", None)
            anot.datos_pago = dp or None


def _marcar_recibe_reintegro(
    db: Session, pares: list, elegida_id: UUID, donde: dict[str, Any]
) -> None:
    """Deja el reintegro y la marca recibe_reintegro solo en la compra elegida."""
    for anot, compra in pares:
        dp = dict(anot.datos_pago or {})
        if compra.id == elegida_id:
            dp["recibe_reintegro"] = donde or True
        else:
            sacar_reintegro(db, compra)
            dp.pop("recibe_reintegro", None)
        anot.datos_pago = dp or None
    db.flush()


def _sacar_reparto(
    db: Session,
    grupo: GrupoDivision,
    quien: ParticipanteDivision,
    gasto: GastoDivision,
    falta_pago_out: Optional[list[ParticipanteDivision]] = None,
) -> None:
    """Vuelve el gasto a como estaba sin reintegro, también en las compras de quien lo recibió."""
    partes, nombres = _partes_en_orden(db, grupo.id, gasto.id)
    antes = _foto(gasto, partes, nombres)
    _sacar_reintegros_de(db, gasto.id, gasto.reintegro_participante_id)
    for parte in partes:
        parte.reintegro = CERO
    gasto.reintegro_monto = None
    gasto.reintegro_participante_id = None
    aprobacion.al_cambiar_plata(grupo, quien, gasto)
    gasto.version += 1
    db.flush()
    anotar(db, grupo, quien, "reintegro_quitado", "gasto", gasto.id, antes=antes)
    pasaron = sincronizar_gasto(db, grupo, gasto, usuario_pago_id=quien.usuario_id)
    if falta_pago_out is not None:
        falta_pago_out.extend(pasaron)


def _repartir(
    db: Session, grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision,
    recibio_id: UUID, monto: Decimal, fecha: date,
    transaccion_id: Optional[UUID] = None,
    falta_pago_out: Optional[list[ParticipanteDivision]] = None,
    donde: Optional[dict[str, Any]] = None,
) -> None:
    anterior_id = gasto.reintegro_participante_id
    if anterior_id is not None and anterior_id != recibio_id:
        _sacar_reintegros_de(db, gasto.id, anterior_id)
    pares = compras_anotadas(db, gasto.id, recibio_id)
    if transaccion_id is not None and not pares:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    if pares:
        _anot_el, compra_el = elegir_compra_reintegro(db, pares, monto, transaccion_id)
        if monto > disponible_de(db, compra_el):
            raise ErrorDivision(errores.REINTEGRO_YA_USADO)
        _marcar_recibe_reintegro(db, pares, compra_el.id, donde or {})

    partes, nombres = _partes_en_orden(db, grupo.id, gasto.id)
    antes = _foto(gasto, partes, nombres) if anterior_id is not None else None
    base_partes = {
        pt.participante_id: (Decimal(pt.monto) + Decimal(pt.ajuste)).quantize(CENTAVO)
        for pt in partes
    }
    montos = partes_del_reintegro(monto, base_partes, gasto.turno)
    for parte in partes:
        parte.reintegro = montos[parte.participante_id]
    gasto.reintegro_monto = monto
    gasto.reintegro_participante_id = recibio_id
    aprobacion.al_cambiar_plata(grupo, quien, gasto)
    gasto.version += 1
    db.flush()
    anotar(
        db, grupo, quien, "reintegro_repartido", "gasto", gasto.id,
        antes=antes, despues=_foto(gasto, partes, nombres, fecha),
    )
    pasaron = sincronizar_gasto(db, grupo, gasto, usuario_pago_id=quien.usuario_id)
    if falta_pago_out is not None:
        falta_pago_out.extend(pasaron)


def _dolares_de(
    db: Session, gasto: GastoDivision, yo: ParticipanteDivision, transaccion_id: Optional[UUID],
    pesos: Decimal, dia: date,
) -> Decimal:
    """Cuántos dólares son los pesos que volvieron por una compra mía en dólares con tarjeta."""
    for _anot, compra in compras_anotadas(db, gasto.id, yo.id, usuario_id=yo.usuario_id):
        if compra.tarjeta_id is not None and transaccion_id in (None, compra.id):
            return reintegro_service.dolares_de_los_pesos(db, compra, pesos, dia)
    raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)


def cargar_reintegro(
    db: Session, grupo: GrupoDivision, yo: ParticipanteDivision, gasto_id: UUID, version: int,
    monto: Optional[Decimal], *, repartido: bool = False, fecha: Optional[date] = None,
    participante_id: Optional[UUID] = None, transaccion_id: Optional[UUID] = None,
    donde: Optional[dict[str, Any]] = None,
    falta_pago_out: Optional[list[ParticipanteDivision]] = None,
) -> GastoDivision:
    """
    Carga (o reemplaza) el reintegro de un gasto: mío, o repartido entre todos. `donde` dice a dónde
    volvió el de una compra mía con tarjeta (CLAVES_DE_DONDE); en pesos por una compra en dólares,
    el monto sale de esos pesos.
    """
    gasto = _gasto_para_reintegro(db, grupo, gasto_id, version)
    hoy = hoy_argentina()
    dia = fecha if fecha is not None else hoy
    if dia > hoy:
        raise ErrorDivision(errores.FECHA_FUTURA)
    recibio_persona = yo
    if participante_id is not None:
        recibio_persona = persona_del_grupo(db, grupo.id, participante_id)
    recibio_id = recibio_persona.id
    if not repartido and recibio_id != yo.id:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    donde = donde or {}
    if donde and recibio_id != yo.id:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    if donde.get("monto_pesos"):
        monto = _dolares_de(db, gasto, yo, transaccion_id, Decimal(donde["monto_pesos"]), dia)
    if monto is None:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    monto = Decimal(monto).quantize(CENTAVO)
    pagadores = _pagadores_reales(gasto, _pagadores(db, gasto.id))
    if repartido:
        controlar_en_nombre_de(db, yo, recibio_persona)
        controlar_quien_recibio(monto, recibio_id, pagadores)
        _repartir(
            db, grupo, yo, gasto, recibio_id, monto, dia,
            transaccion_id=transaccion_id, falta_pago_out=falta_pago_out, donde=donde,
        )
        return gasto

    if yo.id not in pagadores:
        raise ErrorDivision(errores.REINTEGRO_DE_OTRO)
    pares = compras_anotadas(db, gasto.id, yo.id, usuario_id=yo.usuario_id)
    if not pares:
        raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
    if transaccion_id is not None:
        _anot_el, compra_el = elegir_compra_reintegro(db, pares, monto, transaccion_id)
        if monto > compra_el.monto:
            raise ErrorDivision(errores.REINTEGRO_GRANDE)
    elif len(pares) == 1:
        _anot_el, compra_el = pares[0]
        if monto > compra_el.monto:
            raise ErrorDivision(errores.REINTEGRO_GRANDE)
    else:
        _anot_el, compra_el = elegir_compra_reintegro(db, pares, monto, None)
    anot_el_id, elegida_id = _anot_el.id, compra_el.id
    for _a, c in pares:
        if c.id != elegida_id:
            sacar_reintegro(db, c)
    if gasto.reintegro_monto is not None:
        _sacar_reparto(db, grupo, yo, gasto, falta_pago_out=falta_pago_out)
    datos = {"monto": str(monto), "recibido": True, "fecha": dia.isoformat(), **donde}
    destino = db.get(Transaccion, elegida_id)
    if destino is not None:
        poner_reintegro(db, destino, datos)
    else:
        anot_dest = db.get(AnotacionDivision, anot_el_id)
        if anot_dest is not None:
            anot_dest.datos_pago = {**(anot_dest.datos_pago or {}), "reintegro": datos}
            db.flush()
    return gasto


def quitar_reintegro(
    db: Session,
    grupo: GrupoDivision,
    yo: ParticipanteDivision,
    gasto_id: UUID,
    version: int,
    *,
    falta_pago_out: Optional[list[ParticipanteDivision]] = None,
) -> GastoDivision:
    """Quita el reparto del reintegro y el de mis compras. Sin reintegro, no hace nada."""
    gasto = _gasto_para_reintegro(db, grupo, gasto_id, version)
    _sacar_reintegros_de(db, gasto.id, yo.id)
    if gasto.reintegro_monto is not None:
        _sacar_reparto(db, grupo, yo, gasto, falta_pago_out=falta_pago_out)
    return gasto
