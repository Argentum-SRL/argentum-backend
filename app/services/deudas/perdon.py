"""
Perdonar lo que falta de una deuda con una persona (7.1 T2).

- Te deben: perdonás lo que te falta cobrar; ese día pasa a gasto en Otros > Regalos (o Ayuda
  familiar si es de la familia).
- Debés: te perdonan lo que te falta devolver; ese día pasa a ingreso en Otros > Regalos (o
  Ayuda familiar).
Perdonar no mueve plata. Si la deuda tiene cuenta, se anotan dos transacciones del mismo monto
que no cambian el saldo: lo perdonado (gasto o ingreso, rol perdon) y el cierre de la parte de la
deuda (cobrado o devuelto, no es gasto ni ingreso). Así Análisis ve el gasto o el ingreso y la
cuenta no cambia. Sin cuenta, solo se anota el perdón. La deuda queda perdonada; borrar el
perdón la vuelve a abrir (pagos.actualizar_estado).
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.categoria import TipoCategoria
from app.models.deuda import (
    ROL_COBRADO,
    ROL_DEVUELTO,
    ROL_PERDON,
    Deuda,
    EstadoDeuda,
    MovimientoDeuda,
    SentidoDeuda,
    TipoDeuda,
    TipoMovimientoDeuda,
)
from app.services.deudas import errores
from app.services.deudas.deudas_de_grupo import frenar_si_es_de_grupo
from app.services.deudas.pagos import saldo_a
from app.services.deudas.vinculos import CERO, agregar_transaccion, categoria_otros
from app.utils.fecha import hoy_argentina

NOTA_PERDON = "Perdonada"


def perdonar(
    db: Session,
    deuda: Deuda,
    *,
    fecha: Optional[date] = None,
    familiar: bool = False,
    hoy: Optional[date] = None,
) -> MovimientoDeuda:
    """Perdona lo que falta (a esa fecha) de una deuda activa con una persona."""
    hoy = hoy or hoy_argentina()
    frenar_si_es_de_grupo(deuda)
    if deuda.tipo != TipoDeuda.PERSONA:
        raise errores.ErrorDeuda(errores.SOLO_PERSONA_PERDON)
    if deuda.estado != EstadoDeuda.ACTIVA:
        raise errores.ErrorDeuda(errores.YA_CERRADA)
    fecha = fecha or hoy
    if fecha > hoy:
        raise errores.ErrorDeuda(errores.FECHA_FUTURA_GENERAL)
    falta = saldo_a(deuda, fecha)
    if falta <= CERO:
        raise errores.ErrorDeuda(errores.NADA_QUE_PERDONAR)

    mov = MovimientoDeuda(
        deuda_id=deuda.id, usuario_id=deuda.usuario_id, tipo=TipoMovimientoDeuda.PERDON,
        monto_capital=falta, fecha=fecha, nota=NOTA_PERDON,
    )
    deuda.movimientos.append(mov)
    db.add(mov)
    db.flush()

    billetera = db.get(Billetera, deuda.billetera_id) if deuda.billetera_id is not None else None
    if billetera is not None:
        subcategoria = "Ayuda familiar" if familiar else "Regalos"
        if deuda.sentido == SentidoDeuda.TE_DEBEN:
            categoria = categoria_otros(db, subcategoria, TipoCategoria.EGRESO)
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_PERDON, falta, fecha,
                f"Le perdonaste a {deuda.nombre} lo que te debía", hoy,
                entra=False, categoria=categoria,
            )
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_COBRADO, falta, fecha,
                f"Cierre de lo que te debía {deuda.nombre}", hoy,
            )
        else:
            categoria = categoria_otros(db, subcategoria, TipoCategoria.INGRESO)
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_PERDON, falta, fecha,
                f"{deuda.nombre} te perdonó lo que le debías", hoy,
                entra=True, categoria=categoria,
            )
            agregar_transaccion(
                db, deuda, mov, billetera, ROL_DEVUELTO, falta, fecha,
                f"Cierre de lo que le debías a {deuda.nombre}", hoy,
            )
    deuda.estado, deuda.fecha_cierre = EstadoDeuda.PERDONADA, fecha
    db.flush()
    return mov
