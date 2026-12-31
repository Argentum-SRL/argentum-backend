"""Movimientos que anotó un grupo de División o una deuda: qué se puede cambiar o eliminar a mano."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, NoReturn, Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import GRUPO_BORRADO, AnotacionDivision, GastoDivision, GrupoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.schemas.transaccion import TransaccionUpdate
from app.services import presupuesto_service
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras
from app.utils.cuotas import calcular_plan_cuotas, cambiar_monto_cuota, monto_efectivo_cuota

# Deudas (7.1 T1): un movimiento de una deuda se cambia o se borra desde Deudas, para que la
# deuda y la cuenta no queden distintas. Acá solo se cambian la descripción y la categoría.
TEXTO_DEUDA_EDITAR = "Este movimiento es de una deuda. El monto, la fecha y la billetera se cambian en Deudas."
TEXTO_DEUDA_ELIMINAR = "Este movimiento es de una deuda. Se elimina desde Deudas."
# División de gastos (7.14 D2): un movimiento de un grupo se cambia o elimina desde el grupo.
TEXTO_GRUPO_EDITAR = "Este movimiento es de un grupo. El monto y la fecha se cambian en el grupo."
TEXTO_GRUPO_ELIMINAR = "Este movimiento es de un grupo. Se elimina desde el grupo."
TEXTO_GRUPO_BORRADO = "Este movimiento viene de un grupo borrado. Eliminalo y cargalo de nuevo."
TEXTO_GRUPO_SALIDO = "Este movimiento viene de un grupo del que saliste. Eliminalo y cargalo de nuevo."
TEXTO_GRUPO_BORRADO_PARTE = "Es de un grupo borrado. Eliminalo y cargá solo tu parte. El resto sigue en Deudas."
TEXTO_GRUPO_SALIDO_PARTE = (
    "Es de un grupo del que saliste. Eliminalo y cargá solo tu parte. El resto sigue en Deudas."
)
TEXTO_MENOS_QUE_LO_DE_OTROS = (
    "El monto no puede ser menor que la parte de los otros más el reintegro."
)
TEXTO_COMPRA_EN_RESUMEN = "Esa compra ya está en un resumen pagado. Eso no se puede cambiar."
TEXTO_DE_UN_REINTEGRO = "Este movimiento viene de un reintegro. Cambialo desde la compra."
TEXTO_REINTEGRO_DE_GRUPO = "Ese reintegro está repartido en un grupo. Se cambia desde el grupo."

CAMPOS_DE_PLATA = (
    "monto", "moneda", "tipo", "billetera_id", "tarjeta_id", "metodo_pago", "fecha", "estado_verificacion",
)


def _anotacion_de_grupo(db: Session, tx: Transaccion) -> Optional[AnotacionDivision]:
    """La anotación de grupo de la fila o, si es una cuota, la de su compra."""
    anot_id = tx.anotacion_division_id
    if anot_id is None and tx.es_cuota_hija and tx.grupo_cuotas_id is not None:
        anot_id = db.execute(
            select(Transaccion.anotacion_division_id)
            .join(GrupoCuotas, GrupoCuotas.transaccion_padre_id == Transaccion.id)
            .where(GrupoCuotas.id == tx.grupo_cuotas_id)
        ).scalar_one_or_none()
    return db.get(AnotacionDivision, anot_id) if anot_id is not None else None


def de_grupo_borrado(db: Session, anot: AnotacionDivision) -> bool:
    """True si el grupo se borró o la anotación quedó congelada al salir."""
    return bool(anot.congelada) or (
        (g := db.get(GrupoDivision, anot.grupo_id)) is not None and g.estado == GRUPO_BORRADO
    )


def _partes_pase_grupo(db: Session, tx: Transaccion) -> list[AnotacionDivision]:
    """Anotaciones de pases de grupo que tomaron una parte de esta transacción."""
    stmt = (
        select(AnotacionDivision)
        .join(Transaccion, Transaccion.anotacion_division_id == AnotacionDivision.id)
        .where(
            Transaccion.reintegro_de_id == tx.id,
            Transaccion.tipo_espejo == "parte",
            AnotacionDivision.pase_id.is_not(None),
        )
    )
    return list(db.scalars(stmt).all())


def _cuotas_de_compra(db: Session, compra: Transaccion) -> list[Cuota]:
    if compra.grupo_cuotas_id is None:
        return []
    return list(
        db.scalars(
            select(Cuota).where(Cuota.grupo_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)
        ).all()
    )


def es_prepagada(cuota: Cuota) -> bool:
    """La cuota quedó en 0 porque su plata salió en el movimiento del prepago."""
    hija = cuota.transaccion
    return bool(cuota.pagada and hija is not None and hija.monto == 0 and monto_efectivo_cuota(cuota) > 0)


def cuotas_pagadas_de_compra(
    db: Session, compra: Optional[Transaccion]
) -> Optional[dict[str, Any]]:
    """
    Las cuotas pagadas en un resumen de una compra con tarjeta, sin las prepagadas, y qué pagos
    en parte se vuelven a aplicar al borrarla.
    """
    from app.services.pago_resumen_compra_service import pagos_que_se_rehacen

    if compra is None or compra.tarjeta_id is None:
        return None
    cuotas = _cuotas_de_compra(db, compra)
    pagadas = {
        str(c.numero_cuota): str(c.transaccion_pago_id) if c.transaccion_pago_id is not None else None
        for c in cuotas
        if c.pagada and not es_prepagada(c)
    }
    if not pagadas:
        return None
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    registro: dict[str, Any] = {
        "tarjeta_id": str(compra.tarjeta_id),
        "cuotas": int(grupo.cantidad_cuotas),
        "pagadas": pagadas,
    }
    a_rehacer = pagos_que_se_rehacen(db, compra)
    if a_rehacer:
        registro["a_rehacer"] = sorted(str(p) for p in a_rehacer)
    return registro


def registrar_cuotas_pagadas(
    db: Session, anot: AnotacionDivision, compra: Optional[Transaccion]
) -> None:
    """Guarda en datos_pago['cuotas_pagadas'] las cuotas pagadas antes de borrar la compra."""
    registro = cuotas_pagadas_de_compra(db, compra)
    if registro is None:
        return
    datos = dict(anot.datos_pago or {})
    datos["cuotas_pagadas"] = [*(datos.get("cuotas_pagadas") or []), registro]
    anot.datos_pago = datos


def prestados_ya_pagados(
    db: Session, compra: Transaccion, anot: Optional[AnotacionDivision], filas: list[Transaccion]
) -> set[UUID]:
    """
    Las filas de lo prestado de las cuotas ya pagadas. Esa plata salió con el pago del resumen (o
    con el prepago): si quedaran al eliminar la compra, saldría dos veces de la cuenta.
    """
    cuotas = _cuotas_de_compra(db, compra)
    if not any(c.pagada for c in cuotas):
        return set()
    datos = (anot.datos_pago or {}) if anot is not None else {}
    aparte = set(datos.get("descuento_de_mas") or ()) | set(datos.get("reintegro_de_mas") or ())
    prestados = sorted(
        (f for f in filas if f.rol_deuda == ROL_PRESTADO and str(f.id) not in aparte),
        key=lambda f: (f.fecha_creacion, str(f.id)),
    )
    prepago_id = datos.get("prepago_id")
    hay_prepago = prepago_id is not None and db.get(Transaccion, UUID(prepago_id)) is not None
    salio = [c.pagada and (hay_prepago or not es_prepagada(c)) for c in cuotas]
    if len(prestados) == len(cuotas):
        return {f.id for f, pagada in zip(prestados, salio) if pagada}
    # Alguna cuota no llevó par: cada fila va con la cuota de ese día (al pagar puede adelantarse).
    pagadas = {c.fecha_vencimiento for c, pagada in zip(cuotas, salio) if pagada}
    pagadas |= {
        c.transaccion.fecha for c, pagada in zip(cuotas, salio) if pagada and c.transaccion is not None
    }
    return {f.id for f in prestados if f.fecha in pagadas}


def frenar_compra_suelta(db: Session, anot: AnotacionDivision) -> NoReturn:
    """
    400 que dice qué hacer con una compra de un grupo borrado o del que salí. Si presté parte, al eliminarla ese
    préstamo sigue en Deudas: hay que cargar solo mi parte para no contarlo dos veces. Con cuotas ya
    pagadas no se manda a cargarla de nuevo: se volvería a pedir lo pagado.
    """
    compra = db.get(Transaccion, anot.transaccion_id) if anot.transaccion_id is not None else None
    if compra is not None and any(c.pagada for c in _cuotas_de_compra(db, compra)):
        raise HTTPException(status_code=400, detail=TEXTO_COMPRA_EN_RESUMEN)
    presto = db.scalars(
        select(Transaccion.id).where(
            Transaccion.anotacion_division_id == anot.id, Transaccion.rol_deuda == ROL_PRESTADO
        ).limit(1)
    ).first() is not None
    if anot.congelada:
        raise HTTPException(
            status_code=400, detail=TEXTO_GRUPO_SALIDO_PARTE if presto else TEXTO_GRUPO_SALIDO
        )
    raise HTTPException(
        status_code=400, detail=TEXTO_GRUPO_BORRADO_PARTE if presto else TEXTO_GRUPO_BORRADO
    )


def _compra_corregible(db: Session, tx: Transaccion, cambian: dict) -> bool:
    """
    True si es una compra de un grupo ya borrado y solo cambian el monto, la fecha, la cuenta o el
    método (con tarjeta, solo el monto). Los pares de lo prestado suman cero, así que la diferencia
    de monto es toda mía. Con interés, cuotas prepagadas, sobrantes de reintegro o descuento o con
    partes de un pase sigue el camino de eliminarla y cargarla de nuevo.
    """
    anot = _anotacion_de_grupo(db, tx)
    con_cuotas = tx.tarjeta_id is not None or tx.grupo_cuotas_id is not None
    if (
        anot is None
        or anot.gasto_id is None
        or anot.congelada
        or tx.id != anot.transaccion_id
        or not de_grupo_borrado(db, anot)
        or not set(cambian) <= ({"monto"} if con_cuotas else {"monto", "fecha", "billetera_id", "metodo_pago"})
        or (con_cuotas and not _cuotas_corregibles(db, tx))
        or cambian.get("metodo_pago") == MetodoPago.CREDITO
        or any(valor is None for valor in cambian.values())
        or _partes_pase_grupo(db, tx)
    ):
        return False
    datos_medios = db.scalars(
        select(AnotacionDivision.datos_pago).where(
            AnotacionDivision.gasto_id == anot.gasto_id,
            AnotacionDivision.participante_id == anot.participante_id,
            AnotacionDivision.usuario_id == anot.usuario_id,
        )
    ).all()
    if any((d or {}).get("reintegro_de_mas") or (d or {}).get("descuento_de_mas") for d in datos_medios):
        return False
    if "monto" in cambian:
        espejos = db.scalars(select(Transaccion).where(Transaccion.reintegro_de_id == tx.id)).all()
        # El reintegro con tarjeta tiene dos filas, la compra y su cuota: cuenta una.
        minimo = sum((monto_en_la_compra(e, tx) for e in espejos if not e.es_cuota_hija), Decimal("0"))
        if Decimal(str(cambian["monto"])) < minimo:
            raise HTTPException(status_code=400, detail=TEXTO_MENOS_QUE_LO_DE_OTROS)
    return True


def monto_en_la_compra(espejo: Transaccion, compra: Transaccion) -> Decimal:
    """Cuánto resta un reintegro o una parte, en la moneda de la compra (puede estar en pesos)."""
    if espejo.moneda == compra.moneda:
        monto = espejo.monto
    elif espejo.moneda_original == compra.moneda and espejo.monto_original is not None:
        monto = espejo.monto_original
    else:  # Volvió en pesos a una cuenta: la compra guarda cuántos dólares son.
        monto = compra.reintegro_esperado or 0
    return abs(Decimal(str(monto)))


def _cuotas_corregibles(db: Session, compra: Transaccion) -> bool:
    """True si es una compra con tarjeta sin interés, con todas sus cuotas y ninguna prepagada."""
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id) if compra.grupo_cuotas_id is not None else None
    if compra.tarjeta_id is None or grupo is None or grupo.tiene_interes:
        return False
    cuotas = _cuotas_de_compra(db, compra)
    return len(cuotas) == grupo.cantidad_cuotas and not any(es_prepagada(c) for c in cuotas)


def corregir_monto_con_tarjeta(db: Session, compra: Transaccion, monto: Decimal) -> None:
    """
    Cambia el total de una compra con tarjeta de un grupo borrado y reparte el nuevo entre sus
    cuotas. La que ya estaba pagada sigue pagada con el mismo pago y no se pide la diferencia, igual
    que en anotar_pagadas.aplicar_cuotas_pagadas. Sin commit.
    """
    from app.services import fecha_pago_tarjeta_service, gasto_en_pesos_service

    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    plan = calcular_plan_cuotas(monto, grupo.cantidad_cuotas, None)
    cuotas = _cuotas_de_compra(db, compra)
    pagos: set[UUID] = set()
    for cuota in cuotas:
        gasto_en_pesos_service.volver_a_la_deuda(cuota)
        es_ultima = cuota.numero_cuota == grupo.cantidad_cuotas
        nuevo = plan["ultima_cuota"] if es_ultima else plan["monto_cuota"]
        cambiar_monto_cuota(cuota, nuevo)
        if cuota.transaccion is not None:
            cuota.transaccion.monto = nuevo
        if cuota.transaccion_pago_id is not None:
            pagos.add(cuota.transaccion_pago_id)
    grupo.monto_total = grupo.total_financiado = compra.monto = plan["total_financiado"]
    db.flush()
    if pagos:
        fecha_pago_tarjeta_service.fechar_lo_pagado(db, pagos)
    for fila in [c.transaccion for c in cuotas if c.transaccion is not None]:
        presupuesto_service.registrar_impacto_presupuesto(db, fila, revertir=False, commit=False)


def mover_fila_de_par(
    db: Session, tx: Transaccion, nueva_fecha: date, hoy: date, es_gasto: bool
) -> None:
    """Pasa de fecha una fila de un par de grupo, con su saldo y su presupuesto. Sin commit."""
    debe_aplicar = nueva_fecha <= hoy
    if tx.fecha == nueva_fecha and tx.saldo_aplicado == debe_aplicar:
        return

    def _impactar(signo: int) -> None:
        bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
        cuenta = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
        if cuenta is not None:
            monto = Decimal(str(tx.monto))
            impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
            aplicar_impacto_saldo(cuenta, signo * impacto, tx.fecha)

    if tx.saldo_aplicado:
        if es_gasto:
            presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=True, commit=False)
        _impactar(-1)
        tx.saldo_aplicado = False
    tx.fecha = nueva_fecha
    if debe_aplicar:
        _impactar(1)
        tx.saldo_aplicado = True
        if es_gasto:
            presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=False, commit=False)


def _seguir_la_fecha_de_la_compra(db: Session, compra: Transaccion, hoy: date) -> None:
    """La parte de otros y lo prestado de esa compra pasan a su nueva fecha."""
    for fila in db.scalars(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.id != compra.id,
        )
    ).all():
        es_parte = fila.reintegro_de_id == compra.id and fila.tipo_espejo == "parte"
        if es_parte or fila.rol_deuda == ROL_PRESTADO:
            mover_fila_de_par(db, fila, compra.fecha, hoy, es_gasto=es_parte)


def frenar_si_es_de_grupo(db: Session, tx: Transaccion, eliminar: bool) -> None:
    """Frena cambiarle la plata o eliminar una fila de grupo (o con partes de un grupo)."""
    anot = _anotacion_de_grupo(db, tx)
    es_compra = anot is not None and anot.gasto_id is not None and (
        tx.id == anot.transaccion_id or tx.es_cuota_hija
    )
    # La compra de un grupo borrado se puede eliminar, salvo que una parte sea de un pase.
    if anot is None or (es_compra and eliminar and de_grupo_borrado(db, anot)):
        partes = _partes_pase_grupo(db, tx)
        if not partes:
            return
        anot = next((a for a in partes if not de_grupo_borrado(db, a)), partes[0])
        es_compra = False
    if str(tx.id) in (anot.datos_pago or {}).get("reintegro_de_mas", []):
        raise HTTPException(status_code=400, detail=TEXTO_DE_UN_REINTEGRO)
    if not de_grupo_borrado(db, anot):
        raise HTTPException(status_code=400, detail=TEXTO_GRUPO_ELIMINAR if eliminar else TEXTO_GRUPO_EDITAR)
    if es_compra:
        frenar_compra_suelta(db, anot)
    raise HTTPException(status_code=400, detail=TEXTO_DEUDA_ELIMINAR if eliminar else TEXTO_DEUDA_EDITAR)


def reintegro_repartido(db: Session, compra: Transaccion) -> bool:
    """True si el reintegro de esa compra está repartido en un grupo que sigue."""
    if compra.anotacion_division_id is None:
        return False
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is None or anot.gasto_id is None or de_grupo_borrado(db, anot):
        return False
    gasto = db.get(GastoDivision, anot.gasto_id)
    return gasto is not None and gasto.reintegro_participante_id == anot.participante_id


def _compra_de_grupo_de(db: Session, espejo: Transaccion) -> Optional[Transaccion]:
    """La compra de ese espejo si la anotó un grupo; None si no."""
    if espejo.reintegro_de_id is None:
        return None
    compra = db.get(Transaccion, espejo.reintegro_de_id)
    return compra if compra is not None and compra.anotacion_division_id is not None else None


def es_de_un_grupo(db: Session, tx: Transaccion) -> bool:
    """True si la anotó un grupo, tiene partes de un grupo o es un reintegro repartido."""
    compra = _compra_de_grupo_de(db, tx)
    return bool(tx.anotacion_division_id or _partes_pase_grupo(db, tx) or (compra and reintegro_repartido(db, compra)))


def _frenar_reintegro_de_grupo(db: Session, tx: Transaccion) -> None:
    """El monto y la fecha del reintegro de un gasto de un grupo no se cambian en su fila."""
    compra = _compra_de_grupo_de(db, tx) if tx.tipo_espejo != "parte" else None
    if compra is None:
        return
    if reintegro_repartido(db, compra):
        raise HTTPException(status_code=400, detail=TEXTO_REINTEGRO_DE_GRUPO)
    raise HTTPException(status_code=400, detail=TEXTO_DE_UN_REINTEGRO)


def quitar_fila_marcada(db: Session, tx: Transaccion) -> None:
    """Elimina una fila que creó un grupo, devolviendo saldo y presupuesto si corresponde."""
    if tx.rol_deuda is None:
        presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=True, commit=False)
    if tx.saldo_aplicado:
        bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
        cuenta = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
        if cuenta is not None:
            monto = Decimal(str(tx.monto))
            impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
            aplicar_impacto_saldo(cuenta, -impacto, tx.fecha)
    padre = db.get(Transaccion, tx.reintegro_de_id) if tx.reintegro_de_id is not None else None
    if padre is not None and tx in padre.__dict__.get("espejos_reintegro", ()):
        padre.espejos_reintegro.remove(tx)
    db.delete(tx)
    db.flush()


def _soltar_compra_de_grupo(db: Session, compra: Transaccion) -> None:
    """
    Antes de eliminar la compra de un grupo ya borrado: sus partes de otros y lo que sobró de su
    reintegro se van con ella y lo prestado queda como un movimiento más de la deuda (sin marca, a
    la vista), salvo el de las cuotas ya pagadas, que se va porque esa plata ya salió. Si además
    otro me cubrió, "Pagó otro" y "Te cubrieron" siguen marcados: se van juntos con la deuda.
    """
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    filas = db.execute(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.id != compra.id,
        )
    ).scalars().all()
    dp = anot.datos_pago or {} if anot is not None else {}
    de_mas, desc_mas = dp.get("reintegro_de_mas", []), dp.get("descuento_de_mas", [])
    ya_pagados = prestados_ya_pagados(db, compra, anot, list(filas))
    for fila in filas:
        if fila.reintegro_de_id == compra.id or str(fila.id) in de_mas or fila.id in ya_pagados:
            quitar_fila_marcada(db, fila)
        elif fila.rol_deuda == ROL_PRESTADO or str(fila.id) in desc_mas:
            fila.anotacion_division_id = None
    if anot is not None and anot.congelada and anot.transaccion_creada:
        # Si vuelvo al grupo y la compra se rehace, lo que ya pagué no se pide de nuevo.
        registrar_cuotas_pagadas(db, anot, compra)
    compra.anotacion_division_id = None
    if anot is not None:
        anot.transaccion_id = None
        anot.transaccion_creada = False
    db.flush()
    from app.services import reintegro_service
    reintegro_service.reajustar_otras_compras(db, anot)


def controlar_edicion(
    db: Session, tx: Transaccion, data: TransaccionUpdate
) -> tuple[TransaccionUpdate, dict[str, Any], bool]:
    """
    Antes de editar un movimiento: frena cambiarle la plata si es de un grupo o de una deuda. En la
    compra de un grupo ya borrado se puede corregir; con tarjeta, el monto ya queda cambiado acá.
    Devuelve lo que falta editar, los campos de plata que cambian y si es esa corrección.
    """
    datos = data.model_dump(exclude_unset=True)
    cambian = {
        c: datos[c] for c in CAMPOS_DE_PLATA
        if c in datos and str(datos[c]) != str(getattr(tx, c, None)) and datos[c] != getattr(tx, c, None)
    }
    corrige = bool(cambian) and _compra_corregible(db, tx, cambian)
    if cambian and not corrige:
        frenar_si_es_de_grupo(db, tx, eliminar=False)
        _frenar_reintegro_de_grupo(db, tx)
        if tx.movimiento_deuda_id is not None:
            raise HTTPException(status_code=400, detail=TEXTO_DEUDA_EDITAR)
    if corrige and tx.tarjeta_id is not None:
        corregir_monto_con_tarjeta(db, tx, Decimal(str(cambian["monto"])))
        data = TransaccionUpdate(**{c: v for c, v in datos.items() if c != "monto"})
    return data, cambian, corrige


def soltar_si_es_compra_de_grupo(db: Session, tx: Transaccion) -> Transaccion:
    """Al eliminar la compra de un grupo borrado suelta sus filas; una cuota lleva a su compra entera."""
    if _anotacion_de_grupo(db, tx) is None:
        return tx
    if tx.es_cuota_hija:
        tx = db.execute(
            select(Transaccion)
            .join(GrupoCuotas, GrupoCuotas.transaccion_padre_id == Transaccion.id)
            .where(GrupoCuotas.id == tx.grupo_cuotas_id)
        ).scalar_one()
    _soltar_compra_de_grupo(db, tx)
    return tx
