# -*- coding: utf-8 -*-
"""
Conversión de textos salientes de WhatsApp a mensajes interactivos de Meta Cloud API
(botones de respuesta rápida o listas desplegables).

Regla K5 (decisiones 1A, 2A, 3A y 4A):
- El texto del bot no cambia; este módulo recibe el texto ya armado y decide si
  sale como bloque "interactive" (button o list) o como texto común (None).
- Fuentes y límites oficiales de WhatsApp Cloud API:
  * Botones: 1 a 3 botones, título <= 20 caracteres y distintos, cuerpo <= 1.024.
  * Listas: hasta 10 renglones, botón <= 20, sección y renglón <= 24,
    description <= 72, cuerpo <= 4.096, títulos de renglón distintos.
"""
from __future__ import annotations

import logging
import re

from app.core.reglas_texto_wpp import _sin_cursiva
from app.routers.whatsapp.aviso_personas_wpp import (
    TEXTO_PREGUNTA_COBRO,
    TEXTO_PREGUNTA_COBRO_DEUDAS,
)

logger = logging.getLogger(__name__)

MAX_BOTONES = 3
MAX_TITULO_BOTON = 20
MAX_CUERPO_BOTON = 1024

MAX_RENGLONES_LISTA = 10
MAX_TITULO_RENGLON = 24
MAX_DESC_RENGLON = 72
MAX_CUERPO_LISTA = 4096

# Comienzos de preguntas de sí o no (REGLAS_TEXTOS_WHATSAPP.md D5, D6, D8, D9,
# D10, D11, D16, D18 y D19; confirmados con inventario de código y suite).
SI_NO: tuple[str, ...] = (
    "¿Lo anoto",
    "¿Las anoto",
    "¿Los anoto",
    "¿Anoto ",
    "¿Aporto ",
    "¿Borro ",
    "¿Lo borro",
    "¿Lo cambio",
    "¿Cambio ",
    "¿Lo dejo en ",
    "¿Siempre que digas ",
    "¿Paso ",
    "¿Ya la pagaste",
    "¿Ya pagaste ",
    "¿La doy de baja",
    "¿Doy de baja ",
    "¿Querés sumar otra",
    "¿Creo ",
    "¿La creo",
    "¿La plata que ya ",
    "¿Lo divido",
    "¿Cobrás ",
    "¿Ya no cobrás ",
    "¿Ya cobraste?",
    "¿Es un adelanto ",
    "¿Querés que arranque ",
)

# Preguntas de sí o no cuyo comienzo es un nombre variable (D18 ambigüedad).
SI_NO_FINALES: tuple[str, ...] = (
    " lo pagás todos los meses?",
)

# Catálogo ordenado de las 10 funciones de la lista "Ver funciones" (Y-2).
FUNCIONES_AYUDA: tuple[tuple[str, str, str], ...] = (
    ("anotar", "Gastos e ingresos", "En pesos o en dólares"),
    ("tarjeta", "Compra con tarjeta", "En un pago o en cuotas"),
    ("pasar", "Pasar entre cuentas", "Entre tus cuentas, cajero o compra de dólares"),
    ("fotos", "Fotos, audios y PDF", "Tickets, facturas y audios"),
    ("borrar", "Borrar o corregir", "Lo último que anotaste"),
    ("permitir", "¿Me lo puedo permitir?", "También si conviene en cuotas o contado"),
    ("plata", "Cuánta plata tengo", "Saldo, gastos del mes y fin de mes"),
    ("suscripciones", "Suscripciones", "Altas, bajas y aumentos"),
    ("metas", "Metas", "Lo que guardás para algo"),
    ("deudas", "Deudas y préstamos", "Lo que debés, lo que te deben y dividir un gasto"),
)

_RX_OPCION_NUMERADA = re.compile(r"^(\d{1,2})\.\s+(.+)$")
_RX_DESCUBIERTO = re.compile(r"^¿.+ te deja quedar en negativo\?$")
_RX_TOTAL_O_CUOTA = re.compile(r"^¿Los .+ son el total o cada cuota\?$")


def _cortar_con_elipsis(texto: str, maximo: int) -> str:
    """Corta un texto en el último espacio que deje maximo-1 chars o menos + '…'."""
    if len(texto) <= maximo:
        return texto
    limite = maximo - 1
    pos = texto.rfind(" ", 0, limite + 1)
    if pos > 0:
        return texto[:pos].rstrip() + "…"
    return texto[:limite] + "…"


def _armar_botones(cuerpo: str, pares: list[tuple[str, str]]) -> dict | None:
    """Construye un bloque interactive de tipo button validando límites de Meta."""
    if not cuerpo or not cuerpo.strip() or len(cuerpo) > MAX_CUERPO_BOTON:
        return None
    if not (1 <= len(pares) <= MAX_BOTONES):
        return None
    titulos = [t for _, t in pares]
    if any(not t or len(t) > MAX_TITULO_BOTON for t in titulos):
        return None
    if len(set(titulos)) != len(titulos):
        return None
    return {
        "type": "button",
        "body": {"text": cuerpo},
        "action": {
            "buttons": [
                {"type": "reply", "reply": {"id": bid, "title": titulo}}
                for bid, titulo in pares
            ]
        },
    }


def _armar_lista(
    cuerpo: str,
    boton: str,
    seccion: str,
    filas: list[dict],
) -> dict | None:
    """Construye un bloque interactive de tipo list validando límites de Meta."""
    if not cuerpo or not cuerpo.strip() or len(cuerpo) > MAX_CUERPO_LISTA:
        return None
    if not (1 <= len(filas) <= MAX_RENGLONES_LISTA):
        return None
    titulos = [f["title"] for f in filas]
    if any(not t or len(t) > MAX_TITULO_RENGLON for t in titulos):
        return None
    if len(set(titulos)) != len(titulos):
        return None
    return {
        "type": "list",
        "body": {"text": cuerpo},
        "action": {
            "button": boton,
            "sections": [{"title": seccion, "rows": filas}],
        },
    }


def _armar_lista_ayuda(cuerpo: str) -> dict | None:
    """Construye la lista desplegable 'Ver funciones' con las funciones de ayuda."""
    filas = [
        {
            "id": f"k5|ayuda|{clave}",
            "title": titulo,
            "description": desc,
        }
        for clave, titulo, desc in FUNCIONES_AYUDA
    ]
    return _armar_lista(cuerpo, "Ver funciones", "Funciones", filas)


def _extraer_ultima_pregunta(texto: str) -> tuple[str, int, list[str]] | None:
    """
    Devuelve (ultima_pregunta, idx_linea, lineas) ignorando texto en cursiva (_..._).
    Si no hay pregunta cerrada con '¿...?', devuelve None.
    """
    lineas = texto.split("\n")
    for idx in range(len(lineas) - 1, -1, -1):
        limpia = _sin_cursiva(lineas[idx])
        ini = limpia.rfind("¿")
        if ini == -1:
            continue
        fin = limpia.find("?", ini)
        if fin == -1:
            continue
        return limpia[ini : fin + 1], idx, lineas
    return None


def _intentar_que_era(texto: str) -> dict | None:
    """
    S-3a: pregunta '¿Qué era? 1) ... 2) ... 3) ...' convertida a 3 botones; con la opción de lo
    que le debían (7.1 T6b) son 4 y van en una lista.
    """
    if TEXTO_PREGUNTA_COBRO_DEUDAS in texto:
        opciones = ("Me pagaron", "Reintegro", "Pasó por mi cuenta", "Me debían esa plata")
        return _armar_lista(
            texto.replace(TEXTO_PREGUNTA_COBRO_DEUDAS, "¿Qué era?"), "Elegir", "Opciones",
            [{"id": f"k5|op|{n}", "title": t} for n, t in enumerate(opciones, 1)],
        )
    if TEXTO_PREGUNTA_COBRO not in texto:
        return None
    cuerpo = texto.replace(TEXTO_PREGUNTA_COBRO, "¿Qué era?")
    return _armar_botones(
        cuerpo,
        [
            ("k5|op|1", "Me pagaron"),
            ("k5|op|2", "Reintegro"),
            ("k5|op|3", "Pasó por mi cuenta"),
        ],
    )


def _intentar_opciones_numeradas(texto: str, otra: str | None) -> dict | None:
    """S-3b: lista numerada al final ('1. X', '2. Y'...) con pregunta arriba."""
    lineas = texto.split("\n")
    linea_ojo: str | None = None
    if lineas and lineas[-1].startswith("Ojo:"):
        linea_ojo = lineas[-1]
        base = lineas[:-1]
    else:
        base = lineas

    opciones_rev: list[tuple[int, str]] = []
    idx = len(base) - 1
    while idx >= 0:
        m = _RX_OPCION_NUMERADA.match(base[idx].strip())
        if not m:
            break
        opciones_rev.append((int(m.group(1)), m.group(2).strip()))
        idx -= 1

    if not (2 <= len(opciones_rev) <= MAX_RENGLONES_LISTA):
        return None

    opciones = list(reversed(opciones_rev))
    if [n for n, _ in opciones] != list(range(1, len(opciones) + 1)):
        return None

    if idx < 0:
        return None
    pregunta_linea = base[idx].strip()
    # Encabezado de opciones: termina en '?', ':' o '.' (ej. "No tenés Macro cargada.")
    if not pregunta_linea.endswith(("?", ":", ".")):
        return None

    cuerpo_lineas = base[: idx + 1]
    if linea_ojo is not None:
        cuerpo_lineas.append(linea_ojo)
    cuerpo = "\n".join(cuerpo_lineas)

    # Hasta 3 opciones cortas (<= 20 chars) y sin "Otra": botones rápidos
    if (
        otra is None
        and len(opciones) <= MAX_BOTONES
        and all(len(op) <= MAX_TITULO_BOTON for _, op in opciones)
    ):
        return _armar_botones(
            cuerpo,
            [(f"k5|op|{n}", op) for n, op in opciones],
        )

    preg_low = pregunta_linea.lower()
    dice_cuenta = "cuenta" in preg_low
    dice_tarjeta = "tarjeta" in preg_low
    if dice_cuenta and not dice_tarjeta:
        texto_boton, titulo_seccion = "Elegir cuenta", "Tus cuentas"
    elif dice_tarjeta and not dice_cuenta:
        texto_boton, titulo_seccion = "Elegir tarjeta", "Tus tarjetas"
    else:
        texto_boton, titulo_seccion = "Elegir", "Opciones"

    filas: list[dict] = []
    for n, op in opciones:
        if len(op) <= MAX_TITULO_RENGLON:
            filas.append({"id": f"k5|op|{n}", "title": op})
        else:
            filas.append(
                {
                    "id": f"k5|op|{n}",
                    "title": _cortar_con_elipsis(op, MAX_TITULO_RENGLON),
                    "description": _cortar_con_elipsis(op, MAX_DESC_RENGLON),
                }
            )

    if otra in ("cuenta", "tarjeta"):
        if len(filas) >= MAX_RENGLONES_LISTA:
            logger.warning(
                "No se agrega 'Otra %s' porque ya hay %d opciones en la lista.",
                otra,
                len(filas),
            )
        else:
            etiqueta = "Otra cuenta" if otra == "cuenta" else "Otra tarjeta"
            filas.append({"id": f"k5|otra|{otra}", "title": etiqueta})

    return _armar_lista(cuerpo, texto_boton, titulo_seccion, filas)


def _intentar_total_o_cuota(texto: str) -> dict | None:
    """S-3c: aclaración de si el monto es el total o cada cuota."""
    res = _extraer_ultima_pregunta(texto)
    if res is None:
        return None
    pregunta, idx_q, lineas = res
    if not _RX_TOTAL_O_CUOTA.match(pregunta):
        return None
    # Solo se permiten líneas posteriores vacías o "Ojo:"
    for ln in lineas[idx_q + 1 :]:
        if ln.strip() and not ln.startswith("Ojo:"):
            return None
    return _armar_botones(
        texto,
        [("k5|total", "El total"), ("k5|cuota", "Cada cuota")],
    )


def _intentar_descubierto(texto: str) -> dict | None:
    """7.1 T6b: ¿Tu banco te deja quedar en negativo? con Sí, No y No sé."""
    res = _extraer_ultima_pregunta(texto)
    if res is None or res[1] != len(res[2]) - 1 or not _RX_DESCUBIERTO.match(res[0]):
        return None
    return _armar_botones(texto, [("k5|si", "Sí"), ("k5|no", "No"), ("k5|nose", "No sé")])


def _intentar_si_no(texto: str) -> dict | None:
    """S-3d: pregunta cerrada de sí o no al final del mensaje."""
    res = _extraer_ultima_pregunta(texto)
    if res is None:
        return None
    pregunta, idx_q, lineas = res
    if not (
        pregunta.startswith(SI_NO)
        or pregunta.endswith(SI_NO_FINALES)
    ):
        return None
    for ln in lineas[idx_q + 1 :]:
        if not ln.strip():
            continue
        if not ln.startswith(("- ", "Sí:", "No:", "Ojo:")):
            return None
    return _armar_botones(texto, [("k5|si", "Sí"), ("k5|no", "No")])


def armar_interactivo(
    texto: str,
    *,
    lista_ayuda: bool = False,
    otra: str | None = None,
) -> dict | None:
    """
    Decide si un texto saliente de WhatsApp se envía como bloque 'interactive'
    de Meta Cloud API o como texto común (None).
    """
    if not texto or not texto.strip():
        return None

    # S-3a: "¿Qué era?"
    bloque = _intentar_que_era(texto)
    if bloque is not None:
        return bloque

    # S-3b: Lista numerada de opciones
    bloque = _intentar_opciones_numeradas(texto, otra=otra)
    if bloque is not None:
        return bloque

    # S-3c: "¿Los {monto} son el total o cada cuota?"
    bloque = _intentar_total_o_cuota(texto)
    if bloque is not None:
        return bloque

    # 7.1 T6b: descubierto (Sí, No o No sé)
    bloque = _intentar_descubierto(texto)
    if bloque is not None:
        return bloque

    # S-3d: Pregunta cerrada de sí o no
    bloque = _intentar_si_no(texto)
    if bloque is not None:
        return bloque

    # S-3e: Lista de ayuda "Ver funciones"
    if lista_ayuda:
        return _armar_lista_ayuda(texto)

    # S-3f: Texto común
    return None
