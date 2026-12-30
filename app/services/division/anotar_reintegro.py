"""
El reintegro del banco en la compra de una persona por un gasto del grupo (7.14 D2).

El reintegro vive en la compra, como cualquier otro (reintegro_service). Si está repartido en el
grupo, la compra de quien lo recibió tiene siempre ese mismo monto y esa fecha. Al eliminar el
gasto, el reintegro de una compra creada por el grupo se guarda en datos_pago para rehacerlo si
se restaura; el de una compra que ya existía queda en esa compra: esa plata entró igual.
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.division import AnotacionDivision, EventoDivision, GastoDivision, ParticipanteDivision
from app.models.transaccion import Transaccion
from app.services import reintegro_service
from app.services.definiciones_service import cond_parte_de, cond_reintegro_de
from app.services.division import errores
from app.services.division.anotar_cuentas import cuenta_operable
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision

# A dónde volvió un reintegro de una compra con tarjeta.
CLAVES_DE_DONDE = ("destino", "billetera_id", "monto_pesos", "resumen")


def disponible_de(db: Session, compra: Transaccion) -> Decimal:
    """Lo que queda de una compra sin partes de afuera ni partes de pases de grupo."""
    partes_de_gasto = select(AnotacionDivision.id).where(AnotacionDivision.gasto_id.is_not(None))
    partes = db.scalars(
        select(Transaccion.monto).where(
            cond_parte_de(compra.id),
            or_(
                Transaccion.anotacion_division_id.is_(None),
                Transaccion.anotacion_division_id.not_in(partes_de_gasto),
            ),
        )
    ).all()
    return Decimal(str(compra.monto)).quantize(CENTAVO) - sum(
        (abs(Decimal(str(m))) for m in partes), CERO
    )


def reintegro_de_compra(db: Session, compra: Transaccion) -> Optional[dict[str, Any]]:
    """
    El reintegro cargado en la compra (monto, recibido y fecha), o None. Con tarjeta, además a dónde
    volvió: la cuenta (y cuántos pesos, si la compra es en dólares) o en qué resumen quedó.
    """
    filas = db.scalars(select(Transaccion).where(cond_reintegro_de(compra.id))).all()
    if compra.reintegro_esperado is None and not filas:
        return None
    monto = compra.reintegro_esperado
    if monto is None:
        monto = abs(Decimal(str(filas[0].monto)))
    donde: dict[str, Any] = {}
    if filas and compra.tarjeta_id is not None:
        if filas[0].tarjeta_id is None:
            donde = {"destino": "cuenta", "billetera_id": str(filas[0].billetera_id)}
            if filas[0].moneda != compra.moneda:
                donde["monto_pesos"] = str(abs(Decimal(str(filas[0].monto))).quantize(CENTAVO))
        elif compra.reintegro_resumen is not None:
            donde = {"destino": "resumen", "resumen": compra.reintegro_resumen}
    return {
        "monto": str(Decimal(str(monto)).quantize(CENTAVO)),
        "recibido": bool(filas),
        # Con tarjeta hay dos filas: la del día que llegó y la del resumen, que es posterior.
        "fecha": min(f.fecha for f in filas).isoformat() if filas else None,
        **donde,
    }


def _donde_vuelve(db: Session, compra: Transaccion, datos: dict[str, Any]) -> dict[str, Any]:
    """A dónde vuelve, si todavía se puede; si no (cuenta archivada, otro pago), lo de siempre."""
    if compra.tarjeta_id is None or not datos["recibido"]:
        return {}
    if datos.get("destino") == "cuenta":
        cuenta = db.get(Billetera, UUID(datos["billetera_id"])) if datos.get("billetera_id") else None
        moneda = cuenta.moneda if cuenta is not None else compra.moneda
        if datos.get("al_rehacer") and not cuenta_operable(cuenta, compra.usuario_id, moneda):
            return {"destino": "resumen"}
        pesos = datos.get("monto_pesos")
        return {
            "destino": "cuenta", "billetera_id": cuenta.id if cuenta is not None else None,
            "monto_pesos": Decimal(pesos) if pesos else None,
        }
    donde = {"destino": datos["destino"]} if datos.get("destino") else {}
    if datos.get("resumen") and not (
        datos.get("al_rehacer") and reintegro_service.situacion_reintegro(db, compra)[0] is None
    ):
        donde["resumen"] = datos["resumen"]
    return donde


def poner_reintegro(db: Session, compra: Transaccion, datos: dict[str, Any]) -> None:
    """Deja el reintegro de la compra igual a `datos`; frena si con las partes no alcanza."""
    actual = reintegro_de_compra(db, compra)
    pedido = {k: v for k, v in datos.items() if k != "al_rehacer"}
    if actual is not None and all(actual.get(k) == v for k, v in pedido.items()):
        return
    monto = Decimal(datos["monto"])
    if monto > disponible_de(db, compra):
        raise ErrorDivision(errores.REINTEGRO_YA_USADO)
    db.expire(compra, ["espejos_reintegro"])
    reintegro_service.registrar_o_actualizar_reintegro(
        db, compra.usuario_id, compra.id, monto, recibido=datos["recibido"],
        fecha_recibido=date.fromisoformat(datos["fecha"]) if datos["fecha"] else None,
        commit=False, desde_grupo=True, **_donde_vuelve(db, compra, datos),
    )
    db.expire(compra, ["espejos_reintegro"])


def sacar_reintegro(db: Session, compra: Transaccion) -> bool:
    """Saca el reintegro de la compra. False si no tenía."""
    if reintegro_de_compra(db, compra) is None:
        return False
    reintegro_service.eliminar_reintegro(
        db, compra.usuario_id, compra.id, commit=False, desde_grupo=True
    )
    db.expire(compra, ["espejos_reintegro"])
    return True


def _fecha_del_reparto(db: Session, gasto: GastoDivision) -> str:
    """La fecha del reintegro repartido, que queda en el historial del grupo."""
    foto = db.scalars(
        select(EventoDivision.despues)
        .where(
            EventoDivision.grupo_id == gasto.grupo_id,
            EventoDivision.entidad_id == gasto.id,
            EventoDivision.tipo == "reintegro_repartido",
        )
        .order_by(EventoDivision.fecha_creacion.desc())
        .limit(1)
    ).first()
    return foto["fecha"] if foto else gasto.fecha.isoformat()


def es_repartido_de(gasto: GastoDivision, participante_id: UUID) -> bool:
    """True si el gasto tiene un reintegro repartido y lo recibió esa persona."""
    return gasto.reintegro_monto is not None and gasto.reintegro_participante_id == participante_id


def reintegro_que_va(
    db: Session, gasto: GastoDivision, participante_id: UUID, guardado: Optional[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """El reintegro que tiene que tener la compra: el repartido o el que tenía al eliminarse."""
    if es_repartido_de(gasto, participante_id):
        return {
            "monto": str(Decimal(str(gasto.reintegro_monto)).quantize(CENTAVO)),
            "recibido": True,
            "fecha": _fecha_del_reparto(db, gasto),
        }
    return guardado


def compras_anotadas(
    db: Session,
    gasto_id: UUID,
    participante_id: UUID,
    usuario_id: Optional[UUID] = None,
) -> list[tuple[AnotacionDivision, Transaccion]]:
    """Compras anotadas (no congeladas) de esa persona/usuario para el gasto, por medio."""
    stmt = select(AnotacionDivision).where(
        AnotacionDivision.gasto_id == gasto_id,
        AnotacionDivision.participante_id == participante_id,
        AnotacionDivision.transaccion_id.is_not(None),
        AnotacionDivision.congelada.is_(False),
    )
    if usuario_id is not None:
        stmt = stmt.where(AnotacionDivision.usuario_id == usuario_id)
    else:
        stmt = stmt.join(
            ParticipanteDivision, ParticipanteDivision.id == AnotacionDivision.participante_id
        ).where(AnotacionDivision.usuario_id == ParticipanteDivision.usuario_id)
    anots = db.scalars(stmt.order_by(AnotacionDivision.medio.asc())).all()
    salida: list[tuple[AnotacionDivision, Transaccion]] = []
    for a in anots:
        tx = db.get(Transaccion, a.transaccion_id)
        if tx is not None:
            salida.append((a, tx))
    return salida


def elegir_compra_reintegro(
    db: Session,
    pares: list[tuple[AnotacionDivision, Transaccion]],
    monto: Decimal,
    transaccion_id: Optional[UUID] = None,
) -> tuple[AnotacionDivision, Transaccion]:
    """Elige en qué compra entra el reintegro: pedida, la que ya tiene, tarjeta o primera libre."""
    if transaccion_id is not None:
        elegido = next((par for par in pares if par[1].id == transaccion_id), None)
        if elegido is None:
            raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
        return elegido
    for a, tx in pares:
        if (
            reintegro_de_compra(db, tx) is not None
            or (a.datos_pago or {}).get("recibe_reintegro")
        ) and monto <= disponible_de(db, tx):
            return a, tx
    for a, tx in pares:
        if tx.tarjeta_id is not None and monto <= disponible_de(db, tx):
            return a, tx
    for a, tx in pares:
        if monto <= disponible_de(db, tx):
            return a, tx
    raise ErrorDivision(errores.REINTEGRO_YA_USADO)


def elegir_indice_reintegro_repartido(
    db: Session,
    compras: Sequence[Transaccion],
    monto_reintegro: Decimal,
    preferido: Optional[int],
    *,
    restaurando: bool,
) -> Optional[int]:
    """Qué compra recibe un reintegro repartido: preferida, primera tarjeta o primera libre."""
    if not compras:
        return None
    if preferido is not None and 0 <= preferido < len(compras):
        if monto_reintegro <= disponible_de(db, compras[preferido]):
            return preferido
    for i, c in enumerate(compras):
        if c.tarjeta_id is not None and monto_reintegro <= disponible_de(db, c):
            return i
    for i, c in enumerate(compras):
        if monto_reintegro <= disponible_de(db, c):
            return i
    if restaurando:
        return None
    raise ErrorDivision(errores.REINTEGRO_YA_USADO, 400)


def aplicar_reintegros_medios(
    db: Session,
    gasto: GastoDivision,
    p: ParticipanteDivision,
    compras: Sequence[Transaccion],
    activas: Sequence[AnotacionDivision],
    guardados: dict[int, Optional[dict[str, Any]]],
    recibe_idx: Optional[int],
    *,
    restaurando: bool,
) -> tuple[Optional[int], Decimal]:
    """Pone el reintegro repartido o los guardados; devuelve (indice, monto_repartido)."""
    if not compras:
        return None, CERO
    if es_repartido_de(gasto, p.id):
        r_rep = Decimal(str(gasto.reintegro_monto)).quantize(CENTAVO)
        idx = elegir_indice_reintegro_repartido(
            db, compras, r_rep, recibe_idx, restaurando=restaurando
        )
        for i, a in enumerate(activas[: len(compras)]):
            dp = dict(a.datos_pago or {})
            if i == idx:
                dp["recibe_reintegro"] = dp.get("recibe_reintegro") or True
            else:
                dp.pop("recibe_reintegro", None)
            a.datos_pago = dp or None
        if idx is not None:
            va = reintegro_que_va(db, gasto, p.id, None)
            marca = (activas[idx].datos_pago or {}).get("recibe_reintegro")
            antes = guardados.get(idx)
            donde = marca if isinstance(marca, dict) else {}
            if antes is not None and antes["monto"] == va["monto"]:
                donde = {k: antes[k] for k in CLAVES_DE_DONDE if k in antes} or donde
            poner_reintegro(db, compras[idx], {**va, **donde, "al_rehacer": True})
        return idx, (r_rep if idx is not None else CERO)
    for i, compra in enumerate(compras):
        guard_i = guardados.get(i)
        if guard_i is not None and Decimal(guard_i["monto"]) <= disponible_de(db, compra):
            poner_reintegro(db, compra, {**guard_i, "al_rehacer": True})
    return None, CERO
