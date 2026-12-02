"""
Servicio para cambiar las fechas de cierre y vencimiento de un solo resumen
de tarjeta de crédito, moviendo las cuotas sin pagar afectadas en una única
transacción atómica.
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy import extract
from sqlalchemy.orm import Session, joinedload

from app.models.cuota import Cuota
from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import Transaccion
from app.services import calendario_tarjeta_service
from app.utils.fecha import hoy_argentina

ERR_TARJETA_NO_ENCONTRADA = "No se encontró esa tarjeta."
ERR_RESUMEN_NO_ENCONTRADO = "No se encontró ese resumen."
ERR_RESUMEN_PAGADO_O_VENCIDO = (
    "Solo se pueden cambiar las fechas de un resumen que todavía no pagaste."
)
ERR_VENCIMIENTO_CIERRE = (
    "El vencimiento tiene que ser posterior al cierre y dentro del mes siguiente."
)
ERR_CIERRE_OTRO_MES = "El cierre nuevo tiene que quedar en el mismo mes."
ERR_FECHAS_SE_PISAN = "Esas fechas se pisan con otro resumen."


def validar_cierre_sin_solape(
    fecha_cierre: date,
    cierre_anterior: date | None,
    cierre_siguiente: date | None,
) -> None:
    """Control 6: el cierre nuevo no puede pisar el resumen anterior ni el siguiente."""
    if (
        (cierre_anterior is not None and fecha_cierre <= cierre_anterior)
        or (cierre_siguiente is not None and fecha_cierre >= cierre_siguiente)
    ):
        raise HTTPException(status_code=400, detail=ERR_FECHAS_SE_PISAN)


def _resumen_tiene_pago(
    db: Session,
    tarjeta_id: UUID,
    vencimiento: date,
) -> bool:
    """Reutiliza el control único de pago de resumen de tarjeta_service."""
    from app.services.tarjeta_service import resumen_tiene_pago

    return resumen_tiene_pago(db, tarjeta_id, vencimiento)


def _buscar_resumen_y_vecinos(
    tarjeta: TarjetaCredito,
    vencimiento_actual: date,
) -> tuple[date, date | None, date | None]:
    """Busca vencimiento_actual en el calendario y devuelve (cierre, cierre_ant, cierre_sig)."""
    mes_base = date(vencimiento_actual.year, vencimiento_actual.month, 1)
    desde = mes_base - relativedelta(months=3)
    hasta = mes_base + relativedelta(months=3)
    lista = calendario_tarjeta_service.resumenes(tarjeta, desde, hasta)

    for idx, (cierre, venc) in enumerate(lista):
        if venc == vencimiento_actual:
            cierre_ant = lista[idx - 1][0] if idx > 0 else None
            cierre_sig = lista[idx + 1][0] if idx + 1 < len(lista) else None
            return cierre, cierre_ant, cierre_sig

    raise HTTPException(status_code=404, detail=ERR_RESUMEN_NO_ENCONTRADO)


def _grupos_que_cambian_de_resumen(
    db: Session,
    tarjeta: TarjetaCredito,
    cierre_viejo: date,
    cierre_nuevo: date,
) -> list[tuple[GrupoCuotas, date]]:
    """
    Detecta (con el calendario VIEJO, antes de guardar la excepción) los grupos
    de la tarjeta cuya compra cae entre el cierre más chico y el más grande,
    que arrancaron en la cuota 1 y cuya primera cuota vencía donde el calendario
    viejo la ubicaba sin 'próximo resumen'.
    """
    if cierre_viejo == cierre_nuevo:
        return []

    cierre_min = min(cierre_viejo, cierre_nuevo)
    cierre_max = max(cierre_viejo, cierre_nuevo)

    grupos = (
        db.query(GrupoCuotas)
        .join(Transaccion, GrupoCuotas.transaccion_padre_id == Transaccion.id)
        .options(
            joinedload(GrupoCuotas.transaccion_padre),
            joinedload(GrupoCuotas.cuotas).joinedload(Cuota.transaccion),
        )
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Transaccion.fecha > cierre_min,
            Transaccion.fecha <= cierre_max,
        )
        .all()
    )

    candidatos: list[tuple[GrupoCuotas, date]] = []
    for grupo in grupos:
        padre = grupo.transaccion_padre
        if padre is None or not grupo.cuotas:
            continue

        cuotas_impagas = [c for c in grupo.cuotas if not c.pagada]
        if not cuotas_impagas:
            continue

        primera_impaga = min(cuotas_impagas, key=lambda c: c.numero_cuota)
        # Los grupos cargados a partir de una cuota mayor a 1 no se tocan.
        if primera_impaga.numero_cuota != 1:
            continue

        _, venc_viejo_esperado = calendario_tarjeta_service.resumen_de_compra(
            tarjeta,
            padre.fecha,
            proximo_resumen=False,
        )
        # Si la persona la mandó a propósito al próximo resumen, no se toca.
        if primera_impaga.fecha_vencimiento != venc_viejo_esperado:
            continue

        candidatos.append((grupo, padre.fecha))

    return candidatos


def _mover_cuotas_por_cambio_fechas(
    db: Session,
    tarjeta: TarjetaCredito,
    vencimiento_actual: date,
    fecha_vencimiento: date,
    grupos_candidatos: list[tuple[GrupoCuotas, date]],
) -> int:
    """
    Ejecuta pasos a y b sobre las cuotas sin pagar con el calendario nuevo ya
    flusheado, devolviendo la cantidad de cuotas efectivamente movidas sin
    contar dos veces la misma cuota.
    """
    cuotas_movidas_ids: set[UUID] = set()
    grupos_b_ids = {g.id for g, _ in grupos_candidatos}

    # Paso a: cuotas sin pagar con fecha_vencimiento == vencimiento_actual
    if vencimiento_actual != fecha_vencimiento:
        cuotas_resumen = (
            db.query(Cuota)
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .options(joinedload(Cuota.transaccion), joinedload(Cuota.grupo))
            .filter(
                GrupoCuotas.tarjeta_id == tarjeta.id,
                Cuota.pagada == False,  # noqa: E712
                Cuota.fecha_vencimiento == vencimiento_actual,
            )
            .all()
        )
        for cuota in cuotas_resumen:
            if cuota.grupo_id in grupos_b_ids:
                continue
            cuota.fecha_vencimiento = fecha_vencimiento
            if cuota.transaccion:
                cuota.transaccion.fecha = fecha_vencimiento
            if cuota.numero_cuota == 1 and cuota.grupo is not None:
                cuota.grupo.primer_vencimiento = fecha_vencimiento
            cuotas_movidas_ids.add(cuota.id)

    # Paso b: recalcular vencimientos de todas las cuotas sin pagar de compras
    # que cambiaron de resumen usando la misma regla que crear_cuotas.
    for grupo, fecha_compra in grupos_candidatos:
        cierre_nuevo, primer_venc_nuevo = calendario_tarjeta_service.resumen_de_compra(
            tarjeta,
            fecha_compra,
            proximo_resumen=False,
        )
        desde_c = date(cierre_nuevo.year, cierre_nuevo.month, 1)
        hasta_c = desde_c + relativedelta(months=grupo.cantidad_cuotas + 3)
        res_nuevos = calendario_tarjeta_service.resumenes(tarjeta, desde_c, hasta_c)

        idx_base = 0
        for idx, (c, v) in enumerate(res_nuevos):
            if v == primer_venc_nuevo or c == cierre_nuevo:
                idx_base = idx
                break

        for cuota in sorted(grupo.cuotas, key=lambda c: c.numero_cuota):
            if cuota.pagada:
                continue
            pos = idx_base + (cuota.numero_cuota - 1)
            if 0 <= pos < len(res_nuevos):
                nuevo_venc = res_nuevos[pos][1]
            else:
                nuevo_venc = primer_venc_nuevo
            if cuota.fecha_vencimiento != nuevo_venc:
                cuota.fecha_vencimiento = nuevo_venc
                if cuota.transaccion:
                    cuota.transaccion.fecha = nuevo_venc
                cuotas_movidas_ids.add(cuota.id)
            if cuota.numero_cuota == 1:
                grupo.primer_vencimiento = nuevo_venc

    return len(cuotas_movidas_ids)


def actualizar_fechas_resumen(
    db: Session,
    usuario_id: UUID,
    tarjeta_id: UUID,
    vencimiento_actual: date,
    fecha_cierre: date,
    fecha_vencimiento: date,
    hoy: date | None = None,
    commit: bool = True,
) -> dict:
    """
    Corrige cierre y vencimiento de un solo resumen y reubica cuotas sin pagar
    en una sola transacción atómica.
    """
    ref_hoy = hoy if hoy is not None else hoy_argentina()

    # Control 1: tarjeta existente del usuario
    tarjeta = (
        db.query(TarjetaCredito)
        .filter(
            TarjetaCredito.id == tarjeta_id,
            TarjetaCredito.usuario_id == usuario_id,
        )
        .first()
    )
    if not tarjeta:
        raise HTTPException(status_code=404, detail=ERR_TARJETA_NO_ENCONTRADA)

    # Control 2: vencimiento_actual corresponde a un resumen real de esa tarjeta
    cierre_actual, cierre_ant, cierre_sig = _buscar_resumen_y_vecinos(
        tarjeta, vencimiento_actual
    )

    # Control 3: no vencido ni pagado
    if vencimiento_actual < ref_hoy or _resumen_tiene_pago(
        db, tarjeta.id, vencimiento_actual
    ):
        raise HTTPException(status_code=409, detail=ERR_RESUMEN_PAGADO_O_VENCIDO)

    # Control 4: vencimiento posterior al cierre y dentro del mes siguiente
    if (
        fecha_vencimiento <= fecha_cierre
        or (fecha_vencimiento - fecha_cierre).days > 31
    ):
        raise HTTPException(status_code=400, detail=ERR_VENCIMIENTO_CIERRE)

    # Control 5: cierre nuevo en el mismo mes que el cierre actual
    if (
        fecha_cierre.year != cierre_actual.year
        or fecha_cierre.month != cierre_actual.month
    ):
        raise HTTPException(status_code=400, detail=ERR_CIERRE_OTRO_MES)

    # Control 6: cierre nuevo sin pisarse con resumen anterior o siguiente
    validar_cierre_sin_solape(fecha_cierre, cierre_ant, cierre_sig)

    # Leer candidatos del paso b con el calendario VIEJO antes de guardar la fila
    grupos_candidatos = _grupos_que_cambian_de_resumen(
        db, tarjeta, cierre_actual, fecha_cierre
    )

    try:
        # Guardar o reemplazar la fila en fechas_resumen_tarjeta del mes de ese cierre
        override = (
            db.query(FechaResumenTarjeta)
            .filter(
                FechaResumenTarjeta.tarjeta_id == tarjeta.id,
                extract("year", FechaResumenTarjeta.fecha_cierre) == fecha_cierre.year,
                extract("month", FechaResumenTarjeta.fecha_cierre) == fecha_cierre.month,
            )
            .first()
        )
        if override:
            override.fecha_cierre = fecha_cierre
            override.fecha_vencimiento = fecha_vencimiento
        else:
            override = FechaResumenTarjeta(
                tarjeta_id=tarjeta.id,
                fecha_cierre=fecha_cierre,
                fecha_vencimiento=fecha_vencimiento,
            )
            db.add(override)

        db.flush()
        # Limpiar la relación en memoria para que el calendario lea el nuevo override
        db.expire(tarjeta, ["fechas_resumen"])

        cuotas_movidas = _mover_cuotas_por_cambio_fechas(
            db=db,
            tarjeta=tarjeta,
            vencimiento_actual=vencimiento_actual,
            fecha_vencimiento=fecha_vencimiento,
            grupos_candidatos=grupos_candidatos,
        )

        if commit:
            db.commit()
        else:
            db.flush()
    except Exception:
        db.rollback()
        raise

    return {
        "ok": True,
        "fecha_cierre": fecha_cierre,
        "fecha_vencimiento": fecha_vencimiento,
        "cuotas_movidas": cuotas_movidas,
    }
