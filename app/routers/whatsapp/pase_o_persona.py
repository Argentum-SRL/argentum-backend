# -*- coding: utf-8 -*-
"""
¿Pase entre tus cuentas o pago a otra persona? (09/12/2026, paso VC del bloque de
varias cuentas).

Regla (acordada con Sebastián el 01/10/2026 y retomada el 09/12/2026): un pase es
entre dos cuentas tuyas. "Pasé 5000 a mamá" o "transferí 3000 a mi hermano" es un
gasto en Pagos a personas, que sale de la cuenta nombrada o de la cuenta por defecto
(5A). Si el destino no es una cuenta tuya ni un banco o billetera conocida y tampoco
se sabe si es una persona ("pasé 5000 a juan"), el bot pregunta una sola vez:
"¿Juan es otra persona o una cuenta tuya?" con dos opciones.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.usuario import Usuario
from app.routers.whatsapp import aviso_personas_wpp, registro
from app.services import whatsapp_service
from app.services.definiciones_service import es_billetera_de_inversion
from app.utils.fecha import hoy_argentina
from app.utils.texto import normalizar_texto

PASO_DESTINO_DESCONOCIDO = "destino_desconocido"

# Palabras que dicen que el destino es una persona (familia, pareja, amigos, trabajo).
PALABRAS_PERSONA: frozenset[str] = frozenset(
    {
        "mama", "mami", "papa", "papi", "viejo", "vieja", "viejos",
        "hermano", "hermana", "hermanos", "hermanas", "herma", "hno", "hna",
        "novio", "novia", "pareja", "esposo", "esposa", "marido", "mujer",
        "hijo", "hija", "hijos", "hijas", "nene", "nena",
        "primo", "prima", "tio", "tia", "abuelo", "abuela", "abu", "nono", "nona",
        "suegro", "suegra", "cunado", "cunada", "sobrino", "sobrina",
        "nieto", "nieta", "padrino", "madrina", "ahijado", "ahijada",
        "amigo", "amiga", "amigos", "amigas", "jefe", "jefa",
        "companero", "companera", "vecino", "vecina", "profe", "profesor",
        "profesora", "ninera",
    }
)
_RELLENO = frozenset(
    {"mi", "mis", "tu", "a", "al", "la", "el", "los", "las", "un", "una", "de", "del"}
)
_CORTA_CONCEPTO = frozenset({"por", "para", "que", "con"})
# Destinos que no son una persona ni una cuenta suelta: los resuelve otro camino
# (aporte a una meta, pago de tarjeta) o la IA.
_NO_PERSONA = frozenset(
    {
        "meta", "metas", "objetivo", "tarjeta", "tarjetas", "visa", "master",
        "mastercard", "amex", "resumen", "plazo", "fijo", "inversion", "inversiones",
        "fci", "fondo", "broker", "cuenta", "caja", "reserva", "apartado", "billetera",
        "banco", "efectivo", "cajero", "dolares", "pesos", "usd", "ars", "ahorro",
        "ahorros", "sueldo",
        # lugares ("pasé 2000 al kiosco" es un gasto: lo entiende la IA)
        "kiosco", "super", "supermercado", "chino", "farmacia", "verduleria",
        "carniceria", "panaderia", "almacen", "fiambreria", "shopping", "mercado",
        "feria", "cine", "bar", "restaurante", "resto", "peluqueria", "estacion",
        "nafta", "ypf", "shell", "axion",
    }
)


def _palabras(texto: str | None) -> list[str]:
    return normalizar_texto(texto or "").replace(",", " ").split()


def es_persona(texto: str | None) -> bool:
    """El destino nombra a una persona sin duda (mamá, mi hermano, un amigo...)."""
    return any(p in PALABRAS_PERSONA for p in _palabras(texto))


def destino_simple(texto: str | None) -> bool:
    """
    El destino es solo un nombre (hasta 3 palabras, sin números ni para qué). Si trae
    más ("juan por el asado"), lo entiende la IA.
    """
    palabras = [p for p in _palabras(texto) if p not in _RELLENO]
    if not palabras or len(palabras) > 3:
        return False
    if any(ch.isdigit() for ch in "".join(palabras)):
        return False
    return not any(p in _CORTA_CONCEPTO or p in _NO_PERSONA for p in palabras)


def nombre_para_pregunta(texto: str | None) -> str:
    """El nombre tal como lo dijo la persona, con mayúscula inicial."""
    limpio = " ".join(
        p for p in (texto or "").replace(",", " ").split()
        if normalizar_texto(p) not in _RELLENO
    ).strip()
    return limpio[:1].upper() + limpio[1:]


def texto_pregunta(nombre: str) -> str:
    """Pregunta única cuando no se sabe si el destino es una persona o una cuenta."""
    return f"¿{nombre} es otra persona o una cuenta tuya?\n1. Otra persona\n2. Una cuenta mía"


def es_respuesta_persona(t_norm: str) -> bool:
    """Respuesta 1 a la pregunta: fue a otra persona."""
    t = t_norm.strip(" .!¡")
    return t in ("1", "1.") or "persona" in t


def es_respuesta_cuenta(t_norm: str) -> bool:
    """Respuesta 2 a la pregunta: era una cuenta propia."""
    t = t_norm.strip(" .!¡")
    return t in ("2", "2.") or ("cuenta" in t and "persona" not in t) or t in ("mia", "mi cuenta")


def registrar_pago_a_persona(
    item: dict,
    b_orig: Any,
    mensaje_texto: str,
    usuario: Usuario,
    db: Session,
    from_number: str,
    wamid: str | None,
) -> bool:
    """
    Anota el gasto en Pagos a personas desde la cuenta de origen (si es una cuenta
    que puede pagar) o desde la cuenta por defecto de esa moneda, y responde con la
    línea para cambiar la categoría.
    """
    usable = b_orig is not None and not es_billetera_de_inversion(b_orig)
    moneda = item.get("moneda") or (b_orig.moneda.value if b_orig is not None else "ARS")
    fecha = item.get("fecha")
    fecha_iso = (fecha if isinstance(fecha, date) else hoy_argentina()).isoformat()
    entidades = {
        "monto": float(Decimal(str(item["monto"]))),
        "tipo": "egreso",
        "moneda": moneda,
        "billetera_id": str(b_orig.id) if usable else None,
        "categoria": "Pagos a personas",
        "descripcion": "Pago a otra persona",
        "fecha": fecha_iso,
    }
    tr_obj, msg_gasto = registro._registrar_movimiento_directo(
        usuario, entidades, db, registrar_adicionales=False
    )
    msg_final = (
        f"{msg_gasto}\n{aviso_personas_wpp.TEXTO_AVISO_PAGOS}" if tr_obj else msg_gasto
    )
    db.add(
        ConversacionWpp(
            usuario_id=usuario.id,
            wamid=wamid,
            mensaje_usuario=mensaje_texto,
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot=msg_final,
            intent_detectado="transferir_fondos",
            entidades=entidades,
            accion_ejecutada=str(tr_obj.id) if tr_obj else None,
            confianza=Decimal("1.000"),
            slot_filling_activo=False,
            slot_filling_estado=None,
        )
    )
    db.commit()
    whatsapp_service.enviar_whatsapp(from_number, msg_final)
    return True
