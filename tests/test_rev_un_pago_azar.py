# -*- coding: utf-8 -*-
"""Revisión: vida simulada al azar de una persona con tarjeta. Un libro aparte dice cuánto tiene que dar cada mes."""
import calendar, random
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from tests.test_tarjeta_un_pago_modulos import *  # noqa: F401,F403
from tests.test_tarjeta_un_pago_modulos import _sqlite_compat, db, e, entorno, comprar, hijas, CONFIRMADA, PENDIENTE  # noqa
from tests.reloj import fijar_hoy
from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
from app.services import analisis_excel_movimientos, analisis_comparativa_service, presupuestos_excel_datos
from app.services.exportacion_datos_service import exportar_zip
from fastapi import HTTPException


def meses(a, b):
    y, m = a.year, a.month
    while (y, m) <= (b.year, b.month):
        yield date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


class Libro:
    def __init__(self):
        self.compras, self.directos, self.reint, self.pagos = {}, {}, {}, []


def dia_en_que_cuenta(db, q):
    """
    Cuenta al vencer, o el día que su resumen terminó de pagarse entero si es antes, nunca antes de comprarla.
    Cada pago cubre primero lo más viejo de lo que tomó; lo que le faltó lo cubren los pagos siguientes, en orden.
    """
    if q.transaccion_pago_id is None:
        return q.fecha_vencimiento
    todas = db.execute(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
        GrupoCuotas.tarjeta_id == q.grupo.tarjeta_id, GrupoCuotas.moneda == q.grupo.moneda)).scalars().all()
    del_resumen = [c for c in todas if c.fecha_vencimiento == q.fecha_vencimiento]
    dias = [db.get(Transaccion, q.transaccion_pago_id).fecha]
    if db.execute(select(SaldoArrastradoTarjeta).where(SaldoArrastradoTarjeta.transaccion_origen_id == q.transaccion_pago_id)).first():
        if any(c.transaccion_pago_id is None and c.monto_proyectado > 0 for c in del_resumen):
            return q.fecha_vencimiento
        for pid in {c.transaccion_pago_id for c in del_resumen} - {None}:
            dias.append(db.get(Transaccion, pid).fecha)
            saldo = db.execute(select(SaldoArrastradoTarjeta).where(SaldoArrastradoTarjeta.transaccion_origen_id == pid)).scalar_one_or_none()
            if saldo is None:
                continue
            suyas = [c for c in todas if c.transaccion_pago_id == pid]
            cubierto = sum(c.monto_proyectado for c in suyas) - saldo.monto_inicial
            hasta_aca = sum(c.monto_proyectado for c in suyas if c.fecha_vencimiento <= q.fecha_vencimiento)
            for baja, otro in sorted(((b, db.get(Transaccion, b.transaccion_pago_id)) for b in db.execute(select(PagoSaldoArrastrado).where(
                    PagoSaldoArrastrado.saldo_arrastrado_id == saldo.id)).scalars()), key=lambda x: (x[1].fecha, x[1].fecha_creacion)):
                if cubierto >= hasta_aca:
                    break
                cubierto += baja.monto_aplicado
                dias.append(otro.fecha)
            if cubierto < hasta_aca:
                return q.fecha_vencimiento
    compra = q.grupo.transaccion_padre
    if compra.reintegro_de_id is not None:
        compra = db.get(Transaccion, compra.reintegro_de_id)
    return min(q.fecha_vencimiento, max(*dias, compra.fecha))


def esperado(db, libro):
    """(fecha, moneda, monto) de todo lo que tiene que contar alguna vez."""
    filas = []
    for cid, c in libro.compras.items():
        cuotas = db.execute(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(GrupoCuotas.transaccion_padre_id == cid)).scalars().all()
        assert len(cuotas) == c["n"], "falta o sobra una cuota"
        assert sum(q.monto_proyectado for q in cuotas) == c["monto"]
        if not c["ok"]:
            continue
        for q in cuotas:
            f = dia_en_que_cuenta(db, q)
            filas.append((f, c["mon"], q.monto_proyectado, cid))
    for d in libro.directos.values():
        filas.append((d["f"], d["mon"], d["monto"], None))
    for cid, r in libro.reint.items():
        esp = db.execute(select(Transaccion).where(Transaccion.reintegro_de_id == cid, Transaccion.es_cuota_hija.is_(True))).scalars().all()
        if esp:
            q = db.execute(select(Cuota).where(Cuota.transaccion_id == esp[0].id)).scalar_one()
            f = dia_en_que_cuenta(db, q)
        else:
            f = r["f"]
        filas.append((f, r["mon"], -r["monto"], cid))
    return filas


def controlar(db, e, libro, hoy):
    u = e["usuario"]; db.expire_all()
    filas = esperado(db, libro)
    ini, fin = date(2026, 5, 1), date(2027, 8, 31)
    vistos = []
    for a, b in meses(ini, fin):
        for mon in ("ARS", "USD"):
            esp = sum((m for f, mo, m, _ in filas if mo == mon and a <= f <= min(b, hoy)), D(0))
            ctx = (hoy, a, mon)
            sql = db.execute(select(Transaccion).where(condicion_gasto(u.id, a, b, moneda=mon, hoy=hoy))).scalars().all()
            assert sum((t.monto for t in sql), D(0)) == esp, ("sql", ctx)
            if a <= hoy:
                g = gastos_consulta_service.calcular_gastos_periodo(db, u.id, a, b)[mon.lower()]["total"]
                assert g == esp, ("whatsapp", ctx)
        r = historial_service.listar_movimientos(db, u.id, fecha_desde=a, fecha_hasta=b, hoy=hoy, limit=500)
        assert not r.hay_mas
        for mon in ("ARS", "USD"):
            esp = sum((m for f, mo, m, _ in filas if mo == mon and a <= f <= min(b, hoy)), D(0))
            t = r.totales.get(mon)
            assert (t.gastos if t else D(0)) == esp, ("lista", hoy, a, mon)
            suma = sum(((m.monto if m.sentido == "sale" else -m.monto) for m in r.items if m.cuenta_como == "gasto" and m.moneda == mon), D(0))
            assert suma == esp, ("filas", hoy, a, mon)
            xl = analisis_excel_movimientos._cargar_movimientos_ventana(db, u.id, None, a, b, hoy, False, set())[0 if mon == "ARS" else 1]
            sx = sum(((m.monto if m.sentido == "sale" else -m.monto) for m in xl if m.cuenta_como == "gasto"), D(0))
            assert sx == esp, ("excel", hoy, a, mon)
            fg = [f for f in gasto_filas.filas_gasto(db, u.id, a, b, hoy) if str(getattr(f.moneda, "value", f.moneda)) == mon]
            assert sum((f.monto for f in fg), D(0)) == esp, ("filas_gasto", hoy, a, mon)
        vistos += [(m.id, m) for m in list(r.items) + list(r.proximos)]
    # cada compra (cada cuota) se ve una sola vez sumando todos los meses, y también sin fechas
    todo = historial_service.listar_movimientos(db, u.id, hoy=hoy, limit=500)
    ids_mes = sorted(i for i, _ in vistos); ids_todo = sorted(m.id for m in list(todo.items) + list(todo.proximos))
    assert len(set(ids_mes)) == len(ids_mes), "repetido entre meses"
    if todo.proximos_total == len(todo.proximos):
        assert ids_mes == ids_todo, ("no coincide lista completa y por mes", hoy)
    grupos = {}
    for _, m in vistos:
        if m.grupo_cuotas_id and not (m.transaccion and m.transaccion.reintegro_de_id):
            grupos[m.grupo_cuotas_id] = grupos.get(m.grupo_cuotas_id, 0) + 1
    por_padre = {g.id: g for g in db.execute(select(GrupoCuotas)).scalars()}
    for cid, c in libro.compras.items():
        gid = next(g.id for g in por_padre.values() if g.transaccion_padre_id == cid)
        assert grupos.get(gid) == c["n"], ("desaparece o se repite", cid, c, grupos.get(gid))
        for _, m in vistos:
            if m.grupo_cuotas_id == gid and c["n"] == 1:
                h = db.execute(select(Transaccion).where(Transaccion.grupo_cuotas_id == gid, Transaccion.es_cuota_hija.is_(True))).scalar_one()
                if c["f"] <= hoy < h.fecha:
                    assert (m.fecha, m.cuenta_el, m.cuenta_como) == (c["f"], h.fecha, "nada")
                else:
                    assert m.fecha == h.fecha and m.cuenta_el is None
    # inicio
    a, b = date(hoy.year, hoy.month, 1), hoy
    bal = dashboard_service.get_dashboard_resumen(db, u)["balance"]
    for mon in ("ARS", "USD"):
        esp = sum((m for f, mo, m, _ in filas if mo == mon and a <= f <= hoy), D(0))
        assert D(str(bal[mon.lower()]["egresos"])).quantize(D("0.01")) == esp, ("inicio", hoy, mon)
    drill = analisis_resumen_service.obtener_movimientos_drilldown(db, u, cantidad_ciclos=1, hoy=hoy)
    assert sum((D(str(m["monto"])) for m in drill if m["moneda"] == "ARS"), D(0)).quantize(D("0.01")) == sum((m for f, mo, m, _ in filas if mo == "ARS" and a <= f <= hoy), D(0)), ("analisis", hoy)


def paso(db, e, libro, rnd, hoy, log):
    u = e["usuario"].id
    op = rnd.choices(["un", "cuotas", "debito", "pend", "reint", "pagar", "borrar_pago", "borrar", "editar", "confirmar"],
                     [30, 8, 10, 5, 12, 14, 5, 8, 10, 4])[0]
    vivas = [c for c in libro.compras]
    log.append((hoy, op))
    if op in ("un", "cuotas", "pend"):
        n = rnd.choice([3, 6]) if op == "cuotas" else (rnd.choice([1, 1, 3]) if op == "pend" else 1)
        f = hoy + timedelta(days=rnd.choice([0, 0, 0, -1, -3, -12, -35, 4]))
        usd = rnd.random() < .25
        m = D(rnd.randint(100, 99999999 if not usd else 90000)) / 100
        t = comprar(db, e, f, str(m), desc=rnd.choice(["Coto", "", "Farmacity", "Nafta YPF"]), cuotas=n, usd=usd, estado=PENDIENTE if op == "pend" else CONFIRMADA,
                    cat=rnd.choice([None, e["salud"], e["otros"]]), **({"origen": OrigenTransaccion.IA_WPP} if op == "pend" else {}))
        libro.compras[t.id] = dict(f=f, monto=m, n=n, mon="USD" if usd else "ARS", ok=op != "pend")
    elif op == "debito":
        m = D(rnd.randint(100, 999999)) / 100
        t = transaccion_service.crear_transaccion(db, u, TransaccionCreate(tipo=TipoTransaccion.EGRESO, monto=m, moneda=Moneda.ARS, fecha=hoy, descripcion="Verdulería",
            categoria_id=e["cat_alim"].id, metodo_pago=MetodoPago.DEBITO, billetera_id=e["billetera"].id, estado_verificacion=CONFIRMADA))
        libro.directos[t.id] = dict(f=hoy, monto=m, mon="ARS")
    elif op == "reint" and vivas:
        cid = rnd.choice(vivas); c = libro.compras[cid]
        if not c["ok"] or c["f"] > hoy:
            return
        m = (c["monto"] * rnd.choice([D("0.1"), D("0.3"), D(1)])).quantize(D("0.01"))
        if m <= 0: return
        f = hoy
        reintegro_service.registrar_o_actualizar_reintegro(db, u, cid, m, True, f)
        libro.reint[cid] = dict(monto=m, f=f, mon=c["mon"])
    elif op == "pagar":
        tarjeta = rnd.choice([e["tarjeta"], e["visa_usd"]])
        monto = rnd.choice([None, None, "parcial"])
        kw = {}
        if monto: kw["monto"] = D(rnd.randint(100, 200000)) / 100
        try:
            pago_resumen_service.pagar_resumen_tarjeta(db, u, tarjeta.id, fecha_pago=hoy, billetera_id=(e["usd"] if tarjeta is e["visa_usd"] else e["billetera"]).id, moneda=tarjeta.moneda,
                                                       diferencia_tipo="cargos_banco", **kw)
        except HTTPException as ex:
            db.rollback(); log.append(("no se pagó", ex.detail)); return
        for t in db.execute(select(Transaccion).where(Transaccion.pago_origen_id.is_not(None))).scalars():
            if t.id not in libro.directos:
                libro.directos[t.id] = dict(f=t.fecha, monto=t.monto, mon=t.moneda.value, pago=t.pago_origen_id)
    elif op == "borrar_pago":
        ps = db.execute(select(Transaccion).where(Transaccion.pago_resumen_vencimiento.is_not(None)).order_by(Transaccion.fecha.desc(), Transaccion.fecha_creacion.desc())).scalars().all()
        if ps:
            pid = ps[0].id
            transaccion_service.eliminar_transaccion(db, u, pid)
            libro.directos = {k: v for k, v in libro.directos.items() if v.get("pago") != pid}
    elif op == "borrar" and vivas:
        cid = rnd.choice(vivas); compra = db.get(Transaccion, cid); forma = rnd.choice(["compra", "hija", "cuota"])
        h = hijas(db, compra)
        if libro.compras[cid]["n"] == 1 and forma == "cuota":
            cuotas_service.eliminar_cuota_individual(db, u, h[0].id)
        else:
            transaccion_service.eliminar_transaccion(db, u, cid if forma == "compra" else h[0].id)
        libro.compras.pop(cid); libro.reint.pop(cid, None)
    elif op == "editar" and vivas:
        cid = rnd.choice(vivas); compra = db.get(Transaccion, cid); una = libro.compras[cid]["n"] == 1
        obj = rnd.choice([compra, hijas(db, compra)[0]]) if una else compra
        cat = rnd.choice([e["salud"], e["otros"], e["cat_alim"]])
        transaccion_service.actualizar_transaccion(db, u, obj.id, TransaccionUpdate(categoria_id=cat.id, subcategoria_id=None, descripcion=rnd.choice(["Nuevo", "", "Regalo (Cuota 1/1)" if una else "Tele"])))
        if una:
            db.expire_all(); g = db.get(GrupoCuotas, compra.grupo_cuotas_id)
            assert {compra.categoria_id, hijas(db, compra)[0].categoria_id} == {cat.id}
    elif op == "confirmar":
        p = [c for c in vivas if not libro.compras[c]["ok"]]
        if p:
            transaccion_service.confirmar_transaccion_ia(db, u, p[0]); libro.compras[p[0]]["ok"] = True


@pytest.mark.parametrize("semilla", range(12))
def test_vida_al_azar(db, e, monkeypatch, semilla):
    rnd = random.Random(semilla); libro = Libro(); log = []
    e["usd"].saldo_actual = e["usd"].saldo_inicial = D(50000); db.commit()
    dia = date(2026, 6, 3)
    try:
        for i in range(70):
            dia += timedelta(days=rnd.choice([0, 1, 2, 3, 5, 9]))
            fijar_hoy(monkeypatch, dia)
            paso(db, e, libro, rnd, dia, log); db.commit()
            if i % 9 == 8:
                controlar(db, e, libro, dia)
        lejos = date(2027, 8, 31); fijar_hoy(monkeypatch, lejos); controlar(db, e, libro, lejos)
        tot = sum((m for _, mo, m, _ in esperado(db, libro) if mo == "ARS"), D(0))
        assert tot == sum((c["monto"] for c in libro.compras.values() if c["ok"] and c["mon"] == "ARS"), D(0)) + sum((d["monto"] for d in libro.directos.values() if d["mon"] == "ARS"), D(0)) - sum((r["monto"] for r in libro.reint.values() if r["mon"] == "ARS"), D(0))
    except AssertionError:
        print("\n".join(map(str, log[-25:]))); raise
