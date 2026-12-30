"""Cobros dichos, series de fechas, pendientes y estimados sin decir nada.

Solo lectura / funciones puras: nunca escribe en la base.
"""
from __future__ import annotations

import calendar
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cobro_persona import CobroPersona
from app.services.cobros_aprender_service import (
    id_texto,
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
from app.services.ingreso_habitual_service import (
    PARECIDO_MINIMO_COBRO,
    TOLERANCIA_COBRO_DIAS,
    calcular_mediana,
)
from app.services.respuestas_cobro_service import ReglasTurno, corresponde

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


def _habitual_antes(turnos: Sequence[Any], idx: int) -> Decimal:
    """Lo del medio de los tres turnos con cobros anteriores a turnos[idx]; 0 si no hay."""
    previos = [t.recibido for t in turnos[:idx] if t.cobros > 0]
    return calcular_mediana(previos[-3:]) if previos else Decimal("0")


def _incompleto(turnos: Sequence[Any], idx: int) -> bool:
    """True si a turnos[idx] le falta 30% o más de lo que entró en los tres anteriores con cobros."""
    if turnos[idx].cobros == 0:
        return True
    return turnos[idx].recibido < _habitual_antes(turnos, idx) * PARECIDO_MINIMO_COBRO


def _sacar(turno: Any, monto: Decimal) -> Any:
    """El turno sin un cobro de ese monto."""
    return replace(turno, recibido=turno.recibido - monto, cobros=turno.cobros - 1)


def con_tardios(
    series: Sequence[list[Any]],
    cobros_por_serie: Sequence[Sequence[CobroSimple]],
    tolerancias: Sequence[int],
    hoy: date,
    reglas: ReglasTurno | None,
    sueltos: Sequence[CobroSimple] = (),
) -> list[list[Any]]:
    """
    Pasa al turno que se esperaba lo que entró tarde, hasta completarlo: lo que no cayó en ningún turno,
    lo que cayó en el siguiente antes de su fecha y lo que cayó en otro cobro de la misma fuente que ya
    estaba completo sin eso. Vale para los turnos con "Todavía no" o "Una parte" (también los de meses
    anteriores: si no, ese cobro tapa el del mes siguiente) y, para preguntar, para el último vencido.
    """
    salida = [sorted(turnos, key=lambda t: t.fecha) for turnos in series]
    if reglas is None or (not reglas.esperar and not reglas.atras):
        return salida

    # Cada cobro con el turno donde está hoy: (fecha, monto, serie, posición), o serie None si está suelto
    ubicados: list[tuple[date, Decimal, int | None, int]] = []
    for num, cobros in enumerate(cobros_por_serie):
        for fecha_c, monto_c in cobros:
            pos = min(
                range(len(salida[num])),
                key=lambda i: (abs((fecha_c - salida[num][i].fecha).days), i),
                default=None,
            )
            en_turno = (
                pos is not None
                and abs((fecha_c - salida[num][pos].fecha).days) <= tolerancias[num]
            )
            ubicados.append((fecha_c, monto_c, num if en_turno else None, pos if en_turno else -1))
    ubicados.extend((f, m, None, -1) for f, m in sueltos)
    ubicados.sort(key=lambda u: (u[0], u[1]))
    movidos: set[int] = set()

    esperados = sorted(
        (turno.fecha, num, idx)
        for num, turnos in enumerate(salida)
        for idx, turno in enumerate(turnos)
        if turno.fecha + timedelta(days=tolerancias[num]) < hoy
        and (
            corresponde(turno.fecha, reglas.esperar)
            or (
                reglas.atras
                and idx == max(i for i, t in enumerate(turnos) if t.fecha <= hoy)
            )
        )
    )
    for fecha_t, num, idx in esperados:
        turnos = salida[num]
        siguiente = turnos[idx + 1].fecha if idx + 1 < len(turnos) else None
        for orden, (fecha_c, monto_c, otra, pos) in enumerate(ubicados):
            if orden in movidos or not _incompleto(turnos, idx):
                continue
            if not fecha_t + timedelta(days=tolerancias[num]) < fecha_c <= hoy:
                continue
            if siguiente is not None and fecha_c >= siguiente:
                continue
            if otra is not None and otra != num:
                sin_ese = list(salida[otra])
                sin_ese[pos] = _sacar(sin_ese[pos], monto_c)
                falta = _habitual_antes(turnos, idx) - turnos[idx].recibido
                if (
                    sin_ese[pos].cobros == 0
                    or _incompleto(sin_ese, pos)
                    or monto_c < falta * PARECIDO_MINIMO_COBRO
                ):
                    continue
            if otra is not None:
                salida[otra][pos] = _sacar(salida[otra][pos], monto_c)
            movidos.add(orden)
            turnos[idx] = replace(
                turnos[idx],
                recibido=turnos[idx].recibido + monto_c,
                cobros=turnos[idx].cobros + 1,
            )
    return salida


def turnos_para_monto(
    turnos: list[Any],
    reglas: ReglasTurno | None,
    tolerancia: int,
) -> tuple[list[Any], bool]:
    """
    Turnos de los que sale lo que se espera cobrar, y si las respuestas cambiaron algo: "Es lo nuevo"
    deja los de ese cobro en adelante, "Hubo algo extra" saca ese, y un cobro que se espera ("Todavía
    no", "Una parte") no baja lo habitual mientras está incompleto. Si no queda ninguno, como siempre.
    """
    if reglas is None:
        return turnos, False

    ordenados = sorted(turnos, key=lambda t: t.fecha)
    filtrados: list[Any] = []
    aplicado = False
    for idx, turno in enumerate(ordenados):
        if (
            reglas.monto_desde is not None
            and turno.fecha < reglas.monto_desde - timedelta(days=tolerancia)
        ):
            aplicado = True
            continue
        if any(abs((turno.fecha - f).days) <= tolerancia for f in reglas.sin_monto):
            aplicado = True
            continue
        if turno.cobros > 0 and corresponde(turno.fecha, reglas.esperar):
            if _incompleto(ordenados, idx):
                aplicado = True
                continue
            # Entró en partes: el monto es el del turno entero, no el de un cobro
            aplicado = aplicado or turno.cobros > 1
        filtrados.append(turno)

    if aplicado and any(t.cobros > 0 for t in filtrados):
        return filtrados, True
    return turnos, False


def es_de_ese_cobro(fecha: date, cobro: Any) -> bool:
    """True si una plata en `fecha` cae dentro de la ventana que puede tapar `cobro`."""
    if cobro.plata_desde is not None and fecha <= cobro.plata_desde:
        return False
    diff = (fecha - cobro.fecha).days
    limite_despues = cobro.despues if cobro.despues is not None else cobro.tolerancia
    return -cobro.tolerancia <= diff <= limite_despues


def descartar_por_respuestas(
    pendientes_por_par: list[tuple[ParFuente, list[Any]]],
    respuestas: Sequence[Any],
) -> list[tuple[ParFuente, list[Any]]]:
    """Saca de pendientes el turno más cercano a cada 'no_este_mes', 'entro' o 'ya_no'."""
    from app.services.respuestas_cobro_service import DIAS_MISMO_TURNO

    descartar = [
        r for r in respuestas
        if r.tipo == "cobro" and r.respuesta in ("no_este_mes", "entro", "ya_no")
    ]
    if not descartar:
        return pendientes_por_par
    listas = [(par, list(lista)) for par, lista in pendientes_por_par]
    for resp in descartar:
        cands = [
            (abs((c.fecha - resp.fecha).days), c.fecha, idx_g, idx_c)
            for idx_g, (par, lista) in enumerate(listas)
            if par == resp.par
            for idx_c, c in enumerate(lista)
            if abs((c.fecha - resp.fecha).days) <= DIAS_MISMO_TURNO
        ]
        if cands:
            _, _, idx_g, idx_c = min(cands)
            listas[idx_g][1].pop(idx_c)
    return listas


def marcar_par_y_plata_desde(
    par: ParFuente,
    lista_p: Sequence[Any],
    no_entro_por_par: Mapping[ParFuente, Sequence[Any]],
) -> list[Any]:
    """Completa `par` y `plata_desde` (si hubo 'no_entro') en cada CobroEsperado."""
    resps_ne = no_entro_por_par.get(par)
    if not resps_ne:
        return [replace(c, par=par) for c in lista_p]
    salida: list[Any] = []
    for c in lista_p:
        coinc = [r.respondida for r in resps_ne if corresponde(c.fecha, [r.fecha])]
        salida.append(replace(c, par=par, plata_desde=max(coinc) if coinc else c.plata_desde))
    return salida


def monto_con_reglas(
    turnos: list[Any],
    hoy: date,
    tolerancia: int,
    regular: bool,
    monto_regular: Decimal | None,
    reglas: ReglasTurno | None,
    tope: Decimal | None = None,
) -> Decimal:
    """Aplica turnos_para_monto, monto_del_turno y tope opcional respetando las reglas."""
    from app.services.cobros_esperados_service import monto_del_turno

    turnos_m, uso_rm = turnos_para_monto(turnos, reglas, tolerancia)
    monto = monto_del_turno(
        turnos_m,
        hoy,
        tolerancia,
        regular=False if uso_rm else regular,
        monto_regular=None if uso_rm else monto_regular,
        monto_desde=reglas.monto_desde if reglas is not None else None,
    )
    if tope is not None and not uso_rm:
        monto = min(monto, tope)
    return monto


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
    reglas: ReglasTurno | None = None,
    sueltos: Sequence[CobroSimple] = (),
) -> list[Any]:
    """Calcula CobroEsperado de los dichos activos con fecha dicha de una fuente."""
    from app.services.cobros_esperados_service import (
        Turno,
        _con_atraso,
        _dejo_de_cobrar,
        asignar_a_turnos,
        pendientes_de_turnos,
    )

    extra = reglas.dias_extra if reglas is not None else 0
    desde_turnos = hoy - timedelta(days=150 + extra)
    desde_120 = hoy - timedelta(days=120 + extra)
    conteo_par_120 = Counter(cobros_par_120)
    pendientes: list[Any] = []

    # (id del dicho, posición, serie, sus cobros, si usa el monto regular, si es la única de la fuente, rango dicho)
    armadas: list[
        tuple[str, int, SerieDicha, list[CobroSimple], bool, bool, tuple[int, int] | None]
    ] = []
    turnos_por_serie: list[list[Any]] = []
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

        rango_dias = (
            (dicho.desde_dia, dicho.hasta_dia)
            if (
                dicho.forma == "mes"
                and dicho.fecha_dicha
                and dicho.desde_dia is not None
                and dicho.hasta_dia is not None
            )
            else None
        )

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
        for idx, (serie, cobros_serie) in enumerate(zip(series, cobros_por_serie)):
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
            turnos_por_serie.append(turnos[primero:])
            armadas.append(
                (dicho.id, idx, serie, cobros_serie, usar_regular, una_sola_serie, rango_dias)
            )

    turnos_por_serie = con_tardios(
        turnos_por_serie,
        [cobros_serie for _, _, _, cobros_serie, _, _, _ in armadas],
        [serie.tolerancia for _, _, serie, _, _, _, _ in armadas],
        hoy,
        reglas,
        sueltos,
    )
    for turnos, (
        dicho_id,
        idx,
        serie,
        cobros_serie,
        usar_regular,
        una_sola_serie,
        rango_dias,
    ) in zip(turnos_por_serie, armadas):
        if _dejo_de_cobrar(turnos, hoy, serie.tolerancia, reglas=reglas):
            continue
        monto = monto_con_reglas(
            turnos,
            hoy,
            serie.tolerancia,
            usar_regular,
            monto_regular if usar_regular else None,
            reglas,
            tope if una_sola_serie else None,
        )
        pends = pendientes_de_turnos(turnos, hoy, serie.tolerancia, monto, reglas=reglas)
        pends = _con_atraso(pends, cobros_serie, [t.fecha for t in turnos], serie.tolerancia)
        turnos_con_cobros = sum(1 for t in turnos if t.cobros > 0)
        es_estimado = turnos_con_cobros < 3
        pendientes.extend(
            replace(
                p,
                atraso=max(p.atraso, serie.atraso),
                estimado=es_estimado,
                serie=f"{dicho_id}:{idx}",
                cobro_id=dicho_id,
                rango_dias=rango_dias,
            )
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
    reglas: ReglasTurno | Mapping[ParFuente, ReglasTurno] | None = None,
) -> list[tuple[ParFuente, list[Any]]]:
    """Lo que se espera de una fuente nueva con dos cobros parecidos a 25-35 días, sin nada dicho.

    Con tres o más ya decide el ingreso habitual: si no la tomó, acá tampoco se espera.
    """
    from app.services.cobros_esperados_service import (
        _con_atraso,
        _dejo_de_cobrar,
        asignar_a_turnos,
        monto_del_turno,
        pendientes_de_turnos,
    )

    resultado: list[tuple[ParFuente, list[Any]]] = []

    for par, cobros in sorted(
        cobros_por_par.items(), key=lambda x: (x[0][0] or "", x[0][1] or "")
    ):
        if par in pares_excluidos or not son_dos_parecidos(cobros):
            continue
        ordenados = sorted(cobros, key=lambda c: c[0])
        regla_par = reglas.get(par) if isinstance(reglas, Mapping) else reglas
        extra = regla_par.dias_extra if regla_par is not None else 0
        desde_turnos = hoy - timedelta(days=150 + extra)

        regla = aprender_regla([f for f, _ in ordenados])
        if regla is None:
            continue
        fechas_turnos = fechas_de_regla(regla, desde_turnos, hasta)
        turnos = asignar_a_turnos(ordenados, fechas_turnos, TOLERANCIA_COBRO_DIAS)
        primero = next((i for i, t in enumerate(turnos) if t.cobros > 0), None)
        if primero is None:
            continue
        turnos = turnos[primero:]
        if regla_par is not None:
            turnos = con_tardios([turnos], [ordenados], [TOLERANCIA_COBRO_DIAS], hoy, regla_par)[0]
        if _dejo_de_cobrar(turnos, hoy, TOLERANCIA_COBRO_DIAS, reglas=regla_par):
            continue

        turnos_m, uso_rm = turnos_para_monto(turnos, regla_par, TOLERANCIA_COBRO_DIAS)
        if uso_rm:
            monto = monto_del_turno(
                turnos_m,
                hoy,
                TOLERANCIA_COBRO_DIAS,
                regular=False,
                monto_regular=None,
                monto_desde=regla_par.monto_desde if regla_par is not None else None,
            )
        else:
            monto = min(m for _, m in ordenados)
        pends = pendientes_de_turnos(
            turnos, hoy, TOLERANCIA_COBRO_DIAS, monto, reglas=regla_par
        )
        pends = _con_atraso(
            pends, ordenados, [t.fecha for t in turnos], TOLERANCIA_COBRO_DIAS
        )
        filtrados = [
            replace(p, estimado=True, par=par)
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
