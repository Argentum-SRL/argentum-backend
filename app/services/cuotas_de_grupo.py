"""Compras con tarjeta que anotó un grupo de División: sus cuotas y los pares de lo que es de otros."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import Transaccion
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services.transaccion_de_grupo import (
    TEXTO_GRUPO_EDITAR,
    TEXTO_GRUPO_ELIMINAR,
    _compra_corregible,
    corregir_monto_con_tarjeta,
    de_grupo_borrado,
    es_prepagada,
    frenar_compra_suelta,
    mover_fila_de_par,
)
from app.utils.fecha import hoy_argentina


def es_grupo_de_division(db: Session, grupo: GrupoCuotas) -> bool:
    """True si la compra padre de este grupo de cuotas está marcada por un grupo de división."""
    if grupo.transaccion_padre_id is None:
        return False
    anot_id = db.execute(
        select(Transaccion.anotacion_division_id).where(
            Transaccion.id == grupo.transaccion_padre_id
        )
    ).scalar_one_or_none()
    return anot_id is not None


def frenar_cuotas_de_grupo(db: Session, grupo: GrupoCuotas, eliminar: bool) -> None:
    """Las cuotas de una compra de un grupo no se cambian sueltas, tampoco si el grupo se borró."""
    if not es_grupo_de_division(db, grupo):
        return
    compra = db.get(Transaccion, grupo.transaccion_padre_id)
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is not None and de_grupo_borrado(db, anot):
        frenar_compra_suelta(db, anot)
    if eliminar:
        raise HTTPException(status_code=400, detail=TEXTO_GRUPO_ELIMINAR)
    raise HTTPException(status_code=400, detail=TEXTO_GRUPO_EDITAR)


def corregir_monto_de_grupo_borrado(db: Session, grupo: GrupoCuotas, data: GrupoCuotasUpdate) -> bool:
    """El total de una compra con tarjeta de un grupo borrado se corrige igual que en Movimientos."""
    otros = (data.tarjeta_id, data.billetera_id, data.fecha_referencia)
    if data.monto_total_nuevo is None or any(v is not None for v in otros):
        return False
    if not es_grupo_de_division(db, grupo):
        return False
    compra = db.get(Transaccion, grupo.transaccion_padre_id)
    if not _compra_corregible(db, compra, {"monto": data.monto_total_nuevo}):
        return False
    corregir_monto_con_tarjeta(db, compra, data.monto_total_nuevo)
    return True


def recordar_prepago(db: Session, compra: Transaccion, prepago: Transaccion) -> None:
    """
    Guarda en la anotación qué movimiento prepagó una compra creada por un grupo: mientras exista,
    esa compra no se vuelve a crear (contaría dos veces).
    """
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is not None and anot.transaccion_creada:
        anot.datos_pago = {**(anot.datos_pago or {}), "prepago_id": str(prepago.id)}


def pares_por_cuota(
    db: Session, compra: Transaccion
) -> list[tuple[Cuota, Transaccion, Transaccion]]:
    """Cada cuota de la compra con su par ("Parte de otros" y "Les prestaste"); vacío si no coinciden."""
    if compra.anotacion_division_id is None or compra.grupo_cuotas_id is None:
        return []
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is None:
        return []
    cuotas = db.scalars(
        select(Cuota).where(Cuota.grupo_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)
    ).all()
    filas = db.scalars(
        select(Transaccion)
        .where(Transaccion.anotacion_division_id == anot.id)
        .order_by(Transaccion.fecha_creacion, Transaccion.id)
    ).all()
    aparte = set((anot.datos_pago or {}).get("descuento_de_mas") or ())
    espejos = [f for f in filas if f.reintegro_de_id == compra.id and f.tipo_espejo == "parte"]
    prestados = [f for f in filas if f.rol_deuda == ROL_PRESTADO and str(f.id) not in aparte]
    if not cuotas or len(espejos) != len(cuotas) or len(prestados) != len(cuotas):
        return []
    return list(zip(cuotas, espejos, prestados))


def fecha_de_par(cuota: Cuota, fechas_prepago: dict[str, str]) -> date:
    """El día en que cuenta la cuota: cuando vence o cuando se pagó, si fue antes; prepagada, ese día."""
    clave = str(cuota.numero_cuota)
    if clave in fechas_prepago:
        return date.fromisoformat(fechas_prepago[clave])
    return cuota.transaccion.fecha if cuota.transaccion is not None else cuota.fecha_vencimiento


def _mover_par(
    db: Session, espejo: Transaccion, prestado: Transaccion, fecha: date, hoy: date
) -> None:
    """Pasa el par a esa fecha. Las dos filas se compensan en la misma cuenta: el saldo no cambia."""
    if (espejo.saldo_aplicado, espejo.billetera_id) != (prestado.saldo_aplicado, prestado.billetera_id):
        mover_fila_de_par(db, espejo, fecha, hoy, es_gasto=True)
        mover_fila_de_par(db, prestado, fecha, hoy, es_gasto=False)
        return
    for fila in (espejo, prestado):
        fila.fecha = fecha
        fila.saldo_aplicado = fecha <= hoy


def _en_la_moneda_de_la_cuota(
    db: Session, anot: AnotacionDivision, cuota: Cuota, espejo: Transaccion, prestado: Transaccion,
    clave: str = "cuenta_del_par",
) -> None:
    """
    Una compra en dólares pagada con pesos cuenta en pesos: su par también, al mismo valor y en la
    cuenta de donde salió el pago. Si deja de estar pagada así, vuelve a los dólares. La deuda del
    grupo no cambia: sigue en dólares.
    """
    for fila in (espejo, prestado):
        if fila.moneda_original is not None:
            fila.monto, fila.moneda = fila.monto_original, fila.moneda_original
            fila.monto_original = fila.moneda_original = None
            fila.cotizacion_aplicada = fila.tipo_dolar_usado = None
            fila.billetera_id = UUID((anot.datos_pago or {})[clave])
    hija = cuota.transaccion
    if (
        hija is None
        or hija.moneda == espejo.moneda
        or hija.moneda_original != espejo.moneda
        or not hija.monto_original
    ):
        return
    pago = db.get(Transaccion, cuota.transaccion_pago_id) if cuota.transaccion_pago_id else None
    if pago is None:
        return
    anot.datos_pago = {**(anot.datos_pago or {}), clave: str(espejo.billetera_id)}
    dolares = abs(Decimal(str(espejo.monto)))
    pesos = (dolares * abs(hija.monto) / abs(hija.monto_original)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    for fila in (espejo, prestado):
        signo = -1 if fila.monto < 0 else 1
        fila.monto_original, fila.moneda_original = signo * dolares, fila.moneda
        fila.monto, fila.moneda = signo * pesos, hija.moneda
        fila.cotizacion_aplicada = hija.cotizacion_aplicada
        fila.tipo_dolar_usado = hija.tipo_dolar_usado
        fila.billetera_id = pago.billetera_id


def realinear_pares(db: Session, compra: Transaccion | None, prepago: bool = False) -> None:
    """
    Deja el par de cada cuota como cuenta la cuota: en su fecha y en su moneda. Con prepago=True, las
    que se acaban de prepagar pasan a hoy y esa fecha queda en datos_pago. Sin commit ni avisos.
    """
    if compra is None or compra.anotacion_division_id is None:
        return
    db.flush()
    pares = pares_por_cuota(db, compra)
    if not pares:
        return
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    hoy = hoy_argentina()
    fechas = dict((anot.datos_pago or {}).get("fechas_prepago") or {})
    if prepago:
        for cuota, _, _ in pares:
            if es_prepagada(cuota):
                fechas.setdefault(str(cuota.numero_cuota), hoy.isoformat())
        anot.datos_pago = {**(anot.datos_pago or {}), "fechas_prepago": fechas}
    for cuota, espejo, prestado in pares:
        _en_la_moneda_de_la_cuota(db, anot, cuota, espejo, prestado)
        _mover_par(db, espejo, prestado, fecha_de_par(cuota, fechas), hoy)
    db.flush()


def seguir_lo_de_mas(db: Session, compra: Transaccion | None) -> None:
    """
    Lo que sobró de un reintegro o de un descuento con tarjeta cuenta el mismo día que ellos: el del
    resumen, o el del pago si fue antes (decisión del 30/12). A una cuenta, el día que llegó.
    """
    anot = db.get(AnotacionDivision, compra.anotacion_division_id) if (
        compra is not None and compra.anotacion_division_id is not None) else None
    if anot is None:
        return
    db.flush()
    anots = [anot] if anot.gasto_id is None else db.scalars(
        select(AnotacionDivision)
        .where(
            AnotacionDivision.gasto_id == anot.gasto_id,
            AnotacionDivision.participante_id == anot.participante_id,
        )
        .order_by(AnotacionDivision.medio)
    ).all()
    anot0 = next((a for a in anots if a.medio == 0), anot)
    compras = [a.transaccion_id for a in anots if a.transaccion_id is not None]
    for clave in ("reintegro_de_mas", "descuento_de_mas"):
        filas = [db.get(Transaccion, UUID(i)) for i in (anot0.datos_pago or {}).get(clave) or ()]
        if len(filas) != 2 or None in filas or not compras:
            continue
        padres = select(GrupoCuotas.id).join(
            Transaccion, GrupoCuotas.transaccion_padre_id == Transaccion.id
        )
        if clave == "reintegro_de_mas":
            de_estos = padres.where(
                Transaccion.reintegro_de_id.in_(compras), Transaccion.tipo_espejo != "parte"
            )
        else:
            de_estos = padres.where(Transaccion.id == compras[0])
        cuotas = db.scalars(select(Cuota).where(Cuota.grupo_id.in_(de_estos))).all()
        guia = min(
            (c for c in cuotas if c.transaccion is not None),
            key=lambda c: (c.transaccion.fecha, c.numero_cuota, str(c.id)), default=None,
        )
        if guia is None:
            continue
        dia = guia.transaccion.fecha
        if clave == "reintegro_de_mas":
            # Pagada con varios medios, un reintegro pudo entrar antes en una cuenta.
            en_cuenta = db.scalars(
                select(Transaccion.fecha).where(
                    Transaccion.reintegro_de_id.in_(compras), Transaccion.tipo_espejo != "parte",
                    Transaccion.grupo_cuotas_id.is_(None),
                )
            ).all()
            dia = min([dia, *en_cuenta])
        _en_la_moneda_de_la_cuota(db, anot0, guia, filas[0], filas[1], f"cuenta_{clave}")
        _mover_par(db, filas[0], filas[1], dia, hoy_argentina())
    db.flush()


def seguir_a_las_cuotas(db: Session, cuotas: Iterable[Cuota]) -> None:
    """Al cambiar el día o la moneda en que cuentan esas cuotas, lo que anotó un grupo las sigue."""
    grupos = {c.grupo_id for c in cuotas}
    if not grupos:
        return
    padres = db.scalars(
        select(Transaccion)
        .join(GrupoCuotas, GrupoCuotas.transaccion_padre_id == Transaccion.id)
        .where(GrupoCuotas.id.in_(grupos))
    ).all()
    for padre in padres:
        if padre.reintegro_de_id is not None:
            seguir_lo_de_mas(db, db.get(Transaccion, padre.reintegro_de_id))
        elif padre.anotacion_division_id is not None:
            realinear_pares(db, padre)
            seguir_lo_de_mas(db, padre)


def par_sigue_a_su_cuota(db: Session, hija: Transaccion, antes: tuple) -> None:
    """Si se cambia la categoría o el presupuesto de una sola cuota, la parte de otros la sigue."""
    grupo = db.get(GrupoCuotas, hija.grupo_cuotas_id) if hija.grupo_cuotas_id is not None else None
    compra = db.get(Transaccion, grupo.transaccion_padre_id) if grupo is not None else None
    if compra is None:
        return
    for cuota, espejo, _ in pares_por_cuota(db, compra):
        if cuota.transaccion_id != hija.id:
            continue
        if (espejo.categoria_id, espejo.subcategoria_id) == antes:
            espejo.categoria_id, espejo.subcategoria_id = hija.categoria_id, hija.subcategoria_id
        espejo.presupuesto_id = hija.presupuesto_id
        espejo.excluir_presupuestos = hija.excluir_presupuestos
