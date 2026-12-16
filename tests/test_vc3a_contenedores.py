"""Pruebas de API de contenedores y respuestas enriquecidas (Partes A y C — fase V3a)."""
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
    EstadoBilletera,
    PropositoApartado,
    TipoCuenta,
)
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.transaccion import Transaccion
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import contenedores_service, cuentas_service, usuario_service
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
        email=f"vc3a_cont_{sufijo}_{uuid.uuid4().hex[:6]}@test.com",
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


def test_nv1_nombre_visible_puro():
    """NV.1: verifica los 6 ejemplos de nombre_visible puro (D-1)."""
    fn = contenedores_service.nombre_visible
    assert fn("Galicia", "Galicia", 3) == "Galicia"
    assert fn("Galicia USD", "Galicia", 3) == "Galicia USD"
    assert fn("Reserva", "Galicia", 3) == "Galicia · Reserva"
    assert fn("Reserva", "Galicia", 1) == "Reserva"
    assert fn("Efectivo Pesos", "Efectivo", 2) == "Efectivo Pesos"
    assert fn("reserva", "GALICIA", 2) == "GALICIA · reserva"


def test_ca1_get_contenedores_p1(db_sqlite: Session):
    """CA.1: GET /contenedores devuelve contenedores, orden, cuentas y totales."""
    u, _ = _armar_p1(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        resp = client.get("/contenedores")
        assert resp.status_code == 200, resp.text
        data = resp.json()

        ordenes = [c["orden"] for c in data]
        assert ordenes == list(range(len(data)))

        por_nombre = {c["nombre"]: c for c in data}
        assert "Efectivo" in por_nombre
        assert "Galicia" in por_nombre
        assert "IOL" in por_nombre

        # Efectivo creado por el resguardo
        ef = por_nombre["Efectivo"]
        assert ef["es_efectivo"] is True
        ef_visibles = {c["nombre_visible"] for c in ef["cuentas"]}
        assert ef_visibles == {"Efectivo Pesos", "Efectivo Dólares"}

        # Galicia
        gal = por_nombre["Galicia"]
        assert Decimal(str(gal["total_ars"])) == Decimal("130000.00")
        assert Decimal(str(gal["total_usd"])) == Decimal("50.00")
        assert gal["puede_separar"] is False
        assert gal["estado"] == "activa"
        assert gal["origen"] == "alta"

        ctas_gal = gal["cuentas"]
        assert [c["nombre"] for c in ctas_gal] == [
            "Galicia",
            "Galicia USD",
            "Reserva",
        ]
        assert [c["orden_en_contenedor"] for c in ctas_gal] == [0, 1, 2]
        assert [c["nombre_visible"] for c in ctas_gal] == [
            "Galicia",
            "Galicia USD",
            "Galicia · Reserva",
        ]
        assert [c["principal_de_moneda"] for c in ctas_gal] == [
            True,
            True,
            False,
        ]
        assert [c["tipo_cuenta"] for c in ctas_gal] == [
            "dia_a_dia",
            "dia_a_dia",
            "apartado",
        ]
        assert ctas_gal[2]["proposito_apartado"] == "ahorro"

        # IOL
        iol = por_nombre["IOL"]
        assert len(iol["cuentas"]) == 1
        assert iol["cuentas"][0]["nombre_visible"] == "IOL"
        assert iol["cuentas"][0]["tipo_cuenta"] == "inversion"
        assert Decimal(str(iol["total_ars"])) == Decimal("200000.00")
        assert Decimal(str(iol["total_usd"])) == Decimal("0.00")

        # En Python, listar_contenedores devuelve Decimal con quantize 0.01
        conts_py = {
            c.nombre: c
            for c in contenedores_service.listar_contenedores(db_sqlite, u.id)
        }
        assert conts_py["Galicia"].total_ars == Decimal("130000.00")
        assert conts_py["Galicia"].total_usd == Decimal("50.00")
        assert conts_py["IOL"].total_ars == Decimal("200000.00")
        assert conts_py["IOL"].total_usd == Decimal("0.00")
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ca2_get_billeteras_campos_nuevos_y_detalle(db_sqlite: Session):
    """CA.2: GET /billeteras y GET /billeteras/{id} traen los campos nuevos de D-2."""
    u, cuentas = _armar_p1(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_cont = client.get("/contenedores")
        assert r_cont.status_code == 200
        mapa_cont_cuentas = {}
        for cont in r_cont.json():
            for cta in cont["cuentas"]:
                mapa_cont_cuentas[cta["id"]] = (cont["id"], cta)

        r_bill = client.get("/billeteras")
        assert r_bill.status_code == 200
        lista = r_bill.json()
        assert len(lista) == len(mapa_cont_cuentas)

        campos = (
            "contenedor_id",
            "tipo_cuenta",
            "proposito_apartado",
            "principal_de_moneda",
            "orden_en_contenedor",
            "tope_tasa",
            "pf_monto",
            "pf_fecha_constitucion",
            "pf_fecha_vencimiento",
            "pf_modalidad",
            "nombre_visible",
        )
        for item in lista:
            cid_esperado, ref = mapa_cont_cuentas[item["id"]]
            assert item["contenedor_id"] == cid_esperado
            for campo in campos:
                assert campo in item
                assert item[campo] == ref[campo]

        r_res = client.get(f"/billeteras/{cuentas['reserva'].id}")
        assert r_res.status_code == 200
        assert r_res.json()["nombre_visible"] == "Galicia · Reserva"
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ca3_totales_con_cuenta_archivada(db_sqlite: Session):
    """CA.3: archivar Galicia USD pone total_usd en 0.00 y mantiene nombre_visible."""
    u, cuentas = _armar_p1(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_arch = client.post(f"/billeteras/{cuentas['galicia_usd'].id}/archivar")
        assert r_arch.status_code == 200

        r_cont = client.get("/contenedores")
        assert r_cont.status_code == 200
        gal = next(c for c in r_cont.json() if c["nombre"] == "Galicia")
        assert Decimal(str(gal["total_usd"])) == Decimal("0.00")
        assert Decimal(str(gal["total_ars"])) == Decimal("130000.00")

        por_nom = {c["nombre"]: c for c in gal["cuentas"]}
        assert por_nom["Galicia USD"]["estado"] == "archivada"
        assert por_nom["Galicia USD"]["principal_de_moneda"] is False
        assert por_nom["Reserva"]["nombre_visible"] == "Galicia · Reserva"
    finally:
        fastapi_app.dependency_overrides.clear()


def _mensaje_error(resp) -> str:
    """Extrae el mensaje de error estandarizado de una respuesta FastAPI."""
    data = resp.json()
    if isinstance(data, dict) and "error" in data and isinstance(data["error"], dict):
        return str(data["error"]["message"])
    if isinstance(data, dict) and "detail" in data:
        return str(data["detail"])
    return str(data)


def _snapshot_saldos_y_tx(db: Session, usuario_id: uuid.UUID) -> tuple[dict, int]:
    """Devuelve el mapa {id: saldo_actual} de las cuentas y la cantidad de transacciones."""
    db.expire_all()
    filas = db.execute(
        select(Billetera.id, Billetera.saldo_actual).where(
            Billetera.usuario_id == usuario_id
        )
    ).all()
    tx_n = int(
        db.execute(
            select(func.count(Transaccion.id)).where(
                Transaccion.usuario_id == usuario_id
            )
        ).scalar_one()
    )
    return {bid: saldo for bid, saldo in filas}, tx_n


def _armar_galicia_unida(
    db: Session, u: Usuario
) -> tuple[Contenedor, Billetera, Billetera]:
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


def test_mv1_mover_a_otra_billetera(db_sqlite: Session):
    """MV.1: mover Reserva de Galicia a IOL actualiza orden, nombre_visible y totales."""
    u, ctas = _armar_p1(db_sqlite)
    snap_antes = _snapshot_saldos_y_tx(db_sqlite, u.id)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        resp = client.post(
            "/contenedores/mover-cuenta",
            json={
                "billetera_id": str(ctas["reserva"].id),
                "contenedor_id": str(ctas["iol"].contenedor_id),
            },
        )
        assert resp.status_code == 200, resp.text
        por_nom = {c["nombre"]: c for c in resp.json()}

        gal = por_nom["Galicia"]
        assert [(c["nombre"], c["orden_en_contenedor"]) for c in gal["cuentas"]] == [
            ("Galicia", 0),
            ("Galicia USD", 1),
        ]
        assert Decimal(str(gal["total_ars"])) == Decimal("100000.00")

        iol = por_nom["IOL"]
        assert [(c["nombre"], c["orden_en_contenedor"]) for c in iol["cuentas"]] == [
            ("IOL", 0),
            ("Reserva", 1),
        ]
        assert iol["cuentas"][1]["nombre_visible"] == "IOL · Reserva"
        assert Decimal(str(iol["total_ars"])) == Decimal("230000.00")
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_antes
    finally:
        fastapi_app.dependency_overrides.clear()


def test_mv2_mover_a_billetera_nueva(db_sqlite: Session):
    """MV.2: mover Galicia USD a una billetera nueva crea el contenedor con orden al final."""
    u, ctas = _armar_p1(db_sqlite)
    snap_antes = _snapshot_saldos_y_tx(db_sqlite, u.id)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_ini = client.get("/contenedores")
        ultimo_orden = max(c["orden"] for c in r_ini.json())
        snap_con_ef = _snapshot_saldos_y_tx(db_sqlite, u.id)
        assert snap_antes[1] == snap_con_ef[1]

        resp = client.post(
            "/contenedores/mover-cuenta",
            json={
                "billetera_id": str(ctas["galicia_usd"].id),
                "contenedor_id": None,
                "nombre": "Dólares Galicia",
            },
        )
        assert resp.status_code == 200, resp.text
        nuevo = next(c for c in resp.json() if c["nombre"] == "Dólares Galicia")
        assert nuevo["orden"] == ultimo_orden + 1
        assert nuevo["entidad_id"] == "galicia"
        assert nuevo["origen"] == "alta"
        assert len(nuevo["cuentas"]) == 1
        cta = nuevo["cuentas"][0]
        assert cta["nombre"] == "Galicia USD"
        assert cta["orden_en_contenedor"] == 0
        assert cta["principal_de_moneda"] is True
        assert cta["nombre_visible"] == "Galicia USD"
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_con_ef
    finally:
        fastapi_app.dependency_overrides.clear()


def test_mv3_billetera_que_queda_vacia(db_sqlite: Session):
    """MV.3: mover la única cuenta de IOL a Galicia elimina el contenedor vacío y renumera."""
    u, ctas = _armar_p1(db_sqlite)
    iol_cont_id = ctas["iol"].contenedor_id
    snap_antes = _snapshot_saldos_y_tx(db_sqlite, u.id)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        resp = client.post(
            "/contenedores/mover-cuenta",
            json={
                "billetera_id": str(ctas["iol"].id),
                "contenedor_id": str(ctas["galicia"].contenedor_id),
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert all(c["id"] != str(iol_cont_id) for c in data)
        assert [c["orden"] for c in data] == list(range(len(data)))

        gal = next(c for c in data if c["nombre"] == "Galicia")
        iol_cta = next(c for c in gal["cuentas"] if c["nombre"] == "IOL")
        assert iol_cta["orden_en_contenedor"] == 3
        assert iol_cta["nombre_visible"] == "Galicia · IOL"
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_antes
    finally:
        fastapi_app.dependency_overrides.clear()


def test_mv4_validaciones_mover_cuenta(db_sqlite: Session):
    """MV.4: validaciones de mover_cuenta devuelven 400/404 exactos sin guardar nada."""
    u, ctas = _armar_p1(db_sqlite)
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)
    ef_ars = db_sqlite.execute(
        select(Billetera).where(
            Billetera.usuario_id == u.id,
            Billetera.es_efectivo.is_(True),
            Billetera.moneda == Moneda.ARS,
        )
    ).scalar_one()

    u_otro = _crear_usuario(db_sqlite, "mv4_otro")
    b_otro = Billetera(usuario_id=u_otro.id, nombre="Ajena", moneda=Moneda.ARS)
    db_sqlite.add(b_otro)
    db_sqlite.commit()
    db_sqlite.refresh(b_otro)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        casos = [
            (
                {
                    "billetera_id": str(ef_ars.id),
                    "contenedor_id": str(ctas["galicia"].contenedor_id),
                },
                400,
                "Las cuentas de efectivo no se pueden mover.",
            ),
            (
                {
                    "billetera_id": str(ctas["reserva"].id),
                    "contenedor_id": str(ef_ars.contenedor_id),
                },
                400,
                "No se puede mover una cuenta a Efectivo.",
            ),
            (
                {
                    "billetera_id": str(ctas["reserva"].id),
                    "contenedor_id": str(ctas["galicia"].contenedor_id),
                },
                400,
                "Esa cuenta ya está en esa billetera.",
            ),
            (
                {
                    "billetera_id": str(ctas["reserva"].id),
                    "contenedor_id": None,
                },
                400,
                "Poné un nombre para la billetera nueva.",
            ),
            (
                {
                    "billetera_id": str(ctas["reserva"].id),
                    "contenedor_id": None,
                    "nombre": "   ",
                },
                400,
                "Poné un nombre para la billetera nueva.",
            ),
            (
                {
                    "billetera_id": str(ctas["iol"].id),
                    "contenedor_id": None,
                    "nombre": "Nueva IOL",
                },
                400,
                "Esa cuenta ya está sola en su billetera.",
            ),
            (
                {
                    "billetera_id": str(b_otro.id),
                    "contenedor_id": str(ctas["galicia"].contenedor_id),
                },
                404,
                "No se encontró esa cuenta.",
            ),
            (
                {
                    "billetera_id": str(ctas["reserva"].id),
                    "contenedor_id": str(b_otro.contenedor_id),
                },
                404,
                "No se encontró esa billetera.",
            ),
        ]
        for payload, st, msg in casos:
            antes_cont = db_sqlite.execute(select(func.count(Contenedor.id))).scalar_one()
            antes_snap = _snapshot_saldos_y_tx(db_sqlite, u.id)
            r = client.post("/contenedores/mover-cuenta", json=payload)
            assert r.status_code == st, (payload, r.text)
            assert _mensaje_error(r) == msg, payload
            assert (
                db_sqlite.execute(select(func.count(Contenedor.id))).scalar_one()
                == antes_cont
            )
            assert _snapshot_saldos_y_tx(db_sqlite, u.id) == antes_snap
    finally:
        fastapi_app.dependency_overrides.clear()


def test_pr1_elegir_principal_y_validaciones(db_sqlite: Session):
    """PR.1: elegir cuenta principal de moneda y rechazar apartado, archivada y ajena."""
    u, ctas = _armar_p1(db_sqlite)
    hoy = hoy_argentina()
    t_extra = datetime.combine(hoy, time(11, 0), tzinfo=TZ_ARGENTINA)

    gal2 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 2",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        fecha_creacion=t_extra,
    )
    gal3 = Billetera(
        usuario_id=u.id,
        nombre="Galicia 3",
        moneda=Moneda.ARS,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        estado=EstadoBilletera.ARCHIVADA,
        fecha_creacion=t_extra + timedelta(minutes=1),
    )
    db_sqlite.add_all([gal2, gal3])
    db_sqlite.commit()
    db_sqlite.refresh(gal2)
    db_sqlite.refresh(gal3)

    es_principal_antes = {
        b.id: bool(b.es_principal)
        for b in db_sqlite.execute(
            select(Billetera).where(Billetera.usuario_id == u.id)
        )
        .scalars()
        .all()
    }
    snap_antes = _snapshot_saldos_y_tx(db_sqlite, u.id)
    cont_gal_id = ctas["galicia"].contenedor_id

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_ok = client.post(
            f"/contenedores/{cont_gal_id}/principal",
            json={"billetera_id": str(gal2.id)},
        )
        assert r_ok.status_code == 200, r_ok.text
        por_nom = {c["nombre"]: c for c in r_ok.json()["cuentas"]}
        assert por_nom["Galicia 2"]["principal_de_moneda"] is True
        assert por_nom["Galicia"]["principal_de_moneda"] is False
        assert por_nom["Galicia USD"]["principal_de_moneda"] is True

        elegida = cuentas_service.cuenta_para_movimiento(
            db_sqlite, u.id, cont_gal_id, "ARS"
        )
        assert elegida is not None and elegida.id == gal2.id

        es_principal_desp = {
            b.id: bool(b.es_principal)
            for b in db_sqlite.execute(
                select(Billetera).where(Billetera.usuario_id == u.id)
            )
            .scalars()
            .all()
        }
        assert es_principal_desp == es_principal_antes
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_antes

        r_ap = client.post(
            f"/contenedores/{cont_gal_id}/principal",
            json={"billetera_id": str(ctas["reserva"].id)},
        )
        assert r_ap.status_code == 400
        assert (
            _mensaje_error(r_ap)
            == "Solo una cuenta del día a día puede ser la principal."
        )

        r_arch = client.post(
            f"/contenedores/{cont_gal_id}/principal",
            json={"billetera_id": str(gal3.id)},
        )
        assert r_arch.status_code == 400
        assert _mensaje_error(r_arch) == "Esa cuenta está archivada."

        r_otra = client.post(
            f"/contenedores/{cont_gal_id}/principal",
            json={"billetera_id": str(ctas["iol"].id)},
        )
        assert r_otra.status_code == 404
        assert _mensaje_error(r_otra) == "No se encontró esa cuenta."
    finally:
        fastapi_app.dependency_overrides.clear()


def test_or1_y_or2_orden_billeteras_y_cuentas(db_sqlite: Session):
    """OR.1 y OR.2: reordenar billeteras y cuentas con validación estricta de lista."""
    u, ctas = _armar_p1(db_sqlite)
    u_otro = _crear_usuario(db_sqlite, "or_otro")
    b_otro = Billetera(usuario_id=u_otro.id, nombre="Ajena", moneda=Moneda.ARS)
    db_sqlite.add(b_otro)
    db_sqlite.commit()
    db_sqlite.refresh(b_otro)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        ini = client.get("/contenedores").json()
        ids_orig = [c["id"] for c in ini]
        ids_rev = list(reversed(ids_orig))
        snap_antes = _snapshot_saldos_y_tx(db_sqlite, u.id)

        r_ord = client.put("/contenedores/orden", json={"ids": ids_rev})
        assert r_ord.status_code == 200, r_ord.text
        assert [c["id"] for c in r_ord.json()] == ids_rev
        assert [c["orden"] for c in r_ord.json()] == list(range(len(ids_rev)))
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_antes

        for malos in (
            ids_orig[:-1],
            ids_orig[:-1] + [ids_orig[0]],
            ids_orig[:-1] + [str(b_otro.contenedor_id)],
        ):
            r_err = client.put("/contenedores/orden", json={"ids": malos})
            assert r_err.status_code == 400
            assert _mensaje_error(r_err) == "La lista no coincide con tus billeteras."

        # OR.2: orden de cuentas en Galicia
        cont_gal_id = ctas["galicia"].contenedor_id
        nuevo_ord = [
            str(ctas["reserva"].id),
            str(ctas["galicia"].id),
            str(ctas["galicia_usd"].id),
        ]
        r_ctas = client.put(
            f"/contenedores/{cont_gal_id}/orden-cuentas",
            json={"ids": nuevo_ord},
        )
        assert r_ctas.status_code == 200, r_ctas.text
        ctas_res = r_ctas.json()["cuentas"]
        assert [c["id"] for c in ctas_res] == nuevo_ord
        assert [c["orden_en_contenedor"] for c in ctas_res] == [0, 1, 2]
        assert [c["principal_de_moneda"] for c in ctas_res] == [False, True, True]
        assert _snapshot_saldos_y_tx(db_sqlite, u.id) == snap_antes

        for malas_ctas in (
            nuevo_ord[:-1],
            nuevo_ord[:-1] + [str(ctas["iol"].id)],
        ):
            r_err2 = client.put(
                f"/contenedores/{cont_gal_id}/orden-cuentas",
                json={"ids": malas_ctas},
            )
            assert r_err2.status_code == 400
            assert (
                _mensaje_error(r_err2)
                == "La lista no coincide con las cuentas de esa billetera."
            )
    finally:
        fastapi_app.dependency_overrides.clear()


def test_rn1_renombrar_contenedor(db_sqlite: Session):
    """RN.1: renombrar multi-cuenta actualiza nombre_visible; cuenta única sincroniza nombre."""
    u, ctas = _armar_p1(db_sqlite)
    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_gal = client.patch(
            f"/contenedores/{ctas['galicia'].contenedor_id}",
            json={"nombre": "Banco Galicia"},
        )
        assert r_gal.status_code == 200, r_gal.text
        d_gal = r_gal.json()
        assert d_gal["nombre"] == "Banco Galicia"
        por_nom = {c["nombre"]: c for c in d_gal["cuentas"]}
        assert set(por_nom.keys()) == {"Galicia", "Galicia USD", "Reserva"}
        assert por_nom["Reserva"]["nombre_visible"] == "Banco Galicia · Reserva"
        assert por_nom["Galicia"]["nombre_visible"] == "Banco Galicia · Galicia"

        r_iol = client.patch(
            f"/contenedores/{ctas['iol'].contenedor_id}",
            json={"nombre": "Inversiones"},
        )
        assert r_iol.status_code == 200, r_iol.text
        d_iol = r_iol.json()
        assert d_iol["nombre"] == "Inversiones"
        assert d_iol["cuentas"][0]["nombre"] == "Inversiones"

        r_vacio = client.patch(
            f"/contenedores/{ctas['galicia'].contenedor_id}",
            json={"nombre": "   "},
        )
        assert r_vacio.status_code == 422
    finally:
        fastapi_app.dependency_overrides.clear()


def test_se1_separar_y_aviso_por_api(db_sqlite: Session):
    """SE.1: aviso_union_pendiente, marcar visto, separar y 400/404 exactos."""
    u = _crear_usuario(db_sqlite, "se1")
    u_otro = _crear_usuario(db_sqlite, "se1_otro")
    cont, _, _ = _armar_galicia_unida(db_sqlite, u)

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_list = client.get("/contenedores")
        assert r_list.status_code == 200
        gal = next(c for c in r_list.json() if c["id"] == str(cont.id))
        assert gal["aviso_union_pendiente"] is True
        assert gal["puede_separar"] is True

        r_visto = client.post(f"/contenedores/{cont.id}/aviso-visto")
        assert r_visto.status_code == 200
        assert r_visto.json()["aviso_union_pendiente"] is False

        r_sep = client.post(f"/contenedores/{cont.id}/separar")
        assert r_sep.status_code == 200, r_sep.text
        no_ef = [c for c in r_sep.json() if not c["es_efectivo"]]
        assert len(no_ef) == 2
        cuentas_por_cont = [
            [cta["nombre"] for cta in c["cuentas"]] for c in no_ef
        ]
        assert ["Galicia Pesos"] in cuentas_por_cont
        assert ["Galicia USD"] in cuentas_por_cont

        r_sep2 = client.post(f"/contenedores/{cont.id}/separar")
        assert r_sep2.status_code == 400
        assert _mensaje_error(r_sep2) == "Esta billetera no se puede separar."
    finally:
        fastapi_app.dependency_overrides.clear()

    client_otro = _cliente_con_usuario(db_sqlite, u_otro)
    try:
        r_404_sep = client_otro.post(f"/contenedores/{cont.id}/separar")
        assert r_404_sep.status_code == 404
        assert _mensaje_error(r_404_sep) == "No se encontró esa billetera."

        r_404_av = client_otro.post(f"/contenedores/{cont.id}/aviso-visto")
        assert r_404_av.status_code == 404
        assert _mensaje_error(r_404_av) == "No se encontró esa billetera."
    finally:
        fastapi_app.dependency_overrides.clear()


def test_ar1_archivar_y_desarchivar_billetera(db_sqlite: Session):
    """AR.1: archivar/desarchivar billetera entera y rechazar Efectivo."""
    u, ctas = _armar_p1(db_sqlite)
    usuario_service.crear_billeteras_efectivo_default(db_sqlite, u.id)
    cont_ef = db_sqlite.execute(
        select(Contenedor).where(
            Contenedor.usuario_id == u.id, Contenedor.es_efectivo.is_(True)
        )
    ).scalar_one()
    cont_gal_id = ctas["galicia"].contenedor_id

    client = _cliente_con_usuario(db_sqlite, u)
    try:
        r_arch = client.post(f"/contenedores/{cont_gal_id}/archivar")
        assert r_arch.status_code == 200, r_arch.text
        d_arch = r_arch.json()
        assert d_arch["estado"] == "archivada"
        assert Decimal(str(d_arch["total_ars"])) == Decimal("0.00")
        assert Decimal(str(d_arch["total_usd"])) == Decimal("0.00")
        assert all(c["estado"] == "archivada" for c in d_arch["cuentas"])
        assert all(c["principal_de_moneda"] is False for c in d_arch["cuentas"])

        r_ef = client.post(f"/contenedores/{cont_ef.id}/archivar")
        assert r_ef.status_code == 400
        assert (
            _mensaje_error(r_ef)
            == "La billetera de efectivo no se puede archivar."
        )

        r_des = client.post(f"/contenedores/{cont_gal_id}/desarchivar")
        assert r_des.status_code == 200, r_des.text
        d_des = r_des.json()
        assert d_des["estado"] == "activa"
        assert all(c["estado"] == "activa" for c in d_des["cuentas"])
        por_nom = {c["nombre"]: c for c in d_des["cuentas"]}
        assert por_nom["Galicia"]["principal_de_moneda"] is True
        assert por_nom["Galicia USD"]["principal_de_moneda"] is True
        assert por_nom["Reserva"]["principal_de_moneda"] is False
        assert Decimal(str(d_des["total_ars"])) == Decimal("130000.00")
    finally:
        fastapi_app.dependency_overrides.clear()
