# -*- coding: utf-8 -*-
"""
Cuentas dentro de una billetera en el bot de WhatsApp (fase_vc4a).

Reglas (decisiones 5A y 20A del bloque de varias cuentas):
- Si el mensaje nombra solo la billetera (ej. "con galicia"), el movimiento va a la
  cuenta principal de esa moneda; nunca a un apartado ni a una inversión.
- Un apartado se usa solo si el mensaje lo nombra.
- El sistema elige solo entre cuentas de día a día.
- En los textos del bot cada cuenta se muestra con su nombre visible.
"""
from __future__ import annotations

from typing import Any, Iterable

from app.services.definiciones_service import es_cuenta_automatica
from app.utils.texto import normalizar_texto


def nombre_wpp(b: Any) -> str:
    """Nombre de la cuenta para los textos del bot (nombre visible si existe)."""
    if b is None:
        return ""
    try:
        visible = getattr(b, "nombre_visible", None)
    except Exception:
        visible = None
    if isinstance(visible, str) and visible:
        return visible
    return getattr(b, "nombre", "") or ""


def nombre_contenedor(b: Any) -> str | None:
    """Nombre de la billetera (contenedor) de la cuenta, o None si no se conoce."""
    try:
        cont = getattr(b, "contenedor", None)
    except Exception:
        return None
    if cont is None:
        return None
    return getattr(cont, "nombre", None)


def _id_contenedor(b: Any) -> Any:
    """Identificador del contenedor de la cuenta (o None)."""
    return getattr(b, "contenedor_id", None)


def es_apartado(b: Any) -> bool:
    """Indica si la cuenta es un apartado (solo se usa si el mensaje lo nombra)."""
    tipo = getattr(b, "tipo_cuenta", None)
    tipo = getattr(tipo, "value", tipo)
    return tipo == "apartado"


def sin_apartados(billeteras: Iterable[Any]) -> list[Any]:
    """Cuentas que no son apartados (para alias y contención)."""
    return [b for b in billeteras if not es_apartado(b)]


def automaticas(billeteras: Iterable[Any]) -> list[Any]:
    """Cuentas que el sistema puede elegir solo (día a día)."""
    return [b for b in billeteras if es_cuenta_automatica(b)]


def principal_automatica(billeteras: Iterable[Any]) -> Any | None:
    """Cuenta principal del usuario, solo si es de día a día."""
    return next(
        (b for b in billeteras if getattr(b, "es_principal", False) and es_cuenta_automatica(b)),
        None,
    )


def unica_automatica(billeteras: Iterable[Any]) -> Any | None:
    """La única cuenta de día a día de la lista, o None si hay cero o varias."""
    autos = automaticas(billeteras)
    return autos[0] if len(autos) == 1 else None


def cuenta_por_defecto(billeteras: Iterable[Any]) -> Any | None:
    """Cuenta que se usa sin preguntar: la principal de día a día o la única de día a día."""
    lista = list(billeteras)
    return principal_automatica(lista) or unica_automatica(lista)


def cuenta_para_documento(billeteras: Iterable[Any]) -> Any | None:
    """Cuenta por defecto de una foto o PDF: la principal de día a día o la primera."""
    lista = list(billeteras)
    autos = automaticas(lista)
    primera = autos[0] if autos else (lista[0] if lista else None)
    return principal_automatica(lista) or primera


def cuenta_para_suscripcion(db: Any, usuario_id: Any) -> Any | None:
    """Cuenta de una suscripción nueva por WhatsApp: la principal o la primera de día a día."""
    from app.routers.whatsapp.db_lookups import _obtener_billeteras_activas

    bills = _obtener_billeteras_activas(usuario_id, db)
    autos = automaticas(bills)
    return principal_automatica(bills) or (autos[0] if autos else None)


def _principales_de_contenedor(cuentas: list[Any]) -> list[Any]:
    """Principales de día a día de un contenedor (una por moneda); si no hay, sus día a día."""
    autos = automaticas(cuentas)
    principales = [b for b in autos if getattr(b, "principal_de_moneda", False)]
    return principales or autos or sin_apartados(cuentas)


def _compacto(texto: str) -> str:
    """Texto normalizado sin el punto medio y con un solo espacio entre palabras."""
    return " ".join(normalizar_texto(texto).replace("·", " ").split())


def nombre_busqueda(b: Any) -> str:
    """
    Nombre normalizado para buscar la cuenta dentro de un mensaje: el nombre visible
    ("galicia pesos"), así una cuenta llamada "Pesos" no se confunde con la palabra pesos.
    """
    return _compacto(nombre_wpp(b))


def coincide_visible(nombre_norm: str, billeteras: list[Any]) -> list[Any]:
    """Cuentas cuyo nombre visible (distinto del nombre) coincide exacto con el texto."""
    buscado = _compacto(nombre_norm)
    out = []
    for b in billeteras:
        visible = nombre_wpp(b)
        if visible == getattr(b, "nombre", None):
            continue
        if _compacto(visible) == buscado:
            out.append(b)
    return out


def resolver_por_contenedor(
    nombre_norm: str,
    alias_norm: str | None,
    billeteras: list[Any],
) -> list[Any]:
    """
    Busca la billetera nombrada por el nombre de su contenedor (exacto, alias o
    contención de 3 letras o más). Si hay una sola billetera, devuelve sus cuentas
    principales de día a día (una por moneda). Si no hay o hay varias, devuelve [].
    """
    grupos: dict[Any, list[Any]] = {}
    nombres: dict[Any, str] = {}
    for b in billeteras:
        cid = _id_contenedor(b)
        cnom = nombre_contenedor(b)
        if cid is None or not cnom:
            continue
        grupos.setdefault(cid, []).append(b)
        nombres[cid] = normalizar_texto(cnom)

    def _elegir(pred) -> list[Any]:
        ids = [cid for cid, cn in nombres.items() if cn and pred(cn)]
        if len(ids) == 1:
            return _principales_de_contenedor(grupos[ids[0]])
        return []

    for pred in (
        lambda cn: cn == nombre_norm,
        lambda cn: bool(alias_norm) and cn == alias_norm,
        lambda cn: bool(alias_norm) and alias_norm in cn,
        lambda cn: len(nombre_norm) >= 3 and (nombre_norm in cn or cn in nombre_norm),
    ):
        elegidas = _elegir(pred)
        if elegidas:
            return elegidas
    return []


def resolver_apartado(nombre_norm: str, billeteras: list[Any]) -> list[Any]:
    """Apartados nombrados por contención (el usuario los nombró)."""
    if len(nombre_norm) < 3:
        return []
    out = []
    for b in billeteras:
        if not es_apartado(b):
            continue
        for texto in {getattr(b, "nombre", "") or "", nombre_wpp(b)}:
            tn = normalizar_texto(texto)
            if tn and (nombre_norm in tn or tn in nombre_norm):
                out.append(b)
                break
    return out


def claves_contenedores(billeteras: list[Any], excluir_efectivo: bool) -> list[str]:
    """Nombres normalizados de los contenedores para buscarlos dentro de un mensaje."""
    claves = []
    for b in billeteras:
        if excluir_efectivo and getattr(b, "es_efectivo", False):
            continue
        cnom = nombre_contenedor(b)
        if cnom:
            cn = normalizar_texto(cnom)
            if cn and len(cn) >= 3:
                claves.append(cn)
    return claves


def cuentas_de_billetera_nombrada(texto_norm: str, billeteras: list[Any]) -> list[Any]:
    """
    Cuentas de la billetera que nombra el texto: nombre exacto, alias ("mp") o entidad
    ("banco galicia"). Si el texto no nombra una sola billetera, devuelve [].
    """
    from app.core.entidades import entidad_de_texto
    from app.routers.whatsapp.resolvers_cascada import ALIAS_BILLETERAS

    t = normalizar_texto(texto_norm)
    if not t:
        return []
    alias = ALIAS_BILLETERAS.get(t)
    alias_norm = normalizar_texto(alias) if alias else None
    ent = entidad_de_texto(t)
    grupos: dict[Any, list[Any]] = {}
    nombres: dict[Any, str] = {}
    entidades: dict[Any, Any] = {}
    for b in billeteras:
        cid = _id_contenedor(b)
        cnom = nombre_contenedor(b)
        if cid is None or not cnom:
            continue
        grupos.setdefault(cid, []).append(b)
        nombres[cid] = normalizar_texto(cnom)
        try:
            entidades[cid] = getattr(b.contenedor, "entidad_id", None)
        except Exception:
            entidades[cid] = None
    for pred in (
        lambda cid: nombres[cid] == t,
        lambda cid: bool(alias_norm) and nombres[cid] == alias_norm,
        lambda cid: bool(ent) and entidades.get(cid) == ent,
    ):
        ids = [cid for cid in nombres if pred(cid)]
        if len(ids) == 1:
            return grupos[ids[0]]
        if len(ids) > 1:
            return []
    return []


_CONECTORES_BILLETERA = (" en ", " de ", " del ")


def separar_cuenta_y_billetera(
    texto_norm: str, billeteras: list[Any]
) -> tuple[str, list[Any]] | None:
    """
    Separa un texto como "ahorro de galicia", "gimnasio en mp" o "mp gimnasio" en el
    nombre de la cuenta y las cuentas de esa billetera. None si el texto no nombra
    una billetera junto a otra cosa.
    """
    t = " ".join(normalizar_texto(texto_norm).split())
    for con in _CONECTORES_BILLETERA:
        inicio = 0
        while True:
            pos = t.find(con, inicio)
            if pos <= 0:
                break
            izq, der = t[:pos].strip(), t[pos + len(con):].strip()
            cuentas = cuentas_de_billetera_nombrada(der, billeteras) if der else []
            if izq and cuentas:
                return izq, cuentas
            inicio = pos + 1
    palabras = t.split()
    for k in range(1, len(palabras)):
        izq, der = " ".join(palabras[:k]), " ".join(palabras[k:])
        cuentas = cuentas_de_billetera_nombrada(izq, billeteras)
        if cuentas:
            return der, cuentas
    return None
