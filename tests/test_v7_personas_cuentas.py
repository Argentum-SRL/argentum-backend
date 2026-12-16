# -*- coding: utf-8 -*-
"""
tests/test_v7_personas_cuentas.py — Personas sintéticas con todos los casos de varias cuentas (V7).

Ocho personas armadas con los servicios de la app a partir de una base común (Galicia con
$500.000 y efectivo con $20.000). Cada una suma un caso del bloque: apartado de ahorro,
apartado del que salen gastos, plazo fijo, meta respaldada por un apartado, dólares en el
banco, cuotas sin tarjeta y todo junto.

Se prueban dos cosas:
- Paridad: la plata para gastar es la misma en el inicio, el disponible libre, el contexto
  de la IA, fin de mes y ¿me lo puedo permitir? (una sola regla, definiciones_service).
- Relaciones fijas contra la base (pruebas metamórficas, Chen y otros 1998; Segura y otros
  2016): sumar un apartado de ahorro no cambia la plata para gastar y suma lo mismo en
  ahorros; un apartado con gastos sí cuenta; un plazo fijo va a inversiones; unir un
  apartado a una meta no cuenta la plata dos veces; las cuotas sin tarjeta restan lo que ya
  salió y suman su cuota en los compromisos del mes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.meta import Meta
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
)
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.schemas.meta import MetaCreate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    avisos_cuentas_service,
    compromisos_service,
    contexto_financiero_service,
    dashboard_service,
    fin_de_mes_service,
    meta_service,
    metas_cuentas_service,
    pagos_proximos_service,
    perfil_financiero_service,
    permitirse_service,
    transaccion_service,
)
import app.services.dias_habiles_service as dias_habiles_svc
from app.utils.fecha import TZ_ARGENTINA
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 14)
FIN_CICLO = date(2026, 12, 31)
ALTA = date(2026, 10, 1)
CREACION = datetime(2026, 10, 1, 12, 0, tzinfo=TZ_ARGENTINA)
DOLAR = Decimal("1000.00")
CERO = Decimal("0.00")

BASE_GALICIA = Decimal("500000.00")
BASE_EFECTIVO = Decimal("20000.00")
VACACIONES = Decimal("300000.00")
SUPER_PASE = Decimal("80000.00")
SUPER_GASTO = Decimal("10000.00")
PF = Decimal("1000000.00")
GALICIA_USD = Decimal("300.00")
CUOTA_MC = Decimal("50000.00")
CUOTAS_MC = 6
COMPRA_MC = date(2026, 10, 10)


@pytest.fixture(autouse=True)
def _compat(monkeypatch):
    had = hasattr(JSONB, "_compiler_dispatcher") and "sqlite" in getattr(
        JSONB._compiler_dispatcher, "specs", {}
    )
    if not had:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")
    orig = sa_types.Uuid.bind_processor

    def _safe(self, dialect):
        proc = orig(self, dialect)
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

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)
    monkeypatch.setattr(dias_habiles_svc, "_obtener_feriados_db_sync", lambda anio: [])
    dias_habiles_svc._feriados_cache.update({a: [] for a in range(2025, 2030)})
    monkeypatch.setattr(
        dashboard_service,
        "get_cotizacion_usuario",
        lambda _u: {"tipo": "oficial", "compra": float(DOLAR), "venta": float(DOLAR)},
    )
    fijar_hoy(monkeypatch, HOY)
    yield
    if not had:
        specs = getattr(getattr(JSONB, "_compiler_dispatcher", None), "specs", None)
        if isinstance(specs, dict):
            specs.pop("sqlite", None)


@pytest.fixture
def db() -> Session:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    seed_categorias(session)
    for tipo in ("oficial", "blue", "mep", "tarjeta"):
        for d in range(0, 120):
            f = HOY - timedelta(days=d)
            session.add(
                CotizacionDolar(fecha=f, tipo=tipo, compra=DOLAR, venta=DOLAR, promedio=DOLAR)
            )
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ------------------------------------------------------------------------------
# Armado de personas
# ------------------------------------------------------------------------------


@dataclass
class Persona:
    clave: str
    usuario: Usuario
    galicia: Billetera
    cuentas: dict[str, Billetera] = field(default_factory=dict)
    meta: Meta | None = None


def _usuario(db: Session, clave: str) -> Usuario:
    u = Usuario(
        id=uuid.uuid4(),
        email=f"v7_{clave.lower()}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Persona {clave}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        moneda_secundaria_activa=True,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION,
    )
    db.add(u)
    db.flush()
    return u


def _cuenta(
    db: Session,
    usuario: Usuario,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    *,
    entidad: str | None = "galicia",
    tipo: TipoCuenta = TipoCuenta.DIA_A_DIA,
    contenedor_id=None,
    es_efectivo: bool = False,
    es_principal: bool = False,
    **extra,
) -> Billetera:
    b = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario.id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        fecha_saldo=ALTA,
        tiene_punto_partida=saldo > CERO,
        estado=EstadoBilletera.ACTIVA,
        entidad_id=entidad,
        tipo_cuenta=tipo,
        proposito_apartado=PropositoApartado.AHORRO if tipo == TipoCuenta.APARTADO else None,
        es_inversion=tipo == TipoCuenta.INVERSION,
        es_efectivo=es_efectivo,
        es_principal=es_principal,
        fecha_creacion=CREACION,
        **extra,
    )
    if contenedor_id is not None:
        b.contenedor_id = contenedor_id
    db.add(b)
    db.flush()
    return b


def _gasto(db: Session, usuario: Usuario, cuenta: Billetera, monto: Decimal, f: date, **extra):
    from app.models.categoria import Categoria
    from app.models.subcategoria import Subcategoria

    cat = db.query(Categoria).filter(Categoria.nombre == "Alimentación").first()
    sub = db.query(Subcategoria).filter(
        Subcategoria.categoria_id == cat.id, Subcategoria.nombre == "Supermercado"
    ).first()
    return transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=cuenta.moneda,
            fecha=f,
            descripcion=extra.pop("descripcion", "Súper"),
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            metodo_pago=MetodoPago.DEBITO,
            billetera_id=cuenta.id,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            **extra,
        ),
    )


def armar(db: Session, clave: str, casos: set[str]) -> Persona:
    """Base (Galicia y efectivo) más los casos pedidos."""
    u = _usuario(db, clave)
    gal = _cuenta(db, u, "Galicia", Moneda.ARS, BASE_GALICIA, es_principal=True)
    p = Persona(clave=clave, usuario=u, galicia=gal)
    p.cuentas["efectivo"] = _cuenta(
        db, u, "Efectivo", Moneda.ARS, BASE_EFECTIVO, entidad=None, es_efectivo=True
    )
    db.commit()
    db.refresh(gal)
    cont_gal = gal.contenedor_id
    if "apartado_ahorro" in casos or "meta" in casos:
        p.cuentas["vacaciones"] = _cuenta(
            db, u, "Vacaciones", Moneda.ARS, VACACIONES,
            tipo=TipoCuenta.APARTADO, contenedor_id=cont_gal,
        )
    if "apartado_gastos" in casos:
        mp = _cuenta(db, u, "Mercado Pago", Moneda.ARS, CERO, entidad="mercadopago")
        db.commit()
        db.refresh(mp)
        sup = _cuenta(
            db, u, "Súper", Moneda.ARS, CERO, entidad="mercadopago",
            tipo=TipoCuenta.APARTADO, contenedor_id=mp.contenedor_id,
        )
        p.cuentas["mp"], p.cuentas["super"] = mp, sup
        db.commit()
        from app.schemas.transferencia_interna import TransferenciaInternaCreate
        from app.services import transferencia_service

        transferencia_service.crear_transferencia(
            db, u.id,
            TransferenciaInternaCreate(
                billetera_origen_id=gal.id, billetera_destino_id=sup.id,
                monto=SUPER_PASE, moneda=Moneda.ARS, fecha=HOY - timedelta(days=20),
            ),
        )
        _gasto(db, u, sup, SUPER_GASTO, HOY - timedelta(days=10))
    if "plazo_fijo" in casos:
        p.cuentas["pf"] = _cuenta(
            db, u, "Plazo fijo", Moneda.ARS, PF, tipo=TipoCuenta.INVERSION,
            contenedor_id=cont_gal, tna=Decimal("29.00"),
            pf_monto=PF, pf_fecha_constitucion=HOY - timedelta(days=10),
            pf_fecha_vencimiento=HOY + timedelta(days=20),
            pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        )
    if "dolares" in casos:
        p.cuentas["usd"] = _cuenta(
            db, u, "Dólares", Moneda.USD, GALICIA_USD, contenedor_id=cont_gal
        )
    if "cuotas_sin_tarjeta" in casos:
        from app.models.categoria import Categoria

        cat = db.query(Categoria).filter(Categoria.nombre == "Hogar").first()
        transaccion_service.crear_transaccion(
            db, u.id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO, monto=CUOTA_MC * CUOTAS_MC, moneda=Moneda.ARS,
                fecha=COMPRA_MC, descripcion="Heladera", categoria_id=cat.id,
                metodo_pago=MetodoPago.DEBITO, billetera_id=gal.id, es_padre_cuotas=True,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                info_cuotas=InfoCuotas(
                    cantidad_cuotas=CUOTAS_MC, cuota_inicial=1,
                    monto_total=CUOTA_MC * CUOTAS_MC, tiene_interes=False,
                ),
            ),
        )
    db.commit()
    if "meta" in casos:
        p.meta = meta_service.crear_meta(
            db, u.id, MetaCreate(nombre="Viaje", monto_objetivo=Decimal("900000.00"), moneda=Moneda.ARS)
        )
        metas_cuentas_service.unir_cuenta(db, u.id, p.meta.id, p.cuentas["vacaciones"].id, None)
    for b in [gal, *p.cuentas.values()]:
        db.refresh(b)
    return p


CASOS = {
    "P1": set(),
    "P2": {"apartado_ahorro"},
    "P3": {"apartado_gastos"},
    "P4": {"plazo_fijo"},
    "P5": {"meta"},
    "P6": {"dolares"},
    "P7": {"cuotas_sin_tarjeta"},
    "P8": {"apartado_gastos", "plazo_fijo", "meta", "dolares", "cuotas_sin_tarjeta"},
}


@dataclass
class Medicion:
    disponible_ars: Decimal
    disponible_usd: Decimal
    inicio_ars: Decimal
    contexto_ars: Decimal
    fin_de_mes_hoy: Decimal
    permitirse_libre: Decimal
    apartados: Decimal
    inversiones: Decimal
    metas: Decimal
    ahorros_total: Decimal
    bancas_plata: Decimal | None
    bancas_invertido: Decimal | None
    cuotas_mes: Decimal
    bancas_ok: bool
    avance_meta: Decimal | None
    avisos: list[tuple[str, str, Decimal]]


def medir(db: Session, p: Persona) -> Medicion:
    u = p.usuario
    disp = pagos_proximos_service.calcular_disponible_libre(
        db=db, usuario=u, fecha_fin_ciclo=FIN_CICLO, hoy=HOY
    )
    res = dashboard_service.get_resumen_completo(db, u)
    ctx = contexto_financiero_service._calcular_saldo_disponible_sync(db=db, usuario_id=u.id)
    fdm = fin_de_mes_service.calcular_fin_de_mes(db, u, hoy=HOY)
    dat = permitirse_service.recolectar(db, u, hoy=HOY)
    fila, info = perfil_financiero_service._recolectar_bancas(
        db=db, usuario=u, hoy_ref=HOY, moneda="ARS", compra_hoy=DOLAR, venta_hoy=DOLAR,
        gastos_serie=[Decimal("100000.00")], cobertura=None, datos_viejos=False,
    )
    comp = compromisos_service.calcular_compromisos_mensuales(db, u, moneda=Moneda.ARS)
    avance = (
        metas_cuentas_service.avance_con_cotizacion(db, p.meta) if p.meta is not None else None
    )
    nombres = {b.id: b.nombre_visible for b in [p.galicia, *p.cuentas.values()]}
    avisos = [
        (nombres.get(a.billetera_id, "?"), a.tipo, a.monto)
        for a in avisos_cuentas_service.avisos_de_usuario(
            db, u, HOY, inflacion_mes=lambda: Decimal("2.00")
        )
    ]
    return Medicion(
        disponible_ars=Decimal(str(disp["ars"]["saldo_total"])),
        disponible_usd=Decimal(str(disp["usd"]["saldo_total"])),
        inicio_ars=Decimal(str(res["saldo_disponible"]["ars"]["saldo_total"])),
        contexto_ars=Decimal(str(ctx["ars"]["total_billeteras"])),
        fin_de_mes_hoy=Decimal(str(fdm.saldo_hoy)),
        permitirse_libre=Decimal(str(dat.libre)),
        apartados=Decimal(str(dat.apartados)),
        inversiones=Decimal(str(dat.inversiones)),
        metas=Decimal(str(dat.metas)),
        ahorros_total=Decimal(str(dat.ahorros_total)),
        bancas_plata=info.get("plata"),
        bancas_invertido=info.get("invertido"),
        cuotas_mes=Decimal(str(comp.cuotas)),
        bancas_ok=fila is not None,
        avance_meta=avance,
        avisos=avisos,
    )


@pytest.fixture
def personas(db: Session) -> dict[str, tuple[Persona, Medicion]]:
    out = {}
    for clave, casos in CASOS.items():
        p = armar(db, clave, casos)
        out[clave] = (p, medir(db, p))
    return out


# ------------------------------------------------------------------------------
# Pruebas
# ------------------------------------------------------------------------------


def test_pc1_paridad_plata_para_gastar(personas):
    """PC.1: en las 8 personas la plata para gastar es la misma en todos los lugares."""
    for clave, (_p, m) in personas.items():
        valores = {
            m.disponible_ars, m.inicio_ars, m.contexto_ars, m.fin_de_mes_hoy, m.permitirse_libre
        }
        assert len(valores) == 1, f"{clave}: {m}"
        assert m.bancas_ok, clave


def test_pc2_base(personas):
    """PC.2: la base suma Galicia y efectivo; no tiene ahorros, cuotas ni avisos."""
    m = personas["P1"][1]
    assert m.disponible_ars == BASE_GALICIA + BASE_EFECTIVO
    assert m.disponible_usd == CERO
    assert (m.apartados, m.inversiones, m.metas, m.ahorros_total) == (CERO,) * 4
    assert m.bancas_plata == BASE_GALICIA + BASE_EFECTIVO
    assert m.cuotas_mes == CERO
    assert m.avisos == []


def test_pc3_apartado_de_ahorro(personas):
    """PC.3: un apartado de ahorro no es plata para gastar, suma en ahorros y en te bancás."""
    base, m = personas["P1"][1], personas["P2"][1]
    assert m.disponible_ars == base.disponible_ars
    assert m.apartados == base.apartados + VACACIONES
    assert m.ahorros_total == base.ahorros_total + VACACIONES
    assert m.bancas_plata == base.bancas_plata + VACACIONES
    # En una caja de ahorro sin tasa el apartado avisa por todo su saldo (16A)
    assert m.avisos == [("Galicia · Vacaciones", "no_rinde", VACACIONES)]


def test_pc4_apartado_con_gastos(personas):
    """PC.4: el apartado del que salen gastos la app lo deduce para gastar y cuenta (D-AP)."""
    base, (p, m) = personas["P1"][1], personas["P3"]
    assert p.cuentas["super"].proposito_apartado == PropositoApartado.GASTOS_MES
    # el pase sale de Galicia y vuelve como plata para gastar; el gasto la baja
    assert m.disponible_ars == base.disponible_ars - SUPER_GASTO
    assert m.apartados == CERO
    assert m.avisos == []


def test_pc5_plazo_fijo(personas):
    """PC.5: el plazo fijo va a inversiones y a te bancás como plata que entra al vencer."""
    base, m = personas["P1"][1], personas["P4"][1]
    assert m.disponible_ars == base.disponible_ars
    assert m.inversiones == base.inversiones + PF
    assert m.ahorros_total == base.ahorros_total + PF
    assert m.bancas_plata == base.bancas_plata
    assert m.bancas_invertido == base.bancas_invertido
    assert m.avisos == []


def test_pc6_meta_respaldada_sin_contar_dos_veces(personas):
    """PC.6: unir el apartado a una meta suma su saldo en el avance y no lo cuenta dos veces."""
    m2, (p, m) = personas["P2"][1], personas["P5"]
    assert m.avance_meta == VACACIONES
    assert metas_cuentas_service.aportado_fuera(p.meta.monto_actual, p.meta.aportes_en_cuentas) == CERO
    assert m.disponible_ars == m2.disponible_ars
    assert (m.apartados, m.metas, m.ahorros_total) == (m2.apartados, CERO, m2.ahorros_total)
    assert m.bancas_plata == m2.bancas_plata


def test_pc7_dolares_en_el_banco(personas):
    """PC.7: una cuenta en dólares del banco suma dólares para gastar y su valor en ahorros."""
    base, m = personas["P1"][1], personas["P6"][1]
    assert m.disponible_ars == base.disponible_ars
    assert m.disponible_usd == GALICIA_USD
    assert m.ahorros_total == base.ahorros_total + GALICIA_USD * DOLAR
    assert m.bancas_plata == base.bancas_plata + GALICIA_USD * DOLAR
    assert m.avisos == []


def test_pc8_cuotas_sin_tarjeta(personas):
    """PC.8: las cuotas sin tarjeta ya salidas (10/11 y 10/12) bajan la cuenta; su cuota va a compromisos."""
    base, m = personas["P1"][1], personas["P7"][1]
    assert m.disponible_ars == base.disponible_ars - 2 * CUOTA_MC
    assert m.cuotas_mes == CUOTA_MC
    # con un mes de gastos conocido (la cuota de noviembre), lo que pasa de ese gasto no rinde
    assert m.avisos == [("Galicia", "no_rinde", BASE_GALICIA - 2 * CUOTA_MC - CUOTA_MC)]


def test_pc9_todo_junto_es_la_suma_de_los_casos(personas):
    """PC.9: la persona con todos los casos da la suma de cada caso contra la base."""
    b = personas["P1"][1]
    d = {k: personas[k][1] for k in ("P3", "P4", "P5", "P6", "P7")}
    m = personas["P8"][1]

    def delta(campo: str) -> Decimal:
        return sum((getattr(x, campo) - getattr(b, campo) for x in d.values()), CERO)

    for campo in ("disponible_ars", "disponible_usd", "apartados", "inversiones", "ahorros_total",
                  "bancas_plata", "cuotas_mes"):
        assert getattr(m, campo) == getattr(b, campo) + delta(campo), campo
    assert m.avance_meta == VACACIONES
    assert ("Galicia · Vacaciones", "no_rinde", VACACIONES) in m.avisos
