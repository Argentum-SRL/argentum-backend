"""
Editar un pago del resumen de la tarjeta: monto, fecha, cuenta y descripción.

Regla: la deuda es siempre lo comprado menos lo que dicen hoy los pagos cargados. Editar un pago mueve la deuda
lo mismo que mueve la cuenta. Cambiar otra cosa que no sea el monto no toca la deuda.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import (
    EstadoVerificacionTransaccion, MetodoPago, OrigenTransaccion, TipoTransaccion, Transaccion,
)
from app.schemas.transaccion import TransaccionUpdate
from app.services import transaccion_service
from tests.test_pago_resumen_adelantado import db_fixture, setup_sqlite_compat
from tests.test_pagos_parciales_resumen import ARS, USD, Caso, _hoy_fijo
from tests.test_pagos_resumen_borrar import _indice_como_en_postgres

_ = (db_fixture, setup_sqlite_compat, _hoy_fijo, _indice_como_en_postgres)  # fixtures compartidas
D = Decimal
MONEDAS = pytest.mark.parametrize("moneda", [ARS, USD], ids=["pesos", "dolares"])
COMO = pytest.mark.parametrize("web", [False, True], ids=["solo_lo_que_cambia", "como_la_web"])


def editar(caso: Caso, pago, web=False, **cambios):
    """La web manda siempre todos los campos y, si no es con crédito, la tarjeta vacía."""
    if web:
        cambios = {
            "tipo": TipoTransaccion.EGRESO, "monto": pago.monto, "moneda": pago.moneda, "fecha": pago.fecha,
            "descripcion": pago.descripcion, "categoria_id": pago.categoria_id,
            "subcategoria_id": pago.subcategoria_id, "billetera_id": pago.billetera_id,
            "metodo_pago": MetodoPago.DEBITO, "tarjeta_id": None, **cambios,
        }
    if "monto" in cambios:
        cambios["monto"] = D(cambios["monto"])
    return transaccion_service.actualizar_transaccion(caso.db, caso.u.id, pago.id, TransaccionUpdate(**cambios))


def salio(caso: Caso, moneda=ARS):
    caso.db.expire_all()
    return D("90000000") - D(caso.cuentas[moneda].saldo_actual)


def cuotas_de(caso: Caso):
    return (
        caso.db.query(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .filter(GrupoCuotas.tarjeta_id == caso.t.id).order_by(Cuota.fecha_vencimiento).all()
    )


def fechas_compras(caso: Caso):
    caso.db.expire_all()
    return [c.transaccion.fecha for c in cuotas_de(caso)]


# ---------------------------------------------------------------- monto

# compras por resumen, pagos (resumen, monto), cuál se edita, monto nuevo, deuda que queda
MONTOS = {
    "ejemplo_del_reporte": (["100000"], [(0, "40000")], 0, "50000", "50000"),
    "bajar": (["100000"], [(0, "40000")], 0, "20000", "80000"),
    "subir_hasta_pagar_todo": (["100000"], [(0, "40000")], 0, "100000", "0"),
    "bajar_desde_pagado_todo": (["100000"], [(0, "100000")], 0, "40000", "60000"),
    "centavos": (["100.01"], [(0, "33.33")], 0, "33.34", "66.67"),
    "un_centavo": (["100000"], [(0, "40000")], 0, "0.01", "99999.99"),
    "sube_el_primero": (["100000", "100000"], [(0, "40000"), (1, "40000")], 0, "50000", "110000"),
    "baja_el_primero": (["100000", "100000"], [(0, "40000"), (1, "40000")], 0, "10000", "150000"),
    "sube_el_ultimo": (["100000", "100000"], [(0, "40000"), (1, "40000")], 1, "90000", "70000"),
    "baja_el_ultimo": (["100000", "100000"], [(0, "40000"), (1, "160000")], 1, "100000", "60000"),
    "mismo_resumen_el_primero": (["100000"], [(0, "40000"), (0, "30000")], 0, "60000", "10000"),
    "mismo_resumen_el_segundo": (["100000"], [(0, "40000"), (0, "30000")], 1, "60000", "0"),
    "el_del_medio": (["100000"] * 3, [(0, "40000"), (1, "40000"), (2, "40000")], 1, "70000", "150000"),
    "el_primero_de_tres": (["100000"] * 3, [(0, "40000"), (1, "40000"), (2, "40000")], 0, "5000", "215000"),
    "lo_que_sobra_pasa_al_resumen_siguiente": (
        ["100000", "100000"], [(0, "40000"), (1, "50000"), (0, "10000")], 0, "45000", "95000"),
    "el_primero_cubria_todo": (["100000", "100000"], [(0, "100000"), (1, "100000")], 0, "70000", "30000"),
}


@COMO
@MONEDAS
@pytest.mark.parametrize("nombre", list(MONTOS))
def test_cambiar_el_monto(db: Session, nombre, moneda, web):
    compras, pagos, cual, nuevo, deuda = MONTOS[nombre]
    caso = Caso(db)
    for n, monto in enumerate(compras):
        caso.compra(n, monto, moneda)
    inicio = caso.foto()
    hechos = [caso.pagar(r, m, moneda) for r, m in pagos]
    antes = caso.foto()
    original = hechos[cual].monto
    editar(caso, hechos[cual], web, monto=nuevo)
    assert caso.deuda(moneda) == D(deuda)
    assert salio(caso, moneda) == sum((D(c) for c in compras), D(0)) - D(deuda)
    assert all(m > 0 for _r, m in caso.saldos(moneda))
    editar(caso, hechos[cual], web, monto=original)
    assert (caso.deuda(moneda), salio(caso, moneda)) == (antes[2 if moneda == ARS else 3], sum(D(m) for _r, m in pagos))
    for hecho in hechos:
        caso.borrar(hecho)
    assert caso.foto() == inicio


@pytest.mark.parametrize("nuevo", ["20000", "50000"])
def test_editar_y_despues_pagar_lo_que_falta(db: Session, nuevo):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "30000")
    editar(caso, caso.pagar(0, "40000"), monto=nuevo)
    ultimo = caso.pagar(1)
    assert D(ultimo.monto) == D("130000") - D(nuevo)
    assert ultimo.monto_diferencia is None
    assert (caso.deuda(), caso.saldos(), salio(caso)) == (0, [], D("130000"))


@MONEDAS
def test_sube_y_el_pago_posterior_pasa_a_su_resumen(db: Session, moneda):
    """La compra tarde del resumen 0 la había pagado el pago del 1. Si ahora la paga el del 0, esa plata va al 1."""
    caso = Caso(db)
    caso.compra(0, "100000", moneda)
    pago = caso.pagar(0, "100000", moneda)
    caso.compra(0, "20000", moneda)
    caso.compra(1, "100000", moneda)
    caso.pagar(1, "60000", moneda)
    editar(caso, pago, monto="110000")
    assert (caso.deuda(moneda), salio(caso, moneda)) == (D("50000"), D("170000"))
    antes = caso.foto()
    with pytest.raises(HTTPException):
        editar(caso, pago, monto="120000.01")
    assert caso.foto() == antes


# compras, pagos, cuál se edita, monto que no entra, cuánto sobra
DE_MAS = {
    "pagado_todo": (["100000"], [(0, "100000")], 0, "105000", "5.000"),
    "pagado_en_parte": (["100000"], [(0, "40000")], 0, "100000.01", "0,01"),
    "sobra_en_un_pago_posterior": (["100000", "100000"], [(0, "40000"), (1, "160000")], 0, "50000", "10.000"),
    "no_paga_resumenes_que_vienen": (["100000", "100000"], [(0, "40000")], 0, "150000", "50.000"),
}


@COMO
@pytest.mark.parametrize("nombre", list(DE_MAS))
def test_no_deja_subir_por_encima_de_lo_que_se_debia(db: Session, nombre, web):
    """La persona elige qué fue la diferencia al cargar el pago de nuevo. No cambia nada."""
    compras, pagos, cual, nuevo, sobra = DE_MAS[nombre]
    caso = Caso(db)
    for n, monto in enumerate(compras):
        caso.compra(n, monto)
    hechos = [caso.pagar(r, m) for r, m in pagos]
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        editar(caso, hechos[cual], web, monto=nuevo)
    assert error.value.status_code == 400
    assert sobra in error.value.detail and "cargalo de nuevo" in error.value.detail
    assert caso.foto() == antes
    assert D(hechos[cual].monto) == D(pagos[cual][1])


@MONEDAS
@pytest.mark.parametrize("accion", ["editar", "borrar"])
def test_devolucion_tarde_no_se_gasta_al_rehacer(db: Session, accion, moneda):
    """La devolución llegó con el resumen ya pagado: queda a favor para el que viene, también si se toca un pago."""
    caso = Caso(db)
    caso.compra(0, "100000", moneda)
    caso.compra(1, "100000", moneda)
    primero = caso.pagar(0, "10000", moneda)
    caso.pagar(0, "90000", moneda)
    caso.compra(0, "-25000", moneda)
    if accion == "editar":
        editar(caso, primero, monto="9000")
        assert caso.deuda(moneda) == D("76000")
    else:
        caso.borrar(primero)
        assert caso.deuda(moneda) == D("85000")
    ultimo = caso.pagar(1, moneda=moneda)
    assert D(ultimo.monto) == D("76000" if accion == "editar" else "85000")
    assert caso.deuda(moneda) == 0


@MONEDAS
def test_devolucion_que_uso_un_pago_posterior(db: Session, moneda):
    """La devolución del resumen 1 la usó el pago del 2. Al rehacer todo, el pago del 1 no la gasta de más."""
    caso = Caso(db)
    for n in range(3):
        caso.compra(n, "100000", moneda)
    primero = caso.pagar(0, "90000", moneda)
    caso.pagar(1, "105000", moneda)
    caso.compra(1, "-25000", moneda)
    caso.pagar(2, "75000", moneda)
    assert caso.deuda(moneda) == D("5000")
    editar(caso, primero, monto="80000")
    assert caso.deuda(moneda) == D("15000")
    editar(caso, primero, monto="95000")
    assert caso.deuda(moneda) == 0
    caso.borrar(primero)
    assert caso.deuda(moneda) == D("95000")


@MONEDAS
@pytest.mark.parametrize("accion", ["borrar", "bajar"])
@pytest.mark.parametrize("cual", range(4), ids=["el_40000", "el_90000", "el_5000", "el_100000"])
def test_dos_saldos_saldados_del_mismo_resumen(db: Session, cual, accion, moneda):
    """El resumen 0 dejó dos saldos (una compra se cargó tarde) y los dos se terminaron de pagar después."""
    caso = Caso(db)
    for n in range(3):
        caso.compra(n, "100000", moneda)
    pagos = [caso.pagar(0, "40000", moneda), caso.pagar(1, "90000", moneda)]
    caso.compra(0, "20000", moneda)
    pagos += [caso.pagar(0, "5000", moneda), caso.pagar(2, "100000", moneda)]
    assert caso.deuda(moneda) == D("85000")
    monto = D(pagos[cual].monto)
    if accion == "borrar":
        caso.borrar(pagos.pop(cual))
        assert caso.deuda(moneda) == D("85000") + monto
    else:
        editar(caso, pagos[cual], monto=monto - 1000)
        assert caso.deuda(moneda) == D("86000")
    assert salio(caso, moneda) == D("320000") - caso.deuda(moneda)
    for pago in pagos:
        caso.borrar(pago)
    assert (caso.deuda(moneda), caso.saldos(moneda), salio(caso, moneda)) == (D("320000"), [], 0)


@pytest.mark.parametrize("antes_del_pago", [False, True])
def test_la_devolucion_cuenta_para_saber_cuanto_se_debe(db: Session, antes_del_pago):
    """Compra de 100.000 y devolución de 25.000: el pago puede llegar a 75.000, no más."""
    caso = Caso(db)
    caso.compra(0, "100000")
    if antes_del_pago:
        caso.compra(0, "-25000")
    pago = caso.pagar(0, "40000")
    if not antes_del_pago:
        caso.compra(0, "-25000")
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        editar(caso, pago, monto="80000")
    assert "5.000" in error.value.detail
    assert caso.foto() == antes
    editar(caso, pago, monto="75000")
    assert (caso.deuda(), salio(caso)) == (0, D("75000"))


def test_un_pago_que_ya_estaba_de_mas_se_puede_bajar(db: Session):
    """Editado antes de este control: 105.000 para una deuda de 100.000."""
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "100000")
    pago.monto = D("105000")
    db.commit()
    editar(caso, pago, monto="102000")
    assert caso.deuda() == 0
    editar(caso, pago, monto="90000")
    assert caso.deuda() == D("10000")


def test_pago_sin_confirmar_no_toca_la_deuda(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.pagar(0, "40000")
    pendiente = Transaccion(
        id=uuid4(), usuario_id=caso.u.id, tipo=TipoTransaccion.EGRESO, monto=D("60000"), moneda=ARS,
        fecha=caso.vencs[0], descripcion="Pago", categoria_id=caso.cat.id, metodo_pago=MetodoPago.DEBITO,
        billetera_id=caso.cuentas[ARS].id, tarjeta_id=caso.t.id, origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE, pago_resumen_vencimiento=caso.vencs[0],
    )
    db.add(pendiente)
    db.commit()
    antes = caso.foto()
    editar(caso, pendiente, monto="70000")
    assert caso.foto() == antes


# ---------------------------------------------------------------- lo que no es el monto

@COMO
def test_cambiar_solo_la_descripcion_no_mueve_nada(db: Session, web):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    pago = caso.pagar(0, "40000")
    caso.pagar(1, "40000")
    antes = caso.foto()
    editar(caso, pago, web, descripcion="Visa de noviembre")
    assert caso.foto() == antes
    assert (pago.descripcion, pago.tarjeta_id) == ("Visa de noviembre", caso.t.id)


@COMO
def test_cambiar_la_fecha(db: Session, web):
    """Las compras pagadas antes de vencer figuran el día del pago; si no, el día que vencen."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    venc = caso.vencs[0]
    pago = caso.pagar(0, "40000")
    antes = caso.saldos(), caso.deuda(), salio(caso)
    for fecha, compra in ((venc - timedelta(days=5), venc - timedelta(days=5)), (venc + timedelta(days=3), venc),
                          (venc - timedelta(days=2), venc - timedelta(days=2)), (venc, venc)):
        editar(caso, pago, web, fecha=fecha)
        assert (caso.saldos(), caso.deuda(), salio(caso)) == antes
        assert fechas_compras(caso) == [compra, caso.vencs[1]]
        assert pago.tarjeta_id == caso.t.id
    caso.borrar(pago)
    assert (caso.deuda(), fechas_compras(caso)) == (D("200000"), caso.vencs[:2])


@COMO
def test_cambiar_fecha_y_monto_juntos(db: Session, web):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "40000")
    editar(caso, pago, web, monto="50000", fecha=caso.vencs[0] - timedelta(days=4))
    assert (caso.deuda(), salio(caso)) == (D("50000"), D("50000"))
    assert fechas_compras(caso) == [caso.vencs[0] - timedelta(days=4)]


@COMO
@pytest.mark.parametrize("monto", ["40000", "55000"])
def test_cambiar_la_cuenta(db: Session, web, monto):
    caso = Caso(db)
    caso.compra(0, "100000")
    otra = Billetera(
        id=uuid4(), usuario_id=caso.u.id, nombre="Otra", moneda=ARS, saldo_inicial=D("500000"),
        saldo_actual=D("500000"), es_efectivo=False, es_inversion=False, fecha_saldo=date(2020, 1, 1),
    )
    db.add(otra)
    db.commit()
    editar(caso, caso.pagar(0, "40000"), web, billetera_id=otra.id, monto=monto)
    assert (salio(caso), D(otra.saldo_actual)) == (0, D("500000") - D(monto))
    assert caso.deuda() == D("100000") - D(monto)


@COMO
def test_pago_en_pesos_de_dolares_sigue_pagando_los_mismos_dolares(db: Session, web):
    """Se corrigen los pesos que cobró el banco: los dólares pagados son los mismos."""
    caso = Caso(db)
    caso.compra(0, "100", USD)
    pago = caso.pagar(0, "40", USD, pesificar=True, cotizacion_personalizada=D("1000"))
    antes, pesos = caso.foto()[:6], salio(caso)
    editar(caso, pago, web, monto=D(pago.monto) + 500)
    assert caso.foto()[:6] == antes
    assert (caso.deuda(USD), salio(caso)) == (D("60"), pesos + 500)


# ---------------------------------------------------------------- pagos que ya perdieron la tarjeta

@pytest.mark.parametrize("accion", ["borrar_el_primero", "editar_el_primero", "editar_el_mismo"])
def test_pago_que_quedo_sin_tarjeta(db: Session, accion):
    """Un pago editado antes desde la web pudo quedar sin tarjeta. Su plata tiene que seguir contando."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    primero, segundo = caso.pagar(0, "40000"), caso.pagar(1, "40000")
    segundo.tarjeta_id = None
    db.commit()
    if accion == "borrar_el_primero":
        caso.borrar(primero)
        assert caso.deuda() == D("160000")
    elif accion == "editar_el_primero":
        editar(caso, primero, monto="50000")
        assert caso.deuda() == D("110000")
    else:
        editar(caso, segundo, monto="50000")
        assert caso.deuda() == D("110000")
    assert salio(caso) == D("200000") - caso.deuda()


# ---------------------------------------------------------------- todo mezclado

def mezclar_con_ediciones(db: Session, semilla: int, con_devoluciones=False):
    azar = random.Random(semilla)
    caso = Caso(db, azar.choice([5, 15, 20, 29, 31]), azar.choice([1, 10, 11, 28, 31]),
                date(azar.choice([2026, 2027, 2028]), azar.randint(1, 12), 1))
    comprado, vivos = {ARS: D(0), USD: D(0)}, []

    def falta(moneda, resumen):
        """Lo más que se puede sumar a un pago de ese resumen sin pagar de más en ninguno."""
        saldos = caso.saldos(moneda)
        return min(
            caso.deuda(moneda, r) - sum((m for n, m in saldos if n > r), D(0)) for r in range(resumen, len(caso.vencs))
        )

    def controlar():
        for moneda, cuenta in caso.cuentas.items():
            pagado = sum((v[2] for v in vivos if v[1] == moneda), D(0))
            assert caso.deuda(moneda) == comprado[moneda] - pagado
            assert all(m > 0 for _r, m in caso.saldos(moneda))
            db.expire_all()
            assert D(cuenta.saldo_actual) == D("90000000") - pagado

    for _paso in range(azar.randint(10, 24)):
        accion, moneda, resumen = azar.choice("CCPPPEEEB"), azar.choice([ARS, ARS, USD]), azar.randrange(5)
        if accion == "C":
            monto, cuotas = D(azar.randint(1, 1_000_000)) / 100, azar.choice([1, 1, 3])
            if con_devoluciones and azar.random() < 0.3:
                monto = -(monto / azar.choice([1, 10])).quantize(D("0.01")) or D("-0.01")
            caso.compra(resumen, monto, moneda, cuotas)
            comprado[moneda] += monto * cuotas
        elif accion == "P":
            debe = caso.deuda(moneda, resumen)
            if debe <= 0 or any(r > resumen for r, _m in caso.saldos(moneda)):
                continue
            monto = (debe * D(azar.choice([5, 20, 40, 60, 100])) / 100).quantize(D("0.01")) or D("0.01")
            vivos.append([caso.pagar(resumen, monto, moneda), moneda, monto, resumen])
        elif accion == "E" and vivos:
            v = azar.choice(vivos)
            tope = v[2] + max(falta(v[1], v[3]), D(0))
            viejo, antes = v[2], caso.foto()
            v[2] = (tope * D(azar.choice([1, 25, 50, 80, 100])) / 100).quantize(D("0.01")) or D("0.01")
            fecha = caso.vencs[v[3]] - timedelta(days=azar.choice([0, 0, 3]))
            try:
                editar(caso, v[0], azar.random() < 0.5, monto=v[2], fecha=fecha)
            except HTTPException:
                assert con_devoluciones and v[2] > viejo and caso.foto() == antes
                v[2] = viejo
        elif accion == "B" and vivos:
            caso.borrar(vivos.pop(azar.randrange(len(vivos)))[0])
        controlar()
    while vivos:
        caso.borrar(vivos.pop(azar.randrange(len(vivos)))[0])
        controlar()
    assert fechas_compras(caso) == [c.fecha_vencimiento for c in cuotas_de(caso)]


@pytest.mark.parametrize("semilla", [*range(40), 1072, 2014])
def test_cualquier_orden_con_ediciones(db: Session, semilla):
    mezclar_con_ediciones(db, semilla)


@pytest.mark.parametrize("semilla", [*range(40), 3029])
def test_cualquier_orden_con_ediciones_y_devoluciones(db: Session, semilla):
    mezclar_con_ediciones(db, semilla, con_devoluciones=True)
