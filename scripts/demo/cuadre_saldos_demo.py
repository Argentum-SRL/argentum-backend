# -*- coding: utf-8 -*-
"""Cuadre de saldos guardados contra el saldo teórico oficial solo para la demo."""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    Transaccion,
)
from app.models.usuario import Usuario
from app.services import conciliacion_service
from app.utils.fecha import hoy_argentina
from scripts.demo.persona import EMAIL_DEMO

CENTAVO = Decimal("0.01")
CERO = Decimal("0.00")
MSG_PENDIENTES_SIN_APLICAR = (
    "Hay movimientos con fecha que ya llegó sin aplicar; "
    "corré primero --ponerse-al-dia."
)


def _contar_pendientes_sin_aplicar(
    db: Session,
    usuario_id: UUID,
    hoy: date,
) -> int:
    """Cuenta transacciones del usuario con fecha llegada sin aplicar."""
    # Mismos criterios de transaccion_service._afecta_saldo usando el hoy
    # pasado por parámetro en lugar de la fecha real del sistema.
    stmt = select(func.count(Transaccion.id)).where(
        Transaccion.usuario_id == usuario_id,
        Transaccion.saldo_aplicado.is_(False),
        Transaccion.fecha <= hoy,
        Transaccion.billetera_id.is_not(None),
        or_(
            Transaccion.estado_verificacion.is_(None),
            Transaccion.estado_verificacion
            != EstadoVerificacionTransaccion.PENDIENTE,
        ),
        or_(
            Transaccion.metodo_pago.is_(None),
            Transaccion.metodo_pago != MetodoPago.CREDITO,
        ),
    )
    return int(db.execute(stmt).scalar_one())


def cuadrar_saldos_demo(
    db: Session,
    usuario_id: UUID,
    hoy: date,
    aplicar: bool,
) -> dict[str, Any]:
    """
    Compara saldo_actual contra calcular_saldo_teorico(hasta=hoy) para todas
    las billeteras del usuario indicado (incluye inversión y archivadas).

    Con aplicar=True exige 0 pendientes sin aplicar antes de tocar saldos y
    actualiza saldo_actual al teórico donde la diferencia no es 0.00, sin
    hacer commit (lo maneja quien llama). No crea ni borra movimientos.
    """
    pendientes = _contar_pendientes_sin_aplicar(db, usuario_id, hoy)
    if aplicar and pendientes > 0:
        raise ValueError(MSG_PENDIENTES_SIN_APLICAR)

    billeteras = db.execute(
        select(Billetera)
        .where(Billetera.usuario_id == usuario_id)
        .order_by(Billetera.nombre)
    ).scalars().all()

    filas: list[dict[str, Any]] = []
    hubo_cambios = False

    for billetera in billeteras:
        guardado = Decimal(str(billetera.saldo_actual or 0)).quantize(CENTAVO)
        teorico = Decimal(
            str(conciliacion_service.calcular_saldo_teorico(db, billetera.id, hasta=hoy))
        ).quantize(CENTAVO)
        diferencia = (guardado - teorico).quantize(CENTAVO)

        if aplicar and diferencia != CERO:
            billetera.saldo_actual = teorico
            hubo_cambios = True

        moneda = (
            billetera.moneda.value
            if hasattr(billetera.moneda, "value")
            else str(billetera.moneda)
        )
        filas.append(
            {
                "nombre": billetera.nombre,
                "moneda": moneda,
                "guardado": guardado,
                "teorico": teorico,
                "diferencia": diferencia,
            }
        )

    if hubo_cambios:
        db.flush()

    return {"filas": filas, "pendientes": pendientes}


def imprimir_tabla_cuadre(
    filas: list[dict[str, Any]],
    hoy: date,
    modo: str,
) -> None:
    """Imprime la tabla de saldos guardados vs teóricos sin exponer emails."""
    print(f"CUADRE DE SALDOS CUENTA DEMO (hoy={hoy.isoformat()}, modo={modo})")
    encabezado = (
        f"{'Billetera':<20} | {'Moneda':<6} | "
        f"{'Guardado':>14} | {'Teórico':>14} | {'Diferencia':>12}"
    )
    print(encabezado)
    print("-" * len(encabezado))
    for fila in filas:
        print(
            f"{fila['nombre']:<20} | {fila['moneda']:<6} | "
            f"{fila['guardado']:>14.2f} | {fila['teorico']:>14.2f} | "
            f"{fila['diferencia']:>12.2f}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cuadre de saldos guardados vs teóricos de la cuenta demo."
    )
    parser.add_argument(
        "--hoy",
        type=str,
        default=None,
        help="Fecha de corte (AAAA-MM-DD). Por defecto: hoy en Argentina.",
    )
    parser.add_argument(
        "--aplicar",
        action="store_true",
        help="Aplica el cuadre en la base previa confirmación explícita.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if not os.environ.get("DATABASE_URL"):
        print("FRENO: falta con_base_local.py o con_produccion.py")
        return 1

    args = parse_args(argv)
    fecha_hoy = hoy_argentina()
    if args.hoy:
        try:
            fecha_hoy = date.fromisoformat(args.hoy)
        except ValueError:
            print(f"Error: fecha inválida para --hoy: {args.hoy} (use AAAA-MM-DD).")
            return 1

    os.environ.setdefault("LOG_LEVEL", "WARNING")
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        usuario = db.execute(
            select(Usuario).where(Usuario.email == EMAIL_DEMO)
        ).scalar_one_or_none()
        if usuario is None:
            print("La cuenta demo no existe en esta base de datos.")
            db.rollback()
            return 1

        resultado = cuadrar_saldos_demo(
            db, usuario.id, fecha_hoy, aplicar=False
        )
        filas = resultado["filas"]
        pendientes = resultado["pendientes"]
        modo = "APLICAR" if args.aplicar else "SIMULACIÓN"
        imprimir_tabla_cuadre(filas, fecha_hoy, modo)
        print(f"Movimientos con fecha ya llegada sin aplicar: {pendientes}")

        if not args.aplicar:
            db.rollback()
            print("Simulación finalizada: no se guardaron cambios.")
            return 0

        if pendientes > 0:
            db.rollback()
            print(
                "FRENO: hay movimientos con fecha que ya llegó sin aplicar; "
                "corré primero --ponerse-al-dia."
            )
            return 1

        con_diferencia = [f for f in filas if f["diferencia"] != CERO]
        if not con_diferencia:
            db.rollback()
            print("No hay diferencias para aplicar.")
            return 0

        try:
            respuesta = input('Escribí "SI" para aplicar el cuadre en la cuenta demo: ')
        except EOFError:
            respuesta = ""

        if respuesta.strip() != "SI":
            db.rollback()
            print("Operación cancelada: no se guardaron cambios.")
            return 0

        cuadrar_saldos_demo(db, usuario.id, fecha_hoy, aplicar=True)
        db.commit()
        print(f"Cuadre aplicado sobre {len(con_diferencia)} billetera(s).")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
