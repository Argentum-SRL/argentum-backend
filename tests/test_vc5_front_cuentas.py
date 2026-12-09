"""V5: el Inicio y los filtros de Análisis reciben los datos de cada cuenta."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.models.billetera import (
    Billetera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.usuario import Moneda
from app.services import analisis_excel_service, analisis_filtros_service
from app.utils.fecha import hoy_argentina
from tests.test_vc3a_cuentas_api import (  # noqa: F401  (db_sqlite es fixture)
    _cliente_con_usuario,
    _crear_usuario,
    db_sqlite,
)


def _armar(db):
    """Galicia con día a día, apartado de ahorro y plazo fijo, más una cuenta suelta."""
    u = _crear_usuario(db, "v5")
    hoy = hoy_argentina()
    pesos = Billetera(
        usuario_id=u.id, nombre="Pesos", moneda=Moneda.ARS, entidad_id="galicia",
        saldo_inicial=Decimal("1000.00"), saldo_actual=Decimal("1000.00"),
    )
    db.add(pesos)
    db.flush()
    pesos.contenedor.nombre = "Galicia"
    viaje = Billetera(
        usuario_id=u.id, nombre="Viaje", moneda=Moneda.ARS, entidad_id="galicia",
        saldo_inicial=Decimal("500.00"), saldo_actual=Decimal("500.00"),
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
        contenedor_id=pesos.contenedor_id, orden_en_contenedor=1,
    )
    plazo = Billetera(
        usuario_id=u.id, nombre="Plazo fijo", moneda=Moneda.ARS, entidad_id="galicia",
        saldo_inicial=Decimal("2000.00"), saldo_actual=Decimal("2000.00"),
        tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, tna=Decimal("30.00"),
        pf_monto=Decimal("2000.00"), pf_fecha_constitucion=hoy - timedelta(days=5),
        pf_fecha_vencimiento=hoy + timedelta(days=25),
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
        contenedor_id=pesos.contenedor_id, orden_en_contenedor=2,
    )
    suelta = Billetera(
        usuario_id=u.id, nombre="Ahorros casa", moneda=Moneda.USD,
        saldo_inicial=Decimal("10.00"), saldo_actual=Decimal("10.00"),
    )
    db.add_all([viaje, plazo, suelta])
    db.commit()
    return u, {"pesos": pesos, "viaje": viaje, "plazo": plazo, "suelta": suelta}


def test_v5_inicio_trae_los_datos_de_cada_cuenta(db_sqlite):
    u, c = _armar(db_sqlite)
    cliente = _cliente_con_usuario(db_sqlite, u)
    try:
        resp = cliente.get("/dashboard/resumen-completo")
    finally:
        cliente.app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    items = {b["id"]: b for b in resp.json()["billeteras"]}

    pesos = items[str(c["pesos"].id)]
    assert pesos["nombre"] == "Pesos"
    assert pesos["nombre_visible"] == "Galicia · Pesos"
    assert pesos["entidad_efectiva"] == "galicia"
    assert pesos["contenedor_id"] == str(c["pesos"].contenedor_id)
    assert pesos["tipo_cuenta"] == "dia_a_dia"
    assert pesos["proposito_apartado"] is None
    assert pesos["pf_monto"] is None
    assert pesos["pf_fecha_vencimiento"] is None

    viaje = items[str(c["viaje"].id)]
    assert viaje["tipo_cuenta"] == "apartado"
    assert viaje["proposito_apartado"] == "ahorro"

    plazo = items[str(c["plazo"].id)]
    assert plazo["tipo_cuenta"] == "inversion"
    assert plazo["pf_monto"] == 2000.0
    assert plazo["pf_fecha_vencimiento"] == c["plazo"].pf_fecha_vencimiento.isoformat()

    assert items[str(c["suelta"].id)]["nombre_visible"] == "Ahorros casa"


def test_v5_filtros_de_analisis_usan_el_nombre_visible(db_sqlite):
    u, c = _armar(db_sqlite)
    datos = analisis_filtros_service.obtener_filtros_disponibles(db_sqlite, u.id)
    nombres = {b["id"]: b["nombre"] for b in datos["billeteras"]}
    assert nombres[str(c["pesos"].id)] == "Galicia · Pesos"
    assert nombres[str(c["viaje"].id)] == "Galicia · Viaje"
    assert nombres[str(c["suelta"].id)] == "Ahorros casa"
    assert str(c["plazo"].id) not in nombres


def test_v5_excel_de_analisis_nombra_la_cuenta(db_sqlite):
    u, c = _armar(db_sqlite)
    linea = analisis_excel_service._armar_linea_filtros(
        db_sqlite, u.id, "solo_ars", [], c["viaje"].id, None, None
    )
    assert "Billetera Galicia · Viaje." in linea
