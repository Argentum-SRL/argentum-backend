"""Armado de ítems, agrupación de partes, elección del principal y respuesta de /cobros."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.cobro_persona import CobroPersona
from app.models.usuario import CicloAjusteDireccion, CicloTipo, Usuario
from app.schemas.cobros import (
    CobroOut,
    CobrosResponse,
    DiaSiempreOut,
    ParteCobroOut,
    opciones_cobros,
)
from app.services.cobros_aprender_service import (
    CobroAprendido,
    CobroSimple,
    ParFuente,
    a_utc,
    aprender_cobros,
)
from app.services.cobros_aprendidos_service import lo_que_suele_cobrar
from app.services.cobros_dichos_service import (
    dia_de_orden_aprendido,
    dia_de_orden_dicho,
    distancia_circular_dias,
    fila_a_dicho,
    tiene_fecha,
)
from app.services.cobros_persona_datos_service import DatosIngresos
from app.services.cobros_reparto_service import Reparto, cobros_de_aprendido_en_par
from app.services.cobros_textos_service import (
    DIA_SIN_COBRO,
    TEXTO_MES_EL_QUE_MAS_PAGA,
    TEXTOS_REGLAS_NOMBRE,
    texto_de_aprendido,
    texto_de_cobro,
    texto_deja_de_arrancar,
)
from app.services.dolar_service import obtener_cotizaciones_por_fechas
from app.utils.fecha import TZ_ARGENTINA
from app.utils.formato import formatear_monto

FORMAS_ARRANCAN = frozenset({"mes", "quincena"})
_FORMAS_CON_DIA_OPCIONAL = frozenset({"mes", "quincena", "semana", "cada_14"})
_DIAS_ESPERA_COBRO = 45
_DIAS_ESPERA_CREADO = 62


@dataclass
class ItemArmado:
    """Ítem intermedio de la lista de cobros (fila guardada o cobro aprendido suelto)."""

    id: UUID
    fila: CobroPersona | None
    aprendido: CobroAprendido | None
    nombre: str
    texto: str
    detalle: str
    origen: str
    forma: str
    regla: str | None
    ajuste: str | None
    desde_dia: int | None
    hasta_dia: int | None
    dia_semana: int | None
    moneda: str
    arranca_mes: bool
    estado: str
    tipico: Decimal | None
    meses_distintos: set[tuple[int, int]]
    ultimo_cobro: date | None
    creado_en: datetime | None
    dia_orden: int | None
    junto_con_id: UUID | None
    cobros: tuple[CobroSimple, ...] = ()


def puede_arrancar(forma: str) -> bool:
    """True si la forma de cobro puede marcar el comienzo del mes."""
    return forma in FORMAS_ARRANCAN


def campos_desde_aprendido(
    aprendido: CobroAprendido,
) -> tuple[str, str | None, str | None, int | None, int | None, int | None]:
    """Traduce un CobroAprendido a los campos de forma/fecha de cobros_persona."""
    if aprendido.forma == "mes":
        if (aprendido.despues - aprendido.antes) <= 2 and aprendido.regla:
            return "mes", aprendido.regla, aprendido.ajuste, None, None, None
        return "mes", None, None, aprendido.primer_dia, aprendido.ultimo_dia, None
    return aprendido.forma, None, None, None, None, aprendido.dia_semana


def _nombre_de_par(par: ParFuente | None, datos_ing: DatosIngresos) -> str:
    if par is not None:
        if par[1] and par[1] in datos_ing.nombres_sub:
            return datos_ing.nombres_sub[par[1]]
        if par[0] and par[0] in datos_ing.nombres_cat:
            return datos_ing.nombres_cat[par[0]]
    return "Cobro"


def _formatear_monto_texto(monto: Decimal | None, moneda: str) -> str | None:
    if monto is None or monto <= Decimal("0"):
        return None
    if moneda == "ARS" and monto >= Decimal("1000"):
        redondeado = (monto / Decimal("1000")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        ) * Decimal("1000")
    else:
        redondeado = monto.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"Suele ser unos {formatear_monto(redondeado, moneda, con_decimales=False)}."


def id_libre_aprendido(
    usuario_id: UUID,
    clave: str,
    ocupados: set[UUID],
    id_fn: Callable[[UUID, str], UUID],
) -> UUID:
    """Devuelve el primer id determinístico libre para un aprendido suelto."""
    candidato = id_fn(usuario_id, clave)
    if candidato not in ocupados:
        return candidato
    sufijo = 2
    while True:
        candidato = id_fn(usuario_id, f"{clave}|{sufijo}")
        if candidato not in ocupados:
            return candidato
        sufijo += 1


def _es_fila_como_aprendida(fila: CobroPersona, par_eff: ParFuente | None) -> bool:
    """True si la fila muestra lo aprendido (fecha_dicha=False o sin día con fuente tomada)."""
    if not fila.fecha_dicha:
        return True
    d = fila_a_dicho(fila)
    return (
        fila.estado == "activo"
        and fila.forma in _FORMAS_CON_DIA_OPCIONAL
        and not tiene_fecha(d)
        and par_eff is not None
    )


def _aprendidos_vigentes(
    filas: Sequence[CobroPersona],
    lista_aprendidos: Sequence[CobroAprendido],
    datos_ing: DatosIngresos,
    repartos: Mapping[str, Reparto],
    hoy: date,
) -> tuple[
    dict[tuple[str, ParFuente], list[CobroAprendido]],
    dict[tuple[str, ParFuente], list[CobroSimple]],
]:
    """Lo aprendido y sus cobros por fuente. Donde hay algo terminado se aprende sin esos cobros."""
    ap_por_grupo: dict[tuple[str, ParFuente], list[CobroAprendido]] = {}
    for a in lista_aprendidos:
        ap_por_grupo.setdefault((a.moneda, a.par), []).append(a)
    cobros_por_grupo = {
        (moneda, par): list(cobros)
        for moneda, por_par in datos_ing.por_moneda_par.items()
        for par, cobros in por_par.items()
    }

    con_terminado: set[tuple[str, ParFuente]] = set()
    propios_app: dict[tuple[str, ParFuente], list[CobroSimple]] = {}
    for fila in filas:
        par = repartos[fila.moneda].par_por_id.get(str(fila.id))
        if par is None:
            continue
        if fila.estado == "terminado":
            con_terminado.add((fila.moneda, par))
        elif fila.estado == "activo" and not fila.fecha_dicha:
            propios_app.setdefault((fila.moneda, par), []).extend(
                (f, m) for f, m, _ in repartos[fila.moneda].propios_por_id.get(str(fila.id), ())
            )

    for grupo in con_terminado & cobros_por_grupo.keys():
        moneda, par = grupo
        vivos = [(f, m) for f, m, _ in repartos[moneda].sobrantes.get(par, ())]
        vivos.extend(propios_app.get(grupo, ()))
        vivos.sort()
        cobros_por_grupo[grupo] = vivos
        ap_por_grupo[grupo] = aprender_cobros({par: vivos}, moneda, hoy) if vivos else []
    return ap_por_grupo, cobros_por_grupo


def _emparejar_filas_y_sueltos(
    usuario_id: UUID,
    filas: Sequence[CobroPersona],
    ap_por_grupo: Mapping[tuple[str, ParFuente], list[CobroAprendido]],
    cobros_por_grupo: Mapping[tuple[str, ParFuente], list[CobroSimple]],
    repartos: Mapping[str, Reparto],
    hoy: date,
    id_fn: Callable[[UUID, str], UUID],
) -> tuple[dict[UUID, CobroAprendido], list[tuple[UUID, CobroAprendido]]]:
    """Empareja filas que muestran lo aprendido y filtra los turnos aprendidos sueltos (2.5)."""
    emparejado: dict[UUID, CobroAprendido] = {}
    usados_ap: set[str] = set()

    filas_por_grupo: dict[tuple[str, ParFuente], list[CobroPersona]] = {}
    for f in filas:
        if f.estado == "terminado":
            continue
        d = fila_a_dicho(f)
        par_eff = d.par if d.par is not None else repartos[f.moneda].par_por_id.get(str(f.id))
        if par_eff is not None and _es_fila_como_aprendida(f, par_eff):
            filas_por_grupo.setdefault((f.moneda, par_eff), []).append(f)

    for clave_grupo, filas_g in filas_por_grupo.items():
        aps_g = ap_por_grupo.get(clave_grupo, [])
        if not aps_g:
            continue
        pares_cand: list[tuple[int, int, int, CobroPersona, CobroAprendido]] = []
        for idx_f, fila in enumerate(filas_g):
            d_f = dia_de_orden_dicho(fila, hoy)
            for idx_a, ap in enumerate(aps_g):
                d_a = dia_de_orden_aprendido(ap, hoy)
                if d_f is not None and d_a is not None:
                    dist = distancia_circular_dias(d_f, d_a)
                elif fila.forma == ap.forma:
                    dist = 0 if fila.dia_semana == ap.dia_semana else 1
                else:
                    dist = 15
                pares_cand.append((dist, idx_f, idx_a, fila, ap))
        pares_cand.sort(key=lambda item: (item[0], item[1], item[2]))
        filas_ya: set[UUID] = set()
        for _dist, _if, _ia, fila, ap in pares_cand:
            if fila.id in filas_ya or ap.clave in usados_ap:
                continue
            emparejado[fila.id] = ap
            filas_ya.add(fila.id)
            usados_ap.add(ap.clave)

    # Un turno aprendido se muestra suelto solo si más de la mitad de sus cobros está en sobrantes.
    sueltos_validos: list[CobroAprendido] = []
    todos = [a for lista in ap_por_grupo.values() for a in lista]
    for ap in sorted(todos, key=lambda x: x.clave):
        if ap.clave in usados_ap:
            continue
        cobros_par = cobros_por_grupo.get((ap.moneda, ap.par), ())
        cobros_ap = cobros_de_aprendido_en_par(
            ap, ap_por_grupo.get((ap.moneda, ap.par), ()), cobros_par, hoy
        )
        if not cobros_ap:
            continue
        sobrantes_par = [
            (f, m) for f, m, _ in repartos[ap.moneda].sobrantes.get(ap.par, ())
        ]
        en_sobrantes = sum((Counter(cobros_ap) & Counter(sobrantes_par)).values())
        if en_sobrantes * 2 > len(cobros_ap):
            sueltos_validos.append(ap)

    ocupados = {f.id for f in filas}
    sueltos_con_id: list[tuple[UUID, CobroAprendido]] = []
    for ap in sueltos_validos:
        cid = id_libre_aprendido(usuario_id, ap.clave, ocupados, id_fn)
        ocupados.add(cid)
        sueltos_con_id.append((cid, ap))

    return emparejado, sueltos_con_id


def _cobros_de_fila_sin_aprendido(
    fila: CobroPersona,
    par_eff: ParFuente | None,
    filas: Sequence[CobroPersona],
    reparto: Reparto,
) -> list[CobroSimple]:
    """Cobros de una fila que hoy no tiene turno aprendido: los suyos o los de su fuente si es única."""
    propios = reparto.propios_por_id.get(str(fila.id), ())
    if not propios and par_eff is not None:
        misma_fuente = [
            f
            for f in filas
            if f.moneda == fila.moneda and reparto.par_por_id.get(str(f.id)) == par_eff
        ]
        if len(misma_fuente) == 1:
            propios = reparto.sobrantes.get(par_eff, ())
    return sorted(((f, m) for f, m, _ in propios), key=lambda c: (c[0], c[1]))


def armar_items(
    usuario_id: UUID,
    filas: Sequence[CobroPersona],
    lista_aprendidos: Sequence[CobroAprendido],
    datos_ing: DatosIngresos,
    repartos: Mapping[str, Reparto],
    hoy: date,
    id_fn: Callable[[UUID, str], UUID],
) -> tuple[list[ItemArmado], dict[UUID, CobroAprendido]]:
    """Arma todos los ítems visibles y devuelve también el mapa de aprendidos sueltos por id."""
    ap_por_par, cobros_por_grupo = _aprendidos_vigentes(
        filas, lista_aprendidos, datos_ing, repartos, hoy
    )
    emparejado, sueltos_con_id = _emparejar_filas_y_sueltos(
        usuario_id, filas, ap_por_par, cobros_por_grupo, repartos, hoy, id_fn
    )

    items: list[ItemArmado] = []
    for fila in filas:
        d = fila_a_dicho(fila)
        reparto_m = repartos[fila.moneda]
        par_eff = d.par if d.par is not None else reparto_m.par_por_id.get(str(fila.id))
        nombre = fila.nombre or _nombre_de_par(par_eff, datos_ing)
        # Uno terminado conserva la fecha que tenía, aunque después entre otra plata.
        ap = emparejado.get(fila.id) if fila.estado == "activo" else None
        como_ap = _es_fila_como_aprendida(fila, par_eff)

        if not como_ap:
            campos_f = (
                fila.forma,
                fila.regla,
                fila.ajuste,
                fila.desde_dia,
                fila.hasta_dia,
                fila.dia_semana,
            )
            texto = texto_de_cobro(*campos_f)
            origen, detalle = "persona", ""
            propios = [(f, m) for f, m, _ in reparto_m.propios_por_id.get(str(fila.id), ())]
            hist = reparto_m.historia_por_id.get(str(fila.id))
            hist_cobros = [(f, m) for f, m, _ in hist.cobros] if hist is not None else []
            fuente_monto = propios if len(propios) >= 2 else hist_cobros
            tipico = None
            if len(fuente_monto) >= 2:
                ultimos = [m for _, m in sorted(fuente_monto, key=lambda c: c[0])[-12:]]
                suele = lo_que_suele_cobrar(ultimos)
                tipico = suele[0] if suele is not None else None
            cobros_todos = propios + hist_cobros
            cobros_item = tuple(sorted(cobros_todos, key=lambda c: (c[0], c[1])))
            meses_dist = {(f.year, f.month) for f, _ in cobros_todos}
            ultimo_c = max((f for f, _ in cobros_todos), default=None)
            dia_ord = dia_de_orden_dicho(fila, hoy)
        elif ap is not None:
            campos_f = campos_desde_aprendido(ap)
            texto = texto_de_aprendido(ap)
            origen, detalle = "app", "Según lo que anotaste."
            if fila.fecha_dicha and ap.forma == "sin_fecha":
                # Todavía no se aprendió el día: vale lo que dijo ("Por quincena").
                campos_f = (fila.forma, None, None, None, None, None)
                texto = texto_de_cobro(*campos_f)
                origen, detalle = "persona", ""
            tipico = ap.tipico if ap.casos >= 2 else None
            cobros_ap = cobros_de_aprendido_en_par(
                ap,
                ap_por_par.get((ap.moneda, ap.par), ()),
                cobros_por_grupo.get((ap.moneda, ap.par), ()),
                hoy,
            )
            cobros_item = tuple(sorted(cobros_ap, key=lambda c: (c[0], c[1])))
            meses_dist = {(f.year, f.month) for f, _ in cobros_ap}
            ultimo_c = max((f for f, _ in cobros_ap), default=ap.ultima)
            dia_ord = dia_de_orden_aprendido(ap, hoy)
        else:
            campos_f = (
                fila.forma,
                fila.regla,
                fila.ajuste,
                fila.desde_dia,
                fila.hasta_dia,
                fila.dia_semana,
            )
            texto = texto_de_cobro(*campos_f)
            if fila.fecha_dicha:
                origen, detalle = "persona", ""
            else:
                origen, detalle = "app", "Según lo que anotaste."
            cobros_f = _cobros_de_fila_sin_aprendido(fila, par_eff, filas, reparto_m)
            cobros_item = tuple(cobros_f)
            suele = (
                lo_que_suele_cobrar([m for _, m in cobros_f[-12:]])
                if len(cobros_f) >= 2
                else None
            )
            tipico = suele[0] if suele is not None else None
            meses_dist = {(f.year, f.month) for f, _ in cobros_f}
            ultimo_c = max((f for f, _ in cobros_f), default=None)
            dia_ord = dia_de_orden_dicho(fila, hoy)

        items.append(
            ItemArmado(
                id=fila.id,
                fila=fila,
                aprendido=ap,
                nombre=nombre,
                texto=texto,
                detalle=detalle,
                origen=origen,
                forma=campos_f[0],
                regla=campos_f[1],
                ajuste=campos_f[2],
                desde_dia=campos_f[3],
                hasta_dia=campos_f[4],
                dia_semana=campos_f[5],
                moneda=fila.moneda,
                arranca_mes=bool(fila.arranca_mes),
                estado=fila.estado,
                tipico=tipico,
                meses_distintos=meses_dist,
                ultimo_cobro=ultimo_c,
                creado_en=fila.creado_en,
                dia_orden=dia_ord,
                junto_con_id=fila.junto_con_id,
                cobros=cobros_item,
            )
        )

    for cid, ap in sueltos_con_id:
        campos_f = campos_desde_aprendido(ap)
        cobros_ap = cobros_de_aprendido_en_par(
            ap,
            ap_por_par.get((ap.moneda, ap.par), ()),
            cobros_por_grupo.get((ap.moneda, ap.par), ()),
            hoy,
        )
        items.append(
            ItemArmado(
                id=cid,
                fila=None,
                aprendido=ap,
                nombre=_nombre_de_par(ap.par, datos_ing),
                texto=texto_de_aprendido(ap),
                detalle="Según lo que anotaste.",
                origen="app",
                forma=campos_f[0],
                regla=campos_f[1],
                ajuste=campos_f[2],
                desde_dia=campos_f[3],
                hasta_dia=campos_f[4],
                dia_semana=campos_f[5],
                moneda=ap.moneda,
                arranca_mes=False,
                estado="activo",
                tipico=ap.tipico if ap.casos >= 2 else None,
                meses_distintos={(f.year, f.month) for f, _ in cobros_ap},
                ultimo_cobro=max((f for f, _ in cobros_ap), default=ap.ultima),
                creado_en=None,
                dia_orden=dia_de_orden_aprendido(ap, hoy),
                junto_con_id=None,
                cobros=tuple(sorted(cobros_ap, key=lambda c: (c[0], c[1]))),
            )
        )

    return items, dict(sueltos_con_id)


def agrupar_partes(
    items: Sequence[ItemArmado],
) -> list[tuple[ItemArmado, list[ItemArmado]]]:
    """Agrupa las partes debajo de su cobro principal."""
    por_id = {it.id: it for it in items}
    partes_de: dict[UUID, list[ItemArmado]] = {}
    principales: list[ItemArmado] = []
    for it in items:
        if it.junto_con_id is not None and it.junto_con_id in por_id:
            partes_de.setdefault(it.junto_con_id, []).append(it)
        else:
            principales.append(it)
    return [(p, partes_de.get(p.id, [])) for p in principales]


def _tipico_mensual_grupo(principal: ItemArmado, partes: Sequence[ItemArmado]) -> Decimal:
    total = Decimal("0")
    for it in (principal, *partes):
        if it.tipico is None:
            continue
        factor = Decimal("2") if it.forma == "quincena" else Decimal("1")
        total += it.tipico * factor
    return total


def el_que_mas_paga(
    db: Session,
    agrupados: Sequence[tuple[ItemArmado, list[ItemArmado]]],
    hoy: date,
) -> ItemArmado | None:
    """Devuelve el cobro activo que puede arrancar y más paga por mes, o None si aún no se sabe."""
    activos = [(p, ps) for p, ps in agrupados if p.estado == "activo"]
    pueden = [(p, ps) for p, ps in activos if puede_arrancar(p.forma)]
    if not pueden:
        return None

    candidatos: list[tuple[ItemArmado, list[ItemArmado]]] = []
    for p, ps in pueden:
        meses = set(p.meses_distintos)
        ultimos_c = [it.ultimo_cobro for it in (p, *ps) if it.ultimo_cobro is not None]
        for pt in ps:
            meses.update(pt.meses_distintos)
        if len(meses) >= 2:
            candidatos.append((p, ps))
            continue
        ultimo_c = max(ultimos_c) if ultimos_c else None
        cobro_reciente = ultimo_c is not None and (hoy - ultimo_c).days <= _DIAS_ESPERA_COBRO
        creado_reciente = (
            p.creado_en is not None
            and (hoy - a_utc(p.creado_en).astimezone(TZ_ARGENTINA).date()).days
            <= _DIAS_ESPERA_CREADO
        )
        if cobro_reciente or creado_reciente:
            return None

    if not candidatos:
        return None

    cotizacion_usd: Decimal | None = None
    if any(p.moneda == "USD" for p, _ in candidatos):
        cots = obtener_cotizaciones_por_fechas(db, "oficial", {hoy})
        cot = cots.get(hoy)
        if cot is None or cot.compra is None:
            return None
        cotizacion_usd = Decimal(str(cot.compra))

    def _en_pesos(p: ItemArmado, ps: Sequence[ItemArmado]) -> Decimal:
        base = _tipico_mensual_grupo(p, ps)
        if p.moneda == "USD" and cotizacion_usd is not None:
            return base * cotizacion_usd
        return base

    ganador_p, _ = min(
        candidatos,
        key=lambda c: (
            -_en_pesos(c[0], c[1]),
            c[0].dia_orden if c[0].dia_orden is not None else 99,
            c[0].nombre.lower(),
            str(c[0].id),
        ),
    )
    return ganador_p


def elegir_principal(
    db: Session,
    usuario: Usuario,
    filas: Sequence[CobroPersona],
    agrupados: Sequence[tuple[ItemArmado, list[ItemArmado]]],
    hoy: date,
) -> ItemArmado | None:
    """Decide qué cobro arranca el mes cuando mes_modo='cobro' sin elegido (2.6). Solo lectura."""
    if usuario.mes_modo != "cobro" or any(f.arranca_mes for f in filas):
        return None
    return el_que_mas_paga(db, agrupados, hoy)


def _mes_texto(usuario: Usuario, filas: Sequence[CobroPersona]) -> str:
    if usuario.mes_modo != "cobro":
        return "Tu mes arranca siempre el mismo día."
    arrancan = [f for f in filas if f.arranca_mes]
    if not arrancan:
        return TEXTO_MES_EL_QUE_MAS_PAGA
    if any(f.estado == "activo" for f in arrancan):
        return "Tu mes arranca cuando cobrás."
    return "Elegí con qué cobro arranca tu mes."


def _texto_dia_siempre(valor: str, ajuste: CicloAjusteDireccion | None) -> str:
    if valor in TEXTOS_REGLAS_NOMBRE or valor.isdigit():
        return texto_de_cobro("mes", regla=valor, ajuste=ajuste.value if ajuste else None)
    return "El mismo de ahora"


def _dia_siempre(usuario: Usuario) -> DiaSiempreOut:
    """El día fijo que tiene la persona o, si su mes sigue al cobro, el que tenía antes de elegirlo."""
    from app.services.dashboard_service import _ciclo_anterior_de

    ref = _ciclo_anterior_de(usuario) if usuario.mes_modo == "cobro" else usuario
    if not ref.ciclo_tipo or not ref.ciclo_valor:
        tipo, valor, ajuste = CicloTipo.DIA_FIJO, DIA_SIN_COBRO, None
    else:
        tipo = CicloTipo(ref.ciclo_tipo)
        valor = str(ref.ciclo_valor)
        ajuste = (
            CicloAjusteDireccion(ref.ciclo_ajuste_direccion) if ref.ciclo_ajuste_direccion else None
        )
    return DiaSiempreOut(
        ciclo_tipo=tipo,
        ciclo_valor=str(valor),
        ciclo_ajuste_direccion=ajuste,
        texto=_texto_dia_siempre(str(valor), ajuste),
    )


def _a_cobro_out(principal: ItemArmado, partes: Sequence[ItemArmado]) -> CobroOut:
    montos = [it.tipico for it in (principal, *partes) if it.tipico is not None]
    suma = sum(montos, Decimal("0")) if montos else None
    partes_out = [
        ParteCobroOut(id=pt.id, nombre=pt.nombre, texto=pt.texto)
        for pt in sorted(partes, key=lambda x: (x.nombre.lower(), str(x.id)))
    ]
    return CobroOut(
        id=principal.id,
        nombre=principal.nombre,
        texto=principal.texto,
        detalle=principal.detalle,
        origen=principal.origen,
        forma=principal.forma,
        regla=principal.regla,
        ajuste=principal.ajuste,
        desde_dia=principal.desde_dia,
        hasta_dia=principal.hasta_dia,
        dia_semana=principal.dia_semana,
        moneda=principal.moneda,
        arranca_mes=principal.arranca_mes,
        puede_arrancar=puede_arrancar(principal.forma),
        estado=principal.estado,
        monto_texto=_formatear_monto_texto(suma, principal.moneda),
        partes=partes_out,
    )


def _clave_orden_grupo(par_grupo: tuple[ItemArmado, list[ItemArmado]]) -> tuple:
    p = par_grupo[0]
    return (
        0 if p.arranca_mes else 1,
        0 if p.dia_orden is not None else 1,
        p.dia_orden if p.dia_orden is not None else 99,
        p.nombre.lower(),
        str(p.id),
    )


def armar_respuesta(
    usuario: Usuario,
    filas: Sequence[CobroPersona],
    agrupados: Sequence[tuple[ItemArmado, list[ItemArmado]]],
) -> CobrosResponse:
    """Construye la respuesta final de /cobros ordenando activos y terminados."""
    activos = sorted(
        [(p, ps) for p, ps in agrupados if p.estado == "activo"],
        key=_clave_orden_grupo,
    )
    inactivos = sorted(
        [(p, ps) for p, ps in agrupados if p.estado != "activo"],
        key=_clave_orden_grupo,
    )
    return CobrosResponse(
        mes_modo=usuario.mes_modo if usuario.mes_modo in ("fijo", "cobro") else "fijo",
        mes_texto=_mes_texto(usuario, filas),
        aviso_deja_de_arrancar=texto_deja_de_arrancar(DIA_SIN_COBRO),
        dia_siempre=_dia_siempre(usuario),
        cobros=[_a_cobro_out(p, ps) for p, ps in activos],
        terminados=[_a_cobro_out(p, ps) for p, ps in inactivos],
        opciones=opciones_cobros(TEXTOS_REGLAS_NOMBRE),
    )


def resumen_admin_cobros(
    usuario: Usuario,
    filas: Sequence[CobroPersona],
    agrupados: Sequence[tuple[ItemArmado, list[ItemArmado]]],
) -> tuple[str, list[str]]:
    """Arma (mes_texto, cobros_texto) solo lectura y sin montos para la ficha de admin."""
    activos = sorted(
        [(p, ps) for p, ps in agrupados if p.estado == "activo"],
        key=_clave_orden_grupo,
    )
    cobros_texto: list[str] = []
    for principal, _partes in activos:
        linea = f"{principal.nombre}: {principal.texto}"
        if principal.origen == "app":
            linea += " (según lo que anotó)"
        cobros_texto.append(linea)

    if getattr(usuario, "mes_modo", "fijo") != "cobro":
        if usuario.ciclo_tipo and usuario.ciclo_valor:
            val_c = str(usuario.ciclo_valor).strip()
            if val_c in TEXTOS_REGLAS_NOMBRE or val_c.isdigit():
                ajuste_raw = getattr(usuario, "ciclo_ajuste_direccion", None)
                ajuste = ajuste_raw.value if hasattr(ajuste_raw, "value") else ajuste_raw
                dia_txt = texto_de_cobro("mes", regla=val_c, ajuste=ajuste)
                mes_texto = f"Siempre el mismo día: {dia_txt}"
            else:
                mes_texto = "Siempre el mismo día"
        else:
            mes_texto = "Sin configurar"
    else:
        arrancan = [f for f in filas if f.arranca_mes]
        if not arrancan:
            mes_texto = "Con el cobro que más le pague (esperando dos meses anotados)"
        else:
            elegido = next((p for p, _ in activos if p.arranca_mes), None)
            if elegido is not None:
                mes_texto = f"Cuando cobra: {elegido.nombre} ({elegido.texto})"
            else:
                mes_texto = "Cuando cobra (sin cobro activo)"

    return mes_texto, cobros_texto
