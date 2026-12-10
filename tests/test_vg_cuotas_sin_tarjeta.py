"""
tests/test_vg_cuotas_sin_tarjeta.py — VG: compras en cuotas sin tarjeta (decisión D-CST, 09/12/2026).

- La compra queda atada a la cuenta de la que salen las cuotas (Mercado Crédito, Naranja X, Ualá...).
- Cada cuota sale sola de esa cuenta el día que vence: la de hoy o pasada al cargarla; la futura,
  con el job de las 00:05. La cuota que salió queda pagada; con la última, la compra queda pagada.
- El padre nunca mueve el saldo. El saldo teórico (conciliación) da igual que el saldo real.
- Por WhatsApp: «compré zapatillas de 160k con Mercado Crédito en 4 cuotas de 40k».
- Con tarjeta todo sigue igual. Cancelar por WhatsApp nunca borra cuotas ya anotadas.
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.billetera import Billetera, TipoCuenta
from app.models.categoria import Categoria, EstadoCategoria, TipoCategoria
from app.models.conversacion_wpp import ConversacionWpp, TipoMensajeWpp
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.usuario import Moneda
from app.routers import grupos_cuotas as router_grupos
from app.routers.whatsapp import cuotas_sin_tarjeta_wpp as wpp
from app.routers.whatsapp import handlers_confirmaciones
from app.routers.whatsapp.contexto import ContextoMensaje
from app.routers.whatsapp.etapa_resolucion import procesar_resolucion_billetera_y_propuestas
from app.routers.whatsapp.registro import _confirmar_propuesta_transaccion, _es_registro_directo
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import (
    conciliacion_service,
    cuotas_sin_tarjeta_service,
    pagos_proximos_service,
    saldo_programado_service,
    transaccion_service,
    whatsapp_service,
)
from app.utils.texto import normalizar_texto
from tests.test_ve_tasas import _usuario, sdb_fixture

_ = sdb_fixture

HOY = date(2026, 12, 10)
CREADA = datetime(2026, 9, 1, 15, 0, tzinfo=timezone.utc)


def _fijar_hoy(monkeypatch, dia: date) -> None:
    """Fija la fecha de hoy en todos los lugares que la leen en este flujo."""
    for mod in (transaccion_service, cuotas_sin_tarjeta_service, wpp):
        if hasattr(mod, "hoy_argentina"):
            monkeypatch.setattr(mod, "hoy_argentina", lambda d=dia: d)
    import app.routers.whatsapp.parsers as parsers
    monkeypatch.setattr(parsers, "hoy_argentina", lambda d=dia: d, raising=False)


def _cuenta(db, u, nombre: str = "Mercado Pago", saldo: str = "500000", **extra) -> Billetera:
    b = Billetera(
        id=uuid4(), usuario_id=u.id, nombre=nombre, moneda=Moneda.ARS,
        saldo_inicial=Decimal(saldo), saldo_actual=Decimal(saldo), fecha_creacion=CREADA, **extra,
    )
    db.add(b)
    db.commit()
    return b


def _categoria(db, nombre: str = "Indumentaria") -> Categoria:
    c = Categoria(id=uuid4(), nombre=nombre, tipo=TipoCategoria.EGRESO, estado=EstadoCategoria.ACTIVA)
    db.add(c)
    db.commit()
    return c


def _compra(db, u, b, cat, fecha: date, cant: int = 4, total: str = "160000",
            tipo=TipoTransaccion.EGRESO, primer_v: date | None = None, cuota_inicial: int = 1):
    data = TransaccionCreate(
        tipo=tipo, monto=Decimal(total), moneda=Moneda.ARS, fecha=fecha, descripcion="Zapatillas",
        metodo_pago=MetodoPago.DEBITO, billetera_id=b.id, categoria_id=cat.id,
        origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True, primer_vencimiento_manual=primer_v,
        info_cuotas=InfoCuotas(cantidad_cuotas=cant, cuota_inicial=cuota_inicial, monto_total=Decimal(total)),
    )
    return transaccion_service.crear_transaccion(db, u.id, data)


def _cuotas(db, padre) -> list[Cuota]:
    return list(db.execute(
        select(Cuota).join(GrupoCuotas).where(GrupoCuotas.transaccion_padre_id == padre.id)
        .order_by(Cuota.numero_cuota)
    ).scalars().all())


def _job(db, monkeypatch, dia: date) -> int:
    _fijar_hoy(monkeypatch, dia)
    return saldo_programado_service.aplicar_movimientos_con_fecha_llegada(db)


# -----------------------------------------------------------------------------
# Compra y débito automático
# -----------------------------------------------------------------------------

def test_cst1_compra_futura_no_toca_el_saldo(sdb, monkeypatch):
    """CST.1: 4 cuotas de 40.000; la primera vence el 10/01 y el saldo no se mueve hoy."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), HOY)
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("500000.00")
    assert padre.saldo_aplicado is True
    cuotas = _cuotas(sdb, padre)
    assert [c.fecha_vencimiento for c in cuotas] == [
        date(2027, 1, 10), date(2027, 2, 10), date(2027, 3, 10), date(2027, 4, 12),
    ]
    assert [c.monto_proyectado for c in cuotas] == [Decimal("40000.00")] * 4
    assert all(not c.pagada for c in cuotas)
    for c in cuotas:
        assert c.transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA
        assert c.transaccion.saldo_aplicado is False
        assert c.transaccion.billetera_id == b.id
    grupo = sdb.get(GrupoCuotas, cuotas[0].grupo_id)
    assert grupo.tarjeta_id is None and grupo.estado == EstadoGrupoCuotas.ACTIVO


def test_cst2_cada_cuota_sale_sola_en_su_fecha(sdb, monkeypatch):
    """CST.2: el job de las 00:05 debita cada cuota en su fecha; con la última, la compra queda pagada."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), HOY)
    assert _job(sdb, monkeypatch, date(2027, 1, 9)) == 0
    assert _job(sdb, monkeypatch, date(2027, 1, 10)) == 1
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("460000.00")
    cuotas = _cuotas(sdb, padre)
    assert cuotas[0].pagada and cuotas[0].monto_real == Decimal("40000.00")
    assert not cuotas[1].pagada
    assert _job(sdb, monkeypatch, date(2027, 1, 10)) == 0  # idempotente
    assert _job(sdb, monkeypatch, date(2027, 4, 12)) == 3
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("340000.00")
    grupo = sdb.get(GrupoCuotas, cuotas[0].grupo_id)
    sdb.refresh(grupo)
    assert grupo.estado == EstadoGrupoCuotas.COMPLETADO
    assert all(c.pagada for c in _cuotas(sdb, padre))
    sdb.refresh(padre)
    assert padre.saldo_aplicado is True  # el padre nunca mueve el saldo
    assert conciliacion_service.calcular_saldo_teorico(sdb, b.id, date(2027, 4, 12)) == b.saldo_actual


def test_cst3_cuotas_ya_vencidas_salen_al_cargar(sdb, monkeypatch):
    """CST.3: compra del 05/10: las cuotas del 05/11 y 05/12 salen al cargarla y quedan pagadas."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), date(2026, 10, 5))
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("420000.00")
    cuotas = _cuotas(sdb, padre)
    assert [c.fecha_vencimiento for c in cuotas] == [
        date(2026, 11, 5), date(2026, 12, 7), date(2027, 1, 5), date(2027, 2, 5),
    ]
    assert [c.pagada for c in cuotas] == [True, True, False, False]
    assert [c.transaccion.saldo_aplicado for c in cuotas] == [True, True, False, False]
    assert conciliacion_service.calcular_saldo_teorico(sdb, b.id, HOY) == b.saldo_actual


def test_cst4_solo_gastos_y_nunca_de_inversion(sdb, monkeypatch):
    """CST.4: un ingreso en cuotas sin tarjeta o una cuenta de inversión dan 400 con su texto."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    cat = _categoria(sdb)
    b = _cuenta(sdb, u)
    with pytest.raises(HTTPException) as e1:
        _compra(sdb, u, b, cat, HOY, tipo=TipoTransaccion.INGRESO)
    assert e1.value.status_code == 400 and e1.value.detail == cuotas_sin_tarjeta_service.TEXTO_SOLO_GASTOS
    sdb.rollback()
    inv = _cuenta(sdb, u, nombre="Balance", es_inversion=True, tipo_cuenta=TipoCuenta.INVERSION)
    with pytest.raises(HTTPException) as e2:
        _compra(sdb, u, inv, cat, HOY)
    assert e2.value.status_code == 400
    assert e2.value.detail == cuotas_sin_tarjeta_service.TEXTO_CUENTA_INVERSION


def test_cst10_cuota_que_vence_hoy_sale_al_cargar(sdb, monkeypatch):
    """CST.10: compra del 10/11: la cuota del 10/12 (hoy) sale al cargarla."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), date(2026, 11, 10), cant=2, total="100000")
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("450000.00")
    assert [c.pagada for c in _cuotas(sdb, padre)] == [True, False]


def test_cst11_el_padre_nunca_mueve_el_saldo(sdb, monkeypatch):
    """CST.11: con fecha futura el padre queda aplicado; aunque quedara sin aplicar, el job no lo toca."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), date(2026, 12, 15))
    assert padre.saldo_aplicado is True
    padre.saldo_aplicado = False
    sdb.commit()
    assert _job(sdb, monkeypatch, date(2026, 12, 20)) == 0
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("500000.00")


def test_cst5_pagos_proximos_con_la_cuenta(sdb, monkeypatch):
    """CST.5: la cuota pendiente figura en pagos próximos con su cuenta; la que ya salió, no."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    _compra(sdb, u, b, _categoria(sdb), HOY)
    pagos = pagos_proximos_service.listar_pagos_proximos(sdb, u, date(2027, 1, 31), hoy=date(2027, 1, 5))
    cuotas = [p for p in pagos if p["tipo"] == "cuota"]
    assert len(cuotas) == 1
    assert cuotas[0]["monto"] == 40000.0 and cuotas[0]["fecha_cobro"] == "2027-01-10"
    assert cuotas[0]["billetera_nombre"] == b.nombre_visible
    assert cuotas[0]["billetera_id"] == str(b.id)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    pagos = pagos_proximos_service.listar_pagos_proximos(sdb, u, date(2027, 1, 31), hoy=date(2027, 1, 10))
    assert [p for p in pagos if p["tipo"] == "cuota"] == []


def test_cst6_borrar_la_compra_devuelve_lo_que_salio(sdb, monkeypatch):
    """CST.6: borrar la compra después de la primera cuota devuelve los 40.000 a la cuenta."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    padre = _compra(sdb, u, b, _categoria(sdb), HOY)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    transaccion_service.eliminar_transaccion(sdb, u.id, padre.id)
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("500000.00")


def test_cst7_resumen_del_grupo_dice_la_cuenta(sdb, monkeypatch):
    """CST.7: GET /grupos-cuotas trae sin_tarjeta y la cuenta; con tarjeta, sin_tarjeta False."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    _compra(sdb, u, b, _categoria(sdb), HOY)
    resumenes = router_grupos._obtener_resumenes_grupos(sdb, u.id)
    assert len(resumenes) == 1
    assert resumenes[0]["sin_tarjeta"] is True
    assert resumenes[0]["billetera_nombre"] == b.nombre_visible
    assert resumenes[0]["tarjeta_nombre"] is None


def _tarjeta(db, u, b) -> TarjetaCredito:
    t = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=b.id, nombre="Visa Galicia 1506", red=RedTarjeta.VISA,
        dia_cierre=25, dia_vencimiento=5, limite_credito=Decimal("1000000"),
        moneda=Moneda.ARS, estado=EstadoTarjeta.ACTIVA,
    )
    db.add(t)
    db.commit()
    return t


def test_cst8_con_tarjeta_sigue_igual(sdb, monkeypatch):
    """CST.8: con tarjeta las cuotas siguen pendientes de verificación y no mueven el saldo."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u, nombre="Galicia")
    t = _tarjeta(sdb, u, b)
    cat = _categoria(sdb)
    data = TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=Decimal("90000"), moneda=Moneda.ARS, fecha=HOY,
        descripcion="Tele", metodo_pago=MetodoPago.CREDITO, billetera_id=b.id, tarjeta_id=t.id,
        categoria_id=cat.id, origen=OrigenTransaccion.MANUAL, es_padre_cuotas=True,
        info_cuotas=InfoCuotas(cantidad_cuotas=3, monto_total=Decimal("90000")),
    )
    padre = transaccion_service.crear_transaccion(sdb, u.id, data)
    cuotas = _cuotas(sdb, padre)
    assert all(c.transaccion.estado_verificacion == EstadoVerificacionTransaccion.PENDIENTE for c in cuotas)
    assert router_grupos._obtener_resumenes_grupos(sdb, u.id)[0]["sin_tarjeta"] is False
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("500000.00")


def test_cst9_cancelar_no_borra_cuotas_anotadas(sdb, monkeypatch):
    """CST.9: «no» por WhatsApp borra lo pendiente de una propuesta, nunca las cuotas de una compra."""
    _fijar_hoy(monkeypatch, HOY)
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda *a, **k: None)
    u = _usuario(sdb)
    b = _cuenta(sdb, u, nombre="Galicia")
    t = _tarjeta(sdb, u, b)
    cat = _categoria(sdb)
    data = TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=Decimal("90000"), moneda=Moneda.ARS, fecha=HOY,
        descripcion="Tele", metodo_pago=MetodoPago.CREDITO, billetera_id=b.id, tarjeta_id=t.id,
        categoria_id=cat.id, origen=OrigenTransaccion.IA_WPP, es_padre_cuotas=True,
        info_cuotas=InfoCuotas(cantidad_cuotas=3, monto_total=Decimal("90000")),
    )
    padre = transaccion_service.crear_transaccion(sdb, u.id, data)
    suelta = Transaccion(
        usuario_id=u.id, tipo=TipoTransaccion.EGRESO, monto=Decimal("100"), moneda=Moneda.ARS,
        fecha=HOY, descripcion="x", metodo_pago=MetodoPago.DEBITO, billetera_id=b.id,
        categoria_id=cat.id, origen=OrigenTransaccion.IA_WPP,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
    )
    sdb.add(suelta)
    sdb.commit()
    assert handlers_confirmaciones.manejar_cancelacion("no", u, sdb, u.telefono) is True
    assert len(_cuotas(sdb, padre)) == 3
    assert all(c.transaccion is not None for c in _cuotas(sdb, padre))
    assert sdb.get(Transaccion, suelta.id) is None


# -----------------------------------------------------------------------------
# WhatsApp
# -----------------------------------------------------------------------------

def test_ws1_cuando_es_sin_tarjeta():
    """WS.1: lo dice el mensaje, o habla de cuotas sin tarjetas cargadas y sin nombrar una tarjeta."""
    n = normalizar_texto
    t = [object()]
    assert wpp.corresponde(n("compré zapatillas de 160k con Mercado Crédito en 4 cuotas de 40k"), t, "egreso")
    assert wpp.corresponde(n("compré una silla en 3 cuotas sin tarjeta"), t, "egreso")
    assert wpp.corresponde(n("compré una tele en 6 cuotas"), [], "egreso")
    assert not wpp.corresponde(n("compré una tele en 6 cuotas"), t, "egreso")
    assert not wpp.corresponde(n("gasté 5000 con la tarjeta"), [], "egreso")
    assert not wpp.corresponde(n("compré una tele en 6 cuotas con la visa"), [], "egreso")
    assert not wpp.corresponde(n("me pagaron en 3 cuotas"), [], "ingreso")
    assert not wpp.corresponde(n("gasté 5000 en el kiosco"), [], "egreso")


def _ctx(db, u, texto: str, entidades: dict) -> ContextoMensaje:
    return ContextoMensaje(
        datos_mensaje={}, msg={}, wamid="w1", from_number=u.telefono, msg_type="text",
        t_inicio=0.0, usuario=u, db=db, mensaje_texto=texto,
        resultado_ia={"intent": "registrar_transaccion", "entidades": entidades, "confianza": 0.9},
        confianza_ia_raw=0.9,
    )


def _ids_menu(cuentas) -> list[str]:
    return [str(c.id) for c in cuentas]


def test_ws2_mercado_credito_sale_de_mercado_pago(sdb, monkeypatch):
    """WS.2: Mercado Crédito elige sola la cuenta de Mercado Pago y propone las 4 cuotas."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    _cuenta(sdb, u, nombre="Galicia")
    mp = _cuenta(sdb, u, nombre="Mercado Pago", entidad_id="mercadopago")
    _categoria(sdb)
    ent = {"monto": 160000, "tipo": "egreso", "categoria": "Indumentaria", "tarjeta": "Mercado Crédito"}
    ctx = _ctx(sdb, u, "compré zapatillas de 160k con Mercado Crédito en 4 cuotas de 40k", ent)
    wpp.resolver(ctx, ent)
    res = ctx.resultado_ia
    assert res["intent"] == "registrar_transaccion" and res["slot_filling"] is False
    assert res["respuesta_usuario"] == (
        "4 cuotas de $40.000 en Indumentaria desde Mercado Pago ($160.000).\n"
        "Sin tarjeta: la primera sale sola el 10/01. ¿Las anoto?"
    )
    assert ent["cuenta_cuotas_id"] == str(mp.id) and ent["tipo_flujo"] == wpp.TIPO_FLUJO
    assert "tarjeta" not in ent and ctx.es_credito is False


def test_ws3_pregunta_la_cuenta_y_registra(sdb, monkeypatch):
    """WS.3: sin Mercado Pago pregunta de qué cuenta salen; con «2» propone; al confirmar anota."""
    _fijar_hoy(monkeypatch, HOY)
    enviados: list[str] = []
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda _n, t, *a, **k: enviados.append(t))
    u = _usuario(sdb)
    gal = _cuenta(sdb, u, nombre="Galicia")
    bru = _cuenta(sdb, u, nombre="Brubank")
    _categoria(sdb)
    ent = {"monto": 90000, "tipo": "egreso", "categoria": "Indumentaria"}
    ctx = _ctx(sdb, u, "compré una campera de 90k en 3 cuotas sin tarjeta", ent)
    wpp.resolver(ctx, ent)
    res = ctx.resultado_ia
    assert res["slot_filling"] is True and ent["datos_faltantes"] == ["cuenta_cuotas"]
    assert res["respuesta_usuario"] == "¿De qué cuenta salen las cuotas?\n1. Brubank\n2. Galicia"
    assert ent["opciones_menu_ids"] == _ids_menu([bru, gal])
    conv = ConversacionWpp(
        usuario_id=u.id, wamid="w1", mensaje_usuario=ctx.mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot=res["respuesta_usuario"], intent_detectado="slot_filling", entidades=ent,
        confianza=Decimal("0.900"), slot_filling_activo=True, slot_filling_estado=ent,
    )
    sdb.add(conv)
    sdb.commit()
    assert wpp.manejar_respuesta("2", u, sdb, u.telefono, wamid="w2", conv_activa=conv) is True
    assert enviados[-1] == (
        "3 cuotas de $30.000 en Indumentaria desde Galicia ($90.000).\n"
        "Sin tarjeta: la primera sale sola el 10/01. ¿Las anoto?"
    )
    prop = sdb.execute(
        select(ConversacionWpp).where(ConversacionWpp.wamid == "w2")
    ).scalar_one()
    assert prop.intent_detectado == "registrar_transaccion" and prop.slot_filling_activo is False
    assert _es_registro_directo(prop) is False
    tx, msg, ya = _confirmar_propuesta_transaccion(u, sdb, propuesta_id=prop.id)
    assert ya is False
    assert msg == (
        "Listo, anoté 3 cuotas de $30.000 en Indumentaria desde Galicia.\n"
        "Sin tarjeta: cada cuota sale sola de esa cuenta; la primera, el 10/01."
    )
    assert tx.es_padre_cuotas and tx.billetera_id == gal.id and tx.origen == OrigenTransaccion.IA_WPP
    assert prop.accion_ejecutada == str(tx.id)
    assert [c.monto_proyectado for c in _cuotas(sdb, tx)] == [Decimal("30000.00")] * 3


def test_ws4_total_o_cuota(sdb, monkeypatch):
    """WS.4: «6 cuotas, 100k» pregunta si es el total; «cada cuota» propone 6 cuotas de 100.000."""
    _fijar_hoy(monkeypatch, HOY)
    enviados: list[str] = []
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda _n, t, *a, **k: enviados.append(t))
    u = _usuario(sdb)
    _cuenta(sdb, u, nombre="Mercado Pago", entidad_id="mercadopago")
    _categoria(sdb, "Electrodomésticos")
    ent = {"monto": 100000, "tipo": "egreso", "categoria": "Electrodomésticos"}
    ctx = _ctx(sdb, u, "compré una heladera con mercado credito, 6 cuotas, 100k", ent)
    wpp.resolver(ctx, ent)
    assert ctx.resultado_ia["respuesta_usuario"] == "¿Los $100.000 son el total o cada cuota?"
    conv = ConversacionWpp(
        usuario_id=u.id, wamid="w1", mensaje_usuario=ctx.mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="x", intent_detectado="slot_filling", entidades=ent, confianza=Decimal("0.900"),
        slot_filling_activo=True, slot_filling_estado=ent,
    )
    sdb.add(conv)
    sdb.commit()
    assert wpp.manejar_respuesta("ni idea", u, sdb, u.telefono, conv_activa=conv) is True
    assert enviados[-1] == "Decime si es el total o cada cuota."
    assert wpp.manejar_respuesta("cada cuota", u, sdb, u.telefono, wamid="w3", conv_activa=conv) is True
    assert enviados[-1] == (
        "6 cuotas de $100.000 en Electrodomésticos desde Mercado Pago ($600.000).\n"
        "Sin tarjeta: la primera sale sola el 10/01. ¿Las anoto?"
    )


def test_ws5_no_toca_otras_conversaciones(sdb):
    """WS.5: con una pregunta de otro flujo, manejar_respuesta no hace nada."""
    u = _usuario(sdb)
    conv = ConversacionWpp(
        usuario_id=u.id, wamid="w1", mensaje_usuario="x", tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="x", intent_detectado="slot_filling", entidades={}, confianza=Decimal("0.900"),
        slot_filling_activo=True, slot_filling_estado={"datos_faltantes": ["tarjeta"]},
    )
    sdb.add(conv)
    sdb.commit()
    assert wpp.manejar_respuesta("1", u, sdb, u.telefono, conv_activa=conv) is False
    assert wpp.manejar_respuesta("1", u, sdb, u.telefono, conv_activa=None) is False


def test_ws6_en_un_pago(sdb, monkeypatch):
    """WS.6: Mercado Crédito en 1 cuota: propuesta y confirmación en un pago."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    _cuenta(sdb, u, nombre="Mercado Pago", entidad_id="mercadopago")
    _categoria(sdb)
    ent = {"monto": 50000, "tipo": "egreso", "categoria": "Indumentaria"}
    ctx = _ctx(sdb, u, "compré un buzo de 50000 con mercado credito en 1 cuota", ent)
    wpp.resolver(ctx, ent)
    assert ctx.resultado_ia["respuesta_usuario"] == (
        "$50.000 en Indumentaria desde Mercado Pago, en un pago.\n"
        "Sin tarjeta: sale solo el 10/01. ¿Lo anoto?"
    )
    conv = ConversacionWpp(
        usuario_id=u.id, wamid="w1", mensaje_usuario=ctx.mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="x", intent_detectado="registrar_transaccion", entidades=dict(ent),
        confianza=Decimal("1.000"), slot_filling_activo=False,
    )
    sdb.add(conv)
    sdb.commit()
    assert _es_registro_directo(conv) is False
    _, msg = wpp.registrar(u, ent, sdb)
    assert msg == (
        "Listo, anoté $50.000 en Indumentaria desde Mercado Pago, en un pago.\n"
        "Sin tarjeta: sale solo de esa cuenta el 10/01."
    )


def test_ws7_textos_cumplen_las_reglas():
    """WS.7: los textos nuevos cumplen REGLAS_TEXTOS_WHATSAPP.md (familia D5b)."""
    v = date(2027, 1, 10)
    textos = [
        wpp.texto_propuesta("Electrodomésticos", "Mercado Pago Pesos", 12, Decimal("99999.99"),
                            Decimal("1199999.88"), Moneda.ARS, v),
        wpp.texto_propuesta("Indumentaria", "Mercado Pago", 1, Decimal("50000"), Decimal("50000"), Moneda.ARS, v),
        wpp.texto_anotado("Electrodomésticos", "Mercado Pago Pesos", 12, Decimal("99999.99"),
                          Decimal("1199999.88"), Moneda.ARS, v),
        wpp.texto_anotado("Indumentaria", "Mercado Pago", 1, Decimal("50000"), Decimal("50000"), Moneda.ARS, v),
        wpp.PREGUNTA_CUENTA,
        "No tenés cuentas para pagar las cuotas. Creala en miargentum.com",
        "Decime cuánto salió y en cuántas cuotas.",
    ]
    for t in textos:
        assert problemas_texto_wpp(t) == [], t


def test_ws8_resolucion_completa_por_whatsapp(sdb, monkeypatch):
    """WS.8: la etapa de resolución manda la compra con Mercado Crédito al flujo sin tarjeta."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u, nombre="Galicia")
    _tarjeta(sdb, u, b)
    mp = _cuenta(sdb, u, nombre="Mercado Pago", entidad_id="mercadopago")
    _categoria(sdb)
    ent = {"monto": 160000, "tipo": "egreso", "categoria": "Indumentaria", "tarjeta": "Mercado Crédito"}
    ctx = _ctx(sdb, u, "compré zapatillas de 160k con Mercado Crédito en 4 cuotas de 40k", ent)
    procesar_resolucion_billetera_y_propuestas(ctx)
    ent = ctx.resultado_ia["entidades"]
    assert ent["cuotas_sin_tarjeta"] is True and ent["cuenta_cuotas_id"] == str(mp.id)
    assert ctx.resultado_ia["respuesta_usuario"].startswith("4 cuotas de $40.000 en Indumentaria desde Mercado Pago")


def test_ws9_la_pregunta_se_contesta_antes_que_el_menu_de_cuentas():
    """WS.9: en etapa_handlers, las preguntas de cuotas sin tarjeta van antes del menú de cuentas."""
    from pathlib import Path
    fuente = (Path(__file__).resolve().parents[1] / "app/routers/whatsapp/etapa_handlers.py").read_text(
        encoding="utf-8"
    )
    i_cst = fuente.find("if cuotas_sin_tarjeta_wpp.manejar_respuesta(")
    i_menu = fuente.find("if manejar_menu_billetera(")
    assert 0 < i_cst < i_menu


def test_ws10_el_total_se_divide_en_las_cuotas(sdb, monkeypatch):
    """WS.10: «6 cuotas, 120k» y «el total» propone 6 cuotas de 20.000."""
    _fijar_hoy(monkeypatch, HOY)
    enviados: list[str] = []
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda _n, t, *a, **k: enviados.append(t))
    u = _usuario(sdb)
    _cuenta(sdb, u, nombre="Mercado Pago", entidad_id="mercadopago")
    _categoria(sdb, "Electrodomésticos")
    ent = {"monto": 120000, "tipo": "egreso", "categoria": "Electrodomésticos"}
    ctx = _ctx(sdb, u, "compré una heladera con mercado credito, 6 cuotas, 120k", ent)
    wpp.resolver(ctx, ent)
    conv = ConversacionWpp(
        usuario_id=u.id, wamid="w1", mensaje_usuario=ctx.mensaje_texto, tipo_mensaje=TipoMensajeWpp.TEXTO,
        mensaje_bot="x", intent_detectado="slot_filling", entidades=ent, confianza=Decimal("0.900"),
        slot_filling_activo=True, slot_filling_estado=ent,
    )
    sdb.add(conv)
    sdb.commit()
    assert wpp.manejar_respuesta("el total", u, sdb, u.telefono, wamid="w3", conv_activa=conv) is True
    assert enviados[-1] == (
        "6 cuotas de $20.000 en Electrodomésticos desde Mercado Pago ($120.000).\n"
        "Sin tarjeta: la primera sale sola el 10/01. ¿Las anoto?"
    )
