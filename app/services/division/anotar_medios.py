"""
Varios medios de pago para un mismo gasto de división (7.14 D2, E3).

Cada medio se guarda en su propia AnotacionDivision (medio 0, 1, 2...), con su compra, sus pares
y su datos_pago. El movimiento de deuda, "Pagó otro", "Te cubrieron", "reintegro_de_mas",
"descuento_de_mas" y el estado viven en el medio 0. `planear_medios` es pura.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.division import (
    ANOTACION_ANOTADO,
    AnotacionDivision,
    GastoDivision,
    GrupoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import MetodoPago, Transaccion
from app.services.division import anotar_categorias as cg, anotar_cuentas as ac, errores
from app.services.division.anotar_formas import (
    _misma_forma,
    _misma_plata,
    _mismo_pago,
    _validar_enganchada,
)
from app.services.division.anotar_pares import repartir_por_cuotas
from app.services.division.anotar_reintegro import es_repartido_de
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision


@dataclass(frozen=True)
class PlanMedios:
    """Reparto puro entre medios: costo mío y par de prestado por medio, y exceso de descuento."""

    costos: tuple[Decimal, ...]
    pares: tuple[Decimal, ...]
    descuento_de_mas: Decimal = CERO


def planear_medios(
    montos: Sequence[Decimal],
    total_puesto: Decimal,
    delta: Decimal,
    reintegro_repartido: Decimal = CERO,
    indice_reintegro: Optional[int] = None,
) -> PlanMedios:
    """
    Calcula cuánto es costo mío y cuánto va al par de prestado en cada compra.

    N_i = monto_i - r (si esa compra recibe el reintegro repartido). Si r es más que lo puesto con
    ese medio, N_i vale 0 y lo que falta baja los otros medios.
    C = total_puesto - r - D. Con D < 0 pasa la suma de los N_i y todo lo anotado es costo mío.
    Mi costo anotado = min(max(C, 0), sum(N_i)), repartido según N_i con repartir_por_cuotas.
    El par de cada compra es N_i - C_i. Lo que no se anota se toma primero de lo prestado.
    """
    if not montos:
        return PlanMedios((), (), CERO)
    r = Decimal(reintegro_repartido).quantize(CENTAVO)
    ns = [
        (Decimal(m) - (r if indice_reintegro == i else CERO)).quantize(CENTAVO)
        for i, m in enumerate(montos)
    ]
    c_total = (Decimal(total_puesto) - r - Decimal(delta)).quantize(CENTAVO)
    falta = -sum((n for n in ns if n < CERO), CERO)
    if falta > CERO:
        ns = [max(n, CERO) for n in ns]
        recortes = repartir_por_cuotas(min(falta, sum(ns, CERO)), ns)
        ns = [n - q for n, q in zip(ns, recortes)] if recortes else ns
    suma_n = sum(ns, CERO).quantize(CENTAVO)
    mi_costo = min(max(c_total, CERO), suma_n).quantize(CENTAVO)
    if suma_n > CERO and mi_costo > CERO:
        costos = repartir_por_cuotas(mi_costo, ns)
    else:
        costos = [CERO] * len(ns)
    pares = [(n - c).quantize(CENTAVO) for n, c in zip(ns, costos)]
    de_mas = (-c_total).quantize(CENTAVO) if delta > CERO and c_total < CERO else CERO
    return PlanMedios(tuple(costos), tuple(pares), de_mas)


def buscar_anotaciones(
    db: Session, gasto_id: UUID, pid: UUID, usuario_id: Optional[UUID] = None
) -> list[AnotacionDivision]:
    """Anotaciones del participante (y usuario) para ese gasto, ordenadas por medio."""
    cond = [AnotacionDivision.gasto_id == gasto_id, AnotacionDivision.participante_id == pid]
    if usuario_id is not None:
        cond.append(AnotacionDivision.usuario_id == usuario_id)
    return list(
        db.scalars(select(AnotacionDivision).where(*cond).order_by(AnotacionDivision.medio.asc())).all()
    )


def normalizar_entrada_pagos(
    mi_pago: Any, mis_pagos: Any, resto_sin_anotar: bool, sin_cambio: object
) -> Any:
    """Devuelve SIN_CAMBIO o (lista_de_datos_pago, resto_sin_anotar) desde mi_pago / mis_pagos."""
    if mis_pagos is not sin_cambio and mis_pagos is not None:
        lista = [ac.normalizar_pago(m) for m in mis_pagos]
        limpios = [d for d in lista if d is not None]
        if limpios and resto_sin_anotar:
            limpios[0]["resto_sin_anotar"] = True
        return limpios, bool(resto_sin_anotar)
    if mi_pago is not sin_cambio:
        if mi_pago is None:
            return [], False
        dato = ac.normalizar_pago(mi_pago)
        return ([dato] if dato is not None else []), False
    if mis_pagos is None:
        return [], False
    return sin_cambio


def _validar_suma_medios(
    lista: list[dict[str, Any]], monto_p: Decimal, resto: bool, *, restaurando: bool
) -> list[dict[str, Any]]:
    """Controla que los montos sumen P (o menos con resto_sin_anotar)."""
    if not lista:
        return []
    con_monto = [d for d in lista if "monto" in d]
    if not con_monto:
        return lista
    suma = sum((Decimal(str(d["monto"])).quantize(CENTAVO) for d in lista), CERO).quantize(CENTAVO)
    if suma > monto_p or (suma < monto_p and not resto):
        if restaurando:
            return []
        raise ErrorDivision(errores.MEDIOS_NO_SUMAN, 400)
    return lista


def _monto_de_medio(dato: dict[str, Any], monto_p: Decimal) -> Decimal:
    return Decimal(str(dato["monto"])).quantize(CENTAVO) if "monto" in dato else monto_p


def extraer_previos(
    db: Session,
    anots: Sequence[AnotacionDivision],
    gasto: GastoDivision,
    categoria_antes: Optional[tuple[Optional[str], Optional[str]]],
) -> dict[str, Any]:
    """Lee por medio datos_pago, reintegro guardado, prepago vivo, categoría y marca de reintegro."""
    previos: dict[int, dict[str, Any]] = {}
    guardados: dict[int, Optional[dict[str, Any]]] = {}
    prepagadas: dict[int, bool] = {}
    prepagos: dict[int, Optional[str]] = {}
    cuotas_pagadas: dict[int, list[dict[str, Any]]] = {}
    elegidas = {a.medio: cg.categorias_elegidas(db, a, gasto, categoria_antes) for a in anots}
    recibe_idx: Optional[int] = None
    for a in anots:
        p = dict(a.datos_pago) if a.datos_pago else {}
        p.pop("reintegro_de_mas", None)
        p.pop("descuento_de_mas", None)
        p.pop("categorias", None)
        for clave in ("cuenta_del_par", "cuenta_reintegro_de_mas", "cuenta_descuento_de_mas"):
            p.pop(clave, None)
        guardados[a.medio] = p.pop("reintegro", None)
        prepagadas[a.medio] = bool(p.pop("prepagada", False))
        prepagos[a.medio] = ac.prepago_vivo(db, p)
        cp = p.pop("cuotas_pagadas", None)
        if cp:
            cuotas_pagadas[a.medio] = list(cp)
        if p.get("recibe_reintegro"):
            recibe_idx = a.medio
        previos[a.medio] = p
    return {
        "previos": previos,
        "guardados": guardados,
        "prepagadas": prepagadas,
        "prepagos": prepagos,
        "cuotas_pagadas": cuotas_pagadas,
        "elegidas": elegidas,
        "categorias": {i: cg.categoria_de_compra(db, e, gasto) for i, e in elegidas.items()},
        "presupuestos": {
            a.medio: cg.presupuesto_de_compra(db, a.usuario_id, elegidas[a.medio]) for a in anots
        },
        "recibe_idx": recibe_idx,
    }


def resolver_lista_objetivo(
    pagos_entrada: Any,
    sin_cambio: object,
    monto_p: Decimal,
    info: dict[str, Any],
    *,
    restaurando: bool,
) -> tuple[list[dict[str, Any]], dict[int, Optional[dict[str, Any]]]]:
    """Arma la lista de medios a anotar y valida que sus montos cierren con P."""
    if monto_p <= CERO:
        return [], {}
    if pagos_entrada is sin_cambio:
        previos = info["previos"]
        # Lo prepagado ya salió de la cuenta: al restaurar no se vuelve a crear ninguna compra.
        hay_prepagada = any(info["prepagadas"].values())
        lista = [] if hay_prepagada else [dict(previos[i]) for i in sorted(previos) if previos[i]]
        resto = bool(previos.get(0, {}).get("resto_sin_anotar"))
        lista = _validar_suma_medios(lista, monto_p, resto, restaurando=restaurando)
        return lista, info["guardados"]
    lista_in, resto_in = pagos_entrada
    lista = _validar_suma_medios(
        [dict(d) for d in lista_in], monto_p, resto_in, restaurando=False
    )
    return lista, {}


def controlar_guardas_previas(
    gasto: GastoDivision,
    p: ParticipanteDivision,
    anots: Sequence[AnotacionDivision],
    lista: list[dict[str, Any]],
    prepagos: dict[int, Optional[str]],
) -> None:
    """Aplica por medio las guardas de enganchada con reintegro repartido y compra prepagada."""
    nuevos_tx = {d.get("transaccion_id") for d in lista if d.get("transaccion_id")}
    por_medio = {a.medio: a for a in anots}
    for a in anots:
        if (
            a.transaccion_id is not None
            and not a.transaccion_creada
            and es_repartido_de(gasto, p.id)
            and (len(anots) == 1 or (a.datos_pago or {}).get("recibe_reintegro"))
            and str(a.transaccion_id) not in nuevos_tx
        ):
            raise ErrorDivision(errores.PAGO_CON_REINTEGRO, 400)
    crea_compra = any(not d.get("transaccion_id") for d in lista)
    for medio, prepago in prepagos.items():
        if (
            prepago is not None and crea_compra and prepago not in nuevos_tx
            and not por_medio[medio].transaccion_creada
        ):
            raise ErrorDivision(errores.PAGO_YA_PREPAGADO, 400)


def resolver_formas_y_conservar(
    db: Session,
    usuario_id: UUID,
    gasto: GastoDivision,
    monto_p: Decimal,
    lista: list[dict[str, Any]],
    anots: Sequence[AnotacionDivision],
    previos: dict[int, dict[str, Any]],
    *,
    restaurando: bool,
) -> tuple[dict[int, Transaccion], dict[int, tuple[UUID, Optional[UUID], MetodoPago, int]], bool]:
    """Determina qué compras creadas se conservan y valida las formas de pago nuevas."""
    por_medio = {a.medio: a for a in anots}
    conservar: dict[int, Transaccion] = {}
    formas: dict[int, tuple[UUID, Optional[UUID], MetodoPago, int]] = {}
    fallo = False
    for i, d in enumerate(lista):
        if d.get("transaccion_id"):
            continue
        monto_i = _monto_de_medio(d, monto_p)
        vieja = por_medio.get(i)
        cand = (
            db.get(Transaccion, vieja.transaccion_id)
            if vieja is not None and vieja.transaccion_creada and vieja.transaccion_id
            else None
        )
        if not _misma_plata(cand, monto_i, gasto):
            cand = None
        if cand is not None and _mismo_pago(d, previos.get(i, {})):
            conservar[i] = cand
            continue
        try:
            forma = ac.resolver_forma_pago(db, usuario_id, d, gasto.moneda)
        except ErrorDivision:
            if not restaurando:
                raise
            fallo = True
            break
        formas[i] = forma
        if cand is not None and _misma_forma(db, cand, forma):
            conservar[i] = cand
    return conservar, formas, fallo


def preparar_anotaciones_activas(
    db: Session,
    grupo: GrupoDivision,
    gasto: GastoDivision,
    p: ParticipanteDivision,
    anots: Sequence[AnotacionDivision],
    lista: list[dict[str, Any]],
    conservar: dict[int, Transaccion],
    prepagos: dict[int, Optional[str]],
    fechas_por_medio: dict[int, Any],
) -> list[AnotacionDivision]:
    """Asegura las anotaciones 0..N-1, guarda datos_pago y borra las que sobran."""
    cantidad = max(1, len(lista))
    por_medio = {a.medio: a for a in anots}
    activas: list[AnotacionDivision] = []
    for i in range(cantidad):
        datos_i = dict(lista[i]) if i < len(lista) else None
        if i in conservar and fechas_por_medio.get(i):
            datos_i = {**(datos_i or {}), "fechas_prepago": fechas_por_medio[i]}
        if prepagos.get(i) is not None:
            datos_i = {**(datos_i or {}), "prepago_id": prepagos[i]}
        anot = por_medio.get(i)
        if anot is None:
            anot = AnotacionDivision(
                grupo_id=grupo.id,
                participante_id=p.id,
                usuario_id=p.usuario_id,
                gasto_id=gasto.id,
                medio=i,
                estado=ANOTACION_ANOTADO,
                anotar=True,
                datos_pago=datos_i,
            )
            db.add(anot)
            db.flush()
        else:
            anot.anotar = True
            anot.datos_pago = datos_i
        activas.append(anot)
    for a in anots:
        if a.medio < cantidad:
            continue
        if prepagos.get(a.medio) is None:
            db.delete(a)
        else:  # Queda anotado qué movimiento la prepagó, para no contar esa plata dos veces.
            a.datos_pago = {"prepago_id": prepagos[a.medio]}
    db.flush()
    return activas


def crear_o_enganchar_compras(
    db: Session,
    grupo: GrupoDivision,
    gasto: GastoDivision,
    usuario_id: UUID,
    monto_p: Decimal,
    lista: list[dict[str, Any]],
    activas: list[AnotacionDivision],
    conservar: dict[int, Transaccion],
    formas: dict[int, tuple[UUID, Optional[UUID], MetodoPago, int]],
    categorias: dict[int, tuple[Optional[UUID], Optional[UUID]]],
    cat_default: tuple[Optional[UUID], Optional[UUID]],
    presupuestos: dict[int, tuple[Optional[UUID], bool]],
    *,
    restaurando: bool,
) -> tuple[list[Transaccion], list[Decimal], bool]:
    """Valida todas las enganchadas y luego crea/engancha las compras de cada medio."""
    enganchadas: dict[int, Transaccion] = {}
    for i, d in enumerate(lista):
        if not d.get("transaccion_id"):
            continue
        monto_i = _monto_de_medio(d, monto_p)
        try:
            enganchadas[i] = _validar_enganchada(
                db, usuario_id, UUID(d["transaccion_id"]), gasto, monto_i
            )
        except ErrorDivision:
            if not restaurando:
                raise
            return [], [], True

    compras: list[Transaccion] = []
    montos: list[Decimal] = []
    desc_compra = f"{gasto.descripcion} ({grupo.nombre})"
    for i, d in enumerate(lista):
        monto_i = _monto_de_medio(d, monto_p)
        anot_i = activas[i]
        if i in enganchadas:
            compra = enganchadas[i]
            compra.anotacion_division_id = anot_i.id
            anot_i.transaccion_id = compra.id
            anot_i.transaccion_creada = False
            anot_i.cuenta_id = compra.billetera_id
        else:
            cat_i, subcat_i = categorias.get(i, cat_default)
            compra = conservar.get(i)
            if compra is None:
                compra = ac.crear_compra(
                    db, usuario_id, desc_compra, monto_i, gasto.moneda, gasto.fecha,
                    cat_i, subcat_i, formas[i], anot_i.id, presupuestos.get(i, (None, False)),
                )
            else:
                ac.actualizar_descripcion_compra(db, compra, desc_compra)
                if (compra.categoria_id, compra.subcategoria_id) != (cat_i, subcat_i):
                    ac.cambiar_categoria_compra(db, compra, cat_i, subcat_i)
            anot_i.transaccion_id = compra.id
            anot_i.transaccion_creada = True
            anot_i.cuenta_id = compra.billetera_id
        compras.append(compra)
        montos.append(monto_i)
    return compras, montos, False
