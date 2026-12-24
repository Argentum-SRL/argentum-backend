# -*- coding: utf-8 -*-
"""Revisión: editar desde el detalle, adelantar, cancelar con reintegro."""
from tests.test_rev_un_pago_casos import *  # noqa
from tests.test_rev_un_pago_casos import _sqlite_compat, db, e, entorno, comprar, hijas  # noqa
from app.services import calendario_tarjeta_service
for _n in [n for n in globals() if n.startswith("test_")]:
    del globals()[_n]


def foto(db, e, c, hoy):
    db.expire_all(); u = e["usuario"].id; h = hijas(db, c)[0]; q = db.execute(select(Cuota).where(Cuota.transaccion_id == h.id)).scalar_one()
    r = historial_service.listar_movimientos(db, u, hoy=hoy, limit=100)
    filas = [(m.titulo, str(m.fecha), str(m.monto), m.cuenta_como, str(getattr(m, "cuenta_el", None))) for m in list(r.items) + list(r.proximos)]
    lejos = date(2027, 12, 31)
    tot = sum((t.monto for t in db.execute(select(Transaccion).where(condicion_gasto(u, date(2026, 1, 1), lejos, hoy=lejos))).scalars()), D(0))
    return dict(compra=(str(c.fecha), c.monto), hija=(str(h.fecha), h.monto), cuota=(str(q.fecha_vencimiento), q.monto_proyectado, q.monto_real, q.pagada), total=tot, filas=filas)


@pytest.mark.parametrize("campo", ["monto_total_nuevo", "fecha_referencia", "tarjeta_id"])
@pytest.mark.parametrize("pagada", [False, True])
@pytest.mark.parametrize("reint", [False, True])
def test_editar_detalle(db, e, monkeypatch, campo, pagada, reint):
    u = e["usuario"].id; hoy = date(2026, 12, 6); fijar_hoy(monkeypatch, hoy); c = comprar(db, e, date(2026, 12, 5), "30000")
    otra = TarjetaCredito(id=uuid4(), usuario_id=u, billetera_id=e["billetera"].id, nombre="Master", red=RedTarjeta.MASTERCARD, dia_cierre=3, dia_vencimiento=15, limite_credito=D(9000000), moneda=Moneda.ARS, estado=EstadoTarjeta.ACTIVA)
    db.add(otra); db.commit()
    if reint: reintegro_service.registrar_o_actualizar_reintegro(db, u, c.id, D(5000), True, hoy)
    if pagada: pago_resumen_service.pagar_resumen_tarjeta(db, u, e["tarjeta"].id, fecha_pago=hoy, fecha_resumen=date(2027, 1, 10), billetera_id=e["billetera"].id, moneda=Moneda.ARS)
    val = {"monto_total_nuevo": D(20000), "fecha_referencia": date(2026, 11, 20), "tarjeta_id": otra.id}[campo]
    try:
        cuotas_service.actualizar_grupo(db, db.get(GrupoCuotas, c.grupo_cuotas_id), GrupoCuotasUpdate(**{campo: val})); db.commit(); ok = True
    except Exception as ex:
        print("rechaza:", getattr(ex, "detail", repr(ex))[:200]); db.rollback(); ok = False
    f = foto(db, e, c, hoy); print(campo, pagada, reint, f)
    m = D(20000) if ok and campo == "monto_total_nuevo" else D(30000)
    assert f["total"] == m - (5000 if reint else 0) and f["hija"][1] == m and f["compra"][1] == m
    if ok and campo != "monto_total_nuevo" and not pagada:
        t = otra if campo == "tarjeta_id" else e["tarjeta"]
        assert f["hija"][0] == f["cuota"][0] == str(calendario_tarjeta_service.resumen_de_compra(t, db.get(Transaccion, c.id).fecha, proximo_resumen=False)[1])


def test_adelantar(db, e, monkeypatch):
    hoy = date(2026, 12, 6); fijar_hoy(monkeypatch, hoy); c = comprar(db, e, date(2026, 12, 5), "30000")
    try: cuotas_service.adelantar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    except Exception as ex: print("rechaza", getattr(ex, "detail", ex)); db.rollback()
    f = foto(db, e, c, hoy); print(f); assert f["total"] == 30000 and f["hija"][0] == f["cuota"][0]


def test_cancelar_con_reintegro(db, e, monkeypatch):
    hoy = date(2026, 12, 6); fijar_hoy(monkeypatch, hoy); c = comprar(db, e, date(2026, 12, 5), "30000")
    reintegro_service.registrar_o_actualizar_reintegro(db, e["usuario"].id, c.id, D(5000), True, hoy)
    cuotas_service.cancelar_grupo(db, c.grupo_cuotas_id, e["usuario"].id)
    f = foto(db, e, c, hoy); print(f); assert f["total"] == 0
