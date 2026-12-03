"""Pruebas de alta y edición de cuentas, metas al archivar/borrar y estimar (Partes B y D)."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
import sqlite3
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_user
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.billetera import (
    Billetera,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import metas_cuentas_service, usuario_service
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina


@pytest.fixture
def db_sqlite(monkeypatch):
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID."""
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
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_local()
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


def _crear_usuario(db: Session, sufijo: str) -> Usuario:
    """Crea un usuario activo en la sesión de prueba."""
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc3a_cta_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Usuario {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        is_admin=False,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _cliente_con_usuario(db: Session, user: Usuario) -> TestClient:
    """Construye TestClient con dependencias de BD y usuario sobreescritas."""
    def _override_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(fastapi_app)


def _conteos(db: Session) -> tuple[int, int]:
    """Devuelve (cantidad de cuentas, cantidad de contenedores) en BD."""
    n_bill = db.execute(select(func.count(Billetera.id))).scalar_one()
    n_cont = db.execute(select(func.count(Contenedor.id))).scalar_one()
    return int(n_bill), int(n_cont)


def _mensaje_error(resp) -> str:
    """Extrae el mensaje de error estandarizado de una respuesta FastAPI."""
    data = resp.json()
    if isinstance(data, dict) and "error" in data and isinstance(data["error"], dict):
        return str(data["error"]["message"])
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])
    return str(data)


def _armar_p1(db: Session) -> tuple[Usuario, dict[str, Billetera]]:
    """Crea persona P1 con Galicia, Galicia USD, Reserva e IOL."""
    u = _crear_usuario(db, "p1")
    hoy = hoy_argentina()
    t0 = datetime.combine(hoy, time(10, 0), tzinfo=TZ_ARGENTINA)

    galicia = Billetera(
        usuario_id=u.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0,
    )
    db.add(galicia)
    db.flush()

    galicia_usd = Billetera(
        usuario_id=u.id,
        nombre="Galicia USD",
        moneda=Moneda.USD,
        saldo_inicial=Decimal("50.00"),
        saldo_actual=Decimal("50.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t0 + timedelta(minutes=1),
    )
    db.add(galicia_usd)
    db.flush()

    reserva = Billetera(
        usuario_id=u.id,
        nombre="Reserva",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        fecha_creacion=t0 + timedelta(minutes=2),
    )
    db.add(reserva)
    db.flush()

    iol = Billetera(
        usuario_id=u.id,
        nombre="IOL",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("200000.00"),
        saldo_actual=Decimal("200000.00"),
        entidad_id="iol",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        fecha_creacion=t0 + timedelta(minutes=3),
    )
    db.add(iol)
    db.commit()

    for b in (galicia, galicia_usd, reserva, iol):
        db.refresh(b)

    return u, {
        "galicia": galicia,
        "galicia_usd": galicia_usd,
        "reserva": reserva,
        "iol": iol,
    }


def _crear_meta(
    db: Session, usuario_id: uuid.UUID, nombre: str, objetivo: Decimal
) -> Meta:
    """Crea una meta activa en ARS sin aportes."""
    m = Meta(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        monto_objetivo=objetivo,
        moneda=Moneda.ARS,
        monto_actual=Decimal("0.00"),
        estado=EstadoMeta.ACTIVA,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


def test_al1_alta_apartado_en_contenedor(db_sqlite: Session):
    """AL.1: alta de apartado en Galicia exige propósito y asigna orden y nombre visible."""
    u, ctas = _armar_p1(db_sqlite)
    cont_gal_id = str(ctas["galicia"].contenedor_id)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        antes = _conteos(db_sqlite)
        r_err = client.post(
            "/billeteras",
            json={
                "nombre": "Para el alquiler",
                "moneda": "ARS",
                "tipo_cuenta": "apartado",
                "contenedor_id": cont_gal_id,
            },
        )
        assert r_err.status_code == 400
        assert _mensaje_error(r_err) == "Falta elegir para qué es el apartado."
        assert _conteos(db_sqlite) == antes

        r_ok = client.post(
            "/billeteras",
            json={
                "nombre": "Para el alquiler",
                "moneda": "ARS",
                "tipo_cuenta": "apartado",
                "proposito_apartado": "gastos_mes",
                "contenedor_id": cont_gal_id,
            },
        )
        assert r_ok.status_code == 201, r_ok.text
        d = r_ok.json()
        assert d["tipo_cuenta"] == "apartado"
        assert d["proposito_apartado"] == "gastos_mes"
        assert d["contenedor_id"] == cont_gal_id
        assert d["orden_en_contenedor"] == 3
        assert d["principal_de_moneda"] is False
        assert d["nombre_visible"] == "Galicia · Para el alquiler"
        assert Decimal(str(d["saldo_actual"])) == Decimal("0.00")
    finally:
        fastapi_app.dependency_overrides.clear()


def test_al2_validaciones_alta(db_sqlite: Session):
    """AL.2: todas las validaciones de alta devuelven 400/404 exactos sin guardar nada."""
    u, _ = _armar_p1(db_sqlite)
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)
    cont_ef = db_sqlite.execute(
        select(Contenedor).where(
            Contenedor.usuario_id == u.id, Contenedor.es_efectivo.is_(True)
        )
    ).scalar_one()

    u_otro = _crear_usuario(db_sqlite, "otro")
    b_otro = Billetera(
        usuario_id=u_otro.id, nombre="Ajena", moneda=Moneda.ARS
    )
    db_sqlite.add(b_otro)
    db_sqlite.commit()
    db_sqlite.refresh(b_otro)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        casos = [
            (
                {
                    "nombre": "Mala 1",
                    "moneda": "ARS",
                    "tipo_cuenta": "dia_a_dia",
                    "proposito_apartado": "ahorro",
                },
                400,
                "Solo los apartados llevan para qué son.",
            ),
            (
                {
                    "nombre": "Ef Malo",
                    "moneda": "ARS",
                    "es_efectivo": True,
                    "tipo_cuenta": "apartado",
                    "proposito_apartado": "ahorro",
                },
                400,
                "El efectivo solo puede ser una cuenta del día a día.",
            ),
            (
                {
                    "nombre": "Banco en Ef",
                    "moneda": "ARS",
                    "es_efectivo": False,
                    "contenedor_id": str(cont_ef.id),
                },
                400,
                "Las cuentas de efectivo van solo en la billetera Efectivo.",
            ),
            (
                {
                    "nombre": "En Ajena",
                    "moneda": "ARS",
                    "contenedor_id": str(b_otro.contenedor_id),
                },
                404,
                "No se encontró esa billetera.",
            ),
            (
                {
                    "nombre": "En Inexistente",
                    "moneda": "ARS",
                    "contenedor_id": str(uuid.uuid4()),
                },
                404,
                "No se encontró esa billetera.",
            ),
            (
                {
                    "nombre": "Contradictoria",
                    "moneda": "ARS",
                    "es_inversion": True,
                    "tipo_cuenta": "dia_a_dia",
                },
                400,
                "El tipo de cuenta no coincide con lo marcado como inversión.",
            ),
            (
                {
                    "nombre": "Ef Tope",
                    "moneda": "ARS",
                    "es_efectivo": True,
                    "tope_tasa": "1000000.00",
                },
                400,
                "Una billetera de efectivo no puede tener tasa.",
            ),
        ]
        for payload, esperado_st, esperado_msg in casos:
            antes = _conteos(db_sqlite)
            r = client.post("/billeteras", json=payload)
            assert r.status_code == esperado_st, (payload, r.text)
            assert _mensaje_error(r) == esperado_msg, payload
            assert _conteos(db_sqlite) == antes, payload
    finally:
        fastapi_app.dependency_overrides.clear()


def test_al3_compatibilidad_alta(db_sqlite: Session):
    """AL.3: alta sin campos nuevos mantiene compatibilidad y ubicación automática."""
    u, ctas = _armar_p1(db_sqlite)
    cont_iol_id = str(ctas["iol"].contenedor_id)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r1 = client.post(
            "/billeteras",
            json={
                "nombre": "IOL Dólares",
                "moneda": "USD",
                "es_inversion": True,
                "bank_id": "iol",
            },
        )
        assert r1.status_code == 201, r1.text
        d1 = r1.json()
        assert d1["tipo_cuenta"] == "inversion"
        assert d1["contenedor_id"] == cont_iol_id

        r2 = client.post(
            "/billeteras",
            json={"nombre": "Caja Chica", "moneda": "ARS"},
        )
        assert r2.status_code == 201, r2.text
        d2 = r2.json()
        assert d2["tipo_cuenta"] == "dia_a_dia"
        cont_nuevo = db_sqlite.get(Contenedor, uuid.UUID(d2["contenedor_id"]))
        assert cont_nuevo is not None
        assert cont_nuevo.nombre == "Caja Chica"
    finally:
        fastapi_app.dependency_overrides.clear()


def test_al4_plazo_fijo_alta_y_validaciones(db_sqlite: Session):
    """AL.4: alta de plazo fijo carga saldo/fecha y valida reglas exactas."""
    u, ctas = _armar_p1(db_sqlite)
    cont_gal_id = str(ctas["galicia"].contenedor_id)
    hoy = hoy_argentina()
    const = (hoy - timedelta(days=30)).isoformat()
    venc = (hoy + timedelta(days=5)).isoformat()
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        base_pf = {
            "nombre": "Plazo fijo Galicia",
            "moneda": "ARS",
            "tipo_cuenta": "inversion",
            "contenedor_id": cont_gal_id,
            "tna": "30.00",
            "pf_monto": "1000000.00",
            "pf_fecha_constitucion": const,
            "pf_fecha_vencimiento": venc,
            "pf_modalidad": "tradicional",
        }
        r_ok = client.post("/billeteras", json=base_pf)
        assert r_ok.status_code == 201, r_ok.text
        d = r_ok.json()
        assert Decimal(str(d["saldo_inicial"])) == Decimal("1000000.00")
        assert Decimal(str(d["saldo_actual"])) == Decimal("1000000.00")
        assert d["fecha_saldo"] == const
        assert Decimal(str(d["pf_monto"])) == Decimal("1000000.00")
        assert d["pf_fecha_constitucion"] == const
        assert d["pf_fecha_vencimiento"] == venc
        assert d["pf_modalidad"] == "tradicional"
        assert d["tipo_cuenta"] == "inversion"
        assert d["principal_de_moneda"] is False

        errores = [
            (
                {**base_pf, "tipo_cuenta": "dia_a_dia"},
                "Un plazo fijo tiene que ser una cuenta de inversión.",
            ),
            (
                {**base_pf, "pf_modalidad": "uva", "moneda": "USD"},
                "El plazo fijo UVA es solo en pesos.",
            ),
            (
                {**base_pf, "pf_fecha_vencimiento": const},
                "La fecha de vencimiento tiene que ser posterior a la de inicio.",
            ),
            (
                {k: v for k, v in base_pf.items() if k != "tna"},
                "La tasa no puede ser negativa.",
            ),
            (
                {
                    **base_pf,
                    "pf_fecha_constitucion": (hoy + timedelta(days=1)).isoformat(),
                    "pf_fecha_vencimiento": (hoy + timedelta(days=31)).isoformat(),
                },
                "La fecha de inicio no puede ser futura.",
            ),
        ]
        for payload, msg in errores:
            antes = _conteos(db_sqlite)
            r = client.post("/billeteras", json=payload)
            assert r.status_code == 400, (payload, r.text)
            assert _mensaje_error(r) == msg
            assert _conteos(db_sqlite) == antes
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ed1_patch_tipo_con_meta(db_sqlite: Session):
    """ED.1: PATCH bloquea cambiar tipo/propósito si respalda meta, permite inversión."""
    u, ctas = _armar_p1(db_sqlite)
    reserva = ctas["reserva"]
    viaje = _crear_meta(db_sqlite, u.id, "Viaje", Decimal("500000.00"))
    metas_cuentas_service.unir_cuenta(db_sqlite, u.id, viaje.id, reserva.id, None)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        esperado = (
            "Esa cuenta respalda la meta Viaje. Separala de la meta primero."
        )
        r1 = client.patch(
            f"/billeteras/{reserva.id}", json={"tipo_cuenta": "dia_a_dia"}
        )
        assert r1.status_code == 400
        assert _mensaje_error(r1) == esperado

        r2 = client.patch(
            f"/billeteras/{reserva.id}", json={"proposito_apartado": "gastos_mes"}
        )
        assert r2.status_code == 400
        assert _mensaje_error(r2) == esperado

        r3 = client.patch(
            f"/billeteras/{reserva.id}", json={"tipo_cuenta": "inversion"}
        )
        assert r3.status_code == 200, r3.text
        d3 = r3.json()
        assert d3["tipo_cuenta"] == "inversion"
        assert d3["proposito_apartado"] is None

        mc = db_sqlite.execute(
            select(MetaCuenta).where(MetaCuenta.billetera_id == reserva.id)
        ).scalar_one_or_none()
        assert mc is not None
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ed2_patch_tipo_sin_meta(db_sqlite: Session):
    """ED.2: PATCH de tipo sin meta valida propósito y mantiene compatibilidad es_inversion."""
    u, ctas = _armar_p1(db_sqlite)
    iol = ctas["iol"]
    galicia = ctas["galicia"]
    gastos = Billetera(
        usuario_id=u.id,
        nombre="Alquiler",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.GASTOS_MES,
    )
    db_sqlite.add(gastos)
    db_sqlite.commit()
    db_sqlite.refresh(gastos)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r1 = client.patch(f"/billeteras/{iol.id}", json={"tipo_cuenta": "apartado"})
        assert r1.status_code == 400
        assert _mensaje_error(r1) == "Falta elegir para qué es el apartado."

        r2 = client.patch(
            f"/billeteras/{iol.id}",
            json={"tipo_cuenta": "apartado", "proposito_apartado": "ahorro"},
        )
        assert r2.status_code == 200, r2.text
        db_sqlite.expire_all()
        iol_db = db_sqlite.get(Billetera, iol.id)
        assert iol_db is not None
        assert iol_db.es_inversion is False

        r3 = client.patch(
            f"/billeteras/{galicia.id}", json={"proposito_apartado": "ahorro"}
        )
        assert r3.status_code == 400
        assert _mensaje_error(r3) == "Solo los apartados llevan para qué son."

        r4 = client.patch(
            f"/billeteras/{gastos.id}", json={"es_inversion": True}
        )
        assert r4.status_code == 200, r4.text
        d4 = r4.json()
        assert d4["tipo_cuenta"] == "inversion"
        assert d4["proposito_apartado"] is None
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ed3_patch_plazo_fijo_y_tope_tasa(db_sqlite: Session):
    """ED.3: PATCH de plazo fijo (editar, borrar) y tope_tasa en Galicia y Efectivo."""
    u, ctas = _armar_p1(db_sqlite)
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)
    ef_ars = db_sqlite.execute(
        select(Billetera).where(
            Billetera.usuario_id == u.id,
            Billetera.es_efectivo.is_(True),
            Billetera.moneda == Moneda.ARS,
        )
    ).scalar_one()
    hoy = hoy_argentina()
    const = (hoy - timedelta(days=30)).isoformat()
    venc = (hoy + timedelta(days=5)).isoformat()
    venc_nuevo = (hoy + timedelta(days=40)).isoformat()

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_alta = client.post(
            "/billeteras",
            json={
                "nombre": "Plazo fijo Galicia",
                "moneda": "ARS",
                "tipo_cuenta": "inversion",
                "contenedor_id": str(ctas["galicia"].contenedor_id),
                "tna": "30.00",
                "pf_monto": "1000000.00",
                "pf_fecha_constitucion": const,
                "pf_fecha_vencimiento": venc,
                "pf_modalidad": "tradicional",
            },
        )
        assert r_alta.status_code == 201
        pf_id = r_alta.json()["id"]

        r_err = client.patch(
            f"/billeteras/{pf_id}", json={"tipo_cuenta": "dia_a_dia"}
        )
        assert r_err.status_code == 400
        assert (
            _mensaje_error(r_err)
            == "Un plazo fijo tiene que ser una cuenta de inversión."
        )

        r_venc = client.patch(
            f"/billeteras/{pf_id}", json={"pf_fecha_vencimiento": venc_nuevo}
        )
        assert r_venc.status_code == 200, r_venc.text
        d_venc = r_venc.json()
        assert d_venc["pf_fecha_vencimiento"] == venc_nuevo
        assert Decimal(str(d_venc["saldo_actual"])) == Decimal("1000000.00")

        r_clr = client.patch(
            f"/billeteras/{pf_id}",
            json={
                "pf_monto": None,
                "pf_fecha_constitucion": None,
                "pf_fecha_vencimiento": None,
                "pf_modalidad": None,
            },
        )
        assert r_clr.status_code == 200, r_clr.text
        d_clr = r_clr.json()
        assert d_clr["pf_monto"] is None
        assert d_clr["pf_fecha_constitucion"] is None
        assert d_clr["pf_fecha_vencimiento"] is None
        assert d_clr["pf_modalidad"] is None
        assert Decimal(str(d_clr["saldo_actual"])) == Decimal("1000000.00")
        assert d_clr["tipo_cuenta"] == "inversion"

        r_tope = client.patch(
            f"/billeteras/{ctas['galicia'].id}", json={"tope_tasa": "500000.00"}
        )
        assert r_tope.status_code == 200
        assert Decimal(str(r_tope.json()["tope_tasa"])) == Decimal("500000.00")

        r_ef = client.patch(
            f"/billeteras/{ef_ars.id}", json={"tope_tasa": "1.00"}
        )
        assert r_ef.status_code == 400
        assert (
            _mensaje_error(r_ef)
            == "Una billetera de efectivo no puede tener tasa."
        )
    finally:
        fastapi_app.dependency_overrides.clear()


def test_dm1_archivar_cuenta_de_meta(db_sqlite: Session):
    """DM.1: archivar cuenta que respalda una meta la separa y recalcula el estado."""
    u, ctas = _armar_p1(db_sqlite)
    reserva = ctas["reserva"]
    viaje = _crear_meta(db_sqlite, u.id, "Viaje", Decimal("20000.00"))
    metas_cuentas_service.unir_cuenta(db_sqlite, u.id, viaje.id, reserva.id, None)
    db_sqlite.refresh(viaje)
    assert viaje.estado == EstadoMeta.COMPLETADA
    aportes_antes = viaje.aportes_en_cuentas

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r = client.post(f"/billeteras/{reserva.id}/archivar")
        assert r.status_code == 200, r.text
        db_sqlite.expire_all()

        mc = db_sqlite.execute(
            select(MetaCuenta).where(MetaCuenta.billetera_id == reserva.id)
        ).scalar_one_or_none()
        assert mc is None

        viaje_desp = db_sqlite.get(Meta, viaje.id)
        assert viaje_desp is not None
        assert viaje_desp.aportes_en_cuentas == aportes_antes
        assert viaje_desp.estado == EstadoMeta.ACTIVA
    finally:
        fastapi_app.dependency_overrides.clear()


def test_dm2_borrar_cuenta_de_meta(db_sqlite: Session):
    """DM.2: borrar cuenta de meta la separa, recalcula estado y limpia contenedor."""
    u, _ = _armar_p1(db_sqlite)
    fondo = Billetera(
        usuario_id=u.id,
        nombre="Fondo",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("30000.00"),
        saldo_actual=Decimal("30000.00"),
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    db_sqlite.add(fondo)
    db_sqlite.commit()
    db_sqlite.refresh(fondo)
    fondo_id = fondo.id
    cont_fondo_id = fondo.contenedor_id

    moto = _crear_meta(db_sqlite, u.id, "Moto", Decimal("20000.00"))
    metas_cuentas_service.unir_cuenta(db_sqlite, u.id, moto.id, fondo_id, None)
    db_sqlite.refresh(moto)
    assert moto.estado == EstadoMeta.COMPLETADA

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r = client.delete(f"/billeteras/{fondo_id}")
        assert r.status_code == 204, r.text
        db_sqlite.expire_all()

        assert db_sqlite.get(Billetera, fondo_id) is None
        mc = db_sqlite.execute(
            select(MetaCuenta).where(MetaCuenta.billetera_id == fondo_id)
        ).scalar_one_or_none()
        assert mc is None

        moto_desp = db_sqlite.get(Meta, moto.id)
        assert moto_desp is not None
        assert moto_desp.estado == EstadoMeta.ACTIVA
        assert db_sqlite.get(Contenedor, cont_fondo_id) is None
    finally:
        fastapi_app.dependency_overrides.clear()


def test_dm3_archivar_billetera_con_cuenta_de_meta(db_sqlite: Session):
    """DM.3: archivar billetera completa separa las metas de sus cuentas."""
    u, ctas = _armar_p1(db_sqlite)
    reserva = ctas["reserva"]
    viaje = _crear_meta(db_sqlite, u.id, "Viaje", Decimal("20000.00"))
    metas_cuentas_service.unir_cuenta(db_sqlite, u.id, viaje.id, reserva.id, None)
    db_sqlite.refresh(viaje)
    assert viaje.estado == EstadoMeta.COMPLETADA

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r = client.post(f"/contenedores/{ctas['galicia'].contenedor_id}/archivar")
        assert r.status_code == 200, r.text
        db_sqlite.expire_all()

        mc = db_sqlite.execute(
            select(MetaCuenta).where(MetaCuenta.billetera_id == reserva.id)
        ).scalar_one_or_none()
        assert mc is None
        viaje_desp = db_sqlite.get(Meta, viaje.id)
        assert viaje_desp is not None
        assert viaje_desp.estado == EstadoMeta.ACTIVA
    finally:
        fastapi_app.dependency_overrides.clear()


def test_er1_estimar_rendimiento_con_moneda_y_tipo(db_sqlite: Session):
    """ER.1: estimar-rendimiento respeta moneda (USD sin catálogo) y tipo_cuenta."""
    u, _ = _armar_p1(db_sqlite)
    hoy = hoy_argentina()
    fila_uala = TasaEntidad(
        fuente="argentinadatos_cuentas",
        clave="UALA",
        tna=Decimal("30.0000"),
        tope=Decimal("1000000.00"),
        fecha_dato=hoy,
    )
    db_sqlite.add(fila_uala)
    db_sqlite.commit()

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_ars = client.get(
            "/billeteras/estimar-rendimiento?saldo=100000&entidad_id=uala"
        )
        assert r_ars.status_code == 200, r_ars.text
        d_ars = r_ars.json()
        assert d_ars["tna"] is not None
        assert Decimal(str(d_ars["tna"])) == Decimal("30")
        assert d_ars["por_dia"] is not None
        assert d_ars["por_mes"] is not None

        r_usd = client.get(
            "/billeteras/estimar-rendimiento"
            "?saldo=100000&entidad_id=uala&moneda=USD"
        )
        assert r_usd.status_code == 200, r_usd.text
        d_usd = r_usd.json()
        assert d_usd["tna"] is None
        assert d_usd["por_dia"] is None
        assert d_usd["por_mes"] is None

        r_ap = client.get(
            "/billeteras/estimar-rendimiento"
            "?saldo=100000&entidad_id=uala&tipo_cuenta=apartado"
        )
        assert r_ap.status_code == 200, r_ap.text
        assert r_ap.json() == d_ars
    finally:
        fastapi_app.dependency_overrides.clear()
