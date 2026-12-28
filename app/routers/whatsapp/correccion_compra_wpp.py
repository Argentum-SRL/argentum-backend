"""
Corregir una compra en cuotas o con tarjeta ya anotada por WhatsApp ("eran 80000", "fue el 20/12").

El monto y la fecha cambian la compra entera: pasan por cuotas_service.actualizar_grupo, el mismo
camino de la web. Lo que no se puede cambiar se dice antes de preguntar, nunca después del sí.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.reglas_texto_wpp import nombre_tarjeta_wpp
from app.models.billetera import Billetera
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import TipoTransaccion, Transaccion
from app.routers.whatsapp.cuentas_wpp import nombre_wpp
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import cuotas_service, cuotas_sin_tarjeta_service
from app.services.definiciones_service import es_devolucion_parte, es_espejo
from app.utils.fecha import hoy_argentina

AVISO_CUOTAS = "Las cuotas no se cambian por acá. Borrala con _borralo_ y mandamela de nuevo."
AVISO_CUOTAS_SIN_ANOTAR = "Las cuotas no se cambian por acá. Mandame el gasto de nuevo, con las cuotas."
AVISO_CUENTA = "Esa compra es con tarjeta. Borrala con _borralo_ y mandamela de nuevo."
AVISO_CUOTA_PASADA = "Con esa fecha ya salió una cuota. Borrala con _borralo_ y mandamela de nuevo."
AVISO_PAGAS = "Esa compra ya tiene cuotas pagas. Cambiala en miargentum.com"
AVISO_REINTEGRO = "Primero sacá el reintegro en miargentum.com y después cambiá la compra."


def _grupo_de(db: Session, tx: Transaccion) -> GrupoCuotas | None:
    return db.execute(
        select(GrupoCuotas).where(GrupoCuotas.transaccion_padre_id == tx.id)
    ).scalar_one_or_none()


def aviso_no_se_puede(db: Session, tx: Transaccion, cambios: dict) -> str | None:
    """Por qué no se puede corregir así una compra con tarjeta o en cuotas; None si se puede."""
    grupo = _grupo_de(db, tx)
    if grupo is None or not {"monto", "fecha", "billetera_id"} & cambios.keys():
        return None
    if grupo.tarjeta_id and "billetera_id" in cambios:
        return AVISO_CUENTA
    if any(c.pagada for c in grupo.cuotas):
        return AVISO_PAGAS
    espejos = db.execute(select(Transaccion).where(Transaccion.reintegro_de_id == tx.id)).scalars()
    if any(es_espejo(e) and not es_devolucion_parte(e) for e in espejos):
        return AVISO_REINTEGRO
    if not grupo.tarjeta_id and cambios.get("fecha") and _primera_cuota(cambios) < hoy_argentina():
        return AVISO_CUOTA_PASADA
    return None


def mismas_cuotas(db: Session, tx: Transaccion, cantidad: int | None) -> bool:
    """La compra ya está anotada en esa cantidad de cuotas (una compra común es en un pago)."""
    grupo = _grupo_de(db, tx) if getattr(tx, "id", None) else None
    return cantidad == (grupo.cantidad_cuotas if grupo else 1)


def _primera_cuota(cambios: dict) -> date:
    """Sin tarjeta, la primera cuota sale un mes después de la compra (igual que al anotarla)."""
    return date.fromisoformat(str(cambios["fecha"])) + relativedelta(months=1)


def aplicar_en_la_compra(db: Session, tx: Transaccion, cambios: dict) -> dict:
    """
    Cambia monto, fecha y cuenta de la compra y de sus cuotas. Devuelve los cambios que quedan por
    hacer en el movimiento (la categoría). Nunca hace commit.
    """
    grupo = _grupo_de(db, tx)
    if grupo is None:
        return cambios
    datos = {}
    if cambios.get("monto") is not None:
        datos["monto_total_nuevo"] = Decimal(str(cambios["monto"]))
    if cambios.get("fecha") and not grupo.tarjeta_id:
        tx.fecha = date.fromisoformat(str(cambios["fecha"]))
        cuotas_sin_tarjeta_service.cambiar_fecha(db, grupo, _primera_cuota(cambios))
    elif cambios.get("fecha"):
        datos["fecha_referencia"] = date.fromisoformat(str(cambios["fecha"]))
    if cambios.get("billetera_id"):
        datos["billetera_id"] = UUID(str(cambios["billetera_id"]))
    if datos:
        cuotas_service.actualizar_grupo(db, grupo, GrupoCuotasUpdate(**datos), commit=False)
    return {k: v for k, v in cambios.items() if k in ("categoria_id", "subcategoria_id")}


def con_que_se_pago(db: Session, tx: Transaccion, cuenta: str | None = None) -> str:
    """ "desde Galicia", "en Galicia" (ingreso) o "con la Visa Galicia •••• 1506"."""
    tarjeta = db.get(TarjetaCredito, tx.tarjeta_id) if getattr(tx, "tarjeta_id", None) else None
    if tarjeta is not None:
        return f"con la {nombre_tarjeta_wpp(tarjeta)}"
    if cuenta is None:
        billetera = db.get(Billetera, tx.billetera_id) if tx.billetera_id else None
        cuenta = nombre_wpp(billetera) if billetera else "tu cuenta"
    return f"{'en' if tx.tipo == TipoTransaccion.INGRESO else 'desde'} {cuenta}"
