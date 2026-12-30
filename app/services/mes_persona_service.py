"""Servicio único que escribe inicios_mes y decide el resumen de cierre al cobrar (S3)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import json
import logging
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.cobro_persona import CobroPersona
from app.models.inicio_mes import InicioMes
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.subcategoria import Subcategoria
from app.models.transaccion import TipoTransaccion, Transaccion
from app.models.usuario import CicloAjusteDireccion, CicloTipo, Usuario
from app.services.cobros_aprender_service import ParFuente, a_utc
from app.services.cobros_aprendidos_service import (
    ReglaCobro,
    _fecha_mas_cercana,
    fechas_de_regla,
)
from app.services.cobros_dichos_service import (
    dicho_desde_aprendido,
    fila_a_dicho,
    id_texto,
    series_de,
)
from app.services.cobros_persona_datos_service import (
    DatosIngresos,
    ahora_utc,
    aprendidos_desde_datos,
    arranque_elegido,
    bloquear_usuario,
    cargar_filas_usuario,
    cargar_ingresos_800,
    completar_nombres_catalogo,
    repartir_por_monedas,
)
from app.services.cobros_persona_lista_service import (
    ItemArmado,
    agrupar_partes,
    armar_items,
)
from app.services.cobros_reparto_service import Reparto
from app.services.cobros_textos_service import dia_de_siempre
from app.services.dashboard_service import (
    MIN_DIAS_MES,
    esperando_cobro,
    get_ciclo_de_siempre,
    get_ciclo_fechas,
    sigue_al_cobro,
    siguiente_de_siempre,
)
from app.services.definiciones_service import condicion_ingreso
from app.services.mes_persona_calculo import (
    Arranque,
    EsperaTurno,
    FilaEscrita,
    Inicio,
    Turno,
    armar_turno,
    calcular_inicios,
    calcular_primera_fila,
    inicios_reactivacion,
    umbral_de_mitad,
)
from app.services.respuestas_cobro_service import (
    DIAS_ESPERA_TODAVIA_NO,
    cargar_respuestas,
)
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina

logger = logging.getLogger(__name__)

_CLAVE_ANOTADOS = "mes_persona_usuarios_revisar"
_CLAVE_EN_CURSO = "mes_persona_revisando"
_DIAS_ACTIVACION = 100
_DIAS_VENTANA_AVISO = 3
_DIAS_SIN_CLAVE_AVISO = 10

_correr_adelantos_cb: Callable[[Session, Usuario, date, bool], None] | None = None


def registrar_correr_adelantos(
    fn: Callable[[Session, Usuario, date, bool], None],
) -> None:
    """Registra el ajuste de adelantos de sueldo (inversión de dependencias con deudas)."""
    global _correr_adelantos_cb
    _correr_adelantos_cb = fn


def _cargar_inicios_usuario(db: Session, usuario_id: UUID) -> list[InicioMes]:
    """Lee las filas de inicios_mes del usuario refrescando el estado en sesión."""
    return (
        db.execute(
            select(InicioMes)
            .where(InicioMes.usuario_id == usuario_id)
            .order_by(InicioMes.fecha.asc())
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def _par_de_item(it: ItemArmado, repartos: Mapping[str, Reparto]) -> ParFuente | None:
    if it.fila is not None:
        dicho = fila_a_dicho(it.fila)
        if dicho.par is not None:
            return dicho.par
        par_rep = repartos[it.moneda].par_por_id.get(str(it.fila.id))
        if par_rep is not None:
            return par_rep
    if it.aprendido is not None:
        return it.aprendido.par
    return None


def _fechas_de_item_otro(it: ItemArmado, desde: date, hasta: date) -> list[date]:
    if it.aprendido is not None and it.aprendido.regla:
        regla = ReglaCobro(it.aprendido.regla, it.aprendido.ajuste, 0, 0, 0)
        return fechas_de_regla(regla, desde, hasta)
    if it.fila is not None:
        return [
            f
            for serie in series_de(fila_a_dicho(it.fila), desde, hasta)
            for f in serie.fechas
        ]
    if it.aprendido is not None:
        return [
            f
            for serie in series_de(dicho_desde_aprendido(it.aprendido), desde, hasta)
            for f in serie.fechas
        ]
    return []


def _dia_del_item(it: ItemArmado) -> tuple[str, str, str | None] | None:
    """Día del mes que corresponde a la fecha que muestra el cobro, o None si no tiene."""
    if it.regla or it.desde_dia is not None:
        return dia_de_siempre(it)
    return None


def _construir_arranque(
    db: Session,
    usuario: Usuario,
    ref_hoy: date,
    datos_ing: DatosIngresos,
    elegido_id: UUID | None = None,
    guardar: bool = True,
) -> Arranque | None:
    """Arma el Arranque del cobro activo que arranca el mes (o de `elegido_id`), o None."""
    from app.services.cobros_persona_service import id_de_aprendido

    filas = cargar_filas_usuario(db, usuario.id)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = aprendidos_desde_datos(
        db, usuario, ref_hoy, datos_ing, commit=False, guardar=guardar
    )
    repartos = repartir_por_monedas(filas, datos_ing, ref_hoy)
    items, _ = armar_items(
        usuario.id, filas, lista_ap, datos_ing, repartos, ref_hoy, id_de_aprendido
    )
    agrupados = agrupar_partes(items)

    if elegido_id is not None:
        elegido = next(
            ((p, ps) for p, ps in agrupados if p.id == elegido_id and p.estado == "activo"),
            None,
        )
    else:
        elegido = next(
            ((p, ps) for p, ps in agrupados if p.arranca_mes and p.estado == "activo"),
            None,
        )
    if elegido is None:
        return None

    principal, partes = elegido
    moneda = principal.moneda
    pares = frozenset(
        par
        for it in (principal, *partes)
        if (par := _par_de_item(it, repartos)) is not None
    )

    por_dia: dict[date, Decimal] = {}
    meta_mon = datos_ing.meta_por_moneda_par.get(moneda, {})
    for par in pares:
        for fecha_c, monto_c, _fc in meta_mon.get(par, ()):
            if fecha_c <= ref_hoy:
                por_dia[fecha_c] = por_dia.get(fecha_c, Decimal("0")) + monto_c
    cobros_ord = tuple(sorted(por_dia.items()))

    tipicos = [
        it.tipico
        for it in (principal, *partes)
        if it.tipico is not None and it.tipico > Decimal("0")
    ]
    mitad = (sum(tipicos, Decimal("0")) / Decimal("2")) if tipicos else None

    segunda_quincena: Callable[[date, date], list[date]] | None = None

    if principal.aprendido is not None and principal.aprendido.regla:
        ap = principal.aprendido
        regla_ap = ReglaCobro(ap.regla, ap.ajuste, 0, 0, 0)

        def _turnos_ap(desde: date, hasta: date) -> list[Turno]:
            return [
                armar_turno(f, ap.antes, ap.despues)
                for f in fechas_de_regla(regla_ap, desde, hasta)
            ]

        turnos_fn = _turnos_ap
    else:
        if principal.fila is not None:
            dicho = fila_a_dicho(principal.fila)
        else:
            assert principal.aprendido is not None
            dicho = dicho_desde_aprendido(principal.aprendido)

        if dicho.forma == "mes" and dicho.regla:
            dists: list[int] = []
            for fc, mc in cobros_ord:
                if mc < umbral_de_mitad(mitad, cobros_ord, fc):
                    continue
                fe = _fecha_mas_cercana(dicho.regla, dicho.ajuste, fc)
                dist = (fc - fe).days
                if abs(dist) <= 7:
                    dists.append(dist)
            ultimas = dists[-12:]
            antes_d = min(ultimas) if ultimas else 0
            despues_d = max(ultimas) if ultimas else 0

            def _turnos_regla(desde: date, hasta: date) -> list[Turno]:
                series = series_de(dicho, desde, hasta)
                fechas = series[0].fechas if series else []
                return [armar_turno(f, antes_d, despues_d) for f in fechas]

            turnos_fn = _turnos_regla
        elif (
            dicho.forma == "mes"
            and dicho.desde_dia is not None
            and dicho.hasta_dia is not None
        ):
            largo = (dicho.hasta_dia - dicho.desde_dia) % 31
            mitad_r = largo // 2
            atraso_r = largo - mitad_r

            def _turnos_rango(desde: date, hasta: date) -> list[Turno]:
                series = series_de(dicho, desde, hasta)
                fechas = series[0].fechas if series else []
                return [armar_turno(f, -mitad_r, atraso_r) for f in fechas]

            turnos_fn = _turnos_rango
        elif (
            dicho.forma == "quincena"
            and dicho.desde_dia is not None
            and dicho.hasta_dia is not None
        ):

            def _turnos_quincena(desde: date, hasta: date) -> list[Turno]:
                series = series_de(dicho, desde, hasta)
                fechas = series[0].fechas if series else []
                return [armar_turno(f, 0, 0) for f in fechas]

            def _segunda(desde: date, hasta: date) -> list[date]:
                series = series_de(dicho, desde, hasta)
                return series[1].fechas if len(series) > 1 else []

            turnos_fn = _turnos_quincena
            segunda_quincena = _segunda
        else:

            def _turnos_siempre(desde: date, hasta: date) -> list[Turno]:
                fechas: list[date] = []
                actual = siguiente_de_siempre(usuario, desde)
                while actual <= hasta:
                    fechas.append(actual)
                    actual = siguiente_de_siempre(usuario, actual + timedelta(days=1))
                return [armar_turno(f, 0, 0) for f in fechas]

            turnos_fn = _turnos_siempre

    ids_grupo = {principal.id, *(pt.id for pt in partes)}
    otros_items = [
        it
        for it in items
        if it.id not in ids_grupo
        and it.estado == "activo"
        and it.moneda == moneda
        and it.forma in ("mes", "quincena")
        and _par_de_item(it, repartos) in pares
    ]

    def _otros_fn(desde: date, hasta: date) -> list[date]:
        fechas_set: set[date] = set()
        for it in otros_items:
            fechas_set.update(_fechas_de_item_otro(it, desde, hasta))
        if segunda_quincena is not None:
            fechas_set.update(segunda_quincena(desde, hasta))
        return sorted(fechas_set)

    return Arranque(
        moneda=moneda,
        pares=pares,
        mitad=mitad,
        cobros=cobros_ord,
        turnos=turnos_fn,
        otros=_otros_fn,
        dia=_dia_del_item(principal),
        dia_aprendido=principal.aprendido is not None,
        ids=frozenset(str(i) for i in ids_grupo),
    )


def _filas_escritas_info(
    db: Session,
    usuario_id: UUID,
    filas: Sequence[InicioMes],
    fecha_ultima: date | None,
    ref_hoy: date,
) -> list[FilaEscrita]:
    """Construye FilaEscrita verificando qué transacciones siguen siendo ingreso de esa fecha."""
    tx_ids = [f.transaccion_id for f in filas if f.transaccion_id is not None]
    validas: dict[UUID, tuple[date, str, ParFuente]] = {}
    if tx_ids:
        desde = min(f.fecha for f in filas)
        cond = condicion_ingreso(
            usuario_id=usuario_id,
            desde=desde,
            hasta=ref_hoy,
            moneda=None,
            hoy=ref_hoy,
        )
        rows = (
            db.query(
                Transaccion.id,
                Transaccion.fecha,
                Transaccion.moneda,
                Transaccion.categoria_id,
                Transaccion.subcategoria_id,
                Subcategoria.nombre,
            )
            .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
            .filter(cond, Transaccion.id.in_(tx_ids))
            .all()
        )
        for tx_id, f_raw, mon_raw, cat_id, sub_id, sub_nom in rows:
            if (sub_nom or "").strip().lower() == "aguinaldo":
                continue
            fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
            mon_str = mon_raw.value if hasattr(mon_raw, "value") else str(mon_raw).upper()
            validas[tx_id] = (fecha_tx, mon_str, (id_texto(cat_id), id_texto(sub_id)))

    resultado: list[FilaEscrita] = []
    for fila in filas:
        info = validas.get(fila.transaccion_id) if fila.transaccion_id is not None else None
        es_valida = info is not None and info[0] == fila.fecha
        resultado.append(
            FilaEscrita(
                fecha=fila.fecha,
                origen=fila.origen,
                movimiento_valido=es_valida,
                par=info[2] if es_valida else None,
                moneda=info[1] if es_valida else None,
                es_ultima=(fecha_ultima is not None and fila.fecha == fecha_ultima),
            )
        )
    return resultado


def _tx_por_fecha_arranque(
    db: Session,
    usuario_id: UUID,
    arranque: Arranque | None,
    fechas: Sequence[date],
    ref_hoy: date,
) -> dict[date, UUID]:
    """Ingreso más grande de los pares y moneda del arranque en cada fecha (empate: id menor)."""
    if arranque is None or not arranque.pares or not fechas:
        return {}
    fechas_set = set(fechas)
    cond = condicion_ingreso(
        usuario_id=usuario_id,
        desde=min(fechas_set),
        hasta=min(max(fechas_set), ref_hoy),
        moneda=arranque.moneda,
        hoy=ref_hoy,
    )
    rows = (
        db.query(
            Transaccion.id,
            Transaccion.fecha,
            Transaccion.monto,
            Transaccion.categoria_id,
            Transaccion.subcategoria_id,
            Subcategoria.nombre,
        )
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .filter(cond, Transaccion.fecha.in_(fechas_set))
        .all()
    )
    mejor: dict[date, tuple[Decimal, UUID]] = {}
    for tx_id, f_raw, m_raw, cat_id, sub_id, sub_nom in rows:
        if (sub_nom or "").strip().lower() == "aguinaldo":
            continue
        par = (id_texto(cat_id), id_texto(sub_id))
        if par not in arranque.pares:
            continue
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        prev = mejor.get(fecha_tx)
        if prev is None or (-monto_tx, tx_id) < (-prev[0], prev[1]):
            mejor[fecha_tx] = (monto_tx, tx_id)
    return {f: tx_id for f, (_monto, tx_id) in mejor.items()}


def _aplicar_cambios_cola(
    db: Session,
    usuario_id: UUID,
    cola_actual: Sequence[InicioMes],
    deseados: Sequence[Inicio],
    arranque: Arranque | None,
    ref_hoy: date,
) -> bool:
    """Actualiza solo las filas que cambian conservando creado_en al mover de fecha."""
    fechas_cobro = [d.fecha for d in deseados if d.origen == "cobro"]
    tx_por_fecha = _tx_por_fecha_arranque(db, usuario_id, arranque, fechas_cobro, ref_hoy)
    actual_por_fecha = {f.fecha: f for f in cola_actual}

    objetivo: list[tuple[date, str, UUID | None]] = []
    for item in deseados:
        if item.origen == "siempre":
            tx_id = None
        elif item.origen == "persona":
            prev = actual_por_fecha.get(item.fecha)
            tx_id = prev.transaccion_id if prev is not None else None
        else:
            tx_id = tx_por_fecha.get(item.fecha)
            if tx_id is None:
                prev = actual_por_fecha.get(item.fecha)
                if prev is not None and prev.origen == "cobro":
                    tx_id = prev.transaccion_id
        objetivo.append((item.fecha, item.origen, tx_id))

    estado_actual = [(f.fecha, f.origen, f.transaccion_id) for f in cola_actual]
    if estado_actual == objetivo:
        return False

    objetivo_por_fecha = {f: (o, t) for f, o, t in objetivo}
    coincidentes: set[date] = set()
    sobrantes: list[InicioMes] = []
    for fila in cola_actual:
        if fila.fecha in objetivo_por_fecha:
            orig, tx_id = objetivo_por_fecha[fila.fecha]
            fila.origen = orig
            fila.transaccion_id = tx_id
            coincidentes.add(fila.fecha)
        else:
            sobrantes.append(fila)

    pendientes = [item for item in objetivo if item[0] not in coincidentes]
    comunes = min(len(sobrantes), len(pendientes))

    # Borrar las sobras antes de mover fechas para respetar uq_inicios_mes_usuario_fecha.
    for fila in sobrantes[comunes:]:
        db.delete(fila)
    if len(sobrantes) > comunes:
        db.flush()

    for fila, (nueva_f, orig, tx_id) in zip(sobrantes[:comunes], pendientes[:comunes]):
        fila.fecha = nueva_f
        fila.origen = orig
        fila.transaccion_id = tx_id

    ahora = ahora_utc()
    for nueva_f, orig, tx_id in pendientes[comunes:]:
        db.add(
            InicioMes(
                usuario_id=usuario_id,
                fecha=nueva_f,
                origen=orig,
                transaccion_id=tx_id,
                creado_en=ahora,
            )
        )

    return True


def _esperas_de_arranque(
    db: Session,
    usuario_id: UUID,
    arranque: Arranque | None,
    ref_hoy: date,
) -> list[EsperaTurno]:
    """Traduce respuestas de tipo 'cobro' de los pares del arranque a EsperaTurno."""
    if arranque is None or not arranque.pares:
        return []
    resps = cargar_respuestas(db, usuario_id, arranque.moneda, ref_hoy)
    esperas: list[EsperaTurno] = []
    for resp in resps:
        if resp.tipo != "cobro" or resp.par not in arranque.pares:
            continue
        if resp.respuesta in ("todavia_no", "una_parte", "no_entro"):
            esperas.append(
                EsperaTurno(
                    fecha=resp.fecha,
                    hasta=resp.fecha + timedelta(days=DIAS_ESPERA_TODAVIA_NO),
                )
            )
        elif resp.respuesta in ("no_este_mes", "entro"):
            esperas.append(EsperaTurno(fecha=resp.fecha, hasta=None))
    return esperas


def preview_mes(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    hoy: date | None = None,
) -> tuple[date, date | None] | None:
    """Comienzo y fin del mes actual si arrancara con `cobro_id` (fin=None si espera). Solo lectura."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    arranque = _construir_arranque(
        db, usuario, ref_hoy, datos_ing, elegido_id=cobro_id
    )
    if arranque is None:
        return None
    # Al elegirlo se guarda el día del cobro: la vista previa cuenta con ese día.
    ref: Any = usuario
    if arranque.dia is not None:
        tipo, valor, ajuste = _normalizar_ciclo(*arranque.dia)
        ref = SimpleNamespace(
            ciclo_tipo=tipo, ciclo_valor=valor, ciclo_ajuste_direccion=ajuste
        )
    siguiente = lambda d: siguiente_de_siempre(ref, d)
    base_act = get_ciclo_de_siempre(
        ref, ref_hoy - timedelta(days=_DIAS_ACTIVACION)
    )[0]
    calculados = calcular_inicios(base_act, (), arranque, siguiente, ref_hoy)
    if not calculados:
        return None
    comienzo = calculados[-1].fecha
    fin = siguiente(comienzo + timedelta(days=MIN_DIAS_MES)) - timedelta(days=1)
    if fin < ref_hoy:
        return comienzo, None
    return comienzo, fin


def _revisar_bloqueado(
    db: Session,
    usuario: Usuario,
    ref_hoy: date,
    cambio_de_cobro: bool,
    reactivando: bool,
    siguiente_viejo: Callable[[date], date] | None = None,
    cambio_de_dia: bool = False,
) -> bool:
    """Núcleo de revisar con el usuario ya bloqueado y refrescado."""
    filas = _cargar_inicios_usuario(db, usuario.id)
    fechas_cobro_antes = {f.fecha for f in filas if f.origen == "cobro"}
    estaba_esperando = bool(filas) and (
        siguiente_de_siempre(usuario, filas[-1].fecha + timedelta(days=MIN_DIAS_MES))
        <= ref_hoy
    )

    datos_ing = cargar_ingresos_800(db, usuario.id, ref_hoy)
    arranque = _construir_arranque(db, usuario, ref_hoy, datos_ing)
    esperas = _esperas_de_arranque(db, usuario.id, arranque, ref_hoy)
    siguiente = lambda d: siguiente_de_siempre(usuario, d)
    ciclo_siempre = lambda d: get_ciclo_de_siempre(usuario, d)
    fecha_ultima = filas[-1].fecha if filas else None

    if cambio_de_dia and len(filas) >= 2 and filas[-2].origen == "siempre":
        # Si cambió el día de siempre, el mes cerrado anterior queda fijo y no se mueve.
        filas[-2].origen = "persona"

    if not filas:
        base_act = ciclo_siempre(ref_hoy - timedelta(days=_DIAS_ACTIVACION))[0]
        calculados = calcular_inicios(
            base_act, (), arranque, siguiente, ref_hoy, esperas=esperas
        )
        elegido = (
            calculados[-1]
            if calculados
            else Inicio(fecha=ciclo_siempre(ref_hoy)[0], origen="siempre")
        )
        cola_actual: Sequence[InicioMes] = ()
        deseados: list[Inicio] = [elegido]
    elif reactivando:
        deseados = inicios_reactivacion(
            filas[-1].fecha,
            arranque,
            siguiente,
            ref_hoy,
            esperas=esperas,
            siguiente_viejo=siguiente_viejo,
        )
        if cambio_de_dia and len(deseados) == 1 and filas[-1].origen == "siempre":
            # Al agregar solo el mes en curso, la fila previa pasa a ser la anteúltima cerrada.
            filas[-1].origen = "persona"
        cola_actual = ()
    elif cambio_de_cobro:
        if len(filas) >= 2:
            cola_actual = filas[-1:]
            escritas = _filas_escritas_info(
                db, usuario.id, cola_actual, fecha_ultima, ref_hoy
            )
            deseados = calcular_inicios(
                filas[-2].fecha, escritas, arranque, siguiente, ref_hoy, esperas=esperas
            )
            if filas[-2].origen == "siempre" or not deseados:
                # El mes cerrado queda fijo: el cobro nuevo no lo mueve, tampoco si todavía no entró
                # y ese mes vuelve a ser el último.
                filas[-2].origen = "persona"
        else:
            cola_actual = filas
            base_act = ciclo_siempre(ref_hoy - timedelta(days=_DIAS_ACTIVACION))[0]
            calculados = calcular_inicios(
                base_act, (), arranque, siguiente, ref_hoy, esperas=esperas
            )
            elegido = (
                calculados[-1]
                if calculados
                else Inicio(fecha=ciclo_siempre(ref_hoy)[0], origen="siempre")
            )
            deseados = [elegido]
    elif len(filas) >= 3:
        cola_actual = filas[-2:]
        escritas = _filas_escritas_info(
            db, usuario.id, cola_actual, fecha_ultima, ref_hoy
        )
        deseados = calcular_inicios(
            filas[-3].fecha, escritas, arranque, siguiente, ref_hoy, esperas=esperas
        )
    else:
        cola_actual = filas
        escritas = _filas_escritas_info(
            db, usuario.id, cola_actual, fecha_ultima, ref_hoy
        )
        primera = calcular_primera_fila(
            escritas[0], arranque, siguiente, ciclo_siempre, ref_hoy, esperas=esperas
        )
        siguientes = calcular_inicios(
            primera.fecha, escritas[1:], arranque, siguiente, ref_hoy, esperas=esperas
        )
        deseados = [primera, *siguientes]

    cambio = _aplicar_cambios_cola(
        db, usuario.id, cola_actual, deseados, arranque, ref_hoy
    )
    db.flush()
    db.expire(usuario, ["inicios_mes"])

    filas_despues = _cargar_inicios_usuario(db, usuario.id)
    fechas_cobro_despues = {f.fecha for f in filas_despues if f.origen == "cobro"}
    entro_el_cobro = estaba_esperando and bool(fechas_cobro_despues - fechas_cobro_antes)

    if (
        arranque is not None
        and arranque.dia is not None
        and arranque.dia_aprendido
        and filas_despues[-1].origen == "cobro"
        and filas_despues[-1].fecha not in fechas_cobro_antes
        and _guardar_dia(usuario, arranque.dia)
    ):
        # La persona no dijo el día y la app lo aprendió. Se mira solo cuando un cobro arranca
        # un mes nuevo: así el fin del mes en curso no se corre con cada cobro.
        cambio_de_dia = True
        if len(filas_despues) >= 2 and filas_despues[-2].origen == "siempre":
            filas_despues[-2].origen = "persona"
        db.flush()

    if _correr_adelantos_cb is not None:
        _correr_adelantos_cb(db, usuario, ref_hoy, entro_el_cobro)

    if cambio or cambio_de_dia or esperando_cobro(usuario):
        from app.services import presupuesto_mes_service

        presupuesto_mes_service.acomodar_periodos(db, usuario, ref_hoy)

    return cambio


def revisar(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
    cambio_de_cobro: bool = False,
    reactivando: bool = False,
    siguiente_viejo: Callable[[date], date] | None = None,
    cambio_de_dia: bool = False,
) -> bool:
    """Recalcula y actualiza inicios_mes si el usuario sigue al cobro. Devuelve si cambió."""
    if not sigue_al_cobro(usuario):
        return False

    ref_hoy = hoy or hoy_argentina()
    bloquear_usuario(db, usuario)
    db.refresh(usuario, attribute_names=["mes_modo"])
    if not sigue_al_cobro(usuario):
        return False

    cambio = _revisar_bloqueado(
        db,
        usuario,
        ref_hoy,
        cambio_de_cobro,
        reactivando,
        siguiente_viejo=siguiente_viejo,
        cambio_de_dia=cambio_de_dia,
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return cambio


def revisar_todos(db: Session, hoy: date | None = None) -> int:
    """Revisa una por una todas las personas en mes_modo 'cobro' con commit por persona."""
    if not settings.MES_SIGUE_COBRO:
        return 0
    ref_hoy = hoy or hoy_argentina()
    ids = (
        db.execute(select(Usuario.id).where(Usuario.mes_modo == "cobro"))
        .scalars()
        .all()
    )
    cambiados = 0
    for uid in ids:
        try:
            usuario = db.get(Usuario, uid)
            if usuario is None:
                continue
            if revisar(db, usuario, hoy=ref_hoy, commit=True):
                cambiados += 1
        except Exception as exc:
            db.rollback()
            logger.warning(
                "Error al revisar inicio de mes de un usuario: %s",
                type(exc).__name__,
            )
    return cambiados


def _normalizar_ciclo(
    tipo: CicloTipo | str | None,
    valor: str | None,
    ajuste: CicloAjusteDireccion | str | None,
) -> tuple[CicloTipo | None, str | None, CicloAjusteDireccion | None]:
    """Normaliza los tres campos del día de siempre a enums del modelo."""
    t = (
        tipo
        if isinstance(tipo, CicloTipo)
        else (CicloTipo(str(tipo)) if tipo else None)
    )
    v = str(valor) if valor is not None and str(valor) != "" else None
    a = (
        ajuste
        if isinstance(ajuste, CicloAjusteDireccion)
        else (CicloAjusteDireccion(str(ajuste)) if ajuste else None)
    )
    return t, v, a


def _serializar_ciclo(
    tipo: CicloTipo,
    valor: str,
    ajuste: CicloAjusteDireccion | None,
) -> str:
    """Formatea el ciclo como 'tipo|valor|ajuste' (ajuste vacío si no hay)."""
    ajuste_txt = ajuste.value if ajuste is not None else ""
    return f"{tipo.value}|{valor}|{ajuste_txt}"


def dia_guardado(usuario: Usuario) -> str | None:
    """El día de siempre que la persona tiene guardado, como texto, o None si no tiene."""
    tipo, valor, ajuste = _normalizar_ciclo(
        usuario.ciclo_tipo, usuario.ciclo_valor, usuario.ciclo_ajuste_direccion
    )
    if tipo is None or valor is None:
        return None
    return _serializar_ciclo(tipo, valor, ajuste)


def _dejar_como_estaba(db: Session, usuario: Usuario, dia_antes: str | None) -> bool:
    """Si se arrepintió antes de que cerrara un mes y vuelve al día que tenía, saca el comienzo guardado."""
    inicios = _cargar_inicios_usuario(db, usuario.id)
    dia_ahora = dia_guardado(usuario)
    original = usuario.ciclo_anterior or dia_antes or dia_ahora
    if len(inicios) != 1 or dia_ahora is None or dia_ahora != original:
        return False
    db.delete(inicios[0])
    usuario.ciclo_anterior = None
    db.flush()
    return True


def _guardar_dia(usuario: Usuario, dia: tuple[str, str, str | None]) -> bool:
    """Guarda `dia` como día de siempre; False si ya era ese. Conserva ciclo_anterior."""
    antes = _normalizar_ciclo(
        usuario.ciclo_tipo, usuario.ciclo_valor, usuario.ciclo_ajuste_direccion
    )
    nuevo = _normalizar_ciclo(*dia)
    if nuevo == antes:
        return False
    tipo_antes, valor_antes, ajuste_antes = antes
    # Guardar ciclo_anterior solo si está vacío y la persona ya tenía día configurado.
    if not usuario.ciclo_anterior and tipo_antes is not None and valor_antes is not None:
        usuario.ciclo_anterior = _serializar_ciclo(
            tipo_antes, valor_antes, ajuste_antes
        )
    usuario.ciclo_tipo, usuario.ciclo_valor, usuario.ciclo_ajuste_direccion = nuevo
    return True


def _actualizar_dia_desde_cobro(
    db: Session,
    usuario: Usuario,
    fila_arranca: CobroPersona,
    ref_hoy: date,
) -> tuple[bool, Callable[[date], date] | None]:
    """Guarda en la persona el día del cobro elegido si cambió; conserva ciclo_anterior."""
    tipo_antes, valor_antes, ajuste_antes = _normalizar_ciclo(
        usuario.ciclo_tipo,
        usuario.ciclo_valor,
        usuario.ciclo_ajuste_direccion,
    )
    dia = dia_de_siempre(fila_arranca)
    if not (fila_arranca.regla or fila_arranca.desde_dia is not None):
        # No dijo el día: si la app ya lo sabe por lo que anotó, vale ese.
        arranque = _construir_arranque(
            db, usuario, ref_hoy, cargar_ingresos_800(db, usuario.id, ref_hoy)
        )
        if arranque is not None and arranque.dia is not None:
            dia = arranque.dia
    if not _guardar_dia(usuario, dia):
        return False, None
    db.flush()

    ref_viejo = SimpleNamespace(
        ciclo_tipo=tipo_antes,
        ciclo_valor=valor_antes,
        ciclo_ajuste_direccion=ajuste_antes,
    )
    return True, (lambda d: siguiente_de_siempre(ref_viejo, d))


def cambio_de_modo(
    db: Session,
    usuario: Usuario,
    modo_antes: str | None,
    arrancaba_antes: tuple | None,
    hoy: date | None = None,
    commit: bool = True,
    dia_antes: str | None = None,
) -> bool:
    """Alinea inicios_mes y presupuestos tras cambiar modo o cobro que arranca el mes.

    `dia_antes` es el `dia_guardado` de antes, si en el mismo cambio también se eligió el día.
    """
    if not settings.MES_SIGUE_COBRO:
        return False

    ref_hoy = hoy or hoy_argentina()
    modo_prev = modo_antes or "fijo"
    modo_ahora = getattr(usuario, "mes_modo", "fijo")

    if modo_prev == "fijo" and modo_ahora == "cobro":
        filas_cobro = cargar_filas_usuario(db, usuario.id)
        fila_arranca = next(
            (f for f in filas_cobro if f.arranca_mes and f.estado == "activo"),
            None,
        )
        cambio_dia = False
        sig_viejo: Callable[[date], date] | None = None
        if fila_arranca is not None:
            cambio_dia, sig_viejo = _actualizar_dia_desde_cobro(
                db, usuario, fila_arranca, ref_hoy
            )
        tiene_filas = bool(_cargar_inicios_usuario(db, usuario.id))
        return revisar(
            db,
            usuario,
            hoy=ref_hoy,
            commit=commit,
            cambio_de_cobro=False,
            reactivando=tiene_filas,
            siguiente_viejo=sig_viejo if tiene_filas else None,
            cambio_de_dia=cambio_dia,
        )

    if modo_prev == "cobro" and modo_ahora == "cobro":
        filas_cobro = cargar_filas_usuario(db, usuario.id)
        arrancaba_ahora = arranque_elegido(filas_cobro)
        cambio_arranque = arrancaba_ahora != arrancaba_antes
        cambio_dia = False
        if cambio_arranque:
            fila_arranca = next(
                (f for f in filas_cobro if f.arranca_mes and f.estado == "activo"),
                None,
            )
            if fila_arranca is not None:
                cambio_dia, _ = _actualizar_dia_desde_cobro(
                    db, usuario, fila_arranca, ref_hoy
                )
        return revisar(
            db,
            usuario,
            hoy=ref_hoy,
            commit=commit,
            cambio_de_cobro=cambio_arranque,
            reactivando=False,
            cambio_de_dia=cambio_dia,
        )

    if modo_prev == "cobro" and modo_ahora == "fijo":
        from app.services import presupuesto_mes_service

        como_estaba = _dejar_como_estaba(db, usuario, dia_antes)
        db.expire(usuario, ["inicios_mes"])
        if como_estaba:
            presupuesto_mes_service.volver_a_siempre(db, usuario, ref_hoy)
        else:
            presupuesto_mes_service.acomodar_periodos(db, usuario, ref_hoy)
        if commit:
            db.commit()
        else:
            db.flush()
        return False

    return False


def _es_ingreso_valor(valor: Any) -> bool:
    if valor is None:
        return False
    texto = valor.value if hasattr(valor, "value") else str(valor)
    return str(texto).lower() == TipoTransaccion.INGRESO.value


def _es_o_era_ingreso(obj: Transaccion) -> bool:
    if _es_ingreso_valor(getattr(obj, "tipo", None)):
        return True
    estado = sa_inspect(obj, raiseerr=False)
    if estado is not None and "tipo" in estado.attrs:
        anteriores = estado.attrs.tipo.history.deleted or ()
        if any(_es_ingreso_valor(val) for val in anteriores):
            return True
    return False


def _tiene_ingresos_pendientes(session: Session) -> bool:
    for grupo in (session.new, session.dirty, session.deleted):
        for obj in grupo:
            if isinstance(obj, Transaccion) and _es_o_era_ingreso(obj):
                return True
    return False


def anotar_cambios(session: Session) -> None:
    """After flush: anota usuarios cuyas transacciones de ingreso cambiaron."""
    if not settings.MES_SIGUE_COBRO or session.info.get(_CLAVE_EN_CURSO):
        return
    anotados: set[UUID] = session.info.setdefault(_CLAVE_ANOTADOS, set())
    for grupo in (session.new, session.dirty, session.deleted):
        for obj in grupo:
            if isinstance(obj, Transaccion) and _es_o_era_ingreso(obj):
                uid = getattr(obj, "usuario_id", None)
                if uid is not None:
                    anotados.add(uid)


def limpiar_anotados_si_rollback(session: Session) -> None:
    """Limpia los usuarios anotados si se deshace la transacción principal."""
    if not session.in_nested_transaction():
        session.info.pop(_CLAVE_ANOTADOS, None)


def revisar_anotados(session: Session) -> None:
    """Before commit: revisa en savepoint a cada persona en 'cobro' cuyos ingresos cambiaron."""
    if not settings.MES_SIGUE_COBRO:
        session.info.pop(_CLAVE_ANOTADOS, None)
        return
    if session.in_nested_transaction() or session.info.get(_CLAVE_EN_CURSO):
        return
    if not session.info.get(_CLAVE_ANOTADOS) and not _tiene_ingresos_pendientes(session):
        return

    session.flush()
    anotados = session.info.pop(_CLAVE_ANOTADOS, None)
    if not anotados:
        return

    session.info[_CLAVE_EN_CURSO] = True
    try:
        for uid in sorted(anotados, key=str):
            usuario = session.get(Usuario, uid)
            if usuario is None or not sigue_al_cobro(usuario):
                continue
            try:
                with session.begin_nested():
                    revisar(session, usuario, commit=False)
            except Exception as exc:
                logger.warning(
                    "Error al revisar inicio de mes al guardar ingreso: %s",
                    type(exc).__name__,
                )
    finally:
        session.info.pop(_CLAVE_EN_CURSO, None)


def _datos_template_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            cargado = json.loads(raw)
            if isinstance(cargado, dict):
                return cargado
        except ValueError:
            # Se ignora: si el JSON guardado no es un diccionario válido, se trata como vacío.
            return {}
    return {}


def mes_cerrado_para_avisar(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
) -> tuple[date, date] | None:
    """Devuelve el mes cerrado a avisar para quien sigue al cobro, o None si no toca."""
    if not sigue_al_cobro(usuario):
        return None

    ref_hoy = hoy or hoy_argentina()
    m0_ini, _ = get_ciclo_fechas(usuario, ref_hoy)
    filas = _cargar_inicios_usuario(db, usuario.id)
    fila_m0 = next((f for f in filas if f.fecha == m0_ini), None)
    if fila_m0 is None or fila_m0.creado_en is None:
        return None

    creado_dia = a_utc(fila_m0.creado_en).astimezone(TZ_ARGENTINA).date()
    if not (0 <= (ref_hoy - creado_dia).days <= _DIAS_VENTANA_AVISO):
        return None
    if len(filas) == 1 and not (0 <= (ref_hoy - m0_ini).days <= _DIAS_VENTANA_AVISO):
        return None

    cerrado_ini, cerrado_fin = get_ciclo_fechas(usuario, m0_ini - timedelta(days=1))

    previas = (
        db.execute(
            select(Notificacion).where(
                Notificacion.usuario_id == usuario.id,
                Notificacion.tipo == TipoNotificacion.RESUMEN_CICLO,
            )
        )
        .scalars()
        .all()
    )
    desde_sin_clave = m0_ini - timedelta(days=_DIAS_SIN_CLAVE_AVISO)
    for notif in previas:
        datos = _datos_template_dict(notif.datos_template)
        mes_ini_raw = datos.get("mes_inicio")
        if mes_ini_raw:
            try:
                prev_ini = date.fromisoformat(str(mes_ini_raw))
            except ValueError:
                # Se ignora: formato de fecha inválido en datos_template previo.
                continue
            if abs((prev_ini - cerrado_ini).days) < MIN_DIAS_MES:
                return None
        elif notif.created_at is not None:
            creada_dia = a_utc(notif.created_at).astimezone(TZ_ARGENTINA).date()
            if creada_dia >= desde_sin_clave:
                return None

    return cerrado_ini, cerrado_fin
