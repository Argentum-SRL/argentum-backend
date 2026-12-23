"""
Ayudas comunes para anotar gastos y pases de división en las finanzas de cada persona (7.14 D2).

Maneja cuentas, tarjetas, categorías de egreso por nombre, filas manuales con marca de grupo,
lectura de anotaciones y renombrado de descripciones al cambiar el nombre del grupo. Todo hace
flush y nunca commit; el saldo se mueve siempre por aplicar_impacto_saldo con cuentas bloqueadas.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.deuda import Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import presupuesto_service, transaccion_service
from app.services.definiciones_service import (
    cond_cuenta_automatica,
    es_billetera_de_inversion,
)
from app.services.deudas import deudas_de_grupo
from app.services.division import errores
from app.services.division.errores import ErrorDivision
from app.services.plazo_fijo_service import es_plazo_fijo
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras

_TEXTO_TARJETA_NO_EXISTE = "No se encontró esa tarjeta."


def valor_enum(val: object) -> str:
    return val.value if hasattr(val, "value") else str(val)


def cuenta_operable(b: Optional[Billetera], usuario_id: UUID, moneda: Moneda) -> bool:
    """True si la cuenta pertenece al usuario, coincide en moneda, está activa y mueve plata."""
    if b is None or b.usuario_id != usuario_id:
        return False
    if valor_enum(b.estado) != EstadoBilletera.ACTIVA.value:
        return False
    if es_plazo_fijo(b) or es_billetera_de_inversion(b):
        return False
    return valor_enum(b.moneda) == valor_enum(moneda)


def obtener_cuenta(db: Session, usuario_id: UUID, cuenta_id: UUID, moneda: Moneda) -> Billetera:
    """Busca una cuenta propia operable en la moneda pedida; frena con ErrorDivision."""
    b = db.execute(
        select(Billetera).where(Billetera.id == cuenta_id, Billetera.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if b is None:
        raise ErrorDivision(errores.CUENTA_NO_EXISTE, 404)
    if (
        valor_enum(b.estado) == EstadoBilletera.ARCHIVADA.value
        or es_plazo_fijo(b)
        or es_billetera_de_inversion(b)
    ):
        raise ErrorDivision(errores.CUENTA_NO_MUEVE, 400)
    if valor_enum(b.moneda) != valor_enum(moneda):
        raise ErrorDivision(errores.CUENTA_OTRA_MONEDA, 400)
    return b


def obtener_tarjeta(db: Session, usuario_id: UUID, tarjeta_id: UUID) -> TarjetaCredito:
    """Busca una tarjeta propia; si no existe o es ajena, 404 con el texto de transacciones."""
    tarjeta = db.execute(
        select(TarjetaCredito).where(
            TarjetaCredito.id == tarjeta_id, TarjetaCredito.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    if tarjeta is None:
        raise ErrorDivision(_TEXTO_TARJETA_NO_EXISTE, 404)
    return tarjeta


def resolver_forma_pago(
    db: Session, usuario_id: UUID, datos_pago: dict[str, Any], moneda: Moneda
) -> tuple[UUID, Optional[UUID], MetodoPago, int]:
    """Valida cuenta/tarjeta y devuelve (billetera_id, tarjeta_id, metodo_pago, cuotas)."""
    if datos_pago.get("tarjeta_id"):
        tarjeta = obtener_tarjeta(db, usuario_id, UUID(datos_pago["tarjeta_id"]))
        if datos_pago.get("cuenta_id"):
            b = db.execute(
                select(Billetera).where(
                    Billetera.id == UUID(datos_pago["cuenta_id"]),
                    Billetera.usuario_id == usuario_id,
                )
            ).scalar_one_or_none()
            if b is None:
                raise ErrorDivision(errores.CUENTA_NO_EXISTE, 404)
        return tarjeta.billetera_id, tarjeta.id, MetodoPago.CREDITO, int(datos_pago.get("cuotas") or 1)
    billetera = obtener_cuenta(db, usuario_id, UUID(datos_pago["cuenta_id"]), moneda)
    metodo_raw = datos_pago.get("metodo_pago")
    metodo = (
        MetodoPago(metodo_raw)
        if metodo_raw
        else (MetodoPago.EFECTIVO if billetera.es_efectivo else MetodoPago.DEBITO)
    )
    return billetera.id, None, metodo, 1


def normalizar_pago(mi_pago: Any) -> Optional[dict[str, Any]]:
    """Convierte MiPagoIn o dict a un JSON limpio para guardar en datos_pago."""
    if mi_pago is None:
        return None
    datos = (
        mi_pago.model_dump(exclude_none=True)
        if hasattr(mi_pago, "model_dump")
        else {k: v for k, v in dict(mi_pago).items() if v is not None}
    )
    limpio: dict[str, Any] = {}
    for k in ("transaccion_id", "cuenta_id", "tarjeta_id"):
        if datos.get(k) is not None:
            limpio[k] = str(datos[k])
    if datos.get("metodo_pago") is not None:
        limpio["metodo_pago"] = valor_enum(datos["metodo_pago"])
    if datos.get("cuotas") is not None:
        limpio["cuotas"] = int(datos["cuotas"])
    if isinstance(datos.get("fechas_prepago"), dict):
        limpio["fechas_prepago"] = dict(datos["fechas_prepago"])
    return limpio or None


def crear_compra(
    db: Session, usuario_id: UUID, descripcion: str, monto: Decimal, moneda: Moneda, fecha: date,
    cat_id: Optional[UUID], subcat_id: Optional[UUID],
    forma: tuple[UUID, Optional[UUID], MetodoPago, int], anot_id: UUID,
) -> Transaccion:
    """Crea la compra entera vía transaccion_service (commit=False) y la marca con la anotación."""
    billetera_id, tarjeta_id, metodo, cuotas = forma
    info = (
        InfoCuotas(
            cantidad_cuotas=cuotas, cuota_inicial=1, tiene_interes=False,
            tasa_interes=None, monto_total=monto, proximo_resumen=False,
        )
        if tarjeta_id is not None
        else None
    )
    compra = transaccion_service.crear_transaccion(
        db, usuario_id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO, monto=monto, moneda=moneda, fecha=fecha,
            descripcion=descripcion[:300], categoria_id=cat_id, subcategoria_id=subcat_id,
            metodo_pago=metodo, billetera_id=billetera_id, tarjeta_id=tarjeta_id,
            es_padre_cuotas=tarjeta_id is not None, info_cuotas=info,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        ),
        commit=False,
    )
    compra.anotacion_division_id = anot_id
    db.flush()
    return compra


def cuenta_automatica(
    db: Session, usuario_id: UUID, moneda: Moneda, deuda: Optional[Deuda]
) -> Optional[Billetera]:
    """Cuenta de la deuda del grupo si sirve; si no, día a día activa más vieja de esa moneda."""
    if deuda is not None and deuda.billetera_id is not None:
        b = db.get(Billetera, deuda.billetera_id)
        if cuenta_operable(b, usuario_id, moneda):
            return b
    candidatas = db.execute(
        select(Billetera)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.moneda == moneda,
            Billetera.estado == EstadoBilletera.ACTIVA,
            cond_cuenta_automatica(),
        )
        .order_by(Billetera.fecha_creacion.asc(), Billetera.id.asc())
    ).scalars().all()
    return next((b for b in candidatas if not es_plazo_fijo(b) and not es_billetera_de_inversion(b)), None)


def categoria_egreso_por_nombre(
    db: Session, categoria: Optional[str], subcategoria: Optional[str]
) -> tuple[Optional[UUID], Optional[UUID]]:
    """Resuelve (categoria_id, subcategoria_id) de egresos por nombre; sin categoría usa Otros."""
    cat = None
    if categoria:
        cat = db.execute(
            select(Categoria).where(
                func.lower(Categoria.nombre) == categoria.strip().lower(),
                Categoria.tipo == TipoCategoria.EGRESO,
                Categoria.estado == EstadoCategoria.ACTIVA,
            )
        ).scalars().first()
    if cat is None:
        cat = db.execute(
            select(Categoria).where(
                func.lower(Categoria.nombre) == "otros",
                Categoria.tipo == TipoCategoria.EGRESO,
                Categoria.estado == EstadoCategoria.ACTIVA,
            )
        ).scalars().first()
    if cat is None:
        return None, None
    sub = None
    if categoria and subcategoria:
        sub = db.execute(
            select(Subcategoria).where(
                Subcategoria.categoria_id == cat.id,
                func.lower(Subcategoria.nombre) == subcategoria.strip().lower(),
            )
        ).scalars().first()
    return cat.id, (sub.id if sub is not None else None)


def crear_fila_manual(
    db: Session,
    usuario_id: UUID,
    billetera: Billetera,
    *,
    tipo: TipoTransaccion,
    monto: Decimal,
    moneda: Moneda,
    fecha: date,
    descripcion: str,
    categoria_id: Optional[UUID],
    subcategoria_id: Optional[UUID],
    hoy: date,
    anotacion_id: UUID,
    reintegro_de_id: Optional[UUID] = None,
    tipo_espejo: Optional[str] = None,
    grupo_cuotas_id: Optional[UUID] = None,
    cuenta_como_gasto: bool = True,
    fecha_creacion: Optional[datetime] = None,
) -> Transaccion:
    """Crea una transacción manual confirmada y marcada; mueve saldo y presupuesto si <= hoy."""
    bloqueadas = bloquear_billeteras(db, [billetera.id], usuario_id)
    cuenta = bloqueadas.get(billetera.id) or billetera
    if cuenta.es_efectivo:
        metodo = MetodoPago.EFECTIVO
    else:
        metodo = MetodoPago.TRANSFERENCIA if tipo == TipoTransaccion.INGRESO else MetodoPago.DEBITO

    tx = Transaccion(
        usuario_id=usuario_id, tipo=tipo, monto=monto, moneda=moneda, fecha=fecha,
        descripcion=descripcion[:300], categoria_id=categoria_id, subcategoria_id=subcategoria_id,
        metodo_pago=metodo, billetera_id=cuenta.id, tarjeta_id=None, es_padre_cuotas=False,
        es_cuota_hija=False, grupo_cuotas_id=grupo_cuotas_id, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA, saldo_aplicado=False,
        reintegro_de_id=reintegro_de_id, tipo_espejo=tipo_espejo,
        anotacion_division_id=anotacion_id,
        fecha_creacion=fecha_creacion or datetime.now(timezone.utc),
    )
    db.add(tx)
    if fecha <= hoy:
        impacto = monto if tipo == TipoTransaccion.INGRESO else -monto
        aplicar_impacto_saldo(cuenta, impacto, fecha)
        tx.saldo_aplicado = True
    db.flush()
    if cuenta_como_gasto and fecha <= hoy:
        presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=False, commit=False)
    return tx


def quitar_movimiento_de_anotacion(db: Session, anot: AnotacionDivision) -> None:
    """Quita el movimiento de deuda ligado a la anotación (y la deuda si quedó vacía)."""
    if anot.movimiento_deuda_id is None:
        return
    mov = db.get(MovimientoDeuda, anot.movimiento_deuda_id)
    anot.movimiento_deuda_id = None
    db.flush()
    if mov is not None:
        deudas_de_grupo.quitar_movimiento(db, mov)


def actualizar_descripcion_compra(db: Session, compra: Transaccion, descripcion: str) -> None:
    """Actualiza la descripción de una compra creada (y su grupo de cuotas, si tiene)."""
    nueva = descripcion[:300]
    if compra.descripcion == nueva:
        return
    compra.descripcion = nueva
    if compra.grupo_cuotas_id is not None:
        gc = db.get(GrupoCuotas, compra.grupo_cuotas_id)
        if gc is not None:
            gc.descripcion = nueva[:200]
            for c in db.scalars(select(Cuota).where(Cuota.grupo_id == gc.id)).all():
                if c.transaccion is not None:
                    c.transaccion.descripcion = (
                        f"{nueva} (Cuota {c.numero_cuota}/{gc.cantidad_cuotas})"
                    )[:300]
    db.flush()


def renombrar_grupo_en_finanzas(
    db: Session, grupo_id: UUID, viejo_nombre: str, nuevo_nombre: str
) -> None:
    """Renombra la deuda del grupo y las descripciones de las filas creadas por el grupo."""
    deudas_de_grupo.renombrar_grupo(db, grupo_id, nuevo_nombre)
    viejo_sufijo, nuevo_sufijo = f"({viejo_nombre})", f"({nuevo_nombre})"
    anotaciones = db.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.grupo_id == grupo_id,
            AnotacionDivision.transaccion_creada.is_(True),
            AnotacionDivision.transaccion_id.is_not(None),
        )
    ).scalars().all()
    for anot in anotaciones:
        tx = db.get(Transaccion, anot.transaccion_id)
        if tx is not None and viejo_sufijo in (tx.descripcion or ""):
            actualizar_descripcion_compra(db, tx, tx.descripcion.replace(viejo_sufijo, nuevo_sufijo))
    db.flush()
