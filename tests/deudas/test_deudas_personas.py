"""
7.1 T9 — Personas sintéticas con todos los casos de deudas.

Diez personas armadas con los servicios de la app a partir de la misma base (Galicia con
$ 500.000 y efectivo con $ 20.000, sin nada más). Cada una suma un caso: préstamo de banco, plata
que le prestó alguien, plata que prestó, gasto compartido, perdón, adelanto de sueldo, descubierto,
cuota sin pagar y todo junto.

Se prueban dos cosas, como en tests/test_v7_personas_cuentas.py:
- Paridad: la plata para gastar es la misma en el inicio, el disponible libre, el contexto de la
  IA y fin de mes; y lo libre, en el inicio y en ¿me lo puedo permitir? (P5).
- Relaciones fijas contra la base (pruebas metamórficas, Chen y otros 1998; Segura y otros 2016):
  que te presten sube la cuenta y no es ingreso; prestar la baja y no es gasto; de un gasto
  compartido solo tu parte es gasto; perdonar es gasto y no mueve la cuenta; lo que te deben no
  suma a la plata disponible (P4); y la persona con todo es la suma de los casos.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.models.usuario import Moneda
from app.services import pagos_proximos_service
from app.services.analisis_resumen_service import obtener_resumen_con_deudas
from app.services.compromisos_service import calcular_compromisos_mensuales
from app.services.conciliacion_service import calcular_saldo_teorico
from app.services.deudas import resumen_deudas
from app.services.deudas.altas import crear_adelanto, crear_deuda_persona, crear_prestamo
from app.services.deudas.calculo import plan_adelanto, plan_prestamo, tna_desde_cuota
from app.services.deudas.descubierto import responder
from app.services.deudas.pagos import marcar_no_pagada, registrar_pago
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import ParteGasto, prestar, repartir_gasto
from tests.deudas.ayuda_debes import tasa_bcra
from tests.test_v7_personas_cuentas import (
    BASE_EFECTIVO,
    BASE_GALICIA,
    CERO,
    FIN_CICLO,
    HOY,
    Medicion,
    Persona,
    _compat,
    _gasto,
    armar,
    db,
    medir,
)

_ = (_compat, db)
D = Decimal

TNA = tna_desde_cuota(D("600000"), 12, D("65000"))
PLAN = plan_prestamo(D("600000"), 12, TNA, date(2026, 12, 10))
ADELANTO = plan_adelanto(D("200000"), D("66"), date(2026, 12, 5), date(2027, 1, 1))[0]


def _prestamo(db: Session, p: Persona):
    """$ 600.000 el 10/11 en 12 cuotas de $ 65.000: la primera salió sola el 10/12."""
    return crear_prestamo(
        db, p.usuario, nombre="Banco Nación", monto="600000", cuotas=12, cuota="65000",
        billetera_id=p.galicia.id, fecha=date(2026, 11, 10), hoy=HOY,
    )


def _sin_pagar(db: Session, p: Persona) -> None:
    marcar_no_pagada(db, _prestamo(db, p), 1, HOY)


def _le_prestaron(db: Session, p: Persona) -> None:
    """Su viejo le prestó $ 100.000, le devolvió $ 30.000 y quedaron en el 20/12."""
    deuda = crear_deuda_persona(
        db, p.usuario, nombre="Mi viejo", monto="100000", billetera_id=p.galicia.id,
        fecha=date(2026, 12, 2), fecha_acordada=date(2026, 12, 20), hoy=HOY,
    )
    registrar_pago(db, deuda, monto="30000", fecha=date(2026, 12, 9), hoy=HOY)


def _presto(db: Session, p: Persona) -> None:
    """Le prestó $ 80.000 a Juan, que quedó en devolverlos el 20/12."""
    prestar(
        db, p.usuario, nombre="Juan", monto="80000", billetera_id=p.galicia.id,
        fecha=date(2026, 12, 3), fecha_acordada=date(2026, 12, 20), hoy=HOY,
    )


def _compartido(db: Session, p: Persona) -> None:
    """Pagó $ 60.000 de una cena entre tres."""
    cena = _gasto(db, p.usuario, p.galicia, D("60000"), date(2026, 12, 6), descripcion="Cena")
    repartir_gasto(db, p.usuario, cena.id, [ParteGasto("Ana"), ParteGasto("Pedro")], hoy=HOY)


def _perdono(db: Session, p: Persona) -> None:
    """Le prestó $ 25.000 a su hermana y se los perdonó."""
    deuda = prestar(
        db, p.usuario, nombre="Mi hermana", monto="25000", billetera_id=p.galicia.id,
        fecha=date(2026, 12, 4), hoy=HOY,
    )
    perdonar(db, deuda, fecha=date(2026, 12, 11), familiar=True, hoy=HOY)


def _adelanto(db: Session, p: Persona) -> None:
    """Adelanto de $ 200.000 el 5/12: se descuenta el 1/1, el próximo cobro."""
    crear_adelanto(
        db, p.usuario, nombre="Galicia", monto="200000", billetera_id=p.galicia.id,
        fecha=date(2026, 12, 5), hoy=HOY,
    )


def _descubierto(db: Session, p: Persona) -> None:
    """Gastó $ 540.000 con $ 500.000 en la cuenta y su banco se lo permite."""
    _gasto(db, p.usuario, p.galicia, D("540000"), date(2026, 12, 7))
    responder(db, p.usuario.id, p.galicia.id, "si", HOY)


CASOS = {
    "base": (),
    "prestamo": (_prestamo,),
    "sin_pagar": (_sin_pagar,),
    "le_prestaron": (_le_prestaron,),
    "presto": (_presto,),
    "compartido": (_compartido,),
    "perdono": (_perdono,),
    "adelanto": (_adelanto,),
    "descubierto": (_descubierto,),
    "todo": (_prestamo, _le_prestaron, _presto, _compartido, _perdono, _adelanto),
}


@dataclass
class Deudas:
    """Lo de deudas que se mide de cada persona."""

    debe: Decimal
    le_deben: Decimal
    pendientes: Decimal
    libre: Decimal
    cuotas_prestamos: Decimal
    ingresos: Decimal
    gastos: Decimal
    neto: Decimal
    saldo_galicia: Decimal
    con_atraso: int


def _medir_deudas(db: Session, p: Persona) -> Deudas:
    u = p.usuario
    res = resumen_deudas(db, u.id, hoy=HOY)
    ars = pagos_proximos_service.calcular_disponible_libre(
        db=db, usuario=u, fecha_fin_ciclo=FIN_CICLO, hoy=HOY
    )["ars"]
    analisis = obtener_resumen_con_deudas(db, u, cantidad_ciclos=2, hoy=HOY)
    serie = analisis["serie_ciclos"]
    linea = analisis["deudas"]
    db.refresh(p.galicia)
    return Deudas(
        debe=res.total_debes.get("ARS", CERO),
        le_deben=res.total_te_deben.get("ARS", CERO),
        pendientes=D(str(ars["deudas_pendientes"])),
        libre=D(str(ars["saldo_disponible"])),
        cuotas_prestamos=calcular_compromisos_mensuales(db, u, moneda=Moneda.ARS).prestamos,
        ingresos=sum((D(str(c["ingresos"])) for c in serie), CERO),
        gastos=sum((D(str(c["gastos"])) for c in serie), CERO),
        neto=D(str(linea["neto"])) if linea else CERO,
        saldo_galicia=D(str(p.galicia.saldo_actual)),
        con_atraso=res.con_atraso,
    )


@pytest.fixture(name="personas")
def personas_fixture(db: Session) -> dict[str, tuple[Persona, Medicion, Deudas]]:
    tasa_bcra(db, "66", HOY)
    salida = {}
    for clave, pasos in CASOS.items():
        p = armar(db, clave, set())
        for paso in pasos:
            paso(db, p)
        db.commit()
        salida[clave] = (p, medir(db, p), _medir_deudas(db, p))
    return salida


def test_pd1_paridad_y_saldos(db, personas):
    """PD1: la plata para gastar es la misma en todos lados y cada saldo es igual al teórico."""
    for clave, (p, m, d) in personas.items():
        assert len({m.disponible_ars, m.inicio_ars, m.contexto_ars, m.fin_de_mes_hoy}) == 1, f"{clave}: {m}"
        teorico = D(str(calcular_saldo_teorico(db, p.galicia.id, hasta=HOY))).quantize(D("0.01"))
        assert d.saldo_galicia == teorico, clave
        assert d.libre == m.disponible_ars - d.pendientes, clave  # sin tarjeta ni suscripciones
        assert d.libre == m.permitirse_libre, clave


def test_pd2_la_base_no_tiene_nada_de_deudas(personas):
    """PD2: sin deudas, todo en cero y la plata de siempre."""
    _p, m, d = personas["base"]
    assert m.disponible_ars == BASE_GALICIA + BASE_EFECTIVO
    assert (d.debe, d.le_deben, d.pendientes, d.cuotas_prestamos, d.gastos, d.ingresos, d.neto) == (CERO,) * 7


def test_pd3_prestamo_del_banco(personas):
    """PD3: lo recibido no es ingreso; solo el costo de la cuota que salió es gasto."""
    _p, _m, d = personas["prestamo"]
    base = personas["base"][2]
    assert d.saldo_galicia == base.saldo_galicia + D("600000") - PLAN[0].total
    assert (d.ingresos, d.gastos) == (CERO, PLAN[0].costo)
    assert d.debe == D("600000") - PLAN[0].capital
    assert d.cuotas_prestamos == PLAN[1].total  # la próxima vence el 10/01: no es de este mes
    assert d.pendientes == CERO


def test_pd4_cuota_sin_pagar(personas):
    """PD4: la cuota que no se pagó vuelve a la cuenta, queda con atraso y se descuenta de lo libre."""
    _p, m, d = personas["sin_pagar"]
    pagada = personas["prestamo"][2]
    assert d.saldo_galicia == pagada.saldo_galicia + PLAN[0].total
    assert (d.con_atraso, d.pendientes, d.gastos) == (1, PLAN[0].total, CERO)
    # Pagarla o no da la misma plata libre: la deuda no se puede "gastar"
    assert d.libre == pagada.libre
    assert m.disponible_ars == BASE_GALICIA + BASE_EFECTIVO + D("600000")


def test_pd5_le_prestaron(personas):
    """PD5: sube la cuenta, no es ingreso ni gasto y lo que falta con fecha del mes se descuenta."""
    _p, m, d = personas["le_prestaron"]
    base = personas["base"][1]
    assert m.disponible_ars == base.disponible_ars + D("70000")
    assert (d.debe, d.pendientes) == (D("70000"), D("70000"))
    assert (d.ingresos, d.gastos, d.neto) == (CERO, CERO, D("70000"))
    assert d.libre == base.disponible_ars  # lo que hay que devolver no es plata propia


def test_pd6_presto(personas):
    """PD6: prestar baja la cuenta y no es gasto; lo que le deben no suma a lo libre (P4)."""
    _p, m, d = personas["presto"]
    base = personas["base"][1]
    assert m.disponible_ars == base.disponible_ars - D("80000")
    assert (d.le_deben, d.debe, d.gastos, d.neto) == (D("80000"), CERO, CERO, D("-80000"))
    assert d.libre == m.disponible_ars


def test_pd7_gasto_compartido(personas):
    """PD7: sale todo de la cuenta, pero solo su parte es gasto."""
    _p, m, d = personas["compartido"]
    assert m.disponible_ars == personas["base"][1].disponible_ars - D("60000")
    assert (d.gastos, d.le_deben, d.neto) == (D("20000"), D("40000"), D("-40000"))


def test_pd8_perdono(personas):
    """PD8: lo perdonado pasa a gasto, la cuenta no se mueve otra vez y no le deben nada."""
    _p, m, d = personas["perdono"]
    assert m.disponible_ars == personas["base"][1].disponible_ars - D("25000")
    assert (d.gastos, d.le_deben) == (D("25000"), CERO)


def test_pd9_adelanto_y_descubierto(personas):
    """PD9: el adelanto se debe y no es ingreso; el descubierto ya está en el saldo, no se resta dos veces."""
    _p, m, d = personas["adelanto"]
    assert m.disponible_ars == personas["base"][1].disponible_ars + D("200000")
    assert (d.ingresos, d.debe, d.pendientes) == (CERO, D("200000"), CERO)  # se descuenta el 1/1
    assert ADELANTO.fecha_vencimiento == date(2027, 1, 1)
    _p, m, d = personas["descubierto"]
    assert (d.saldo_galicia, d.debe, d.pendientes) == (D("-40000"), D("40000"), CERO)
    assert m.disponible_ars == BASE_EFECTIVO - D("40000")
    assert d.libre == m.disponible_ars


def test_pd10_todo_junto_es_la_suma_de_los_casos(personas):
    """PD10: la persona con todo da la suma de lo que cambia cada caso contra la base."""
    base_m, base_d = personas["base"][1], personas["base"][2]
    _p, m, d = personas["todo"]
    partes = [personas[k] for k in ("prestamo", "le_prestaron", "presto", "compartido", "perdono", "adelanto")]
    assert m.disponible_ars == base_m.disponible_ars + sum(
        (x[1].disponible_ars - base_m.disponible_ars for x in partes), CERO
    )
    for campo in ("debe", "le_deben", "pendientes", "libre", "cuotas_prestamos", "gastos", "ingresos",
                  "neto", "saldo_galicia"):
        suma = sum((getattr(x[2], campo) - getattr(base_d, campo) for x in partes), CERO)
        assert getattr(d, campo) == getattr(base_d, campo) + suma, campo
