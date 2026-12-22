# -*- coding: utf-8 -*-
"""
app/services/consejos_deudas.py
Consejos de deudas (7.1 T4b). Funciones puras: sin base, sin red, sin hoy_argentina.

C16 DEUDA CARA — antes de seguir ahorrando, achicar la deuda que más cuesta.
- Datos: lo que debés a un banco o billetera en pesos (préstamo, adelanto de sueldo o
  descubierto) con su tasa (estimada o deducida), la mejor tasa de plazo fijo en pesos de los
  últimos 30 días (job de tasas) y si la persona está ahorrando (plata en billeteras de
  inversión o apartados de ahorro, o aportes a una meta en pesos en el último ciclo cerrado).
- Cálculo: costo por año = tasa × 1,21 (IVA sobre el interés). Se muestra si el costo es al
  menos 1,25 veces lo que rinde el mejor plazo fijo. Sin dato de plazo fijo no se muestra
  (nunca se inventa una tasa). Se elige la deuda que más cuesta.
- Respaldo: método avalancha (pagar primero la deuda de mayor tasa); bajar una deuda es un
  rendimiento seguro igual a su tasa, mayor que cualquier ahorro que rinde menos (CFPB; Vanguard,
  "pay down high-interest debt"); el fondo para imprevistos va primero (Vanguard, CFP Board).
- Clave: deuda_cara/{deuda}.

C17 PESO DE LAS CUOTAS — todas las cuotas del mes que viene contra lo que te entra.
- Datos: cuotas de compras (con y sin tarjeta) y cuotas de préstamos y adelantos del próximo
  ciclo, por moneda, y el ingreso habitual de esa moneda.
- Cálculo: cuotas / ingreso ≥ 35%.
- Respaldo: los bancos aceptan que la cuota no pase del 30-35% del ingreso neto (Nación y
  Provincia 35%, Ciudad 40%); regla de asesores: todas las deudas del mes juntas no más de
  30-35% (base de conocimiento, sección B). Tope del BCRA 50% (Com. A 6558).
- Clave: peso_cuotas/{moneda}/{inicio del próximo ciclo}.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.services.consejos_reglas import Consejo, m, redondeo

IVA_INTERES = Decimal("1.21")
VECES_PLAZO_FIJO = Decimal("1.25")
TOPE_PESO_CUOTAS = Decimal("35")
TIPOS_CON_TASA = ("prestamo", "adelanto_sueldo", "descubierto")


@dataclass(frozen=True)
class DeudaConTasaDato:
    deuda_id: str
    tipo: str
    nombre: str
    tna: Decimal
    es_estimado: bool
    saldo: Decimal


@dataclass(frozen=True)
class DatosDeudas:
    deudas: tuple[DeudaConTasaDato, ...] = ()
    tasa_plazo_fijo: Decimal | None = None
    apartados_ahorro: Decimal = Decimal("0")
    # Cuotas de préstamos y adelantos del próximo ciclo, por moneda.
    cuotas_prestamos_proximas: dict[str, Decimal] = field(default_factory=dict)


def _pct(x: Decimal) -> int:
    return int(x.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _quien(d: DeudaConTasaDato) -> str:
    if d.tipo == "prestamo":
        return f"Tu préstamo de {d.nombre}"
    if d.tipo == "adelanto_sueldo":
        return f"Tu adelanto de sueldo de {d.nombre}"
    return f"El descubierto de {d.nombre}"


def esta_ahorrando(
    inversiones_ars: Decimal,
    apartados_ahorro: Decimal,
    aportes_ultimo_ciclo_ars: Decimal,
) -> bool:
    """Ahorra si tiene plata en inversiones o apartados de ahorro, o si aportó a una meta."""
    return (
        inversiones_ars > Decimal("0")
        or apartados_ahorro > Decimal("0")
        or aportes_ultimo_ciclo_ars > Decimal("0")
    )


def evaluar_deuda_cara(
    deudas: tuple[DeudaConTasaDato, ...] | list[DeudaConTasaDato],
    tasa_plazo_fijo: Decimal | None,
    ahorrando: bool,
) -> Consejo | None:
    """C16: una deuda que cuesta mucho más de lo que rinde un plazo fijo, mientras ahorra."""
    if tasa_plazo_fijo is None or tasa_plazo_fijo <= Decimal("0") or not ahorrando:
        return None
    caras = [
        d for d in deudas
        if d.tipo in TIPOS_CON_TASA
        and d.saldo > Decimal("0")
        and d.tna > Decimal("0")
        and d.tna * IVA_INTERES >= tasa_plazo_fijo * VECES_PLAZO_FIJO
    ]
    if not caras:
        return None
    d = sorted(caras, key=lambda x: (-x.tna, -x.saldo, x.deuda_id))[0]
    costo = d.tna * IVA_INTERES
    estimado = " (estimado)" if d.es_estimado else ""
    texto = (
        f"{_quien(d)} cuesta unos {_pct(costo)}% por año{estimado} y un plazo fijo rinde hasta "
        f"{_pct(tasa_plazo_fijo)}%. Antes de sumar a tus ahorros, conviene achicar esa deuda, "
        f"sin tocar lo que guardás para imprevistos."
    )
    return Consejo(
        tipo="deuda_cara",
        clave=f"deuda_cara/{d.deuda_id}",
        moneda="ARS",
        texto=texto,
        accion=None,
        accion_datos=None,
        valores={
            "deuda_id": d.deuda_id,
            "costo": str(costo.quantize(Decimal("0.01"))),
            "plazo_fijo": str(tasa_plazo_fijo.quantize(Decimal("0.01"))),
            "saldo": str(d.saldo.quantize(Decimal("0.01"))),
        },
        ahorro=None,
    )


def peso_cuotas_pct(cuotas: Decimal, ingreso: Decimal | None) -> int | None:
    """Qué parte de lo que entra se va en cuotas (en %, entero). None sin ingreso."""
    if ingreso is None or ingreso <= Decimal("0"):
        return None
    return _pct(cuotas * Decimal("100") / ingreso)


def evaluar_peso_cuotas(
    cuotas_por_moneda: dict[str, Decimal],
    ingreso_habitual: dict[str, Decimal],
    inicio_proximo: date,
) -> list[Consejo]:
    """C17: las cuotas del mes que viene (compras y préstamos) pasan del 35% del ingreso."""
    salida: list[Consejo] = []
    for moneda in ("ARS", "USD"):
        cuotas = cuotas_por_moneda.get(moneda, Decimal("0"))
        pct = peso_cuotas_pct(cuotas, ingreso_habitual.get(moneda))
        if pct is None or cuotas <= Decimal("0") or Decimal(pct) < TOPE_PESO_CUOTAS:
            continue
        texto = (
            f"El mes que viene pagás {m(redondeo(cuotas, moneda), moneda)} en cuotas: el {pct}% "
            f"de lo que te entra. Lo recomendable es no pasar del 35%: antes de sumar otra cuota, "
            f"esperá a que se libere alguna."
        )
        salida.append(
            Consejo(
                tipo="peso_cuotas",
                clave=f"peso_cuotas/{moneda}/{inicio_proximo.isoformat()}",
                moneda=moneda,
                texto=texto,
                accion=None,
                accion_datos=None,
                valores={
                    "cuotas": str(cuotas.quantize(Decimal("0.01"))),
                    "pct": pct,
                },
                ahorro=None,
            )
        )
    return salida
