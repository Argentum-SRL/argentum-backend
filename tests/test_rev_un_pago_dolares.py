# -*- coding: utf-8 -*-
"""Revisión: '¿me lo puedo permitir?' de quien gasta todos los meses en dólares; tiene que dar igual con débito que con tarjeta."""
from tests.test_rev_un_pago_casos import *  # noqa
from tests.test_rev_un_pago_casos import _sqlite_compat, db, e, entorno, sueldo  # noqa
from app.models.cotizacion_dolar import CotizacionDolar
for _n in [n for n in globals() if n.startswith("test_")]:
    del globals()[_n]


@pytest.mark.parametrize("tarjeta", [False, True])
def test_permitirse_dolares(db, e, tarjeta):
    u, hoy = e["usuario"], date(2026, 12, 15); sueldo(db, e)
    e["usd"].saldo_inicial = e["usd"].saldo_actual = D(5000)
    d0 = date(2026, 4, 1)
    while d0 <= hoy:
        db.add(CotizacionDolar(id=uuid4(), fecha=d0, tipo="oficial", compra=D(1000), venta=D(1000), promedio=D(1000))); d0 += timedelta(days=1)
    db.flush()
    for m in range(5, 13):
        if tarjeta:
            comprar(db, e, date(2026, m - 1, 15), "300000"); comprar(db, e, date(2026, m - 1, 15), "100", desc="Steam", usd=True)
        else:
            for mon, monto, b in ((Moneda.ARS, 300000, e["billetera"]), (Moneda.USD, 100, e["usd"])):
                transaccion_service.crear_transaccion(db, u.id, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=D(monto), moneda=mon, fecha=date(2026, m, 10),
                    descripcion="x", categoria_id=e["cat_alim"].id, metodo_pago=MetodoPago.DEBITO, billetera_id=b.id))
    if tarjeta:
        comprar(db, e, date(2026, 12, 12), "300000"); comprar(db, e, date(2026, 12, 12), "100", desc="Steam", usd=True)
    db.flush()
    for c in db.execute(select(Cuota)).scalars():
        c.pagada = c.fecha_vencimiento <= hoy
    db.commit()
    d = recolectar(db, u, hoy=hoy)
    print("tarjeta" if tarjeta else "debito", d.margenes[:3], "usa", d.usa_dolares, "sobrante", d.sobrante, "variable", d.gasto_variable, "lib", d.liberaciones[:2])
    assert d.margenes[:3] == [D("600000.00")] * 3
