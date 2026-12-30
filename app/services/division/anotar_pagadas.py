"""
Cuotas ya pagadas en un resumen de tarjeta para compras creadas por división (7.14 D3 parte 4).

Antes de borrar una compra creada por el grupo se anota (transaccion_de_grupo.registrar_cuotas_pagadas) en datos_pago["cuotas_pagadas"] qué cuotas
estaban pagadas y con qué movimiento de pago. Al rehacer la compra con la misma tarjeta y la misma
cantidad de cuotas, las cuotas anotadas vuelven a quedar pagadas con el mismo pago (si todavía
existe) y cuentan desde el día en que cuentan las demás de ese resumen.
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.division import (
    ANOTACION_ANOTADO,
    ANOTACION_NO_ANOTADO,
    AnotacionDivision,
)
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import Transaccion
from app.services import fecha_pago_tarjeta_service
from app.services.division import errores
from app.services.division.errores import ErrorDivision
from app.services.transaccion_de_grupo import cuotas_pagadas_de_compra


def _filtrar_registro_vivo(db: Session, registro: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Conserva solo cuotas cuyo pago sigue existiendo (o es null)."""
    pagadas_orig = registro.get("pagadas") or {}
    vivas: dict[str, Optional[str]] = {}
    for num, pago_id in pagadas_orig.items():
        if pago_id is None or db.get(Transaccion, UUID(pago_id)) is not None:
            vivas[str(num)] = pago_id
    if not vivas:
        return None
    vivo: dict[str, Any] = {
        "tarjeta_id": str(registro["tarjeta_id"]),
        "cuotas": int(registro["cuotas"]),
        "pagadas": vivas,
    }
    a_rehacer = [p for p in registro.get("a_rehacer") or [] if db.get(Transaccion, UUID(p)) is not None]
    if a_rehacer:
        vivo["a_rehacer"] = a_rehacer
    if registro.get("viva"):
        vivo["viva"] = True
    return vivo


def recolectar_cuotas_pagadas(
    db: Session,
    anots: Sequence[AnotacionDivision],
    previas_por_medio: dict[int, list[dict[str, Any]]],
    conservar: dict[int, Transaccion],
    *,
    rehaciendo: bool = False,
) -> dict[int, list[dict[str, Any]]]:
    """
    Junta cuotas pagadas previas y de compras vivas que se van a borrar, por medio. Con rehaciendo,
    las de compras vivas llevan "viva": sus pagos no se deshacen al borrarlas.
    """
    salida: dict[int, list[dict[str, Any]]] = {}
    for medio, regs in previas_por_medio.items():
        vivos = [r for reg in regs if (r := _filtrar_registro_vivo(db, reg)) is not None]
        if vivos:
            salida[medio] = vivos
    for anot in anots:
        if anot.medio in conservar:
            continue
        if anot.transaccion_creada and anot.transaccion_id is not None:
            compra = db.get(Transaccion, anot.transaccion_id)
            reg = cuotas_pagadas_de_compra(db, compra)
            if reg is not None:
                if rehaciendo:
                    reg["viva"] = True
                vivo = _filtrar_registro_vivo(db, reg)
                if vivo is not None:
                    salida.setdefault(anot.medio, []).append(vivo)
    return salida


def recolectar_cuotas_pagadas_anots(
    db: Session, anots: Sequence[AnotacionDivision]
) -> dict[int, list[dict[str, Any]]]:
    """Extrae cuotas pagadas (guardadas en datos_pago o vivas) directamente desde anots."""
    previas = {
        a.medio: list((a.datos_pago or {}).get("cuotas_pagadas") or [])
        for a in anots
        if (a.datos_pago or {}).get("cuotas_pagadas")
    }
    return recolectar_cuotas_pagadas(db, anots, previas, {})


def controlar_cambio_pago_resumen(
    pagadas_por_medio: dict[int, list[dict[str, Any]]],
    lista: list[dict[str, Any]],
    *,
    es_otro: bool,
    pagos_entrada: Any,
    sin_cambio: object,
) -> None:
    """
    Si quien pagó cambia con qué pagó (otra tarjeta, otras cuotas o una cuenta) y había cuotas
    pagadas que ninguno de los medios nuevos retoma, frena con PAGO_EN_RESUMEN 400.
    No frena: elegir un movimiento existente (transaccion_id), dejar sin pago ni cambios de otro.
    """
    if es_otro or pagos_entrada is sin_cambio or not lista:
        return
    if any(d.get("transaccion_id") for d in lista):
        return
    pendientes = [reg for regs in pagadas_por_medio.values() for reg in regs]
    if not pendientes:
        return
    disponibles = [
        (str(d["tarjeta_id"]), int(d.get("cuotas") or 1))
        for d in lista
        if d.get("tarjeta_id")
    ]
    for reg in pendientes:
        clave = (str(reg["tarjeta_id"]), int(reg["cuotas"]))
        if clave in disponibles:
            disponibles.remove(clave)
        else:
            raise ErrorDivision(errores.PAGO_EN_RESUMEN, 400)


def aplicar_cuotas_pagadas(
    db: Session, compra: Transaccion, registro: dict[str, Any]
) -> None:
    """
    Vuelve a marcar pagadas las cuotas de una compra rehecha con la misma tarjeta y cuotas. Cada una
    cuenta desde el día en que su resumen quedó pagado entero, como en pagar_resumen_tarjeta.

    Propuesta que puede cambiar: si cambió el monto o la fecha del gasto, cada cuota que ya estaba
    pagada sigue pagada con el mismo pago y no se pide la diferencia.
    """
    if compra.grupo_cuotas_id is None:
        return
    gc = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    if gc is None:
        return
    pagadas: dict[str, Optional[str]] = registro.get("pagadas") or {}
    if not pagadas:
        return
    cuotas = list(
        db.scalars(
            select(Cuota).where(Cuota.grupo_id == gc.id).order_by(Cuota.numero_cuota)
        ).all()
    )
    pagos: set[UUID] = set()
    for cuota in cuotas:
        clave = str(cuota.numero_cuota)
        if clave not in pagadas:
            continue
        pago_id_str = pagadas[clave]
        pago: Optional[Transaccion] = None
        if pago_id_str is not None:
            pago = db.get(Transaccion, UUID(pago_id_str))
            if pago is None:
                continue
        cuota.pagada = True
        cuota.transaccion_pago_id = pago.id if pago is not None else None
        if pago is not None:
            pagos.add(pago.id)
    fecha_pago_tarjeta_service.fechar_lo_pagado(db, pagos)


def _consumir_registro(
    pendientes: dict[int, list[dict[str, Any]]],
    medio_pref: int,
    clave: tuple[str, int],
) -> Optional[dict[str, Any]]:
    orden = [medio_pref] + [m for m in sorted(pendientes) if m != medio_pref]
    for medio in orden:
        lista_m = pendientes.get(medio)
        if not lista_m:
            continue
        for idx, reg in enumerate(lista_m):
            if (str(reg["tarjeta_id"]), int(reg["cuotas"])) == clave:
                return lista_m.pop(idx)
    return None


def restaurar_y_conservar_pagadas(
    db: Session,
    compras: Sequence[Transaccion],
    activas: Sequence[AnotacionDivision],
    conservar: dict[int, Transaccion],
    pagadas_por_medio: dict[int, list[dict[str, Any]]],
) -> set[UUID]:
    """
    Reaplica cuotas pagadas a compras recién rehechas (antes de crear pares) y guarda en
    datos_pago las que no se usaron (pasando las de medios borrados al medio 0).

    Devuelve los pagos en parte que hay que volver a aplicar: los de una compra que vuelve después
    de haberse quitado y los de una que se quitó recién y no vuelve.
    """
    if not pagadas_por_medio:
        return set()
    a_rehacer: set[UUID] = set()
    pendientes = {m: list(regs) for m, regs in pagadas_por_medio.items() if regs}
    for i, compra in enumerate(compras):
        if (
            i in conservar
            or not activas[i].transaccion_creada
            or compra.tarjeta_id is None
            or compra.grupo_cuotas_id is None
        ):
            continue
        gc = db.get(GrupoCuotas, compra.grupo_cuotas_id)
        if gc is None:
            continue
        clave = (str(compra.tarjeta_id), int(gc.cantidad_cuotas))
        reg = _consumir_registro(pendientes, i, clave)
        if reg is not None:
            aplicar_cuotas_pagadas(db, compra, reg)
            if not reg.get("viva"):
                a_rehacer |= {UUID(p) for p in reg.get("a_rehacer") or []}

    sobrantes_por_dest: dict[int, list[dict[str, Any]]] = {}
    for medio in sorted(pendientes):
        for reg in pendientes[medio]:
            vivo = _filtrar_registro_vivo(db, reg)
            if vivo is None:
                continue
            if vivo.pop("viva", False):
                a_rehacer |= {UUID(p) for p in vivo.get("a_rehacer") or []}
            dest = medio if medio < len(activas) else 0
            sobrantes_por_dest.setdefault(dest, []).append(vivo)

    for idx, regs in sobrantes_por_dest.items():
        anot = activas[idx]
        dp = dict(anot.datos_pago or {})
        dp["cuotas_pagadas"] = list(dp.get("cuotas_pagadas") or []) + regs
        anot.datos_pago = dp
    db.flush()
    return a_rehacer


def cerrar_anotaciones_sin_parte(
    db: Session,
    anots: Sequence[AnotacionDivision],
    prepagos_v: dict[int, Optional[str]],
) -> None:
    """Cuando la persona ya no paga ni tiene parte, conserva prepago_id y cuotas_pagadas vivas."""
    sobrantes: list[dict[str, Any]] = []
    mantener: dict[int, dict[str, Any]] = {}
    for a in anots:
        datos: dict[str, Any] = {}
        if prepagos_v.get(a.medio) is not None:
            datos["prepago_id"] = prepagos_v[a.medio]
        vivas = [
            v
            for reg in ((a.datos_pago or {}).get("cuotas_pagadas") or [])
            if (v := _filtrar_registro_vivo(db, reg)) is not None
        ]
        if datos:
            if vivas:
                datos["cuotas_pagadas"] = vivas
            mantener[a.medio] = datos
        elif vivas:
            sobrantes.extend(vivas)
    if sobrantes:
        destino = 0 if 0 in {a.medio for a in anots} else min(a.medio for a in anots)
        mantener.setdefault(destino, {})
        mantener[destino]["cuotas_pagadas"] = (
            list(mantener[destino].get("cuotas_pagadas") or []) + sobrantes
        )
    for a in anots:
        if a.medio not in mantener:
            db.delete(a)
        else:
            a.datos_pago = mantener[a.medio]
            a.estado = (
                ANOTACION_ANOTADO
                if "prepago_id" in mantener[a.medio]
                else ANOTACION_NO_ANOTADO
            )
    db.flush()


def conservar_pagadas_en_pendiente(
    db: Session,
    anots_vivas: Sequence[AnotacionDivision],
    pagadas_prev: dict[int, list[dict[str, Any]]],
) -> None:
    """Reasigna cuotas_pagadas a las anotaciones de un gasto pendiente (medios borrados -> 0)."""
    if not pagadas_prev or not anots_vivas:
        return
    por_medio = {a.medio: a for a in anots_vivas}
    dest0 = por_medio.get(0) or anots_vivas[0]
    for medio in sorted(pagadas_prev):
        vivas = [
            v
            for reg in pagadas_prev[medio]
            if (v := _filtrar_registro_vivo(db, reg)) is not None
        ]
        if not vivas:
            continue
        anot = por_medio.get(medio, dest0)
        dp = dict(anot.datos_pago or {})
        dp["cuotas_pagadas"] = list(dp.get("cuotas_pagadas") or []) + vivas
        anot.datos_pago = dp
    db.flush()
