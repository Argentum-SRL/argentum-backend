"""
Extracción estructurada de tickets con renglones para división de gastos (7.14 D4).
Reutiliza la infraestructura de visión y PDF de WhatsApp (extraccion_documento,
imagen_documento y pdf_documento) con un esquema ampliado que incluye renglones
y propina sugerida.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import math
from typing import Any

from app.core.ticket import TIPOS_RENGLON, RenglonLeido, TicketLeido
from app.routers.whatsapp.extraccion_documento import (
    _construir_prompt_sistema_extraccion,
    _procesar_y_validar_respuesta_extraccion,
    consultar_imagen,
    consultar_texto_pdf,
    corregir_miles_monto,
    esquema_con_categorias,
    normalizar_anio_documento,
    parsear_fecha_documento,
    parsear_monto_documento,
    resolver_moneda_por_pais,
)
from app.routers.whatsapp.imagen_documento import paginas_pdf_a_imagenes
from app.routers.whatsapp.pdf_documento import (
    leer_texto_pdf,
    montos_con_punto_en_texto,
    montos_en_texto,
)
from app.utils.fecha import hoy_argentina
from app.utils.texto import normalizar_texto

_BLOQUE_RENGLONES = (
    "\nRENGLONES DEL TICKET (solo en renglones; movimientos sigue llevando un solo movimiento con el total):\n"
    "- Devolvé un renglón por cada artículo o concepto impreso, en el orden del ticket, sin juntar ni saltear ninguno.\n"
    "- Si un renglón está impreso pero su importe no se lee, ponelo con importe null; nunca lo inventes ni lo calcules.\n"
    "- Si un mismo artículo aparece dos veces en el ticket, devolvelo dos veces.\n"
    "- Un agregado con precio propio (ej. extra queso) es un renglón aparte; una aclaración sin precio (ej. sin cebolla) va en la descripción del plato.\n"
    "- Un artículo invitado, bonificado o sin cargo va con importe 0, no null.\n"
    "- Cubierto, servicio de mesa o comensales lleva tipo 'cubierto'.\n"
    "- Propina o servicio (service, tip) cobrado y sumado al total lleva tipo 'propina'. Si es solo propina sugerida y NO está sumada en el total, va en propina_sugerida y no en renglones.\n"
    "- Envío o delivery lleva tipo 'envio'.\n"
    "- Subtotal, total, IVA contenido, 'IVA incluido', régimen de transparencia fiscal, efectivo entregado, vuelto, puntos y ahorro acumulado NO son renglones.\n"
    "- Un impuesto lleva tipo 'impuesto' solo si se suma aparte al final de la cuenta.\n"
    "- Un descuento o promo (2x1, 3x2, segunda al 50%, cupón) es un renglón tipo 'descuento' con importe positivo solo si está restado en el ticket; si aplica a un artículo puntual, indicá en descuento_de el número de renglón (empezando en 1) de ese artículo.\n"
    "- Un reintegro que el banco devuelve después no es un descuento del ticket.\n"
    "- La tarifa de servicio de una app o un recargo por pagar con tarjeta lleva tipo 'recargo'.\n"
    "- Marcá de_banco en true solo si el descuento o recargo es de un banco, tarjeta o billetera.\n"
)


# Un ticket largo tarda más que un comprobante: tiene un renglón por artículo.
ESPERA_TICKET_SEGUNDOS = 45.0


def esquema_ticket(categorias: list[str] | None) -> dict[str, Any]:
    """
    Copia el esquema de extracción de documentos con nombre 'ticket_grupo' y suma
    propina_sugerida y renglones (strict: true, additionalProperties: false en cada objeto).
    """
    esquema = esquema_con_categorias(categorias)
    esquema["json_schema"]["name"] = "ticket_grupo"
    schema = esquema["json_schema"]["schema"]
    props = schema["properties"]
    req = schema["required"]

    props["propina_sugerida"] = {
        "type": ["number", "null"],
        "description": "Propina sugerida impresa que NO está sumada en el total. Si no hay, null.",
    }
    props["renglones"] = {
        "type": "array",
        "description": "Un renglón por cada artículo o concepto impreso en el ticket, en orden.",
        "items": {
            "type": "object",
            "properties": {
                "descripcion": {
                    "type": "string",
                    "description": "Nombre del artículo o concepto tal como figura impreso.",
                },
                "cantidad": {
                    "type": ["number", "null"],
                    "description": "Cantidad tal como figura en el ticket (0.350 si es por peso), o null si no figura.",
                },
                "precio_unitario": {
                    "type": ["number", "null"],
                    "description": "Precio por unidad o por peso tal como figura impreso, positivo, o null si no figura.",
                },
                "importe": {
                    "type": ["number", "null"],
                    "description": "Importe que suma ese renglón entero (cantidad por precio), positivo, 0 si es sin cargo, o null si no se lee.",
                },
                "tipo": {
                    "type": "string",
                    "enum": list(TIPOS_RENGLON),
                    "description": "Tipo de renglón: consumo, propina, cubierto, envio, descuento, impuesto o recargo.",
                },
                "descuento_de": {
                    "type": ["integer", "null"],
                    "description": "Número de renglón (el primero es 1) del artículo al que se le hace el descuento o la promo, o null si es sobre toda la cuenta.",
                },
                "de_banco": {
                    "type": "boolean",
                    "description": "True solo si el descuento o recargo es de un banco, tarjeta o billetera; false en cualquier otro caso.",
                },
            },
            "required": [
                "descripcion",
                "cantidad",
                "precio_unitario",
                "importe",
                "tipo",
                "descuento_de",
                "de_banco",
            ],
            "additionalProperties": False,
        },
    }
    req.extend(["propina_sugerida", "renglones"])
    return esquema


def prompt_ticket(categorias: list[str] | None) -> str:
    """Prompt de sistema para leer un ticket con sus renglones."""
    return _construir_prompt_sistema_extraccion("", categorias) + _BLOQUE_RENGLONES


def _limpiar_texto(valor: Any, tope: int = 120) -> str:
    """Normaliza espacios y recorta a `tope` caracteres; ante tipos raros devuelve vacío."""
    if not isinstance(valor, str):
        return ""
    return " ".join(valor.split())[:tope]


def _parsear_decimal_seguro(valor: Any) -> Decimal | None:
    """Parsea un valor numérico a Decimal tolerando tipos rotos y NaN/Inf."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, float) and not math.isfinite(valor):
        return None
    try:
        dec = parsear_monto_documento(valor)
    except Exception:
        return None
    if dec is None or not dec.is_finite():
        return None
    return dec


def _parsear_cantidad(valor: Any) -> Decimal | None:
    """Parsea cantidad sin aplicar corrección de miles (0.350 queda 0.350, no 350)."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, float) and not math.isfinite(valor):
        return None
    if isinstance(valor, str):
        limpio = valor.strip().replace(",", ".")
        if not limpio:
            return None
        try:
            dec = Decimal(limpio)
        except (InvalidOperation, ValueError):
            dec = _parsear_decimal_seguro(valor)
    else:
        dec = _parsear_decimal_seguro(valor)
    if dec is None or not dec.is_finite() or dec <= Decimal("0"):
        return None
    return dec


def _parsear_descuento_de(valor: Any) -> int | None:
    """Número de renglón 1-indexado al que apunta un descuento, o None si no sirve."""
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int):
        return valor if valor >= 1 else None
    if isinstance(valor, str) and valor.strip().isdigit():
        num = int(valor.strip())
        return num if num >= 1 else None
    return None


def _parsear_renglones(raw_renglones: Any) -> tuple[RenglonLeido, ...]:
    """Convierte los renglones crudos de la IA a tupla de RenglonLeido sin fallar ante datos rotos."""
    if not isinstance(raw_renglones, list):
        return ()
    salida: list[RenglonLeido] = []
    for item in raw_renglones:
        if not isinstance(item, dict):
            continue
        desc = _limpiar_texto(item.get("descripcion"), 120)
        cantidad = _parsear_cantidad(item.get("cantidad"))
        precio_raw = corregir_miles_monto(_parsear_decimal_seguro(item.get("precio_unitario")))
        precio_unitario = precio_raw if (precio_raw is not None and precio_raw > Decimal("0")) else None
        importe = corregir_miles_monto(_parsear_decimal_seguro(item.get("importe")))
        tipo_raw = item.get("tipo")
        tipo = tipo_raw.strip().lower() if isinstance(tipo_raw, str) else ""
        if tipo not in TIPOS_RENGLON:
            tipo = "consumo"
        descuento_de = _parsear_descuento_de(item.get("descuento_de"))
        de_banco = item.get("de_banco") is True
        salida.append(
            RenglonLeido(
                descripcion=desc,
                cantidad=cantidad,
                precio_unitario=precio_unitario,
                importe=importe,
                tipo=tipo,
                descuento_de=descuento_de,
                de_banco=de_banco,
            )
        )
    return tuple(salida)


def ticket_desde_respuesta(
    data: Any,
    categorias: list[str] | None,
    hoy: date,
    texto: str = "",
) -> tuple[TicketLeido | None, str | None]:
    """
    Convierte la respuesta JSON del modelo en un TicketLeido (función pura).
    Retorna (TicketLeido, None) o (None, codigo_error).
    """
    if not isinstance(data, dict):
        return None, "ILEGIBLE"

    doc_raw = data.get("documento_tipo")
    doc_tipo = doc_raw.strip() if isinstance(doc_raw, str) and doc_raw.strip() else "otro"
    if doc_tipo in ("resumen_tarjeta", "prestamo"):
        return None, "NO_ES"

    if not data.get("legible"):
        return None, "ILEGIBLE"

    raw_movs = data.get("movimientos")
    movs_lista = raw_movs if isinstance(raw_movs, list) else []
    movs_dicts = [m for m in movs_lista if isinstance(m, dict)]

    if doc_tipo == "captura_actividad" and len(movs_dicts) != 1:
        return None, "NO_ES"

    m0 = movs_dicts[0] if movs_dicts else {}

    pais_raw = data.get("pais")
    pais_doc = pais_raw.strip() if isinstance(pais_raw, str) and pais_raw.strip() else None
    moneda_esc_raw = data.get("moneda_escrita")
    moneda_escrita = (
        moneda_esc_raw.strip()
        if isinstance(moneda_esc_raw, str) and moneda_esc_raw.strip()
        else None
    )
    escrito_doc = f"{moneda_escrita or ''}\n{texto}"

    total: Decimal | None = None
    if doc_tipo == "factura_servicio":
        try:
            res_fac, err_fac = _procesar_y_validar_respuesta_extraccion(
                data, categorias, hoy, texto_documento=texto
            )
        except Exception:
            res_fac, err_fac = None, "ILEGIBLE"
        if err_fac is None and res_fac is not None and res_fac.movimientos:
            total = res_fac.movimientos[0].monto
    elif data.get("total_visible") is not False and m0:
        total_raw = corregir_miles_monto(_parsear_decimal_seguro(m0.get("monto")))
        if total_raw is not None and total_raw > Decimal("0"):
            total = total_raw

    fecha_raw = parsear_fecha_documento(m0.get("fecha"))
    fecha = normalizar_anio_documento(fecha_raw, hoy)
    if fecha is not None and fecha > hoy:
        fecha = None

    moneda_raw = m0.get("moneda") if isinstance(m0.get("moneda"), str) else None
    moneda_res = resolver_moneda_por_pais(moneda_raw, pais_doc, escrito_doc)
    moneda = moneda_res if moneda_res in ("ARS", "USD") else None

    cat_map = {
        normalizar_texto(c): c for c in (categorias or []) if isinstance(c, str) and c.strip()
    }
    cat_raw = m0.get("categoria")
    categoria = (
        cat_map.get(normalizar_texto(cat_raw))
        if isinstance(cat_raw, str) and cat_raw.strip()
        else None
    )

    comercio = _limpiar_texto(m0.get("descripcion"), 120)
    mp_limpio = _limpiar_texto(m0.get("medio_pago"), 120)
    medio_pago = mp_limpio or None

    prop_raw = corregir_miles_monto(_parsear_decimal_seguro(data.get("propina_sugerida")))
    propina_sugerida = prop_raw if (prop_raw is not None and prop_raw > Decimal("0")) else None

    renglones = (
        _parsear_renglones(data.get("renglones"))
        if doc_tipo in ("ticket_compra", "otro")
        else ()
    )

    en_texto = (
        frozenset(montos_en_texto(texto) | montos_con_punto_en_texto(texto))
        if texto
        else None
    )

    return (
        TicketLeido(
            documento=doc_tipo,
            comercio=comercio,
            categoria=categoria,
            fecha=fecha,
            moneda=moneda,
            moneda_escrita=moneda_escrita,
            total=total,
            medio_pago=medio_pago,
            propina_sugerida=propina_sugerida,
            renglones=renglones,
            en_texto=en_texto,
        ),
        None,
    )


def leer_ticket(
    archivo: bytes,
    mime: str,
    categorias: list[str] | None,
    usuario_id: Any = None,
) -> tuple[TicketLeido | None, str | None]:
    """
    Lee una foto o PDF de ticket con la IA usando el esquema con renglones.
    Si es PDF con texto usa texto; si es PDF escaneado renderiza hasta 3 páginas a imagen.
    """
    if not archivo:
        return None, "ILEGIBLE"

    esquema = esquema_ticket(categorias)
    prompt = prompt_ticket(categorias)
    texto = ""

    if archivo.startswith(b"%PDF"):
        texto_pdf, err_pdf = leer_texto_pdf(archivo, max_paginas=6)
        if err_pdf is None and texto_pdf:
            texto = texto_pdf
            data, err = consultar_texto_pdf(
                texto_pdf, prompt, esquema, "ticket_grupo", usuario_id=usuario_id,
                espera=ESPERA_TICKET_SEGUNDOS,
            )
        elif err_pdf == "SIN_TEXTO":
            imagenes = paginas_pdf_a_imagenes(archivo, max_paginas=3)
            if not imagenes:
                return None, "PDF_ILEGIBLE"
            data, err = consultar_imagen(
                imagenes[0],
                "image/jpeg",
                prompt,
                esquema,
                "ticket_grupo",
                usuario_id=usuario_id,
                imagenes_extra=imagenes[1:] or None,
                espera=ESPERA_TICKET_SEGUNDOS,
            )
        else:
            return None, err_pdf
    else:
        data, err = consultar_imagen(
            archivo,
            mime,
            prompt,
            esquema,
            "ticket_grupo",
            usuario_id=usuario_id,
            espera=ESPERA_TICKET_SEGUNDOS,
        )

    if err is not None or data is None:
        return None, err

    return ticket_desde_respuesta(data, categorias, hoy_argentina(), texto)
