# -*- coding: utf-8 -*-
"""
app/services/aviso_fin_de_mes_service.py — Aviso de fin de mes día por día.

Cambia la decisión 6A desde el 28/12/2026: no se avisa si los cobros esperados entran
antes del vencimiento; si algún vencimiento no se cubre a tiempo, se avisa el peor faltante
y su día. Un vencimiento anterior a hoy cuenta como de hoy; un cobro atrasado (anterior a
hoy) y el techo (ingreso_posible) no cuentan. En dólares se resta la parte pesificada de
cada compromiso para no avisarla dos veces.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import logging
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.politica_notificaciones import aviso_activo
from app.core.reglas_texto_web import fecha_dm
from app.models.billetera import Billetera, EstadoBilletera
from app.models.notificacion import NivelNotificacion, TipoNotificacion
from app.services import notificacion_service
from app.services.definiciones_service import cond_plata_para_gastar
from app.services.fin_de_mes_service import calcular_fin_de_mes
from app.services.notificacion_service import crear_notificacion, resolver_canales_notificacion
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

logger = logging.getLogger(__name__)

LINEA_MAX = 90


def faltante_aviso(libre: Decimal, moneda: str) -> Decimal | None:
    """
    Calcula el monto faltante positivo redondeado a entero.
    Si libre >= 0 o el faltante redondeado es menor a 1, devuelve None.
    """
    if libre >= Decimal("0"):
        return None
    f = abs(libre).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if f < Decimal("1"):
        return None
    return f


def texto_aviso_fin_de_mes(faltante: Decimal, moneda: str, dia: date) -> str:
    """
    Genera el texto de aviso de fin de mes para el día del peor faltante (máximo LINEA_MAX caracteres).
    """
    m_str = formatear_monto(faltante, moneda, con_decimales=False)
    dia_str = fecha_dm(dia)

    if moneda == "USD":
        return f"Ojo: el {dia_str} te faltarían {m_str} para cubrir lo que vence en dólares."
    return f"Ojo: el {dia_str} te faltarían {m_str} para cubrir lo que vence."


def monedas_aviso(usuario: Any) -> tuple[str, ...]:
    """
    Determina las monedas a evaluar para el aviso.
    Siempre ("ARS",), y suma "USD" si la moneda principal es USD o secundaria está activa.
    """
    mp = getattr(usuario, "moneda_principal", None)
    mp_val = mp.value if hasattr(mp, "value") else str(mp or "")
    sec_activa = bool(getattr(usuario, "moneda_secundaria_activa", False))

    if mp_val == "USD" or sec_activa:
        return ("ARS", "USD")
    return ("ARS",)


def monedas_con_saldo(db: Session, usuario_id: Any) -> frozenset[str]:
    """
    Monedas ("ARS"/"USD", en mayúscula) en las que el usuario tiene al menos una
    cuenta ACTIVA con plata para gastar (día a día o apartado de gastos del mes),
    con tiene_punto_partida True o fecha_ultimo_control no nula.
    Solo lectura (sin commit ni flush).
    """
    stmt = (
        select(Billetera.moneda)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
            cond_plata_para_gastar(),
            or_(
                Billetera.tiene_punto_partida == True,
                Billetera.fecha_ultimo_control != None,
            ),
        )
    )
    filas = db.execute(stmt).scalars().all()
    res = set()
    for m in filas:
        val = m.value if hasattr(m, "value") else str(m)
        if val:
            res.add(val.upper())
    return frozenset(res)


def faltante_por_fechas(
    saldo: Decimal,
    vencimientos: list[tuple[date, Decimal]],
    cobros: list[tuple[date, Decimal]],
    hoy: date,
) -> tuple[Decimal, date] | None:
    """
    Recorre los días en orden y devuelve cuánto falta y desde qué día, o None si siempre alcanza.
    Un cobro del mismo día que un vencimiento entra antes. Un vencimiento anterior a hoy cuenta
    como de hoy y un cobro atrasado (fecha < hoy) no se cuenta.
    """
    entra = sorted((f, m) for f, m in cobros if f >= hoy)
    sale = [(max(f, hoy), m) for f, m in vencimientos]
    peor: tuple[Decimal, date] | None = None
    for dia in sorted({f for f, _ in sale}):
        queda = saldo + sum((m for f, m in entra if f <= dia), Decimal("0"))
        queda -= sum((m for f, m in sale if f <= dia), Decimal("0"))
        if queda < 0 and (peor is None or queda < -peor[0]):
            peor = (-queda, dia)
    return peor


def _fecha_compromiso(item: Any, hoy: date) -> date:
    """Lee fecha_cobro (texto ISO) de un compromiso; si falta o no es válida, devuelve hoy."""
    raw = item.get("fecha_cobro") if isinstance(item, dict) else None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return hoy
    return hoy


def _pesificados_en_usd(compromisos_ars: list[Any]) -> dict[str, Decimal]:
    """Suma por id base los montos en dólares que ya se pesificaron en compromisos_ars."""
    sufijo = "-pesificado"
    montos: dict[str, Decimal] = {}
    for item in compromisos_ars:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        if not item_id.endswith(sufijo):
            continue
        id_base = item_id[: -len(sufijo)]
        if not id_base:
            continue
        monto_usd = item.get("monto_usd")
        if monto_usd is None:
            continue
        montos[id_base] = montos.get(id_base, Decimal("0")) + Decimal(str(monto_usd))
    return montos


def _vencimientos_de_moneda(
    r: Any,
    moneda: str,
    hoy: date,
) -> list[tuple[date, Decimal]]:
    """Arma los (fecha, monto) de compromisos de una moneda; en USD resta lo pesificado."""
    compromisos_ars = getattr(r, "compromisos_ars", []) or []
    if moneda == "ARS":
        compromisos = compromisos_ars
        pesificados: dict[str, Decimal] = {}
    else:
        compromisos = getattr(r, "compromisos_usd", []) or []
        pesificados = _pesificados_en_usd(compromisos_ars)

    vencimientos: list[tuple[date, Decimal]] = []
    for item in compromisos:
        if not isinstance(item, dict):
            continue
        monto = Decimal(str(item.get("monto") or 0))
        if moneda == "USD":
            item_id = str(item.get("id") or "")
            if item_id in pesificados:
                monto -= pesificados[item_id]
        if monto <= Decimal("0"):
            continue
        vencimientos.append((_fecha_compromiso(item, hoy), monto))
    return vencimientos


def _evaluar_avisos(
    r: Any,
    monedas: tuple[str, ...] | list[str],
    con_saldo: frozenset[str] = frozenset(),
) -> list[tuple[str, Decimal, str, date]]:
    """
    Evalúa qué avisos corresponden día por día y devuelve (moneda, faltante, texto, dia).
    Si hay datos viejos o libre >= 0, no emite aviso.
    """
    if getattr(r, "datos_viejos", False):
        return []

    hoy = getattr(r, "hoy", None) or hoy_argentina()
    resultado: list[tuple[str, Decimal, str, date]] = []
    for mon in monedas:
        if mon not in con_saldo:
            continue
        libre = Decimal(str(r.libre_ars if mon == "ARS" else r.libre_usd))
        if libre >= Decimal("0"):
            continue
        vencimientos = _vencimientos_de_moneda(r, mon, hoy)
        if not vencimientos:
            continue
        total_vencimientos = sum((m for _, m in vencimientos), Decimal("0"))
        saldo = libre + total_vencimientos
        cobros_raw = getattr(r, "cobros_ars", ()) if mon == "ARS" else getattr(r, "cobros_usd", ())
        cobros = list(cobros_raw or ())
        peor = faltante_por_fechas(saldo, vencimientos, cobros, hoy)
        if peor is None:
            continue
        monto_faltante, dia = peor
        f = faltante_aviso(-monto_faltante, mon)
        if f is not None:
            texto = texto_aviso_fin_de_mes(f, mon, dia)
            resultado.append((mon, f, texto, dia))

    return resultado


def avisos_que_corresponden(
    r: Any,
    monedas: tuple[str, ...] | list[str],
    con_saldo: frozenset[str] = frozenset(),
) -> list[tuple[str, Decimal, str]]:
    """
    Determina qué avisos corresponden según el resultado de fin de mes, monedas y saldo cargado.
    Si hay datos viejos, devuelve lista vacía.
    Una moneda califica solo si está en con_saldo, su libre es negativo y el cálculo día por día
    muestra un faltante de al menos $1 / US$1.
    """
    return [(mon, f, texto) for mon, f, texto, _ in _evaluar_avisos(r, monedas, con_saldo)]


def grupo_aviso(moneda: str, inicio_ciclo: date) -> str:
    """
    Genera la clave de agrupación única por ciclo y moneda.
    """
    return f"PROYECCION_NEGATIVA_{moneda}_{inicio_ciclo:%Y%m%d}"


def avisar_fin_de_mes(db: Session, usuario: Any, hoy: date, commit: bool = True) -> int:
    """
    Evalúa y crea las notificaciones de proyección negativa correspondientes.
    Retorna la cantidad de notificaciones creadas.
    """
    if not aviso_activo(db, usuario.id, TipoNotificacion.PROYECCION_NEGATIVA):
        return 0
    config = notificacion_service.obtener_configuracion(db, usuario.id, commit=commit)
    canales = resolver_canales_notificacion(config, TipoNotificacion.PROYECCION_NEGATIVA)
    if canales is None:
        return 0

    canal_web, canal_whatsapp = canales
    if not canal_web and not canal_whatsapp:
        return 0

    r = calcular_fin_de_mes(db, usuario, hoy=hoy)
    monedas = monedas_aviso(usuario)
    con_saldo = monedas_con_saldo(db, usuario.id)
    avisos = _evaluar_avisos(r, monedas, con_saldo)

    creados = 0
    for mon, f, texto, dia in avisos:
        grupo = grupo_aviso(mon, r.inicio_ciclo)
        notif = crear_notificacion(
            db=db,
            usuario_id=usuario.id,
            tipo=TipoNotificacion.PROYECCION_NEGATIVA,
            nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
            mensaje=texto,
            deep_link="/app/dashboard",
            canal_web=canal_web,
            canal_whatsapp=canal_whatsapp,
            grupo_agrupacion_override=grupo,
            commit=commit,
            datos_template={
                "moneda": mon,
                "inicio_ciclo": r.inicio_ciclo.isoformat(),
                "fin_ciclo": r.fin_ciclo.isoformat(),
                "faltante": str(f),
                "dia": dia.isoformat(),
            },
        )
        if notif is not None:
            creados += 1

    return creados
