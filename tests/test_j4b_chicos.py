"""Pruebas de P3, P4, P5 y P6 (TN.1, TF.1, TF.2, TC.1, TB.1)."""
from __future__ import annotations

import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import uuid
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.dialects.sqlite.base import DATETIME
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.core.security import validar_reglas_password
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.routers.whatsapp.dolares_desde_pesos import extraer_monto_pesos
from app.routers.whatsapp.que_es_plata_wpp import manejar_respuesta_numerada
from app.schemas.transaccion import TransaccionCreate
from app.services import reintegro_service, transaccion_service, whatsapp_service
from app.utils.fecha import hoy_argentina

_RAIZ_BACKEND = Path(__file__).resolve().parents[1]

if not hasattr(JSONB, "_compiler_dispatcher") or (
    "sqlite" not in JSONB._compiler_dispatcher.specs
):
    @compiles(JSONB, "sqlite")
    def compile_jsonb_sqlite(type_, compiler, **kw):
        return "TEXT"

if not hasattr(PGUUID, "_compiler_dispatcher") or (
    "sqlite" not in PGUUID._compiler_dispatcher.specs
):
    @compiles(PGUUID, "sqlite")
    def compile_pguuid_sqlite(type_, compiler, **kw):
        return "CHAR(32)"


@pytest.fixture
def db_reintegro(monkeypatch):
    """Sesión SQLite compatible para pruebas de reintegro por WhatsApp."""
    orig_uuid_processor = types.Uuid.bind_processor

    def _safe_uuid_processor(self, dialect):
        proc = orig_uuid_processor(self, dialect)
        if proc is None:
            return None

        def _process(value):
            if isinstance(value, str):
                try:
                    value = uuid.UUID(value)
                except ValueError:
                    pass
            return proc(value)

        return _process

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_processor)
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    orig_dt_proc = DATETIME.result_processor

    def _safe_dt_proc(self, dialect, coltype):
        proc = orig_dt_proc(self, dialect, coltype)

        def _process(value):
            res = proc(value) if proc else value
            if res is not None and isinstance(res, datetime) and res.tzinfo is None:
                return res.replace(tzinfo=timezone.utc)
            return res

        return _process

    monkeypatch.setattr(DATETIME, "result_processor", _safe_dt_proc)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _do_connect(dbapi_connection, _connection_record):
        def _sqlite_translate(val, from_chars, to_chars):
            if val is None:
                return None
            return str(val).translate(str.maketrans(from_chars, to_chars))

        dbapi_connection.create_function("translate", 3, _sqlite_translate)

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = session_local()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        Base.metadata.drop_all(bind=engine)


def _armar_escenario_reintegro(db: Session):
    """Crea usuario, billetera, categoría, 2 compras y estado reintegro_elegir_compra."""
    usuario = Usuario(
        id=uuid4(),
        email="reintegro_j4b@prueba.com",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
    )
    db.add(usuario)
    db.flush()

    billetera = Billetera(
        id=uuid4(),
        usuario_id=usuario.id,
        nombre="Galicia",
        moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000.00"),
        saldo_actual=Decimal("100000.00"),
        es_principal=True,
    )
    cat = Categoria(
        id=uuid4(),
        nombre="Comida",
        tipo=TipoCategoria.EGRESO,
    )
    sub = Subcategoria(
        id=uuid4(),
        categoria_id=cat.id,
        nombre="Supermercado",
    )
    db.add_all([billetera, cat, sub])
    db.commit()

    hoy = hoy_argentina()
    compra_1 = transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("20000.00"),
            moneda=Moneda.ARS,
            metodo_pago=MetodoPago.DEBITO,
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            billetera_id=billetera.id,
            fecha=hoy,
            descripcion="Coto",
            origen=OrigenTransaccion.MANUAL,
        ),
    )
    compra_2 = transaccion_service.crear_transaccion(
        db,
        usuario.id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("15000.00"),
            moneda=Moneda.ARS,
            metodo_pago=MetodoPago.DEBITO,
            categoria_id=cat.id,
            subcategoria_id=sub.id,
            billetera_id=billetera.id,
            fecha=hoy,
            descripcion="Carrefour",
            origen=OrigenTransaccion.MANUAL,
        ),
    )

    estado = ConversacionWpp(
        usuario_id=usuario.id,
        wamid="wamid_estado_reintegro",
        mensaje_usuario="me devolvieron 5000 del super",
        tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="¿De qué compra?\n1. Coto $20.000\n2. Carrefour $15.000",
        intent_detectado="reintegro_elegir_compra",
        entidades={
            "compras": [str(compra_1.id), str(compra_2.id)],
            "monto": 5000,
        },
        accion_ejecutada=None,
        confianza=Decimal("1.000"),
        slot_filling_activo=False,
        slot_filling_estado=None,
        fecha=datetime.now(timezone.utc),
    )
    db.add(estado)
    db.commit()
    return usuario, compra_1, compra_2, estado


def test_tn1_extraer_monto_pesos_ignora_numero_suelto():
    """TN.1: números sueltos de 1 o 2 cifras no son corrección de pesos; el resto sí."""
    for entrada in ("1", "12", " 3) ", "05", "7."):
        assert extraer_monto_pesos(entrada) is None, f"Debió dar None para {entrada!r}"

    esperados = [
        ("100", Decimal("100")),
        ("no, 50", Decimal("50")),
        ("$5", Decimal("5")),
        ("5 mil", Decimal("5000")),
        ("fueron 15", Decimal("15")),
        ("25800", Decimal("25800")),
    ]
    for entrada, esperado in esperados:
        assert extraer_monto_pesos(entrada) == esperado


def test_tf1_reintegro_elegir_compra_con_error_cierra_estado(db_reintegro, monkeypatch):
    """TF.1: si registrar_o_actualizar_reintegro falla, el estado queda respondida."""
    usuario, _c1, _c2, estado = _armar_escenario_reintegro(db_reintegro)
    enviados: list[str] = []
    monkeypatch.setattr(
        whatsapp_service,
        "enviar_whatsapp",
        lambda _tel, texto: enviados.append(texto),
    )

    def _fallar(*_args, **_kwargs):
        raise HTTPException(status_code=400, detail="No se pudo.")

    monkeypatch.setattr(
        reintegro_service,
        "registrar_o_actualizar_reintegro",
        _fallar,
    )

    ok = manejar_respuesta_numerada(
        "1",
        usuario,
        db_reintegro,
        "+5491100001111",
        wamid="wamid_resp_1",
    )
    assert ok is True
    assert enviados == ["No se pudo."]

    db_reintegro.expire_all()
    estado_db = db_reintegro.get(ConversacionWpp, estado.id)
    assert estado_db is not None
    assert estado_db.accion_ejecutada == "respondida"

    convs_err = db_reintegro.execute(
        select(ConversacionWpp).where(
            ConversacionWpp.usuario_id == usuario.id,
            ConversacionWpp.intent_detectado == "registrar_reintegro",
            ConversacionWpp.accion_ejecutada == "error",
        )
    ).scalars().all()
    assert len(convs_err) == 1

    ok_segundo = manejar_respuesta_numerada(
        "1",
        usuario,
        db_reintegro,
        "+5491100001111",
        wamid="wamid_resp_2",
    )
    assert ok_segundo is False
    assert len(enviados) == 1


def test_tf2_reintegro_elegir_compra_exitoso_cierra_estado(db_reintegro, monkeypatch):
    """TF.2: en el camino exitoso el estado queda respondida y el reintegro se graba."""
    usuario, compra_1, _c2, estado = _armar_escenario_reintegro(db_reintegro)
    enviados: list[str] = []
    monkeypatch.setattr(
        whatsapp_service,
        "enviar_whatsapp",
        lambda _tel, texto: enviados.append(texto),
    )

    ok = manejar_respuesta_numerada(
        "1",
        usuario,
        db_reintegro,
        "+5491100001111",
        wamid="wamid_resp_ok",
    )
    assert ok is True
    assert len(enviados) == 1

    db_reintegro.expire_all()
    estado_db = db_reintegro.get(ConversacionWpp, estado.id)
    assert estado_db is not None
    assert estado_db.accion_ejecutada == "respondida"

    espejos = db_reintegro.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == usuario.id,
            Transaccion.reintegro_de_id == compra_1.id,
        )
    ).scalars().all()
    assert len(espejos) == 1
    assert espejos[0].monto == Decimal("-5000.00")


def test_tc1_password_larga_sin_jerga():
    """TC.1: contraseña de 73 bytes lanza ValueError con el texto simple esperado."""
    pwd_73 = "Ab" + "a" * 69 + "1!"
    assert len(pwd_73.encode("utf-8")) == 73
    with pytest.raises(ValueError) as exc_info:
        validar_reglas_password(pwd_73)
    assert (
        str(exc_info.value)
        == "La contraseña es demasiado larga. Probá con una más corta."
    )


def test_tb1_sin_verify_false_en_app():
    """TB.1: ninguna llamada en app/**/*.py pasa keyword verify=False."""
    dir_app = _RAIZ_BACKEND / "app"
    hallazgos: list[str] = []
    for archivo in sorted(dir_app.rglob("*.py")):
        codigo = archivo.read_text(encoding="utf-8")
        arbol = ast.parse(codigo, filename=str(archivo))
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Call):
                for kw in nodo.keywords:
                    if (
                        kw.arg == "verify"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is False
                    ):
                        rel = str(archivo.relative_to(_RAIZ_BACKEND)).replace("\\", "/")
                        hallazgos.append(f"{rel}:{nodo.lineno}")
    assert hallazgos == [], f"Llamadas con verify=False encontradas: {hallazgos}"
