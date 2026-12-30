"""El cobro que abre el mes que viene no cuenta en el fin de mes de este (S7).

Solo para quien eligió que su mes arranque cuando cobra: el fin de su mes sale del día guardado y
el próximo cobro, del día que la app aprende, así que ese cobro puede caer un día antes del fin.
Solo lectura.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Sequence

from sqlalchemy.orm import Session

from app.models.usuario import Usuario
from app.services.cobros_aprendidos_service import _mayor_sin_raro
from app.services.cobros_persona_datos_service import DatosIngresos, cargar_ingresos_800
from app.services.dashboard_service import (
    MIN_DIAS_MES,
    esperando_cobro,
    get_ciclo_fechas,
    sigue_al_cobro,
    siguiente_de_siempre,
)
from app.services.mes_persona_calculo import DIAS_MARGEN_TURNO, Arranque
from app.services.mes_persona_service import _construir_arranque
from app.utils.fecha import hoy_argentina

_DIAS_SERIE = 210


@dataclass(frozen=True)
class CobroQueAbre:
    """El cobro que arranca el mes: cuándo abre el que viene y qué días entró hasta ahora."""

    arranque: Arranque
    toca: date
    fin: date
    # Días en que entró ese cobro (con sus partes): no pueden volver a entrar en este mes.
    dias: frozenset[date]
    # Lo más que suele entrar de una vez, si el de este mes todavía no entró; si ya entró, 0.
    falta: Decimal

    def _mas_cerca_de_otro(self, fecha: date, propia: date) -> bool:
        otros = self.arranque.otros(fecha - timedelta(days=35), fecha + timedelta(days=35))
        return any(abs((o - fecha).days) < abs((propia - fecha).days) for o in otros)

    def es_del_mes_que_viene(self, cobro: Any) -> bool:
        """True si el cobro esperado (o una de sus partes) es el que abre el mes que viene."""
        if cobro.par not in self.arranque.pares or cobro.fecha > self.fin:
            return False
        if cobro.cobro_id is not None and cobro.cobro_id not in self.arranque.ids:
            return False
        if (self.toca - cobro.fecha).days > DIAS_MARGEN_TURNO:
            return False
        return not self._mas_cerca_de_otro(cobro.fecha, self.toca)


def cobro_que_abre(
    db: Session,
    usuario: Usuario,
    moneda: str,
    hoy: date,
    fin: date,
    pendientes: Sequence[Any] = (),
) -> CobroQueAbre | None:
    """Arma el cobro que abre el mes que viene; None con mes fijo o si arranca con otra moneda."""
    if not sigue_al_cobro(usuario):
        return None
    datos_ing = cargar_ingresos_800(db, usuario.id, hoy)
    arranque = _construir_arranque(db, usuario, hoy, datos_ing, guardar=False)
    if arranque is None or arranque.moneda != moneda:
        return None

    inicio, fin_real = get_ciclo_fechas(usuario, hoy)
    espera = esperando_cobro(usuario) and fin_real == hoy_argentina()
    base = inicio
    if espera:
        # El que se espera abre este mes: el que sigue es el que no cuenta.
        esperado = _primer_turno(arranque, inicio + timedelta(days=MIN_DIAS_MES))
        base = _ultimo_de_siempre(usuario, inicio, fin_real)
        if esperado is not None:
            base = max(base, esperado)
    toca = _primer_turno(arranque, base + timedelta(days=MIN_DIAS_MES))
    if toca is None or (fin - toca).days > DIAS_MARGEN_TURNO:
        # Si el mes termina mucho después de ese cobro, es plata que entra antes del fin: se cuenta.
        return None

    if not arranque.pares:
        arranque = _con_el_cobro_mas_probable(arranque, toca, pendientes, datos_ing)
    abre = CobroQueAbre(arranque, toca, fin, frozenset(), Decimal("0"))
    turnos = arranque.turnos(hoy - timedelta(days=_DIAS_SERIE), hoy + timedelta(days=35))
    por_turno: dict[date, Decimal] = {}
    dias: set[date] = set()
    for fecha, monto in arranque.cobros:
        propios = [t.esperada for t in turnos if t.desde <= fecha <= t.hasta]
        if not propios:
            continue
        propia = min(propios, key=lambda e: abs((e - fecha).days))
        if abre._mas_cerca_de_otro(fecha, propia):
            continue
        dias.add(fecha)
        por_turno[propia] = por_turno.get(propia, Decimal("0")) + monto
    ya_entro = not espera and any(
        d >= inicio - timedelta(days=DIAS_MARGEN_TURNO) for d in dias
    )
    falta = Decimal("0")
    if por_turno and not ya_entro:
        falta = _mayor_sin_raro([m for _, m in sorted(por_turno.items())])
    return CobroQueAbre(arranque, toca, fin, frozenset(dias), falta)


def _con_el_cobro_mas_probable(
    arranque: Arranque, toca: date, pendientes: Sequence[Any], datos_ing: DatosIngresos
) -> Arranque:
    """
    Contestó "No sé" y, tras un mes sin cobrar, la app dejó de reconocer cuál es su cobro: es el más
    grande de los que se esperan cerca del día en que arranca el mes que viene.
    """
    cerca = [
        p
        for p in pendientes
        if p.par is not None
        and (p.cobro_id is None or p.cobro_id in arranque.ids)
        and abs((p.fecha - toca).days) <= DIAS_MARGEN_TURNO
    ]
    if not cerca:
        return arranque
    par = max(cerca, key=lambda p: p.monto).par
    por_dia: dict[date, Decimal] = {}
    for fecha, monto, _ in datos_ing.meta_por_moneda_par.get(arranque.moneda, {}).get(par, ()):
        por_dia[fecha] = por_dia.get(fecha, Decimal("0")) + monto
    return replace(arranque, pares=frozenset({par}), cobros=tuple(sorted(por_dia.items())))


def _primer_turno(arranque: Arranque, desde: date) -> date | None:
    """Primer día en que toca ese cobro desde `desde`."""
    esperadas = [
        t.esperada
        for t in arranque.turnos(desde - timedelta(days=1), desde + timedelta(days=62))
        if t.esperada >= desde
    ]
    return min(esperadas) if esperadas else None


def _ultimo_de_siempre(usuario: Usuario, inicio: date, hoy: date) -> date:
    """Mientras espera: el último día de siempre que ya llegó."""
    actual = siguiente_de_siempre(usuario, inicio + timedelta(days=MIN_DIAS_MES))
    while True:
        proximo = siguiente_de_siempre(usuario, actual + timedelta(days=MIN_DIAS_MES))
        if proximo > hoy:
            return actual
        actual = proximo
