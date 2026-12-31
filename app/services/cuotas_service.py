import logging
from decimal import Decimal, ROUND_HALF_UP
from datetime import date
from sqlalchemy.orm import Session
from dateutil.relativedelta import relativedelta
from app.models.cuota import Cuota
from app.models.transaccion import Transaccion, TipoTransaccion, EstadoVerificacionTransaccion
from app.models.grupo_cuotas import GrupoCuotas
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import presupuesto_service
from app.services.bloqueo_tarjeta_service import (
    bloquear_tarjeta_de_compra_en_cuotas,
    bloquear_tarjetas_de_movimientos,
)
from app.services.cuotas_de_grupo import (
    corregir_monto_de_grupo_borrado,
    es_grupo_de_division,
    frenar_cuotas_de_grupo,
    pares_por_cuota,
    realinear_pares,
    recordar_prepago,
)
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.saldo_billetera_service import aplicar_impacto_saldo
from app.services.textos_avisos_web import texto_billetera_sin_saldo
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto
from app.core.constants import IVA_INTERESES

logger = logging.getLogger(__name__)

from app.utils.tasas import tna_a_mensual


def texto_detalle_precio_contado(
    total_financiado: Decimal | float | int,
    precio_contado: Decimal | float | int | None,
    moneda: object = "ARS",
) -> str | None:
    """
    Arma la línea de comparación contra el precio de contado en el detalle de cuotas (D-T2.5).
    """
    if precio_contado is None:
        return None
    contado_d = Decimal(str(precio_contado))
    if contado_d <= Decimal("0"):
        return None
    total_d = Decimal(str(total_financiado))
    extra = (total_d - contado_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if extra > Decimal("0"):
        pct = int(
            ((extra / contado_d) * Decimal("100")).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        extra_fmt = formatear_monto(extra, moneda)
        return f"Pagás {extra_fmt} más que de contado ({pct}%)."
    if extra == Decimal("0"):
        return "Pagás lo mismo que de contado."
    menos_fmt = formatear_monto(-extra, moneda)
    return f"Pagás {menos_fmt} menos que de contado."


def calcular_tasas_cuotas(tasa_tna: Decimal | float | None) -> dict[str, Decimal] | None:
    """
    Calcula TNA, TEA y CFT estimado a partir de la tasa nominal anual (TNA %) de una compra en cuotas.

    Fórmulas:
      - tasa_mensual = tna_a_mensual(tasa_tna)
      - TNA = tasa_tna redondeada a 2 decimales (HALF_UP)
      - TEA = ((1 + tasa_mensual)^12 - 1) * 100
      - CFT estimado = ((1 + tasa_mensual * (1 + IVA_INTERESES))^12 - 1) * 100

    Los valores se expresan en porcentaje (%) redondeados a 2 decimales para compatibilidad
    con la representación financiera del sistema.
    """
    if tasa_tna is None:
        return None
    try:
        ti = Decimal(str(tasa_tna))
    except Exception:
        logger.warning("No se pudo convertir la tasa de interés de las cuotas a Decimal", exc_info=True)
        return None

    if ti <= Decimal("0"):
        return None

    tasa_mensual = tna_a_mensual(ti)
    tna = ti.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    tea = (((Decimal("1") + tasa_mensual) ** 12 - Decimal("1")) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cft_estimado = (((Decimal("1") + tasa_mensual * (Decimal("1") + IVA_INTERESES)) ** 12 - Decimal("1")) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "tna": tna,
        "tea": tea,
        "cft_estimado": cft_estimado,
    }


def fecha_de_cuota(primer_vencimiento: date, desplazamiento: int, dia_nominal: int) -> date:
    """
    Fecha de la cuota que está `desplazamiento` meses después de primer_vencimiento: el día
    nominal de ese mes (o el último, si no existe) pasado al hábil siguiente. Con
    desplazamiento 0 es primer_vencimiento tal cual. El mes se deriva siempre del calendario,
    nunca de una fecha ya ajustada.
    """
    from calendar import monthrange
    from app.services.dias_habiles_service import ajustar_fecha_habil_sync

    if desplazamiento == 0:
        return primer_vencimiento
    mes_anchor = date(primer_vencimiento.year, primer_vencimiento.month, 1) + relativedelta(months=desplazamiento)
    ultimo_dia = monthrange(mes_anchor.year, mes_anchor.month)[1]
    f_nom = date(mes_anchor.year, mes_anchor.month, min(dia_nominal, ultimo_dia))
    return ajustar_fecha_habil_sync(f_nom, direccion="posterior")


def crear_cuotas(
    db: Session,
    transaccion_padre: Transaccion,
    grupo: GrupoCuotas,
    cantidad_cuotas: int,
    primer_vencimiento: date,
    monto_cuota: Decimal,
    usuario_id: str,
    cuota_inicial: int = 1,
    desde_cuota: int = 1
) -> list[Cuota]:
    """
    Crea las transacciones hijas y los registros de cuotas para un grupo.
    """
    cuotas = []
    
    monto_base = monto_cuota.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_financiado_real = grupo.total_financiado if grupo else None
    
    if total_financiado_real is not None:
        total_base = monto_base * cantidad_cuotas
        diferencia = total_financiado_real - total_base
    else:
        diferencia = Decimal('0.00')

    from app.models.tarjeta_credito import TarjetaCredito
    from app.services import calendario_tarjeta_service

    tarjeta = None
    t_id = grupo.tarjeta_id if grupo else transaccion_padre.tarjeta_id
    if t_id:
        tarjeta = db.get(TarjetaCredito, t_id)
    dia_nominal = tarjeta.dia_vencimiento if tarjeta else primer_vencimiento.day

    # VG (D-CST): sin tarjeta, cada cuota sale sola de la cuenta del padre el día que vence
    from app.services import cuotas_sin_tarjeta_service as cst
    sin_tarjeta = tarjeta is None and cst.es_sin_tarjeta(None, transaccion_padre.metodo_pago)
    billetera_cst = None
    if sin_tarjeta and transaccion_padre.billetera_id is not None:
        from app.models.billetera import Billetera
        billetera_cst = db.get(Billetera, transaccion_padre.billetera_id)
    estado_hija = (
        EstadoVerificacionTransaccion.CONFIRMADA if sin_tarjeta else EstadoVerificacionTransaccion.PENDIENTE
    )

    res_stmts: list[tuple[date, date]] = []
    idx_cuota_n = 0
    if tarjeta is not None:
        cierre_cuota_n = calendario_tarjeta_service.cierre_de_vencimiento(tarjeta, primer_vencimiento)
        # Decisión 2: lista de resúmenes desde (cierre de cuota N - (cuota_inicial - 1) meses)
        cierre_base = cierre_cuota_n - relativedelta(months=cuota_inicial - 1)
        desde_c = date(cierre_base.year, cierre_base.month, 1)
        hasta_c = date(cierre_cuota_n.year, cierre_cuota_n.month, 1) + relativedelta(months=cantidad_cuotas + 3)
        res_stmts = calendario_tarjeta_service.resumenes(tarjeta, desde_c, hasta_c)
        for idx, (c, v) in enumerate(res_stmts):
            if v == primer_vencimiento or c == cierre_cuota_n:
                idx_cuota_n = idx
                break

    # Empezamos desde desde_cuota hasta cantidad_cuotas para registrar las cuotas requeridas
    for i in range(desde_cuota, cantidad_cuotas + 1):
        if i == cuota_inicial:
            fecha_cuota = primer_vencimiento
        else:
            k = idx_cuota_n + (i - cuota_inicial)
            if tarjeta is not None and 0 <= k < len(res_stmts):
                fecha_cuota = res_stmts[k][1]
            else:
                fecha_cuota = fecha_de_cuota(primer_vencimiento, i - cuota_inicial, dia_nominal)
        
        # Determinar el monto de esta cuota
        if i == cantidad_cuotas:
            monto_actual = monto_base + diferencia
        else:
            monto_actual = monto_base
            
        # 1. Crear la transacción hija (el movimiento de dinero futuro o retroactivo)
        hija = Transaccion(
            usuario_id=usuario_id,
            tipo=transaccion_padre.tipo,
            monto=monto_actual,
            moneda=transaccion_padre.moneda,
            fecha=fecha_cuota,
            descripcion=(f"{transaccion_padre.descripcion.strip()} (Cuota {i}/{cantidad_cuotas})" if transaccion_padre.descripcion and transaccion_padre.descripcion.strip() else f"Cuota {i}/{cantidad_cuotas}"),
            categoria_id=transaccion_padre.categoria_id,
            subcategoria_id=transaccion_padre.subcategoria_id,
            metodo_pago=transaccion_padre.metodo_pago,
            billetera_id=transaccion_padre.billetera_id,
            tarjeta_id=transaccion_padre.tarjeta_id, # Link a la tarjeta si existe
            es_cuota_hija=True,
            suscripcion_id=transaccion_padre.suscripcion_id,
            grupo_cuotas_id=grupo.id,
            origen=transaccion_padre.origen,
            estado_verificacion=estado_hija,
            presupuesto_id=getattr(transaccion_padre, "presupuesto_id", None),
            excluir_presupuestos=bool(getattr(transaccion_padre, "excluir_presupuestos", False)),
        )
        db.add(hija)
        db.flush()

        es_anterior = (i < cuota_inicial)
        # 2. Crear el registro de la cuota vinculada al grupo
        cuota_reg = Cuota(
            grupo_id=grupo.id,
            transaccion_id=hija.id,
            numero_cuota=i,
            monto_proyectado=monto_actual,
            monto_real=monto_actual if es_anterior else None,
            fecha_vencimiento=fecha_cuota,
            pagada=es_anterior
        )
        if billetera_cst is not None:
            cst.preparar_cuota(hija, cuota_reg, billetera_cst)
        db.add(cuota_reg)
        cuotas.append(cuota_reg)
    # La sesión no hace autoflush: sin esto grupo.cuotas se lee sin la última cuota
    db.flush()

    if grupo and cuotas and desde_cuota == 1:
        grupo.primer_vencimiento = cuotas[0].fecha_vencimiento
        
    return cuotas


def _marcar_pagadas_las_aplicadas(db: Session, grupo: GrupoCuotas) -> None:
    """
    Toda cuota no pagada cuya hija movió el saldo (transaccion_service._afecta_saldo y saldo_aplicado True)
    pasa a pagada=True y monto_real = monto de la hija.
    """
    from sqlalchemy.orm import joinedload
    from sqlalchemy import select
    from app.services import transaccion_service

    cuotas = db.execute(
        select(Cuota).options(joinedload(Cuota.transaccion)).where(Cuota.grupo_id == grupo.id)
    ).scalars().all()

    for c in cuotas:
        if not c.pagada:
            tx_hija = c.transaccion
            if tx_hija and transaccion_service._afecta_saldo(tx_hija) and tx_hija.saldo_aplicado:
                c.pagada = True
                c.monto_real = tx_hija.monto

    db.flush()


def cancelar_grupo(
    db: Session,
    grupo_id: any,
    usuario_id: any,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> GrupoCuotas:
    from fastapi import HTTPException
    from sqlalchemy import select
    from app.models.grupo_cuotas import EstadoGrupoCuotas

    bloquear_tarjeta_de_compra_en_cuotas(db, usuario_id, grupo_id)

    # 1. Buscar el grupo por grupo_id y usuario_id — si no existe, raise HTTPException 404
    grupo = db.execute(
        select(GrupoCuotas).where(GrupoCuotas.id == grupo_id, GrupoCuotas.usuario_id == usuario_id)
    ).scalar_one_or_none()

    if not grupo:
        raise HTTPException(status_code=404, detail="No se encontró esa compra en cuotas.")

    frenar_cuotas_de_grupo(db, grupo, eliminar=True)

    # Marcar pagadas las cuotas cuya hija ya movió el saldo
    _marcar_pagadas_las_aplicadas(db, grupo)

    # 2. Si el grupo ya está COMPLETADO o CANCELADO, fallar con 400
    if grupo.estado == EstadoGrupoCuotas.CANCELADO:
        raise HTTPException(
            status_code=400,
            detail="Esa compra en cuotas ya estaba cancelada.",
        )
    if grupo.estado == EstadoGrupoCuotas.COMPLETADO:
        raise HTTPException(
            status_code=400,
            detail="Esa compra en cuotas ya está pagada.",
        )

    # 3. Obtener todas las cuotas del grupo con pagada == False (cuotas pendientes)
    pagado = sum(
        (monto_efectivo_cuota(c) for c in grupo.cuotas if c.pagada),
        Decimal("0"),
    )
    cuotas_pendientes = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo.id, Cuota.pagada == False)
    ).scalars().all()

    # 4. Para cada cuota pendiente:
    for cuota in cuotas_pendientes:
        tx_hija = cuota.transaccion
        if tx_hija:
            # Revertir impacto de presupuesto si existe la tx hija antes de borrarla
            presupuesto_service.registrar_impacto_presupuesto(db, tx_hija, revertir=True, commit=False)
            # Marcar la transacción hija con monto cero y descripción cancelada
            tx_hija.monto = Decimal("0.00")
            tx_hija.descripcion = f"{tx_hija.descripcion} (Cancelada)"
        # Marcar la cuota con monto cero
        cuota.pagada = True
        cuota.monto_proyectado = Decimal("0.00")
        cuota.monto_real = Decimal("0.00")

    # Si no se pagó ninguna, la compra no existió: se van sus reintegros. Cancelar no mueve plata:
    # el reintegro que ya entró a una cuenta y lo que otro pagó como su parte quedan como ingreso.
    if grupo.transaccion_padre is not None:
        if len(cuotas_pendientes) == len(grupo.cuotas):
            from app.services.transaccion_service import quitar_espejos_de_compra
            from app.services.reintegro_service import _archivar_notificacion_reintegro
            from app.services import pago_resumen_compra_service
            # Un reintegro pudo entrar en un resumen pagado antes que la primera cuota
            pagos_sueltos = pago_resumen_compra_service.soltar_pagos_de_compra(db, grupo.transaccion_padre)
            quitar_espejos_de_compra(db, usuario_id, grupo.transaccion_padre, sin_mover_plata=True)
            pago_resumen_compra_service.reaplicar_pagos_sueltos(db, pagos_sueltos)
            grupo.transaccion_padre.reintegro_esperado = None
            _archivar_notificacion_reintegro(db, usuario_id, grupo.transaccion_padre.id)
        else:
            from app.services.reintegro_service import limitar_reintegro_a_lo_pagado
            limitar_reintegro_a_lo_pagado(db, grupo.transaccion_padre, pagado)

    # 5. Marcar grupo.estado = EstadoGrupoCuotas.CANCELADO
    grupo.estado = EstadoGrupoCuotas.CANCELADO
    # 6. db.commit() o flush
    if commit:
        db.commit()
    else:
        db.flush()
    # 7. Retornar el grupo actualizado
    return grupo


def prepagar_grupo(
    db: Session,
    grupo_id: any,
    usuario_id: any,
    billetera_id: any,
    categoria_id: any = None,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> GrupoCuotas:
    from fastapi import HTTPException
    from sqlalchemy import select
    from app.models.grupo_cuotas import EstadoGrupoCuotas
    from app.models.billetera import Billetera
    from app.models.transaccion import TipoTransaccion, MetodoPago, OrigenTransaccion, EstadoVerificacionTransaccion

    bloquear_tarjeta_de_compra_en_cuotas(db, usuario_id, grupo_id)

    # 1. Buscar el grupo por grupo_id y usuario_id — si no existe, raise HTTPException 404
    grupo = db.execute(
        select(GrupoCuotas).where(GrupoCuotas.id == grupo_id, GrupoCuotas.usuario_id == usuario_id)
    ).scalar_one_or_none()

    if not grupo:
        raise HTTPException(status_code=404, detail="No se encontró esa compra en cuotas.")

    # 2. Si grupo.estado != EstadoGrupoCuotas.ACTIVO, raise HTTPException 400
    if grupo.estado != EstadoGrupoCuotas.ACTIVO:
        raise HTTPException(status_code=400, detail="Esa compra en cuotas no está activa.")

    # Marcar pagadas las cuotas cuya hija ya movió el saldo
    _marcar_pagadas_las_aplicadas(db, grupo)

    # 3. Obtener todas las cuotas con pagada == False
    cuotas_pendientes = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo.id, Cuota.pagada == False)
    ).scalars().all()

    # 4. Si no hay cuotas pendientes, raise HTTPException 400 "No hay cuotas pendientes"
    if not cuotas_pendientes:
        raise HTTPException(status_code=400, detail="No quedan cuotas por pagar.")

    # 5. Calcular monto_total_pendiente = sum(monto_efectivo_cuota(cuota) for cuota in cuotas_pendientes)
    monto_total_pendiente = sum(monto_efectivo_cuota(cuota) for cuota in cuotas_pendientes)

    # 6. Buscar la billetera por billetera_id y usuario_id — si no existe, raise HTTPException 404
    billetera = db.execute(
        select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == usuario_id)
    ).scalar_one_or_none()

    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")

    if es_billetera_de_inversion(billetera):
        raise HTTPException(
            status_code=400,
            detail="Esta billetera no admite pagos de tarjeta ni cuotas."
        )

    from app.services.transaccion_service import _validar_moneda_coincide
    _validar_moneda_coincide(grupo.moneda, billetera)

    # 7. Crear una transacción de egreso por el monto total pendiente:
    nueva_transaccion = Transaccion(
        usuario_id=usuario_id,
        tipo=TipoTransaccion.EGRESO,
        monto=monto_total_pendiente,
        moneda=grupo.moneda,
        fecha=hoy_argentina(),
        descripcion=(f"Prepago de {len(cuotas_pendientes)} cuotas restantes: {grupo.descripcion.strip()}" if grupo.descripcion and grupo.descripcion.strip() else f"Prepago de {len(cuotas_pendientes)} cuotas restantes"),
        categoria_id=categoria_id if categoria_id else (grupo.transaccion_padre.categoria_id if grupo.transaccion_padre else None),
        subcategoria_id=(grupo.transaccion_padre.subcategoria_id if grupo.transaccion_padre else None),
        metodo_pago=MetodoPago.DEBITO,
        billetera_id=billetera_id,
        tarjeta_id=grupo.tarjeta_id,
        es_cuota_hija=False,
        es_padre_cuotas=False,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        # El presupuesto elegido para la compra (o quedar afuera de todos) sigue valiendo
        presupuesto_id=(grupo.transaccion_padre.presupuesto_id if grupo.transaccion_padre else None),
        excluir_presupuestos=bool(grupo.transaccion_padre and grupo.transaccion_padre.excluir_presupuestos),
    )

    # Debitar billetera mediante la puerta única
    aplicar_impacto_saldo(billetera, -monto_total_pendiente, hoy_argentina())

    # Chequeo de saldo cero manualmente después de debitar
    if billetera.saldo_actual <= 0:
        try:
            from app.services.notificacion_service import obtener_configuracion, resolver_canales_notificacion, crear_notificacion
            from app.models.notificacion import TipoNotificacion, NivelNotificacion
            config = obtener_configuracion(db, usuario_id, commit=False)
            canales = resolver_canales_notificacion(config, TipoNotificacion.SALDO_CERO)
            if canales is not None:
                canal_web, canal_whatsapp = canales
                crear_notificacion(
                    db=db,
                    usuario_id=usuario_id,
                    tipo=TipoNotificacion.SALDO_CERO,
                    nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                    mensaje=texto_billetera_sin_saldo(billetera.nombre_visible),
                    entidad_tipo="billetera",
                    entidad_id=billetera.id,
                    deep_link="/app/billeteras",
                    canal_web=canal_web,
                    canal_whatsapp=canal_whatsapp,
                    datos_template={"billetera_nombre": billetera.nombre_visible},
                    commit=False,
                )
        except Exception:
            logger.warning("No se pudo crear la notificación de saldo en cero al prepagar cuotas", exc_info=True)

    # Registrar impacto del prepago en el presupuesto
    presupuesto_service.registrar_impacto_presupuesto(db, nueva_transaccion, revertir=False, commit=False)

    # 8. Para cada cuota pendiente:
    # - cuota.pagada = True
    # - cuota.monto_real = monto_efectivo_cuota(cuota)
    for cuota in cuotas_pendientes:
        cuota.pagada = True
        cuota.monto_real = monto_efectivo_cuota(cuota)
        # Revertimos impacto de presupuesto de la cuota futura y ponemos su monto a 0 para no duplicar
        tx_hija = cuota.transaccion
        if tx_hija:
            presupuesto_service.registrar_impacto_presupuesto(db, tx_hija, revertir=True, commit=False)
            tx_hija.monto = Decimal("0.00")
            tx_hija.descripcion = f"{tx_hija.descripcion} (Prepagada)"

    # 9. Marcar grupo.estado = EstadoGrupoCuotas.COMPLETADO
    grupo.estado = EstadoGrupoCuotas.COMPLETADO

    # 10. db.add(nueva_transaccion)
    db.add(nueva_transaccion)
    db.flush()

    if es_grupo_de_division(db, grupo):
        realinear_pares(db, grupo.transaccion_padre, prepago=True)
        recordar_prepago(db, grupo.transaccion_padre, nueva_transaccion)

    # 11. db.commit() o flush
    if commit:
        db.commit()
    else:
        db.flush()

    # 12. Retornar el grupo actualizado
    return grupo


def _eliminar_cuota_pendiente(db: Session, cuota: Cuota) -> None:
    """
    Elimina una cuota pendiente puntual y su transacción hija asociada,
    revirtiendo el impacto presupuestario si correspondiera.
    Exclusiva de actualización de grupos: no altera saldos de billetera ni el resto del grupo.
    """
    if cuota.pagada:
        return

    tx_hija = cuota.transaccion or (db.get(Transaccion, cuota.transaccion_id) if cuota.transaccion_id else None)
    if tx_hija:
        presupuesto_service.registrar_impacto_presupuesto(db, tx_hija, revertir=True, commit=False)

    db.delete(cuota)
    db.flush()

    if tx_hija:
        db.delete(tx_hija)
        db.flush()


def eliminar_cuota_individual(
    db: Session,
    usuario_id: any,
    transaccion_id: any,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> None:
    """
    Elimina exclusivamente una cuota pendiente puntual y su transacción hija asociada,
    sin tocar el resto del grupo ni recalcular fechas o montos.
    Valida estrictamente que pagada == False.
    Si era la única cuota pendiente que quedaba en el grupo, el grupo pasa a EstadoGrupoCuotas.COMPLETADO.
    """
    from fastapi import HTTPException
    from sqlalchemy import select
    from app.models.grupo_cuotas import GrupoCuotas, EstadoGrupoCuotas

    bloquear_tarjetas_de_movimientos(db, usuario_id, [transaccion_id])

    # 1. Buscar si se envió transaccion_id de la cuota hija
    tx = db.execute(
        select(Transaccion).where(
            Transaccion.id == transaccion_id,
            Transaccion.usuario_id == usuario_id
        )
    ).scalar_one_or_none()

    cuota = None
    if tx:
        if not tx.es_cuota_hija:
            raise HTTPException(status_code=400, detail="La transacción indicada no es una cuota.")
        cuota = db.execute(
            select(Cuota).where(Cuota.transaccion_id == tx.id)
        ).scalar_one_or_none()
    else:
        # Por si se envió directamente el id de la cuota
        cuota = db.execute(
            select(Cuota).join(GrupoCuotas).where(
                Cuota.id == transaccion_id,
                GrupoCuotas.usuario_id == usuario_id
            )
        ).scalar_one_or_none()

    if not cuota:
        raise HTTPException(status_code=404, detail="No se encontró esa cuota.")

    grupo = db.execute(
        select(GrupoCuotas).where(
            GrupoCuotas.id == cuota.grupo_id,
            GrupoCuotas.usuario_id == usuario_id
        )
    ).scalar_one_or_none()

    if not grupo:
        raise HTTPException(status_code=404, detail="No se encontró esa compra en cuotas.")

    frenar_cuotas_de_grupo(db, grupo, eliminar=True)

    if grupo.cantidad_cuotas == 1:
        from app.services import transaccion_service
        transaccion_service.eliminar_transaccion(
            db, usuario_id, grupo.transaccion_padre_id, commit=commit
        )
        return

    # Marcar pagadas las cuotas cuya hija ya movió el saldo
    _marcar_pagadas_las_aplicadas(db, grupo)

    # 2. Validación estricta: Solo se puede borrar con pagada=False
    if cuota.pagada:
        raise HTTPException(
            status_code=400,
            detail="No se puede borrar una cuota que ya fue pagada."
        )

    # 3. Borrar la cuota pendiente puntual y su transacción hija reusando la función existente
    _eliminar_cuota_pendiente(db, cuota)
    db.flush()

    # 4. Verificar cuotas restantes del grupo
    cuotas_restantes = db.execute(
        select(Cuota).where(Cuota.grupo_id == grupo.id)
    ).scalars().all()

    cuotas_pendientes = [c for c in cuotas_restantes if not c.pagada]
    if not cuotas_pendientes:
        grupo.estado = EstadoGrupoCuotas.COMPLETADO

    if commit:
        db.commit()
    else:
        db.flush()


def _descripcion_hija(
    desc_base: str,
    numero_cuota: int,
    cantidad_cuotas: int,
    desc_actual: str | None = None,
) -> str:
    """Arma la descripción de una cuota hija conservando su sufijo (Cuota n/N)."""
    limpia = (desc_base or "").strip()
    if not limpia:
        return f"Cuota {numero_cuota}/{cantidad_cuotas}"
    if desc_actual and " (Cuota" in desc_actual:
        parts = desc_actual.split(" (Cuota")
        return f"{limpia} (Cuota{parts[-1]}"
    return f"{limpia} (Cuota {numero_cuota}/{cantidad_cuotas})"


def limpiar_desc_un_pago(texto: str | None) -> str:
    """Quita el sufijo '(Cuota 1/1)' o el texto literal 'Cuota 1/1' de una descripción."""
    limpia = (texto or "").strip()
    if limpia.lower() == "cuota 1/1":
        return ""
    if limpia.lower().endswith(" (cuota 1/1)"):
        limpia = limpia[: -len(" (cuota 1/1)")].strip()
    elif limpia.lower().endswith("(cuota 1/1)"):
        limpia = limpia[: -len("(cuota 1/1)")].strip()
    if limpia.lower() == "cuota 1/1":
        return ""
    return limpia


def compra_de(db: Session, transaccion: Transaccion) -> Transaccion | None:
    """
    La compra a la que se le edita algo: ella misma, o el padre si es la cuota de una compra en un pago.
    None si es una cuota suelta de varias: ahí cambia solo esa cuota.
    """
    if not transaccion.es_cuota_hija:
        return transaccion
    grupo = db.get(GrupoCuotas, transaccion.grupo_cuotas_id) if transaccion.grupo_cuotas_id else None
    if grupo is None or grupo.cantidad_cuotas != 1:
        return None
    return db.get(Transaccion, grupo.transaccion_padre_id)


def espejos_que_siguen(db: Session, compra: Transaccion) -> list[Transaccion]:
    """
    Los reintegros y partes devueltas que cambian de categoría o presupuesto con la compra. En varias
    cuotas, las pagas quedan donde estaban; lo que se devolvió junto con ellas (su cuota ya paga o,
    si entró a una cuenta, su fecha ya pasada) también: si no, el lugar nuevo resta más de lo que suma.
    """
    from sqlalchemy import select

    espejos = db.execute(
        select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)
    ).scalars().all()
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id) if compra.grupo_cuotas_id else None
    if not espejos or grupo is None or grupo.cantidad_cuotas == 1 or not any(c.pagada for c in grupo.cuotas):
        return list(espejos)
    pagos = dict(db.execute(
        select(Cuota.grupo_id, Cuota.pagada).where(
            Cuota.grupo_id.in_([e.grupo_cuotas_id for e in espejos if e.grupo_cuotas_id])
        )
    ).all())
    # La parte de otros de un grupo va una por cuota: cada una con la suya.
    de_grupo = {par.id: cuota.pagada for cuota, par, _ in pares_por_cuota(db, compra)}
    hoy = hoy_argentina()
    return [e for e in espejos if not de_grupo.get(e.id, pagos.get(e.grupo_cuotas_id, e.grupo_cuotas_id is None and e.fecha <= hoy))]


def llevar_categoria_a_reintegros(db: Session, compra: Transaccion, antes: tuple) -> None:
    """
    El reintegro y la parte que devolvió otro van en la categoría de la compra: si cambia, la siguen.
    antes: (categoria_id, subcategoria_id) de la compra antes del cambio. El que tiene otra categoría
    fue cambiado a mano y no se toca. De un ingreso siguen solo sus partes de un grupo. No mueve
    plata y nunca hace commit.
    """
    if antes == (compra.categoria_id, compra.subcategoria_id):
        return
    for espejo in espejos_que_siguen(db, compra):
        if compra.tipo != TipoTransaccion.EGRESO and espejo.anotacion_division_id is None:
            continue
        if (espejo.categoria_id, espejo.subcategoria_id) == antes:
            espejo.categoria_id = compra.categoria_id
            espejo.subcategoria_id = compra.subcategoria_id
    db.flush()


def igualar_compra_y_cuotas(
    db: Session,
    transaccion: Transaccion,
    campos: set[str],
) -> None:
    """
    Mantiene sincronizados padre, grupo e hijas al editar descripción, categoría/subcategoría o el
    presupuesto elegido (presupuesto_id y excluir_presupuestos van siempre juntos).
    Hace db.flush() y nunca commit.
    """
    campos_validos = campos & {"descripcion", "categoria_id", "subcategoria_id", "presupuesto_id"}
    if not campos_validos:
        return
    if not (transaccion.es_padre_cuotas or transaccion.es_cuota_hija):
        return

    from sqlalchemy import select
    from sqlalchemy.orm import joinedload

    grupo = None
    if transaccion.grupo_cuotas_id is not None:
        grupo = db.get(GrupoCuotas, transaccion.grupo_cuotas_id)
    if grupo is None and transaccion.es_padre_cuotas:
        grupo = db.execute(
            select(GrupoCuotas).where(
                GrupoCuotas.transaccion_padre_id == transaccion.id
            )
        ).scalar_one_or_none()
    if grupo is None:
        return

    cuotas = db.execute(
        select(Cuota)
        .options(joinedload(Cuota.transaccion))
        .where(Cuota.grupo_id == grupo.id)
    ).scalars().all()
    padre = db.get(Transaccion, grupo.transaccion_padre_id)

    if grupo.cantidad_cuotas == 1:
        # Compra en un pago: padre, hija y grupo quedan iguales, esté pagada o no.
        if "descripcion" in campos_validos:
            texto = limpiar_desc_un_pago(transaccion.descripcion)
            grupo.descripcion = texto
            if padre is not None:
                padre.descripcion = texto
            desc_hija = _descripcion_hija(texto, 1, 1)
            for c in cuotas:
                if c.transaccion is not None:
                    c.transaccion.descripcion = desc_hija
            if transaccion.es_cuota_hija:
                transaccion.descripcion = desc_hija

        if "categoria_id" in campos_validos:
            if padre is not None:
                padre.categoria_id = transaccion.categoria_id
            for c in cuotas:
                if c.transaccion is not None:
                    c.transaccion.categoria_id = transaccion.categoria_id

        if "subcategoria_id" in campos_validos:
            if padre is not None:
                padre.subcategoria_id = transaccion.subcategoria_id
            for c in cuotas:
                if c.transaccion is not None:
                    c.transaccion.subcategoria_id = transaccion.subcategoria_id

        if "presupuesto_id" in campos_validos:
            # También sus reintegros: restan en el mismo presupuesto que la compra.
            espejos = db.execute(
                select(Transaccion).where(Transaccion.reintegro_de_id == grupo.transaccion_padre_id)
            ).scalars().all()
            for tx in (padre, *(c.transaccion for c in cuotas), *espejos):
                if tx is not None:
                    tx.presupuesto_id = transaccion.presupuesto_id
                    tx.excluir_presupuestos = transaccion.excluir_presupuestos

        db.flush()
        return

    # Compra en varias cuotas: solo si se editó el padre; si se editó una hija, cambia solo ella.
    if not transaccion.es_padre_cuotas:
        return

    if "descripcion" in campos_validos:
        desc_clean = (transaccion.descripcion or "").strip()
        grupo.descripcion = desc_clean
        transaccion.descripcion = desc_clean
        for c in cuotas:
            if c.transaccion is not None:
                c.transaccion.descripcion = _descripcion_hija(
                    desc_clean,
                    c.numero_cuota,
                    grupo.cantidad_cuotas,
                    c.transaccion.descripcion,
                )

    if "categoria_id" in campos_validos or "subcategoria_id" in campos_validos:
        for c in cuotas:
            if not c.pagada and c.transaccion is not None:
                if "categoria_id" in campos_validos:
                    c.transaccion.categoria_id = transaccion.categoria_id
                if "subcategoria_id" in campos_validos:
                    c.transaccion.subcategoria_id = transaccion.subcategoria_id

    if "presupuesto_id" in campos_validos:
        for c in cuotas:
            if not c.pagada and c.transaccion is not None:
                c.transaccion.presupuesto_id = transaccion.presupuesto_id
                c.transaccion.excluir_presupuestos = transaccion.excluir_presupuestos

    db.flush()


def _cambiar_presupuesto(db: Session, compra: Transaccion, data: GrupoCuotasUpdate) -> None:
    """El presupuesto elegido para la compra, con las mismas reglas que al editar el movimiento."""
    from app.services.transaccion_service import _validar_y_normalizar_presupuesto

    compra.presupuesto_id, compra.excluir_presupuestos = _validar_y_normalizar_presupuesto(
        db, compra.usuario_id, compra.tipo, data.presupuesto_id, data.excluir_presupuestos
    )
    for espejo in espejos_que_siguen(db, compra):
        espejo.presupuesto_id = compra.presupuesto_id
        espejo.excluir_presupuestos = compra.excluir_presupuestos
    igualar_compra_y_cuotas(db, compra, {"presupuesto_id"})


def actualizar_grupo(
    db: Session,
    grupo: GrupoCuotas,
    data: GrupoCuotasUpdate,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> GrupoCuotas:
    from fastapi import HTTPException
    from sqlalchemy import select
    from app.models.billetera import Billetera
    from app.models.tarjeta_credito import TarjetaCredito

    hoy = hoy_argentina()
    usuario_id = grupo.usuario_id

    if corregir_monto_de_grupo_borrado(db, grupo, data):
        data = data.model_copy(update={"monto_total_nuevo": None})

    if (
        data.monto_total_nuevo is not None
        or data.tarjeta_id is not None
        or data.billetera_id is not None
        or data.fecha_referencia is not None
    ):
        frenar_cuotas_de_grupo(db, grupo, eliminar=False)

    # Marcar pagadas las cuotas cuya hija ya movió el saldo
    _marcar_pagadas_las_aplicadas(db, grupo)

    # VG2: sin tarjeta, cambiar la cuenta no toca fechas ni montos de las cuotas que faltan.
    # VD: sin tarjeta también se cambia la fecha de la próxima cuota; con tarjeta, no.
    from app.services import cuotas_sin_tarjeta_service as cst
    if not cst.es_grupo_sin_tarjeta(grupo):
        cst.frenar_fecha_con_tarjeta(data)
    elif cst.editar_cuenta(db, grupo, data):
        data = data.model_copy(update={"billetera_id": None})

    cambia_tarjeta_o_fecha = (
        data.tarjeta_id is not None or
        data.billetera_id is not None or
        data.fecha_referencia is not None
    )

    if cambia_tarjeta_o_fecha:
        cuotas_pagadas = [c for c in grupo.cuotas if c.pagada]
        n_pagadas = len(cuotas_pagadas)

        if n_pagadas == grupo.cantidad_cuotas:
            raise HTTPException(
                status_code=400,
                detail="Esta compra ya está completamente pagada, no se puede editar tarjeta ni fecha."
            )

        # Validar tarjeta si fue provista
        tarjeta = None
        if data.tarjeta_id is not None:
            tarjeta = db.execute(
                select(TarjetaCredito).where(
                    TarjetaCredito.id == data.tarjeta_id,
                    TarjetaCredito.usuario_id == usuario_id
                )
            ).scalar_one_or_none()
            if not tarjeta:
                raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
        elif grupo.tarjeta_id:
            tarjeta = db.execute(
                select(TarjetaCredito).where(
                    TarjetaCredito.id == grupo.tarjeta_id,
                    TarjetaCredito.usuario_id == usuario_id
                )
            ).scalar_one_or_none()

        # Validar billetera si fue provista
        billetera_final_id = None
        if data.billetera_id is not None:
            billetera = db.execute(
                select(Billetera).where(
                    Billetera.id == data.billetera_id,
                    Billetera.usuario_id == usuario_id
                )
            ).scalar_one_or_none()
            if not billetera:
                raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
            if tarjeta is not None and billetera.id != tarjeta.billetera_id:
                raise HTTPException(status_code=400, detail="La billetera no coincide con la tarjeta seleccionada.")
            billetera_final_id = billetera.id
        else:
            if tarjeta is not None:
                billetera_final_id = tarjeta.billetera_id
            elif grupo.transaccion_padre:
                billetera_final_id = grupo.transaccion_padre.billetera_id

        # Validar monto_total_nuevo antes de mutaciones si vino junto
        if data.monto_total_nuevo is not None:
            total_ya_pagado = sum(monto_efectivo_cuota(c) for c in cuotas_pagadas)
            if data.monto_total_nuevo - total_ya_pagado <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="El monto nuevo tiene que ser más que lo que ya pagaste."
                )

        # Sin fecha nueva, el día de la compra no cambia. Con cuotas ya pagas, las que faltan
        # siguen desde el próximo vencimiento.
        padre = grupo.transaccion_padre
        if data.fecha_referencia is not None:
            fecha_ref = data.fecha_referencia
        elif tarjeta is not None and n_pagadas == 0 and padre is not None:
            fecha_ref = padre.fecha
        else:
            fecha_ref = hoy

        # Calcular fecha del próximo vencimiento
        if tarjeta is not None:
            from app.services import calendario_tarjeta_service
            if n_pagadas > 0:
                proximo_venc = calendario_tarjeta_service.vencimiento_proximo(tarjeta, fecha_ref)
            else:
                _, proximo_venc = calendario_tarjeta_service.resumen_de_compra(tarjeta, fecha_ref)
        else:
            proximo_venc = fecha_ref + relativedelta(months=1)

        # Borrar cuotas pendientes y sus transacciones hijas usando la función local
        cuotas_pendientes = [c for c in list(grupo.cuotas) if not c.pagada]
        for c in cuotas_pendientes:
            _eliminar_cuota_pendiente(db, c)
        db.flush()
        db.expire(grupo, ["cuotas"])

        # Actualizar grupo y transaccion_padre
        if tarjeta is not None:
            grupo.tarjeta_id = tarjeta.id
        elif data.tarjeta_id is not None:
            grupo.tarjeta_id = None

        if grupo.transaccion_padre:
            if tarjeta is not None:
                grupo.transaccion_padre.tarjeta_id = tarjeta.id
            elif data.tarjeta_id is not None:
                grupo.transaccion_padre.tarjeta_id = None

            if billetera_final_id is not None:
                grupo.transaccion_padre.billetera_id = billetera_final_id

            if data.fecha_referencia is not None:
                grupo.transaccion_padre.fecha = data.fecha_referencia
        db.flush()

        # Regenerar cuotas desde n_pagadas + 1 hasta cantidad_cuotas
        monto_cuota = (grupo.total_financiado / grupo.cantidad_cuotas) if grupo.cantidad_cuotas else Decimal("0.00")
        crear_cuotas(
            db=db,
            transaccion_padre=grupo.transaccion_padre,
            grupo=grupo,
            cantidad_cuotas=grupo.cantidad_cuotas,
            primer_vencimiento=proximo_venc,
            monto_cuota=monto_cuota,
            usuario_id=str(usuario_id),
            cuota_inicial=n_pagadas + 1,
            desde_cuota=n_pagadas + 1
        )
        db.flush()
        db.expire(grupo, ["cuotas"])

    if data.descripcion is not None:
        desc_clean = data.descripcion.strip()
        grupo.descripcion = desc_clean
        if grupo.transaccion_padre:
            grupo.transaccion_padre.descripcion = desc_clean

        for c in grupo.cuotas:
            tx_hija = c.transaccion
            if tx_hija:
                tx_hija.descripcion = _descripcion_hija(
                    desc_clean,
                    c.numero_cuota,
                    grupo.cantidad_cuotas,
                    tx_hija.descripcion,
                )

    if data.categoria_id is not None:
        if grupo.transaccion_padre:
            compra = grupo.transaccion_padre
            antes = (compra.categoria_id, compra.subcategoria_id)
            compra.categoria_id = data.categoria_id
            compra.subcategoria_id = data.subcategoria_id
            llevar_categoria_a_reintegros(db, compra, antes)

        for c in grupo.cuotas:
            if (grupo.cantidad_cuotas == 1 or not c.pagada) and c.transaccion:
                c.transaccion.categoria_id = data.categoria_id
                c.transaccion.subcategoria_id = data.subcategoria_id

    if grupo.transaccion_padre and {"presupuesto_id", "excluir_presupuestos"} & data.model_fields_set:
        _cambiar_presupuesto(db, grupo.transaccion_padre, data)

    if "precio_contado" in data.model_fields_set:
        grupo.precio_contado = data.precio_contado

    if data.monto_total_nuevo is not None:
        pagadas = [c for c in grupo.cuotas if c.pagada]
        pendientes = [c for c in grupo.cuotas if not c.pagada]

        total_ya_pagado = sum(monto_efectivo_cuota(c) for c in pagadas)
        monto_pendiente = data.monto_total_nuevo - total_ya_pagado

        if monto_pendiente <= 0:
            raise HTTPException(
                status_code=400,
                detail="El monto nuevo tiene que ser más que lo que ya pagaste."
            )

        cantidad_pendientes = len(pendientes)
        if cantidad_pendientes == 0:
            raise HTTPException(
                status_code=400,
                detail="Ya pagaste todas las cuotas. No hay nada que ajustar."
            )

        nuevo_monto_base = round(monto_pendiente / cantidad_pendientes, 2)
        total_con_base = nuevo_monto_base * cantidad_pendientes
        diferencia = monto_pendiente - total_con_base

        pendientes_ordenadas = sorted(pendientes, key=lambda c: c.numero_cuota)

        for idx, c in enumerate(pendientes_ordenadas):
            is_last = (idx == len(pendientes_ordenadas) - 1)
            monto_actual_cuota = nuevo_monto_base + diferencia if is_last else nuevo_monto_base

            old_monto = monto_efectivo_cuota(c)
            c.monto_proyectado = monto_actual_cuota

            tx_hija = c.transaccion
            if tx_hija:
                from app.services import transaccion_service
                if transaccion_service._afecta_saldo(tx_hija) and tx_hija.saldo_aplicado:
                    billetera = db.get(Billetera, tx_hija.billetera_id)
                    if billetera:
                        delta = monto_actual_cuota - old_monto
                        impacto = delta if tx_hija.tipo == TipoTransaccion.INGRESO else -delta
                        aplicar_impacto_saldo(billetera, impacto, tx_hija.fecha)

                tx_hija.monto = monto_actual_cuota

        grupo.monto_total = data.monto_total_nuevo
        grupo.total_financiado = data.monto_total_nuevo
        if grupo.transaccion_padre:
            grupo.transaccion_padre.monto = data.monto_total_nuevo

    if commit:
        db.commit()
        db.expire_all()
        db.refresh(grupo)
    else:
        db.flush()
    return grupo


def adelantar_grupo(
    db: Session,
    grupo_id: any,
    usuario_id: any,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> GrupoCuotas:
    """
    Adelanta las cuotas restantes de una compra con tarjeta al resumen destino
    (el primero que todavía no cerró).
    Toda cuota no pagada con fecha_vencimiento posterior al vencimiento destino pasa
    a ese vencimiento, y su transacción hija también.
    No cambia ningún monto, no se crea ninguna transacción y no se mueve ningún saldo.
    """
    from fastapi import HTTPException
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload, joinedload
    from app.models.grupo_cuotas import GrupoCuotas, EstadoGrupoCuotas
    from app.models.tarjeta_credito import TarjetaCredito
    from app.models.transaccion import Transaccion
    from app.services import calendario_tarjeta_service
    from app.utils.fecha import hoy_argentina

    bloquear_tarjeta_de_compra_en_cuotas(db, usuario_id, grupo_id)

    # 1. Buscar el grupo por grupo_id y usuario_id
    grupo = db.execute(
        select(GrupoCuotas)
        .options(
            selectinload(GrupoCuotas.cuotas).joinedload(Cuota.transaccion),
            joinedload(GrupoCuotas.tarjeta)
        )
        .where(GrupoCuotas.id == grupo_id, GrupoCuotas.usuario_id == usuario_id)
    ).scalar_one_or_none()

    if not grupo:
        raise HTTPException(status_code=404, detail="No se encontró esa compra en cuotas.")

    # 2. Solo para grupos con tarjeta_id y estado activo
    if not grupo.tarjeta_id:
        raise HTTPException(status_code=400, detail="Esta opción es solo para compras con tarjeta.")

    if grupo.estado != EstadoGrupoCuotas.ACTIVO:
        raise HTTPException(status_code=400, detail="Esa compra en cuotas no está activa.")

    tarjeta = grupo.tarjeta or db.get(TarjetaCredito, grupo.tarjeta_id)
    if not tarjeta:
        raise HTTPException(status_code=400, detail="Esta opción es solo para compras con tarjeta.")

    # 3. Resumen destino = calendario_tarjeta_service.resumen_de_compra(tarjeta, hoy_argentina())
    hoy = hoy_argentina()
    _, vencimiento_destino = calendario_tarjeta_service.resumen_de_compra(tarjeta, hoy)

    # 4. Toda cuota no pagada con fecha_vencimiento posterior al vencimiento destino
    cuotas_a_mover = [
        c for c in grupo.cuotas
        if not c.pagada and c.fecha_vencimiento > vencimiento_destino
    ]

    # 5. Si no hay ninguna cuota para mover: 400 "No hay cuotas para adelantar."
    if not cuotas_a_mover:
        raise HTTPException(status_code=400, detail="No hay cuotas para adelantar.")

    for cuota in cuotas_a_mover:
        cuota.fecha_vencimiento = vencimiento_destino
        tx_hija = cuota.transaccion or (db.get(Transaccion, cuota.transaccion_id) if cuota.transaccion_id else None)
        if tx_hija:
            tx_hija.fecha = vencimiento_destino

    db.flush()
    if es_grupo_de_division(db, grupo):
        realinear_pares(db, grupo.transaccion_padre)

    if commit:
        db.commit()
        db.refresh(grupo)
    else:
        db.flush()

    return grupo


