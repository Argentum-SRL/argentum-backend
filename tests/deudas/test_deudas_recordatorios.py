"""
7.1 T5 — Recordatorios de lo que vence (web y WhatsApp) y la lista de la pantalla Deudas.

Escenario (hoy 18/12/2026; recordatorio 2 días antes y el día): Banco Nación, $ 1.000.000 en 12
cuotas recibido el 20/11 en Galicia (tasa estimada; cuota 1 el 20/12). Adelanto de sueldo de
Santander, $ 300.000 que se descuenta el 20/12. Juan te prestó $ 50.000 y quedaron en el 20/12.
Mario te prestó $ 20.000 y quedaron en el 10/12 (atrasado). A Pedro le prestaste $ 30.000 y quedó
en devolverte hoy; a Ana, $ 8.000 para el 19/12 (ni dos días antes ni hoy: no se avisa).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.orm import sessionmaker

from app.core.reglas_texto_web import problemas_texto_web
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.routers import deudas as router_deudas
from app.routers.whatsapp import recordatorio_pagos_wpp as wpp
from app.schemas.configuracion_notificacion import ConfiguracionNotificacionBase
from app.services import notificacion_scheduler_service as nss
from app.services import recordatorios_service as rs
from app.services import resumen_tarjeta_service, whatsapp_service
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.pagos import registrar_pago
from app.services.deudas.te_deben import prestar
from app.services.textos_avisos_web import (
    texto_cuota_sin_tarjeta_vence,
    texto_recordatorio_deuda,
    texto_resumen_tarjeta_vence_hoy,
)
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 18)
D = Decimal


class _Proxy:
    """La sesión del test como si fuera una sesión nueva del job (close no la cierra)."""

    def __init__(self, s):
        self._s = s

    def close(self):
        pass

    def __getattr__(self, nombre):
        return getattr(self._s, nombre)


class _Buzon:
    """Buzón de respuesta de WhatsApp de mentira: guarda el aviso."""

    def __init__(self):
        self._aviso_texto = None
        self.al_enviar = None

    def agregar_aviso(self, texto, tipo, al_enviar=None):
        if self._aviso_texto is not None or "\n" in texto or len(texto) > 90:
            return False
        self._aviso_texto = texto
        self.al_enviar = al_enviar
        return True


def _base(db, monkeypatch, hoy=HOY, whatsapp=True, activo=True, dias=2):
    fijar_hoy(monkeypatch, hoy)
    u = crear_usuario(db)
    galicia = cuenta_libre(db, u, "Galicia")
    banco_intereses(db)
    categorias(db)
    tasa_bcra(db, "66", HOY)
    deudas = {
        "nacion": crear_prestamo(db, u, nombre="Banco Nación", monto="1000000", cuotas=12,
                                 billetera_id=galicia.id, fecha=date(2026, 11, 20), hoy=HOY),
        "santander": crear_adelanto(db, u, nombre="Santander", monto="300000", billetera_id=galicia.id,
                                    fecha=date(2026, 12, 5), fecha_cobro=date(2026, 12, 20), hoy=HOY),
        "juan": crear_deuda_persona(db, u, nombre="Juan", monto="50000", fecha=date(2026, 12, 1),
                                    fecha_acordada=date(2026, 12, 20), hoy=HOY),
        "mario": crear_deuda_persona(db, u, nombre="Mario", monto="20000", fecha=date(2026, 11, 1),
                                     fecha_acordada=date(2026, 12, 10), hoy=HOY),
        "pedro": prestar(db, u, nombre="Pedro", monto="30000", billetera_id=galicia.id,
                         fecha=date(2026, 12, 3), fecha_acordada=HOY, hoy=HOY),
        "ana": prestar(db, u, nombre="Ana", monto="8000", billetera_id=galicia.id,
                       fecha=date(2026, 12, 2), fecha_acordada=date(2026, 12, 19), hoy=HOY),
    }
    db.add(ConfiguracionNotificacion(
        id=uuid4(), usuario_id=u.id, cuota_vence_activo=activo, cuota_vence_anticipacion_dias=dias,
        cuota_vence_web=True, cuota_vence_whatsapp=whatsapp,
    ))
    db.commit()
    monkeypatch.setattr(nss, "intentar_tomar_lock_job", lambda db, nombre: True)
    monkeypatch.setattr(nss, "liberar_lock_job", lambda db, nombre: None)
    return u, galicia, deudas


def _avisos(db, usuario):
    return (
        db.query(Notificacion)
        .filter(Notificacion.usuario_id == usuario.id, Notificacion.tipo == TipoNotificacion.CUOTA_VENCE)
        .order_by(Notificacion.mensaje)
        .all()
    )


def _cuota_nacion():
    return texto_recordatorio_deuda(
        "prestamo", "debes", "Banco Nación", D("1"), "ARS", date(2026, 12, 20), HOY, 1, 12
    )


def test_r1_cuando_se_avisa():
    """R1: los días antes que elige la persona (2 si no eligió) y el mismo día."""
    assert rs.fechas_de_recordatorio(HOY, None) == (date(2026, 12, 20), HOY)
    assert rs.fechas_de_recordatorio(HOY, 1) == (date(2026, 12, 19), HOY)
    assert rs.fechas_de_recordatorio(HOY, 0) == (HOY,)
    assert ConfiguracionNotificacionBase().cuota_vence_anticipacion_dias == 2
    assert ConfiguracionNotificacion.__table__.c.cuota_vence_anticipacion_dias.default.arg == 2


def test_r2_que_deudas_se_avisan_hoy(sdb, monkeypatch):
    """R2: cuotas, adelanto, devoluciones y cobros de dentro de 2 días o de hoy; nada más."""
    u, _galicia, d = _base(sdb, monkeypatch)
    recs = rs.recordatorios_de_deudas(sdb, u.id, HOY, 2)
    vistos = sorted((r.nombre, r.sentido, r.tipo, r.fecha, r.numero_cuota, r.cuenta, r.cantidad_cuotas) for r in recs)
    assert vistos == [
        ("Banco Nación", "debes", "prestamo", date(2026, 12, 20), 1, "Galicia", 12),
        ("Juan", "debes", "persona", date(2026, 12, 20), None, None, None),
        ("Pedro", "te_deben", "persona", HOY, None, None, None),
        ("Santander", "debes", "adelanto_sueldo", date(2026, 12, 20), 1, "Galicia", 1),
    ]
    pedro = next(r for r in recs if r.nombre == "Pedro")
    assert (pedro.monto, pedro.deuda_id) == (D("30000.00"), d["pedro"].id)
    # Con 1 día antes: el 19/12 entra Ana y el 20/12 sale.
    assert sorted(r.nombre for r in rs.recordatorios_de_deudas(sdb, u.id, HOY, 1)) == ["Ana", "Pedro"]


def test_r3_textos_web(sdb, monkeypatch):
    """R3: textos cortos con monto y fecha (REGLAS_TEXTOS_WEB N20, N6 y N7 del día)."""
    h = HOY
    textos = {
        "prestamo": texto_recordatorio_deuda("prestamo", "debes", "Banco Nación", D("127579.23"), "ARS",
                                             date(2026, 12, 20), h, 1, 12, True, "Galicia"),
        "adelanto": texto_recordatorio_deuda("adelanto_sueldo", "debes", "Santander", D("310000"), "ARS",
                                             date(2026, 12, 19), h, 1, 1),
        "persona": texto_recordatorio_deuda("persona", "debes", "Juan", D("50000"), "ARS", h, h),
        "cobro": texto_recordatorio_deuda("persona", "te_deben", "Pedro", D("30000"), "USD",
                                          date(2026, 12, 19), h, cuenta="Galicia"),
        "largo": texto_recordatorio_deuda("prestamo", "debes", "X" * 80, D("1000.5"), "ARS",
                                          date(2026, 12, 20), h, 3, 12),
        "tarjeta": texto_resumen_tarjeta_vence_hoy("Visa Galicia •••• 1506", D("125000.40"), "ARS"),
        "cuota_hoy": texto_cuota_sin_tarjeta_vence(3, 6, "Heladera", h, D("45000.50"), "ARS", "Mercado Pago", h),
        "cuota_antes": texto_cuota_sin_tarjeta_vence(3, 6, "Heladera", date(2026, 12, 20), D("45000.50"), "ARS", hoy=h),
    }
    assert textos["prestamo"] == (
        "La cuota 1 de 12 de tu préstamo de Banco Nación vence el 20/12: $127.579,23 (estimado).\n"
        "Sale de Galicia."
    )
    assert textos["adelanto"] == "Tu adelanto de sueldo de Santander se descuenta mañana: $310.000."
    assert texto_recordatorio_deuda("adelanto_sueldo", "debes", "Santander", D("309845.76"), "ARS",
                                    h, h, 1, 1, True) == (
        "Tu adelanto de sueldo de Santander se descuenta hoy: $309.846 (estimado)."
    )
    assert textos["persona"] == "Quedaste en devolverle a Juan hoy: $50.000."
    assert textos["cobro"] == "Pedro quedó en devolverte mañana: US$30.000."
    assert textos["largo"].startswith("La cuota 3 de 12 de tu préstamo de XXXX")
    assert "…" in textos["largo"] and len(textos["largo"]) == 90
    assert textos["tarjeta"] == "El resumen de tu Visa Galicia •••• 1506 vence hoy: $125.000."
    assert textos["cuota_hoy"] == "La cuota 3 de 6 de Heladera sale de Mercado Pago hoy: $45.000,50."
    assert textos["cuota_antes"] == "La cuota 3 de 6 de Heladera vence el 20/12: $45.000,50."
    assert {k: problemas_texto_web(v) for k, v in textos.items() if problemas_texto_web(v)} == {}


def test_r4_job_avisa_deudas_y_cobros_dos_dias_antes_y_el_dia(sdb, monkeypatch):
    """R4: el job deja un aviso por deuda o cobro, no repite el mismo día y vuelve el día."""
    u, _galicia, d = _base(sdb, monkeypatch)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    avisos = _avisos(sdb, u)
    assert [a.mensaje.split("\n")[0] for a in avisos] == sorted([
        "Pedro quedó en devolverte hoy: $30.000.",
        "Quedaste en devolverle a Juan el 20/12: $50.000.",
        texto_recordatorio_deuda("prestamo", "debes", "Banco Nación", rs.recordatorios_de_deudas(
            sdb, u.id, HOY, 2)[1].monto, "ARS", date(2026, 12, 20), HOY, 1, 12, True).split("\n")[0],
        texto_recordatorio_deuda("adelanto_sueldo", "debes", "Santander", next(
            r for r in rs.recordatorios_de_deudas(sdb, u.id, HOY, 2) if r.nombre == "Santander"
        ).monto, "ARS", date(2026, 12, 20), HOY, 1, 1, True).split("\n")[0],
    ])
    pedro = next(a for a in avisos if a.mensaje.startswith("Pedro"))
    assert (pedro.entidad_tipo, pedro.entidad_id, pedro.deep_link) == ("deuda", d["pedro"].id, "/app/deudas")
    assert (pedro.canal_web, pedro.canal_whatsapp) == (True, True)
    assert pedro.datos_template["recordatorio"]["tipo"] == "cobro"
    assert all(problemas_texto_web(a.mensaje) == [] for a in avisos)
    # Otra vez el mismo día: nada nuevo.
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    assert len(_avisos(sdb, u)) == 4
    # El 20/12, el día: Juan otra vez (con "hoy"); Pedro y lo de antes no se repiten.
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    nuevos = [a.mensaje for a in _avisos(sdb, u) if a.mensaje.startswith("Quedaste")]
    assert sorted(nuevos) == [
        "Quedaste en devolverle a Juan el 20/12: $50.000.",
        "Quedaste en devolverle a Juan hoy: $50.000.",
    ]


def test_r5_job_respeta_perfil(sdb, monkeypatch):
    """R5: apagado no avisa; sin WhatsApp, el aviso queda solo en la web."""
    u, _g, _d = _base(sdb, monkeypatch, activo=False)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    assert _avisos(sdb, u) == []
    config = sdb.query(ConfiguracionNotificacion).filter_by(usuario_id=u.id).one()
    config.cuota_vence_activo = True
    config.cuota_vence_whatsapp = False
    sdb.commit()
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    avisos = _avisos(sdb, u)
    assert len(avisos) == 4 and all(a.canal_whatsapp is False for a in avisos)


def _tarjeta_y_cuota(db, u, galicia, venc_tarjeta, venc_cuota):
    tarjeta = TarjetaCredito(
        id=uuid4(), usuario_id=u.id, billetera_id=galicia.id, nombre="Visa Galicia",
        red=RedTarjeta.VISA, moneda=Moneda.ARS, dia_cierre=5, dia_vencimiento=15,
        estado=EstadoTarjeta.ACTIVA,
    )
    tx = Transaccion(
        id=uuid4(), usuario_id=u.id, billetera_id=galicia.id, tipo=TipoTransaccion.EGRESO,
        monto=D("270003.00"), moneda=Moneda.ARS, fecha=date(2026, 9, 15), descripcion="Heladera",
        metodo_pago=MetodoPago.TRANSFERENCIA, es_padre_cuotas=True, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    grupo = GrupoCuotas(
        id=uuid4(), usuario_id=u.id, tarjeta_id=None, transaccion_padre_id=tx.id,
        monto_total=D("270003.00"), total_financiado=D("270003.00"), moneda=Moneda.ARS,
        cantidad_cuotas=6, descripcion="Heladera",
    )
    cuota = Cuota(
        id=uuid4(), grupo_id=grupo.id, transaccion_id=tx.id, numero_cuota=3,
        monto_proyectado=D("45000.50"), fecha_vencimiento=venc_cuota, pagada=False,
    )
    db.add_all([tarjeta, tx, grupo, cuota])
    db.commit()
    resumen = type("R", (), {
        "fecha_vencimiento_proximo": venc_tarjeta,
        "fecha_cierre_proximo": date(2026, 12, 8),
        "total_actual_ars": D("125000.40"),
        "total_actual_usd": D("0"),
    })()
    return tarjeta, cuota, resumen


def test_r6_tarjeta_y_cuota_sin_tarjeta_tambien_el_dia(sdb, monkeypatch):
    """R6: el resumen y la cuota sin tarjeta se avisan también el día, con "hoy" y el monto."""
    u, galicia, _d = _base(sdb, monkeypatch)
    _t, cuota, resumen = _tarjeta_y_cuota(sdb, u, galicia, HOY, HOY)
    monkeypatch.setattr(resumen_tarjeta_service, "calcular_resumen_actual", lambda _db, _t: resumen)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    mensajes = [a.mensaje for a in _avisos(sdb, u)]
    assert "El resumen de tu Visa Galicia vence hoy: $125.000." in mensajes
    assert "La cuota 3 de 6 de Heladera sale de Galicia hoy: $45.000,50." in mensajes
    aviso_cuota = next(a for a in _avisos(sdb, u) if a.entidad_tipo == "cuota")
    assert aviso_cuota.datos_template["recordatorio"] == {
        "tipo": "cuota", "cuota_id": str(cuota.id), "nombre": "Heladera", "numero_cuota": 3,
        "monto": "45000.5", "moneda": "ARS", "fecha": "2026-12-18",
    }
    assert aviso_cuota.datos_template["cuota_progreso"] == "3/6"


def test_r7_lista_de_la_pantalla(sdb, monkeypatch):
    """R7: GET /deudas/recordatorios: lo atrasado primero, pagos y cobros, sin lo ya descontado."""
    u, _g, d = _base(sdb, monkeypatch)
    res = router_deudas.ver_recordatorios(dias=30, db=sdb, usuario=u)
    items = res["items"]
    assert [(i["tipo"], i["sentido"], i["nombre"], i["fecha"]) for i in items] == [
        ("deuda", "pagar", "Devolverle a Mario", "2026-12-10"),
        ("cobro", "cobrar", "Pedro", "2026-12-18"),
        ("cobro", "cobrar", "Ana", "2026-12-19"),
        ("deuda", "pagar", "Adelanto de sueldo de Santander", "2026-12-20"),
        ("deuda", "pagar", "Cuota 1 de Banco Nación", "2026-12-20"),
        ("deuda", "pagar", "Devolverle a Juan", "2026-12-20"),
    ]
    assert items[0]["atrasado"] is True and items[1]["atrasado"] is False
    assert items[1]["deep_link"] == "/app/deudas" and items[1]["deuda_id"] == str(d["pedro"].id)
    assert res["dias"] == 30 and res["hoy"] == HOY
    corta = router_deudas.ver_recordatorios(dias=1, db=sdb, usuario=u)["items"]
    assert [i["nombre"] for i in corta] == ["Devolverle a Mario", "Pedro", "Ana"]


def _whatsapp(sdb, monkeypatch, hoy):
    buzon = _Buzon()
    monkeypatch.setattr(whatsapp_service, "buzon_actual", lambda: buzon)
    monkeypatch.setattr(wpp, "_buscar_propuesta_pendiente", lambda *_a: None)
    monkeypatch.setattr(wpp, "_buscar_slot_filling_activo", lambda *_a: None)
    monkeypatch.setattr("app.core.database.SessionLocal", sessionmaker(bind=sdb.get_bind()))
    return buzon


def test_r8_whatsapp_una_linea_una_sola_vez(sdb, monkeypatch):
    """R8: con varios vencimientos, una línea con cuántos; mandada, no se repite."""
    u, _g, _d = _base(sdb, monkeypatch)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    buzon = _whatsapp(sdb, monkeypatch, HOY)
    assert wpp.agregar_recordatorio_pagos(sdb, u) is True
    assert buzon._aviso_texto == "Ojo: tenés 4 vencimientos hasta el 20/12: miralos en miargentum.com."
    buzon.al_enviar()
    otro = _whatsapp(sdb, monkeypatch, HOY)
    assert wpp.agregar_recordatorio_pagos(sdb, u) is False
    assert otro._aviso_texto is None


def test_r9_whatsapp_lo_ya_pagado_no_se_avisa(sdb, monkeypatch):
    """R9: lo que ya se pagó o cobró se descarta; queda uno solo: su línea."""
    u, _g, d = _base(sdb, monkeypatch)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    # Juan ya cobró lo suyo; lo del banco ya salió por WhatsApp en otro mensaje.
    registrar_pago(sdb, d["juan"], monto="50000", fecha=HOY, hoy=HOY)
    for a in _avisos(sdb, u):
        if a.entidad_id in (d["nacion"].id, d["santander"].id):
            a.enviada_whatsapp = True
    sdb.commit()
    buzon = _whatsapp(sdb, monkeypatch, HOY)
    assert wpp.agregar_recordatorio_pagos(sdb, u) is True
    assert buzon._aviso_texto == "Ojo: Pedro quedó en devolverte $30.000 hoy."
    juan = next(a for a in _avisos(sdb, u) if a.entidad_id == d["juan"].id)
    pedro = next(a for a in _avisos(sdb, u) if a.entidad_id == d["pedro"].id)
    assert (juan.enviada_whatsapp, pedro.enviada_whatsapp) == (True, False)
    buzon.al_enviar()
    sdb.expire_all()
    assert next(a for a in _avisos(sdb, u) if a.entidad_id == d["pedro"].id).enviada_whatsapp is True


def test_r10_whatsapp_mismo_vencimiento_dos_avisos(sdb, monkeypatch):
    """R10: el aviso de días antes y el del día del mismo vencimiento cuentan una vez; lo vencido no."""
    u, _g, d = _base(sdb, monkeypatch, whatsapp=True)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    # Solo queda pendiente lo de Juan (los otros ya salieron).
    for a in _avisos(sdb, u):
        if "Juan" not in a.mensaje:
            a.enviada_whatsapp = True
    sdb.commit()
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    for a in _avisos(sdb, u):
        if "Juan" not in a.mensaje:
            a.enviada_whatsapp = True
    sdb.commit()
    buzon = _whatsapp(sdb, monkeypatch, date(2026, 12, 20))
    assert wpp.agregar_recordatorio_pagos(sdb, u, hoy=date(2026, 12, 20)) is True
    assert buzon._aviso_texto == "Ojo: quedaste en devolverle $50.000 a Juan hoy."
    # Al otro día ya venció: no se avisa y queda descartado.
    buzon2 = _whatsapp(sdb, monkeypatch, date(2026, 12, 21))
    assert wpp.agregar_recordatorio_pagos(sdb, u, hoy=date(2026, 12, 21)) is False
    assert buzon2._aviso_texto is None


def test_r11_lineas_de_whatsapp():
    """R11: cada línea empieza con "Ojo:", tiene monto y fecha y no pasa de 90 caracteres."""
    base = {"monto": "45000.50", "moneda": "ARS", "fecha": "2026-12-20"}
    casos = {
        "Ojo: el 20/12 vence la cuota 3 de tu préstamo de Banco Nación: $45.000,50.":
            {**base, "tipo": "deuda", "deuda_tipo": "prestamo", "nombre": "Banco Nación", "numero_cuota": 3},
        "Ojo: el 20/12 se descuenta tu adelanto de sueldo de Galicia: $45.000.":
            {**base, "tipo": "deuda", "deuda_tipo": "adelanto_sueldo", "nombre": "Galicia", "numero_cuota": 1},
        "Ojo: quedaste en devolverle $45.000 a mi viejo mañana.":
            {**base, "fecha": "2026-12-19", "tipo": "deuda", "deuda_tipo": "persona", "nombre": "mi viejo"},
        "Ojo: Juan quedó en devolverte US$45.000 hoy.":
            {**base, "moneda": "USD", "fecha": "2026-12-18", "tipo": "cobro", "deuda_tipo": "persona", "nombre": "Juan"},
        "Ojo: hoy vence la cuota 3 de Heladera: $45.000,50.":
            {**base, "fecha": "2026-12-18", "tipo": "cuota", "nombre": "Heladera", "numero_cuota": 3},
        "Ojo: el 20/12 vence el resumen de Visa Galicia •••• 1506: $45.000.":
            {**base, "tipo": "resumen_tarjeta", "nombre": "Visa Galicia •••• 1506"},
    }
    for esperado, datos in casos.items():
        assert wpp.linea_recordatorio(datos, HOY) == esperado
        assert problemas_texto_wpp(esperado) == []
    largo = wpp.linea_recordatorio(
        {**base, "tipo": "deuda", "deuda_tipo": "prestamo", "nombre": "Z" * 90, "numero_cuota": 12}, HOY
    )
    assert len(largo) == 90 and "…" in largo
    assert wpp.linea_varios(2, HOY, HOY) == "Ojo: tenés 2 vencimientos hoy: miralos en miargentum.com."
    assert wpp.linea_varios(3, date(2026, 12, 19), HOY) == (
        "Ojo: tenés 3 vencimientos hasta mañana: miralos en miargentum.com."
    )


def test_r12_whatsapp_apagado_o_con_otro_aviso(sdb, monkeypatch):
    """R12: con los recordatorios apagados en Perfil o con otro aviso ya puesto, no suma nada."""
    u, _g, _d = _base(sdb, monkeypatch)
    nss._job_notificaciones_cuotas(lambda: _Proxy(sdb))
    buzon = _whatsapp(sdb, monkeypatch, HOY)
    buzon._aviso_texto = "Ojo: el resumen de Visa de $1.000 venció el 10/12 y sigue sin pagar."
    assert wpp.agregar_recordatorio_pagos(sdb, u) is False
    config = sdb.query(ConfiguracionNotificacion).filter_by(usuario_id=u.id).one()
    config.cuota_vence_activo = False
    sdb.commit()
    buzon2 = _whatsapp(sdb, monkeypatch, HOY)
    assert wpp.agregar_recordatorio_pagos(sdb, u) is False
    assert buzon2._aviso_texto is None
    assert not any(a.enviada_whatsapp for a in _avisos(sdb, u))
