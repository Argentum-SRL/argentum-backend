# -*- coding: utf-8 -*-
"""
scripts/regresion/suite/catalogo_k5.py

Escenarios K5.1 a K5.6 de la suite de regresión de WhatsApp (todos sin IA).
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from sqlalchemy import select, text

from app.models.billetera import Billetera, EstadoBilletera
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.routers.whatsapp_ia import _procesar_webhook_whatsapp_sync
from scripts.regresion.suite.comun import (
    TELEFONO_TEST,
    USUARIO_PRUEBAS_EMAIL,
    make_payload,
    make_payload_interactive,
    run_isolated,
)


def _ia_prohibida(*args, **kwargs):
    raise RuntimeError("Escenario K5 no debe invocar ai_service.procesar_mensaje")


def _limpiar_estado_usuario(conn, uid) -> None:
    conn.execute(
        text(
            "UPDATE conversaciones_wpp SET slot_filling_activo = false, "
            "accion_ejecutada = 'test_k5' WHERE usuario_id = :uid"
        ),
        {"uid": uid},
    )


def k5_caso_1(datos: dict[str, Any]) -> str:
    """K5.1: 'ayuda' devuelve el texto exacto del menú sin IA."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, "ayuda"), time.perf_counter()
            )
        return respuestas[-1][1] if respuestas else ""

    return run_isolated(_run)


def k5_caso_2(datos: dict[str, Any]) -> str:
    """K5.2: '?' devuelve el texto exacto del menú sin IA."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, "?"), time.perf_counter()
            )
        return respuestas[-1][1] if respuestas else ""

    return run_isolated(_run)


def k5_caso_3(datos: dict[str, Any]) -> str:
    """K5.3: tocar el renglón 'gasto' de la ayuda devuelve su ejemplo exacto sin IA."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload_interactive(
                    TELEFONO_TEST,
                    tipo="list_reply",
                    item_id="k5|ayuda|gasto",
                    title="Anotar un gasto",
                ),
                time.perf_counter(),
            )
        return respuestas[-1][1] if respuestas else ""

    return run_isolated(_run)


def k5_caso_4(datos: dict[str, Any]) -> str:
    """K5.4: transferencia con lista 'Elegir cuenta' y toque en renglón 2 (k5|op|2)."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        db = Session()
        # Asegurar al menos 5 cuentas ARS (4 candidatas al transferir a Santander -> lista)
        ahora = datetime.now(timezone.utc)
        for nom in ("Brubank K5", "Mercado Pago K5"):
            db.add(
                Billetera(
                    id=uuid.uuid4(),
                    usuario_id=u.id,
                    nombre=nom,
                    moneda=Moneda.ARS,
                    saldo_inicial=Decimal("200000.00"),
                    saldo_actual=Decimal("200000.00"),
                    es_principal=False,
                    es_efectivo=False,
                    estado=EstadoBilletera.ACTIVA,
                    fecha_creacion=ahora,
                )
            )
        db.commit()

        tr_antes = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )

        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, "pasé 20000 a santander"),
                time.perf_counter(),
            )
            resp_menu = respuestas[-1][1] if respuestas else ""

            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload_interactive(
                    TELEFONO_TEST,
                    tipo="list_reply",
                    item_id="k5|op|2",
                    title="Opción 2",
                ),
                time.perf_counter(),
            )
            resp_fin = respuestas[-1][1] if respuestas else ""

        tr_despues = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )
        db.close()
        return (
            f"Menu: {'¿Desde qué cuenta pasaste' in resp_menu} | "
            f"Confirmado: {'Listo. Pasaste $20.000' in resp_fin} | "
            f"Nuevas tr: {tr_despues - tr_antes}"
        )

    return run_isolated(_run)


def k5_caso_5(datos: dict[str, Any]) -> str:
    """K5.5: compra de dólares y toque en botón Sí (k5|si)."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        conn.execute(
            text(
                "UPDATE billeteras SET es_principal = (nombre = 'Galicia') "
                "WHERE usuario_id = :uid"
            ),
            {"uid": u.id},
        )
        db = Session()
        tr_antes = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )
        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, "compré 100 dólares a 1500"),
                time.perf_counter(),
            )
            resp_prop = respuestas[-1][1] if respuestas else ""

            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload_interactive(
                    TELEFONO_TEST,
                    tipo="button_reply",
                    item_id="k5|si",
                    title="Sí",
                ),
                time.perf_counter(),
            )
            resp_conf = respuestas[-1][1] if respuestas else ""

        tr_despues = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )
        db.close()
        return (
            f"Propuesta: {'¿Anoto la compra?' in resp_prop} | "
            f"Confirmado: {'Listo. Compraste US$100' in resp_conf} | "
            f"Nuevas tr: {tr_despues - tr_antes}"
        )

    return run_isolated(_run)


def k5_caso_6(datos: dict[str, Any]) -> str:
    """K5.6: compra de dólares y toque en botón No (k5|no)."""
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def _run(conn, Session, respuestas):
        _limpiar_estado_usuario(conn, u.id)
        conn.execute(
            text(
                "UPDATE billeteras SET es_principal = (nombre = 'Galicia') "
                "WHERE usuario_id = :uid"
            ),
            {"uid": u.id},
        )
        db = Session()
        tr_antes = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )
        with patch("app.services.ai_service.procesar_mensaje", side_effect=_ia_prohibida):
            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, "compré 100 dólares a 1500"),
                time.perf_counter(),
            )
            resp_prop = respuestas[-1][1] if respuestas else ""

            respuestas.clear()
            _procesar_webhook_whatsapp_sync(
                make_payload_interactive(
                    TELEFONO_TEST,
                    tipo="button_reply",
                    item_id="k5|no",
                    title="No",
                ),
                time.perf_counter(),
            )
            resp_cancel = respuestas[-1][1] if respuestas else ""

        tr_despues = len(
            db.execute(
                select(TransferenciaInterna.id).where(
                    TransferenciaInterna.usuario_id == u.id
                )
            ).scalars().all()
        )
        db.close()
        return (
            f"Propuesta: {'¿Anoto la compra?' in resp_prop} | "
            f"Cancelado: {resp_cancel} | "
            f"Nuevas tr: {tr_despues - tr_antes}"
        )

    return run_isolated(_run)


def entradas_k5(datos: dict[str, Any]) -> list[dict[str, Any]]:
    """Retorna las entradas de catálogo para los escenarios K5.1 a K5.6."""
    return [
        {
            "id": "K5.1",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "ayuda abre menú Ver funciones sin IA",
            "ejecutar": lambda: k5_caso_1(datos),
            "esperado": "Esto es lo que puedo hacer. Tocá una y te muestro un ejemplo.",
        },
        {
            "id": "K5.2",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "? abre menú Ver funciones sin IA",
            "ejecutar": lambda: k5_caso_2(datos),
            "esperado": "Esto es lo que puedo hacer. Tocá una y te muestro un ejemplo.",
        },
        {
            "id": "K5.3",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "tocar renglón gasto de ayuda responde ejemplo exacto",
            "ejecutar": lambda: k5_caso_3(datos),
            "esperado": (
                "Escribime el gasto como lo dirías: _gasté 5000 en el kiosco_ "
                "o _cena 60 dólares_."
            ),
        },
        {
            "id": "K5.4",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "transferencia con lista Elegir cuenta y toque en renglón 2",
            "ejecutar": lambda: k5_caso_4(datos),
            "esperado": "Menu: True | Confirmado: True | Nuevas tr: 1",
        },
        {
            "id": "K5.5",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "compra de dólares confirmada tocando botón Sí",
            "ejecutar": lambda: k5_caso_5(datos),
            "esperado": "Propuesta: True | Confirmado: True | Nuevas tr: 1",
        },
        {
            "id": "K5.6",
            "punto": "Punto K5",
            "match": "exacto",
            "nombre": "compra de dólares cancelada tocando botón No",
            "ejecutar": lambda: k5_caso_6(datos),
            "esperado": "Propuesta: True | Cancelado: Listo, cancelado. | Nuevas tr: 0",
        },
    ]
