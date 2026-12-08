# -*- coding: utf-8 -*-
"""
Metas con cuentas por WhatsApp (fase_vc4d, decisiones 4A, 14A y 20A).

Unir: "uní la meta viaje con galicia ahorro" une el apartado o la cuenta de inversión a
la meta. Si la meta tiene aportes de antes y todavía no tiene cuentas, pregunta una vez
"¿La plata que ya juntaste para Viaje está en Galicia · Ahorro?" (Sí o No), como la web.
Aportar: en una meta con cuentas, el aporte es un pase de la cuenta elegida a una cuenta
de la meta (no es un gasto de Ahorro), igual que el pase de la web (V3b).
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.meta import Meta
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.routers.whatsapp.alta_cuenta_wpp import _guardar
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.routers.whatsapp.db_lookups import (
    _buscar_meta_activa_por_nombre,
    _buscar_slot_filling_activo,
)
from app.routers.whatsapp.detectors import _es_cancelacion, _es_confirmacion
from app.routers.whatsapp.transferencias_texto import normalizar_basico
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import metas_cuentas_service, plazo_fijo_service, transferencia_service
from app.utils import fecha as fecha_utils
from app.utils.texto import normalizar_texto

INTENT_ORIGEN_UNIR = "unir_meta"
TEXTO_CUENTA_NO_ENCONTRADA = "No encontré esa cuenta. Decime su nombre, así: _Galicia Ahorro_."

_RX_UNIR = re.compile(
    r"^(?:che\s+)?(?:uni|une|unir|unime|vincula|vincular|vinculame|asocia|asociar"
    r"|conecta|conectar|junta|juntar)\s+(?P<a>.+?)\s+(?:con|a|al)\s+(?P<b>.+)$"
)
_RX_META = re.compile(r"^(?:la\s+|mi\s+)?meta\s+(?:de\s+|del\s+|para\s+)?(?P<n>.+)$")
_RX_CUENTA = re.compile(
    r"^(?:el\s+|la\s+|mi\s+)?(?:apartado|reserva|cuenta|plazo\s+fijo)?\s*(?:de\s+)?(?P<n>.*)$"
)


def detectar_unir(mensaje: str) -> dict | None:
    """'uní la meta X con Y' o 'uní Y a la meta X': {"meta", "cuenta"} o None."""
    norm = normalizar_basico(mensaje).strip(" .!¡")
    m = _RX_UNIR.match(norm)
    if not m:
        return None
    a, b = m.group("a").strip(), m.group("b").strip()
    m_a, m_b = _RX_META.match(a), _RX_META.match(b)
    if m_a and not m_b:
        meta, cuenta = m_a.group("n"), b
    elif m_b and not m_a:
        meta, cuenta = m_b.group("n"), a
    else:
        return None
    cuenta = _RX_CUENTA.match(cuenta).group("n").strip()
    if not meta.strip() or not cuenta:
        return None
    return {"meta": meta.strip(), "cuenta": cuenta}


def _sin_punto(texto: str) -> str:
    """Nombre para comparar: sin tildes ni el punto del medio ('Galicia · Ahorro')."""
    return " ".join(normalizar_texto(texto.replace("·", " ")).split())


def buscar_cuenta(db: Session, usuario_id: Any, texto: str) -> list[Billetera]:
    """Cuentas activas que nombra el texto: nombre visible, nombre o parte del nombre."""
    t = _sin_punto(texto)
    cuentas = db.execute(
        select(Billetera).where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
    ).scalars().all()
    for pred in (
        lambda c: _sin_punto(c.nombre_visible) == t,
        lambda c: _sin_punto(c.nombre) == t,
        lambda c: re.search(rf"\b{re.escape(_sin_punto(c.nombre))}\b", t) is not None,
    ):
        elegidas = [c for c in cuentas if pred(c)]
        if elegidas:
            return elegidas
    return []


def _unir(
    ctx: ContextoMensaje, meta: Meta, cuenta: Billetera, plata_ya: bool | None
) -> None:
    """Une la cuenta a la meta y responde (o el motivo si no se puede)."""
    try:
        metas_cuentas_service.unir_cuenta(
            ctx.db, ctx.usuario.id, meta.id, cuenta.id, plata_ya, commit=False
        )
    except HTTPException as exc:
        ctx.db.rollback()
        _guardar(ctx, str(exc.detail), None, "unir_meta")
        return
    _guardar(ctx, f"Listo. Uní {nombre_wpp(cuenta)} a tu meta {meta.nombre}.", None, "unir_meta")


def manejar_unir_meta(ctx: ContextoMensaje) -> bool:
    """Pedido de unir una cuenta a una meta: une, pregunta por los aportes o explica."""
    if not ctx.usuario or not ctx.mensaje_texto:
        return False
    pedido = detectar_unir(ctx.mensaje_texto)
    if pedido is None:
        return False
    db = ctx.db
    uid = ctx.usuario.id
    meta, estado_meta, _ = _buscar_meta_activa_por_nombre(uid, pedido["meta"], db)
    if estado_meta == "no_metas":
        _guardar(ctx, "No tenés metas activas.", None, "unir_meta")
        return True
    if meta is None:
        texto = f"No encontré la meta {pedido['meta']}. Preguntame _mis metas_ para verlas."
        _guardar(ctx, texto, None, "unir_meta")
        return True
    cuentas = buscar_cuenta(db, uid, pedido["cuenta"])
    if len(cuentas) != 1:
        _guardar(ctx, TEXTO_CUENTA_NO_ENCONTRADA, None, "unir_meta")
        return True
    cuenta = cuentas[0]
    if metas_cuentas_service.pregunta_aportes_viejos(db, meta):
        estado = {
            "intent_origen": INTENT_ORIGEN_UNIR,
            "meta_id": str(meta.id),
            "billetera_id": str(cuenta.id),
            "datos_faltantes": ["aportes_viejos"],
        }
        texto = (
            f"¿La plata que ya juntaste para {meta.nombre} "
            f"está en {nombre_wpp(cuenta)}?"
        )
        _guardar(ctx, texto, estado, "unir_meta")
        return True
    _unir(ctx, meta, cuenta, None)
    return True


def manejar_respuesta_unir(ctx: ContextoMensaje) -> bool:
    """Sí o No a la plata de antes: une la cuenta. Otra cosa: sigue su camino."""
    if not ctx.usuario:
        return False
    db = ctx.db
    conv = _buscar_slot_filling_activo(ctx.usuario.id, db)
    if conv is None or not isinstance(conv.slot_filling_estado, dict):
        return False
    estado = conv.slot_filling_estado
    if estado.get("intent_origen") != INTENT_ORIGEN_UNIR:
        return False
    conv.slot_filling_activo = False
    texto = (ctx.mensaje_texto or "").strip()
    if _es_confirmacion(texto) or texto == "1":
        plata_ya = True
    elif _es_cancelacion(texto) or texto == "2":
        plata_ya = False
    else:
        db.commit()
        return False
    meta = db.get(Meta, UUID(str(estado["meta_id"])))
    cuenta = db.get(Billetera, UUID(str(estado["billetera_id"])))
    conv.accion_ejecutada = "unir_meta"
    _unir(ctx, meta, cuenta, plata_ya)
    return True


def cuenta_meta_para(db: Session, meta: Meta, moneda: Moneda) -> Billetera | None:
    """Cuenta de la meta que recibe un aporte en esa moneda (la primera que no es plazo fijo)."""
    for c in metas_cuentas_service.cuentas_de_meta(db, meta.id):
        if c.moneda == moneda and not plazo_fijo_service.es_plazo_fijo(c):
            return c
    return None


def aportar_con_pase(
    db: Session, usuario_id: UUID, meta: Meta, origen: Billetera, monto: Decimal
) -> TransferenciaInterna:
    """
    Aporte a una meta con cuentas: pase de la cuenta de origen a una cuenta de la meta
    en la misma moneda (sin commit). Frena con el motivo si no se puede.
    """
    if origen.id in {c.id for c in metas_cuentas_service.cuentas_de_meta(db, meta.id)}:
        raise HTTPException(status_code=400, detail="Esa cuenta ya es de esta meta.")
    destino = cuenta_meta_para(db, meta, origen.moneda)
    if destino is None:
        nom = "dólares" if origen.moneda == Moneda.USD else "pesos"
        raise HTTPException(
            status_code=400, detail=f"Esta meta no tiene una cuenta en {nom}."
        )
    if Decimal(str(origen.saldo_actual)) < Decimal(str(monto)):
        raise HTTPException(
            status_code=400,
            detail=f"No te alcanza el saldo de {nombre_wpp(origen)}.",
        )
    tr = transferencia_service.crear_transferencia(
        db,
        usuario_id,
        TransferenciaInternaCreate(
            billetera_origen_id=origen.id,
            billetera_destino_id=destino.id,
            monto=Decimal(str(monto)),
            moneda=origen.moneda,
            fecha=fecha_utils.hoy_argentina(),
            notas=None,
        ),
        commit=False,
    )
    db.flush()
    metas_cuentas_service.sincronizar_estado(db, meta)
    return tr


def accion_aporte(conv: ConversacionWpp, tr: TransferenciaInterna) -> None:
    """Deja anotado el pase para que 'borrá eso' lo pueda deshacer."""
    conv.accion_ejecutada = f"transferencia:{tr.id}"
