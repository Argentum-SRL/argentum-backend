"""
Cuentas puras del plan para salir de las deudas (7.1 T8a). Sin base de datos ni llamadas afuera.

Simula mes a mes cómo bajan las deudas de una moneda, con o sin plata de más:
- Préstamo: sus cuotas que faltan, en su mes (lo atrasado, este mes). La cuota pura es fija y el
  interés sale del saldo (sistema francés, igual que calculo.plan_prestamo), más 21% de IVA. Si
  se adelanta plata, baja el saldo, la cuota sigue igual y el préstamo termina antes.
- Adelanto de sueldo: un solo pago en su mes, con su costo. No se adelanta: se descuenta solo.
- Persona: sin interés. Con fecha, se devuelve entera ese mes; sin fecha, solo baja con lo que
  se ponga de más.
- Descubierto: cada mes cuesta el interés de lo usado; lo usado solo baja con lo de más.
Lo de más va siempre a una sola deuda, la primera del orden elegido. Cuando un préstamo termina,
lo que se pagaba de cuota pasa a la siguiente (así funcionan los dos métodos clásicos). Sin plata
de más no se pasa nada: es como viene la persona.

Los dos órdenes: primero la más cara (paga menos intereses) o primero la más chica (se cierra
una antes; quienes cierran primero las chicas terminan de pagar más seguido: Gal y McShane 2012).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from app.services.deudas.calculo import IVA_INTERES

CERO = Decimal("0.00")
CENTAVO = Decimal("0.01")
MESES_MAXIMO = 360

CARA, CHICA = "cara", "chica"


@dataclass(frozen=True)
class DeudaSim:
    """Una deuda para simular: lo que falta devolver y cómo se paga."""

    id: str
    tipo: str
    saldo: Decimal
    tasa_mensual: Decimal = CERO  # sin IVA, en fracción (0.05 = 5% por mes)
    cuota_pura: Decimal = CERO  # solo préstamo
    # Mes (0 = este) de cada cuota que falta; en adelanto y persona con fecha, uno solo.
    meses: tuple[int, ...] = field(default_factory=tuple)
    costo_fijo: Decimal = CERO  # solo adelanto: su interés + IVA


@dataclass(frozen=True)
class Resultado:
    """Cómo termina: mes de cierre de cada deuda (None si no termina) y lo pagado de intereses."""

    cierres: dict[str, Optional[int]]
    costo: Decimal

    @property
    def meses(self) -> Optional[int]:
        """Mes en que se cierra la última; None si alguna no termina."""
        if any(m is None for m in self.cierres.values()):
            return None
        return max(self.cierres.values(), default=0)


def _centavos(valor: Decimal) -> Decimal:
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def orden_de_ataque(deudas: list[DeudaSim], modo: str) -> list[DeudaSim]:
    """A qué deuda va lo de más: la más cara o la más chica primero. El adelanto no entra."""
    candidatas = [d for d in deudas if d.tipo != "adelanto_sueldo" and d.saldo > CERO]
    if modo == CHICA:
        return sorted(candidatas, key=lambda d: (d.saldo, -d.tasa_mensual, d.id))
    return sorted(candidatas, key=lambda d: (-d.tasa_mensual, d.saldo, d.id))


def _pagar_lo_del_mes(d: DeudaSim, saldo: Decimal, mes: int) -> tuple[Decimal, Decimal, Decimal]:
    """Lo que vence ese mes: (saldo que queda, interés con IVA, total pagado)."""
    if d.tipo == "descubierto":
        interes = _centavos(saldo * d.tasa_mensual)
        costo = interes + _centavos(interes * IVA_INTERES)
        return saldo, costo, costo
    veces = d.meses.count(mes)
    if not veces:
        return saldo, CERO, CERO
    if d.tipo != "prestamo":
        return CERO, d.costo_fijo, saldo + d.costo_fijo
    costo = pagado = CERO
    for vez in range(veces):
        if saldo <= CERO:
            break
        interes = _centavos(saldo * d.tasa_mensual)
        ultima = mes == d.meses[-1] and vez == veces - 1
        devuelto = saldo if ultima else max(min(saldo, d.cuota_pura - interes), CERO)
        iva = _centavos(interes * IVA_INTERES)
        saldo -= devuelto
        costo += interes + iva
        pagado += devuelto + interes + iva
    return saldo, costo, pagado


def simular(deudas: list[DeudaSim], extra: Decimal = CERO, modo: str = CARA) -> Resultado:
    """Mes a mes hasta que no queda nada (o MESES_MAXIMO). Sin extra, cada una sigue su plan."""
    saldos = {d.id: d.saldo for d in deudas}
    cierres: dict[str, Optional[int]] = {d.id: 0 if d.saldo <= CERO else None for d in deudas}
    orden = orden_de_ataque(deudas, modo)
    costo = liberado = CERO
    con_fecha_max = max((m for d in deudas for m in d.meses), default=-1)
    for mes in range(MESES_MAXIMO):
        if all(c is not None for c in cierres.values()):
            break
        if extra <= CERO and mes > con_fecha_max:
            break  # lo que queda no baja solo
        disponible = extra + liberado if extra > CERO else CERO
        for d in deudas:
            if cierres[d.id] is not None:
                continue
            saldos[d.id], interes, _pagado = _pagar_lo_del_mes(d, saldos[d.id], mes)
            costo += interes
            if saldos[d.id] <= CERO:
                cierres[d.id] = mes
        for d in orden:
            if disponible <= CERO:
                break
            if cierres[d.id] is not None:
                continue
            pone = min(disponible, saldos[d.id])
            saldos[d.id] -= pone
            disponible -= pone
            if saldos[d.id] <= CERO:
                cierres[d.id] = mes
        liberado = sum(
            (d.cuota_pura for d in deudas if d.tipo == "prestamo" and cierres[d.id] is not None
             and d.meses and d.saldo > CERO),
            CERO,
        )
    return Resultado(cierres=cierres, costo=costo)
