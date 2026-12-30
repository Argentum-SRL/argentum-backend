# -*- coding: utf-8 -*-
"""
tests/test_k1_avisos_apagables.py — Pruebas de avisos apagables (fase_k1).
Cubre AV.1 a AV.7 sobre SQLite en memoria y fechas fijas.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
import uuid
from uuid import uuid4

from alembic.config import Config as AlembicConfig
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import Boolean, create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
import sqlalchemy.types as types

from app.core.database import Base
from app.core.politica_notificaciones import (
    MAPA_INTERRUPTOR,
    SEGURIDAD,
)
from app.models.billetera import Billetera, EstadoBilletera
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.consejo import ConsejoEmitido
from app.models.cuota import Cuota
from app.models.factura import Factura
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.notificacion import (
    MENSAJE_CAMBIO_CONTRASENA,
    NivelNotificacion,
    Notificacion,
    TipoNotificacion,
)
from app.models.suscripcion import (
    EstadoSuscripcion,
    FrecuenciaSuscripcion,
    Suscripcion,
)
from app.models.historial_suscripcion import HistorialSuscripcion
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
from app.routers.consejos import get_consejo_actual
from app.routers.whatsapp.aviso_fin_de_mes_wpp import agregar_aviso_fin_de_mes
from app.schemas.configuracion_notificacion import (
    ConfiguracionNotificacionRead,
    ConfiguracionNotificacionUpdate,
)
from app.services import (
    aviso_fin_de_mes_service,
    consejos_service,
    email_service,
    factura_avisos_service,
    notificacion_scheduler_service,
    notificacion_service,
    reintegro_service,
    resumen_tarjeta_service,
    vencimiento_tarjeta_service,
    whatsapp_service,
)
from app.services.consejos_reglas import Consejo
from app.services.whatsapp_service import buzon_de_respuesta
from app.utils.fecha import TZ_ARGENTINA
from tests.reloj import fijar_hoy

HOY = date(2026, 11, 15)
AHORA_AR = datetime.combine(HOY, time(14, 0), tzinfo=TZ_ARGENTINA)


@dataclass
class _DummyResultadoFDM:
    inicio_ciclo: date = date(2026, 11, 1)
    fin_ciclo: date = date(2026, 11, 30)
    libre_ars: Decimal = Decimal("-50000")
    libre_usd: Decimal = Decimal("0")
    datos_viejos: bool = False
    compromisos_ars: list = field(
        default_factory=lambda: [
            {"tipo": "suscripcion", "monto": Decimal("50000"), "fecha": date(2026, 11, 20)}
        ]
    )
    compromisos_usd: list = field(default_factory=list)


@pytest.fixture(autouse=True)
def sqlite_compat(monkeypatch):
    had_sqlite = (
        hasattr(JSONB, "_compiler_dispatcher")
        and "sqlite" in getattr(JSONB._compiler_dispatcher, "specs", {})
    )
    if not had_sqlite:
        compiles(JSONB, "sqlite")(lambda type_, compiler, **kw: "TEXT")

    orig_uuid_proc = types.Uuid.bind_processor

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

    monkeypatch.setattr(types.Uuid, "bind_processor", _safe_uuid_proc)


@pytest.fixture
def db_and_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocalTest = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionLocalTest()
    try:
        yield db, SessionLocalTest
    finally:
        db.close()
        engine.dispose()


def _crear_usuario(db: Session, suffix: str = "1") -> Usuario:
    u = Usuario(
        id=uuid4(),
        email=f"aviso_k1_{suffix}@test.com",
        nombre="Test",
        apellido="K1",
        telefono=f"+549110000{suffix.zfill(4)}",
        estado=EstadoUsuario.ACTIVO,
        rol=RolUsuario.USUARIO,
        auth_provider=AuthProvider.EMAIL,
        moneda_principal=Moneda.ARS,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=AHORA_AR,
    )
    db.add(u)
    db.commit()
    return u


def _set_config(db: Session, usuario_id, **campos) -> ConfiguracionNotificacion:
    cfg = notificacion_service.obtener_configuracion(db, usuario_id)
    for k, v in campos.items():
        setattr(cfg, k, v)
    db.commit()
    db.refresh(cfg)
    return cfg


def test_av1_mapa_completo_y_seguridad():
    """AV.1: partición disjunta de TipoNotificacion y columnas Boolean *_activo."""
    esperados_seg = {
        TipoNotificacion.CAMBIO_CONTRASENA,
        TipoNotificacion.CAMBIO_EMAIL,
        TipoNotificacion.NUEVO_DISPOSITIVO,
        TipoNotificacion.INTENTOS_LOGIN_FALLIDOS,
        TipoNotificacion.WHATSAPP_NUEVO_VINCULADO,
    }
    assert SEGURIDAD == esperados_seg
    assert SEGURIDAD.isdisjoint(MAPA_INTERRUPTOR.keys())
    assert MAPA_INTERRUPTOR[TipoNotificacion.CUOTA_VENCE] == "cuota_vence_activo"
    assert MAPA_INTERRUPTOR[TipoNotificacion.PRESUPUESTO_LIMITE] == "presupuestos_activo"
    assert MAPA_INTERRUPTOR[TipoNotificacion.PRESUPUESTO_AGOTADO] == "presupuestos_activo"
    cubiertos = SEGURIDAD | set(MAPA_INTERRUPTOR.keys())
    assert cubiertos == set(TipoNotificacion)

    cols = ConfiguracionNotificacion.__table__.columns
    for tipo, col_name in MAPA_INTERRUPTOR.items():
        assert col_name.endswith("_activo"), f"{tipo} -> {col_name} no termina en _activo"
        assert col_name in cols, f"Falta columna {col_name} en ConfiguracionNotificacion"
        assert isinstance(cols[col_name].type, Boolean), f"{col_name} no es Boolean"


def test_av2_seis_tipos_apagado_vs_prendido(db_and_factory, monkeypatch):
    """AV.2: apagado no crea notificación ni manda mail; prendido crea igual que antes."""
    db, SessionLocalTest = db_and_factory
    fijar_hoy(monkeypatch, HOY)

    llamadas_mail: list[tuple] = []
    monkeypatch.setattr(
        email_service,
        "_enviar_email",
        lambda *a, **kw: llamadas_mail.append((a, kw)) or True,
    )
    monkeypatch.setattr(
        factura_avisos_service, "intentar_tomar_lock_job", lambda *_a, **_kw: True
    )
    monkeypatch.setattr(
        factura_avisos_service, "liberar_lock_job", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        notificacion_scheduler_service,
        "intentar_tomar_lock_job",
        lambda *_a, **_kw: True,
    )
    monkeypatch.setattr(
        notificacion_scheduler_service, "liberar_lock_job", lambda *_a, **_kw: None
    )

    u_off = _crear_usuario(db, "off")
    u_on = _crear_usuario(db, "on")
    _set_config(
        db,
        u_off.id,
        cuota_vence_activo=False,
        cuota_vence_web=True,
        cuota_vence_anticipacion_dias=3,
        proyeccion_negativa_activo=False,
        saldo_cero_activo=False,
        suscripcion_hoy_activo=False,
        factura_vence_activo=False,
        resumen_impago_activo=False,
        reintegro_pendiente_activo=False,
    )
    _set_config(
        db,
        u_on.id,
        cuota_vence_activo=True,
        cuota_vence_web=True,
        cuota_vence_anticipacion_dias=3,
        proyeccion_negativa_activo=True,
        saldo_cero_activo=True,
        suscripcion_hoy_activo=True,
        factura_vence_activo=True,
        resumen_impago_activo=True,
        reintegro_pendiente_activo=True,
    )

    # 1) PROYECCION_NEGATIVA
    monkeypatch.setattr(
        aviso_fin_de_mes_service,
        "calcular_fin_de_mes",
        lambda _db, _u, hoy=None: _DummyResultadoFDM(),
    )
    monkeypatch.setattr(
        aviso_fin_de_mes_service,
        "monedas_con_saldo",
        lambda _db, _uid: frozenset({"ARS"}),
    )
    assert aviso_fin_de_mes_service.avisar_fin_de_mes(db, u_off, HOY) == 0
    assert aviso_fin_de_mes_service.avisar_fin_de_mes(db, u_on, HOY) == 1
    n_fdm = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.PROYECCION_NEGATIVA)
        .one()
    )
    assert "te faltarían $50.000" in n_fdm.mensaje

    # 2) SALDO_CERO
    n_sc_off = notificacion_service.crear_notificacion(
        db,
        u_off.id,
        TipoNotificacion.SALDO_CERO,
        NivelNotificacion.FINANCIERA_IMPORTANTE,
        "Tu billetera Galicia se quedó sin saldo.",
    )
    n_sc_on = notificacion_service.crear_notificacion(
        db,
        u_on.id,
        TipoNotificacion.SALDO_CERO,
        NivelNotificacion.FINANCIERA_IMPORTANTE,
        "Tu billetera Galicia se quedó sin saldo.",
    )
    assert n_sc_off is None
    assert n_sc_on is not None
    assert n_sc_on.tipo == TipoNotificacion.SALDO_CERO
    assert n_sc_on.mensaje == "Tu billetera Galicia se quedó sin saldo."

    # 3) SUSCRIPCION_HOY (job de suscripciones)
    for u in (u_off, u_on):
        s = Suscripcion(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Spotify",
            frecuencia=FrecuenciaSuscripcion.MENSUAL,
            proximo_cobro=HOY,
            estado=EstadoSuscripcion.ACTIVA,
        )
        db.add(s)
        db.flush()
        db.add(
            HistorialSuscripcion(
                id=uuid4(),
                suscripcion_id=s.id,
                monto=Decimal("4000"),
                moneda=Moneda.ARS,
                vigente_desde=date(2026, 1, 1),
            )
        )
    db.commit()
    notificacion_scheduler_service._job_notificaciones_suscripciones(SessionLocalTest)
    assert (
        db.query(Notificacion)
        .filter_by(usuario_id=u_off.id, tipo=TipoNotificacion.SUSCRIPCION_HOY)
        .count()
        == 0
    )
    n_sh_on = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.SUSCRIPCION_HOY)
        .one()
    )
    assert n_sh_on.mensaje == "Hoy se cobra Spotify: $4.000."

    # 4) FACTURA_VENCE (job de facturas)
    for u in (u_off, u_on):
        db.add(
            Factura(
                id=uuid4(),
                usuario_id=u.id,
                descripcion="Luz Edenor",
                monto=Decimal("12500.00"),
                moneda="ARS",
                fecha_vencimiento=HOY,
                estado="pendiente",
                origen="whatsapp_pdf",
            )
        )
    db.commit()
    factura_avisos_service._job_notificaciones_facturas(SessionLocalTest)
    assert (
        db.query(Notificacion)
        .filter_by(usuario_id=u_off.id, tipo=TipoNotificacion.FACTURA_VENCE)
        .count()
        == 0
    )
    n_fv_on = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.FACTURA_VENCE)
        .one()
    )
    assert "Luz Edenor" in n_fv_on.mensaje
    assert "vence hoy." in n_fv_on.mensaje

    # 5) RESUMEN_IMPAGO (procesar_vencimientos_tarjetas)
    for u in (u_off, u_on):
        b = Billetera(
            id=uuid4(),
            usuario_id=u.id,
            nombre="Galicia",
            moneda=Moneda.ARS,
            saldo_actual=Decimal("100000"),
            saldo_inicial=Decimal("100000"),
            estado=EstadoBilletera.ACTIVA,
        )
        db.add(b)
        db.flush()
        t = TarjetaCredito(
            id=uuid4(),
            usuario_id=u.id,
            billetera_id=b.id,
            nombre="Visa Galicia",
            red=RedTarjeta.VISA,
            moneda=Moneda.ARS,
            dia_cierre=5,
            dia_vencimiento=15,
            estado=EstadoTarjeta.ACTIVA,
        )
        db.add(t)
    db.commit()
    monkeypatch.setattr(
        vencimiento_tarjeta_service.calendario_tarjeta_service,
        "resumenes",
        lambda _t, _d, _h: [(date(2026, 11, 5), HOY)],
    )
    monkeypatch.setattr(
        vencimiento_tarjeta_service.tarjeta_service,
        "obtener_detalle_resumen_vencimiento",
        lambda _db, _tid, _v: {"monto_deuda_restante": Decimal("80000")},
    )
    vencimiento_tarjeta_service.procesar_vencimientos_tarjetas(db, hoy=HOY)
    assert (
        db.query(Notificacion)
        .filter_by(usuario_id=u_off.id, tipo=TipoNotificacion.RESUMEN_IMPAGO)
        .count()
        == 0
    )
    n_ri_on = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.RESUMEN_IMPAGO)
        .one()
    )
    assert "venció el 15/11: $80.000." in n_ri_on.mensaje

    # 6) REINTEGRO_PENDIENTE (notificar_reintegros_pendientes)
    for u in (u_off, u_on):
        b = db.query(Billetera).filter_by(usuario_id=u.id).first()
        db.add(
            Transaccion(
                id=uuid4(),
                usuario_id=u.id,
                billetera_id=b.id,
                tipo=TipoTransaccion.EGRESO,
                monto=Decimal("50000"),
                moneda=Moneda.ARS,
                descripcion="Supermercado",
                fecha=date(2026, 10, 1),
                metodo_pago=MetodoPago.DEBITO,
                origen=OrigenTransaccion.MANUAL,
                estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                reintegro_esperado=Decimal("10000"),
            )
        )
    db.commit()
    creadas = reintegro_service.notificar_reintegros_pendientes(db, hoy=HOY)
    assert creadas == 1
    assert (
        db.query(Notificacion)
        .filter_by(usuario_id=u_off.id, tipo=TipoNotificacion.REINTEGRO_PENDIENTE)
        .count()
        == 0
    )
    n_rp_on = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.REINTEGRO_PENDIENTE)
        .one()
    )
    assert n_rp_on.mensaje == "¿Te llegó el reintegro de $10.000 de Supermercado?"

    # 7) CUOTA_VENCE (job de cuotas)
    vence_cuota = HOY + timedelta(days=3)
    for u in (u_off, u_on):
        tx_padre = db.query(Transaccion).filter_by(usuario_id=u.id).first()
        grupo = GrupoCuotas(
            id=uuid4(),
            usuario_id=u.id,
            transaccion_padre_id=tx_padre.id,
            tarjeta_id=None,
            descripcion="Notebook",
            monto_total=Decimal("75000"),
            cantidad_cuotas=3,
            tiene_interes=False,
            total_financiado=Decimal("75000"),
            moneda=Moneda.ARS,
            estado=EstadoGrupoCuotas.ACTIVO,
            primer_vencimiento=vence_cuota,
        )
        db.add(grupo)
        db.flush()
        db.add(
            Cuota(
                id=uuid4(),
                grupo_id=grupo.id,
                transaccion_id=tx_padre.id,
                numero_cuota=1,
                monto_proyectado=Decimal("25000"),
                fecha_vencimiento=vence_cuota,
                pagada=False,
            )
        )
    db.commit()

    orig_crear = notificacion_scheduler_service.crear_notificacion
    llamadas_cuota_vence: list[uuid.UUID] = []

    def _spy_crear(*args, **kwargs):
        tipo_arg = kwargs.get("tipo") if "tipo" in kwargs else (args[2] if len(args) > 2 else None)
        uid_arg = (
            kwargs.get("usuario_id")
            if "usuario_id" in kwargs
            else (args[1] if len(args) > 1 else None)
        )
        if tipo_arg == TipoNotificacion.CUOTA_VENCE and uid_arg is not None:
            llamadas_cuota_vence.append(uid_arg)
        return orig_crear(*args, **kwargs)

    monkeypatch.setattr(
        resumen_tarjeta_service,
        "calcular_resumen_actual",
        lambda _db, _t: type(
            "R",
            (),
            {
                "fecha_vencimiento_proximo": None,
                "fecha_cierre_proximo": None,
                "total_comprometido_resumen_actual": Decimal("0"),
            },
        )(),
    )
    monkeypatch.setattr(notificacion_scheduler_service, "crear_notificacion", _spy_crear)
    notificacion_scheduler_service._job_notificaciones_cuotas(SessionLocalTest)
    assert u_off.id not in llamadas_cuota_vence
    assert u_on.id in llamadas_cuota_vence
    assert (
        db.query(Notificacion)
        .filter_by(usuario_id=u_off.id, tipo=TipoNotificacion.CUOTA_VENCE)
        .count()
        == 0
    )
    n_cv_on = (
        db.query(Notificacion)
        .filter_by(usuario_id=u_on.id, tipo=TipoNotificacion.CUOTA_VENCE)
        .one()
    )
    assert "Notebook" in n_cv_on.mensaje
    assert "$25.000" in n_cv_on.mensaje
    assert llamadas_mail == []


def test_av3_consejos_activo_apagado_vs_prendido(db_and_factory, monkeypatch):
    """AV.3: consejos_activo False -> GET /actual sin consejo y emitir no inserta."""
    db, _ = db_and_factory
    fijar_hoy(monkeypatch, HOY)
    u = _crear_usuario(db, "cons")

    # Dejar un consejo emitido vigente en BD
    emitido_previo = ConsejoEmitido(
        id=uuid4(),
        usuario_id=u.id,
        tipo="hormiga",
        clave="hormiga/ARS/2026-11",
        moneda="ARS",
        texto="Tenés muchos gastos chicos en café.",
        valores={},
        fecha_emision=date(2026, 11, 14),
        fecha_vence=date(2026, 11, 21),
    )
    db.add(emitido_previo)
    db.commit()

    # Con consejos_activo=False: GET /actual devuelve {"consejo": None}
    _set_config(db, u.id, consejos_activo=False)
    monkeypatch.setattr(consejos_service, "consejo_cumplido", lambda *_a, **_kw: False)
    resp_off = get_consejo_actual(db=db, current_user=u)
    assert resp_off == {"consejo": None}

    # Con consejos_activo=True: devuelve el consejo guardado
    _set_config(db, u.id, consejos_activo=True)
    resp_on = get_consejo_actual(db=db, current_user=u)
    assert resp_on["consejo"] is not None
    assert resp_on["consejo"]["id"] == emitido_previo.id

    # Probar emitir_si_corresponde en usuario limpio con candidato forzado
    u2 = _crear_usuario(db, "cons2")
    candidato = Consejo(
        tipo="hormiga",
        clave="hormiga/ARS/2026-11",
        moneda="ARS",
        texto="Tenés gastos chicos repetidos.",
        accion=None,
        accion_datos=None,
        valores={},
        ahorro=Decimal("10000"),
    )
    monkeypatch.setattr(
        consejos_service,
        "recolectar",
        lambda *_a, **_kw: type("D", (), {"cotizacion_compra": Decimal("1000")})(),
    )
    monkeypatch.setattr(consejos_service, "evaluar_candidatos", lambda _d: [candidato])
    monkeypatch.setattr(consejos_service, "elegir", lambda *_a, **_kw: candidato)

    _set_config(db, u2.id, consejos_activo=False)
    res_off = consejos_service.emitir_si_corresponde(db, u2, HOY, None)
    assert res_off is None
    assert db.query(ConsejoEmitido).filter_by(usuario_id=u2.id).count() == 0

    _set_config(db, u2.id, consejos_activo=True)
    res_on = consejos_service.emitir_si_corresponde(db, u2, HOY, None)
    assert res_on is not None
    assert db.query(ConsejoEmitido).filter_by(usuario_id=u2.id).count() == 1


def test_av4_agregar_aviso_fin_de_mes_apagado(db_and_factory, monkeypatch):
    """AV.4: proyeccion_negativa_activo False -> devuelve False y no marca nada."""
    db, _ = db_and_factory
    fijar_hoy(monkeypatch, HOY)
    u = _crear_usuario(db, "fdmwpp")
    _set_config(db, u.id, proyeccion_negativa_activo=False)

    notif = Notificacion(
        id=uuid4(),
        usuario_id=u.id,
        tipo=TipoNotificacion.PROYECCION_NEGATIVA,
        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
        mensaje=(
            "Ojo: con lo que tenés hoy te faltarían $50.000 "
            "para cubrir lo que vence hasta el 30/11."
        ),
        canal_web=True,
        canal_whatsapp=True,
        enviada_whatsapp=False,
        archivada=False,
        datos_template={"moneda": "ARS", "inicio_ciclo": "2026-11-01"},
    )
    db.add(notif)
    db.commit()

    monkeypatch.setattr(
        "app.routers.whatsapp.aviso_fin_de_mes_wpp.calcular_fin_de_mes",
        lambda _db, _u, hoy=None: _DummyResultadoFDM(),
    )
    monkeypatch.setattr(
        "app.routers.whatsapp.aviso_fin_de_mes_wpp.monedas_con_saldo",
        lambda _db, _uid: frozenset({"ARS"}),
    )
    monkeypatch.setattr(
        "app.routers.whatsapp.aviso_fin_de_mes_wpp._buscar_propuesta_pendiente",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "app.routers.whatsapp.aviso_fin_de_mes_wpp._buscar_slot_filling_activo",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(whatsapp_service, "_enviar_registrado", lambda *_a, **_kw: True)

    with buzon_de_respuesta(u.telefono) as buzon:
        resultado = agregar_aviso_fin_de_mes(db, u, hoy=HOY)
        assert resultado is False
        assert not buzon.tiene_aviso()

    db.refresh(notif)
    assert notif.enviada_whatsapp is False


def test_av5_seguridad_nunca_se_apaga(db_and_factory, monkeypatch):
    """AV.5: con todas las columnas *_activo en False, seguridad se sigue creando."""
    db, _ = db_and_factory
    fijar_hoy(monkeypatch, HOY)
    u = _crear_usuario(db, "seg")

    todas_apagadas = {col: False for col in MAPA_INTERRUPTOR.values()}
    todas_apagadas["consejos_activo"] = False
    _set_config(db, u.id, **todas_apagadas)

    n1 = notificacion_service.crear_notificacion(
        db,
        u.id,
        TipoNotificacion.CAMBIO_CONTRASENA,
        NivelNotificacion.CRITICA,
        MENSAJE_CAMBIO_CONTRASENA,
    )
    n2 = notificacion_service.crear_notificacion(
        db,
        u.id,
        TipoNotificacion.CAMBIO_EMAIL,
        NivelNotificacion.CRITICA,
        "Se cambió el email de tu cuenta.\nSi no fuiste vos, cambiá tu contraseña ya.",
    )
    assert n1 is not None
    assert n2 is not None


def test_av6_esquemas_y_defaults_en_true(db_and_factory):
    """AV.6: esquemas Read y Update traen los 6 campos nuevos y una config nueva en True."""
    db, _ = db_and_factory
    u = _crear_usuario(db, "sch")

    campos_nuevos = (
        "cuota_vence_activo",
        "suscripcion_hoy_activo",
        "factura_vence_activo",
        "resumen_impago_activo",
        "reintegro_pendiente_activo",
        "consejos_activo",
        "preguntas_cobro_activo",
    )
    for campo in campos_nuevos:
        assert campo in ConfiguracionNotificacionRead.model_fields
        assert campo in ConfiguracionNotificacionUpdate.model_fields

    cfg = notificacion_service.obtener_configuracion(db, u.id)
    read_obj = ConfiguracionNotificacionRead.model_validate(cfg)
    for campo in campos_nuevos:
        assert getattr(cfg, campo) is True
        assert getattr(read_obj, campo) is True


def test_av7_migracion_preserva_cuota_vence_web():
    """AV.7: d9e0f1a2b3c4 copia cuota_vence_web -> cuota_vence_activo (False->False, True->True)."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE configuracion_notificaciones ("
                    "id INTEGER PRIMARY KEY, "
                    "cuota_vence_web BOOLEAN NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO configuracion_notificaciones (id, cuota_vence_web) "
                    "VALUES (1, 0), (2, 1)"
                )
            )

        ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
        alembic_cfg = AlembicConfig(str(ini_path))
        alembic_cfg.set_main_option(
            "script_location", str(ini_path.parent / "alembic")
        )
        script = ScriptDirectory.from_config(alembic_cfg)
        rev = script.get_revision("d9e0f1a2b3c4")
        assert rev is not None

        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                rev.module.upgrade()

            filas = dict(
                conn.execute(
                    text(
                        "SELECT id, cuota_vence_activo "
                        "FROM configuracion_notificaciones ORDER BY id"
                    )
                ).fetchall()
            )
        assert bool(filas[1]) is False
        assert bool(filas[2]) is True
    finally:
        engine.dispose()
