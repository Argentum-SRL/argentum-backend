# -*- coding: utf-8 -*-
"""
Menú de ayuda para WhatsApp (K5 Parte Y, decisiones 3A y 4A).
Atiende pedidos explícitos de ayuda ('?', 'ayuda', etc.) y toques sobre
renglones 'k5|ayuda|<clave>' sin alterar ningún estado pendiente del usuario.
"""
from __future__ import annotations

from app.routers.whatsapp.contexto import ContextoMensaje
from app.services import whatsapp_service
from app.utils.texto import normalizar_texto

TEXTO_MENU_AYUDA = (
    "Esto es lo que puedo hacer. Tocá una y te muestro un ejemplo."
)

# Palabras que abren el menú de ayuda (guardadas ya normalizadas).
PALABRAS_AYUDA: frozenset[str] = frozenset({
    "?",
    "??",
    "ayuda",
    "help",
    "menu",
    "que podes hacer",
    "que haces",
    "como funciona",
    "comandos",
    "opciones",
})

# Respuesta exacta al tocar cada renglón k5|ayuda|<clave> (Y-3).
# "gasto" e "ingreso" ya no están en la lista (T9: los juntó "anotar"), pero el botón de un
# mensaje anterior los sigue mandando.
EJEMPLOS_AYUDA: dict[str, str] = {
    "anotar": (
        "Escribime el gasto como lo dirías: _gasté 5000 en el kiosco_ "
        "o _cena 60 dólares_.\n"
        "Y lo que entró: _cobré el sueldo, 850 mil_."
    ),
    "gasto": (
        "Escribime el gasto como lo dirías: _gasté 5000 en el kiosco_ "
        "o _cena 60 dólares_."
    ),
    "ingreso": "Contame qué entró: _cobré el sueldo, 850 mil_.",
    "tarjeta": (
        "Decime las cuotas: _compré una tele en 12 cuotas de 80000_.\n"
        "Si no me decís la tarjeta, te pregunto con cuál fue."
    ),
    "pasar": (
        "Decime de qué cuenta a cuál: "
        "_pasé 20 lucas de galicia a santander_."
    ),
    "fotos": (
        "Mandame la foto de un ticket o de una factura, el PDF, "
        "o un audio con el gasto."
    ),
    "borrar": (
        "Apenas anoto algo, escribí _borrá eso_ o corregilo con _eran 3000_."
    ),
    "permitir": (
        "Preguntame _¿me da para una tele de 300 mil?_\n"
        "O comparalo: _conviene 300 mil contado o 3 sin interés_."
    ),
    "plata": "Preguntame _cuánta plata tengo_ o _¿llego a fin de mes?_",
    "suscripciones": (
        "Avisame cuando te suscribís: "
        "_me suscribí a Disney+ por 9000 por mes_.\n"
        "Y cuando la das de baja: _cancelé netflix_."
    ),
    "metas": (
        "Contame cuánto guardaste: _aporté 20 lucas a la meta de bariloche_."
    ),
    "deudas": (
        "Contame qué prestaste o te prestaron: _le presté 50 lucas a Juan_.\n"
        "Preguntame _cuánto debo_ o _quién me debe_.\n"
        "Y dividí un gasto: _dividí la cena con Juan y Ana_."
    ),
}


def es_pedido_ayuda(mensaje_texto: str) -> bool:
    """Indica si el mensaje entero (normalizado) pide abrir la ayuda."""
    return normalizar_texto(mensaje_texto) in PALABRAS_AYUDA


def manejar_ayuda(ctx: ContextoMensaje) -> bool:
    """
    Si el mensaje pide ayuda, envía la lista 'Ver funciones' con aviso_tipo 'ayuda'
    sin cancelar ni tocar ninguna conversación ni propuesta pendiente.
    """
    if not es_pedido_ayuda(ctx.mensaje_texto):
        return False
    whatsapp_service.marcar_aviso_tipo("ayuda")
    whatsapp_service.marcar_lista_ayuda()
    whatsapp_service.enviar_whatsapp(ctx.from_number, TEXTO_MENU_AYUDA)
    return True


def manejar_toque_ayuda(ctx: ContextoMensaje, clave: str) -> bool:
    """
    Atiende el toque sobre un renglón k5|ayuda|<clave> enviando su ejemplo
    como texto común con aviso_tipo 'ayuda', sin tocar estados pendientes.
    """
    texto = EJEMPLOS_AYUDA.get(clave)
    if not texto:
        return False
    whatsapp_service.marcar_aviso_tipo("ayuda")
    whatsapp_service.enviar_whatsapp(ctx.from_number, texto)
    return True
