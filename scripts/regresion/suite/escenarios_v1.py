# -*- coding: utf-8 -*-
"""
scripts/regresion/suite/escenarios_v1.py

Escenarios V1.1 a V1.4 de la suite de regresión de WhatsApp.
"""
from __future__ import annotations

import time
from unittest.mock import patch

from sqlalchemy import select, text

from app.models.conversacion_wpp import ConversacionWpp
from app.routers.whatsapp_ia import _procesar_webhook_whatsapp_sync
from app.services import ai_service
from scripts.regresion.suite.comun import (
    TELEFONO_TEST,
    USUARIO_PRUEBAS_EMAIL,
    make_payload,
    run_isolated,
)


def _crear_mock_ia():
    ia_llamada = [False]

    def _mock_procesar(*args, **kwargs):
        ia_llamada[0] = True
        return {
            "intent": "desconocido",
            "entidades": {},
            "confianza": 0.5,
            "slot_filling": False,
            "datos_faltantes": [],
            "respuesta_usuario": "IA",
        }

    return ia_llamada, _mock_procesar


def _preparar_wpp(conn, uid) -> None:
    conn.execute(
        text(
            "UPDATE conversaciones_wpp SET slot_filling_activo = false, "
            "accion_ejecutada = 'test' WHERE usuario_id = :uid"
        ),
        {"uid": uid},
    )


def _ultima_intent(session, uid) -> str:
    conv = session.execute(
        select(ConversacionWpp)
        .where(ConversacionWpp.usuario_id == uid)
        .order_by(ConversacionWpp.fecha.desc())
        .limit(1)
    ).scalar_one_or_none()
    return conv.intent_detectado if conv and conv.intent_detectado else ""


def _correr_wpp_v1(datos, mensaje: str, incluir_todo: bool = False) -> str:
    u = datos[USUARIO_PRUEBAS_EMAIL]["usuario"]

    def test(conn, Session, respuestas):
        _preparar_wpp(conn, u.id)
        ia_flag, mock_ia = _crear_mock_ia()
        respuestas.clear()
        with patch.object(ai_service, "procesar_mensaje", side_effect=mock_ia):
            _procesar_webhook_whatsapp_sync(
                make_payload(TELEFONO_TEST, mensaje),
                time.perf_counter(),
            )
        r1 = respuestas[-1][1] if respuestas else ""
        primera = r1.split("\n")[0] if r1 else ""
        s = Session()
        intent = _ultima_intent(s, u.id)
        if ia_flag[0]:
            raise AssertionError(
                f"Escenario V1 llegó a la IA cuando debía ser determinístico: {mensaje}"
            )
        if incluir_todo:
            cuerpo = " / ".join(line.strip() for line in r1.splitlines() if line.strip())
            return f"Intent: {intent} | Respuesta: {cuerpo} | Llegó a la IA: {ia_flag[0]}"
        return f"Intent: {intent} | Primera línea: {primera} | Llegó a la IA: {ia_flag[0]}"

    return run_isolated(test)


def v1_caso_1(datos):
    """V1.1: 'me conviene de una 500 mil o 12 cuotas de 50 mil' sin IA."""
    return _correr_wpp_v1(datos, "me conviene de una 500 mil o 12 cuotas de 50 mil")


def v1_caso_2(datos):
    """V1.2: 'me conviene US$1000 de contado o 12 cuotas de 130 mil' con dólar oficial."""
    return _correr_wpp_v1(
        datos,
        "me conviene US$1000 de contado o 12 cuotas de 130 mil",
        incluir_todo=True,
    )


def v1_caso_3(datos):
    """V1.3: 'me puedo permitir algo de medio palo?' sin IA."""
    return _correr_wpp_v1(datos, "me puedo permitir algo de medio palo?")


def v1_caso_4(datos):
    """V1.4: 'me conviene 6 csi o 300 mil contado' sin IA."""
    return _correr_wpp_v1(datos, "me conviene 6 csi o 300 mil contado")
