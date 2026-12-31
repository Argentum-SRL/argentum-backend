"""
Servicio oficial de gestión de reintegros de Argentum.
Ubicación: app/services/reintegro_service.py

Reglas de negocio (Fase 5C):
D1. Un reintegro es una compra al revés. Al llegar, se crea una transacción espejo
    de tipo EGRESO con monto NEGATIVO (-reintegro), misma categoría, subcategoría,
    billetera, metodo_pago y tarjeta.
D4. Sin crédito: mueve el saldo reutilizando _afecta_saldo y aplicar_impacto_saldo.
D5. Con crédito: padre + GrupoCuotas de 1 cuota + cuota hija NEGATIVA al resumen correspondiente.
D6. Validaciones estrictas y borrado de espejos al revertir o eliminar.
D10. Aviso a los 30 días para compras pendientes de reintegro.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal, Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.core.politica_notificaciones import aviso_activo
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.division import AnotacionDivision
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.notificacion import NivelNotificacion, Notificacion, TipoNotificacion
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.services import calendario_tarjeta_service, pesificacion_service
from app.services.bloqueo_tarjeta_service import bloquear_tarjetas_de_movimientos
from app.services.cuotas_de_grupo import seguir_lo_de_mas
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.fila_manual_service import crear_fila_manual
from app.services.notificacion_service import crear_notificacion
from app.services.plazo_fijo_service import controlar_plazo_fijo, es_plazo_fijo
from app.services.saldo_billetera_service import aplicar_impacto_saldo
from app.services.textos_avisos_web import texto_reintegro_pendiente
from app.services.transaccion_de_grupo import (
    TEXTO_REINTEGRO_DE_GRUPO,
    monto_en_la_compra,
    quitar_fila_marcada,
    reintegro_repartido,
)
from app.services.transaccion_service import (
    _afecta_saldo,
    _queda_pendiente_por_fecha,
    _validar_moneda_coincide,
    eliminar_transaccion,
    obtener_transaccion,
)
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto


def tiene_pago_resumen_confirmado(db: Session, tarjeta_id: UUID, vencimiento: date) -> bool:
    """Verifica si un resumen ya cuenta con un pago confirmado registrado."""
    stmt = select(Transaccion.id).where(
        Transaccion.tarjeta_id == tarjeta_id,
        Transaccion.pago_resumen_vencimiento == vencimiento,
        Transaccion.tipo == TipoTransaccion.EGRESO,
        or_(
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
            Transaccion.estado_verificacion.is_(None),
        ),
    )
    return db.execute(stmt).first() is not None


def _archivar_notificacion_reintegro(db: Session, usuario_id: UUID, transaccion_id: UUID) -> None:
    """Archiva cualquier notificación pendiente vinculada a esta compra."""
    grupo = f"REINTEGRO_PENDIENTE_{transaccion_id}"
    notifs = db.execute(
        select(Notificacion).where(
            Notificacion.usuario_id == usuario_id,
            Notificacion.grupo_agrupacion == grupo,
        )
    ).scalars().all()
    for n in notifs:
        n.archivada = True


def _es_gasto_reintegrable(transaccion: Transaccion) -> bool:
    """Indica si la transacción corresponde a un gasto que admite reintegro."""
    return (
        transaccion.tipo == TipoTransaccion.EGRESO
        and transaccion.pago_resumen_vencimiento is None
        and transaccion.movimiento_meta_id is None
        and transaccion.reintegro_de_id is None
        and not transaccion.es_cuota_hija
        and transaccion.rol_deuda is None  # 7.1 T4: la plata de una deuda se cambia en Deudas
    )


def _disponible_sin_partes(transaccion: Transaccion) -> Decimal:
    """Monto de la compra menos lo que otro devolvió como su parte."""
    suma_partes = Decimal("0")
    if getattr(transaccion, "espejos_reintegro", None):
        for e in transaccion.espejos_reintegro:
            # Las partes de un gasto de grupo no bajan el tope: lo que pasa mi parte es un ingreso.
            if (
                transaccion.anotacion_division_id is not None
                and getattr(e, "anotacion_division_id", None) is not None
            ):
                continue
            if getattr(e, "tipo_espejo", None) == "parte" and not getattr(e, "es_cuota_hija", False):
                suma_partes += abs(Decimal(str(e.monto)))
    return Decimal(str(transaccion.monto)) - suma_partes


def _validar_compra_para_reintegro(transaccion: Transaccion, monto: Decimal) -> None:
    """Valida los requisitos previos para registrar o modificar un reintegro."""
    if monto <= Decimal("0"):
        raise HTTPException(status_code=400, detail="El reintegro tiene que ser mayor a cero.")

    # Solo un gasto puede tener reintegro (excluye ingresos, pagos de resumen, metas, espejos,
    # cuotas hijas y transacciones de una deuda)
    if not _es_gasto_reintegrable(transaccion):
        raise HTTPException(status_code=400, detail="Solo un gasto puede tener reintegro.")

    # Contra el monto total de la compra menos partes vinculadas; en cuotas, el del padre
    if monto > _disponible_sin_partes(transaccion):
        raise HTTPException(status_code=400, detail="El reintegro no puede ser mayor que la compra.")


def _categoria_otros_ingreso(db: Session) -> Optional[UUID]:
    return db.scalars(
        select(Categoria.id).where(
            func.lower(Categoria.nombre) == "otros",
            Categoria.tipo == TipoCategoria.INGRESO,
            Categoria.estado == EstadoCategoria.ACTIVA,
        )
    ).first()


def ajustar_reintegro_de_mas(db: Session, compra: Transaccion) -> None:
    """
    Un gasto de un grupo nunca queda negativo (7.14 D2, decisión del 23/12): si el reintegro que
    me quedo pasa mi parte, el gasto queda en 0 y lo de más es un ingreso. Suma todas las compras
    mías de ese gasto (varios medios) y deja las dos filas y sus ids en el medio 0.
    """
    if compra.anotacion_division_id is None:
        return
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is None:
        return
    if anot.gasto_id is not None:
        anots = db.scalars(
            select(AnotacionDivision)
            .where(
                AnotacionDivision.gasto_id == anot.gasto_id,
                AnotacionDivision.participante_id == anot.participante_id,
            )
            .order_by(AnotacionDivision.medio.asc())
        ).all()
        anot0 = next((a for a in anots if a.medio == 0), anot)
        compras = [
            tx
            for a in anots
            if a.transaccion_id is not None
            for tx in (db.get(Transaccion, a.transaccion_id),)
            if tx is not None
        ]
    else:
        anot0, compras = anot, [compra]

    datos = dict(anot0.datos_pago or {})
    viejas = datos.pop("reintegro_de_mas", [])
    for fila_id in viejas:
        fila = db.get(Transaccion, UUID(fila_id))
        if fila is not None:
            quitar_fila_marcada(db, fila)
    db.flush()

    compra_ids = [c.id for c in compras]
    espejos = (
        db.scalars(select(Transaccion).where(Transaccion.reintegro_de_id.in_(compra_ids))).all()
        if compra_ids
        else []
    )
    partes = [e for e in espejos if e.tipo_espejo == "parte"]
    reintegros = [e for e in espejos if e.tipo_espejo != "parte"]
    del_grupo = [e for e in partes if e.anotacion_division_id is not None]
    de_cada = {c.id: c for c in compras}
    resta = {e.id: monto_en_la_compra(e, de_cada[e.reintegro_de_id]) for e in espejos}
    mio = sum((c.monto for c in compras), Decimal("0")) - sum((resta[e.id] for e in partes), Decimal("0"))
    recibido = sum((resta[e.id] for e in reintegros if not e.es_cuota_hija), Decimal("0"))
    de_mas = recibido - mio
    if de_mas > 0 and del_grupo:
        # El día en que cuenta el reintegro: con tarjeta, el del resumen (decisión del 30/12).
        reints_padre = [e for e in reintegros if not e.es_cuota_hija]
        fecha = min(e.fecha for e in reintegros if not e.es_padre_cuotas)
        par = del_grupo[0]
        cuenta_id = par.billetera_id
        if par.moneda_original is not None:  # Dólares pagados con pesos: la cuenta en dólares del par.
            cuenta_id = UUID(db.get(AnotacionDivision, par.anotacion_division_id).datos_pago["cuenta_del_par"])
        cuenta = db.get(Billetera, cuenta_id)
        ahora = datetime.now(timezone.utc)
        comunes = {
            "monto": de_mas, "moneda": compra.moneda, "fecha": fecha, "hoy": hoy_argentina(),
            "anotacion_id": anot0.id,
        }
        gasto = crear_fila_manual(
            db, compra.usuario_id, cuenta, tipo=TipoTransaccion.EGRESO,
            descripcion=f"Reintegro de más: {compra.descripcion}",
            categoria_id=reints_padre[0].categoria_id, subcategoria_id=reints_padre[0].subcategoria_id,
            fecha_creacion=ahora, **comunes,
        )
        ingreso = crear_fila_manual(
            db, compra.usuario_id, cuenta, tipo=TipoTransaccion.INGRESO,
            descripcion=f"Te quedó del reintegro: {compra.descripcion}",
            categoria_id=_categoria_otros_ingreso(db), subcategoria_id=None,
            cuenta_como_gasto=False, fecha_creacion=ahora + timedelta(microseconds=1), **comunes,
        )
        datos["reintegro_de_mas"] = [str(gasto.id), str(ingreso.id)]
    if viejas or "reintegro_de_mas" in datos:
        anot0.datos_pago = datos or None
        db.flush()
        seguir_lo_de_mas(db, compra)


def reajustar_otras_compras(db: Session, anot: Optional[AnotacionDivision]) -> None:
    """Al irse una compra de un gasto pagado con varios medios, rehace lo de más con las otras."""
    if anot is None or anot.gasto_id is None:
        return
    otra = db.scalars(
        select(Transaccion)
        .join(AnotacionDivision, AnotacionDivision.transaccion_id == Transaccion.id)
        .where(
            AnotacionDivision.gasto_id == anot.gasto_id,
            AnotacionDivision.participante_id == anot.participante_id,
        )
    ).first()
    if otra is not None:
        ajustar_reintegro_de_mas(db, otra)


def _pago_resumen_valido(pago: Transaccion | None, tarjeta_id: UUID | None) -> bool:
    """Verifica si la transacción corresponde a un pago de resumen confirmado de la tarjeta."""
    if pago is None or tarjeta_id is None:
        return False
    return (
        pago.tarjeta_id == tarjeta_id
        and pago.pago_resumen_vencimiento is not None
        and pago.estado_verificacion in (EstadoVerificacionTransaccion.CONFIRMADA, None)
    )


def recordar_resumen_pagado(db: Session, espejo: Transaccion) -> None:
    """
    Antes de borrar un reintegro con tarjeta, guarda en la compra el pago de resumen
    que ya lo descontó si su cuota estaba pagada con transaccion_pago_id.
    """
    if espejo.reintegro_de_id is None or espejo.tipo_espejo == "parte":
        return

    grupo_id = espejo.grupo_cuotas_id
    if grupo_id is None and espejo.es_padre_cuotas:
        grupo_id = db.execute(
            select(GrupoCuotas.id).where(GrupoCuotas.transaccion_padre_id == espejo.id)
        ).scalar_one_or_none()
    if grupo_id is None:
        return

    cuota = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo_id)
    ).scalars().first()
    if cuota is None or not cuota.pagada or cuota.transaccion_pago_id is None:
        return

    compra = db.get(Transaccion, espejo.reintegro_de_id)
    if compra is not None:
        compra.reintegro_pago_id = cuota.transaccion_pago_id
        compra.reintegro_resumen = "pagado"
        compra.reintegro_vencimiento = cuota.fecha_vencimiento


def olvidar_pago_borrado(db: Session, pago_id: UUID) -> None:
    """Al borrar un pago del resumen, saca su recuerdo de las compras que lo tenían."""
    db.execute(
        update(Transaccion)
        .where(Transaccion.reintegro_pago_id == pago_id)
        .values(reintegro_pago_id=None, reintegro_resumen=None, reintegro_vencimiento=None)
    )


def situacion_reintegro(
    db: Session,
    compra: Transaccion,
) -> tuple[Transaccion | None, date | None, Literal["pagado", "siguiente"] | None]:
    """
    Devuelve (pago_que_lo_desconto, vencimiento_en_lo_pagado, donde) para una compra con tarjeta.
    donde indica dónde está o iría sin elegir: 'pagado', 'siguiente' o None.
    """
    if compra.metodo_pago != MetodoPago.CREDITO or not compra.tarjeta_id:
        return None, None, None

    # 1. Si hoy hay reintegro recibido y su cuota está pagada con transaccion_pago_id
    cuota_actual = db.execute(
        select(Cuota)
        .join(Transaccion, Cuota.transaccion_id == Transaccion.id)
        .where(
            Transaccion.reintegro_de_id == compra.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
        )
    ).scalars().first()
    if cuota_actual is not None and cuota_actual.pagada and cuota_actual.transaccion_pago_id is not None:
        pago = db.get(Transaccion, cuota_actual.transaccion_pago_id)
        if _pago_resumen_valido(pago, compra.tarjeta_id):
            return pago, cuota_actual.fecha_vencimiento, "pagado"

    # 2. Si no, revisar el pago recordado en la compra
    if compra.reintegro_pago_id is not None:
        pago = db.get(Transaccion, compra.reintegro_pago_id)
        if _pago_resumen_valido(pago, compra.tarjeta_id):
            donde = (
                compra.reintegro_resumen
                if compra.reintegro_resumen in ("pagado", "siguiente")
                else None
            )
            return pago, compra.reintegro_vencimiento or pago.pago_resumen_vencimiento, donde

    return None, None, None


def _proximo_vencimiento_reintegro(
    db: Session,
    tarjeta: TarjetaCredito,
    fecha_ref: date,
    vencimiento_pagado: date | None = None,
) -> date:
    """Busca el primer vencimiento sin pago confirmado y posterior al pago de la situación, si hay."""
    cierre, vencimiento = calendario_tarjeta_service.resumen_de_compra(tarjeta, fecha_ref)
    while tiene_pago_resumen_confirmado(db, tarjeta.id, vencimiento) or (
        vencimiento_pagado is not None and vencimiento <= vencimiento_pagado
    ):
        cierre, vencimiento = calendario_tarjeta_service.resumen_de_compra(
            tarjeta, cierre + timedelta(days=1)
        )
    return vencimiento


def destino_recordado(
    db: Session,
    usuario_id: UUID,
    tarjeta_id: UUID,
) -> tuple[Literal["resumen", "cuenta"], Billetera | None]:
    """Destino del último reintegro recibido de una compra con esa tarjeta."""
    Compra = aliased(Transaccion)
    ultimo = (
        db.execute(
            select(Transaccion)
            .join(Compra, Transaccion.reintegro_de_id == Compra.id)
            .where(
                Transaccion.usuario_id == usuario_id,
                or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
                Transaccion.es_cuota_hija.is_(False),
                Compra.tarjeta_id == tarjeta_id,
                Compra.metodo_pago == MetodoPago.CREDITO,
            )
            .order_by(Transaccion.fecha_creacion.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if ultimo is None or ultimo.metodo_pago == MetodoPago.CREDITO:
        return "resumen", None
    cuenta = db.get(Billetera, ultimo.billetera_id) if ultimo.billetera_id else None
    if (
        cuenta is None
        or cuenta.usuario_id != usuario_id
        or cuenta.estado != EstadoBilletera.ACTIVA
        or es_billetera_de_inversion(cuenta)
        or es_plazo_fijo(cuenta)
    ):
        return "resumen", None
    return "cuenta", cuenta


def _crear_espejo_en_cuenta(
    db: Session,
    usuario_id: UUID,
    compra: Transaccion,
    monto: Decimal,
    fecha_llegada: date,
    billetera_id: UUID,
    metodo_pago: MetodoPago,
    tarjeta_id: UUID | None,
    moneda: Moneda | None = None,
) -> Transaccion:
    """Crea el espejo simple de un reintegro que entra en una cuenta y mueve su saldo."""
    espejo = Transaccion(
        usuario_id=usuario_id,
        tipo=TipoTransaccion.EGRESO,
        monto=-monto,
        moneda=moneda or compra.moneda,
        fecha=fecha_llegada,
        descripcion=f"Reintegro: {compra.descripcion}".strip(),
        categoria_id=compra.categoria_id,
        subcategoria_id=compra.subcategoria_id,
        metodo_pago=metodo_pago,
        billetera_id=billetera_id,
        tarjeta_id=tarjeta_id,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=False,
        es_cuota_hija=False,
        reintegro_de_id=compra.id,
        tipo_espejo="reintegro",
        presupuesto_id=getattr(compra, "presupuesto_id", None),
        excluir_presupuestos=bool(getattr(compra, "excluir_presupuestos", False)),
    )
    espejo.saldo_aplicado = not _queda_pendiente_por_fecha(espejo)
    db.add(espejo)
    db.flush()

    if _afecta_saldo(espejo):
        billetera = db.get(Billetera, espejo.billetera_id)
        if billetera:
            _validar_moneda_coincide(espejo.moneda, billetera)
            impacto = espejo.monto if espejo.tipo == TipoTransaccion.INGRESO else -espejo.monto
            aplicar_impacto_saldo(billetera, impacto, espejo.fecha)

    from app.services import presupuesto_service
    presupuesto_service.registrar_impacto_presupuesto(
        db, espejo, revertir=False, commit=False
    )
    return espejo


def opciones_resumen_reintegro(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
) -> dict[str, Literal["pagado", "siguiente", "resumen", "cuenta"] | date | UUID | None]:
    """Devuelve en qué resumen o cuenta está o iría el reintegro de una compra con tarjeta."""
    compra = obtener_transaccion(db, usuario_id, transaccion_id)
    es_credito = compra.metodo_pago == MetodoPago.CREDITO and compra.tarjeta_id is not None

    espejo_padre = None
    destino_out: Literal["resumen", "cuenta"] | None = None
    billetera_out: UUID | None = None
    if es_credito:
        espejo_padre = db.execute(
            select(Transaccion).where(
                Transaccion.reintegro_de_id == compra.id,
                or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
                Transaccion.es_cuota_hija.is_(False),
            )
        ).scalars().first()
        if espejo_padre is not None:
            if espejo_padre.metodo_pago != MetodoPago.CREDITO:
                destino_out = "cuenta"
                billetera_out = espejo_padre.billetera_id
            else:
                destino_out = "resumen"
                billetera_out = None
        else:
            dest_rec, cuenta_rec = destino_recordado(db, usuario_id, compra.tarjeta_id)
            cuenta_compatible = cuenta_rec is not None and (
                cuenta_rec.moneda == compra.moneda
                or (compra.moneda == Moneda.USD and cuenta_rec.moneda == Moneda.ARS)
            )
            if dest_rec == "cuenta" and cuenta_compatible:
                destino_out = "cuenta"
                billetera_out = cuenta_rec.id
            else:
                destino_out = "resumen"
                billetera_out = None

    pago, venc_pagado, donde = situacion_reintegro(db, compra)
    if pago is None:
        return {
            "donde": None,
            "vencimiento_pagado": None,
            "vencimiento_siguiente": None,
            "destino": destino_out,
            "billetera_id": billetera_out,
        }

    tarjeta = db.get(TarjetaCredito, compra.tarjeta_id)
    if tarjeta is None:
        return {
            "donde": None,
            "vencimiento_pagado": None,
            "vencimiento_siguiente": None,
            "destino": destino_out,
            "billetera_id": billetera_out,
        }

    fecha_ref = espejo_padre.fecha if espejo_padre is not None else hoy_argentina()
    venc_siguiente = _proximo_vencimiento_reintegro(
        db,
        tarjeta,
        fecha_ref,
        pago.pago_resumen_vencimiento,
    )
    return {
        "donde": donde,
        "vencimiento_pagado": venc_pagado,
        "vencimiento_siguiente": venc_siguiente,
        "destino": destino_out,
        "billetera_id": billetera_out,
    }


def _grupo_de_compra(db: Session, compra: Transaccion) -> GrupoCuotas | None:
    """Devuelve el grupo de cuotas de una compra, si corresponde."""
    if compra.grupo_cuotas_id is not None:
        return db.get(GrupoCuotas, compra.grupo_cuotas_id)
    if compra.es_padre_cuotas:
        return db.execute(
            select(GrupoCuotas).where(GrupoCuotas.transaccion_padre_id == compra.id)
        ).scalar_one_or_none()
    return None


def _monto_pagado_grupo(db: Session, grupo: GrupoCuotas) -> Decimal:
    """Suma el monto efectivo de las cuotas ya pagadas de un grupo."""
    cuotas = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo.id, Cuota.pagada == True)
    ).scalars().all()
    return sum((monto_efectivo_cuota(c) for c in cuotas), Decimal("0"))


def limitar_reintegro_a_lo_pagado(
    db: Session,
    compra: Transaccion,
    pagado: Decimal,
) -> None:
    """
    Al cancelar una compra en cuotas con alguna pagada, recorta el reintegro pendiente o con
    tarjeta sin pagar para que no supere lo pagado. Nunca hace commit.
    """
    espejos = db.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
            Transaccion.es_cuota_hija.is_(False),
        )
    ).scalars().all()

    if not espejos:
        if compra.reintegro_esperado is not None and compra.reintegro_esperado > pagado:
            compra.reintegro_esperado = pagado
            db.flush()
        return

    modificado = False
    for espejo in espejos:
        if not espejo.es_padre_cuotas:
            continue
        grupo = _grupo_de_compra(db, espejo)
        if grupo is None:
            continue
        cuota = db.execute(
            select(Cuota).where(Cuota.grupo_id == grupo.id)
        ).scalars().first()
        if cuota is None or cuota.pagada:
            continue
        if abs(Decimal(str(espejo.monto))) <= pagado:
            continue
        neg = -pagado
        espejo.monto = neg
        grupo.monto_total = neg
        grupo.total_financiado = neg
        cuota.monto_proyectado = neg
        cuota.monto_real = None  # sin pagar: vale el proyectado
        hija = db.get(Transaccion, cuota.transaccion_id) if cuota.transaccion_id else None
        if hija is not None:
            hija.monto = neg
        compra.reintegro_esperado = pagado
        modificado = True

    if modificado:
        db.flush()


def dolares_de_los_pesos(
    db: Session,
    compra: Transaccion,
    pesos: Decimal,
    fecha: date,
) -> Decimal:
    """Calcula el equivalente en dólares de un reintegro recibido en pesos."""
    grupo = _grupo_de_compra(db, compra)
    hijas: list[Transaccion] = []
    if grupo is not None:
        hijas = (
            db.execute(
                select(Transaccion).where(
                    Transaccion.grupo_cuotas_id == grupo.id,
                    Transaccion.es_cuota_hija.is_(True),
                    Transaccion.reintegro_de_id.is_(None),
                )
            )
            .scalars()
            .all()
        )

    hijas_pesos = [
        h
        for h in hijas
        if h.moneda == Moneda.ARS
        and h.moneda_original == Moneda.USD
        and h.monto_original is not None
        and Decimal(str(h.monto_original)) > Decimal("0")
        and Decimal(str(h.monto)) > Decimal("0")
    ]
    todas_en_pesos = bool(hijas) and len(hijas_pesos) == len(hijas)

    if hijas_pesos:
        suma_pesos = sum((Decimal(str(h.monto)) for h in hijas_pesos), Decimal("0"))
        suma_usd = sum((Decimal(str(h.monto_original)) for h in hijas_pesos), Decimal("0"))
        if todas_en_pesos and pesos > suma_pesos:
            raise HTTPException(
                status_code=400,
                detail="El reintegro no puede ser mayor que la compra.",
            )
        equivalente = (pesos * suma_usd / suma_pesos).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        cot = pesificacion_service.cotizacion_mas_cercana(db, fecha)
        if cot is None or cot <= Decimal("0"):
            raise HTTPException(
                status_code=400,
                detail="No se pudo calcular ese reintegro. Probá de nuevo más tarde.",
            )
        tarjeta = db.get(TarjetaCredito, compra.tarjeta_id) if compra.tarjeta_id else None
        percep = (
            getattr(tarjeta, "percepcion_moneda_extranjera", Decimal("30.00"))
            if tarjeta is not None
            else Decimal("30.00")
        )
        valor = cot * (Decimal("1") + Decimal(str(percep)) / Decimal("100"))
        equivalente = (pesos / valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if equivalente < Decimal("0.01"):
        equivalente = Decimal("0.01")

    if not todas_en_pesos:
        disponible = _disponible_sin_partes(compra)
        if equivalente > disponible:
            if disponible > Decimal("0") and equivalente <= disponible * Decimal("1.5"):
                equivalente = disponible
            else:
                raise HTTPException(
                    status_code=400,
                    detail="El reintegro no puede ser mayor que la compra.",
                )

    return equivalente


def registrar_o_actualizar_reintegro(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    monto: Decimal | None,
    recibido: bool,
    fecha_recibido: Optional[date] = None,
    commit: bool = True,
    desde_grupo: bool = False,  # lo pasa la división de gastos, que cambia también el reparto
    resumen: Literal["pagado", "siguiente"] | None = None,
    destino: Literal["resumen", "cuenta"] | None = None,
    billetera_id: UUID | None = None,
    monto_pesos: Decimal | None = None,
) -> Transaccion:
    """
    Registra o actualiza el reintegro de una transacción de gasto.
    Si recibido es True, crea el espejo correspondiente; si es False, borra espejos existentes.
    """
    if not desde_grupo:
        bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])
    compra = obtener_transaccion(db, usuario_id, transaccion_id)
    if not desde_grupo and reintegro_repartido(db, compra):
        raise HTTPException(status_code=400, detail=TEXTO_REINTEGRO_DE_GRUPO)
    es_credito = compra.metodo_pago == MetodoPago.CREDITO and compra.tarjeta_id is not None
    pago_situacion: Transaccion | None = None
    venc_pagado: date | None = None
    donde_situacion: Literal["pagado", "siguiente"] | None = None
    destino_efectivo: Literal["resumen", "cuenta"] = "resumen"
    billetera_destino: Billetera | None = None
    espejo_actual: Transaccion | None = None
    pesos_reintegro: Decimal | None = None

    if recibido and es_credito:
        espejo_actual = db.execute(
            select(Transaccion).where(
                Transaccion.reintegro_de_id == compra.id,
                or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
                Transaccion.es_cuota_hija.is_(False),
            )
        ).scalars().first()
        if destino is not None:
            destino_efectivo = destino
        elif espejo_actual is not None and espejo_actual.metodo_pago != MetodoPago.CREDITO:
            destino_efectivo = "cuenta"
        else:
            destino_efectivo = "resumen"

        if destino_efectivo == "cuenta":
            b_id_elegida = billetera_id
            if (
                b_id_elegida is None
                and espejo_actual is not None
                and espejo_actual.metodo_pago != MetodoPago.CREDITO
            ):
                b_id_elegida = espejo_actual.billetera_id
            billetera_destino = (
                db.get(Billetera, b_id_elegida) if b_id_elegida is not None else None
            )

    if (
        recibido
        and es_credito
        and _es_gasto_reintegrable(compra)
        and compra.moneda == Moneda.USD
        and destino_efectivo == "cuenta"
        and billetera_destino is not None
        and billetera_destino.usuario_id == usuario_id
        and billetera_destino.estado == EstadoBilletera.ACTIVA
        and not es_plazo_fijo(billetera_destino)
        and not es_billetera_de_inversion(billetera_destino)
        and billetera_destino.moneda == Moneda.ARS
    ):
        if monto_pesos is not None:
            pesos_reintegro = Decimal(str(monto_pesos))
        elif (
            espejo_actual is not None
            and espejo_actual.moneda == Moneda.ARS
            and compra.reintegro_esperado is not None
            and monto is not None
            and Decimal(str(monto)) == Decimal(str(compra.reintegro_esperado))
        ):
            pesos_reintegro = abs(Decimal(str(espejo_actual.monto)))
        else:
            raise HTTPException(
                status_code=400,
                detail="Decinos cuántos pesos te devolvieron.",
            )
        if pesos_reintegro <= Decimal("0"):
            raise HTTPException(
                status_code=400,
                detail="El reintegro tiene que ser mayor a cero.",
            )
        pesos_reintegro = pesos_reintegro.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if pesos_reintegro <= Decimal("0"):
            raise HTTPException(
                status_code=400,
                detail="El reintegro tiene que ser mayor a cero.",
            )
        if not desde_grupo or monto is None:  # El grupo ya reparte los dólares que manda.
            monto = dolares_de_los_pesos(
                db, compra, pesos_reintegro, fecha_recibido or hoy_argentina()
            )

    if monto is None:
        raise HTTPException(status_code=400, detail="Ingresá el monto del reintegro.")
    _validar_compra_para_reintegro(compra, monto)

    grupo_compra = _grupo_de_compra(db, compra)
    if grupo_compra is not None and grupo_compra.estado == EstadoGrupoCuotas.CANCELADO:
        pagado = _monto_pagado_grupo(db, grupo_compra)
        if monto > pagado:
            pago_previo = situacion_reintegro(db, compra)[0]
            espejo_previo = espejo_actual if (recibido and es_credito) else db.execute(
                select(Transaccion).where(
                    Transaccion.reintegro_de_id == compra.id,
                    or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
                    Transaccion.es_cuota_hija.is_(False),
                )
            ).scalars().first()
            if espejo_previo is not None and espejo_previo.moneda != compra.moneda:
                monto_previo = compra.reintegro_esperado
            elif espejo_previo is not None:
                monto_previo = abs(Decimal(str(espejo_previo.monto)))
            else:
                monto_previo = compra.reintegro_esperado
            if pago_previo is None or monto_previo is None or monto > monto_previo:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "El reintegro no puede ser mayor que lo que pagaste de esta compra "
                        f"({formatear_monto(pagado, compra.moneda)})."
                    ),
                )

    if recibido and es_credito:
        if destino_efectivo == "cuenta":
            if (
                billetera_destino is None
                or billetera_destino.usuario_id != usuario_id
                or billetera_destino.estado != EstadoBilletera.ACTIVA
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Elegí a qué cuenta entró el reintegro.",
                )
            controlar_plazo_fijo(billetera_destino)
            if es_billetera_de_inversion(billetera_destino):
                raise HTTPException(
                    status_code=400,
                    detail="Elegí a qué cuenta entró el reintegro.",
                )
            if compra.moneda == Moneda.ARS and billetera_destino.moneda != Moneda.ARS:
                raise HTTPException(
                    status_code=400,
                    detail="Elegí una cuenta en pesos.",
                )
        else:
            pago_situacion, venc_pagado, donde_situacion = situacion_reintegro(db, compra)
            if resumen == "pagado" and pago_situacion is None:
                raise HTTPException(
                    status_code=400,
                    detail="Ese reintegro no estaba en un resumen pagado.",
                )

    # 1. Borrar espejo anterior si ya existía (solo espejos tipo 'reintegro')
    espejos_existentes = db.execute(
        select(Transaccion.id).where(
            Transaccion.reintegro_de_id == compra.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
        )
    ).scalars().all()
    for esp_id in espejos_existentes:
        # Con tarjeta son dos filas y eliminar una se lleva la otra.
        if db.get(Transaccion, esp_id) is not None:
            eliminar_transaccion(db, usuario_id, esp_id, commit=False, desde_reintegro=True)

    # 2. Guardar reintegro esperado
    compra.reintegro_esperado = monto

    # 3. Si recibido, crear el espejo nuevo
    if recibido:
        f_llegada = fecha_recibido or hoy_argentina()

        if es_credito and destino_efectivo == "resumen":
            # D5. Con crédito: padre + GrupoCuotas de 1 cuota + cuota hija NEGATIVA
            tarjeta = db.get(TarjetaCredito, compra.tarjeta_id)
            va_al_pagado = pago_situacion is not None and (
                resumen == "pagado" or (resumen is None and donde_situacion == "pagado")
            )
            if va_al_pagado:
                vencimiento = venc_pagado
                fecha_hija = vencimiento
                cuota_pagada = True
                pago_cuota_id = pago_situacion.id
            else:
                vencimiento = _proximo_vencimiento_reintegro(
                    db,
                    tarjeta,
                    f_llegada,
                    pago_situacion.pago_resumen_vencimiento if pago_situacion is not None else None,
                )
                fecha_hija = vencimiento
                cuota_pagada = False
                pago_cuota_id = None

            espejo_padre = Transaccion(
                usuario_id=usuario_id,
                tipo=TipoTransaccion.EGRESO,
                monto=-monto,
                moneda=compra.moneda,
                fecha=f_llegada,
                descripcion=f"Reintegro: {compra.descripcion}".strip(),
                categoria_id=compra.categoria_id,
                subcategoria_id=compra.subcategoria_id,
                metodo_pago=MetodoPago.CREDITO,
                billetera_id=compra.billetera_id,
                tarjeta_id=compra.tarjeta_id,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                es_padre_cuotas=True,
                es_cuota_hija=False,
                reintegro_de_id=compra.id,
                tipo_espejo="reintegro",
                presupuesto_id=getattr(compra, "presupuesto_id", None),
                excluir_presupuestos=bool(getattr(compra, "excluir_presupuestos", False)),
            )
            espejo_padre.saldo_aplicado = not _queda_pendiente_por_fecha(espejo_padre)
            db.add(espejo_padre)
            db.flush()

            grupo = GrupoCuotas(
                usuario_id=usuario_id,
                transaccion_padre_id=espejo_padre.id,
                tarjeta_id=compra.tarjeta_id,
                descripcion=espejo_padre.descripcion,
                monto_total=-monto,
                cantidad_cuotas=1,
                tiene_interes=False,
                tasa_interes=None,
                total_financiado=-monto,
                moneda=compra.moneda,
                primer_vencimiento=vencimiento,
            )
            db.add(grupo)
            db.flush()

            espejo_padre.grupo_cuotas_id = grupo.id

            hija = Transaccion(
                usuario_id=usuario_id,
                tipo=TipoTransaccion.EGRESO,
                monto=-monto,
                moneda=compra.moneda,
                fecha=fecha_hija,
                descripcion=espejo_padre.descripcion,
                categoria_id=compra.categoria_id,
                subcategoria_id=compra.subcategoria_id,
                metodo_pago=MetodoPago.CREDITO,
                billetera_id=compra.billetera_id,
                tarjeta_id=compra.tarjeta_id,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
                es_cuota_hija=True,
                es_padre_cuotas=False,
                grupo_cuotas_id=grupo.id,
                reintegro_de_id=compra.id,
                tipo_espejo="reintegro",
                presupuesto_id=getattr(compra, "presupuesto_id", None),
                excluir_presupuestos=bool(getattr(compra, "excluir_presupuestos", False)),
            )
            hija.saldo_aplicado = not _queda_pendiente_por_fecha(hija)
            db.add(hija)
            db.flush()

            cuota_reg = Cuota(
                grupo_id=grupo.id,
                transaccion_id=hija.id,
                numero_cuota=1,
                monto_proyectado=-monto,
                fecha_vencimiento=vencimiento,
                pagada=cuota_pagada,
                transaccion_pago_id=pago_cuota_id,
            )
            db.add(cuota_reg)
            db.flush()

            if va_al_pagado and pago_cuota_id is not None:
                from app.services import fecha_pago_tarjeta_service
                fecha_pago_tarjeta_service.fechar_lo_pagado(db, {pago_cuota_id})

            from app.services import presupuesto_service
            presupuesto_service.registrar_impacto_presupuesto(
                db, hija, revertir=False, commit=False
            )
            if pago_situacion is not None:
                compra.reintegro_pago_id = pago_situacion.id
                compra.reintegro_resumen = "pagado" if va_al_pagado else "siguiente"
                compra.reintegro_vencimiento = venc_pagado
            else:
                compra.reintegro_pago_id = None
                compra.reintegro_resumen = None
                compra.reintegro_vencimiento = None

        elif es_credito and destino_efectivo == "cuenta":
            metodo_cuenta = (
                MetodoPago.EFECTIVO
                if billetera_destino.es_efectivo
                else MetodoPago.TRANSFERENCIA
            )
            _crear_espejo_en_cuenta(
                db=db,
                usuario_id=usuario_id,
                compra=compra,
                monto=pesos_reintegro if pesos_reintegro is not None else monto,
                fecha_llegada=f_llegada,
                billetera_id=billetera_destino.id,
                metodo_pago=metodo_cuenta,
                tarjeta_id=None,
                moneda=Moneda.ARS if pesos_reintegro is not None else None,
            )

        else:
            # D4. Sin crédito: débito, efectivo, transferencia, etc.
            _crear_espejo_en_cuenta(
                db=db,
                usuario_id=usuario_id,
                compra=compra,
                monto=monto,
                fecha_llegada=f_llegada,
                billetera_id=compra.billetera_id,
                metodo_pago=compra.metodo_pago,
                tarjeta_id=compra.tarjeta_id,
            )

        # Si pasa a recibido, archivar notificación previa si existía
        _archivar_notificacion_reintegro(db, usuario_id, compra.id)

    ajustar_reintegro_de_mas(db, compra)
    if commit:
        db.commit()
        db.refresh(compra)
    else:
        db.flush()

    return compra


def eliminar_reintegro(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    commit: bool = True,
    desde_grupo: bool = False,  # lo pasa la división de gastos, que cambia también el reparto
) -> Transaccion:
    """
    Quita el reintegro de una compra: elimina los espejos generados y limpia reintegro_esperado.
    """
    if not desde_grupo:
        bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])
    compra = obtener_transaccion(db, usuario_id, transaccion_id)
    if (
        compra.tipo != TipoTransaccion.EGRESO
        or compra.pago_resumen_vencimiento is not None
        or compra.movimiento_meta_id is not None
        or compra.reintegro_de_id is not None
        or compra.es_cuota_hija
        or compra.rol_deuda is not None
    ):
        raise HTTPException(status_code=400, detail="Solo un gasto puede tener reintegro.")
    if not desde_grupo and reintegro_repartido(db, compra):
        raise HTTPException(status_code=400, detail=TEXTO_REINTEGRO_DE_GRUPO)

    espejos_existentes = db.execute(
        select(Transaccion.id).where(
            Transaccion.reintegro_de_id == compra.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
        )
    ).scalars().all()
    for esp_id in espejos_existentes:
        # Con tarjeta son dos filas y eliminar una se lleva la otra.
        if db.get(Transaccion, esp_id) is not None:
            eliminar_transaccion(db, usuario_id, esp_id, commit=False, desde_reintegro=True)

    compra.reintegro_esperado = None
    _archivar_notificacion_reintegro(db, usuario_id, compra.id)
    ajustar_reintegro_de_mas(db, compra)

    if commit:
        db.commit()
        db.refresh(compra)
    else:
        db.flush()

    return compra


def notificar_reintegros_pendientes(db: Session, hoy: date) -> int:
    """
    Aviso a los 30 días (D10):
    Para cada compra PENDIENTE con fecha <= hoy - 30 y sin notificación previa,
    crea una notificación web informativa.
    """
    fecha_limite = hoy - timedelta(days=30)
    compras = db.execute(
        select(Transaccion).where(
            Transaccion.tipo == TipoTransaccion.EGRESO,
            Transaccion.reintegro_esperado.isnot(None),
            Transaccion.reintegro_de_id.is_(None),
            Transaccion.fecha <= fecha_limite,
        )
    ).scalars().all()

    creadas = 0
    for c in compras:
        # Si ya tiene un espejo recibido (reintegro), no está pendiente
        tiene_espejo = db.execute(
            select(Transaccion.id).where(
                Transaccion.reintegro_de_id == c.id,
                or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
            )
        ).first() is not None
        if tiene_espejo:
            continue

        grupo = f"REINTEGRO_PENDIENTE_{c.id}"
        notif_existente = db.execute(
            select(Notificacion.id).where(
                Notificacion.usuario_id == c.usuario_id,
                Notificacion.grupo_agrupacion == grupo,
            )
        ).first()
        if notif_existente:
            continue
        if not aviso_activo(db, c.usuario_id, TipoNotificacion.REINTEGRO_PENDIENTE):
            continue

        mensaje = texto_reintegro_pendiente(
            c.reintegro_esperado, c.moneda, c.descripcion
        )
        deep_link = f"/app/transacciones?transaccion={c.id}"

        crear_notificacion(
            db=db,
            usuario_id=c.usuario_id,
            tipo=TipoNotificacion.REINTEGRO_PENDIENTE,
            nivel=NivelNotificacion.FINANCIERA_INFORMATIVA,
            mensaje=mensaje,
            entidad_tipo="transaccion",
            entidad_id=c.id,
            deep_link=deep_link,
            canal_web=True,
            canal_whatsapp=False,
            canal_email=False,
            grupo_agrupacion_override=grupo,
            commit=False,
        )
        creadas += 1

    if creadas > 0:
        db.commit()

    return creadas
