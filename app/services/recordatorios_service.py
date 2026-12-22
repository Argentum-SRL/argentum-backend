# -*- coding: utf-8 -*-
"""
Recordatorios de todo lo que vence (7.1 T5). Un solo servicio para lo que hay que pagar o cobrar.

- Qué entra: resúmenes de tarjeta, cuotas sin tarjeta, facturas, cuotas de préstamos, adelanto de
  sueldo, lo que quedaste en devolverle a una persona (Debés) y lo que una persona quedó en
  devolverte (Te deben, cobros pactados). Las suscripciones tienen sus propios avisos y no entran.
- De dónde sale: listar_pagos_proximos (la misma lista de lo que vence que usa el Inicio) y, para
  los cobros, el resumen único de deudas (P5). Nada se calcula dos veces.
- Cuándo se avisa: unos días antes (los que la persona elige en Perfil, 2 si no eligió) y el día
  (fechas_de_recordatorio). Respaldo: un recordatorio corto antes del vencimiento bajó los atrasos
  tanto como bajar 25% la tasa (Cadena y Schoar, NBER 17020); funcionan personales, con monto y
  fecha, pocos y a tiempo (Karlan, Morten y Zinman). A la otra persona nunca se le escribe.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.usuario import Usuario
from app.services.deudas import PagoPendiente, resumen_deudas
from app.services.pagos_proximos_service import listar_pagos_proximos
from app.utils.fecha import hoy_argentina

DIAS_ANTES_POR_DEFECTO = 2
DIAS_LISTA = 30
TIPOS_DE_LA_LISTA = ("resumen_tarjeta", "cuota", "factura", "deuda")
ENLACES = {
    "resumen_tarjeta": "/app/tarjetas",
    "cuota": "/app/transacciones?tab=cuotas",
    "factura": "/app/dashboard",
    "deuda": "/app/deudas",
    "cobro": "/app/deudas",
}


def fechas_de_recordatorio(hoy: date, dias_antes: Optional[int]) -> tuple[date, ...]:
    """Los vencimientos que se avisan hoy: los de dentro de `dias_antes` días y los de hoy."""
    dias = DIAS_ANTES_POR_DEFECTO if dias_antes is None else max(int(dias_antes), 0)
    if dias == 0:
        return (hoy,)
    return (hoy + timedelta(days=dias), hoy)


@dataclass(frozen=True)
class RecordatorioDeuda:
    """Una cuota, un adelanto, una devolución o un cobro que se avisa hoy."""

    deuda_id: UUID
    numero_cuota: Optional[int]
    sentido: str
    tipo: str
    nombre: str
    monto: Decimal
    moneda: str
    fecha: date
    es_estimado: bool
    cuenta: Optional[str]
    cantidad_cuotas: Optional[int]

    @property
    def grupo(self) -> str:
        """Uno por cuota o deuda, por vencimiento y por día (no se repite el mismo día)."""
        return (
            f"RECORDATORIO_DEUDA_{self.deuda_id}_{self.numero_cuota or 0}_"
            f"{self.fecha:%Y%m%d}"
        )

    def datos(self) -> Dict[str, Any]:
        """Lo que hace falta para la línea de WhatsApp y para ver si sigue pendiente."""
        return {
            "recordatorio": {
                "tipo": "cobro" if self.sentido == "te_deben" else "deuda",
                "deuda_tipo": self.tipo,
                "deuda_id": str(self.deuda_id),
                "numero_cuota": self.numero_cuota,
                "nombre": self.nombre,
                "monto": str(self.monto),
                "moneda": self.moneda,
                "fecha": self.fecha.isoformat(),
            }
        }


def _cantidades(resumen: Any) -> Dict[UUID, Optional[int]]:
    """Cantidad de cuotas de cada deuda (para "la cuota 3 de 12")."""
    return {d.id: d.cantidad_cuotas for d in list(resumen.debes) + list(resumen.te_deben)}


def _recordatorio(p: PagoPendiente, cantidad: Optional[int]) -> RecordatorioDeuda:
    cuenta = p.billetera_nombre if p.sentido == "debes" else None
    return RecordatorioDeuda(
        deuda_id=p.deuda_id,
        numero_cuota=p.numero_cuota,
        sentido=p.sentido,
        tipo=p.tipo,
        nombre=p.nombre,
        monto=p.monto,
        moneda=p.moneda,
        fecha=p.fecha,
        es_estimado=p.es_estimado,
        cuenta=cuenta,
        cantidad_cuotas=cantidad,
    )


def recordatorios_de_deudas(
    db: Session,
    usuario_id: UUID,
    hoy: date,
    dias_antes: Optional[int],
) -> List[RecordatorioDeuda]:
    """
    Lo que se avisa hoy de las deudas: cuotas, adelanto y devoluciones que debés y cobros
    pactados que te deben, que vencen dentro de `dias_antes` días o hoy. Lo atrasado no se
    vuelve a recordar acá.
    """
    fechas = fechas_de_recordatorio(hoy, dias_antes)
    resumen = resumen_deudas(db, usuario_id, hoy=hoy, horizonte_dias=(max(fechas) - hoy).days)
    cantidades = _cantidades(resumen)
    salida: List[RecordatorioDeuda] = []
    for p in resumen.pagos_proximos:
        if p.fecha not in fechas or p.monto <= Decimal("0"):
            continue
        salida.append(_recordatorio(p, cantidades.get(p.deuda_id)))
    return salida


def sigue_pendiente(resumen: Any, datos: Dict[str, Any]) -> bool:
    """Si el pago o cobro de un recordatorio de deudas sigue sin hacerse."""
    for p in resumen.pagos_proximos:
        if (
            str(p.deuda_id) == datos.get("deuda_id")
            and p.numero_cuota == datos.get("numero_cuota")
            and p.fecha.isoformat() == datos.get("fecha")
            and p.monto > Decimal("0")
        ):
            return True
    return False


def _item_de_pago(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(p["id"]),
        "tipo": p["tipo"],
        "sentido": "pagar",
        "nombre": p["nombre"],
        "monto": float(p["monto"] or 0),
        "moneda": str(p["moneda"]),
        "fecha": p["fecha_cobro"],
        "dias_restantes": p["dias_restantes"],
        "atrasado": p["dias_restantes"] < 0,
        "es_estimado": bool(p.get("es_estimado", False)),
        "cuenta": p.get("billetera_nombre"),
        "deuda_id": p.get("deuda_id"),
        "numero_cuota": p.get("numero_cuota"),
        "deep_link": ENLACES[p["tipo"]],
    }


def _item_de_cobro(p: PagoPendiente, hoy: date) -> Dict[str, Any]:
    dias = (p.fecha - hoy).days
    return {
        "id": f"{p.deuda_id}-0",
        "tipo": "cobro",
        "sentido": "cobrar",
        "nombre": p.nombre,
        "monto": float(p.monto),
        "moneda": p.moneda,
        "fecha": p.fecha.isoformat(),
        "dias_restantes": dias,
        "atrasado": dias < 0,
        "es_estimado": False,
        "cuenta": None,
        "deuda_id": str(p.deuda_id),
        "numero_cuota": None,
        "deep_link": ENLACES["cobro"],
    }


def vencimientos(
    db: Session,
    usuario: Usuario,
    hoy: Optional[date] = None,
    dias: int = DIAS_LISTA,
) -> List[Dict[str, Any]]:
    """
    Todo lo que vence en los próximos `dias` días, con lo atrasado primero: lo que hay que pagar
    (resúmenes de tarjeta, cuotas sin tarjeta, facturas y deudas) y lo que te tienen que
    devolver. Para la parte Recordatorios de la pantalla Deudas.
    """
    ref_hoy = hoy or hoy_argentina()
    hasta = ref_hoy + timedelta(days=max(dias, 0))
    items = [
        _item_de_pago(p)
        for p in listar_pagos_proximos(db, usuario, hasta, hoy=ref_hoy)
        if p["tipo"] in TIPOS_DE_LA_LISTA and float(p["monto"] or 0) > 0
    ]
    resumen = resumen_deudas(db, usuario.id, hoy=ref_hoy, horizonte_dias=max(dias, 0))
    items.extend(
        _item_de_cobro(p, ref_hoy)
        for p in resumen.pagos_proximos
        if p.sentido == "te_deben" and p.fecha <= hasta and p.monto > Decimal("0")
    )
    items.sort(key=lambda x: (x["fecha"], x["nombre"]))
    return items
