# -*- coding: utf-8 -*-
"""Revisión 2: casos dudosos de las correcciones."""
from tests.test_tarjeta_un_pago_correcciones import *  # noqa
from tests.test_tarjeta_un_pago_correcciones import _sqlite_compat, db, e, entorno, _preguntar  # noqa
from app.schemas.transaccion import InfoCuotas
for _n in [n for n in globals() if n.startswith("test_")]:
    del globals()[_n]


@pytest.mark.parametrize("n", [2, 3])
def test_cancelar_sin_tarjeta_con_reintegro_no_mueve_plata(db, e, monkeypatch, n):
    """La web avisa: 'Esta acción no mueve plata ni registra un pago.'"""
    fijar_hoy(monkeypatch, date(2026, 12, 6)); u = e["usuario"].id; b = e["billetera"]
    c = transaccion_service.crear_transaccion(db, u, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=D(30000), moneda=Moneda.ARS, fecha=date(2026, 12, 5), descripcion="Celu",
        categoria_id=e["otros"].id, metodo_pago=MetodoPago.DEBITO, billetera_id=b.id, es_padre_cuotas=True, info_cuotas=InfoCuotas(cantidad_cuotas=n, monto_total=D(30000))))
    db.commit(); s0 = b.saldo_actual
    reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, date(2026, 12, 6)); db.commit(); s1 = b.saldo_actual
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, u); db.expire_all()
    print("saldo antes", s0, "con reintegro", s1, "cancelada", b.saldo_actual, "total", total(db, e, *ANIO, hoy=LEJOS))
    assert b.saldo_actual == s1


def test_wpp_textos(db, e, monkeypatch):
    fijar_hoy(monkeypatch, date(2026, 12, 5)); c = comprar(db, e, date(2026, 12, 5), "30000")
    print(_preguntar(db, e, "cuánto gasté hoy?")); print(_preguntar(db, e, "cuánto gasté este mes?")); print(_preguntar(db, e, "cuánto gasté este mes en alimentación?")); print(_preguntar(db, e, "cuánto gasté este mes en salud?"))
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, c.id, D(30000), True, date(2026, 12, 5)); print("con reintegro total:", _preguntar(db, e, "cuánto gasté hoy?"))
    comprar(db, e, date(2026, 12, 5), "9000", cuotas=3); comprar(db, e, date(2026, 12, 5), "20", usd=True); print(_preguntar(db, e, "cuánto gasté hoy?"))


def test_cancelar_cargada_desde_la_cuota_3(db, e, monkeypatch):
    """Compra en 6 cargada desde la cuota 3 (2 ya pagas afuera de la app)."""
    fijar_hoy(monkeypatch, date(2026, 12, 6)); u = e["usuario"].id
    c = transaccion_service.crear_transaccion(db, u, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=D(60000), moneda=Moneda.ARS, fecha=date(2026, 9, 5), descripcion="Tele",
        categoria_id=e["otros"].id, metodo_pago=MetodoPago.CREDITO, billetera_id=e["billetera"].id, tarjeta_id=e["tarjeta"].id, es_padre_cuotas=True, info_cuotas=InfoCuotas(cantidad_cuotas=6, cuota_inicial=3, monto_total=D(60000))))
    reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, date(2026, 12, 6)); db.commit()
    print("cuotas", [(q.numero_cuota, str(q.fecha_vencimiento), q.pagada) for q in db.execute(select(Cuota)).scalars()], "total antes", total(db, e, *ANIO, hoy=LEJOS))
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, u); db.expire_all()
    print("total después", total(db, e, *ANIO, hoy=LEJOS)); assert total(db, e, *ANIO, hoy=LEJOS) == D(15000)
