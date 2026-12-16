# -*- coding: utf-8 -*-
"""
Resolución de cuentas y billeteras para transferencias entre cuentas propias.
Maneja entidades bancarias, billeteras activas y candidatas de selección.
"""
from __future__ import annotations

import re
from uuid import UUID
from sqlalchemy.orm import Session

from app.core.entidades import ALIAS_ENTIDADES, entidad_de_texto
from app.models.billetera import Billetera, EstadoBilletera
from app.models.usuario import Moneda
from app.routers.whatsapp.cuentas_wpp import (
    automaticas,
    coincide_visible,
    cuentas_de_billetera_nombrada,
    es_apartado,
    separar_cuenta_y_billetera,
)
from app.routers.whatsapp.resolvers_cascada import resolver_billetera_cascada
from app.services.definiciones_service import es_billetera_de_inversion
from app.utils.texto import normalizar_texto


def billeteras_para_transferir(usuario_id: UUID, db: Session) -> list[Billetera]:
    """
    Retorna billeteras activas del usuario (incluidas las de inversión),
    ordenadas por es_principal desc, nombre asc, id asc.
    Varias cuentas (fase_vc4b): primero las de día a día, después los apartados
    y al final las de inversión (el orden de los menús).
    """
    lista = (
        db.query(Billetera)
        .filter(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
        .order_by(
            Billetera.es_principal.desc(),
            Billetera.nombre.asc(),
            Billetera.id.asc(),
        )
        .all()
    )
    return sorted(lista, key=_orden_tipo)


def _orden_tipo(b: Billetera) -> int:
    """0 día a día, 1 apartado, 2 inversión (orden estable dentro de cada grupo)."""
    if automaticas([b]):
        return 0
    return 1 if es_apartado(b) else 2


def unica_de_moneda(cuentas: list[Billetera], moneda: Moneda | str | None) -> Billetera | None:
    """
    Una sola cuenta de esa moneda entre las candidatas (fase_vc4b, 5A): si hay varias,
    la única de día a día o la principal de día a día de esa moneda; si no, None.
    """
    m_str = _moneda_str(moneda)
    if not m_str:
        return None
    de_m = [b for b in cuentas if _moneda_str(b.moneda) == m_str]
    if len(de_m) == 1:
        return de_m[0]
    autos = automaticas(de_m)
    if len(autos) == 1:
        return autos[0]
    princ = [b for b in autos if getattr(b, "principal_de_moneda", False)]
    return princ[0] if len(princ) == 1 else None


def billetera_es_de_entidad(b: Billetera, ent_id: str) -> bool:
    """
    Determina si una billetera pertenece a una entidad determinada por ID,
    por nombre normalizado o por coincidencia de palabras completas de alias.
    """
    if not ent_id:
        return False
    if getattr(b, "entidad_efectiva", None) == ent_id:
        return True
    if entidad_de_texto(b.nombre) == ent_id:
        return True
    nom_norm = normalizar_texto(b.nombre)
    for alias, eid in ALIAS_ENTIDADES.items():
        if eid == ent_id:
            if re.search(r"\b" + re.escape(alias) + r"\b", nom_norm):
                return True
    return False


def _moneda_str(m: Moneda | str | None) -> str | None:
    if m is None:
        return None
    return m.value if hasattr(m, "value") else str(m)


def _en_billetera(
    texto: str,
    cuentas: list[Billetera],
    m_hint: str | None,
) -> tuple[str, Billetera | None, list[Billetera], str | None] | None:
    """La cuenta nombrada dentro de las cuentas de una billetera (o None si no está)."""
    b, cands = resolver_billetera_cascada(texto, cuentas)
    if b is None and len(cands) > 1 and m_hint:
        de_m = [c for c in cands if _moneda_str(c.moneda) == m_hint]
        if len(de_m) == 1:
            b = de_m[0]
        elif len(de_m) > 1:
            cands = de_m
    if b is not None:
        ent = getattr(b, "entidad_efectiva", None) or entidad_de_texto(b.nombre)
        return "ok", b, [b], ent
    if len(cands) > 1:
        return "ambigua", None, cands, None
    return None


def _cuenta_con_billetera(
    texto: str,
    billeteras: list[Billetera],
    m_hint: str | None,
    ambito: str | None,
) -> tuple[str, Billetera | None, list[Billetera], str | None] | None:
    """
    Cuenta nombrada junto con su billetera (09/12/2026): "ahorro de galicia",
    "gimnasio en mp", "mp gimnasio", o una billetera dicha al principio del mensaje
    ("de mp pasá de gimnasio a súper"). Un nombre exacto de cuenta manda.
    """
    t = normalizar_texto(texto)
    exactas = [b for b in billeteras if normalizar_texto(b.nombre) == t]
    if len(exactas) == 1 or coincide_visible(t, billeteras):
        return None
    sep = separar_cuenta_y_billetera(t, billeteras)
    if sep is not None:
        res = _en_billetera(sep[0], sep[1], m_hint)
        if res is not None:
            return res
    if ambito:
        cuentas = cuentas_de_billetera_nombrada(normalizar_texto(ambito), billeteras)
        if cuentas:
            return _en_billetera(texto, cuentas, m_hint)
    return None


def resolver_cuenta(
    texto: str,
    billeteras: list[Billetera],
    moneda_hint: Moneda | str | None = None,
    ambito: str | None = None,
) -> tuple[str, Billetera | None, list[Billetera], str | None]:
    """
    Resuelve una cuenta entre las billeteras disponibles:
    0) Cuenta nombrada con su billetera ("ahorro de galicia") o dentro de la
       billetera dicha al principio del mensaje (ambito).
    1) Cascada de nombres y alias existentes.
    2) Efectivo / cash / cajero según moneda_hint o ARS.
    3) Catálogo oficial de entidades bancarias.
    4) Desconocida.
    Aplica Regla 5A para alternar a cuenta de la misma entidad en moneda escrita.
    """
    if not texto:
        return "desconocida", None, [], None

    t = normalizar_texto(texto)
    m_hint = _moneda_str(moneda_hint)

    # 0. Cuenta con su billetera
    con_billetera = _cuenta_con_billetera(texto, billeteras, m_hint, ambito)
    if con_billetera is not None:
        return con_billetera

    # 1. resolver_billetera_cascada
    b_cascada, cands_cascada = resolver_billetera_cascada(texto, billeteras)
    if b_cascada is not None:
        res_b = b_cascada
        # Regla 5A
        if m_hint and _moneda_str(res_b.moneda) != m_hint:
            ent = getattr(res_b, "entidad_efectiva", None) or entidad_de_texto(res_b.nombre)
            if ent:
                otras = [
                    x for x in billeteras
                    if billetera_es_de_entidad(x, ent) and _moneda_str(x.moneda) == m_hint
                ]
                if len(otras) == 1:
                    return "ok", otras[0], [otras[0]], ent
        ent = getattr(res_b, "entidad_efectiva", None) or entidad_de_texto(res_b.nombre)
        return "ok", res_b, [res_b], ent
    elif len(cands_cascada) > 1:
        if m_hint:
            filtradas = [c for c in cands_cascada if _moneda_str(c.moneda) == m_hint]
            if len(filtradas) == 1:
                res_b = filtradas[0]
                ent = getattr(res_b, "entidad_efectiva", None) or entidad_de_texto(res_b.nombre)
                return "ok", res_b, [res_b], ent
            elif len(filtradas) > 1:
                return "ambigua", None, filtradas, None
        return "ambigua", None, cands_cascada, None

    # 2. "efectivo", "cash", "cajero"
    if t in ("efectivo", "cash", "cajero"):
        target_mon = m_hint or "ARS"
        efectivos = [
            b for b in billeteras
            if b.es_efectivo and _moneda_str(b.moneda) == target_mon
        ]
        if len(efectivos) == 1:
            return "ok", efectivos[0], [efectivos[0]], None
        elif len(efectivos) == 0:
            return "sin_efectivo", None, [], None
        else:
            return "ambigua", None, efectivos, None

    # 3. ent = entidad_de_texto(texto)
    ent = entidad_de_texto(texto)
    if ent:
        de_ent = [b for b in billeteras if billetera_es_de_entidad(b, ent)]
        if m_hint:
            filtradas = [b for b in de_ent if _moneda_str(b.moneda) == m_hint]
            if len(filtradas) == 1:
                return "ok", filtradas[0], [filtradas[0]], ent
            elif len(filtradas) > 1:
                return "ambigua", None, filtradas, ent
            elif len(de_ent) == 1:
                # Si solo tiene en otra moneda, devuelve esa para regla 5A posterior
                return "ok", de_ent[0], [de_ent[0]], ent
            elif len(de_ent) > 1:
                return "ambigua", None, de_ent, ent
            else:
                return "no_cargada", None, [], ent
        else:
            if len(de_ent) == 1:
                return "ok", de_ent[0], [de_ent[0]], ent
            elif len(de_ent) > 1:
                return "ambigua", None, de_ent, ent
            else:
                return "no_cargada", None, [], ent

    # 4. desconocida
    return "desconocida", None, [], None


def candidatas_menu(
    billeteras: list[Billetera],
    moneda: Moneda | str,
    excluir_id: UUID | None,
    solo_bancos: bool = False,
) -> list[Billetera]:
    """
    Retorna billeteras sin inversión de la moneda dada, excluyendo la indicada,
    y sin billeteras de efectivo si solo_bancos es True.
    """
    m_str = _moneda_str(moneda)
    cands = []
    for b in billeteras:
        if es_billetera_de_inversion(b):
            continue
        if _moneda_str(b.moneda) != m_str:
            continue
        if excluir_id and b.id == excluir_id:
            continue
        if solo_bancos and b.es_efectivo:
            continue
        cands.append(b)
    return cands
