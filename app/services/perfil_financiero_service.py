# -*- coding: utf-8 -*-
"""
app/services/perfil_financiero_service.py — Cálculo al vuelo del perfil financiero.

Solo lectura: sin tablas propias, sin commit y sin flush.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.billetera import Billetera, EstadoBilletera
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.meta import Meta
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services.analisis_resumen_service import obtener_resumen_analisis
from app.services.contrato_numero_service import cobertura_usuario
from app.services.cotizacion_reciente import cotizacion_oficial_reciente
from app.services.dashboard_service import fin_para_lo_que_viene, get_ciclo_fechas
from app.services.definiciones_service import (
    condicion_ingreso,
    es_billetera_de_inversion,
)
from app.services.dolar_service import obtener_cotizaciones_por_fechas
from app.services.frescura_service import calcular_frescura
from app.services.gasto_filas import indices_ipc
from app.services.ingreso_habitual_service import (
    es_movimiento_aguinaldo,
    obtener_ingreso_habitual,
)
from app.services.liquidez_cuentas import clase_liquidez, entrada_plazo_fijo
from app.services.metas_cuentas_service import aportado_fuera
from app.services.perfil_financiero_textos import (
    CERO,
    armar,
    calcular_cuotas,
    es_meta_imprevistos,
    fila_bancas,
    fila_cuotas,
    fila_inflacion,
    fila_sobra,
    mediana,
    mes_de_ciclo,
)
from app.services.permitirse_dolares import datos_dolares
from app.services.permitirse_rubros import medianas_recortables
from app.utils.cuotas import monto_efectivo_cuota
from app.utils.fecha import hoy_argentina


def _moneda_str(valor: Any) -> str:
    if hasattr(valor, "value"):
        return str(valor.value).upper()
    return str(valor or "ARS").upper()


def _convertir_stock(
    monto: Decimal,
    mon_origen: str,
    mon_destino: str,
    compra: Decimal | None,
    venta: Decimal | None,
) -> Decimal | None:
    if mon_origen == mon_destino:
        return monto
    if monto == CERO:
        return CERO
    if mon_destino == "ARS":
        return None if compra is None else monto * compra
    return None if venta is None else monto / venta


def _convertir_cuota(
    monto: Decimal,
    mon_origen: str,
    mon_destino: str,
    venta: Decimal | None,
) -> Decimal | None:
    if mon_origen == mon_destino:
        return monto
    if monto == CERO:
        return CERO
    if venta is None:
        return None
    if mon_destino == "ARS":
        return monto * venta
    return monto / venta


def _fmt_num_valor(val: Decimal | None) -> str:
    if val is None:
        return "null"
    return f"{val:.2f}"


def _recolectar_bancas(
    db: Session,
    usuario: Usuario,
    hoy_ref: date,
    moneda: str,
    compra_hoy: Decimal | None,
    venta_hoy: Decimal | None,
    gastos_serie: list[Decimal],
    cobertura: int | None,
    datos_viejos: bool,
) -> tuple[dict | None, dict[str, Decimal | None]]:
    info: dict[str, Decimal | None] = {
        "plata": None,
        "metas_imprevistos": None,
        "invertido": None,
        "gasto_tipico": None,
        "recorte": None,
    }
    if not gastos_serie:
        return None, info

    billeteras = db.execute(
        select(Billetera).where(
            Billetera.usuario_id == usuario.id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
    ).scalars().all()

    plata_cuentas = CERO
    invertido = CERO
    al_instante_inv = CERO
    plazos_fijos = CERO
    entradas: list[tuple[int, Decimal]] = []
    for b in billeteras:
        clase = clase_liquidez(b)
        mon_b = _moneda_str(b.moneda)
        if clase == "plazo_fijo":
            dias, monto_pf = entrada_plazo_fijo(b, hoy_ref)
            conv_pf = _convertir_stock(
                monto_pf, mon_b, moneda, compra_hoy, venta_hoy
            )
            if conv_pf is None:
                return None, info
            plazos_fijos += conv_pf
            if dias == 0:
                plata_cuentas += conv_pf
            else:
                entradas.append((dias, conv_pf))
            continue

        saldo = Decimal(str(b.saldo_actual or 0))
        conv = _convertir_stock(saldo, mon_b, moneda, compra_hoy, venta_hoy)
        if conv is None:
            return None, info
        if clase == "al_instante":
            plata_cuentas += conv
            if es_billetera_de_inversion(b):
                al_instante_inv += conv
        else:
            invertido += conv

    metas = db.execute(
        select(Meta).where(Meta.usuario_id == usuario.id)
    ).scalars().all()
    metas_imp = [m for m in metas if es_meta_imprevistos(m.nombre)]
    tiene_meta_imp = bool(metas_imp)
    total_metas_imp = CERO
    for meta in metas_imp:
        # Solo suma lo aportado fuera de cuentas para no contar dos veces.
        conv_m = _convertir_stock(
            aportado_fuera(meta.monto_actual or 0, meta.aportes_en_cuentas),
            _moneda_str(meta.moneda),
            moneda,
            compra_hoy,
            venta_hoy,
        )
        if conv_m is None:
            return None, info
        total_metas_imp += conv_m

    gasto_tipico = mediana(gastos_serie)
    recorte_ars = sum(medianas_recortables(db, usuario, hoy_ref).values(), CERO)
    if moneda == "USD":
        recorte = recorte_ars / venta_hoy if venta_hoy is not None else CERO
    else:
        recorte = recorte_ars

    info["plata"] = plata_cuentas
    info["metas_imprevistos"] = total_metas_imp
    info["invertido"] = invertido
    info["gasto_tipico"] = gasto_tipico
    info["recorte"] = recorte

    fila = fila_bancas(
        plata_cuentas=plata_cuentas,
        metas_imprevistos=total_metas_imp,
        invertido=invertido,
        gasto_tipico=gasto_tipico,
        recorte=recorte,
        cobertura=cobertura,
        moneda=moneda,
        tiene_meta_imprevistos=tiene_meta_imp,
        datos_viejos=datos_viejos,
        entradas=tuple(entradas),
        al_instante_inv=al_instante_inv,
        plazos_fijos=plazos_fijos,
    )
    return fila, info


def _recolectar_cuotas(
    db: Session,
    usuario: Usuario,
    hoy_ref: date,
    moneda: str,
    compra_hoy: Decimal | None,
    venta_hoy: Decimal | None,
    cant_ciclos_datos: int,
) -> tuple[dict | None, Decimal | None, Decimal | None]:
    grupos = db.execute(
        select(GrupoCuotas)
        .options(
            selectinload(GrupoCuotas.cuotas),
            selectinload(GrupoCuotas.transaccion_padre),
        )
        .where(
            GrupoCuotas.usuario_id == usuario.id,
            GrupoCuotas.cantidad_cuotas > 1,
            GrupoCuotas.estado == EstadoGrupoCuotas.ACTIVO,
        )
    ).scalars().all()

    planes: list[dict] = []
    for g in grupos:
        tp = g.transaccion_padre
        if tp is not None and tp.suscripcion_id is not None:
            continue
        mon_g = _moneda_str(g.moneda)
        cuotas_conv: list[tuple[date, Decimal]] = []
        for c in g.cuotas:
            monto_c = monto_efectivo_cuota(c)
            conv_c = _convertir_cuota(monto_c, mon_g, moneda, venta_hoy)
            if conv_c is None:
                return None, None, None
            cuotas_conv.append((c.fecha_vencimiento, conv_c))
        planes.append({
            "nombre": g.descripcion,
            "cuotas": cuotas_conv,
        })

    ciclos_futuros: list[tuple[date, date]] = []
    ini_c, _ = get_ciclo_fechas(usuario, hoy_ref)
    fin_c = fin_para_lo_que_viene(usuario, hoy_ref)
    ciclos_futuros.append((ini_c, fin_c))
    for _ in range(36):
        ini_c, fin_c = get_ciclo_fechas(usuario, fin_c + timedelta(days=1))
        ciclos_futuros.append((ini_c, fin_c))

    hay_planes, por_mes, baja = calcular_cuotas(planes, ciclos_futuros)

    hab_ars = obtener_ingreso_habitual(db, usuario, hoy=hoy_ref, moneda="ARS")
    hab_usd = obtener_ingreso_habitual(db, usuario, hoy=hoy_ref, moneda="USD")
    m_ars = Decimal(str(hab_ars.monto)) if hab_ars.monto is not None else None
    m_usd = Decimal(str(hab_usd.monto)) if hab_usd.monto is not None else None

    ingreso_ref: Decimal | None = None
    if m_ars is not None or m_usd is not None:
        acum = CERO
        valido = True
        if m_ars is not None:
            conv_a = _convertir_stock(m_ars, "ARS", moneda, compra_hoy, venta_hoy)
            if conv_a is None:
                valido = False
            else:
                acum += conv_a
        if m_usd is not None and valido:
            conv_u = _convertir_stock(m_usd, "USD", moneda, compra_hoy, venta_hoy)
            if conv_u is None:
                valido = False
            else:
                acum += conv_u
        if valido:
            ingreso_ref = acum

    if not hay_planes and cant_ciclos_datos < 1:
        return None, por_mes, ingreso_ref

    fila = fila_cuotas(hay_planes, por_mes, ingreso_ref, baja, moneda, hoy_ref)
    return fila, por_mes, ingreso_ref


def _recolectar_inflacion(
    db: Session,
    usuario: Usuario,
    hoy_ref: date,
    compra_hoy: Decimal | None,
) -> dict | None:
    ini_act, _ = get_ciclo_fechas(usuario, hoy_ref)
    ciclos_inf: list[tuple[date, date]] = []
    puntero = ini_act - timedelta(days=1)
    for _ in range(15):
        c_ini, c_fin = get_ciclo_fechas(usuario, puntero)
        ciclos_inf.append((c_ini, c_fin))
        puntero = c_ini - timedelta(days=1)

    desde_inf = ciclos_inf[-1][0]
    hasta_inf = ciclos_inf[0][1]
    cond_ing = condicion_ingreso(
        usuario.id, desde=desde_inf, hasta=hasta_inf, moneda=None, hoy=hoy_ref
    )
    txs_raw = db.execute(
        select(Transaccion)
        .options(joinedload(Transaccion.subcategoria))
        .where(cond_ing)
    ).scalars().all()
    txs = [tx for tx in txs_raw if not es_movimiento_aguinaldo(tx)]

    fechas_usd = {tx.fecha for tx in txs if _moneda_str(tx.moneda) == "USD"}
    cots_usd = (
        obtener_cotizaciones_por_fechas(db, "oficial", fechas_usd)
        if fechas_usd
        else {}
    )

    ingresos_inf: list[Decimal | None] = []
    meses_inf: list[str] = []
    for c_ini, c_fin in ciclos_inf:
        meses_inf.append(mes_de_ciclo(c_ini, c_fin))
        txs_c = [tx for tx in txs if c_ini <= tx.fecha <= c_fin]
        if not txs_c:
            ingresos_inf.append(None)
            continue
        suma_c = CERO
        for tx in txs_c:
            monto_tx = Decimal(str(tx.monto))
            if _moneda_str(tx.moneda) == "USD":
                cot = cots_usd.get(tx.fecha)
                tasa = (
                    Decimal(str(cot.compra))
                    if cot is not None and cot.compra is not None and cot.compra > 0
                    else compra_hoy
                )
                if tasa is None:
                    return None
                suma_c += monto_tx * tasa
            else:
                suma_c += monto_tx
        ingresos_inf.append(suma_c)

    ipc = indices_ipc(db)
    return fila_inflacion(ingresos_inf, meses_inf, ipc, hoy_ref)


def tarjeta_perfil(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
) -> dict[str, Any]:
    """Calcula en el momento y en solo lectura la tarjeta de perfil financiero."""
    hoy_ref = hoy or hoy_argentina()

    principal_str = _moneda_str(usuario.moneda_principal)
    if principal_str == "USD":
        modo = "dolares"
    elif datos_dolares(db, usuario, hoy_ref).usa:
        modo = "mixto"
    else:
        modo = "pesos"
    moneda = "USD" if modo == "dolares" else "ARS"

    cot_hoy = cotizacion_oficial_reciente(db, hoy_ref)
    compra_hoy = (
        Decimal(str(cot_hoy.compra))
        if cot_hoy is not None and cot_hoy.compra is not None and cot_hoy.compra > 0
        else None
    )
    venta_hoy = (
        Decimal(str(cot_hoy.venta))
        if cot_hoy is not None and cot_hoy.venta is not None and cot_hoy.venta > 0
        else None
    )

    modo_analisis = (
        "solo_ars"
        if modo == "pesos"
        else ("consolidado_ars" if modo == "mixto" else "consolidado_usd")
    )
    res_analisis = obtener_resumen_analisis(
        db, usuario, moneda_modo=modo_analisis, cantidad_ciclos=7, hoy=hoy_ref
    )
    serie = res_analisis.get("serie_ciclos", [])
    terminados = [c for c in serie if not c.get("es_actual")][-6:]
    ciclos_datos = [c for c in terminados if not c.get("sin_datos")]
    balances = [
        Decimal(str(c["balance"])) for c in ciclos_datos if c.get("balance") is not None
    ]
    ingresos_serie = [
        Decimal(str(c["ingresos"])) for c in ciclos_datos if c.get("ingresos") is not None
    ]
    gastos_serie = [
        Decimal(str(c["gastos"])) for c in ciclos_datos if c.get("gastos") is not None
    ]
    movs_sin_cot = int(res_analisis.get("movimientos_sin_cotizacion") or 0)

    cobertura = cobertura_usuario(db, usuario.id, hoy_ref)
    frescura = calcular_frescura(db, usuario.id, hoy_ref)
    datos_viejos = frescura.datos_viejos
    dias_sin_cargar = frescura.dias_sin_cargar

    sobra: dict | None = None
    if (
        movs_sin_cot == 0
        and len(ciclos_datos) >= 3
        and len(balances) == len(ciclos_datos)
        and len(ingresos_serie) == len(ciclos_datos)
    ):
        sobra = fila_sobra(balances, ingresos_serie, moneda, cobertura, datos_viejos)

    bancas, info_bancas = _recolectar_bancas(
        db,
        usuario,
        hoy_ref,
        moneda,
        compra_hoy,
        venta_hoy,
        gastos_serie,
        cobertura,
        datos_viejos,
    )

    cuotas, por_mes, ingreso_ref = _recolectar_cuotas(
        db, usuario, hoy_ref, moneda, compra_hoy, venta_hoy, len(ciclos_datos)
    )

    inflacion = _recolectar_inflacion(db, usuario, hoy_ref, compra_hoy)

    tarjeta = armar(
        sobra, bancas, cuotas, inflacion, moneda, datos_viejos, dias_sin_cargar
    )
    tarjeta["mostrar_modal_bienvenida"] = bool(
        tarjeta["mostrar"] and not bool(usuario.modal_bienvenida_financiera_visto)
    )
    tarjeta["valores"] = {
        "modo": modo,
        "ciclos_con_datos": str(len(ciclos_datos)),
        "plata": _fmt_num_valor(info_bancas["plata"]),
        "metas_imprevistos": _fmt_num_valor(info_bancas["metas_imprevistos"]),
        "invertido": _fmt_num_valor(info_bancas["invertido"]),
        "gasto_tipico": _fmt_num_valor(info_bancas["gasto_tipico"]),
        "recorte": _fmt_num_valor(info_bancas["recorte"]),
        "por_mes": _fmt_num_valor(por_mes),
        "ingreso_ref": _fmt_num_valor(ingreso_ref),
    }
    return tarjeta
