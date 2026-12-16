# -*- coding: utf-8 -*-
"""Pruebas de Parte B: liquidez de cuentas y 'Si un mes no entrara plata' (V2b)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import random
import sqlite3
from types import SimpleNamespace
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
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import perfil_financiero_textos as A
from app.services.liquidez_cuentas import clase_liquidez
from app.services.perfil_financiero_service import _recolectar_bancas
from app.services.perfil_financiero_textos import meses_cubiertos
from app.utils.fecha import TZ_ARGENTINA
from tests import oraculo_perfil as O

HOY_B = date(2026, 11, 20)


@pytest.fixture
def db_sqlite(monkeypatch) -> Session:
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID para Parte B."""
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_proc = sa_types.Uuid.bind_processor

    def _safe_uuid_proc(self, dialect):
        proc = orig_uuid_proc(self, dialect)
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

    monkeypatch.setattr(sa_types.Uuid, "bind_processor", _safe_uuid_proc)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    session_cls = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_cls()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        if not had_sqlite:
            specs = getattr(
                getattr(JSONB, "_compiler_dispatcher", None), "specs", None
            )
            if isinstance(specs, dict):
                specs.pop("sqlite", None)


def _crear_usuario(db: Session, sufijo: str = "1") -> Usuario:
    """Crea una persona en pesos para pruebas de bancas."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"bancas_{sufijo}_{uuid.uuid4().hex[:6]}@argentum.com",
        nombre=f"Persona B {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=datetime(2026, 6, 1, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    db.add(u)
    db.flush()
    return u


def _crear_cuenta(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    moneda: Moneda,
    saldo: Decimal,
    tipo_cuenta: TipoCuenta = TipoCuenta.DIA_A_DIA,
    entidad_id: str | None = None,
    tna: Decimal | None = None,
    nivel_tasa: str | None = None,
    pf_monto: Decimal | None = None,
    pf_constitucion: date | None = None,
    pf_vencimiento: date | None = None,
    pf_modalidad: ModalidadPlazoFijo | None = None,
) -> Billetera:
    """Crea una billetera activa con campos completos para SQLite."""
    es_inv = tipo_cuenta == TipoCuenta.INVERSION
    b = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        es_efectivo=False,
        es_inversion=es_inv,
        tipo_cuenta=tipo_cuenta,
        entidad_id=entidad_id,
        tna=tna,
        nivel_tasa=nivel_tasa,
        pf_monto=pf_monto,
        pf_fecha_constitucion=pf_constitucion,
        pf_fecha_vencimiento=pf_vencimiento,
        pf_modalidad=pf_modalidad,
        estado=EstadoBilletera.ACTIVA,
        fecha_creacion=datetime.combine(HOY_B, time(12, 0), tzinfo=TZ_ARGENTINA),
    )
    db.add(b)
    db.flush()
    return b


def test_b1_meses_cubiertos():
    """B.1: casos exactos de meses_cubiertos con y sin entradas escalonadas."""
    g100 = Decimal("100000")
    assert meses_cubiertos(Decimal("100000"), [], g100) == Decimal("1")
    assert meses_cubiertos(
        Decimal("100000"), [(60, Decimal("300000"))], g100
    ) == Decimal("1")
    assert meses_cubiertos(
        Decimal("200000"), [(30, Decimal("300000"))], g100
    ) == Decimal("5")
    assert meses_cubiertos(
        Decimal("0"), [(0, Decimal("300000"))], g100
    ) == Decimal("3")
    assert meses_cubiertos(
        Decimal("150000"), [(45, Decimal("100000"))], g100
    ) == Decimal("2.5")
    assert meses_cubiertos(
        Decimal("250300"),
        [(30, Decimal("309000")), (180, Decimal("200000"))],
        g100,
    ) == Decimal("5.593")
    assert meses_cubiertos(
        Decimal("1153000"),
        [(30, Decimal("309000")), (90, Decimal("200000"))],
        Decimal("300000"),
    ) == Decimal("5.54")


def test_b2_clase_liquidez():
    """B.2: clasificación de liquidez para día a día, apartados, FCI, PF y aparte."""
    dia = SimpleNamespace(
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        es_inversion=False,
        moneda=Moneda.ARS,
        entidad_id="galicia",
        nombre="Galicia",
        pf_monto=None,
    )
    apartado = SimpleNamespace(
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        es_inversion=False,
        moneda=Moneda.ARS,
        entidad_id="galicia",
        nombre="Reserva",
        pf_monto=None,
    )
    inv_mp = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id="mercadopago",
        nombre="Mercado Pago",
        nivel_tasa=None,
        tna=None,
        pf_monto=None,
    )
    inv_mp_manual = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id="mercadopago",
        nombre="Mercado Pago",
        nivel_tasa=None,
        tna=Decimal("40"),
        pf_monto=None,
    )
    inv_mp_usd = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.USD,
        entidad_id="mercadopago",
        nombre="Mercado Pago USD",
        nivel_tasa=None,
        tna=None,
        pf_monto=None,
    )
    inv_balanz_sin_nivel = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id="balanz",
        nombre="Balanz",
        nivel_tasa=None,
        tna=None,
        pf_monto=None,
    )
    inv_balanz_mm = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id="balanz",
        nombre="Balanz",
        nivel_tasa="Balanz Capital Money Market - Clase A",
        tna=None,
        pf_monto=None,
    )
    inv_sin_entidad = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id=None,
        nombre="Broker propio",
        nivel_tasa=None,
        tna=Decimal("34"),
        pf_monto=None,
    )
    pf_mp = SimpleNamespace(
        tipo_cuenta=TipoCuenta.INVERSION,
        es_inversion=True,
        moneda=Moneda.ARS,
        entidad_id="mercadopago",
        nombre="PF Mercado Pago",
        nivel_tasa=None,
        tna=Decimal("35"),
        pf_monto=Decimal("100000"),
    )

    assert clase_liquidez(dia) == "al_instante"
    assert clase_liquidez(apartado) == "al_instante"
    assert clase_liquidez(inv_mp) == "al_instante"
    assert clase_liquidez(inv_mp_manual) == "al_instante"
    assert clase_liquidez(inv_mp_usd) == "aparte"
    assert clase_liquidez(inv_balanz_sin_nivel) == "aparte"
    assert clase_liquidez(inv_balanz_mm) == "al_instante"
    assert clase_liquidez(inv_sin_entidad) == "aparte"
    assert clase_liquidez(pf_mp) == "plazo_fijo"


def test_b3_recolectar_bancas_completo(db_sqlite: Session):
    """B.3: _recolectar_bancas con cuenta común, FCI, inversión aparte y 3 plazos fijos."""
    u = _crear_usuario(db_sqlite, "b3")
    _crear_cuenta(
        db_sqlite,
        u.id,
        "Galicia",
        Moneda.ARS,
        Decimal("100000"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        entidad_id="galicia",
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "Mercado Pago",
        Moneda.ARS,
        Decimal("50000"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="mercadopago",
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "Balanz",
        Moneda.ARS,
        Decimal("400000"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="balanz",
        tna=Decimal("32"),
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "PF Tradicional ARS",
        Moneda.ARS,
        Decimal("300000"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="galicia",
        tna=Decimal("36.5"),
        pf_monto=Decimal("300000"),
        pf_constitucion=HOY_B,
        pf_vencimiento=HOY_B + timedelta(days=30),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "PF UVA ARS",
        Moneda.ARS,
        Decimal("200000"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="galicia",
        tna=Decimal("1"),
        pf_monto=Decimal("200000"),
        pf_constitucion=HOY_B,
        pf_vencimiento=HOY_B + timedelta(days=180),
        pf_modalidad=ModalidadPlazoFijo.UVA,
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "PF Tradicional USD",
        Moneda.USD,
        Decimal("100"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="galicia",
        tna=Decimal("3.65"),
        pf_monto=Decimal("100"),
        pf_constitucion=HOY_B - timedelta(days=31),
        pf_vencimiento=HOY_B - timedelta(days=1),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    db_sqlite.commit()

    fila, info = _recolectar_bancas(
        db=db_sqlite,
        usuario=u,
        hoy_ref=HOY_B,
        moneda="ARS",
        compra_hoy=Decimal("1000"),
        venta_hoy=Decimal("1000"),
        gastos_serie=[Decimal("100000")],
        cobertura=None,
        datos_viejos=False,
    )

    assert info["plata"] == Decimal("250300")
    assert info["invertido"] == Decimal("400000")
    assert fila is not None
    assert fila["texto"] == "Te bancás 5 meses."
    assert fila["estado"] == "bien"
    assert fila["accion"] is None
    assert fila["notas"] == [
        "Contando $50.000 de inversiones que podés sacar en el día.",
        "Contando $609.000 de plazos fijos desde que vencen.",
        "Sin contar $400.000 que tenés invertidos: su valor puede cambiar.",
    ]
    print(
        f"[B.3] plata={info['plata']} invertido={info['invertido']} "
        f"texto={fila['texto']!r} estado={fila['estado']!r} "
        f"accion={fila['accion']!r} notas={fila['notas']!r}"
    )


def test_b4_sin_plazos_fijos_ni_fondos(db_sqlite: Session):
    """B.4: sin plazos fijos ni fondos al instante, solo cambia la nota de invertido."""
    u = _crear_usuario(db_sqlite, "b4")
    _crear_cuenta(
        db_sqlite,
        u.id,
        "Galicia",
        Moneda.ARS,
        Decimal("100000"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        entidad_id="galicia",
    )
    _crear_cuenta(
        db_sqlite,
        u.id,
        "Balanz",
        Moneda.ARS,
        Decimal("400000"),
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id="balanz",
    )
    db_sqlite.commit()

    fila, info = _recolectar_bancas(
        db=db_sqlite,
        usuario=u,
        hoy_ref=HOY_B,
        moneda="ARS",
        compra_hoy=Decimal("1000"),
        venta_hoy=Decimal("1000"),
        gastos_serie=[Decimal("100000")],
        cobertura=None,
        datos_viejos=False,
    )

    assert info["plata"] == Decimal("100000")
    assert info["invertido"] == Decimal("400000")
    assert fila is not None
    assert fila["texto"] == "Te bancás 1 mes."
    assert fila["notas"] == [
        "Sin contar $400.000 que tenés invertidos: su valor puede cambiar."
    ]


def _rand_dec(rng: random.Random, minimo: int, maximo: int) -> Decimal:
    """Genera un Decimal aleatorio con 2 decimales entre minimo y maximo."""
    centavos = rng.randint(minimo * 100, maximo * 100)
    return Decimal(centavos) / Decimal("100")


def test_b5_oraculo_fila_bancas_con_entradas_5000():
    """B.5: comparación al azar (5.000 casos) de fila_bancas app vs oráculo con entradas."""
    rng = random.Random(20261203)
    diffs: list[str] = []
    for i in range(5000):
        plata = _rand_dec(rng, 0, 20000000)
        metas = _rand_dec(rng, 0, 5000000)
        invertido = _rand_dec(rng, 0, 20000000)
        recorte = _rand_dec(rng, 0, 5000000)
        gasto = _rand_dec(rng, 0, 5000000)
        cobertura = None if rng.random() < 0.25 else rng.randint(30, 120)
        moneda = rng.choice(["ARS", "USD"])
        tiene_meta = rng.choice([False, True])
        datos_viejos = rng.choice([False, True])

        n_ent = rng.randint(0, 5)
        entradas = tuple(
            (rng.randint(0, 365), _rand_dec(rng, 0, 5000000))
            for _ in range(n_ent)
        )
        al_instante_inv = CERO_DEC = Decimal("0")
        if rng.random() < 0.6:
            al_instante_inv = _rand_dec(rng, 0, 5000000)
        plazos_fijos = (
            _rand_dec(rng, 0, 10000000) if rng.random() < 0.6 else CERO_DEC
        )

        r_o = O.fila_bancas(
            plata,
            metas,
            invertido,
            gasto,
            recorte,
            cobertura,
            moneda,
            tiene_meta,
            datos_viejos,
            entradas=entradas,
            al_instante_inv=al_instante_inv,
            plazos_fijos=plazos_fijos,
        )
        r_a = A.fila_bancas(
            plata,
            metas,
            invertido,
            gasto,
            recorte,
            cobertura,
            moneda,
            tiene_meta,
            datos_viejos,
            entradas=entradas,
            al_instante_inv=al_instante_inv,
            plazos_fijos=plazos_fijos,
        )
        if r_o != r_a:
            diffs.append(f"i={i} entradas={entradas} -> O={r_o} vs A={r_a}")
    assert not diffs, f"{len(diffs)} diferencias: {diffs[:5]}"
