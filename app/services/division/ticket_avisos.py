"""
Avisos del borrador de un ticket leído (7.14 D4): qué falta, qué no cierra y a quién le queda cada
descuento. Puro, todos de 90 caracteres o menos.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from app.core.division import ModoReparto
from app.core.ticket import TicketLeido
from app.services.division.calculo import CERO
from app.utils.formato import formatear_monto

_DOCS_SIN_AVISO_CONSUMOS = frozenset({"factura_servicio", "comprobante_transferencia"})


def _monto_txt(monto: Decimal, moneda: Optional[str]) -> str:
    """Monto para un aviso; en otra moneda va el número solo, sin signo de pesos."""
    texto = formatear_monto(monto, moneda or "ARS")
    return texto if moneda is not None else texto.replace("$", "").strip()


def _agregar_aviso(avisos: list[dict[str, str]], codigo: str, texto: str) -> None:
    avisos.append({"codigo": codigo, "texto": texto})


def armar_avisos(
    *,
    leido: TicketLeido,
    moneda_grupo: str,
    total: Optional[Decimal],
    modo: str,
    consumos: list[dict[str, Any]],
    otros_sin_importe: int,
    descuentos: list[dict[str, Any]],
    ajuste: Optional[dict[str, Any]],
    quitar_banco: bool,
    propina_sugerida: Optional[Decimal],
    todos_leidos: bool,
    cierra: bool,
    extras_exceden_total: bool,
    suma_para_no_cierra: Decimal,
) -> list[dict[str, str]]:
    """Construye la lista ordenada de avisos (todos de 90 caracteres o menos)."""
    avisos: list[dict[str, str]] = []
    moneda_fmt = leido.moneda

    if total is None:
        _agregar_aviso(avisos, "SIN_TOTAL", "No se ve el total. Escribilo antes de guardar.")

    if leido.moneda is None:
        _agregar_aviso(
            avisos,
            "OTRA_MONEDA",
            "El ticket está en otra moneda. Escribí cuánto se pagó en pesos o dólares.",
        )
    elif leido.moneda != moneda_grupo:
        texto_mon = (
            "El ticket está en dólares. Se anota en dólares, aparte de los pesos."
            if leido.moneda == "USD"
            else "El ticket está en pesos. Se anota en pesos, aparte de los dólares."
        )
        _agregar_aviso(avisos, "MONEDA_DISTINTA", texto_mon)

    if leido.fecha is None:
        _agregar_aviso(
            avisos, "SIN_FECHA", "No se ve la fecha. Queda la de hoy; cambiala si no es."
        )

    if (
        modo == ModoReparto.IGUALES.value
        and not extras_exceden_total
        and leido.documento not in _DOCS_SIN_AVISO_CONSUMOS
    ):
        _agregar_aviso(
            avisos,
            "SIN_CONSUMOS",
            "No se leen los consumos. El total se divide en partes iguales.",
        )

    n_no_se_lee = sum(1 for c in consumos if c["monto"] is None) + otros_sin_importe
    if n_no_se_lee == 1:
        _agregar_aviso(
            avisos,
            "NO_SE_LEE",
            "Hay 1 renglón que no se lee bien. Completalo antes de guardar.",
        )
    elif n_no_se_lee > 1:
        _agregar_aviso(
            avisos,
            "NO_SE_LEE",
            f"Hay {n_no_se_lee} renglones que no se leen bien. Completalos antes de guardar.",
        )

    if extras_exceden_total or (
        total is not None and todos_leidos and modo == ModoReparto.ITEMS.value and not cierra
    ):
        fmt_suma = _monto_txt(suma_para_no_cierra, moneda_fmt)
        fmt_total = _monto_txt(total, moneda_fmt)
        _agregar_aviso(
            avisos,
            "NO_CIERRA",
            f"Los renglones suman {fmt_suma} y el total es {fmt_total}. Revisalos.",
        )

    if descuentos:
        monto_desc = sum((d["monto"] for d in descuentos), CERO)
        fmt_desc = _monto_txt(monto_desc, moneda_fmt)
        _agregar_aviso(
            avisos,
            "DESCUENTO_GENERAL",
            f"El descuento de {fmt_desc} se reparte según lo que pidió cada persona.",
        )

    if ajuste is not None:
        fmt_aj = _monto_txt(ajuste["monto"], moneda_fmt)
        if ajuste["tipo"] == "descuento":
            _agregar_aviso(
                avisos,
                "DESCUENTO_BANCO",
                f"El descuento de {fmt_aj} queda para quien pagó. Lo podés compartir.",
            )
        else:
            _agregar_aviso(
                avisos,
                "RECARGO_BANCO",
                f"El recargo de {fmt_aj} queda para quien pagó. Lo podés compartir.",
            )

    if quitar_banco:
        _agregar_aviso(
            avisos,
            "DESCUENTO_APARTE",
            "El descuento del banco no está restado en el total. Revisalo.",
        )

    if propina_sugerida is not None and propina_sugerida > CERO:
        fmt_prop = _monto_txt(propina_sugerida, moneda_fmt)
        _agregar_aviso(
            avisos,
            "PROPINA_APARTE",
            f"La propina de {fmt_prop} no está en el total. Sumala si la pagaron.",
        )

    return avisos
