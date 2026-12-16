from datetime import date
import logging
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select, desc
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.transferencia_interna import TransferenciaInterna
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.models.usuario import Moneda
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras
from app.utils.fecha import hoy_argentina

logger = logging.getLogger(__name__)


def obtener_transferencias(db: Session, usuario_id: UUID):
    return db.execute(
        select(TransferenciaInterna)
        .where(TransferenciaInterna.usuario_id == usuario_id)
        .order_by(desc(TransferenciaInterna.fecha), desc(TransferenciaInterna.fecha_creacion))
    ).scalars().all()


def obtener_totales_transferencias(
    db: Session,
    usuario_id: UUID,
    desde: date | None = None,
    hasta: date | None = None,
    billetera_id: UUID | None = None,
    tipo_operacion: str = "todas",
    busqueda: str | None = None,
) -> dict:
    """
    Calcula totales de transferencias por moneda de origen aplicando los mismos
    filtros que useTransferenciasFilters.ts (fechas, billetera, cuentas/fx y búsqueda).
    """
    transferencias = obtener_transferencias(db, usuario_id)
    billeteras = db.execute(
        select(Billetera).where(Billetera.usuario_id == usuario_id)
    ).scalars().all()
    b_map = {b.id: b for b in billeteras}

    q = (busqueda or "").strip().lower()
    total_ars = Decimal("0.00")
    total_usd = Decimal("0.00")

    def _m_str(val) -> str:
        if val is None:
            return ""
        return val.value if hasattr(val, "value") else str(val)

    for tx in transferencias:
        if desde is not None and tx.fecha < desde:
            continue
        if hasta is not None and tx.fecha > hasta:
            continue
        if billetera_id is not None and (
            tx.billetera_origen_id != billetera_id
            and tx.billetera_destino_id != billetera_id
        ):
            continue

        orig = b_map.get(tx.billetera_origen_id)
        dest = b_map.get(tx.billetera_destino_id)
        m_orig = (
            _m_str(tx.moneda_origen)
            or (_m_str(orig.moneda) if orig else "")
            or _m_str(tx.moneda)
        )
        m_dest = (
            _m_str(tx.moneda_destino)
            or (_m_str(dest.moneda) if dest else "")
            or _m_str(tx.moneda)
        )
        es_misma = m_orig == m_dest

        if tipo_operacion == "cuentas" and not es_misma:
            continue
        if tipo_operacion == "fx" and es_misma:
            continue

        if q:
            nombre_orig = (orig.nombre if orig else "").lower()
            nombre_dest = (dest.nombre if dest else "").lower()
            notas = (tx.notas or "").lower()
            monto_str = str(tx.monto if tx.monto is not None else "")
            monto_dest_str = str(
                tx.monto_destino if tx.monto_destino is not None else ""
            )
            if not (
                q in nombre_orig
                or q in nombre_dest
                or q in notas
                or q in monto_str
                or q in monto_dest_str
            ):
                continue

        monto = Decimal(
            str(tx.monto_origen if tx.monto_origen is not None else tx.monto)
        )
        if m_orig == "ARS":
            total_ars += monto
        elif m_orig == "USD":
            total_usd += monto

    return {
        "total_ars": total_ars.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        "total_usd": total_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
    }


def obtener_transferencia(db: Session, usuario_id: UUID, transferencia_id: UUID) -> TransferenciaInterna:
    tr = db.execute(
        select(TransferenciaInterna).where(
            TransferenciaInterna.id == transferencia_id, 
            TransferenciaInterna.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    
    if not tr:
        raise HTTPException(status_code=404, detail="No se encontró esa transferencia.")
    return tr


def calcular_monto_destino(
    monto_origen: Decimal,
    cotizacion: Decimal,
    moneda_origen: Moneda,
    moneda_destino: Moneda,
) -> Decimal:
    """
    Calcula el monto de destino para una transferencia con cambio de moneda
    (ARS a USD o USD a ARS) redondeado a centavos con ROUND_HALF_UP.
    """
    if moneda_origen == Moneda.ARS and moneda_destino == Moneda.USD:
        return (monto_origen / cotizacion).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif moneda_origen == Moneda.USD and moneda_destino == Moneda.ARS:
        return (monto_origen * cotizacion).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        raise ValueError("La cotización solo aplica entre pesos y dólares.")


def crear_transferencia(
    db: Session,
    usuario_id: UUID,
    data: TransferenciaInternaCreate,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> TransferenciaInterna:
    # 1. Validar billeteras bloqueándolas juntas ordenadas por id
    billeteras = bloquear_billeteras(db, [data.billetera_origen_id, data.billetera_destino_id], usuario_id)
    b_origen = billeteras.get(data.billetera_origen_id)
    b_destino = billeteras.get(data.billetera_destino_id)

    if not b_origen:
        raise HTTPException(status_code=404, detail="No se encontró la billetera de origen.")
    if not b_destino:
        raise HTTPException(status_code=404, detail="No se encontró la billetera de destino.")

    # Validar que las billeteras estén activas
    if b_origen.estado != EstadoBilletera.ACTIVA:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La billetera {b_origen.nombre_visible} está archivada. "
                "Reactivala o elegí otra."
            ),
        )
    if b_destino.estado != EstadoBilletera.ACTIVA:
        raise HTTPException(
            status_code=400,
            detail=(
                f"La billetera {b_destino.nombre_visible} está archivada. "
                "Reactivala o elegí otra."
            ),
        )

    # Plazo fijo: nunca recibe plata y solo la manda cuando ya venció
    from app.services.plazo_fijo_service import controlar_plazo_fijo
    controlar_plazo_fijo(b_origen, puede_salir_vencido=True, hoy=hoy_argentina())
    controlar_plazo_fijo(b_destino)

    # 2. Validar montos y monedas
    from app.services.transaccion_service import _validar_moneda_coincide
    _validar_moneda_coincide(data.moneda, b_origen)

    monto_origen = data.monto_origen if data.monto_origen is not None else data.monto
    if monto_origen <= Decimal("0"):
        raise HTTPException(status_code=400, detail="Ingresá un monto mayor a 0.")

    es_misma_moneda = (b_origen.moneda == b_destino.moneda)

    if es_misma_moneda:
        # Camino transferencias misma moneda (comportamiento intacto)
        monto_destino = data.monto_destino if data.monto_destino is not None else monto_origen
        if data.monto_destino is not None and data.monto_destino != monto_origen:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Entre billeteras de la misma moneda, "
                    "sale y entra el mismo monto."
                ),
            )
        moneda_origen = b_origen.moneda
        moneda_destino = b_destino.moneda
        cotizacion = None
    else:
        # Transferencia entre monedas distintas (Compra/Venta de moneda extranjera)
        moneda_origen = b_origen.moneda
        moneda_destino = b_destino.moneda
        if data.moneda_destino:
            _validar_moneda_coincide(data.moneda_destino, b_destino)

        if (data.monto_destino is None or data.monto_destino <= Decimal("0")) and data.cotizacion is not None:
            monto_destino = calcular_monto_destino(
                monto_origen=monto_origen,
                cotizacion=data.cotizacion,
                moneda_origen=moneda_origen,
                moneda_destino=moneda_destino,
            )
            cotizacion = data.cotizacion.quantize(Decimal("0.0001"))
        elif data.monto_destino is not None and data.monto_destino > Decimal("0"):
            monto_destino = data.monto_destino
            # Convención de cotización implícita: siempre ARS / USD (pesos por cada dólar)
            if moneda_origen == Moneda.ARS and moneda_destino == Moneda.USD:
                # Compra de dólares: pesos que salen / dólares que entran
                cotizacion = (monto_origen / monto_destino).quantize(Decimal("0.0001"))
            elif moneda_origen == Moneda.USD and moneda_destino == Moneda.ARS:
                # Venta de dólares: pesos que entran / dólares que salen
                cotizacion = (monto_destino / monto_origen).quantize(Decimal("0.0001"))
            else:
                cotizacion = (monto_origen / monto_destino).quantize(Decimal("0.0001"))
        else:
            raise HTTPException(
                status_code=400,
                detail="Ingresá cuánto entró en la billetera de destino.",
            )

    # 3. Manejo de comisión opcional (gasto real)
    tx_comision_id = None
    monto_comision = None
    moneda_comision = None

    if data.monto_comision is not None and data.monto_comision > Decimal("0"):
        monto_comision = data.monto_comision
        moneda_comision = data.moneda_comision or b_origen.moneda

        # Determinar billetera para debitar la comisión
        if moneda_comision == b_origen.moneda:
            billetera_comision = b_origen
        elif moneda_comision == b_destino.moneda:
            billetera_comision = b_destino
        else:
            raise HTTPException(
                status_code=400,
                detail=(
                    "La comisión tiene que estar en la moneda "
                    "de una de las dos billeteras."
                ),
            )

        # Generar transacción de egreso por la comisión (Categoría Banco -> Subcategoría Comisiones y gastos bancarios)
        from app.models.categoria import Categoria
        from app.models.subcategoria import Subcategoria
        from app.models.transaccion import TipoTransaccion, MetodoPago, OrigenTransaccion
        from app.schemas.transaccion import TransaccionCreate
        from app.services import transaccion_service

        cat_banco = db.query(Categoria).filter(Categoria.nombre.ilike("Banco")).first()
        subcat_comision = None
        if cat_banco:
            subcat_comision = db.query(Subcategoria).filter(
                Subcategoria.categoria_id == cat_banco.id,
                Subcategoria.nombre.ilike("%Comisiones%")
            ).first()

        tx_create = TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto_comision,
            moneda=moneda_comision,
            fecha=data.fecha,
            descripcion="Comisión por operación bancaria",
            categoria_id=cat_banco.id if cat_banco else None,
            subcategoria_id=subcat_comision.id if subcat_comision else None,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=billetera_comision.id,
            origen=OrigenTransaccion.MANUAL
        )
        # crear_transaccion descuenta el saldo de billetera_comision automáticamente
        tx_comision = transaccion_service.crear_transaccion(db, usuario_id, tx_create, commit=False)
        tx_comision_id = tx_comision.id

    # 4. Crear registro de TransferenciaInterna
    nueva_tr = TransferenciaInterna(
        usuario_id=usuario_id,
        billetera_origen_id=b_origen.id,
        billetera_destino_id=b_destino.id,
        monto=monto_origen,
        moneda=moneda_origen,
        monto_origen=monto_origen,
        monto_destino=monto_destino,
        moneda_origen=moneda_origen,
        moneda_destino=moneda_destino,
        cotizacion=cotizacion,
        transaccion_comision_id=tx_comision_id,
        monto_comision=monto_comision,
        moneda_comision=moneda_comision,
        fecha=data.fecha,
        notas=data.notas,
    )

    # 5. Impactar saldos de la transferencia propiamente dicha
    # Se descuenta de origen en su moneda y se suma a destino en la suya
    aplicar_impacto_saldo(b_origen, -monto_origen, data.fecha)
    aplicar_impacto_saldo(b_destino, monto_destino, data.fecha)

    db.add(nueva_tr)
    if commit:
        db.commit()
        db.refresh(nueva_tr)
    else:
        db.flush()
    return nueva_tr


def eliminar_transferencia(
    db: Session,
    usuario_id: UUID,
    transferencia_id: UUID,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
):
    tr = obtener_transferencia(db, usuario_id, transferencia_id)

    # Revertir impactos de saldos entre las billeteras bloqueándolas juntas desde el inicio
    billeteras = bloquear_billeteras(db, [tr.billetera_origen_id, tr.billetera_destino_id], usuario_id)
    b_origen = billeteras.get(tr.billetera_origen_id)
    b_destino = billeteras.get(tr.billetera_destino_id)

    # Si tenía comisión vinculada, revertir y eliminar la transacción de gasto de comisión
    if tr.transaccion_comision_id:
        try:
            from app.services import transaccion_service
            transaccion_service.eliminar_transaccion(db, usuario_id, tr.transaccion_comision_id, commit=False)
        except HTTPException as e:
            if e.status_code != 404:
                logger.error(f"Error al revertir comisión {tr.transaccion_comision_id} de transferencia {tr.id}: {e}")
                raise

    if not b_origen:
        raise HTTPException(
            status_code=500,
            detail="No se pudo eliminar la transferencia. Probá de nuevo.",
        )
    if not b_destino:
        raise HTTPException(
            status_code=500,
            detail="No se pudo eliminar la transferencia. Probá de nuevo.",
        )

    monto_origen = tr.monto_origen if tr.monto_origen is not None else tr.monto
    monto_destino = tr.monto_destino if tr.monto_destino is not None else tr.monto

    # Revertir saldos por su moneda
    aplicar_impacto_saldo(b_origen, monto_origen, tr.fecha)
    aplicar_impacto_saldo(b_destino, -monto_destino, tr.fecha)

    db.delete(tr)
    if commit:
        db.commit()
    else:
        db.flush()
    return {"detail": "Transferencia eliminada."}
