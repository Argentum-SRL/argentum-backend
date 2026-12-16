# -*- coding: utf-8 -*-
"""
Servicio de cálculo y validación de plazos fijos (tradicional y UVA).

Solo lectura sobre la base de datos: no hace commit ni flush.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    ModalidadPlazoFijo,
    TipoCuenta,
)
from app.models.usuario import Moneda
from app.services.inflacion_esperada_service import inflacion_esperada

CERO = Decimal("0")
UNO = Decimal("1")
CIEN = Decimal("100")
CENTAVOS = Decimal("0.01")
DIAS_ANIO_BCRA = Decimal("365")
DIAS_MES = Decimal("30")


@dataclass(frozen=True)
class ResultadoPlazoFijo:
    """Resultado del cálculo al vencimiento de un plazo fijo."""

    capital: Decimal
    capital_ajustado: Decimal
    interes: Decimal
    total: Decimal
    dias: int
    estimado: bool


def _a_texto(valor: Any) -> str:
    """Extrae el valor textual de un enum o cadena."""
    if valor is None:
        return ""
    if hasattr(valor, "value"):
        return str(valor.value)
    return str(valor)


def _a_decimal(valor: Decimal | int | float | str) -> Decimal:
    """Convierte un valor numérico a Decimal preservando su precisión textual."""
    if isinstance(valor, Decimal):
        return valor
    return Decimal(str(valor))


def es_plazo_fijo(b: Any) -> bool:
    """Indica si la cuenta corresponde a un plazo fijo."""
    return getattr(b, "pf_monto", None) is not None


def cobro_tradicional(
    monto: Decimal | int | float | str,
    tna: Decimal | int | float | str,
    constitucion: date,
    vencimiento: date,
) -> ResultadoPlazoFijo:
    """
    Calcula el cobro exacto al vencimiento de un plazo fijo tradicional.
    Usa año de 365 días según normativa del BCRA y redondea el interés a 0,01.
    """
    capital = _a_decimal(monto)
    tna_dec = _a_decimal(tna)
    dias = (vencimiento - constitucion).days
    interes = (
        capital * tna_dec / CIEN * Decimal(dias) / DIAS_ANIO_BCRA
    ).quantize(CENTAVOS, rounding=ROUND_HALF_UP)
    total = capital + interes
    return ResultadoPlazoFijo(
        capital=capital,
        capital_ajustado=capital,
        interes=interes,
        total=total,
        dias=dias,
        estimado=False,
    )


def cobro_uva(
    monto: Decimal | int | float | str,
    tna: Decimal | int | float | str,
    constitucion: date,
    vencimiento: date,
    inflacion_mensual: list[Decimal],
) -> ResultadoPlazoFijo | None:
    """
    Estima el cobro al vencimiento de un plazo fijo UVA usando tasas mensuales
    de inflación esperada en porcentaje. Si no hay tasas, devuelve None.
    """
    dias = (vencimiento - constitucion).days
    n = math.ceil(dias / 30)
    muestra = [_a_decimal(v) for v in inflacion_mensual[: max(n, 0)]]
    if not muestra:
        return None

    capital = _a_decimal(monto)
    tna_dec = _a_decimal(tna)
    pi = sum(muestra, CERO) / Decimal(len(muestra))
    factor = (UNO + pi / CIEN) ** (Decimal(dias) / DIAS_MES)
    capital_ajustado = (capital * factor).quantize(
        CENTAVOS, rounding=ROUND_HALF_UP
    )
    interes = (
        capital_ajustado * tna_dec / CIEN * Decimal(dias) / DIAS_ANIO_BCRA
    ).quantize(CENTAVOS, rounding=ROUND_HALF_UP)
    total = capital_ajustado + interes
    return ResultadoPlazoFijo(
        capital=capital,
        capital_ajustado=capital_ajustado,
        interes=interes,
        total=total,
        dias=dias,
        estimado=True,
    )


def cobro_de_cuenta(
    db: Session, b: Any, hoy: date
) -> ResultadoPlazoFijo | None:
    """
    Calcula el cobro al vencimiento de una cuenta plazo fijo (tradicional o UVA).
    Devuelve None si la cuenta no es plazo fijo o si UVA no tiene inflación.
    """
    if not es_plazo_fijo(b):
        return None
    constitucion = getattr(b, "pf_fecha_constitucion", None)
    vencimiento = getattr(b, "pf_fecha_vencimiento", None)
    if constitucion is None or vencimiento is None:
        return None

    tna = b.tna if getattr(b, "tna", None) is not None else CERO
    modalidad = _a_texto(getattr(b, "pf_modalidad", None)).lower()

    if modalidad == ModalidadPlazoFijo.UVA.value:
        dias = (vencimiento - constitucion).days
        n = math.ceil(dias / 30)
        inf = inflacion_esperada(db, hoy, meses=max(n, 1))
        if inf is None:
            return None
        return cobro_uva(b.pf_monto, tna, constitucion, vencimiento, inf.tasas)

    return cobro_tradicional(b.pf_monto, tna, constitucion, vencimiento)


def rendimiento_hasta_hoy(
    db: Session, b: Any, hoy: date
) -> tuple[int, Decimal | None]:
    """
    Devuelve (dias_corridos, rendimiento_devengado) hasta hoy, acotado al
    período [constitución, vencimiento]. Si el cobro es None, devuelve None.
    """
    constitucion = b.pf_fecha_constitucion
    vencimiento = b.pf_fecha_vencimiento
    dias = (vencimiento - constitucion).days
    fecha_corte = min(hoy, vencimiento)
    dias_corridos = max(0, (fecha_corte - constitucion).days)

    resultado = cobro_de_cuenta(db, b, hoy)
    if resultado is None:
        return dias_corridos, None
    if dias <= 0:
        return dias_corridos, CERO.quantize(CENTAVOS)

    ganancia = (
        (resultado.total - resultado.capital)
        * Decimal(dias_corridos)
        / Decimal(dias)
    ).quantize(CENTAVOS, rounding=ROUND_HALF_UP)
    return dias_corridos, ganancia


def plazos_fijos_vencidos(
    db: Session, usuario_id: UUID, hoy: date
) -> list[Billetera]:
    """
    Lista las cuentas activas de plazo fijo del usuario vencidas hasta hoy
    inclusive, ordenadas por fecha de vencimiento y nombre. Solo lectura.
    """
    stmt = (
        select(Billetera)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
            Billetera.pf_fecha_vencimiento.is_not(None),
            Billetera.pf_fecha_vencimiento <= hoy,
        )
        .order_by(Billetera.pf_fecha_vencimiento.asc(), Billetera.nombre.asc())
    )
    return list(db.execute(stmt).scalars().all())


def validar_plazo_fijo(
    tipo_cuenta: Any,
    moneda: Any,
    monto: Decimal | int | float | str | None,
    tna: Decimal | int | float | str | None,
    constitucion: date | None,
    vencimiento: date | None,
    modalidad: Any,
    hoy: date | None = None,
    controlar_fechas: bool = True,
) -> None:
    """
    Valida los datos de un plazo fijo en orden estricto y lanza HTTPException 400
    ante la primera regla incumplida.

    VD: con controlar_fechas, el inicio no puede ser futuro y el plazo va de 30 días (mínimo
    del BCRA para un plazo fijo a tasa fija) a 10 años (control de tipeo). Al editar un plazo
    fijo sin cambiar sus fechas no se controlan, para no trabar los que ya estaban cargados.
    """
    from app.services import reglas_cuenta_service

    if _a_texto(tipo_cuenta).lower() != TipoCuenta.INVERSION.value:
        raise HTTPException(
            status_code=400,
            detail="Un plazo fijo tiene que ser una cuenta de inversión.",
        )
    if monto is None or _a_decimal(monto) <= CERO:
        raise HTTPException(
            status_code=400,
            detail="Ingresá un monto mayor a 0.",
        )
    if tna is None or _a_decimal(tna) < CERO:
        raise HTTPException(
            status_code=400,
            detail="La tasa no puede ser negativa.",
        )
    reglas_cuenta_service.validar_tasa(tna)
    if (
        constitucion is None
        or vencimiento is None
        or vencimiento <= constitucion
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "La fecha de vencimiento tiene que ser posterior a la de inicio."
            ),
        )
    if controlar_fechas:
        _validar_fechas_plazo_fijo(constitucion, vencimiento, hoy)
    if (
        _a_texto(modalidad).lower() == ModalidadPlazoFijo.UVA.value
        and _a_texto(moneda).upper() == Moneda.USD.value
    ):
        raise HTTPException(
            status_code=400,
            detail="El plazo fijo UVA es solo en pesos.",
        )


PLAZO_MINIMO_DIAS = 30
PLAZO_MAXIMO_ANIOS = 10
TEXTO_INICIO_FUTURO = "La fecha de inicio no puede ser futura."
TEXTO_PLAZO_MINIMO = "El plazo fijo tiene que ser de 30 días o más."
TEXTO_PLAZO_MAXIMO = "El vencimiento no puede ser más de 10 años después del inicio."


def _validar_fechas_plazo_fijo(constitucion: date, vencimiento: date, hoy: date | None) -> None:
    """VD: inicio no futuro; plazo de 30 días (BCRA, tasa fija) a 10 años (control de tipeo)."""
    from dateutil.relativedelta import relativedelta

    from app.utils.fecha import hoy_argentina

    if hoy is None:
        hoy = hoy_argentina()
    if constitucion > hoy:
        raise HTTPException(status_code=400, detail=TEXTO_INICIO_FUTURO)
    if (vencimiento - constitucion).days < PLAZO_MINIMO_DIAS:
        raise HTTPException(status_code=400, detail=TEXTO_PLAZO_MINIMO)
    if vencimiento > constitucion + relativedelta(years=PLAZO_MAXIMO_ANIOS):
        raise HTTPException(status_code=400, detail=TEXTO_PLAZO_MAXIMO)


TEXTO_PLAZO_FIJO_SIN_MOVER = "Un plazo fijo no recibe ni manda plata hasta que vence."


def plazo_fijo_vencido(b: Any, hoy: date) -> bool:
    """Indica si la cuenta es un plazo fijo que ya venció (vencimiento <= hoy)."""
    if not es_plazo_fijo(b):
        return False
    vencimiento = getattr(b, "pf_fecha_vencimiento", None)
    return vencimiento is not None and vencimiento <= hoy


def controlar_plazo_fijo(
    b: Any,
    puede_salir_vencido: bool = False,
    hoy: date | None = None,
) -> None:
    """
    Frena con 400 si la cuenta es un plazo fijo que no puede mover plata.
    Un plazo fijo nunca recibe plata; solo la manda cuando ya venció y quien
    llama lo permite (puede_salir_vencido=True con la fecha de hoy).
    """
    if not es_plazo_fijo(b):
        return
    if puede_salir_vencido and hoy is not None and plazo_fijo_vencido(b, hoy):
        return
    raise HTTPException(status_code=400, detail=TEXTO_PLAZO_FIJO_SIN_MOVER)
