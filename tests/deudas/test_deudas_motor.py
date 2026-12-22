"""
7.1 T4a — Deudas en los números de la app: lo que vence (Inicio y disponible libre), fin de mes,
compromisos, ¿me lo puedo permitir?, "Lo que se repite" y reintegros.

Escenario base (hoy 17/12/2026, ciclo del 01/12 al 31/12): Banco Nación, $ 1.000.000 en 12
cuotas recibido el 25/10 en Galicia (tasa del BCRA 66%, estimada); la cuota 1 salió el 25/11 y la
2 vence el 25/12. Juan te prestó $ 50.000 y quedaron en devolverlo el 28/12 (sin cuenta). A Ana
le debés $ 20.000 sin fecha. A Pedro le prestaste $ 30.000 y queda en devolverlo el 20/12.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.models.deuda import TipoDeuda
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.schemas.dashboard import PagoDashboard, SaldoDisponibleMoneda
from app.services import permitirse_service
from app.services.compromisos_service import (
    calcular_compromisos_memoria,
    calcular_compromisos_mensuales,
    cuotas_de_prestamos,
    gastos_variables_por_ciclo,
)
from app.services.definiciones_service import cargar_contexto
from app.services.deudas import resumen_deudas
from app.services.deudas.altas import crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import plan_prestamo
from app.services.deudas.descubierto import responder
from app.services.deudas.pagos import marcar_no_pagada
from app.services.deudas.te_deben import prestar
from app.services.fin_de_mes_service import calcular_fin_de_mes
from app.services.pagos_proximos_service import calcular_disponible_libre, listar_pagos_proximos
from app.services.reintegro_service import registrar_o_actualizar_reintegro
from app.utils.finanzas import clasificar_gastos
from app.utils.patrones import movimientos_elegibles
from tests.deudas.ayuda_debes import banco_intereses, cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
FIN = date(2026, 12, 31)
D = Decimal
PLAN = plan_prestamo(D("1000000"), 12, D("66"), date(2026, 11, 25))
BACKEND = Path(__file__).resolve().parents[2]


def _base(db, monkeypatch):
    fijar_hoy(monkeypatch, HOY)
    u = crear_usuario(db)
    galicia = cuenta_libre(db, u, "Galicia")
    banco_intereses(db)
    tasa_bcra(db, "66", HOY)
    prestamo = crear_prestamo(
        db, u, nombre="Banco Nación", monto="1000000", cuotas=12, billetera_id=galicia.id,
        fecha=date(2026, 10, 25), hoy=HOY,
    )
    crear_deuda_persona(db, u, nombre="Juan", monto="50000", fecha=date(2026, 12, 1),
                        fecha_acordada=date(2026, 12, 28), hoy=HOY)
    crear_deuda_persona(db, u, nombre="Ana", monto="20000", fecha=date(2026, 12, 2), hoy=HOY)
    prestar(db, u, nombre="Pedro", monto="30000", billetera_id=galicia.id,
            fecha=date(2026, 12, 3), fecha_acordada=date(2026, 12, 20), hoy=HOY)
    db.commit()
    return u, galicia, prestamo


def _de_deudas(pagos):
    return [p for p in pagos if p["tipo"] == "deuda"]


def test_m1_lo_que_vence_suma_lo_que_debes_con_fecha(sdb, monkeypatch):
    """M1: la cuota que vence y lo que quedaste en devolver entran; lo sin fecha y Te deben no."""
    u, galicia, prestamo = _base(sdb, monkeypatch)
    cuota, juan = _de_deudas(listar_pagos_proximos(sdb, u, FIN, HOY))
    assert (cuota["nombre"], cuota["fecha_cobro"], cuota["dias_restantes"]) == (
        "Cuota 2 de Banco Nación", "2026-12-25", 8,
    )
    assert D(str(cuota["monto"])) == PLAN[1].total
    assert (cuota["billetera_id"], cuota["billetera_nombre"]) == (str(galicia.id), "Galicia")
    assert (cuota["deuda_id"], cuota["numero_cuota"], cuota["es_estimado"]) == (
        str(prestamo.id), 2, True,
    )
    assert (cuota["id"], cuota["es_vencido"]) == (f"{prestamo.id}-2", False)
    assert (juan["nombre"], juan["monto"], juan["fecha_cobro"]) == ("Devolverle a Juan", 50000.0, "2026-12-28")
    assert (juan["billetera_id"], juan["numero_cuota"], juan["es_estimado"]) == (None, None, False)
    # El dashboard acepta los datos de un pago de deuda.
    leido = PagoDashboard.model_validate(cuota)
    assert (leido.tipo, leido.deuda_id, leido.numero_cuota) == ("deuda", str(prestamo.id), 2)


def test_m2_el_libre_descuenta_lo_que_debes(sdb, monkeypatch):
    """M2: el disponible libre resta lo que debés con fecha en el ciclo (P4: Te deben no suma)."""
    u, galicia, _ = _base(sdb, monkeypatch)
    disp = calcular_disponible_libre(sdb, u, FIN, HOY)
    ars = disp["ars"]
    assert ars["deudas_pendientes"] == PLAN[1].total + D("50000")
    assert ars["saldo_total"] == galicia.saldo_actual
    assert ars["saldo_disponible"] == ars["saldo_total"] - ars["deudas_pendientes"]
    assert SaldoDisponibleMoneda.model_validate(ars).deudas_pendientes == ars["deudas_pendientes"]
    # Con filtro de cuentas solo entra lo atado a esas cuentas (Juan no tiene cuenta).
    solo = calcular_disponible_libre(sdb, u, FIN, HOY, billetera_ids=[galicia.id])
    assert solo["ars"]["deudas_pendientes"] == PLAN[1].total


def test_m3_una_cuota_atrasada_entra_como_vencida(sdb, monkeypatch):
    """M3: una cuota no pagada queda vencida en lo que vence y se descuenta."""
    u, _galicia, prestamo = _base(sdb, monkeypatch)
    marcar_no_pagada(sdb, prestamo, 1, HOY)
    sdb.commit()
    atrasada, *_ = _de_deudas(listar_pagos_proximos(sdb, u, FIN, HOY))
    assert (atrasada["nombre"], atrasada["es_vencido"], atrasada["dias_restantes"]) == (
        "Cuota 1 de Banco Nación", True, -22,
    )
    disp = calcular_disponible_libre(sdb, u, FIN, HOY)
    assert disp["ars"]["deudas_pendientes"] == PLAN[0].total + PLAN[1].total + D("50000")


def test_m4_descubierto_y_te_deben_no_se_descuentan(sdb, monkeypatch):
    """M4: el descubierto ya está en el saldo y Te deben no es plata disponible."""
    fijar_hoy(monkeypatch, HOY)
    u = crear_usuario(sdb)
    galicia = cuenta_libre(sdb, u, "Galicia", saldo="-80000")
    tasa_bcra(sdb, "60", HOY)
    responder(sdb, u.id, galicia.id, "si", HOY)
    prestar(sdb, u, nombre="Pedro", monto="30000", fecha=date(2026, 12, 3),
            fecha_acordada=date(2026, 12, 20), hoy=HOY)
    sdb.commit()
    assert resumen_deudas(sdb, u.id, HOY).total_debes == {"ARS": D("80000.00")}
    assert _de_deudas(listar_pagos_proximos(sdb, u, FIN, HOY)) == []
    disp = calcular_disponible_libre(sdb, u, FIN, HOY)
    assert (disp["ars"]["deudas_pendientes"], disp["ars"]["saldo_disponible"]) == (D("0"), D("-80000"))


def test_m5_dolares_se_descuentan_en_dolares(sdb, monkeypatch):
    """M5: lo que debés en dólares se descuenta de los dólares, sin convertir (P8)."""
    fijar_hoy(monkeypatch, HOY)
    u = crear_usuario(sdb)
    cuenta_libre(sdb, u, "Caja USD", moneda=Moneda.USD, saldo="300")
    crear_deuda_persona(sdb, u, nombre="Tío", monto="100", moneda=Moneda.USD,
                        fecha=date(2026, 12, 1), fecha_acordada=date(2026, 12, 30), hoy=HOY)
    sdb.commit()
    disp = calcular_disponible_libre(sdb, u, FIN, HOY)
    assert disp["usd"]["deudas_pendientes"] == D("100")
    assert disp["usd"]["saldo_disponible"] == D("200")
    assert disp["ars"]["deudas_pendientes"] == D("0")


def test_m6_compromisos_suman_la_proxima_cuota_de_cada_prestamo(sdb, monkeypatch):
    """M6: compromisos suma la próxima cuota de los préstamos (no la persona ni el adelanto)."""
    u, _galicia, prestamo = _base(sdb, monkeypatch)
    [item] = cuotas_de_prestamos(resumen_deudas(sdb, u.id, HOY), Moneda.ARS)
    assert (item.deuda_id, item.numero_cuota, item.cantidad_cuotas) == (prestamo.id, 2, 12)
    assert (item.monto, item.fecha_vencimiento, item.es_estimado) == (PLAN[1].total, date(2026, 12, 25), True)
    assert cuotas_de_prestamos(resumen_deudas(sdb, u.id, HOY), Moneda.USD) == []
    res = calcular_compromisos_memoria([], [], [], [], HOY, Moneda.ARS, prestamos=[item])
    assert (res.prestamos, res.total, res.deudas_y_suscripciones) == (PLAN[1].total,) * 3
    assert res.detalle_prestamos == [item]
    assert calcular_compromisos_memoria([], [], [], [], HOY, Moneda.ARS).prestamos == D("0.00")
    completo = calcular_compromisos_mensuales(sdb, u, hoy=HOY)
    assert (completo.prestamos, completo.fijos) == (PLAN[1].total, D("0.00"))


def _historia(db, monkeypatch):
    """Préstamo del 25/08 (cuotas el 25/09, 25/10 y 25/11) y $ 10.000 de comida por mes."""
    fijar_hoy(monkeypatch, HOY)
    u = crear_usuario(db)
    galicia = cuenta_libre(db, u, "Galicia", saldo="5000000")
    banco_intereses(db)
    tasa_bcra(db, "66", HOY)
    cats = categorias(db)
    crear_prestamo(db, u, nombre="Banco Nación", monto="1000000", cuotas=12,
                   billetera_id=galicia.id, fecha=date(2026, 8, 25), hoy=HOY)
    for mes in (9, 10, 11):
        gasto(db, u, galicia, cats, "10000", date(2026, mes, 5))
    db.commit()
    return u


def test_m7_el_costo_de_las_cuotas_no_es_gasto_del_dia_a_dia(sdb, monkeypatch):
    """M7: gasto variable y fin de mes no cuentan el costo de las cuotas (ya está en lo que vence)."""
    u = _historia(sdb, monkeypatch)
    costos = sdb.query(Transaccion).filter(Transaccion.rol_deuda == "costo", Transaccion.fecha <= HOY).all()
    assert len(costos) == 3
    # Noviembre, octubre y septiembre con su comida; agosto (llegó el préstamo) sin gastos.
    assert gastos_variables_por_ciclo(sdb, u, hoy=HOY, streams_c=[]) == [D("10000.00")] * 3 + [D("0.00")]
    fdm = calcular_fin_de_mes(sdb, u, hoy=HOY)
    assert fdm.ritmo_diario_habitual == D("333")
    assert fdm.rango.ciclos == 3


def test_m8_lo_que_se_repite_no_ve_las_cuotas(sdb, monkeypatch):
    """M8: el costo de las cuotas no es un hábito ni un fijo ("Lo que se repite" y streams)."""
    u = _historia(sdb, monkeypatch)
    ctx = cargar_contexto(sdb, u.id, HOY)
    txs = sdb.query(Transaccion).filter(Transaccion.usuario_id == u.id, Transaccion.fecha <= HOY).all()
    costos = {t.id for t in txs if t.rol_deuda == "costo"}
    assert len(costos) == 3
    assert costos.isdisjoint({t.id for t in movimientos_elegibles(txs, ctx)})
    ciclos = [(date(2026, m, 1), date(2026, m, 30 if m in (9, 11) else 31)) for m in (9, 10, 11)]
    res = clasificar_gastos(txs, ciclos, {}, HOY, ctx=ctx)
    en_streams = {i for s in res.streams for i in getattr(s, "transacciones_ids", [])}
    assert costos.isdisjoint(en_streams)


def test_m9_permitirse_cuenta_las_cuotas_que_vienen(sdb, monkeypatch):
    """M9: ¿me lo puedo permitir? suma a los ciclos que vienen lo que debés con fecha después."""
    u, _galicia, _ = _base(sdb, monkeypatch)
    datos = permitirse_service.recolectar(sdb, u, hoy=HOY)
    futuras = sorted(datos.cuotas_futuras)
    assert len(futuras) == 10
    assert futuras[0] == (date(2027, 1, 25), PLAN[2].total)
    assert futuras[-1] == (date(2027, 10, 25), PLAN[11].total)
    assert datos.liberaciones[0] == PLAN[2].total


def test_m10_la_plata_de_una_deuda_no_tiene_reintegro(sdb, monkeypatch):
    """M10: ninguna transacción de una deuda acepta reintegro (se cambia desde Deudas)."""
    u, _galicia, _ = _base(sdb, monkeypatch)
    costo = sdb.query(Transaccion).filter(Transaccion.rol_deuda == "costo").first()
    with pytest.raises(HTTPException) as exc:
        registrar_o_actualizar_reintegro(sdb, u.id, costo.id, D("100"), True, HOY, commit=False)
    assert (exc.value.status_code, exc.value.detail) == (400, "Solo un gasto puede tener reintegro.")


def test_m11_aportar_a_una_meta_no_se_frena_por_saldo_en_whatsapp():
    """M11: WhatsApp ya no frena un aporte a una meta por saldo (decisión A del 17/12)."""
    for archivo in ("metas.py", "etapa_despacho.py", "metas_cuentas_wpp.py"):
        texto = (BACKEND / "app" / "routers" / "whatsapp" / archivo).read_text(encoding="utf-8")
        assert "No te alcanza" not in texto, archivo
    assert TipoDeuda.PRESTAMO.value == "prestamo"
