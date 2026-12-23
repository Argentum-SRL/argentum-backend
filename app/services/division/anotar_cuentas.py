"""
Ayudas comunes para anotar gastos y pases de división en las finanzas de cada persona (7.14 D2).

Maneja cuentas, tarjetas, categorías de egreso, la compra creada por el grupo y el renombrado de
descripciones al cambiar el nombre del grupo. Todo hace flush y nunca commit.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.deuda import Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision, GastoDivision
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
from app.services import transaccion_service
from app.services.definiciones_service import (
    cond_cuenta_automatica,
    cond_reintegro_de,
    es_billetera_de_inversion,
    es_espejo,
)
from app.services.deudas import deudas_de_grupo
from app.services.division import errores
from app.services.division.errores import ErrorDivision
from app.services.plazo_fijo_service import es_plazo_fijo
from app.utils.cuotas import monto_efectivo_cuota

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
    """Convierte MiPagoIn, MedioPagoIn o dict a un JSON limpio para guardar en datos_pago."""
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
    if datos.get("monto") is not None:
        limpio["monto"] = str(Decimal(str(datos["monto"])).quantize(Decimal("0.01")))
    if datos.get("resto_sin_anotar"):
        limpio["resto_sin_anotar"] = True
    if datos.get("recibe_reintegro"):
        limpio["recibe_reintegro"] = True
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


def _cuotas_de(db: Session, compra: Transaccion) -> list[Cuota]:
    if compra.grupo_cuotas_id is None:
        return []
    return list(db.scalars(select(Cuota).where(Cuota.grupo_id == compra.grupo_cuotas_id)).all())


def esta_prepagada(db: Session, compra: Transaccion) -> bool:
    """True si se prepagaron cuotas: quedaron en 0 y la plata salió en otro movimiento."""
    return any(
        c.pagada and c.transaccion is not None and c.transaccion.monto == 0
        and monto_efectivo_cuota(c) > 0
        for c in _cuotas_de(db, compra)
    )


def prepago_vivo(db: Session, datos_pago: dict[str, Any]) -> Optional[str]:
    """Saca de datos_pago el movimiento que prepagó la compra; None si no hay o ya se eliminó."""
    prepago_id = datos_pago.pop("prepago_id", None)
    existe = prepago_id is not None and db.get(Transaccion, UUID(prepago_id)) is not None
    return prepago_id if existe else None


def _categoria_ya_puesta(
    db: Session, anot: Optional[AnotacionDivision]
) -> Optional[tuple[UUID, Optional[UUID]]]:
    """La categoría que tiene hoy lo anotado."""
    if anot is None:
        return None
    if anot.transaccion_creada and anot.transaccion_id is not None:
        filas = [db.get(Transaccion, anot.transaccion_id)]
    else:
        de_mas = (anot.datos_pago or {}).get("reintegro_de_mas", [])
        filas = [
            tx
            for tx in db.scalars(
                select(Transaccion).where(
                    Transaccion.anotacion_division_id == anot.id,
                    Transaccion.tipo == TipoTransaccion.EGRESO,
                    Transaccion.rol_deuda.is_(None),
                )
            ).all()
            if tx.id != anot.transaccion_id and not es_espejo(tx) and str(tx.id) not in de_mas
        ]
    tx = next((f for f in filas if f is not None and f.categoria_id is not None), None)
    return (tx.categoria_id, tx.subcategoria_id) if tx is not None else None


def categoria_que_va(
    db: Session, anot: Optional[AnotacionDivision], gasto: GastoDivision,
    antes: Optional[tuple[Optional[str], Optional[str]]],
) -> tuple[Optional[UUID], Optional[UUID]]:
    """La categoría del gasto, salvo que esa persona haya elegido otra para lo suyo."""
    del_gasto = categoria_egreso_por_nombre(db, gasto.categoria, gasto.subcategoria)
    puesta = _categoria_ya_puesta(db, anot)
    if puesta is None:
        return del_gasto
    la_de_antes = categoria_egreso_por_nombre(db, *antes) if antes is not None else del_gasto
    return del_gasto if puesta == la_de_antes else puesta


def cambiar_categoria_compra(
    db: Session, compra: Transaccion, cat_id: Optional[UUID], subcat_id: Optional[UUID]
) -> None:
    """Cambia la categoría de una compra creada, con sus cuotas y su reintegro, sin rehacerla."""
    reintegros = db.scalars(select(Transaccion).where(cond_reintegro_de(compra.id))).all()
    hijas = [c.transaccion for c in _cuotas_de(db, compra) if c.transaccion is not None]
    for tx in (compra, *hijas, *reintegros):
        tx.categoria_id, tx.subcategoria_id = cat_id, subcat_id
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
