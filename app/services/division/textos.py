"""
Textos del historial de un grupo de división (7.14 D1).

Se arman al leer a partir del evento (nunca se guardan) y cumplen REGLAS_TEXTOS_WEB.md:
90 caracteres como mucho, montos con formatear_monto y sin jerga técnica. Si un nombre o
descripción hace que pase de 90 caracteres, se recorta con "…" hasta que entre.
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Optional

from app.utils.formato import formatear_monto

MAXIMO_LARGO = 90
ELIPSIS = "…"


def _recortar(texto: str, tope: int) -> str:
    """Recorta texto para que entre en `tope` caracteres terminando en "…"."""
    if len(texto) <= tope:
        return texto
    if tope <= 1:
        return ELIPSIS
    base = texto[: tope - 1].rstrip()
    return (base or texto[: tope - 1]) + ELIPSIS


def _armar(plantilla: str, fijos: dict[str, str], recortables: dict[str, str]) -> str:
    """Rellena la plantilla recortando los campos variables si supera los 90 caracteres."""
    actuales = dict(recortables)
    texto = plantilla.format(**fijos, **actuales)
    if len(texto) <= MAXIMO_LARGO:
        return texto

    # Se acorta primero el campo variable más largo hasta entrar en MAXIMO_LARGO.
    topes = {k: len(v) for k, v in actuales.items()}
    while len(texto) > MAXIMO_LARGO:
        exceso = len(texto) - MAXIMO_LARGO
        largos = sorted(topes.items(), key=lambda par: par[1], reverse=True)
        clave, mayor = largos[0]
        if mayor <= 1:
            break
        segundo = largos[1][1] if len(largos) > 1 else 1
        objetivo = max(1, mayor - exceso, min(segundo, mayor - 1))
        if objetivo >= mayor:
            objetivo = mayor - 1
        topes[clave] = objetivo
        actuales[clave] = _recortar(recortables[clave], objetivo)
        texto = plantilla.format(**fijos, **actuales)
    return texto


def _monto(datos: dict[str, Any]) -> str:
    """Formatea el monto del evento con la moneda guardada en la foto."""
    bruto = datos.get("total", datos.get("monto", "0"))
    moneda = datos.get("moneda", "ARS")
    return formatear_monto(Decimal(str(bruto)), moneda)


def _nombre_pase(datos: dict[str, Any], clave: str) -> str:
    parte = datos.get(clave)
    if isinstance(parte, dict):
        return str(parte.get("nombre", ""))
    return str(parte or "")


def texto_sugerencia(entra: bool, persona: str, grupo: str) -> str:
    """La pregunta con la que se propone de quién (o para quién) es una plata."""
    plantilla = "¿Es lo de {persona} por {grupo}?" if entra else "¿Es para {persona} por {grupo}?"
    return _armar(plantilla, {}, {"persona": persona, "grupo": grupo})


def texto_sin_marcar(monto: Decimal, moneda: Any, nombres: Sequence[str]) -> str:
    """Aviso corto de cuánta plata quedó sin marcar y entre quiénes se divide (<= 90)."""
    monto_fmt = formatear_monto(monto, moneda)
    lista = list(nombres)
    if not lista:
        return _armar("Nadie marcó {monto}. Se divide entre todos.", {"monto": monto_fmt}, {})
    if len(lista) == 1:
        return _armar(
            "Nadie marcó {monto}. Lo paga {n0}.", {"monto": monto_fmt}, {"n0": lista[0]}
        )
    if len(lista) == 2:
        return _armar(
            "Nadie marcó {monto}. Se divide entre {n0} y {n1}.",
            {"monto": monto_fmt},
            {"n0": lista[0], "n1": lista[1]},
        )
    if len(lista) == 3:
        return _armar(
            "Nadie marcó {monto}. Se divide entre {n0}, {n1} y {n2}.",
            {"monto": monto_fmt},
            {"n0": lista[0], "n1": lista[1], "n2": lista[2]},
        )
    return _armar(
        "Nadie marcó {monto}. Se divide entre {n} personas.",
        {"monto": monto_fmt, "n": str(len(lista))},
        {},
    )


def texto_evento(
    tipo: str,
    quien: Optional[str],
    antes: Optional[dict[str, Any]],
    despues: Optional[dict[str, Any]],
) -> str:
    """Arma el renglón del historial para un evento, con 90 caracteres como mucho."""
    actor = quien or "Alguien"
    a = antes or {}
    d = despues or {}

    if tipo == "grupo_creado":
        return _armar(
            "{quien} creó el grupo {nombre}.",
            {},
            {"quien": actor, "nombre": str(d.get("nombre", ""))},
        )
    if tipo == "grupo_cambiado":
        return _armar("{quien} cambió el grupo.", {}, {"quien": actor})
    if tipo == "grupo_archivado":
        return _armar("{quien} archivó el grupo.", {}, {"quien": actor})
    if tipo == "grupo_reabierto":
        return _armar("{quien} reabrió el grupo.", {}, {"quien": actor})
    if tipo == "grupo_borrado":
        return _armar(
            "{quien} borró el grupo {nombre}.",
            {},
            {"quien": actor, "nombre": str(a.get("nombre", ""))},
        )
    if tipo in ("persona_sumada", "persona_vuelta"):
        return _armar(
            "{quien} sumó a {nombre}.",
            {},
            {"quien": actor, "nombre": str(d.get("nombre", ""))},
        )
    if tipo == "persona_cambiada":
        return _armar(
            "{quien} cambió los datos de {nombre}.",
            {},
            {"quien": actor, "nombre": str(d.get("nombre", a.get("nombre", "")))},
        )
    if tipo == "persona_sacada":
        return _armar(
            "{quien} sacó a {nombre}.",
            {},
            {"quien": actor, "nombre": str(a.get("nombre", ""))},
        )
    if tipo == "gasto_cargado":
        return _armar(
            "{quien} anotó {desc} por {monto}.",
            {"monto": _monto(d)},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "gasto_cambiado":
        return _armar(
            "{quien} cambió {desc}.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "consumos_marcados":
        return _armar(
            "{quien} marcó lo suyo en {desc}.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "gasto_eliminado":
        return _armar(
            "{quien} eliminó {desc}.",
            {},
            {"quien": actor, "desc": str(a.get("descripcion", ""))},
        )
    if tipo == "gasto_restaurado":
        return _armar(
            "{quien} restauró {desc}.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "gasto_en_duda":
        return _armar(
            "{quien} dijo que {desc} no fue así.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "gasto_resuelto":
        return _armar(
            "{quien} dejó {desc} como estaba.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "gasto_aprobado":
        return _armar(
            "{quien} aprobó {desc}.",
            {},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "reintegro_repartido":
        return _armar(
            "{quien} repartió un reintegro de {monto} por {desc}.",
            {"monto": _monto(d)},
            {"quien": actor, "desc": str(d.get("descripcion", ""))},
        )
    if tipo == "reintegro_quitado":
        return _armar(
            "{quien} quitó el reintegro repartido de {desc}.",
            {},
            {"quien": actor, "desc": str(a.get("descripcion", ""))},
        )
    if tipo == "pase_cargado":
        return _armar(
            "{quien} anotó que {de} le pasó {monto} a {a}.",
            {"monto": _monto(d)},
            {"quien": actor, "de": _nombre_pase(d, "de"), "a": _nombre_pase(d, "a")},
        )
    if tipo == "pase_eliminado":
        return _armar(
            "{quien} eliminó el pase de {de} a {a}.",
            {},
            {"quien": actor, "de": _nombre_pase(a, "de"), "a": _nombre_pase(a, "a")},
        )
    if tipo == "pase_restaurado":
        return _armar(
            "{quien} restauró el pase de {de} a {a}.",
            {},
            {"quien": actor, "de": _nombre_pase(d, "de"), "a": _nombre_pase(d, "a")},
        )
    if tipo == "pase_confirmado":
        return _armar(
            "{quien} confirmó el pase de {de} a {a}.",
            {},
            {"quien": actor, "de": _nombre_pase(d, "de"), "a": _nombre_pase(d, "a")},
        )
    if tipo == "pase_rechazado":
        return _armar(
            "{quien} dijo que no le llegó el pase de {de}.",
            {},
            {"quien": actor, "de": _nombre_pase(d or a, "de")},
        )
    if tipo == "perdon_cargado":
        return _armar(
            "{a} le perdonó {monto} a {de}.",
            {"monto": _monto(d)},
            {"a": _nombre_pase(d, "a"), "de": _nombre_pase(d, "de")},
        )
    if tipo == "perdon_eliminado":
        return _armar(
            "{quien} eliminó el perdón de {a} a {de}.",
            {},
            {"quien": actor, "a": _nombre_pase(a, "a"), "de": _nombre_pase(a, "de")},
        )
    if tipo == "perdon_restaurado":
        return _armar(
            "{quien} restauró el perdón de {a} a {de}.",
            {},
            {"quien": actor, "a": _nombre_pase(d, "a"), "de": _nombre_pase(d, "de")},
        )
    if tipo == "link_creado":
        plantilla = (
            "{quien} creó un link para mirar."
            if d.get("rol") == "mira"
            else "{quien} creó un link para sumarse."
        )
        return _armar(plantilla, {}, {"quien": actor})
    if tipo == "link_apagado":
        return _armar("{quien} apagó un link.", {}, {"quien": actor})
    if tipo == "persona_entro":
        return _armar(
            "{persona} se sumó al grupo.",
            {},
            {"persona": str(d.get("nombre", actor))},
        )
    if tipo == "persona_se_fue":
        return _armar(
            "{persona} se fue del grupo.",
            {},
            {"persona": str(a.get("nombre", actor))},
        )
    if tipo == "persona_liberada":
        return _armar(
            "{quien} dejó libre el nombre {persona}.",
            {},
            {"quien": actor, "persona": str(d.get("nombre", a.get("nombre", "")))},
        )
    if tipo == "grupo_pasado":
        return _armar(
            "{quien} le pasó el grupo a {persona}.",
            {},
            {"quien": actor, "persona": str(d.get("nombre", ""))},
        )
    return _armar("{quien} actualizó el grupo.", {}, {"quien": actor})
