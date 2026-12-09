"""
Tests de regresión para la agrupación de cuotas por período en resumen_tarjeta_service.

Verifica:
1. Tras cambiar dia_vencimiento de 11 a 5 (con feriado 7-8/12 -> vencimiento 09/12),
   las cuotas ya pagas del 11/11 quedan en Noviembre 2026, las del 11/12 quedan en
   Diciembre 2026 (Resumen Actual) y NO se mezclan con las impagas de Enero 2027 (05/01).
2. Tarjeta con regla dia_semana (último jueves + días hasta vencimiento) agrupa
   cada resumen en su período real sin usar dia_vencimiento fijo.
3. Tarjeta con excepción puntual (FechaResumenTarjeta) que corre el vencimiento
   más allá de dia_vencimiento no filtra cuotas al mes siguiente.
4. Cambio brusco de dia_vencimiento (de 20 a 2) conserva cada cuota histórica en
   su mes calendario correspondiente.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import uuid
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
from app.models.grupo_cuotas import GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import dias_habiles_service, historial_service, pago_resumen_service, resumen_tarjeta_service


@pytest.fixture(autouse=True)
def setup_sqlite_and_feriados(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)

    # Feriados reales de diciembre 2026 (7/12 puente, 8/12 Inmaculada Concepción) sin tocar SessionLocal
    feriados_por_anio = {
        2026: [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 25)],
        2027: [date(2027, 1, 1)],
    }
    monkeypatch.setattr(
        dias_habiles_service,
        "_get_feriados_cached_sync",
        lambda anio: list(feriados_por_anio.get(anio, [])),
    )

    import sqlite3
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(JSONB._compiler_dispatcher, "specs"):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


@pytest.fixture(name="db", scope="function")
def db_fixture():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    import app.models
    _ = app.models
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()


def _crear_base(db: Session, **tarjeta_kwargs):
    u = Usuario(
        id=uuid4(),
        email=f"resumen_{uuid4().hex[:6]}@argentum.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    b = Billetera(
        id=uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("1000000.00"),
        saldo_actual=Decimal("1000000.00"),
    )
    cat = Categoria(id=uuid4(), nombre="Ropa", tipo=TipoCategoria.EGRESO)
    db.add_all([u, b, cat])
    db.flush()

    defaults = dict(
        id=uuid4(),
        usuario_id=u.id,
        billetera_id=b.id,
        nombre="Visa 6107",
        red=RedTarjeta.VISA,
        moneda=Moneda.ARS,
        dia_cierre=29,
        dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
    )
    defaults.update(tarjeta_kwargs)
    t = TarjetaCredito(**defaults)
    db.add(t)
    db.flush()
    return u, b, cat, t


def _agregar_grupo_cuotas(
    db: Session,
    u: Usuario,
    b: Billetera,
    cat: Categoria,
    t: TarjetaCredito,
    descripcion: str,
    cuotas_specs: list[tuple[int, date, Decimal, bool]],
):
    total = sum(m for _, _, m, _ in cuotas_specs)
    tx_padre = Transaccion(
        id=uuid4(),
        usuario_id=u.id,
        tipo=TipoTransaccion.EGRESO,
        monto=total,
        moneda=Moneda.ARS,
        fecha=date(2026, 10, 15),
        descripcion=descripcion,
        categoria_id=cat.id,
        metodo_pago=MetodoPago.CREDITO,
        billetera_id=b.id,
        tarjeta_id=t.id,
        es_padre_cuotas=True,
        es_cuota_hija=False,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx_padre)
    db.flush()

    grupo = GrupoCuotas(
        id=uuid4(),
        usuario_id=u.id,
        transaccion_padre_id=tx_padre.id,
        tarjeta_id=t.id,
        descripcion=descripcion,
        monto_total=total,
        total_financiado=total,
        cantidad_cuotas=len(cuotas_specs),
        moneda=Moneda.ARS,
        primer_vencimiento=cuotas_specs[0][1],
    )
    db.add(grupo)
    db.flush()
    tx_padre.grupo_cuotas_id = grupo.id

    for num, venc, monto, pagada in cuotas_specs:
        tx_hija = Transaccion(
            id=uuid4(),
            usuario_id=u.id,
            tipo=TipoTransaccion.EGRESO,
            monto=monto,
            moneda=Moneda.ARS,
            fecha=venc,
            descripcion=f"{descripcion} (Cuota {num}/{len(cuotas_specs)})",
            categoria_id=cat.id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=b.id,
            tarjeta_id=t.id,
            es_padre_cuotas=False,
            es_cuota_hija=True,
            grupo_cuotas_id=grupo.id,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
        )
        db.add(tx_hija)
        db.flush()
        db.add(
            Cuota(
                id=uuid4(),
                grupo_id=grupo.id,
                transaccion_id=tx_hija.id,
                numero_cuota=num,
                monto_proyectado=monto,
                monto_real=monto if pagada else None,
                fecha_vencimiento=venc,
                pagada=pagada,
            )
        )
    db.commit()


def test_cambio_dia_vencimiento_11_a_5_no_mezcla_diciembre_pagado_con_enero(
    db: Session, monkeypatch
):
    u, b, cat, t = _crear_base(db, dia_cierre=29, dia_vencimiento=5)

    # Cuotas 1 y 2 ya pagadas bajo la regla vieja (día 11: 11/11 y 11/12);
    # Cuotas 3 y 4 recalculadas bajo la regla nueva (día 5: 05/01 y 05/02).
    _agregar_grupo_cuotas(
        db,
        u,
        b,
        cat,
        t,
        "Estilo Criollo",
        [
            (1, date(2026, 11, 11), Decimal("8835.73"), True),
            (2, date(2026, 12, 11), Decimal("8835.73"), True),
            (3, date(2027, 1, 5), Decimal("8835.73"), False),
            (4, date(2027, 2, 5), Decimal("8835.73"), False),
        ],
    )

    hoy = date(2026, 12, 9)
    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: hoy)

    res = resumen_tarjeta_service.calcular_resumen_actual(db, t)

    # Vencimiento próximo = 09/12/2026 (5/12 sáb + 7-8/12 feriados)
    assert res.fecha_vencimiento_proximo == date(2026, 12, 9)

    # Noviembre (cuota 1/4, pagada el 11/11) queda en resúmenes anteriores
    assert len(res.resumenes_anteriores) == 1
    assert res.resumenes_anteriores[0].mes == "Noviembre 2026"
    assert [c.numero_cuota for c in res.resumenes_anteriores[0].cuotas] == [1]
    assert res.resumenes_anteriores[0].pagado is True

    # Diciembre (cuota 2/4, pagada el 11/12) queda en Resumen Actual, ya saldado
    assert [c.numero_cuota for c in res.cuotas_resumen_actual] == [2]
    assert res.cuotas_resumen_actual[0].pagada is True
    assert res.total_a_pagar_resumen_actual == Decimal("0")

    # Enero (cuota 3/4, impaga el 05/01) queda limpia en Próximo Resumen, sin nada de diciembre mezclado
    assert [c.numero_cuota for c in res.cuotas_resumen_siguiente] == [3]
    assert res.cuotas_resumen_siguiente[0].pagada is False
    assert res.total_comprometido_resumen_siguiente == Decimal("8835.73")

    # Febrero (cuota 4/4) queda en resúmenes futuros
    assert len(res.resumenes_futuros) == 1
    assert res.resumenes_futuros[0].mes == "Febrero 2027"
    assert [c.numero_cuota for c in res.resumenes_futuros[0].cuotas] == [4]


def test_regla_dia_semana_agrupa_cada_resumen_en_su_mes_real(db: Session, monkeypatch):
    # Último jueves de cada mes (weekday=3, semana=-1) + 12 días hasta vencimiento
    u, b, cat, t = _crear_base(
        db,
        regla_cierre="dia_semana",
        semana_cierre=-1,
        dia_semana_cierre=3,
        dias_hasta_vencimiento=12,
        dia_cierre=26,
        dia_vencimiento=5,  # valor nominal menor al vencimiento real que produce dia_semana
    )

    # Último jueves Oct 2026 = 29/10 -> +12d = 10/11/2026 (martes)
    # Último jueves Nov 2026 = 26/11 -> +12d = 08/12 (feriado) -> 09/12/2026
    # Último jueves Dic 2026 = 31/12 -> +12d = 12/01/2027 (martes)
    _agregar_grupo_cuotas(
        db,
        u,
        b,
        cat,
        t,
        "Aire",
        [
            (1, date(2026, 11, 10), Decimal("70000.00"), True),
            (2, date(2026, 12, 9), Decimal("70000.00"), True),
            (3, date(2027, 1, 12), Decimal("70000.00"), False),
        ],
    )

    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: date(2026, 12, 9))
    res = resumen_tarjeta_service.calcular_resumen_actual(db, t)

    assert len(res.resumenes_anteriores) == 1
    assert [c.numero_cuota for c in res.resumenes_anteriores[0].cuotas] == [1]
    assert [c.numero_cuota for c in res.cuotas_resumen_actual] == [2]
    assert [c.numero_cuota for c in res.cuotas_resumen_siguiente] == [3]


def test_override_fecha_resumen_no_filtra_cuotas_al_mes_siguiente(
    db: Session, monkeypatch
):
    u, b, cat, t = _crear_base(db, dia_cierre=29, dia_vencimiento=5)
    # Excepción: el resumen que cerró el 29/11 vence el 14/12 en vez del 09/12
    db.add(
        FechaResumenTarjeta(
            id=uuid4(),
            tarjeta_id=t.id,
            fecha_cierre=date(2026, 11, 29),
            fecha_vencimiento=date(2026, 12, 14),
        )
    )
    db.commit()

    _agregar_grupo_cuotas(
        db,
        u,
        b,
        cat,
        t,
        "Prune MAMA",
        [
            (1, date(2026, 12, 14), Decimal("13316.60"), True),
            (2, date(2027, 1, 5), Decimal("13316.60"), False),
        ],
    )

    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: date(2026, 12, 10))
    res = resumen_tarjeta_service.calcular_resumen_actual(db, t)

    assert res.fecha_vencimiento_proximo == date(2026, 12, 14)
    assert [c.numero_cuota for c in res.cuotas_resumen_actual] == [1]
    assert [c.numero_cuota for c in res.cuotas_resumen_siguiente] == [2]


def test_cambio_brusco_dia_vencimiento_20_a_2_conserva_mes_calendario(
    db: Session, monkeypatch
):
    u, b, cat, t = _crear_base(db, dia_cierre=25, dia_vencimiento=2)

    _agregar_grupo_cuotas(
        db,
        u,
        b,
        cat,
        t,
        "Regalo",
        [
            (1, date(2026, 11, 20), Decimal("15000.00"), True),
            (2, date(2026, 12, 20), Decimal("15000.00"), True),
            (3, date(2027, 1, 4), Decimal("15000.00"), False),  # 2/1 sáb -> 4/1 lun
        ],
    )

    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: date(2026, 12, 2))
    res = resumen_tarjeta_service.calcular_resumen_actual(db, t)

    assert len(res.resumenes_anteriores) == 1
    assert res.resumenes_anteriores[0].mes == "Noviembre 2026"
    assert [c.numero_cuota for c in res.resumenes_anteriores[0].cuotas] == [1]
    assert [c.numero_cuota for c in res.cuotas_resumen_actual] == [2]
    assert [c.numero_cuota for c in res.cuotas_resumen_siguiente] == [3]


def test_pagar_resumen_04_12_salda_cuotas_impagas_del_11_12_sin_tocar_enero(
    db: Session, monkeypatch
):
    """
    Escenario exacto reportado: tarjeta con vencimiento actual 04/12 (regla nueva día 3/4),
    cuota impaga de diciembre con fecha_vencimiento heredada 11/12 y cuota impaga de enero 05/01.
    Al pagar fecha_resumen=04/12 con fecha_pago=05/12:
    - NO debe fallar con "Este resumen ya está completamente saldado."
    - Debe saldar la cuota del 11/12 y adelantar su transaccion.fecha al 05/12.
    - NO debe tocar la cuota de enero (05/01).
    """
    u, b, cat, t = _crear_base(db, dia_cierre=30, dia_vencimiento=4)
    cat_banco = Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO)
    db.add(cat_banco)
    db.flush()
    db.add(
        Subcategoria(
            id=uuid4(),
            categoria_id=cat_banco.id,
            nombre="Tarjeta de crédito",
            orden=1,
            es_sistema=True,
        )
    )
    db.commit()

    _agregar_grupo_cuotas(
        db,
        u,
        b,
        cat,
        t,
        "Aire",
        [
            (1, date(2026, 12, 11), Decimal("70444.34"), False),
            (2, date(2027, 1, 5), Decimal("70444.34"), False),
        ],
    )

    hoy = date(2026, 12, 9)
    monkeypatch.setattr(resumen_tarjeta_service, "hoy_argentina", lambda: hoy)

    # 1. En el resumen anterior de Diciembre (04/12) aparece la cuota 1 impaga ($70.444,34)
    res_antes = resumen_tarjeta_service.calcular_resumen_actual(db, t)
    assert len(res_antes.resumenes_anteriores) == 1
    assert res_antes.resumenes_anteriores[0].fecha_vencimiento == date(2026, 12, 4)
    assert res_antes.resumenes_anteriores[0].pagado is False
    assert [c.numero_cuota for c in res_antes.resumenes_anteriores[0].cuotas] == [1]

    # 2. Pagar ese resumen (fecha_resumen=04/12) con fecha_pago=05/12 funciona sin 400
    tx_pago = pago_resumen_service.pagar_resumen_tarjeta(
        db=db,
        usuario_id=u.id,
        tarjeta_id=t.id,
        fecha_pago=date(2026, 12, 5),
        fecha_resumen=date(2026, 12, 4),
        moneda=Moneda.ARS,
        billetera_id=b.id,
    )
    assert tx_pago.monto == Decimal("70444.34")

    cuotas_db = db.query(Cuota).order_by(Cuota.numero_cuota.asc()).all()
    assert cuotas_db[0].pagada is True
    assert cuotas_db[0].transaccion_pago_id == tx_pago.id
    assert cuotas_db[0].fecha_vencimiento == date(2026, 12, 11)
    assert cuotas_db[0].transaccion.fecha == date(2026, 12, 5)

    # Cuota 2 (enero) intacta e impaga
    assert cuotas_db[1].pagada is False
    assert cuotas_db[1].transaccion.fecha == date(2027, 1, 5)

    # 3. En Transacciones hoy (09/12), la cuota 1 ya cuenta como egreso y salió de Próximos
    hist = historial_service.listar_movimientos(
        db=db,
        usuario_id=u.id,
        modo="general",
        fecha_desde=date(2026, 12, 1),
        fecha_hasta=date(2026, 12, 31),
        hoy=hoy,
    )
    assert hist.totales["ARS"].gastos == Decimal("70444.34")
    assert len(hist.proximos) == 0
