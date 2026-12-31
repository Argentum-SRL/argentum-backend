"""
Edición de pagos del resumen de tarjeta de crédito y manejo de su diferencia vinculada.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, SessionTransaction

from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import PagoResumenRead, TransaccionUpdate
from app.services import (
    deuda_apartada_service,
    fecha_pago_tarjeta_service,
    pago_resumen_service,
    transaccion_service,
)
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_de_movimientos
from app.services.pesificacion_service import TIPO_INFORMADO
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras
from app.utils.formato import formatear_monto


def _pagos_posteriores(
    db: Session,
    pago: Transaccion,
    tarjeta_id: UUID | None,
) -> set[UUID]:
    """Devuelve los IDs de pagos confirmados de resúmenes posteriores de la misma tarjeta y moneda."""
    venc = pago.pago_resumen_vencimiento
    if tarjeta_id is None or venc is None:
        return set()

    moneda_pago = pago.moneda_original if pago.moneda_original is not None else pago.moneda
    pagos_con_cuotas = {
        row[0]
        for row in db.query(Cuota.transaccion_pago_id)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta_id,
            Cuota.transaccion_pago_id.is_not(None),
        )
        .all()
    }
    cond_tarjeta = (
        or_(
            Transaccion.tarjeta_id == tarjeta_id,
            and_(
                Transaccion.tarjeta_id.is_(None),
                Transaccion.id.in_(pagos_con_cuotas),
            ),
        )
        if pagos_con_cuotas
        else Transaccion.tarjeta_id == tarjeta_id
    )
    filas = (
        db.query(Transaccion.id)
        .filter(
            Transaccion.usuario_id == pago.usuario_id,
            Transaccion.pago_resumen_vencimiento > venc,
            or_(
                Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
                Transaccion.estado_verificacion.is_(None),
            ),
            or_(
                Transaccion.moneda_original == moneda_pago,
                and_(
                    Transaccion.moneda_original.is_(None),
                    Transaccion.moneda == moneda_pago,
                ),
            ),
            cond_tarjeta,
        )
        .all()
    )
    return {row[0] for row in filas}


def rehacer_pago_editado(db: Session, pago: Transaccion, buscar_lugar: bool) -> Decimal:
    """Deshace el pago editado y los que dependían de él, y los vuelve a aplicar. Ver _medir_de_mas."""
    return _medir_de_mas(db, pago, buscar_lugar)[1]


def _pendiente_del_pago(db: Session, pago: Transaccion, tarjeta_id: UUID | None) -> Decimal:
    """
    Lo que falta pagar en la moneda del pago hasta el último resumen que ya tiene un pago: ahí queda lo que
    este pago desplazó. En negativo, lo que quedó a favor por devoluciones.
    """
    venc = pago.pago_resumen_vencimiento
    tarjeta = db.get(TarjetaCredito, tarjeta_id) if tarjeta_id is not None and venc is not None else None
    if tarjeta is None:
        return Decimal("0")
    moneda_pago = pago.moneda_original if pago.moneda_original is not None else pago.moneda
    ids = _pagos_posteriores(db, pago, tarjeta_id)
    pagados = db.query(Transaccion.pago_resumen_vencimiento).filter(Transaccion.id.in_(ids))
    ultimo = max([venc, *(fila[0] for fila in pagados)])
    return pago_resumen_service._pendiente_hasta(db, tarjeta, moneda_pago, ultimo).total


def _a_favor(db: Session, pago: Transaccion, tarjeta_id: UUID | None) -> Decimal:
    """Las devoluciones a favor también cuentan para no pagar por encima de lo debido."""
    return max(Decimal("0"), -_pendiente_del_pago(db, pago, tarjeta_id))


def _sin_tocar_al_editar(
    db: Session,
    pago: Transaccion,
    tarjeta_id: UUID | None,
    devoluciones: set[UUID],
    apartada: deuda_apartada_service.Vencidos,
) -> set[UUID]:
    """Suma lo que sigue apartado salvo que el pago editado alcance para cubrir toda la deuda."""
    sigue = deuda_apartada_service.sigue_apartada(db, apartada)
    if not sigue or tarjeta_id is None or pago.pago_resumen_vencimiento is None:
        return devoluciones | sigue
    tarjeta = db.get(TarjetaCredito, tarjeta_id)
    if tarjeta is None:
        return devoluciones | sigue
    if pago.moneda_original is not None:
        moneda = pago.moneda_original
        monto_pago = Decimal(str(pago.monto_original)) if pago.monto_original is not None else Decimal("0")
    else:
        moneda = pago.moneda
        monto_pago = Decimal(str(pago.monto)) if pago.monto is not None else Decimal("0")
    total_todo = pago_resumen_service._pendiente_hasta(
        db, tarjeta, moneda, pago.pago_resumen_vencimiento, sin_tocar=devoluciones
    ).total
    if monto_pago >= total_todo:
        return devoluciones
    return devoluciones | sigue


def _medir_de_mas(
    db: Session,
    pago: Transaccion,
    buscar_lugar: bool,
    siempre: bool = False,
) -> tuple[Decimal, Decimal]:
    """
    Vuelve a aplicar el pago y los que dependían de él, y devuelve lo que está de más medido de dos formas:
    sin tocar los pagos posteriores y rehaciéndolos también. La segunda suma lo que sobre de esos otros pagos.
    Con buscar_lugar, si sobra se rehacen los posteriores y se cuenta lo que queda a favor por devoluciones.
    Con siempre=True los rehace aunque no sobre, para comparar dos montos con la misma medida.
    """
    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)
    devoluciones = pago_resumen_service.devoluciones_a_favor(db, tarjeta_id)
    apartada = deuda_apartada_service.deuda_apartada(db, tarjeta_id)
    otros = pago_resumen_service.deshacer_pago_resumen(db, pago)
    pago_resumen_service._reabrir_cuotas(db, {pago.id})
    db.flush()
    sin_tocar = _sin_tocar_al_editar(db, pago, tarjeta_id, devoluciones, apartada)
    solo = sobra = pago_resumen_service.reaplicar_pagos(db, [pago, *otros], tarjeta_id, sin_tocar=sin_tocar)
    if not buscar_lugar:
        return solo, sobra
    solo += _a_favor(db, pago, tarjeta_id)
    if siempre or sobra > Decimal("0"):
        posteriores = _pagos_posteriores(db, pago, tarjeta_id)
        if posteriores:
            # Incluye los pagos del primer intento por si alguno quedó sin vínculos al sobrar
            tambien = posteriores | {p.id for p in otros}
            otros = pago_resumen_service.deshacer_pago_resumen(db, pago, tambien=tambien)
            pago_resumen_service._reabrir_cuotas(db, {pago.id})
            db.flush()
            sin_tocar = _sin_tocar_al_editar(db, pago, tarjeta_id, devoluciones, apartada)
            sobra = pago_resumen_service.reaplicar_pagos(db, [pago, *otros], tarjeta_id, sin_tocar=sin_tocar)
    return solo, sobra + _a_favor(db, pago, tarjeta_id)


def cambiar_fecha_pago(db: Session, pago: Transaccion) -> None:
    """Actualiza la fecha contable de las cuotas pagadas cuando cambia la fecha del pago."""
    fecha_pago_tarjeta_service.fechar_lo_pagado(db, {pago.id})


def diferencias_del_pago(db: Session, pago: Transaccion) -> list[Transaccion]:
    """Devuelve las diferencias vinculadas a un pago del resumen, ordenadas por creación."""
    if pago.pago_resumen_vencimiento is None or pago.moneda_original is not None:
        return []
    return (
        db.query(Transaccion)
        .filter(Transaccion.pago_origen_id == pago.id)
        .order_by(Transaccion.fecha_creacion.asc())
        .all()
    )


def tipo_de_diferencia(db: Session, dif: Transaccion) -> str:
    """Identifica el tipo de diferencia según la categoría y subcategoría guardadas."""
    if dif.categoria_id is not None and dif.subcategoria_id is not None:
        cat = db.get(Categoria, dif.categoria_id)
        if cat is not None and cat.nombre.lower() == "banco":
            sub = db.get(Subcategoria, dif.subcategoria_id)
            if sub is not None:
                nombre_sub = sub.nombre.lower()
                if nombre_sub == "intereses":
                    return "intereses"
                if nombre_sub == "impuestos":
                    return "cargos_banco"
    return "compras_no_cargadas"


def _volver_atras(db: Session, punto: SessionTransaction) -> None:
    """Deshace la prueba y olvida lo leído durante ella: lo que se volvió a cargar ahí quedaría con datos de la prueba."""
    punto.rollback()
    db.expire_all()


def repartir_monto(
    db: Session,
    pago: Transaccion,
    monto_viejo: Decimal,
    cambio_moneda: bool,
) -> Decimal:
    """
    Aplica el pago editado sobre la deuda y devuelve lo que sobra como diferencia nueva.
    Trabaja sobre monto_original si el pago tiene moneda_original; si no, sobre monto.
    Espera ese campo ya puesto en el monto intentado y db.flush() hecho.
    """
    campo = "monto_original" if pago.moneda_original is not None else "monto"
    intentado = Decimal(getattr(pago, campo))
    monto_viejo = Decimal(monto_viejo)
    sube = cambio_moneda or intentado > monto_viejo
    if not sube:
        rehacer_pago_editado(db, pago, buscar_lugar=False)
        return Decimal("0")

    # Medir cuánto sobra dentro de un SAVEPOINT para volver atrás si supera la deuda
    punto = db.begin_nested()
    setattr(pago, campo, intentado)
    db.flush()
    solo, sobra = _medir_de_mas(db, pago, buscar_lugar=True)
    if sobra <= Decimal("0"):
        punto.commit()
        return Decimal("0")
    _volver_atras(db, punto)

    # Si no cambió de moneda, medir cuánto sobraba ya antes (no se corrige acá)
    if not cambio_moneda:
        punto_antes = db.begin_nested()
        setattr(pago, campo, monto_viejo)
        db.flush()
        solo_antes, sobra_antes = _medir_de_mas(db, pago, buscar_lugar=True, siempre=True)
        _volver_atras(db, punto_antes)
    else:
        solo_antes = sobra_antes = Decimal("0")

    tope = intentado if cambio_moneda else intentado - monto_viejo
    # Lo que sobra de otros pagos no es de esta suba: vale la medida más chica
    extra = max(Decimal("0"), min(solo - solo_antes, sobra - sobra_antes, tope))
    nuevo_valor = intentado - extra
    setattr(pago, campo, nuevo_valor)
    if nuevo_valor <= Decimal("0"):
        moneda_ef = pago.moneda_original if pago.moneda_original is not None else pago.moneda
        moneda_str = moneda_ef.value if hasattr(moneda_ef, "value") else str(moneda_ef)
        nom_moneda = "dólares" if moneda_str == "USD" else "pesos"
        raise HTTPException(status_code=400, detail=f"No hay nada por pagar en {nom_moneda}.")

    db.flush()
    # Si toda la suba quedó de más, el pago solo se rehace cuando todavía se debe algo que ya podía cubrir
    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)
    if (
        cambio_moneda
        or nuevo_valor != monto_viejo
        or _pendiente_del_pago(db, pago, tarjeta_id) > Decimal("0")
    ):
        rehacer_pago_editado(db, pago, buscar_lugar=True)
    return extra


@dataclass
class EdicionPago:
    """Estado previo del pago del resumen antes de aplicar la edición."""

    diferencias: list[Transaccion]
    diferencia_base: Decimal
    monto: Decimal
    moneda: Moneda
    fecha: date
    billetera_id: UUID
    metodo_pago: MetodoPago | None
    moneda_original: Moneda | None = None
    monto_original: Decimal | None = None
    descripcion: str = ""
    pasa_a_moneda_original: bool = False
    percepciones: list[Transaccion] = field(default_factory=list)


def preparar_edicion(
    db: Session,
    pago: Transaccion,
    data: TransaccionUpdate,
) -> EdicionPago:
    """Traduce el pedido de edición del pago y guarda los datos viejos antes de cambiar nada."""
    difs = diferencias_del_pago(db, pago)
    dif_vieja = sum((Decimal(d.monto) for d in difs), Decimal("0"))
    diferencia_base = dif_vieja
    monto_actual = Decimal(pago.monto)
    cambio_moneda = data.moneda is not None and data.moneda != pago.moneda
    pasa_a_moneda_original = (
        pago.moneda_original is not None
        and data.moneda is not None
        and data.moneda == pago.moneda_original
    )
    percepciones: list[Transaccion] = []

    if pago.moneda_original is not None:
        if pasa_a_moneda_original:
            if data.monto_total_pago is not None:
                dolares = data.monto_total_pago
            elif data.monto is not None:
                dolares = data.monto
            else:
                dolares = pago.monto_original
            if dolares is not None:
                data.monto = dolares
            percepciones = (
                db.query(Transaccion)
                .filter(Transaccion.pago_origen_id == pago.id)
                .all()
            )
        elif data.monto_total_pago is not None:
            data.monto = data.monto_total_pago
        diferencia_base = Decimal("0")
    elif cambio_moneda:
        if data.monto_total_pago is not None:
            total = data.monto_total_pago
        else:
            base = data.monto if data.monto is not None else monto_actual
            total = base + dif_vieja
        data.monto = total
        diferencia_base = Decimal("0")
    elif data.monto_total_pago is not None:
        if data.monto_total_pago == monto_actual + dif_vieja:
            data.monto = monto_actual
        else:
            data.monto = data.monto_total_pago
            diferencia_base = Decimal("0")

    return EdicionPago(
        diferencias=difs,
        diferencia_base=diferencia_base,
        monto=monto_actual,
        moneda=pago.moneda,
        fecha=pago.fecha,
        billetera_id=pago.billetera_id,
        metodo_pago=pago.metodo_pago,
        moneda_original=pago.moneda_original,
        monto_original=Decimal(pago.monto_original) if pago.monto_original is not None else None,
        descripcion=pago.descripcion or "",
        pasa_a_moneda_original=pasa_a_moneda_original,
        percepciones=percepciones,
    )


def _error_supera_deuda(pedido: Decimal, extra: Decimal, moneda: Moneda) -> HTTPException:
    """Arma el error 400 cuando los dólares editados superan la deuda del resumen."""
    pedido_txt = formatear_monto(pedido, moneda)
    maximo_txt = formatear_monto(pedido - extra, moneda)
    return HTTPException(
        status_code=400,
        detail=f"El pago ({pedido_txt}) no puede ser más que el total del resumen ({maximo_txt}).",
    )


def aplicar_edicion_moneda_original(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    edicion: EdicionPago,
    data: TransaccionUpdate,
    cambio_fecha: bool,
) -> None:
    """Actualiza deuda, cotización, descripción o percepción al editar un pago en pesos de deuda en dólares."""
    moneda_deuda = edicion.moneda_original
    dolares_viejos = edicion.monto_original if edicion.monto_original is not None else Decimal("0")

    if edicion.pasa_a_moneda_original:
        # Queda igual que si se hubiera pagado directamente en dólares
        pago.monto_original = None
        pago.moneda_original = None
        pago.cotizacion_aplicada = None
        pago.tipo_dolar_usado = None
        db.flush()

        dolares_nuevos = Decimal(pago.monto)
        if dolares_nuevos != dolares_viejos:
            extra = repartir_monto(db, pago, dolares_viejos, cambio_moneda=False)
            if extra > Decimal("0"):
                raise _error_supera_deuda(dolares_nuevos, extra, moneda_deuda)
        else:
            cambiar_fecha_pago(db, pago)

        for vinc in edicion.percepciones:
            transaccion_service.eliminar_transaccion(db, usuario_id, vinc.id, commit=False)
        return

    cambio_pesos = Decimal(pago.monto) != edicion.monto
    cambio_dolares = data.monto_original is not None and Decimal(data.monto_original) != dolares_viejos

    if cambio_dolares:
        dolares_nuevos = Decimal(data.monto_original)
        pago.monto_original = dolares_nuevos
        db.flush()
        extra = repartir_monto(db, pago, dolares_viejos, cambio_moneda=False)
        if extra > Decimal("0"):
            raise _error_supera_deuda(dolares_nuevos, extra, moneda_deuda)

        if edicion.monto_original is not None and pago.descripcion == edicion.descripcion:
            viejo_txt = f"({formatear_monto(edicion.monto_original, moneda_deuda)})"
            if viejo_txt in pago.descripcion:
                nuevo_txt = f"({formatear_monto(dolares_nuevos, moneda_deuda)})"
                pago.descripcion = pago.descripcion.replace(viejo_txt, nuevo_txt)
    elif cambio_fecha and not cambio_pesos:
        cambiar_fecha_pago(db, pago)

    if (cambio_pesos or cambio_dolares) and pago.monto_original:
        pago.cotizacion_aplicada = (
            Decimal(pago.monto) / Decimal(pago.monto_original)
        ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    if cambio_pesos:
        pago.tipo_dolar_usado = TIPO_INFORMADO
        fecha_pago_tarjeta_service.fechar_lo_pagado(db, {pago.id})


def ajustar_diferencia(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    edicion: EdicionPago,
    extra: Decimal,
    data: TransaccionUpdate,
) -> None:
    """Crea, actualiza o borra el movimiento de diferencia vinculado al pago editado."""
    if pago.moneda_original is not None:
        return

    monto = edicion.diferencia_base + extra
    if monto <= Decimal("0"):
        for dif in edicion.diferencias:
            transaccion_service.eliminar_transaccion(db, usuario_id, dif.id, commit=False)
        return

    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)

    if not edicion.diferencias:
        tarjeta = db.get(TarjetaCredito, tarjeta_id) if tarjeta_id is not None else None
        pago_resumen_service.registrar_diferencia(
            db,
            usuario_id,
            pago,
            tarjeta,
            monto,
            data.diferencia_tipo or "cargos_banco",
            data.diferencia_categoria_id,
            data.diferencia_subcategoria_id,
        )
        return

    # Si había más de una, queda la primera por el total y se borran las demás
    dif = edicion.diferencias[0]
    for otra_dif in edicion.diferencias[1:]:
        transaccion_service.eliminar_transaccion(db, usuario_id, otra_dif.id, commit=False)

    cambio_tipo = False
    if data.diferencia_tipo is not None:
        tipo_actual = tipo_de_diferencia(db, dif)
        if data.diferencia_tipo != tipo_actual:
            cambio_tipo = True
        elif data.diferencia_tipo == "compras_no_cargadas":
            if (
                data.diferencia_categoria_id != dif.categoria_id
                or data.diferencia_subcategoria_id != dif.subcategoria_id
            ):
                cambio_tipo = True

    if cambio_tipo:
        transaccion_service.eliminar_transaccion(db, usuario_id, dif.id, commit=False)
        tarjeta = db.get(TarjetaCredito, tarjeta_id) if tarjeta_id is not None else None
        pago_resumen_service.registrar_diferencia(
            db,
            usuario_id,
            pago,
            tarjeta,
            monto,
            data.diferencia_tipo,
            data.diferencia_categoria_id,
            data.diferencia_subcategoria_id,
        )
        return

    # Conserva id y descripción: actualiza solo los campos que cambiaron
    cambios: dict = {}
    if Decimal(dif.monto) != monto:
        cambios["monto"] = monto
    if pago.moneda != edicion.moneda and dif.moneda != pago.moneda:
        cambios["moneda"] = pago.moneda
    if pago.billetera_id != edicion.billetera_id and dif.billetera_id == edicion.billetera_id:
        cambios["billetera_id"] = pago.billetera_id
    if pago.fecha != edicion.fecha and dif.fecha == edicion.fecha:
        cambios["fecha"] = pago.fecha
    if (
        pago.metodo_pago != edicion.metodo_pago
        and dif.metodo_pago == edicion.metodo_pago
        and pago.metodo_pago is not None
        and pago.metodo_pago != MetodoPago.CREDITO
    ):
        cambios["metodo_pago"] = pago.metodo_pago

    if cambios:
        transaccion_service.actualizar_transaccion(
            db, usuario_id, dif.id, TransaccionUpdate(**cambios), commit=False
        )


def alinear_pago_editado(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    edicion: EdicionPago | None,
    data: TransaccionUpdate,
    bloqueadas: dict[UUID, Billetera],
    monto_viejo: Decimal,
    moneda_vieja: Moneda,
    fecha_vieja: date,
) -> None:
    """
    Con el pago ya editado, deja iguales la deuda, las fechas de lo que pagó y su diferencia.
    Nunca hace commit ni rollback: eso queda en transaccion_service.actualizar_transaccion.
    """
    db.flush()
    cambio_fecha = pago.fecha != fecha_vieja
    cambio_monto = pago.monto != monto_viejo
    cambio_moneda = pago.moneda != moneda_vieja
    if edicion is not None and edicion.moneda_original is not None:
        dolares_viejos = pago.monto_original
        aplicar_edicion_moneda_original(db, usuario_id, pago, edicion, data, cambio_fecha)
        if cambio_fecha or pago.monto_original != dolares_viejos:
            _avisar_lo_adelantado(db, pago)
        return

    extra = Decimal("0")
    if cambio_monto or cambio_moneda:
        extra = repartir_monto(db, pago, monto_viejo, cambio_moneda)
        if extra > Decimal("0") and transaccion_service._afecta_saldo(pago):
            billetera_pago = bloqueadas.get(pago.billetera_id) or db.get(Billetera, pago.billetera_id)
            if billetera_pago:
                # El pago descontó el total intentado; se devuelve extra porque lo descuenta la diferencia
                impacto_extra = -extra if pago.tipo == TipoTransaccion.INGRESO else extra
                aplicar_impacto_saldo(billetera_pago, impacto_extra, pago.fecha)
        if cambio_fecha and not cambio_moneda and pago.monto == monto_viejo:
            cambiar_fecha_pago(db, pago)
    elif cambio_fecha:
        cambiar_fecha_pago(db, pago)
    if edicion is not None:
        ajustar_diferencia(db, usuario_id, pago, edicion, extra, data)
    if cambio_monto or cambio_moneda or cambio_fecha:
        _avisar_lo_adelantado(db, pago)


def _avisar_lo_adelantado(db: Session, pago: Transaccion) -> None:
    """Avisa del presupuesto con la edición terminada: por este pago y los posteriores que pudo mover."""
    tarjeta_id = pago_resumen_service.tarjeta_del_pago(db, pago)
    fecha_pago_tarjeta_service.avisar_compras_adelantadas(
        db, {pago.id} | _pagos_posteriores(db, pago, tarjeta_id)
    )


def ver_pago(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    monto_total: Decimal | None = None,
    moneda: Moneda | None = None,
) -> PagoResumenRead:
    """Devuelve el total y la diferencia del pago, o calcula cómo quedaría sin guardar cambios."""
    bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])
    pago = transaccion_service.obtener_transaccion(db, usuario_id, transaccion_id)
    if pago.pago_resumen_vencimiento is None:
        raise HTTPException(status_code=400, detail="Ese movimiento no es un pago de tarjeta.")

    if monto_total is None:
        difs = diferencias_del_pago(db, pago)
        dif_monto = sum((Decimal(d.monto) for d in difs), Decimal("0"))
        primera = difs[0] if difs else None
        return PagoResumenRead(
            monto_total=Decimal(pago.monto) + dif_monto,
            moneda=pago.moneda,
            diferencia_monto=dif_monto,
            diferencia_tipo=tipo_de_diferencia(db, primera) if primera is not None else None,
            diferencia_categoria_id=primera.categoria_id if primera is not None else None,
            diferencia_subcategoria_id=primera.subcategoria_id if primera is not None else None,
        )

    moneda_pedida = moneda if moneda is not None else pago.moneda
    if (
        pago.estado_verificacion == EstadoVerificacionTransaccion.PENDIENTE
        or pago.moneda_original is not None
    ):
        return PagoResumenRead(
            monto_total=monto_total,
            moneda=moneda_pedida,
            diferencia_monto=Decimal("0"),
            diferencia_tipo=None,
            diferencia_categoria_id=None,
            diferencia_subcategoria_id=None,
        )

    try:
        bloquear_billeteras(db, [pago.billetera_id], usuario_id)
        data = TransaccionUpdate(monto_total_pago=monto_total, moneda=moneda)
        edicion = preparar_edicion(db, pago, data)
        primera = edicion.diferencias[0] if edicion.diferencias else None
        tipo_previo = tipo_de_diferencia(db, primera) if primera is not None else None
        cat_previa = primera.categoria_id if primera is not None else None
        subcat_previa = primera.subcategoria_id if primera is not None else None

        if data.monto is not None:
            pago.monto = data.monto
        if data.moneda is not None:
            pago.moneda = data.moneda
        db.flush()

        cambio_monto = pago.monto != edicion.monto
        cambio_moneda = pago.moneda != edicion.moneda
        extra = Decimal("0")
        if cambio_monto or cambio_moneda:
            extra = repartir_monto(db, pago, edicion.monto, cambio_moneda)

        dif_monto = edicion.diferencia_base + extra
        moneda_resp = pago.moneda
        if dif_monto > Decimal("0"):
            dif_tipo = tipo_previo or "cargos_banco"
            dif_cat = cat_previa
            dif_subcat = subcat_previa
        else:
            dif_monto = Decimal("0")
            dif_tipo = None
            dif_cat = None
            dif_subcat = None

        return PagoResumenRead(
            monto_total=monto_total,
            moneda=moneda_resp,
            diferencia_monto=dif_monto,
            diferencia_tipo=dif_tipo,
            diferencia_categoria_id=dif_cat,
            diferencia_subcategoria_id=dif_subcat,
        )
    finally:
        db.rollback()
