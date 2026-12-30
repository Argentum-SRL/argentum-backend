"""
Pruebas de eliminación completa de cuenta desde el panel de administración.
Verifica con PRAGMA foreign_keys=ON que eliminar una cuenta vía DELETE /v1/admin/usuarios/{id}:
1. Borra por completo al usuario y todos sus datos personales/financieros (incluyendo
   saldos arrastrados, pagos de saldo arrastrado, fechas de resumen, informes personalizados,
   claves de idempotencia, eventos de actualización, códigos de verificación y transacciones
   con referencias circulares/autoreferencias).
2. Desvincula (SET NULL) métricas/auditoría anonimizadas (UsoIA, MensajeSalienteWpp, EventoUso, AccionAdmin).
3. Permite eliminar cuentas sin email confirmando por teléfono.
4. (3.3b, 16/12/2026) Borra las billeteras con varias cuentas (contenedores), los vínculos
   de metas con cuentas (metas_cuentas) y los movimientos de metas, sin tocar los de otra persona;
   con solo teléfono, un teléfono que no coincide no borra nada.
5. (7.1 T0, 16/12/2026) Borra las deudas, sus movimientos y las transacciones vinculadas a
   ellas, sin tocar las de otra persona.
6. (7.14 D0, 22/12/2026) Borra sus grupos de gastos si no hay nadie más con cuenta (si hay, pasan
   a esa persona) y en los grupos de otros deja solo su nombre.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"

from app.main import app
from app.core.auth import get_current_admin_user
from app.core.database import Base, get_db
from app.core.limiter import limiter
from app.core.security import get_password_hash
from app.models.accion_admin import AccionAdmin
from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.clave_idempotencia import ClaveIdempotencia
from app.models.codigo_verificacion import CodigoVerificacion
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.evento_actualizacion import EventoActualizacion
from app.models.evento_uso import EventoUso
from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
from app.models.informe_personalizado import InformePersonalizado
from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
from app.models.meta import Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import RedTarjeta, TarjetaCredito
from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion, Transaccion
from app.models.uso_ia import UsoIA
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario


test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@event.listens_for(test_engine, "connect")
def _activar_foreign_keys_sqlite(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture(autouse=True)
def deshabilitar_rate_limiter(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)


@pytest.fixture(name="db_session", scope="function")
def db_session_fixture():
    Base.metadata.create_all(bind=test_engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        with test_engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            Base.metadata.drop_all(bind=conn)
            conn.execute(text("PRAGMA foreign_keys=ON"))


@pytest.fixture(name="client", scope="function")
def client_fixture(db_session):
    def override_get_db():
        yield db_session

    prev_get_db = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        if prev_get_db is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_get_db


def test_admin_elimina_cuenta_completa_con_todas_las_dependencias(db_session, client, monkeypatch):
    ahora = datetime.now(timezone.utc)
    admin = Usuario(
        id=uuid4(),
        email="admin_borrado@argentum.app",
        nombre="Admin",
        apellido="Principal",
        password_hash=get_password_hash("AdminPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.ADMIN,
        is_admin=True,
    )
    target = Usuario(
        id=uuid4(),
        email="victima@argentum.app",
        telefono="+5491155551234",
        telefono_normalizado="5491155551234",
        nombre="Cuenta",
        apellido="Completa",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        telefono_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()

    billetera = Billetera(
        id=uuid4(),
        usuario_id=target.id,
        nombre="Banco Test",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("10000.00"),
        saldo_actual=Decimal("8000.00"),
    )
    db_session.add(billetera)
    db_session.flush()

    tarjeta = TarjetaCredito(
        id=uuid4(),
        usuario_id=target.id,
        billetera_id=billetera.id,
        nombre="Visa Test",
        red=RedTarjeta.VISA,
        dia_cierre=20,
        dia_vencimiento=5,
    )
    db_session.add(tarjeta)
    db_session.flush()

    fecha_resumen = FechaResumenTarjeta(
        id=uuid4(),
        tarjeta_id=tarjeta.id,
        fecha_cierre=date(2026, 10, 20),
        fecha_vencimiento=date(2026, 11, 5),
    )
    db_session.add(fecha_resumen)

    tx_origen = Transaccion(
        id=uuid4(),
        usuario_id=target.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("5000.00"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 5),
        descripcion="Pago parcial resumen",
        metodo_pago=MetodoPago.TRANSFERENCIA,
        billetera_id=billetera.id,
        tarjeta_id=tarjeta.id,
        origen=OrigenTransaccion.MANUAL,
    )
    db_session.add(tx_origen)
    db_session.flush()

    tx_hija = Transaccion(
        id=uuid4(),
        usuario_id=target.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("500.00"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 5),
        descripcion="Percepción asociada",
        metodo_pago=MetodoPago.TRANSFERENCIA,
        billetera_id=billetera.id,
        origen=OrigenTransaccion.MANUAL,
        pago_origen_id=tx_origen.id,
        reintegro_de_id=tx_origen.id,
        tipo_espejo="reintegro",
    )
    db_session.add(tx_hija)
    db_session.flush()

    saldo_arr = SaldoArrastradoTarjeta(
        id=uuid4(),
        tarjeta_id=tarjeta.id,
        fecha_vencimiento_resumen=date(2026, 11, 5),
        monto_inicial=Decimal("3000.00"),
        monto_restante=Decimal("2000.00"),
        moneda=Moneda.ARS,
        estado=EstadoSaldoArrastrado.ACTIVO,
        transaccion_origen_id=tx_origen.id,
    )
    db_session.add(saldo_arr)
    db_session.flush()

    pago_saldo = PagoSaldoArrastrado(
        id=uuid4(),
        saldo_arrastrado_id=saldo_arr.id,
        transaccion_pago_id=tx_hija.id,
        monto_aplicado=Decimal("1000.00"),
    )
    informe = InformePersonalizado(
        id=uuid4(),
        usuario_id=target.id,
        nombre="Mi Informe",
        configuracion={"ciclos": 6},
    )
    clave_idemp = ClaveIdempotencia(
        id=uuid4(),
        usuario_id=target.id,
        clave="key-test-1",
        ruta="/transacciones",
        hash_cuerpo="abc",
        codigo_http=201,
        respuesta={"ok": True},
    )
    ev_act = EventoActualizacion(
        id=uuid4(),
        usuario_id=target.id,
        entidad="transacciones",
    )
    ev_uso = EventoUso(
        id=uuid4(),
        usuario_id=target.id,
        evento="login",
        dia=date(2026, 11, 5),
        fecha=ahora,
    )
    uso_ia = UsoIA(
        id=uuid4(),
        usuario_id=target.id,
        funcion="wpp",
        modelo="gpt-4o-mini",
        tokens_entrada=100,
        tokens_salida=50,
        costo_usd=Decimal("0.001"),
        fecha=ahora,
    )
    msg_wpp = MensajeSalienteWpp(
        id=uuid4(),
        usuario_id=target.id,
        telefono_hash="hash_test",
        tipo="notificacion",
        enviado=True,
        fecha=ahora,
    )
    cod_verif = CodigoVerificacion(
        id=uuid4(),
        tipo="email_verificacion",
        identificador="victima@argentum.app",
        codigo="123456",
        expiracion=ahora + timedelta(minutes=15),
    )
    accion_previa = AccionAdmin(
        id=uuid4(),
        fecha=ahora,
        admin_id=admin.id,
        admin_nombre="Admin Principal",
        accion="suspender",
        usuario_id=target.id,
        usuario_texto="Cuenta Completa",
    )

    db_session.add_all(
        [
            pago_saldo,
            informe,
            clave_idemp,
            ev_act,
            ev_uso,
            uso_ia,
            msg_wpp,
            cod_verif,
            accion_previa,
        ]
    )
    db_session.commit()

    target_id = target.id
    fecha_resumen_id = fecha_resumen.id
    saldo_arr_id = saldo_arr.id
    pago_saldo_id = pago_saldo.id
    cod_verif_id = cod_verif.id
    uso_ia_id = uso_ia.id
    msg_wpp_id = msg_wpp.id
    ev_uso_id = ev_uso.id
    accion_previa_id = accion_previa.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)

    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={
            "email_confirmacion": "victima@argentum.app",
            "password_actual": "AdminPass123!",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["success"] is True

    # El usuario y todos sus datos personales/financieros fueron eliminados por completo
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert db_session.scalar(select(Billetera).where(Billetera.usuario_id == target_id)) is None
    assert db_session.scalar(select(TarjetaCredito).where(TarjetaCredito.usuario_id == target_id)) is None
    assert db_session.scalar(select(FechaResumenTarjeta).where(FechaResumenTarjeta.id == fecha_resumen_id)) is None
    assert db_session.scalar(select(SaldoArrastradoTarjeta).where(SaldoArrastradoTarjeta.id == saldo_arr_id)) is None
    assert db_session.scalar(select(PagoSaldoArrastrado).where(PagoSaldoArrastrado.id == pago_saldo_id)) is None
    assert db_session.scalar(select(Transaccion).where(Transaccion.usuario_id == target_id)) is None
    assert db_session.scalar(select(InformePersonalizado).where(InformePersonalizado.usuario_id == target_id)) is None
    assert db_session.scalar(select(ClaveIdempotencia).where(ClaveIdempotencia.usuario_id == target_id)) is None
    assert db_session.scalar(select(EventoActualizacion).where(EventoActualizacion.usuario_id == target_id)) is None
    assert db_session.scalar(select(CodigoVerificacion).where(CodigoVerificacion.id == cod_verif_id)) is None

    # Las métricas/auditoría fueron anonimizadas (usuario_id=None)
    db_session.expire_all()
    uso_ia_after = db_session.scalar(select(UsoIA).where(UsoIA.id == uso_ia_id))
    assert uso_ia_after is not None and uso_ia_after.usuario_id is None
    msg_after = db_session.scalar(select(MensajeSalienteWpp).where(MensajeSalienteWpp.id == msg_wpp_id))
    assert msg_after is not None and msg_after.usuario_id is None and msg_after.telefono_hash is None
    ev_uso_after = db_session.scalar(select(EventoUso).where(EventoUso.id == ev_uso_id))
    assert ev_uso_after is not None and ev_uso_after.usuario_id is None
    accion_prev_after = db_session.scalar(select(AccionAdmin).where(AccionAdmin.id == accion_previa_id))
    assert accion_prev_after is not None and accion_prev_after.usuario_id is None

    # Se registró la acción de auditoría eliminar_cuenta
    accion_delete = db_session.scalar(
        select(AccionAdmin).where(AccionAdmin.accion == "eliminar_cuenta")
    )
    assert accion_delete is not None
    assert accion_delete.usuario_id is None
    assert accion_delete.usuario_texto == "Cuenta eliminada"


def test_admin_elimina_cuenta_solo_telefono_sin_email(db_session, client, monkeypatch):
    admin = Usuario(
        id=uuid4(),
        email="admin_tel@argentum.app",
        nombre="Admin",
        apellido="Uno",
        password_hash=get_password_hash("AdminPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.ADMIN,
        is_admin=True,
    )
    solo_tel = Usuario(
        id=uuid4(),
        email=None,
        telefono="+5491199998888",
        telefono_normalizado="5491199998888",
        nombre="Usuario",
        apellido="WhatsApp",
        auth_provider=AuthProvider.TELEFONO,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, solo_tel])
    db_session.commit()

    solo_tel_id = solo_tel.id
    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)

    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{solo_tel_id}",
        json={
            "email_confirmacion": "+5491199998888",
            "password_actual": "AdminPass123!",
        },
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == solo_tel_id)) is None


# ---------------------------------------------------------------------------
# 3.3b: varias cuentas dentro de una billetera (contenedores y metas_cuentas)
# ---------------------------------------------------------------------------

def _admin(email: str) -> Usuario:
    return Usuario(
        id=uuid4(),
        email=email,
        nombre="Admin",
        apellido="Cuentas",
        password_hash=get_password_hash("AdminPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.ADMIN,
        is_admin=True,
    )


def _billetera_con_cuentas_y_meta(db_session, usuario_id, nombre: str) -> dict:
    """Billetera (contenedor) con día a día en pesos, apartado en pesos y día a día en dólares,
    más una meta respaldada por el apartado con un aporte."""
    cont = Contenedor(
        id=uuid4(), usuario_id=usuario_id, nombre=nombre, origen=OrigenContenedor.ALTA
    )
    db_session.add(cont)
    db_session.flush()
    dia = Billetera(
        id=uuid4(), usuario_id=usuario_id, contenedor_id=cont.id, nombre=nombre,
        moneda=Moneda.ARS, saldo_inicial=Decimal("50000.00"), saldo_actual=Decimal("50000.00"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA, principal_de_moneda=True, orden_en_contenedor=0,
    )
    apartado = Billetera(
        id=uuid4(), usuario_id=usuario_id, contenedor_id=cont.id, nombre="Mudanza",
        moneda=Moneda.ARS, saldo_inicial=Decimal("20000.00"), saldo_actual=Decimal("20000.00"),
        tipo_cuenta=TipoCuenta.APARTADO, proposito_apartado=PropositoApartado.AHORRO,
        orden_en_contenedor=1,
    )
    dolares = Billetera(
        id=uuid4(), usuario_id=usuario_id, contenedor_id=cont.id, nombre=f"{nombre} Dólares",
        moneda=Moneda.USD, saldo_inicial=Decimal("100.00"), saldo_actual=Decimal("100.00"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA, principal_de_moneda=True, orden_en_contenedor=2,
    )
    db_session.add_all([dia, apartado, dolares])
    db_session.flush()
    meta = Meta(
        id=uuid4(), usuario_id=usuario_id, nombre="Mudanza",
        monto_objetivo=Decimal("300000.00"), moneda=Moneda.ARS,
    )
    db_session.add(meta)
    db_session.flush()
    vinculo = MetaCuenta(id=uuid4(), meta_id=meta.id, billetera_id=apartado.id)
    aporte = MovimientoMeta(
        id=uuid4(), meta_id=meta.id, tipo=TipoMovimientoMeta.APORTE,
        monto=Decimal("20000.00"), moneda_movimiento=Moneda.ARS,
        billetera_id=apartado.id, fecha=date(2026, 12, 1),
    )
    db_session.add_all([vinculo, aporte])
    db_session.flush()
    return {
        "contenedor": cont.id,
        "cuentas": [dia.id, apartado.id, dolares.id],
        "meta": meta.id,
        "vinculo": vinculo.id,
        "aporte": aporte.id,
    }


def _quedan(db_session, ids: dict) -> dict:
    db_session.expire_all()
    return {
        "contenedor": db_session.scalar(select(Contenedor).where(Contenedor.id == ids["contenedor"])) is not None,
        "cuentas": len(db_session.scalars(select(Billetera).where(Billetera.id.in_(ids["cuentas"]))).all()),
        "meta": db_session.scalar(select(Meta).where(Meta.id == ids["meta"])) is not None,
        "vinculo": db_session.scalar(select(MetaCuenta).where(MetaCuenta.id == ids["vinculo"])) is not None,
        "aporte": db_session.scalar(select(MovimientoMeta).where(MovimientoMeta.id == ids["aporte"])) is not None,
    }


TODO_BORRADO = {"contenedor": False, "cuentas": 0, "meta": False, "vinculo": False, "aporte": False}
TODO_INTACTO = {"contenedor": True, "cuentas": 3, "meta": True, "vinculo": True, "aporte": True}


def test_admin_elimina_cuenta_con_varias_cuentas_y_metas_sin_tocar_las_de_otro(db_session, client, monkeypatch):
    admin = _admin("admin_vc@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="varias_cuentas@argentum.app",
        nombre="Lucía",
        apellido="Cuentas",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    del_target = _billetera_con_cuentas_y_meta(db_session, target.id, "Mercado Pago")
    del_admin = _billetera_con_cuentas_y_meta(db_session, admin.id, "Galicia")
    db_session.commit()
    target_id = target.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "varias_cuentas@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text

    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert _quedan(db_session, del_target) == TODO_BORRADO
    assert db_session.scalar(select(Contenedor).where(Contenedor.usuario_id == target_id)) is None
    # Lo de la otra persona queda entero
    assert _quedan(db_session, del_admin) == TODO_INTACTO


def test_admin_elimina_cuenta_solo_telefono_con_varias_cuentas(db_session, client, monkeypatch):
    admin = _admin("admin_vc_tel@argentum.app")
    solo_tel = Usuario(
        id=uuid4(),
        email=None,
        telefono="+5491177776666",
        telefono_normalizado="5491177776666",
        nombre="Usuario",
        apellido="Cuentas",
        auth_provider=AuthProvider.TELEFONO,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, solo_tel])
    db_session.flush()
    ids = _billetera_con_cuentas_y_meta(db_session, solo_tel.id, "Brubank")
    db_session.commit()
    solo_tel_id = solo_tel.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{solo_tel_id}",
        json={"email_confirmacion": " +5491177776666 ", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == solo_tel_id)) is None
    assert _quedan(db_session, ids) == TODO_BORRADO


def test_admin_no_elimina_solo_telefono_si_el_telefono_no_coincide(db_session, client, monkeypatch):
    admin = _admin("admin_vc_mal@argentum.app")
    solo_tel = Usuario(
        id=uuid4(),
        email=None,
        telefono="+5491155554444",
        telefono_normalizado="5491155554444",
        nombre="Usuario",
        apellido="Teléfono",
        auth_provider=AuthProvider.TELEFONO,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, solo_tel])
    db_session.flush()
    ids = _billetera_con_cuentas_y_meta(db_session, solo_tel.id, "Ualá")
    db_session.commit()
    solo_tel_id = solo_tel.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{solo_tel_id}",
        json={"email_confirmacion": "+5491155550000", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 400, res.text
    assert "El teléfono ingresado no coincide con el de la cuenta a eliminar." in res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == solo_tel_id)) is not None
    assert _quedan(db_session, ids) == TODO_INTACTO


# ---------------------------------------------------------------------------
# 7.1 T0: deudas y movimientos de deudas
# ---------------------------------------------------------------------------

def _deuda_con_movimiento(db_session, usuario_id) -> dict:
    """Préstamo de una persona con su alta y la plata que entró a una cuenta."""
    from app.models.deuda import Deuda, MovimientoDeuda, TipoDeuda, TipoMovimientoDeuda, SentidoDeuda

    cuenta = Billetera(
        id=uuid4(), usuario_id=usuario_id, nombre="Banco", moneda=Moneda.ARS,
        saldo_inicial=Decimal("0"), saldo_actual=Decimal("0"), tipo_cuenta=TipoCuenta.DIA_A_DIA,
    )
    db_session.add(cuenta)
    db_session.flush()
    deuda = Deuda(
        id=uuid4(), usuario_id=usuario_id, sentido=SentidoDeuda.DEBES, tipo=TipoDeuda.PERSONA,
        nombre="Mi viejo", clave_persona="mi viejo", moneda=Moneda.ARS,
        billetera_id=cuenta.id, fecha_inicio=date(2026, 12, 1),
    )
    db_session.add(deuda)
    db_session.flush()
    alta = MovimientoDeuda(
        id=uuid4(), deuda_id=deuda.id, usuario_id=usuario_id, tipo=TipoMovimientoDeuda.ALTA,
        monto_capital=Decimal("200000"), fecha=date(2026, 12, 1),
    )
    db_session.add(alta)
    db_session.flush()
    tx = Transaccion(
        id=uuid4(), usuario_id=usuario_id, tipo=TipoTransaccion.INGRESO,
        monto=Decimal("200000"), moneda=Moneda.ARS, fecha=date(2026, 12, 1),
        descripcion="Me prestó mi viejo", billetera_id=cuenta.id,
        origen=OrigenTransaccion.MANUAL, metodo_pago=MetodoPago.TRANSFERENCIA,
        movimiento_deuda_id=alta.id, rol_deuda="pedido",
    )
    db_session.add(tx)
    db_session.flush()
    return {"deuda": deuda.id, "movimiento": alta.id, "transaccion": tx.id}


def _quedan_deudas(db_session, ids: dict) -> tuple[bool, bool, bool]:
    from app.models.deuda import Deuda, MovimientoDeuda

    db_session.expire_all()
    return (
        db_session.scalar(select(Deuda).where(Deuda.id == ids["deuda"])) is not None,
        db_session.scalar(select(MovimientoDeuda).where(MovimientoDeuda.id == ids["movimiento"])) is not None,
        db_session.scalar(select(Transaccion).where(Transaccion.id == ids["transaccion"])) is not None,
    )


def test_admin_elimina_cuenta_con_deudas_sin_tocar_las_de_otro(db_session, client, monkeypatch):
    admin = _admin("admin_deudas@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="deudas@argentum.app",
        nombre="Lucía",
        apellido="Deudas",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    del_target = _deuda_con_movimiento(db_session, target.id)
    del_admin = _deuda_con_movimiento(db_session, admin.id)
    db_session.commit()
    target_id = target.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "deudas@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert _quedan_deudas(db_session, del_target) == (False, False, False)
    assert _quedan_deudas(db_session, del_admin) == (True, True, True)


def test_admin_elimina_cuenta_con_grupos_de_gastos(db_session, client, monkeypatch):
    """7.14 D0: su grupo sin nadie más con cuenta se borra; en el de otra persona queda el nombre."""
    from app.models.division import GrupoDivision, ParticipanteDivision
    from tests.division.ayuda_division import (
        crear_gasto_completo,
        crear_grupo,
        crear_participante,
        filas_por_tabla,
    )

    admin = _admin("admin_division@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="division@argentum.app",
        nombre="Dafne",
        apellido="División",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    target_id = target.id
    for dueno, otro in ((target_id, None), (admin.id, target_id)):
        grupo = crear_grupo(db_session, dueno)
        crear_gasto_completo(
            db_session,
            grupo,
            crear_participante(db_session, grupo, "Quien pone", dueno),
            crear_participante(db_session, grupo, "Dafne", otro),
        )
    db_session.commit()
    antes = filas_por_tabla(db_session)

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "division@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert filas_por_tabla(db_session) == {tabla: n // 2 for tabla, n in antes.items()}
    assert db_session.scalars(select(GrupoDivision.dueno_id)).all() == [admin.id]
    dafne = db_session.scalar(
        select(ParticipanteDivision).where(ParticipanteDivision.nombre == "Dafne")
    )
    assert dafne is not None and dafne.usuario_id is None


# ---------------------------------------------------------------------------
# S2: cobros_persona (incluidos dos cobros juntos) y patrones_persona
# ---------------------------------------------------------------------------

def _cobros_y_patrones(db_session, usuario_id) -> dict:
    """Dos cobros juntos en cobros_persona y una fila en patrones_persona."""
    from app.models.cobro_persona import CobroPersona
    from app.models.patron_persona import PatronPersona

    principal = CobroPersona(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre="Banco",
        forma="mes",
        regla="5",
        moneda="ARS",
        arranca_mes=True,
        estado="activo",
        fecha_dicha=True,
    )
    db_session.add(principal)
    db_session.flush()
    parte = CobroPersona(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre="En mano",
        forma="mes",
        regla="10",
        moneda="ARS",
        arranca_mes=False,
        estado="activo",
        fecha_dicha=True,
        junto_con_id=principal.id,
    )
    patron = PatronPersona(
        id=uuid4(),
        usuario_id=usuario_id,
        tema="cobro",
        clave="ARS|||mes1",
        datos={"moneda": "ARS", "forma": "mes", "huella": "abc", "dia": "2026-12-28"},
        casos=3,
        hasta_fecha=date(2026, 12, 5),
    )
    db_session.add_all([parte, patron])
    db_session.flush()
    return {"principal": principal.id, "parte": parte.id, "patron": patron.id}


def _quedan_cobros(db_session, ids: dict) -> tuple[bool, bool, bool]:
    from app.models.cobro_persona import CobroPersona
    from app.models.patron_persona import PatronPersona

    db_session.expire_all()
    return (
        db_session.scalar(select(CobroPersona).where(CobroPersona.id == ids["principal"]))
        is not None,
        db_session.scalar(select(CobroPersona).where(CobroPersona.id == ids["parte"]))
        is not None,
        db_session.scalar(select(PatronPersona).where(PatronPersona.id == ids["patron"]))
        is not None,
    )


def test_admin_elimina_cuenta_con_cobros_y_patrones_sin_tocar_los_de_otro(
    db_session, client, monkeypatch
):
    admin = _admin("admin_cobros@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="cobros_s2@argentum.app",
        nombre="Lucía",
        apellido="Cobros",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    del_target = _cobros_y_patrones(db_session, target.id)
    del_admin = _cobros_y_patrones(db_session, admin.id)
    db_session.commit()
    target_id = target.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "cobros_s2@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert _quedan_cobros(db_session, del_target) == (False, False, False)
    assert _quedan_cobros(db_session, del_admin) == (True, True, True)


# ---------------------------------------------------------------------------
# S3: inicios_mes (incluyendo vínculo opcional con una transacción)
# ---------------------------------------------------------------------------

def _inicios_mes_de(db_session, usuario_id) -> dict:
    """Crea una billetera, un ingreso y dos filas en inicios_mes para la cuenta."""
    from app.models.inicio_mes import InicioMes

    cuenta = Billetera(
        id=uuid4(),
        usuario_id=usuario_id,
        nombre="Banco S3",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("0"),
        saldo_actual=Decimal("0"),
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
    )
    db_session.add(cuenta)
    db_session.flush()
    tx = Transaccion(
        id=uuid4(),
        usuario_id=usuario_id,
        tipo=TipoTransaccion.INGRESO,
        monto=Decimal("1000000"),
        moneda=Moneda.ARS,
        fecha=date(2026, 12, 4),
        descripcion="Sueldo",
        billetera_id=cuenta.id,
        origen=OrigenTransaccion.MANUAL,
        metodo_pago=MetodoPago.TRANSFERENCIA,
    )
    db_session.add(tx)
    db_session.flush()
    ini_cobro = InicioMes(
        id=uuid4(),
        usuario_id=usuario_id,
        fecha=date(2026, 12, 4),
        origen="cobro",
        transaccion_id=tx.id,
    )
    ini_siempre = InicioMes(
        id=uuid4(),
        usuario_id=usuario_id,
        fecha=date(2026, 11, 5),
        origen="siempre",
    )
    db_session.add_all([ini_cobro, ini_siempre])
    db_session.flush()
    return {"cobro": ini_cobro.id, "siempre": ini_siempre.id}


def _quedan_inicios(db_session, ids: dict) -> tuple[bool, bool]:
    from app.models.inicio_mes import InicioMes

    db_session.expire_all()
    return (
        db_session.scalar(select(InicioMes).where(InicioMes.id == ids["cobro"])) is not None,
        db_session.scalar(select(InicioMes).where(InicioMes.id == ids["siempre"])) is not None,
    )


def test_admin_elimina_cuenta_con_inicios_mes_sin_tocar_los_de_otro(
    db_session, client, monkeypatch
):
    admin = _admin("admin_inicios@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="inicios_s3@argentum.app",
        nombre="Lucía",
        apellido="Inicios",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    del_target = _inicios_mes_de(db_session, target.id)
    del_admin = _inicios_mes_de(db_session, admin.id)
    db_session.commit()
    target_id = target.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "inicios_s3@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert _quedan_inicios(db_session, del_target) == (False, False)
    assert _quedan_inicios(db_session, del_admin) == (True, True)


# ---------------------------------------------------------------------------
# S4: respuestas_cobro
# ---------------------------------------------------------------------------

def _respuestas_cobro_de(db_session, usuario_id) -> dict:
    """Crea dos filas en respuestas_cobro para la cuenta."""
    from app.models.respuesta_cobro import RespuestaCobro

    r1 = RespuestaCobro(
        id=uuid4(),
        usuario_id=usuario_id,
        tipo="cobro",
        clave="ARS|||2026-12-05",
        respuesta="todavia_no",
        volver_a_preguntar=date(2026, 12, 11),
    )
    r2 = RespuestaCobro(
        id=uuid4(),
        usuario_id=usuario_id,
        tipo="ofrecer_modo",
        clave="modo",
        respuesta="no",
    )
    db_session.add_all([r1, r2])
    db_session.flush()
    return {"cobro": r1.id, "modo": r2.id}


def _quedan_respuestas_cobro(db_session, ids: dict) -> tuple[bool, bool]:
    from app.models.respuesta_cobro import RespuestaCobro

    db_session.expire_all()
    return (
        db_session.scalar(
            select(RespuestaCobro).where(RespuestaCobro.id == ids["cobro"])
        )
        is not None,
        db_session.scalar(
            select(RespuestaCobro).where(RespuestaCobro.id == ids["modo"])
        )
        is not None,
    )


def test_admin_elimina_cuenta_con_respuestas_cobro_sin_tocar_las_de_otro(
    db_session, client, monkeypatch
):
    admin = _admin("admin_resp_cobro@argentum.app")
    target = Usuario(
        id=uuid4(),
        email="resp_s4@argentum.app",
        nombre="Lucía",
        apellido="Respuestas",
        password_hash=get_password_hash("UserPass123!"),
        password_configurada=True,
        email_verificado=True,
        auth_provider=AuthProvider.EMAIL,
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
    )
    db_session.add_all([admin, target])
    db_session.flush()
    del_target = _respuestas_cobro_de(db_session, target.id)
    del_admin = _respuestas_cobro_de(db_session, admin.id)
    db_session.commit()
    target_id = target.id

    monkeypatch.setitem(app.dependency_overrides, get_current_admin_user, lambda: admin)
    res = client.request(
        "DELETE",
        f"/v1/admin/usuarios/{target_id}",
        json={"email_confirmacion": "resp_s4@argentum.app", "password_actual": "AdminPass123!"},
    )
    assert res.status_code == 200, res.text
    assert db_session.scalar(select(Usuario).where(Usuario.id == target_id)) is None
    assert _quedan_respuestas_cobro(db_session, del_target) == (False, False)
    assert _quedan_respuestas_cobro(db_session, del_admin) == (True, True)
