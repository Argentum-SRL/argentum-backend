"""Acceso a datos de cobros de la persona: ingresos 800 días, huella, caché, filas y bloqueo."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import logging
from typing import Any, Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.categoria import Categoria
from app.models.cobro_persona import CobroPersona
from app.models.subcategoria import Subcategoria
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services import patrones_persona_service
from app.services.cobros_aprender_service import (
    CobroAprendido,
    CobroSimple,
    ParFuente,
    a_utc,
    aprender_cobros,
    aprendido_a_datos,
    datos_a_aprendido,
)
from app.services.cobros_dichos_service import (
    CobroConMeta,
    fila_a_dicho,
    id_texto,
)
from app.services.cobros_reparto_service import (
    Reparto,
    nivel_de_fuente,
    resolver_reparto,
)
from app.services.definiciones_service import condicion_ingreso
from app.utils.fecha import ahora_argentina

logger = logging.getLogger(__name__)

TEMA_COBRO = "cobro"
DIAS_HISTORIA_APRENDIDOS = 800
# Lo más que el motor sigue esperando un cobro que dejó de entrar (S4: "Todavía no", "Este mes no")
DIAS_DORMIDO = 200


@dataclass
class DatosIngresos:
    """Resumen de ingresos de 800 días por moneda y fuente, con huella y nombres."""

    huella: str
    por_moneda_par: dict[str, dict[ParFuente, list[CobroSimple]]]
    meta_por_moneda_par: dict[str, dict[ParFuente, list[CobroConMeta]]]
    niveles_por_moneda: dict[str, dict[ParFuente, int]]
    nombres_cat: dict[str, str]
    nombres_sub: dict[str, str]


def ahora_utc() -> datetime:
    """Devuelve la fecha/hora actual de Argentina convertida a UTC."""
    return ahora_argentina().astimezone(timezone.utc)


def ahora_para_usuario(filas: Sequence[CobroPersona]) -> datetime:
    """Devuelve ahora en UTC asegurando orden estricto posterior a las filas existentes."""
    base = ahora_utc()
    if not filas:
        return base
    ultimo = max(
        max(a_utc(f.creado_en), a_utc(f.actualizado_en))
        for f in filas
    )
    if base <= ultimo:
        return ultimo + timedelta(microseconds=1)
    return base


def bloquear_usuario(db: Session, usuario: Usuario) -> None:
    """Flushea cambios pendientes y bloquea la fila del usuario con FOR NO KEY UPDATE."""
    db.flush()
    db.execute(
        select(Usuario.id)
        .where(Usuario.id == usuario.id)
        .with_for_update(key_share=True)
    ).scalar_one_or_none()


def cargar_filas_usuario(db: Session, usuario_id: UUID) -> list[CobroPersona]:
    """Lee las filas de cobros_persona del usuario refrescando cualquier estado en sesión."""
    return (
        db.execute(
            select(CobroPersona)
            .where(CobroPersona.usuario_id == usuario_id)
            .order_by(CobroPersona.creado_en.asc(), CobroPersona.id.asc())
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def arranque_elegido(filas: Sequence[CobroPersona]) -> tuple | None:
    """Con cuál cobro arranca el mes y cuándo cae; None si no hay. Si cambia, cambió el arranque."""
    return next(
        (
            (f.id, f.forma, f.regla, f.ajuste, f.desde_dia, f.hasta_dia, f.dia_semana, f.moneda)
            for f in filas
            if f.arranca_mes and f.estado == "activo"
        ),
        None,
    )


def cargar_ingresos_800(db: Session, usuario_id: UUID, hoy: date) -> DatosIngresos:
    """Lee en una consulta los ingresos de los últimos 800 días en las dos monedas."""
    cond = condicion_ingreso(
        usuario_id=usuario_id,
        desde=hoy - timedelta(days=DIAS_HISTORIA_APRENDIDOS),
        hasta=hoy,
        moneda=None,
        hoy=hoy,
    )
    filas = (
        db.query(
            Transaccion.id,
            Transaccion.fecha,
            Transaccion.monto,
            Transaccion.moneda,
            Transaccion.categoria_id,
            Transaccion.subcategoria_id,
            Transaccion.fecha_creacion,
            Categoria.nombre,
            Subcategoria.nombre,
        )
        .outerjoin(Categoria, Transaccion.categoria_id == Categoria.id)
        .outerjoin(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .filter(cond)
        .all()
    )

    piezas_huella: list[str] = []
    por_moneda_par: dict[str, dict[ParFuente, list[CobroSimple]]] = {"ARS": {}, "USD": {}}
    meta_por_moneda_par: dict[str, dict[ParFuente, list[CobroConMeta]]] = {"ARS": {}, "USD": {}}
    niveles_por_moneda: dict[str, dict[ParFuente, int]] = {"ARS": {}, "USD": {}}
    nombres_cat: dict[str, str] = {}
    nombres_sub: dict[str, str] = {}

    for tx_id, f_raw, m_raw, mon_raw, cat_id, sub_id, fc, cat_nom, sub_nom in filas:
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        mon_str = mon_raw.value if hasattr(mon_raw, "value") else str(mon_raw).upper()
        cat_txt = id_texto(cat_id)
        sub_txt = id_texto(sub_id)
        piezas_huella.append(
            f"{id_texto(tx_id)}|{fecha_tx.isoformat()}|{monto_tx}|{mon_str}|"
            f"{cat_txt or ''}|{sub_txt or ''}"
        )
        if cat_txt and cat_nom:
            nombres_cat[cat_txt] = cat_nom
        if sub_txt and sub_nom:
            nombres_sub[sub_txt] = sub_nom
        sub_norm = (sub_nom or "").strip().lower()
        if sub_norm == "aguinaldo":
            continue
        if mon_str not in por_moneda_par:
            continue
        par = (cat_txt, sub_txt)
        meta_por_moneda_par[mon_str].setdefault(par, []).append((fecha_tx, monto_tx, fc))
        if par not in niveles_por_moneda[mon_str]:
            niveles_por_moneda[mon_str][par] = nivel_de_fuente(cat_nom, sub_nom)
        if sub_norm == "cobros de personas":
            continue
        por_moneda_par[mon_str].setdefault(par, []).append((fecha_tx, monto_tx))

    piezas_huella.sort()
    huella = hashlib.sha256("\n".join(piezas_huella).encode("utf-8")).hexdigest()
    return DatosIngresos(
        huella=huella,
        por_moneda_par=por_moneda_par,
        meta_por_moneda_par=meta_por_moneda_par,
        niveles_por_moneda=niveles_por_moneda,
        nombres_cat=nombres_cat,
        nombres_sub=nombres_sub,
    )


def aprendidos_desde_datos(
    db: Session,
    usuario: Usuario,
    hoy: date,
    datos_ing: DatosIngresos,
    commit: bool = True,
    guardar: bool = True,
) -> list[CobroAprendido]:
    """Devuelve lo aprendido desde caché válida o lo calcula y (con `guardar`) lo guarda en patrones_persona."""
    ahora = ahora_utc()
    dia_iso = hoy.isoformat()
    guardados: dict[str, Any] = {}
    lectura_ok = True

    try:
        with db.begin_nested():
            guardados = patrones_persona_service.leer(db, usuario.id, TEMA_COBRO)
    except Exception as exc:
        lectura_ok = False
        logger.warning("No se pudo leer patrones_persona de cobros: %s", type(exc).__name__)

    if lectura_ok and guardados:
        cache_valida = True
        reconstruidos: list[CobroAprendido] = []
        for clave, fila in sorted(guardados.items()):
            datos = fila.datos if isinstance(fila.datos, dict) else {}
            act = fila.actualizado_en
            if act is None:
                cache_valida = False
                break
            if act.tzinfo is None:
                act = act.replace(tzinfo=timezone.utc)
            if (
                datos.get("huella") != datos_ing.huella
                or datos.get("dia") != dia_iso
                or (ahora - act) >= timedelta(hours=24)
            ):
                cache_valida = False
                break
            try:
                reconstruidos.append(
                    datos_a_aprendido(clave, datos, fila.casos, fila.hasta_fecha)
                )
            except Exception:
                # Se ignora: si falla al reconstruir un patrón guardado, se recalcula.
                cache_valida = False
                break
        if cache_valida:
            return reconstruidos

    calculados = (
        aprender_cobros(datos_ing.por_moneda_par["ARS"], "ARS", hoy)
        + aprender_cobros(datos_ing.por_moneda_par["USD"], "USD", hoy)
    )
    if not guardar:
        return calculados

    guardado_ok = False
    try:
        with db.begin_nested():
            for item in calculados:
                patrones_persona_service.guardar(
                    db,
                    usuario.id,
                    TEMA_COBRO,
                    item.clave,
                    aprendido_a_datos(item, datos_ing.huella, hoy),
                    item.casos,
                    item.ultima,
                    commit=False,
                )
            patrones_persona_service.olvidar(
                db,
                usuario.id,
                TEMA_COBRO,
                [item.clave for item in calculados],
                commit=False,
            )
            guardado_ok = True
    except Exception as exc:
        logger.warning("No se pudo guardar patrones_persona de cobros: %s", type(exc).__name__)

    if guardado_ok and commit:
        db.commit()
    return calculados


def aprendidos_dormidos(
    filas: Sequence[CobroPersona],
    repartos: Mapping[str, Reparto],
    lista_ap: Sequence[CobroAprendido],
    datos_ing: DatosIngresos,
    hoy: date,
) -> list[CobroAprendido]:
    """
    Fuentes que no están en la lista y el motor puede seguir esperando: dejaron de entrar hace más de 50
    días, o el último cobro entró tan corrido que ya no se les aprende la fecha. Se aprenden con lo
    anterior, para poder preguntar por ellas. Solo lectura.
    """
    en_lista = {(f.moneda, id_texto(f.categoria_id), id_texto(f.subcategoria_id)) for f in filas}
    en_lista |= {(ap.moneda, *ap.par) for ap in lista_ap}
    for moneda, reparto in repartos.items():
        en_lista |= {(moneda, *par) for par in reparto.par_por_id.values() if par is not None}
    salida: list[CobroAprendido] = []
    for moneda, por_par in datos_ing.por_moneda_par.items():
        for par, cobros in por_par.items():
            if not cobros or (moneda, *par) in en_lista:
                continue
            historia = sorted(cobros, key=lambda c: c[0])
            if (hoy - historia[-1][0]).days > DIAS_DORMIDO:
                continue
            for sin_ultimos in range(min(3, len(historia))):
                previa = historia[: len(historia) - sin_ultimos]
                aprendidos = aprender_cobros({par: previa}, moneda, previa[-1][0])
                if aprendidos:
                    salida.extend(aprendidos)
                    break
    return salida


def completar_nombres_catalogo(
    db: Session, filas: Sequence[CobroPersona], datos_ing: DatosIngresos
) -> None:
    """Completa los nombres de categorías y subcategorías referenciadas por las filas."""
    cats = {
        f.categoria_id
        for f in filas
        if f.categoria_id and str(f.categoria_id) not in datos_ing.nombres_cat
    }
    if cats:
        for cid, nom in db.query(Categoria.id, Categoria.nombre).filter(Categoria.id.in_(cats)):
            datos_ing.nombres_cat[str(cid)] = nom
    subs = {
        f.subcategoria_id
        for f in filas
        if f.subcategoria_id and str(f.subcategoria_id) not in datos_ing.nombres_sub
    }
    if subs:
        for sid, nom in db.query(Subcategoria.id, Subcategoria.nombre).filter(
            Subcategoria.id.in_(subs)
        ):
            datos_ing.nombres_sub[str(sid)] = nom


def repartir_por_monedas(
    filas: Sequence[CobroPersona],
    datos_ing: DatosIngresos,
    hoy: date,
) -> dict[str, Reparto]:
    """Ejecuta el reparto único para pesos y dólares sobre los datos de 800 días."""
    hasta = hoy + timedelta(days=62)
    resultado: dict[str, Reparto] = {}
    for moneda in ("ARS", "USD"):
        dichos_m = [fila_a_dicho(f) for f in filas if f.moneda == moneda]
        resultado[moneda] = resolver_reparto(
            dichos_m,
            datos_ing.meta_por_moneda_par[moneda],
            datos_ing.niveles_por_moneda[moneda],
            moneda,
            hoy,
            hasta,
        )
    return resultado
