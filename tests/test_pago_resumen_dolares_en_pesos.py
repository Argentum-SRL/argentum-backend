"""
Editar un pago del resumen en dólares hecho con pesos.

Regla: la deuda en dólares se mueve lo mismo que los dólares del pago; los pesos son lo que salió de la cuenta.
La web manda los dólares en monto_original y los pesos en monto.
Son pagos viejos, con la percepción en su propio movimiento: los nuevos están en test_dolares_pagados_con_pesos.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.transaccion import Transaccion
from app.schemas.transaccion import TransaccionCreate
from app.services import dolar_service, pago_resumen_editar_service, transaccion_service
from tests.test_pago_resumen_adelantado import db_fixture, setup_sqlite_compat
from tests.test_pago_resumen_editar import COMO, editar, salio
from tests.test_pagos_parciales_resumen import ARS, USD, Caso, _hoy_fijo
from tests.test_pagos_resumen_borrar import _indice_como_en_postgres

_ = (db_fixture, setup_sqlite_compat, _hoy_fijo, _indice_como_en_postgres)  # fixtures compartidas
D = Decimal


def armar(db: Session, dolares="40"):
    """Deuda de US$ 100 y un pago en pesos, a 1.000 pesos por dólar, con la percepción aparte."""
    caso = Caso(db)
    caso.compra(0, "100", USD)
    pago = caso.pagar(0, dolares, USD, pesificar=True, total_pesos=D(dolares) * 1000)
    transaccion_service.crear_transaccion(db, caso.u.id, TransaccionCreate(
        tipo=pago.tipo, monto=D(dolares) * 300, moneda=ARS, fecha=pago.fecha, descripcion="Percepción compras exterior",
        categoria_id=pago.categoria_id, subcategoria_id=pago.subcategoria_id, metodo_pago=pago.metodo_pago,
        billetera_id=pago.billetera_id, tarjeta_id=pago.tarjeta_id, pago_origen_id=pago.id))
    pago.tipo_dolar_usado = "oficial"
    db.commit()
    return caso, pago


def percepcion(caso: Caso, pago):
    caso.db.expire_all()
    return sum((D(t.monto) for t in caso.db.query(Transaccion).filter(Transaccion.pago_origen_id == pago.id)), D(0))


@COMO
@pytest.mark.parametrize("dolares, pesos", [("50", "50000"), ("100", "100000"), ("10", "10000"), ("30.55", "31000.40")])
def test_cambiar_los_dolares(db: Session, web, dolares, pesos):
    caso, pago = armar(db)
    aparte = percepcion(caso, pago)
    editar(caso, pago, web, monto=pesos, monto_original=D(dolares))
    assert caso.deuda(USD) == D("100") - D(dolares)
    assert (D(pago.monto), D(pago.monto_original), pago.moneda, pago.moneda_original) == (D(pesos), D(dolares), ARS, USD)
    assert D(pago.cotizacion_aplicada) == (D(pesos) / D(dolares)).quantize(D("0.0001"))
    assert (percepcion(caso, pago), salio(caso)) == (aparte, D(pesos) + aparte)
    assert pago.tarjeta_id == caso.t.id
    editar(caso, pago, web, monto="40000", monto_original=D("40"))
    assert (caso.deuda(USD), salio(caso)) == (D("60"), D("40000") + aparte)
    caso.borrar(pago)
    assert (caso.deuda(USD), salio(caso), salio(caso, USD)) == (D("100"), 0, 0)


def test_la_descripcion_acompana(db: Session):
    caso, pago = armar(db)
    assert "40" in pago.descripcion
    editar(caso, pago, web=True, monto="50000", monto_original=D("50"))
    assert "50" in pago.descripcion and "40" not in pago.descripcion
    editar(caso, pago, web=True, monto="60000", monto_original=D("60"), descripcion="Visa de noviembre")
    assert pago.descripcion == "Visa de noviembre"


@COMO
def test_guardar_sin_cambiar_nada(db: Session, web):
    caso, pago = armar(db)
    antes, aparte, texto = caso.foto(), percepcion(caso, pago), pago.descripcion
    editar(caso, pago, web, monto_original=D("40"))
    assert (caso.foto(), percepcion(caso, pago), pago.descripcion) == (antes, aparte, texto)


def test_no_puede_pagar_mas_dolares_de_los_que_debe(db: Session):
    """Igual que al cargarlo: en pesos no hay diferencia para elegir."""
    caso, pago = armar(db)
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        editar(caso, pago, web=True, monto="120000", monto_original=D("120"))
    assert error.value.status_code == 400
    assert "120" in error.value.detail and "100" in error.value.detail and len(error.value.detail) <= 90
    assert caso.foto() == antes and D(pago.monto_original) == 40


@pytest.mark.parametrize("dolares", ["40", "50", "10"])
def test_pasarlo_a_una_cuenta_en_dolares(db: Session, dolares):
    """Queda igual que si se hubiera pagado en dólares: sin cotización y sin la percepción."""
    caso, pago = armar(db)
    editar(caso, pago, web=True, monto=dolares, moneda=USD, billetera_id=caso.cuentas[USD].id)
    assert (pago.moneda, pago.moneda_original, pago.monto_original, pago.cotizacion_aplicada, pago.tipo_dolar_usado) == (
        USD, None, None, None, None)
    assert (percepcion(caso, pago), salio(caso, ARS), salio(caso, USD)) == (0, 0, D(dolares))
    assert caso.deuda(USD) == D("100") - D(dolares)
    editar(caso, pago, web=True, monto="70")
    assert (caso.deuda(USD), salio(caso, USD)) == (D("30"), D("70"))
    assert pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id).monto_total == D("70")
    caso.borrar(pago)
    assert (caso.deuda(USD), salio(caso, ARS), salio(caso, USD)) == (D("100"), 0, 0)


def test_pasarlo_a_dolares_por_mas_de_lo_que_debe(db: Session):
    caso, pago = armar(db)
    antes = caso.foto()
    with pytest.raises(HTTPException):
        editar(caso, pago, web=True, monto="101", moneda=USD, billetera_id=caso.cuentas[USD].id)
    assert caso.foto() == antes and percepcion(caso, pago) > 0


def test_otra_cuenta_en_pesos_no_toca_la_deuda(db: Session):
    caso, pago = armar(db)
    efectivo = Billetera(
        id=uuid4(), usuario_id=caso.u.id, nombre="Efectivo", moneda=ARS, saldo_inicial=D("500000"),
        saldo_actual=D("500000"), es_efectivo=True, es_inversion=False, fecha_saldo=date(2020, 1, 1),
    )
    db.add(efectivo)
    db.commit()
    editar(caso, pago, web=True, billetera_id=efectivo.id, monto_original=D("40"))
    assert (caso.deuda(USD), D(efectivo.saldo_actual)) == (D("60"), D("460000"))


def test_el_pago_siguiente_se_acomoda(db: Session):
    """Baja el primero: lo que falta lo toma el que sigue, como en cualquier pago."""
    caso, pago = armar(db, "100")
    caso.compra(1, "50", USD)
    otro = caso.pagar(1, "30", USD)
    editar(caso, pago, web=True, monto="80000", monto_original=D("80"))
    assert (caso.deuda(USD), D(otro.monto)) == (D("40"), D("30"))


def test_en_un_gasto_comun_los_dolares_no_cambian_aca(db: Session):
    """monto_original solo vale para un pago del resumen: en lo demás queda como hoy."""
    caso, pago = armar(db)
    aparte = db.query(Transaccion).filter(Transaccion.pago_origen_id == pago.id).one()
    editar(caso, aparte, monto_original=D("7"))
    assert aparte.monto_original is None


def test_la_sugerencia_de_un_pago_no_suma_la_percepcion(db: Session, monkeypatch):
    """La percepción del pago ya va en su propio movimiento."""
    class Cotizacion:
        venta = D("1000")

    monkeypatch.setattr(dolar_service, "obtener_cotizacion_por_fecha", lambda *a, **k: Cotizacion())
    comun = dolar_service.sugerir_pesos_para_usd(db, D("30"))
    pago = dolar_service.sugerir_pesos_para_usd(db, D("30"), con_percepcion=False)
    assert comun["monto_pesos"] > D("30000") and comun["percepcion"] > 0
    assert (pago["monto_pesos"], pago["percepcion"], pago["cotizacion_tarjeta"]) == (D("30000.00"), 0, D("1000.00"))


def test_al_cambiar_los_dolares_vale_el_cambio_de_ese_pago(db: Session, monkeypatch):
    """Pago de US$ 40 con $40.000 (a 1.000): US$ 15 son $15.000 aunque hoy el dólar esté a otro precio."""
    dias = {}

    class Cotizacion:
        def __init__(self, dia):
            dias["ultimo"], self.venta = dia, D("1450")

    monkeypatch.setattr(
        dolar_service, "obtener_cotizacion_por_fecha", lambda _db, tipo, fecha_consulta: Cotizacion(fecha_consulta)
    )
    caso, pago = armar(db)

    def sugerir(usuario=caso.u.id, **datos):
        return dolar_service.sugerir_pesos_del_movimiento(
            db, usuario, D("15"), con_percepcion=False, **{"transaccion_id": pago.id, **datos}
        )

    for fecha in (None, pago.fecha):
        igual = sugerir(fecha=fecha)
        assert (igual["monto_pesos"], igual["cotizacion"], igual["origen"]) == (D("15000.00"), D("1000.00"), "movimiento")

    # Con otro día vale el dólar de ese día, estimado; y nunca uno que todavía no existe
    otro_dia = pago.fecha - timedelta(days=3)
    movido = sugerir(fecha=otro_dia)
    assert (movido["monto_pesos"], movido["origen"], dias["ultimo"]) == (D("21750.00"), "dia", otro_dia)
    sugerir(fecha=dolar_service.hoy_argentina() + timedelta(days=9))
    assert dias["ultimo"] == dolar_service.hoy_argentina()

    # Un gasto nuevo, o el movimiento de otra persona, usan el del día
    assert sugerir(transaccion_id=None, fecha=otro_dia)["origen"] == "dia"
    assert sugerir(usuario=uuid4())["origen"] == "dia"


def test_el_cambio_del_pago_redondea_a_centavos(db: Session):
    caso, pago = armar(db)
    editar(caso, pago, web=True, monto="31000.40", monto_original=D("30.55"))
    sugerido = dolar_service.sugerir_pesos_del_movimiento(db, caso.u.id, D("10"), transaccion_id=pago.id)
    assert sugerido["monto_pesos"] == D("10147.43")
