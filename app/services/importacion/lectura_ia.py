"""
app/services/importacion/lectura_ia.py — Lectura por partes de resúmenes de tarjeta con OpenAI.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from typing import Any

from app.core.config import settings
from app.services.importacion.utils import anotar_titulares, partir_texto, titulares_por_renglon
from app.services.modelos_ia import parametros_chat

logger = logging.getLogger(__name__)

MAX_CARACTERES_RESUMEN = 60000
MAX_CARACTERES_PARTE = 2500
MAX_HILOS_IA = 4
CARACTERES_ENCABEZADO = 600
NOTA_MONEDA = "Un renglón que termina en USD está en dólares."
# Solo si se supo la columna de cada importe (utils.leer_texto_y_columnas)
NOTA_PESOS = " Si no dice USD, está en pesos."
NOTA_SIN_COLUMNAS = (
    " Los demás pueden estar en pesos o en dólares: fijate en los títulos, los signos y el comercio."
)
NOTA_TITULAR = (
    "Un renglón \"Consumos de NOMBRE\" dice de quién son los consumos que siguen, "
    "hasta el próximo renglón igual."
)


def _armar_mensaje_usuario(
    parte: str,
    indice: int,
    total: int,
    encabezado: str,
    incluir_encabezado: bool,
    nota_moneda: str,
) -> str:
    """Construye el mensaje de usuario según sea una parte única o un resumen partido."""
    if total == 1:
        return f"{nota_moneda}\n\nTexto del resumen a procesar:\n\n{parte}"

    if incluir_encabezado:
        return (
            f"Es la parte {indice} de {total} de un mismo resumen. "
            "Extraé solo los movimientos de esta parte.\n\n"
            "Encabezado del resumen, solo como contexto (no extraigas movimientos de acá):\n"
            f"{encabezado}\n\n"
            f"{nota_moneda} {NOTA_TITULAR}\n\n"
            f"Texto de la parte:\n\n{parte}"
        )

    return (
        f"Es la parte {indice} de {total} de un mismo resumen. "
        "Extraé solo los movimientos de esta parte.\n\n"
        f"{nota_moneda} {NOTA_TITULAR}\n\n"
        f"Texto de la parte:\n\n{parte}"
    )


def _llamar_ia_bloque(
    user_content: str,
    system_prompt: str,
    contexto_log: str,
    modelo_chat: str,
    client: Any,
) -> tuple[dict[str, Any] | None, Any]:
    """Ejecuta una llamada a OpenAI y valida que el JSON llegue completo y válido."""
    try:
        response = client.chat.completions.create(
            model=modelo_chat,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object"},
            **parametros_chat(modelo_chat, 0.1, 6000),
        )
    except Exception as e:
        logger.warning("Error llamando a OpenAI en %s: %s", contexto_log, str(e))
        return None, None

    choices = getattr(response, "choices", None)
    if not choices:
        logger.warning("Respuesta sin opciones desde OpenAI en %s.", contexto_log)
        return None, response

    choice = choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        logger.warning("Respuesta cortada por longitud (finish_reason=length) en %s.", contexto_log)
        return None, response

    message = getattr(choice, "message", None)
    content = getattr(message, "content", None)
    if not content or not isinstance(content, str):
        logger.warning("Respuesta vacía desde OpenAI en %s.", contexto_log)
        return None, response

    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError) as e:
        logger.warning("JSON inválido recibido desde OpenAI en %s: %s", contexto_log, str(e))
        return None, response

    if not isinstance(data, dict):
        logger.warning("Respuesta JSON no es un objeto en %s.", contexto_log)
        return None, response

    transacciones = data.get("transacciones")
    if transacciones is not None and not isinstance(transacciones, list):
        logger.warning("Campo transacciones inválido en respuesta de %s.", contexto_log)
        return None, response

    return data, response


def _procesar_parte(
    parte: str,
    duenos: list[str | None],
    indice: int,
    total: int,
    encabezado: str,
    nota_moneda: str,
    system_prompt: str,
    contexto_log: str,
    modelo_chat: str,
    client: Any,
) -> tuple[list[dict[str, Any]] | None, list[Any]]:
    """Procesa una parte y, si falla o se corta, la reintenta una sola vez partida en dos."""
    respuestas: list[Any] = []
    mensaje = _armar_mensaje_usuario(
        parte=parte if total == 1 else anotar_titulares(parte.split("\n"), duenos),
        indice=indice,
        total=total,
        encabezado=encabezado,
        incluir_encabezado=(indice > 1),
        nota_moneda=nota_moneda,
    )
    data, resp = _llamar_ia_bloque(mensaje, system_prompt, contexto_log, modelo_chat, client)
    if resp is not None:
        respuestas.append(resp)
    if data is not None:
        return [data], respuestas

    # Reintento único partiendo el bloque por la mitad de sus renglones
    lineas = parte.split("\n")
    if len(lineas) < 2:
        data_reintento, resp_reintento = _llamar_ia_bloque(
            mensaje, system_prompt, contexto_log, modelo_chat, client
        )
        if resp_reintento is not None:
            respuestas.append(resp_reintento)
        if data_reintento is not None:
            return [data_reintento], respuestas
        return None, respuestas

    mitad = len(lineas) // 2
    subparte_1 = anotar_titulares(lineas[:mitad], duenos[:mitad])
    subparte_2 = anotar_titulares(lineas[mitad:], duenos[mitad:])

    total_sub = 2 if total == 1 else total
    indice_1 = 1 if total == 1 else indice
    indice_2 = 2 if total == 1 else indice

    mensaje_1 = _armar_mensaje_usuario(
        parte=subparte_1,
        indice=indice_1,
        total=total_sub,
        encabezado=encabezado,
        incluir_encabezado=(indice > 1),
        nota_moneda=nota_moneda,
    )
    data_1, resp_1 = _llamar_ia_bloque(mensaje_1, system_prompt, contexto_log, modelo_chat, client)
    if resp_1 is not None:
        respuestas.append(resp_1)
    if data_1 is None:
        return None, respuestas

    mensaje_2 = _armar_mensaje_usuario(
        parte=subparte_2,
        indice=indice_2,
        total=total_sub,
        encabezado=encabezado,
        incluir_encabezado=True,
        nota_moneda=nota_moneda,
    )
    data_2, resp_2 = _llamar_ia_bloque(mensaje_2, system_prompt, contexto_log, modelo_chat, client)
    if resp_2 is not None:
        respuestas.append(resp_2)
    if data_2 is None:
        return None, respuestas

    return [data_1, data_2], respuestas


def leer_transacciones_por_partes(
    texto: str,
    system_prompt: str,
    contexto_log: str,
    client: Any,
    columnas_conocidas: bool | None = None,
) -> dict[str, Any] | None:
    """
    Procesa el texto completo de un resumen con OpenAI, partiéndolo si es largo.
    columnas_conocidas: si se supo la columna de cada importe; sin el dato, vale que haya
    algún renglón marcado en USD.
    Nunca devuelve un resultado parcial: si alguna parte falla incluso tras el reintento, retorna None.
    """
    if len(texto) > MAX_CARACTERES_RESUMEN:
        logger.warning(
            "Texto demasiado largo en %s (%d caracteres, tope %d). Se omite el llamado a IA.",
            contexto_log,
            len(texto),
            MAX_CARACTERES_RESUMEN,
        )
        return None

    partes = partir_texto(texto, max_caracteres=MAX_CARACTERES_PARTE)
    total = len(partes)
    encabezado = texto[:CARACTERES_ENCABEZADO]
    modelo_chat = settings.OPENAI_MODEL
    if columnas_conocidas is None:
        columnas_conocidas = any(linea.endswith(" USD") for linea in texto.split("\n"))
    nota_moneda = NOTA_MONEDA + (NOTA_PESOS if columnas_conocidas else NOTA_SIN_COLUMNAS)
    # partir_texto corta entre renglones: los de cada parte son los que siguen del texto
    titulares = titulares_por_renglon(texto)
    duenos_por_parte: list[list[str | None]] = []
    inicio = 0
    for parte in partes:
        fin = inicio + parte.count("\n") + 1
        duenos_por_parte.append(titulares[inicio:fin])
        inicio = fin

    if total == 1:
        resultados = [
            _procesar_parte(
                parte=partes[0],
                duenos=duenos_por_parte[0],
                indice=1,
                total=1,
                encabezado=encabezado,
                nota_moneda=nota_moneda,
                system_prompt=system_prompt,
                contexto_log=contexto_log,
                modelo_chat=modelo_chat,
                client=client,
            )
        ]
    else:
        with ThreadPoolExecutor(max_workers=MAX_HILOS_IA) as executor:
            futuros = [
                executor.submit(
                    _procesar_parte,
                    parte,
                    duenos_por_parte[indice - 1],
                    indice,
                    total,
                    encabezado,
                    nota_moneda,
                    system_prompt,
                    contexto_log,
                    modelo_chat,
                    client,
                )
                for indice, parte in enumerate(partes, start=1)
            ]
            resultados = [futuro.result() for futuro in futuros]

    # Registrar uso de IA siempre desde el hilo principal con todas las respuestas reunidas
    from app.services.uso_ia_service import registrar_uso_ia

    for _, respuestas in resultados:
        for respuesta in respuestas:
            registrar_uso_ia(
                usuario_id=None,
                funcion="importacion_pdf",
                modelo=modelo_chat,
                respuesta=respuesta,
            )

    titular_detectado: str | None = None
    ultimos_4_digitos: str | None = None
    transacciones: list[Any] = []

    for bloques, _ in resultados:
        if bloques is None:
            return None
        for bloque in bloques:
            if titular_detectado is None:
                candidato_titular = bloque.get("titular_detectado")
                if candidato_titular is not None and str(candidato_titular).strip():
                    titular_detectado = str(candidato_titular).strip()

            if ultimos_4_digitos is None:
                candidato_digitos = bloque.get("ultimos_4_digitos")
                if candidato_digitos is not None and str(candidato_digitos).strip():
                    ultimos_4_digitos = str(candidato_digitos).strip()

            transacciones.extend(bloque.get("transacciones") or [])

    return {
        "titular_detectado": titular_detectado,
        "ultimos_4_digitos": ultimos_4_digitos,
        "transacciones": transacciones,
    }
