"""
Pregunta y respuesta de "¿Cuál cobraste?" cuando faltan dos o más cobros (sueldos S6).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.models.conversacion_wpp import ConversacionWpp
from app.routers.whatsapp.cobros_flujos_wpp import (
    OPCIONES_MAXIMAS,
    TEXTO_NO_ANOTO,
    TEXTO_NUMERO_FUERA,
    _concepto_compatible,
    cancelar,
    cerrar_y_seguir,
    elegir_en_lista,
    estado_cobro,
    etiquetas_cobros,
    guardar,
    registrar_cobro,
)
from app.routers.whatsapp.cobros_texto_wpp import concepto_dicho
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.detectors import _es_cancelacion
from app.services import preguntas_cobro_service


def preguntar_cual(
    ctx: ContextoMensaje,
    monto: Decimal,
    moneda: str | None,
    fecha: date | None,
    respuesta: str,
    texto: str,
    hoy: date,
    preg_id: UUID | None = None,
    texto_monto: str | None = None,
) -> bool:
    """Pregunta cuál de los cobros pendientes entró si faltan dos o más; si no, False."""
    lista = preguntas_cobro_service.cobros_que_faltan(ctx.db, ctx.usuario, hoy, moneda)
    if len(lista) < 2:
        return False
    mostrados = lista[:OPCIONES_MAXIMAS]
    etiquetas = etiquetas_cobros(mostrados)
    lineas = ["¿Cuál cobraste?"]
    lineas.extend(f"{i}. {et}" for i, et in enumerate(etiquetas, 1))
    lineas.append(f"{len(etiquetas) + 1}. Es otro cobro")
    est = estado_cobro(
        "cual_cobraste",
        monto=str(monto),
        moneda=moneda,
        fecha=fecha.isoformat() if fecha is not None else None,
        respuesta=respuesta,
        texto=texto,
        texto_monto=texto_monto,
        pregunta_id=str(preg_id) if preg_id is not None else None,
        opciones=[str(c.cobro_id) for c in mostrados],
        etiquetas=etiquetas,
    )
    guardar(ctx, "\n".join(lineas), est)
    return True


def responder_cual(
    ctx: ContextoMensaje,
    conv: ConversacionWpp,
    estado: dict[str, Any],
    texto: str,
    hoy: date,
) -> bool:
    """Procesa la respuesta a '¿Cuál cobraste?' y delega el alta a registrar_cobro."""
    if _es_cancelacion(texto):
        return cancelar(ctx, conv, TEXTO_NO_ANOTO)
    etiquetas, opciones = estado.get("etiquetas") or [], estado.get("opciones") or []
    elec = elegir_en_lista(
        texto, etiquetas, ("es otro cobro", "otro cobro", "otro", "ninguno")
    )
    if elec == "fuera":
        conv.slot_filling_activo = False
        guardar(ctx, TEXTO_NUMERO_FUERA.format(n=len(etiquetas) + 1), estado)
        return True
    if elec is None:
        conc = concepto_dicho(texto)
        if conc is not None:
            coinciden = [
                i
                for i, et in enumerate(etiquetas)
                if _concepto_compatible(conc, et.split(",")[0])
            ]
            if len(coinciden) == 1:
                elec = coinciden[0]
    if elec is None or elec == "no_puede":
        return cerrar_y_seguir(ctx, conv)

    conv.slot_filling_activo = False
    conv.accion_ejecutada = "respondida"
    ctx.db.commit()

    monto = Decimal(estado["monto"])
    moneda = estado.get("moneda")
    fecha = date.fromisoformat(estado["fecha"]) if estado.get("fecha") else None
    respuesta = estado.get("respuesta") or "si"
    texto_orig = estado.get("texto") or texto
    texto_monto = estado.get("texto_monto")
    pid_raw = estado.get("pregunta_id")
    preg_id = UUID(pid_raw) if pid_raw else None

    if elec == "ultima":
        return registrar_cobro(
            ctx,
            monto,
            moneda,
            fecha,
            respuesta,
            None,
            texto_orig,
            hoy=hoy,
            preg_id=preg_id,
            texto_monto=texto_monto,
            sin_pregunta=True,
        )
    return registrar_cobro(
        ctx,
        monto,
        moneda,
        fecha,
        respuesta,
        None,
        texto_orig,
        hoy=hoy,
        preg_id=preg_id,
        texto_monto=texto_monto,
        cobro_id=UUID(opciones[elec]),
    )
