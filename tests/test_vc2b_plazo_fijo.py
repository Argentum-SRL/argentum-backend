# -*- coding: utf-8 -*-
"""Pruebas de Parte PF: cálculo, vencidos, validación y bloqueo de pago de plazos fijos (V2b)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import sqlite3
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.database import Base
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    ModalidadPlazoFijo,
    TipoCuenta,
)
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.subcategoria import EstadoSubcategoria, Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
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
from app.services import (
    cuotas_service,
    pago_resumen_service,
    plazo_fijo_service,
    rendimiento_billetera_service,
)
from app.services.inflacion_esperada_service import InflacionEsperada
from app.services.plazo_fijo_service import (
    cobro_de_cuenta,
    cobro_tradicional,
    cobro_uva,
    plazos_fijos_vencidos,
    validar_plazo_fijo,
)
from app.utils.fecha import TZ_ARGENTINA

HOY_PF = date(2026, 11, 20)
ERR_NO_ADMITE = "Esta billetera no admite pagos de tarjeta ni cuotas."


@pytest.fixture
def db_sqlite(monkeypatch) -> Session:
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID para Parte PF."""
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
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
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
    """Crea un usuario de prueba en SQLite."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"pf_{sufijo}_{uuid.uuid4().hex[:6]}@argentum.com",
        nombre=f"Usuario PF {sufijo}",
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


def _crear_pf(
    db: Session,
    usuario_id: uuid.UUID,
    nombre: str,
    monto: Decimal,
    tna: Decimal | None,
    constitucion: date,
    vencimiento: date,
    modalidad: ModalidadPlazoFijo = ModalidadPlazoFijo.TRADICIONAL,
    moneda: Moneda = Moneda.ARS,
    estado: EstadoBilletera = EstadoBilletera.ACTIVA,
    entidad_id: str | None = "galicia",
) -> Billetera:
    """Crea una cuenta plazo fijo válida en SQLite."""
    b = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=monto,
        saldo_actual=monto,
        es_efectivo=False,
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        entidad_id=entidad_id,
        tna=tna,
        pf_monto=monto,
        pf_fecha_constitucion=constitucion,
        pf_fecha_vencimiento=vencimiento,
        pf_modalidad=modalidad,
        estado=estado,
        fecha_creacion=datetime.combine(
            constitucion, time(12, 0), tzinfo=TZ_ARGENTINA
        ),
    )
    db.add(b)
    db.flush()
    return b


def test_pf1_cobro_tradicional():
    """PF.1: cálculo exacto con año de 365 días BCRA y casos de control externo."""
    r1 = cobro_tradicional(
        Decimal("1000000"),
        Decimal("36.5"),
        date(2026, 12, 1),
        date(2026, 12, 31),
    )
    assert r1.dias == 30
    assert r1.capital == Decimal("1000000")
    assert r1.capital_ajustado == Decimal("1000000")
    assert r1.interes == Decimal("30000.00")
    assert r1.total == Decimal("1030000.00")
    assert r1.estimado is False

    r2 = cobro_tradicional(
        Decimal("500000"),
        Decimal("18"),
        date(2026, 10, 1),
        date(2026, 11, 30),
    )
    assert r2.dias == 60
    assert r2.interes == Decimal("14794.52")
    assert r2.total == Decimal("514794.52")

    r3 = cobro_tradicional(
        Decimal("1000000"),
        Decimal("18.75"),
        date(2026, 12, 1),
        date(2026, 12, 31),
    )
    assert r3.dias == 30
    assert r3.interes == Decimal("15410.96")
    assert r3.total == Decimal("1015410.96")


def test_pf2_cobro_uva():
    """PF.2: estimación UVA con inflación mensual esperada y caso lista vacía."""
    ini = date(2026, 11, 20)

    u1 = cobro_uva(
        Decimal("1000000"),
        Decimal("1"),
        ini,
        ini + timedelta(days=180),
        [Decimal("2")] * 8,
    )
    assert u1 is not None
    assert u1.capital_ajustado == Decimal("1126162.42")
    assert u1.interes == Decimal("5553.68")
    assert u1.total == Decimal("1131716.10")
    assert u1.estimado is True

    u2 = cobro_uva(
        Decimal("1000000"),
        Decimal("1"),
        ini,
        ini + timedelta(days=90),
        [Decimal("1"), Decimal("2"), Decimal("3"), Decimal("9")],
    )
    assert u2 is not None
    assert u2.capital_ajustado == Decimal("1061208.00")
    assert u2.interes == Decimal("2616.68")
    assert u2.total == Decimal("1063824.68")

    u3 = cobro_uva(
        Decimal("1000000"),
        Decimal("1"),
        ini,
        ini + timedelta(days=45),
        [Decimal("2"), Decimal("4"), Decimal("9")],
    )
    assert u3 is not None
    assert u3.capital_ajustado == Decimal("1045335.83")
    assert u3.interes == Decimal("1288.77")
    assert u3.total == Decimal("1046624.60")

    assert (
        cobro_uva(
            Decimal("1000000"), Decimal("1"), ini, ini + timedelta(days=90), []
        )
        is None
    )


def test_pf3_cobro_de_cuenta_orm(db_sqlite: Session, monkeypatch):
    """PF.3: cobro_de_cuenta para tradicional, UVA con/sin inflación y cuenta común."""
    u = _crear_usuario(db_sqlite, "pf3")
    pf_trad = _crear_pf(
        db_sqlite,
        u.id,
        "PF Tradicional",
        Decimal("1000000"),
        Decimal("36.5"),
        date(2026, 12, 1),
        date(2026, 12, 31),
        ModalidadPlazoFijo.TRADICIONAL,
    )
    pf_uva = _crear_pf(
        db_sqlite,
        u.id,
        "PF UVA",
        Decimal("1000000"),
        Decimal("1"),
        HOY_PF,
        HOY_PF + timedelta(days=180),
        ModalidadPlazoFijo.UVA,
    )
    comun = Billetera(
        id=uuid.uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("50000"),
        saldo_actual=Decimal("50000"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        es_inversion=False,
    )
    db_sqlite.add(comun)
    db_sqlite.commit()

    res_trad = cobro_de_cuenta(db_sqlite, pf_trad, HOY_PF)
    assert res_trad is not None
    assert res_trad.interes == Decimal("30000.00")
    assert res_trad.total == Decimal("1030000.00")
    assert res_trad.estimado is False

    monkeypatch.setattr(
        plazo_fijo_service,
        "inflacion_esperada",
        lambda _db, _hoy, meses=12: InflacionEsperada(
            tasas=[Decimal("2")] * 6, fuente_texto="x", es_respaldo=False
        ),
    )
    res_uva = cobro_de_cuenta(db_sqlite, pf_uva, HOY_PF)
    assert res_uva is not None
    assert res_uva.total == Decimal("1131716.10")
    assert res_uva.estimado is True

    monkeypatch.setattr(
        plazo_fijo_service,
        "inflacion_esperada",
        lambda _db, _hoy, meses=12: None,
    )
    assert cobro_de_cuenta(db_sqlite, pf_uva, HOY_PF) is None
    assert cobro_de_cuenta(db_sqlite, comun, HOY_PF) is None


def test_pf4_calcular_rendimiento_estimado_plazo_fijo(
    db_sqlite: Session, monkeypatch
):
    """PF.4: calcular_rendimiento_estimado en PF en curso, vencido y UVA sin inflación."""
    monkeypatch.setattr(
        rendimiento_billetera_service, "hoy_argentina", lambda: HOY_PF
    )
    u = _crear_usuario(db_sqlite, "pf4")

    pf_curso = _crear_pf(
        db_sqlite,
        u.id,
        "PF En Curso",
        Decimal("1000000.00"),
        Decimal("36.50"),
        HOY_PF - timedelta(days=10),
        HOY_PF + timedelta(days=20),
        ModalidadPlazoFijo.TRADICIONAL,
    )
    pf_vencido = _crear_pf(
        db_sqlite,
        u.id,
        "PF Vencido",
        Decimal("1000000.00"),
        Decimal("36.50"),
        HOY_PF - timedelta(days=40),
        HOY_PF - timedelta(days=10),
        ModalidadPlazoFijo.TRADICIONAL,
    )
    pf_uva = _crear_pf(
        db_sqlite,
        u.id,
        "PF UVA Sin Inf",
        Decimal("1000000.00"),
        Decimal("1.00"),
        HOY_PF - timedelta(days=10),
        HOY_PF + timedelta(days=170),
        ModalidadPlazoFijo.UVA,
    )
    db_sqlite.commit()

    r_curso = rendimiento_billetera_service.calcular_rendimiento_estimado(
        db_sqlite, u.id, pf_curso.id
    )
    assert r_curso.rendimiento_estimado == Decimal("10000.00")
    assert r_curso.dias_transcurridos == 10
    assert r_curso.origen_tasa == "plazo_fijo"
    assert r_curso.tiene_tna is True
    assert r_curso.tna == Decimal("36.50")
    assert r_curso.tope is None

    r_vencido = rendimiento_billetera_service.calcular_rendimiento_estimado(
        db_sqlite, u.id, pf_vencido.id
    )
    assert r_vencido.rendimiento_estimado == Decimal("30000.00")
    assert r_vencido.dias_transcurridos == 30

    monkeypatch.setattr(
        plazo_fijo_service,
        "inflacion_esperada",
        lambda _db, _hoy, meses=12: None,
    )
    r_uva = rendimiento_billetera_service.calcular_rendimiento_estimado(
        db_sqlite, u.id, pf_uva.id
    )
    assert r_uva.rendimiento_estimado is None
    assert r_uva.origen_tasa == "plazo_fijo"


def test_pf5_plazos_fijos_vencidos(db_sqlite: Session):
    """PF.5: filtra por usuario, estado activo y vencimiento <= hoy en orden."""
    u1 = _crear_usuario(db_sqlite, "pf5_u1")
    u2 = _crear_usuario(db_sqlite, "pf5_u2")

    ayer = HOY_PF - timedelta(days=1)
    maniana = HOY_PF + timedelta(days=1)
    inicio = HOY_PF - timedelta(days=31)

    pf_ayer = _crear_pf(
        db_sqlite, u1.id, "PF Ayer", Decimal("100000"), Decimal("30"), inicio, ayer
    )
    pf_hoy = _crear_pf(
        db_sqlite, u1.id, "PF Hoy", Decimal("100000"), Decimal("30"), inicio, HOY_PF
    )
    _crear_pf(
        db_sqlite,
        u1.id,
        "PF Mañana",
        Decimal("100000"),
        Decimal("30"),
        inicio,
        maniana,
    )
    _crear_pf(
        db_sqlite,
        u1.id,
        "PF Archivado",
        Decimal("100000"),
        Decimal("30"),
        inicio,
        ayer,
        estado=EstadoBilletera.ARCHIVADA,
    )
    _crear_pf(
        db_sqlite,
        u2.id,
        "PF Otra Persona",
        Decimal("100000"),
        Decimal("30"),
        inicio,
        ayer,
    )
    db_sqlite.commit()

    vencidos = plazos_fijos_vencidos(db_sqlite, u1.id, HOY_PF)
    assert [b.id for b in vencidos] == [pf_ayer.id, pf_hoy.id]


def test_pf6_validar_plazo_fijo():
    """PF.6: valida todas las reglas de D-2 con textos exactos y acepta casos válidos."""
    hoy = HOY_PF
    venc = hoy + timedelta(days=30)

    with pytest.raises(HTTPException) as exc_tipo:
        validar_plazo_fijo(
            TipoCuenta.DIA_A_DIA,
            Moneda.ARS,
            Decimal("1000000"),
            Decimal("30"),
            hoy,
            venc,
            ModalidadPlazoFijo.TRADICIONAL,
        )
    assert exc_tipo.value.status_code == 400
    assert (
        exc_tipo.value.detail
        == "Un plazo fijo tiene que ser una cuenta de inversión."
    )

    for monto_malo in (None, Decimal("0"), Decimal("-10")):
        with pytest.raises(HTTPException) as exc_m:
            validar_plazo_fijo(
                TipoCuenta.INVERSION,
                Moneda.ARS,
                monto_malo,
                Decimal("30"),
                hoy,
                venc,
                ModalidadPlazoFijo.TRADICIONAL,
            )
        assert exc_m.value.status_code == 400
        assert exc_m.value.detail == "Ingresá un monto mayor a 0."

    for tna_mala in (None, Decimal("-0.01")):
        with pytest.raises(HTTPException) as exc_t:
            validar_plazo_fijo(
                TipoCuenta.INVERSION,
                Moneda.ARS,
                Decimal("1000000"),
                tna_mala,
                hoy,
                venc,
                ModalidadPlazoFijo.TRADICIONAL,
            )
        assert exc_t.value.status_code == 400
        assert exc_t.value.detail == "La tasa no puede ser negativa."

    for venc_malo in (hoy, hoy - timedelta(days=1)):
        with pytest.raises(HTTPException) as exc_v:
            validar_plazo_fijo(
                TipoCuenta.INVERSION,
                Moneda.ARS,
                Decimal("1000000"),
                Decimal("30"),
                hoy,
                venc_malo,
                ModalidadPlazoFijo.TRADICIONAL,
            )
        assert exc_v.value.status_code == 400
        assert (
            exc_v.value.detail
            == "La fecha de vencimiento tiene que ser posterior a la de inicio."
        )

    with pytest.raises(HTTPException) as exc_uva:
        validar_plazo_fijo(
            TipoCuenta.INVERSION,
            Moneda.USD,
            Decimal("1000"),
            Decimal("1"),
            hoy,
            venc,
            ModalidadPlazoFijo.UVA,
        )
    assert exc_uva.value.status_code == 400
    assert exc_uva.value.detail == "El plazo fijo UVA es solo en pesos."

    # Casos válidos: tradicional en pesos y UVA en pesos no levantan excepción
    validar_plazo_fijo(
        TipoCuenta.INVERSION,
        Moneda.ARS,
        Decimal("1000000"),
        Decimal("30"),
        hoy,
        venc,
        ModalidadPlazoFijo.TRADICIONAL,
    )
    validar_plazo_fijo(
        TipoCuenta.INVERSION,
        Moneda.ARS,
        Decimal("1000000"),
        Decimal("1"),
        hoy,
        hoy + timedelta(days=90),
        ModalidadPlazoFijo.UVA,
    )


def test_pf7_check_v1_en_sqlite(db_sqlite: Session):
    """PF.7: el CHECK de V1 rechaza un plazo fijo fuera de inversión o incompleto."""
    u = _crear_usuario(db_sqlite, "pf7")
    db_sqlite.commit()

    # Plazo fijo con tipo_cuenta dia_a_dia debe fallar por ck_billeteras_plazo_fijo
    b_invalida = Billetera(
        id=uuid.uuid4(),
        usuario_id=u.id,
        nombre="PF Malo",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("10000"),
        saldo_actual=Decimal("10000"),
        es_inversion=False,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        pf_monto=Decimal("10000"),
        pf_fecha_constitucion=HOY_PF,
        pf_fecha_vencimiento=HOY_PF + timedelta(days=30),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    db_sqlite.add(b_invalida)
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()


def test_pf8_plazo_fijo_nunca_paga(db_sqlite: Session):
    """PF.8: pago de resumen y prepagar_grupo rechazan un plazo fijo con 400 exacto."""
    u = _crear_usuario(db_sqlite, "pf8")
    b_base = Billetera(
        id=uuid.uuid4(),
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("500000.00"),
        saldo_actual=Decimal("500000.00"),
        es_inversion=False,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        entidad_id="galicia",
    )
    pf = _crear_pf(
        db_sqlite,
        u.id,
        "PF Galicia",
        Decimal("500000.00"),
        Decimal("30.00"),
        HOY_PF - timedelta(days=5),
        HOY_PF + timedelta(days=25),
    )
    cat = Categoria(
        id=uuid.uuid4(),
        nombre="Banco",
        tipo=TipoCategoria.EGRESO,
        estado=EstadoCategoria.ACTIVA,
    )
    db_sqlite.add_all([b_base, cat])
    db_sqlite.flush()

    sub = Subcategoria(
        id=uuid.uuid4(),
        categoria_id=cat.id,
        nombre="Tarjeta de crédito",
        estado=EstadoSubcategoria.ACTIVA,
        es_sistema=True,
    )
    tarjeta = TarjetaCredito(
        id=uuid.uuid4(),
        usuario_id=u.id,
        billetera_id=b_base.id,
        nombre="Visa 1234",
        red=RedTarjeta.VISA,
        dia_cierre=10,
        dia_vencimiento=20,
        moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
    )
    db_sqlite.add_all([sub, tarjeta])
    db_sqlite.flush()

    tx_padre = Transaccion(
        id=uuid.uuid4(),
        usuario_id=u.id,
        billetera_id=b_base.id,
        tarjeta_id=tarjeta.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("15000.00"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 5),
        descripcion="Compra prueba PF",
        metodo_pago=MetodoPago.CREDITO,
        es_padre_cuotas=True,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db_sqlite.add(tx_padre)
    db_sqlite.flush()

    grupo = GrupoCuotas(
        id=uuid.uuid4(),
        usuario_id=u.id,
        tarjeta_id=tarjeta.id,
        transaccion_padre_id=tx_padre.id,
        descripcion="Compra prueba PF",
        monto_total=Decimal("15000.00"),
        total_financiado=Decimal("15000.00"),
        cantidad_cuotas=1,
        moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
        primer_vencimiento=HOY_PF,
    )
    db_sqlite.add(grupo)
    db_sqlite.flush()

    tx_hija = Transaccion(
        id=uuid.uuid4(),
        usuario_id=u.id,
        billetera_id=b_base.id,
        tarjeta_id=tarjeta.id,
        grupo_cuotas_id=grupo.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("15000.00"),
        moneda=Moneda.ARS,
        fecha=HOY_PF,
        descripcion="Compra prueba PF (Cuota 1/1)",
        metodo_pago=MetodoPago.CREDITO,
        es_cuota_hija=True,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    db_sqlite.add(tx_hija)
    db_sqlite.flush()

    cuota = Cuota(
        id=uuid.uuid4(),
        grupo_id=grupo.id,
        transaccion_id=tx_hija.id,
        numero_cuota=1,
        monto_proyectado=Decimal("15000.00"),
        fecha_vencimiento=HOY_PF,
        pagada=False,
    )
    db_sqlite.add(cuota)
    db_sqlite.commit()

    with pytest.raises(HTTPException) as exc_resumen:
        pago_resumen_service.pagar_resumen_tarjeta(
            db=db_sqlite,
            usuario_id=u.id,
            tarjeta_id=tarjeta.id,
            fecha_pago=HOY_PF,
            fecha_resumen=HOY_PF,
            moneda=Moneda.ARS,
            billetera_id=pf.id,
        )
    assert exc_resumen.value.status_code == 400
    assert exc_resumen.value.detail == ERR_NO_ADMITE

    with pytest.raises(HTTPException) as exc_prepago:
        cuotas_service.prepagar_grupo(
            db=db_sqlite,
            grupo_id=grupo.id,
            usuario_id=u.id,
            billetera_id=pf.id,
        )
    assert exc_prepago.value.status_code == 400
    assert exc_prepago.value.detail == ERR_NO_ADMITE
