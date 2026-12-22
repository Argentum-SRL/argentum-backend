"""
Ayudas de los tests de Debés (7.1 T1) sobre la sesión SQLite del fixture sdb: cuentas sin punto
de partida (todo mueve saldo_actual), Banco > Intereses y la tasa del BCRA de los últimos días.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, TipoCuenta
from app.models.categoria import Categoria, TipoCategoria
from app.models.subcategoria import Subcategoria
from app.models.tasa_entidad import TasaEntidad
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda, Usuario
from app.services.tasas_service import CLAVE_PRESTAMOS_PERSONALES, FUENTE_CREDITO_BCRA
from app.utils.fecha import TZ_ARGENTINA

D = Decimal


def cuenta_libre(
    db: Session, usuario: Usuario, nombre: str = "Galicia", moneda: Moneda = Moneda.ARS,
    saldo: str = "0", **extra,
) -> Billetera:
    """Cuenta sin punto de partida: todo movimiento cambia saldo_actual."""
    cuenta = Billetera(
        id=uuid4(), usuario_id=usuario.id, nombre=nombre, moneda=moneda,
        saldo_inicial=D(saldo), saldo_actual=D(saldo), tipo_cuenta=TipoCuenta.DIA_A_DIA,
        tiene_punto_partida=False, **extra,
    )
    db.add(cuenta)
    db.flush()
    return cuenta


def banco_intereses(db: Session) -> tuple[Categoria, Subcategoria]:
    """Categoría de gasto Banco con su subcategoría Intereses."""
    banco = Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO)
    db.add(banco)
    db.flush()
    intereses = Subcategoria(id=uuid4(), categoria_id=banco.id, nombre="Intereses")
    db.add(intereses)
    db.flush()
    return banco, intereses


def tasa_bcra(db: Session, tna: str, hasta: date, dias: int = 20) -> None:
    """Préstamos personales del BCRA con la misma tasa los últimos `dias` días."""
    for i in range(dias):
        dia = hasta - timedelta(days=i)
        db.add(TasaEntidad(
            fuente=FUENTE_CREDITO_BCRA, clave=CLAVE_PRESTAMOS_PERSONALES, tna=D(tna),
            fecha_dato=dia, fecha_consulta=datetime.combine(dia, time(10, 0), tzinfo=TZ_ARGENTINA),
        ))
    db.flush()


def txs_de_usuario(db: Session, usuario: Usuario) -> list[Transaccion]:
    return list(db.execute(
        select(Transaccion).where(Transaccion.usuario_id == usuario.id)
        .order_by(Transaccion.fecha, Transaccion.rol_deuda)
    ).scalars())


def cantidad_txs(db: Session, usuario: Usuario) -> int:
    return db.execute(
        select(func.count(Transaccion.id)).where(Transaccion.usuario_id == usuario.id)
    ).scalar_one()
