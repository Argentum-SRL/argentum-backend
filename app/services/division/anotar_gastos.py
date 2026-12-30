"""
Anotación de gastos de un grupo en las finanzas propias de cada participante con cuenta (7.14 D2).

Cada gasto firme y sin borrar se sincroniza deshaciendo lo anterior y rehaciendo en la misma
transacción de base: compra(s) por lo puesto, par de neto cero si D > 0 (uno por cuota si hay
cuotas), "Pagó otro" + "Te cubrieron" de neto cero si D < 0 y un movimiento único en la deuda.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.deuda import ROL_PEDIDO
from app.models.division import (
    ANOTACION_NO_ANOTADO,
    ANOTACION_POR_DECIDIR,
    ANOTACION_SOLO_DEUDA,
    ANOTAR_NUNCA,
    ANOTAR_SIEMPRE,
    GASTO_FIRME,
    AnotacionDivision,
    GastoDivision,
    GrupoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import TipoTransaccion, Transaccion
from app.services import reintegro_service, transaccion_service
from app.services.deudas import deudas_de_grupo
from app.services.division import (
    anotar_categorias as cg, anotar_cuentas as ac, anotar_medios as am,
    anotar_pagadas as ap, anotar_tolerante as at, errores,
)
from app.services.division.anotar_formas import seguir_a_las_compras
from app.services.division.anotar_pares import crear_descuento_de_mas, crear_pares_prestado
from app.services.division.anotar_reintegro import (
    aplicar_reintegros_medios,
    es_repartido_de,
    reintegro_de_compra,
)
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.fila_manual_service import crear_fila_manual
from app.services.pago_resumen_compra_service import rehacer_pagos
from app.services.transaccion_de_grupo import quitar_fila_marcada, registrar_cuotas_pagadas
from app.utils.fecha import hoy_argentina

SIN_CAMBIO = object()


def _decidir_anotar(
    preferencia: str, anot: Optional[AnotacionDivision], anotar_pedido: Any, pagos_entrada: Any
) -> Optional[bool]:
    """1) lo que se mandó (mi_pago/mis_pagos cuentan como True); 2) lo ya decidido; 3) preferencia."""
    if pagos_entrada is not SIN_CAMBIO and pagos_entrada[0]:
        return True
    if anotar_pedido in (True, False):
        return anotar_pedido
    if anot is not None and anot.anotar is not None:
        return anot.anotar
    return True if preferencia == ANOTAR_SIEMPRE else None


def _deshacer_anotacion(
    db: Session, anot: AnotacionDivision, *, conservar_compra_id: Optional[UUID] = None,
    al_eliminar: bool = False, rehaciendo: bool = False,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> None:
    """
    Quita las filas creadas y suelta la enganchada. Quitar una compra con reintegro o con cuotas
    prepagadas frena, salvo al eliminar el gasto: ahí se anota en datos_pago para el restaurar,
    igual que las categorías elegidas a mano. Rehaciendo, los pagos del resumen quedan como están: la
    compra vuelve enseguida con sus cuotas pagadas.
    """
    if al_eliminar:
        gasto = db.get(GastoDivision, anot.gasto_id)
        cg.guardar_elegidas(anot, cg.categorias_elegidas(db, anot, gasto, categoria_antes))
    compra_creada: Optional[Transaccion] = None
    if anot.transaccion_creada and anot.transaccion_id and anot.transaccion_id != conservar_compra_id:
        compra_creada = db.get(Transaccion, anot.transaccion_id)
        reintegro = reintegro_de_compra(db, compra_creada) if compra_creada is not None else None
        prepagada = compra_creada is not None and ac.esta_prepagada(db, compra_creada)
        if not al_eliminar and prepagada:
            # El prepago es otro movimiento: rehacer la compra contaría esa plata dos veces.
            raise ErrorDivision(errores.PAGO_PREPAGADO, 400)
        if not al_eliminar and reintegro is not None:
            raise ErrorDivision(errores.PAGO_CON_REINTEGRO, 400)
        if reintegro is not None:
            anot.datos_pago = {**(anot.datos_pago or {}), "reintegro": reintegro}
        if prepagada:
            anot.datos_pago = {**(anot.datos_pago or {}), "prepagada": True}

    for tx in db.scalars(
        select(Transaccion).where(Transaccion.anotacion_division_id == anot.id)
    ).all():
        if tx.id == conservar_compra_id or (compra_creada is not None and tx.id == compra_creada.id):
            continue
        if not anot.transaccion_creada and tx.id == anot.transaccion_id:
            tx.anotacion_division_id = None
            continue
        quitar_fila_marcada(db, tx)

    if compra_creada is not None:
        registrar_cuotas_pagadas(db, anot, compra_creada)
        compra_creada.anotacion_division_id = None
        anot.transaccion_id = None
        anot.transaccion_creada = False
        db.flush()
        transaccion_service.eliminar_transaccion(
            db, compra_creada.usuario_id, compra_creada.id, commit=False, conservar_pagos=rehaciendo
        )
    elif conservar_compra_id is None:
        anot.transaccion_id = None
        anot.transaccion_creada = False

    anot.cuenta_id = None
    db.flush()
    ac.quitar_movimiento_de_anotacion(db, anot)


def quitar_anotacion(
    db: Session, anot: AnotacionDivision, *, borrar: bool = True
) -> None:
    """Deshace lo anotado por un gasto; borra la anotación o la deja como no_anotado."""
    _deshacer_anotacion(db, anot, al_eliminar=True)
    if borrar:
        db.delete(anot)
    else:
        anot.estado = ANOTACION_NO_ANOTADO
    db.flush()


def _montos_participante(
    db: Session, gasto: GastoDivision, pid: UUID
) -> tuple[Decimal, Decimal, Decimal]:
    """(P, Q, D): lo que puse de verdad (A + mi ajuste), mi parte efectiva y la diferencia en deuda."""
    q_a = select(func.coalesce(func.sum(PagadorGastoDivision.monto), 0)).where(
        PagadorGastoDivision.gasto_id == gasto.id, PagadorGastoDivision.participante_id == pid
    )
    q_q = select(
        func.coalesce(
            func.sum(
                ParteGastoDivision.monto + ParteGastoDivision.ajuste - ParteGastoDivision.reintegro
            ),
            0,
        )
    ).where(ParteGastoDivision.gasto_id == gasto.id, ParteGastoDivision.participante_id == pid)
    a = Decimal(str(db.scalar(q_a) or 0)).quantize(CENTAVO)
    q = Decimal(str(db.scalar(q_q) or 0)).quantize(CENTAVO)
    x_mio = (
        Decimal(str(gasto.ajuste_monto)).quantize(CENTAVO)
        if gasto.ajuste_monto is not None and gasto.ajuste_participante_id == pid
        else CERO
    )
    p = (a + x_mio).quantize(CENTAVO)
    puso_grupo = p if gasto.ajuste_compartido else a
    r = Decimal(str(gasto.reintegro_monto)).quantize(CENTAVO) if es_repartido_de(gasto, pid) else CERO
    return p, q, (puso_grupo - r - q).quantize(CENTAVO)


def _deshacer_todas(
    db: Session, anots: list[AnotacionDivision], conservar: dict[int, Transaccion], *,
    al_eliminar: bool = False, rehaciendo: bool = False,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]] = None,
) -> None:
    """Deshace las anotaciones; al final, la que tiene el movimiento de la deuda."""
    for a in sorted(anots, key=lambda x: (x.movimiento_deuda_id is not None, -x.medio)):
        cand = conservar.get(a.medio)
        _deshacer_anotacion(
            db, a, conservar_compra_id=cand.id if cand is not None else None,
            al_eliminar=al_eliminar, rehaciendo=rehaciendo, categoria_antes=categoria_antes,
        )


def _sincronizar_participante(
    db: Session, grupo: GrupoDivision, gasto: GastoDivision, p: ParticipanteDivision,
    pagos_entrada: Any, hoy: date, *, al_restaurar: bool,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
    anotar_pedido: Any = SIN_CAMBIO, es_otro: bool = False,
) -> None:
    usuario_id = p.usuario_id
    anots = am.buscar_anotaciones(db, gasto.id, p.id, usuario_id)
    if at.esta_congelada(anots):
        return
    anot0 = next((a for a in anots if a.medio == 0), None)
    if gasto.estado != GASTO_FIRME or gasto.borrado_en is not None:
        at.sincronizar_no_firme(
            db, grupo, gasto, p, anots, pagos_entrada, SIN_CAMBIO, anotar_pedido, es_otro,
            lambda: _montos_participante(db, gasto, p.id)[0], _deshacer_todas, categoria_antes,
        )
        return

    tiene_pago_in = pagos_entrada is not SIN_CAMBIO and bool(pagos_entrada[0])
    if p.anotar == ANOTAR_NUNCA:
        if anotar_pedido is True or tiene_pago_in:
            raise ErrorDivision(errores.GRUPO_SIN_ANOTAR, 400)
        return

    monto_p, monto_q, delta = _montos_participante(db, gasto, p.id)
    if tiene_pago_in and monto_p == CERO:
        raise ErrorDivision(errores.PAGO_SIN_PONER, 400)
    if monto_p == CERO and monto_q == CERO:
        if anots:
            prepagos_v = {
                a.medio: ac.prepago_vivo(db, dict(a.datos_pago or {})) for a in anots
            }
            _deshacer_todas(db, anots, {})
            ap.cerrar_anotaciones_sin_parte(db, anots, prepagos_v)
        return

    anotar_val = _decidir_anotar(p.anotar, anot0, anotar_pedido, pagos_entrada)
    if anotar_val is not True:
        estado_sin = ANOTACION_POR_DECIDIR if anotar_val is None else ANOTACION_SOLO_DEUDA
        if anot0 is None:
            anot0 = AnotacionDivision(
                grupo_id=grupo.id, participante_id=p.id, usuario_id=usuario_id,
                gasto_id=gasto.id, medio=0, estado=estado_sin, anotar=anotar_val,
            )
            db.add(anot0)
            db.flush()
            anots = [anot0]
        else:
            _deshacer_todas(
                db, anots, {}, al_eliminar=True, categoria_antes=categoria_antes
            )
            for a in anots:
                a.anotar = anotar_val
                a.estado = estado_sin
        if delta != CERO:
            deuda = deudas_de_grupo.deuda_de_grupo(
                db, usuario_id, grupo.id, grupo.nombre, gasto.moneda, gasto.fecha
            )
            mov = deudas_de_grupo.mover(db, deuda, delta, gasto.fecha, nota=gasto.descripcion)
            anot0.movimiento_deuda_id = mov.id if mov else None
        anot0.estado = estado_sin
        db.flush()
        return

    volviendo = (
        anot0 is not None
        and pagos_entrada is SIN_CAMBIO
        and (
            anot0.anotar is not True
            or anot0.estado in (ANOTACION_NO_ANOTADO, ANOTACION_POR_DECIDIR, ANOTACION_SOLO_DEUDA)
        )
    )
    restaurando = al_restaurar or volviendo
    if pagos_entrada is not SIN_CAMBIO:
        anots = seguir_a_las_compras(db, anots, pagos_entrada[0])
    info = am.extraer_previos(db, anots, gasto, categoria_antes)
    lista, guardados = am.resolver_lista_objetivo(
        pagos_entrada, SIN_CAMBIO, monto_p, info, restaurando=restaurando
    )
    am.controlar_guardas_previas(gasto, p, anots, lista, info["prepagos"])
    conservar, formas, fallo_forma = am.resolver_formas_y_conservar(
        db, usuario_id, gasto, monto_p, lista, anots, info["previos"], restaurando=restaurando
    )
    if fallo_forma:
        lista, conservar, formas = [], {}, {}
    pagadas_por_medio = ap.recolectar_cuotas_pagadas(
        db, anots, info["cuotas_pagadas"], conservar, rehaciendo=True
    )
    ap.controlar_cambio_pago_resumen(
        pagadas_por_medio, lista, es_otro=es_otro,
        pagos_entrada=pagos_entrada, sin_cambio=SIN_CAMBIO,
    )
    fechas_por_medio = {a.medio: (a.datos_pago or {}).get("fechas_prepago") for a in anots}
    _deshacer_todas(db, anots, conservar, rehaciendo=True)
    activas = am.preparar_anotaciones_activas(
        db, grupo, gasto, p, anots, lista, conservar, info["prepagos"], fechas_por_medio
    )
    anot0 = activas[0]
    cat_default = ac.categoria_egreso_por_nombre(db, gasto.categoria, gasto.subcategoria)

    compras: list[Transaccion] = []
    montos_c: list[Decimal] = []
    falta_pago = False
    if monto_p > CERO:
        if not lista:
            falta_pago = True
        else:
            compras, montos_c, falta_pago = am.crear_o_enganchar_compras(
                db, grupo, gasto, usuario_id, monto_p, lista, activas, conservar, formas,
                info["categorias"], cat_default, info["presupuestos"], restaurando=restaurando,
            )
    pagos_a_rehacer = ap.restaurar_y_conservar_pagadas(
        db, compras, activas, conservar, pagadas_por_medio
    )

    reint_idx, r_repartido = aplicar_reintegros_medios(
        db, gasto, p, compras, activas, guardados, info["recibe_idx"], restaurando=restaurando
    )
    rehacer_pagos(db, pagos_a_rehacer)

    deuda, mov = None, None
    if delta != CERO:
        deuda = deudas_de_grupo.deuda_de_grupo(
            db, usuario_id, grupo.id, grupo.nombre, gasto.moneda, gasto.fecha
        )
        mov = deudas_de_grupo.mover(db, deuda, delta, gasto.fecha, nota=gasto.descripcion)
        anot0.movimiento_deuda_id = mov.id if mov else None

    sin_cuenta = False
    if delta > CERO and compras and mov is not None:
        plan = am.planear_medios(montos_c, monto_p, delta, r_repartido, reint_idx)
        for compra, anot_i, par_i in zip(compras, activas, plan.pares):
            if par_i > CERO:
                if not crear_pares_prestado(
                    db, usuario_id, gasto, compra, deuda, mov, par_i, anot_i, hoy
                ):
                    sin_cuenta = True
        if plan.descuento_de_mas > CERO:
            if not crear_descuento_de_mas(
                db, usuario_id, gasto, compras[0], deuda, mov, plan.descuento_de_mas, anot0, hoy
            ):
                sin_cuenta = True
    elif delta < CERO and mov is not None:
        b_auto = ac.cuenta_automatica(db, usuario_id, gasto.moneda, deuda)
        if b_auto is None:
            sin_cuenta = True
        else:
            abs_d = -delta
            cat_otro = cg.categoria_de_otro(db, info["elegidas"], gasto)
            presu_otro = cg.presupuesto_de_otro(db, usuario_id, info["elegidas"])
            crear_fila_manual(
                db, usuario_id, b_auto, tipo=TipoTransaccion.EGRESO, monto=abs_d,
                moneda=gasto.moneda, fecha=gasto.fecha,
                descripcion=f"Pagó otro: {gasto.descripcion}",
                categoria_id=cat_otro[0], subcategoria_id=cat_otro[1], hoy=hoy, anotacion_id=anot0.id,
                cuenta_como_gasto=True,
                presupuesto_id=presu_otro[0], excluir_presupuestos=presu_otro[1],
            )
            tx_ped = deudas_de_grupo.agregar_fila(
                db, deuda, mov, b_auto, ROL_PEDIDO, abs_d, gasto.fecha,
                f"Te cubrieron: {gasto.descripcion}", hoy,
            )
            if tx_ped is not None:
                tx_ped.anotacion_division_id = anot0.id
            if anot0.cuenta_id is None:
                anot0.cuenta_id = b_auto.id

    if falta_pago or sin_cuenta:  # Falta alguna fila: su categoría espera en la anotación.
        cg.guardar_elegidas(anot0, info["elegidas"].get(0, {}))
    if compras:
        reintegro_service.ajustar_reintegro_de_mas(db, compras[0])
    estado = ac.estado_final(falta_pago, sin_cuenta)
    for a in activas:
        a.estado = estado
    db.flush()


def sincronizar_gasto(
    db: Session, grupo: GrupoDivision, gasto: GastoDivision, mi_pago: Any = SIN_CAMBIO,
    *, mis_pagos: Any = SIN_CAMBIO, resto_sin_anotar: bool = False,
    usuario_pago_id: Optional[UUID] = None, al_restaurar: bool = False,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]] = None,
    anotar: Any = SIN_CAMBIO, solo_usuario_id: Optional[UUID] = None,
    hoy: Optional[date] = None,
) -> list[ParticipanteDivision]:
    """
    Sincroniza el gasto en cada participante activo con cuenta (o solo `solo_usuario_id`).
    Para los demás nunca frena; devuelve quienes pasaron a falta_pago con esta acción.
    """
    ref_hoy = hoy or hoy_argentina()
    quien_pago = usuario_pago_id
    pagos_quien = am.normalizar_entrada_pagos(mi_pago, mis_pagos, resto_sin_anotar, SIN_CAMBIO)
    participantes = db.scalars(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id.is_not(None),
            ParticipanteDivision.activo.is_(True),
        ).order_by(ParticipanteDivision.usuario_id)  # mismo orden de bloqueo en todo grupo
    ).all()
    pasaron_falta: list[ParticipanteDivision] = []
    for p in participantes:
        if solo_usuario_id is not None and p.usuario_id != solo_usuario_id:
            continue
        es_otro = quien_pago is None or p.usuario_id != quien_pago
        pagos_p = SIN_CAMBIO if es_otro else pagos_quien
        anotar_p = SIN_CAMBIO if es_otro else anotar
        if at.sincronizar_gasto_participante(
            db, grupo, gasto, p, es_otro=es_otro,
            sincronizar_uno=_sincronizar_participante, deshacer_todas=_deshacer_todas,
            pagos_p=pagos_p, anotar_p=anotar_p, ref_hoy=ref_hoy,
            al_restaurar=al_restaurar, categoria_antes=categoria_antes,
        ):
            pasaron_falta.append(p)
    return pasaron_falta
