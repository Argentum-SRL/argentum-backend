"""
app/services/cobros_aprendidos_service.py — Reglas y techos aprendidos de los cobros.

Módulo puro: recibe fechas, pares (fecha, monto) o totales mensuales y devuelve reglas
aprendidas, historia útil, separación en turnos, techo de cobro y monto habitual. No
recibe sesión ni usuario ni importa modelos ni routers.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from statistics import median
from typing import Sequence

MAX_COBROS_HISTORIA = 24
DIAS_VENTANA_TECHO = 200
DIAS_CORTE_INACTIVIDAD = 50
DIAS_BLOQUE = 30
MAX_BLOQUES_TECHO = 6
MARGEN_MAXIMO_MENSUAL = 14
SALTO_MINIMO_MENSUAL = 14
SALTO_MAXIMO_MENSUAL = 45
TOLERANCIA_ATRASO_DIAS = 7
CV_MAXIMO_PAREJO = Decimal("0.10")
# Un mes es raro si queda fuera de estas veces de lo común
MES_RARO_BAJO = Decimal("0.5")
MES_RARO_ALTO = Decimal("1.5")
CERO = Decimal("0.00")

_REGLAS_POR_NOMBRE: tuple[str, ...] = (
    "ultimo_dia_habil",
    "primer_dia_habil",
    "dia_habil_2",
    "dia_habil_3",
    "dia_habil_4",
    "dia_habil_5",
    "dia_habil_6",
    "dia_habil_7",
    "dia_habil_8",
    "dia_habil_9",
    "dia_habil_10",
    "ultimo_viernes",
)
_CONJUNTO_REGLAS_POR_NOMBRE: frozenset[str] = frozenset(_REGLAS_POR_NOMBRE)

# Orden fijo de desempate: reglas nombradas y luego días 1..31 con ajuste None, anterior, posterior.
REGLAS_COBRO: tuple[tuple[str, str | None], ...] = tuple(
    [(nombre, None) for nombre in _REGLAS_POR_NOMBRE]
    + [
        (str(dia), ajuste)
        for dia in range(1, 32)
        for ajuste in (None, "anterior", "posterior")
    ]
)
_INDICE_REGLAS: frozenset[tuple[str, str | None]] = frozenset(REGLAS_COBRO)


@dataclass(frozen=True)
class ReglaCobro:
    """Regla mensual aprendida de los cobros de una fuente."""

    regla: str
    ajuste: str | None
    antes: int
    despues: int
    cantidad: int


def _sumar_meses(anio: int, mes: int, desplazamiento: int) -> tuple[int, int]:
    """Desplaza un par (año, mes) una cantidad entera de meses."""
    indice_mes = anio * 12 + (mes - 1) + desplazamiento
    return indice_mes // 12, (indice_mes % 12) + 1


def _clave_feriados_mes(anio: int) -> tuple[date, ...]:
    """Arma la tupla de feriados del año anterior, el actual y el siguiente para la caché."""
    from app.services.dias_habiles_service import _get_feriados_cached_sync

    feriados: list[date] = []
    for anio_consulta in (anio - 1, anio, anio + 1):
        feriados.extend(_get_feriados_cached_sync(anio_consulta))
    return tuple(feriados)


@lru_cache(maxsize=512)
def _fechas_reglas_mes(
    anio: int,
    mes: int,
    feriados: tuple[date, ...],
) -> dict[tuple[str, str | None], date]:
    """Calcula una sola vez las fechas de todas las reglas del mes; `feriados` invalida la caché."""
    from app.services.dashboard_service import get_date_by_rule
    from app.services.dias_habiles_service import calcular_fecha_cobro_sync

    fechas_mes: dict[tuple[str, str | None], date] = {}
    for nombre_regla, ajuste in REGLAS_COBRO:
        if nombre_regla in _CONJUNTO_REGLAS_POR_NOMBRE:
            fechas_mes[(nombre_regla, ajuste)] = get_date_by_rule(nombre_regla, mes, anio)
        else:
            fechas_mes[(nombre_regla, ajuste)] = calcular_fecha_cobro_sync(
                int(nombre_regla),
                mes,
                anio,
                direccion=ajuste,
            )
    return fechas_mes


def _fecha_regla_en_mes(
    nombre_regla: str,
    ajuste: str | None,
    anio: int,
    mes: int,
) -> date:
    """Devuelve la fecha de una regla en (año, mes) reutilizando la caché mensual."""
    clave_regla = (nombre_regla, ajuste)
    if clave_regla in _INDICE_REGLAS:
        return _fechas_reglas_mes(anio, mes, _clave_feriados_mes(anio))[clave_regla]
    if nombre_regla in _CONJUNTO_REGLAS_POR_NOMBRE:
        from app.services.dashboard_service import get_date_by_rule

        return get_date_by_rule(nombre_regla, mes, anio)
    from app.services.dias_habiles_service import calcular_fecha_cobro_sync

    return calcular_fecha_cobro_sync(int(nombre_regla), mes, anio, direccion=ajuste)


def _fecha_mas_cercana(
    nombre_regla: str,
    ajuste: str | None,
    fecha: date,
) -> date:
    """Fecha más cercana de la regla en el mes anterior, el mismo o el siguiente."""
    candidatas = [
        _fecha_regla_en_mes(nombre_regla, ajuste, *_sumar_meses(fecha.year, fecha.month, desp))
        for desp in (-1, 0, 1)
    ]
    return min(candidatas, key=lambda candidata: abs((candidata - fecha).days))


def _diferencia_con_regla(
    nombre_regla: str,
    ajuste: str | None,
    fecha: date,
) -> int:
    """Diferencia en días entre `fecha` y la fecha más cercana de la regla."""
    cercana = _fecha_mas_cercana(nombre_regla, ajuste, fecha)
    return (fecha - cercana).days


def _redondear_centavos(valor: Decimal) -> Decimal:
    """Redondea un Decimal a centavos con ROUND_HALF_UP."""
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _mediana_decimal(valores: Sequence[Decimal]) -> Decimal:
    """Calcula la mediana exacta en Decimal de una secuencia no vacía."""
    ordenados = sorted(valores)
    cantidad = len(ordenados)
    mitad = cantidad // 2
    if cantidad % 2 == 1:
        return ordenados[mitad]
    return (ordenados[mitad - 1] + ordenados[mitad]) / Decimal("2")


def _normalizar_monto(monto: Decimal | int | str) -> Decimal:
    """Asegura que un monto quede expresado en Decimal."""
    if isinstance(monto, Decimal):
        return monto
    return Decimal(str(monto))


def aprender_regla(fechas: Sequence[date]) -> ReglaCobro | None:
    """
    Aprende la regla mensual que mejor explica `fechas` por menor suma de días de diferencia.
    Con menos de 2 fechas devuelve None. El orden de carga no afecta el resultado.
    """
    if len(fechas) < 2:
        return None

    ordenadas = sorted(fechas)
    meses_necesarios: set[tuple[int, int]] = set()
    for fecha in ordenadas:
        for desplazamiento in (-1, 0, 1):
            meses_necesarios.add(_sumar_meses(fecha.year, fecha.month, desplazamiento))

    tablas_por_mes: dict[tuple[int, int], dict[tuple[str, str | None], date]] = {
        (anio, mes): _fechas_reglas_mes(anio, mes, _clave_feriados_mes(anio))
        for anio, mes in meses_necesarios
    }
    meses_de_fecha: list[tuple[date, tuple[tuple[int, int], ...]]] = [
        (
            fecha,
            tuple(_sumar_meses(fecha.year, fecha.month, desp) for desp in (-1, 0, 1)),
        )
        for fecha in ordenadas
    ]

    mejor_error: int | None = None
    mejor_regla: tuple[str, str | None] = REGLAS_COBRO[0]
    mejores_diferencias: list[int] = []

    for clave_regla in REGLAS_COBRO:
        diferencias: list[int] = []
        error_total = 0
        for fecha, trio_meses in meses_de_fecha:
            mejor_dif_fecha: int | None = None
            mejor_abs_fecha: int | None = None
            for clave_mes in trio_meses:
                fecha_regla = tablas_por_mes[clave_mes][clave_regla]
                dif = (fecha - fecha_regla).days
                abs_dif = abs(dif)
                if mejor_abs_fecha is None or abs_dif < mejor_abs_fecha:
                    mejor_abs_fecha = abs_dif
                    mejor_dif_fecha = dif
            diferencias.append(mejor_dif_fecha if mejor_dif_fecha is not None else 0)
            error_total += mejor_abs_fecha if mejor_abs_fecha is not None else 0
            if mejor_error is not None and error_total >= mejor_error:
                break
        else:
            if mejor_error is None or error_total < mejor_error:
                mejor_error = error_total
                mejor_regla = clave_regla
                mejores_diferencias = diferencias

    antes = min(0, min(mejores_diferencias))
    despues = max(0, max(mejores_diferencias))
    return ReglaCobro(
        regla=mejor_regla[0],
        ajuste=mejor_regla[1],
        antes=antes,
        despues=despues,
        cantidad=len(ordenadas),
    )


def fechas_de_regla(regla: ReglaCobro, desde: date, hasta: date) -> list[date]:
    """Devuelve las fechas ordenadas y sin repetir de `regla` entre `desde` y `hasta`."""
    if desde > hasta:
        return []

    anio_actual, mes_actual = _sumar_meses(desde.year, desde.month, -1)
    limite = _sumar_meses(hasta.year, hasta.month, 1)
    encontradas: set[date] = set()

    while (anio_actual, mes_actual) <= limite:
        fecha_candidata = _fecha_regla_en_mes(
            regla.regla,
            regla.ajuste,
            anio_actual,
            mes_actual,
        )
        if desde <= fecha_candidata <= hasta:
            encontradas.add(fecha_candidata)
        anio_actual, mes_actual = _sumar_meses(anio_actual, mes_actual, 1)

    return sorted(encontradas)


def historia_util(fechas: Sequence[date]) -> list[date]:
    """
    Toma los últimos 24 cobros ordenados por fecha y descarta lo anterior cada vez que
    3 cobros seguidos caen fuera del margen aprendido con los previos (+/- 1 día).
    """
    if not fechas:
        return []

    ventana = sorted(fechas)[-MAX_COBROS_HISTORIA:]
    inicio = 0

    for fin_trio in range(6, len(ventana) + 1):
        previas = ventana[inicio : fin_trio - 3]
        if len(previas) < 3:
            continue
        regla_previa = aprender_regla(previas)
        if regla_previa is None:
            continue
        trio = ventana[fin_trio - 3 : fin_trio]
        limite_inferior = regla_previa.antes - 1
        limite_superior = regla_previa.despues + 1
        todos_afuera = True
        for fecha in trio:
            diferencia = _diferencia_con_regla(regla_previa.regla, regla_previa.ajuste, fecha)
            if limite_inferior <= diferencia <= limite_superior:
                todos_afuera = False
                break
        if todos_afuera:
            inicio = fin_trio - 3

    return ventana[inicio:]


def separar_por_fecha(
    cobros: Sequence[tuple[date, Decimal]],
) -> list[list[tuple[date, Decimal]]]:
    """
    Separa cobros en 1 a 3 grupos mensuales por los huecos más grandes del mes en círculo.

    No se usa `_procesar_grupo_dias` de `cobros_esperados_service`: devuelve días sueltos en
    vez de grupos de cobros, exige 3 meses y solo parte cuando al menos la mitad de los meses
    tiene 2 cobros. Con 4 o más cobros por mes, o si no se pueden armar grupos de al menos
    2 cobros cada uno, devuelve lista vacía.
    """
    if len(cobros) < 2:
        return []

    ordenados = sorted(
        [(fecha, _normalizar_monto(monto)) for fecha, monto in cobros],
        key=lambda item: (item[0], item[1]),
    )
    dias_cubiertos = (ordenados[-1][0] - ordenados[0][0]).days
    meses = max(1, round(dias_cubiertos / 30.4))
    turnos_por_mes = round((len(ordenados) - 1) / meses)

    if not (1 <= turnos_por_mes <= 3):
        return []
    if turnos_por_mes == 1:
        return [ordenados]

    dias_unicos = sorted({fecha.day for fecha, _ in ordenados})
    if len(dias_unicos) < turnos_por_mes:
        return []

    total_dias = len(dias_unicos)
    huecos = sorted(
        (
            (dias_unicos[(indice + 1) % total_dias] - dias_unicos[indice]) % 31,
            dias_unicos[indice],
        )
        for indice in range(total_dias)
    )
    cortes = sorted(dia_corte for _, dia_corte in huecos[-turnos_por_mes:])

    grupos_por_corte: dict[int, list[tuple[date, Decimal]]] = {}
    for fecha, monto in ordenados:
        corte_elegido = next((corte for corte in cortes if fecha.day <= corte), cortes[0])
        grupos_por_corte.setdefault(corte_elegido, []).append((fecha, monto))

    grupos = [grupos_por_corte[corte] for corte in cortes if corte in grupos_por_corte]
    if len(grupos) != turnos_por_mes or any(len(grupo) < 2 for grupo in grupos):
        return []
    return grupos


def _un_cobro_por_mes(cobros: list[tuple[date, Decimal]]) -> list[tuple[date, Decimal]]:
    """
    Si cobra una vez por mes pero algún mes entró en partes o se anotó dos veces, junta lo que cayó
    a 7 días o menos. Con otra forma de cobro devuelve la lista como está.
    """
    juntos: list[list[tuple[date, Decimal]]] = []
    for cobro in cobros:
        if juntos and (cobro[0] - juntos[-1][0][0]).days <= TOLERANCIA_ATRASO_DIAS:
            juntos[-1].append(cobro)
        else:
            juntos.append([cobro])
    sueltos = sum(1 for g in juntos if len(g) == 1)
    saltos = [(b[0][0] - a[0][0]).days for a, b in zip(juntos, juntos[1:])]
    if len(juntos) < 3 or sueltos * 3 < len(juntos) * 2 or min(saltos) < SALTO_MINIMO_MENSUAL:
        return cobros
    return [(g[0][0], sum((m for _, m in g), Decimal("0"))) for g in juntos]


def _mayor_sin_raro(montos: Sequence[Decimal]) -> Decimal:
    """El mayor de los últimos 3; si uno solo se escapa de lo común de los últimos 6, no cuenta."""
    ultimos = list(montos[-6:])
    if len(ultimos) >= 4:
        comun = _mediana_decimal(ultimos)
        normales = [m for m in ultimos if comun * MES_RARO_BAJO <= m <= comun * MES_RARO_ALTO]
        if len(normales) == len(ultimos) - 1:
            ultimos = normales
    return max(ultimos[-3:])


def _techo_por_bloques(
    recientes: Sequence[tuple[date, Decimal]],
    hoy: date,
    hasta: date,
) -> Decimal:
    """Estima el techo con el máximo de hasta 6 bloques enteros de 30 días hacia atrás."""
    primera_fecha = recientes[0][0]
    cantidad_bloques = min(MAX_BLOQUES_TECHO, max(1, (hoy - primera_fecha).days // DIAS_BLOQUE))
    totales_bloques: list[Decimal] = []

    for indice_bloque in range(cantidad_bloques):
        inicio_bloque = hoy - timedelta(days=DIAS_BLOQUE * (indice_bloque + 1))
        fin_bloque = hoy - timedelta(days=DIAS_BLOQUE * indice_bloque)
        total_bloque = sum(
            (monto for fecha, monto in recientes if inicio_bloque < fecha <= fin_bloque),
            Decimal("0"),
        )
        totales_bloques.append(total_bloque)

    mayor_bloque = max(totales_bloques)
    dias_restantes = Decimal((hasta - hoy).days)
    techo = mayor_bloque * dias_restantes / Decimal(DIAS_BLOQUE)
    return _redondear_centavos(max(Decimal("0"), techo))


def _techo_por_paso_fijo(
    recientes: Sequence[tuple[date, Decimal]],
    hoy: date,
    hasta: date,
) -> tuple[str, Decimal]:
    """
    Detecta cobros cada 7 o 14 días. Devuelve ("vigente", techo), ("vencido", 0) si
    pasaron más de paso + 7 días del último (cae a bloques) o ("no", 0).
    """
    if len(recientes) < 4:
        return "no", CERO

    fechas = [fecha for fecha, _ in recientes]
    saltos = [
        (fechas[indice + 1] - fechas[indice]).days
        for indice in range(len(fechas) - 1)
    ]
    mediana_saltos = median(saltos)
    if mediana_saltos not in (7, 14):
        return "no", CERO

    desvio_mediano = median([abs(salto - mediana_saltos) for salto in saltos])
    saltos_en_margen = sum(1 for salto in saltos if abs(salto - mediana_saltos) <= 1)
    if desvio_mediano > 1 or saltos_en_margen * 5 < len(saltos) * 4:
        return "no", CERO

    paso = int(mediana_saltos)
    ultima_fecha = fechas[-1]
    if (hoy - ultima_fecha).days > paso + TOLERANCIA_ATRASO_DIAS:
        return "vencido", CERO

    monto_techo = max(monto for _, monto in recientes[-3:])
    total = Decimal("0")
    fecha_turno = ultima_fecha + timedelta(days=paso)
    while fecha_turno <= hasta:
        total += monto_techo
        fecha_turno += timedelta(days=paso)
    return "vigente", _redondear_centavos(max(Decimal("0"), total))


def _techo_por_mes(
    recientes: Sequence[tuple[date, Decimal]],
    hoy: date,
    hasta: date,
) -> tuple[bool, Decimal]:
    """Calcula el techo mensual por turnos si cada grupo tiene margen y saltos válidos."""
    grupos = separar_por_fecha(recientes)
    if not grupos:
        return False, CERO

    reglas_grupos: list[tuple[list[tuple[date, Decimal]], ReglaCobro]] = []
    for grupo in grupos:
        recorte_grupo = grupo[-6:]
        fechas_grupo = [fecha for fecha, _ in recorte_grupo]
        regla = aprender_regla(fechas_grupo)
        if regla is None or (regla.despues - regla.antes) > MARGEN_MAXIMO_MENSUAL:
            return False, CERO
        saltos_grupo = [
            (fechas_grupo[indice + 1] - fechas_grupo[indice]).days
            for indice in range(len(fechas_grupo) - 1)
        ]
        if max(saltos_grupo) > SALTO_MAXIMO_MENSUAL or min(saltos_grupo) < SALTO_MINIMO_MENSUAL:
            return False, CERO
        reglas_grupos.append((grupo, regla))

    anio_inicio, mes_inicio = _sumar_meses(hoy.year, hoy.month, -1)
    limite_mes = _sumar_meses(hasta.year, hasta.month, 1)
    total = Decimal("0")

    for grupo, regla in reglas_grupos:
        monto_techo = _mayor_sin_raro([monto for _, monto in grupo])
        ultima_fecha = grupo[-1][0]
        turno_ultimo = _fecha_mas_cercana(regla.regla, regla.ajuste, ultima_fecha)

        anio_actual, mes_actual = anio_inicio, mes_inicio
        fechas_vistas: set[date] = set()
        while (anio_actual, mes_actual) <= limite_mes:
            fecha_esperada = _fecha_regla_en_mes(
                regla.regla,
                regla.ajuste,
                anio_actual,
                mes_actual,
            )
            anio_actual, mes_actual = _sumar_meses(anio_actual, mes_actual, 1)
            if fecha_esperada in fechas_vistas:
                continue
            fechas_vistas.add(fecha_esperada)
            if fecha_esperada <= turno_ultimo:
                continue
            vencimiento_espera = fecha_esperada + timedelta(
                days=max(regla.despues, 0) + TOLERANCIA_ATRASO_DIAS
            )
            if hoy > vencimiento_espera:
                break
            if fecha_esperada <= hasta:
                total += monto_techo

    return True, _redondear_centavos(max(Decimal("0"), total))


def techo_de_fuente(
    cobros: Sequence[tuple[date, Decimal]],
    hoy: date,
    hasta: date,
) -> Decimal:
    """
    Calcula lo máximo que suele entrar de una fuente entre mañana y `hasta`.
    Ignora cobros posteriores a `hoy`, devuelve 0 si `hasta <= hoy` o sin cobros en los
    últimos 50 días, y nunca devuelve un monto negativo.
    """
    if hasta <= hoy:
        return CERO

    pasados = sorted(
        [(fecha, _normalizar_monto(monto)) for fecha, monto in cobros if fecha <= hoy],
        key=lambda item: (item[0], item[1]),
    )
    if not pasados:
        return CERO
    if (hoy - pasados[-1][0]).days > DIAS_CORTE_INACTIVIDAD:
        return CERO

    limite_ventana = hoy - timedelta(days=DIAS_VENTANA_TECHO)
    recientes = [item for item in pasados if item[0] >= limite_ventana]
    for indice in range(len(recientes) - 1, 0, -1):
        if (recientes[indice][0] - recientes[indice - 1][0]).days > DIAS_CORTE_INACTIVIDAD:
            recientes = recientes[indice:]
            break

    recientes = _un_cobro_por_mes(recientes)
    if len(recientes) == 1:
        return _techo_por_bloques(recientes, hoy, hasta)

    estado_paso, techo_paso = _techo_por_paso_fijo(recientes, hoy, hasta)
    if estado_paso == "vigente":
        return techo_paso
    if estado_paso == "vencido":
        return _techo_por_bloques(recientes, hoy, hasta)

    es_mensual, techo_mensual = _techo_por_mes(recientes, hoy, hasta)
    if es_mensual:
        return techo_mensual

    return _techo_por_bloques(recientes, hoy, hasta)


def lo_mas_bajo(totales: Sequence[Decimal]) -> Decimal:
    """Monto prudente de quien cobra variable: promedio de los 3 meses más bajos de los últimos 12
    o, con menos de 4 meses, el más bajo."""
    ultimos_doce = sorted(totales[-12:])
    if len(ultimos_doce) < 4:
        return _redondear_centavos(ultimos_doce[0])
    return _redondear_centavos(sum(ultimos_doce[:3], Decimal("0")) / Decimal("3"))


def _es_parejo(montos: Sequence[Decimal]) -> bool:
    """Los montos varían 0,10 o menos (desvío poblacional sobre promedio)."""
    from app.services.ingreso_habitual_service import calcular_estadisticas_serie

    promedio, _, coeficiente_variacion = calcular_estadisticas_serie(list(montos))
    return promedio > Decimal("0") and coeficiente_variacion <= CV_MAXIMO_PAREJO


def _cambio_de_nivel(serie: Sequence[Decimal]) -> bool:
    """
    Aumento grande (o baja): tres meses parejos y después dos parecidos entre sí. Con uno solo no
    alcanza, porque puede ser un bono. El doble o más no cuenta: suele ser un error de carga.
    """
    if len(serie) < 5:
        return False
    antes, ahora = serie[-5:-2], serie[-2:]
    return _es_parejo(antes) and _es_parejo(ahora) and max(ahora) < min(antes) * 2


def lo_que_suele_cobrar(totales: Sequence[Decimal]) -> tuple[Decimal, str] | None:
    """
    Estima el monto habitual y tipo ("parejo" | "variable") a partir de totales de meses
    cerrados ordenados del más viejo al más nuevo. Con lista vacía devuelve None.
    """
    if not totales:
        return None

    serie = [_normalizar_monto(valor) for valor in totales]
    if _cambio_de_nivel(serie):
        return _redondear_centavos(serie[-1]), "parejo"

    ventana = list(serie[-6:])
    if len(ventana) >= 4:
        mediana = _mediana_decimal(ventana)
        limite_bajo = mediana * MES_RARO_BAJO
        limite_alto = mediana * MES_RARO_ALTO
        indices_raros = [
            indice
            for indice, valor in enumerate(ventana)
            if valor < limite_bajo or valor > limite_alto
        ]
        if len(indices_raros) == 1:
            indice_raro = indices_raros[0]
            ventana = [valor for indice, valor in enumerate(ventana) if indice != indice_raro]

    if len(ventana) >= 3 and _es_parejo(ventana[-3:]):
        return _redondear_centavos(ventana[-1]), "parejo"

    return lo_mas_bajo(serie), "variable"


def con_el_cobro_de_este_mes(
    totales: Sequence[Decimal], estimado: Decimal, actual: Decimal
) -> tuple[Decimal, str]:
    """
    Lo que suele cobrar alguien parejo que ya cobró este mes. Si el cobro se parece a lo estimado
    (entre la mitad y una vez y media) vale ese, así un aumento se nota enseguida. Si no, se mira
    como un mes más: un error de carga se descarta y quien cobra distinto cada mes es variable.
    """
    if estimado * MES_RARO_BAJO <= actual <= estimado * MES_RARO_ALTO:
        return _redondear_centavos(actual), "parejo"
    return lo_que_suele_cobrar([*totales, actual]) or (_redondear_centavos(actual), "variable")


def proxima_fecha_aguinaldo(fechas: list[date], hoy: date) -> date:
    """
    Devuelve la próxima fecha esperada de aguinaldo a partir de las fechas ya cobradas.
    Si el último aguinaldo del segundo semestre cayó en enero (es el de diciembre anterior),
    usa el 18/12. `aguinaldo_pendiente` no la usa porque tiene su propia ventana y tolerancia.
    """
    pasadas = [fecha for fecha in fechas if fecha <= hoy]

    def _fecha_semestre_1(anio: int) -> date:
        sem_1 = [fecha for fecha in pasadas if fecha.month in (5, 6, 7)]
        if sem_1:
            ultimo = max(sem_1)
            return date(anio, ultimo.month, ultimo.day)
        return date(anio, 6, 30)

    def _fecha_semestre_2(anio: int) -> date:
        sem_2 = [fecha for fecha in pasadas if fecha.month in (11, 12, 1)]
        if sem_2:
            ultimo = max(sem_2)
            if ultimo.month != 1:
                return date(anio, ultimo.month, ultimo.day)
        return date(anio, 12, 18)

    if hoy.month <= 6:
        candidata = _fecha_semestre_1(hoy.year)
        if candidata >= hoy:
            return candidata

    candidata_2 = _fecha_semestre_2(hoy.year)
    if candidata_2 >= hoy:
        return candidata_2
    return _fecha_semestre_1(hoy.year + 1)
