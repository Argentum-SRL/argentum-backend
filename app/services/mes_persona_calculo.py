"""Cálculo puro de comienzos de mes cuando la persona sigue al cobro (S3).

No lee la base de datos ni el reloj del sistema: recibe fechas, filas y cobros ya armados.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable, Sequence

from app.services.cobros_aprender_service import ParFuente
from app.services.dashboard_service import MIN_DIAS_MES

DIAS_MARGEN_TURNO = 7
DIAS_VENTANA_MITAD = 62
_MAX_ITERACIONES = 500
_CERO = Decimal("0")


@dataclass(frozen=True)
class Turno:
    """Ventana esperada de un cobro que puede arrancar el mes."""

    esperada: date
    desde: date
    hasta: date


@dataclass(frozen=True)
class EsperaTurno:
    """Cambio de espera de un turno según respuesta (hasta=None: ese mes no se espera más)."""

    fecha: date
    hasta: date | None


@dataclass(frozen=True)
class Inicio:
    """Comienzo de mes calculado con su origen ('cobro', 'siempre' o 'persona')."""

    fecha: date
    origen: str


@dataclass(frozen=True)
class FilaEscrita:
    """Resumen de una fila ya guardada en inicios_mes para evaluar correcciones."""

    fecha: date
    origen: str
    movimiento_valido: bool = False
    par: ParFuente | None = None
    moneda: str | None = None
    es_ultima: bool = False


@dataclass(frozen=True)
class Arranque:
    """Datos del cobro habitual elegido para arrancar el mes."""

    moneda: str
    pares: frozenset[ParFuente]
    mitad: Decimal | None
    cobros: tuple[tuple[date, Decimal], ...]
    turnos: Callable[[date, date], list[Turno]]
    otros: Callable[[date, date], list[date]]
    # Día del mes de ese cobro (tipo, valor, ajuste); None si todavía no se sabe.
    dia: tuple[str, str, str | None] | None = None
    dia_aprendido: bool = False
    # Ids de ese cobro y sus partes, como texto
    ids: frozenset[str] = frozenset()

    def monto_en(self, fecha: date) -> Decimal:
        """Total cobrado ese día en los pares del arranque."""
        for fc, monto in self.cobros:
            if fc == fecha:
                return monto
        return _CERO

    def umbral_para(self, fecha: date) -> Decimal:
        """Monto mínimo para arrancar el mes en `fecha`."""
        return umbral_de_mitad(self.mitad, self.cobros, fecha)


def umbral_de_mitad(
    mitad: Decimal | None,
    cobros: Sequence[tuple[date, Decimal]],
    fecha: date,
) -> Decimal:
    """Mitad fija del típico o mitad del mayor cobro en los 62 días anteriores (o 0)."""
    if mitad is not None:
        return mitad
    desde = fecha - timedelta(days=DIAS_VENTANA_MITAD)
    anteriores = [monto for fc, monto in cobros if desde <= fc < fecha]
    if not anteriores:
        return _CERO
    return max(anteriores) / Decimal("2")


def armar_turno(esperada: date, antes: int, despues: int) -> Turno:
    """Arma el turno ampliando 7 días a cada lado del margen."""
    desde = esperada + timedelta(days=min(antes, 0) - DIAS_MARGEN_TURNO)
    hasta = esperada + timedelta(days=max(despues, 0) + DIAS_MARGEN_TURNO)
    return Turno(esperada=esperada, desde=desde, hasta=hasta)


def _es_fila_escrita_valida(fila: FilaEscrita, arranque: Arranque | None) -> bool:
    """True si una fila ya escrita sigue valiendo sin mirar el turno ni otros cobros."""
    if fila.origen == "persona":
        return True
    if fila.origen != "cobro" or not fila.movimiento_valido:
        return False
    if not fila.es_ultima:
        # El mes cerrado no se mueve porque ahora arranque con otro cobro o cambie lo habitual.
        return True
    es_par = (
        arranque is not None
        and fila.moneda == arranque.moneda
        and fila.par in arranque.pares
    )
    if arranque is not None and not es_par:
        return False
    if es_par:
        return arranque.monto_en(fila.fecha) >= arranque.umbral_para(fila.fecha)
    return True


def _espera_de_turno(
    arranque: Arranque,
    turno: Turno,
    esperas: Sequence[EsperaTurno],
) -> EsperaTurno | None:
    """Devuelve la espera aplicable a `turno` (a 7 días o menos y no más cerca de otro)."""
    if not esperas:
        return None
    otros = arranque.otros(
        turno.esperada - timedelta(days=35),
        turno.esperada + timedelta(days=35),
    )
    candidatas: list[tuple[int, int, EsperaTurno]] = []
    for idx, esp in enumerate(esperas):
        dist = abs((esp.fecha - turno.esperada).days)
        if dist > DIAS_MARGEN_TURNO:
            continue
        if any(abs((otro - esp.fecha).days) < dist for otro in otros):
            continue
        candidatas.append((dist, -idx, esp))
    if not candidatas:
        return None
    return min(candidatas, key=lambda x: (x[0], x[1]))[2]


def _candidatos_de_arranque(
    arranque: Arranque,
    turno: Turno,
    min_fecha: date | None,
    hoy: date,
    hasta_orig: date | None = None,
) -> list[tuple[date, str]]:
    """Cobros de los pares dentro del turno, >= mitad y no más cerca de otro cobro."""
    otros = arranque.otros(
        turno.desde - timedelta(days=35),
        turno.hasta + timedelta(days=35),
    )
    turnos_propios: list[date] | None = None
    if hasta_orig is not None and turno.hasta > hasta_orig:
        turnos_propios = [
            t.esperada
            for t in arranque.turnos(
                turno.desde - timedelta(days=35),
                turno.hasta + timedelta(days=35),
            )
        ]

    salida: list[tuple[date, str]] = []
    for fecha_c, monto_c in arranque.cobros:
        if fecha_c > hoy:
            continue
        if min_fecha is not None and fecha_c < min_fecha:
            continue
        if not (turno.desde <= fecha_c <= turno.hasta):
            continue
        if monto_c < arranque.umbral_para(fecha_c):
            continue
        if (
            hasta_orig is not None
            and fecha_c > hasta_orig
            and turnos_propios
        ):
            dist_esp = min(abs((tp - fecha_c).days) for tp in turnos_propios)
        else:
            dist_esp = abs((turno.esperada - fecha_c).days)
        if any(abs((otro - fecha_c).days) < dist_esp for otro in otros):
            continue
        salida.append((fecha_c, "cobro"))
    return salida


def _elegir_candidato(candidatos: Sequence[tuple[date, str]]) -> Inicio:
    """Elige el primer candidato por fecha; ante empate prioriza 'persona'."""
    fecha, origen = min(
        candidatos,
        key=lambda item: (item[0], 0 if item[1] == "persona" else 1),
    )
    return Inicio(fecha=fecha, origen=origen)


def calcular_inicios(
    base: date,
    escritas: Sequence[FilaEscrita],
    arranque: Arranque | None,
    siguiente: Callable[[date], date],
    hoy: date,
    esperas: Sequence[EsperaTurno] = (),
) -> list[Inicio]:
    """Calcula la secuencia de comienzos de mes posteriores a `base` hasta `hoy`."""
    resultado: list[Inicio] = []
    ultimo = base

    for _ in range(_MAX_ITERACIONES):
        min_fecha = ultimo + timedelta(days=MIN_DIAS_MES)
        fecha_siempre = siguiente(min_fecha)

        turno: Turno | None = None
        espera_turno: EsperaTurno | None = None
        hasta_orig: date | None = None
        if arranque is not None:
            lista_t = arranque.turnos(
                ultimo - timedelta(days=35),
                fecha_siempre + timedelta(days=45),
            )
            # El primer cobro que toca después del último comienzo, esté donde esté el día de siempre.
            validos_t = [t for t in lista_t if t.esperada >= min_fecha]
            if validos_t:
                turno = min(validos_t, key=lambda t: t.esperada)
                espera_turno = _espera_de_turno(arranque, turno, esperas)
                if espera_turno is not None and espera_turno.hasta is not None:
                    hasta_orig = turno.hasta
                    turno = Turno(
                        esperada=turno.esperada,
                        desde=turno.desde,
                        hasta=max(turno.hasta, espera_turno.hasta),
                    )

        candidatos: list[tuple[date, str]] = []
        if arranque is not None and turno is not None:
            candidatos.extend(
                _candidatos_de_arranque(
                    arranque, turno, min_fecha, hoy, hasta_orig=hasta_orig
                )
            )

        siempre_sig = siguiente(fecha_siempre + timedelta(days=MIN_DIAS_MES))
        for fila in escritas:
            if not (min_fecha <= fila.fecha < siempre_sig and fila.fecha <= hoy):
                continue
            if any(
                min_fecha <= otra.fecha <= fila.fecha - timedelta(days=MIN_DIAS_MES)
                for otra in escritas
            ):
                # Hay otro comienzo guardado en el medio: no se saltea ese mes.
                continue
            if _es_fila_escrita_valida(fila, arranque):
                origen = "persona" if fila.origen == "persona" else "cobro"
                if not fila.es_ultima:
                    candidatos = [(fila.fecha, origen)]
                    break
                candidatos.append((fila.fecha, origen))

        if candidatos:
            elegido = _elegir_candidato(candidatos)
            resultado.append(elegido)
            ultimo = elegido.fecha
            continue

        if espera_turno is not None and espera_turno.hasta is None:
            limite = fecha_siempre - timedelta(days=1)
        elif turno is not None:
            limite = turno.hasta
        else:
            limite = fecha_siempre - timedelta(days=1)

        ya_siempre = any(
            fila.origen == "siempre" and fila.fecha == fecha_siempre
            for fila in escritas
        )
        if fecha_siempre <= hoy and (hoy > limite or ya_siempre):
            resultado.append(Inicio(fecha=fecha_siempre, origen="siempre"))
            ultimo = fecha_siempre
            continue
        break

    return resultado


def calcular_primera_fila(
    primera: FilaEscrita,
    arranque: Arranque | None,
    siguiente: Callable[[date], date],
    ciclo_de_siempre: Callable[[date], tuple[date, date]],
    hoy: date,
    esperas: Sequence[EsperaTurno] = (),
) -> Inicio:
    """Recalcula la primera fila cuando no hay una base anterior."""
    if primera.origen == "persona":
        return Inicio(fecha=primera.fecha, origen="persona")

    if not primera.es_ultima and primera.fecha <= hoy and _es_fila_escrita_valida(primera, arranque):
        return Inicio(fecha=primera.fecha, origen="cobro")

    candidatos: list[tuple[date, str]] = []
    if arranque is not None:
        lista_t = arranque.turnos(
            primera.fecha - timedelta(days=45),
            primera.fecha + timedelta(days=45),
        )
        if lista_t:
            turno = min(
                lista_t,
                key=lambda t: (abs((t.esperada - primera.fecha).days), t.esperada),
            )
            espera_turno = _espera_de_turno(arranque, turno, esperas)
            hasta_orig: date | None = None
            if espera_turno is not None and espera_turno.hasta is not None:
                hasta_orig = turno.hasta
                turno = Turno(
                    esperada=turno.esperada,
                    desde=turno.desde,
                    hasta=max(turno.hasta, espera_turno.hasta),
                )
            candidatos.extend(
                _candidatos_de_arranque(
                    arranque, turno, None, hoy, hasta_orig=hasta_orig
                )
            )

    if primera.fecha <= hoy and _es_fila_escrita_valida(primera, arranque):
        candidatos.append((primera.fecha, "cobro"))

    if candidatos:
        return _elegir_candidato(candidatos)

    if primera.origen == "siempre":
        return Inicio(fecha=primera.fecha, origen="siempre")

    ini_ant, _ = ciclo_de_siempre(primera.fecha)
    ini_sig = siguiente(ini_ant + timedelta(days=MIN_DIAS_MES))
    fijas = [f for f in (ini_ant, ini_sig) if f <= hoy]
    if fijas:
        elegida = min(fijas, key=lambda f: (abs((f - primera.fecha).days), f))
    else:
        elegida = ciclo_de_siempre(hoy)[0]
    return Inicio(fecha=elegida, origen="siempre")


def inicios_reactivacion(
    ultima_fecha: date,
    arranque: Arranque | None,
    siguiente: Callable[[date], date],
    hoy: date,
    esperas: Sequence[EsperaTurno] = (),
    siguiente_viejo: Callable[[date], date] | None = None,
) -> list[Inicio]:
    """Arma las filas al reactivar 'cobro': meses intermedios y el actual.

    Con `siguiente_viejo` usa el día anterior y origen 'persona' en los meses intermedios
    para que no se muevan en revisiones futuras; sin él se comporta igual que hoy.
    """
    calculados = calcular_inicios(
        ultima_fecha, (), arranque, siguiente, hoy, esperas=esperas
    )
    if not calculados:
        return []
    nueva = calculados[-1]
    salida: list[Inicio] = []
    tope = nueva.fecha - timedelta(days=MIN_DIAS_MES)
    sig_intermedios = siguiente_viejo if siguiente_viejo is not None else siguiente
    origen_intermedios = "persona" if siguiente_viejo is not None else "siempre"
    cursor = ultima_fecha
    fecha_s = sig_intermedios(cursor + timedelta(days=MIN_DIAS_MES))
    while fecha_s <= tope:
        salida.append(Inicio(fecha=fecha_s, origen=origen_intermedios))
        cursor = fecha_s
        fecha_s = sig_intermedios(cursor + timedelta(days=MIN_DIAS_MES))
    salida.append(nueva)
    return salida
