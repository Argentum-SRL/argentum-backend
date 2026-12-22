"""
Plan para salir de las deudas (7.1 T8a). Solo lee: nunca paga ni cambia nada.

Dos partes, en este orden (Citizens Advice, StepChange: primero lo que trae más consecuencias):
1. Ponerte al día: lo atrasado. Primero bancos y billeteras (los informan al Banco Central), con
   más días primero; después las personas.
2. Lo que pongas de más por mes: a una sola deuda por vez. Dos caminos (simulacion.py): la más
   cara primero, que es con la que se paga menos, o la más chica primero, que cierra una antes.
Se compara contra seguir como hasta ahora: cuándo se termina y cuánto se ahorra. Todo sale de lo
anotado y de las tasas que ya tiene cada deuda (P2: nunca se pide una tasa) y se dice "estimado".

El monto propuesto es la mitad de lo que suele quedar por mes: ingreso habitual menos compromisos
y gasto variable (compromisos_service, P5), redondeado para abajo a dos cifras. Sin ese dato, no
se propone nada. Una moneda por vez, sin convertir (P8).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.deuda import Deuda
from app.models.usuario import Usuario
from app.services.compromisos_service import (
    calcular_compromisos_mensuales,
    calcular_gasto_variable_tipico,
)
from app.services.deudas.calculo import costo_descubierto_mensual, plan_de_deuda
from app.services.deudas.resumen import DeudaResumen, resumen_deudas
from app.services.deudas.simulacion import (
    CARA,
    CHICA,
    DeudaSim,
    Resultado,
    orden_de_ataque,
    simular,
)
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto
from app.utils.tasas import tna_a_mensual

CERO = Decimal("0.00")
_MESES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
    "octubre", "noviembre", "diciembre",
)
TITULOS = {CARA: "Primero la más cara", CHICA: "Primero la más chica"}
DETALLES = {
    CARA: "Así pagás menos intereses.",
    CHICA: "Así cerrás una antes, y eso ayuda a seguir.",
}


@dataclass(frozen=True)
class Atrasada:
    """Algo vencido: cuánto hay que pagar para quedar al día."""

    deuda_id: UUID
    nombre: str
    tipo: str
    monto: Decimal
    dias_atraso: int


@dataclass(frozen=True)
class PasoPlan:
    """Una deuda en el orden elegido, con el mes en que se termina."""

    deuda_id: UUID
    nombre: str
    tipo: str
    saldo: Decimal
    motivo: str
    termina: Optional[date]


@dataclass(frozen=True)
class Camino:
    """Un orden para pagar y cómo termina."""

    modo: str
    titulo: str
    detalle: str
    termina: Optional[date]
    ahorro: Optional[Decimal]
    meses_antes: Optional[int]
    texto: Optional[str]
    pasos: list[PasoPlan]


@dataclass(frozen=True)
class PlanSalida:
    """Lo atrasado, cómo venís y los caminos con lo que pongas de más."""

    moneda: str
    monedas: list[str]
    extra: Decimal
    extra_sugerido: Optional[Decimal]
    te_queda: Optional[Decimal]
    al_dia: list[Atrasada]
    total_al_dia: Decimal
    como_venis: Optional[str]
    caminos: list[Camino]
    es_estimado: bool


def _plata(valor: Decimal, moneda: str) -> str:
    return formatear_monto(valor, moneda, con_decimales=False)


def _mes_de(hoy: date, meses: int) -> date:
    return date(hoy.year, hoy.month, 1) + relativedelta(months=meses)


def mes_texto(dia: date) -> str:
    """"abril de 2027" (también lo usa el bot)."""
    return f"{_MESES[dia.month - 1]} de {dia.year}"


def _indice_mes(fecha: date, hoy: date) -> int:
    """Mes en que vence, contado desde este (lo atrasado cuenta en este)."""
    return max((fecha.year - hoy.year) * 12 + fecha.month - hoy.month, 0)


def _para_simular(res: DeudaResumen, deuda: Deuda, hoy: date) -> DeudaSim:
    """Lo que falta de una deuda en los términos de la simulación."""
    meses = tuple(_indice_mes(p.fecha, hoy) for p in res.pendientes)
    base = {"id": str(res.id), "tipo": res.tipo, "saldo": res.saldo}
    if res.tipo == "prestamo":
        plan = plan_de_deuda(deuda)
        tasa = tna_a_mensual(res.tna) if res.tna is not None else CERO
        pura = plan[0].capital + plan[0].interes if plan else CERO
        return DeudaSim(**base, tasa_mensual=tasa, cuota_pura=pura, meses=meses)
    if res.tipo == "adelanto_sueldo":
        costo = max((res.falta_pagar or CERO) - res.saldo, CERO)
        return DeudaSim(**base, meses=meses, costo_fijo=costo)
    if res.tipo == "descubierto":
        tasa = Decimal(str(res.tna or 0)) / 100 * 30 / 365
        return DeudaSim(**base, tasa_mensual=tasa)
    return DeudaSim(**base, meses=meses)


def _motivo(res: DeudaResumen) -> str:
    """Por qué está en ese lugar, en una línea."""
    if res.tipo == "descubierto":
        costo = costo_descubierto_mensual(res.saldo, res.tna)
        if costo:
            return f"Te cuesta unos {_plata(costo, res.moneda)} por mes mientras lo uses."
        return "Baja solo cuando entra plata."
    if res.tipo == "persona":
        return "No tiene intereses."
    intereses = max((res.falta_pagar or CERO) - res.saldo, CERO)
    if intereses <= CERO:
        return "No tiene intereses."
    aprox = " (estimado)" if res.es_estimado else ""
    return f"Todavía te faltan {_plata(intereses, res.moneda)} de intereses{aprox}."


def _atrasadas(debes: list[DeudaResumen]) -> list[Atrasada]:
    con_atraso = [r for r in debes if r.dias_atraso > 0]
    con_atraso.sort(key=lambda r: (r.tipo == "persona", -r.dias_atraso, r.nombre))
    return [
        Atrasada(
            deuda_id=r.id, nombre=r.nombre, tipo=r.tipo,
            monto=sum((p.monto for p in r.pendientes if p.atrasado), CERO),
            dias_atraso=r.dias_atraso,
        )
        for r in con_atraso
    ]


def _como_venis(base: Resultado, por_id: dict[str, DeudaResumen], hoy: date) -> str:
    """Cuándo termina sin poner nada de más."""
    solas = [por_id[i].nombre for i, mes in base.cierres.items() if mes is None]
    if not solas:
        return f"Como venís, terminás en {mes_texto(_mes_de(hoy, base.meses or 0))}."
    if len(solas) == 1:
        return f"Como venís, lo de {solas[0]} no baja solo."
    return f"Como venís, hay {len(solas)} deudas que no bajan solas."


def _camino(
    modo: str, sims: list[DeudaSim], por_id: dict[str, DeudaResumen], base: Resultado,
    extra: Decimal, moneda: str, hoy: date,
) -> Camino:
    con_extra = simular(sims, extra, modo) if extra > CERO else base
    termina = _mes_de(hoy, con_extra.meses) if con_extra.meses is not None else None
    ahorro = antes = None
    texto = None
    if extra > CERO:
        if termina is None:
            texto = "Con ese monto no se llega a terminar. Probá con uno más alto."
        else:
            texto = f"Terminás en {mes_texto(termina)}"
            if base.meses is not None:
                antes = max(base.meses - con_extra.meses, 0)
                ahorro = max(base.costo - con_extra.costo, CERO)
                if antes:
                    texto += f", {antes} {'mes' if antes == 1 else 'meses'} antes"
                if ahorro >= Decimal("1"):
                    texto += f", y te ahorrás unos {_plata(ahorro, moneda)} de intereses (estimado)"
            texto += "."
    pasos = []
    for d in orden_de_ataque(sims, modo):
        res, cierre = por_id[d.id], con_extra.cierres[d.id]
        pasos.append(PasoPlan(
            deuda_id=res.id, nombre=res.nombre, tipo=res.tipo, saldo=res.saldo,
            motivo=_motivo(res), termina=_mes_de(hoy, cierre) if cierre is not None else None,
        ))
    return Camino(
        modo=modo, titulo=TITULOS[modo], detalle=DETALLES[modo], termina=termina, ahorro=ahorro,
        meses_antes=antes, texto=texto, pasos=pasos,
    )


def redondeo_para_abajo(valor: Decimal) -> Decimal:
    """Dos cifras significativas, para abajo: 87.450 → 87.000; 12.990 → 12.000."""
    entero = int(valor)
    if entero < 100:
        return Decimal(entero)
    escala = 10 ** (len(str(entero)) - 2)
    return Decimal(entero // escala * escala)


def lo_que_suele_quedar(db: Session, usuario: Usuario, moneda: str, hoy: date) -> Optional[Decimal]:
    """Ingreso habitual menos compromisos y gasto variable de un mes; None sin ingreso habitual."""
    ingreso = obtener_ingreso_habitual(db, usuario, hoy=hoy, moneda=moneda).monto
    if ingreso is None or ingreso <= CERO:
        return None
    compromisos = calcular_compromisos_mensuales(db, usuario, hoy=hoy, moneda=moneda).total
    variable = calcular_gasto_variable_tipico(db, usuario, hoy=hoy, moneda=moneda)
    return Decimal(str(ingreso)) - compromisos - variable


def plan_para_salir(
    db: Session, usuario: Usuario, moneda: Optional[str] = None,
    extra: Optional[Decimal] = None, hoy: Optional[date] = None,
) -> PlanSalida:
    """El plan de una moneda (sin elegir, pesos si hay deudas en pesos). Sin extra, el sugerido."""
    hoy = hoy or hoy_argentina()
    resumen = resumen_deudas(db, usuario.id, hoy)
    con_saldo = [r for r in resumen.debes if r.saldo > CERO]
    monedas = sorted({r.moneda for r in con_saldo})
    elegida = moneda if moneda in monedas else (monedas[0] if monedas else moneda or "ARS")
    debes = [r for r in con_saldo if r.moneda == elegida]
    te_queda = lo_que_suele_quedar(db, usuario, elegida, hoy) if debes else None
    sugerido = None
    if te_queda is not None and te_queda > CERO:
        sugerido = redondeo_para_abajo(te_queda / 2) or None
    monto = extra if extra is not None else (sugerido or CERO)

    deudas = {
        d.id: d for d in db.execute(
            select(Deuda).where(Deuda.usuario_id == usuario.id, Deuda.id.in_([r.id for r in debes]))
        ).scalars()
    }
    por_id = {str(r.id): r for r in debes}
    sims = [_para_simular(r, deudas[r.id], hoy) for r in debes]
    base = simular(sims)
    caminos: list[Camino] = []
    if orden_de_ataque(sims, CARA):
        caminos.append(_camino(CARA, sims, por_id, base, monto, elegida, hoy))
        ids = [d.id for d in orden_de_ataque(sims, CARA)]
        if ids != [d.id for d in orden_de_ataque(sims, CHICA)]:
            caminos.append(_camino(CHICA, sims, por_id, base, monto, elegida, hoy))
    atrasadas = _atrasadas(debes)
    return PlanSalida(
        moneda=elegida, monedas=monedas, extra=monto, extra_sugerido=sugerido, te_queda=te_queda,
        al_dia=atrasadas, total_al_dia=sum((a.monto for a in atrasadas), CERO),
        como_venis=_como_venis(base, por_id, hoy) if debes else None,
        caminos=caminos, es_estimado=any(r.es_estimado for r in debes),
    )
