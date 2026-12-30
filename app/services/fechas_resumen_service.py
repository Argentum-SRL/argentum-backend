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
from app.services.cuotas_de_grupo import seguir_a_las_cuotas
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


def _recalcular_cuotas_de_grupos(
    tarjeta: TarjetaCredito,
    grupos_candidatos: list[tuple[GrupoCuotas, date]],
    cuotas_movidas_ids: set[UUID],
) -> None:
    """
    Recalcula todas las cuotas sin pagar de cada grupo candidato usando el
    calendario nuevo y la misma regla de crear_cuotas.
    """
    for grupo, fecha_compra in grupos_candidatos:
        cierre_nuevo, primer_venc_nuevo = (
            calendario_tarjeta_service.resumen_de_compra(
                tarjeta,
                fecha_compra,
                proximo_resumen=False,
            )
        )
        desde_c = date(cierre_nuevo.year, cierre_nuevo.month, 1)
        hasta_c = desde_c + relativedelta(months=grupo.cantidad_cuotas + 3)
        res_nuevos = calendario_tarjeta_service.resumenes(
            tarjeta, desde_c, hasta_c
        )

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


def _mover_lo_de_otros(db: Session, cuotas_ids: set[UUID]) -> None:
    """La parte de otros de una compra de un grupo cambia de fecha con su cuota."""
    if cuotas_ids:
        seguir_a_las_cuotas(db, db.query(Cuota).filter(Cuota.id.in_(cuotas_ids)).all())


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
    _recalcular_cuotas_de_grupos(tarjeta, grupos_candidatos, cuotas_movidas_ids)

    _mover_lo_de_otros(db, cuotas_movidas_ids)
    return len(cuotas_movidas_ids)


def identificar_abiertos_para_cambio_tarjeta(
    db: Session,
    tarjeta: TarjetaCredito,
    hoy: date,
) -> tuple[list[Cuota], list[tuple[GrupoCuotas, date]]]:
    """
    Con el calendario VIEJO (antes de editar la tarjeta) detecta:
    - cuotas sin pagar que pertenecen a un resumen abierto (cierre viejo >= hoy
      y sin pago registrado).
    - grupos que se recalculan enteros: arrancaron en cuota 1, su cuota 1 está
      en un resumen abierto y no fueron mandados a propósito al resumen siguiente.
    """
    cuotas_impagas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .options(
            joinedload(Cuota.transaccion),
            joinedload(Cuota.grupo).joinedload(GrupoCuotas.transaccion_padre),
            joinedload(Cuota.grupo)
            .joinedload(GrupoCuotas.cuotas)
            .joinedload(Cuota.transaccion),
        )
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Cuota.pagada == False,  # noqa: E712
        )
        .all()
    )
    if not cuotas_impagas:
        return [], []

    min_v = min(min(c.fecha_vencimiento for c in cuotas_impagas), hoy)
    max_v = max(max(c.fecha_vencimiento for c in cuotas_impagas), hoy)
    desde_v = date(min_v.year, min_v.month, 1) - relativedelta(months=3)
    hasta_v = date(max_v.year, max_v.month, 1) + relativedelta(months=3)
    res_viejos = calendario_tarjeta_service.resumenes(tarjeta, desde_v, hasta_v)
    cierre_por_venc = {v: c for c, v in res_viejos}
    cierre_por_mes = {(v.year, v.month): c for c, v in res_viejos}

    pagado_cache: dict[date, bool] = {}

    def _tiene_pago(venc: date) -> bool:
        if venc not in pagado_cache:
            pagado_cache[venc] = _resumen_tiene_pago(db, tarjeta.id, venc)
        return pagado_cache[venc]

    cuotas_abiertas: list[Cuota] = []
    abiertas_ids: set[UUID] = set()
    grupos_por_id: dict[UUID, GrupoCuotas] = {}

    for cuota in cuotas_impagas:
        venc = cuota.fecha_vencimiento
        cierre_viejo = cierre_por_venc.get(venc) or cierre_por_mes.get(
            (venc.year, venc.month)
        )
        if cierre_viejo is None or cierre_viejo < hoy:
            continue
        if _tiene_pago(venc):
            continue
        cuotas_abiertas.append(cuota)
        abiertas_ids.add(cuota.id)
        if cuota.grupo is not None:
            grupos_por_id[cuota.grupo.id] = cuota.grupo

    grupos_recalcular: list[tuple[GrupoCuotas, date]] = []
    for grupo in grupos_por_id.values():
        padre = grupo.transaccion_padre
        if padre is None or not grupo.cuotas:
            continue
        impagas_g = [c for c in grupo.cuotas if not c.pagada]
        if not impagas_g:
            continue
        primera_impaga = min(impagas_g, key=lambda c: c.numero_cuota)
        if primera_impaga.numero_cuota != 1:
            continue
        if primera_impaga.id not in abiertas_ids:
            continue
        _, venc_viejo_esperado = calendario_tarjeta_service.resumen_de_compra(
            tarjeta,
            padre.fecha,
            proximo_resumen=False,
        )
        if primera_impaga.fecha_vencimiento != venc_viejo_esperado:
            continue
        grupos_recalcular.append((grupo, padre.fecha))

    return cuotas_abiertas, grupos_recalcular


def recalcular_cuotas_cambio_tarjeta(
    db: Session,
    tarjeta: TarjetaCredito,
    cuotas_abiertas: list[Cuota],
    grupos_recalcular: list[tuple[GrupoCuotas, date]],
) -> int:
    """
    Aplica el recálculo de cuotas con el calendario NUEVO ya flusheado:
    - J-3: grupos completos recalculados desde la fecha de compra.
    - J-4: demás cuotas sin pagar en resúmenes abiertos al mismo mes del
      calendario nuevo.
    Devuelve la cantidad de cuotas efectivamente modificadas (cada cuota una vez).
    """
    cuotas_movidas_ids: set[UUID] = set()
    grupos_j3_ids = {g.id for g, _ in grupos_recalcular}

    # J-3: grupos completos recalculados con resumen_de_compra del calendario nuevo
    _recalcular_cuotas_de_grupos(tarjeta, grupos_recalcular, cuotas_movidas_ids)

    # J-4: demás cuotas sin pagar en resúmenes abiertos (mismo mes, día nuevo)
    cuotas_j4 = [
        c
        for c in cuotas_abiertas
        if c.grupo_id not in grupos_j3_ids and not c.pagada
    ]
    if cuotas_j4:
        min_v = min(c.fecha_vencimiento for c in cuotas_j4)
        max_v = max(c.fecha_vencimiento for c in cuotas_j4)
        desde_m = date(min_v.year, min_v.month, 1) - relativedelta(months=2)
        hasta_m = date(max_v.year, max_v.month, 1) + relativedelta(months=2)
        res_nuevos = calendario_tarjeta_service.resumenes(
            tarjeta, desde_m, hasta_m
        )
        mapa_venc = {(v.year, v.month): v for _, v in res_nuevos}

        for c in cuotas_j4:
            anio_c = c.fecha_vencimiento.year
            mes_c = c.fecha_vencimiento.month
            nuevo_venc = mapa_venc.get((anio_c, mes_c))
            if nuevo_venc is None:
                stmt_m = calendario_tarjeta_service.resumenes(
                    tarjeta,
                    date(anio_c, mes_c, 1) - relativedelta(months=1),
                    date(anio_c, mes_c, 1) + relativedelta(months=1),
                )
                for _, v in stmt_m:
                    if v.year == anio_c and v.month == mes_c:
                        nuevo_venc = v
                        break
            if nuevo_venc and c.fecha_vencimiento != nuevo_venc:
                c.fecha_vencimiento = nuevo_venc
                if c.transaccion:
                    c.transaccion.fecha = nuevo_venc
                if c.numero_cuota == 1 and c.grupo is not None:
                    c.grupo.primer_vencimiento = nuevo_venc
                cuotas_movidas_ids.add(c.id)

    _mover_lo_de_otros(db, cuotas_movidas_ids)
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
