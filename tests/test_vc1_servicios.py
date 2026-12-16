"""Pruebas de servicios, rutas de borrado y restricciones CHECK (Parte S — fase_vc1_modelo)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import sqlite3
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as sa_types

from app.core.auth import get_current_admin_user, get_current_user
from app.core.database import Base, get_db
from app.core.security import get_password_hash
from app.main import app as fastapi_app
from app.models.billetera import (
    Billetera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import cuentas_service, meta_service, usuario_service
from app.utils.fecha import TZ_ARGENTINA


@pytest.fixture
def db_sqlite(monkeypatch):
    """Sesión SQLite en memoria con compatibilidad JSONB/UUID para tests de Parte S."""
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


def _crear_usuario(
    db: Session,
    sufijo: str,
    is_admin: bool = False,
    password: str | None = None,
) -> Usuario:
    u = Usuario(
        id=uuid.uuid4(),
        email=f"vc1_sv_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
        nombre=f"Usuario {sufijo}",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.ADMIN if is_admin else RolUsuario.USUARIO,
        is_admin=is_admin,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        password_hash=get_password_hash(password) if password else None,
        password_configurada=bool(password),
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _crear_meta(db: Session, usuario_id: uuid.UUID, nombre: str = "Viaje") -> Meta:
    m = Meta(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        monto_objetivo=Decimal("100000.00"),
        moneda=Moneda.ARS,
        monto_actual=Decimal("0.00"),
        estado=EstadoMeta.ACTIVA,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


def _cliente_con_usuario(db: Session, user: Usuario, admin: Usuario | None = None):
    """Construye TestClient con dependencias de BD y usuario sobreescritas."""
    def _override_db():
        yield db

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: user
    if admin is not None:
        fastapi_app.dependency_overrides[get_current_admin_user] = lambda: admin
    return TestClient(fastapi_app)


def test_sv1_delete_billetera_limpia_contenedor_y_meta_cuenta(db_sqlite: Session):
    """SV.1: DELETE billetera borra contenedor vacío, promueve otra ppal y borra MetaCuenta."""
    u = _crear_usuario(db_sqlite, "sv1")
    b_sola = Billetera(usuario_id=u.id, nombre="Caja sola", moneda=Moneda.ARS)
    b_g1 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 1",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        fecha_creacion=datetime(2026, 6, 1, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    b_g2 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 2",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        fecha_creacion=datetime(2026, 6, 2, 12, 0, tzinfo=TZ_ARGENTINA),
    )
    b_ef = Billetera(
        usuario_id=u.id, nombre="Efectivo Pesos", moneda=Moneda.ARS, es_efectivo=True
    )
    db_sqlite.add_all([b_sola, b_g1, b_g2, b_ef])
    db_sqlite.commit()
    db_sqlite.refresh(b_sola)
    db_sqlite.refresh(b_g1)
    db_sqlite.refresh(b_g2)

    b_sola_id = b_sola.id
    b_g1_id = b_g1.id
    b_g2_id = b_g2.id
    b_ef_id = b_ef.id
    cont_sola_id = b_sola.contenedor_id
    cont_g_id = b_g1.contenedor_id
    assert b_g1.principal_de_moneda is True
    assert b_g2.principal_de_moneda is False

    meta = _crear_meta(db_sqlite, u.id, "Fondo SV1")
    mc = MetaCuenta(meta_id=meta.id, billetera_id=b_sola_id)
    db_sqlite.add(mc)
    db_sqlite.commit()

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        # 1. Borrar cuenta sola con MetaCuenta -> contenedor y MetaCuenta desaparecen
        r1 = client.delete(f"/billeteras/{b_sola_id}")
        assert r1.status_code == 204
        assert r1.text == ""
        db_sqlite.expire_all()
        assert db_sqlite.get(Contenedor, cont_sola_id) is None
        assert (
            db_sqlite.execute(
                select(MetaCuenta).where(MetaCuenta.billetera_id == b_sola_id)
            ).scalar_one_or_none()
            is None
        )

        # 2. Borrar principal de Galicia (2 cuentas ARS) -> la otra queda principal
        r2 = client.delete(f"/billeteras/{b_g1_id}")
        assert r2.status_code == 204
        db_sqlite.expire_all()
        assert db_sqlite.get(Contenedor, cont_g_id) is not None
        b_g2_ref = db_sqlite.get(Billetera, b_g2_id)
        assert b_g2_ref is not None
        assert b_g2_ref.principal_de_moneda is True
        assert cuentas_service.verificar_invariantes(db_sqlite, u.id) == []

        # 3. Textos de error iguales a hoy (efectivo y no encontrada)
        r_ef = client.delete(f"/billeteras/{b_ef_id}")
        assert r_ef.status_code == 400
        assert (
            r_ef.json()["error"]["message"]
            == "Las billeteras de efectivo no se pueden eliminar."
        )

        r_404 = client.delete(f"/billeteras/{uuid.uuid4()}")
        assert r_404.status_code == 404
        assert r_404.json()["error"]["message"] == "No se encontró esa billetera."
    finally:
        fastapi_app.dependency_overrides.clear()


def test_sv2_eliminar_usuario_y_ruta_admin_borran_contenedores_y_metas_cuentas(
    db_sqlite: Session,
):
    """SV.2: eliminar_usuario y DELETE admin borran contenedores/metas_cuentas solo del usuario."""
    u1 = _crear_usuario(db_sqlite, "sv2_u1")
    u2 = _crear_usuario(db_sqlite, "sv2_u2")
    u_otro = _crear_usuario(db_sqlite, "sv2_otro")
    admin = _crear_usuario(db_sqlite, "sv2_admin", is_admin=True, password="AdminPass123!")

    for usr in (u1, u2, u_otro):
        b = Billetera(usuario_id=usr.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia")
        db_sqlite.add(b)
        db_sqlite.commit()
        m = _crear_meta(db_sqlite, usr.id, "Meta")
        db_sqlite.add(MetaCuenta(meta_id=m.id, billetera_id=b.id))
        db_sqlite.commit()

    # 1. Servicio directo sobre u1
    usuario_service.eliminar_usuario(db_sqlite, u1)
    assert (
        db_sqlite.execute(
            select(Contenedor).where(Contenedor.usuario_id == u1.id)
        ).scalars().all()
        == []
    )
    assert (
        len(
            db_sqlite.execute(
                select(Contenedor).where(Contenedor.usuario_id == u_otro.id)
            ).scalars().all()
        )
        == 1
    )

    # 2. Ruta del admin sobre u2
    client = _cliente_con_usuario(db_sqlite, admin, admin=admin)
    try:
        resp = client.request(
            "DELETE",
            f"/v1/admin/usuarios/{u2.id}",
            json={
                "email_confirmacion": u2.email,
                "password_actual": "AdminPass123!",
            },
        )
        assert resp.status_code == 200, resp.text
    finally:
        fastapi_app.dependency_overrides.clear()

    db_sqlite.expire_all()
    assert (
        db_sqlite.execute(
            select(Contenedor).where(Contenedor.usuario_id == u2.id)
        ).scalars().all()
        == []
    )
    # u_otro mantiene su contenedor y su MetaCuenta
    conts_otro = db_sqlite.execute(
        select(Contenedor).where(Contenedor.usuario_id == u_otro.id)
    ).scalars().all()
    assert len(conts_otro) == 1
    mcs_restantes = db_sqlite.execute(select(MetaCuenta)).scalars().all()
    assert len(mcs_restantes) == 1


def test_sv3_eliminar_meta_borra_meta_cuenta_y_conserva_cuenta(db_sqlite: Session):
    """SV.3: eliminar_meta borra filas de metas_cuentas y conserva la cuenta."""
    u = _crear_usuario(db_sqlite, "sv3")
    b = Billetera(usuario_id=u.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia")
    db_sqlite.add(b)
    db_sqlite.commit()
    m = _crear_meta(db_sqlite, u.id, "Meta SV3")
    db_sqlite.add(MetaCuenta(meta_id=m.id, billetera_id=b.id))
    db_sqlite.commit()

    meta_service.eliminar_meta(db_sqlite, u.id, m.id)
    db_sqlite.expire_all()

    assert db_sqlite.get(Meta, m.id) is None
    assert (
        db_sqlite.execute(
            select(MetaCuenta).where(MetaCuenta.meta_id == m.id)
        ).scalars().all()
        == []
    )
    assert db_sqlite.get(Billetera, b.id) is not None


def _armar_galicia_unida(db: Session, u: Usuario) -> tuple[Contenedor, Billetera, Billetera]:
    """Crea un contenedor Galicia union_automatica con 2 cuentas (ARS y USD)."""
    cont = Contenedor(
        usuario_id=u.id,
        nombre="Galicia",
        entidad_id="galicia",
        es_efectivo=False,
        orden=0,
        origen=OrigenContenedor.UNION_AUTOMATICA,
        aviso_union_pendiente=True,
    )
    db.add(cont)
    db.flush()
    b_ars = Billetera(
        usuario_id=u.id,
        contenedor=cont,
        nombre="Galicia Pesos",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        saldo_inicial=Decimal("10000.00"),
        saldo_actual=Decimal("15000.00"),
        orden_en_contenedor=0,
    )
    b_usd = Billetera(
        usuario_id=u.id,
        contenedor=cont,
        nombre="Galicia USD",
        moneda=Moneda.USD,
        entidad_id="galicia",
        saldo_inicial=Decimal("200.00"),
        saldo_actual=Decimal("350.00"),
        orden_en_contenedor=1,
    )
    db.add_all([b_ars, b_usd])
    db.commit()
    db.refresh(cont)
    db.refresh(b_ars)
    db.refresh(b_usd)
    return cont, b_ars, b_usd


def test_sv4_separar_contenedor_y_validaciones(db_sqlite: Session):
    """SV.4: Separar Galicia union_automatica y rechazar efectivo/migracion/1 cuenta/ajeno."""
    u = _crear_usuario(db_sqlite, "sv4")
    u_otro = _crear_usuario(db_sqlite, "sv4_otro")

    cont_g, b_ars, b_usd = _armar_galicia_unida(db_sqlite, u)

    # Efectivo con 2 cuentas (no separable)
    cont_ef = Contenedor(
        usuario_id=u.id,
        nombre="Efectivo",
        entidad_id=None,
        es_efectivo=True,
        orden=1,
        origen=OrigenContenedor.UNION_AUTOMATICA,
        aviso_union_pendiente=False,
    )
    db_sqlite.add(cont_ef)
    db_sqlite.flush()
    db_sqlite.add_all(
        [
            Billetera(
                usuario_id=u.id,
                contenedor=cont_ef,
                nombre="Efectivo Pesos",
                moneda=Moneda.ARS,
                es_efectivo=True,
                orden_en_contenedor=0,
            ),
            Billetera(
                usuario_id=u.id,
                contenedor=cont_ef,
                nombre="Efectivo Dólares",
                moneda=Moneda.USD,
                es_efectivo=True,
                orden_en_contenedor=1,
            ),
        ]
    )

    # Contenedor origen migracion con 2 cuentas (no separable)
    cont_mig = Contenedor(
        usuario_id=u.id,
        nombre="BBVA",
        entidad_id="bbva",
        es_efectivo=False,
        orden=2,
        origen=OrigenContenedor.MIGRACION,
        aviso_union_pendiente=False,
    )
    db_sqlite.add(cont_mig)
    db_sqlite.flush()
    db_sqlite.add_all(
        [
            Billetera(
                usuario_id=u.id,
                contenedor=cont_mig,
                nombre="BBVA ARS",
                moneda=Moneda.ARS,
                entidad_id="bbva",
                orden_en_contenedor=0,
            ),
            Billetera(
                usuario_id=u.id,
                contenedor=cont_mig,
                nombre="BBVA USD",
                moneda=Moneda.USD,
                entidad_id="bbva",
                orden_en_contenedor=1,
            ),
        ]
    )

    # Contenedor union_automatica con 1 sola cuenta (no separable)
    cont_una = Contenedor(
        usuario_id=u.id,
        nombre="Macro",
        entidad_id="macro",
        es_efectivo=False,
        orden=3,
        origen=OrigenContenedor.UNION_AUTOMATICA,
        aviso_union_pendiente=False,
    )
    db_sqlite.add(cont_una)
    db_sqlite.flush()
    db_sqlite.add(
        Billetera(
            usuario_id=u.id,
            contenedor=cont_una,
            nombre="Macro",
            moneda=Moneda.ARS,
            entidad_id="macro",
            orden_en_contenedor=0,
        )
    )
    db_sqlite.commit()

    # Rechazos
    for invalido in (cont_ef, cont_mig, cont_una):
        with pytest.raises(ValueError) as exc:
            cuentas_service.separar_contenedor(db_sqlite, u.id, invalido.id)
        assert str(exc.value) == "Esta billetera no se puede separar."

    with pytest.raises(LookupError) as exc_ajeno:
        cuentas_service.separar_contenedor(db_sqlite, u_otro.id, cont_g.id)
    assert str(exc_ajeno.value) == "No se encontró esa billetera."

    # Separar Galicia
    res = cuentas_service.separar_contenedor(db_sqlite, u.id, cont_g.id)
    assert len(res) == 2
    assert res[0].id == cont_g.id
    assert res[0].nombre == "Galicia"
    assert res[0].aviso_union_pendiente is False
    assert res[1].nombre == "Galicia USD"
    assert res[1].entidad_id == "galicia"
    assert res[1].origen == OrigenContenedor.SEPARADA
    assert res[1].aviso_union_pendiente is False

    db_sqlite.refresh(b_ars)
    db_sqlite.refresh(b_usd)
    assert b_ars.contenedor_id == res[0].id
    assert b_ars.orden_en_contenedor == 0
    assert b_ars.principal_de_moneda is True
    assert b_ars.saldo_actual == Decimal("15000.00")
    assert b_ars.saldo_inicial == Decimal("10000.00")

    assert b_usd.contenedor_id == res[1].id
    assert b_usd.orden_en_contenedor == 0
    assert b_usd.principal_de_moneda is True
    assert b_usd.saldo_actual == Decimal("350.00")
    assert b_usd.saldo_inicial == Decimal("200.00")
    assert cuentas_service.verificar_invariantes(db_sqlite, u.id) == []


def test_sv5_cuenta_nueva_tras_separar_entra_al_original(db_sqlite: Session):
    """SV.5: Tras separar, cuenta nueva con entidad galicia entra al original, no al separada."""
    u = _crear_usuario(db_sqlite, "sv5")
    cont_orig, _, _ = _armar_galicia_unida(db_sqlite, u)
    res = cuentas_service.separar_contenedor(db_sqlite, u.id, cont_orig.id)
    cont_sep = res[1]

    b_nueva = Billetera(
        usuario_id=u.id,
        nombre="Galicia Ahorro",
        moneda=Moneda.ARS,
        entidad_id="galicia",
    )
    db_sqlite.add(b_nueva)
    db_sqlite.commit()
    db_sqlite.refresh(b_nueva)

    assert b_nueva.contenedor_id == cont_orig.id
    assert b_nueva.contenedor_id != cont_sep.id
    assert cuentas_service.verificar_invariantes(db_sqlite, u.id) == []


def test_sv6_marcar_aviso_union_visto(db_sqlite: Session):
    """SV.6: marcar_aviso_union_visto es idempotente y da LookupError si es de otra persona."""
    u = _crear_usuario(db_sqlite, "sv6")
    u_otro = _crear_usuario(db_sqlite, "sv6_otro")
    cont, _, _ = _armar_galicia_unida(db_sqlite, u)
    assert cont.aviso_union_pendiente is True

    cuentas_service.marcar_aviso_union_visto(db_sqlite, u.id, cont.id)
    db_sqlite.refresh(cont)
    assert cont.aviso_union_pendiente is False

    # Idempotente
    cuentas_service.marcar_aviso_union_visto(db_sqlite, u.id, cont.id)
    db_sqlite.refresh(cont)
    assert cont.aviso_union_pendiente is False

    # Otra persona -> LookupError
    with pytest.raises(LookupError):
        cuentas_service.marcar_aviso_union_visto(db_sqlite, u_otro.id, cont.id)


def test_sv7_meta_cuenta_unique_billetera(db_sqlite: Session):
    """SV.7: La misma cuenta en dos metas viola uq_metas_cuentas_billetera_id."""
    u = _crear_usuario(db_sqlite, "sv7")
    b = Billetera(usuario_id=u.id, nombre="Galicia", moneda=Moneda.ARS, entidad_id="galicia")
    db_sqlite.add(b)
    db_sqlite.commit()

    m1 = _crear_meta(db_sqlite, u.id, "Meta 1")
    m2 = _crear_meta(db_sqlite, u.id, "Meta 2")
    db_sqlite.add(MetaCuenta(meta_id=m1.id, billetera_id=b.id))
    db_sqlite.commit()

    db_sqlite.add(MetaCuenta(meta_id=m2.id, billetera_id=b.id))
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()


def test_sv8_checks_en_sqlite(db_sqlite: Session):
    """SV.8: Las 4 restricciones CHECK rechazan estados inválidos en SQLite."""
    u = _crear_usuario(db_sqlite, "sv8")

    # 1. Propósito sin apartado
    b1 = Billetera(
        usuario_id=u.id,
        nombre="Dia a dia con proposito",
        moneda=Moneda.ARS,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    db_sqlite.add(b1)
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()

    # 2. Apartado sin propósito
    b2 = Billetera(
        usuario_id=u.id,
        nombre="Apartado sin proposito",
        moneda=Moneda.ARS,
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=None,
    )
    db_sqlite.add(b2)
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()

    # 3. Plazo fijo en una cuenta día a día
    b3 = Billetera(
        usuario_id=u.id,
        nombre="PF en dia a dia",
        moneda=Moneda.ARS,
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        pf_monto=Decimal("50000.00"),
        pf_fecha_constitucion=date(2026, 6, 1),
        pf_fecha_vencimiento=date(2026, 7, 1),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    db_sqlite.add(b3)
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()

    # 4. Vencimiento sin monto
    b4 = Billetera(
        usuario_id=u.id,
        nombre="PF sin monto",
        moneda=Moneda.ARS,
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        pf_monto=None,
        pf_fecha_constitucion=date(2026, 6, 1),
        pf_fecha_vencimiento=date(2026, 7, 1),
        pf_modalidad=ModalidadPlazoFijo.UVA,
    )
    db_sqlite.add(b4)
    with pytest.raises(IntegrityError):
        db_sqlite.commit()
    db_sqlite.rollback()
