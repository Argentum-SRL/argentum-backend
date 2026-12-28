# -*- coding: utf-8 -*-
"""
app/routers/whatsapp/recordatorio_pagos_wpp.py — Recordatorio de lo que vence (7.1 T5) como aviso
de una línea al final de la respuesta del bot. Modelo: recordatorio_impago_wpp.

- Sale solo dentro de la respuesta a un mensaje de la persona (nunca como mensaje aparte: cada
  mensaje del bot se paga) y una sola vez por recordatorio.
- Usa los recordatorios que dejó el job de las 07:00 (CUOTA_VENCE con datos "recordatorio",
  canal WhatsApp prendido en Perfil y todavía no mandados) cuyo vencimiento es hoy o más adelante.
- Antes de mandarlo se fija que siga pendiente: una deuda o un cobro en el resumen único de deudas
  (P5) y una cuota sin tarjeta en su cuota. Lo que ya se pagó se descarta sin avisar.
- A la otra persona nunca se le escribe.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging
from typing import Any, Callable
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.politica_notificaciones import aviso_activo
from app.core.reglas_texto_wpp import LARGO_MAXIMO_LINEA_WPP
from app.models.cuota import Cuota
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.usuario import Usuario
from app.routers.whatsapp.db_lookups import (
    _buscar_propuesta_pendiente,
    _buscar_slot_filling_activo,
)
from app.services import whatsapp_service
from app.services.deudas import resumen_deudas
from app.services.recordatorios_service import sigue_pendiente
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto, formatear_montos

logger = logging.getLogger(__name__)


def _cuando(fecha: date, hoy: date) -> str:
    if fecha == hoy:
        return "hoy"
    if (fecha - hoy).days == 1:
        return "mañana"
    return f"el {fecha.day}/{fecha.month:02d}"


def _con_nombre(armar: Callable[[str], str], nombre: str) -> str:
    """Arma la línea y, si pasa de 90 caracteres, recorta el nombre con "…"."""
    linea = armar(nombre)
    if len(linea) <= LARGO_MAXIMO_LINEA_WPP:
        return linea
    sobra = len(linea) - LARGO_MAXIMO_LINEA_WPP
    return armar(nombre[: max(len(nombre) - sobra - 1, 6)].rstrip() + "…")


def linea_recordatorio(datos: dict[str, Any], hoy: date) -> str:
    """La línea "Ojo:" de un recordatorio (REGLAS_TEXTOS_WHATSAPP D15)."""
    tipo = datos.get("tipo")
    deuda_tipo = datos.get("deuda_tipo")
    fecha = date.fromisoformat(datos["fecha"])
    cuando = _cuando(fecha, hoy)
    nombre = str(datos.get("nombre") or "")
    moneda = datos.get("moneda") or "ARS"
    monto = Decimal(str(datos.get("monto") or "0"))
    exacto = formatear_monto(monto, moneda)
    redondo = formatear_monto(monto, moneda, con_decimales=False)
    numero = datos.get("numero_cuota")
    if tipo == "cobro":
        return _con_nombre(lambda n: f"Ojo: {n} quedó en devolverte {redondo} {cuando}.", nombre)
    if tipo == "deuda" and deuda_tipo == "persona":
        return _con_nombre(lambda n: f"Ojo: quedaste en devolverle {redondo} a {n} {cuando}.", nombre)
    if tipo == "deuda" and deuda_tipo == "adelanto_sueldo":
        return _con_nombre(
            lambda n: f"Ojo: {cuando} se descuenta tu adelanto de sueldo de {n}: {redondo}.", nombre
        )
    if tipo == "deuda" and numero is not None:
        return _con_nombre(
            lambda n: f"Ojo: {cuando} vence la cuota {numero} de tu préstamo de {n}: {exacto}.", nombre
        )
    if tipo == "cuota" and numero is not None:
        return _con_nombre(lambda n: f"Ojo: {cuando} vence la cuota {numero} de {n}: {exacto}.", nombre)
    if tipo == "resumen_tarjeta":
        # Desde el 28/12/2026 llega por moneda; los avisos de antes traen un solo monto
        por_moneda = {m: Decimal(str(v)) for m, v in (datos.get("montos") or {moneda: monto}).items()}
        total = formatear_montos(por_moneda, con_decimales=False)
        return _con_nombre(lambda n: f"Ojo: {cuando} vence el resumen de {n}: {total}.", nombre)
    return _con_nombre(lambda n: f"Ojo: {cuando} vence {n}: {exacto}.", nombre)


def linea_varios(cantidad: int, ultima: date, hoy: date) -> str:
    """Dos o más recordatorios juntos: una sola línea (como mucho un "Ojo:" por mensaje)."""
    if ultima == hoy:
        return f"Ojo: tenés {cantidad} vencimientos hoy: miralos en miargentum.com."
    return f"Ojo: tenés {cantidad} vencimientos hasta {_cuando(ultima, hoy)}: miralos en miargentum.com."


def _clave(datos: dict[str, Any]) -> tuple:
    """El mismo vencimiento tiene dos avisos (días antes y el día): se cuenta una vez."""
    return (
        datos.get("tipo"),
        datos.get("deuda_id") or datos.get("cuota_id") or datos.get("nombre"),
        datos.get("numero_cuota"),
        datos.get("fecha"),
    )


def _sigue(db: Session, usuario: Usuario, datos: dict[str, Any], hoy: date, cache: dict) -> bool:
    """Si lo que se recuerda sigue sin pagarse o cobrarse."""
    tipo = datos.get("tipo")
    if tipo in ("deuda", "cobro"):
        if "resumen" not in cache:
            cache["resumen"] = resumen_deudas(db, usuario.id, hoy=hoy, horizonte_dias=60)
        return sigue_pendiente(cache["resumen"], datos)
    if tipo == "cuota" and datos.get("cuota_id"):
        cuota = db.get(Cuota, UUID(datos["cuota_id"]))
        return cuota is not None and not cuota.pagada
    return True


def agregar_recordatorio_pagos(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> bool:
    """
    Agrega el recordatorio de lo que vence como aviso al buzón de respuesta activo.
    - Sin buzón, con otro aviso ya puesto, con propuesta pendiente o slot filling: no hace nada.
    - Uno solo: la línea de ese vencimiento. Dos o más: cuántos y hasta cuándo.
    - Lo que ya no está pendiente se marca como mandado y no se avisa.
    - Ante cualquier error: rollback, False, no propaga.
    """
    try:
        if not usuario or not aviso_activo(db, usuario.id, TipoNotificacion.CUOTA_VENCE):
            return False
        buzon = whatsapp_service.buzon_actual()
        if buzon is None:
            return False
        if _buscar_propuesta_pendiente(usuario.id, db) or _buscar_slot_filling_activo(usuario.id, db):
            return False
        ref_hoy = hoy or hoy_argentina()
        notifs = (
            db.query(Notificacion)
            .filter(
                Notificacion.usuario_id == usuario.id,
                Notificacion.tipo == TipoNotificacion.CUOTA_VENCE,
                Notificacion.canal_whatsapp == True,  # noqa: E712
                Notificacion.enviada_whatsapp == False,  # noqa: E712
                Notificacion.archivada == False,  # noqa: E712
            )
            .order_by(Notificacion.created_at)
            .all()
        )
        cache: dict = {}
        vigentes: list[tuple[Notificacion, dict[str, Any]]] = []
        descartadas: list[Notificacion] = []
        for n in notifs:
            datos = (n.datos_template or {}).get("recordatorio") if isinstance(n.datos_template, dict) else None
            if not isinstance(datos, dict) or not datos.get("fecha"):
                continue
            if date.fromisoformat(datos["fecha"]) < ref_hoy or not _sigue(db, usuario, datos, ref_hoy, cache):
                descartadas.append(n)
                continue
            vigentes.append((n, datos))
        if descartadas:
            for n in descartadas:
                n.enviada_whatsapp = True
            db.commit() if commit else db.flush()
        if not vigentes:
            return False

        por_vencimiento: dict[tuple, dict[str, Any]] = {}
        for _n, datos in vigentes:
            por_vencimiento.setdefault(_clave(datos), datos)
        if len(por_vencimiento) == 1:
            texto = linea_recordatorio(next(iter(por_vencimiento.values())), ref_hoy)
        else:
            ultima = max(date.fromisoformat(d["fecha"]) for d in por_vencimiento.values())
            texto = linea_varios(len(por_vencimiento), ultima, ref_hoy)

        ids = [n.id for n, _d in vigentes]

        def al_enviar() -> None:
            for n, _d in vigentes:
                n.enviada_whatsapp = True
            try:
                db.commit() if commit else db.flush()
            except Exception:
                pass
            from app.core.database import SessionLocal

            try:
                with SessionLocal() as s:
                    s.execute(update(Notificacion).where(Notificacion.id.in_(ids)).values(enviada_whatsapp=True))
                    s.commit()
            except Exception as exc_cb:
                logger.error("Error al guardar enviada_whatsapp del recordatorio: %s", exc_cb)

        return buzon.agregar_aviso(texto, "recordatorio_pagos", al_enviar=al_enviar)
    except Exception as exc:
        db.rollback()
        logger.error("Error al procesar agregar_recordatorio_pagos: %s", exc, exc_info=True)
        return False
