"""
Claves de idempotencia por sesión de invitado en división de gastos (7.14 D3 parte 3).

Mismo patrón y mismos textos que idempotencia_service, guardadas en claves_invitado_division.
Se consultan y escriben con el grupo ya bloqueado con FOR UPDATE: no hace falta esperar a otro
pedido. hash_pedido de idempotencia_service se reutiliza directamente.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.division import ClaveInvitadoDivision
from app.services.division.errores import ErrorDivision
from app.services.idempotencia_service import PATRON_CLAVE, hash_pedido

TEXTO_CLAVE_INVALIDA = "No se pudo guardar. Cerrá y volvé a abrir para cargarlo de nuevo."
TEXTO_CLAVE_CONFLICTO = (
    "Esto ya se guardó con otros datos. Cerrá y volvé a abrir para cargar uno nuevo."
)


def validar_clave_invitado(clave: Optional[str]) -> Optional[str]:
    """Valida el formato de Idempotency-Key (8 a 100 alfanuméricos, guiones o guiones bajos)."""
    if clave is None:
        return None
    if not PATRON_CLAVE.fullmatch(clave):
        raise ErrorDivision(TEXTO_CLAVE_INVALIDA, 400)
    return clave


def buscar_respuesta_guardada(
    db: Session,
    sesion_id: UUID,
    clave: str,
    hash_esperado: str,
) -> Optional[tuple[int, dict[str, Any]]]:
    """
    Si la clave ya existe en la sesión: devuelve (codigo_http, respuesta) cuando coincide el
    hash del pedido, o frena con 422 si difiere. Si no existe, devuelve None.
    """
    fila = db.scalar(
        select(ClaveInvitadoDivision).where(
            ClaveInvitadoDivision.sesion_id == sesion_id,
            ClaveInvitadoDivision.clave == clave,
        )
    )
    if fila is None:
        return None
    if fila.hash_pedido == hash_esperado:
        return fila.codigo_http, fila.respuesta
    raise ErrorDivision(TEXTO_CLAVE_CONFLICTO, 422)


def guardar_respuesta_clave(
    db: Session,
    sesion_id: UUID,
    clave: str,
    hash_esperado: str,
    codigo_http: int,
    respuesta: dict[str, Any],
) -> None:
    """Guarda la respuesta de un alta idempotente dentro de la misma transacción."""
    db.add(
        ClaveInvitadoDivision(
            sesion_id=sesion_id,
            clave=clave,
            hash_pedido=hash_esperado,
            codigo_http=codigo_http,
            respuesta=respuesta,
        )
    )
    db.flush()


def purgar_claves_invitado(db: Session, *, commit: bool = True) -> int:
    """Borra claves de invitado con más de 24 horas de antigüedad."""
    limite = datetime.now(timezone.utc) - timedelta(hours=24)
    res = db.execute(
        delete(ClaveInvitadoDivision).where(ClaveInvitadoDivision.fecha_creacion < limite),
        execution_options={"synchronize_session": False},
    )
    if commit:
        db.commit()
    else:
        db.flush()
    return int(res.rowcount or 0)


__all__ = [
    "TEXTO_CLAVE_CONFLICTO",
    "TEXTO_CLAVE_INVALIDA",
    "buscar_respuesta_guardada",
    "guardar_respuesta_clave",
    "hash_pedido",
    "purgar_claves_invitado",
    "validar_clave_invitado",
]
