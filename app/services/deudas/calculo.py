"""
Cuentas puras de las deudas (7.1 T0). Sin base de datos ni llamadas afuera.

- Préstamo de banco o billetera: sistema francés (cuota pura fija). Sobre el interés de cada
  cuota se suma el 21% de IVA, así que el débito real baja un poco mes a mes. El costo de cada
  cuota (interés + IVA, y el seguro cuando la tasa sale de la cuota real) es gasto; el resto es
  devolución de lo recibido.
- La cuota pura sale siempre de app/utils/cuotas.calcular_plan_cuotas (única cuenta de cuotas
  de la app) y la tasa mensual de app/utils/tasas.tna_a_mensual.
- Con la cuota real (primer débito o la que dice la persona) se deduce la tasa que hace que la
  primera cuota del plan dé exactamente eso; desde ahí el plan deja de ser estimado.
- Adelanto de sueldo: un solo pago con el próximo cobro; interés simple por los días + IVA.
- Situación en la Central de Deudores del BCRA según los días de atraso.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from dateutil.relativedelta import relativedelta

from app.utils.cuotas import calcular_plan_cuotas
from app.utils.tasas import tna_a_mensual

CENTAVO = Decimal("0.01")
# IVA sobre los intereses de un préstamo a consumidor final (Ley de IVA, alícuota general).
IVA_INTERES = Decimal("0.21")
# Tope de TNA que entra en deudas.tna (Numeric(8, 4)).
TNA_MAXIMA = Decimal("9999.9999")
CANTIDAD_CUOTAS_MAXIMA = 120


def _dec(valor: Decimal | int | float | str) -> Decimal:
    """Pasa cualquier número a Decimal sin perder precisión."""
    return valor if isinstance(valor, Decimal) else Decimal(str(valor))


def _centavos(valor: Decimal) -> Decimal:
    """Redondea plata a centavos con ROUND_HALF_UP (regla de toda la app)."""
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class CuotaPlan:
    """Una cuota del plan: lo que se debita y cómo se separa."""

    numero: int
    fecha_vencimiento: Optional[date]
    capital: Decimal  # devolución de lo recibido (no es gasto)
    interes: Decimal
    iva: Decimal
    total: Decimal  # lo que sale de la cuenta

    @property
    def costo(self) -> Decimal:
        """Interés + IVA: la parte de la cuota que es gasto."""
        return self.interes + self.iva


def fecha_de_cuota(fecha_primer_vencimiento: Optional[date], numero: int) -> Optional[date]:
    """Vencimiento de la cuota `numero`: mismo día del mes que la primera (o el último del mes)."""
    if fecha_primer_vencimiento is None:
        return None
    return fecha_primer_vencimiento + relativedelta(months=numero - 1)


def plan_prestamo(
    capital: Decimal | int | float | str,
    cantidad_cuotas: int,
    tna: Decimal | int | float | str | None,
    fecha_primer_vencimiento: Optional[date] = None,
) -> list[CuotaPlan]:
    """
    Plan de un préstamo en sistema francés con IVA sobre el interés.

    Cuota pura fija (calcular_plan_cuotas); en cada cuota el interés es el saldo por la tasa
    mensual, el IVA es el 21% del interés y la devolución es la cuota pura menos el interés.
    La última cuota devuelve exactamente lo que queda (absorbe los centavos). Sin tasa o con
    tasa 0, todas las cuotas son devolución.
    Ejemplo: $ 1.000.000 en 12 cuotas con TNA 66% → primera cuota $ 127.579,23
    (devolución $ 61.029,23 + interés $ 55.000 + IVA $ 11.550).
    """
    capital_d = _centavos(_dec(capital))
    n = int(cantidad_cuotas)
    if capital_d <= Decimal("0") or n < 1:
        return []
    tasa = tna_a_mensual(_dec(tna)) if tna is not None else Decimal("0")
    if tasa < Decimal("0"):
        tasa = Decimal("0")
    cuota_pura = calcular_plan_cuotas(capital_d, n, tasa)["monto_cuota"]

    plan: list[CuotaPlan] = []
    saldo = capital_d
    for numero in range(1, n + 1):
        interes = _centavos(saldo * tasa)
        if numero == n:
            devolucion = saldo
        else:
            devolucion = min(saldo, cuota_pura - interes)
        iva = _centavos(interes * IVA_INTERES)
        plan.append(
            CuotaPlan(
                numero=numero,
                fecha_vencimiento=fecha_de_cuota(fecha_primer_vencimiento, numero),
                capital=devolucion,
                interes=interes,
                iva=iva,
                total=devolucion + interes + iva,
            )
        )
        saldo -= devolucion
    return plan


def cuota_estimada(
    capital: Decimal | int | float | str,
    cantidad_cuotas: int,
    tna: Decimal | int | float | str | None,
) -> Optional[Decimal]:
    """La primera cuota del plan (la más alta, porque el IVA baja con el interés)."""
    plan = plan_prestamo(capital, cantidad_cuotas, tna)
    return plan[0].total if plan else None


def _primera_cuota_con_tasa(capital: float, n: int, tasa_mensual: float) -> float:
    """Primera cuota (pura + IVA del primer interés) para una tasa mensual, en float."""
    if tasa_mensual <= 0:
        return capital / n
    factor = (1 + tasa_mensual) ** n
    cuota_pura = capital * tasa_mensual * factor / (factor - 1)
    return cuota_pura + float(IVA_INTERES) * capital * tasa_mensual


def tna_desde_cuota(
    capital: Decimal | int | float | str,
    cantidad_cuotas: int,
    cuota_real: Decimal | int | float | str,
) -> Optional[Decimal]:
    """
    Tasa (TNA en %, 4 decimales) que hace que la primera cuota del plan sea la cuota real.

    - Si la cuota real por la cantidad de cuotas no pasa de lo recibido, el préstamo no tiene
      costo: devuelve 0.
    - Si ni con la TNA máxima se llega a esa cuota (dato cargado mal), devuelve None y la app
      sigue con la estimada.
    La primera cuota crece con la tasa, así que se busca por bisección (60 vueltas).
    """
    capital_f = float(_dec(capital))
    n = int(cantidad_cuotas)
    real = float(_dec(cuota_real))
    if capital_f <= 0 or n < 1 or real <= 0:
        return None
    if real * n <= capital_f:
        return Decimal("0")
    bajo, alto = 0.0, float(tna_a_mensual(TNA_MAXIMA))
    if _primera_cuota_con_tasa(capital_f, n, alto) < real:
        return None
    for _ in range(60):
        medio = (bajo + alto) / 2
        if _primera_cuota_con_tasa(capital_f, n, medio) < real:
            bajo = medio
        else:
            alto = medio
    tna = Decimal(str((bajo + alto) / 2 * 12 * 100)).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )
    return min(tna, TNA_MAXIMA)


def plan_adelanto(
    capital: Decimal | int | float | str,
    tna: Decimal | int | float | str | None,
    fecha_inicio: date,
    fecha_cobro: date,
) -> list[CuotaPlan]:
    """
    Adelanto de sueldo: un solo pago el día del próximo cobro. Interés simple por los días
    (capital × TNA × días / 365) más 21% de IVA. Si el cobro es el mismo día o antes, 1 día.
    """
    capital_d = _centavos(_dec(capital))
    if capital_d <= Decimal("0"):
        return []
    dias = max((fecha_cobro - fecha_inicio).days, 1)
    tna_d = _dec(tna) if tna is not None else Decimal("0")
    interes = _centavos(capital_d * tna_d / Decimal("100") * Decimal(dias) / Decimal("365"))
    if interes < Decimal("0"):
        interes = Decimal("0.00")
    iva = _centavos(interes * IVA_INTERES)
    return [
        CuotaPlan(
            numero=1,
            fecha_vencimiento=fecha_cobro,
            capital=capital_d,
            interes=interes,
            iva=iva,
            total=capital_d + interes + iva,
        )
    ]


# Descubierto (T3): el banco cobra interés por los días en negativo; se estima un mes.
DIAS_MES_DESCUBIERTO = 30


def costo_descubierto_mensual(
    usado: Decimal | int | float | str, tna: Decimal | int | float | str | None
) -> Optional[Decimal]:
    """
    Costo estimado de 30 días de descubierto: interés simple (usado × TNA × 30 / 365) más 21%
    de IVA, como cobran los bancos sobre el saldo deudor diario. Sin tasa, None (no se inventa).
    Ej.: $ 100.000 al 60% → interés $ 4.931,51 + IVA $ 1.035,62 = $ 5.967,13.
    """
    if tna is None:
        return None
    usado_d = _centavos(_dec(usado))
    if usado_d <= Decimal("0"):
        return Decimal("0.00")
    interes = _centavos(
        usado_d * _dec(tna) / Decimal("100") * Decimal(DIAS_MES_DESCUBIERTO) / Decimal("365")
    )
    return interes + _centavos(interes * IVA_INTERES)


def plan_de_deuda(deuda) -> list[CuotaPlan]:
    """
    Plan de cuotas de una deuda (préstamo o adelanto de sueldo); vacío si le faltan datos o si
    es con una persona o un descubierto. Es el único lugar que arma el plan de una deuda: lo usan
    el resumen y las cuotas que salen solas de la cuenta (T1).
    """
    tipo = getattr(deuda.tipo, "value", deuda.tipo)
    if deuda.capital is None or deuda.fecha_primer_vencimiento is None:
        return []
    if tipo == "prestamo" and deuda.cantidad_cuotas:
        return plan_prestamo(
            deuda.capital, deuda.cantidad_cuotas, deuda.tna, deuda.fecha_primer_vencimiento
        )
    if tipo == "adelanto_sueldo":
        return plan_adelanto(
            deuda.capital, deuda.tna, deuda.fecha_inicio, deuda.fecha_primer_vencimiento
        )
    return []


def separar_pago(monto_pagado: Decimal | int | float | str, cuota: CuotaPlan) -> tuple[Decimal, Decimal]:
    """
    Separa un pago real de una cuota en (devolución, costo). La devolución es la del plan (o
    todo lo pagado si es menos); el resto es costo (interés, IVA, seguro o cargos). Así un
    débito mayor que el estimado nunca agranda lo devuelto.
    """
    pagado = _centavos(_dec(monto_pagado))
    if pagado <= Decimal("0"):
        return (Decimal("0.00"), Decimal("0.00"))
    devolucion = min(pagado, cuota.capital)
    return (devolucion, pagado - devolucion)


def situacion_central_deudores(dias_atraso: int) -> int:
    """
    Situación en la Central de Deudores del BCRA según los días de atraso (clasificación de
    deudores de cartera de consumo): 1 normal hasta 31 días; 2 riesgo bajo hasta 90; 3 riesgo
    medio hasta 180; 4 riesgo alto hasta un año; 5 irrecuperable más de un año.
    """
    if dias_atraso <= 31:
        return 1
    if dias_atraso <= 90:
        return 2
    if dias_atraso <= 180:
        return 3
    if dias_atraso <= 365:
        return 4
    return 5
