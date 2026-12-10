# -*- coding: utf-8 -*-
"""
Pruebas del paso VB del bloque de varias cuentas: un solo "Apartado" (D-AP, 09/12/2026).

Nadie elige "¿Para qué es?". La app lo deduce:
  - unido a una meta -> para ahorrar;
  - si en los últimos 2 meses salieron gastos de ese apartado -> para gastos del mes;
  - si no -> para ahorrar.
Se vuelve a deducir al guardar un movimiento o unir/separar una meta, y todos los días
con el job de las 00:05. La web y WhatsApp ya no preguntan para qué es.

Escenario de V4a: Galicia (Pesos, Dólares, Ahorro apartado y un plazo fijo), Mercado Pago
(Disponible y la reserva Vacaciones) y Santander. Hoy fijo: 19/11/2026.
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.meta import EstadoMeta, Meta
from app.models.meta_cuenta import MetaCuenta
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    apartado_proposito_service,
    contenedores_service,
    metas_cuentas_service,
    transferencia_service,
)
from app.services.definiciones_service import (
    es_apartado,
    es_apartado_de_ahorro,
    es_plata_para_gastar,
)
from app.services.saldo_programado_service import (
    _job_aplicar_movimientos_con_fecha_llegada,
)
from app.services.wpp_interactivos import armar_interactivo
from tests.test_cuenta_inventada_m2d3 import _entorno_seguro, _enviar, db_fixture
from tests.test_vc4a_wpp_cuentas import TEL, _escenario, _ia
from tests.wpp_familias_helpers import instalar_enviados

# Fixtures de las pruebas de cuenta inventada: base SQLite y entorno sin internet
_FIXTURES = (_entorno_seguro, db_fixture)

HOY = date(2026, 11, 19)
NADA = {
    "intent": "desconocido",
    "entidades": {},
    "confianza": 1.0,
    "respuesta_usuario": "No te entendí.",
}
GASTOS = PropositoApartado.GASTOS_MES
AHORRO = PropositoApartado.AHORRO


def _cuenta(db: Session, cuenta: Billetera) -> Billetera:
    """La cuenta recién leída de la base."""
    db.expire_all()
    return db.get(Billetera, cuenta.id)


def _gasto(db: Session, cuenta: Billetera, fecha: date, monto: str = "5000") -> Transaccion:
    """Gasto confirmado que sale de esa cuenta (sin pasar por el saldo)."""
    tx = Transaccion(
        id=uuid.uuid4(),
        usuario_id=cuenta.usuario_id,
        billetera_id=cuenta.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal(monto),
        moneda=Moneda.ARS,
        fecha=fecha,
        descripcion="Súper",
        metodo_pago=MetodoPago.DEBITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
    )
    db.add(tx)
    db.commit()
    return tx


def _meta(db: Session, esc: dict, nombre: str = "Viaje") -> Meta:
    """Meta activa en pesos sin aportes."""
    m = Meta(
        usuario_id=esc["usuario"].id,
        nombre=nombre,
        monto_objetivo=Decimal("1000000"),
        moneda=Moneda.ARS,
        monto_actual=Decimal("0"),
        estado=EstadoMeta.ACTIVA,
    )
    db.add(m)
    db.commit()
    return m


@pytest.fixture
def cliente(db):
    """TestClient con la base de la prueba y el usuario del escenario."""
    estado = {}

    def _usuario():
        return estado["usuario"]

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = _usuario
    try:
        yield TestClient(app), estado
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# VR: la regla D-AP
# ---------------------------------------------------------------------------


def test_vr1_gasto_reciente_lo_pasa_a_gastos_y_borrarlo_lo_vuelve_a_ahorro(db):
    """VR1: un gasto de hace 10 días lo vuelve de gastos del mes; sin el gasto, ahorro."""
    esc = _escenario(db)
    ahorro = esc["ahorro"]
    assert _cuenta(db, ahorro).proposito_apartado == AHORRO
    tx = _gasto(db, ahorro, HOY - timedelta(days=10))
    c = _cuenta(db, ahorro)
    assert c.proposito_apartado == GASTOS
    assert es_plata_para_gastar(c) is True and es_apartado_de_ahorro(c) is False
    db.delete(db.get(Transaccion, tx.id))
    db.commit()
    c = _cuenta(db, ahorro)
    assert c.proposito_apartado == AHORRO
    assert es_plata_para_gastar(c) is False and es_apartado_de_ahorro(c) is True


def test_vr2_gasto_de_hace_mas_de_2_meses_no_cuenta(db):
    """VR2: un gasto del 18/09 (más de 2 meses antes del 19/11) no lo vuelve de gastos."""
    esc = _escenario(db)
    _gasto(db, esc["ahorro"], date(2026, 9, 18))
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == AHORRO
    _gasto(db, esc["ahorro"], date(2026, 9, 19))
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == GASTOS
    assert apartado_proposito_service.desde_ventana(HOY) == date(2026, 9, 19)


def test_vr3_el_job_diario_lo_vuelve_a_ahorro_cuando_pasan_2_meses(db):
    """VR3: el job de las 00:05 deduce de nuevo; sin gastos en 2 meses vuelve a ahorro."""
    esc = _escenario(db)
    _gasto(db, esc["ahorro"], HOY - timedelta(days=3))
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == GASTOS
    mas_adelante = HOY + timedelta(days=70)
    assert apartado_proposito_service.recalcular_todos(db, hoy=mas_adelante) == 1
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == AHORRO
    assert apartado_proposito_service.recalcular_todos(db, hoy=mas_adelante) == 0


def test_vr4_el_job_de_las_00_05_recalcula(db):
    """VR4: _job_aplicar_movimientos_con_fecha_llegada arregla un propósito viejo."""
    esc = _escenario(db)
    c = db.get(Billetera, esc["vacaciones"].id)
    c.proposito_apartado = GASTOS
    db.commit()
    assert _job_aplicar_movimientos_con_fecha_llegada(db) == 0
    assert _cuenta(db, esc["vacaciones"]).proposito_apartado == AHORRO


def test_vr5_unido_a_una_meta_siempre_es_ahorro(db):
    """VR5: con gastos y unido a una meta es ahorro; al separarlo vuelve a gastos."""
    esc = _escenario(db)
    _gasto(db, esc["vacaciones"], HOY - timedelta(days=2))
    assert _cuenta(db, esc["vacaciones"]).proposito_apartado == GASTOS
    meta = _meta(db, esc)
    metas_cuentas_service.unir_cuenta(
        db, esc["usuario"].id, meta.id, esc["vacaciones"].id, plata_ya_en_cuenta=None
    )
    assert _cuenta(db, esc["vacaciones"]).proposito_apartado == AHORRO
    metas_cuentas_service.separar_cuenta(db, esc["usuario"].id, meta.id, esc["vacaciones"].id)
    assert _cuenta(db, esc["vacaciones"]).proposito_apartado == GASTOS


def test_vr6_pases_y_su_comision_no_son_gastos_del_apartado(db):
    """VR6: un pase desde el apartado (con comisión) no lo vuelve de gastos del mes."""
    esc = _escenario(db)
    transferencia_service.crear_transferencia(
        db,
        esc["usuario"].id,
        TransferenciaInternaCreate(
            billetera_origen_id=esc["ahorro"].id,
            billetera_destino_id=esc["pesos"].id,
            monto=Decimal("10000"),
            moneda=Moneda.ARS,
            monto_comision=Decimal("50"),
            moneda_comision=Moneda.ARS,
            fecha=HOY,
        ),
    )
    db.commit()
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == AHORRO


def test_vr7_solo_los_apartados_tienen_proposito(db):
    """VR7: recalcular no toca cuentas de día a día ni de inversión."""
    esc = _escenario(db)
    _gasto(db, esc["pesos"], HOY)
    assert _cuenta(db, esc["pesos"]).proposito_apartado is None
    assert apartado_proposito_service.recalcular(db, _cuenta(db, esc["pf"])) is False
    assert es_apartado(_cuenta(db, esc["ahorro"])) is True
    assert es_apartado(_cuenta(db, esc["pesos"])) is False


# ---------------------------------------------------------------------------
# VW: la web ya no pregunta para qué es
# ---------------------------------------------------------------------------


def test_vw1_alta_web_de_apartado_sin_proposito_es_para_ahorrar(db, cliente):
    """VW1: crear un apartado sin decir para qué es anda; si lo mandan, se ignora."""
    esc = _escenario(db)
    client, estado = cliente
    estado["usuario"] = esc["usuario"]
    cont = _cuenta(db, esc["pesos"]).contenedor_id
    r = client.post(
        "/billeteras",
        json={
            "nombre": "Super",
            "moneda": "ARS",
            "saldo_inicial": "1000",
            "contenedor_id": str(cont),
            "tipo_cuenta": "apartado",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["proposito_apartado"] == "ahorro"
    r = client.post(
        "/billeteras",
        json={
            "nombre": "Super 2",
            "moneda": "ARS",
            "saldo_inicial": "1000",
            "contenedor_id": str(cont),
            "tipo_cuenta": "apartado",
            "proposito_apartado": "gastos_mes",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["proposito_apartado"] == "ahorro"


def test_vw2_editar_tipo_deduce_el_proposito(db, cliente):
    """VW2: Santander con gastos pasa a apartado de gastos; a día a día queda sin propósito."""
    esc = _escenario(db)
    client, estado = cliente
    estado["usuario"] = esc["usuario"]
    _gasto(db, esc["santander"], HOY - timedelta(days=5))
    r = client.patch(f"/billeteras/{esc['santander'].id}", json={"tipo_cuenta": "apartado"})
    assert r.status_code == 200, r.text
    assert r.json()["proposito_apartado"] == "gastos_mes"
    r = client.patch(
        f"/billeteras/{esc['santander'].id}",
        json={"tipo_cuenta": "apartado", "proposito_apartado": "ahorro"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["proposito_apartado"] == "gastos_mes"
    r = client.patch(f"/billeteras/{esc['santander'].id}", json={"tipo_cuenta": "dia_a_dia"})
    assert r.status_code == 200, r.text
    assert r.json()["proposito_apartado"] is None


def test_vw3_cualquier_apartado_se_puede_unir_a_una_meta(db, cliente):
    """VW3: un apartado de gastos se puede unir a una meta y pasa a ser de ahorro."""
    esc = _escenario(db)
    client, estado = cliente
    estado["usuario"] = esc["usuario"]
    _gasto(db, esc["ahorro"], HOY - timedelta(days=1))
    meta = _meta(db, esc)
    elegibles = metas_cuentas_service.cuentas_para_unir(db, esc["usuario"].id, meta.id)
    assert esc["ahorro"].id in {c.billetera_id for c in elegibles.cuentas}
    assert esc["pesos"].id not in {c.billetera_id for c in elegibles.cuentas}
    metas_cuentas_service.unir_cuenta(
        db, esc["usuario"].id, meta.id, esc["ahorro"].id, plata_ya_en_cuenta=None
    )
    assert _cuenta(db, esc["ahorro"]).proposito_apartado == AHORRO
    assert db.execute(select(MetaCuenta)).scalars().first().billetera_id == esc["ahorro"].id
    with pytest.raises(Exception) as exc:
        metas_cuentas_service.unir_cuenta(
            db, esc["usuario"].id, meta.id, esc["pesos"].id, plata_ya_en_cuenta=None
        )
    assert exc.value.detail == "Solo se puede unir un apartado o una cuenta de inversión."


def test_vw4_efectivo_solo_dia_a_dia():
    """VW4: la única regla de tipo que queda: el efectivo es solo de día a día."""
    contenedores_service.validar_tipo_cuenta(TipoCuenta.DIA_A_DIA, True)
    contenedores_service.validar_tipo_cuenta(TipoCuenta.APARTADO, False)
    with pytest.raises(Exception) as exc:
        contenedores_service.validar_tipo_cuenta(TipoCuenta.APARTADO, True)
    assert exc.value.detail == "El efectivo solo puede ser una cuenta del día a día."
    assert not hasattr(contenedores_service, "validar_tipo_y_proposito")


# ---------------------------------------------------------------------------
# VP: WhatsApp pregunta Sí o No (10A), sin "¿Para qué es?"
# ---------------------------------------------------------------------------


def test_vp1_reserva_por_whatsapp_con_si(db, monkeypatch):
    """VP1: '¿Creo el apartado...?' y con Sí lo crea para ahorrar."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "abrí una reserva para viaje en mercado pago con 20000")
    assert enviados[-1] == "¿Creo el apartado Viaje en Mercado Pago con $20.000?"
    _enviar(TEL, "sí")
    assert enviados[-1] == "Listo. Creé Mercado Pago · Viaje con $20.000."
    b = db.execute(select(Billetera).where(Billetera.nombre == "Viaje")).scalars().one()
    assert b.tipo_cuenta == TipoCuenta.APARTADO and b.proposito_apartado == AHORRO
    assert b.contenedor_id == esc["disponible"].contenedor_id


def test_vp2_sin_nombre_se_llama_apartado_y_no_no_lo_crea(db, monkeypatch):
    """VP2: sin nombre se llama Apartado; 'no' no lo crea; '1' es Sí."""
    esc = _escenario(db)
    enviados = instalar_enviados(monkeypatch)
    _ia(monkeypatch, NADA)
    _enviar(TEL, "creá un apartado en galicia con 30000")
    assert enviados[-1] == "¿Creo un apartado en Galicia con $30.000?"
    _enviar(TEL, "no")
    assert enviados[-1] == "Listo, no lo creo."
    _enviar(TEL, "creá un apartado en galicia con 30000")
    _enviar(TEL, "1")
    assert enviados[-1] == "Listo. Creé Galicia · Apartado con $30.000."
    b = db.execute(select(Billetera).where(Billetera.nombre == "Apartado")).scalars().one()
    assert b.contenedor_id == esc["pesos"].contenedor_id


def test_vp3_botones_si_no():
    """VP3: la pregunta sale con los botones Sí y No."""
    bloque = armar_interactivo("¿Creo el apartado Viaje en Mercado Pago con $20.000?")
    titulos = [b["reply"]["title"] for b in bloque["action"]["buttons"]]
    assert bloque["type"] == "button" and titulos == ["Sí", "No"]
