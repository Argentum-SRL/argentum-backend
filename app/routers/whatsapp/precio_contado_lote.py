# -*- coding: utf-8 -*-
"""
app/routers/whatsapp/precio_contado_lote.py

Reglas de precio de contado en pasado y formato de renglón de tarjeta en cuotas
dentro de listas de lote de WhatsApp (D-V1B2).
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from app.core.jerga import sufijo_multiplicador_rx
from app.models.usuario import Moneda
from app.routers.whatsapp.montos_palabras import buscar_monto
from app.utils.formato import formatear_monto
from app.utils.texto import normalizar_texto

# Marca de contado en pasado: compra ya hecha, no consulta de cuotas vs contado
RX_CONTADO_PASADO = re.compile(
    r"\b(?:de\s+contado|al\s+contado|contado|en\s+efectivo|"
    r"efectivo|cash|de\s+una)\s+(?:era|eran|estaba|estaban|salia|salian)\b"
)


def _extraer_precio_contado(texto: str | None) -> Decimal | None:
    """
    Lee el precio de contado opcional desde el mensaje ('de contado N',
    'contado N' o 'N de contado') usando montos_palabras.buscar_monto.
    """
    if not texto:
        return None
    norm = normalizar_texto(texto)
    m_desp = re.search(r"\b(?:de\s+)?contado\s+(.+)$", norm)
    if m_desp:
        cola = re.sub(r"^(?:es|sale|salia|era|a)\s+", "", m_desp.group(1).strip())
        if cola and not re.match(r"^(?:en|o|y|con)\b", cola):
            monto, sobrante = buscar_monto(cola)
            if monto is not None and monto > 0:
                if not sobrante or cola.find(sobrante) > 0:
                    return Decimal(str(monto))
    m_antes = re.search(r"(.+?)\s+de\s+contado\b", norm)
    if m_antes:
        pre = re.split(r"[,;.]", m_antes.group(1))[-1].strip()
        pre = re.sub(
            rf"^.*?\bcuotas?\b(?:\s+de\s+\S+(?:\s+{sufijo_multiplicador_rx()})?)?",
            "",
            pre,
        ).strip()
        if pre:
            monto, _ = buscar_monto(pre)
            if monto is not None and monto > 0:
                return Decimal(str(monto))
    return None


def _copiar_entidades(entidades: dict) -> dict:
    """Devuelve una copia independiente del diccionario de entidades y su lista."""
    copia = dict(entidades)
    adicionales = copia.get("transacciones_adicionales")
    if isinstance(adicionales, list):
        copia["transacciones_adicionales"] = [
            dict(ad) if isinstance(ad, dict) else ad for ad in adicionales
        ]
    return copia


def _cuotas_item(item: dict) -> int:
    """Devuelve la cantidad de cuotas entera del ítem (0 si está vacía o es inválida)."""
    raw = item.get("cantidad_cuotas")
    if raw is None or raw == "" or isinstance(raw, bool):
        return 0
    try:
        return int(raw)
    except (ValueError, TypeError):
        return 0


def _monto_item(item: dict) -> Decimal | None:
    """Convierte el monto de un ítem a Decimal o None si no se puede leer."""
    raw = item.get("monto")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def quitar_precio_contado_de_lote(texto: str, entidades: dict) -> dict:
    """
    Si el texto menciona un precio de contado en pasado y la IA lo duplicó como
    otro movimiento junto a una compra en cuotas, elimina ese ítem extra y
    guarda el valor en precio_contado sobre el movimiento en cuotas.
    Nunca modifica el diccionario recibido.
    """
    if not isinstance(entidades, dict):
        return entidades
    if not texto:
        return _copiar_entidades(entidades)

    norm = normalizar_texto(texto)
    if not norm or not RX_CONTADO_PASADO.search(norm):
        return _copiar_entidades(entidades)

    precio_contado = _extraer_precio_contado(texto)
    if precio_contado is None:
        return _copiar_entidades(entidades)

    principal = {
        k: v for k, v in entidades.items() if k != "transacciones_adicionales"
    }
    adicionales = [
        dict(ad)
        for ad in (entidades.get("transacciones_adicionales") or [])
        if isinstance(ad, dict)
    ]
    items = [principal] + adicionales

    idxs_cuotas = [i for i, it in enumerate(items) if _cuotas_item(it) >= 2]
    if len(idxs_cuotas) != 1:
        return _copiar_entidades(entidades)

    idx_cuotas = idxs_cuotas[0]
    precio_contado_num = float(precio_contado)

    if len(items) == 1:
        res = _copiar_entidades(entidades)
        if res.get("precio_contado") is None:
            res["precio_contado"] = precio_contado_num
        return res

    idxs_contado = [
        i
        for i, it in enumerate(items)
        if i != idx_cuotas
        and _cuotas_item(it) <= 1
        and (m := _monto_item(it)) is not None
        and abs(m - precio_contado) <= Decimal("1")
    ]
    if not idxs_contado:
        return _copiar_entidades(entidades)

    idx_sacar = idxs_contado[0]
    nuevo_principal = dict(items[idx_cuotas])
    if nuevo_principal.get("precio_contado") is None:
        nuevo_principal["precio_contado"] = precio_contado_num

    restantes = [
        dict(it)
        for i, it in enumerate(items)
        if i not in (idx_cuotas, idx_sacar)
    ]
    if restantes:
        nuevo_principal["transacciones_adicionales"] = restantes
    else:
        nuevo_principal.pop("transacciones_adicionales", None)
    return nuevo_principal


def formatear_renglon_tarjeta_lote(
    monto: Decimal | float | int,
    moneda: Moneda | str,
    cantidad_cuotas: int | None,
    cat_disp: str,
    tarjeta_nombre: str,
    f_suf: str = "",
) -> str:
    """
    Arma el renglón de una compra con tarjeta dentro de una lista de lote
    (REGLAS_TEXTOS_WHATSAPP.md regla 68 y regla 4):
    - 2 o más cuotas: '{n} cuotas de {cuota} en {subcategoría} · {tarjeta}'
    - 1 cuota: '{monto} en {subcategoría}, en un pago · {tarjeta}'
    """
    t_limpio = (
        tarjeta_nombre[3:]
        if tarjeta_nombre.lower().startswith("la ")
        else tarjeta_nombre
    )
    n_cuotas = int(cantidad_cuotas or 1)
    if n_cuotas >= 2:
        monto_dec = Decimal(str(monto))
        cuota_dec = (monto_dec / Decimal(n_cuotas)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        cuota_fmt = formatear_monto(cuota_dec, moneda)
        return f"{n_cuotas} cuotas de {cuota_fmt} en {cat_disp} · {t_limpio}{f_suf}"
    m_fmt = formatear_monto(float(monto), moneda, con_decimales=False)
    return f"{m_fmt} en {cat_disp}, en un pago · {t_limpio}{f_suf}"


def ajustar_propuesta_lote_cuotas(propuesta: str, entidades: dict) -> str:
    """
    Reemplaza en la propuesta de lote los renglones de compras con tarjeta en
    2 o más cuotas para mostrar '{n} cuotas de {cuota} en {cat} · {tarjeta}'.
    """
    if not propuesta or not isinstance(entidades, dict):
        return propuesta
    adicionales = entidades.get("transacciones_adicionales")
    if not isinstance(adicionales, list) or not adicionales:
        return propuesta
    items = [entidades] + [ad for ad in adicionales if isinstance(ad, dict)]
    if not any(it.get("tarjeta") and _cuotas_item(it) >= 2 for it in items):
        return propuesta

    lineas = propuesta.split("\n")
    indices_bullets = [i for i, ln in enumerate(lineas) if ln.startswith("- ")]
    if len(indices_bullets) != len(items):
        return propuesta

    for idx_ln, it in zip(indices_bullets, items):
        n_cuotas = _cuotas_item(it)
        if not it.get("tarjeta") or n_cuotas < 2 or it.get("monto") is None:
            continue
        linea = lineas[idx_ln]
        if ", en un pago · " not in linea:
            continue
        izq, der = linea[2:].split(", en un pago · ", 1)
        if " en " not in izq:
            continue
        _, cat_disp = izq.split(" en ", 1)
        if " · " in der:
            t_nom, f_corta = der.split(" · ", 1)
            f_suf = f" · {f_corta}"
        else:
            t_nom = der
            f_suf = ""
        mon_it = Moneda.USD if it.get("moneda") == "USD" else Moneda.ARS
        renglon = formatear_renglon_tarjeta_lote(
            it["monto"], mon_it, n_cuotas, cat_disp, t_nom, f_suf
        )
        lineas[idx_ln] = f"- {renglon}"
    return "\n".join(lineas)
