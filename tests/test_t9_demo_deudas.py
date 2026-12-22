# -*- coding: utf-8 -*-
"""
tests/test_t9_demo_deudas.py — La demo de Lucía con deudas (paso T9 del bloque 7.1).

Un caso de cada cosa del módulo (préstamo, personas de los dos lados, dólares, gasto compartido,
cobro desde "¿Qué es esta plata?", perdón y adelanto), demo vieja que se pone al día igual que
una nueva, nada dos veces, saldos iguales al teórico y borrado completo.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.deuda import Deuda, EstadoDeuda, MovimientoDeuda
from app.models.transaccion import Transaccion
from app.services import cuentas_service
from app.services.conciliacion_service import calcular_saldo_teorico
from app.services.deudas import resumen_deudas
from app.services.deudas.edicion import borrar_deuda
from app.services.deudas.pagos import registrar_pago
import scripts.demo.generador as gen
from scripts.demo.deudas_demo import COBRO, COMPARTIDO, EVENTOS, INICIO_T9, PERDON
from scripts.demo.persona import EMAIL_DEMO
from scripts.demo.resumen import imprimir_resumen
from tests.test_demo_generador import crear_base_limpia
from tests.test_v7_demo_cuentas import PW, _compat, _cuentas, _filas, _saldos, _usuario, db

_ = (_compat, db)
D = Decimal
HOY = date(2026, 12, 22)
FIN = date(2027, 8, 21)


def _deudas(db: Session) -> list[tuple]:
    return sorted(
        (
            d.fecha_inicio, d.sentido.value, d.tipo.value, d.nombre, d.moneda.value, d.estado.value,
            d.fecha_cierre or date.min,
            tuple(sorted(
                (m.fecha, m.tipo.value, D(str(m.monto_capital)), D(str(m.monto_costo)), m.numero_cuota or 0)
                for m in d.movimientos
            )),
        )
        for d in db.execute(select(Deuda)).scalars()
    )


def _una(db: Session, nombre: str, **filtros) -> Deuda:
    consulta = select(Deuda).where(Deuda.nombre == nombre)
    for campo, valor in filtros.items():
        consulta = consulta.where(getattr(Deuda, campo) == valor)
    return db.execute(consulta).scalar_one()


def _demo_de_antes(db: Session, hoy: date, monkeypatch) -> None:
    """La demo como la creaba el generador antes de T9."""
    with monkeypatch.context() as mp:
        mp.setattr(gen, "cargar_deudas_demo", lambda *a, **k: 0)
        gen.ejecutar_crear(db, password=PW, hoy=hoy)


def test_dt1_lo_que_debe_y_le_deben_hoy(db: Session, capsys):
    """DT.1: al 22/12/2026, un caso de cada cosa y los totales del resumen único."""
    res = gen.ejecutar_crear(db, password=PW, hoy=HOY)
    r = resumen_deudas(db, _usuario(db).id, hoy=HOY)
    debes = {d.nombre: d for d in r.debes}
    assert set(debes) == {"Galicia", "Mamá"}
    assert (debes["Galicia"].tipo, debes["Galicia"].cuotas_pagas) == ("prestamo", 1)
    assert debes["Galicia"].proximo.fecha == date(2027, 1, 5)
    assert debes["Galicia"].es_estimado is False  # la tasa sale de la cuota real
    assert debes["Mamá"].saldo == D("150000.00")
    te_deben = {(d.nombre, d.moneda): d.saldo for d in r.te_deben}
    assert te_deben == {
        ("Caro", "ARS"): D("80000.00"), ("Nico", "ARS"): D("22000.00"), ("Nico", "USD"): D("50.00"),
    }
    assert r.con_atraso == 0
    assert _una(db, "Tomi").estado == EstadoDeuda.PERDONADA
    assert _una(db, "Sofi").estado == EstadoDeuda.SALDADA
    assert res["le_deben"] == {"ARS": D("102000.00"), "USD": D("50.00")}
    capsys.readouterr()
    imprimir_resumen(res)
    salida = capsys.readouterr().out
    assert "LE DEBEN HOY: ARS 102000.00 | USD 50.00" in salida


def test_dt2_saldos_y_plata_de_las_deudas(db: Session):
    """DT.2: todas las cuentas iguales al teórico; el gasto compartido queda en tu parte."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    u = _usuario(db)
    for nombre, b in _cuentas(db, u).items():
        assert D(str(b.saldo_actual)) == calcular_saldo_teorico(db, b.id, hasta=HOY), nombre
    assert cuentas_service.verificar_invariantes(db) == []
    asado = db.execute(select(Transaccion).where(Transaccion.descripcion == "Asado con amigos")).scalar_one()
    assert D(str(asado.monto)) == D("22000.00")
    cobro = db.execute(select(Transaccion).where(Transaccion.descripcion == "Transferencia de Sofi")).scalar_one()
    assert (cobro.rol_deuda, cobro.categoria_id) == ("cobrado", None)


def test_dt3_demo_vieja_se_pone_al_dia_igual_que_una_nueva(monkeypatch):
    """DT.3: demo de antes de T9 + --ponerse-al-dia = demo nueva; la 2.ª corrida no agrega nada."""
    vieja, nueva = crear_base_limpia(), crear_base_limpia()
    try:
        _demo_de_antes(vieja, date(2026, 12, 16), monkeypatch)
        assert vieja.execute(select(func.count(Deuda.id))).scalar_one() == 0
        res = gen.ejecutar_ponerse_al_dia(vieja, hoy=HOY)
        assert all(f["diferencia"] == D("0.00") for f in res["cuadre_saldos"]["filas"])
        gen.ejecutar_crear(nueva, password=PW, hoy=HOY)
        assert _saldos(vieja) == _saldos(nueva)
        assert _filas(vieja) == _filas(nueva)
        assert _deudas(vieja) == _deudas(nueva)
        antes = (_saldos(vieja), _filas(vieja), _deudas(vieja))
        gen.ejecutar_ponerse_al_dia(vieja, hoy=HOY)
        assert (_saldos(vieja), _filas(vieja), _deudas(vieja)) == antes
    finally:
        vieja.close()
        nueva.close()


def test_dt4_mes_a_mes_igual_que_de_una(monkeypatch):
    """DT.4: corrida una vez por mes hasta el final da las mismas deudas que creada al final."""
    por_mes, de_una = crear_base_limpia(), crear_base_limpia()
    try:
        gen.ejecutar_crear(por_mes, password=PW, hoy=date(2026, 12, 28))
        for hoy in (date(2027, 1, 28), date(2027, 3, 15), date(2027, 5, 28), FIN):
            gen.ejecutar_ponerse_al_dia(por_mes, hoy=hoy)
        gen.ejecutar_crear(de_una, password=PW, hoy=FIN)
        assert _deudas(por_mes) == _deudas(de_una)
        assert _saldos(por_mes)["Galicia"] == _saldos(de_una)["Galicia"]
        r = resumen_deudas(por_mes, _usuario(por_mes).id, hoy=FIN)
        assert [d.nombre for d in r.debes] == ["Banco Nación"]  # el del Galicia y el adelanto terminaron
        assert [(d.nombre, d.saldo) for d in r.te_deben] == [("Nico", D("80000.00"))]
    finally:
        por_mes.close()
        de_una.close()


def test_dt5_ninguna_cuenta_queda_en_negativo(db: Session):
    """DT.5: con todas las deudas, cada cuenta sigue en cero o más todos los días hasta el final."""
    gen.ejecutar_crear(db, password=PW, hoy=FIN)
    cuentas = _cuentas(db, _usuario(db))
    for nombre in ("Galicia", "Efectivo · Dólares", "Mercado Pago"):
        dia = INICIO_T9
        while dia <= FIN:
            assert calcular_saldo_teorico(db, cuentas[nombre].id, hasta=dia) >= 0, (nombre, dia)
            dia += timedelta(days=1)


def test_dt6_lo_que_alguien_toco_no_se_rehace_ni_rompe(db: Session):
    """DT.6: si alguien saldó lo de Caro y borró lo de Mamá, la corrida que sigue no falla."""
    gen.ejecutar_crear(db, password=PW, hoy=HOY)
    with gen._fijar_hoy(HOY):
        registrar_pago(db, _una(db, "Caro"), monto=D("80000"), hoy=HOY)
        db.commit()
    res = gen.ejecutar_ponerse_al_dia(db, hoy=date(2027, 1, 30))
    caro = _una(db, "Caro")
    assert caro.estado == EstadoDeuda.SALDADA
    assert [m.fecha for m in caro.movimientos if m.tipo.value == "pago"] == [date(2026, 12, 9), HOY]
    assert all(s["iguales"] for s in res["saldos"].values())
    with gen._fijar_hoy(date(2027, 1, 30)):
        borrar_deuda(db, _una(db, "Mamá"))
        db.commit()
    res = gen.ejecutar_ponerse_al_dia(db, hoy=date(2027, 1, 31))
    assert all(s["iguales"] for s in res["saldos"].values())


def test_dt7_antes_de_t9_no_hay_deudas_y_borrar_no_deja_nada(db: Session):
    """DT.7: al 31/10/2026 no hay deudas; al borrar la demo no queda ninguna deuda ni movimiento."""
    gen.ejecutar_crear(db, password=PW, hoy=date(2026, 10, 31))
    assert db.execute(select(func.count(Deuda.id))).scalar_one() == 0
    gen.ejecutar_ponerse_al_dia(db, hoy=HOY)
    assert db.execute(select(func.count(Deuda.id))).scalar_one() == 7
    assert gen.ejecutar_borrar(db, confirmacion=EMAIL_DEMO) is True
    assert db.execute(select(func.count(Deuda.id))).scalar_one() == 0
    assert db.execute(select(func.count(MovimientoDeuda.id))).scalar_one() == 0


def test_dt8_plan_en_orden_y_con_todos_los_casos():
    """DT.8: los eventos van en orden de fecha y cubren cada caso del módulo."""
    fechas = [e.fecha for e in EVENTOS]
    assert fechas == sorted(fechas) and fechas[0] >= INICIO_T9
    assert {"prestamo", "adelanto", "te_presto", "prestaste", "devolucion", COBRO, PERDON, COMPARTIDO} == {
        e.que for e in EVENTOS
    }
