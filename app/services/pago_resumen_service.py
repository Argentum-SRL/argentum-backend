"""
Servicio para el pago de resúmenes de tarjeta de crédito y simulación de pesificación.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import (
    EstadoSaldoArrastrado,
    PagoSaldoArrastrado,
    SaldoArrastradoTarjeta,
)
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import EstadoVerificacionTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.tarjeta_credito import (
    CuotaPendienteOtraMoneda,
    SimularPesificacionResponse,
)
from app.services.resumen_tarjeta_service import (
    _tabla_saldo_arrastrado_existe,
    calcular_resumen_actual,
    es_del_mismo_resumen,
    filtrar_por_resumen_hasta,
)
from app.services.tarjeta_service import (
    get_info_transaccion,
    mensaje_resumen_impago,
)
from app.services import (
    calendario_tarjeta_service,
    deuda_apartada_service,
    fecha_pago_tarjeta_service,
)
from app.services.definiciones_service import (
    cond_cuenta_automatica,
    es_billetera_de_inversion,
)
from app.services.pesificacion_service import (
    TIPO_ESTIMADO,
    TIPO_INFORMADO,
    cotizacion_mas_cercana,
    cotizacion_pesificacion,
)
from app.services.cuotas_de_grupo import seguir_a_las_cuotas
from app.services.gasto_en_pesos_service import volver_a_la_deuda
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

logger = logging.getLogger(__name__)


def calcular_montos_pesificacion(
    monto_usd: Decimal,
    cotizacion: Decimal,
    porcentaje_percepcion: Decimal,
    monto_pesos: Decimal | None = None,
    monto_percepcion: Decimal | None = None,
) -> dict[str, Decimal]:
    """
    Calcula los montos de pesificación para el pago o simulación de resumen de tarjeta.
    Devuelve monto_convertido, monto_percepcion y total, redondeados
    a centavos con ROUND_HALF_UP.
    """
    centavo = Decimal("0.01")
    if monto_pesos is not None and monto_pesos > Decimal("0"):
        monto_convertido = monto_pesos.quantize(centavo, rounding=ROUND_HALF_UP)
    else:
        monto_convertido = (monto_usd * cotizacion).quantize(centavo, rounding=ROUND_HALF_UP)

    if monto_percepcion is not None and monto_percepcion >= Decimal("0"):
        monto_percep = monto_percepcion.quantize(centavo, rounding=ROUND_HALF_UP)
    else:
        monto_percep = (monto_convertido * (porcentaje_percepcion / Decimal("100"))).quantize(centavo, rounding=ROUND_HALF_UP)

    total = (monto_convertido + monto_percep).quantize(centavo, rounding=ROUND_HALF_UP)

    return {
        "monto_convertido": monto_convertido,
        "monto_percepcion": monto_percep,
        "total": total,
    }


def _subcategoria_impuestos_banco(db: Session, categoria_banco: Categoria | None) -> Subcategoria | None:
    """
    Busca o crea la subcategoría 'Impuestos' dentro de la categoría Banco recibida.
    """
    if not categoria_banco:
        return None
    subcat_impuestos = db.query(Subcategoria).filter(
        Subcategoria.categoria_id == categoria_banco.id,
        Subcategoria.nombre.ilike("Impuestos")
    ).first()

    if not subcat_impuestos:
        subcat_impuestos = Subcategoria(
            categoria_id=categoria_banco.id,
            nombre="Impuestos",
            orden=5,
            es_sistema=True,
        )
        db.add(subcat_impuestos)
        db.flush()

    return subcat_impuestos


def _subcategoria_intereses_banco(db: Session, categoria_banco: Categoria | None) -> Subcategoria | None:
    """
    Busca o crea la subcategoría 'Intereses' dentro de la categoría Banco recibida.
    """
    if not categoria_banco:
        return None
    subcat_intereses = db.query(Subcategoria).filter(
        Subcategoria.categoria_id == categoria_banco.id,
        Subcategoria.nombre.ilike("Intereses")
    ).first()

    if not subcat_intereses:
        subcat_intereses = Subcategoria(
            categoria_id=categoria_banco.id,
            nombre="Intereses",
            orden=2,
            es_sistema=False,
        )
        db.add(subcat_intereses)
        db.flush()

    return subcat_intereses


@dataclass
class _PendienteResumen:
    """Saldos activos y cuotas impagas de una moneda hasta un vencimiento."""

    saldo_actual: SaldoArrastradoTarjeta | None
    saldos_anteriores: list[SaldoArrastradoTarjeta]
    cuotas: list[Cuota]
    cuotas_otra_moneda: list[Cuota]
    total: Decimal


def _pendiente_hasta(
    db: Session,
    tarjeta: TarjetaCredito,
    moneda: Moneda,
    vencimiento: date,
    sin_tocar: set[UUID] | None = None,
) -> _PendienteResumen:
    """Devuelve saldos activos y cuotas impagas de la moneda hasta ese vencimiento."""
    moneda_str = moneda.value if hasattr(moneda, "value") else str(moneda)
    tarjeta_moneda_str = tarjeta.moneda.value if hasattr(tarjeta.moneda, "value") else str(tarjeta.moneda)

    # Buscar saldos arrastrados activos de la tarjeta de esta moneda hasta este vencimiento
    cota_sql = vencimiento + timedelta(days=28)
    if _tabla_saldo_arrastrado_existe(db):
        saldos_candidatos = (
            db.query(SaldoArrastradoTarjeta)
            .filter(
                SaldoArrastradoTarjeta.tarjeta_id == tarjeta.id,
                SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
                SaldoArrastradoTarjeta.moneda == moneda,
                SaldoArrastradoTarjeta.fecha_vencimiento_resumen <= cota_sql
            )
            .order_by(SaldoArrastradoTarjeta.fecha_vencimiento_resumen.asc())
            .all()
        )
        saldos_activos = filtrar_por_resumen_hasta(
            tarjeta,
            vencimiento,
            saldos_candidatos,
            lambda s: s.fecha_vencimiento_resumen,
        )
    else:
        saldos_activos = []

    if sin_tocar:
        saldos_activos = [s for s in saldos_activos if s.id not in sin_tocar]

    saldo_actual = next(
        (
            s
            for s in saldos_activos
            if es_del_mismo_resumen(tarjeta, s.fecha_vencimiento_resumen, vencimiento)
        ),
        None,
    )
    saldos_anteriores = [s for s in saldos_activos if s is not saldo_actual]

    # Obtener cuotas impagas hasta el vencimiento (misma regla de período que calcular_resumen_actual)
    cuotas_candidatas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta.id,
            Cuota.pagada == False,
            Cuota.fecha_vencimiento <= cota_sql
        )
        .options(
            joinedload(Cuota.grupo),
            joinedload(Cuota.transaccion).joinedload(Transaccion.subcategoria)
        )
        .all()
    )
    cuotas_a_pagar = filtrar_por_resumen_hasta(
        tarjeta,
        vencimiento,
        cuotas_candidatas,
        lambda c: c.fecha_vencimiento,
    )
    if sin_tocar:
        # Cuotas apartadas o devoluciones a favor: no se tocan
        cuotas_a_pagar = [c for c in cuotas_a_pagar if c.id not in sin_tocar]

    cuotas: list[Cuota] = []
    cuotas_otra_moneda: list[Cuota] = []
    for c in cuotas_a_pagar:
        c_moneda = (
            c.grupo.moneda.value if hasattr(c.grupo.moneda, "value") else str(c.grupo.moneda)
        ) if (c.grupo and c.grupo.moneda) else tarjeta_moneda_str
        if c_moneda == moneda_str:
            cuotas.append(c)
        else:
            cuotas_otra_moneda.append(c)

    monto_cuotas = sum((monto_efectivo_cuota(c) for c in cuotas), Decimal("0"))
    monto_saldos_anteriores = sum((s.monto_restante for s in saldos_anteriores), Decimal("0"))
    monto_saldo_actual = saldo_actual.monto_restante if saldo_actual else Decimal("0")
    total = monto_saldo_actual + monto_saldos_anteriores + monto_cuotas

    return _PendienteResumen(
        saldo_actual=saldo_actual,
        saldos_anteriores=saldos_anteriores,
        cuotas=cuotas,
        cuotas_otra_moneda=cuotas_otra_moneda,
        total=total,
    )


def _tarjeta_en_descripcion(tarjeta: TarjetaCredito) -> str:
    """Los últimos 4 números si el nombre termina en ellos ("•••• 1506"); si no, el nombre entero."""
    nombre = (tarjeta.nombre or "").strip()
    return nombre[-4:] if re.search(r"(?<!\d)\d{4}$", nombre) else nombre


def _aplicar_pago(
    db: Session,
    tarjeta: TarjetaCredito,
    tx: Transaccion,
    moneda: Moneda,
    vencimiento: date,
    monto: Decimal,
    pendiente: _PendienteResumen,
) -> tuple[int, Decimal | None]:
    """Aplica el monto de un pago sobre saldos y cuotas pendientes. Devuelve (cuotas cerradas, saldo nuevo)."""
    monto_cuotas = sum((monto_efectivo_cuota(c) for c in pendiente.cuotas), Decimal("0"))
    monto_disponible = monto
    if monto_cuotas < Decimal("0"):
        monto_disponible += -monto_cuotas

    # Saldos anteriores primero, después el saldo del resumen actual
    for s_ant in pendiente.saldos_anteriores:
        if monto_disponible <= Decimal("0"):
            break
        aplicar = min(monto_disponible, s_ant.monto_restante)
        if aplicar > Decimal("0"):
            s_ant.monto_restante -= aplicar
            if s_ant.monto_restante <= Decimal("0"):
                s_ant.monto_restante = Decimal("0")
                s_ant.estado = EstadoSaldoArrastrado.SALDADO
            db.add(PagoSaldoArrastrado(
                saldo_arrastrado_id=s_ant.id,
                transaccion_pago_id=tx.id,
                monto_aplicado=aplicar,
            ))
            monto_disponible -= aplicar

    saldo_actual = pendiente.saldo_actual
    if saldo_actual is not None and monto_disponible > Decimal("0"):
        aplicar = min(monto_disponible, saldo_actual.monto_restante)
        if aplicar > Decimal("0"):
            saldo_actual.monto_restante -= aplicar
            if saldo_actual.monto_restante <= Decimal("0"):
                saldo_actual.monto_restante = Decimal("0")
                saldo_actual.estado = EstadoSaldoArrastrado.SALDADO
            db.add(PagoSaldoArrastrado(
                saldo_arrastrado_id=saldo_actual.id,
                transaccion_pago_id=tx.id,
                monto_aplicado=aplicar,
            ))
            monto_disponible -= aplicar

    # Si hay saldo del resumen, las cuotas suman más de cero y no quedó disponible, no se tocan
    if saldo_actual is not None and monto_cuotas > Decimal("0") and monto_disponible <= Decimal("0"):
        db.flush()
        fecha_pago_tarjeta_service.fechar_lo_pagado(db, {tx.id})
        return 0, None

    for cuota in pendiente.cuotas:
        cuota.pagada = True
        cuota.transaccion_pago_id = tx.id

    saldo_generado = None
    impago_resumen = max(monto_cuotas, Decimal("0")) - monto_disponible
    if impago_resumen > Decimal("0"):
        if saldo_actual is not None:
            # Asegura que el saldo anterior quede SALDADO antes de insertar el nuevo ACTIVO
            db.flush()
        saldo_generado = impago_resumen
        db.add(SaldoArrastradoTarjeta(
            tarjeta_id=tarjeta.id,
            fecha_vencimiento_resumen=vencimiento,
            monto_inicial=saldo_generado,
            monto_restante=saldo_generado,
            moneda=moneda,
            estado=EstadoSaldoArrastrado.ACTIVO,
            transaccion_origen_id=tx.id,
        ))

    db.flush()
    fecha_pago_tarjeta_service.fechar_lo_pagado(db, {tx.id})
    return len(pendiente.cuotas), saldo_generado


def registrar_diferencia(
    db: Session,
    usuario_id: UUID,
    pago: Transaccion,
    tarjeta: TarjetaCredito,
    monto: Decimal,
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] = "cargos_banco",
    diferencia_categoria_id: UUID | None = None,
    diferencia_subcategoria_id: UUID | None = None,
) -> Transaccion:
    """Registra la diferencia de un pago del resumen como un movimiento aparte vinculado al pago."""
    if diferencia_tipo == "compras_no_cargadas" and not diferencia_categoria_id:
        raise HTTPException(
            status_code=400,
            detail="Elegí la categoría de las compras que no cargaste.",
        )

    from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion
    from app.schemas.transaccion import TransaccionCreate
    from app.services import transaccion_service

    categoria = db.query(Categoria).filter(Categoria.nombre.ilike("Banco")).first()
    nombre_tarjeta = _tarjeta_en_descripcion(tarjeta)

    if diferencia_tipo == "cargos_banco":
        subcat_cargos = _subcategoria_impuestos_banco(db, categoria)
        cat_excedente_id = categoria.id if categoria else None
        subcat_excedente_id = subcat_cargos.id if subcat_cargos else None
        desc_excedente = f"Cargos del resumen {nombre_tarjeta}"
    elif diferencia_tipo == "intereses":
        subcat_intereses = _subcategoria_intereses_banco(db, categoria)
        cat_excedente_id = categoria.id if categoria else None
        subcat_excedente_id = subcat_intereses.id if subcat_intereses else None
        desc_excedente = f"Intereses del resumen {nombre_tarjeta}"
    else:
        cat_excedente_id = diferencia_categoria_id
        subcat_excedente_id = diferencia_subcategoria_id
        desc_excedente = f"Compras no cargadas - Resumen {nombre_tarjeta}"

    tx_excedente_data = TransaccionCreate(
        tipo=TipoTransaccion.EGRESO,
        monto=monto,
        moneda=pago.moneda,
        fecha=pago.fecha,
        descripcion=desc_excedente,
        categoria_id=cat_excedente_id,
        subcategoria_id=subcat_excedente_id,
        metodo_pago=MetodoPago.DEBITO,
        billetera_id=pago.billetera_id,
        tarjeta_id=tarjeta.id,
        es_cuota_hija=False,
        es_padre_cuotas=False,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        pago_origen_id=pago.id,
        pago_resumen_vencimiento=None,
    )
    return transaccion_service.crear_transaccion(db, usuario_id, tx_excedente_data, commit=False)


def _tiene_deuda_apartada(
    db: Session,
    tarjeta_id: UUID,
    pendiente: _PendienteResumen,
) -> bool:
    """Indica si el pendiente incluye alguna cuota o saldo apartado."""
    apartada = deuda_apartada_service.deuda_apartada(db, tarjeta_id)
    if not apartada.cuotas and not apartada.saldos:
        return False
    if any(c.id in apartada.cuotas for c in pendiente.cuotas):
        return True
    if any(s.id in apartada.saldos for s in pendiente.saldos_anteriores):
        return True
    return pendiente.saldo_actual is not None and pendiente.saldo_actual.id in apartada.saldos


def pagar_resumen_tarjeta(
    db: Session,
    usuario_id: UUID,
    tarjeta_id: UUID,
    fecha_pago: date | None = None,
    fecha_resumen: date | None = None,
    monto: Decimal | None = None,
    moneda: Moneda | None = None,
    billetera_id: UUID | None = None,
    pesificar: bool = False,
    cotizacion_personalizada: Decimal | None = None,
    monto_pesos_personalizado: Decimal | None = None,
    monto_percepcion_personalizado: Decimal | None = None,
    total_pesos: Decimal | None = None,
    diferencia_tipo: Literal["cargos_banco", "intereses", "compras_no_cargadas"] = "cargos_banco",
    diferencia_categoria_id: UUID | None = None,
    diferencia_subcategoria_id: UUID | None = None,
    sin_tocar: set[UUID] | None = None,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> Transaccion:
    # 1. Obtener la tarjeta
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")

    # Tarea 3.1: Moneda a pagar (por defecto la moneda de la tarjeta si no viene)
    moneda_a_pagar = moneda or tarjeta.moneda
    moneda_str = moneda_a_pagar.value if hasattr(moneda_a_pagar, "value") else str(moneda_a_pagar)

    # 2. Calcular la fecha de vencimiento límite a pagar
    if fecha_resumen is not None:
        limite_vencimiento = fecha_resumen
    else:
        hoy = hoy_argentina()
        limite_vencimiento = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)

    # 2.1 y 3. Obtener saldos arrastrados activos y cuotas impagas hasta este vencimiento
    pendiente = _pendiente_hasta(
        db, tarjeta, moneda_a_pagar, limite_vencimiento, sin_tocar=sin_tocar
    )
    total_a_pagar = pendiente.total

    if total_a_pagar <= Decimal("0"):
        if pendiente.cuotas_otra_moneda:
            nom_moneda = "dólares" if moneda_str == "USD" else "pesos"
            n_otra = len(pendiente.cuotas_otra_moneda)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No hay nada por pagar en {nom_moneda}. "
                    "Queda 1 cuota en otra moneda."
                    if n_otra == 1
                    else f"No hay nada por pagar en {nom_moneda}. "
                    f"Quedan {n_otra} cuotas en otra moneda."
                ),
            )
        raise HTTPException(status_code=400, detail="Este resumen ya está completamente saldado.")

    # 4. Validar monto si se proporcionó
    excedente = None
    if monto is not None:
        if monto <= Decimal("0"):
            raise HTTPException(status_code=400, detail="El monto a pagar tiene que ser mayor a cero.")
        if monto > total_a_pagar:
            if pesificar:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"El pago ({formatear_monto(monto, moneda_a_pagar)}) "
                        "no puede ser más que el total del resumen "
                        f"({formatear_monto(total_a_pagar, moneda_a_pagar)})."
                    ),
                )
            if diferencia_tipo == "compras_no_cargadas" and not diferencia_categoria_id:
                raise HTTPException(
                    status_code=400,
                    detail="Elegí la categoría de las compras que no cargaste."
                )
            monto_pago = total_a_pagar
            excedente = monto - total_a_pagar
        else:
            monto_pago = monto
    else:
        monto_pago = total_a_pagar

    # 5. Determinar billetera de débito, modo pesificación y cotización (Tareas 3.3, 3.4, 3.5, 3.6, 3.7)
    es_pesificacion = False
    monto_convertido = None
    monto_percepcion = None
    monto_pesos_total = None
    cotizacion = None
    tipo_dolar = None

    if moneda_a_pagar == Moneda.ARS:
        billetera_pago_id = billetera_id or tarjeta.billetera_id
        billetera_pago = db.get(Billetera, billetera_pago_id)
        if not billetera_pago:
            raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
        if es_billetera_de_inversion(billetera_pago):
            raise HTTPException(
                status_code=400,
                detail="Esta billetera no admite pagos de tarjeta ni cuotas."
            )
        if billetera_pago.moneda != Moneda.ARS:
            raise HTTPException(
                status_code=400,
                detail="Para pagar en pesos, elegí una billetera en pesos.",
            )
        monto_debito = monto_pago
        moneda_debito = Moneda.ARS
    elif moneda_a_pagar == Moneda.USD:
        if not pesificar:
            # Opción a): Pagar en dólares desde billetera USD
            if not billetera_id:
                billeteras_usd = db.query(Billetera).filter(
                    Billetera.usuario_id == usuario_id,
                    Billetera.moneda == Moneda.USD,
                    Billetera.estado == "activa",
                    cond_cuenta_automatica(),
                ).all()
                if not billeteras_usd:
                    # Si hay otra cuenta en dólares que puede pagar (un apartado),
                    # se pide elegirla en vez de decir que no hay ninguna.
                    otras_usd = [
                        b
                        for b in db.query(Billetera).filter(
                            Billetera.usuario_id == usuario_id,
                            Billetera.moneda == Moneda.USD,
                            Billetera.estado == "activa",
                        ).all()
                        if not es_billetera_de_inversion(b)
                    ]
                    if otras_usd:
                        raise HTTPException(
                            status_code=400,
                            detail="Elegí de qué cuenta en dólares pagás.",
                        )
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "No tenés una billetera en dólares. "
                            "Podés pagar en pesos los consumos en dólares."
                        ),
                    )
                billetera_pago = billeteras_usd[0]
            else:
                billetera_pago = db.query(Billetera).filter(
                    Billetera.id == billetera_id,
                    Billetera.usuario_id == usuario_id
                ).first()
                if not billetera_pago:
                    raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
                if es_billetera_de_inversion(billetera_pago):
                    raise HTTPException(
                        status_code=400,
                        detail="Esta billetera no admite pagos de tarjeta ni cuotas."
                    )
                if billetera_pago.moneda != Moneda.USD:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Elegí una billetera en dólares, "
                            "o la opción de pagar en pesos."
                        ),
                    )
            billetera_pago_id = billetera_pago.id
            monto_debito = monto_pago
            moneda_debito = Moneda.USD
        else:
            # Opción b): Pesificar consumos en USD
            es_pesificacion = True
            billetera_pago_id = billetera_id or tarjeta.billetera_id
            billetera_pago = db.get(Billetera, billetera_pago_id)
            if not billetera_pago:
                raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
            if es_billetera_de_inversion(billetera_pago):
                raise HTTPException(
                    status_code=400,
                    detail="Esta billetera no admite pagos de tarjeta ni cuotas."
                )
            if billetera_pago.moneda != Moneda.ARS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Para pagar en pesos los consumos en dólares, "
                        "elegí una billetera en pesos."
                    ),
                )

            porcentaje_percep = getattr(tarjeta, "percepcion_moneda_extranjera", Decimal("30.00"))
            hay_personalizado = (
                (cotizacion_personalizada is not None and cotizacion_personalizada > Decimal("0"))
                or (monto_pesos_personalizado is not None and monto_pesos_personalizado > Decimal("0"))
                or (monto_percepcion_personalizado is not None and monto_percepcion_personalizado >= Decimal("0"))
            )

            if total_pesos is not None and total_pesos > Decimal("0"):
                monto_pesos_total = total_pesos.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                monto_convertido = None
                monto_percepcion = None
                tipo_dolar = TIPO_INFORMADO
            elif hay_personalizado:
                if cotizacion_personalizada is not None and cotizacion_personalizada > Decimal("0"):
                    cot_base = cotizacion_personalizada
                else:
                    cot_base, fecha_ref = cotizacion_pesificacion(db, fecha_pago, limite_vencimiento)
                    if cot_base is None:
                        cot_base = cotizacion_mas_cercana(db, fecha_ref)
                    if cot_base is None:
                        if monto_pesos_personalizado is not None and monto_pesos_personalizado > Decimal("0"):
                            cot_base = Decimal("0")
                        else:
                            raise HTTPException(
                                status_code=400,
                                detail="Decinos cuánto te salió en pesos.",
                            )
                calculos_pesif = calcular_montos_pesificacion(
                    monto_usd=monto_pago,
                    cotizacion=cot_base,
                    porcentaje_percepcion=porcentaje_percep,
                    monto_pesos=monto_pesos_personalizado,
                    monto_percepcion=monto_percepcion_personalizado,
                )
                monto_convertido = calculos_pesif["monto_convertido"]
                monto_percepcion = calculos_pesif["monto_percepcion"]
                monto_pesos_total = calculos_pesif["total"]
                tipo_dolar = TIPO_INFORMADO
            else:
                cot_base, fecha_ref = cotizacion_pesificacion(db, fecha_pago, limite_vencimiento)
                if cot_base is None:
                    cot_base = cotizacion_mas_cercana(db, fecha_ref)
                if cot_base is None:
                    raise HTTPException(
                        status_code=400,
                        detail="Decinos cuánto te salió en pesos.",
                    )
                calculos_pesif = calcular_montos_pesificacion(
                    monto_usd=monto_pago,
                    cotizacion=cot_base,
                    porcentaje_percepcion=porcentaje_percep,
                )
                monto_convertido = calculos_pesif["monto_convertido"]
                monto_percepcion = calculos_pesif["monto_percepcion"]
                monto_pesos_total = calculos_pesif["total"]
                tipo_dolar = TIPO_ESTIMADO

            cotizacion = (monto_pesos_total / monto_pago).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            monto_debito = monto_pesos_total
            moneda_debito = Moneda.ARS

    # 6. Buscar categoría "Banco" y subcategorías
    from app.models.categoria import Categoria
    from app.models.subcategoria import Subcategoria
    from app.models.transaccion import TipoTransaccion, MetodoPago, OrigenTransaccion, EstadoVerificacionTransaccion

    categoria = db.query(Categoria).filter(Categoria.nombre.ilike("Banco")).first()
    subcategoria = None
    if categoria:
        subcategoria = db.query(Subcategoria).filter(
            Subcategoria.categoria_id == categoria.id,
            Subcategoria.nombre.ilike("Tarjeta%de%crédito") | Subcategoria.nombre.ilike("Tarjetas%de%crédito")
        ).first()

    from app.schemas.transaccion import TransaccionCreate
    from app.services import transaccion_service

    nombre_tarjeta = _tarjeta_en_descripcion(tarjeta)
    if es_pesificacion:
        descripcion_pago = f"Pago resumen {nombre_tarjeta} ({formatear_monto(monto_pago, Moneda.USD)})"
    elif moneda_a_pagar == Moneda.USD:
        descripcion_pago = f"Pago resumen {nombre_tarjeta} (Dólares)"
    else:
        descripcion_pago = f"Pago resumen {nombre_tarjeta}"

    fecha_transaccion = fecha_pago or transaccion_service._hoy_argentina()

    try:
        tx_data = TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto_debito,
            moneda=moneda_debito,
            fecha=fecha_transaccion,
            descripcion=descripcion_pago,
            categoria_id=categoria.id if categoria else None,
            subcategoria_id=subcategoria.id if subcategoria else None,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=billetera_pago_id,
            tarjeta_id=tarjeta.id,
            es_cuota_hija=False,
            es_padre_cuotas=False,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            pago_resumen_vencimiento=limite_vencimiento,
            monto_original=monto_pago if es_pesificacion else None,
            moneda_original=Moneda.USD if es_pesificacion else None,
            cotizacion_aplicada=cotizacion if es_pesificacion else None,
            tipo_dolar_usado=tipo_dolar if es_pesificacion else None
        )
        tx = transaccion_service.crear_transaccion(db, usuario_id, tx_data, commit=False)
        if es_pesificacion:
            # Crear el movimiento lo deja siempre como "tarjeta": acá importa si es informado o estimado
            tx.tipo_dolar_usado = tipo_dolar

        # Registrar egreso por excedente/diferencia vinculada al pago si hubo monto mayor al total
        if excedente is not None and excedente > Decimal("0"):
            registrar_diferencia(
                db,
                usuario_id,
                tx,
                tarjeta,
                excedente,
                diferencia_tipo,
                diferencia_categoria_id,
                diferencia_subcategoria_id,
            )

        # 8. Aplicación del pago sobre cuotas y saldos de la moneda pagada (en monto_pago original)
        if (
            sin_tocar is None
            and monto_pago < total_a_pagar
            and _tiene_deuda_apartada(db, tarjeta.id, pendiente)
        ):
            _aplicar_por_resumen(db, tarjeta, tx, moneda_a_pagar, monto_pago, None)
            cuotas_cerradas = (
                db.query(Cuota)
                .filter(Cuota.transaccion_pago_id == tx.id)
                .count()
            )
            if _tabla_saldo_arrastrado_existe(db):
                saldos_tx = (
                    db.query(SaldoArrastradoTarjeta.monto_restante)
                    .filter(SaldoArrastradoTarjeta.transaccion_origen_id == tx.id)
                    .all()
                )
                saldo_generado = (
                    sum((fila[0] for fila in saldos_tx), Decimal("0"))
                    if saldos_tx
                    else None
                )
            else:
                saldo_generado = None
        else:
            cuotas_cerradas, saldo_generado = _aplicar_pago(
                db, tarjeta, tx, moneda_a_pagar, limite_vencimiento, monto_pago, pendiente
            )
        fecha_pago_tarjeta_service.avisar_compras_adelantadas(db, {tx.id})
        if monto_pago < total_a_pagar:
            saldo_restante_final = total_a_pagar - monto_pago
        elif pendiente.saldo_actual is not None:
            saldo_restante_final = Decimal("0")
        else:
            saldo_restante_final = None

        # Archivar notificaciones RESUMEN_IMPAGO de este resumen, o dejar en ellas solo la otra moneda si falta pagarla
        from app.models.notificacion import Notificacion, TipoNotificacion
        notifs_impago = db.query(Notificacion).filter(
            Notificacion.usuario_id == usuario_id,
            Notificacion.entidad_id == tarjeta.id,
            Notificacion.tipo == TipoNotificacion.RESUMEN_IMPAGO,
        ).all()
        target_str = limite_vencimiento.strftime("%Y%m%d")
        mensaje_otra_moneda = None
        if notifs_impago:
            db.flush()
            mensaje_otra_moneda = mensaje_resumen_impago(db, tarjeta, limite_vencimiento)
        for n in notifs_impago:
            es_de_este_resumen = False
            if n.grupo_agrupacion and f"RESUMEN_IMPAGO_{tarjeta.id}_{target_str}" in n.grupo_agrupacion:
                es_de_este_resumen = True
            elif n.datos_template and n.datos_template.get("vencimiento") == limite_vencimiento.isoformat():
                es_de_este_resumen = True
            if es_de_este_resumen and mensaje_otra_moneda is not None:
                n.mensaje = mensaje_otra_moneda
            elif es_de_este_resumen:
                n.archivada = True

        if commit:
            db.commit()
            db.refresh(tx)
        else:
            db.flush()

        pendientes = []
        for c in pendiente.cuotas_otra_moneda:
            c_moneda = (
                c.grupo.moneda.value if hasattr(c.grupo.moneda, "value") else str(c.grupo.moneda)
            ) if (c.grupo and c.grupo.moneda) else "USD"
            desc_final, _ = get_info_transaccion(c)
            m = monto_efectivo_cuota(c)
            pendientes.append(CuotaPendienteOtraMoneda(
                id=c.transaccion_id,
                descripcion=desc_final,
                monto=m,
                moneda=c_moneda,
                numero_cuota=c.numero_cuota,
                total_cuotas=c.grupo.cantidad_cuotas if c.grupo else 1,
                fecha_vencimiento=c.fecha_vencimiento
            ))

        mensaje_adv = None
        if pendiente.cuotas_otra_moneda:
            otra_m_nombre = "dólares" if moneda_str == "ARS" else "pesos"
            mensaje_adv = f"Se pagaron {cuotas_cerradas} cuota(s) en {moneda_str}. Quedaron {len(pendiente.cuotas_otra_moneda)} cuota(s) en {otra_m_nombre} pendientes de pago."

        setattr(tx, "cuotas_pagadas_count", cuotas_cerradas)
        setattr(tx, "moneda_pagada", moneda_str)
        setattr(tx, "monto_pagado", monto_pago)
        setattr(tx, "saldo_arrastrado_generado", saldo_generado)
        setattr(tx, "saldo_arrastrado_restante", saldo_restante_final)
        setattr(tx, "cuotas_pendientes_otra_moneda", pendientes)
        setattr(tx, "mensaje_advertencia", mensaje_adv)
        setattr(tx, "monto_diferencia", excedente)

        if es_pesificacion:
            setattr(tx, "transaccion_percepcion_id", None)
            setattr(tx, "monto_percepcion", monto_percepcion)
            setattr(tx, "monto_convertido_pesos", monto_convertido)
            setattr(tx, "monto_pesos_total", monto_pesos_total)
            setattr(tx, "monto_original", monto_pago)
            setattr(tx, "moneda_original", moneda_str)
            setattr(tx, "cotizacion_aplicada", cotizacion)
            setattr(tx, "tipo_dolar_usado", tipo_dolar)

        return tx
    except Exception:
        db.rollback()
        logger.exception("Error al pagar resumen de tarjeta %s", tarjeta_id)
        raise


def _reabrir_cuotas(db: Session, pagos_ids: set[UUID] | list[UUID]) -> None:
    """Reabre las cuotas pagadas por los pagos indicados y restaura la fecha de la hija."""
    if not pagos_ids:
        return
    cuotas = (
        db.query(Cuota)
        .options(joinedload(Cuota.transaccion), joinedload(Cuota.grupo))
        .filter(Cuota.transaccion_pago_id.in_(pagos_ids))
        .all()
    )
    for c in cuotas:
        c.pagada = False
        c.transaccion_pago_id = None
        volver_a_la_deuda(c)
        tx_hija = getattr(c, "transaccion", None)
        if (
            tx_hija is not None
            and isinstance(c.fecha_vencimiento, date)
            and getattr(tx_hija, "fecha", None) != c.fecha_vencimiento
        ):
            tx_hija.fecha = c.fecha_vencimiento
    db.flush()
    seguir_a_las_cuotas(db, cuotas)
    relacionados = (
        fecha_pago_tarjeta_service.pagos_en_parte_de_resumenes(db, cuotas) - set(pagos_ids)
    )
    if relacionados:
        fecha_pago_tarjeta_service.fechar_lo_pagado(db, relacionados)


def tarjeta_del_pago(db: Session, pago: Transaccion) -> UUID | None:
    """Devuelve la tarjeta del pago sin modificarlo (usa cuotas o saldos si perdió tarjeta_id)."""
    if pago.tarjeta_id is not None:
        return pago.tarjeta_id

    row_cuota = (
        db.query(GrupoCuotas.tarjeta_id)
        .join(Cuota, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            Cuota.transaccion_pago_id == pago.id,
            GrupoCuotas.tarjeta_id.is_not(None),
        )
        .first()
    )
    if row_cuota is not None:
        return row_cuota[0]

    if not _tabla_saldo_arrastrado_existe(db):
        return None

    row_origen = (
        db.query(SaldoArrastradoTarjeta.tarjeta_id)
        .filter(SaldoArrastradoTarjeta.transaccion_origen_id == pago.id)
        .first()
    )
    if row_origen is not None:
        return row_origen[0]

    row_bajado = (
        db.query(SaldoArrastradoTarjeta.tarjeta_id)
        .join(PagoSaldoArrastrado, PagoSaldoArrastrado.saldo_arrastrado_id == SaldoArrastradoTarjeta.id)
        .filter(PagoSaldoArrastrado.transaccion_pago_id == pago.id)
        .first()
    )
    if row_bajado is not None:
        return row_bajado[0]

    return None


def devoluciones_a_favor(db: Session, tarjeta_id: UUID | None) -> set[UUID]:
    """Devuelve los IDs de cuotas impagas de la tarjeta con monto efectivo negativo."""
    if tarjeta_id is None:
        return set()
    cuotas = (
        db.query(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(
            GrupoCuotas.tarjeta_id == tarjeta_id,
            Cuota.pagada == False,
        )
        .options(joinedload(Cuota.transaccion))
        .all()
    )
    return {c.id for c in cuotas if monto_efectivo_cuota(c) < Decimal("0")}


def _olvidar_reintegros_sin_descontar(db: Session, pagos: list[Transaccion]) -> None:
    """Si un pago reaplicado ya no descuenta el reintegro, la compra deja de recordarlo."""
    if not pagos:
        return
    for compra in db.query(Transaccion).filter(
        Transaccion.reintegro_pago_id.in_([p.id for p in pagos])
    ).all():
        lo_descuenta = (
            db.query(Cuota.id)
            .join(Transaccion, Cuota.transaccion_id == Transaccion.id)
            .filter(
                Transaccion.reintegro_de_id == compra.id,
                Transaccion.tipo_espejo.is_distinct_from("parte"),
                Cuota.transaccion_pago_id == compra.reintegro_pago_id,
            )
            .first()
        )
        if lo_descuenta is None:
            compra.reintegro_pago_id = None
            compra.reintegro_resumen = None
            compra.reintegro_vencimiento = None


def deshacer_pago_resumen(
    db: Session,
    pago: Transaccion,
    tambien: set[UUID] | None = None,
) -> list[Transaccion]:
    """
    Deshace en saldos arrastrados lo que hizo el pago (y los de tambien) y los pagos que dependían de ellos.
    Devuelve los otros pagos deshechos, del más viejo al más nuevo (fecha_creacion).
    """
    if not _tabla_saldo_arrastrado_existe(db):
        return []

    conjunto: set[UUID] = {pago.id}
    if tambien:
        conjunto.update(tambien)
    while True:
        nuevos: set[UUID] = set()

        # (1) Pagos que redujeron un saldo cuyo origen está en el conjunto
        saldos_origen_ids = [
            row[0]
            for row in db.query(SaldoArrastradoTarjeta.id)
            .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(conjunto))
            .all()
        ]
        if saldos_origen_ids:
            for (tx_pago_id,) in (
                db.query(PagoSaldoArrastrado.transaccion_pago_id)
                .filter(PagoSaldoArrastrado.saldo_arrastrado_id.in_(saldos_origen_ids))
                .all()
            ):
                if tx_pago_id not in conjunto:
                    nuevos.add(tx_pago_id)

        # (2) Saldos bajados por el conjunto que están SALDADO: si hay otro del mismo resumen que está o volverá a ACTIVO, sumar su origen
        saldos_bajados_ids = [
            row[0]
            for row in db.query(PagoSaldoArrastrado.saldo_arrastrado_id)
            .filter(PagoSaldoArrastrado.transaccion_pago_id.in_(conjunto))
            .all()
        ]
        if saldos_bajados_ids:
            saldos_saldados = (
                db.query(SaldoArrastradoTarjeta)
                .filter(
                    SaldoArrastradoTarjeta.id.in_(saldos_bajados_ids),
                    SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.SALDADO,
                )
                .all()
            )
            for s_saldado in saldos_saldados:
                if s_saldado.transaccion_origen_id in conjunto:
                    continue
                otros_activos = (
                    db.query(SaldoArrastradoTarjeta)
                    .filter(
                        SaldoArrastradoTarjeta.tarjeta_id == s_saldado.tarjeta_id,
                        SaldoArrastradoTarjeta.moneda == s_saldado.moneda,
                        or_(
                            SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
                            SaldoArrastradoTarjeta.id.in_(saldos_bajados_ids),
                        ),
                        SaldoArrastradoTarjeta.id != s_saldado.id,
                    )
                    .all()
                )
                if not otros_activos:
                    continue
                tarjeta_s = db.get(TarjetaCredito, s_saldado.tarjeta_id)
                for otro in otros_activos:
                    mismo_venc = (
                        otro.fecha_vencimiento_resumen == s_saldado.fecha_vencimiento_resumen
                        or (
                            tarjeta_s is not None
                            and es_del_mismo_resumen(
                                tarjeta_s,
                                otro.fecha_vencimiento_resumen,
                                s_saldado.fecha_vencimiento_resumen,
                            )
                        )
                    )
                    if mismo_venc and otro.transaccion_origen_id not in conjunto:
                        nuevos.add(otro.transaccion_origen_id)

        if not nuevos:
            break
        conjunto.update(nuevos)

    # Borrar reducciones y saldos originados antes de reactivar saldos previos (índice único)
    pagos_saldo = (
        db.query(PagoSaldoArrastrado)
        .filter(PagoSaldoArrastrado.transaccion_pago_id.in_(conjunto))
        .all()
    )
    devolver: dict[UUID, Decimal] = {}
    for ps in pagos_saldo:
        devolver[ps.saldo_arrastrado_id] = (
            devolver.get(ps.saldo_arrastrado_id, Decimal("0")) + ps.monto_aplicado
        )
        db.delete(ps)

    saldos_origen = (
        db.query(SaldoArrastradoTarjeta)
        .filter(SaldoArrastradoTarjeta.transaccion_origen_id.in_(conjunto))
        .all()
    )
    saldos_borrados_ids = {s.id for s in saldos_origen}
    for s_orig in saldos_origen:
        db.delete(s_orig)

    db.flush()

    origenes_devueltos: set[UUID] = set()
    for saldo_id, monto_devolver in devolver.items():
        if saldo_id in saldos_borrados_ids:
            continue
        saldo = db.get(SaldoArrastradoTarjeta, saldo_id)
        if saldo is not None:
            saldo.monto_restante += monto_devolver
            if saldo.monto_restante > Decimal("0"):
                saldo.estado = EstadoSaldoArrastrado.ACTIVO
            if saldo.transaccion_origen_id not in conjunto:
                origenes_devueltos.add(saldo.transaccion_origen_id)

    db.flush()
    if origenes_devueltos:
        fecha_pago_tarjeta_service.fechar_lo_pagado(db, origenes_devueltos)

    # Reabrir cuotas de los otros pagos del conjunto (las del pago borrado las reabre eliminar_transaccion)
    otros_ids = conjunto - {pago.id}
    if not otros_ids:
        return []

    _reabrir_cuotas(db, otros_ids)
    db.flush()

    return (
        db.query(Transaccion)
        .filter(Transaccion.id.in_(otros_ids))
        .order_by(Transaccion.fecha_creacion.asc())
        .all()
    )


def _aplicar_por_resumen(
    db: Session,
    tarjeta: TarjetaCredito,
    pago: Transaccion,
    moneda: Moneda,
    monto: Decimal,
    sin_tocar: set[UUID] | None = None,
) -> Decimal:
    """Reparte un pago del resumen más viejo al suyo. Devuelve lo que sobra."""
    monto_restante = monto
    venc_pago = pago.pago_resumen_vencimiento
    # Lo que falta del resumen que se está pagando nunca queda apartado para ese mismo pago
    sin_tocar_pago = sin_tocar
    if sin_tocar and _tabla_saldo_arrastrado_existe(db):
        propios = db.query(SaldoArrastradoTarjeta).filter(SaldoArrastradoTarjeta.id.in_(sin_tocar)).all()
        sin_tocar_pago = sin_tocar - {
            s.id for s in propios if es_del_mismo_resumen(tarjeta, s.fecha_vencimiento_resumen, venc_pago)
        }
    pendiente_inicial = _pendiente_hasta(db, tarjeta, moneda, venc_pago, sin_tocar=sin_tocar_pago)
    if pendiente_inicial.total < monto_restante:
        # Este pago no usa devoluciones: quedan para el pago siguiente o a favor
        devoluciones = {
            c.id for c in pendiente_inicial.cuotas if monto_efectivo_cuota(c) < Decimal("0")
        }
        if devoluciones:
            sin_tocar_pago = (sin_tocar_pago or set()) | devoluciones
            pendiente_inicial = _pendiente_hasta(
                db, tarjeta, moneda, venc_pago, sin_tocar=sin_tocar_pago
            )
    vencs_anteriores: set[date] = {
        s.fecha_vencimiento_resumen for s in pendiente_inicial.saldos_anteriores
    }
    for c in pendiente_inicial.cuotas:
        if not es_del_mismo_resumen(tarjeta, c.fecha_vencimiento, venc_pago):
            vencs_anteriores.add(c.fecha_vencimiento)

    vencimientos = sorted(vencs_anteriores) + [venc_pago]

    for venc in vencimientos:
        if monto_restante <= Decimal("0"):
            break
        pendiente = _pendiente_hasta(db, tarjeta, moneda, venc, sin_tocar=sin_tocar_pago)
        if pendiente.total <= Decimal("0"):
            continue
        parte = min(monto_restante, pendiente.total)
        _aplicar_pago(db, tarjeta, pago, moneda, venc, parte, pendiente)
        db.flush()
        monto_restante -= parte

    return monto_restante


def reaplicar_pagos(
    db: Session,
    pagos: list[Transaccion],
    tarjeta_id: UUID | None,
    sin_tocar: set[UUID] | None = None,
) -> Decimal:
    """
    Ordena los pagos por vencimiento de resumen y fecha de creación y vuelve a aplicar cada uno
    por su monto, del resumen más viejo al suyo, sin tocar la transacción, la billetera ni sus
    percepciones o cargos. Devuelve la suma de lo que sobró de cada pago.
    """
    if not pagos or tarjeta_id is None:
        return Decimal("0")
    tarjeta = db.get(TarjetaCredito, tarjeta_id)
    if not tarjeta:
        return Decimal("0")

    pagos_ordenados = sorted(
        (p for p in pagos if p.pago_resumen_vencimiento is not None),
        key=lambda p: (p.pago_resumen_vencimiento, _clave_fecha_creacion(p)),
    )

    sobrante = Decimal("0")
    for pago in pagos_ordenados:
        if pago.moneda_original is not None:
            moneda = pago.moneda_original
            monto_restante = pago.monto_original
        else:
            moneda = pago.moneda
            monto_restante = pago.monto

        if monto_restante is None or monto_restante <= Decimal("0"):
            continue

        sobrante_pago = _aplicar_por_resumen(
            db, tarjeta, pago, moneda, monto_restante, sin_tocar
        )
        if sobrante_pago > Decimal("0"):
            sobrante += sobrante_pago

    db.flush()
    _olvidar_reintegros_sin_descontar(db, pagos)
    return sobrante


def _clave_fecha_creacion(tx: Transaccion) -> datetime:
    """Normaliza fecha_creacion para ordenar pagos sin mezclar naive y aware."""
    fc = tx.fecha_creacion
    if fc is None:
        return datetime.min
    if fc.tzinfo is not None:
        return fc.astimezone(timezone.utc).replace(tzinfo=None)
    return fc


def simular_pesificacion(
    db: Session,
    usuario_id: UUID,
    tarjeta_id: UUID,
    fecha_resumen: date | None = None,
    monto_usd: Decimal | None = None,
    fecha_pago: date | None = None,
    cotizacion: Decimal | None = None,
    monto_pesos: Decimal | None = None,
    monto_percepcion: Decimal | None = None,
) -> SimularPesificacionResponse:
    """
    Simula la pesificación del saldo en dólares de un resumen de tarjeta.
    Propone la cotización oficial de cierre o usa la provista, calcula monto convertido, percepción y total en pesos.
    """
    if cotizacion is not None and cotizacion <= Decimal("0"):
        raise HTTPException(status_code=422, detail="Ingresá una cotización mayor a 0.")
    if monto_pesos is not None and monto_pesos <= Decimal("0"):
        raise HTTPException(
            status_code=422,
            detail="Ingresá un monto en pesos mayor a 0.",
        )
    if monto_percepcion is not None and monto_percepcion < Decimal("0"):
        raise HTTPException(status_code=422, detail="El impuesto no puede ser negativo.")

    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")

    if fecha_resumen is not None:
        limite_vencimiento = fecha_resumen
    else:
        hoy = hoy_argentina()
        limite_vencimiento = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy)

    fecha_cierre = calendario_tarjeta_service.cierre_de_vencimiento(tarjeta, limite_vencimiento)

    if monto_usd is None or monto_usd <= Decimal("0"):
        res = calcular_resumen_actual(db, tarjeta)
        bloque_usd = res.totales_por_moneda.get("USD")
        monto_usd = bloque_usd.total_a_pagar if bloque_usd else Decimal("0")

    porcentaje_percep = getattr(tarjeta, "percepcion_moneda_extranjera", Decimal("30.00"))

    if cotizacion is not None:
        cot_val = cotizacion
        cot_disponible = True
    else:
        cot_val, fecha_ref = cotizacion_pesificacion(db, fecha_pago, limite_vencimiento)
        if cot_val is None:
            cot_val = cotizacion_mas_cercana(db, fecha_ref)
        cot_disponible = (cot_val is not None)

    if cot_disponible and cot_val is not None:
        calculos = calcular_montos_pesificacion(
            monto_usd=monto_usd,
            cotizacion=cot_val,
            porcentaje_percepcion=porcentaje_percep,
            monto_pesos=monto_pesos,
            monto_percepcion=monto_percepcion,
        )
        return SimularPesificacionResponse(
            fecha_cierre=fecha_cierre,
            monto_usd=monto_usd,
            cotizacion_oficial=cot_val,
            cotizacion_disponible=True,
            porcentaje_percepcion=porcentaje_percep,
            monto_convertido_ars=calculos["monto_convertido"],
            monto_percepcion_ars=calculos["monto_percepcion"],
            total_estimado_ars=calculos["total"]
        )
    else:
        return SimularPesificacionResponse(
            fecha_cierre=fecha_cierre,
            monto_usd=monto_usd,
            cotizacion_oficial=None,
            cotizacion_disponible=False,
            porcentaje_percepcion=porcentaje_percep,
            monto_convertido_ars=None,
            monto_percepcion_ars=None,
            total_estimado_ars=None
        )
