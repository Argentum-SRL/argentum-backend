# -*- coding: utf-8 -*-
"""
tests/personas_r.py — Armado común de personas y entorno SQLite para TESTS R.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import sqlite3
import uuid
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.meta import EstadoMeta, Meta
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.tools import IPCCache
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.utils.fecha import TZ_ARGENTINA

HOY_R = date(2026, 11, 20)

MODULOS_HOY = (
    "app.utils.fecha",
    "app.services.perfil_financiero_service",
    "app.services.analisis_resumen_service",
    "app.services.analisis_ciclos_service",
    "app.services.permitirse_dolares",
    "app.services.permitirse_rubros",
    "app.services.cotizacion_reciente",
    "app.services.dolar_service",
    "app.services.frescura_service",
    "app.services.contrato_numero_service",
    "app.services.ingreso_habitual_service",
    "app.services.definiciones_service",
    "app.services.ajuste_saldo_service",
    "app.services.ai_service",
    "app.services.dashboard_service",
    "app.services.tools_service",
)


def parchear_hoy(monkeypatch, hoy: date = HOY_R) -> None:
    """Fija hoy_argentina en todos los módulos que la usan."""
    for mod in MODULOS_HOY:
        monkeypatch.setattr(f"{mod}.hoy_argentina", lambda: hoy, raising=False)


def configurar_sqlite_compat(monkeypatch):
    """Registra compilación de JSONB y UUID para SQLite en memoria."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and hasattr(JSONB._compiler_dispatcher, "specs")
        and "sqlite" in JSONB._compiler_dispatcher.specs
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid = types.Uuid.bind_processor

    def _safe_uuid(self, dialect):
        proc = orig_uuid(self, dialect)
        if proc is None:
            return None

        def process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except Exception:
                    pass
            return proc(value)

        return process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    return had_sqlite


def limpiar_sqlite_compat(had_sqlite: bool) -> None:
    if not had_sqlite:
        if (
            hasattr(JSONB, "_compiler_dispatcher")
            and hasattr(JSONB._compiler_dispatcher, "specs")
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def crear_sesion_sqlite():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_cls()
    seed_basico_r(db)
    return engine, db


def seed_basico_r(db: Session) -> None:
    """Siembra cotización oficial del 20/11/2026, IPC e historial de categorías."""
    db.add(
        CotizacionDolar(
            fecha=HOY_R,
            tipo="oficial",
            compra=Decimal("1400.00"),
            venta=Decimal("1450.00"),
            promedio=Decimal("1425.00"),
            fecha_registro=datetime(2026, 11, 20, 10, 0, tzinfo=TZ_ARGENTINA),
        )
    )

    ipc_datos = [
        ("2025-09", 100.0),
        ("2026-03", 112.0),
        ("2026-06", 118.0),
        ("2026-09", 125.0),
        ("2026-10", 128.0),
    ]
    for periodo, valor in ipc_datos:
        db.add(
            IPCCache(
                id=uuid4(),
                fecha_dato=periodo,
                indice_acumulado=valor,
                fuente="datos.gob.ar",
                es_estimado=False,
                fecha_actualizacion=datetime(2026, 11, 20, 10, 0, tzinfo=TZ_ARGENTINA),
            )
        )

    cat_trabajo = Categoria(
        id=uuid4(),
        nombre="Trabajo",
        tipo=TipoCategoria.INGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_alim = Categoria(
        id=uuid4(),
        nombre="Alimentación",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    cat_gast = Categoria(
        id=uuid4(),
        nombre="Gastronomía",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db.add_all([cat_trabajo, cat_alim, cat_gast])
    db.flush()

    db.add_all([
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_trabajo.id,
            nombre="Sueldo",
            estado=EstadoSubcategoria.ACTIVA,
        ),
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_trabajo.id,
            nombre="Aguinaldo",
            estado=EstadoSubcategoria.ACTIVA,
        ),
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_alim.id,
            nombre="Supermercado",
            estado=EstadoSubcategoria.ACTIVA,
        ),
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_gast.id,
            nombre="Restaurantes",
            estado=EstadoSubcategoria.ACTIVA,
        ),
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_gast.id,
            nombre="Delivery",
            estado=EstadoSubcategoria.ACTIVA,
        ),
    ])
    db.commit()


def cats_r(db: Session) -> dict[str, tuple[uuid.UUID, uuid.UUID]]:
    res: dict[str, tuple[uuid.UUID, uuid.UUID]] = {}
    nombres = ("Sueldo", "Aguinaldo", "Supermercado", "Restaurantes", "Delivery")
    for nombre in nombres:
        sub = db.query(Subcategoria).filter(Subcategoria.nombre == nombre).first()
        res[nombre] = (sub.categoria_id, sub.id)
    return res


def crear_usuario_r(
    db: Session,
    email: str,
    moneda: Moneda = Moneda.ARS,
    fecha_registro: datetime | None = None,
    modal_visto: bool = False,
) -> Usuario:
    u = Usuario(
        id=uuid4(),
        email=email,
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=moneda,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        modal_bienvenida_financiera_visto=modal_visto,
        fecha_registro=fecha_registro or datetime(2025, 8, 1, 10, 0, tzinfo=TZ_ARGENTINA),
    )
    u.is_admin = False
    db.add(u)
    db.flush()
    return u


def crear_billetera_r(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    es_inversion: bool = False,
    fecha_saldo: date = HOY_R,
) -> Billetera:
    b = Billetera(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        estado=EstadoBilletera.ACTIVA,
        es_inversion=es_inversion,
        saldo_actual=saldo,
        saldo_inicial=saldo,
        fecha_saldo=fecha_saldo,
        tiene_punto_partida=True,
    )
    db.add(b)
    db.flush()
    return b


def crear_tarjeta_r(
    db: Session,
    usuario_id: uuid.UUID,
    billetera_id: uuid.UUID,
    nombre: str = "Visa",
    moneda: Moneda = Moneda.ARS,
) -> TarjetaCredito:
    t = TarjetaCredito(
        id=uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_id,
        nombre=nombre,
        red=RedTarjeta.VISA,
        moneda=moneda,
        dia_cierre=20,
        dia_vencimiento=10,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)
    db.flush()
    return t


def agregar_tx_r(
    db: Session,
    usuario_id: uuid.UUID,
    billetera_id: uuid.UUID,
    cat_sub: tuple[uuid.UUID, uuid.UUID],
    tipo: TipoTransaccion,
    moneda: Moneda,
    monto: Decimal,
    fecha: date,
    metodo: MetodoPago = MetodoPago.DEBITO,
    tarjeta_id: uuid.UUID | None = None,
    descripcion: str = "",
) -> Transaccion:
    tx = Transaccion(
        id=uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_id,
        categoria_id=cat_sub[0],
        subcategoria_id=cat_sub[1],
        tipo=tipo,
        metodo_pago=metodo,
        tarjeta_id=tarjeta_id,
        moneda=moneda,
        monto=monto,
        fecha=fecha,
        descripcion=descripcion,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=False,
        es_cuota_hija=False,
        fecha_creacion=datetime(
            fecha.year, fecha.month, fecha.day, 12, 0, tzinfo=TZ_ARGENTINA
        ),
    )
    db.add(tx)
    return tx


def agregar_plan_cuotas_r(
    db: Session,
    usuario_id: uuid.UUID,
    billetera_id: uuid.UUID,
    tarjeta_id: uuid.UUID,
    cat_sub: tuple[uuid.UUID, uuid.UUID],
    nombre: str,
    moneda: Moneda,
    fecha_padre: date,
    monto_cuota: Decimal,
    vencimientos: list[date],
    hasta_fecha_tx: date | None = None,
) -> GrupoCuotas:
    cant = len(vencimientos)
    total = monto_cuota * Decimal(cant)
    tx_padre = Transaccion(
        id=uuid4(),
        usuario_id=usuario_id,
        billetera_id=billetera_id,
        categoria_id=cat_sub[0],
        subcategoria_id=cat_sub[1],
        tipo=TipoTransaccion.EGRESO,
        metodo_pago=MetodoPago.CREDITO,
        tarjeta_id=tarjeta_id,
        moneda=moneda,
        monto=total,
        fecha=fecha_padre,
        descripcion=nombre,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=True,
        es_cuota_hija=False,
        fecha_creacion=datetime(
            fecha_padre.year,
            fecha_padre.month,
            fecha_padre.day,
            12,
            0,
            tzinfo=TZ_ARGENTINA,
        ),
    )
    db.add(tx_padre)
    db.flush()

    grp = GrupoCuotas(
        id=uuid4(),
        usuario_id=usuario_id,
        transaccion_padre_id=tx_padre.id,
        tarjeta_id=tarjeta_id,
        descripcion=nombre,
        monto_total=total,
        total_financiado=total,
        moneda=moneda,
        cantidad_cuotas=cant,
        tasa_interes=Decimal("0"),
        tiene_interes=False,
        estado=EstadoGrupoCuotas.ACTIVO,
        primer_vencimiento=vencimientos[0],
    )
    db.add(grp)
    db.flush()
    tx_padre.grupo_cuotas_id = grp.id

    for idx, venc in enumerate(vencimientos, start=1):
        if hasta_fecha_tx is not None and venc > hasta_fecha_tx:
            continue
        tx_hija = Transaccion(
            id=uuid4(),
            usuario_id=usuario_id,
            billetera_id=billetera_id,
            categoria_id=cat_sub[0],
            subcategoria_id=cat_sub[1],
            tipo=TipoTransaccion.EGRESO,
            metodo_pago=MetodoPago.CREDITO,
            tarjeta_id=tarjeta_id,
            moneda=moneda,
            monto=monto_cuota,
            fecha=venc,
            descripcion=f"{nombre} ({idx}/{cant})",
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            es_padre_cuotas=False,
            es_cuota_hija=True,
            grupo_cuotas_id=grp.id,
            fecha_creacion=datetime(
                fecha_padre.year,
                fecha_padre.month,
                fecha_padre.day,
                12,
                0,
                tzinfo=TZ_ARGENTINA,
            ),
        )
        db.add(tx_hija)
        db.flush()
        db.add(
            Cuota(
                id=uuid4(),
                grupo_id=grp.id,
                transaccion_id=tx_hija.id,
                numero_cuota=idx,
                monto_proyectado=monto_cuota,
                fecha_vencimiento=venc,
                pagada=False,
            )
        )
    return grp


def _meses_desde(anio: int, mes: int, cantidad: int, dia: int) -> list[date]:
    out: list[date] = []
    for k in range(cantidad):
        total_m = (anio * 12 + (mes - 1)) + k
        a = total_m // 12
        m = total_m % 12 + 1
        out.append(date(a, m, dia))
    return out


def armar_pa(
    db: Session,
    email: str = "pa_r@argentum.com",
    hasta_fecha: date | None = None,
    modal_visto: bool = False,
) -> Usuario:
    """Arma PA (o PE si hasta_fecha = 2026-10-05)."""
    c = cats_r(db)
    u = crear_usuario_r(db, email, Moneda.ARS, modal_visto=modal_visto)
    b_galicia = crear_billetera_r(db, u.id, "Galicia", Moneda.ARS, Decimal("2000000"))
    b_usd = crear_billetera_r(db, u.id, "Dólares", Moneda.USD, Decimal("100"))
    crear_billetera_r(
        db, u.id, "Balanz", Moneda.ARS, Decimal("900000"), es_inversion=True
    )
    tarjeta = crear_tarjeta_r(db, u.id, b_galicia.id, "Visa", Moneda.ARS)

    db.add(
        Meta(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Viaje",
            monto_objetivo=Decimal("500000"),
            monto_actual=Decimal("300000"),
            moneda=Moneda.ARS,
            estado=EstadoMeta.ACTIVA,
        )
    )

    sueldos = [
        (date(2025, 8, 1), Decimal("1000000")),
        (date(2025, 9, 1), Decimal("1000000")),
        (date(2025, 10, 1), Decimal("1000000")),
    ]
    for f in _meses_desde(2025, 11, 13, 1):
        sueldos.append((f, Decimal("1200000")))

    for f, monto in sueldos:
        if hasta_fecha is not None and f > hasta_fecha:
            continue
        agregar_tx_r(
            db, u.id, b_galicia.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.ARS, monto, f
        )

    super_meses = [
        (date(2026, 5, 5), Decimal("550000")),
        (date(2026, 6, 5), Decimal("600000")),
        (date(2026, 7, 5), Decimal("900000")),
        (date(2026, 8, 5), Decimal("700000")),
        (date(2026, 9, 5), Decimal("600000")),
        (date(2026, 10, 5), Decimal("650000")),
    ]
    for f_sup, monto_sup in super_meses:
        if hasta_fecha is None or f_sup <= hasta_fecha:
            agregar_tx_r(
                db,
                u.id,
                b_galicia.id,
                c["Supermercado"],
                TipoTransaccion.EGRESO,
                Moneda.ARS,
                monto_sup,
                f_sup,
            )
        f_rest = f_sup.replace(day=12)
        if hasta_fecha is None or f_rest <= hasta_fecha:
            agregar_tx_r(
                db,
                u.id,
                b_galicia.id,
                c["Restaurantes"],
                TipoTransaccion.EGRESO,
                Moneda.ARS,
                Decimal("220000"),
                f_rest,
            )
        f_del = f_sup.replace(day=18)
        if hasta_fecha is None or f_del <= hasta_fecha:
            agregar_tx_r(
                db,
                u.id,
                b_galicia.id,
                c["Delivery"],
                TipoTransaccion.EGRESO,
                Moneda.ARS,
                Decimal("100000"),
                f_del,
            )

    agregar_plan_cuotas_r(
        db=db,
        usuario_id=u.id,
        billetera_id=b_galicia.id,
        tarjeta_id=tarjeta.id,
        cat_sub=c["Supermercado"],
        nombre="Heladera",
        moneda=Moneda.ARS,
        fecha_padre=date(2026, 3, 20),
        monto_cuota=Decimal("80000"),
        vencimientos=_meses_desde(2026, 4, 12, 10),
        hasta_fecha_tx=hasta_fecha,
    )

    if hasta_fecha is None or date(2026, 11, 2) <= hasta_fecha:
        agregar_plan_cuotas_r(
            db=db,
            usuario_id=u.id,
            billetera_id=b_usd.id,
            tarjeta_id=tarjeta.id,
            cat_sub=c["Supermercado"],
            nombre="Celular",
            moneda=Moneda.USD,
            fecha_padre=date(2026, 11, 2),
            monto_cuota=Decimal("50"),
            vencimientos=_meses_desde(2026, 11, 6, 10),
        )

    if hasta_fecha is None or date(2026, 11, 18) <= hasta_fecha:
        agregar_tx_r(
            db,
            u.id,
            b_galicia.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.ARS,
            Decimal("100000"),
            date(2026, 11, 18),
        )

    db.commit()
    return u


def armar_pg(db: Session) -> Usuario:
    u = armar_pa(db, email="pg_r@argentum.com")
    db.add(
        Meta(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Fondo de Emergencia",
            monto_objetivo=Decimal("3000000"),
            monto_actual=Decimal("600000"),
            moneda=Moneda.ARS,
            estado=EstadoMeta.PAUSADA,
        )
    )
    db.commit()
    return u


def armar_pe(db: Session) -> Usuario:
    return armar_pa(db, email="pe_r@argentum.com", hasta_fecha=date(2026, 10, 5))


def armar_pb(db: Session) -> Usuario:
    c = cats_r(db)
    u = crear_usuario_r(db, "pb_r@argentum.com", Moneda.USD)
    b_usd = crear_billetera_r(db, u.id, "Cuenta", Moneda.USD, Decimal("3000"))
    crear_billetera_r(db, u.id, "Pesos", Moneda.ARS, Decimal("290000"))

    for f in _meses_desde(2026, 7, 5, 1):
        agregar_tx_r(
            db, u.id, b_usd.id, c["Sueldo"], TipoTransaccion.INGRESO, Moneda.USD, Decimal("2000"), f
        )

    gastos = [
        (date(2026, 7, 15), Decimal("1400")),
        (date(2026, 8, 15), Decimal("2100")),
        (date(2026, 9, 15), Decimal("1600")),
        (date(2026, 10, 15), Decimal("1500")),
        (date(2026, 11, 18), Decimal("50")),
    ]
    for f, monto in gastos:
        agregar_tx_r(
            db, u.id, b_usd.id, c["Supermercado"], TipoTransaccion.EGRESO, Moneda.USD, monto, f
        )

    db.commit()
    return u


def armar_pc(db: Session, modal_visto: bool = False) -> Usuario:
    c = cats_r(db)
    u = crear_usuario_r(
        db,
        f"pc_r_{uuid4().hex[:6]}@argentum.com",
        Moneda.ARS,
        fecha_registro=datetime(2026, 11, 2, 10, 0, tzinfo=TZ_ARGENTINA),
        modal_visto=modal_visto,
    )
    b_ars = crear_billetera_r(db, u.id, "Galicia", Moneda.ARS, Decimal("0"))
    tarjeta = crear_tarjeta_r(db, u.id, b_ars.id, "Visa", Moneda.ARS)

    agregar_plan_cuotas_r(
        db=db,
        usuario_id=u.id,
        billetera_id=b_ars.id,
        tarjeta_id=tarjeta.id,
        cat_sub=c["Supermercado"],
        nombre="Zapatillas",
        moneda=Moneda.ARS,
        fecha_padre=date(2026, 11, 5),
        monto_cuota=Decimal("30000"),
        vencimientos=[date(2026, 12, 10), date(2027, 1, 10), date(2027, 2, 10)],
    )
    for f in (date(2026, 11, 6), date(2026, 11, 19)):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.ARS,
            Decimal("20000"),
            f,
        )

    db.commit()
    return u


def armar_pd(db: Session) -> Usuario:
    u = crear_usuario_r(db, f"pd_r_{uuid4().hex[:6]}@argentum.com", Moneda.ARS)
    db.commit()
    return u


def armar_pm(db: Session) -> Usuario:
    c = cats_r(db)
    u = crear_usuario_r(db, "pm_r@argentum.com", Moneda.ARS)
    b_ars = crear_billetera_r(db, u.id, "Galicia", Moneda.ARS, Decimal("1000000"))
    b_usd = crear_billetera_r(db, u.id, "Dólares", Moneda.USD, Decimal("200"))

    for f in _meses_desde(2026, 8, 4, 1):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Sueldo"],
            TipoTransaccion.INGRESO,
            Moneda.ARS,
            Decimal("1000000"),
            f,
        )

    for mes in (8, 9, 10):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.ARS,
            Decimal("700000"),
            date(2026, mes, 5),
        )
        f_usd = date(2026, mes, 15)
        db.add(
            CotizacionDolar(
                fecha=f_usd,
                tipo="oficial",
                compra=Decimal("1350.00"),
                venta=Decimal("1400.00"),
                promedio=Decimal("1375.00"),
                fecha_registro=datetime(2026, mes, 15, 10, 0, tzinfo=TZ_ARGENTINA),
            )
        )
        agregar_tx_r(
            db,
            u.id,
            b_usd.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.USD,
            Decimal("100"),
            f_usd,
        )

    agregar_tx_r(
        db,
        u.id,
        b_ars.id,
        c["Supermercado"],
        TipoTransaccion.EGRESO,
        Moneda.ARS,
        Decimal("10000"),
        date(2026, 11, 18),
    )
    db.commit()
    return u


def armar_ph(db: Session, con_aguinaldo: bool = False) -> Usuario:
    c = cats_r(db)
    email = "ph2_r@argentum.com" if con_aguinaldo else "ph_r@argentum.com"
    u = crear_usuario_r(db, email, Moneda.ARS)
    b_ars = crear_billetera_r(db, u.id, "Galicia", Moneda.ARS, Decimal("500000"))

    for f in _meses_desde(2026, 5, 3, 1):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Sueldo"],
            TipoTransaccion.INGRESO,
            Moneda.ARS,
            Decimal("1000000"),
            f,
        )
    for f in _meses_desde(2026, 8, 4, 1):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Sueldo"],
            TipoTransaccion.INGRESO,
            Moneda.ARS,
            Decimal("1100000"),
            f,
        )
    for f in _meses_desde(2026, 5, 6, 5):
        agregar_tx_r(
            db,
            u.id,
            b_ars.id,
            c["Supermercado"],
            TipoTransaccion.EGRESO,
            Moneda.ARS,
            Decimal("800000"),
            f,
        )
    agregar_tx_r(
        db,
        u.id,
        b_ars.id,
        c["Supermercado"],
        TipoTransaccion.EGRESO,
        Moneda.ARS,
        Decimal("10000"),
        date(2026, 11, 18),
    )

    if con_aguinaldo:
        for f_ag in (date(2026, 6, 20), date(2026, 7, 20)):
            agregar_tx_r(
                db,
                u.id,
                b_ars.id,
                c["Aguinaldo"],
                TipoTransaccion.INGRESO,
                Moneda.ARS,
                Decimal("500000"),
                f_ag,
            )

    db.commit()
    return u

