"""Detección de preguntas vigentes sobre cobros y carga de contexto (paso S4)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping, Sequence
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.cobro_persona import CobroPersona
from app.models.respuesta_cobro import RespuestaCobro
from app.models.usuario import Usuario
from app.services import cobros_persona_service, mes_persona_service
from app.services.cobros_aprender_service import (
    CobroSimple,
    ParFuente,
    _rango_circular,
    a_utc,
    son_parecidos,
)
from app.services.cobros_aprendidos_service import (
    _fecha_mas_cercana,
    aprender_regla,
    lo_que_suele_cobrar,
)
from app.services.cobros_dichos_service import (
    dicho_desde_aprendido,
    distancia_circular_dias,
    fila_a_dicho,
    series_de,
)
from app.services.cobros_esperados_service import (
    MINIMO_EN_ACTUALIZAR_SALDO,
    CobroEsperado,
    _ajustes_de_saldo,
    cobros_pendientes_y_tapados,
)
from app.services.cobros_persona_datos_service import (
    DatosIngresos,
    aprendidos_desde_datos,
    aprendidos_dormidos,
    cargar_filas_usuario as cargar_cobros_usuario,
    cargar_ingresos_800,
    completar_nombres_catalogo,
    repartir_por_monedas,
)
from app.services.cobros_persona_lista_service import (
    ItemArmado,
    agrupar_partes,
    armar_items,
    campos_desde_aprendido,
    el_que_mas_paga,
)
from app.services.cobros_reparto_service import Reparto, es_posterior_al_cambio
from app.services.cobros_textos_service import texto_de_cobro
from app.services.dashboard_service import get_ciclo_de_siempre
from app.services.dolar_service import obtener_cotizaciones_por_fechas
from app.services.ingreso_habitual_service import (
    calcular_mediana,
    obtener_ingreso_habitual,
)
from app.services.respuestas_cobro_service import (
    DIAS_MISMO_TURNO,
    cargar_filas_usuario as cargar_respuestas_usuario,
    clave_de_cobro,
    leer_clave,
)
from app.services.textos_avisos_web import (
    texto_pregunta_cambio_fecha,
    texto_pregunta_ofrecer_modo,
)
from app.utils.fecha import TZ_ARGENTINA

DIAS_ATRAS_PREGUNTA = 30
_DIAS_AJUSTE_LISTA = 7
_DIAS_RECIENTE_MONTO = 20
_DIAS_ENFRIAMIENTO_MONTO = 62
_DIAS_VIGENCIA_OFRECER = 7
_FACTOR_CAMBIO_MONTO = Decimal("1.5")
_AGUINALDO_MIN = Decimal("0.45")
_AGUINALDO_MAX = Decimal("0.55")
_RESPUESTAS_ATRASADO = frozenset({"si", "todavia_no", "una_parte", "no_entro"})
_FORMAS_SIN_PREGUNTA = frozenset({"dia_o_trabajo", "sin_fecha"})
_FORMAS_CAMBIO_MONTO = frozenset({"mes", "quincena", "semana", "cada_14"})


@dataclass
class ContextoPreguntas:
    """Datos de cobros del usuario ya cargados para evaluar preguntas."""

    datos_ing: DatosIngresos
    filas: list[CobroPersona]
    repartos: dict[str, Reparto]
    items: list[ItemArmado]
    agrupados: list[tuple[ItemArmado, list[ItemArmado]]]
    respuestas: list[RespuestaCobro]
    grupo_por_item: dict[UUID, tuple[ItemArmado, list[ItemArmado]]]


@dataclass
class GrupoPendiente:
    """Grupo de cobros juntos (o uno solo) que faltan entrar."""

    principal: ItemArmado
    partes: list[ItemArmado]
    moneda: str
    miembros: list[tuple[CobroEsperado, ItemArmado]]
    clave: str
    par: ParFuente | None
    fecha: date
    monto: Decimal
    parcial: bool
    fila_existente: RespuestaCobro | None = None
    reabrir: bool = False


@dataclass
class CandCambioFecha:
    """Candidato de pregunta cambio_fecha con la forma nueva calculada."""

    fila_cobro: CobroPersona
    clave: str
    propuesta: tuple[str, str | None, str | None, int | None, int | None, int | None]
    texto: str
    fecha_tercero: date


def dia_ar(dt: datetime) -> date:
    """Devuelve la fecha calendario de `dt` en hora de Argentina."""
    return a_utc(dt).astimezone(TZ_ARGENTINA).date()


def cargar_contexto(
    db: Session, usuario: Usuario, hoy: date
) -> ContextoPreguntas | None:
    """Carga ingresos, cobros, aprendidos, repartos y respuestas; None si no hay ingresos."""
    datos_ing = cargar_ingresos_800(db, usuario.id, hoy)
    tiene_ingresos = any(
        bool(lista)
        for por_par in datos_ing.meta_por_moneda_par.values()
        for lista in por_par.values()
    )
    if not tiene_ingresos:
        return None

    filas = cargar_cobros_usuario(db, usuario.id)
    completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = aprendidos_desde_datos(db, usuario, hoy, datos_ing, commit=False)
    repartos = repartir_por_monedas(filas, datos_ing, hoy)
    items, _ = armar_items(
        usuario.id,
        filas,
        lista_ap,
        datos_ing,
        repartos,
        hoy,
        cobros_persona_service.id_de_aprendido,
    )
    agrupados = agrupar_partes(items)
    grupo_por_item: dict[UUID, tuple[ItemArmado, list[ItemArmado]]] = {}
    for principal, partes in agrupados:
        grupo_por_item[principal.id] = (principal, partes)
        for parte in partes:
            grupo_por_item[parte.id] = (principal, partes)
    # Lo que no está en la lista: solo para preguntar por lo que el motor todavía espera
    dormidos, _ = armar_items(
        usuario.id,
        [],
        aprendidos_dormidos(filas, repartos, lista_ap, datos_ing, hoy),
        datos_ing,
        repartos,
        hoy,
        cobros_persona_service.id_de_aprendido,
    )
    for dormido in dormidos:
        if dormido.id not in grupo_por_item:
            items.append(dormido)
            grupo_por_item[dormido.id] = (dormido, [])
    respuestas = cargar_respuestas_usuario(db, usuario.id)
    return ContextoPreguntas(
        datos_ing=datos_ing,
        filas=filas,
        repartos=repartos,
        items=items,
        agrupados=agrupados,
        respuestas=respuestas,
        grupo_por_item=grupo_por_item,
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


def esta_abierta(fila: RespuestaCobro, hoy: date) -> bool:
    """True si se puede contestar: sin respuesta, para volver a preguntar o ya vuelta a mostrar."""
    if fila.respuesta is None:
        return True
    if fila.volver_a_preguntar is not None and fila.volver_a_preguntar <= hoy:
        return True
    if (
        fila.volver_a_preguntar is None
        and fila.respondida_en is not None
        and a_utc(fila.preguntada_en) > a_utc(fila.respondida_en)
    ):
        return True
    return False


def _estado_respuesta_par(
    respuestas: Sequence[RespuestaCobro],
    moneda: str,
    par: ParFuente | None,
    fecha: date,
    margen: int,
    hoy: date,
) -> tuple[str, RespuestaCobro | None]:
    """Clasifica el estado previo de un turno: 'libre', 'abierta', 'reabrir' o 'bloqueada'."""
    cercanas: list[tuple[int, RespuestaCobro]] = []
    for fila in respuestas:
        if fila.tipo != "cobro" or not fila.clave or fila.clave.startswith("saldo|"):
            continue
        leida = leer_clave(fila.clave)
        if leida is None:
            continue
        mon, r_par, r_fecha = leida
        if mon != moneda or r_par != par:
            continue
        dist = abs((r_fecha - fecha).days)
        if dist <= margen:
            cercanas.append((dist, fila))

    if not cercanas:
        return "libre", None

    cercanas.sort(key=lambda x: (x[0], a_utc(x[1].preguntada_en)))
    fila = cercanas[0][1]
    if fila.respuesta is None:
        return "abierta", fila
    if fila.volver_a_preguntar is not None and fila.volver_a_preguntar <= hoy:
        return "reabrir", fila
    if (
        fila.volver_a_preguntar is None
        and fila.respondida_en is not None
        and a_utc(fila.preguntada_en) > a_utc(fila.respondida_en)
        and dia_ar(fila.preguntada_en) == hoy
    ):
        return "abierta", fila
    return "bloqueada", fila


def _distancia_item_a_fecha(it: ItemArmado, fecha: date) -> int:
    """Distancia mínima en días entre los turnos del ítem y `fecha`."""
    dicho = None
    if it.fila is not None:
        dicho = fila_a_dicho(it.fila)
    elif it.aprendido is not None:
        dicho = dicho_desde_aprendido(it.aprendido)
    if dicho is not None:
        series = series_de(
            dicho,
            fecha - timedelta(days=20),
            fecha + timedelta(days=20),
            it.cobros,
        )
        fechas = [f for s in series for f in s.fechas]
        if fechas:
            return min(abs((f - fecha).days) for f in fechas)
    if it.dia_orden is not None:
        return distancia_circular_dias(it.dia_orden, fecha.day)
    return 999


def emparejar_item(
    pend: CobroEsperado,
    moneda: str,
    ctx: ContextoPreguntas,
) -> ItemArmado | None:
    """Empareja un CobroEsperado con su ItemArmado activo (por cobro_id o par más cercano)."""
    activos = [
        it for it in ctx.items if it.estado == "activo" and it.moneda == moneda
    ]
    if pend.cobro_id:
        elegido = next((it for it in activos if str(it.id) == pend.cobro_id), None)
        if elegido is None or elegido.forma in _FORMAS_SIN_PREGUNTA:
            return None
        return elegido

    del_par = [
        it for it in activos if _par_de_item(it, ctx.repartos) == pend.par
    ]
    if not del_par:
        return None
    elegido = min(
        del_par,
        key=lambda it: (_distancia_item_a_fecha(it, pend.fecha), str(it.id)),
    )
    if elegido.forma in _FORMAS_SIN_PREGUNTA:
        return None
    # Dijo que cobra por día o sin fecha y no se sabe con qué fuente: puede ser esta, no se pregunta
    if elegido.fila is None and any(
        it.forma in _FORMAS_SIN_PREGUNTA and _par_de_item(it, ctx.repartos) is None
        for it in activos
    ):
        return None
    return elegido


def pendientes_moneda(
    db: Session,
    usuario: Usuario,
    moneda: str,
    hoy: date,
    hasta: date,
    mirar_ajustes: bool = True,
) -> list[CobroEsperado]:
    """Pendientes con atras=30 e incluir_temprano=True para preguntas."""
    res_ing = obtener_ingreso_habitual(
        db, usuario, hoy=hoy, moneda=moneda, incluir_temprano=True
    )
    pends, _ = cobros_pendientes_y_tapados(
        db,
        usuario,
        res_ing,
        hoy,
        hasta,
        moneda=moneda,
        con_estimados=True,
        atras=DIAS_ATRAS_PREGUNTA,
        mirar_ajustes=mirar_ajustes,
    )
    return pends


def _agrupar_pendientes(
    pends: Sequence[CobroEsperado],
    moneda: str,
    ctx: ContextoPreguntas,
    hoy: date,
    exigir_atraso: bool,
    solo_sin_respuesta: bool = False,
) -> list[GrupoPendiente]:
    """Junta pendientes por grupo de principal y filtra por respuestas previas."""
    por_princ: dict[UUID, list[tuple[CobroEsperado, ItemArmado]]] = {}
    for pend in pends:
        if pend.fecha > hoy:
            continue
        item = emparejar_item(pend, moneda, ctx)
        if item is None:
            continue
        principal, _partes = ctx.grupo_por_item.get(item.id, (item, []))
        if principal.estado != "activo":
            continue
        por_princ.setdefault(principal.id, []).append((pend, item))

    grupos: list[GrupoPendiente] = []
    for princ_id, miembros in por_princ.items():
        principal, partes = ctx.grupo_por_item[princ_id]
        miembros.sort(key=lambda pair: (pair[0].fecha, -pair[0].monto))
        if exigir_atraso and not any(
            hoy > p.fecha + timedelta(days=p.atraso) for p, _ in miembros
        ):
            continue

        primero_p, _ = miembros[0]
        margen = min(7, primero_p.tolerancia)
        estado_r, fila_r = _estado_respuesta_par(
            ctx.respuestas, moneda, primero_p.par, primero_p.fecha, margen, hoy
        )
        if solo_sin_respuesta:
            if estado_r != "libre" and not (
                estado_r == "abierta" and fila_r is not None and fila_r.respuesta is None
            ):
                continue
        elif estado_r == "bloqueada":
            continue

        clave = (
            fila_r.clave
            if fila_r is not None and not solo_sin_respuesta
            else clave_de_cobro(moneda, primero_p.par, primero_p.fecha)
        )
        monto_total = sum((p.monto for p, _ in miembros), Decimal("0"))
        parcial = any(p.parcial for p, _ in miembros)
        grupos.append(
            GrupoPendiente(
                principal=principal,
                partes=partes,
                moneda=moneda,
                miembros=miembros,
                clave=clave,
                par=primero_p.par,
                fecha=primero_p.fecha,
                monto=monto_total,
                parcial=parcial,
                fila_existente=fila_r if not solo_sin_respuesta else None,
                reabrir=(estado_r == "reabrir" and not solo_sin_respuesta),
            )
        )
    return grupos


def candidato_lista_saldo(
    db: Session,
    usuario: Usuario,
    ctx: ContextoPreguntas,
    hoy: date,
    moneda_forzada: str | None = None,
    permitir_clave_abierta: str | None = None,
) -> tuple[str, str, list[GrupoPendiente]] | None:
    """E3: busca '¿Cuáles te entraron?' cuando un ajuste de saldo coincide con >= 2 cobros."""
    monedas = (moneda_forzada,) if moneda_forzada else ("ARS", "USD")
    desde_aj = hoy - timedelta(days=_DIAS_AJUSTE_LISTA)

    for moneda in monedas:
        ajustes = _ajustes_de_saldo(db, usuario, desde_aj, hoy, moneda)
        positivos = [(f, m) for f, m in ajustes if m > Decimal("0")]
        if not positivos:
            continue
        fecha_ult = max(f for f, _ in positivos)
        clave = f"saldo|{moneda}|{fecha_ult.isoformat()}"

        fila_prev = next(
            (r for r in ctx.respuestas if r.tipo == "cobro" and r.clave == clave),
            None,
        )
        if fila_prev is not None and fila_prev.respuesta is not None:
            if clave != permitir_clave_abierta:
                continue

        pends = pendientes_moneda(
            db, usuario, moneda, hoy, hoy, mirar_ajustes=False
        )
        cercanos = [
            p
            for p in pends
            if p.fecha <= hoy
            and any(abs((f_aj - p.fecha).days) <= _DIAS_AJUSTE_LISTA for f_aj, _ in positivos)
        ]
        grupos = _agrupar_pendientes(
            cercanos, moneda, ctx, hoy, exigir_atraso=False, solo_sin_respuesta=True
        )
        if len(grupos) < 2:
            continue
        suma_aj = sum((m for _, m in ajustes), Decimal("0"))
        mas_chico = min(g.monto for g in grupos)
        if suma_aj < mas_chico * MINIMO_EN_ACTUALIZAR_SALDO:
            continue
        grupos.sort(key=lambda g: (g.fecha, -g.monto, g.clave))
        return moneda, clave, grupos

    return None


def buscar_cobro_pendiente(
    db: Session, usuario: Usuario, ctx: ContextoPreguntas, hoy: date
) -> GrupoPendiente | None:
    """E2: elige el cobro pendiente más viejo (empate: más plata) en ARS o USD."""
    candidatos: list[GrupoPendiente] = []
    for moneda in ("ARS", "USD"):
        pends = pendientes_moneda(db, usuario, moneda, hoy, hoy, mirar_ajustes=True)
        candidatos.extend(
            _agrupar_pendientes(pends, moneda, ctx, hoy, exigir_atraso=True)
        )
    if not candidatos:
        return None

    cot_usd: Decimal | None = None
    if any(c.moneda == "USD" for c in candidatos) and any(
        c.moneda == "ARS" for c in candidatos
    ):
        cot = obtener_cotizaciones_por_fechas(db, "oficial", {hoy}).get(hoy)
        if cot is not None and cot.compra is not None:
            cot_usd = Decimal(str(cot.compra))

    def _valor_orden(g: GrupoPendiente) -> Decimal:
        if g.moneda == "USD" and cot_usd is not None:
            return g.monto * cot_usd
        return g.monto

    return min(
        candidatos,
        key=lambda g: (g.fecha, -_valor_orden(g), g.moneda, g.clave),
    )


def agrupar_cobros_en_turnos(
    cobros: Sequence[CobroSimple],
    ventana: int,
    hoy: date,
) -> list[tuple[date, Decimal]]:
    """Agrupa cobros <= hoy a `ventana` días o menos del primero del turno."""
    grupos: list[list[CobroSimple]] = []
    for f, m in sorted(
        (c for c in cobros if c[0] <= hoy), key=lambda c: (c[0], c[1])
    ):
        if grupos and (f - grupos[-1][0][0]).days <= ventana:
            grupos[-1].append((f, m))
        else:
            grupos.append([(f, m)])
    return [(g[0][0], sum((m for _, m in g), Decimal("0"))) for g in grupos]


def _es_sueldo_o_jubilacion(
    moneda: str, par: ParFuente | None, datos_ing: DatosIngresos
) -> bool:
    if par is None:
        return False
    if datos_ing.niveles_por_moneda.get(moneda, {}).get(par) == 0:
        return True
    cat_nom = (datos_ing.nombres_cat.get(par[0] or "", "")).lower()
    sub_nom = (datos_ing.nombres_sub.get(par[1] or "", "")).lower()
    return "sueldo" in sub_nom or "jubil" in sub_nom or "jubil" in cat_nom


def buscar_cambio_monto(
    ctx: ContextoPreguntas, hoy: date
) -> tuple[str, ItemArmado, date, Decimal] | None:
    """E4: detecta un cobro reciente >= 1,5x lo habitual (sin aguinaldo ni enfriamiento)."""
    candidatos: list[tuple[date, Decimal, str, ItemArmado]] = []
    for it in ctx.items:
        if it.estado != "activo" or it.forma not in _FORMAS_CAMBIO_MONTO:
            continue
        par = _par_de_item(it, ctx.repartos)
        if par is None:
            continue
        ventana = 3 if it.forma in ("semana", "cada_14") else 7
        turnos = agrupar_cobros_en_turnos(it.cobros, ventana, hoy)
        if len(turnos) < 3:
            continue
        f_ult, m_ult = turnos[-1]
        if not (0 <= (hoy - f_ult).days <= _DIAS_RECIENTE_MONTO):
            continue

        anteriores = [m for _, m in turnos[:-1]]
        suele = lo_que_suele_cobrar(anteriores)
        if suele is None or suele[0] <= Decimal("0"):
            continue
        base = suele[0]
        ultimos_6 = anteriores[-6:]
        parecidos = sum(1 for m in ultimos_6 if son_parecidos(m, base))
        if parecidos * 3 < len(ultimos_6) * 2:
            continue
        if m_ult < base * _FACTOR_CAMBIO_MONTO:
            continue
        # Varios cobros juntos después de un "Todavía no" o "Una parte": es lo atrasado, no un aumento
        en_ultimo = sum(1 for f, _ in it.cobros if 0 <= (f - f_ult).days <= ventana)
        if en_ultimo > 1 and any(
            fila.tipo == "cobro"
            and fila.respuesta in _RESPUESTAS_ATRASADO
            and (leida := leer_clave(fila.clave)) is not None
            and (leida[0], leida[1]) == (it.moneda, par)
            and leida[2] - timedelta(days=ventana) <= f_ult <= leida[2] + timedelta(days=45)
            for fila in ctx.respuestas
        ):
            continue

        # Dos cobros enteros pegados (uno tarde y el siguiente): tampoco es un aumento
        enteros = sum(
            1
            for f, m in it.cobros
            if 0 <= (f - f_ult).days <= ventana and son_parecidos(m, base)
        )
        if enteros > 1:
            continue

        es_fecha_ag = (f_ult.month in (6, 12)) or (
            f_ult.month in (7, 1) and f_ult.day <= 10
        )
        excedente = m_ult - base
        es_medio = base * _AGUINALDO_MIN <= excedente <= base * _AGUINALDO_MAX
        if (
            es_fecha_ag
            and es_medio
            and _es_sueldo_o_jubilacion(it.moneda, par, ctx.datos_ing)
        ):
            continue

        clave = clave_de_cobro(it.moneda, par, f_ult)
        bloqueado = False
        for fila in ctx.respuestas:
            if fila.tipo != "cambio_monto":
                continue
            if fila.clave == clave:
                if fila.respuesta is not None:
                    bloqueado = True
                    break
                continue
            leida = leer_clave(fila.clave)
            if leida is None:
                continue
            mon_r, par_r, fecha_r = leida
            if mon_r == it.moneda and par_r == par:
                if f_ult - timedelta(days=_DIAS_ENFRIAMIENTO_MONTO) <= fecha_r <= f_ult:
                    bloqueado = True
                    break
        if bloqueado:
            continue
        candidatos.append((f_ult, m_ult, clave, it))

    if not candidatos:
        return None
    f_ult, m_ult, clave, it = min(
        candidatos, key=lambda c: (c[0], -c[1], c[2])
    )
    return clave, it, f_ult, m_ult


def _fuera_de_lo_dicho(fila: CobroPersona, fecha: date) -> bool:
    """True si `fecha` cae fuera del margen esperado de la fecha declarada en `fila`."""
    if fila.forma == "mes":
        if fila.regla:
            cercana = _fecha_mas_cercana(fila.regla, fila.ajuste, fecha)
            return abs((fecha - cercana).days) > 2
        if fila.desde_dia is not None and fila.hasta_dia is not None:
            largo = (fila.hasta_dia - fila.desde_dia) % 31
            pos = (fecha.day - fila.desde_dia) % 31
            if pos <= largo:
                return False
            d1 = distancia_circular_dias(fecha.day, fila.desde_dia)
            d2 = distancia_circular_dias(fecha.day, fila.hasta_dia)
            return d1 > 1 and d2 > 1
        return False
    if fila.forma == "semana" and fila.dia_semana is not None:
        return fecha.weekday() != fila.dia_semana
    return False


def buscar_cambio_fecha(
    ctx: ContextoPreguntas,
    hoy: date,
    clave_buscada: str | None = None,
) -> CandCambioFecha | None:
    """E5: detecta 3 cobros seguidos fuera de lo dicho y propone el cambio."""
    candidatos: list[CandCambioFecha] = []

    for fila in ctx.filas:
        if fila.estado != "activo" or not fila.fecha_dicha:
            continue
        es_mes_valido = fila.forma == "mes" and (
            bool(fila.regla)
            or (fila.desde_dia is not None and fila.hasta_dia is not None)
        )
        es_sem_valido = fila.forma == "semana" and fila.dia_semana is not None
        if not (es_mes_valido or es_sem_valido):
            continue

        dicho = fila_a_dicho(fila)
        reparto_m = ctx.repartos[fila.moneda]
        par = (
            dicho.par
            if dicho.par is not None
            else reparto_m.par_por_id.get(str(fila.id))
        )
        if par is None:
            continue

        previas_cf: list[tuple[RespuestaCobro, date]] = []
        for resp in ctx.respuestas:
            if resp.tipo != "cambio_fecha":
                continue
            leida = leer_clave(resp.clave)
            if leida is None:
                continue
            mon_r, par_r, fecha_r = leida
            if mon_r == fila.moneda and par_r == par:
                previas_cf.append((resp, fecha_r))

        if any(r.respuesta == "nunca" for r, _ in previas_cf):
            continue

        cobros_meta = list(reparto_m.propios_por_id.get(str(fila.id), ()))
        activas_par = [
            f
            for f in ctx.filas
            if f.estado == "activo"
            and f.moneda == fila.moneda
            and (
                fila_a_dicho(f).par
                or ctx.repartos[f.moneda].par_por_id.get(str(f.id))
            )
            == par
        ]
        if len(activas_par) == 1:
            cobros_meta.extend(reparto_m.sobrantes.get(par, ()))

        post = [
            (f, m)
            for f, m, fc in cobros_meta
            if f <= hoy and es_posterior_al_cambio(f, fc, fila.actualizado_en)
        ]
        if len(post) < 3:
            continue

        mediana = calcular_mediana([m for _, m in post])
        mitad = mediana / Decimal("2")
        filtrados = [(f, m) for f, m in post if m >= mitad]
        ventana = 3 if fila.forma == "semana" else 7
        turnos = agrupar_cobros_en_turnos(filtrados, ventana, hoy)
        fechas_t = [f for f, _ in turnos]

        ultimo_no = max(
            (f_r for r, f_r in previas_cf if r.respuesta == "no"),
            default=None,
        )
        if ultimo_no is not None:
            fechas_t = [f for f in fechas_t if f > ultimo_no]
        if len(fechas_t) < 3:
            continue

        ultimos_3 = fechas_t[-3:]
        if not all(_fuera_de_lo_dicho(fila, f) for f in ultimos_3):
            continue

        if fila.forma == "mes":
            regla_n = aprender_regla(ultimos_3)
            if regla_n is not None and (regla_n.despues - regla_n.antes) <= 2:
                propuesta = ("mes", regla_n.regla, regla_n.ajuste, None, None, None)
            else:
                p_dia, u_dia = _rango_circular(ultimos_3)
                propuesta = ("mes", None, None, p_dia, u_dia, None)
        else:
            dias_sem = {f.weekday() for f in ultimos_3}
            if len(dias_sem) != 1:
                continue
            propuesta = ("semana", None, None, None, None, next(iter(dias_sem)))

        actual = (
            fila.forma,
            fila.regla,
            fila.ajuste,
            fila.desde_dia,
            fila.hasta_dia,
            fila.dia_semana,
        )
        if propuesta == actual:
            continue

        clave = clave_de_cobro(fila.moneda, par, ultimos_3[-1])
        fila_cf_misma = next(
            (r for r, _ in previas_cf if r.clave == clave), None
        )
        if fila_cf_misma is not None and fila_cf_misma.respuesta is not None:
            continue

        cand = CandCambioFecha(
            fila_cobro=fila,
            clave=clave,
            propuesta=propuesta,
            texto=texto_pregunta_cambio_fecha(texto_de_cobro(*propuesta)),
            fecha_tercero=ultimos_3[-1],
        )
        if clave_buscada is not None and clave == clave_buscada:
            return cand
        candidatos.append(cand)

    if clave_buscada is not None or not candidatos:
        return None
    return min(candidatos, key=lambda c: (c.fecha_tercero, c.clave))


def _cobra_en_esas_fechas(it: ItemArmado, hoy: date) -> bool:
    """
    True si cobra una vez por mes en la fecha que se le nombra: en los últimos seis meses, 4 de cada 5
    cobros cayeron ahí y entre uno y otro pasaron de 20 a 45 días.
    """
    if it.fila is not None and it.fila.fecha_dicha:
        return True
    if it.aprendido is None:
        return False
    forma, regla, ajuste, desde_d, hasta_d, dia_sem = campos_desde_aprendido(it.aprendido)
    dicho = CobroPersona(
        forma=forma, regla=regla, ajuste=ajuste, desde_dia=desde_d, hasta_dia=hasta_d,
        dia_semana=dia_sem,
    )
    recientes = [(f, m) for f, m in it.cobros if hoy - timedelta(days=183) <= f <= hoy]
    if not recientes:
        return False
    mitad = calcular_mediana([m for _, m in recientes]) / Decimal("2")
    fechas = [f for f, m in recientes if m >= mitad]
    afuera = sum(1 for f in fechas if _fuera_de_lo_dicho(dicho, f))
    pasos = [(b - a).days for a, b in zip(fechas, fechas[1:])]
    salteados = sum(1 for paso in pasos if not 20 <= paso <= 45)
    return afuera * 5 <= len(fechas) and salteados * 5 <= len(pasos)


def buscar_ofrecer_modo(
    db: Session,
    usuario: Usuario,
    ctx: ContextoPreguntas,
    hoy: date,
) -> tuple[ItemArmado, str, str | None] | None:
    """E6: ofrece pasar a 'cuando cobrás' si está en fijo y algún mes cerrado tuvo 0 o >= 2."""
    if usuario.mes_modo != "fijo" or not settings.MES_SIGUE_COBRO:
        return None

    for fila in ctx.respuestas:
        if fila.tipo != "ofrecer_modo":
            continue
        if fila.respuesta is not None:
            return None
        if (hoy - dia_ar(fila.preguntada_en)).days > _DIAS_VIGENCIA_OFRECER:
            return None

    mayor = el_que_mas_paga(db, ctx.agrupados, hoy)
    if mayor is None or mayor.forma != "mes":
        return None

    turnos = agrupar_cobros_en_turnos(mayor.cobros, 7, hoy)
    if len(turnos) < 3:
        return None

    if not _cobra_en_esas_fechas(mayor, hoy):
        return None

    primer_cobro = turnos[0][0]
    _, fin_primer = get_ciclo_de_siempre(usuario, primer_cobro)
    ini_actual, _ = get_ciclo_de_siempre(usuario, hoy)
    cursor = ini_actual - timedelta(days=1)

    hay_descalce = False
    for _ in range(6):
        ini_c, fin_c = get_ciclo_de_siempre(usuario, cursor)
        if ini_c > fin_primer:
            cant = sum(1 for f_t, _ in turnos if ini_c <= f_t <= fin_c)
            if cant == 0 or cant >= 2:
                hay_descalce = True
                break
        cursor = ini_c - timedelta(days=1)

    if not hay_descalce:
        return None

    preview = mes_persona_service.preview_mes(db, usuario, mayor.id, hoy=hoy)
    texto, detalle = texto_pregunta_ofrecer_modo(mayor.texto, preview)
    return mayor, texto, detalle


def entro_plata_desde(ctx: ContextoPreguntas, clave: str) -> bool:
    """True si desde la fecha de `clave` hay algún cobro anotado de esa fuente."""
    leida = leer_clave(clave)
    if leida is not None:
        moneda, par, fecha = leida
        desde = fecha - timedelta(days=_DIAS_AJUSTE_LISTA)
        cobros = ctx.datos_ing.por_moneda_par.get(moneda, {}).get(par, ())
        return any(f >= desde for f, _ in cobros)
    return False


def pendiente_de_clave(
    db: Session,
    usuario: Usuario,
    ctx: ContextoPreguntas,
    clave: str,
    hoy: date,
) -> tuple[str, CobroEsperado, ItemArmado, ItemArmado, list[ItemArmado]] | None:
    """Busca si el turno de `clave` sigue faltando (atras=30, a 3 días o menos)."""
    leida = leer_clave(clave)
    if leida is None:
        return None
    moneda, par, fecha_clave = leida
    pends = pendientes_moneda(db, usuario, moneda, hoy, hoy, mirar_ajustes=True)
    cercanos = [
        (abs((p.fecha - fecha_clave).days), p)
        for p in pends
        if p.fecha <= hoy
        and p.par == par
        and abs((p.fecha - fecha_clave).days) <= DIAS_MISMO_TURNO
    ]
    if not cercanos:
        return None
    cercanos.sort(key=lambda x: (x[0], x[1].fecha))
    pend = cercanos[0][1]
    item = emparejar_item(pend, moneda, ctx)
    if item is None:
        return None
    principal, partes = ctx.grupo_por_item.get(item.id, (item, []))
    if principal.estado != "activo":
        return None
    return moneda, pend, item, principal, partes
