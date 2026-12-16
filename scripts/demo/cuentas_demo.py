# -*- coding: utf-8 -*-
"""
scripts/demo/cuentas_demo.py — Varias cuentas de Lucía Demo (paso V7 del bloque "varias cuentas").

Suma a la demo lo que trae el bloque, con los servicios oficiales de la app:
- Mercado Pago con dos apartados: "Mudanza" (para la meta Mudanza; recibe $100.000 de Galicia
  el día 27) y "Verdulería" (recibe $70.000 de Galicia el día 26 y de ahí salen las compras
  de verdulería de los sábados: la app deduce que es plata para gastar).
- Galicia con un plazo fijo de $1.000.000 a 30 días desde el 27/10/2026, unido a la meta
  Mudanza. Cada vez que corre el generador renueva los que vencieron hasta hoy, como hace la
  persona con "Lo renové" (la tasa de hoy del banco si hay dato; si no, la de antes).
- Meta "Mudanza" ($3.000.000) respaldada por el apartado y el plazo fijo.
- Compras en cuotas sin tarjeta (Mercado Crédito) desde la cuenta de Mercado Pago, con un pase
  de Galicia el día antes de cada cuota para que la cuenta no quede en negativo.

Todo arranca después del 24/10/2026 (los ciclos que controla el oráculo de la demo no cambian)
y nada se crea dos veces: --ponerse-al-dia sobre una demo vieja agrega solo lo que falta.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable, ContextManager, List, Optional

from dateutil.relativedelta import relativedelta
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera, ModalidadPlazoFijo, TipoCuenta
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.contenedor import Contenedor
from app.models.cuota import Cuota
from app.models.meta import Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda, Usuario
from app.schemas.meta import MetaCreate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    meta_service,
    metas_cuentas_service,
    plazo_fijo_vencimiento_service,
    transaccion_service,
    transferencia_service,
)
from app.services.billetera_alta_service import crear_apartado_wpp, crear_plazo_fijo_wpp
from scripts.demo.persona import FECHA_FIN_FUTURO, SEMILLA_DEMO
from scripts.demo.resumen import fecha_a_utc_12_argentina

# Plan V7 (montos y fechas fijos: la demo es determinística)
INICIO_V7 = date(2026, 10, 25)
META_MUDANZA = "Mudanza"
OBJETIVO_MUDANZA = Decimal("3000000.00")
APARTADO_MUDANZA = "Mudanza"
APORTE_MUDANZA = Decimal("100000.00")
APARTADO_VERDULERIA = "Verdulería"
PASE_VERDULERIA = Decimal("70000.00")
PLAZO_FIJO = "Plazo fijo"
PF_INICIO = date(2026, 10, 27)
PF_MONTO = Decimal("1000000.00")
PF_DIAS = 30
PF_TNA = Decimal("29.00")
NOTA_MUDANZA = "Ahorro para la mudanza"
NOTA_VERDULERIA = "Para la verdulería"
NOTA_CUOTA_MC = "Para la cuota de Mercado Crédito"
DESCRIPCION_VERDULERIA = "Verdulería del barrio"
# (descripción, fecha de compra, total, cantidad de cuotas)
COMPRAS_MERCADO_CREDITO = (
    ("Aire acondicionado", date(2026, 10, 28), Decimal("540000.00"), 6),
    ("Colchón", date(2027, 4, 15), Decimal("360000.00"), 6),
)


@dataclass
class CuentasDemo:
    """Cuentas y meta del paso V7 (None si la demo no las pudo armar)."""

    meta_mudanza: Optional[Meta] = None
    mudanza: Optional[Billetera] = None
    verduleria: Optional[Billetera] = None
    plazo_fijo: Optional[Billetera] = None
    renovaciones: int = 0
    cuentas: List[Billetera] = field(default_factory=list)


def meses_v7(hasta: date) -> List[tuple[int, int]]:
    """(año, mes) desde octubre de 2026 hasta el mes de `hasta` inclusive."""
    res, cur = [], date(2026, 10, 1)
    while cur <= hasta:
        res.append((cur.year, cur.month))
        cur += relativedelta(months=1)
    return res


def sabados_verduleria() -> List[tuple[date, Decimal]]:
    """Compras de verdulería de cada sábado desde el 31/10/2026 (semilla propia)."""
    rng = random.Random(SEMILLA_DEMO + 7)
    res, cur = [], date(2026, 10, 31)
    while cur <= FECHA_FIN_FUTURO:
        res.append((cur, Decimal(rng.randint(11000, 14000))))
        cur += timedelta(days=7)
    return res


def primera_cuota(fecha_compra: date) -> date:
    """La primera cuota sin tarjeta sale un mes después de la compra (la app la corre a día hábil)."""
    return fecha_compra + relativedelta(months=1)


def _contenedor(db: Session, cuenta: Billetera) -> Optional[Contenedor]:
    if cuenta is None or cuenta.estado != EstadoBilletera.ACTIVA:
        return None
    return db.get(Contenedor, cuenta.contenedor_id)


def _cuenta_en(db: Session, contenedor_id, nombre: str, tipo: TipoCuenta) -> Optional[Billetera]:
    """La cuenta original del generador con ese nombre y tipo dentro de la billetera."""
    return db.execute(
        select(Billetera)
        .where(
            Billetera.contenedor_id == contenedor_id,
            func.lower(Billetera.nombre) == nombre.lower(),
            Billetera.tipo_cuenta == tipo,
        )
        .order_by(Billetera.fecha_creacion, Billetera.id)
    ).scalars().first()


def _subcategoria(db: Session, cat_nombre: str, sub_nombre: str) -> tuple:
    """Categoría y subcategoría de egreso del árbol de la app (las crea si faltan)."""
    c = db.execute(
        select(Categoria).where(func.lower(Categoria.nombre) == cat_nombre.lower())
    ).scalars().first()
    if c is None:
        c = Categoria(nombre=cat_nombre, tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
        db.add(c)
        db.flush()
    s = db.execute(
        select(Subcategoria).where(
            Subcategoria.categoria_id == c.id,
            func.lower(Subcategoria.nombre) == sub_nombre.lower(),
        )
    ).scalars().first()
    if s is None:
        s = Subcategoria(categoria_id=c.id, nombre=sub_nombre)
        db.add(s)
        db.flush()
    return c, s


def _meta_mudanza(db: Session, usuario: Usuario) -> Meta:
    m = db.execute(
        select(Meta)
        .where(Meta.usuario_id == usuario.id, func.lower(Meta.nombre) == META_MUDANZA.lower())
        .order_by(Meta.fecha_creacion, Meta.id)
    ).scalars().first()
    if m is None:
        m = meta_service.crear_meta(
            db, usuario.id,
            MetaCreate(nombre=META_MUDANZA, monto_objetivo=OBJETIVO_MUDANZA, moneda=Moneda.ARS),
        )
        m.fecha_creacion = fecha_a_utc_12_argentina(PF_INICIO)
        db.flush()
    return m


def _apartado(db: Session, usuario: Usuario, cont: Contenedor, nombre: str, desde: date) -> Billetera:
    b = _cuenta_en(db, cont.id, nombre, TipoCuenta.APARTADO)
    if b is None:
        b = crear_apartado_wpp(
            db, usuario.id, cont, nombre, Moneda.ARS, Decimal("0"),
            commit=False, sin_punto_partida=True,
        )
        b.fecha_creacion = fecha_a_utc_12_argentina(desde)
        db.flush()
    return b


def _plazo_fijo(db: Session, usuario: Usuario, cont: Contenedor, fijar_hoy) -> Billetera:
    b = _cuenta_en(db, cont.id, PLAZO_FIJO, TipoCuenta.INVERSION)
    if b is None:
        with fijar_hoy(PF_INICIO):
            b = crear_plazo_fijo_wpp(
                db, usuario.id, cont, PLAZO_FIJO, Moneda.ARS, PF_MONTO, PF_TNA,
                PF_INICIO + timedelta(days=PF_DIAS), ModalidadPlazoFijo.TRADICIONAL,
                commit=False,
            )
        b.fecha_creacion = fecha_a_utc_12_argentina(PF_INICIO)
        b.fecha_ultimo_rendimiento = fecha_a_utc_12_argentina(PF_INICIO)
        db.flush()
    return b


def _renovar_vencidos(db: Session, usuario: Usuario, pf: Billetera, hoy: date, fijar_hoy) -> int:
    """Renueva por 30 días cada vencimiento que ya llegó (como "Lo renové")."""
    n = 0
    while pf.pf_fecha_vencimiento is not None and pf.pf_fecha_vencimiento <= hoy:
        vence = pf.pf_fecha_vencimiento
        with fijar_hoy(vence):
            plazo_fijo_vencimiento_service.renovar(
                db, usuario.id, pf, hoy=vence, dias=PF_DIAS, commit=False
            )
        n += 1
    return n


def _unir(db: Session, usuario: Usuario, meta: Meta, cuenta: Billetera) -> None:
    existe = db.execute(
        select(MetaCuenta.id).where(MetaCuenta.billetera_id == cuenta.id)
    ).first()
    if existe is None:
        metas_cuentas_service.unir_cuenta(
            db, usuario.id, meta.id, cuenta.id, plata_ya_en_cuenta=None, commit=False
        )


def _pase(db: Session, usuario: Usuario, origen: Billetera, destino: Billetera,
          monto: Decimal, f: date, nota: str, fijar_hoy) -> None:
    existe = db.execute(
        select(TransferenciaInterna.id).where(
            TransferenciaInterna.usuario_id == usuario.id,
            TransferenciaInterna.billetera_origen_id == origen.id,
            TransferenciaInterna.billetera_destino_id == destino.id,
            TransferenciaInterna.fecha == f,
            TransferenciaInterna.notas == nota,
        )
    ).first()
    if existe is not None:
        return
    with fijar_hoy(f):
        transferencia_service.crear_transferencia(
            db, usuario.id,
            TransferenciaInternaCreate(
                billetera_origen_id=origen.id, billetera_destino_id=destino.id,
                monto=monto, moneda=Moneda.ARS, fecha=f, notas=nota,
            ),
        )


def _gasto_existe(db: Session, usuario: Usuario, f: date, descripcion: str) -> bool:
    return db.execute(
        select(Transaccion.id).where(
            Transaccion.usuario_id == usuario.id,
            Transaccion.fecha == f,
            Transaccion.descripcion == descripcion,
        )
    ).first() is not None


def _verduleria(db: Session, usuario: Usuario, apartado: Billetera) -> None:
    cat, sub = _subcategoria(db, "Alimentación", "Verdulería")
    for f, monto in sabados_verduleria():
        if _gasto_existe(db, usuario, f, DESCRIPCION_VERDULERIA):
            continue
        transaccion_service.crear_transaccion(
            db, usuario.id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO, monto=monto, moneda=Moneda.ARS, fecha=f,
                descripcion=DESCRIPCION_VERDULERIA, categoria_id=cat.id, subcategoria_id=sub.id,
                metodo_pago=MetodoPago.DEBITO, billetera_id=apartado.id,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            ),
        )


def _mercado_credito(db: Session, usuario: Usuario, mp: Billetera, hoy: date, fijar_hoy) -> None:
    cat, sub = _subcategoria(db, "Hogar", "Muebles y electro")
    for descripcion, f_compra, total, cantidad in COMPRAS_MERCADO_CREDITO:
        if f_compra > hoy:
            continue
        existe = db.execute(
            select(Transaccion.id).where(
                Transaccion.usuario_id == usuario.id,
                Transaccion.descripcion == descripcion,
                Transaccion.fecha == f_compra,
                Transaccion.es_padre_cuotas.is_(True),
                Transaccion.tarjeta_id.is_(None),
            )
        ).first()
        if existe is not None:
            continue
        with fijar_hoy(f_compra):
            transaccion_service.crear_transaccion(
                db, usuario.id,
                TransaccionCreate(
                    tipo=TipoTransaccion.EGRESO, monto=total, moneda=Moneda.ARS, fecha=f_compra,
                    descripcion=descripcion, categoria_id=cat.id, subcategoria_id=sub.id,
                    metodo_pago=MetodoPago.DEBITO, billetera_id=mp.id, es_padre_cuotas=True,
                    primer_vencimiento_manual=primera_cuota(f_compra),
                    origen=OrigenTransaccion.MANUAL,
                    estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                    info_cuotas=InfoCuotas(
                        cantidad_cuotas=cantidad, cuota_inicial=1, monto_total=total,
                        tiene_interes=False, proximo_resumen=False,
                    ),
                ),
            )


def cuotas_mercado_credito(db: Session, usuario: Usuario, mp: Billetera) -> List[tuple[date, Decimal]]:
    """(fecha, monto) de cada cuota de las compras de Mercado Crédito de la demo, como las guardó la app."""
    grupos = db.execute(
        select(Transaccion.grupo_cuotas_id).where(
            Transaccion.usuario_id == usuario.id,
            Transaccion.billetera_id == mp.id,
            Transaccion.es_padre_cuotas.is_(True),
            Transaccion.tarjeta_id.is_(None),
            Transaccion.descripcion.in_([d for d, _f, _t, _c in COMPRAS_MERCADO_CREDITO]),
            Transaccion.grupo_cuotas_id.is_not(None),
        )
    ).scalars().all()
    if not grupos:
        return []
    filas = db.execute(
        select(Cuota.fecha_vencimiento, Cuota.monto_proyectado)
        .where(Cuota.grupo_id.in_(grupos))
        .order_by(Cuota.fecha_vencimiento)
    ).all()
    return [(f, Decimal(str(m))) for f, m in filas]


def cargar_cuentas_demo(
    db: Session,
    usuario: Usuario,
    galicia: Billetera,
    mercado_pago: Billetera,
    hoy: date,
    fijar_hoy: Callable[[date], ContextManager],
) -> CuentasDemo:
    """Arma (o completa) las cuentas, la meta y las cuotas sin tarjeta del paso V7."""
    res = CuentasDemo()
    if hoy < INICIO_V7:
        return res
    cont_mp = _contenedor(db, mercado_pago)
    cont_gal = _contenedor(db, galicia)
    if cont_mp is None or cont_gal is None:
        return res

    res.meta_mudanza = _meta_mudanza(db, usuario)
    res.mudanza = _apartado(db, usuario, cont_mp, APARTADO_MUDANZA, date(2026, 10, 27))
    res.verduleria = _apartado(db, usuario, cont_mp, APARTADO_VERDULERIA, date(2026, 10, 26))
    if hoy >= PF_INICIO:
        res.plazo_fijo = _plazo_fijo(db, usuario, cont_gal, fijar_hoy)
        _unir(db, usuario, res.meta_mudanza, res.plazo_fijo)
    _unir(db, usuario, res.meta_mudanza, res.mudanza)

    for year, month in meses_v7(hoy):
        f26, f27 = date(year, month, 26), date(year, month, 27)
        if f26 <= hoy:
            _pase(db, usuario, galicia, res.verduleria, PASE_VERDULERIA, f26, NOTA_VERDULERIA, fijar_hoy)
        if f27 <= hoy:
            _pase(db, usuario, galicia, res.mudanza, APORTE_MUDANZA, f27, NOTA_MUDANZA, fijar_hoy)

    _verduleria(db, usuario, res.verduleria)
    _mercado_credito(db, usuario, mercado_pago, hoy, fijar_hoy)
    for f_cuota, monto in cuotas_mercado_credito(db, usuario, mercado_pago):
        f_pase = f_cuota - timedelta(days=1)
        if f_pase <= hoy:
            _pase(db, usuario, galicia, mercado_pago, monto, f_pase, NOTA_CUOTA_MC, fijar_hoy)
    if res.plazo_fijo is not None:
        res.renovaciones = _renovar_vencidos(db, usuario, res.plazo_fijo, hoy, fijar_hoy)

    res.cuentas = [c for c in (res.verduleria, res.mudanza, res.plazo_fijo) if c is not None]
    db.flush()
    return res
