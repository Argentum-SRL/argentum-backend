"""Servicio de metas respaldadas por cuentas (decisión 14A, fase V2c)."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import TYPE_CHECKING, Iterable, Sequence
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.contenedor import Contenedor
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.usuario import Moneda
from app.schemas.meta_cuentas import (
    CuentasParaUnirRead,
    MetaCuentaRead,
    MetaPaseBody,
)
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    meta_service,
    plazo_fijo_service,
    transferencia_service,
)
from app.services.definiciones_service import (
    es_apartado,
    es_billetera_de_inversion,
)

if TYPE_CHECKING:
    from app.schemas.meta import MetaRead

CERO = Decimal("0.00")
CENTAVO = Decimal("0.01")


def _a_moneda(valor: Moneda | str) -> Moneda:
    """Normaliza un valor de moneda (enum o texto) al enum Moneda."""
    if isinstance(valor, Moneda):
        return valor
    return Moneda(str(valor).upper())


def aportado_fuera(
    monto_actual: Decimal | int | float | None,
    aportes_en_cuentas: Decimal | int | float | None,
) -> Decimal:
    """Devuelve lo aportado a la meta que no está adentro de sus cuentas."""
    m_act = Decimal(str(monto_actual or 0))
    en_cuentas = Decimal(str(aportes_en_cuentas or 0))
    dif = m_act - en_cuentas
    if dif < CERO:
        dif = CERO
    return dif.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def suma_cuentas(
    cuentas: Iterable[tuple[Decimal | int | float | None, Moneda | str]],
    moneda_meta: Moneda | str,
    cotizacion: Decimal | int | float | None,
) -> Decimal | None:
    """Suma max(0, saldo) de cada cuenta convertido a la moneda de la meta."""
    mon_meta = _a_moneda(moneda_meta)
    cot_dec: Decimal | None = None
    if cotizacion is not None:
        cot_dec = Decimal(str(cotizacion))

    total = CERO
    for saldo, moneda_cta in cuentas:
        mon_cta = _a_moneda(moneda_cta)
        saldo_pos = max(CERO, Decimal(str(saldo or 0)))
        if mon_cta != mon_meta:
            if cot_dec is None or cot_dec <= CERO:
                return None
            conv = meta_service._convertir_monto_a_moneda_meta(
                saldo_pos, mon_cta, mon_meta, cot_dec
            )
        else:
            conv = meta_service._convertir_monto_a_moneda_meta(
                saldo_pos, mon_cta, mon_meta, Decimal("1")
            )
        total += conv
    return total.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def avance(
    monto_actual: Decimal | int | float | None,
    aportes_en_cuentas: Decimal | int | float | None,
    cuentas: Iterable[tuple[Decimal | int | float | None, Moneda | str]],
    moneda_meta: Moneda | str,
    cotizacion: Decimal | int | float | None,
) -> Decimal | None:
    """Calcula el avance total de la meta: suma de cuentas más aportado fuera."""
    total_cuentas = suma_cuentas(cuentas, moneda_meta, cotizacion)
    if total_cuentas is None:
        return None
    fuera = aportado_fuera(monto_actual, aportes_en_cuentas)
    return (total_cuentas + fuera).quantize(CENTAVO, rounding=ROUND_HALF_UP)


def estado_por_avance(
    estado: EstadoMeta | str,
    avance_actual: Decimal | int | float,
    objetivo: Decimal | int | float,
) -> EstadoMeta:
    """Determina el estado de la meta según su avance y objetivo."""
    est = estado if isinstance(estado, EstadoMeta) else EstadoMeta(str(estado))
    if est == EstadoMeta.PAUSADA:
        return EstadoMeta.PAUSADA
    av_dec = Decimal(str(avance_actual))
    obj_dec = Decimal(str(objetivo))
    if av_dec >= obj_dec:
        return EstadoMeta.COMPLETADA
    if est == EstadoMeta.COMPLETADA and av_dec < obj_dec:
        return EstadoMeta.ACTIVA
    return est


def cuentas_de_meta(db: Session, meta_id: UUID) -> list[Billetera]:
    """Devuelve las cuentas activas unidas a la meta, ordenadas por nombre e id."""
    stmt = (
        select(Billetera)
        .join(MetaCuenta, MetaCuenta.billetera_id == Billetera.id)
        .where(
            MetaCuenta.meta_id == meta_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
        .order_by(Billetera.nombre, Billetera.id)
    )
    return list(db.execute(stmt).scalars().all())


def necesita_cotizacion(meta: Meta, cuentas: Sequence[Billetera]) -> bool:
    """Indica si alguna cuenta tiene una moneda distinta a la de la meta."""
    mon_meta = _a_moneda(meta.moneda)
    return any(_a_moneda(c.moneda) != mon_meta for c in cuentas)


def avance_meta(
    db: Session,
    meta: Meta,
    cotizacion: Decimal | None = None,
) -> Decimal | None:
    """Calcula el avance de la meta con sus cuentas activas sin salir a internet."""
    cuentas = cuentas_de_meta(db, meta.id)
    pares = [(c.saldo_actual, c.moneda) for c in cuentas]
    return avance(
        meta.monto_actual,
        meta.aportes_en_cuentas,
        pares,
        meta.moneda,
        cotizacion,
    )


def pregunta_aportes_viejos(db: Session, meta: Meta) -> bool:
    """Indica si corresponde preguntar si los aportes previos ya están en la cuenta."""
    tiene_filas = (
        db.execute(
            select(MetaCuenta.id).where(MetaCuenta.meta_id == meta.id).limit(1)
        ).scalar_one_or_none()
        is not None
    )
    if tiene_filas:
        return False
    return aportado_fuera(meta.monto_actual, meta.aportes_en_cuentas) > CERO


def _cotizacion(
    db: Session,
    meta: Meta,
    cuentas: Sequence[Billetera],
    cotizacion: Decimal | None,
) -> Decimal | None:
    """Resuelve la cotización de referencia solo si alguna cuenta difiere en moneda."""
    if not necesita_cotizacion(meta, cuentas):
        return None
    if cotizacion is not None and Decimal(str(cotizacion)) > CERO:
        return Decimal(str(cotizacion))
    cot_ref = meta_service._obtener_cotizacion_referencia_meta(db, "blue")
    if cot_ref is None or Decimal(str(cot_ref)) <= CERO:
        return None
    return Decimal(str(cot_ref))


def unir_cuenta(
    db: Session,
    usuario_id: UUID,
    meta_id: UUID,
    billetera_id: UUID,
    plata_ya_en_cuenta: bool | None,
    cotizacion: Decimal | None = None,
    commit: bool = True,
) -> MetaCuenta:
    """Une un apartado o una cuenta de inversión a una meta (unido, el apartado es de ahorro)."""
    meta = meta_service.obtener_meta(db, usuario_id, meta_id)

    cuenta = db.get(Billetera, billetera_id)
    if cuenta is None or cuenta.usuario_id != usuario_id:
        raise HTTPException(
            status_code=404, detail="No se encontró esa cuenta."
        )

    if cuenta.estado != EstadoBilletera.ACTIVA:
        raise HTTPException(
            status_code=400, detail="Esa cuenta está archivada."
        )

    if not es_apartado(cuenta) and not es_billetera_de_inversion(cuenta):
        raise HTTPException(
            status_code=400,
            detail="Solo se puede unir un apartado o una cuenta de inversión.",
        )

    existente = db.execute(
        select(MetaCuenta).where(MetaCuenta.billetera_id == billetera_id)
    ).scalar_one_or_none()
    if existente is not None:
        if existente.meta_id == meta.id:
            raise HTTPException(
                status_code=400,
                detail="Esa cuenta ya está unida a esta meta.",
            )
        otra_meta = db.get(Meta, existente.meta_id)
        nombre_otra = otra_meta.nombre if otra_meta is not None else ""
        raise HTTPException(
            status_code=400,
            detail=f"Esa cuenta ya es de la meta {nombre_otra}.",
        )

    corresponde_pregunta = pregunta_aportes_viejos(db, meta)
    if corresponde_pregunta and plata_ya_en_cuenta is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Falta saber si lo que ya aportaste está en esa cuenta."
            ),
        )

    cuentas_despues = cuentas_de_meta(db, meta.id) + [cuenta]
    requiere_cot = necesita_cotizacion(meta, cuentas_despues)
    cot_efectiva = _cotizacion(db, meta, cuentas_despues, cotizacion)
    if requiere_cot and cot_efectiva is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "No pude conseguir el dólar de hoy. Probá de nuevo en un rato."
            ),
        )

    vinculo = MetaCuenta(meta_id=meta.id, billetera_id=cuenta.id)
    db.add(vinculo)
    db.flush()

    if corresponde_pregunta and plata_ya_en_cuenta is True:
        saldo_en_meta = suma_cuentas(
            [(cuenta.saldo_actual, cuenta.moneda)], meta.moneda, cot_efectiva
        )
        assert saldo_en_meta is not None
        fuera = aportado_fuera(meta.monto_actual, meta.aportes_en_cuentas)
        acomodo = min(fuera, saldo_en_meta)
        actual_en_ctas = Decimal(str(meta.aportes_en_cuentas or 0))
        meta.aportes_en_cuentas = (actual_en_ctas + acomodo).quantize(
            CENTAVO, rounding=ROUND_HALF_UP
        )

    av = avance_meta(db, meta, cotizacion=cot_efectiva)
    if av is not None:
        meta.estado = estado_por_avance(meta.estado, av, meta.monto_objetivo)

    if commit:
        db.commit()
        db.refresh(vinculo)
    else:
        db.flush()
    return vinculo


def separar_cuenta(
    db: Session,
    usuario_id: UUID,
    meta_id: UUID,
    billetera_id: UUID,
    cotizacion: Decimal | None = None,
    commit: bool = True,
) -> None:
    """Separa una cuenta de una meta sin cambiar aportes_en_cuentas ni saldos."""
    meta = meta_service.obtener_meta(db, usuario_id, meta_id)

    vinculo = db.execute(
        select(MetaCuenta).where(
            MetaCuenta.meta_id == meta.id,
            MetaCuenta.billetera_id == billetera_id,
        )
    ).scalar_one_or_none()
    if vinculo is None:
        raise HTTPException(
            status_code=404,
            detail="Esa cuenta no está unida a esta meta.",
        )

    db.delete(vinculo)
    db.flush()

    cuentas_restantes = cuentas_de_meta(db, meta.id)
    cot_efectiva = _cotizacion(db, meta, cuentas_restantes, cotizacion)
    av = avance_meta(db, meta, cotizacion=cot_efectiva)
    if av is not None:
        meta.estado = estado_por_avance(meta.estado, av, meta.monto_objetivo)

    if commit:
        db.commit()
    else:
        db.flush()


def avance_con_cotizacion(
    db: Session,
    meta: Meta,
    cotizacion: Decimal | None = None,
) -> Decimal | None:
    """Calcula el avance de la meta buscando cotización solo si hay otra moneda."""
    cuentas = cuentas_de_meta(db, meta.id)
    cot = _cotizacion(db, meta, cuentas, cotizacion)
    return avance_meta(db, meta, cotizacion=cot)


def ahorrado_meta(
    db: Session,
    meta: Meta,
    cotizacion: Decimal | None = None,
) -> Decimal:
    """Devuelve el avance de la meta o monto_actual redondeado si falta dólar."""
    av = avance_con_cotizacion(db, meta, cotizacion=cotizacion)
    if av is not None:
        return av
    return Decimal(str(meta.monto_actual or 0)).quantize(
        CENTAVO, rounding=ROUND_HALF_UP
    )


def ahorrado_sin_red(db: Session, meta: Meta) -> Decimal:
    """Devuelve el avance sin consultar internet, con respaldo en monto_actual."""
    av = avance_meta(db, meta, cotizacion=None)
    if av is not None:
        return av
    return Decimal(str(meta.monto_actual or 0)).quantize(
        CENTAVO, rounding=ROUND_HALF_UP
    )


def tiene_cuentas(db: Session, meta_id: UUID) -> bool:
    """Indica si la meta tiene al menos una cuenta activa unida."""
    return bool(cuentas_de_meta(db, meta_id))


def sincronizar_estado(
    db: Session,
    meta: Meta,
    cotizacion: Decimal | None = None,
) -> bool:
    """
    Actualiza el estado de una meta con cuentas según su avance actual. V6: si pasa a
    COMPLETADA, crea el aviso de meta cumplida una sola vez por meta (sin commit).
    """
    tiene_filas = (
        db.execute(
            select(MetaCuenta.id).where(MetaCuenta.meta_id == meta.id).limit(1)
        ).scalar_one_or_none()
        is not None
    )
    aportes_en_ctas = Decimal(str(meta.aportes_en_cuentas or 0))
    if not tiene_filas and aportes_en_ctas == CERO:
        return False
    av = avance_con_cotizacion(db, meta, cotizacion=cotizacion)
    if av is None:
        return False
    nuevo = estado_por_avance(meta.estado, av, meta.monto_objetivo)
    actual = (
        meta.estado
        if isinstance(meta.estado, EstadoMeta)
        else EstadoMeta(str(meta.estado))
    )
    if nuevo != actual:
        meta.estado = nuevo
        if nuevo == EstadoMeta.COMPLETADA:
            # V6: la meta se completó por el saldo de sus cuentas (rendimientos, pases...)
            meta_service.notificar_meta_cumplida(
                db, meta.usuario_id, meta, grupo=f"META_ALCANZADA_{meta.id}"
            )
        return True
    return False


def sincronizar_metas(db: Session, metas: Sequence[Meta]) -> int:
    """Sincroniza el estado de todas las metas y devuelve cuántas cambiaron."""
    cambiadas = 0
    for meta in metas:
        if sincronizar_estado(db, meta):
            cambiadas += 1
    return cambiadas


def meta_read(
    db: Session,
    meta: Meta,
    cotizacion: Decimal | None = None,
) -> MetaRead:
    """Construye MetaRead con avance, aportado fuera y cuentas de la meta."""
    from app.schemas.meta import MetaRead as _MetaRead

    cuentas = cuentas_de_meta(db, meta.id)
    cot = _cotizacion(db, meta, cuentas, cotizacion)
    cuentas_read = [
        MetaCuentaRead(
            billetera_id=c.id,
            nombre_visible=c.nombre_visible,
            moneda=c.moneda,
            saldo_actual=c.saldo_actual,
            tipo_cuenta=c.tipo_cuenta,
            es_plazo_fijo=plazo_fijo_service.es_plazo_fijo(c),
        )
        for c in cuentas
    ]
    return _MetaRead.model_validate(meta).model_copy(
        update={
            "avance": avance_meta(db, meta, cotizacion=cot),
            "aportado_fuera": aportado_fuera(
                meta.monto_actual, meta.aportes_en_cuentas
            ),
            "cuentas": cuentas_read,
            "pregunta_aportes_viejos": pregunta_aportes_viejos(db, meta),
        }
    )


def cuentas_para_unir(
    db: Session,
    usuario_id: UUID,
    meta_id: UUID,
) -> CuentasParaUnirRead:
    """Lista las cuentas activas elegibles para unir a una meta en orden de contenedores."""
    meta = meta_service.obtener_meta(db, usuario_id, meta_id)
    unidas_stmt = select(MetaCuenta.billetera_id)
    stmt = (
        select(Billetera)
        .join(Contenedor, Contenedor.id == Billetera.contenedor_id)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
            Billetera.id.not_in(unidas_stmt),
        )
        .order_by(
            Contenedor.orden,
            Billetera.orden_en_contenedor,
            Billetera.id,
        )
    )
    candidatas = list(db.execute(stmt).scalars().all())
    elegibles = [
        c
        for c in candidatas
        if es_apartado(c) or es_billetera_de_inversion(c)
    ]
    cuentas_read = [
        MetaCuentaRead(
            billetera_id=c.id,
            nombre_visible=c.nombre_visible,
            moneda=c.moneda,
            saldo_actual=c.saldo_actual,
            tipo_cuenta=c.tipo_cuenta,
            es_plazo_fijo=plazo_fijo_service.es_plazo_fijo(c),
        )
        for c in elegibles
    ]
    return CuentasParaUnirRead(
        pregunta_aportes_viejos=pregunta_aportes_viejos(db, meta),
        aportado_fuera=aportado_fuera(
            meta.monto_actual, meta.aportes_en_cuentas
        ),
        cuentas=cuentas_read,
    )


def validar_movimiento_web(
    db: Session,
    usuario_id: UUID,
    meta_id: UUID,
    data: MovimientoMetaCreate,
) -> None:
    """Valida las reglas web para aportar o retirar en una meta con cuentas."""
    meta = meta_service.obtener_meta(db, usuario_id, meta_id)
    if not tiene_cuentas(db, meta.id):
        return

    if data.tipo == TipoMovimientoMeta.APORTE:
        raise HTTPException(
            status_code=400,
            detail="Esta meta tiene cuentas. Pasá la plata a una de ellas.",
        )

    # En retiros, topea contra lo aportado fuera de las cuentas de la meta.
    mon_mov = _a_moneda(data.moneda_movimiento)
    mon_meta = _a_moneda(meta.moneda)
    if mon_mov == mon_meta:
        monto_en_meta = Decimal(str(data.monto))
    elif (
        data.cotizacion_usada is not None
        and Decimal(str(data.cotizacion_usada)) > CERO
    ):
        monto_en_meta = meta_service._convertir_monto_a_moneda_meta(
            Decimal(str(data.monto)),
            mon_mov,
            mon_meta,
            Decimal(str(data.cotizacion_usada)),
        )
    else:
        return

    if monto_en_meta > aportado_fuera(
        meta.monto_actual, meta.aportes_en_cuentas
    ):
        raise HTTPException(
            status_code=400,
            detail="Para sacar más, pasá la plata desde una cuenta de la meta.",
        )


def pase_meta(
    db: Session,
    usuario_id: UUID,
    meta_id: UUID,
    body: MetaPaseBody,
    commit: bool = True,
) -> Meta:
    """Registra un pase entre una cuenta del usuario y una cuenta de la meta."""
    meta = meta_service.obtener_meta(db, usuario_id, meta_id)
    cuentas = cuentas_de_meta(db, meta.id)
    if not cuentas:
        raise HTTPException(
            status_code=400, detail="Esta meta no tiene cuentas."
        )

    otra = db.get(Billetera, body.billetera_id)
    if otra is None or otra.usuario_id != usuario_id:
        raise HTTPException(
            status_code=404, detail="No se encontró esa cuenta."
        )

    cuentas_por_id = {c.id: c for c in cuentas}
    if otra.id in cuentas_por_id:
        raise HTTPException(
            status_code=400, detail="Esa cuenta ya es de esta meta."
        )

    if body.cuenta_meta_id is not None:
        cuenta_meta = cuentas_por_id.get(body.cuenta_meta_id)
        if cuenta_meta is None:
            raise HTTPException(
                status_code=404,
                detail="Esa cuenta no está unida a esta meta.",
            )
    elif len(cuentas) == 1:
        cuenta_meta = cuentas[0]
    else:
        if body.tipo == TipoMovimientoMeta.APORTE:
            raise HTTPException(
                status_code=400,
                detail="Elegí a qué cuenta de la meta va la plata.",
            )
        raise HTTPException(
            status_code=400,
            detail="Elegí de qué cuenta de la meta sale la plata.",
        )

    if plazo_fijo_service.es_plazo_fijo(
        cuenta_meta
    ) or plazo_fijo_service.es_plazo_fijo(otra):
        raise HTTPException(
            status_code=400,
            detail="Un plazo fijo no recibe ni manda plata hasta que vence.",
        )

    if body.tipo == TipoMovimientoMeta.APORTE:
        origen, destino = otra, cuenta_meta
    else:
        origen, destino = cuenta_meta, otra

    # 7.1 T4 (decisión A de Sebastián, 17/12): un aporte nunca se frena por saldo (P1); la
    # cuenta puede quedar en negativo. Sacar de la meta más de lo que tiene su cuenta sigue
    # frenando.
    if body.tipo != TipoMovimientoMeta.APORTE and Decimal(str(origen.saldo_actual)) < Decimal(
        str(body.monto)
    ):
        raise HTTPException(
            status_code=400,
            detail=f"No te alcanza el saldo de {origen.nombre_visible}.",
        )

    transferencia_service.crear_transferencia(
        db,
        usuario_id,
        TransferenciaInternaCreate(
            billetera_origen_id=origen.id,
            billetera_destino_id=destino.id,
            monto=body.monto,
            moneda=origen.moneda,
            monto_destino=body.monto_destino,
            cotizacion=body.cotizacion,
            fecha=body.fecha,
            notas=None,
        ),
        commit=False,
    )
    db.flush()
    sincronizar_estado(db, meta)
    if commit:
        db.commit()
        db.refresh(meta)
    else:
        db.flush()
    return meta
