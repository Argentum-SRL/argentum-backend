"""
Servicio oficial de historial unificado de movimientos financieros de Argentum.
Ubicación: app/services/historial_service.py

Integra en una única lista cronológica con etiquetas determinísticas y totales de control:
1. Transacciones visibles (modo general o por billetera).
2. Transferencias internas entre cuentas.
3. Rendimientos de cuentas remuneradas e inversiones.
4. Ajustes de saldo manuales/de auditoría.
5. Saldo inicial de billetera (modo billetera).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID

from sqlalchemy import Date, String, and_, cast, func, not_, or_, select
from sqlalchemy.orm import Session, joinedload

logger = logging.getLogger(__name__)

from app.models.ajuste_saldo import AjusteSaldo
from app.models.billetera import Billetera
from app.models.categoria import Categoria
from app.models.contenedor import Contenedor
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.meta import Meta
from app.models.movimiento_meta import MovimientoMeta
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.transaccion import (
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.schemas.movimiento import (
    MovimientoItem,
    MovimientosResponse,
    TotalesMoneda,
)
from app.schemas.transaccion import TransaccionRead
from app.services.historial_presentacion import (
    ContextoTitulos,
    titulo_base,
    titulo_movimiento,
    iconos_movimiento,
)
from app.services.definiciones_service import (
    Naturaleza,
    cargar_contexto,
    con_perdones,
    cond_compra_en_espera,
    cond_estado_de_la_compra,
    es_espejo,
    es_parte_de_ingreso,
    estado_de_la_compra,
    etiqueta_movimiento,
    fecha_compra_un_pago,
    naturaleza,
    visible_en_historial,
)
from app.services.pesificacion_service import TIPO_ESTIMADO
from app.services.saldo_billetera_service import (
    fecha_punto_partida,
    movimiento_anterior_al_saldo,
)
from app.services.espejos_reintegro_service import precargar_espejos_reintegro
from app.services.transaccion_service import (
    _normalizar_texto_busqueda,
)
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

# Constantes de etiquetas para movimientos no transaccionales
ETIQUETA_TRANSFERENCIA = ("Transferencia", "nada", "Entre tus cuentas: no es gasto ni ingreso")
ETIQUETA_RENDIMIENTO = ("Rendimiento", "nada", "No suma a tus ingresos")
ETIQUETA_AJUSTE_SALDO = ("Ajuste de saldo", "nada", "Corrección del saldo: no es gasto ni ingreso")
ETIQUETA_SALDO_INICIAL = ("Saldo inicial", "nada", "Con lo que arranca el historial de esta billetera")


def _norm_dt(dt: Optional[datetime]) -> datetime:
    """Normaliza un datetime a UTC y timezone-aware para ordenamientos seguros."""
    if dt is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _nombres_visibles(filas) -> Dict[UUID, str]:
    """Nombre visible de cada cuenta (D-1) a partir de filas (cuenta, nombre de su billetera)."""
    from app.services.contenedores_service import nombre_visible

    cantidad: Dict[UUID, int] = {}
    for b, _ in filas:
        cantidad[b.contenedor_id] = cantidad.get(b.contenedor_id, 0) + 1
    return {
        b.id: nombre_visible(b.nombre, nombre_c, cantidad[b.contenedor_id])
        for b, nombre_c in filas
    }


def listar_movimientos(
    db: Session,
    usuario_id: UUID,
    modo: str = "general",
    billetera_id: Optional[UUID] = None,
    billetera_ids: Optional[List[UUID]] = None,
    tipo: Optional[TipoTransaccion | str] = None,
    fecha_desde: Optional[date] = None,
    fecha_hasta: Optional[date] = None,
    categoria_id: Optional[UUID] = None,
    categoria_ids: Optional[List[UUID]] = None,
    subcategoria_id: Optional[UUID] = None,
    moneda: Optional[str] = None,
    estado_verificacion: Optional[str] = None,
    busqueda: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    hoy: Optional[date] = None,
) -> MovimientosResponse:
    """
    Obtiene la lista de movimientos unificada para el usuario según el modo y filtros solicitados.
    """
    ref_hoy = hoy or hoy_argentina()
    ctx = cargar_contexto(db, usuario_id, hoy=ref_hoy)

    # 1. Billeteras del usuario para resolución rápida de nombres y monedas
    # (con el nombre de su billetera visible, para el nombre visible sin más consultas)
    filas_billeteras = db.execute(
        select(Billetera, Contenedor.nombre)
        .outerjoin(Contenedor, Billetera.contenedor_id == Contenedor.id)
        .where(Billetera.usuario_id == usuario_id)
    ).all()
    billeteras = [b for b, _ in filas_billeteras]
    billeteras_map: Dict[UUID, Billetera] = {b.id: b for b in billeteras}
    nombres_visibles = _nombres_visibles(filas_billeteras)

    # Billetera específica si estamos en modo billetera
    billetera_actual: Optional[Billetera] = billeteras_map.get(billetera_id) if billetera_id else None

    # Mapeo de padres de cuotas para títulos y reintegros de cuotas hijas
    padres_tx = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == usuario_id,
            Transaccion.es_padre_cuotas.is_(True),
        )
    ).scalars().all()
    padres_desc_map: Dict[UUID, str] = {
        p.grupo_cuotas_id: p.descripcion
        for p in padres_tx
        if p.grupo_cuotas_id is not None
    }

    fechas_compra: Dict[UUID, date] = {
        p.grupo_cuotas_id: p.fecha
        for p in padres_tx
        if p.grupo_cuotas_id is not None
    }

    # Mapeo de número de cuota, cantidad total y cuotas en dólares con tarjeta
    cuotas_info_rows = db.execute(
        select(
            Cuota.transaccion_id,
            Cuota.numero_cuota,
            GrupoCuotas.cantidad_cuotas,
            GrupoCuotas.moneda,
            GrupoCuotas.tarjeta_id,
        )
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .where(GrupoCuotas.usuario_id == usuario_id)
    ).all()
    cuotas_info_map: Dict[UUID, tuple[int, int]] = {
        r[0]: (r[1], r[2]) for r in cuotas_info_rows
    }
    cuotas_grupo_usd_tarjeta: set[UUID] = {
        r[0]
        for r in cuotas_info_rows
        if r[4] is not None and r[3] == Moneda.USD
    }

    # Mapeo de metas para nombres de metas
    metas_rows = db.execute(
        select(MovimientoMeta.id, Meta.nombre)
        .join(Meta, MovimientoMeta.meta_id == Meta.id)
        .where(Meta.usuario_id == usuario_id)
    ).all()
    nombres_metas: Dict[UUID, str] = {
        r[0]: r[1] for r in metas_rows if r[0] is not None
    }

    # Mapeo de compras para títulos base de espejos
    reintegro_de_ids_sq = select(Transaccion.reintegro_de_id).where(
        Transaccion.usuario_id == usuario_id,
        Transaccion.reintegro_de_id.is_not(None),
    )
    compras_rows = db.execute(
        select(Transaccion)
        .options(
            joinedload(Transaccion.categoria),
            joinedload(Transaccion.subcategoria),
        )
        .where(
            Transaccion.usuario_id == usuario_id,
            Transaccion.id.in_(reintegro_de_ids_sq),
        )
    ).scalars().all()
    titulos_base_compras: Dict[UUID, str] = {}
    for c in compras_rows:
        sub_nom = c.subcategoria.nombre if c.subcategoria else None
        cat_nom = c.categoria.nombre if c.categoria else None
        titulos_base_compras[c.id] = titulo_base(c.descripcion, sub_nom, cat_nom)

    # Mapeo de tarjetas para títulos de pagos de resumen y percepciones
    tarjetas_rows = db.execute(
        select(TarjetaCredito.id, TarjetaCredito.nombre)
        .where(TarjetaCredito.usuario_id == usuario_id)
    ).all()
    nombres_tarjetas: Dict[UUID, str] = {
        r[0]: r[1] for r in tarjetas_rows if r[0] is not None
    }

    ctx_titulos = ContextoTitulos(
        nombres_metas=nombres_metas,
        titulos_base_compras=titulos_base_compras,
        padres_desc_map=padres_desc_map,
        cuotas_info=cuotas_info_map,
        nombres_tarjetas=nombres_tarjetas,
    )

    # Reglas de activación de filtros exclusivos de transacciones
    solo_transacciones = bool(
        tipo is not None
        or categoria_id is not None
        or (categoria_ids is not None and len(categoria_ids) > 0)
        or subcategoria_id is not None
        or estado_verificacion is not None
    )
    busqueda_activa = bool(busqueda and busqueda.strip())
    term = f"%{busqueda.strip().lower()}%" if busqueda_activa else None

    # Lista intermedia para acumular todos los movimientos antes de orden y paginado
    raw_movimientos: List[dict] = []

    # ==========================================================================
    # A. TRANSACCIONES
    # ==========================================================================
    tx_conds = [Transaccion.usuario_id == usuario_id]

    if modo == "billetera":
        if billetera_id is not None:
            tx_conds.append(Transaccion.billetera_id == billetera_id)
        tx_conds.append(
            or_(
                Transaccion.metodo_pago != MetodoPago.CREDITO,
                Transaccion.metodo_pago.is_(None),
            )
        )
        tx_conds.append(Transaccion.es_padre_cuotas.is_(False))
        # V7: la cuota de una compra sin tarjeta sale de la cuenta, así que se ve en su lista
        tx_conds.append(
            or_(Transaccion.es_cuota_hija.is_(False), Transaccion.tarjeta_id.is_(None))
        )
    else:
        # Modo general
        if billetera_id is not None:
            tx_conds.append(Transaccion.billetera_id == billetera_id)
        if billetera_ids:
            tx_conds.append(Transaccion.billetera_id.in_(billetera_ids))

    en_rango = []
    if fecha_desde is not None:
        en_rango.append(Transaccion.fecha >= fecha_desde)
    if fecha_hasta is not None:
        en_rango.append(Transaccion.fecha <= fecha_hasta)
    if en_rango and modo == "general":
        # La compra con tarjeta en un pago que todavía no cuenta se busca por el día de la compra
        tx_conds.append(
            or_(
                and_(*en_rango, not_(cond_compra_en_espera(usuario_id, ref_hoy))),
                cond_compra_en_espera(usuario_id, ref_hoy, fecha_desde, fecha_hasta),
            )
        )
    elif en_rango:
        tx_conds.extend(en_rango)
    if tipo is not None:
        t_val = tipo.value if hasattr(tipo, "value") else str(tipo)
        tx_conds.append(Transaccion.tipo == t_val)
    if categoria_id is not None:
        tx_conds.append(Transaccion.categoria_id == categoria_id)
    if categoria_ids:
        tx_conds.append(Transaccion.categoria_id.in_(categoria_ids))
    if subcategoria_id is not None:
        tx_conds.append(Transaccion.subcategoria_id == subcategoria_id)
    if moneda is not None:
        m_val = moneda.value if hasattr(moneda, "value") else str(moneda)
        tx_conds.append(Transaccion.moneda == m_val)
    if estado_verificacion is not None:
        e_val = estado_verificacion.value if hasattr(estado_verificacion, "value") else str(estado_verificacion)
        tx_conds.append(cond_estado_de_la_compra(usuario_id, e_val))

    if busqueda_activa and busqueda:
        term = _normalizar_texto_busqueda(busqueda.strip())
        patron = f"%{term}%"
        # Búsqueda por descripción, categoría, subcategoría, nombre de la billetera y metodo_pago
        # Además se conserva la búsqueda por la descripción del padre para las hijas
        grupos_coincidentes_sq = (
            select(Transaccion.grupo_cuotas_id).where(
                Transaccion.usuario_id == usuario_id,
                Transaccion.es_padre_cuotas.is_(True),
                func.translate(func.lower(Transaccion.descripcion), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
            )
        )
        tx_conds.append(
            or_(
                func.translate(func.lower(Transaccion.descripcion), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                func.translate(func.lower(Categoria.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                func.translate(func.lower(Subcategoria.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                func.translate(func.lower(Billetera.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                func.translate(func.lower(cast(Transaccion.metodo_pago, String)), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                and_(
                    Transaccion.es_cuota_hija.is_(True),
                    Transaccion.grupo_cuotas_id.in_(grupos_coincidentes_sq),
                ),
            )
        )

    stmt_tx = (
        select(Transaccion)
        .options(
            joinedload(Transaccion.categoria),
            joinedload(Transaccion.subcategoria),
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .outerjoin(Billetera, Transaccion.billetera_id == Billetera.id)
        .where(and_(*tx_conds))
    )
    tx_list = db.execute(stmt_tx).scalars().all()
    precargar_espejos_reintegro(
        db, usuario_id, list(tx_list) + list(padres_tx), todos_usuario=True
    )
    padres_reintegro_map: Dict[UUID, dict] = {
        p.grupo_cuotas_id: p.reintegro
        for p in padres_tx
        if p.grupo_cuotas_id is not None and p.reintegro is not None
    }

    if modo == "general":
        # 7.1 T4b: el cierre de un perdón no se ve (lo perdonado sí)
        ctx = con_perdones(db, ctx, tx_list)
    for tx in tx_list:
        if modo == "general" and not visible_en_historial(tx, ctx):
            continue

        etiqueta, cuenta_como, aclaracion = etiqueta_movimiento(tx, ctx)

        es_espejo_tx = es_espejo(tx)

        # Compra con tarjeta en un pago: hasta que cuenta se ve el día de la compra, sin sumar
        # ("Cuenta el 10/01"); cuando cuenta se ve ese día ("Compra del 24/12"). Siempre una fila.
        fecha_mov = tx.fecha
        cuenta_el = None
        fecha_compra = None
        dia_compra = fecha_compra_un_pago(tx, ctx, fechas_compra) if modo == "general" else None
        if dia_compra is not None and dia_compra <= ref_hoy and dia_compra != tx.fecha:
            fecha_compra = dia_compra
            if tx.fecha > ref_hoy:
                fecha_mov = dia_compra
                cuenta_el = tx.fecha
                if etiqueta == "Programado":
                    etiqueta = "Compra con tarjeta" if tx.tipo == TipoTransaccion.EGRESO else "Devolución"
                if etiqueta != "Por confirmar":
                    aclaracion = f"Cuenta el {tx.fecha.day}/{tx.fecha:%m}"

        monto_dolares = None
        if (
            naturaleza(tx) is Naturaleza.CUOTA_HIJA
            and tx.id in cuotas_grupo_usd_tarjeta
            and tx.moneda == Moneda.ARS
            and tx.moneda_original == Moneda.USD
            and tx.monto_original is not None
        ):
            monto_dolares = abs(Decimal(str(tx.monto_original)))
            usd_fmt = formatear_monto(monto_dolares, Moneda.USD)
            nota_pesos = f"{usd_fmt} pagados con pesos"
            if tx.tipo_dolar_usado == TIPO_ESTIMADO:
                nota_pesos += " (estimado)"
            aclaracion = f"{aclaracion} · {nota_pesos}" if aclaracion else nota_pesos

        # Descripción y cuota texto
        cuota_texto = None
        descripcion = tx.descripcion or "Transacción"
        c_info_tx = cuotas_info_map.get(tx.id) if naturaleza(tx) is Naturaleza.CUOTA_HIJA else None
        if naturaleza(tx) is Naturaleza.CUOTA_HIJA and not es_espejo_tx:
            if c_info_tx:
                n, m = c_info_tx
                p_desc = padres_desc_map.get(tx.grupo_cuotas_id) if tx.grupo_cuotas_id else None
                if m <= 1:
                    cuota_texto = None
                    if p_desc and p_desc.strip():
                        descripcion = p_desc.strip()
                    elif descripcion.strip().lower() == "cuota 1/1":
                        sub_nom = tx.subcategoria.nombre if tx.subcategoria else None
                        cat_nom = tx.categoria.nombre if tx.categoria else None
                        descripcion = sub_nom or cat_nom or "Compra"
                else:
                    cuota_texto = f"{n}/{m}"
                    base_desc = p_desc or tx.descripcion or "Compra"
                    descripcion = f"{base_desc} {cuota_texto}"
            else:
                cuota_texto = None

        monto_dec = abs(Decimal(str(tx.monto)))
        moneda_str = tx.moneda.value if hasattr(tx.moneda, "value") else str(tx.moneda)
        tipo_str = tx.tipo.value if hasattr(tx.tipo, "value") else str(tx.tipo)
        if es_espejo_tx:
            # Un espejo devuelve plata de un gasto; la parte de un ingreso de un grupo la resta.
            sentido = "sale" if es_parte_de_ingreso(tx) else "entra"
        else:
            sentido = "entra" if tipo_str == "ingreso" else "sale"

        b_obj = billeteras_map.get(tx.billetera_id)
        b_nom = nombres_visibles[b_obj.id] if b_obj else None

        # Evaluación de impacto en saldo
        if modo == "general":
            est_val = estado_de_la_compra(tx, ctx)
        else:
            est_val = (
                tx.estado_verificacion.value
                if hasattr(tx.estado_verificacion, "value")
                else (str(tx.estado_verificacion) if tx.estado_verificacion is not None else None)
            )
        aplicado = (est_val != "pendiente") and (tx.fecha <= ref_hoy)
        es_credito = (tx.metodo_pago == MetodoPago.CREDITO or str(tx.metodo_pago).lower() == "credito")
        ant = movimiento_anterior_al_saldo(b_obj, tx.fecha, tx.metodo_pago) if b_obj else False
        cuenta_en_saldo = aplicado and not es_credito and not ant

        reintegro_info = None
        if not es_espejo_tx:
            if getattr(tx, "reintegro", None):
                reintegro_info = tx.reintegro
            elif (
                c_info_tx is not None
                and c_info_tx[1] <= 1
                and tx.grupo_cuotas_id is not None
            ):
                reintegro_info = padres_reintegro_map.get(tx.grupo_cuotas_id)

        raw_movimientos.append({
            "id": f"transaccion:{tx.id}",
            "clase": "transaccion",
            "fecha": fecha_mov,
            "monto_dolares": monto_dolares,
            "cuenta_el": cuenta_el,
            "fecha_compra": fecha_compra,
            "fecha_creacion": tx.fecha_creacion,
            "descripcion": descripcion,
            "monto": monto_dec,
            "moneda": moneda_str,
            "sentido": sentido,
            "etiqueta": etiqueta,
            "cuenta_como": cuenta_como,
            "aclaracion": aclaracion,
            "aplicado": aplicado,
            "cuenta_en_saldo": cuenta_en_saldo,
            "saldo_despues": None,
            "cuota_texto": cuota_texto,
            "grupo_cuotas_id": tx.grupo_cuotas_id,
            "billetera_id": tx.billetera_id,
            "billetera_nombre": b_nom,
            "billetera_destino_nombre": None,
            "monto_destino": None,
            "moneda_destino": None,
            "transaccion": None,
            "reintegro": reintegro_info,
            "reintegro_de_id": tx.reintegro_de_id,
            "es_reintegro_standalone": es_espejo_tx,
            "prioridad_saldo_inicial": 1,
            "entity": tx,
        })

    # ==========================================================================
    # B. TRANSFERENCIAS INTERNAS
    # ==========================================================================
    if not solo_transacciones:
        tr_conds = [TransferenciaInterna.usuario_id == usuario_id]

        if fecha_desde is not None:
            tr_conds.append(TransferenciaInterna.fecha >= fecha_desde)
        if fecha_hasta is not None:
            tr_conds.append(TransferenciaInterna.fecha <= fecha_hasta)

        if modo == "billetera" and billetera_id is not None:
            tr_conds.append(
                or_(
                    TransferenciaInterna.billetera_origen_id == billetera_id,
                    TransferenciaInterna.billetera_destino_id == billetera_id,
                )
            )
        elif modo == "general":
            if billetera_id is not None:
                tr_conds.append(
                    or_(
                        TransferenciaInterna.billetera_origen_id == billetera_id,
                        TransferenciaInterna.billetera_destino_id == billetera_id,
                    )
                )
            elif billetera_ids:
                tr_conds.append(
                    or_(
                        TransferenciaInterna.billetera_origen_id.in_(billetera_ids),
                        TransferenciaInterna.billetera_destino_id.in_(billetera_ids),
                    )
                )

        if moneda is not None:
            m_val = moneda.value if hasattr(moneda, "value") else str(moneda)
            tr_conds.append(
                or_(
                    TransferenciaInterna.moneda_origen == m_val,
                    TransferenciaInterna.moneda_destino == m_val,
                    TransferenciaInterna.moneda == m_val,
                )
            )

        if busqueda_activa and busqueda:
            term = _normalizar_texto_busqueda(busqueda.strip())
            patron = f"%{term}%"
            b_orig = Billetera.__table__.alias("b_orig")
            b_dest = Billetera.__table__.alias("b_dest")
            stmt_tr = (
                select(TransferenciaInterna)
                .join(b_orig, TransferenciaInterna.billetera_origen_id == b_orig.c.id)
                .join(b_dest, TransferenciaInterna.billetera_destino_id == b_dest.c.id)
                .where(
                    and_(*tr_conds),
                    or_(
                        func.translate(func.lower(TransferenciaInterna.notas), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                        func.translate(func.lower(b_orig.c.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                        func.translate(func.lower(b_dest.c.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                    ),
                )
            )
        else:
            stmt_tr = select(TransferenciaInterna).where(and_(*tr_conds))

        tr_list = db.execute(stmt_tr).scalars().all()

        for tr in tr_list:
            orig = billeteras_map.get(tr.billetera_origen_id)
            dest = billeteras_map.get(tr.billetera_destino_id)
            orig_nombre = nombres_visibles[orig.id] if orig else "Origen"
            dest_nombre = nombres_visibles[dest.id] if dest else "Destino"

            m_orig = tr.monto_origen if tr.monto_origen is not None else tr.monto
            m_dest = tr.monto_destino if tr.monto_destino is not None else tr.monto
            mon_orig = (
                tr.moneda_origen.value
                if hasattr(tr.moneda_origen, "value")
                else (str(tr.moneda_origen) if tr.moneda_origen else (tr.moneda.value if hasattr(tr.moneda, "value") else str(tr.moneda)))
            )
            mon_dest = (
                tr.moneda_destino.value
                if hasattr(tr.moneda_destino, "value")
                else (str(tr.moneda_destino) if tr.moneda_destino else mon_orig)
            )

            etiqueta, cuenta_como, aclaracion = ETIQUETA_TRANSFERENCIA
            aplicado = tr.fecha <= ref_hoy

            if modo == "general":
                ant = movimiento_anterior_al_saldo(orig, tr.fecha, None) if orig else False
                cuenta_en_saldo = aplicado and not ant
                raw_movimientos.append({
                    "id": f"transferencia:{tr.id}",
                    "clase": "transferencia",
                    "fecha": tr.fecha,
                    "fecha_creacion": tr.fecha_creacion,
                    "descripcion": f"{orig_nombre} → {dest_nombre}",
                    "monto": abs(Decimal(str(m_orig))),
                    "moneda": mon_orig,
                    "sentido": "neutro",
                    "etiqueta": etiqueta,
                    "cuenta_como": cuenta_como,
                    "aclaracion": aclaracion,
                    "aplicado": aplicado,
                    "cuenta_en_saldo": cuenta_en_saldo,
                    "saldo_despues": None,
                    "cuota_texto": None,
                    "grupo_cuotas_id": None,
                    "billetera_id": tr.billetera_origen_id,
                    "billetera_nombre": orig_nombre,
                    "billetera_destino_nombre": dest_nombre,
                    "monto_destino": abs(Decimal(str(m_dest))),
                    "moneda_destino": mon_dest,
                    "transaccion": None,
                    "prioridad_saldo_inicial": 1,
                    "entity": tr,
                })
            else:
                # Modo billetera: si es origen sale, si es destino entra
                es_saliente = tr.billetera_origen_id == billetera_id
                desc_tr = f"A {dest_nombre}" if es_saliente else f"De {orig_nombre}"
                monto_tr = m_orig if es_saliente else m_dest
                moneda_tr = mon_orig if es_saliente else mon_dest
                sentido_tr = "sale" if es_saliente else "entra"
                ant = movimiento_anterior_al_saldo(billetera_actual, tr.fecha, None) if billetera_actual else False
                cuenta_en_saldo = aplicado and not ant

                raw_movimientos.append({
                    "id": f"transferencia:{tr.id}",
                    "clase": "transferencia",
                    "fecha": tr.fecha,
                    "fecha_creacion": tr.fecha_creacion,
                    "descripcion": desc_tr,
                    "monto": abs(Decimal(str(monto_tr))),
                    "moneda": moneda_tr,
                    "sentido": sentido_tr,
                    "etiqueta": etiqueta,
                    "cuenta_como": cuenta_como,
                    "aclaracion": aclaracion,
                    "aplicado": aplicado,
                    "cuenta_en_saldo": cuenta_en_saldo,
                    "saldo_despues": None,
                    "cuota_texto": None,
                    "grupo_cuotas_id": None,
                    "billetera_id": tr.billetera_origen_id if es_saliente else tr.billetera_destino_id,
                    "billetera_nombre": orig_nombre if es_saliente else dest_nombre,
                    "billetera_destino_nombre": dest_nombre if es_saliente else None,
                    "monto_destino": abs(Decimal(str(m_dest))) if es_saliente else None,
                    "moneda_destino": mon_dest if es_saliente else None,
                    "transaccion": None,
                    "prioridad_saldo_inicial": 1,
                    "entity": tr,
                    "es_saliente": es_saliente,
                })

    # ==========================================================================
    # C. RENDIMIENTOS (rendimientos_billetera)
    # ==========================================================================
    if not solo_transacciones and not busqueda_activa:
        rend_conds = [Billetera.usuario_id == usuario_id]
        if db.bind and db.bind.dialect.name == "sqlite":
            if fecha_desde is not None:
                rend_conds.append(func.date(RendimientoBilletera.fecha) >= str(fecha_desde))
            if fecha_hasta is not None:
                rend_conds.append(func.date(RendimientoBilletera.fecha) <= str(fecha_hasta))
        else:
            if fecha_desde is not None:
                rend_conds.append(cast(RendimientoBilletera.fecha, Date) >= fecha_desde)
            if fecha_hasta is not None:
                rend_conds.append(cast(RendimientoBilletera.fecha, Date) <= fecha_hasta)
        if billetera_id is not None:
            rend_conds.append(RendimientoBilletera.billetera_id == billetera_id)
        elif billetera_ids:
            rend_conds.append(RendimientoBilletera.billetera_id.in_(billetera_ids))
        if moneda is not None:
            m_val = moneda.value if hasattr(moneda, "value") else str(moneda)
            rend_conds.append(Billetera.moneda == m_val)

        stmt_rend = (
            select(RendimientoBilletera)
            .join(Billetera, RendimientoBilletera.billetera_id == Billetera.id)
            .where(and_(*rend_conds))
        )
        rend_list = db.execute(stmt_rend).scalars().all()

        for r in rend_list:
            b_obj = billeteras_map.get(r.billetera_id)
            b_nom = nombres_visibles[b_obj.id] if b_obj else None
            mon_b = (
                b_obj.moneda.value
                if (b_obj and hasattr(b_obj.moneda, "value"))
                else (str(b_obj.moneda) if b_obj else "ARS")
            )
            r_fecha_date = r.fecha.date() if isinstance(r.fecha, datetime) else r.fecha
            etiqueta, cuenta_como, aclaracion = ETIQUETA_RENDIMIENTO
            aplicado = r_fecha_date <= ref_hoy
            ant = movimiento_anterior_al_saldo(b_obj, r_fecha_date, None) if b_obj else False
            cuenta_en_saldo = aplicado and not ant

            raw_movimientos.append({
                "id": f"rendimiento:{r.id}",
                "clase": "rendimiento",
                "fecha": r_fecha_date,
                "fecha_creacion": r.fecha_creacion or r.fecha,
                "descripcion": "Rendimiento",
                "monto": abs(Decimal(str(r.monto))),
                "moneda": mon_b,
                "sentido": "entra",
                "etiqueta": etiqueta,
                "cuenta_como": cuenta_como,
                "aclaracion": aclaracion,
                "aplicado": aplicado,
                "cuenta_en_saldo": cuenta_en_saldo,
                "saldo_despues": None,
                "cuota_texto": None,
                "grupo_cuotas_id": None,
                "billetera_id": r.billetera_id,
                "billetera_nombre": b_nom,
                "billetera_destino_nombre": None,
                "monto_destino": None,
                "moneda_destino": None,
                "transaccion": None,
                "prioridad_saldo_inicial": 1,
                "entity": r,
            })

    # ==========================================================================
    # D. AJUSTES DE SALDO (ajustes_saldo)
    # ==========================================================================
    if not solo_transacciones and not busqueda_activa:
        aj_conds = [Billetera.usuario_id == usuario_id]
        if fecha_desde is not None:
            aj_conds.append(AjusteSaldo.fecha >= fecha_desde)
        if fecha_hasta is not None:
            aj_conds.append(AjusteSaldo.fecha <= fecha_hasta)
        if billetera_id is not None:
            aj_conds.append(AjusteSaldo.billetera_id == billetera_id)
        elif billetera_ids:
            aj_conds.append(AjusteSaldo.billetera_id.in_(billetera_ids))
        if moneda is not None:
            m_val = moneda.value if hasattr(moneda, "value") else str(moneda)
            aj_conds.append(Billetera.moneda == m_val)

        stmt_aj = (
            select(AjusteSaldo)
            .join(Billetera, AjusteSaldo.billetera_id == Billetera.id)
            .where(and_(*aj_conds))
        )
        aj_list = db.execute(stmt_aj).scalars().all()

        for aj in aj_list:
            b_obj = billeteras_map.get(aj.billetera_id)
            b_nom = nombres_visibles[b_obj.id] if b_obj else None
            mon_b = (
                b_obj.moneda.value
                if (b_obj and hasattr(b_obj.moneda, "value"))
                else (str(b_obj.moneda) if b_obj else "ARS")
            )
            etiqueta, cuenta_como, aclaracion = ETIQUETA_AJUSTE_SALDO
            sentido = "entra" if aj.monto >= 0 else "sale"
            aplicado = aj.fecha <= ref_hoy
            cuenta_en_saldo = aplicado

            raw_movimientos.append({
                "id": f"ajuste:{aj.id}",
                "clase": "ajuste",
                "fecha": aj.fecha,
                "fecha_creacion": aj.fecha_creacion,
                "descripcion": "Ajuste de saldo",
                "monto": abs(Decimal(str(aj.monto))),
                "moneda": mon_b,
                "sentido": sentido,
                "etiqueta": etiqueta,
                "cuenta_como": cuenta_como,
                "aclaracion": aclaracion,
                "aplicado": aplicado,
                "cuenta_en_saldo": cuenta_en_saldo,
                "saldo_despues": None,
                "cuota_texto": None,
                "grupo_cuotas_id": None,
                "billetera_id": aj.billetera_id,
                "billetera_nombre": b_nom,
                "billetera_destino_nombre": None,
                "monto_destino": None,
                "moneda_destino": None,
                "transaccion": None,
                "prioridad_saldo_inicial": 1,
                "entity": aj,
            })

    # ==========================================================================
    # E. SALDO INICIAL (Solo modo billetera)
    # ==========================================================================
    if modo == "billetera" and billetera_actual and not solo_transacciones and not busqueda_activa:
        f_pp = fecha_punto_partida(billetera_actual)
        if f_pp is not None:
            fc_arg = f_pp
            fechas_movs_saldo = [
                m["fecha"] for m in raw_movimientos if m.get("aplicado")
            ]
            if fechas_movs_saldo:
                fecha_saldo_inicial = min(fc_arg, min(fechas_movs_saldo))
            else:
                fecha_saldo_inicial = fc_arg

            cumple_desde = fecha_desde is None or fecha_saldo_inicial >= fecha_desde
            cumple_hasta = fecha_hasta is None or fecha_saldo_inicial <= fecha_hasta
            mon_b = (
                billetera_actual.moneda.value
                if hasattr(billetera_actual.moneda, "value")
                else str(billetera_actual.moneda)
            )
            cumple_moneda = moneda is None or mon_b == (moneda.value if hasattr(moneda, "value") else str(moneda))

            if cumple_desde and cumple_hasta and cumple_moneda:
                saldo_ini_dec = billetera_actual.saldo_inicial or Decimal("0.00")
                raw_movimientos.append({
                    "id": f"saldo_inicial:{billetera_actual.id}",
                    "clase": "saldo_inicial",
                    "fecha": fecha_saldo_inicial,
                    "fecha_creacion": datetime.min.replace(tzinfo=timezone.utc),
                    "descripcion": "Saldo inicial",
                    "monto": abs(saldo_ini_dec),
                    "moneda": mon_b,
                    "sentido": "entra" if saldo_ini_dec >= 0 else "sale",
                    "etiqueta": ETIQUETA_SALDO_INICIAL[0],
                    "cuenta_como": ETIQUETA_SALDO_INICIAL[1],
                    "aclaracion": ETIQUETA_SALDO_INICIAL[2],
                    "aplicado": True,
                    "cuenta_en_saldo": True,
                    "saldo_despues": saldo_ini_dec,
                    "cuota_texto": None,
                    "grupo_cuotas_id": None,
                    "billetera_id": billetera_actual.id,
                    "billetera_nombre": nombres_visibles[billetera_actual.id],
                    "billetera_destino_nombre": None,
                    "monto_destino": None,
                    "moneda_destino": None,
                    "transaccion": None,
                    "prioridad_saldo_inicial": 0,
                    "entity": None,
                })

    # ==========================================================================
    # F. CÁLCULO DE SALDO_DESPUES (Solo modo billetera)
    # ==========================================================================
    if modo == "billetera" and billetera_actual:
        # Orden ascendente: Saldo inicial primero, luego fecha asc y fecha_creacion asc
        raw_movimientos.sort(
            key=lambda item: (
                item["prioridad_saldo_inicial"],
                item["fecha"],
                _norm_dt(item["fecha_creacion"]),
            )
        )

        running_saldo = Decimal("0.00")
        for m in raw_movimientos:
            clase = m["clase"]
            if clase == "saldo_inicial":
                running_saldo = billetera_actual.saldo_inicial or Decimal("0.00")
                m["saldo_despues"] = running_saldo
                m["cuenta_en_saldo"] = True
            elif clase == "transaccion":
                if m["aplicado"]:
                    if m["sentido"] == "entra":
                        running_saldo += m["monto"]
                    else:
                        running_saldo -= m["monto"]
                    m["saldo_despues"] = running_saldo
                else:
                    m["saldo_despues"] = None
            elif clase == "transferencia":
                if m["aplicado"]:
                    if m.get("es_saliente", False):
                        running_saldo -= m["monto"]
                    else:
                        running_saldo += m["monto"]
                    m["saldo_despues"] = running_saldo
                else:
                    m["saldo_despues"] = None
            elif clase == "rendimiento":
                if m["aplicado"]:
                    running_saldo += m["monto"]
                    m["saldo_despues"] = running_saldo
                else:
                    m["saldo_despues"] = None
            elif clase == "ajuste":
                if m["aplicado"]:
                    aj_monto = m["entity"].monto
                    running_saldo += Decimal(str(aj_monto))
                    m["saldo_despues"] = running_saldo
                else:
                    m["saldo_despues"] = None

    # ==========================================================================
    # G. ORDEN FINAL DE PANTALLA (Descendente por fecha y fecha_creacion)
    if modo == "billetera":
        raw_movimientos.sort(
            key=lambda item: (
                item["prioridad_saldo_inicial"],
                item["fecha"],
                _norm_dt(item["fecha_creacion"]),
            ),
            reverse=True,
        )
    else:
        raw_movimientos.sort(
            key=lambda item: (
                item["fecha"],
                _norm_dt(item["fecha_creacion"]),
            ),
            reverse=True,
        )

    # ==========================================================================
    # H. TOTALES GENERALES
    # ==========================================================================
    totales_dict: Dict[str, TotalesMoneda] = {
        "ARS": TotalesMoneda(gastos=Decimal("0.00"), ingresos=Decimal("0.00"), balance=Decimal("0.00")),
        "USD": TotalesMoneda(gastos=Decimal("0.00"), ingresos=Decimal("0.00"), balance=Decimal("0.00")),
    }

    for m in raw_movimientos:
        mon = m["moneda"]
        if mon not in totales_dict:
            totales_dict[mon] = TotalesMoneda(gastos=Decimal("0.00"), ingresos=Decimal("0.00"), balance=Decimal("0.00"))

        if m["cuenta_como"] == "gasto":
            if m.get("es_reintegro_standalone"):
                totales_dict[mon].gastos -= m["monto"]
            else:
                totales_dict[mon].gastos += m["monto"]
        elif m["cuenta_como"] == "ingreso":
            if m.get("es_reintegro_standalone"):
                totales_dict[mon].ingresos -= m["monto"]
            else:
                totales_dict[mon].ingresos += m["monto"]

    from app.services.metas_balance import linea_metas

    for tot in totales_dict.values():
        tot.balance = tot.ingresos - tot.gastos

    for mon, tot in totales_dict.items():
        neto_metas = Decimal("0.00")
        for m in raw_movimientos:
            if m["moneda"] == mon and m["fecha"] <= ref_hoy and m.get("clase") == "transaccion":
                ent = m.get("entity")
                nat_ent = naturaleza(ent) if ent is not None else None
                if nat_ent is Naturaleza.APORTE_META:
                    neto_metas += m["monto"]
                elif nat_ent is Naturaleza.RETIRO_META:
                    neto_metas -= m["monto"]
        tot.linea_metas = linea_metas(tot.balance, neto_metas, mon)

    # ==========================================================================
    # I. SEPARACIÓN DE PASADOS Y PRÓXIMOS (L-3)
    # ==========================================================================
    pasados = [m for m in raw_movimientos if m["fecha"] <= ref_hoy]
    futuros = [m for m in raw_movimientos if m["fecha"] > ref_hoy]

    total_items = len(pasados)
    paged_raw = pasados[skip : skip + limit]
    hay_mas = (skip + limit) < total_items

    proximos_total = len(futuros)
    if skip == 0:
        futuros_ordenados = sorted(
            futuros,
            key=lambda item: (
                item["fecha"],
                _norm_dt(item["fecha_creacion"]),
            ),
        )
        proximos_raw = futuros_ordenados[:50]
    else:
        proximos_raw = []

    for m in paged_raw + proximos_raw:
        if m["clase"] == "transaccion":
            m["titulo"] = titulo_movimiento(m["entity"], ctx_titulos)
            m["iconos"] = iconos_movimiento(m["entity"], m["etiqueta"])
        else:
            m["titulo"] = (
                "Transferencia"
                if m["clase"] == "transferencia"
                else m["descripcion"]
            )
            m["iconos"] = []

    def _convertir_a_movimiento_item(m_item: dict) -> MovimientoItem:
        tx_read = None
        if m_item["clase"] == "transaccion" and m_item.get("entity") is not None:
            try:
                tx_read = TransaccionRead.model_validate(m_item["entity"])
            except Exception:
                logger.warning("No se pudo validar la entidad de transacción al listar movimientos", exc_info=True)
                tx_read = None

        return MovimientoItem(
            id=m_item["id"],
            clase=m_item["clase"],
            fecha=m_item["fecha"],
            descripcion=m_item["descripcion"],
            monto=m_item["monto"],
            moneda=m_item["moneda"],
            sentido=m_item["sentido"],
            etiqueta=m_item["etiqueta"],
            cuenta_como=m_item["cuenta_como"],
            aclaracion=m_item["aclaracion"],
            cuenta_en_saldo=m_item["cuenta_en_saldo"],
            saldo_despues=m_item["saldo_despues"],
            cuota_texto=m_item["cuota_texto"],
            grupo_cuotas_id=m_item["grupo_cuotas_id"],
            billetera_id=m_item["billetera_id"],
            billetera_nombre=m_item["billetera_nombre"],
            billetera_destino_nombre=m_item["billetera_destino_nombre"],
            monto_destino=m_item["monto_destino"],
            moneda_destino=m_item["moneda_destino"],
            transaccion=tx_read,
            reintegro=m_item.get("reintegro"),
            monto_dolares=m_item.get("monto_dolares"),
            cuenta_el=m_item.get("cuenta_el"),
            fecha_compra=m_item.get("fecha_compra"),
            titulo=m_item.get("titulo", m_item["descripcion"]),
            iconos=m_item.get("iconos", []),
        )

    items = [_convertir_a_movimiento_item(m) for m in paged_raw]
    proximos = [_convertir_a_movimiento_item(m) for m in proximos_raw]

    return MovimientosResponse(
        items=items,
        hay_mas=hay_mas,
        total_items=total_items,
        totales=totales_dict,
        proximos=proximos,
        proximos_total=proximos_total,
    )
