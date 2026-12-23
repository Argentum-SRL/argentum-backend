"""
Regla única de aprobación del dueño para gastos de un grupo compartido (7.14 D3 parte 4).

`gastos_division.falta_aprobar` indica que alguien que no es el dueño cambió la plata (o el
dueño objetó o eliminó el gasto) y el dueño todavía no aprobó esa versión. Toda decisión de si
un gasto queda firme o pasa a pendiente pasa por `estado_si_queda_firme`.
"""
from __future__ import annotations

from app.models.division import (
    GASTO_FIRME,
    GASTO_PENDIENTE,
    ROL_DUENO,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
)


def estado_si_queda_firme(
    grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision
) -> str:
    """Devuelve pendiente si otro intenta dejar firme un gasto que el dueño aún no aprobó."""
    if grupo.aprueba_dueno and quien.rol != ROL_DUENO and gasto.falta_aprobar:
        return GASTO_PENDIENTE
    return GASTO_FIRME


def al_crear(grupo: GrupoDivision, quien: ParticipanteDivision) -> tuple[str, bool]:
    """Estado inicial y marca falta_aprobar al crear un gasto."""
    if grupo.aprueba_dueno and quien.rol != ROL_DUENO:
        return GASTO_PENDIENTE, True
    return GASTO_FIRME, False


def al_cambiar_plata(
    grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision
) -> None:
    """Actualiza falta_aprobar (y estado si era firme) cuando cambia la plata del gasto."""
    if quien.rol == ROL_DUENO:
        gasto.falta_aprobar = False
    elif grupo.aprueba_dueno:
        gasto.falta_aprobar = True
    if gasto.estado == GASTO_FIRME:
        gasto.estado = estado_si_queda_firme(grupo, quien, gasto)


def al_objetar(quien: ParticipanteDivision, gasto: GastoDivision) -> None:
    """Si el dueño objeta el gasto, pasa a requerir aprobación antes de volver a quedar firme."""
    if quien.rol == ROL_DUENO:
        gasto.falta_aprobar = True


def al_eliminar(quien: ParticipanteDivision, gasto: GastoDivision) -> None:
    """Si el dueño elimina el gasto, restaurarlo después por otro queda pendiente."""
    if quien.rol == ROL_DUENO:
        gasto.falta_aprobar = True


def al_resolver_queda(
    grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision
) -> None:
    """Resuelve una duda con 'queda': si lo hace el dueño aprueba; si no, respeta falta_aprobar."""
    if quien.rol == ROL_DUENO:
        gasto.falta_aprobar = False
    gasto.estado = estado_si_queda_firme(grupo, quien, gasto)


def al_restaurar(
    grupo: GrupoDivision, quien: ParticipanteDivision, gasto: GastoDivision
) -> None:
    """Al restaurar un gasto que quedaría firme, aplica la aprobación del dueño."""
    if gasto.estado != GASTO_FIRME:
        return
    if quien.rol == ROL_DUENO:
        gasto.falta_aprobar = False
    gasto.estado = estado_si_queda_firme(grupo, quien, gasto)


def al_aprobar(gasto: GastoDivision) -> None:
    """El dueño aprueba el gasto pendiente: queda firme y aprobado."""
    gasto.estado = GASTO_FIRME
    gasto.falta_aprobar = False
