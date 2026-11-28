# -*- coding: utf-8 -*-
"""Esquemas Pydantic del perfil financiero."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.schemas.tipos import DecimalJSON


class AccionMetaRead(BaseModel):
    tipo: str
    texto_boton: str
    nombre: str
    monto: DecimalJSON
    moneda: str


class PerfilFilaRead(BaseModel):
    id: str
    titulo: str
    estado: Literal["bien", "atencion", "neutral"]
    texto: str
    notas: list[str]
    accion: AccionMetaRead | None = None


class PerfilResumenRead(BaseModel):
    mostrar: bool
    moneda: str
    titulo: str
    subtitulo: str | None = None
    resumen: str | None = None
    aviso: str | None = None
    filas: list[PerfilFilaRead]
    mostrar_modal_bienvenida: bool
    valores: dict[str, str]
