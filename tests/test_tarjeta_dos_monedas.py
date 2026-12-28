"""
Una tarjeta con la cuenta en pesos y consumos en dólares: pesos y dólares nunca se suman, los avisos nombran
las dos monedas y una compra en dólares se corrige igual que una en pesos.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import uuid

import pytest
from fastapi import HTTPException

from app.core.reglas_texto_web import problemas_texto_web
from app.models.categoria import Categoria
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.grupo_cuotas import GrupoCuotas
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.subcategoria import Subcategoria
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.routers.whatsapp import recordatorio_impago_wpp, recordatorio_pagos_wpp
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    cuotas_service,
    notificacion_scheduler_service,
    pago_resumen_service,
    tarjeta_service,
    transaccion_service,
    vencimiento_tarjeta_service,
    whatsapp_service,
)
from app.utils.formato import formatear_montos
from tests.reloj import fijar_hoy
from tests.test_v7_personas_cuentas import _compat, _cuenta, _usuario, db

_ = (_compat, db)  # fixtures compartidas
D = Decimal
ARS, USD = Moneda.ARS, Moneda.USD
VENCE = date(2026, 12, 21)  # el 20/12/2026 es domingo


class Persona:
    def __init__(self, db, monkeypatch, moneda=ARS):
        self.db, self.monkeypatch = db, monkeypatch
        fijar_hoy(monkeypatch, date(2026, 12, 14))
        self.u = _usuario(db, "DOS")
        self.pesos = _cuenta(db, self.u, "Galicia", ARS, D("5000000"), es_principal=True)
        self.dolares = _cuenta(db, self.u, "Dólares", USD, D("5000"))
        self.t = TarjetaCredito(
            id=uuid.uuid4(), usuario_id=self.u.id, billetera_id=(self.pesos if moneda == ARS else self.dolares).id,
            nombre="Visa", red=RedTarjeta.VISA, dia_cierre=5, dia_vencimiento=20, regla_cierre="dia_fijo",
            moneda=moneda, percepcion_moneda_extranjera=D("30"), estado=EstadoTarjeta.ACTIVA,
        )
        db.add(self.t)
        db.commit()

    def categoria(self, nombre, sub=None):
        cat = self.db.query(Categoria).filter_by(nombre=nombre).first()
        hija = self.db.query(Subcategoria).filter_by(categoria_id=cat.id, nombre=sub).first() if sub else None
        return cat, hija

    def compra(self, monto, moneda, cuotas=1, fecha=date(2026, 11, 20)):
        cat, sub = self.categoria("Alimentación", "Supermercado")
        return transaccion_service.crear_transaccion(self.db, self.u.id, TransaccionCreate(
            tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=moneda, fecha=fecha, descripcion="Compra",
            categoria_id=cat.id, subcategoria_id=sub.id, metodo_pago=MetodoPago.CREDITO,
            billetera_id=self.t.billetera_id, tarjeta_id=self.t.id, es_padre_cuotas=True,
            origen=OrigenTransaccion.MANUAL, estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, cuota_inicial=1, monto_total=D(monto)),
        ))

    def pagar(self, moneda, monto=None, **extra):
        cuenta = self.pesos if moneda == ARS or extra.get("pesificar") else self.dolares
        return pago_resumen_service.pagar_resumen_tarjeta(
            self.db, self.u.id, self.t.id, fecha_pago=VENCE, fecha_resumen=VENCE,
            monto=None if monto is None else D(monto), moneda=moneda, billetera_id=cuenta.id, **extra,
        )

    def avisos(self, tipo):
        return self.db.query(Notificacion).filter_by(usuario_id=self.u.id, tipo=tipo).order_by(
            Notificacion.created_at
        ).all()

    def vencimientos(self, hoy):
        fijar_hoy(self.monkeypatch, hoy)
        vencimiento_tarjeta_service.procesar_vencimientos_tarjetas(self.db, hoy=hoy)
        return [n.mensaje.split("\n")[0].split(": ")[1] for n in self.avisos(TipoNotificacion.RESUMEN_IMPAGO)]


@pytest.fixture
def persona(db, monkeypatch):
    return Persona(db, monkeypatch)


def _cargar(persona, montos):
    for moneda, monto in montos.items():
        if monto:
            persona.compra(monto, moneda)


MEZCLAS = pytest.mark.parametrize("pesos,dolares,texto", [
    ("50000", "200", "$50.000 y US$200"), ("50000", None, "$50.000"), (None, "200", "US$200"),
    ("1234567.89", "45.60", "$1.234.568 y US$46"),
])


# ------------------------------------------------------------------------- S1: corregir

@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize("donde", ["compra", "cuota"])
def test_corregir_una_compra_en_dolares(persona, cuotas, donde):
    compra = persona.compra("300", USD, cuotas)
    fila = compra if donde == "compra" else persona.db.query(Transaccion).filter_by(es_cuota_hija=True).first()
    cat, _sub = persona.categoria("Transporte")
    for cambios in ({"categoria_id": cat.id, "subcategoria_id": None}, {"descripcion": "Curso"},
                    {"descripcion": "Curso 2", "moneda": USD, "monto": D(fila.monto)}):
        transaccion_service.actualizar_transaccion(persona.db, persona.u.id, fila.id, TransaccionUpdate(**cambios))
    persona.db.refresh(fila)
    assert (fila.categoria_id, fila.moneda) == (cat.id, USD)
    assert "Curso 2" in fila.descripcion
    persona.db.refresh(persona.pesos)
    assert persona.pesos.saldo_actual == D("5000000")


def test_corregir_desde_el_detalle_de_cuotas(persona):
    compra = persona.compra("300", USD, 3)
    grupo = cuotas_service.actualizar_grupo(
        persona.db, persona.db.get(GrupoCuotas, compra.grupo_cuotas_id), GrupoCuotasUpdate(descripcion="Curso", monto_total_nuevo=D("330"))
    )
    assert (grupo.monto_total, grupo.moneda) == (D("330"), USD)


def test_un_gasto_comun_sigue_sin_poder_cruzar_monedas(persona):
    cat, sub = persona.categoria("Alimentación", "Supermercado")
    gasto = transaccion_service.crear_transaccion(persona.db, persona.u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D("1000"), moneda=ARS, fecha=date(2026, 12, 1), descripcion="Pan",
        categoria_id=cat.id, subcategoria_id=sub.id, metodo_pago=MetodoPago.DEBITO, billetera_id=persona.pesos.id,
        origen=OrigenTransaccion.MANUAL, estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    ))
    for cambios in ({"moneda": USD}, {"billetera_id": persona.dolares.id}):
        with pytest.raises(HTTPException) as error:
            transaccion_service.actualizar_transaccion(
                persona.db, persona.u.id, gasto.id, TransaccionUpdate(**cambios)
            )
        assert error.value.status_code == 400
        persona.db.rollback()


# ------------------------------------------------------------------------- S2: resumen sin pagar

@MEZCLAS
def test_detalle_del_resumen_no_suma_monedas(persona, pesos, dolares, texto):
    _cargar(persona, {ARS: pesos, USD: dolares})
    detalle = tarjeta_service.obtener_detalle_resumen_vencimiento(persona.db, persona.t.id, VENCE)
    assert detalle["monto_deuda_restante"] == detalle["monto_facturado"] == D(pesos or 0)
    assert detalle["por_moneda"]["USD"]["monto_deuda_restante"] == D(dolares or 0)


@MEZCLAS
def test_aviso_de_resumen_sin_pagar(persona, pesos, dolares, texto):
    _cargar(persona, {ARS: pesos, USD: dolares})
    assert persona.vencimientos(VENCE) == [f"{texto}."]
    (aviso,) = persona.avisos(TipoNotificacion.RESUMEN_IMPAGO)
    assert problemas_texto_web(aviso.mensaje) == []


@pytest.mark.parametrize("como", ["en_dolares", "con_pesos"])
def test_pagar_una_moneda_no_da_por_pagada_la_otra(persona, como):
    _cargar(persona, {ARS: "50000", USD: "200"})
    persona.vencimientos(VENCE)
    persona.pagar(ARS)
    impago = tarjeta_service.obtener_resumen_impago(persona.db, persona.t)
    assert (impago["moneda"], impago["monto"]) == ("USD", D("200"))
    assert "US$200." in impago["mensaje"] and "50.000" not in impago["mensaje"]
    assert persona.vencimientos(date(2026, 12, 24))[-1] == "US$200."

    extra = {} if como == "en_dolares" else {"pesificar": True, "cotizacion_personalizada": D("1500")}
    persona.pagar(USD, **extra)
    assert tarjeta_service.obtener_resumen_impago(persona.db, persona.t) is None
    assert len(persona.vencimientos(date(2026, 12, 28))) == 2
    detalle = tarjeta_service.obtener_detalle_resumen_vencimiento(persona.db, persona.t.id, VENCE)
    assert detalle["por_moneda"]["USD"]["monto_pagado"] == D("200")
    assert detalle["monto_pagado"] == D("50000")


def test_un_pago_en_parte_corta_los_avisos_de_esa_moneda(persona):
    """Lo de siempre: con un pago, aunque sea en parte, no se insiste más con esa moneda."""
    _cargar(persona, {ARS: "50000", USD: "200"})
    persona.pagar(ARS, "10000")
    persona.pagar(USD, "50")
    assert persona.vencimientos(VENCE) == []
    detalle = tarjeta_service.obtener_detalle_resumen_vencimiento(persona.db, persona.t.id, VENCE)
    assert detalle["monto_deuda_restante"] == D("40000")
    assert detalle["por_moneda"]["USD"]["monto_deuda_restante"] == D("150")


def test_tarjeta_en_dolares(db, monkeypatch):
    persona = Persona(db, monkeypatch, moneda=USD)
    _cargar(persona, {ARS: "50000", USD: "200"})
    assert persona.vencimientos(VENCE) == ["$50.000 y US$200."]
    impago = tarjeta_service.obtener_resumen_impago(db, persona.t)
    assert (impago["moneda"], impago["monto"]) == ("USD", D("200"))


def _ultima_linea(db, usuario, agregar):
    with whatsapp_service.buzon_de_respuesta("+5491100000000") as buzon:
        assert agregar(db, usuario) is True
        texto, buzon._aviso_texto = buzon._aviso_texto, None
    return texto


@MEZCLAS
def test_por_whatsapp_el_resumen_sin_pagar(persona, monkeypatch, pesos, dolares, texto):
    _cargar(persona, {ARS: pesos, USD: dolares})
    persona.vencimientos(VENCE)
    linea = _ultima_linea(persona.db, persona.u, recordatorio_impago_wpp.agregar_recordatorio_impago)
    assert linea.endswith(f" de {texto} venció el 21/12 y sigue sin pagar.") and len(linea) <= 90


# ------------------------------------------------------------------------- S3: cuotas futuras

def test_cuotas_futuras_por_moneda(persona):
    persona.compra("300", USD, 3)
    persona.compra("60000", ARS, 3)
    datos = tarjeta_service.calcular_presion_futura(persona.db, persona.u)
    assert [m["total"] for m in datos["meses"]] == [{"ars": 20000.0, "usd": 100.0}] * 3
    assert datos["total_comprometido"] == {"ars": 60000.0, "usd": 300.0}
    assert [(t["moneda"], t["total"]) for t in datos["meses"][0]["tarjetas"]] == [("ARS", 20000.0), ("USD", 100.0)]


# ------------------------------------------------------------------------- N1: el resumen que vence

def _job(persona, monkeypatch, hoy):
    fijar_hoy(monkeypatch, hoy)
    monkeypatch.setattr(notificacion_scheduler_service, "intentar_tomar_lock_job", lambda db, nombre: True)
    monkeypatch.setattr(notificacion_scheduler_service, "liberar_lock_job", lambda db, nombre: None)
    if persona.db.query(ConfiguracionNotificacion).filter_by(usuario_id=persona.u.id).first() is None:
        persona.db.add(ConfiguracionNotificacion(
            id=uuid.uuid4(), usuario_id=persona.u.id, cuota_vence_activo=True, cuota_vence_anticipacion_dias=2,
            cuota_vence_web=True, cuota_vence_whatsapp=True,
        ))
        persona.db.commit()

    class _SinCerrar:
        def __getattr__(self, nombre):
            return (lambda: None) if nombre == "close" else getattr(persona.db, nombre)

    notificacion_scheduler_service._job_notificaciones_cuotas(lambda: _SinCerrar())
    return persona.avisos(TipoNotificacion.CUOTA_VENCE)


@MEZCLAS
def test_aviso_del_resumen_que_vence_hoy(persona, monkeypatch, pesos, dolares, texto):
    _cargar(persona, {ARS: pesos, USD: dolares})
    (aviso,) = _job(persona, monkeypatch, VENCE)
    assert aviso.mensaje.endswith(f"vence hoy: {texto}.")
    assert problemas_texto_web(aviso.mensaje) == []
    linea = _ultima_linea(persona.db, persona.u, recordatorio_pagos_wpp.agregar_recordatorio_pagos)
    assert linea.startswith("Ojo: hoy vence el resumen de") and linea.endswith(f": {texto}.") and len(linea) <= 90


def test_aviso_antes_con_consumos_solo_en_dolares(persona, monkeypatch):
    persona.compra("40", USD)
    (aviso,) = _job(persona, monkeypatch, date(2026, 12, 19))
    assert "cierra el" in aviso.mensaje and "vence el 21/12" in aviso.mensaje


def test_sin_nada_que_pagar_no_avisa(persona, monkeypatch):
    persona.compra("40", USD)
    persona.pagar(USD)
    assert _job(persona, monkeypatch, VENCE) == []


def test_avisos_guardados_antes_del_cambio(db):
    """Los que ya estaban guardados traen un monto y una moneda, no uno por moneda."""
    linea = recordatorio_pagos_wpp.linea_recordatorio(
        {"tipo": "resumen_tarjeta", "nombre": "Visa", "monto": "50000", "moneda": "ARS", "fecha": VENCE.isoformat()},
        VENCE,
    )
    assert linea == "Ojo: hoy vence el resumen de Visa: $50.000."


def test_formatear_montos():
    assert formatear_montos({"USD": D("200"), "ARS": D("50000")}) == "$50.000 y US$200"
    assert formatear_montos({"ARS": D("0"), "USD": D("1.5")}) == "US$1,50"
    assert formatear_montos({}) == ""
