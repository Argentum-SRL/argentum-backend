"""
Ayudas de los tests de Te deben (7.1 T2) sobre la sesión SQLite del fixture sdb: las categorías
que usan (Comida, Otros de gasto y de ingreso) y gastos e ingresos comunes anotados por
transaccion_service, como los anota la web.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Usuario
from app.schemas.transaccion import TransaccionCreate
from app.services import transaccion_service

D = Decimal


def _categoria(db: Session, nombre: str, tipo: TipoCategoria, subcategorias: list[str]) -> dict:
    cat = Categoria(id=uuid4(), nombre=nombre, tipo=tipo)
    db.add(cat)
    db.flush()
    subs = {}
    for sub in subcategorias:
        fila = Subcategoria(id=uuid4(), categoria_id=cat.id, nombre=sub)
        db.add(fila)
        subs[sub] = fila
    db.flush()
    return {"categoria": cat, **subs}


def categorias(db: Session) -> dict:
    """Comida > Restaurantes, Otros (gasto) y Otros (ingreso) con sus subcategorías."""
    return {
        "comida": _categoria(db, "Comida", TipoCategoria.EGRESO, ["Restaurantes"]),
        "otros_gasto": _categoria(
            db, "Otros", TipoCategoria.EGRESO, ["Regalos", "Ayuda familiar", "Pagos a personas"]
        ),
        "otros_ingreso": _categoria(
            db, "Otros", TipoCategoria.INGRESO,
            ["Regalos", "Ayuda familiar", "Cobros de personas", "Pasó por mi cuenta"],
        ),
    }


def gasto(
    db: Session, usuario: Usuario, cuenta: Billetera, cats: dict, monto: str, fecha: date,
    descripcion: str = "Cena", **extra,
) -> Transaccion:
    """Gasto común desde la cuenta (Comida > Restaurantes)."""
    datos = {
        "tipo": TipoTransaccion.EGRESO, "monto": D(monto), "moneda": cuenta.moneda, "fecha": fecha,
        "descripcion": descripcion, "categoria_id": cats["comida"]["categoria"].id,
        "subcategoria_id": cats["comida"]["Restaurantes"].id, "metodo_pago": MetodoPago.DEBITO,
        "billetera_id": cuenta.id,
    }
    datos.update(extra)
    return transaccion_service.crear_transaccion(
        db, usuario.id, TransaccionCreate(**datos), commit=False
    )


def ingreso(
    db: Session, usuario: Usuario, cuenta: Billetera, cats: dict, monto: str, fecha: date,
    descripcion: str = "Transferencia",
) -> Transaccion:
    """Plata que entró a la cuenta (Otros > Cobros de personas)."""
    datos = {
        "tipo": TipoTransaccion.INGRESO, "monto": D(monto), "moneda": cuenta.moneda, "fecha": fecha,
        "descripcion": descripcion, "categoria_id": cats["otros_ingreso"]["categoria"].id,
        "subcategoria_id": cats["otros_ingreso"]["Cobros de personas"].id,
        "metodo_pago": MetodoPago.TRANSFERENCIA, "billetera_id": cuenta.id,
    }
    return transaccion_service.crear_transaccion(
        db, usuario.id, TransaccionCreate(**datos), commit=False
    )
