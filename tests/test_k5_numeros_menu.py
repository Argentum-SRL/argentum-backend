# -*- coding: utf-8 -*-
"""Pruebas K5 corrección 1 (Parte N): el número siempre se busca en la lista mostrada."""
from __future__ import annotations

import sqlite3
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy.types as types
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.dias_habiles_service
from app.models.billetera import Billetera, EstadoBilletera
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.meta import EstadoMeta, Meta
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.routers import whatsapp_ia
from app.services import (
    ai_service,
    salientes_wpp_service,
    uso_ia_service,
    whatsapp_service,
)
from app.services.whatsapp_service import ResultadoMeta
from app.utils.fecha import TZ_ARGENTINA
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

HOY_TEST = date(2026, 12, 2)
TEL_TEST = "5491155550004"


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    """Adapta SQLite en memoria y fija la fecha de prueba."""
    fijar_hoy(monkeypatch, HOY_TEST)
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and hasattr(JSONB._compiler_dispatcher, "specs")
        and "sqlite" in JSONB._compiler_dispatcher.specs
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
    sqlite3.register_adapter(uuid.UUID, lambda u: u.hex)

    monkeypatch.setattr(
        app.services.dias_habiles_service,
        "_obtener_feriados_db_sync",
        lambda anio: [],
    )
    app.services.dias_habiles_service._feriados_cache.update(
        {2025: [], 2026: [], 2027: [], 2028: [], 2029: []}
    )

    yield

    if not had_sqlite:
        if hasattr(JSONB, "_compiler_dispatcher") and hasattr(
            JSONB._compiler_dispatcher, "specs"
        ):
            JSONB._compiler_dispatcher.specs.pop("sqlite", None)


def _crear_entorno(
    monkeypatch,
    *,
    cuentas: list[tuple[str, Moneda, bool]] | None = None,
    tarjetas: list[tuple[str, RedTarjeta, str, str | None]] | None = None,
    metas: list[tuple[str, Moneda]] | None = None,
    ia_fn=None,
):
    """Crea base SQLite y conecta el webhook real con IA y Meta reemplazados."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from app.core.database import Base
    import app.models

    _ = app.models
    Base.metadata.create_all(bind=engine)
    SessionTest = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = SessionTest()
    seed_categorias(db)

    usuario = Usuario(
        id=uuid4(),
        email="k5.numeros@ejemplo.com",
        auth_provider=AuthProvider.EMAIL,
        password_hash="hash_dummy",
        nombre="Test",
        apellido="Numeros",
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        telefono=f"+{TEL_TEST}",
        telefono_normalizado=TEL_TEST,
        telefono_verificado=True,
        onboarding_completo=True,
        email_verificado=True,
    )
    db.add(usuario)
    db.flush()

    ahora_test = datetime(2026, 12, 2, 12, 0, tzinfo=TZ_ARGENTINA)
    cuentas_map: dict[str, Billetera] = {}
    for nombre, mon, es_ppal in (cuentas or []):
        b = Billetera(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre=nombre,
            moneda=mon,
            saldo_inicial=Decimal("300000.00"),
            saldo_actual=Decimal("300000.00"),
            es_principal=es_ppal,
            es_efectivo=(nombre.lower().startswith("efectivo")),
            estado=EstadoBilletera.ACTIVA,
            fecha_creacion=ahora_test,
        )
        db.add(b)
        cuentas_map[nombre] = b
    db.flush()

    tarjetas_map: dict[str, TarjetaCredito] = {}
    for nom_t, red_t, banco_nom, apodo in (tarjetas or []):
        b_vinc = cuentas_map[banco_nom]
        t = TarjetaCredito(
            id=uuid4(),
            usuario_id=usuario.id,
            billetera_id=b_vinc.id,
            nombre=nom_t,
            red=red_t,
            apodo=apodo,
            dia_cierre=24,
            dia_vencimiento=5,
            estado=EstadoTarjeta.ACTIVA,
        )
        db.add(t)
        tarjetas_map[nom_t] = t

    metas_map: dict[str, Meta] = {}
    for nom_m, mon_m in (metas or []):
        m = Meta(
            id=uuid4(),
            usuario_id=usuario.id,
            nombre=nom_m,
            monto_objetivo=Decimal("200000.00"),
            monto_actual=Decimal("0.00"),
            moneda=mon_m,
            estado=EstadoMeta.ACTIVA,
        )
        db.add(m)
        metas_map[nom_m] = m

    db.commit()
    usuario_id = usuario.id
    ids_cuentas = {k: v.id for k, v in cuentas_map.items()}
    ids_tarjetas = {k: v.id for k, v in tarjetas_map.items()}
    ids_metas = {k: v.id for k, v in metas_map.items()}
    db.close()

    enviados: list[tuple[dict, str]] = []
    contador = {"n": 0}

    def _fake_post(payload, **kwargs):
        contador["n"] += 1
        wamid_out = f"wamid.nm.{contador['n']}"
        enviados.append((payload, wamid_out))
        return ResultadoMeta(ok=True, http_status=200, wamid_meta=wamid_out)

    def _ia_prohibida(*args, **kwargs):
        raise AssertionError("No debía llamarse a ai_service.procesar_mensaje")

    monkeypatch.setattr(whatsapp_ia, "SessionLocal", SessionTest)
    monkeypatch.setattr(salientes_wpp_service, "SessionLocal", SessionTest)
    monkeypatch.setattr(
        whatsapp_ia,
        "_buscar_usuario_por_telefono",
        lambda tel, s: s.get(Usuario, usuario_id),
    )
    monkeypatch.setattr(
        whatsapp_ia, "_verificar_rate_limit_registrado", lambda *a, **k: (True, None)
    )
    monkeypatch.setattr(
        whatsapp_ia, "agregar_recordatorio_impago", lambda *a, **k: False
    )
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_personas", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "agregar_aviso_fin_de_mes", lambda *a, **k: False)
    monkeypatch.setattr(whatsapp_ia, "marcar_leido_y_escribiendo", lambda *a, **k: True)
    monkeypatch.setattr(
        uso_ia_service, "verificar_cupo_ia", lambda *a, **k: (True, None)
    )
    monkeypatch.setattr(whatsapp_service, "_post_meta", _fake_post)
    monkeypatch.setattr(
        ai_service, "procesar_mensaje", ia_fn if ia_fn is not None else _ia_prohibida
    )
    return SessionTest, usuario_id, enviados, ids_cuentas, ids_tarjetas, ids_metas


def _mandar_texto(texto: str) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": {
                "id": wamid,
                "from": TEL_TEST,
                "type": "text",
                "text": {"body": texto},
            },
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "text",
            "t_inicio": time.perf_counter(),
        }
    )


def _mandar_toque(
    op_id: str,
    titulo: str,
    context_id: str,
    *,
    es_lista: bool = True,
) -> None:
    wamid = f"wamid.in.{uuid4().hex[:10]}"
    tipo_reply = "list_reply" if es_lista else "button_reply"
    whatsapp_ia._procesar_mensaje_whatsapp_background(
        {
            "msg": {
                "id": wamid,
                "from": TEL_TEST,
                "type": "interactive",
                "context": {"id": context_id},
                "interactive": {
                    "type": tipo_reply,
                    tipo_reply: {"id": op_id, "title": titulo},
                },
            },
            "wamid": wamid,
            "from_number": TEL_TEST,
            "msg_type": "interactive",
            "t_inicio": time.perf_counter(),
        }
    )


def _texto_payload(payload: dict) -> str:
    if payload.get("type") == "text":
        return payload["text"]["body"]
    return payload["interactive"]["body"]["text"]


def _ia_gasto_sin_cuenta(
    monto: int = 5000,
    desc: str = "Kiosco",
    billetera: str | None = None,
    confianza: float = 0.95,
):
    def _fn(*args, **kwargs):
        ent = {
            "tipo": "egreso",
            "monto": monto,
            "moneda": "ARS",
            "categoria": "Alimentos > Kiosco",
            "descripcion": desc,
        }
        if billetera is not None:
            ent["billetera_origen"] = billetera
        return {
            "intent": "registrar_transaccion",
            "confianza": confianza,
            "entidades": ent,
            "respuesta_usuario": "",
        }

    return _fn


@pytest.mark.parametrize("modo", ["texto", "toque"])
@pytest.mark.parametrize("numero_elegido,cuenta_esperada", [(10, "Banco 10"), (9, "Banco 09")])
def test_nm1_diez_cuentas_nueve_y_diez(monkeypatch, modo, numero_elegido, cuenta_esperada):
    """NM.1 (Caso 1): 10 cuentas en pesos; '10' anota en la 10 mostrada y '9' en la 9."""
    cuentas = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 11)]
    SessionTest, uid, env, ids_c, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_gasto_sin_cuenta()
    )
    _mandar_texto("gasté 5000 en kiosco")
    p_menu, wamid_menu = env[-1]
    assert p_menu["type"] == "interactive"
    filas = p_menu["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas) == 10
    assert filas[numero_elegido - 1]["title"] == cuenta_esperada

    if modo == "texto":
        _mandar_texto(str(numero_elegido))
    else:
        _mandar_toque(
            f"k5|op|{numero_elegido}", cuenta_esperada, wamid_menu, es_lista=True
        )

    p_fin, _ = env[-1]
    assert cuenta_esperada in _texto_payload(p_fin)
    with SessionTest() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_c[cuenta_esperada]


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm2_menu_acotado_galicia_elige_segunda_mostrada(monkeypatch, modo):
    """NM.2 (Caso 2): tras escribir 'galicia', '2' o tocar Galicia Pesos anota en Galicia Pesos."""
    cuentas = [
        ("Banco 01", Moneda.ARS, False),
        ("Banco 03", Moneda.ARS, False),
        ("Banco 05", Moneda.ARS, False),
        ("Galicia Ahorro", Moneda.ARS, False),
        ("Galicia Pesos", Moneda.ARS, False),
        ("Santander", Moneda.ARS, False),
    ]
    SessionTest, uid, env, ids_c, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_gasto_sin_cuenta()
    )
    _mandar_texto("gasté 5000 en kiosco")
    _mandar_texto("galicia")
    p_acot, wamid_acot = env[-1]
    assert p_acot["type"] == "interactive"
    assert p_acot["interactive"]["type"] == "button"
    titulos = [b["reply"]["title"] for b in p_acot["interactive"]["action"]["buttons"]]
    assert titulos == ["Galicia Ahorro", "Galicia Pesos"]

    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Galicia Pesos", wamid_acot, es_lista=False)

    p_fin, _ = env[-1]
    assert "Galicia Pesos" in _texto_payload(p_fin)
    with SessionTest() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_c["Galicia Pesos"]


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm3_doce_cuentas_tope_nueve_y_diez_fuera_de_lista(monkeypatch, modo):
    """NM.3: 12 cuentas; '9' anota en la 9; '10' avisa del 1 al 9 y luego '3' anota en la 3."""
    cuentas = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 13)]

    # Corrida A: elegir 9
    SessionA, uid_a, env_a, ids_a, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_gasto_sin_cuenta()
    )
    _mandar_texto("gasté 5000 en kiosco")
    _, wamid_menu_a = env_a[-1]
    if modo == "texto":
        _mandar_texto("9")
    else:
        _mandar_toque("k5|op|9", "Banco 09", wamid_menu_a, es_lista=True)
    with SessionA() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid_a)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_a["Banco 09"]

    # Corrida B: 10 fuera de lista, estado sigue y luego 3 anota en Banco 03
    SessionB, uid_b, env_b, ids_b, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_gasto_sin_cuenta()
    )
    _mandar_texto("gasté 5000 en kiosco")
    _, wamid_menu_b = env_b[-1]
    if modo == "texto":
        _mandar_texto("10")
    else:
        _mandar_toque("k5|op|10", "Banco 10", wamid_menu_b, es_lista=True)
    p_err, wamid_err = env_b[-1]
    assert _texto_payload(p_err) == "Ese número no está en la lista. Elegí del 1 al 9."

    if modo == "texto":
        _mandar_texto("3")
    else:
        _mandar_toque("k5|op|3", "Banco 03", wamid_err, es_lista=True)
    with SessionB() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid_b)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_b["Banco 03"]


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm4_tarjetas_acotadas_en_otro_orden_que_lista_completa(monkeypatch, modo):
    """NM.4: tarjetas con lista acotada que no es el inicio y en orden invertido al alfabético."""
    cuentas = [
        ("BBVA", Moneda.ARS, False),
        ("Galicia", Moneda.ARS, False),
    ]
    tarjetas = [
        ("Amex 1111", RedTarjeta.AMEX, "BBVA", None),
        ("Master 2222", RedTarjeta.MASTERCARD, "BBVA", None),
        ("Master 3333", RedTarjeta.MASTERCARD, "Galicia", None),
        ("Visa 4444", RedTarjeta.VISA, "Galicia", None),
    ]

    def _ia_credito(*args, **kwargs):
        return {
            "intent": "registrar_transaccion",
            "confianza": 0.95,
            "entidades": {
                "tipo": "egreso",
                "monto": 30000,
                "moneda": "ARS",
                "categoria": "Indumentaria > Ropa",
                "descripcion": "Zapatillas",
                "metodo_pago": "credito",
                "cantidad_cuotas": 3,
                "cuota_monto_tipo": "total",
            },
            "respuesta_usuario": "",
        }

    SessionTest, uid, env, _, ids_t, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, tarjetas=tarjetas, ia_fn=_ia_credito
    )
    # 1) Pedir compra mencionando Galicia -> lista acotada con las 2 de Galicia
    _mandar_texto("compré zapatillas 30000 total en 3 cuotas con tarjeta de galicia")
    p_menu, wamid_menu = env[-1]
    assert p_menu["type"] == "interactive"
    filas = p_menu["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas) == 2

    # Forzar en opciones_menu_ids el orden INVERSO al alfabético de tarjetas_activas
    # (primero Visa 4444, segundo Master 3333) para probar que se respeta el orden guardado.
    with SessionTest() as db:
        conv = db.execute(
            select(ConversacionWpp)
            .where(
                ConversacionWpp.usuario_id == uid,
                ConversacionWpp.slot_filling_activo.is_(True),
            )
            .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        ).scalars().first()
        assert conv is not None
        assert conv.slot_filling_estado is not None
        assert "opciones_menu_ids" in conv.slot_filling_estado
        conv.slot_filling_estado = {
            **conv.slot_filling_estado,
            "opciones_menu_ids": [str(ids_t["Visa 4444"]), str(ids_t["Master 3333"])],
        }
        db.commit()

    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Master Galicia", wamid_menu, es_lista=True)

    p_prop, _ = env[-1]
    assert "3333" in _texto_payload(p_prop)
    assert "4444" not in _texto_payload(p_prop)


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm5_transferencia_candidatas_no_son_inicio_lista(monkeypatch, modo):
    """NM.5: transferencia con candidatas acotadas -> '2' sale de la segunda mostrada."""
    cuentas = [
        ("Banco 01", Moneda.ARS, False),
        ("Banco 03", Moneda.ARS, False),
        ("Galicia Ahorro", Moneda.ARS, False),
        ("Galicia Pesos", Moneda.ARS, False),
        ("Santander", Moneda.ARS, False),
    ]
    SessionTest, uid, env, ids_c, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas
    )
    # "pasé 20000 de galicia a santander" acota origen a [Galicia Ahorro, Galicia Pesos],
    # que no es el principio de la lista completa (Banco 01, Banco 03...).
    _mandar_texto("pasé 20000 de galicia a santander")
    p_menu, wamid_menu = env[-1]
    assert p_menu["type"] == "interactive"
    assert p_menu["interactive"]["type"] == "button"
    titulos = [b["reply"]["title"] for b in p_menu["interactive"]["action"]["buttons"]]
    assert titulos == ["Galicia Ahorro", "Galicia Pesos"]

    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Galicia Pesos", wamid_menu, es_lista=False)

    p_fin, _ = env[-1]
    assert "Galicia Pesos" in _texto_payload(p_fin)
    with SessionTest() as db:
        trs = db.execute(
            select(TransferenciaInterna).where(
                TransferenciaInterna.usuario_id == uid
            )
        ).scalars().all()
        assert len(trs) == 1
        assert trs[0].billetera_origen_id == ids_c["Galicia Pesos"]
        assert trs[0].billetera_destino_id == ids_c["Santander"]


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm6_aporte_meta_y_correccion_cuenta_fue_con(monkeypatch, modo):
    """NM.6: aporte a meta (10 cuentas) y corrección 'fue con galicia' eligen la mostrada."""
    # Parte A: aporte a meta con 10 cuentas sin principal -> elegir 10
    cuentas_meta = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 11)]
    _, _, env_m, _, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas_meta,
        metas=[("Bariloche", Moneda.ARS)],
    )
    _mandar_texto("aporté 20000 a la meta de bariloche")
    p_menu_m, wamid_m = env_m[-1]
    assert p_menu_m["type"] == "interactive"
    filas_m = p_menu_m["interactive"]["action"]["sections"][0]["rows"]
    assert len(filas_m) == 10
    assert filas_m[9]["title"] == "Banco 10"

    if modo == "texto":
        _mandar_texto("10")
    else:
        _mandar_toque("k5|op|10", "Banco 10", wamid_m, es_lista=True)
    p_prop_m, _ = env_m[-1]
    assert "¿Aporto $20.000 a tu meta Bariloche desde Banco 10?" == _texto_payload(p_prop_m)

    # Parte B: corrección de cuenta ("fue con galicia") sobre propuesta pendiente
    cuentas_corr = [
        ("Banco 01", Moneda.ARS, True),
        ("Banco 03", Moneda.ARS, False),
        ("Galicia Ahorro", Moneda.ARS, False),
        ("Galicia Pesos", Moneda.ARS, False),
    ]
    # Confianza baja deja propuesta pendiente para poder corregirla con "fue con galicia"
    SessionC, uid_c, env_c, ids_c, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas_corr,
        ia_fn=_ia_gasto_sin_cuenta(confianza=0.70),
    )
    _mandar_texto("gasté 5000 en kiosco")
    p_prop_ini, _ = env_c[-1]
    assert "¿Anoto" in _texto_payload(p_prop_ini)

    _mandar_texto("fue con galicia")
    p_acot, wamid_acot = env_c[-1]
    assert p_acot["type"] == "interactive"
    titulos = [b["reply"]["title"] for b in p_acot["interactive"]["action"]["buttons"]]
    assert titulos == ["Galicia Ahorro", "Galicia Pesos"]

    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Galicia Pesos", wamid_acot, es_lista=False)

    p_fin_c, _ = env_c[-1]
    assert "Galicia Pesos" in _texto_payload(p_fin_c)
    with SessionC() as db:
        conv_fin = db.execute(
            select(ConversacionWpp)
            .where(ConversacionWpp.usuario_id == uid_c)
            .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        ).scalars().first()
        assert conv_fin is not None
        assert conv_fin.entidades.get("billetera_origen") == "Galicia Pesos"


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm7_estado_viejo_sin_opciones_menu_ids_y_candidatas_tarjetas_viejo(
    monkeypatch, modo
):
    """NM.7: estado viejo sin opciones_menu_ids con 10 cuentas y candidatas_tarjetas_ids viejo."""
    # Parte A: estado viejo de billeteras sin opciones_menu_ids, 10 cuentas -> "10" funciona
    cuentas = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 11)]
    SessionA, uid_a, env_a, ids_a, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas
    )
    with SessionA() as db:
        conv_vieja = ConversacionWpp(
            usuario_id=uid_a,
            wamid="wamid.viejo.bill",
            mensaje_usuario="gasté 5000 en kiosco",
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot="¿De qué cuenta salió?",
            intent_detectado="slot_filling",
            entidades={},
            accion_ejecutada=None,
            confianza=Decimal("0.950"),
            slot_filling_activo=True,
            slot_filling_estado={
                "tipo": "egreso",
                "monto": 5000.0,
                "moneda": "ARS",
                "categoria": "Alimentos > Kiosco",
                "descripcion": "Kiosco",
                "datos_faltantes": ["billetera_origen"],
            },
            fecha=datetime.now(timezone.utc),
        )
        db.add(conv_vieja)
        db.commit()

    if modo == "texto":
        _mandar_texto("10")
    else:
        _mandar_toque("k5|op|10", "Banco 10", "wamid.viejo.bill", es_lista=True)
    with SessionA() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid_a)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_a["Banco 10"]

    # Parte B: estado viejo de tarjetas con "candidatas_tarjetas_ids" (clave anterior)
    cuentas_t = [("Galicia", Moneda.ARS, False)]
    tarjetas_t = [
        ("Amex 1111", RedTarjeta.AMEX, "Galicia", None),
        ("Master 2222", RedTarjeta.MASTERCARD, "Galicia", None),
        ("Visa 3333", RedTarjeta.VISA, "Galicia", None),
    ]
    SessionB, uid_b, env_b, _, ids_t, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas_t, tarjetas=tarjetas_t
    )
    with SessionB() as db:
        conv_tarj = ConversacionWpp(
            usuario_id=uid_b,
            wamid="wamid.viejo.tarj",
            mensaje_usuario="compré 30000 en 3 cuotas con tarjeta",
            tipo_mensaje=TipoMensajeWpp.TEXTO,
            transcripcion=None,
            mensaje_bot="¿Con qué tarjeta fue?",
            intent_detectado="slot_filling",
            entidades={},
            accion_ejecutada=None,
            confianza=Decimal("0.950"),
            slot_filling_activo=True,
            slot_filling_estado={
                "tipo": "egreso",
                "monto": 30000.0,
                "monto_total": 30000.0,
                "monto_cuota": 10000.0,
                "cantidad_cuotas": 3,
                "moneda": "ARS",
                "categoria": "Indumentaria > Ropa",
                "descripcion": "Remera",
                "datos_faltantes": ["tarjeta"],
                "candidatas_tarjetas_ids": [
                    str(ids_t["Visa 3333"]),
                    str(ids_t["Master 2222"]),
                ],
            },
            fecha=datetime.now(timezone.utc),
        )
        db.add(conv_tarj)
        db.commit()

    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Master 2222", "wamid.viejo.tarj", es_lista=True)
    p_prop, _ = env_b[-1]
    assert "2222" in _texto_payload(p_prop)


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm8_lote_movimientos_diez_cuentas(monkeypatch, modo):
    """NM.8 (N-3 etapa_resolucion:252/273 y handlers_menus:320/331): lote con 10 cuentas."""
    cuentas = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 11)]

    def _ia_lote(*args, **kwargs):
        return {
            "intent": "registrar_transaccion",
            "confianza": 0.95,
            "entidades": {
                "tipo": "egreso",
                "monto": 2000,
                "moneda": "ARS",
                "categoria": "Alimentos > Kiosco",
                "descripcion": "Café",
                "transacciones_adicionales": [
                    {
                        "tipo": "egreso",
                        "monto": 3000,
                        "moneda": "ARS",
                        "categoria": "Transporte > Colectivo",
                        "descripcion": "Sube",
                    }
                ],
            },
            "respuesta_usuario": "",
        }

    SessionTest, uid, env, ids_c, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_lote
    )
    _mandar_texto("gasté 2000 café y 3000 sube")
    _, wamid_m = env[-1]
    if modo == "texto":
        _mandar_texto("10")
    else:
        _mandar_toque("k5|op|10", "Banco 10", wamid_m, es_lista=True)
    with SessionTest() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid)
        ).scalars().all()
        assert len(txs) == 2
        assert all(t.billetera_id == ids_c["Banco 10"] for t in txs)


def test_nm9_cuenta_en_opciones_archivada_responde_no_encontre(monkeypatch):
    """NM.9 (Regla N-2): si una cuenta de opciones_menu_ids ya no está activa, muestra menú hoy."""
    cuentas = [
        ("Banco 01", Moneda.ARS, False),
        ("Banco 02", Moneda.ARS, False),
        ("Banco 03", Moneda.ARS, False),
    ]
    SessionTest, uid, env, ids_c, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas, ia_fn=_ia_gasto_sin_cuenta()
    )
    _mandar_texto("gasté 5000 en kiosco")
    # Archivar Banco 02 antes de que la persona conteste "2"
    with SessionTest() as db:
        b2 = db.get(Billetera, ids_c["Banco 02"])
        assert b2 is not None
        b2.estado = EstadoBilletera.ARCHIVADA
        db.commit()

    _mandar_texto("2")
    p_err, _ = env[-1]
    assert _texto_payload(p_err).startswith("No encontré esa cuenta. Elegí una:")
    # Ahora "2" elige Banco 03 (la segunda de las activas actuales)
    _mandar_texto("2")
    with SessionTest() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_c["Banco 03"]


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm10_colision_cuenta_o_tarjeta(monkeypatch, modo):
    """NM.10 (etapa_resolucion:1018): '¿Fue con la cuenta o con la tarjeta?' 1=Cuenta, 2=Tarjeta."""
    cuentas = [("Galicia", Moneda.ARS, False)]
    tarjetas = [("Galicia", RedTarjeta.VISA, "Galicia", None)]

    # Corrida 1: elegir 1 (Cuenta Galicia)
    Session1, uid1, env1, ids_c1, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas,
        tarjetas=tarjetas,
        ia_fn=_ia_gasto_sin_cuenta(billetera="Galicia"),
    )
    _mandar_texto("gasté 5000 en kiosco con galicia")
    p_col1, wamid1 = env1[-1]
    assert "¿Fue con la cuenta o con la tarjeta?" in _texto_payload(p_col1)
    if modo == "texto":
        _mandar_texto("1")
    else:
        _mandar_toque("k5|op|1", "Cuenta Galicia", wamid1, es_lista=False)
    with Session1() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid1)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_c1["Galicia"]
        assert txs[0].tarjeta_id is None

    # Corrida 2: elegir 2 (Tarjeta Galicia)
    _, _, env2, _, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas,
        tarjetas=tarjetas,
        ia_fn=_ia_gasto_sin_cuenta(billetera="Galicia"),
    )
    _mandar_texto("gasté 5000 en kiosco con galicia")
    _, wamid2 = env2[-1]
    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Tarjeta Visa Galicia", wamid2, es_lista=False)
    p_tarj, _ = env2[-1]
    assert "en un pago" in _texto_payload(p_tarj)


def test_nm11_despacho_meta_ambigua_y_correccion_otra_moneda(monkeypatch):
    """NM.11 (N-3 etapa_despacho:105, metas:239, deshacer_corregir:135): cubre rutas restantes."""
    # (a) etapa_despacho:105 -> aportar_meta en despacho con 10 cuentas sin principal
    from app.routers.whatsapp.contexto import ContextoMensaje
    from app.routers.whatsapp.etapa_despacho import procesar_despacho_y_respuesta

    cuentas = [(f"Banco {i:02d}", Moneda.ARS, False) for i in range(1, 11)]
    SessionA, uid_a, env_a, _, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas,
        metas=[("Auto", Moneda.ARS)],
    )
    with SessionA() as db:
        u_a = db.get(Usuario, uid_a)
        ctx = ContextoMensaje(
            datos_mensaje={},
            msg={},
            wamid="wamid.desp.meta",
            from_number=TEL_TEST,
            msg_type="text",
            t_inicio=time.perf_counter(),
            usuario=u_a,
            db=db,
            mensaje_texto="quiero sumar 15000 para el auto",
            resultado_ia={
                "intent": "aportar_meta",
                "confianza": 0.95,
                "entidades": {"monto": 15000, "meta": "Auto"},
                "respuesta_usuario": "",
            },
        )
        procesar_despacho_y_respuesta(ctx)
        assert "¿De qué cuenta sale el aporte a Auto?" in ctx.resultado_ia["respuesta_usuario"]
        assert len(ctx.resultado_ia["entidades"]["opciones_menu_ids"]) == 10
    _mandar_toque("k5|op|10", "Banco 10", "wamid.desp.meta", es_lista=True)
    assert "¿Aporto $15.000 a tu meta Auto desde Banco 10?" == _texto_payload(env_a[-1][0])

    # (b) metas:239 -> "¿A cuál meta?" respeta orden exacto guardado en opciones_menu_ids
    SessionM, uid_m, env_m, _, _, ids_m = _crear_entorno(
        monkeypatch,
        cuentas=[("Galicia", Moneda.ARS, True)],
        metas=[("Viaje Norte", Moneda.ARS), ("Viaje Sur", Moneda.ARS)],
    )
    _mandar_texto("aporté 10000 a la meta viaje")
    with SessionM() as db:
        conv_m = db.execute(
            select(ConversacionWpp)
            .where(
                ConversacionWpp.usuario_id == uid_m,
                ConversacionWpp.slot_filling_activo.is_(True),
            )
            .order_by(ConversacionWpp.fecha.desc(), ConversacionWpp.id.desc())
        ).scalars().first()
        assert conv_m is not None
        orden_inv = [str(ids_m["Viaje Sur"]), str(ids_m["Viaje Norte"])]
        conv_m.slot_filling_estado = {
            **conv_m.slot_filling_estado,
            "meta_ambigua_cands": orden_inv,
            "opciones_menu_ids": orden_inv,
        }
        db.commit()
    _mandar_texto("2")
    assert "Viaje Norte" in _texto_payload(env_m[-1][0])

    # (c) deshacer_corregir:135 / etapa_handlers:192 -> corrección con otra moneda y 10 cuentas
    cuentas_mon = [(f"Banco {i:02d}", Moneda.ARS, i == 1) for i in range(1, 11)]
    cuentas_mon.append(("Caja Dólares", Moneda.USD, False))
    _, _, env_c, _, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas_mon,
        ia_fn=_ia_gasto_sin_cuenta(confianza=0.70),
    )
    _mandar_texto("gasté 5000 en kiosco")
    _mandar_texto("fue con caja dólares")
    p_err_m, wamid_err_m = env_c[-1]
    assert "Elegí otra:" in _texto_payload(p_err_m)
    _mandar_toque("k5|op|10", "Banco 10", wamid_err_m, es_lista=True)
    assert "Banco 10" in _texto_payload(env_c[-1][0])


@pytest.mark.parametrize("modo", ["texto", "toque"])
def test_nm12_menu_acotado_desde_inicio_y_en_tarjetas_por_texto(monkeypatch, modo):
    """NM.12 (N-3 etapa_resolucion:753 y handlers_menus:138): acotado directo y en tarjetas."""
    # (a) etapa_resolucion:753 -> gasto (ej. imagen) con billetera ambigua desde el inicio
    cuentas = [
        ("Banco 01", Moneda.ARS, False),
        ("Banco 03", Moneda.ARS, False),
        ("Galicia Ahorro", Moneda.ARS, False),
        ("Galicia Pesos", Moneda.ARS, False),
    ]

    def _ia_ambigua_img(*args, **kwargs):
        return {
            "intent": "registrar_transaccion",
            "confianza": 0.95,
            "entidades": {
                "tipo": "egreso",
                "monto": 5000,
                "moneda": "ARS",
                "categoria": "Alimentos > Kiosco",
                "descripcion": "Kiosco",
                "billetera_origen": "galicia",
                "origen_imagen": True,
            },
            "respuesta_usuario": "",
        }

    Session1, uid1, env1, ids_c1, _, _ = _crear_entorno(
        monkeypatch,
        cuentas=cuentas,
        ia_fn=_ia_ambigua_img,
    )
    _mandar_texto("gasté 5000 en kiosco con galicia")
    p_menu1, wamid1 = env1[-1]
    titulos1 = [b["reply"]["title"] for b in p_menu1["interactive"]["action"]["buttons"]]
    assert titulos1 == ["Galicia Ahorro", "Galicia Pesos"]
    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Galicia Pesos", wamid1, es_lista=False)
    p_prop1, _ = env1[-1]
    assert "Galicia Pesos" in _texto_payload(p_prop1)
    _mandar_texto("sí")
    with Session1() as db:
        txs = db.execute(
            select(Transaccion).where(Transaccion.usuario_id == uid1)
        ).scalars().all()
        assert len(txs) == 1
        assert txs[0].billetera_id == ids_c1["Galicia Pesos"]

    # (b) handlers_menus:138 -> menú inicial de tarjetas, luego escribe "galicia", luego "2"
    cuentas_t = [("BBVA", Moneda.ARS, False), ("Galicia", Moneda.ARS, False)]
    tarjetas_t = [
        ("Amex 1111", RedTarjeta.AMEX, "BBVA", None),
        ("Master 2222", RedTarjeta.MASTERCARD, "BBVA", None),
        ("Master 3333", RedTarjeta.MASTERCARD, "Galicia", None),
        ("Visa 4444", RedTarjeta.VISA, "Galicia", None),
    ]

    def _ia_cred(*args, **kwargs):
        return {
            "intent": "registrar_transaccion",
            "confianza": 0.95,
            "entidades": {
                "tipo": "egreso",
                "monto": 30000,
                "moneda": "ARS",
                "categoria": "Indumentaria > Ropa",
                "descripcion": "Buzo",
                "metodo_pago": "credito",
                "cantidad_cuotas": 3,
                "cuota_monto_tipo": "total",
            },
            "respuesta_usuario": "",
        }

    _, _, env2, _, _, _ = _crear_entorno(
        monkeypatch, cuentas=cuentas_t, tarjetas=tarjetas_t, ia_fn=_ia_cred
    )
    _mandar_texto("compré buzo 30000 total en 3 cuotas con tarjeta")
    _mandar_texto("galicia")
    _, wamid2 = env2[-1]
    if modo == "texto":
        _mandar_texto("2")
    else:
        _mandar_toque("k5|op|2", "Visa Galicia", wamid2, es_lista=True)
    assert "4444" in _texto_payload(env2[-1][0])
