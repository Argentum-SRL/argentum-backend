# -*- coding: utf-8 -*-
"""
División de gastos (7.14). D0: la calculadora rápida.

POST /division/calcular: cuánto le toca a cada persona de un gasto y quién le pasa a quién, con
todas las formas de dividir. Solo calcula: no guarda nada. Los servicios frenan con
ErrorDivision (textos en app/services/division/errores.py) y acá se pasa a la respuesta.
"""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException

from app.core.auth import get_current_user
from app.models.usuario import Usuario
from app.schemas.division import CuentaDivisionIn, CuentaDivisionRead
from app.services.division.calculadora import (
    ConsumoIn,
    CuentaIn,
    ExtraIn,
    PersonaIn,
    dividir_cuenta,
)
from app.services.division.errores import ErrorDivision

router = APIRouter(prefix="/division", tags=["division"])


@router.post("/calcular", response_model=CuentaDivisionRead)
def calcular_division(
    data: CuentaDivisionIn, _usuario: Usuario = Depends(get_current_user)
) -> dict:
    """Divide una cuenta sin guardar nada."""
    cuenta = CuentaIn(
        personas=[PersonaIn(**p.model_dump()) for p in data.personas],
        modo=data.modo,
        total=data.total,
        cuenta=data.cuenta,
        propina_porcentaje=data.propina_porcentaje,
        consumos=[ConsumoIn(c.monto, tuple(c.consumen)) for c in data.consumos],
        extras=[ExtraIn(e.tipo, e.monto, e.forma) for e in data.extras],
    )
    try:
        resultado = dividir_cuenta(cuenta)
    except ErrorDivision as e:
        raise HTTPException(status_code=e.codigo, detail=e.mensaje)
    return {"moneda": data.moneda, **asdict(resultado)}
