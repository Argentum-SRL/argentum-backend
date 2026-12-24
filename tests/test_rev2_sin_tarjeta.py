# -*- coding: utf-8 -*-
"""Revisión 2: cancelar una compra en cuotas sin tarjeta que tiene un reintegro no puede mover plata (la web avisa 'Esta acción no mueve plata')."""
from tests.test_rev_un_pago_casos import *  # noqa
from tests.test_rev_un_pago_casos import _sqlite_compat, db, e, entorno  # noqa
for _n in [n for n in globals() if n.startswith("test_")]:
    del globals()[_n]


def test_cancelar_sin_tarjeta_con_reintegro_no_mueve_plata(db, e, monkeypatch):
    fijar_hoy(monkeypatch, date(2026, 12, 6)); u = e["usuario"].id; b = e["billetera"]
    c = transaccion_service.crear_transaccion(db, u, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(30000), moneda=Moneda.ARS, fecha=date(2026, 12, 5), descripcion="Celu", categoria_id=e["otros"].id,
        metodo_pago=MetodoPago.DEBITO, billetera_id=b.id, es_padre_cuotas=True, info_cuotas=InfoCuotas(cantidad_cuotas=3, monto_total=D(30000))))
    reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, date(2026, 12, 6)); db.commit()
    antes = b.saldo_actual
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, u); db.expire_all()
    print("saldo antes", antes, "después", b.saldo_actual)
    assert antes == 1005000 and b.saldo_actual == antes
