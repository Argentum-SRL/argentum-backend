"""
Sincronización tolerante entre participantes con cuenta y guardado de elección pendiente (7.14 D3).

Quien hace una acción sigue frenando con ErrorDivision por sus propias cuentas. Para los demás
participantes con cuenta nunca frena: intenta dentro de un savepoint (db.begin_nested()) y ante
ErrorDivision deshace con al_eliminar=True (guardando reintegro, prepago y categorías) y vuelve a
sincronizar con al_restaurar=True; lo que no entra queda en falta_pago.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Callable, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.division import (
    ANOTACION_FALTA_PAGO,
    ANOTACION_NO_ANOTADO,
    ANOTAR_NUNCA,
    ANOTAR_SIEMPRE,
    GASTO_FIRME,
    GASTO_PENDIENTE,
    AnotacionDivision,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.services.division import (
    anotar_cuentas as ac,
    anotar_medios as am,
    anotar_pagadas as ap,
    errores,
)
from app.services.division.anotar_formas import _validar_enganchada
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision


def esta_congelada(anots: list[AnotacionDivision]) -> bool:
    """True si alguna anotación de esa persona para el gasto está congelada."""
    return any(a.congelada for a in anots)


def sincronizar_no_firme(
    db: Session,
    grupo: GrupoDivision,
    gasto: GastoDivision,
    p: ParticipanteDivision,
    anots: list[AnotacionDivision],
    pagos_entrada: Any,
    sin_cambio: object,
    anotar_pedido: Any,
    es_otro: bool,
    monto_p_fn: Callable[[], Decimal],
    deshacer_todas: Callable[..., None],
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
) -> None:
    """Maneja gastos eliminados, en duda o pendientes (guardando elección en pendiente)."""
    if gasto.estado == GASTO_PENDIENTE and gasto.borrado_en is None and not es_otro:
        guardar_eleccion_pendiente(
            db, grupo, gasto, p, anots, pagos_entrada, sin_cambio, anotar_pedido,
            monto_p_fn(), deshacer_todas, categoria_antes,
        )
        return
    if p.anotar == ANOTAR_NUNCA:
        return
    if anots:
        deshacer_todas(db, anots, {}, al_eliminar=True, categoria_antes=categoria_antes)
        if gasto.borrado_en is None:
            for a in anots:
                if a.datos_pago is None and a.anotar is not False:
                    db.delete(a)
                else:
                    a.estado = ANOTACION_NO_ANOTADO
            db.flush()


def guardar_eleccion_pendiente(
    db: Session,
    grupo: GrupoDivision,
    gasto: GastoDivision,
    p: ParticipanteDivision,
    anots: list[AnotacionDivision],
    pagos_entrada: Any,
    sin_cambio: object,
    anotar_pedido: Any,
    monto_p: Decimal,
    deshacer_todas: Callable[..., None],
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
) -> None:
    """
    Valida y guarda la elección de pago/anotar de quien carga o edita un gasto pendiente.
    No crea compras ni movimientos de deuda: deja anotaciones en estado no_anotado para aprobar.
    """
    tiene_pago_in = pagos_entrada is not sin_cambio and bool(pagos_entrada[0])
    if p.anotar == ANOTAR_NUNCA:
        if anotar_pedido is True or tiene_pago_in:
            raise ErrorDivision(errores.GRUPO_SIN_ANOTAR, 400)
        return

    if pagos_entrada is sin_cambio and anotar_pedido is sin_cambio:
        if anots:
            deshacer_todas(db, anots, {}, al_eliminar=True, categoria_antes=categoria_antes)
            for a in anots:
                if a.datos_pago is None and a.anotar is not False:
                    db.delete(a)
                else:
                    a.estado = ANOTACION_NO_ANOTADO
            db.flush()
        return

    if tiene_pago_in and monto_p == CERO:
        raise ErrorDivision(errores.PAGO_SIN_PONER, 400)

    anot0 = next((a for a in anots if a.medio == 0), None)
    if tiene_pago_in:
        anotar_val: Optional[bool] = True
    elif anotar_pedido in (True, False):
        anotar_val = anotar_pedido
    elif anot0 is not None and anot0.anotar is not None:
        anotar_val = anot0.anotar
    else:
        anotar_val = True if p.anotar == ANOTAR_SIEMPRE else None

    lista: list[dict[str, Any]] = []
    if anotar_val is True and tiene_pago_in:
        lista_in, resto_in = pagos_entrada
        lista = am._validar_suma_medios(
            [dict(d) for d in lista_in], monto_p, resto_in, restaurando=False
        )
        for d in lista:
            monto_i = Decimal(str(d["monto"])).quantize(CENTAVO) if "monto" in d else monto_p
            if d.get("transaccion_id"):
                _validar_enganchada(db, p.usuario_id, UUID(d["transaccion_id"]), gasto, monto_i)
            else:
                ac.resolver_forma_pago(db, p.usuario_id, d, gasto.moneda)

    pagadas_prev = ap.recolectar_cuotas_pagadas_anots(db, anots) if anots else {}
    if lista:
        ap.controlar_cambio_pago_resumen(
            pagadas_prev, lista, es_otro=False,
            pagos_entrada=pagos_entrada, sin_cambio=sin_cambio,
        )

    if anots:
        deshacer_todas(db, anots, {}, al_eliminar=True, categoria_antes=categoria_antes)

    por_medio = {a.medio: a for a in anots}
    if lista:
        vivas: list[AnotacionDivision] = []
        for i, datos_i in enumerate(lista):
            anot = por_medio.get(i)
            if anot is None:
                anot = AnotacionDivision(
                    grupo_id=grupo.id,
                    participante_id=p.id,
                    usuario_id=p.usuario_id,
                    gasto_id=gasto.id,
                    medio=i,
                    estado=ANOTACION_NO_ANOTADO,
                    anotar=True,
                    datos_pago=dict(datos_i),
                )
                db.add(anot)
            else:
                anot.estado = ANOTACION_NO_ANOTADO
                anot.anotar = True
                anot.datos_pago = dict(datos_i)
            vivas.append(anot)
        for a in anots:
            if a.medio >= len(lista):
                db.delete(a)
        db.flush()
        ap.conservar_pagadas_en_pendiente(db, vivas, pagadas_prev)
        return

    if anotar_val is False or anotar_pedido is True:
        if anot0 is None:
            anot0 = AnotacionDivision(
                grupo_id=grupo.id,
                participante_id=p.id,
                usuario_id=p.usuario_id,
                gasto_id=gasto.id,
                medio=0,
                estado=ANOTACION_NO_ANOTADO,
                anotar=anotar_val,
            )
            db.add(anot0)
        else:
            anot0.estado = ANOTACION_NO_ANOTADO
            anot0.anotar = anotar_val
            if pagos_entrada is not sin_cambio:
                anot0.datos_pago = None
        if pagos_entrada is not sin_cambio:
            for a in anots:
                if a.medio > 0:
                    db.delete(a)
        db.flush()
        ap.conservar_pagadas_en_pendiente(db, [anot0], pagadas_prev)
        return

    vivas_rest: list[AnotacionDivision] = []
    for a in anots:
        borrar = pagos_entrada is not sin_cambio or (a.datos_pago is None and a.anotar is not False)
        if borrar and (a.medio > 0 or not pagadas_prev):
            db.delete(a)
        else:
            a.estado = ANOTACION_NO_ANOTADO
            if pagos_entrada is not sin_cambio:
                a.datos_pago = None
            vivas_rest.append(a)
    db.flush()
    if pagadas_prev:
        if not vivas_rest:
            anot0 = AnotacionDivision(
                grupo_id=grupo.id,
                participante_id=p.id,
                usuario_id=p.usuario_id,
                gasto_id=gasto.id,
                medio=0,
                estado=ANOTACION_NO_ANOTADO,
                anotar=anotar_val,
            )
            db.add(anot0)
            db.flush()
            vivas_rest = [anot0]
        ap.conservar_pagadas_en_pendiente(db, vivas_rest, pagadas_prev)


def sincronizar_gasto_participante(
    db: Session,
    grupo: GrupoDivision,
    gasto: GastoDivision,
    p: ParticipanteDivision,
    *,
    es_otro: bool,
    sincronizar_uno: Callable[..., None],
    deshacer_todas: Callable[..., None],
    pagos_p: Any,
    anotar_p: Any,
    ref_hoy: date,
    al_restaurar: bool,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
) -> bool:
    """
    Sincroniza a un participante. Si es otro (no quien hizo la acción), nunca frena con
    ErrorDivision y devuelve True si pasó a falta_pago con esta acción.
    """
    anots_antes = am.buscar_anotaciones(db, gasto.id, p.id, p.usuario_id)
    if esta_congelada(anots_antes):
        return False

    anot0_antes = next((a for a in anots_antes if a.medio == 0), None)
    era_falta = anot0_antes is not None and anot0_antes.estado == ANOTACION_FALTA_PAGO

    if not es_otro:
        sincronizar_uno(
            db, grupo, gasto, p, pagos_p, ref_hoy, al_restaurar=al_restaurar,
            categoria_antes=categoria_antes, anotar_pedido=anotar_p, es_otro=False,
        )
        return False

    try:
        with db.begin_nested():
            sincronizar_uno(
                db, grupo, gasto, p, pagos_p, ref_hoy, al_restaurar=al_restaurar,
                categoria_antes=categoria_antes, anotar_pedido=anotar_p, es_otro=True,
            )
    except ErrorDivision:
        anots_act = am.buscar_anotaciones(db, gasto.id, p.id, p.usuario_id)
        if anots_act:
            deshacer_todas(db, anots_act, {}, al_eliminar=True, categoria_antes=categoria_antes)
            db.flush()
        sincronizar_uno(
            db, grupo, gasto, p, pagos_p, ref_hoy, al_restaurar=True,
            categoria_antes=categoria_antes, anotar_pedido=anotar_p, es_otro=True,
        )

    if gasto.estado != GASTO_FIRME or gasto.borrado_en is not None:
        return False
    anot0_desp = next(
        (a for a in am.buscar_anotaciones(db, gasto.id, p.id, p.usuario_id) if a.medio == 0), None
    )
    es_falta = anot0_desp is not None and anot0_desp.estado == ANOTACION_FALTA_PAGO
    return es_falta and not era_falta
