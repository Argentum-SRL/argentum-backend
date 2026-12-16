# -*- coding: utf-8 -*-
"""
Avisos de cada cuenta (decisiones 16A, 1A y 2A del 10/12/2026, paso V6). Solo web.

Cuatro avisos, calculados en el momento y sin guardar nada:
- no_rinde: cuenta en pesos al 0% (sin tasa propia ni del catálogo). Un apartado avisa por
  todo su saldo; una cuenta del día a día, solo por lo que pasa de lo que se gasta en un mes
  (la mediana de los gastos en pesos de hasta 6 meses terminados; sin ese dato no avisa).
- tope: la parte del saldo por encima del tope de la tasa, cuando llega al 1% del tope.
- inflacion: cuenta en pesos que rinde algo, pero por mes menos que la inflación esperada
  del mes que viene (la misma que usan los consejos). El plazo fijo no entra.
- mantenimiento: cuenta en pesos con comisiones del banco (Banco > Comisiones) en 2 de los
  últimos 3 meses (este y los 2 anteriores).
Efectivo, plazo fijo, cuentas de inversión y archivadas no tienen avisos.
La campana recibe como mucho un aviso por mes: el que representa más plata (avisar_del_mes).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable
from uuid import UUID

from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from app.core.entidades import entidad_de_billetera, opciones_de_entidad
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria
from app.models.subcategoria import Subcategoria
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.services import definiciones_service, plazo_fijo_service
from app.services.tasas_service import tasa_efectiva, ultimas_tasas
from app.utils.finanzas import mediana
from app.services.textos_avisos_web import (
    texto_aviso_cuenta,
    texto_cuenta_inflacion,
    texto_cuenta_mantenimiento,
    texto_cuenta_no_rinde,
    texto_cuenta_tope,
)
from app.utils.formato import formatear_monto

CERO = Decimal("0")
CIEN = Decimal("100")
DOCE = Decimal("12")
TOPE_MINIMO = Decimal("0.01")  # 1% del tope (decisión 2A)
MESES_MANTENIMIENTO = 3
MESES_CON_COBRO = 2
TIPOS = ("tope", "inflacion", "no_rinde", "mantenimiento")


@dataclass(frozen=True)
class AvisoCuenta:
    """Un aviso de una cuenta: texto para su detalle y monto de plata que representa."""

    billetera_id: UUID
    tipo: str
    texto: str
    monto: Decimal
    moneda: str
    # Montos y porcentajes ya formateados para el aviso de la campana (texto_aviso_cuenta)
    piezas: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Funciones puras
# ---------------------------------------------------------------------------


def redondear(x: Decimal, moneda: str = "ARS") -> Decimal:
    """Pesos: a 1.000 desde 100.000 y a 100 por debajo; dólares: al entero."""
    if moneda == "USD":
        return x.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    paso = Decimal("1000") if abs(x) >= Decimal("100000") else Decimal("100")
    return (x / paso).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * paso


def monto_txt(x: Decimal, moneda: str = "ARS") -> str:
    """Monto redondeado y sin decimales."""
    return formatear_monto(redondear(x, moneda), moneda, con_decimales=False)


def porcentaje_txt(x: Decimal) -> str:
    """Porcentaje con un decimal y coma: 1,9 (sin el ,0: 2)."""
    texto = str(x.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)).replace(".", ",")
    return texto[:-2] if texto.endswith(",0") else texto


def plata_que_no_rinde(
    saldo: Decimal, es_apartado: bool, gasto_mes: Decimal | None
) -> Decimal:
    """Parte del saldo de una cuenta al 0% que se avisa (0 si no corresponde)."""
    if saldo <= CERO:
        return CERO
    if es_apartado:
        return saldo
    if gasto_mes is None or gasto_mes <= CERO:
        return CERO
    return max(saldo - gasto_mes, CERO)


def texto_no_rinde(monto: Decimal) -> str:
    return texto_cuenta_no_rinde(monto_txt(monto))


def exceso_tope(saldo: Decimal, tope: Decimal | None) -> Decimal:
    """Lo que pasa del tope si llega al 1% del tope; si no, 0."""
    if tope is None or tope <= CERO:
        return CERO
    exceso = saldo - tope
    if exceso <= CERO or exceso < tope * TOPE_MINIMO:
        return CERO
    return exceso


def texto_tope(exceso: Decimal, tope: Decimal, moneda: str) -> str:
    return texto_cuenta_tope(monto_txt(exceso, moneda), monto_txt(tope, moneda))


def perdida_inflacion(
    saldo: Decimal, tope: Decimal | None, tna: Decimal, inflacion_mes: Decimal | None
) -> tuple[Decimal, Decimal] | None:
    """
    (rinde por mes en %, pérdida por mes) si la cuenta rinde menos que la inflación esperada;
    la base es el saldo hasta el tope. None si no pierde o la pérdida redondeada es 0.
    """
    if inflacion_mes is None or tna <= CERO or saldo <= CERO:
        return None
    rinde_mes = tna / DOCE
    if rinde_mes >= inflacion_mes:
        return None
    base = min(saldo, tope) if tope is not None and tope > CERO else saldo
    perdida = base * (inflacion_mes - rinde_mes) / CIEN
    if redondear(perdida) <= CERO:
        return None
    return rinde_mes, perdida


def piezas_inflacion(rinde_mes: Decimal, inflacion_mes: Decimal, perdida: Decimal) -> tuple:
    return porcentaje_txt(rinde_mes), porcentaje_txt(inflacion_mes), monto_txt(perdida)


def texto_inflacion(rinde_mes: Decimal, inflacion_mes: Decimal, perdida: Decimal) -> str:
    return texto_cuenta_inflacion(*piezas_inflacion(rinde_mes, inflacion_mes, perdida))


def costo_mantenimiento(cobros_por_mes: list[Decimal]) -> Decimal | None:
    """Promedio por mes con cobro si hubo comisiones en 2 de los 3 meses; si no, None."""
    con_cobro = [c for c in cobros_por_mes if c > CERO]
    if len(con_cobro) < MESES_CON_COBRO:
        return None
    return sum(con_cobro, CERO) / Decimal(len(con_cobro))


def texto_mantenimiento(por_mes: Decimal) -> str:
    return texto_cuenta_mantenimiento(monto_txt(por_mes), monto_txt(por_mes * DOCE))


def texto_campana(aviso: AvisoCuenta, cuenta: str) -> str:
    """Texto del aviso de la campana (N19): el primer renglón nombra la cuenta."""
    return texto_aviso_cuenta(aviso.tipo, cuenta, *aviso.piezas)


def elegir_para_campana(avisos: list[AvisoCuenta]) -> AvisoCuenta | None:
    """El aviso que representa más plata (primero los de pesos)."""
    if not avisos:
        return None
    return max(avisos, key=lambda a: (a.moneda == "ARS", a.monto))


# ---------------------------------------------------------------------------
# Con base (solo lectura)
# ---------------------------------------------------------------------------


def _moneda(b: Billetera) -> str:
    m = b.moneda.value if hasattr(b.moneda, "value") else str(b.moneda)
    return str(m).upper()


def cuentas_con_avisos(db: Session, usuario_id: UUID) -> list[Billetera]:
    """Cuentas activas que pueden tener avisos (sin efectivo, inversión ni plazo fijo)."""
    cuentas = db.execute(
        select(Billetera)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
        )
        .order_by(Billetera.nombre, Billetera.id)
    ).scalars().all()
    return [
        c
        for c in cuentas
        if not c.es_efectivo
        and not definiciones_service.es_billetera_de_inversion(c)
        and not plazo_fijo_service.es_plazo_fijo(c)
    ]


def _tasa(db: Session, cuenta: Billetera, hoy: date):
    """Tasa efectiva de hoy de la cuenta (la misma regla que el rendimiento estimado)."""
    _, _, claves = opciones_de_entidad(entidad_de_billetera(cuenta))
    tasas = ultimas_tasas(db, claves) if claves else {}
    return tasa_efectiva(cuenta, tasas, Decimal(str(cuenta.saldo_actual or 0)), hoy)


def gasto_de_un_mes(db: Session, usuario: Usuario, hoy: date) -> Decimal | None:
    """Mediana de los gastos en pesos de hasta 6 meses terminados con datos."""
    from app.services.analisis_resumen_service import obtener_resumen_analisis

    res = obtener_resumen_analisis(
        db, usuario, moneda_modo="solo_ars", cantidad_ciclos=7, hoy=hoy
    )
    serie = res.get("serie_ciclos", []) or []
    terminados = [c for c in serie if not c.get("es_actual")][-6:]
    gastos = [
        Decimal(str(c["gastos"]))
        for c in terminados
        if not c.get("sin_datos") and c.get("gastos") is not None
    ]
    gastos = [g for g in gastos if g > CERO]
    return mediana(gastos) if gastos else None


def _mes_menos(hoy: date, n: int) -> tuple[int, int]:
    total = hoy.year * 12 + (hoy.month - 1) - n
    return total // 12, total % 12 + 1


def comisiones_por_mes(
    db: Session, usuario_id: UUID, cuenta_id: UUID, hoy: date
) -> list[Decimal]:
    """Comisiones del banco (gasto) de la cuenta en este mes y los 2 anteriores."""
    desde_y, desde_m = _mes_menos(hoy, MESES_MANTENIMIENTO - 1)
    desde = date(desde_y, desde_m, 1)
    filas = db.execute(
        select(
            extract("year", Transaccion.fecha),
            extract("month", Transaccion.fecha),
            func.sum(Transaccion.monto),
        )
        .join(Subcategoria, Transaccion.subcategoria_id == Subcategoria.id)
        .join(Categoria, Subcategoria.categoria_id == Categoria.id)
        .where(
            Transaccion.billetera_id == cuenta_id,
            func.lower(Categoria.nombre) == "banco",
            func.lower(Subcategoria.nombre) == "comisiones",
            definiciones_service.condicion_gasto(usuario_id, desde=desde, hasta=hoy, hoy=hoy),
        )
        .group_by(extract("year", Transaccion.fecha), extract("month", Transaccion.fecha))
    ).all()
    por_mes = {(int(y), int(m)): Decimal(str(s or 0)) for y, m, s in filas}
    return [
        por_mes.get(_mes_menos(hoy, n), CERO) for n in range(MESES_MANTENIMIENTO)
    ]


def avisos_de_usuario(
    db: Session,
    usuario: Usuario,
    hoy: date,
    inflacion_mes: Callable[[], Decimal | None] | None = None,
) -> list[AvisoCuenta]:
    """
    Avisos de todas las cuentas del usuario, en el orden de TIPOS dentro de cada cuenta.
    inflacion_mes devuelve la inflación esperada del mes que viene (en %); por defecto la
    busca con inflacion_esperada (solo base). El gasto de un mes se busca una sola vez y
    solo si hace falta.
    """
    cache: dict[str, Decimal | None] = {}

    def gasto() -> Decimal | None:
        if "gasto" not in cache:
            cache["gasto"] = gasto_de_un_mes(db, usuario, hoy)
        return cache["gasto"]

    def inflacion() -> Decimal | None:
        if "inf" not in cache:
            if inflacion_mes is not None:
                cache["inf"] = inflacion_mes()
            else:
                from app.services.inflacion_esperada_service import inflacion_esperada

                inf = inflacion_esperada(db, hoy, 1)
                cache["inf"] = inf.tasas[0] if inf is not None and inf.tasas else None
        return cache["inf"]

    avisos: list[AvisoCuenta] = []
    for c in cuentas_con_avisos(db, usuario.id):
        avisos.extend(_avisos_de_cuenta(db, usuario.id, c, hoy, gasto, inflacion))
    return avisos


def _al_cero(tasa) -> bool:
    """
    La cuenta no rinde nada: tasa manual en 0 o sin tasa y sin fuente automática (VE: una
    caja de ahorro de banco sin fuente cuenta como 0%). Con fuente pero sin dato o con el
    dato viejo no se sabe cuánto rinde: no avisa.
    """
    if tasa.tna is not None:
        return Decimal(str(tasa.tna)) == CERO and not tasa.vieja
    return tasa.clave is None and not tasa.vieja


def _avisos_de_cuenta(db, usuario_id, c, hoy, gasto, inflacion) -> list[AvisoCuenta]:
    moneda = _moneda(c)
    saldo = Decimal(str(c.saldo_actual or 0))
    tasa = _tasa(db, c, hoy)
    res: list[AvisoCuenta] = []
    tna = tasa.tna if tasa.tna is not None and not tasa.vieja else None
    if tna is not None and tna > CERO:
        exceso = exceso_tope(saldo, tasa.tope)
        if exceso > CERO:
            res.append(
                AvisoCuenta(
                    c.id, "tope", texto_tope(exceso, tasa.tope, moneda), exceso, moneda,
                    (monto_txt(exceso, moneda),),
                )
            )
        if moneda == "ARS":
            inf = inflacion()
            perdida = perdida_inflacion(saldo, tasa.tope, Decimal(str(tna)), inf)
            if perdida is not None:
                rinde, p = perdida
                base = min(saldo, tasa.tope) if tasa.tope else saldo
                res.append(
                    AvisoCuenta(
                        c.id, "inflacion", texto_inflacion(rinde, inf, p), base, moneda,
                        piezas_inflacion(rinde, inf, p),
                    )
                )
    elif moneda == "ARS" and _al_cero(tasa):
        es_apartado = definiciones_service.es_apartado(c)
        gasto_mes = None if es_apartado or saldo <= CERO else gasto()
        monto = plata_que_no_rinde(saldo, es_apartado, gasto_mes)
        if redondear(monto) > CERO:
            res.append(
                AvisoCuenta(
                    c.id, "no_rinde", texto_no_rinde(monto), monto, moneda, (monto_txt(monto),)
                )
            )
    if moneda == "ARS":
        por_mes = costo_mantenimiento(comisiones_por_mes(db, usuario_id, c.id, hoy))
        if por_mes is not None and redondear(por_mes) > CERO:
            res.append(
                AvisoCuenta(
                    c.id, "mantenimiento", texto_mantenimiento(por_mes), por_mes * DOCE, moneda,
                    (monto_txt(por_mes), monto_txt(por_mes * DOCE)),
                )
            )
    return res


def avisar_del_mes(db: Session, usuario: Usuario, hoy: date, commit: bool = True) -> bool:
    """
    Campana (decisión 1A): como mucho un aviso por mes, el que representa más plata.
    El grupo AVISO_CUENTA_AAAAMM evita un segundo aviso en el mismo mes. Devuelve si creó uno.
    """
    from app.models.notificacion import NivelNotificacion, Notificacion, TipoNotificacion
    from app.services.notificacion_service import crear_notificacion

    grupo = f"AVISO_CUENTA_{hoy:%Y%m}"
    ya = db.execute(
        select(Notificacion.id).where(
            Notificacion.usuario_id == usuario.id,
            Notificacion.grupo_agrupacion == grupo,
        ).limit(1)
    ).scalar_one_or_none()
    if ya is not None:
        return False
    aviso = elegir_para_campana(avisos_de_usuario(db, usuario, hoy))
    if aviso is None:
        return False
    cuenta = db.get(Billetera, aviso.billetera_id)
    notif = crear_notificacion(
        db=db,
        usuario_id=usuario.id,
        tipo=TipoNotificacion.AVISO_CUENTA,
        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
        mensaje=texto_aviso_cuenta(aviso.tipo, cuenta.nombre_visible, *aviso.piezas),
        entidad_tipo="billetera",
        entidad_id=cuenta.id,
        deep_link=f"/app/billeteras/{cuenta.id}",
        canal_web=True,
        canal_whatsapp=False,
        grupo_agrupacion_override=grupo,
        commit=commit,
    )
    return notif is not None

