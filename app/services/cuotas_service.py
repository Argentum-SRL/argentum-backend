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
from app.services.definiciones_service import es_billetera_de_inversion
from app.services.saldo_billetera_service import aplicar_impacto_saldo
from app.services.textos_avisos_web import texto_billetera_sin_saldo
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto
from app.core.constants import IVA_INTERESES

logger = logging.getLogger(__name__)

_TEXTO_GRUPO_EDITAR = (
    "Este movimiento es de un grupo. El monto y la fecha se cambian en el grupo."
)
_TEXTO_GRUPO_ELIMINAR = "Este movimiento es de un grupo. Se elimina desde el grupo."
_TEXTO_GRUPO_BORRADO = "Este movimiento viene de un grupo borrado. Eliminalo y cargalo de nuevo."
_TEXTO_GRUPO_SALIDO = (
    "Este movimiento viene de un grupo del que saliste. Eliminalo y cargalo de nuevo."
)


def _es_grupo_de_division(db: Session, grupo: GrupoCuotas) -> bool:
    """True si la compra padre de este grupo de cuotas está marcada por un grupo de división."""
    from sqlalchemy import select

    if grupo.transaccion_padre_id is None:
        return False
    anot_id = db.execute(
        select(Transaccion.anotacion_division_id).where(
            Transaccion.id == grupo.transaccion_padre_id
        )
    ).scalar_one_or_none()
    return anot_id is not None


def _frenar_si_es_de_grupo(db: Session, grupo: GrupoCuotas, eliminar: bool) -> None:
    """Las cuotas de una compra de un grupo no se cambian sueltas, tampoco si el grupo se borró."""
    from fastapi import HTTPException
    if not _es_grupo_de_division(db, grupo):
        return
    from sqlalchemy import select
    from app.models.division import GRUPO_BORRADO, AnotacionDivision, GrupoDivision

    fila = db.execute(
        select(GrupoDivision.estado, AnotacionDivision.congelada)
        .join(AnotacionDivision, AnotacionDivision.grupo_id == GrupoDivision.id)
        .join(Transaccion, Transaccion.anotacion_division_id == AnotacionDivision.id)
        .where(Transaccion.id == grupo.transaccion_padre_id)
    ).first()
    estado, congelada = fila if fila is not None else (None, False)
    if congelada:
        raise HTTPException(status_code=400, detail=_TEXTO_GRUPO_SALIDO)
    if estado == GRUPO_BORRADO:
        raise HTTPException(status_code=400, detail=_TEXTO_GRUPO_BORRADO)
    if eliminar:
        raise HTTPException(status_code=400, detail=_TEXTO_GRUPO_ELIMINAR)
    raise HTTPException(status_code=400, detail=_TEXTO_GRUPO_EDITAR)


def _recordar_prepago(db: Session, compra: Transaccion, prepago: Transaccion) -> None:
    """
    Guarda en la anotación qué movimiento prepagó una compra creada por un grupo: mientras exista,
    esa compra no se vuelve a crear (contaría dos veces).
    """
    from app.models.division import AnotacionDivision

    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is not None and anot.transaccion_creada:
        anot.datos_pago = {**(anot.datos_pago or {}), "prepago_id": str(prepago.id)}


def realinear_pares(db: Session, compra: Transaccion | None) -> None:
    """
    Acomoda las fechas de los pares (espejo + prestado) de una compra en cuotas marcada al
    adelantar o prepagar: cada par toma la fecha de su cuota y, en el prepago, los de cuotas
    prepagadas pasan a hoy moviendo saldo (neto cero) y guardando esa fecha en datos_pago.
    """
    if (
        compra is None
        or compra.anotacion_division_id is None
        or compra.grupo_cuotas_id is None
    ):
        return

    from sqlalchemy import select
    from app.models.billetera import Billetera
    from app.models.deuda import ROL_PRESTADO
    from app.models.division import AnotacionDivision
    from app.models.grupo_cuotas import EstadoGrupoCuotas
    from app.services.saldo_billetera_service import bloquear_billeteras

    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    grupo = db.get(GrupoCuotas, compra.grupo_cuotas_id)
    if anot is None or grupo is None:
        return

    cuotas = list(
        db.scalars(
            select(Cuota).where(Cuota.grupo_id == grupo.id).order_by(Cuota.numero_cuota)
        ).all()
    )
    espejos = list(
        db.scalars(
            select(Transaccion)
            .where(
                Transaccion.anotacion_division_id == anot.id,
                Transaccion.reintegro_de_id == compra.id,
                Transaccion.tipo_espejo == "parte",
            )
            .order_by(Transaccion.fecha_creacion, Transaccion.id)
        ).all()
    )
    descuento_mas = set((anot.datos_pago or {}).get("descuento_de_mas") or ())
    prestados = [
        p
        for p in db.scalars(
            select(Transaccion)
            .where(
                Transaccion.anotacion_division_id == anot.id,
                Transaccion.rol_deuda == ROL_PRESTADO,
            )
            .order_by(Transaccion.fecha_creacion, Transaccion.id)
        ).all()
        if str(p.id) not in descuento_mas
    ]
    if not cuotas or len(espejos) != len(cuotas) or len(prestados) != len(cuotas):
        return

    hoy = hoy_argentina()
    datos_pago = dict(anot.datos_pago or {})
    fechas_prepago = dict(datos_pago.get("fechas_prepago") or {})
    es_prepago = grupo.estado == EstadoGrupoCuotas.COMPLETADO

    def _mover_fila(tx: Transaccion, nueva_fecha: date, es_gasto_fila: bool) -> None:
        debe_aplicar = nueva_fecha <= hoy
        if tx.fecha == nueva_fecha and tx.saldo_aplicado == debe_aplicar:
            return
        if es_gasto_fila and tx.saldo_aplicado:
            presupuesto_service.registrar_impacto_presupuesto(
                db, tx, revertir=True, commit=False
            )
        if tx.saldo_aplicado:
            bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
            b = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
            if b is not None:
                monto = Decimal(str(tx.monto))
                impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
                aplicar_impacto_saldo(b, -impacto, tx.fecha)
            tx.saldo_aplicado = False
        tx.fecha = nueva_fecha
        if debe_aplicar:
            bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
            b = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
            if b is not None:
                monto = Decimal(str(tx.monto))
                impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
                aplicar_impacto_saldo(b, impacto, tx.fecha)
            tx.saldo_aplicado = True
            if es_gasto_fila:
                presupuesto_service.registrar_impacto_presupuesto(
                    db, tx, revertir=False, commit=False
                )

    for cuota, espejo, prestado in zip(cuotas, espejos, prestados):
        tx_hija = cuota.transaccion
        fue_prepagada = es_prepago and (
            (tx_hija is not None and "(Prepagada)" in (tx_hija.descripcion or ""))
            or cuota.fecha_vencimiento > hoy
        )
        clave = str(cuota.numero_cuota)
        if fue_prepagada:
            nueva_fecha = hoy
            fechas_prepago[clave] = hoy.isoformat()
        elif clave in fechas_prepago:
            nueva_fecha = date.fromisoformat(fechas_prepago[clave])
        else:
            nueva_fecha = cuota.fecha_vencimiento
        _mover_fila(espejo, nueva_fecha, es_gasto_fila=True)
        _mover_fila(prestado, nueva_fecha, es_gasto_fila=False)

    if fechas_prepago:
        datos_pago["fechas_prepago"] = fechas_prepago
        anot.datos_pago = datos_pago
    db.flush()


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
            estado_verificacion=estado_hija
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

    # 1. Buscar el grupo por grupo_id y usuario_id — si no existe, raise HTTPException 404
    grupo = db.execute(
        select(GrupoCuotas).where(GrupoCuotas.id == grupo_id, GrupoCuotas.usuario_id == usuario_id)
    ).scalar_one_or_none()

    if not grupo:
        raise HTTPException(status_code=404, detail="No se encontró esa compra en cuotas.")

    _frenar_si_es_de_grupo(db, grupo, eliminar=True)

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
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA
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

    if _es_grupo_de_division(db, grupo):
        realinear_pares(db, grupo.transaccion_padre)
        _recordar_prepago(db, grupo.transaccion_padre, nueva_transaccion)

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

    _frenar_si_es_de_grupo(db, grupo, eliminar=True)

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

    if (
        data.monto_total_nuevo is not None
        or data.tarjeta_id is not None
        or data.billetera_id is not None
        or data.fecha_referencia is not None
    ):
        _frenar_si_es_de_grupo(db, grupo, eliminar=False)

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

        fecha_ref = data.fecha_referencia or hoy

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
            else:
                grupo.transaccion_padre.fecha = fecha_ref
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
                if desc_clean:
                    if " (Cuota" in tx_hija.descripcion:
                        parts = tx_hija.descripcion.split(" (Cuota")
                        suffix = f" (Cuota{parts[-1]}"
                        tx_hija.descripcion = f"{desc_clean}{suffix}"
                    else:
                        tx_hija.descripcion = f"{desc_clean} (Cuota {c.numero_cuota}/{grupo.cantidad_cuotas})"
                else:
                    tx_hija.descripcion = f"Cuota {c.numero_cuota}/{grupo.cantidad_cuotas}"

    if data.categoria_id is not None:
        if grupo.transaccion_padre:
            grupo.transaccion_padre.categoria_id = data.categoria_id
            grupo.transaccion_padre.subcategoria_id = data.subcategoria_id
            if grupo.transaccion_padre.anotacion_division_id is not None:
                espejos_grupo = db.execute(
                    select(Transaccion).where(
                        Transaccion.reintegro_de_id == grupo.transaccion_padre.id,
                        Transaccion.tipo_espejo == "parte",
                        Transaccion.anotacion_division_id.is_not(None),
                    )
                ).scalars().all()
                for esp in espejos_grupo:
                    presupuesto_service.registrar_impacto_presupuesto(
                        db, esp, revertir=True, commit=False
                    )
                    esp.categoria_id = data.categoria_id
                    esp.subcategoria_id = data.subcategoria_id
                    presupuesto_service.registrar_impacto_presupuesto(
                        db, esp, revertir=False, commit=False
                    )

        for c in grupo.cuotas:
            if not c.pagada and c.transaccion:
                c.transaccion.categoria_id = data.categoria_id
                c.transaccion.subcategoria_id = data.subcategoria_id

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
    if _es_grupo_de_division(db, grupo):
        realinear_pares(db, grupo.transaccion_padre)

    if commit:
        db.commit()
        db.refresh(grupo)
    else:
        db.flush()

    return grupo


