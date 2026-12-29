"""Aprendizaje y serialización de patrones de cobros por fuente y turno."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Sequence
from uuid import UUID

from app.services.cobros_aprendidos_service import (
    DIAS_CORTE_INACTIVIDAD,
    MARGEN_MAXIMO_MENSUAL,
    MAX_COBROS_HISTORIA,
    ReglaCobro,
    _fecha_regla_en_mes,
    _mayor_sin_raro,
    aprender_regla,
    historia_util,
    lo_mas_bajo,
    lo_que_suele_cobrar,
    separar_por_fecha,
)
from app.services.ingreso_habitual_service import PARECIDO_MINIMO_COBRO

ParFuente = tuple[str | None, str | None]
CobroSimple = tuple[date, Decimal]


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


def _centavos(valor: Decimal) -> Decimal:
    """Redondea a centavos con ROUND_HALF_UP."""
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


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
    """Construye la clave única de un patrón aprendido en patrones_persona."""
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
