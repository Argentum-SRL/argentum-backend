"""Reparto único de cobros entre dichos y sobrantes para motor, techo y lista.

Módulo puro: recibe los dichos y los ingresos con fecha_creacion y devuelve a qué fuente
y a qué dicho corresponde cada cobro, la historia anterior y el estado vigente de hoy.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Mapping, Sequence

from app.services.cobros_aprender_service import (
    CobroAprendido,
    CobroSimple,
    ParFuente,
    aprender_cobros,
    son_parecidos,
)
from app.services.cobros_aprendidos_service import (
    DIAS_CORTE_INACTIVIDAD,
    lo_que_suele_cobrar,
)
from app.services.cobros_dichos_service import (
    CobroConMeta,
    CobroDicho,
    SerieDicha,
    a_utc,
    dia_de_orden_aprendido,
    dia_de_orden_dicho,
    dicho_desde_aprendido,
    distancia_circular_dias,
    quitar_cobros_multiconjunto,
    series_de,
    tiene_fecha,
)
from app.services.ingreso_habitual_service import calcular_mediana
from app.utils.fecha import TZ_ARGENTINA

_SUBCATEGORIAS_NIVEL_2 = frozenset(
    {
        "cobros de personas",
        "regalos",
        "ventas",
        "bonos y extras",
        "pasó por mi cuenta",
        "paso por mi cuenta",
    }
)
_CATEGORIAS_JUBILACION = frozenset({"jubilación y auh", "jubilacion y auh"})
_FORMAS_SIN_FECHA_EXPLICITA = frozenset({"sin_fecha", "dia_o_trabajo"})


@dataclass(frozen=True)
class HistoriaAnterior:
    """Turno aprendido anterior que corresponde a un dicho cuya fecha se corrió."""

    aprendido: CobroAprendido
    cobros: tuple[CobroConMeta, ...]


@dataclass(frozen=True)
class Reparto:
    """Resultado completo del reparto de cobros para una moneda."""

    par_por_id: dict[str, ParFuente | None]
    propios_por_id: dict[str, list[CobroConMeta]]
    historia_por_id: dict[str, HistoriaAnterior]
    estado_por_id: dict[str, str]
    sobrantes: dict[ParFuente, list[CobroConMeta]]
    pares_tocados: frozenset[ParFuente]


@dataclass(frozen=True)
class _CandidatoTurno:
    cobro_idx: int
    dicho_idx: int
    dicho_id: str
    serie_idx: int
    fecha_turno: date
    dist: int
    tol: int
    etapa: int


def nivel_de_fuente(categoria: str | None, subcategoria: str | None) -> int:
    """Nivel de prioridad de una fuente por nombre: 0 sueldo/jubilación, 2 eventuales, 1 resto."""
    cat = (categoria or "").strip().lower()
    sub = (subcategoria or "").strip().lower()
    if sub in _SUBCATEGORIAS_NIVEL_2:
        return 2
    if (cat == "trabajo" and sub == "sueldo") or cat in _CATEGORIAS_JUBILACION:
        return 0
    return 1


def es_posterior_al_cambio(
    fecha_cobro: date,
    fecha_creacion: datetime | None,
    cambiado_en: datetime,
) -> bool:
    """True si el cobro ocurrió después del cambio (día de Argentina o mismo día posterior)."""
    cambiado_utc = a_utc(cambiado_en)
    dia_cambio = cambiado_utc.astimezone(TZ_ARGENTINA).date()
    if fecha_cobro > dia_cambio:
        return True
    if fecha_cobro == dia_cambio and fecha_creacion is not None:
        return a_utc(fecha_creacion) > cambiado_utc
    return False


def _toca_par(dicho: CobroDicho, estado_eff: str) -> bool:
    """True si el dicho con su estado efectivo cambia la cuenta de su fuente."""
    if estado_eff in ("terminado", "no_es_fijo"):
        return True
    if estado_eff == "activo":
        if dicho.forma in _FORMAS_SIN_FECHA_EXPLICITA:
            return True
        if dicho.fecha_dicha and tiene_fecha(dicho):
            return True
    return False


def _puntaje_par(
    dicho: CobroDicho,
    cobros_150_par: Sequence[CobroConMeta],
    cobros_todos_par: Sequence[CobroConMeta],
    desde_150: date,
    hoy: date,
) -> Fraction:
    """Suma por mes (últimos 150 días) del mejor (1 - dist/(tol+1)) sin contar el monto."""
    if not cobros_150_par:
        return Fraction(0)
    simples_ref = [(f, m) for f, m, _ in cobros_todos_par]
    series = series_de(
        dicho,
        desde_150 - timedelta(days=14),
        hoy + timedelta(days=14),
        simples_ref,
    )
    if not series:
        return Fraction(0)

    mejor_mes: dict[tuple[int, int], Fraction] = {}
    for fecha_c, _, _ in cobros_150_par:
        mejor_c: Fraction | None = None
        for serie in series:
            if not serie.fechas:
                continue
            cercana = min(serie.fechas, key=lambda ft: (abs((fecha_c - ft).days), ft))
            dist = abs((fecha_c - cercana).days)
            if dist <= serie.tolerancia:
                val = Fraction(1) - Fraction(dist, serie.tolerancia + 1)
                if mejor_c is None or val > mejor_c:
                    mejor_c = val
        if mejor_c is not None:
            clave_mes = (fecha_c.year, fecha_c.month)
            if clave_mes not in mejor_mes or mejor_c > mejor_mes[clave_mes]:
                mejor_mes[clave_mes] = mejor_c
    return sum(mejor_mes.values(), Fraction(0))


def _clave_eleccion_par(par: ParFuente, puntaje: Fraction, nivel: int) -> tuple:
    """Orden de prioridad de una fuente para un dicho con fecha (menor es mejor).

    Las eventuales (ventas, regalos) van después de las demás, salvo que caigan todos los
    meses en esa fecha y lo otro sea un ingreso suelto que no es sueldo ni jubilación.
    """
    if nivel == 2:
        grupo = 1 if puntaje >= Fraction(5, 2) else 3
    else:
        grupo = 2 if nivel == 1 and puntaje < Fraction(3, 2) else 0
    return (
        grupo,
        -int(puntaje + Fraction(1, 2)),
        nivel,
        -puntaje,
        par[0] or "",
        par[1] or "",
    )


def _coincide_forma_aprendida(forma_dicho: str, aprendidos_par: Sequence[CobroAprendido]) -> bool:
    """True si la forma aprendida de una fuente libre coincide con un dicho sin fecha."""
    if forma_dicho in _FORMAS_SIN_FECHA_EXPLICITA:
        return len(aprendidos_par) == 1 and aprendidos_par[0].forma == "sin_fecha"
    if forma_dicho in ("semana", "cada_14"):
        return len(aprendidos_par) == 1 and aprendidos_par[0].forma == forma_dicho
    if forma_dicho == "mes":
        return len(aprendidos_par) == 1 and aprendidos_par[0].forma == "mes"
    if forma_dicho == "quincena":
        return len(aprendidos_par) == 2 and all(a.forma == "mes" for a in aprendidos_par)
    return False


def _asignar_fuentes(
    dichos: Sequence[CobroDicho],
    cobros_por_par: Mapping[ParFuente, list[CobroConMeta]],
    cobros_150: Mapping[ParFuente, list[CobroConMeta]],
    niveles: Mapping[ParFuente, int],
    moneda: str,
    hoy: date,
) -> dict[str, ParFuente | None]:
    """Asigna fuente (1.1) a los dichos sin par guardado respetando capacidad y prioridad."""
    desde_150 = hoy - timedelta(days=150)
    par_por_id: dict[str, ParFuente | None] = {d.id: d.par for d in dichos}

    capacidad: dict[ParFuente, int] = {}
    for par, lista in cobros_150.items():
        if lista:
            por_mes = Counter((f.year, f.month) for f, _, _ in lista)
            capacidad[par] = max(por_mes.values())

    usados: Counter[ParFuente] = Counter()
    for d in dichos:
        if d.estado == "activo" and d.par is not None:
            usados[d.par] += 1

    # 1. Dichos con fecha y sin par: se puntúa cada par y se asigna de mayor a menor puntaje.
    activos_con_fecha: list[tuple[tuple, int, CobroDicho, list[ParFuente]]] = []
    for idx, d in enumerate(dichos):
        if d.par is not None or not tiene_fecha(d):
            continue
        cands: list[tuple[tuple, ParFuente]] = []
        for par, lista_150 in cobros_150.items():
            pts = _puntaje_par(d, lista_150, cobros_por_par.get(par, ()), desde_150, hoy)
            if pts > 0:
                niv = niveles.get(par, 1)
                cands.append((_clave_eleccion_par(par, pts, niv), par))
        if not cands:
            continue
        cands.sort(key=lambda item: item[0])
        if d.estado != "activo":
            par_por_id[d.id] = cands[0][1]
        else:
            activos_con_fecha.append((cands[0][0], idx, d, [p for _, p in cands]))

    activos_con_fecha.sort(key=lambda item: (item[0], item[1]))
    for _, _, d, orden_pares in activos_con_fecha:
        for par in orden_pares:
            if usados[par] < capacidad.get(par, 0):
                par_por_id[d.id] = par
                usados[par] += 1
                break

    # 2. Fallback para un único dicho activo o dichos sin fecha con fuente libre de igual forma.
    activos = [d for d in dichos if d.estado == "activo"]
    if not activos:
        return par_por_id

    if len(activos) == 1:
        unico = activos[0]
        elegido = par_por_id.get(unico.id)
        # Un cobro suelto cerca de la fecha no le gana a la fuente de todos los meses.
        nivel_a_superar: int | None = None
        if elegido is not None and unico.par is None:
            pts = _puntaje_par(
                unico, cobros_150[elegido], cobros_por_par.get(elegido, ()), desde_150, hoy
            )
            if pts < Fraction(3, 2):
                nivel_a_superar = niveles.get(elegido, 1)
        if elegido is None or nivel_a_superar is not None:
            ocupados_otros = {
                par_por_id[o.id]
                for o in dichos
                if o.id != unico.id and par_por_id.get(o.id) is not None
            }
            candidatas: list[tuple[tuple, ParFuente]] = []
            for par, lista_150 in cobros_150.items():
                if par in ocupados_otros or not lista_150:
                    continue
                meses = {(f.year, f.month) for f, _, _ in lista_150}
                ultima = max(f for f, _, _ in lista_150)
                if len(meses) < 2 or (hoy - ultima).days > DIAS_CORTE_INACTIVIDAD:
                    continue
                niv = niveles.get(par, 1)
                if nivel_a_superar is not None and niv >= nivel_a_superar:
                    continue
                candidatas.append(
                    ((niv, -len(meses), par[0] or "", par[1] or ""), par)
                )
            if candidatas:
                candidatas.sort(key=lambda item: item[0])
                par_por_id[unico.id] = candidatas[0][1]
        return par_por_id

    # Varios dichos activos: solo los sin fecha pueden tomar una fuente libre con igual forma.
    ocupados = {p for p in par_por_id.values() if p is not None}
    aprendidos_cache: dict[ParFuente, list[CobroAprendido]] = {}
    for d in activos:
        if par_por_id.get(d.id) is not None or tiene_fecha(d):
            continue
        cands_forma: list[tuple[tuple, ParFuente]] = []
        for par, lista_150 in cobros_150.items():
            if par in ocupados or not lista_150:
                continue
            if par not in aprendidos_cache:
                simples_150 = [(f, m) for f, m, _ in lista_150]
                aprendidos_cache[par] = aprender_cobros({par: simples_150}, moneda, hoy)
            if not _coincide_forma_aprendida(d.forma, aprendidos_cache[par]):
                continue
            meses = {(f.year, f.month) for f, _, _ in lista_150}
            niv = niveles.get(par, 1)
            cands_forma.append(((niv, -len(meses), par[0] or "", par[1] or ""), par))
        if cands_forma:
            cands_forma.sort(key=lambda item: item[0])
            elegido = cands_forma[0][1]
            par_por_id[d.id] = elegido
            ocupados.add(elegido)

    return par_por_id


def _costo_candidato(
    cand: _CandidatoTurno,
    monto: Decimal,
    tipicos: Mapping[str, Decimal],
) -> Fraction:
    """Costo = distancia/(tolerancia+1) + castigo por monto."""
    base = Fraction(cand.dist, cand.tol + 1)
    tip = tipicos.get(cand.dicho_id)
    if tip is None or tip <= Decimal("0") or monto <= Decimal("0"):
        return base
    menor = min(monto, tip)
    mayor = max(monto, tip)
    castigo = Fraction(1) - Fraction(menor) / Fraction(mayor)
    return base + castigo


def cobros_de_aprendido_en_par(
    aprendido: CobroAprendido,
    todos_aprendidos_par: Sequence[CobroAprendido],
    cobros_par: Sequence[CobroSimple],
    hoy: date,
) -> list[CobroSimple]:
    """Devuelve los cobros de `cobros_par` que corresponden al turno `aprendido`."""
    if not cobros_par:
        return []
    if len(todos_aprendidos_par) <= 1:
        return list(cobros_par)
    min_f = min(f for f, _ in cobros_par)
    desde = min(hoy - timedelta(days=150), min_f - timedelta(days=14))
    hasta = hoy + timedelta(days=14)
    series_por_clave = {
        ap.clave: series_de(dicho_desde_aprendido(ap), desde, hasta, cobros_par)
        for ap in todos_aprendidos_par
    }
    propios: list[CobroSimple] = []
    for fecha_c, monto in cobros_par:
        mejor: tuple[int, date, str] | None = None
        for ap in todos_aprendidos_par:
            for serie in series_por_clave.get(ap.clave, ()):
                if not serie.fechas:
                    continue
                cercana = min(serie.fechas, key=lambda ft: (abs((fecha_c - ft).days), ft))
                dist = abs((fecha_c - cercana).days)
                if dist <= serie.tolerancia:
                    clave = (dist, cercana, ap.clave)
                    if mejor is None or clave < mejor:
                        mejor = clave
        if mejor is not None and mejor[2] == aprendido.clave:
            propios.append((fecha_c, monto))
    return propios


def _indices_turnos_separados(
    par: ParFuente,
    cobros_par: Sequence[CobroConMeta],
    asignados: set[int],
    competidores: Sequence[CobroDicho],
    dichos_con_cobro: set[str],
    moneda: str,
    hoy: date,
) -> set[int]:
    """Detecta cobros sueltos que forman un turno distinto (>= 5 días u otra forma) para no pegarlos."""
    libres_idx = [i for i in range(len(cobros_par)) if i not in asignados]
    if len(libres_idx) < 2:
        return set()
    simples_libres = [(cobros_par[i][0], cobros_par[i][1]) for i in libres_idx]
    hoy = min(hoy, max(f for f, _ in simples_libres))
    aps = aprender_cobros({par: simples_libres}, moneda, hoy)
    if not aps:
        return set()

    activos_comp = [d for d in competidores if d.id in dichos_con_cobro]
    if not activos_comp:
        return set()

    reservados_simples: list[CobroSimple] = []
    for ap in aps:
        if ap.forma in ("semana", "cada_14", "sin_fecha"):
            misma_forma = any(
                d.forma == ap.forma and d.dia_semana == ap.dia_semana for d in activos_comp
            )
            if not misma_forma:
                reservados_simples.extend(
                    cobros_de_aprendido_en_par(ap, aps, simples_libres, hoy)
                )
        elif ap.forma == "mes":
            d_a = dia_de_orden_aprendido(ap, hoy)
            if d_a is None:
                continue
            lejos_de_todos = True
            for d in activos_comp:
                d_d = dia_de_orden_dicho(d, hoy)
                if d_d is None or distancia_circular_dias(d_a, d_d) < 5:
                    lejos_de_todos = False
                    break
            if lejos_de_todos:
                reservados_simples.extend(
                    cobros_de_aprendido_en_par(ap, aps, simples_libres, hoy)
                )

    if not reservados_simples:
        return set()
    pendientes_cont = Counter(reservados_simples)
    salida: set[int] = set()
    for i in libres_idx:
        clave = (cobros_par[i][0], cobros_par[i][1])
        if pendientes_cont[clave] > 0:
            pendientes_cont[clave] -= 1
            salida.add(i)
    return salida


def _ejecutar_vuelta_par(
    par: ParFuente,
    cobros_par: Sequence[CobroConMeta],
    competidores: Sequence[CobroDicho],
    candidatos: Sequence[_CandidatoTurno],
    tipicos: Mapping[str, Decimal],
    moneda: str,
    hoy: date,
) -> tuple[dict[str, list[CobroConMeta]], list[CobroConMeta]]:
    """Una vuelta de asignación dentro de un par: etapa 1 (1 por turno + sueltos) y etapa 2."""
    propios: dict[str, list[CobroConMeta]] = {d.id: [] for d in competidores}
    asignados: set[int] = set()
    turnos_ocupados: set[tuple[str, int, date]] = set()
    dichos_con_cobro: set[str] = set()

    for etapa in (1, 2):
        cands_etapa = [
            c for c in candidatos if c.etapa == etapa and c.cobro_idx not in asignados
        ]
        if not cands_etapa:
            continue

        min_dist: dict[int, int] = {}
        for c in cands_etapa:
            prev = min_dist.get(c.cobro_idx)
            if prev is None or c.dist < prev:
                min_dist[c.cobro_idx] = c.dist

        elegibles: list[tuple[tuple, _CandidatoTurno]] = []
        for c in cands_etapa:
            fecha_c, monto_c, _ = cobros_par[c.cobro_idx]
            tip = tipicos.get(c.dicho_id)
            if tip is not None and tip > Decimal("0") and c.dist > min_dist[c.cobro_idx]:
                if monto_c * Decimal("2") < tip or monto_c > tip * Decimal("2"):
                    continue
            costo = _costo_candidato(c, monto_c, tipicos)
            clave = (costo, c.fecha_turno, c.dicho_idx, fecha_c, monto_c, c.cobro_idx)
            elegibles.append((clave, c))

        elegibles.sort(key=lambda item: item[0])
        for _, c in elegibles:
            llave_turno = (c.dicho_id, c.serie_idx, c.fecha_turno)
            if c.cobro_idx in asignados or llave_turno in turnos_ocupados:
                continue
            asignados.add(c.cobro_idx)
            turnos_ocupados.add(llave_turno)
            propios[c.dicho_id].append(cobros_par[c.cobro_idx])
            dichos_con_cobro.add(c.dicho_id)

        # Sueltos (sueldo en partes): van al turno más cercano dentro de su tolerancia.
        reservados = (
            _indices_turnos_separados(
                par, cobros_par, asignados, competidores, dichos_con_cobro, moneda, hoy
            )
            if etapa == 1
            else set()
        )
        cands_por_cobro: dict[int, list[_CandidatoTurno]] = {}
        for c in cands_etapa:
            if c.cobro_idx not in asignados and c.cobro_idx not in reservados:
                cands_por_cobro.setdefault(c.cobro_idx, []).append(c)
        for cobro_idx, lista_c in sorted(cands_por_cobro.items()):
            _, monto_c, _ = cobros_par[cobro_idx]
            mejor = min(
                lista_c,
                key=lambda c: (
                    _costo_candidato(c, monto_c, tipicos),
                    c.dist,
                    c.fecha_turno,
                    c.dicho_idx,
                ),
            )
            asignados.add(cobro_idx)
            propios[mejor.dicho_id].append(cobros_par[cobro_idx])

    for lista in propios.values():
        lista.sort(key=lambda c: (c[0], c[1]))
    sobrantes = [cobros_par[i] for i in range(len(cobros_par)) if i not in asignados]
    return propios, sobrantes


def _repartir_dentro_de_par(
    par: ParFuente,
    cobros_par: Sequence[CobroConMeta],
    dichos_en_par: Sequence[tuple[int, CobroDicho]],
    moneda: str,
    hoy: date,
    hasta: date,
) -> tuple[dict[str, list[CobroConMeta]], list[CobroConMeta], dict[str, datetime]]:
    """Asigna cobros dentro de un par en dos vueltas (1.2) y devuelve cortes de trabajo nuevo."""
    if not cobros_par:
        return {d.id: [] for _, d in dichos_en_par}, [], {}

    cobros_ord = sorted(cobros_par, key=lambda c: (c[0], c[1]))
    competidores_con_idx = [(idx, d) for idx, d in dichos_en_par if tiene_fecha(d)]
    competidores = [d for _, d in competidores_con_idx]
    if not competidores:
        return {d.id: [] for _, d in dichos_en_par}, cobros_ord, {}

    # Corte para trabajo nuevo: activo con fecha dicha creado después de un terminado del par.
    terminados_con_cambio = [
        a_utc(d.cambiado_en)
        for _, d in dichos_en_par
        if d.estado == "terminado" and d.cambiado_en is not None
    ]
    corte_nuevo: dict[str, datetime] = {}
    for _, d in dichos_en_par:
        if d.estado == "activo" and d.fecha_dicha and d.creado_en is not None:
            creado_utc = a_utc(d.creado_en)
            anteriores = [t for t in terminados_con_cambio if creado_utc > t]
            if anteriores:
                corte_nuevo[d.id] = max(anteriores)

    desde_s = min(hoy - timedelta(days=150), cobros_ord[0][0] - timedelta(days=14))
    hasta_s = max(hasta, hoy + timedelta(days=14))
    simples_par = [(f, m) for f, m, _ in cobros_ord]
    series_por_id: dict[str, list[SerieDicha]] = {
        d.id: series_de(d, desde_s, hasta_s, simples_par) for d in competidores
    }

    candidatos: list[_CandidatoTurno] = []
    for cobro_idx, (fecha_c, _, fc_c) in enumerate(cobros_ord):
        for idx_d, d in competidores_con_idx:
            corte = corte_nuevo.get(d.id)
            if corte is not None and not es_posterior_al_cambio(fecha_c, fc_c, corte):
                continue
            etapa = (
                2
                if (
                    d.estado == "terminado"
                    and d.cambiado_en is not None
                    and es_posterior_al_cambio(fecha_c, fc_c, d.cambiado_en)
                )
                else 1
            )
            for serie_idx, serie in enumerate(series_por_id.get(d.id, ())):
                for ft in serie.fechas:
                    dist = abs((fecha_c - ft).days)
                    if dist <= serie.tolerancia:
                        candidatos.append(
                            _CandidatoTurno(
                                cobro_idx=cobro_idx,
                                dicho_idx=idx_d,
                                dicho_id=d.id,
                                serie_idx=serie_idx,
                                fecha_turno=ft,
                                dist=dist,
                                tol=serie.tolerancia,
                                etapa=etapa,
                            )
                        )

    # Vuelta 1: sin castigo por monto.
    propios_1, sobrantes_1 = _ejecutar_vuelta_par(
        par, cobros_ord, competidores, candidatos, {}, moneda, hoy
    )

    tipicos: dict[str, Decimal] = {}
    for d in competidores:
        lista_1 = propios_1.get(d.id, ())
        if len(lista_1) >= 2:
            tipicos[d.id] = calcular_mediana([m for _, m, _ in lista_1])

    if not tipicos:
        propios_res = {d.id: propios_1.get(d.id, []) for _, d in dichos_en_par}
        return propios_res, sobrantes_1, corte_nuevo

    # Vuelta 2: con castigo por monto y freno de monto lejano en turno no más cercano.
    propios_2, sobrantes_2 = _ejecutar_vuelta_par(
        par, cobros_ord, competidores, candidatos, tipicos, moneda, hoy
    )
    propios_res = {d.id: propios_2.get(d.id, []) for _, d in dichos_en_par}
    return propios_res, sobrantes_2, corte_nuevo


def _quitar_meta_multiconjunto(
    cobros: Sequence[CobroConMeta],
    a_quitar: Sequence[CobroSimple],
) -> tuple[list[CobroConMeta], list[CobroConMeta]]:
    """Separa los elementos de `cobros` cuyos (fecha, monto) están en `a_quitar`."""
    restar = Counter(a_quitar)
    sacados: list[CobroConMeta] = []
    quedan: list[CobroConMeta] = []
    for item in cobros:
        clave = (item[0], item[1])
        if restar[clave] > 0:
            restar[clave] -= 1
            sacados.append(item)
        else:
            quedan.append(item)
    return sacados, quedan


def _de_antes_del_cambio(
    dicho: CobroDicho, cobros: Sequence[CobroConMeta]
) -> list[CobroConMeta]:
    """Cobros anteriores a que se terminó: lo que entra después es de otro trabajo."""
    if dicho.cambiado_en is None:
        return list(cobros)
    return [c for c in cobros if not es_posterior_al_cambio(c[0], c[2], dicho.cambiado_en)]


def _procesar_sobrantes_par(
    par: ParFuente,
    sobrantes_par: list[CobroConMeta],
    dichos_en_par: Sequence[tuple[int, CobroDicho]],
    propios_por_id: dict[str, list[CobroConMeta]],
    corte_nuevo: Mapping[str, datetime],
    moneda: str,
    hoy: date,
) -> tuple[dict[str, HistoriaAnterior], list[CobroConMeta]]:
    """Aplica 1.4 sobre los cobros sobrantes de un par tocado."""
    if not sobrantes_par:
        return {}, []

    # Si hay un activo sin_fecha o dia_o_trabajo en ese par: son todos suyos.
    for _, d in dichos_en_par:
        if d.estado == "activo" and d.forma in _FORMAS_SIN_FECHA_EXPLICITA:
            propios_por_id[d.id] = sorted(
                propios_por_id.get(d.id, []) + sobrantes_par,
                key=lambda c: (c[0], c[1]),
            )
            return {}, []

    # Se aprende al día del último cobro: lo que cobraba antes no se olvida con el tiempo.
    simples_sob = [(f, m) for f, m, _ in sobrantes_par]
    hoy_sob = min(hoy, max(f for f, _ in simples_sob))
    turnos_sob = aprender_cobros({par: simples_sob}, moneda, hoy_sob)
    if not turnos_sob:
        return {}, sobrantes_par

    desde_150 = hoy - timedelta(days=150)
    cobros_de_turno: dict[str, list[CobroConMeta]] = {}
    meses_de_turno: dict[str, set[tuple[int, int]]] = {}
    for ap in turnos_sob:
        simples_t = cobros_de_aprendido_en_par(ap, turnos_sob, simples_sob, hoy_sob)
        meta_t, _ = _quitar_meta_multiconjunto(sobrantes_par, simples_t)
        cobros_de_turno[ap.clave] = meta_t
        meses_de_turno[ap.clave] = {
            (f.year, f.month) for f, _, _ in meta_t if f >= desde_150
        }

    relevantes = [
        (idx, d)
        for idx, d in dichos_en_par
        if (d.estado == "activo" and d.fecha_dicha and tiene_fecha(d))
        or d.estado in ("terminado", "no_es_fijo")
    ]
    if not relevantes:
        return {}, sobrantes_par

    meses_por_dicho: dict[str, set[tuple[int, int]]] = {
        d.id: {
            (f.year, f.month)
            for f, _, _ in propios_por_id.get(d.id, ())
            if f >= desde_150
        }
        for _, d in relevantes
    }

    candidatos_hist: list[tuple[int, int, int, str, CobroDicho, CobroAprendido]] = []
    for ap in turnos_sob:
        meses_t = meses_de_turno[ap.clave]
        # Si convive (>= 2 meses en común en últimos 150 días) con todos, sigue como aprendido.
        if all(len(meses_t & meses_por_dicho[d.id]) >= 2 for _, d in relevantes):
            continue
        meta_t = cobros_de_turno[ap.clave]
        d_a = dia_de_orden_aprendido(ap, hoy)
        for idx_d, d in relevantes:
            if len(meses_t & meses_por_dicho[d.id]) >= 2:
                continue
            corte = corte_nuevo.get(d.id)
            if corte is not None and not any(
                es_posterior_al_cambio(f, fc, corte) for f, _, fc in meta_t
            ):
                continue
            if d.estado == "terminado" and not _de_antes_del_cambio(d, meta_t):
                continue
            prio = 0 if d.estado == "activo" else 1
            d_d = dia_de_orden_dicho(d, hoy)
            if d_d is not None and d_a is not None:
                dist = distancia_circular_dias(d_d, d_a)
            elif d.forma == ap.forma:
                dist = 0 if d.dia_semana == ap.dia_semana else 1
            else:
                dist = 15
            candidatos_hist.append((prio, dist, idx_d, ap.clave, d, ap))

    candidatos_hist.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    historia_par: dict[str, HistoriaAnterior] = {}
    turnos_usados: set[str] = set()
    quitar_simples: list[CobroSimple] = []

    for _, _, _, _, d, ap in candidatos_hist:
        if d.id in historia_par or ap.clave in turnos_usados:
            continue
        meta_t = cobros_de_turno[ap.clave]
        if d.estado == "terminado":
            meta_t = _de_antes_del_cambio(d, meta_t)
        historia_par[d.id] = HistoriaAnterior(aprendido=ap, cobros=tuple(meta_t))
        turnos_usados.add(ap.clave)
        quitar_simples.extend((f, m) for f, m, _ in meta_t)

    if not quitar_simples:
        return {}, sobrantes_par
    _, quedan = _quitar_meta_multiconjunto(sobrantes_par, quitar_simples)
    return historia_par, quedan


def estado_de_hoy(
    dicho: CobroDicho,
    cobros_propios: Sequence[CobroConMeta],
    cobros_historia: Sequence[CobroConMeta] = (),
) -> tuple[str, list[CobroConMeta], list[CobroConMeta]]:
    """Evalúa 1.5: devuelve (estado_hoy, propios_validos, rechazados_a_sobrantes)."""
    if dicho.estado != "terminado" or dicho.cambiado_en is None:
        return dicho.estado, list(cobros_propios), []

    anteriores_p: list[CobroConMeta] = []
    posteriores: list[CobroConMeta] = []
    for item in cobros_propios:
        if es_posterior_al_cambio(item[0], item[2], dicho.cambiado_en):
            posteriores.append(item)
        else:
            anteriores_p.append(item)

    if not posteriores:
        return "terminado", anteriores_p, []

    anteriores_h = [
        item
        for item in cobros_historia
        if not es_posterior_al_cambio(item[0], item[2], dicho.cambiado_en)
    ]
    anteriores = sorted(anteriores_p + anteriores_h, key=lambda c: c[0])
    if not anteriores:
        return "terminado", anteriores_p, posteriores

    montos_ant = [m for _, m, _ in anteriores]
    suele = lo_que_suele_cobrar(montos_ant)
    ref = suele[0] if (suele is not None and suele[0] > Decimal("0")) else calcular_mediana(montos_ant)

    validos = list(anteriores_p)
    rechazados: list[CobroConMeta] = []
    vuelve = False
    for item in posteriores:
        if son_parecidos(item[1], ref):
            validos.append(item)
            vuelve = True
        else:
            rechazados.append(item)

    validos.sort(key=lambda c: (c[0], c[1]))
    return ("activo" if vuelve else "terminado"), validos, rechazados


def resolver_reparto(
    dichos: Sequence[CobroDicho],
    cobros_por_par: Mapping[ParFuente, Sequence[CobroConMeta]],
    niveles: Mapping[ParFuente, int],
    moneda: str,
    hoy: date,
    hasta: date,
) -> Reparto:
    """Resuelve fuentes, asignación de cobros, historia anterior y estado vigente de hoy."""
    cobros_filtrados: dict[ParFuente, list[CobroConMeta]] = {
        par: sorted(
            [(f, m if isinstance(m, Decimal) else Decimal(str(m)), fc) for f, m, fc in lista if f <= hoy],
            key=lambda c: (c[0], c[1]),
        )
        for par, lista in cobros_por_par.items()
        if lista
    }
    if not dichos:
        return Reparto(
            par_por_id={},
            propios_por_id={},
            historia_por_id={},
            estado_por_id={},
            sobrantes={par: list(v) for par, v in cobros_filtrados.items() if v},
            pares_tocados=frozenset(),
        )

    desde_150 = hoy - timedelta(days=150)
    cobros_150: dict[ParFuente, list[CobroConMeta]] = {
        par: [c for c in lista if c[0] >= desde_150]
        for par, lista in cobros_filtrados.items()
    }

    par_por_id = _asignar_fuentes(
        dichos, cobros_filtrados, cobros_150, niveles, moneda, hoy
    )

    pares_tocados_ini: set[ParFuente] = set()
    dichos_por_par: dict[ParFuente, list[tuple[int, CobroDicho]]] = {}
    for idx, d in enumerate(dichos):
        par = par_por_id.get(d.id)
        if par is None:
            continue
        dichos_por_par.setdefault(par, []).append((idx, d))
        if _toca_par(d, d.estado):
            pares_tocados_ini.add(par)

    propios_por_id: dict[str, list[CobroConMeta]] = {d.id: [] for d in dichos}
    historia_por_id: dict[str, HistoriaAnterior] = {}
    sobrantes: dict[ParFuente, list[CobroConMeta]] = {}

    for par, lista in cobros_filtrados.items():
        if par not in pares_tocados_ini:
            sobrantes[par] = list(lista)
            continue
        dichos_par = dichos_por_par.get(par, [])
        propios_par, sob_par, corte_nuevo = _repartir_dentro_de_par(
            par, lista, dichos_par, moneda, hoy, hasta
        )
        propios_por_id.update(propios_par)
        hist_par, sob_final = _procesar_sobrantes_par(
            par, sob_par, dichos_par, propios_por_id, corte_nuevo, moneda, hoy
        )
        historia_por_id.update(hist_par)
        if sob_final:
            sobrantes[par] = sob_final

    # 1.5 Estado vigente: validar cobros posteriores de terminados y revivir el grupo entero.
    estado_por_id: dict[str, str] = {}
    for d in dichos:
        hist = historia_por_id.get(d.id)
        hist_cobros = hist.cobros if hist is not None else ()
        est_hoy, validos, rechazados = estado_de_hoy(
            d, propios_por_id.get(d.id, ()), hist_cobros
        )
        estado_por_id[d.id] = est_hoy
        propios_por_id[d.id] = validos
        if rechazados:
            par = par_por_id.get(d.id)
            if par is not None:
                # Si hay un activo sin_fecha/dia_o_trabajo en ese par, absorbe lo sobrante.
                sin_fecha_act = next(
                    (
                        otro
                        for _, otro in dichos_por_par.get(par, ())
                        if otro.estado == "activo"
                        and otro.forma in _FORMAS_SIN_FECHA_EXPLICITA
                    ),
                    None,
                )
                if sin_fecha_act is not None:
                    propios_por_id[sin_fecha_act.id] = sorted(
                        propios_por_id.get(sin_fecha_act.id, []) + rechazados,
                        key=lambda c: (c[0], c[1]),
                    )
                else:
                    sobrantes[par] = sorted(
                        sobrantes.get(par, []) + rechazados,
                        key=lambda c: (c[0], c[1]),
                    )

    grupos_revividos = {
        d.grupo or d.id
        for d in dichos
        if d.estado == "terminado" and estado_por_id[d.id] == "activo"
    }
    if grupos_revividos:
        for d in dichos:
            if d.estado == "terminado" and (d.grupo or d.id) in grupos_revividos:
                estado_por_id[d.id] = "activo"

    pares_tocados_final = frozenset(
        par
        for d in dichos
        if (par := par_por_id.get(d.id)) is not None
        and _toca_par(d, estado_por_id[d.id])
    )

    return Reparto(
        par_por_id=par_por_id,
        propios_por_id=propios_por_id,
        historia_por_id=historia_por_id,
        estado_por_id=estado_por_id,
        sobrantes=sobrantes,
        pares_tocados=pares_tocados_final,
    )


def quitar_terminados_de_techo(
    dichos: Sequence[CobroDicho],
    cobros_por_par: Mapping[ParFuente, Sequence[CobroSimple]],
    reparto: Reparto,
) -> dict[ParFuente, list[CobroSimple]]:
    """Saca de `cobros_por_par` los cobros de los turnos que siguen terminados (no_es_fijo queda)."""
    resultado = {par: list(lista) for par, lista in cobros_por_par.items()}
    for d in dichos:
        if reparto.estado_por_id.get(d.id, d.estado) != "terminado":
            continue
        par = reparto.par_por_id.get(d.id)
        if par is None:
            continue
        a_sacar = [(f, m) for f, m, _ in reparto.propios_por_id.get(d.id, ())]
        hist = reparto.historia_por_id.get(d.id)
        if hist is not None:
            a_sacar.extend((f, m) for f, m, _ in hist.cobros)
        if a_sacar:
            resultado[par] = quitar_cobros_multiconjunto(resultado.get(par, []), a_sacar)
    return resultado
