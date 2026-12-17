"""
7.1 T2 — Te deben: prestar y repartir un gasto (gasto compartido). Prestar no es gasto; en un
gasto compartido solo tu parte es gasto y la de cada persona suma a su saldo, el mismo que el
de un préstamo directo (un solo saldo por persona y moneda). La cuenta queda igual que con el
gasto entero. Te deben no suma a ninguna plata disponible (P4).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.deuda import ROL_PRESTADO
from app.models.usuario import Moneda
from app.services.definiciones_service import cargar_contexto, es_gasto
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import registrar_pago
from app.services.deudas.te_deben import ParteGasto, partes_del_gasto, prestar, repartir_gasto
from tests.deudas.ayuda_debes import cuenta_libre, txs_de_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 17)
D = Decimal


def _base(db, monkeypatch):
    fijar_hoy(monkeypatch, HOY)
    usuario = crear_usuario(db)
    cuenta = cuenta_libre(db, usuario, saldo="100000")
    cats = categorias(db)
    db.commit()
    return usuario, cuenta, cats


def _gastos(db, usuario):
    ctx = cargar_contexto(db, usuario.id, hoy=HOY)
    return sum((D(str(t.monto)) for t in txs_de_usuario(db, usuario) if es_gasto(t, ctx)), D("0"))


def test_tb1_prestar_no_es_gasto_y_suma_a_la_misma_persona(sdb, monkeypatch):
    """TB1: sale de la cuenta sin ser gasto; otra vez la misma persona crece la misma deuda."""
    usuario, cuenta, _cats = _base(sdb, monkeypatch)
    deuda = prestar(
        sdb, usuario, nombre="Juan", monto="30000", billetera_id=cuenta.id,
        fecha=date(2026, 12, 10), fecha_acordada=date(2026, 12, 20), hoy=HOY,
    )
    otra = prestar(sdb, usuario, nombre=" juán ", monto="5000", hoy=HOY)
    assert otra.id == deuda.id and deuda.nombre == "Juan"
    assert cuenta.saldo_actual == D("70000")
    assert [(t.rol_deuda, t.descripcion) for t in txs_de_usuario(sdb, usuario)] == [
        (ROL_PRESTADO, "Le prestaste a Juan")
    ]
    assert _gastos(sdb, usuario) == D("0")
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert (res.total_te_deben, res.total_debes, res.debes) == ({"ARS": D("35000")}, {}, [])
    juan = res.te_deben[0]
    assert (juan.sentido, juan.saldo, juan.proximo.fecha, juan.situacion_bcra) == (
        "te_deben", D("35000"), date(2026, 12, 20), None
    )
    en_dolares = prestar(sdb, usuario, nombre="Juan", monto="100", moneda=Moneda.USD, hoy=HOY)
    assert en_dolares.id != deuda.id


def test_tb2_devoluciones_menores_y_mayores_sin_frenar(sdb, monkeypatch):
    """TB2: te devuelve de a partes (entra a la cuenta, no es ingreso); de más queda saldada (P1)."""
    usuario, cuenta, _cats = _base(sdb, monkeypatch)
    deuda = prestar(sdb, usuario, nombre="Ana", monto="20000", billetera_id=cuenta.id, hoy=HOY)
    registrar_pago(sdb, deuda, monto="5000", hoy=HOY)
    assert (cuenta.saldo_actual, resumen_deudas(sdb, usuario.id, HOY).te_deben[0].saldo) == (
        D("85000"), D("15000")
    )
    registrar_pago(sdb, deuda, monto="18000", hoy=HOY)
    assert (deuda.estado.value, cuenta.saldo_actual) == ("saldada", D("103000"))
    assert resumen_deudas(sdb, usuario.id, HOY).te_deben == []
    assert {t.descripcion for t in txs_de_usuario(sdb, usuario) if t.rol_deuda == "cobrado"} == {
        "Te devolvió Ana"
    }


def test_tb3_prestar_errores(sdb, monkeypatch):
    """TB3: fecha futura, fecha para devolver anterior, monto 0 y sin nombre frenan."""
    usuario, cuenta, _cats = _base(sdb, monkeypatch)
    casos = [
        ({"nombre": "Ana", "monto": "1", "fecha": date(2026, 12, 18)}, errores.FECHA_PRESTADO_FUTURA),
        ({"nombre": "Ana", "monto": "1", "fecha": HOY, "fecha_acordada": date(2026, 12, 1)}, errores.ACORDADA_ANTES),
        ({"nombre": "Ana", "monto": "0"}, errores.MONTO_CERO),
        ({"nombre": "  ", "monto": "1"}, errores.FALTA_NOMBRE),
    ]
    for datos, texto in casos:
        with pytest.raises(ErrorDeuda) as e:
            prestar(sdb, usuario, hoy=HOY, **datos)
        assert e.value.mensaje == texto


def test_gc1_partes_iguales_solo_tu_parte_es_gasto(sdb, monkeypatch):
    """GC1: cena de 40000 entre 4: tu gasto queda en 10000 y cada uno te debe 10000."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    juan = prestar(sdb, usuario, nombre="Juan", monto="5000", hoy=HOY)
    cena = gasto(sdb, usuario, cuenta, cats, "40000", date(2026, 12, 16))
    assert cuenta.saldo_actual == D("60000")
    reparto = repartir_gasto(
        sdb, usuario, cena.id, [ParteGasto("Juan"), ParteGasto("Ana"), ParteGasto("Leo")], hoy=HOY
    )
    assert (reparto.mi_parte, D(str(cena.monto)), cuenta.saldo_actual) == (
        D("10000"), D("10000"), D("60000")
    )
    assert reparto.deudas[0] == juan.id
    assert _gastos(sdb, usuario) == D("10000")
    res = resumen_deudas(sdb, usuario.id, HOY)
    assert {d.nombre: d.saldo for d in res.te_deben} == {
        "Juan": D("15000"), "Ana": D("10000"), "Leo": D("10000")
    }
    prestados = sorted(
        (t.descripcion, D(str(t.monto)), t.fecha) for t in txs_de_usuario(sdb, usuario)
        if t.rol_deuda == ROL_PRESTADO
    )
    assert prestados == [
        ("Parte de Ana: Cena", D("10000"), date(2026, 12, 16)),
        ("Parte de Juan: Cena", D("10000"), date(2026, 12, 16)),
        ("Parte de Leo: Cena", D("10000"), date(2026, 12, 16)),
    ]
    assert {m.nota for m in juan.movimientos if m.nota} == {"Gasto compartido: Cena"}


def test_gc2_montos_por_persona_y_centavos(sdb, monkeypatch):
    """GC2: con montos, tu parte es lo que queda; en partes iguales los centavos van a tu parte."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    super_ = gasto(sdb, usuario, cuenta, cats, "25000", HOY, "Súper")
    reparto = repartir_gasto(sdb, usuario, super_.id, [ParteGasto("Mi hermana", D("15000"))], hoy=HOY)
    assert (reparto.mi_parte, cuenta.saldo_actual, _gastos(sdb, usuario)) == (
        D("10000"), D("75000"), D("10000")
    )
    assert partes_del_gasto(D("100"), [ParteGasto("A"), ParteGasto("B")]) == (
        D("33.34"), [D("33.33"), D("33.33")]
    )


def test_gc3_que_no_se_reparte(sdb, monkeypatch):
    """GC3: sin personas, montos a medias, tu parte en 0, persona repetida, tarjeta o no-gasto."""
    usuario, cuenta, cats = _base(sdb, monkeypatch)
    cena = gasto(sdb, usuario, cuenta, cats, "1000", HOY)
    casos = [
        ([], errores.FALTAN_PERSONAS),
        ([ParteGasto("A", D("10")), ParteGasto("B")], errores.MONTOS_INCOMPLETOS),
        ([ParteGasto("A", D("1000"))], errores.PARTE_PROPIA),
        ([ParteGasto("Ana"), ParteGasto("ANA")], errores.PERSONA_REPETIDA),
        ([ParteGasto(f"P{i}") for i in range(21)], errores.DEMASIADAS_PERSONAS),
    ]
    for partes, texto in casos:
        with pytest.raises(ErrorDeuda) as e:
            repartir_gasto(sdb, usuario, cena.id, partes, hoy=HOY)
        assert e.value.mensaje == texto
    assert D(str(cena.monto)) == D("1000")
    deuda = prestar(sdb, usuario, nombre="Ana", monto="10", billetera_id=cuenta.id, hoy=HOY)
    prestado = next(t for t in txs_de_usuario(sdb, usuario) if t.rol_deuda == ROL_PRESTADO)
    with pytest.raises(ErrorDeuda) as e:
        repartir_gasto(sdb, usuario, prestado.id, [ParteGasto("Leo")], hoy=HOY)
    assert e.value.mensaje == errores.NO_SE_REPARTE
    assert deuda.estado.value == "activa"
    cena.tarjeta_id = cuenta.id
    with pytest.raises(ErrorDeuda) as e:
        repartir_gasto(sdb, usuario, cena.id, [ParteGasto("Leo")], hoy=HOY)
    assert e.value.mensaje == errores.GASTO_CON_TARJETA
