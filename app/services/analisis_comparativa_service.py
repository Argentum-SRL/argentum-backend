from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.models.categoria import Categoria
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services.analisis_ciclos_service import (
    aplicar_filtros_extra,
    convertir_movimiento,
    generar_ventana_ciclos,
    obtener_mapa_cotizaciones,
    sumar_periodo,
)
from app.services.analisis_inflacion_textos import (
    armar_bloque_inflacion,
    armar_pesos_de_hoy,
)
from app.services.definiciones_service import condicion_gasto, condicion_ingreso
from app.services.excel_estilos import mes_corto
from app.services.gasto_filas import indices_ipc
from app.services.perfil_financiero_textos import mes_de_ciclo, mes_txt
from app.utils.fecha import hoy_argentina


def _agrupar_ciclo(
    db: Session,
    usuario: Usuario,
    ciclo_meta: Dict[str, Any],
    ref_hoy: date,
    modo: str,
    billetera_id: Optional[UUID],
    tarjeta_id: Optional[UUID],
    naturaleza: Optional[str],
    solo_gastos: bool,
    ipc_hoy: Optional[Dict[str, Decimal]] = None,
) -> tuple[Decimal, Decimal, Dict[str, Dict[str, Any]]]:
    c_ini: date = ciclo_meta["fecha_inicio"]
    c_fin: date = min(ciclo_meta["fecha_fin"], ref_hoy)
    if c_ini > ref_hoy:
        return Decimal("0"), Decimal("0"), {}

    cond_g = aplicar_filtros_extra(
        condicion_gasto(usuario.id, desde=c_ini, hasta=c_fin, hoy=ref_hoy),
        billetera_id=billetera_id,
        tarjeta_id=tarjeta_id,
        naturaleza=naturaleza,
    )
    rows_cat = db.execute(
        select(
            Transaccion.fecha,
            Transaccion.moneda,
            Transaccion.categoria_id,
            Categoria.nombre.label("categoria_nombre"),
            func.coalesce(func.sum(Transaccion.monto), 0).label("total_monto"),
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .where(cond_g)
        .group_by(Transaccion.fecha, Transaccion.moneda, Transaccion.categoria_id, Categoria.nombre)
    ).all()

    fechas_g = {r[0] for r in rows_cat}
    cots_g = obtener_mapa_cotizaciones(db, modo, fechas_g)

    por_cat: Dict[str, Dict[str, Any]] = {}
    gasto_total = Decimal("0")
    for f_tx, mon_tx, cat_id, cnombre, total_m in rows_cat:
        m_code = mon_tx.value if hasattr(mon_tx, "value") else str(mon_tx)
        m_conv, _ = convertir_movimiento(
            Decimal(str(total_m or 0)),
            m_code,
            f_tx,
            modo,
            cots_g,
            ipc_hoy=ipc_hoy,
            ref_hoy=ref_hoy,
        )
        if m_conv is None:
            continue

        gasto_total += m_conv
        cid = str(cat_id) if cat_id else "sin-categoria"
        c_name = cnombre or "Otros"
        if cid not in por_cat:
            por_cat[cid] = {
                "categoria_id": str(cat_id) if cat_id else None,
                "categoria_nombre": c_name,
                "monto": Decimal("0"),
            }
        por_cat[cid]["monto"] += m_conv

    ingreso_total = Decimal("0")
    if not solo_gastos:
        cond_i_base = condicion_ingreso(usuario.id, desde=c_ini, hasta=c_fin, hoy=ref_hoy)
        cond_i = (
            and_(cond_i_base, Transaccion.billetera_id == billetera_id)
            if billetera_id
            else cond_i_base
        )
        rows_i = db.execute(
            select(
                Transaccion.fecha,
                Transaccion.moneda,
                func.coalesce(func.sum(Transaccion.monto), 0),
            )
            .where(cond_i)
            .group_by(Transaccion.fecha, Transaccion.moneda)
        ).all()

        fechas_i = {r[0] for r in rows_i}
        cots_i = obtener_mapa_cotizaciones(db, modo, fechas_i)
        for f_tx, mon_tx, total_m in rows_i:
            m_code = mon_tx.value if hasattr(mon_tx, "value") else str(mon_tx)
            m_conv, _ = convertir_movimiento(
                Decimal(str(total_m or 0)),
                m_code,
                f_tx,
                modo,
                cots_i,
                ipc_hoy=ipc_hoy,
                ref_hoy=ref_hoy,
            )
            if m_conv is not None:
                ingreso_total += m_conv

    return gasto_total, ingreso_total, por_cat


def _procesar_items_comparativa(
    cats_a: Dict[str, Dict[str, Any]],
    cats_b: Dict[str, Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    todas_claves = set(cats_a.keys()) | set(cats_b.keys())
    items_raw: List[Dict[str, Any]] = []
    max_monto_cat = Decimal("0")

    for cid in todas_claves:
        info_a = cats_a.get(cid)
        info_b = cats_b.get(cid)
        info_base = info_a or info_b or {}
        nombre = info_base.get("categoria_nombre", "Otros")
        cat_id_real = info_base.get("categoria_id", cid)
        ma = info_a["monto"] if info_a else Decimal("0")
        mb = info_b["monto"] if info_b else Decimal("0")

        if ma <= Decimal("0") and mb <= Decimal("0"):
            continue

        mayor = max(ma, mb)
        if mayor > max_monto_cat:
            max_monto_cat = mayor

        diff = ma - mb
        diff_pct: Optional[float] = None
        if mb > 0:
            diff_pct = round(float((diff / mb) * Decimal("100")), 1)

        if diff > Decimal("0.01"):
            tendencia = "subio"
        elif diff < Decimal("-0.01"):
            tendencia = "bajo"
        else:
            tendencia = "igual"

        items_raw.append({
            "categoria_id": cat_id_real,
            "categoria_nombre": nombre,
            "monto_a_dec": ma,
            "monto_b_dec": mb,
            "diff_dec": diff,
            "monto_a": round(float(ma), 2),
            "monto_b": round(float(mb), 2),
            "diferencia_monto": round(float(diff), 2),
            "diferencia_pct": diff_pct,
            "tendencia": tendencia,
        })

    items_raw.sort(key=lambda x: -max(x["monto_a_dec"], x["monto_b_dec"]))

    mayor_aumento: Optional[Dict[str, Any]] = None
    mayor_ahorro: Optional[Dict[str, Any]] = None

    aumentos = [x for x in items_raw if x["diff_dec"] > 0]
    if aumentos:
        top_up = max(aumentos, key=lambda x: x["diff_dec"])
        mayor_aumento = {
            "categoria_nombre": top_up["categoria_nombre"],
            "diferencia_monto": top_up["diferencia_monto"],
            "diferencia_pct": top_up["diferencia_pct"],
        }

    ahorros = [x for x in items_raw if x["diff_dec"] < 0]
    if ahorros:
        top_down = min(ahorros, key=lambda x: x["diff_dec"])
        mayor_ahorro = {
            "categoria_nombre": top_down["categoria_nombre"],
            "diferencia_monto": abs(top_down["diferencia_monto"]),
            "diferencia_pct": abs(top_down["diferencia_pct"]) if top_down["diferencia_pct"] is not None else None,
        }

    categorias_out: List[Dict[str, Any]] = []
    for it in items_raw:
        ancho_a = (
            round(float((it["monto_a_dec"] / max_monto_cat) * Decimal("100")), 1)
            if max_monto_cat > 0
            else 0.0
        )
        ancho_b = (
            round(float((it["monto_b_dec"] / max_monto_cat) * Decimal("100")), 1)
            if max_monto_cat > 0
            else 0.0
        )
        categorias_out.append({
            "categoria_id": it["categoria_id"],
            "categoria_nombre": it["categoria_nombre"],
            "monto_a": it["monto_a"],
            "monto_b": it["monto_b"],
            "diferencia_monto": it["diferencia_monto"],
            "diferencia_pct": it["diferencia_pct"],
            "tendencia": it["tendencia"],
            "ancho_a_pct": ancho_a,
            "ancho_b_pct": ancho_b,
        })

    return categorias_out, mayor_aumento, mayor_ahorro


def _calcular_inflacion_comparativa(
    db: Session,
    usuario: Usuario,
    ciclo_a: Dict[str, Any],
    ciclo_b: Dict[str, Any],
    ref_hoy: date,
    modo: str,
    moneda_visual: str,
    billetera_id: Optional[UUID],
    tarjeta_id: Optional[UUID],
    naturaleza: Optional[str],
    ipc: Dict[str, Decimal],
) -> Optional[Dict[str, str]]:
    """Calcula la frase fija descontando la inflación entre ciclo A y ciclo B."""
    if moneda_visual != "ARS" or not ipc:
        return None
    ultimo_mes = max(ipc)
    mes_a = min(mes_de_ciclo(ciclo_a["fecha_inicio"], ciclo_a["fecha_fin"]), ultimo_mes)
    mes_b = min(mes_de_ciclo(ciclo_b["fecha_inicio"], ciclo_b["fecha_fin"]), ultimo_mes)
    if mes_a == mes_b:
        return None

    es_a_actual = bool(ciclo_a.get("es_actual"))
    es_b_actual = bool(ciclo_b.get("es_actual"))
    parcial = es_a_actual or es_b_actual

    ini_a: date = ciclo_a["fecha_inicio"]
    fin_a: date = min(ciclo_a["fecha_fin"], ref_hoy)
    ini_b: date = ciclo_b["fecha_inicio"]
    fin_b: date = min(ciclo_b["fecha_fin"], ref_hoy)

    if es_a_actual:
        dias_d = ciclo_a["dias_transcurridos"]
        fin_b = min(ini_b + timedelta(days=dias_d - 1), ciclo_b["fecha_fin"])
    elif es_b_actual:
        dias_d = ciclo_b["dias_transcurridos"]
        fin_a = min(ini_a + timedelta(days=dias_d - 1), ciclo_a["fecha_fin"])

    gasto_a_hoy, _ = sumar_periodo(
        db,
        usuario.id,
        ini_a,
        fin_a,
        ref_hoy,
        modo,
        billetera_id,
        tarjeta_id,
        None,
        naturaleza,
        True,
        ipc_hoy=ipc,
    )
    gasto_b_hoy, _ = sumar_periodo(
        db,
        usuario.id,
        ini_b,
        fin_b,
        ref_hoy,
        modo,
        billetera_id,
        tarjeta_id,
        None,
        naturaleza,
        True,
        ipc_hoy=ipc,
    )
    return armar_bloque_inflacion(gasto_a_hoy, gasto_b_hoy, parcial, ultimo_mes, ref_hoy)


def _buscar_ciclo_anio_pasado(
    db: Session,
    usuario: Usuario,
    ciclo_a: Dict[str, Any],
    catalogo_ciclos: List[Dict[str, Any]],
    ref_hoy: date,
    modo: str,
    billetera_id: Optional[UUID],
    tarjeta_id: Optional[UUID],
    naturaleza: Optional[str],
    solo_gastos: bool,
    ipc_aplicado: Optional[Dict[str, Decimal]],
) -> Optional[str]:
    """Devuelve la clave del mismo ciclo un año antes si tiene movimientos."""
    clave_a = ciclo_a["clave"]
    anio_ant = int(clave_a[:4]) - 1
    prefijo_ant = f"{anio_ant:04d}-{clave_a[5:7]}-"
    candidato = next(
        (c for c in catalogo_ciclos if c["clave"].startswith(prefijo_ant)),
        None,
    )
    if candidato is None:
        return None
    g_ant, i_ant, _ = _agrupar_ciclo(
        db,
        usuario,
        candidato,
        ref_hoy,
        modo,
        billetera_id,
        tarjeta_id,
        naturaleza,
        solo_gastos,
        ipc_hoy=ipc_aplicado,
    )
    if g_ant > Decimal("0") or i_ant > Decimal("0"):
        return candidato["clave"]
    return None


def _resumen_ciclo_publico(
    c: Dict[str, Any],
    ref_hoy: date,
    con_actual: bool = False,
) -> Dict[str, Any]:
    """Serializa la metadata pública de un ciclo para la respuesta de comparativa."""
    dato: Dict[str, Any] = {
        "clave": c["clave"],
        "etiqueta": c["etiqueta"],
        "mes_texto": mes_txt(
            mes_de_ciclo(c["fecha_inicio"], c["fecha_fin"]),
            ref_hoy,
        ),
        "nombre_corto": mes_corto(c["etiqueta"]),
        "rango_texto": c["rango_texto"],
        "dias_transcurridos": c["dias_transcurridos"],
        "dias_totales": c["dias_totales"],
    }
    if con_actual:
        dato["es_actual"] = c["es_actual"]
    return dato


def _duracion_texto(
    ciclo_a: Dict[str, Any],
    ciclo_b: Dict[str, Any],
    ref_hoy: date,
) -> Optional[str]:
    """Aclara cuando los dos meses comparados tienen 4 días o más de diferencia."""
    es_a = bool(ciclo_a.get("es_actual"))
    es_b = bool(ciclo_b.get("es_actual"))
    nom_a = mes_txt(
        mes_de_ciclo(ciclo_a["fecha_inicio"], ciclo_a["fecha_fin"]),
        ref_hoy,
    )
    nom_b = mes_txt(
        mes_de_ciclo(ciclo_b["fecha_inicio"], ciclo_b["fecha_fin"]),
        ref_hoy,
    )
    if nom_a == nom_b:
        nom_a = ciclo_a["rango_texto"]
        nom_b = ciclo_b["rango_texto"]

    if not es_a and not es_b:
        dias_a = int(ciclo_a["dias_totales"])
        dias_b = int(ciclo_b["dias_totales"])
        if abs(dias_a - dias_b) >= 4:
            primero = nom_a[0].upper() + nom_a[1:] if nom_a else nom_a
            return f"{primero} duró {dias_a} días y {nom_b}, {dias_b}."
        return None

    if es_a != es_b:
        actual = ciclo_a if es_a else ciclo_b
        otro = ciclo_b if es_a else ciclo_a
        nom_otro = nom_b if es_a else nom_a
        lleva = int(actual["dias_transcurridos"])
        total_otro = int(otro["dias_totales"])
        if lleva - total_otro >= 4:
            return f"Este mes ya lleva {lleva} días y {nom_otro} duró {total_otro}."
        return None

    return None


def _armar_resumen_comparativa(
    gasto_a: Decimal,
    gasto_b: Decimal,
    ingreso_a: Decimal,
    ingreso_b: Decimal,
    solo_gastos: bool,
    mayor_aumento: Optional[Dict[str, Any]],
    mayor_ahorro: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Calcula diferencias globales y arma el bloque resumen de la comparativa."""
    diff_gasto_total = gasto_a - gasto_b
    diff_gasto_pct = (
        round(float((diff_gasto_total / gasto_b) * Decimal("100")), 1)
        if gasto_b > 0
        else None
    )
    diff_ingreso_total = ingreso_a - ingreso_b
    diff_ingreso_pct = (
        round(float((diff_ingreso_total / ingreso_b) * Decimal("100")), 1)
        if ingreso_b > 0 and not solo_gastos
        else None
    )
    return {
        "gasto_a": round(float(gasto_a), 2),
        "gasto_b": round(float(gasto_b), 2),
        "diferencia_gasto_monto": round(float(diff_gasto_total), 2),
        "diferencia_gasto_pct": diff_gasto_pct,
        "ingreso_a": round(float(ingreso_a), 2) if not solo_gastos else None,
        "ingreso_b": round(float(ingreso_b), 2) if not solo_gastos else None,
        "diferencia_ingreso_monto": (
            round(float(diff_ingreso_total), 2) if not solo_gastos else None
        ),
        "diferencia_ingreso_pct": diff_ingreso_pct,
        "balance_a": round(float(ingreso_a - gasto_a), 2) if not solo_gastos else None,
        "balance_b": round(float(ingreso_b - gasto_b), 2) if not solo_gastos else None,
        "mayor_aumento": mayor_aumento,
        "mayor_ahorro": mayor_ahorro,
    }


def obtener_comparativa_ciclos(
    db: Session,
    usuario: Usuario,
    moneda_modo: str = "solo_ars",
    ciclo_a_clave: Optional[str] = None,
    ciclo_b_clave: Optional[str] = None,
    billetera_id: Optional[UUID] = None,
    tarjeta_id: Optional[UUID] = None,
    naturaleza: Optional[str] = None,
    hoy: Optional[date] = None,
    pesos_de_hoy: bool = False,
) -> Dict[str, Any]:
    """
    Compara dos ciclos financieros devolviendo totales, diferencias y
    qué cambió entre ambos rubro por rubro.
    """
    ref_hoy = hoy or hoy_argentina()
    modo = (moneda_modo or "solo_ars").lower()
    if modo not in ("solo_ars", "solo_usd", "consolidado_ars", "consolidado_usd"):
        modo = "solo_ars"

    moneda_visual = "USD" if modo in ("solo_usd", "consolidado_usd") else "ARS"
    solo_gastos = bool(tarjeta_id)
    ipc = indices_ipc(db)
    pesos_info = armar_pesos_de_hoy(moneda_visual, ipc, pesos_de_hoy, ref_hoy)
    ipc_aplicado = ipc if pesos_info["aplicado"] else None

    catalogo_ciclos = generar_ventana_ciclos(usuario, ref_hoy, 24)
    mapa_ciclos = {c["clave"]: c for c in catalogo_ciclos}

    ciclo_a = mapa_ciclos.get(ciclo_a_clave or "") or catalogo_ciclos[-1]
    ciclo_b_default = catalogo_ciclos[-2] if len(catalogo_ciclos) >= 2 else catalogo_ciclos[-1]
    ciclo_b = mapa_ciclos.get(ciclo_b_clave or "") or ciclo_b_default

    gasto_a, ingreso_a, cats_a = _agrupar_ciclo(
        db, usuario, ciclo_a, ref_hoy, modo,
        billetera_id, tarjeta_id, naturaleza, solo_gastos, ipc_hoy=ipc_aplicado,
    )
    gasto_b, ingreso_b, cats_b = _agrupar_ciclo(
        db, usuario, ciclo_b, ref_hoy, modo,
        billetera_id, tarjeta_id, naturaleza, solo_gastos, ipc_hoy=ipc_aplicado,
    )

    inflacion = _calcular_inflacion_comparativa(
        db, usuario, ciclo_a, ciclo_b, ref_hoy, modo,
        moneda_visual, billetera_id, tarjeta_id, naturaleza, ipc,
    )
    ciclo_anio_pasado = _buscar_ciclo_anio_pasado(
        db, usuario, ciclo_a, catalogo_ciclos, ref_hoy, modo,
        billetera_id, tarjeta_id, naturaleza, solo_gastos, ipc_aplicado,
    )

    categorias_out, mayor_aumento, mayor_ahorro = _procesar_items_comparativa(cats_a, cats_b)
    resumen = _armar_resumen_comparativa(
        gasto_a, gasto_b, ingreso_a, ingreso_b, solo_gastos, mayor_aumento, mayor_ahorro,
    )

    tot_a = sum((Decimal(str(c["monto_a"])) for c in categorias_out), Decimal("0"))
    tot_b = sum((Decimal(str(c["monto_b"])) for c in categorias_out), Decimal("0"))
    diff_monto = tot_a - tot_b
    diff_pct = (
        round(float((diff_monto / tot_b) * Decimal("100")), 1)
        if tot_b > Decimal("0")
        else None
    )
    totales = {
        "monto_a": round(float(tot_a), 2),
        "monto_b": round(float(tot_b), 2),
        "diferencia_monto": round(float(diff_monto), 2),
        "diferencia_pct": diff_pct,
    }

    return {
        "moneda_visual": moneda_visual,
        "pesos_de_hoy": pesos_info,
        "inflacion": inflacion,
        "duracion_texto": _duracion_texto(ciclo_a, ciclo_b, ref_hoy),
        "ciclo_anio_pasado": ciclo_anio_pasado,
        "ciclos_disponibles": [
            _resumen_ciclo_publico(c, ref_hoy, con_actual=True)
            for c in reversed(catalogo_ciclos)
        ],
        "ciclo_a": _resumen_ciclo_publico(ciclo_a, ref_hoy),
        "ciclo_b": _resumen_ciclo_publico(ciclo_b, ref_hoy),
        "resumen": resumen,
        "categorias": categorias_out,
        "totales": totales,
    }
