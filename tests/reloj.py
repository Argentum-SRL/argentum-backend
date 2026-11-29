# -*- coding: utf-8 -*-
"""
Utilidad compartida para fijar la fecha y hora de Argentina en las pruebas.
"""
from __future__ import annotations

from datetime import date, datetime, time
import sys

from app.utils.fecha import (
    TZ_ARGENTINA,
    ahora_argentina as _AHORA_ORIGINAL,
    hoy_argentina as _HOY_ORIGINAL,
)


def fijar_hoy(monkeypatch, fecha: date, hora: time = time(12, 0)) -> None:
    """
    Parchea hoy_argentina y ahora_argentina en app.utils.fecha, en todo módulo
    ya importado cuyo nombre empiece con 'app.' que tenga esos atributos y en
    transaccion_service._hoy_argentina si existe.
    """
    dt_fijo = datetime.combine(fecha, hora, tzinfo=TZ_ARGENTINA)
    fn_hoy = lambda: fecha
    fn_ahora = lambda: dt_fijo

    monkeypatch.setattr("app.utils.fecha.hoy_argentina", fn_hoy)
    monkeypatch.setattr("app.utils.fecha.ahora_argentina", fn_ahora)

    for nombre, mod in list(sys.modules.items()):
        if not nombre.startswith("app.") or mod is None:
            continue
        if hasattr(mod, "hoy_argentina"):
            monkeypatch.setattr(mod, "hoy_argentina", fn_hoy)
        if hasattr(mod, "ahora_argentina"):
            monkeypatch.setattr(mod, "ahora_argentina", fn_ahora)

    mod_tx = sys.modules.get("app.services.transaccion_service")
    if mod_tx is not None and hasattr(mod_tx, "_hoy_argentina"):
        monkeypatch.setattr(mod_tx, "_hoy_argentina", fn_hoy)


def restaurar_reloj(monkeypatch) -> None:
    """
    Restaura hoy_argentina y ahora_argentina a sus implementaciones reales para
    tests unitarios que prueban directamente el cálculo de zona horaria.
    """
    monkeypatch.setattr("app.utils.fecha.hoy_argentina", _HOY_ORIGINAL)
    monkeypatch.setattr("app.utils.fecha.ahora_argentina", _AHORA_ORIGINAL)

    for nombre, mod in list(sys.modules.items()):
        if not nombre.startswith("app.") or mod is None:
            continue
        if hasattr(mod, "hoy_argentina"):
            monkeypatch.setattr(mod, "hoy_argentina", _HOY_ORIGINAL)
        if hasattr(mod, "ahora_argentina"):
            monkeypatch.setattr(mod, "ahora_argentina", _AHORA_ORIGINAL)
