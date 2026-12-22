"""
Altas mínimas para los tests de deudas (7.1): usuario, cuenta, deuda y movimientos, armados a
mano sobre la sesión SQLite del fixture sdb (tests/deudas/conftest.py).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models.billetera import Billetera, TipoCuenta
from app.models.deuda import (
    Deuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario


def crear_usuario(db: Session, email: str = "deudas@argentum.com") -> Usuario:
    """Usuario mínimo activo."""
    usuario = Usuario(
        id=uuid4(), email=email, nombre="Usuario", apellido="Deudas",
        password_hash="x", rol=RolUsuario.USUARIO, estado=EstadoUsuario.ACTIVO,
        auth_provider=AuthProvider.EMAIL, moneda_principal=Moneda.ARS,
    )
    db.add(usuario)
    db.flush()
    return usuario


def crear_cuenta(db: Session, usuario: Usuario, moneda: Moneda = Moneda.ARS) -> Billetera:
    """Cuenta día a día sin punto de partida."""
    cuenta = Billetera(
        id=uuid4(), usuario_id=usuario.id, nombre=f"Banco {moneda.value}", moneda=moneda,
        saldo_inicial=Decimal("0"), saldo_actual=Decimal("0"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
    )
    db.add(cuenta)
    db.flush()
    return cuenta


def crear_deuda(db: Session, usuario: Usuario, **datos) -> Deuda:
    """Deuda con valores por defecto de un préstamo de banco en pesos."""
    valores = {
        "sentido": SentidoDeuda.DEBES,
        "tipo": TipoDeuda.PRESTAMO,
        "nombre": "Banco Nación",
        "moneda": Moneda.ARS,
        "fecha_inicio": date(2026, 9, 10),
    }
    valores.update(datos)
    deuda = Deuda(id=uuid4(), usuario_id=usuario.id, **valores)
    db.add(deuda)
    db.flush()
    return deuda


def crear_movimiento(
    db: Session,
    deuda: Deuda,
    tipo: TipoMovimientoDeuda,
    capital: str,
    fecha: date,
    costo: str = "0",
    numero_cuota: int | None = None,
) -> MovimientoDeuda:
    """Movimiento de una deuda."""
    mov = MovimientoDeuda(
        id=uuid4(), deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=tipo,
        monto_capital=Decimal(capital), monto_costo=Decimal(costo),
        numero_cuota=numero_cuota, fecha=fecha,
    )
    db.add(mov)
    db.flush()
    return mov
