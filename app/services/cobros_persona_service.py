"""Servicio de cobros de cada persona: aprendizaje cacheado, CRUD, juntar y principal."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import logging
from typing import Any, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.models.categoria import Categoria
from app.models.cobro_persona import CobroPersona
from app.models.subcategoria import Subcategoria
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.schemas.cobros import (
    CobroDichoIn,
    CobroOut,
    CobroPatchRequest,
    CobrosFormaRequest,
    CobrosResponse,
    ParteCobroOut,
    opciones_cobros,
)
from app.services import patrones_persona_service
from app.services.cobros_aprendidos_service import lo_que_suele_cobrar
from app.services.cobros_dichos_service import (
    TEXTOS_REGLAS_NOMBRE,
    CobroAprendido,
    CobroConMeta,
    CobroDicho,
    CobroSimple,
    ParFuente,
    _emparejar_meta,
    _id_texto,
    aprender_cobros,
    aprendido_a_datos,
    cobros_de_dicho_sin_fecha,
    datos_a_aprendido,
    dia_de_orden_aprendido,
    dia_de_orden_dicho,
    distancia_circular_dias,
    estado_de_hoy,
    fila_a_dicho,
    repartir_cobros,
    texto_de_aprendido,
    texto_de_cobro,
)
from app.services.definiciones_service import condicion_ingreso
from app.utils.fecha import ahora_argentina, hoy_argentina
from app.utils.formato import formatear_monto

logger = logging.getLogger(__name__)

TEMA_COBRO = "cobro"
DIAS_HISTORIA_APRENDIDOS = 800
_NS_COBRO_APRENDIDO = uuid5(NAMESPACE_URL, "argentum.cobro_aprendido")
_CAMPOS_FECHA = frozenset(
    {"forma", "regla", "ajuste", "desde_dia", "hasta_dia", "dia_semana"}
)
_FORMAS_ARRANCAN = frozenset({"mes", "quincena"})

DatosCobroNorm = tuple[str | None, str | None, int | None, int | None, int | None]


def _ahora_utc() -> datetime:
    return ahora_argentina().astimezone(timezone.utc)


def id_de_aprendido(usuario_id: UUID, clave: str) -> UUID:
    """UUID determinístico de un cobro aprendido que todavía no tiene fila en la base."""
    return uuid5(_NS_COBRO_APRENDIDO, f"{usuario_id}|{clave}")


def _puede_arrancar(forma: str) -> bool:
    return forma in _FORMAS_ARRANCAN


def _validar_datos_cobro(
    forma: str,
    regla: str | None,
    ajuste: str | None,
    desde_dia: int | None,
    hasta_dia: int | None,
    dia_semana: int | None,
) -> DatosCobroNorm:
    """Valida forma y fecha según las reglas de cobros; devuelve valores normalizados."""
    if forma == "mes":
        if dia_semana is not None:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if (desde_dia is None) != (hasta_dia is None):
            raise HTTPException(
                status_code=400, detail="Elegí desde qué día y hasta qué día."
            )
        if desde_dia is not None and hasta_dia is not None:
            if not (1 <= desde_dia <= 31 and 1 <= hasta_dia <= 31):
                raise HTTPException(
                    status_code=400, detail="El día tiene que ser del 1 al 31."
                )
            if regla is not None or ajuste is not None:
                raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
            return None, None, desde_dia, hasta_dia, None
        if regla is None:
            if ajuste is not None:
                raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
            return None, None, None, None, None
        regla_limpia = regla.strip()
        if regla_limpia in TEXTOS_REGLAS_NOMBRE:
            return regla_limpia, None, None, None, None
        try:
            dia = int(regla_limpia)
        except ValueError:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if not (1 <= dia <= 31):
            raise HTTPException(
                status_code=400, detail="El día tiene que ser del 1 al 31."
            )
        return str(dia), ajuste, None, None, None

    if forma == "quincena":
        if regla is not None or ajuste is not None or dia_semana is not None:
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        if (desde_dia is None) != (hasta_dia is None):
            raise HTTPException(
                status_code=400, detail="Elegí desde qué día y hasta qué día."
            )
        if desde_dia is not None and hasta_dia is not None:
            if not (1 <= desde_dia <= 31 and 1 <= hasta_dia <= 31):
                raise HTTPException(
                    status_code=400, detail="El día tiene que ser del 1 al 31."
                )
        return None, None, desde_dia, hasta_dia, None

    tiene_mes_o_rango = any(
        v is not None for v in (regla, ajuste, desde_dia, hasta_dia)
    )
    if forma in ("semana", "cada_14"):
        if tiene_mes_o_rango or (dia_semana is not None and not (0 <= dia_semana <= 6)):
            raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
        return None, None, None, None, dia_semana

    if tiene_mes_o_rango or dia_semana is not None:
        raise HTTPException(status_code=400, detail="Elegí qué día cobrás.")
    return None, None, None, None, None


@dataclass
class _DatosIngresos:
    huella: str
    por_moneda_par: dict[str, dict[ParFuente, list[CobroSimple]]]
    meta_por_moneda_par: dict[str, dict[ParFuente, list[CobroConMeta]]]
    nombres_cat: dict[str, str]
    nombres_sub: dict[str, str]


def _cargar_ingresos_800(db: Session, usuario_id: UUID, hoy: date) -> _DatosIngresos:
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
    nombres_cat: dict[str, str] = {}
    nombres_sub: dict[str, str] = {}

    for tx_id, f_raw, m_raw, mon_raw, cat_id, sub_id, fc, cat_nom, sub_nom in filas:
        fecha_tx = date.fromisoformat(f_raw) if isinstance(f_raw, str) else f_raw
        monto_tx = m_raw if isinstance(m_raw, Decimal) else Decimal(str(m_raw or 0))
        mon_str = mon_raw.value if hasattr(mon_raw, "value") else str(mon_raw).upper()
        cat_txt = _id_texto(cat_id)
        sub_txt = _id_texto(sub_id)
        piezas_huella.append(
            f"{_id_texto(tx_id)}|{fecha_tx.isoformat()}|{monto_tx}|{mon_str}|"
            f"{cat_txt or ''}|{sub_txt or ''}"
        )
        if cat_txt and cat_nom:
            nombres_cat[cat_txt] = cat_nom
        if sub_txt and sub_nom:
            nombres_sub[sub_txt] = sub_nom
        if (sub_nom or "").strip().lower() in ("aguinaldo", "cobros de personas"):
            continue
        if mon_str not in por_moneda_par:
            continue
        par = (cat_txt, sub_txt)
        por_moneda_par[mon_str].setdefault(par, []).append((fecha_tx, monto_tx))
        meta_por_moneda_par[mon_str].setdefault(par, []).append((fecha_tx, monto_tx, fc))

    piezas_huella.sort()
    huella = hashlib.sha256("\n".join(piezas_huella).encode("utf-8")).hexdigest()
    return _DatosIngresos(
        huella=huella,
        por_moneda_par=por_moneda_par,
        meta_por_moneda_par=meta_por_moneda_par,
        nombres_cat=nombres_cat,
        nombres_sub=nombres_sub,
    )


def _aprendidos_desde_datos(
    db: Session,
    usuario: Usuario,
    hoy: date,
    datos_ing: _DatosIngresos,
    commit: bool = True,
) -> list[CobroAprendido]:
    """Devuelve lo aprendido desde caché válida o lo calcula y guarda en patrones_persona."""
    ahora = _ahora_utc()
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


def aprendidos(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> list[CobroAprendido]:
    """Calcula o lee de caché los cobros aprendidos del usuario para pesos y dólares."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing = _cargar_ingresos_800(db, usuario.id, ref_hoy)
    return _aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=commit)


def _cargar_filas_usuario(db: Session, usuario_id: UUID) -> list[CobroPersona]:
    return (
        db.execute(
            select(CobroPersona)
            .where(CobroPersona.usuario_id == usuario_id)
            .order_by(CobroPersona.creado_en.asc(), CobroPersona.id.asc())
        )
        .scalars()
        .all()
    )


def _repartir_por_monedas(
    filas: Sequence[CobroPersona],
    datos_ing: _DatosIngresos,
    hoy: date,
) -> tuple[dict[str, list[CobroSimple]], dict[str, ParFuente | None]]:
    propios_total: dict[str, list[CobroSimple]] = {}
    par_total: dict[str, ParFuente | None] = {}
    hasta = hoy + timedelta(days=62)
    for moneda in ("ARS", "USD"):
        dichos_m = [fila_a_dicho(f) for f in filas if f.moneda == moneda]
        if not dichos_m:
            continue
        propios_m, par_m, _ = repartir_cobros(
            dichos_m, datos_ing.por_moneda_par[moneda], hoy, hasta
        )
        propios_total.update(propios_m)
        par_total.update(par_m)
    return propios_total, par_total


def _revivir_terminados(
    db: Session,
    filas: Sequence[CobroPersona],
    datos_ing: _DatosIngresos,
    propios_por_id: dict[str, list[CobroSimple]],
    par_por_id: dict[str, ParFuente | None],
    hoy: date,
) -> bool:
    """Vuelve a activo las filas terminadas que ya recibieron un nuevo cobro suyo."""
    ahora = _ahora_utc()
    hay_arranca_activo = any(f.arranca_mes and f.estado == "activo" for f in filas)
    revividos: set[UUID] = set()

    for fila in filas:
        if fila.estado != "terminado":
            continue
        dicho = fila_a_dicho(fila)
        par = par_por_id.get(str(fila.id)) if fila.fecha_dicha else dicho.par
        meta_par = (
            datos_ing.meta_por_moneda_par[fila.moneda].get(par, [])
            if par is not None
            else []
        )
        if fila.fecha_dicha:
            propios_meta = _emparejar_meta(propios_por_id.get(str(fila.id), []), meta_par)
        else:
            propios_meta = cobros_de_dicho_sin_fecha(dicho, meta_par, fila.moneda, hoy)

        if estado_de_hoy(dicho, propios_meta) == "activo":
            if fila.arranca_mes and hay_arranca_activo:
                fila.arranca_mes = False
            fila.estado = "activo"
            fila.actualizado_en = ahora
            if fila.arranca_mes:
                hay_arranca_activo = True
            revividos.add(fila.id)

    if revividos:
        for fila in filas:
            if fila.junto_con_id in revividos and fila.estado == "terminado":
                fila.estado = "activo"
                fila.actualizado_en = ahora
        db.flush()
        return True
    return False


def _campos_desde_aprendido(
    aprendido: CobroAprendido,
) -> tuple[str, str | None, str | None, int | None, int | None, int | None]:
    if aprendido.forma == "mes":
        if (aprendido.despues - aprendido.antes) <= 2 and aprendido.regla:
            return "mes", aprendido.regla, aprendido.ajuste, None, None, None
        return "mes", None, None, aprendido.primer_dia, aprendido.ultimo_dia, None
    return aprendido.forma, None, None, None, None, aprendido.dia_semana


def _crear_fila_desde_aprendido(
    db: Session,
    usuario_id: UUID,
    aprendido: CobroAprendido,
    arranca_mes: bool = False,
) -> CobroPersona:
    """Materializa en cobros_persona un cobro aprendido con fecha_dicha=False."""
    forma, regla, ajuste, desde_d, hasta_d, dia_sem = _campos_desde_aprendido(aprendido)
    ahora = _ahora_utc()
    fila = CobroPersona(
        usuario_id=usuario_id,
        nombre=None,
        forma=forma,
        regla=regla,
        ajuste=ajuste,
        desde_dia=desde_d,
        hasta_dia=hasta_d,
        dia_semana=dia_sem,
        moneda=aprendido.moneda,
        categoria_id=UUID(aprendido.par[0]) if aprendido.par[0] else None,
        subcategoria_id=UUID(aprendido.par[1]) if aprendido.par[1] else None,
        arranca_mes=arranca_mes,
        estado="activo",
        fecha_dicha=False,
        creado_en=ahora,
        actualizado_en=ahora,
    )
    db.add(fila)
    db.flush()
    return fila


def _completar_nombres_catalogo(
    db: Session, filas: Sequence[CobroPersona], datos_ing: _DatosIngresos
) -> None:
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


def _nombre_de_par(par: ParFuente | None, datos_ing: _DatosIngresos) -> str:
    if par is not None:
        if par[1] and par[1] in datos_ing.nombres_sub:
            return datos_ing.nombres_sub[par[1]]
        if par[0] and par[0] in datos_ing.nombres_cat:
            return datos_ing.nombres_cat[par[0]]
    return "Cobro"


def _formatear_monto_texto(monto: Decimal | None, moneda: str) -> str | None:
    if monto is None or monto <= Decimal("0"):
        return None
    if moneda == "ARS" and monto >= Decimal("1000"):
        redondeado = (monto / Decimal("1000")).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        ) * Decimal("1000")
    else:
        redondeado = monto.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"Suele ser unos {formatear_monto(redondeado, moneda, con_decimales=False)}."


@dataclass
class _ItemArmado:
    id: UUID
    fila: CobroPersona | None
    aprendido: CobroAprendido | None
    nombre: str
    texto: str
    detalle: str
    origen: str
    forma: str
    regla: str | None
    ajuste: str | None
    desde_dia: int | None
    hasta_dia: int | None
    dia_semana: int | None
    moneda: str
    arranca_mes: bool
    estado: str
    tipico: Decimal | None
    meses_distintos: set[tuple[int, int]]
    tiene_cobro: bool
    dia_orden: int | None
    junto_con_id: UUID | None


def _cobros_de_aprendido(
    aprendido: CobroAprendido,
    todos_aprendidos_par: Sequence[CobroAprendido],
    datos_ing: _DatosIngresos,
    hoy: date,
) -> list[CobroSimple]:
    cobros_par = datos_ing.por_moneda_par[aprendido.moneda].get(aprendido.par, [])
    if len(todos_aprendidos_par) <= 1 or not cobros_par:
        return list(cobros_par)
    dicho_ref = CobroDicho(
        id=aprendido.clave,
        forma=aprendido.forma,
        regla=aprendido.regla,
        ajuste=aprendido.ajuste,
        desde_dia=aprendido.primer_dia,
        hasta_dia=aprendido.ultimo_dia,
        dia_semana=aprendido.dia_semana,
        par=aprendido.par,
        fecha_dicha=False,
    )
    meta_par = datos_ing.meta_por_moneda_par[aprendido.moneda].get(aprendido.par, [])
    propios_meta = cobros_de_dicho_sin_fecha(dicho_ref, meta_par, aprendido.moneda, hoy)
    return [(f, m) for f, m, _ in propios_meta]


def _emparejar_filas_y_aprendidos(
    filas: Sequence[CobroPersona],
    lista_aprendidos: Sequence[CobroAprendido],
    par_por_id: dict[str, ParFuente | None],
    hoy: date,
) -> tuple[dict[UUID, CobroAprendido], list[CobroAprendido]]:
    emparejado: dict[UUID, CobroAprendido] = {}
    usados_ap: set[str] = set()
    ap_por_grupo: dict[tuple[str, ParFuente], list[CobroAprendido]] = {}
    for a in lista_aprendidos:
        ap_por_grupo.setdefault((a.moneda, a.par), []).append(a)
    filas_por_grupo: dict[tuple[str, ParFuente], list[CobroPersona]] = {}
    for f in filas:
        d = fila_a_dicho(f)
        par_eff = d.par if d.par is not None else par_por_id.get(str(f.id))
        if par_eff is not None:
            filas_por_grupo.setdefault((f.moneda, par_eff), []).append(f)

    for clave_grupo, filas_g in filas_por_grupo.items():
        aps_g = ap_por_grupo.get(clave_grupo, [])
        if not aps_g:
            continue
        pares_cand: list[tuple[int, int, int, CobroPersona, CobroAprendido]] = []
        for idx_f, fila in enumerate(filas_g):
            d_f = dia_de_orden_dicho(fila, hoy)
            for idx_a, ap in enumerate(aps_g):
                d_a = dia_de_orden_aprendido(ap, hoy)
                if d_f is not None and d_a is not None:
                    dist = distancia_circular_dias(d_f, d_a)
                elif fila.forma == ap.forma:
                    dist = 0 if fila.dia_semana == ap.dia_semana else 1
                else:
                    dist = 15
                pares_cand.append((dist, idx_f, idx_a, fila, ap))
        pares_cand.sort(key=lambda item: (item[0], item[1], item[2]))
        filas_ya: set[UUID] = set()
        for _dist, _if, _ia, fila, ap in pares_cand:
            if fila.id in filas_ya or ap.clave in usados_ap:
                continue
            emparejado[fila.id] = ap
            filas_ya.add(fila.id)
            usados_ap.add(ap.clave)

    return emparejado, [a for a in lista_aprendidos if a.clave not in usados_ap]


def _armar_items(
    usuario_id: UUID,
    filas: Sequence[CobroPersona],
    lista_aprendidos: Sequence[CobroAprendido],
    datos_ing: _DatosIngresos,
    propios_por_id: dict[str, list[CobroSimple]],
    par_por_id: dict[str, ParFuente | None],
    hoy: date,
) -> list[_ItemArmado]:
    emparejado, sueltos = _emparejar_filas_y_aprendidos(
        filas, lista_aprendidos, par_por_id, hoy
    )
    ap_por_par: dict[tuple[str, ParFuente], list[CobroAprendido]] = {}
    for a in lista_aprendidos:
        ap_por_par.setdefault((a.moneda, a.par), []).append(a)

    items: list[_ItemArmado] = []
    for fila in filas:
        ap = emparejado.get(fila.id)
        d = fila_a_dicho(fila)
        par_eff = d.par if d.par is not None else par_por_id.get(str(fila.id))
        nombre = fila.nombre or _nombre_de_par(par_eff, datos_ing)

        if fila.fecha_dicha:
            campos_f = (
                fila.forma,
                fila.regla,
                fila.ajuste,
                fila.desde_dia,
                fila.hasta_dia,
                fila.dia_semana,
            )
            texto = texto_de_cobro(*campos_f)
            origen, detalle = "persona", ""
            propios = propios_por_id.get(str(fila.id), [])
            tipico = None
            if len(propios) >= 2:
                ultimos = [m for _, m in sorted(propios, key=lambda c: c[0])[-12:]]
                suele = lo_que_suele_cobrar(ultimos)
                tipico = suele[0] if suele is not None else None
            meses_dist = {(f.year, f.month) for f, _ in propios}
            tiene_cobro = bool(propios)
            dia_ord = dia_de_orden_dicho(fila, hoy)
        elif ap is not None:
            campos_f = _campos_desde_aprendido(ap)
            texto = texto_de_aprendido(ap)
            origen, detalle = "app", "Según lo que anotaste."
            tipico = ap.tipico if ap.casos >= 2 else None
            cobros_ap = _cobros_de_aprendido(
                ap, ap_por_par.get((ap.moneda, ap.par), []), datos_ing, hoy
            )
            meses_dist = {(f.year, f.month) for f, _ in cobros_ap}
            tiene_cobro = ap.casos > 0
            dia_ord = dia_de_orden_aprendido(ap, hoy)
        else:
            campos_f = (
                fila.forma,
                fila.regla,
                fila.ajuste,
                fila.desde_dia,
                fila.hasta_dia,
                fila.dia_semana,
            )
            texto = texto_de_cobro(*campos_f)
            origen, detalle = "app", "Según lo que anotaste."
            tipico, meses_dist, tiene_cobro = None, set(), False
            dia_ord = dia_de_orden_dicho(fila, hoy)

        items.append(
            _ItemArmado(
                id=fila.id,
                fila=fila,
                aprendido=ap,
                nombre=nombre,
                texto=texto,
                detalle=detalle,
                origen=origen,
                forma=campos_f[0],
                regla=campos_f[1],
                ajuste=campos_f[2],
                desde_dia=campos_f[3],
                hasta_dia=campos_f[4],
                dia_semana=campos_f[5],
                moneda=fila.moneda,
                arranca_mes=bool(fila.arranca_mes),
                estado=fila.estado,
                tipico=tipico,
                meses_distintos=meses_dist,
                tiene_cobro=tiene_cobro,
                dia_orden=dia_ord,
                junto_con_id=fila.junto_con_id,
            )
        )

    for ap in sueltos:
        campos_f = _campos_desde_aprendido(ap)
        cobros_ap = _cobros_de_aprendido(
            ap, ap_por_par.get((ap.moneda, ap.par), []), datos_ing, hoy
        )
        items.append(
            _ItemArmado(
                id=id_de_aprendido(usuario_id, ap.clave),
                fila=None,
                aprendido=ap,
                nombre=_nombre_de_par(ap.par, datos_ing),
                texto=texto_de_aprendido(ap),
                detalle="Según lo que anotaste.",
                origen="app",
                forma=campos_f[0],
                regla=campos_f[1],
                ajuste=campos_f[2],
                desde_dia=campos_f[3],
                hasta_dia=campos_f[4],
                dia_semana=campos_f[5],
                moneda=ap.moneda,
                arranca_mes=False,
                estado="activo",
                tipico=ap.tipico if ap.casos >= 2 else None,
                meses_distintos={(f.year, f.month) for f, _ in cobros_ap},
                tiene_cobro=ap.casos > 0,
                dia_orden=dia_de_orden_aprendido(ap, hoy),
                junto_con_id=None,
            )
        )

    return items


def _agrupar_partes(
    items: Sequence[_ItemArmado],
) -> list[tuple[_ItemArmado, list[_ItemArmado]]]:
    por_id = {it.id: it for it in items}
    partes_de: dict[UUID, list[_ItemArmado]] = {}
    principales: list[_ItemArmado] = []
    for it in items:
        if it.junto_con_id is not None and it.junto_con_id in por_id:
            partes_de.setdefault(it.junto_con_id, []).append(it)
        else:
            principales.append(it)
    return [(p, partes_de.get(p.id, [])) for p in principales]


def _tipico_mensual_grupo(principal: _ItemArmado, partes: Sequence[_ItemArmado]) -> Decimal:
    total = Decimal("0")
    for it in (principal, *partes):
        if it.tipico is None:
            continue
        factor = Decimal("2") if it.forma == "quincena" else Decimal("1")
        total += it.tipico * factor
    return total


def _resolver_principal_con_estado(
    db: Session,
    usuario: Usuario,
    filas: Sequence[CobroPersona],
    agrupados: Sequence[tuple[_ItemArmado, list[_ItemArmado]]],
) -> CobroPersona | None:
    if usuario.mes_modo != "cobro" or any(f.arranca_mes for f in filas):
        return None

    activos = [(p, ps) for p, ps in agrupados if p.estado == "activo"]
    candidatos: list[tuple[_ItemArmado, list[_ItemArmado], set[tuple[int, int]]]] = []
    for p, ps in activos:
        if not _puede_arrancar(p.forma):
            continue
        if not (p.tiene_cobro or any(pt.tiene_cobro for pt in ps)):
            continue
        meses = set(p.meses_distintos)
        for pt in ps:
            meses.update(pt.meses_distintos)
        candidatos.append((p, ps, meses))

    if len(candidatos) < 2 and not (len(candidatos) == 1 and len(activos) == 1):
        return None
    if not all(len(meses) >= 2 for _, _, meses in candidatos):
        return None

    ganador_p, _, _ = min(
        candidatos,
        key=lambda c: (
            -_tipico_mensual_grupo(c[0], c[1]),
            c[0].dia_orden if c[0].dia_orden is not None else 99,
            c[0].nombre.lower(),
            str(c[0].id),
        ),
    )
    if ganador_p.fila is not None:
        ganador_p.fila.arranca_mes = True
        ganador_p.fila.actualizado_en = _ahora_utc()
        db.flush()
        return ganador_p.fila
    if ganador_p.aprendido is not None:
        return _crear_fila_desde_aprendido(
            db, usuario.id, ganador_p.aprendido, arranca_mes=True
        )
    return None


def resolver_principal(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> CobroPersona | None:
    """Elige el cobro principal cuando mes_modo='cobro' sin fuente y hay 2 meses anotados."""
    ref_hoy = hoy or hoy_argentina()
    filas = _cargar_filas_usuario(db, usuario.id)
    if usuario.mes_modo != "cobro" or any(f.arranca_mes for f in filas):
        return None

    datos_ing = _cargar_ingresos_800(db, usuario.id, ref_hoy)
    _completar_nombres_catalogo(db, filas, datos_ing)
    lista_ap = _aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    propios_id, par_id = _repartir_por_monedas(filas, datos_ing, ref_hoy)
    items = _armar_items(usuario.id, filas, lista_ap, datos_ing, propios_id, par_id, ref_hoy)
    elegida = _resolver_principal_con_estado(db, usuario, filas, _agrupar_partes(items))
    if elegida is not None:
        if commit:
            db.commit()
            db.refresh(elegida)
        else:
            db.flush()
    return elegida


def _mes_texto(usuario: Usuario, filas: Sequence[CobroPersona]) -> str:
    if usuario.mes_modo != "cobro":
        return "Tu mes arranca siempre el mismo día."
    arrancan = [f for f in filas if f.arranca_mes]
    if not arrancan:
        return (
            "Tu mes va a arrancar con el cobro que más te pague, "
            "cuando haya dos meses anotados."
        )
    if any(f.estado == "activo" for f in arrancan):
        return "Tu mes arranca cuando cobrás."
    return "Elegí con qué cobro arranca tu mes."


def _a_cobro_out(principal: _ItemArmado, partes: Sequence[_ItemArmado]) -> CobroOut:
    montos = [it.tipico for it in (principal, *partes) if it.tipico is not None]
    suma = sum(montos, Decimal("0")) if montos else None
    partes_out = [
        ParteCobroOut(id=pt.id, nombre=pt.nombre, texto=pt.texto)
        for pt in sorted(partes, key=lambda x: (x.nombre.lower(), str(x.id)))
    ]
    return CobroOut(
        id=principal.id,
        nombre=principal.nombre,
        texto=principal.texto,
        detalle=principal.detalle,
        origen=principal.origen,
        forma=principal.forma,
        regla=principal.regla,
        ajuste=principal.ajuste,
        desde_dia=principal.desde_dia,
        hasta_dia=principal.hasta_dia,
        dia_semana=principal.dia_semana,
        moneda=principal.moneda,
        arranca_mes=principal.arranca_mes,
        puede_arrancar=_puede_arrancar(principal.forma),
        estado=principal.estado,
        monto_texto=_formatear_monto_texto(suma, principal.moneda),
        partes=partes_out,
    )


def _clave_orden_grupo(par_grupo: tuple[_ItemArmado, list[_ItemArmado]]) -> tuple:
    p = par_grupo[0]
    return (
        0 if p.arranca_mes else 1,
        0 if p.dia_orden is not None else 1,
        p.dia_orden if p.dia_orden is not None else 99,
        p.nombre.lower(),
        str(p.id),
    )


def _finalizar_respuesta(
    db: Session, usuario: Usuario, hoy: date | None, commit: bool
) -> CobrosResponse:
    resp = obtener_cobros(db, usuario, hoy=hoy, commit=False)
    if commit:
        db.commit()
    else:
        db.flush()
    return resp


def _preparar_con_revivir(
    db: Session, usuario: Usuario, ref_hoy: date
) -> tuple[_DatosIngresos, list[CobroPersona], list[CobroAprendido]]:
    datos_ing = _cargar_ingresos_800(db, usuario.id, ref_hoy)
    filas = _cargar_filas_usuario(db, usuario.id)
    propios_id, par_id = _repartir_por_monedas(filas, datos_ing, ref_hoy)
    _revivir_terminados(db, filas, datos_ing, propios_id, par_id, ref_hoy)
    lista_ap = _aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    return datos_ing, filas, lista_ap


def obtener_cobros(
    db: Session,
    usuario: Usuario,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Devuelve el estado de cobros (reviviendo terminados y resolviendo el que más paga)."""
    ref_hoy = hoy or hoy_argentina()
    datos_ing = _cargar_ingresos_800(db, usuario.id, ref_hoy)
    filas = _cargar_filas_usuario(db, usuario.id)
    _completar_nombres_catalogo(db, filas, datos_ing)

    lista_ap = _aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
    propios_id, par_id = _repartir_por_monedas(filas, datos_ing, ref_hoy)
    cambio_estado = _revivir_terminados(
        db, filas, datos_ing, propios_id, par_id, ref_hoy
    )

    items = _armar_items(usuario.id, filas, lista_ap, datos_ing, propios_id, par_id, ref_hoy)
    agrupados = _agrupar_partes(items)
    elegida = _resolver_principal_con_estado(db, usuario, filas, agrupados)

    if elegida is not None:
        filas = _cargar_filas_usuario(db, usuario.id)
        _completar_nombres_catalogo(db, filas, datos_ing)
        propios_id, par_id = _repartir_por_monedas(filas, datos_ing, ref_hoy)
        items = _armar_items(
            usuario.id, filas, lista_ap, datos_ing, propios_id, par_id, ref_hoy
        )
        agrupados = _agrupar_partes(items)

    if commit:
        db.commit()
    elif cambio_estado or elegida is not None:
        db.flush()

    activos = sorted(
        [(p, ps) for p, ps in agrupados if p.estado == "activo"],
        key=_clave_orden_grupo,
    )
    inactivos = sorted(
        [(p, ps) for p, ps in agrupados if p.estado != "activo"],
        key=_clave_orden_grupo,
    )

    return CobrosResponse(
        mes_modo=usuario.mes_modo if usuario.mes_modo in ("fijo", "cobro") else "fijo",
        mes_texto=_mes_texto(usuario, filas),
        cobros=[_a_cobro_out(p, ps) for p, ps in activos],
        terminados=[_a_cobro_out(p, ps) for p, ps in inactivos],
        opciones=opciones_cobros(TEXTOS_REGLAS_NOMBRE),
    )


def guardar_forma(
    db: Session,
    usuario: Usuario,
    body: CobrosFormaRequest,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Reemplaza los cobros activos del usuario y actualiza mes_modo (sin tocar ciclo)."""
    normalizados: list[tuple[CobroDichoIn, DatosCobroNorm]] = []
    for item in body.cobros:
        norm = _validar_datos_cobro(
            item.forma,
            item.regla,
            item.ajuste,
            item.desde_dia,
            item.hasta_dia,
            item.dia_semana,
        )
        normalizados.append((item, norm))

    arranca_idx: int | None = None
    if body.mes in (None, "siempre"):
        nuevo_mes_modo = "fijo"
    elif body.mes == "el_que_mas_paga":
        nuevo_mes_modo = "cobro"
    else:
        nuevo_mes_modo = "cobro"
        if not normalizados:
            raise HTTPException(
                status_code=400, detail="Elegí con qué cobro arranca tu mes."
            )
        if len(normalizados) == 1:
            arranca_idx = 0
        else:
            marcados = [i for i, (it, _) in enumerate(normalizados) if it.arranca_mes]
            if len(marcados) != 1:
                raise HTTPException(
                    status_code=400, detail="Elegí con qué cobro arranca tu mes."
                )
            arranca_idx = marcados[0]
        if not _puede_arrancar(normalizados[arranca_idx][0].forma):
            raise HTTPException(
                status_code=400,
                detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
            )

    db.execute(
        update(CobroPersona)
        .where(CobroPersona.usuario_id == usuario.id)
        .values(arranca_mes=False)
    )
    activos_ids_sq = select(CobroPersona.id).where(
        CobroPersona.usuario_id == usuario.id, CobroPersona.estado == "activo"
    )
    db.execute(
        update(CobroPersona)
        .where(
            CobroPersona.usuario_id == usuario.id,
            CobroPersona.junto_con_id.in_(activos_ids_sq),
        )
        .values(junto_con_id=None)
    )
    db.execute(
        delete(CobroPersona).where(
            CobroPersona.usuario_id == usuario.id, CobroPersona.estado == "activo"
        )
    )
    db.flush()

    ahora = _ahora_utc()
    for idx, (item, (regla, ajuste, desde_d, hasta_d, dia_sem)) in enumerate(normalizados):
        db.add(
            CobroPersona(
                usuario_id=usuario.id,
                nombre=item.nombre,
                forma=item.forma,
                regla=regla,
                ajuste=ajuste,
                desde_dia=desde_d,
                hasta_dia=hasta_d,
                dia_semana=dia_sem,
                moneda=item.moneda,
                arranca_mes=(idx == arranca_idx),
                estado="activo",
                fecha_dicha=True,
                creado_en=ahora,
                actualizado_en=ahora,
            )
        )

    usuario.mes_modo = nuevo_mes_modo
    db.flush()
    return _finalizar_respuesta(db, usuario, hoy, commit)


def _buscar_o_crear_fila(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    lista_ap: Sequence[CobroAprendido],
) -> CobroPersona | None:
    fila = db.execute(
        select(CobroPersona).where(
            CobroPersona.id == cobro_id, CobroPersona.usuario_id == usuario.id
        )
    ).scalar_one_or_none()
    if fila is not None:
        return fila
    for ap in lista_ap:
        if id_de_aprendido(usuario.id, ap.clave) == cobro_id:
            return _crear_fila_desde_aprendido(db, usuario.id, ap)
    return None


def editar_cobro(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    body: CobroPatchRequest,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Edita un cobro (crea su fila si era aprendido) y devuelve el listado actualizado."""
    ref_hoy = hoy or hoy_argentina()
    _, _, lista_ap = _preparar_con_revivir(db, usuario, ref_hoy)
    fila = _buscar_o_crear_fila(db, usuario, cobro_id, lista_ap)
    if fila is None:
        raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")

    campos = body.model_fields_set
    ahora = _ahora_utc()
    quiere_arranca = (
        body.arranca_mes
        if "arranca_mes" in campos and body.arranca_mes is not None
        else fila.arranca_mes
    )

    if campos & _CAMPOS_FECHA:
        nueva_forma = (
            body.forma if "forma" in campos and body.forma is not None else fila.forma
        )
        regla, ajuste, desde_d, hasta_d, dia_sem = _validar_datos_cobro(
            nueva_forma,
            body.regla if "regla" in campos else None,
            body.ajuste if "ajuste" in campos else None,
            body.desde_dia if "desde_dia" in campos else None,
            body.hasta_dia if "hasta_dia" in campos else None,
            body.dia_semana if "dia_semana" in campos else None,
        )
        if quiere_arranca and not _puede_arrancar(nueva_forma):
            raise HTTPException(
                status_code=400,
                detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
            )
        fila.forma = nueva_forma
        fila.regla = regla
        fila.ajuste = ajuste
        fila.desde_dia = desde_d
        fila.hasta_dia = hasta_d
        fila.dia_semana = dia_sem
        fila.fecha_dicha = True

    if "nombre" in campos:
        fila.nombre = body.nombre

    if "estado" in campos and body.estado is not None:
        if (
            body.estado == "activo"
            and fila.arranca_mes
            and not ("arranca_mes" in campos and body.arranca_mes is True)
        ):
            otro = db.execute(
                select(CobroPersona.id).where(
                    CobroPersona.usuario_id == usuario.id,
                    CobroPersona.id != fila.id,
                    CobroPersona.arranca_mes.is_(True),
                    CobroPersona.estado == "activo",
                )
            ).first()
            if otro is not None:
                fila.arranca_mes = False
        fila.estado = body.estado
        db.execute(
            update(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.junto_con_id == fila.id,
            )
            .values(estado=body.estado, actualizado_en=ahora)
        )

    if "arranca_mes" in campos and body.arranca_mes is not None:
        if body.arranca_mes:
            if not _puede_arrancar(fila.forma):
                raise HTTPException(
                    status_code=400,
                    detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
                )
            db.execute(
                update(CobroPersona)
                .where(
                    CobroPersona.usuario_id == usuario.id,
                    CobroPersona.id != fila.id,
                    CobroPersona.arranca_mes.is_(True),
                )
                .values(arranca_mes=False)
            )
            db.flush()
            fila.arranca_mes = True
            usuario.mes_modo = "cobro"
        elif fila.arranca_mes:
            fila.arranca_mes = False
            usuario.mes_modo = "fijo"

    fila.actualizado_en = ahora
    db.flush()
    return _finalizar_respuesta(db, usuario, ref_hoy, commit)


def juntar_cobros(
    db: Session,
    usuario: Usuario,
    ids: Sequence[UUID],
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Junta de 2 a 10 cobros bajo el primero como principal."""
    unicos = list(dict.fromkeys(ids))
    if len(unicos) < 2 or len(unicos) > 10:
        raise HTTPException(status_code=400, detail="Elegí dos cobros para juntar.")

    ref_hoy = hoy or hoy_argentina()
    _, filas_prev, lista_ap = _preparar_con_revivir(db, usuario, ref_hoy)
    filas_por_id = {f.id: f for f in filas_prev}
    ap_por_id = {id_de_aprendido(usuario.id, a.clave): a for a in lista_ap}
    monedas: set[str] = set()
    for cid in unicos:
        if cid in filas_por_id:
            monedas.add(filas_por_id[cid].moneda)
        elif cid in ap_por_id:
            monedas.add(ap_por_id[cid].moneda)
        else:
            raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")
    if len(monedas) > 1:
        raise HTTPException(
            status_code=400,
            detail="Solo se pueden juntar cobros en la misma moneda.",
        )

    seleccionadas: list[CobroPersona] = []
    for cid in unicos:
        fila = _buscar_o_crear_fila(db, usuario, cid, lista_ap)
        if fila is None:
            raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")
        seleccionadas.append(fila)

    principal, otros = seleccionadas[0], seleccionadas[1:]
    ahora = _ahora_utc()
    alguno_arranca = any(o.arranca_mes for o in otros)
    if alguno_arranca and not principal.arranca_mes and not _puede_arrancar(principal.forma):
        raise HTTPException(
            status_code=400,
            detail="Con ese cobro no puede arrancar tu mes. Elegí otro.",
        )

    principal.junto_con_id = None
    for otro in otros:
        db.execute(
            update(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.junto_con_id == otro.id,
            )
            .values(junto_con_id=principal.id, actualizado_en=ahora)
        )
        otro.junto_con_id = principal.id
        otro.arranca_mes = False
        otro.actualizado_en = ahora

    db.flush()
    if alguno_arranca and not principal.arranca_mes:
        principal.arranca_mes = True
    principal.actualizado_en = ahora
    db.flush()
    return _finalizar_respuesta(db, usuario, ref_hoy, commit)


def separar_cobro(
    db: Session,
    usuario: Usuario,
    cobro_id: UUID,
    hoy: date | None = None,
    commit: bool = True,
) -> CobrosResponse:
    """Suelta todas las partes agrupadas en el cobro indicado."""
    ref_hoy = hoy or hoy_argentina()
    fila = db.execute(
        select(CobroPersona).where(
            CobroPersona.id == cobro_id, CobroPersona.usuario_id == usuario.id
        )
    ).scalar_one_or_none()
    if fila is None:
        datos_ing = _cargar_ingresos_800(db, usuario.id, ref_hoy)
        lista_ap = _aprendidos_desde_datos(db, usuario, ref_hoy, datos_ing, commit=False)
        if any(id_de_aprendido(usuario.id, a.clave) == cobro_id for a in lista_ap):
            raise HTTPException(
                status_code=400, detail="Ese cobro no está junto con otro."
            )
        raise HTTPException(status_code=404, detail="Ese cobro ya no existe.")

    partes = (
        db.execute(
            select(CobroPersona).where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.junto_con_id == fila.id,
            )
        )
        .scalars()
        .all()
    )
    if not partes and fila.junto_con_id is None:
        raise HTTPException(
            status_code=400, detail="Ese cobro no está junto con otro."
        )

    ahora = _ahora_utc()
    for parte in partes:
        parte.junto_con_id = None
        parte.actualizado_en = ahora
    if fila.junto_con_id is not None:
        fila.junto_con_id = None
    fila.actualizado_en = ahora
    db.flush()
    return _finalizar_respuesta(db, usuario, ref_hoy, commit)
