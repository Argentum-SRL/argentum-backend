"""
app/services/cobros_esperados_service.py — Cobros habituales en pesos pendientes de entrar.

Cada fuente de ingreso tiene turnos (fechas en que suele cobrar). Cada cobro real se asigna
al turno más cercano dentro de la tolerancia. Un turno cubierto cuenta como cobrado aunque
haya entrado adelantado; uno vacío se sigue esperando hasta la tolerancia después de su fecha.

El turno de un cobro mensual es un día del mes o, si le acierta igual o mejor, el comienzo del
ciclo: a quien cobra el primer, el cuarto o el último día hábil el día del mes le cambia, y con
un día fijo se le sumaría un sueldo de más al final del ciclo.

Un turno que ya llegó y sigue vacío se da por cobrado si esos días entró otra plata parecida que no
es de una fuente habitual, o un "Actualizar saldo" la sumó: muchos corrigen el saldo en vez de cargar
el sueldo, o el sueldo queda en otra categoría, y sin esto esa plata se contaría dos veces.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.ajuste_saldo import AjusteSaldo
from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda, Usuario
from app.services.cobros_aprender_service import ParFuente
from app.services.cobros_aprendidos_service import (
    DIAS_VENTANA_TECHO,
    MES_RARO_ALTO,
    MES_RARO_BAJO,
    techo_de_fuente,
)
from app.services.cobros_dichos_service import (
    cargar_dichos,
    con_tardios,
    descartar_por_respuestas,
    es_de_ese_cobro as _es_de_ese_cobro,
    estimados_sin_decir,
    marcar_par_y_plata_desde,
    monto_con_reglas,
    pendientes_de_dichos,
    quitar_cobros_multiconjunto,
    tiene_fecha,
)
from app.services.cobros_reparto_service import (
    nivel_de_fuente,
    quitar_terminados_de_techo,
    resolver_reparto,
)
from app.services.dashboard_service import get_ciclo_de_siempre
from app.services.definiciones_service import cond_plata_para_gastar, condicion_ingreso
from app.services.dolar_service import obtener_cotizaciones_por_fechas
from app.services.ingreso_habitual_service import (
    PARECIDO_MINIMO_COBRO,
    TOLERANCIA_COBRO_DIAS,
    ResultadoIngresoHabitual,
    calcular_estadisticas_serie,
    calcular_mediana,
)
from app.services.respuestas_cobro_service import (
    DIAS_ESPERA_TODAVIA_NO,
    ReglasTurno,
    cargar_respuestas,
    corresponde,
    reglas_por_par,
)

# Parte de lo que falta cobrar que tiene que haber sumado "Actualizar saldo" para darlo por cobrado.
# Es menos que en un ingreso cargado (PARECIDO_MINIMO_COBRO): quien corrige el saldo en vez de cargar
# el sueldo tampoco suele cargar lo que ya gastó de él, y el saldo sube bastante menos que el sueldo.
MINIMO_EN_ACTUALIZAR_SALDO = Decimal("0.40")


@dataclass(frozen=True)
class CobroEsperado:
    """Cobro habitual pendiente de entrar en un turno (`tolerancia`, en días)."""
    fecha: date
    monto: Decimal
    tolerancia: int = TOLERANCIA_COBRO_DIAS
    # Lo más tarde que entró después de `fecha` en los últimos turnos (lo usa el aviso "te faltan")
    atraso: int = 0
    estimado: bool = False
    par: ParFuente | None = field(default=None, compare=False)
    serie: str = field(default="", compare=False)
    cobro_id: str | None = field(default=None, compare=False)
    despues: int | None = field(default=None, compare=False)
    plata_desde: date | None = field(default=None, compare=False)
    parcial: bool = field(default=False, compare=False)
    rango_dias: tuple[int, int] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Turno:
    """Turno de cobro con lo recibido hasta el momento (uso interno)."""
    fecha: date
    recibido: Decimal
    cobros: int


def dia_de_cobro(fechas: list[date]) -> int | None:
    """
    Deduce el día del mes habitual de cobro.
    Con menos de 3 fechas devuelve None. Toma las 3 más recientes y devuelve
    el día del medio tras ordenar esos 3 días.
    """
    if len(fechas) < 3:
        return None
    ultimas_3 = sorted(fechas)[-3:]
    dias = sorted([f.day for f in ultimas_3])
    return dias[1]


def asignar_a_turnos(
    cobros: list[tuple[date, Decimal]],
    fechas: list[date],
    tolerancia: int,
) -> list[Turno]:
    """
    Asigna cada cobro a la fecha de turno más cercana dentro de la tolerancia
    (en empate, la anterior). Devuelve todos los turnos ordenados por fecha.
    """
    fechas_ord = sorted(set(fechas))
    if not fechas_ord:
        return []

    recibido: dict[date, Decimal] = {f: Decimal("0") for f in fechas_ord}
    cantidad: dict[date, int] = {f: 0 for f in fechas_ord}

    for fecha_cobro, monto in cobros:
        mejor = min(fechas_ord, key=lambda ft: (abs((fecha_cobro - ft).days), ft))
        if abs((fecha_cobro - mejor).days) <= tolerancia:
            recibido[mejor] += monto if isinstance(monto, Decimal) else Decimal(str(monto))
            cantidad[mejor] += 1

    return [
        Turno(fecha=f, recibido=recibido[f], cobros=cantidad[f])
        for f in fechas_ord
    ]


def _distancia_total(fechas: list[date], turnos: list[date]) -> int:
    """Suma de los días entre cada cobro y su turno más cercano."""
    return sum(min(abs((f - t).days) for t in turnos) for f in fechas)


def turnos_mensuales(
    fechas: list[date],
    fijos: list[date],
    inicios_ciclo: list[date],
) -> list[date]:
    """
    Turnos de un cobro de una vez por mes: el comienzo de cada ciclo si queda tan cerca o más
    cerca de los cobros reales que el día fijo del mes; si no, el día fijo.
    """
    if not fechas or not fijos or not inicios_ciclo:
        return fijos
    if _distancia_total(fechas, inicios_ciclo) <= _distancia_total(fechas, fijos):
        return inicios_ciclo
    return fijos


def fechas_mensuales(dia: int, desde: date, hasta: date) -> list[date]:
    """Devuelve el día `dia` de cada mes entre `desde` y `hasta`, acotado al último día del mes."""
    if desde > hasta:
        return []

    resultado: list[date] = []
    anio, mes = desde.year, desde.month
    while (anio, mes) <= (hasta.year, hasta.month):
        ultimo_dia = calendar.monthrange(anio, mes)[1]
        candidata = date(anio, mes, min(dia, ultimo_dia))
        if desde <= candidata <= hasta:
            resultado.append(candidata)
        if mes == 12:
            anio += 1
            mes = 1
        else:
            mes += 1
    return resultado


def paso_fijo(fechas: list[date]) -> int | None:
    """
    Devuelve 7 o 14 si los cobros siguen ese paso fijo en días.
    Requiere al menos 5 fechas distintas (4 saltos).
    """
    unicas = sorted(set(fechas))
    if len(unicas) < 5:
        return None

    saltos = [(unicas[i + 1] - unicas[i]).days for i in range(len(unicas) - 1)]
    n_saltos = len(saltos)

    en_rango_7 = sum(1 for s in saltos if 5 <= s <= 9)
    if en_rango_7 * 4 >= n_saltos * 3:
        return 7

    en_rango_14 = sum(1 for s in saltos if 13 <= s <= 15)
    if en_rango_14 * 4 >= n_saltos * 3:
        conteo_semana: dict[int, int] = {}
        for f in unicas:
            sem = f.weekday()
            conteo_semana[sem] = conteo_semana.get(sem, 0) + 1
        if max(conteo_semana.values()) * 4 >= len(unicas) * 3:
            return 14

    return None


def _inicio_circular(dias_ordenados: list[int]) -> int:
    """Devuelve el día que sigue al salto circular más grande en un círculo de 31."""
    if len(dias_ordenados) == 1:
        return dias_ordenados[0]

    mejor_salto = -1
    inicio = dias_ordenados[0]
    n = len(dias_ordenados)
    for i in range(n):
        actual = dias_ordenados[i]
        siguiente = dias_ordenados[(i + 1) % n]
        salto = (siguiente - actual) % 31
        if salto > mejor_salto:
            mejor_salto = salto
            inicio = siguiente
    return inicio


def _procesar_grupo_dias(fechas_grupo: list[date]) -> list[int]:
    """Parte recursivamente un grupo de fechas en el círculo de 31 y devuelve sus días válidos."""
    if not fechas_grupo:
        return []

    dias_distintos = sorted({f.day for f in fechas_grupo})
    inicio = _inicio_circular(dias_distintos)

    fechas_por_mes: dict[tuple[int, int], set[date]] = {}
    posiciones_cobros: list[int] = []
    for f in fechas_grupo:
        pos = (f.day - inicio) % 31
        posiciones_cobros.append(pos)
        f_corrida = f - timedelta(days=inicio - 1)
        mes_grupo = (f_corrida.year, f_corrida.month)
        fechas_por_mes.setdefault(mes_grupo, set()).add(f)

    posiciones_distintas = sorted(set(posiciones_cobros))
    cants_por_mes = [Decimal(len(fs)) for fs in fechas_por_mes.values()]
    mediana_fechas = calcular_mediana(cants_por_mes)

    if mediana_fechas >= Decimal("2") and (posiciones_distintas[-1] - posiciones_distintas[0]) > 7:
        idx_corte = max(
            range(len(posiciones_distintas) - 1),
            key=lambda i: posiciones_distintas[i + 1] - posiciones_distintas[i],
        )
        corte = posiciones_distintas[idx_corte]
        parte_1 = [f for f in fechas_grupo if (f.day - inicio) % 31 <= corte]
        parte_2 = [f for f in fechas_grupo if (f.day - inicio) % 31 > corte]
        return _procesar_grupo_dias(parte_1) + _procesar_grupo_dias(parte_2)

    if len(fechas_por_mes) < 3:
        return []

    posiciones_cobros.sort()
    pos_mediana_baja = posiciones_cobros[(len(posiciones_cobros) - 1) // 2]
    dia_grupo = (inicio + pos_mediana_baja - 1) % 31 + 1
    return [dia_grupo]


def dias_del_mes(cobros: list[tuple[date, Decimal]]) -> list[int]:
    """Deduce los días del mes habituales de cobro agrupando en un círculo de 31."""
    if not cobros:
        return []
    fechas = [f for f, _ in cobros]
    return sorted(set(_procesar_grupo_dias(fechas)))


def monto_del_turno(
    turnos: list[Turno],
    hoy: date,
    tolerancia: int,
    regular: bool,
    monto_regular: Decimal | None,
    monto_desde: date | None = None,
) -> Decimal:
    """Estima cuánto se espera cobrar por turno mirando los turnos con cobros."""
    con_cobros = [t for t in sorted(turnos, key=lambda t: t.fecha) if t.cobros > 0]
    if not con_cobros:
        return monto_regular if monto_regular is not None else Decimal("0")

    se_saco_ultimo = False
    if len(con_cobros) >= 2:
        ultimo = con_cobros[-1]
        anterior = con_cobros[-2]
        abierto = hoy <= ultimo.fecha + timedelta(days=tolerancia)
        incompleto = ultimo.recibido < anterior.recibido * PARECIDO_MINIMO_COBRO
        inflado = ultimo.cobros > anterior.cobros and ultimo.recibido > anterior.recibido
        es_monto_desde = (
            monto_desde is not None
            and abs((ultimo.fecha - monto_desde).days) <= tolerancia
        )
        if abierto and (incompleto or inflado) and not es_monto_desde:
            con_cobros.pop()
            se_saco_ultimo = True

    if regular:
        if se_saco_ultimo:
            # El anterior, salvo que haya sido un mes raro (un bono, un error de carga)
            anterior = con_cobros[-1].recibido
            comun = calcular_mediana([t.recibido for t in con_cobros[-3:]])
            es_comun = comun * MES_RARO_BAJO <= anterior <= comun * MES_RARO_ALTO
            return anterior if es_comun else comun
        return monto_regular if monto_regular is not None else con_cobros[-1].recibido

    ultimos = [t.recibido for t in con_cobros[-3:]]
    _, _, cv = calcular_estadisticas_serie(ultimos)
    if cv <= Decimal("0.15"):
        return ultimos[-1]
    return min(ultimos)


def pendientes_de_turnos(
    turnos: list[Turno],
    hoy: date,
    tolerancia: int,
    monto: Decimal,
    reglas: ReglasTurno | None = None,
) -> list[CobroEsperado]:
    """Devuelve lo que falta cobrar de cada turno abierto o futuro."""
    if monto <= Decimal("0"):
        return []

    desde_espera = hoy - timedelta(days=tolerancia)
    umbral = monto * PARECIDO_MINIMO_COBRO
    ultimo_hasta_hoy = (
        max((t.fecha for t in turnos if t.fecha <= hoy), default=None)
        if reglas is not None
        else None
    )
    pendientes: list[CobroEsperado] = []

    for turno in turnos:
        despues: int | None = None
        if reglas is None:
            if turno.fecha < desde_espera:
                continue
        else:
            es_esperar = corresponde(turno.fecha, reglas.esperar)
            if turno.fecha < desde_espera:
                por_esperar = (
                    es_esperar
                    and hoy <= turno.fecha + timedelta(days=DIAS_ESPERA_TODAVIA_NO)
                )
                por_atras = (
                    reglas.atras > 0
                    and turno.fecha >= hoy - timedelta(days=reglas.atras)
                )
                if turno.fecha != ultimo_hasta_hoy or not (por_esperar or por_atras):
                    continue
                despues = DIAS_ESPERA_TODAVIA_NO
            elif es_esperar:
                despues = DIAS_ESPERA_TODAVIA_NO
        if turno.recibido >= umbral:
            continue
        faltante = monto - turno.recibido
        if faltante > Decimal("0"):
            pendientes.append(
                CobroEsperado(
                    fecha=turno.fecha,
                    monto=faltante,
                    tolerancia=tolerancia,
                    despues=despues,
                    parcial=turno.cobros > 0,
                )
            )

    return pendientes


def _con_atraso(
    pendientes: list[CobroEsperado],
    cobros: list[tuple[date, Decimal]],
    fechas_turnos: list[date],
    tolerancia: int,
) -> list[CobroEsperado]:
    """Agrega a cada cobro lo más tarde que entró en los últimos turnos con cobros (6 como mucho)."""
    turnos = sorted(set(fechas_turnos))
    if not pendientes or not turnos:
        return pendientes
    primero: dict[date, int] = {}
    for f, _ in sorted(cobros):
        turno = min(turnos, key=lambda t: (abs((f - t).days), t))
        if abs((f - turno).days) <= tolerancia:
            primero.setdefault(turno, (f - turno).days)
    atraso = max([0, *(primero[t] for t in sorted(primero)[-6:])])
    return [replace(p, atraso=atraso) for p in pendientes]


def _dejo_de_cobrar(
    turnos: list[Turno],
    hoy: date,
    tolerancia: int,
    reglas: ReglasTurno | None = None,
) -> bool:
    """Dos turnos seguidos vencidos y sin ningún cobro: no se espera más plata de esa fuente."""
    cerrados = [
        t
        for t in turnos
        if t.fecha + timedelta(days=tolerancia) < hoy
        and not (reglas is not None and corresponde(t.fecha, reglas.justificados))
    ]
    return len(cerrados) >= 2 and cerrados[-1].cobros == 0 and cerrados[-2].cobros == 0


def _fechas_confiables(fechas: list[date], fechas_por_dia: dict[int, list[date]]) -> bool:
    """
    Dice si los cobros siguen de verdad esos días: 3 de cada 4 tienen que caer cerca de uno. Cerca
    es menos cuantos más días hay (6 con uno, 3 con dos, 2 con tres), para que una fecha al azar
    no pase más de la mitad de las veces y a las changas sueltas no se les invente un cobro.
    """
    turnos = [f for lista in fechas_por_dia.values() for f in lista]
    if not turnos:
        return False
    margen = 31 // (5 * len(fechas_por_dia))
    cerca = sum(1 for f in fechas if min(abs((f - t).days) for t in turnos) <= margen)
    return cerca * 4 >= len(fechas) * 3


def _cambiar_por_inicio_de_ciclo(
    fechas: list[date],
    fechas_por_dia: dict[int, list[date]],
    inicios_ciclo: list[date],
) -> dict[int, list[date]]:
    """
    Si uno de los cobros del mes es el que arranca el ciclo, sus turnos pasan a ser los
    comienzos de ciclo. Los demás días no cambian.
    """
    if not inicios_ciclo:
        return fechas_por_dia
    fechas_del_dia: dict[int, list[date]] = {d: [] for d in fechas_por_dia}
    for f in fechas:
        cercano = min(
            fechas_por_dia,
            key=lambda d: min(abs((f - t).days) for t in fechas_por_dia[d]) if fechas_por_dia[d] else 999,
        )
        fechas_del_dia[cercano].append(f)
    candidatos = [
        d for d, propias in fechas_del_dia.items()
        if turnos_mensuales(propias, fechas_por_dia[d], inicios_ciclo) is inicios_ciclo
    ]
    if not candidatos:
        return fechas_por_dia
    elegido = min(candidatos, key=lambda d: _distancia_total(fechas_del_dia[d], inicios_ciclo))
    return {**fechas_por_dia, elegido: inicios_ciclo}


def pendientes_de_fuente(
    cobros: list[tuple[date, Decimal]],
    hoy: date,
    hasta: date,
    regular: bool,
    monto_regular: Decimal | None,
    inicios_ciclo: list[date] | None = None,
    tope: Decimal | None = None,
    reglas: ReglasTurno | None = None,
) -> list[CobroEsperado]:
    """
    Calcula los cobros esperados de una fuente a partir de sus cobros de los últimos 120 días.
    `tope` es lo que suele entrar por ciclo de una fuente variable: si cobra una vez por mes, no
    se espera más que eso.
    `inicios_ciclo` son los comienzos de los ciclos de la persona entre 150 días atrás y `hasta`.
    """
    if not cobros:
        return []

    extra = reglas.dias_extra if reglas is not None else 0
    desde_turnos = hoy - timedelta(days=150 + extra)
    inicios = inicios_ciclo or []

    if regular:
        fechas = [f for f, _ in cobros]
        dia = dia_de_cobro(fechas)
        if dia is None:
            return []
        fechas_turnos = turnos_mensuales(
            fechas, fechas_mensuales(dia, desde_turnos, hasta), inicios
        )
        tolerancia = TOLERANCIA_COBRO_DIAS
        turnos = asignar_a_turnos(cobros, fechas_turnos, tolerancia)
        turnos = con_tardios([turnos], [cobros], [tolerancia], hoy, reglas)[0]
        monto = monto_con_reglas(turnos, hoy, tolerancia, True, monto_regular, reglas)
        return _con_atraso(
            sorted(
                pendientes_de_turnos(turnos, hoy, tolerancia, monto, reglas=reglas),
                key=lambda c: c.fecha,
            ),
            cobros, fechas_turnos, tolerancia,
        )

    fechas_distintas = sorted({f for f, _ in cobros})
    paso = paso_fijo(fechas_distintas)
    if paso is not None:
        conteo_fase: dict[int, int] = {}
        ultima_fase: dict[int, date] = {}
        for f in fechas_distintas:
            r = f.toordinal() % paso
            conteo_fase[r] = conteo_fase.get(r, 0) + 1
            ultima_fase[r] = f
        fase = max(conteo_fase, key=lambda r: (conteo_fase[r], ultima_fase[r]))

        offset = (fase - desde_turnos.toordinal()) % paso
        actual = desde_turnos + timedelta(days=offset)
        fechas_turnos_paso: list[date] = []
        while actual <= hasta:
            fechas_turnos_paso.append(actual)
            actual += timedelta(days=paso)

        tolerancia = (paso - 1) // 2
        turnos = asignar_a_turnos(cobros, fechas_turnos_paso, tolerancia)
        turnos = con_tardios([turnos], [cobros], [tolerancia], hoy, reglas)[0]

        if _dejo_de_cobrar(turnos, hoy, tolerancia, reglas=reglas):
            return []

        monto = monto_con_reglas(turnos, hoy, tolerancia, False, monto_regular, reglas)
        return _con_atraso(
            sorted(
                pendientes_de_turnos(turnos, hoy, tolerancia, monto, reglas=reglas),
                key=lambda c: c.fecha,
            ),
            cobros, fechas_turnos_paso, tolerancia,
        )

    # Si cobra casi todos los días (5 o más fechas distintas cada 30 días), no se puede predecir cuándo
    dias_ventana = min(120 + extra, max(30, (hoy - fechas_distintas[0]).days))
    if len(fechas_distintas) * 30 >= 5 * dias_ventana:
        return []

    dias = dias_del_mes(cobros)
    if not dias:
        return []

    fechas_por_dia = {d: fechas_mensuales(d, desde_turnos, hasta) for d in dias}
    if not _fechas_confiables([f for f, _ in cobros], fechas_por_dia):
        return []
    fechas_por_dia = _cambiar_por_inicio_de_ciclo(fechas_distintas, fechas_por_dia, inicios)

    todas_fechas = sorted({f for lista in fechas_por_dia.values() for f in lista})
    tolerancia = TOLERANCIA_COBRO_DIAS
    turnos_todos = asignar_a_turnos(cobros, todas_fechas, tolerancia)
    if _dejo_de_cobrar(turnos_todos, hoy, tolerancia, reglas=reglas):
        return []

    turno_por_fecha = {t.fecha: t for t in turnos_todos}
    pendientes: list[CobroEsperado] = []
    propios_por_dia = [
        [
            c for c in cobros
            if min(todas_fechas, key=lambda t: (abs((c[0] - t).days), t)) in fechas_por_dia[d]
        ]
        for d in dias
    ]
    turnos_por_dia = con_tardios(
        [[turno_por_fecha[f] for f in fechas_por_dia[d]] for d in dias],
        propios_por_dia,
        [tolerancia] * len(dias),
        hoy,
        reglas,
    )
    for d, turnos_dia, propios in zip(dias, turnos_por_dia, propios_por_dia):
        tope_d = tope if len(dias) == 1 else None
        monto_dia = monto_con_reglas(turnos_dia, hoy, tolerancia, False, None, reglas, tope_d)
        serie_id = f"dia{d}" if len(dias) > 1 else ""
        pends_d = _con_atraso(
            pendientes_de_turnos(turnos_dia, hoy, tolerancia, monto_dia, reglas=reglas),
            propios, fechas_por_dia[d], tolerancia,
        )
        pendientes.extend(replace(p, serie=serie_id) for p in pends_d)

    pendientes.sort(key=lambda c: c.fecha)
    return pendientes


def sin_los_que_ya_entraron(
    pendientes: list[CobroEsperado],
    ingresos: list[tuple[date, Decimal]],
    ajustes: list[tuple[date, Decimal]],
    hoy: date,
) -> list[CobroEsperado]:
    """
    Saca los cobros que ya entraron por otro lado dentro de su tolerancia.
    Si el cobro es de hoy o anterior (fecha <= hoy), se da por cobrado cuando entre `ingresos`
    (no habituales) y `ajustes` ("Actualizar saldo", con signo) suman 70% o más, o cuando los
    ajustes cubren 40% o más de lo que queda después de descontar lo cargado como ingreso.
    Si es de los próximos días (fecha > hoy), solo cuentan los ajustes y se pide 70% o más
    (un ingreso cargado aparte no lo tapa antes de su fecha). Cada peso tapa un solo cobro.
    """
    resto_ajustes = [[fecha, monto] for fecha, monto in sorted(ajustes)]
    resto = [[fecha, monto] for fecha, monto in sorted(ingresos)] + resto_ajustes
    quedan: list[CobroEsperado] = []
    for cobro in sorted(pendientes, key=lambda c: c.fecha):
        cerca = [r for r in resto if _es_de_ese_cobro(r[0], cobro)]
        entro = sum((r[1] for r in cerca), Decimal("0"))
        por_ajustes = sum(
            (r[1] for r in resto_ajustes if _es_de_ese_cobro(r[0], cobro)),
            Decimal("0"),
        )
        # Lo cargado como ingreso ya está: de "Actualizar saldo" se mira solo lo que falta (8.26 g).
        cargado = max(entro - por_ajustes, Decimal("0")) if cobro.fecha <= hoy else Decimal("0")
        resto_cobro = max(cobro.monto - cargado, Decimal("0"))
        # Antes de la fecha se pide más parecido: todavía no tenía por qué haber entrado (8.26 a).
        minimo_ajuste = MINIMO_EN_ACTUALIZAR_SALDO if cobro.fecha <= hoy else PARECIDO_MINIMO_COBRO
        ya_entro = (
            (cobro.fecha <= hoy and entro >= cobro.monto * PARECIDO_MINIMO_COBRO)
            or por_ajustes >= resto_cobro * minimo_ajuste
        )
        if not ya_entro:
            quedan.append(cobro)
            continue
        a_tapar = min(cobro.monto, entro)
        for r in cerca:
            usado = min(max(r[1], Decimal("0")), a_tapar)
            r[1] -= usado
            a_tapar -= usado
    return quedan


def _ajustes_de_saldo(
    db: Session,
    usuario: Usuario,
    desde: date,
    hoy: date,
    moneda: Moneda | str = Moneda.ARS,
) -> list[tuple[date, Decimal]]:
    """Lo que sumó o restó cada "Actualizar saldo" en esa moneda y no se explicó después."""
    moneda_enum = moneda if isinstance(moneda, Moneda) else Moneda[str(moneda).upper()]
    filas = (
        db.query(AjusteSaldo.fecha, AjusteSaldo.monto, AjusteSaldo.absorbido)
        .join(Billetera, AjusteSaldo.billetera_id == Billetera.id)
        .filter(
            Billetera.usuario_id == usuario.id,
            Billetera.moneda == moneda_enum,
            cond_plata_para_gastar(),
            AjusteSaldo.fecha >= desde,
            AjusteSaldo.fecha <= hoy,
        )
        .all()
    )
    return [(f, Decimal(str(m)) - Decimal(str(a or 0))) for f, m, a in filas]


def _semestre_y_anio_aguinaldo(fecha: date) -> tuple[int, int] | None:
    """Devuelve (semestre, año del turno) para una fecha de aguinaldo, o None."""
    if fecha.month in (5, 6, 7):
        return (1, fecha.year)
    if fecha.month in (11, 12):
        return (2, fecha.year)
    if fecha.month == 1:
        return (2, fecha.year - 1)
    return None


def aguinaldo_pendiente(
    fechas_aguinaldo: list[date],
    monto: Decimal,
    hoy: date,
    hasta: date,
) -> CobroEsperado | None:
    """Devuelve el primer turno de aguinaldo pendiente dentro de la ventana, o None."""
    if monto <= Decimal("0") or not fechas_aguinaldo:
        return None

    limite_365 = hoy - timedelta(days=365)
    if not any(limite_365 <= f <= hoy for f in fechas_aguinaldo):
        return None

    desde_espera = hoy - timedelta(days=TOLERANCIA_COBRO_DIAS)
    if desde_espera > hasta:
        return None

    for anio in range(desde_espera.year, hasta.year + 1):
        for semestre, mes_turno, dia_default in ((1, 6, 30), (2, 12, 18)):
            anteriores = [
                f
                for f in fechas_aguinaldo
                if (sa := _semestre_y_anio_aguinaldo(f)) is not None
                and sa[0] == semestre
                and sa[1] < anio
            ]
            dia_turno = dia_default
            if anteriores:
                ultimo = max(anteriores)
                if ultimo.month == mes_turno:
                    dia_turno = ultimo.day
            fecha_turno = date(anio, mes_turno, dia_turno)

            if fecha_turno < desde_espera or fecha_turno > hasta:
                continue
            cobrado = any(abs((f - fecha_turno).days) <= 45 for f in fechas_aguinaldo)
            if not cobrado:
                return CobroEsperado(fecha=fecha_turno, monto=monto)

    return None


def _id_texto(valor: Any) -> str | None:
    """Normaliza un UUID o texto de id a string canónico para comparar en memoria."""
    if valor is None or valor == "":
        return None
    try:
        return str(UUID(str(valor)))
    except (ValueError, AttributeError):
        return str(valor)


def inicios_de_ciclo(usuario: Usuario, desde: date, hasta: date) -> list[date]:
    """Comienzo de cada ciclo de la persona entre `desde` y `hasta`."""
    inicios: list[date] = []
    fecha = desde
    while fecha <= hasta:
        inicio, fin = get_ciclo_de_siempre(usuario, fecha)
        if desde <= inicio <= hasta:
            inicios.append(inicio)
        fecha = fin + timedelta(days=1)
    return inicios


def _cobra_en_las_dos_monedas(
    en_dolares: list[date], en_pesos: list[date], desde: date
) -> bool:
    """
    Dice si los dólares se suman a los pesos y no los reemplazan: la última vez que cobró en dólares
    antes de `desde` también le entraron pesos de lo mismo a 7 días o menos.
    """
    anteriores = [f for f in en_dolares if f < desde]
    if not anteriores:
        return False
    ultima = max(anteriores)
    return any(abs((f - ultima).days) <= TOLERANCIA_COBRO_DIAS for f in en_pesos)


def _sin_los_tapados_en_dolares(
    db: Session,
    usuario: Usuario,
    pendientes_por_par: list[tuple[tuple[str | None, str | None], list[CobroEsperado]]],
    cobros_por_par: dict[tuple[str | None, str | None], list[tuple[date, Decimal]]],
    hoy: date,
) -> list[CobroEsperado]:
    """
    Saca los cobros en pesos que ese mes entraron en dólares (8.26 b): mismo par
    (categoría, subcategoría), a 7 días o menos de su fecha y >= 70% al dólar oficial compra
    de ese día. Cada cobro en dólares tapa uno solo. Quien cobra una parte en dólares y otra en
    pesos (`cobros_por_par`, los pesos de los últimos 120 días) los espera igual. Sin ingresos en
    dólares no consulta cotizaciones; sin cotización de ese día ni anterior no tapa nada.
    """
    con_pendientes = [(par, lista) for par, lista in pendientes_por_par if lista]
    if not con_pendientes:
        return []

    pares_buscados = {par for par, _ in con_pendientes}
    min_fecha = min(c.fecha for _, lista in con_pendientes for c in lista)
    desde = min_fecha - timedelta(days=TOLERANCIA_COBRO_DIAS)
    cond_usd = condicion_ingreso(
        usuario_id=usuario.id,
        desde=min(hoy - timedelta(days=120), desde),
        hasta=hoy,
        moneda="USD",
        hoy=hoy,
    )
    filas_usd = (
        db.query(
            Transaccion.fecha,
            Transaccion.monto,
            Transaccion.categoria_id,
            Transaccion.subcategoria_id,
        )
        .filter(cond_usd)
        .all()
    )
    usd_por_par: dict[tuple[str | None, str | None], list[tuple[date, Decimal]]] = {}
    for f_raw, m_raw, cat_id, subcat_id in filas_usd:
        par = (_id_texto(cat_id), _id_texto(subcat_id))
        if par not in pares_buscados:
            continue
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        usd_por_par.setdefault(par, []).append((fecha_tx, monto_tx))

    usd_por_par = {
        par: [(f, m) for f, m in lista_usd if f >= desde]
        for par, lista_usd in usd_por_par.items()
        if not _cobra_en_las_dos_monedas(
            [f for f, _ in lista_usd], [f for f, _ in cobros_por_par.get(par, [])], desde
        )
    }
    fechas_usd = {f for lista_usd in usd_por_par.values() for f, _ in lista_usd}
    if not fechas_usd:
        return [c for _, lista in con_pendientes for c in lista]

    cotizaciones = obtener_cotizaciones_por_fechas(db, "oficial", fechas_usd)
    pesos_por_par: dict[tuple[str | None, str | None], list[tuple[date, Decimal]]] = {}
    for par, lista_usd in usd_por_par.items():
        convertidos: list[tuple[date, Decimal]] = []
        for fecha_tx, monto_usd in sorted(lista_usd):
            cot = cotizaciones.get(fecha_tx)
            if cot is None or cot.compra is None:
                continue
            convertidos.append((fecha_tx, monto_usd * Decimal(str(cot.compra))))
        if convertidos:
            pesos_por_par[par] = convertidos

    quedan: list[CobroEsperado] = []
    for par, lista in con_pendientes:
        disponibles = pesos_por_par.get(par, [])
        usados: set[int] = set()
        for cobro in sorted(lista, key=lambda c: c.fecha):
            minimo = cobro.monto * PARECIDO_MINIMO_COBRO
            candidatos = [
                (abs((f_usd - cobro.fecha).days), f_usd, idx)
                for idx, (f_usd, en_pesos) in enumerate(disponibles)
                if idx not in usados
                and _es_de_ese_cobro(f_usd, cobro)
                and en_pesos >= minimo
            ]
            if candidatos:
                _, _, elegido = min(candidatos)
                usados.add(elegido)
            else:
                quedan.append(cobro)
    return quedan


def techo_de_cobros(
    db: Session,
    usuario: Usuario,
    hoy: date,
    hasta: date,
    moneda: Moneda | str = "ARS",
    sin_pares: frozenset[ParFuente] = frozenset(),
    sin_dias: frozenset[date] = frozenset(),
) -> Decimal:
    """
    Suma el techo de cobros posibles entre mañana y `hasta` agrupando los ingresos de los
    últimos 200 días (sin Aguinaldo) por (categoría, subcategoría). Un ingreso que entró una sola
    vez no dice que suela entrar: no suma. No mira los ingresos de `sin_pares` en `sin_dias` (el cobro
    que arranca el mes, que ya entró: S7). Solo lectura.
    """
    if hasta <= hoy:
        return Decimal("0")

    moneda_str = moneda.value if hasattr(moneda, "value") else str(moneda).upper()
    dichos = cargar_dichos(db, usuario.id, moneda_str)
    tiene_terminados = any(d.estado == "terminado" for d in dichos)

    cond = condicion_ingreso(
        usuario_id=usuario.id,
        desde=hoy - timedelta(days=DIAS_VENTANA_TECHO),
        hasta=hoy,
        moneda=moneda_str,
        hoy=hoy,
    )
    filas = (
        db.query(
            Transaccion.fecha,
            Transaccion.monto,
            Transaccion.categoria_id,
            Transaccion.subcategoria_id,
            Categoria.nombre,
            Subcategoria.nombre,
            Transaccion.fecha_creacion,
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .filter(cond)
        .all()
    )

    cobros_por_par: dict[tuple[str | None, str | None], list[tuple[date, Decimal]]] = {}
    cobros_meta_por_par: dict[tuple[str | None, str | None], list[tuple[date, Decimal, Any]]] = {}
    niveles: dict[tuple[str | None, str | None], int] = {}
    for f_raw, m_raw, cat_id, subcat_id, cat_nombre, subcat_nombre, fc in filas:
        if (subcat_nombre or "").strip().lower() == "aguinaldo":
            continue
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        par = (_id_texto(cat_id), _id_texto(subcat_id))
        cobros_por_par.setdefault(par, []).append((fecha_tx, monto_tx))
        if tiene_terminados:
            cobros_meta_por_par.setdefault(par, []).append((fecha_tx, monto_tx, fc))
            if par not in niveles:
                niveles[par] = nivel_de_fuente(cat_nombre, subcat_nombre)

    if tiene_terminados:
        reparto = resolver_reparto(
            dichos, cobros_meta_por_par, niveles, moneda_str, hoy, hasta
        )
        cobros_por_par = quitar_terminados_de_techo(dichos, cobros_por_par, reparto)

    if sin_dias:
        cobros_por_par = {
            par: [c for c in cobros if par not in sin_pares or c[0] not in sin_dias]
            for par, cobros in cobros_por_par.items()
        }

    return sum(
        (
            techo_de_fuente(cobros, hoy, hasta)
            for cobros in cobros_por_par.values()
            if len(cobros) > 1
        ),
        Decimal("0"),
    )


def _da_aguinaldo(fuente: Any) -> bool:
    """Sueldo o jubilación que sigue entrando, o plata de Trabajo sin aclarar de qué."""
    subcategoria = (getattr(fuente, "subcategoria_nombre", None) or "").lower()
    if "sueldo" in subcategoria or "jubil" in subcategoria:
        return True
    categoria = (getattr(fuente, "categoria_nombre", None) or "").lower()
    return not getattr(fuente, "subcategoria_id", None) and "trabajo" in categoria


def cobros_pendientes(
    db: Session,
    usuario: Usuario,
    res_ingreso: ResultadoIngresoHabitual,
    hoy: date,
    hasta: date,
    moneda: Moneda | str = "ARS",
    con_estimados: bool = False,
) -> list[CobroEsperado]:
    """Los cobros habituales en esa moneda que faltan entrar hasta `hasta`. Solo lectura."""
    return cobros_pendientes_y_tapados(
        db, usuario, res_ingreso, hoy, hasta, moneda, con_estimados=con_estimados
    )[0]


def cobros_pendientes_y_tapados(
    db: Session,
    usuario: Usuario,
    res_ingreso: ResultadoIngresoHabitual,
    hoy: date,
    hasta: date,
    moneda: Moneda | str = "ARS",
    con_estimados: bool = False,
    atras: int = 0,
    mirar_ajustes: bool = True,
) -> tuple[list[CobroEsperado], list[CobroEsperado]]:
    """
    Calcula todos los cobros habituales en la moneda indicada pendientes de entrar hasta `hasta`,
    incluyendo quincenas, cobros semanales y aguinaldo, y aparte los de una fuente que ya entraron
    por otro lado (otra categoría, "Actualizar saldo" o dólares): el techo tampoco los cuenta.
    Solo lectura.
    """
    moneda_str = moneda.value if hasattr(moneda, "value") else str(moneda).upper()
    respuestas = cargar_respuestas(db, usuario.id, moneda_str, hoy)
    reglas_mapa = reglas_por_par(respuestas, atras=atras)
    regla_base = ReglasTurno(atras=atras) if atras > 0 else None

    fuentes_por_par: dict[ParFuente, list[Any]] = {}
    for f in res_ingreso.fuentes:
        par = (_id_texto(f.categoria_id), _id_texto(f.subcategoria_id))
        fuentes_por_par.setdefault(par, []).append(f)

    dichos = cargar_dichos(db, usuario.id, moneda_str)
    if (
        not fuentes_por_par
        and not res_ingreso.tiene_aguinaldo
        and not dichos
        and not con_estimados
    ):
        return [], []

    cond = condicion_ingreso(
        usuario_id=usuario.id,
        desde=hoy - timedelta(days=400),
        hasta=hoy,
        moneda=moneda_str,
        hoy=hoy,
    )
    filas = (
        db.query(
            Transaccion.fecha,
            Transaccion.monto,
            Transaccion.categoria_id,
            Transaccion.subcategoria_id,
            Categoria.nombre,
            Subcategoria.nombre,
            Transaccion.fecha_creacion,
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .filter(cond)
        .all()
    )

    desde_120 = hoy - timedelta(days=120)
    cobros_por_par: dict[ParFuente, list[tuple[date, Decimal]]] = {}
    cobros_meta_por_par: dict[ParFuente, list[tuple[date, Decimal, Any]]] = {}
    niveles: dict[ParFuente, int] = {}
    pares_cobros_personas: set[ParFuente] = set()
    otra_plata: list[tuple[date, Decimal]] = []
    fechas_aguinaldo: list[date] = []

    def _regla_de(par: ParFuente) -> ReglasTurno | None:
        return reglas_mapa.get(par, regla_base)

    for f_raw, m_raw, cat_id, subcat_id, cat_nombre, subcat_nombre, fc in filas:
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        sub_norm = (subcat_nombre or "").strip().lower()
        if sub_norm == "aguinaldo":
            fechas_aguinaldo.append(fecha_tx)
            continue
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        par = (_id_texto(cat_id), _id_texto(subcat_id))
        if sub_norm == "cobros de personas":
            pares_cobros_personas.add(par)
        if dichos:
            cobros_meta_por_par.setdefault(par, []).append((fecha_tx, monto_tx, fc))
            if par not in niveles:
                niveles[par] = nivel_de_fuente(cat_nombre, subcat_nombre)
        regla_p = reglas_mapa.get(par)
        extra_p = regla_p.dias_extra if regla_p is not None else 0
        desde_par = hoy - timedelta(days=120 + extra_p)
        if fecha_tx >= desde_par:
            cobros_por_par.setdefault(par, []).append((fecha_tx, monto_tx))
        if fecha_tx >= desde_120 and par not in fuentes_por_par:
            otra_plata.append((fecha_tx, monto_tx))

    max_extra = max((r.dias_extra for r in reglas_mapa.values()), default=0)
    desde_150 = hoy - timedelta(days=150)
    inicios_ext = inicios_de_ciclo(usuario, hoy - timedelta(days=150 + max_extra), hasta)
    inicios_150 = [f for f in inicios_ext if f >= desde_150] if max_extra > 0 else inicios_ext

    def _inicios_de(regla_p: ReglasTurno | None) -> list[date]:
        if regla_p is None or regla_p.dias_extra == 0:
            return inicios_150
        corte = hoy - timedelta(days=150 + regla_p.dias_extra)
        return [f for f in inicios_ext if f >= corte]

    no_entro_por_par: dict[ParFuente, list[Any]] = {}
    for resp in respuestas:
        if resp.tipo == "cobro" and resp.respuesta == "no_entro":
            no_entro_por_par.setdefault(resp.par, []).append(resp)

    def _marcar_par(par: ParFuente, lista_p: list[CobroEsperado]) -> list[CobroEsperado]:
        return marcar_par_y_plata_desde(par, lista_p, no_entro_por_par)

    pendientes_por_par: list[tuple[ParFuente, list[CobroEsperado]]] = []
    pares_todo_terminado: set[ParFuente] = set()
    pares_con_dichos: set[ParFuente] = set()

    if not dichos:
        for par, lista in fuentes_por_par.items():
            es_regular = (
                len(lista) == 1
                and not getattr(lista[0], "es_desdoblada", False)
                and lista[0].tipo == "regular"
            )
            monto_regular = (
                Decimal(str(lista[0].monto))
                if (es_regular and lista[0].monto is not None)
                else None
            )
            tope = (
                Decimal(str(lista[0].monto))
                if len(lista) == 1 and lista[0].tipo == "variable"
                else None
            )
            regla_p = _regla_de(par)
            pendientes_fuente = pendientes_de_fuente(
                cobros_por_par.get(par, []),
                hoy,
                hasta,
                es_regular,
                monto_regular,
                _inicios_de(regla_p),
                tope,
                reglas=regla_p,
            )
            pendientes_por_par.append((par, _marcar_par(par, pendientes_fuente)))
    else:
        reparto = resolver_reparto(
            dichos, cobros_meta_por_par, niveles, moneda_str, hoy, hasta
        )
        pares_con_dichos = set(reparto.pares_tocados)

        activos_con_fecha_por_par: dict[ParFuente, list[Any]] = {}
        activos_sin_fecha_dicha_por_par: dict[ParFuente, list[Any]] = {}
        pares_con_terminado: set[ParFuente] = set()
        pares_con_activo: set[ParFuente] = set()
        cobros_activos_dichos: list[tuple[date, Decimal]] = []

        for d in dichos:
            par = reparto.par_por_id.get(d.id)
            if par is None:
                continue
            est = reparto.estado_por_id.get(d.id, d.estado)
            if est == "activo":
                pares_con_activo.add(par)
                if d.fecha_dicha and tiene_fecha(d):
                    activos_con_fecha_por_par.setdefault(par, []).append(d)
                    cobros_activos_dichos.extend(
                        (f, m)
                        for f, m, _ in reparto.propios_por_id.get(d.id, ())
                        if f >= desde_120
                    )
                    hist = reparto.historia_por_id.get(d.id)
                    if hist is not None:
                        cobros_activos_dichos.extend(
                            (f, m) for f, m, _ in hist.cobros if f >= desde_120
                        )
                elif not d.fecha_dicha:
                    activos_sin_fecha_dicha_por_par.setdefault(par, []).append(d)
            elif est == "terminado":
                pares_con_terminado.add(par)

        for par in pares_con_terminado:
            if par in pares_con_activo:
                continue
            sob_120 = [c for c in reparto.sobrantes.get(par, ()) if c[0] >= desde_120]
            if len(sob_120) < 2:
                pares_todo_terminado.add(par)

        otra_plata = quitar_cobros_multiconjunto(otra_plata, cobros_activos_dichos)
        for par_d in activos_con_fecha_por_par:
            regla_d = _regla_de(par_d)
            if regla_d is not None and (regla_d.esperar or regla_d.atras):
                sob_120_d = [
                    (f, m) for f, m, _ in reparto.sobrantes.get(par_d, ()) if f >= desde_120
                ]
                otra_plata = quitar_cobros_multiconjunto(otra_plata, sob_120_d)

        pares_eval = list(fuentes_por_par.keys())
        if con_estimados:
            for par in activos_con_fecha_por_par:
                if par not in fuentes_por_par:
                    pares_eval.append(par)

        for par in pares_eval:
            lista = fuentes_por_par.get(par, [])
            es_regular = (
                len(lista) == 1
                and not getattr(lista[0], "es_desdoblada", False)
                and lista[0].tipo == "regular"
            )
            monto_regular = (
                Decimal(str(lista[0].monto))
                if (es_regular and lista[0].monto is not None)
                else None
            )
            tope = (
                Decimal(str(lista[0].monto))
                if len(lista) == 1 and lista[0].tipo == "variable"
                else None
            )
            regla_p = _regla_de(par)
            inicios_p = _inicios_de(regla_p)
            if par not in reparto.pares_tocados:
                pendientes_fuente = pendientes_de_fuente(
                    cobros_por_par.get(par, []),
                    hoy,
                    hasta,
                    es_regular,
                    monto_regular,
                    inicios_p,
                    tope,
                    reglas=regla_p,
                )
                pendientes_por_par.append((par, _marcar_par(par, pendientes_fuente)))
                continue

            extra_p = regla_p.dias_extra if regla_p is not None else 0
            desde_par = hoy - timedelta(days=120 + extra_p)
            sobrantes_par = [
                (f, m) for f, m, _ in reparto.sobrantes.get(par, ()) if f >= desde_par
            ]
            activos_par = activos_con_fecha_por_par.get(par, [])
            pends: list[CobroEsperado] = []
            if activos_par:
                pends.extend(
                    pendientes_de_dichos(
                        activos_par,
                        reparto.propios_por_id,
                        reparto.historia_por_id,
                        cobros_por_par.get(par, []),
                        hoy,
                        hasta,
                        es_regular,
                        monto_regular,
                        tope,
                        reglas=regla_p,
                        sueltos=sobrantes_par,
                    )
                )
            para_fuente = list(sobrantes_par)
            for d_sf in activos_sin_fecha_dicha_por_par.get(par, ()):
                para_fuente.extend(
                    (f, m)
                    for f, m, _ in reparto.propios_por_id.get(d_sf.id, ())
                    if f >= desde_par
                )
            if para_fuente and (
                not activos_par or len({f for f, _ in para_fuente}) >= 3
            ):
                pends.extend(
                    pendientes_de_fuente(
                        para_fuente, hoy, hasta, False, None, inicios_p, reglas=regla_p
                    )
                )
            pends.sort(key=lambda c: c.fecha)
            pendientes_por_par.append((par, _marcar_par(par, pends)))

    if con_estimados:
        existentes = [c for _, lista in pendientes_por_par for c in lista]
        excluidos = set(fuentes_por_par.keys()) | pares_con_dichos | pares_cobros_personas
        reglas_est = (
            {p: _regla_de(p) for p in cobros_por_par if _regla_de(p) is not None}
            if (reglas_mapa or regla_base is not None)
            else None
        )
        for par_e, lista_e in estimados_sin_decir(
            cobros_por_par, excluidos, existentes, hoy, hasta, reglas=reglas_est
        ):
            pendientes_por_par.append((par_e, _marcar_par(par_e, lista_e)))

    de_fuentes = [c for _, lista in pendientes_por_par for c in lista]
    pendientes_por_par = descartar_por_respuestas(pendientes_por_par, respuestas)

    if moneda_str == "ARS":
        pendientes = _sin_los_tapados_en_dolares(
            db, usuario, pendientes_por_par, cobros_por_par, hoy
        )
    else:
        pendientes = [c for _, lista in pendientes_por_par for c in lista]

    if res_ingreso.tiene_aguinaldo:
        monto_ag = (
            Decimal(str(res_ingreso.proximo_aguinaldo_monto))
            if res_ingreso.proximo_aguinaldo_monto is not None
            else Decimal("0")
        )
        if monto_ag <= Decimal("0"):
            suma_sueldo = sum(
                (
                    Decimal(str(f.monto))
                    for f in res_ingreso.fuentes
                    if "sueldo" in (getattr(f, "subcategoria_nombre", None) or "").lower()
                    and f.monto is not None
                ),
                Decimal("0"),
            )
            monto_ag = (suma_sueldo * Decimal("0.50")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        ag = aguinaldo_pendiente(fechas_aguinaldo, monto_ag, hoy, hasta)
        # Puede llegar 4 días hábiles después de su fecha
        aguinaldo_ok = any(
            _da_aguinaldo(f)
            and (_id_texto(f.categoria_id), _id_texto(f.subcategoria_id))
            not in pares_todo_terminado
            for f in res_ingreso.fuentes
        )
        if ag is not None and aguinaldo_ok:
            pendientes.append(replace(ag, atraso=6))

    pendientes.sort(key=lambda c: c.fecha)
    if any(p.fecha <= hoy + timedelta(days=p.tolerancia) for p in pendientes):
        if mirar_ajustes:
            desde_aj = hoy - timedelta(days=2 * TOLERANCIA_COBRO_DIAS)
            if any(p.despues is not None for p in pendientes):
                min_p = min(p.fecha for p in pendientes) - timedelta(
                    days=TOLERANCIA_COBRO_DIAS
                )
                desde_aj = min(desde_aj, min_p)
            ajustes = _ajustes_de_saldo(db, usuario, desde_aj, hoy, moneda_str)
        else:
            ajustes = []
        pendientes = sin_los_que_ya_entraron(pendientes, otra_plata, ajustes, hoy)
    quedan = {id(c) for c in pendientes}
    return pendientes, [c for c in de_fuentes if id(c) not in quedan]
