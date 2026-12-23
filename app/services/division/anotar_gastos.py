"""
Anotación de gastos de un grupo en las finanzas propias de cada participante con cuenta (7.14 D2).

Cada gasto firme y sin borrar se sincroniza deshaciendo lo anterior y rehaciendo en la misma
transacción de base: compra por A, par de neto cero si D > 0 (uno por cuota si hay cuotas),
"Pagó otro" + "Te cubrieron" de neto cero si D < 0 y un movimiento con signo en la deuda del grupo.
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
    ANOTACION_ANOTADO,
    ANOTACION_FALTA_PAGO,
    ANOTACION_NO_ANOTADO,
    ANOTACION_POR_DECIDIR,
    ANOTACION_SIN_CUENTA,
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
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.services import reintegro_service, transaccion_service
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac, errores
from app.services.division.anotar_formas import (
    _misma_forma,
    _misma_plata,
    _mismo_pago,
    _validar_enganchada,
)
from app.services.division.anotar_pares import crear_pares_prestado
from app.services.division.anotar_reintegro import (
    disponible_de,
    es_repartido_de,
    poner_reintegro,
    reintegro_de_compra,
    reintegro_que_va,
)
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.fila_manual_service import crear_fila_manual
from app.utils.fecha import hoy_argentina

SIN_CAMBIO = object()


def _buscar_anotacion(db: Session, gasto_id: UUID, pid: UUID) -> Optional[AnotacionDivision]:
    return db.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == gasto_id, AnotacionDivision.participante_id == pid
        )
    ).scalar_one_or_none()


def _decidir_anotar(
    preferencia: str, anot: Optional[AnotacionDivision], anotar_pedido: Any, mi_pago: Any
) -> Optional[bool]:
    """1) lo que se mandó (mi_pago cuenta como True); 2) lo ya decidido; 3) la preferencia."""
    if mi_pago is not SIN_CAMBIO and mi_pago is not None:
        return True
    if anotar_pedido in (True, False):
        return anotar_pedido
    if anot is not None and anot.anotar is not None:
        return anot.anotar
    return True if preferencia == ANOTAR_SIEMPRE else None


def _deshacer_anotacion(
    db: Session, anot: AnotacionDivision, *, conservar_compra_id: Optional[UUID] = None,
    al_eliminar: bool = False,
) -> None:
    """
    Quita las filas creadas y suelta la enganchada. Quitar una compra con reintegro o con cuotas
    prepagadas frena, salvo al eliminar el gasto: ahí se anota en datos_pago para el restaurar.
    """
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
        transaccion_service.quitar_fila_marcada(db, tx)

    if compra_creada is not None:
        compra_creada.anotacion_division_id = None
        anot.transaccion_id = None
        anot.transaccion_creada = False
        db.flush()
        transaccion_service.eliminar_transaccion(
            db, compra_creada.usuario_id, compra_creada.id, commit=False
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
    """(A, Q, D): lo que puse, mi parte y la diferencia. Un reintegro repartido baja Q y D."""
    q_a = select(func.coalesce(func.sum(PagadorGastoDivision.monto), 0)).where(
        PagadorGastoDivision.gasto_id == gasto.id, PagadorGastoDivision.participante_id == pid
    )
    q_q = select(
        func.coalesce(func.sum(ParteGastoDivision.monto - ParteGastoDivision.reintegro), 0)
    ).where(ParteGastoDivision.gasto_id == gasto.id, ParteGastoDivision.participante_id == pid)
    a = Decimal(str(db.scalar(q_a) or 0)).quantize(CENTAVO)
    q = Decimal(str(db.scalar(q_q) or 0)).quantize(CENTAVO)
    r = Decimal(str(gasto.reintegro_monto)) if es_repartido_de(gasto, pid) else CERO
    return a, q, (a - r - q).quantize(CENTAVO)


def _sincronizar_participante(
    db: Session, grupo: GrupoDivision, gasto: GastoDivision, p: ParticipanteDivision,
    mi_pago: Any, hoy: date, *, al_restaurar: bool,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
    anotar_pedido: Any = SIN_CAMBIO,
) -> None:
    usuario_id = p.usuario_id
    anot = _buscar_anotacion(db, gasto.id, p.id)
    if gasto.estado != GASTO_FIRME or gasto.borrado_en is not None:
        if p.anotar == ANOTAR_NUNCA:
            return
        if anot is not None:
            _deshacer_anotacion(db, anot, al_eliminar=True)
            if gasto.borrado_en is None and anot.datos_pago is None:
                db.delete(anot)
                db.flush()
        return

    if p.anotar == ANOTAR_NUNCA:
        if anotar_pedido is True or (mi_pago is not SIN_CAMBIO and mi_pago is not None):
            raise ErrorDivision(errores.GRUPO_SIN_ANOTAR, 400)
        return

    monto_a, monto_q, delta = _montos_participante(db, gasto, p.id)
    if mi_pago is not SIN_CAMBIO and mi_pago is not None and monto_a == CERO:
        raise ErrorDivision(errores.PAGO_SIN_PONER, 400)
    if monto_a == CERO and monto_q == CERO:
        if anot is not None:
            previo_v = dict(anot.datos_pago) if anot.datos_pago else {}
            prepago_v = ac.prepago_vivo(db, previo_v)
            _deshacer_anotacion(db, anot)
            if prepago_v is None:
                db.delete(anot)
            else:  # Si vuelve a entrar, hay que saber que ya lo prepagó.
                anot.datos_pago, anot.estado = {"prepago_id": prepago_v}, ANOTACION_ANOTADO
            db.flush()
        return

    anotar_val = _decidir_anotar(p.anotar, anot, anotar_pedido, mi_pago)
    if anotar_val is not True:
        estado_sin = ANOTACION_POR_DECIDIR if anotar_val is None else ANOTACION_SOLO_DEUDA
        if anot is None:
            anot = AnotacionDivision(
                grupo_id=grupo.id, participante_id=p.id, usuario_id=usuario_id,
                gasto_id=gasto.id, estado=estado_sin, anotar=anotar_val,
            )
            db.add(anot)
            db.flush()
        else:
            _deshacer_anotacion(db, anot, al_eliminar=True)
            anot.anotar = anotar_val
        if delta != CERO:
            deuda = deudas_de_grupo.deuda_de_grupo(
                db, usuario_id, grupo.id, grupo.nombre, gasto.moneda, gasto.fecha
            )
            mov = deudas_de_grupo.mover(db, deuda, delta, gasto.fecha, nota=gasto.descripcion)
            anot.movimiento_deuda_id = mov.id if mov else None
        anot.estado = estado_sin
        db.flush()
        return

    volviendo = (
        anot is not None
        and mi_pago is SIN_CAMBIO
        and (
            anot.anotar is not True
            or anot.estado in (ANOTACION_NO_ANOTADO, ANOTACION_POR_DECIDIR, ANOTACION_SOLO_DEUDA)
        )
    )
    restaurando = al_restaurar or volviendo

    previo = dict(anot.datos_pago) if anot is not None and anot.datos_pago else {}
    previo.pop("reintegro_de_mas", None)
    guardado, prepagada = previo.pop("reintegro", None), previo.pop("prepagada", False)
    prepago = ac.prepago_vivo(db, previo)

    if mi_pago is SIN_CAMBIO:
        # Lo prepagado ya salió de la cuenta: al restaurar no se vuelve a crear la compra.
        datos_pago = previo if previo and monto_a > CERO and not prepagada else None
    else:
        datos_pago, guardado = ac.normalizar_pago(mi_pago), None
    if (
        anot is not None and anot.transaccion_id is not None and not anot.transaccion_creada
        and es_repartido_de(gasto, p.id)
        and (datos_pago or {}).get("transaccion_id") != str(anot.transaccion_id)
    ):
        # El reintegro repartido está en esa compra: no se cambia por otra sin quitarlo antes.
        raise ErrorDivision(errores.PAGO_CON_REINTEGRO, 400)
    if (
        prepago is not None and not anot.transaccion_creada
        and datos_pago is not None and not datos_pago.get("transaccion_id")
    ):
        # Lo prepagado ya cuenta como gasto: otra compra contaría esa plata dos veces.
        raise ErrorDivision(errores.PAGO_YA_PREPAGADO, 400)
    cat_id, subcat_id = ac.categoria_que_va(db, anot, gasto, categoria_antes)

    conservar_compra: Optional[Transaccion] = None
    forma: Optional[tuple[UUID, Optional[UUID], MetodoPago, int]] = None
    cand = (
        db.get(Transaccion, anot.transaccion_id)
        if anot is not None and anot.transaccion_creada and anot.transaccion_id else None
    )
    if not _misma_plata(cand, monto_a, gasto):
        cand = None
    con_forma = datos_pago is not None and not datos_pago.get("transaccion_id")
    if con_forma and cand is not None and _mismo_pago(datos_pago, previo):
        # No cambió la plata: la compra sigue como está, aunque la cuenta ya no se use.
        conservar_compra = cand
    elif con_forma and monto_a > CERO:
        try:
            forma = ac.resolver_forma_pago(db, usuario_id, datos_pago, gasto.moneda)
        except ErrorDivision:
            if not restaurando:
                raise
            datos_pago = None
        if forma is not None and cand is not None and _misma_forma(db, cand, forma):
            conservar_compra = cand

    if anot is None:
        anot = AnotacionDivision(
            grupo_id=grupo.id, participante_id=p.id, usuario_id=usuario_id,
            gasto_id=gasto.id, estado=ANOTACION_ANOTADO, anotar=True, datos_pago=datos_pago,
        )
        db.add(anot)
        db.flush()
    else:
        _deshacer_anotacion(db, anot, conservar_compra_id=conservar_compra.id if conservar_compra else None)
        if conservar_compra is not None and anot.datos_pago and "fechas_prepago" in anot.datos_pago:
            datos_pago = {**(datos_pago or {}), "fechas_prepago": anot.datos_pago["fechas_prepago"]}
        anot.anotar = True
        anot.datos_pago = (
            datos_pago if prepago is None else {**(datos_pago or {}), "prepago_id": prepago}
        )

    compra, falta_pago = conservar_compra, False
    if monto_a > CERO:
        if datos_pago is None:
            falta_pago = True
        elif datos_pago.get("transaccion_id"):
            try:
                compra = _validar_enganchada(db, usuario_id, UUID(datos_pago["transaccion_id"]), gasto, monto_a)
            except ErrorDivision:
                if not restaurando:
                    raise
                falta_pago, compra = True, None
            else:
                compra.anotacion_division_id = anot.id
                anot.transaccion_id, anot.transaccion_creada, anot.cuenta_id = compra.id, False, compra.billetera_id
        else:
            desc_compra = f"{gasto.descripcion} ({grupo.nombre})"
            if compra is None:
                compra = ac.crear_compra(
                    db, usuario_id, desc_compra, monto_a, gasto.moneda, gasto.fecha,
                    cat_id, subcat_id, forma, anot.id,
                )
            else:
                ac.actualizar_descripcion_compra(db, compra, desc_compra)
                if (compra.categoria_id, compra.subcategoria_id) != (cat_id, subcat_id):
                    ac.cambiar_categoria_compra(db, compra, cat_id, subcat_id)
            anot.transaccion_id, anot.transaccion_creada, anot.cuenta_id = compra.id, True, compra.billetera_id

    reintegro = reintegro_que_va(db, gasto, p.id, guardado) if compra is not None else None
    if reintegro is not None:
        if es_repartido_de(gasto, p.id) or Decimal(reintegro["monto"]) <= disponible_de(db, compra):
            poner_reintegro(db, compra, reintegro)

    deuda, mov = None, None
    if delta != CERO:
        deuda = deudas_de_grupo.deuda_de_grupo(db, usuario_id, grupo.id, grupo.nombre, gasto.moneda, gasto.fecha)
        mov = deudas_de_grupo.mover(db, deuda, delta, gasto.fecha, nota=gasto.descripcion)
        anot.movimiento_deuda_id = mov.id if mov else None

    sin_cuenta = False
    if delta > CERO and compra is not None and mov is not None:
        sin_cuenta = not crear_pares_prestado(db, usuario_id, gasto, compra, deuda, mov, delta, anot, hoy)
    elif delta < CERO and mov is not None:
        b_auto = ac.cuenta_automatica(db, usuario_id, gasto.moneda, deuda)
        if b_auto is None:
            sin_cuenta = True
        else:
            abs_d = -delta
            crear_fila_manual(
                db, usuario_id, b_auto, tipo=TipoTransaccion.EGRESO, monto=abs_d,
                moneda=gasto.moneda, fecha=gasto.fecha, descripcion=f"Pagó otro: {gasto.descripcion}",
                categoria_id=cat_id, subcategoria_id=subcat_id, hoy=hoy, anotacion_id=anot.id,
                cuenta_como_gasto=True,
            )
            tx_ped = deudas_de_grupo.agregar_fila(
                db, deuda, mov, b_auto, ROL_PEDIDO, abs_d, gasto.fecha,
                f"Te cubrieron: {gasto.descripcion}", hoy,
            )
            if tx_ped is not None:
                tx_ped.anotacion_division_id = anot.id
            if anot.cuenta_id is None:
                anot.cuenta_id = b_auto.id

    if compra is not None:
        reintegro_service.ajustar_reintegro_de_mas(db, compra)
    anot.estado = (
        ANOTACION_FALTA_PAGO if falta_pago else (ANOTACION_SIN_CUENTA if sin_cuenta else ANOTACION_ANOTADO)
    )
    db.flush()


def sincronizar_gasto(
    db: Session, grupo: GrupoDivision, gasto: GastoDivision, mi_pago: Any = SIN_CAMBIO,
    *, usuario_pago_id: Optional[UUID] = None, al_restaurar: bool = False,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]] = None,
    anotar: Any = SIN_CAMBIO, solo_usuario_id: Optional[UUID] = None,
    hoy: Optional[date] = None,
) -> None:
    """
    Sincroniza el gasto en las finanzas de todo participante con cuenta de Argentum (o solo de
    `solo_usuario_id`). La categoría que alguien cambió a mano en lo suyo no se pisa.
    """
    ref_hoy = hoy or hoy_argentina()
    quien_pago = usuario_pago_id if usuario_pago_id is not None else grupo.dueno_id
    participantes = db.scalars(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.usuario_id.is_not(None),
        )
    ).all()
    for p in participantes:
        if solo_usuario_id is not None and p.usuario_id != solo_usuario_id:
            continue
        pago_p = mi_pago if p.usuario_id == quien_pago else SIN_CAMBIO
        anotar_p = anotar if p.usuario_id == quien_pago else SIN_CAMBIO
        _sincronizar_participante(
            db, grupo, gasto, p, pago_p, ref_hoy, al_restaurar=al_restaurar,
            categoria_antes=categoria_antes, anotar_pedido=anotar_p,
        )
