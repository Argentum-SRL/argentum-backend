# -*- coding: utf-8 -*-
"""
Saldos por billetera y por cuenta en el bot de WhatsApp (fase_vc4a, 20A).

- "¿Cuánto tengo en Galicia?": un renglón por cada cuenta de esa billetera.
- "¿Cuánto tengo en la reserva?": el saldo de esa cuenta.
- "¿Cuánto tengo en cada cuenta?": un renglón por billetera, pesos y dólares por separado (9A).
Sin billetera nombrada ni pedido de detalle, el bot sigue contestando el total de siempre.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.usuario import Moneda
from app.routers.whatsapp.cuentas_wpp import (
    es_apartado,
    nombre_contenedor,
    nombre_wpp,
)
from app.routers.whatsapp.resolvers_cascada import (
    ALIAS_BILLETERAS,
    resolver_billetera_cascada,
)
from app.services.definiciones_service import es_billetera_de_inversion
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

_RX_DETALLE = re.compile(
    r"\b(?:cada|por)\s+(?:cuenta|billetera|banco)\b"
    r"|\btodas\s+(?:mis|las)\s+(?:cuentas|billeteras)\b"
    r"|\ben\s+que\s+cuentas\b"
)


def _cuentas_activas(db: Session, usuario_id: Any) -> list[Billetera]:
    """Todas las cuentas activas del usuario, ordenadas como en la web."""
    return list(
        db.execute(
            select(Billetera)
            .where(
                Billetera.usuario_id == usuario_id,
                Billetera.estado == EstadoBilletera.ACTIVA,
            )
            .order_by(
                Billetera.orden_en_contenedor.asc(),
                Billetera.nombre.asc(),
                Billetera.id.asc(),
            )
        ).scalars().all()
    )


def _monto(b: Billetera) -> str:
    """Saldo de la cuenta con su moneda."""
    return formatear_monto(
        Decimal(str(b.saldo_actual or 0)), b.moneda, con_decimales=False
    )


def _sufijo_tipo(b: Billetera) -> str:
    """Aclaración corta para apartados e inversiones."""
    if es_apartado(b):
        return " (apartado)"
    if es_billetera_de_inversion(b):
        return " (inversión)"
    return ""


def _grupos(cuentas: list[Billetera]) -> list[tuple[str, list[Billetera]]]:
    """Agrupa las cuentas por billetera, en el orden de las billeteras."""
    orden: list[Any] = []
    grupos: dict[Any, list[Billetera]] = {}
    nombres: dict[Any, str] = {}
    claves_orden: dict[Any, tuple] = {}
    for b in cuentas:
        cid = getattr(b, "contenedor_id", None) or b.id
        if cid not in grupos:
            orden.append(cid)
            grupos[cid] = []
            nombres[cid] = nombre_contenedor(b) or b.nombre
            cont = getattr(b, "contenedor", None)
            claves_orden[cid] = (
                int(getattr(cont, "orden", 0) or 0),
                normalizar_texto(nombres[cid]),
            )
        grupos[cid].append(b)
    orden.sort(key=lambda c: claves_orden[c])
    return [(nombres[c], grupos[c]) for c in orden]


def _contenedor_nombrado(texto: str, cuentas: list[Billetera]) -> list[Billetera]:
    """Cuentas de la billetera nombrada (por su nombre o alias), o [] si no hay una sola."""
    t_norm = normalizar_texto(texto)
    alias = ALIAS_BILLETERAS.get(t_norm)
    alias_norm = normalizar_texto(alias) if alias else None
    for _nombre, grupo in _grupos(cuentas):
        if len(grupo) < 2:
            continue
        cn = normalizar_texto(nombre_contenedor(grupo[0]) or "")
        if cn and (cn == t_norm or (alias_norm and cn == alias_norm)):
            return grupo
    return []


def _texto_contenedor(nombre: str, grupo: list[Billetera]) -> str:
    """Un renglón por cuenta de la billetera."""
    lineas = [f"En {nombre} tenés:"]
    for b in grupo:
        lineas.append(f"- {b.nombre}: {_monto(b)}{_sufijo_tipo(b)}")
    return "\n".join(lineas)


def _total_grupo(grupo: list[Billetera]) -> str:
    """Total de la billetera: pesos y dólares por separado, sin convertir."""
    ars = sum(
        (Decimal(str(b.saldo_actual or 0)) for b in grupo if b.moneda == Moneda.ARS),
        Decimal("0"),
    )
    usd = sum(
        (Decimal(str(b.saldo_actual or 0)) for b in grupo if b.moneda == Moneda.USD),
        Decimal("0"),
    )
    hay_ars = any(b.moneda == Moneda.ARS for b in grupo)
    hay_usd = any(b.moneda == Moneda.USD for b in grupo)
    partes = []
    if hay_ars:
        partes.append(formatear_monto(ars, Moneda.ARS, con_decimales=False))
    if hay_usd:
        partes.append(formatear_monto(usd, Moneda.USD, con_decimales=False))
    return " y ".join(partes)


def _texto_todas(cuentas: list[Billetera]) -> str:
    """Un renglón por billetera con su total en pesos y en dólares."""
    lineas = ["Esto tenés en cada cuenta:"]
    for nombre, grupo in _grupos(cuentas):
        lineas.append(f"- {nombre}: {_total_grupo(grupo)}")
    return "\n".join(lineas)


def texto_saldos_por_cuenta(
    db: Session,
    usuario_id: Any,
    entidades: dict | None,
    mensaje_texto: str,
) -> str | None:
    """
    Devuelve el texto de saldos por billetera o por cuenta, o None si el mensaje no
    nombra ninguna ni pide el detalle (entonces se contesta el total de siempre).
    """
    ents = entidades or {}
    raw = ents.get("billetera") or ents.get("billetera_origen") or ents.get("billetera_destino")
    pide_detalle = bool(_RX_DETALLE.search(normalizar_texto(mensaje_texto or "")))
    if not raw and not pide_detalle:
        return None

    cuentas = _cuentas_activas(db, usuario_id)
    if not cuentas:
        return None

    if raw:
        grupo = _contenedor_nombrado(str(raw), cuentas)
        if grupo:
            return _texto_contenedor(nombre_contenedor(grupo[0]) or str(raw), grupo)
        b_match, _ = resolver_billetera_cascada(str(raw), cuentas)
        if b_match is not None:
            return f"En {nombre_wpp(b_match)} tenés {_monto(b_match)}."
        if not pide_detalle:
            return None

    return _texto_todas(cuentas)
