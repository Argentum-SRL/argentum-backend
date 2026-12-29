"""Cobros dichos, series de fechas, pendientes y estimados sin decir nada.

Solo lectura / funciones puras: nunca escribe en la base.
"""
from __future__ import annotations

import calendar
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cobro_persona import CobroPersona
from app.services.cobros_aprender_service import (
    CobroAprendido,
    CobroSimple,
    ParFuente,
    son_dos_parecidos,
    son_parecidos,
)
from app.services.cobros_aprendidos_service import (
    ReglaCobro,
    _fecha_mas_cercana,
    _fecha_regla_en_mes,
    aprender_regla,
    fechas_de_regla,
)
from app.services.ingreso_habitual_service import TOLERANCIA_COBRO_DIAS

CobroConMeta = tuple[date, Decimal, datetime | None]


@dataclass(frozen=True)
class CobroDicho:
    """Cobro guardado en cobros_persona listo para el motor."""

    id: str
    forma: str
    regla: str | None = None
    ajuste: str | None = None
    desde_dia: int | None = None
    hasta_dia: int | None = None
    dia_semana: int | None = None
    par: ParFuente | None = None
    estado: str = "activo"
    fecha_dicha: bool = True
    cambiado_en: datetime | None = None
    creado_en: datetime | None = None
    grupo: str = ""


@dataclass(frozen=True)
class SerieDicha:
    """Serie de fechas esperadas de un cobro dicho con su tolerancia y atraso."""

    fechas: list[date]
    tolerancia: int
    atraso: int = 0


def id_texto(valor: Any) -> str | None:
    """Normaliza un UUID o texto de id a string canónico."""
    if valor is None or valor == "":
        return None
    try:
        return str(UUID(str(valor)))
    except (ValueError, AttributeError):
        return str(valor)


def a_utc(dt: datetime) -> datetime:
    """Devuelve un datetime consciente en UTC (trata los naive como UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def tiene_fecha(dicho: CobroDicho) -> bool:
    """True si el cobro dicho tiene fecha o día definido para armar turnos."""
    if dicho.forma == "mes":
        return bool(dicho.regla) or (
            dicho.desde_dia is not None and dicho.hasta_dia is not None
        )
    if dicho.forma == "quincena":
        return dicho.desde_dia is not None and dicho.hasta_dia is not None
    if dicho.forma in ("semana", "cada_14"):
        return dicho.dia_semana is not None
    return False


def _sumar_meses(anio: int, mes: int, delta: int) -> tuple[int, int]:
    total = anio * 12 + (mes - 1) + delta
    return total // 12, (total % 12) + 1


def _fechas_dia_mes(dia: int, desde: date, hasta: date) -> list[date]:
    if desde > hasta:
        return []
    salida: list[date] = []
    anio, mes = desde.year, desde.month
    while (anio, mes) <= (hasta.year, hasta.month):
        ultimo = calendar.monthrange(anio, mes)[1]
        cand = date(anio, mes, min(dia, ultimo))
        if desde <= cand <= hasta:
            salida.append(cand)
        anio, mes = _sumar_meses(anio, mes, 1)
    return salida


def fila_a_dicho(fila: CobroPersona) -> CobroDicho:
    """Convierte una fila ORM de cobros_persona a CobroDicho."""
    par: ParFuente | None = None
    if fila.categoria_id is not None or fila.subcategoria_id is not None:
        par = (id_texto(fila.categoria_id), id_texto(fila.subcategoria_id))
    id_str = str(fila.id)
    grupo = str(fila.junto_con_id) if fila.junto_con_id is not None else id_str
    return CobroDicho(
        id=id_str,
        forma=fila.forma,
        regla=fila.regla,
        ajuste=fila.ajuste,
        desde_dia=fila.desde_dia,
        hasta_dia=fila.hasta_dia,
        dia_semana=fila.dia_semana,
        par=par,
        estado=fila.estado,
        fecha_dicha=bool(fila.fecha_dicha),
        cambiado_en=fila.actualizado_en,
        creado_en=fila.creado_en,
        grupo=grupo,
    )


def cargar_dichos(db: Session, usuario_id: UUID, moneda: str) -> list[CobroDicho]:
    """Lee los cobros de la persona en esa moneda en una sola consulta."""
    filas = (
        db.execute(
            select(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario_id,
                CobroPersona.moneda == moneda,
            )
            .order_by(CobroPersona.creado_en.asc(), CobroPersona.id.asc())
        )
        .scalars()
        .all()
    )
    return [fila_a_dicho(f) for f in filas]


def _ancla_cada_14(cobros: Sequence[CobroSimple], dia_semana: int) -> date:
    """Ancla cada 14 días en el último cobro parecido a la mediana de la fuente."""
    montos = sorted(m for _, m in cobros)
    n = len(montos)
    mediana = (
        montos[n // 2]
        if n % 2 == 1
        else (montos[n // 2 - 1] + montos[n // 2]) / Decimal("2")
    )
    parecidos = [f for f, m in cobros if son_parecidos(m, mediana)]
    ultima = max(parecidos) if parecidos else max(f for f, _ in cobros)
    diff = (dia_semana - ultima.weekday()) % 7
    if diff > 3:
        diff -= 7
    return ultima + timedelta(days=diff)


def series_de(
    dicho: CobroDicho,
    desde: date,
    hasta: date,
    cobros: Sequence[CobroSimple] = (),
) -> list[SerieDicha]:
    """Arma las series de fechas esperadas para un cobro dicho entre `desde` y `hasta`."""
    if desde > hasta:
        return []

    if dicho.forma == "mes":
        if dicho.regla:
            fechas = fechas_de_regla(
                ReglaCobro(dicho.regla, dicho.ajuste, 0, 0, 0), desde, hasta
            )
            return [SerieDicha(fechas=fechas, tolerancia=7, atraso=0)] if fechas else []
        if dicho.desde_dia is not None and dicho.hasta_dia is not None:
            largo = (dicho.hasta_dia - dicho.desde_dia) % 31
            mitad = largo // 2
            atraso = largo - mitad
            tolerancia = min(14, 7 + atraso)
            cruza = dicho.desde_dia > dicho.hasta_dia
            fechas_set: set[date] = set()
            anio, mes = _sumar_meses(desde.year, desde.month, -1)
            limite = _sumar_meses(hasta.year, hasta.month, 1)
            while (anio, mes) <= limite:
                ultimo = calendar.monthrange(anio, mes)[1]
                if cruza:
                    base = date(anio, mes, min(dicho.desde_dia, ultimo))
                    cand = base + timedelta(days=mitad)
                else:
                    medio = dicho.desde_dia + mitad
                    cand = date(anio, mes, min(medio, ultimo))
                if desde <= cand <= hasta:
                    fechas_set.add(cand)
                anio, mes = _sumar_meses(anio, mes, 1)
            fechas = sorted(fechas_set)
            if not fechas:
                return []
            return [SerieDicha(fechas=fechas, tolerancia=tolerancia, atraso=atraso)]
        return []

    if dicho.forma == "quincena":
        if dicho.desde_dia is not None and dicho.hasta_dia is not None:
            dias = [dicho.desde_dia]
            if dicho.hasta_dia != dicho.desde_dia:
                dias.append(dicho.hasta_dia)
            series: list[SerieDicha] = []
            for dia in dias:
                fechas = _fechas_dia_mes(dia, desde, hasta)
                if fechas:
                    series.append(SerieDicha(fechas=fechas, tolerancia=7, atraso=0))
            return series
        return []

    if dicho.forma == "semana":
        if dicho.dia_semana is None:
            return []
        delta = (dicho.dia_semana - desde.weekday()) % 7
        actual = desde + timedelta(days=delta)
        fechas = []
        while actual <= hasta:
            fechas.append(actual)
            actual += timedelta(days=7)
        return [SerieDicha(fechas=fechas, tolerancia=3, atraso=0)] if fechas else []

    if dicho.forma == "cada_14":
        if dicho.dia_semana is None or not cobros:
            return []
        ancla = _ancla_cada_14(cobros, dicho.dia_semana)
        offset = (ancla.toordinal() - desde.toordinal()) % 14
        actual = desde + timedelta(days=offset)
        fechas = []
        while actual <= hasta:
            fechas.append(actual)
            actual += timedelta(days=14)
        return [SerieDicha(fechas=fechas, tolerancia=6, atraso=0)] if fechas else []

    return []


def dia_de_orden_dicho(dicho: Any, hoy: date) -> int | None:
    """Día del mes de referencia (1..31) para comparar cercanía y ordenar."""
    forma = getattr(dicho, "forma", None)
    regla = getattr(dicho, "regla", None)
    ajuste = getattr(dicho, "ajuste", None)
    desde_dia = getattr(dicho, "desde_dia", None)
    hasta_dia = getattr(dicho, "hasta_dia", None)
    if forma == "mes":
        if regla:
            return _fecha_regla_en_mes(regla, ajuste, hoy.year, hoy.month).day
        if desde_dia is not None and hasta_dia is not None:
            largo = (hasta_dia - desde_dia) % 31
            return (desde_dia + largo // 2 - 1) % 31 + 1
        return None
    if forma == "quincena" and desde_dia is not None:
        return desde_dia
    return None


def dia_de_orden_aprendido(aprendido: CobroAprendido, hoy: date) -> int | None:
    """Día del mes de referencia (1..31) de un cobro aprendido."""
    if aprendido.forma == "mes":
        if aprendido.regla:
            return _fecha_regla_en_mes(
                aprendido.regla, aprendido.ajuste, hoy.year, hoy.month
            ).day
        if aprendido.primer_dia is not None and aprendido.ultimo_dia is not None:
            largo = (aprendido.ultimo_dia - aprendido.primer_dia) % 31
            return (aprendido.primer_dia + largo // 2 - 1) % 31 + 1
    return None


def distancia_circular_dias(d1: int, d2: int) -> int:
    """Distancia mínima en días sobre un mes circular de 31 días."""
    diff = abs(d1 - d2) % 31
    return min(diff, 31 - diff)


def dicho_desde_aprendido(aprendido: CobroAprendido) -> CobroDicho:
    """Arma un CobroDicho temporal a partir de un CobroAprendido para asignar sus cobros."""
    if aprendido.forma == "mes":
        margen = aprendido.despues - aprendido.antes
        if margen <= 2 and aprendido.regla:
            return CobroDicho(
                id=aprendido.clave,
                forma="mes",
                regla=aprendido.regla,
                ajuste=aprendido.ajuste,
                par=aprendido.par,
            )
        return CobroDicho(
            id=aprendido.clave,
            forma="mes",
            desde_dia=aprendido.primer_dia,
            hasta_dia=aprendido.ultimo_dia,
            par=aprendido.par,
        )
    return CobroDicho(
        id=aprendido.clave,
        forma=aprendido.forma,
        dia_semana=aprendido.dia_semana,
        par=aprendido.par,
    )


def quitar_cobros_multiconjunto(
    cobros: Sequence[CobroSimple],
    a_quitar: Sequence[CobroSimple],
) -> list[CobroSimple]:
    """Resta las ocurrencias de `a_quitar` de `cobros` conservando el resto."""
    if not a_quitar:
        return list(cobros)
    restar = Counter(a_quitar)
    quedan: list[CobroSimple] = []
    for item in cobros:
        if restar[item] > 0:
            restar[item] -= 1
        else:
            quedan.append(item)
    return quedan


def _repartir_en_series(
    cobros: Sequence[CobroSimple],
    series: Sequence[SerieDicha],
) -> list[list[CobroSimple]]:
    """Asigna los cobros de un dicho entre sus series (por ejemplo las dos de quincena)."""
    if len(series) <= 1:
        return [list(cobros)] if series else []
    por_serie: list[list[CobroSimple]] = [[] for _ in series]
    for fecha_c, monto in cobros:
        mejor: tuple[int, date, int] | None = None
        for idx, serie in enumerate(series):
            if not serie.fechas:
                continue
            cercana = min(serie.fechas, key=lambda ft: (abs((fecha_c - ft).days), ft))
            dist = abs((fecha_c - cercana).days)
            if dist <= serie.tolerancia:
                cand = (dist, cercana, idx)
                if mejor is None or cand < mejor:
                    mejor = cand
        if mejor is not None:
            por_serie[mejor[2]].append((fecha_c, monto))
    return por_serie


def _historia_por_mes_calendario(historia: Any) -> dict[tuple[int, int], tuple[Decimal, int]]:
    """Agrupa los cobros de la historia anterior por el mes calendario de su regla aprendida."""
    ap: CobroAprendido = historia.aprendido
    por_mes: dict[tuple[int, int], tuple[Decimal, int]] = {}
    for item in historia.cobros:
        fecha_h, monto_h = item[0], item[1]
        if ap.regla:
            fecha_regla = _fecha_mas_cercana(ap.regla, ap.ajuste, fecha_h)
            clave_mes = (fecha_regla.year, fecha_regla.month)
        else:
            clave_mes = (fecha_h.year, fecha_h.month)
        prev_monto, prev_cant = por_mes.get(clave_mes, (Decimal("0"), 0))
        por_mes[clave_mes] = (prev_monto + monto_h, prev_cant + 1)
    return por_mes


def pendientes_de_dichos(
    dichos_par: Sequence[CobroDicho],
    propios_por_id: Mapping[str, Sequence[Any]],
    historia_por_id: Mapping[str, Any],
    cobros_par_120: Sequence[CobroSimple],
    hoy: date,
    hasta: date,
    es_regular: bool,
    monto_regular: Decimal | None,
    tope: Decimal | None,
) -> list[Any]:
    """Calcula CobroEsperado de los dichos activos con fecha dicha de una fuente."""
    from app.services.cobros_esperados_service import (
        Turno,
        _con_atraso,
        _dejo_de_cobrar,
        asignar_a_turnos,
        monto_del_turno,
        pendientes_de_turnos,
    )

    desde_turnos = hoy - timedelta(days=150)
    desde_120 = hoy - timedelta(days=120)
    conteo_par_120 = Counter(cobros_par_120)
    pendientes: list[Any] = []

    for dicho in dichos_par:
        propios_raw = propios_por_id.get(dicho.id, ())
        propios: list[CobroSimple] = [(c[0], c[1]) for c in propios_raw]
        historia = historia_por_id.get(dicho.id)
        usar_historia = (
            historia is not None
            and dicho.forma == "mes"
            and historia.aprendido.forma == "mes"
        )
        if not propios and not usar_historia:
            continue

        series = series_de(dicho, desde_turnos, hasta, propios)
        if not series:
            continue

        del_dicho_120 = [(f, m) for f, m in propios if f >= desde_120]
        if historia is not None:
            del_dicho_120.extend(
                (c[0], c[1]) for c in historia.cobros if c[0] >= desde_120
            )
        todos_son_de_este = bool(conteo_par_120) and Counter(del_dicho_120) == conteo_par_120
        una_sola_serie = len(series) == 1 and todos_son_de_este
        usar_regular = es_regular and una_sola_serie
        hist_mes = _historia_por_mes_calendario(historia) if usar_historia else {}

        cobros_por_serie = _repartir_en_series(propios, series)
        for serie, cobros_serie in zip(series, cobros_por_serie):
            if not cobros_serie and not usar_historia:
                continue
            turnos = asignar_a_turnos(cobros_serie, serie.fechas, serie.tolerancia)
            if usar_historia and hist_mes:
                turnos = [
                    Turno(
                        fecha=t.fecha,
                        recibido=hist_mes[(t.fecha.year, t.fecha.month)][0],
                        cobros=hist_mes[(t.fecha.year, t.fecha.month)][1],
                    )
                    if t.cobros == 0 and (t.fecha.year, t.fecha.month) in hist_mes
                    else t
                    for t in turnos
                ]
            primero = next((i for i, t in enumerate(turnos) if t.cobros > 0), None)
            if primero is None:
                continue
            turnos = turnos[primero:]
            if _dejo_de_cobrar(turnos, hoy, serie.tolerancia):
                continue
            monto = monto_del_turno(
                turnos,
                hoy,
                serie.tolerancia,
                regular=usar_regular,
                monto_regular=monto_regular if usar_regular else None,
            )
            if tope is not None and una_sola_serie:
                monto = min(monto, tope)
            pends = pendientes_de_turnos(turnos, hoy, serie.tolerancia, monto)
            pends = _con_atraso(pends, cobros_serie, [t.fecha for t in turnos], serie.tolerancia)
            turnos_con_cobros = sum(1 for t in turnos if t.cobros > 0)
            es_estimado = turnos_con_cobros < 3
            pendientes.extend(
                replace(p, atraso=max(p.atraso, serie.atraso), estimado=es_estimado)
                for p in pends
            )

    pendientes.sort(key=lambda c: c.fecha)
    return pendientes


def estimados_sin_decir(
    cobros_por_par: dict[ParFuente, list[CobroSimple]],
    pares_excluidos: set[ParFuente],
    pendientes_existentes: Sequence[Any],
    hoy: date,
    hasta: date,
) -> list[tuple[ParFuente, list[Any]]]:
    """Lo que se espera de una fuente nueva con dos cobros parecidos a 25-35 días, sin nada dicho.

    Con tres o más ya decide el ingreso habitual: si no la tomó, acá tampoco se espera.
    """
    from app.services.cobros_esperados_service import (
        _con_atraso,
        _dejo_de_cobrar,
        asignar_a_turnos,
        pendientes_de_turnos,
    )

    desde_turnos = hoy - timedelta(days=150)
    resultado: list[tuple[ParFuente, list[Any]]] = []

    for par, cobros in sorted(
        cobros_por_par.items(), key=lambda x: (x[0][0] or "", x[0][1] or "")
    ):
        if par in pares_excluidos or not son_dos_parecidos(cobros):
            continue
        ordenados = sorted(cobros, key=lambda c: c[0])

        regla = aprender_regla([f for f, _ in ordenados])
        if regla is None:
            continue
        fechas_turnos = fechas_de_regla(regla, desde_turnos, hasta)
        turnos = asignar_a_turnos(ordenados, fechas_turnos, TOLERANCIA_COBRO_DIAS)
        primero = next((i for i, t in enumerate(turnos) if t.cobros > 0), None)
        if primero is None:
            continue
        turnos = turnos[primero:]
        if _dejo_de_cobrar(turnos, hoy, TOLERANCIA_COBRO_DIAS):
            continue

        monto = min(m for _, m in ordenados)
        pends = pendientes_de_turnos(turnos, hoy, TOLERANCIA_COBRO_DIAS, monto)
        pends = _con_atraso(
            pends, ordenados, [t.fecha for t in turnos], TOLERANCIA_COBRO_DIAS
        )
        filtrados = [
            replace(p, estimado=True)
            for p in pends
            if not any(
                abs((p.fecha - ex.fecha).days) <= TOLERANCIA_COBRO_DIAS
                and son_parecidos(p.monto, ex.monto)
                for ex in pendientes_existentes
            )
        ]
        if filtrados:
            resultado.append((par, filtrados))

    return resultado
