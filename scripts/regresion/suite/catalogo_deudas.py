# -*- coding: utf-8 -*-
"""
scripts/regresion/suite/catalogo_deudas.py

Escenarios P24.1 a P24.12 de la suite de regresión de WhatsApp: deudas (bloque 7.1), todos sin
IA. Cada uno es una charla completa que termina en rollback; lo que se compara es lo que
contesta el bot, un mensaje al lado del otro (" | ") y cada renglón separado con " / ".
"""
from __future__ import annotations

from contextlib import ExitStack
import time
from decimal import Decimal
from typing import Any, Callable, Optional
from unittest.mock import patch

from sqlalchemy import select, text

from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
)
from app.models.usuario import Moneda
from app.routers.whatsapp_ia import _procesar_webhook_whatsapp_sync
from app.schemas.transaccion import TransaccionCreate
from app.services import transaccion_service
from app.utils.fecha import hoy_argentina
from scripts.regresion.suite.comun import (
    TELEFONO_TEST,
    USUARIO_PRUEBAS_EMAIL,
    make_payload,
    run_isolated,
)

# Avisos que suman una línea según los datos de la cuenta y del día: acá se prueban las deudas
_AVISOS = (
    "agregar_aviso_personas", "agregar_recordatorio_pagos", "agregar_aviso_fin_de_mes",
    "agregar_aviso_plazo_fijo",
)
PRESTAMO = "saqué un préstamo de 600 mil en 12 cuotas de 65 mil en galicia"


def _ia_prohibida(*args, **kwargs):
    raise RuntimeError("Un escenario de deudas no debe llegar a la IA")


def _preparar(conn, usuario_id, galicia_id) -> None:
    """Sin preguntas a medias y con plata en Galicia (todo vuelve atrás con el rollback)."""
    conn.execute(
        text(
            "UPDATE conversaciones_wpp SET slot_filling_activo = false, "
            "accion_ejecutada = 'test_deudas' WHERE usuario_id = :uid"
        ),
        {"uid": usuario_id},
    )
    conn.execute(
        text("UPDATE billeteras SET saldo_actual = 1000000 WHERE id = :bid"), {"bid": galicia_id}
    )


def _charla(datos: dict[str, Any], *mensajes: str, antes: Optional[Callable] = None) -> str:
    """Manda los mensajes uno por uno y devuelve todo lo que contestó el bot."""
    usuario = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]
    galicia = datos[USUARIO_PRUEBAS_EMAIL]["billeteras"]["Galicia"]

    def _run(conn, Session, respuestas):
        _preparar(conn, usuario.id, galicia.id)
        if antes is not None:
            antes(Session, usuario.id, galicia.id)
        respuestas.clear()
        with ExitStack() as parches:
            parches.enter_context(
                patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida)
            )
            for aviso in _AVISOS:
                parches.enter_context(patch(f"app.routers.whatsapp_ia.{aviso}", return_value=False))
            for mensaje in mensajes:
                _procesar_webhook_whatsapp_sync(
                    make_payload(TELEFONO_TEST, mensaje), time.perf_counter()
                )
        return " | ".join(" / ".join(t.split("\n")) for _numero, t in respuestas)

    return run_isolated(_run)


def _gasto_cena(Session, usuario_id, galicia_id) -> None:
    sesion = Session()
    try:
        sub = sesion.execute(
            select(Subcategoria).where(Subcategoria.nombre == "Restaurantes")
        ).scalars().first()
        transaccion_service.crear_transaccion(
            sesion, usuario_id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO, monto=Decimal("60000.00"), moneda=Moneda.ARS,
                fecha=hoy_argentina(), descripcion="Cena de la suite", categoria_id=sub.categoria_id,
                subcategoria_id=sub.id, metodo_pago=MetodoPago.DEBITO,
                billetera_id=galicia_id, origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            ),
        )
        sesion.commit()
    finally:
        sesion.close()


# (nombre, mensajes, lo que tiene que contestar, preparación)
_CASOS: tuple[tuple[str, tuple[str, ...], str, Optional[Callable]], ...] = (
    (
        "me prestó mi viejo y cuánto le debo",
        ("mi viejo me prestó 200 mil en galicia", "sí", "cuánto le debo a mi viejo"),
        "Listo, anoté que tu viejo te prestó $200.000. | Le debés $200.000 a tu viejo.",
        None,
    ),
    (
        "le presté a Juan, me devolvió una parte y quién me debe",
        (
            "le presté 50 lucas a Juan desde galicia", "sí",
            "Juan me devolvió 20 mil en galicia", "sí", "quién me debe",
        ),
        "Te debe $30.000. | Te deben $30.000: / - Juan: $30.000",
        None,
    ),
    (
        "me devolvieron algo que no estaba anotado queda saldado",
        ("Ana me devolvió 5 mil en galicia", "sí"),
        "Listo, anoté que Ana te devolvió $5.000. / Ya no te debe nada.",
        None,
    ),
    (
        "préstamo con la cuota real",
        (PRESTAMO, "sí"),
        "Listo, anoté tu préstamo de Galicia: 12 cuotas de $65.000.",
        None,
    ),
    (
        "decir que no a una deuda no anota nada",
        ("le presté 50 lucas a Juan desde galicia", "no", "quién me debe"),
        "Listo, no lo anoto. | No tenés anotado que alguien te deba plata.",
        None,
    ),
    (
        "una deuda que ya venía y después se perdona",
        ("Juan me debe 20 mil", "sí", "le perdoné la deuda a Juan", "sí"),
        "Listo, anoté que le perdonaste $20.000 a Juan. / Ya no te debe nada.",
        None,
    ),
    (
        "dividir un gasto anotado entre tres",
        ("dividí la cena de la suite con Juan y Ana", "sí"),
        "Cena de la suite: $60.000. / ¿Lo divido con Juan y Ana: $20.000 cada uno? | "
        "Listo, tu parte de Cena de la suite es $20.000. / "
        "Te deben su parte: Juan $20.000 y Ana $20.000.",
        _gasto_cena,
    ),
    (
        "borrar una deuda por WhatsApp manda a la web",
        ("le presté 50 lucas a Juan desde galicia", "sí", "borrá eso"),
        "Las deudas no se borran por acá. Hacelo en miargentum.com",
        None,
    ),
    (
        "me faltan 100 mil compara las opciones",
        ("me faltan 100 mil, ¿qué me conviene?",),
        "$100.000 hasta que cobres, de la que menos cuesta a la que más:",
        None,
    ),
    (
        "qué pasa si no pago la tarjeta",
        ("¿qué pasa si no pago la tarjeta?",),
        "Con un banco o una tarjeta se suman intereses por cada día de atraso.",
        None,
    ),
    (
        "cómo salgo de las deudas sin deudas y con un préstamo",
        ("¿cómo salgo de las deudas?", PRESTAMO, "sí", "si pongo 50 mil más por mes, ¿cuándo termino?"),
        "Con $50.000 más por mes terminás en ",
        None,
    ),
    (
        "cancelar un préstamo antes de tiempo",
        (PRESTAMO, "sí", "cancelé el préstamo con 620 mil", "sí"),
        "Listo, anoté que cancelaste tu préstamo de Galicia con $620.000. / No salen más cuotas.",
        None,
    ),
)


def entradas_deudas(datos: dict[str, Any]) -> list[dict[str, Any]]:
    """Las entradas P24.1 a P24.12 del catálogo."""
    return [
        {
            "id": f"P24.{n}",
            "punto": "Punto 24",
            "match": "contiene",
            "nombre": nombre,
            "ejecutar": lambda m=mensajes, a=antes: _charla(datos, *m, antes=a),
            "esperado": esperado,
        }
        for n, (nombre, mensajes, esperado, antes) in enumerate(_CASOS, 1)
    ]
