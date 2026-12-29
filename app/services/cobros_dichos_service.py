"""Fechas, textos, reparto y aprendizaje por fuente y turno para cobros de cada persona.

Lo usan cobros_esperados_service y cobros_persona_service. Solo lectura / funciones puras:
nunca escribe en la base.
"""
from __future__ import annotations

import calendar
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cobro_persona import CobroPersona
from app.services.cobros_aprendidos_service import (
    DIAS_CORTE_INACTIVIDAD,
    MARGEN_MAXIMO_MENSUAL,
    MAX_COBROS_HISTORIA,
    ReglaCobro,
    _fecha_regla_en_mes,
    _mayor_sin_raro,
    aprender_regla,
    fechas_de_regla,
    historia_util,
    lo_mas_bajo,
    lo_que_suele_cobrar,
    separar_por_fecha,
)
from app.services.ingreso_habitual_service import (
    PARECIDO_MINIMO_COBRO,
    TOLERANCIA_COBRO_DIAS,
)
from app.utils.fecha import TZ_ARGENTINA

ParFuente = tuple[str | None, str | None]
CobroSimple = tuple[date, Decimal]
CobroConMeta = tuple[date, Decimal, datetime | None]

TEXTOS_REGLAS_NOMBRE: dict[str, str] = {
    "ultimo_dia_habil": "Último día hábil",
    "primer_dia_habil": "Primer día hábil",
    "dia_habil_2": "2.º día hábil",
    "dia_habil_3": "3.º día hábil",
    "dia_habil_4": "4.º día hábil",
    "dia_habil_5": "5.º día hábil",
    "dia_habil_6": "6.º día hábil",
    "dia_habil_7": "7.º día hábil",
    "dia_habil_8": "8.º día hábil",
    "dia_habil_9": "9.º día hábil",
    "dia_habil_10": "10.º día hábil",
    "ultimo_viernes": "Último viernes",
}

DIAS_SEMANA_PLURAL: dict[int, str] = {
    0: "lunes",
    1: "martes",
    2: "miércoles",
    3: "jueves",
    4: "viernes",
    5: "sábados",
    6: "domingos",
}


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


@dataclass(frozen=True)
class SerieDicha:
    """Serie de fechas esperadas de un cobro dicho con su tolerancia y atraso."""

    fechas: list[date]
    tolerancia: int
    atraso: int = 0


@dataclass(frozen=True)
class CobroAprendido:
    """Patrón aprendido de una fuente y turno en una moneda."""

    clave: str
    moneda: str
    par: ParFuente
    forma: str
    regla: str | None
    ajuste: str | None
    antes: int
    despues: int
    dia_semana: int | None
    primer_dia: int | None
    ultimo_dia: int | None
    piso: Decimal
    tipico: Decimal
    techo: Decimal
    casos: int
    ultima: date


def _id_texto(valor: Any) -> str | None:
    """Normaliza un UUID o texto de id a string canónico."""
    if valor is None or valor == "":
        return None
    try:
        return str(UUID(str(valor)))
    except (ValueError, AttributeError):
        return str(valor)


def _centavos(valor: Decimal) -> Decimal:
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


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
        par = (_id_texto(fila.categoria_id), _id_texto(fila.subcategoria_id))
    return CobroDicho(
        id=str(fila.id),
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
        ultima = max(f for f, _ in cobros)
        diff = (dicho.dia_semana - ultima.weekday()) % 7
        if diff > 3:
            diff -= 7
        ancla = ultima + timedelta(days=diff)
        offset = (ancla.toordinal() - desde.toordinal()) % 14
        actual = desde + timedelta(days=offset)
        fechas = []
        while actual <= hasta:
            fechas.append(actual)
            actual += timedelta(days=14)
        return [SerieDicha(fechas=fechas, tolerancia=6, atraso=0)] if fechas else []

    return []


def _asignar_en_reparto(
    dichos: Sequence[CobroDicho],
    series_por_id: dict[str, list[SerieDicha]],
    pares_actuales: dict[str, ParFuente | None],
    cobros_por_par: dict[ParFuente, list[CobroSimple]],
) -> tuple[
    dict[str, list[CobroSimple]],
    dict[str, list[tuple[ParFuente, Decimal, int, int]]],
    dict[ParFuente, list[CobroSimple]],
]:
    """Una pasada de reparto de cobros sobre los dichos con sus pares actuales."""
    propios: dict[str, list[CobroSimple]] = {d.id: [] for d in dichos}
    detalles: dict[str, list[tuple[ParFuente, Decimal, int, int]]] = {d.id: [] for d in dichos}
    sobrantes: dict[ParFuente, list[CobroSimple]] = {}

    activos_reparto = [
        (idx, d, series_por_id.get(d.id, []))
        for idx, d in enumerate(dichos)
        if d.fecha_dicha and series_por_id.get(d.id)
    ]

    for par, lista in cobros_por_par.items():
        for fecha_cobro, monto in lista:
            mejor_clave: tuple[int, date, int] | None = None
            mejor_id: str | None = None
            mejor_tol = 0
            for idx, dicho, series in activos_reparto:
                par_dicho = pares_actuales.get(dicho.id)
                if par_dicho is not None and par_dicho != par:
                    continue
                for serie in series:
                    if not serie.fechas:
                        continue
                    cercana = min(
                        serie.fechas,
                        key=lambda ft: (abs((fecha_cobro - ft).days), ft),
                    )
                    dist = abs((fecha_cobro - cercana).days)
                    if dist > serie.tolerancia:
                        continue
                    clave = (dist, cercana, idx)
                    if mejor_clave is None or clave < mejor_clave:
                        mejor_clave = clave
                        mejor_id = dicho.id
                        mejor_tol = serie.tolerancia
            if mejor_id is not None and mejor_clave is not None:
                propios[mejor_id].append((fecha_cobro, monto))
                detalles[mejor_id].append((par, monto, mejor_clave[0], mejor_tol))
            else:
                sobrantes.setdefault(par, []).append((fecha_cobro, monto))

    for d_id in propios:
        propios[d_id].sort(key=lambda c: c[0])
    for par in sobrantes:
        sobrantes[par].sort(key=lambda c: c[0])

    return propios, detalles, sobrantes


def repartir_cobros(
    dichos: Sequence[CobroDicho],
    cobros_por_par: dict[ParFuente, list[CobroSimple]],
    hoy: date,
    hasta: date,
) -> tuple[
    dict[str, list[CobroSimple]],
    dict[str, ParFuente | None],
    dict[ParFuente, list[CobroSimple]],
]:
    """Reparte cobros reales entre dichos y deduce el par de los dichos sin categoría."""
    if not dichos:
        return {}, {}, {p: list(v) for p, v in cobros_por_par.items() if v}

    todas_fechas = [f for lista in cobros_por_par.values() for f, _ in lista]
    desde = hoy - timedelta(days=150)
    if todas_fechas:
        desde = min(desde, min(todas_fechas) - timedelta(days=14))
    hasta_series = max(hasta, hoy + timedelta(days=14))
    todos_cobros = [c for lista in cobros_por_par.values() for c in lista]

    pares_iniciales: dict[str, ParFuente | None] = {d.id: d.par for d in dichos}
    series_1: dict[str, list[SerieDicha]] = {}
    for d in dichos:
        if not d.fecha_dicha:
            series_1[d.id] = []
            continue
        cobros_ref = cobros_por_par.get(d.par, []) if d.par is not None else todos_cobros
        series_1[d.id] = series_de(d, desde, hasta_series, cobros_ref)

    propios_1, detalles_1, sobrantes_1 = _asignar_en_reparto(
        dichos, series_1, pares_iniciales, cobros_por_par
    )

    pares_fijos: dict[str, ParFuente | None] = dict(pares_iniciales)
    hubo_sin_par = False
    for d in dichos:
        if d.par is not None or not d.fecha_dicha:
            continue
        hubo_sin_par = True
        puntajes: dict[ParFuente, Decimal] = {}
        for par, monto, dist, tol in detalles_1[d.id]:
            peso = Decimal("1") - Decimal(dist) / Decimal(tol + 1)
            puntajes[par] = puntajes.get(par, Decimal("0")) + monto * peso
        if puntajes:
            pares_fijos[d.id] = min(
                puntajes,
                key=lambda p: (-puntajes[p], p[0] or "", p[1] or ""),
            )

    if not hubo_sin_par:
        return propios_1, pares_fijos, sobrantes_1

    series_2: dict[str, list[SerieDicha]] = {}
    for d in dichos:
        if not d.fecha_dicha:
            series_2[d.id] = []
            continue
        par_fijo = pares_fijos.get(d.id)
        cobros_ref = cobros_por_par.get(par_fijo, []) if par_fijo is not None else todos_cobros
        series_2[d.id] = series_de(d, desde, hasta_series, cobros_ref)

    propios_2, _, sobrantes_2 = _asignar_en_reparto(
        dichos, series_2, pares_fijos, cobros_por_par
    )
    return propios_2, pares_fijos, sobrantes_2


def texto_de_cobro(
    forma: str,
    regla: str | None = None,
    ajuste: str | None = None,
    desde_dia: int | None = None,
    hasta_dia: int | None = None,
    dia_semana: int | None = None,
) -> str:
    """Arma el texto legible de cómo y cuándo cobra la persona."""
    if forma == "mes":
        if regla:
            if regla in TEXTOS_REGLAS_NOMBRE:
                return TEXTOS_REGLAS_NOMBRE[regla]
            dia = int(regla)
            if ajuste == "anterior":
                return f"El {dia} o el día hábil anterior"
            if ajuste == "posterior":
                return f"El {dia} o el día hábil siguiente"
            return f"El {dia} de cada mes"
        if desde_dia is not None and hasta_dia is not None:
            return f"Entre el {desde_dia} y el {hasta_dia}"
        return "Una vez por mes"

    if forma == "quincena":
        if desde_dia is not None and hasta_dia is not None:
            return f"El {desde_dia} y el {hasta_dia}"
        return "Por quincena"

    if forma == "semana":
        if dia_semana is not None and dia_semana in DIAS_SEMANA_PLURAL:
            return f"Todos los {DIAS_SEMANA_PLURAL[dia_semana]}"
        return "Por semana"

    if forma == "cada_14":
        if dia_semana is not None and dia_semana in DIAS_SEMANA_PLURAL:
            return f"Cada 14 días, los {DIAS_SEMANA_PLURAL[dia_semana]}"
        return "Cada 14 días"

    if forma == "dia_o_trabajo":
        return "Por día o por trabajo"

    return "Sin fecha fija"


def texto_de_aprendido(aprendido: CobroAprendido) -> str:
    """Arma el texto legible de un cobro aprendido."""
    if aprendido.forma == "mes":
        margen = aprendido.despues - aprendido.antes
        if margen <= 2 and aprendido.regla:
            return texto_de_cobro("mes", regla=aprendido.regla, ajuste=aprendido.ajuste)
        if aprendido.primer_dia is not None and aprendido.ultimo_dia is not None:
            return f"Entre el {aprendido.primer_dia} y el {aprendido.ultimo_dia}"
        return texto_de_cobro("mes", regla=aprendido.regla, ajuste=aprendido.ajuste)
    return texto_de_cobro(
        aprendido.forma,
        regla=aprendido.regla,
        ajuste=aprendido.ajuste,
        dia_semana=aprendido.dia_semana,
    )


def dia_de_siempre(cobro: Any) -> tuple[str, str, str | None]:
    """Devuelve (ciclo_tipo, ciclo_valor, ciclo_ajuste_direccion) para un cobro."""
    forma = cobro.get("forma") if isinstance(cobro, dict) else getattr(cobro, "forma", None)
    regla = cobro.get("regla") if isinstance(cobro, dict) else getattr(cobro, "regla", None)
    ajuste = cobro.get("ajuste") if isinstance(cobro, dict) else getattr(cobro, "ajuste", None)
    desde_dia = (
        cobro.get("desde_dia") if isinstance(cobro, dict) else getattr(cobro, "desde_dia", None)
    )
    hasta_dia = (
        cobro.get("hasta_dia") if isinstance(cobro, dict) else getattr(cobro, "hasta_dia", None)
    )

    if forma == "mes":
        if regla:
            if regla in TEXTOS_REGLAS_NOMBRE:
                return ("regla", regla, None)
            dir_ajuste = ajuste if ajuste in ("anterior", "posterior") else None
            return ("dia_fijo", str(int(regla)), dir_ajuste)
        if desde_dia is not None and hasta_dia is not None:
            largo = (hasta_dia - desde_dia) % 31
            medio = (desde_dia + largo // 2 - 1) % 31 + 1
            return ("dia_fijo", str(medio), None)
        return ("dia_fijo", "1", None)

    if forma == "quincena" and desde_dia is not None:
        return ("dia_fijo", str(desde_dia), None)

    return ("dia_fijo", "1", None)


def son_parecidos(a: Decimal, b: Decimal) -> bool:
    """True si el menor es al menos 70% del mayor (ambos positivos)."""
    mayor = max(a, b)
    menor = min(a, b)
    return mayor > Decimal("0") and menor >= mayor * PARECIDO_MINIMO_COBRO


def son_dos_parecidos(cobros: Sequence[CobroSimple]) -> bool:
    """True si son 2 cobros separados entre 25 y 35 días y parecidos (>= 70%)."""
    if len(cobros) != 2:
        return False
    ordenados = sorted(cobros, key=lambda c: c[0])
    dias = (ordenados[1][0] - ordenados[0][0]).days
    return 25 <= dias <= 35 and son_parecidos(ordenados[0][1], ordenados[1][1])


def _rango_circular(fechas: Sequence[date]) -> tuple[int, int]:
    """Devuelve (primer_dia, ultimo_dia) en el círculo de 31 cortando el hueco más grande."""
    dias = sorted({f.day for f in fechas})
    if len(dias) == 1:
        return dias[0], dias[0]
    n = len(dias)
    mejor_idx = max(
        range(n),
        key=lambda i: ((dias[(i + 1) % n] - dias[i]) % 31, -dias[(i + 1) % n]),
    )
    return dias[(mejor_idx + 1) % n], dias[mejor_idx]


def _montos_de_turno(cobros_turno: Sequence[CobroSimple]) -> tuple[Decimal, Decimal, Decimal, int]:
    """Calcula (piso, tipico, techo, casos) con los últimos 12 cobros del turno."""
    usados = sorted(cobros_turno, key=lambda c: c[0])[-12:]
    montos = [m for _, m in usados]
    suele = lo_que_suele_cobrar(montos)
    tipico = suele[0] if suele is not None else _centavos(montos[-1])
    piso = lo_mas_bajo(montos)
    techo = _centavos(_mayor_sin_raro(montos))
    return piso, tipico, techo, len(usados)


def _clave_aprendido(moneda: str, par: ParFuente, turno: str) -> str:
    return f"{moneda}|{par[0] or ''}|{par[1] or ''}|{turno}"


def aprender_cobros(
    cobros_por_par: dict[ParFuente, Sequence[CobroSimple]],
    moneda: str,
    hoy: date,
) -> list[CobroAprendido]:
    """Aprende los cobros habituales por fuente y turno a partir de ingresos pasados."""
    from app.services.cobros_esperados_service import paso_fijo

    resultado: list[CobroAprendido] = []
    desde_120 = hoy - timedelta(days=120)
    desde_200 = hoy - timedelta(days=200)

    pares_ord = sorted(cobros_por_par.items(), key=lambda x: (x[0][0] or "", x[0][1] or ""))
    for par, lista_raw in pares_ord:
        historia = sorted(
            (
                (f, m if isinstance(m, Decimal) else Decimal(str(m)))
                for f, m in lista_raw
                if f <= hoy
            ),
            key=lambda c: c[0],
        )
        if not historia:
            continue
        if (hoy - historia[-1][0]).days > DIAS_CORTE_INACTIVIDAD:
            continue
        for idx in range(len(historia) - 1, 0, -1):
            if (historia[idx][0] - historia[idx - 1][0]).days > DIAS_CORTE_INACTIVIDAD:
                historia = historia[idx:]
                break

        if len(historia) == 1:
            continue

        if len(historia) == 2:
            if son_dos_parecidos(historia):
                regla = aprender_regla([f for f, _ in historia])
                if regla is not None:
                    piso, tipico, techo, casos = _montos_de_turno(historia)
                    p_dia, u_dia = _rango_circular([f for f, _ in historia])
                    resultado.append(
                        CobroAprendido(
                            clave=_clave_aprendido(moneda, par, "mes1"),
                            moneda=moneda,
                            par=par,
                            forma="mes",
                            regla=regla.regla,
                            ajuste=regla.ajuste,
                            antes=regla.antes,
                            despues=regla.despues,
                            dia_semana=None,
                            primer_dia=p_dia,
                            ultimo_dia=u_dia,
                            piso=piso,
                            tipico=tipico,
                            techo=techo,
                            casos=casos,
                            ultima=historia[-1][0],
                        )
                    )
            continue

        ultimos_120 = [c for c in historia if c[0] >= desde_120]
        fechas_120 = sorted({f for f, _ in ultimos_120})

        paso = paso_fijo(fechas_120)
        if paso in (7, 14):
            conteo = Counter(f.weekday() for f, _ in ultimos_120)
            ultima_dia: dict[int, date] = {}
            for f, _ in ultimos_120:
                ultima_dia[f.weekday()] = f
            dia_sem = max(conteo, key=lambda w: (conteo[w], ultima_dia[w]))
            forma_paso = "semana" if paso == 7 else "cada_14"
            piso, tipico, techo, casos = _montos_de_turno(historia)
            resultado.append(
                CobroAprendido(
                    clave=_clave_aprendido(moneda, par, forma_paso),
                    moneda=moneda,
                    par=par,
                    forma=forma_paso,
                    regla=None,
                    ajuste=None,
                    antes=0,
                    despues=0,
                    dia_semana=dia_sem,
                    primer_dia=None,
                    ultimo_dia=None,
                    piso=piso,
                    tipico=tipico,
                    techo=techo,
                    casos=casos,
                    ultima=historia[-1][0],
                )
            )
            continue

        if fechas_120:
            dias_ventana = min(120, max(30, (hoy - fechas_120[0]).days))
            if len(fechas_120) * 30 >= 5 * dias_ventana:
                piso, tipico, techo, casos = _montos_de_turno(historia)
                resultado.append(
                    CobroAprendido(
                        clave=_clave_aprendido(moneda, par, "sin_fecha"),
                        moneda=moneda,
                        par=par,
                        forma="sin_fecha",
                        regla=None,
                        ajuste=None,
                        antes=0,
                        despues=0,
                        dia_semana=None,
                        primer_dia=None,
                        ultimo_dia=None,
                        piso=piso,
                        tipico=tipico,
                        techo=techo,
                        casos=casos,
                        ultima=historia[-1][0],
                    )
                )
                continue

        ultimos_200 = [c for c in historia if c[0] >= desde_200]
        grupos_200 = separar_por_fecha(ultimos_200)
        if len(grupos_200) == 1:
            grupos_usar = [historia]
        elif len(grupos_200) > 1:
            grupos_toda = separar_por_fecha(historia)
            grupos_usar = grupos_toda if len(grupos_toda) == len(grupos_200) else grupos_200
        else:
            grupos_usar = []

        grupos_reglas: list[tuple[list[CobroSimple], ReglaCobro]] = []
        valido = bool(grupos_usar)
        for grupo in grupos_usar:
            ventana = sorted(grupo, key=lambda c: c[0])[-MAX_COBROS_HISTORIA:]
            fechas_utiles = historia_util([f for f, _ in ventana])
            grupo_util = ventana[len(ventana) - len(fechas_utiles) :]
            regla = aprender_regla([f for f, _ in grupo_util])
            if regla is None or (regla.despues - regla.antes) > MARGEN_MAXIMO_MENSUAL:
                valido = False
                break
            grupos_reglas.append((grupo_util, regla))

        if valido:
            grupos_reglas.sort(
                key=lambda item: _fecha_regla_en_mes(
                    item[1].regla, item[1].ajuste, hoy.year, hoy.month
                ).day
            )
            for idx, (grupo_util, regla) in enumerate(grupos_reglas, start=1):
                piso, tipico, techo, casos = _montos_de_turno(grupo_util)
                p_dia, u_dia = _rango_circular([f for f, _ in grupo_util])
                resultado.append(
                    CobroAprendido(
                        clave=_clave_aprendido(moneda, par, f"mes{idx}"),
                        moneda=moneda,
                        par=par,
                        forma="mes",
                        regla=regla.regla,
                        ajuste=regla.ajuste,
                        antes=regla.antes,
                        despues=regla.despues,
                        dia_semana=None,
                        primer_dia=p_dia,
                        ultimo_dia=u_dia,
                        piso=piso,
                        tipico=tipico,
                        techo=techo,
                        casos=casos,
                        ultima=grupo_util[-1][0],
                    )
                )
        elif len(ultimos_120) >= 3:
            piso, tipico, techo, casos = _montos_de_turno(historia)
            resultado.append(
                CobroAprendido(
                    clave=_clave_aprendido(moneda, par, "sin_fecha"),
                    moneda=moneda,
                    par=par,
                    forma="sin_fecha",
                    regla=None,
                    ajuste=None,
                    antes=0,
                    despues=0,
                    dia_semana=None,
                    primer_dia=None,
                    ultimo_dia=None,
                    piso=piso,
                    tipico=tipico,
                    techo=techo,
                    casos=casos,
                    ultima=historia[-1][0],
                )
            )

    return resultado


def aprendido_a_datos(
    aprendido: CobroAprendido,
    huella: str,
    dia: date,
) -> dict[str, Any]:
    """Serializa CobroAprendido al JSON de patrones_persona (sin nombres)."""
    return {
        "moneda": aprendido.moneda,
        "categoria_id": aprendido.par[0],
        "subcategoria_id": aprendido.par[1],
        "forma": aprendido.forma,
        "regla": aprendido.regla,
        "ajuste": aprendido.ajuste,
        "antes": aprendido.antes,
        "despues": aprendido.despues,
        "dia_semana": aprendido.dia_semana,
        "primer_dia": aprendido.primer_dia,
        "ultimo_dia": aprendido.ultimo_dia,
        "piso": str(aprendido.piso),
        "tipico": str(aprendido.tipico),
        "techo": str(aprendido.techo),
        "ultima": aprendido.ultima.isoformat(),
        "huella": huella,
        "dia": dia.isoformat(),
    }


def datos_a_aprendido(
    clave: str,
    datos: dict[str, Any],
    casos: int,
    hasta_fecha: date | None,
) -> CobroAprendido:
    """Reconstruye CobroAprendido exacto desde una fila de patrones_persona."""
    ultima_raw = datos.get("ultima")
    ultima = date.fromisoformat(ultima_raw) if isinstance(ultima_raw, str) else hasta_fecha
    if ultima is None:
        raise ValueError("Falta fecha ultima en patron aprendido")
    return CobroAprendido(
        clave=clave,
        moneda=str(datos["moneda"]),
        par=(datos.get("categoria_id"), datos.get("subcategoria_id")),
        forma=str(datos["forma"]),
        regla=datos.get("regla"),
        ajuste=datos.get("ajuste"),
        antes=int(datos.get("antes", 0)),
        despues=int(datos.get("despues", 0)),
        dia_semana=datos.get("dia_semana"),
        primer_dia=datos.get("primer_dia"),
        ultimo_dia=datos.get("ultimo_dia"),
        piso=Decimal(str(datos["piso"])),
        tipico=Decimal(str(datos["tipico"])),
        techo=Decimal(str(datos["techo"])),
        casos=int(casos),
        ultima=ultima,
    )


def estado_de_hoy(
    dicho: CobroDicho,
    cobros_propios: Sequence[CobroConMeta],
) -> str:
    """Devuelve el estado vigente hoy: un terminado vuelve a activo si entró otro cobro suyo."""
    if dicho.estado != "terminado":
        return dicho.estado
    if dicho.cambiado_en is None:
        return "terminado"

    cambiado = dicho.cambiado_en
    if cambiado.tzinfo is None:
        cambiado = cambiado.replace(tzinfo=timezone.utc)
    dia_cambio = cambiado.astimezone(TZ_ARGENTINA).date()

    for fecha_cobro, _monto, fecha_creacion in cobros_propios:
        if fecha_cobro > dia_cambio:
            return "activo"
        if fecha_cobro == dia_cambio and fecha_creacion is not None:
            fc = (
                fecha_creacion
                if fecha_creacion.tzinfo is not None
                else fecha_creacion.replace(tzinfo=timezone.utc)
            )
            if fc > cambiado:
                return "activo"
    return "terminado"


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


def _dicho_desde_aprendido(aprendido: CobroAprendido) -> CobroDicho:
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


def cobros_de_dicho_sin_fecha(
    dicho: CobroDicho,
    cobros_par_meta: Sequence[CobroConMeta],
    moneda: str,
    hoy: date,
) -> list[CobroConMeta]:
    """Cobros que corresponden a un dicho con fecha_dicha=False (por turno aprendido)."""
    if not cobros_par_meta or dicho.par is None:
        return []
    simples = [(f, m) for f, m, _ in cobros_par_meta]
    aprendidos = aprender_cobros({dicho.par: simples}, moneda, hoy)
    if len(aprendidos) <= 1:
        return list(cobros_par_meta)

    dia_ref = dia_de_orden_dicho(dicho, hoy)
    if dia_ref is None:
        return list(cobros_par_meta)

    elegido = min(
        aprendidos,
        key=lambda a: (
            distancia_circular_dias(dia_ref, dia_de_orden_aprendido(a, hoy) or dia_ref),
            a.clave,
        ),
    )
    dichos_temp = [_dicho_desde_aprendido(a) for a in aprendidos]
    propios, _, _ = repartir_cobros(dichos_temp, {dicho.par: simples}, hoy, hoy)
    propios_elegido = Counter(propios.get(elegido.clave, []))
    salida: list[CobroConMeta] = []
    for item in cobros_par_meta:
        clave_item = (item[0], item[1])
        if propios_elegido[clave_item] > 0:
            propios_elegido[clave_item] -= 1
            salida.append(item)
    return salida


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


def pendientes_de_dichos(
    dichos_par: Sequence[CobroDicho],
    propios_por_id: dict[str, list[CobroSimple]],
    hoy: date,
    hasta: date,
    es_regular: bool,
    monto_regular: Decimal | None,
    tope: Decimal | None,
    hay_otros_dichos_en_par: bool = False,
) -> list[Any]:
    """Calcula CobroEsperado de los dichos activos con fecha dicha de una fuente."""
    from app.services.cobros_esperados_service import (
        _con_atraso,
        _dejo_de_cobrar,
        asignar_a_turnos,
        monto_del_turno,
        pendientes_de_turnos,
    )

    desde_turnos = hoy - timedelta(days=150)
    series_por_dicho: list[tuple[CobroDicho, list[CobroSimple], list[SerieDicha]]] = []
    total_series = 0
    for d in dichos_par:
        propios = propios_por_id.get(d.id, [])
        series = series_de(d, desde_turnos, hasta, propios)
        series_por_dicho.append((d, propios, series))
        total_series += len(series)

    una_sola_serie = total_series == 1 and not hay_otros_dichos_en_par
    usar_regular = es_regular and una_sola_serie
    pendientes: list[Any] = []

    for _dicho, propios, series in series_por_dicho:
        if not propios or not series:
            continue
        cobros_por_serie = _repartir_en_series(propios, series)
        for serie, cobros_serie in zip(series, cobros_por_serie):
            if not cobros_serie:
                continue
            turnos = asignar_a_turnos(cobros_serie, serie.fechas, serie.tolerancia)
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


def _emparejar_meta(
    simples: Sequence[CobroSimple],
    con_meta: Sequence[CobroConMeta],
) -> list[CobroConMeta]:
    """Adjunta la fecha_creacion más reciente de cada (fecha, monto) en `simples`."""
    por_clave: dict[CobroSimple, list[datetime | None]] = {}
    for f, m, fc in con_meta:
        por_clave.setdefault((f, m), []).append(fc)
    min_utc = datetime.min.replace(tzinfo=timezone.utc)
    for lista in por_clave.values():
        lista.sort(
            key=lambda dt: (
                dt is not None,
                dt
                if (dt is not None and dt.tzinfo is not None)
                else (dt.replace(tzinfo=timezone.utc) if dt is not None else min_utc),
            ),
            reverse=True,
        )
    usados: Counter[CobroSimple] = Counter()
    salida: list[CobroConMeta] = []
    for f, m in simples:
        clave = (f, m)
        lista = por_clave.get(clave, [])
        idx = usados[clave]
        fc = lista[idx] if idx < len(lista) else (lista[0] if lista else None)
        usados[clave] += 1
        salida.append((f, m, fc))
    return salida


@dataclass(frozen=True)
class ResolucionDichosMotor:
    """Resumen del reparto y estado de los dichos para cobros_esperados_service."""

    propios_por_id: dict[str, list[CobroSimple]]
    sobrantes: dict[ParFuente, list[CobroSimple]]
    activos_con_fecha_por_par: dict[ParFuente, list[CobroDicho]]
    no_esperados_con_fecha_por_par: dict[ParFuente, list[CobroDicho]]
    cobros_no_esperados_sin_fecha_por_par: dict[ParFuente, list[CobroSimple]]
    cobros_activos_dichos: list[CobroSimple]
    pares_con_dichos: set[ParFuente]
    pares_todo_terminado: set[ParFuente]


def resolver_dichos_motor(
    dichos: Sequence[CobroDicho],
    cobros_por_par: dict[ParFuente, list[CobroSimple]],
    cobros_meta_por_par: dict[ParFuente, list[CobroConMeta]],
    moneda: str,
    hoy: date,
    hasta: date,
) -> ResolucionDichosMotor:
    """Evalúa reparto, estado vigente y exclusiones de los dichos de una moneda."""
    propios_por_id, par_por_id, sobrantes = repartir_cobros(
        dichos, cobros_por_par, hoy, hasta
    )
    desde_turnos = hoy - timedelta(days=150)

    activos_con_fecha_por_par: dict[ParFuente, list[CobroDicho]] = {}
    no_esperados_con_fecha_por_par: dict[ParFuente, list[CobroDicho]] = {}
    cobros_no_esperados_sin_fecha_por_par: dict[ParFuente, list[CobroSimple]] = {}
    cobros_terminados_por_par: dict[ParFuente, list[CobroSimple]] = {}
    pares_con_terminado: set[ParFuente] = set()
    pares_con_activo: set[ParFuente] = set()
    pares_con_dichos: set[ParFuente] = set()
    cobros_activos_dichos: list[CobroSimple] = []

    for d in dichos:
        par = par_por_id.get(d.id) if d.fecha_dicha else d.par
        if par is not None:
            pares_con_dichos.add(par)
        if d.par is not None:
            pares_con_dichos.add(d.par)

        if d.fecha_dicha:
            propios = propios_por_id.get(d.id, [])
            meta_par = cobros_meta_por_par.get(par, []) if par is not None else []
            estado_eff = estado_de_hoy(d, _emparejar_meta(propios, meta_par))
            if estado_eff == "activo":
                if par is not None:
                    pares_con_activo.add(par)
                    if series_de(d, desde_turnos, hasta, propios):
                        activos_con_fecha_por_par.setdefault(par, []).append(d)
                        cobros_activos_dichos.extend(propios)
            else:
                if par is not None:
                    no_esperados_con_fecha_por_par.setdefault(par, []).append(d)
                    if estado_eff == "terminado":
                        pares_con_terminado.add(par)
                        cobros_terminados_por_par.setdefault(par, []).extend(propios)
        else:
            if par is None:
                continue
            cobros_sin_meta = cobros_de_dicho_sin_fecha(
                d, cobros_meta_por_par.get(par, []), moneda, hoy
            )
            estado_eff = estado_de_hoy(d, cobros_sin_meta)
            if estado_eff == "activo":
                pares_con_activo.add(par)
            else:
                simples_sin = [(f, m) for f, m, _ in cobros_sin_meta]
                cobros_no_esperados_sin_fecha_por_par.setdefault(par, []).extend(simples_sin)
                if estado_eff == "terminado":
                    pares_con_terminado.add(par)
                    cobros_terminados_por_par.setdefault(par, []).extend(simples_sin)

    pares_todo_terminado: set[ParFuente] = set()
    for par in pares_con_terminado:
        if par in pares_con_activo:
            continue
        restantes = quitar_cobros_multiconjunto(
            cobros_por_par.get(par, []), cobros_terminados_por_par.get(par, [])
        )
        if len(restantes) < 2:
            pares_todo_terminado.add(par)

    return ResolucionDichosMotor(
        propios_por_id=propios_por_id,
        sobrantes=sobrantes,
        activos_con_fecha_por_par=activos_con_fecha_por_par,
        no_esperados_con_fecha_por_par=no_esperados_con_fecha_por_par,
        cobros_no_esperados_sin_fecha_por_par=cobros_no_esperados_sin_fecha_por_par,
        cobros_activos_dichos=cobros_activos_dichos,
        pares_con_dichos=pares_con_dichos,
        pares_todo_terminado=pares_todo_terminado,
    )


def quitar_terminados_de_techo(
    dichos: Sequence[CobroDicho],
    cobros_por_par: dict[ParFuente, list[CobroSimple]],
    cobros_meta_por_par: dict[ParFuente, list[CobroConMeta]],
    moneda: str,
    hoy: date,
    hasta: date,
) -> dict[ParFuente, list[CobroSimple]]:
    """Saca de `cobros_por_par` los cobros que pertenecen a turnos terminados (no_es_fijo queda)."""
    resultado = {par: list(lista) for par, lista in cobros_por_par.items()}
    terminados = [d for d in dichos if d.estado == "terminado"]
    if not terminados:
        return resultado

    propios_por_id, par_por_id, _ = repartir_cobros(dichos, cobros_por_par, hoy, hasta)
    for d in terminados:
        if d.fecha_dicha:
            par = par_por_id.get(d.id)
            if par is None:
                continue
            propios = propios_por_id.get(d.id, [])
            meta_par = cobros_meta_por_par.get(par, [])
            if estado_de_hoy(d, _emparejar_meta(propios, meta_par)) == "terminado":
                resultado[par] = quitar_cobros_multiconjunto(resultado.get(par, []), propios)
        else:
            if d.par is None:
                continue
            cobros_sin = cobros_de_dicho_sin_fecha(
                d, cobros_meta_por_par.get(d.par, []), moneda, hoy
            )
            if estado_de_hoy(d, cobros_sin) == "terminado":
                a_sacar = [(f, m) for f, m, _ in cobros_sin]
                resultado[d.par] = quitar_cobros_multiconjunto(resultado.get(d.par, []), a_sacar)
    return resultado

