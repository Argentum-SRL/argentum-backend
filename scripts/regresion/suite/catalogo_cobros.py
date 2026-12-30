# -*- coding: utf-8 -*-
"""
scripts/regresion/suite/catalogo_cobros.py

Escenarios P25.1 a P25.10 de la suite de regresión de WhatsApp: cobros (sueldos S5),
todos sin IA. Mismo molde que catalogo_deudas.py.
"""
from __future__ import annotations

from contextlib import ExitStack
import time
from typing import Any, Callable, Optional
from unittest.mock import patch

from sqlalchemy import text

from app.routers.whatsapp_ia import _procesar_webhook_whatsapp_sync
from scripts.regresion.suite.comun import (
    TELEFONO_TEST,
    USUARIO_PRUEBAS_EMAIL,
    make_payload,
    run_isolated,
)

_AVISOS = (
    "agregar_aviso_personas",
    "agregar_recordatorio_pagos",
    "agregar_aviso_fin_de_mes",
    "agregar_aviso_plazo_fijo",
    "agregar_ya_cobraste",
)


def _ia_prohibida(*args, **kwargs):
    raise RuntimeError("Un escenario de cobros no debe llegar a la IA")


def _preparar(conn, usuario_id) -> None:
    """Deja al usuario limpio de cobros y slots pendientes (vuelve atrás con rollback)."""
    conn.execute(
        text(
            "UPDATE conversaciones_wpp SET slot_filling_activo = false, "
            "accion_ejecutada = 'test_cobros' WHERE usuario_id = :uid"
        ),
        {"uid": usuario_id},
    )
    conn.execute(text("DELETE FROM respuestas_cobro WHERE usuario_id = :uid"), {"uid": usuario_id})
    conn.execute(text("DELETE FROM cobros_persona WHERE usuario_id = :uid"), {"uid": usuario_id})
    conn.execute(text("DELETE FROM inicios_mes WHERE usuario_id = :uid"), {"uid": usuario_id})
    conn.execute(
        text("DELETE FROM patrones_persona WHERE usuario_id = :uid AND tema = 'cobro'"),
        {"uid": usuario_id},
    )
    conn.execute(
        text(
            "DELETE FROM transacciones WHERE usuario_id = :uid AND tipo = 'ingreso' "
            "AND movimiento_deuda_id IS NULL AND reintegro_de_id IS NULL"
        ),
        {"uid": usuario_id},
    )
    conn.execute(
        text("UPDATE usuarios SET mes_modo = 'fijo' WHERE id = :uid"),
        {"uid": usuario_id},
    )


def _charla(datos: dict[str, Any], *mensajes: str, antes: Optional[Callable] = None) -> str:
    """Manda los mensajes uno por uno y devuelve todo lo que contestó el bot."""
    usuario = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _preparar(conn, usuario.id)
        if antes is not None:
            antes(Session, usuario.id)
        respuestas.clear()
        with ExitStack() as parches:
            parches.enter_context(
                patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida)
            )
            for aviso in _AVISOS:
                parches.enter_context(
                    patch(f"app.routers.whatsapp_ia.{aviso}", return_value=False)
                )
            for mensaje in mensajes:
                _procesar_webhook_whatsapp_sync(
                    make_payload(TELEFONO_TEST, mensaje), time.perf_counter()
                )
        return " | ".join(" / ".join(t.split("\n")) for _numero, t in respuestas)

    return run_isolated(_run)


_CASOS: tuple[tuple[str, tuple[str, ...], str, Optional[Callable]], ...] = (
    (
        "cuando cobro sin datos",
        ("¿cuándo cobro?",),
        "Todavía no sé cuándo cobrás. / Contame, por ejemplo: _cobro del 1 al 10_.",
        None,
    ),
    (
        "configurar cobro del 1 al 10 y repetirlo",
        ("cobro del 1 al 10", "sí", "cobro del 1 al 10"),
        "¿Cobrás entre el 1 y el 10? | Listo, guardé que cobrás entre el 1 y el 10. | "
        "Ya lo tengo así: cobrás entre el 1 y el 10.",
        None,
    ),
    (
        "corregir propuesta de forma con otro día",
        ("cobro el 5", "no, el 6", "sí"),
        "¿Cobrás el 5 de cada mes? | ¿Cobrás el 6 de cada mes? | "
        "Listo, guardé que cobrás el 6 de cada mes.",
        None,
    ),
    (
        "tengo dos trabajos paso a paso",
        ("tengo dos trabajos", "del 1 al 10", "los viernes", "1"),
        "Contame cómo cobrás el primero, así: _cobro del 1 al 10_. | "
        "El primero, entre el 1 y el 10. / Contame cómo cobrás el segundo, así: _cobro los viernes_. | "
        "El segundo, todos los viernes. / ¿Con cuál arranca tu mes? / 1. El primero / "
        "2. Siempre el mismo día | Listo, guardé tus dos cobros. / Tu mes arranca cuando cobrás.",
        None,
    ),
    (
        "me deben la quincena y todavía no cobré no anotan nada",
        ("me deben la quincena", "este mes no cobro"),
        "Listo, no anoté nada. / Cuando cobres, contame, así: _cobré 850 mil ayer_. | "
        "Listo, no anoté nada.",
        None,
    ),
    (
        "cobré sin monto y cancelar con no sé",
        ("cobré", "no sé"),
        "¿Cuánto cobraste? | Listo, no lo anoto.",
        None,
    ),
    (
        "me pagaron la mitad sin monto pregunta cuánto y cancela",
        ("me pagaron la mitad", "cancelar"),
        "¿Cuánto te pagaron? | Listo, no lo anoto.",
        None,
    ),
    (
        "vale dudoso y adelanto sin monto",
        ("me dieron un vale de 50 mil", "sí"),
        "¿Es un adelanto de sueldo de $50.000? | ",
        None,
    ),
    (
        "cambié de trabajo marca terminado el cobro",
        ("cobro el 5", "sí", "cambié de trabajo", "sí"),
        "Listo, ya no lo espero. / Contame cómo cobrás ahora, así: _cobro del 1 al 10_.",
        None,
    ),
    (
        "mes arranca cuando cobro, siempre el 1 y precio de trabajo",
        (
            "cobro el 5", "sí",
            "que mi mes arranque cuando cobro", "sí",
            "que arranque siempre el 1", "sí",
            "cobro 500 por el corte", "no",
        ),
        "¿Querés que arranque cuando cobrás? | Listo, tu mes arranca cuando cobrás. | "
        "Ahora tu mes arranca cuando cobrás. / ¿Querés que arranque siempre el 1 de cada mes? | "
        "Listo, tu mes arranca siempre el 1. | "
        "¿Anoto que cobraste $500? | Listo, no lo anoto.",
        None,
    ),
)


def entradas_cobros(datos: dict[str, Any]) -> list[dict[str, Any]]:
    """Las entradas P25.1 a P25.10 del catálogo."""
    return [
        {
            "id": f"P25.{n}",
            "punto": "Punto 25",
            "match": "contiene",
            "nombre": nombre,
            "ejecutar": lambda m=mensajes, a=antes: _charla(datos, *m, antes=a),
            "esperado": esperado,
        }
        for n, (nombre, mensajes, esperado, antes) in enumerate(_CASOS, 1)
    ]
