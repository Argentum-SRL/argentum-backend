"""
Editar un pago del resumen a más de lo que se debía: la persona elige qué fue la diferencia.

Regla: queda igual que si se hubiera cargado así. El pago cubre lo que se debía y lo demás es un movimiento aparte
(cargos del banco, intereses o compras que faltaban). Si el total baja, la diferencia se achica o se va sola.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import itertools
import random
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import Billetera
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.services import pago_resumen_editar_service, transaccion_service
from tests.test_pago_resumen_adelantado import db_fixture, setup_sqlite_compat
from tests.test_pago_resumen_editar import MONEDAS, cuotas_de, editar, fechas_compras, salio
from tests.test_pagos_parciales_resumen import ARS, USD, Caso, _hoy_fijo
from tests.test_pagos_resumen_borrar import _indice_como_en_postgres

_ = (db_fixture, setup_sqlite_compat, _hoy_fijo, _indice_como_en_postgres)  # fixtures compartidas
D = Decimal


def total(caso: Caso, pago, monto, **cambios):
    """Como la pantalla nueva: manda lo que se pagó en total y, si elige, qué fue la diferencia."""
    return editar(caso, pago, tipo=TipoTransaccion.EGRESO, tarjeta_id=None, metodo_pago=MetodoPago.DEBITO,
                  descripcion=pago.descripcion, fecha=cambios.pop("fecha", pago.fecha),
                  monto_total_pago=D(monto), **cambios)


def diferencias(caso: Caso, pago):
    caso.db.expire_all()
    return caso.db.query(Transaccion).filter(Transaccion.pago_origen_id == pago.id).all()


def partes(caso: Caso, pago):
    """(lo que bajó la deuda, lo que quedó como diferencia)"""
    difs = diferencias(caso, pago)
    assert len(difs) <= 1
    return D(pago.monto), sum((D(d.monto) for d in difs), D(0))


def como_quedo(caso: Caso, pago):
    """Lo que ve la persona del pago y su diferencia, sin los ids."""
    difs = [(d.descripcion, D(d.monto), d.moneda, d.fecha, d.categoria_id, d.subcategoria_id, d.billetera_id,
             d.tarjeta_id, d.metodo_pago, d.tipo, d.estado_verificacion, d.pago_resumen_vencimiento, d.saldo_aplicado)
            for d in diferencias(caso, pago)]
    return D(pago.monto), difs, caso.saldos(ARS), caso.saldos(USD), caso.deuda(ARS), caso.deuda(USD)


ELECCIONES = pytest.mark.parametrize("tipo", ["cargos_banco", "intereses", "compras_no_cargadas"])


def eleccion(caso: Caso, tipo):
    extra = {"diferencia_categoria_id": caso.cat.id} if tipo == "compras_no_cargadas" else {}
    return {"diferencia_tipo": tipo, **extra}


@ELECCIONES
@MONEDAS
def test_queda_igual_que_si_se_hubiera_cargado_asi(db: Session, tipo, moneda):
    """Cargó 100.000 y era 105.000."""
    caso = Caso(db)
    caso.compra(0, "100000", moneda)
    bien = caso.pagar(0, "105000", moneda, **eleccion(caso, tipo))
    esperado = como_quedo(caso, bien)
    caso.borrar(bien)
    pago = caso.pagar(0, "100000", moneda)
    solo_pago = caso.foto()
    total(caso, pago, "105000", **eleccion(caso, tipo))
    assert como_quedo(caso, pago) == esperado
    assert partes(caso, pago) == (D("100000"), D("5000"))
    assert (caso.deuda(moneda), salio(caso, moneda), pago.tarjeta_id) == (0, D("105000"), caso.t.id)
    # Y si después era 100.000, los 5.000 se deshacen solos
    total(caso, pago, "100000")
    assert partes(caso, pago) == (D("100000"), 0)
    assert caso.foto() == solo_pago


# compras, pagos, cuál se edita, total nuevo, (pago, diferencia), deuda que queda
SUBIR = {
    "pagado_todo": (["100000"], [(0, "100000")], 0, "105000", ("100000", "5000"), "0"),
    "pagado_en_parte": (["100000"], [(0, "40000")], 0, "100000.01", ("100000", "0.01"), "0"),
    "entra_justo": (["100000"], [(0, "40000")], 0, "100000", ("100000", "0"), "0"),
    "el_que_sobra_es_uno_posterior": (
        ["100000", "100000"], [(0, "40000"), (1, "160000")], 0, "50000", ("40000", "10000"), "0"),
    "no_paga_resumenes_que_vienen": (
        ["100000", "100000"], [(0, "40000")], 0, "150000", ("100000", "50000"), "100000"),
    "dos_pagos_del_mismo_resumen": (
        ["100000"], [(0, "40000"), (0, "30000")], 0, "90000", ("70000", "20000"), "0"),
}


@MONEDAS
@pytest.mark.parametrize("nombre", list(SUBIR))
def test_subir(db: Session, nombre, moneda):
    compras, pagos, cual, nuevo, (pago_, dif), deuda = SUBIR[nombre]
    caso = Caso(db)
    for n, monto in enumerate(compras):
        caso.compra(n, monto, moneda)
    hechos = [caso.pagar(r, m, moneda) for r, m in pagos]
    antes, otros = caso.foto(), [D(m) for n, (_r, m) in enumerate(pagos) if n != cual]
    total(caso, hechos[cual], nuevo)
    assert partes(caso, hechos[cual]) == (D(pago_), D(dif))
    # El pago que la persona no tocó sigue igual
    assert [D(h.monto) for n, h in enumerate(hechos) if n != cual] == otros
    assert all(not diferencias(caso, h) for n, h in enumerate(hechos) if n != cual)
    assert caso.deuda(moneda) == D(deuda)
    assert salio(caso, moneda) == D(nuevo) + sum(otros, D(0))
    if D(pago_) == D(pagos[cual][1]):
        assert caso.foto()[:6] == antes[:6]  # la deuda no se tocó: solo se sumó la diferencia
    total(caso, hechos[cual], pagos[cual][1])
    assert (caso.deuda(moneda), salio(caso, moneda)) == (antes[2 if moneda == ARS else 3], sum(D(m) for _r, m in pagos))
    assert not diferencias(caso, hechos[cual])


@pytest.mark.parametrize("nuevo, espera", [
    ("107000", ("100000", "7000")), ("103000", ("100000", "3000")), ("100000.01", ("100000", "0.01")),
    ("100000", ("100000", "0")), ("90000", ("90000", "0")), ("105000", ("100000", "5000")),
])
def test_cambiar_un_pago_que_ya_tiene_diferencia(db: Session, nuevo, espera):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "105000", diferencia_tipo="intereses")
    dif = diferencias(caso, pago)[0]
    dif.descripcion = "Lo del banco"
    db.commit()
    total(caso, pago, nuevo)
    assert partes(caso, pago) == tuple(D(x) for x in espera)
    assert (caso.deuda(), salio(caso)) == (D("100000") - D(espera[0]), D(nuevo))
    for d in diferencias(caso, pago):  # sin elegir de nuevo, sigue siendo lo que era
        assert (d.id, d.descripcion) == (dif.id, "Lo del banco")
        assert pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id).diferencia_tipo == "intereses"


@ELECCIONES
def test_cambiar_solo_que_fue_la_diferencia(db: Session, tipo):
    caso = Caso(db)
    caso.compra(0, "100000")
    bien = caso.pagar(0, "105000", **eleccion(caso, tipo))
    esperado = como_quedo(caso, bien)
    caso.borrar(bien)
    for otra in ("cargos_banco", "intereses", "compras_no_cargadas"):
        pago = caso.pagar(0, "105000", **eleccion(caso, otra))
        total(caso, pago, "105000", **eleccion(caso, tipo))
        assert como_quedo(caso, pago) == esperado
        assert salio(caso) == D("105000")
        caso.borrar(pago)
        assert (caso.deuda(), salio(caso)) == (D("100000"), 0)


def test_guardar_sin_cambiar_nada_no_toca_nada(db: Session):
    """También si después se cargó una compra tarde: los 5.000 siguen siendo lo que la persona dijo."""
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "105000")
    caso.compra(0, "20000")
    antes, dif = caso.foto(), diferencias(caso, pago)[0].id
    total(caso, pago, "105000", diferencia_tipo="cargos_banco")
    editar(caso, pago, monto_total_pago=D("105000"), descripcion="Visa de noviembre")
    assert caso.foto() == antes
    assert [d.id for d in diferencias(caso, pago)] == [dif]
    assert pago.descripcion == "Visa de noviembre"


@pytest.mark.parametrize("nuevo, espera", [("100000", ("100000", "5000")), ("90000", ("90000", "5000")),
                                           ("102000", ("100000", "7000"))])
def test_si_llega_solo_monto_es_el_del_movimiento(db: Session, nuevo, espera):
    """La web de antes muestra 100.000 y manda siempre ese monto: guardar otra cosa no puede llevarse la diferencia."""
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "105000")
    editar(caso, pago, web=True, monto=nuevo)
    assert partes(caso, pago) == tuple(D(x) for x in espera)
    assert (caso.deuda(), salio(caso)) == (D("100000") - D(espera[0]), D(espera[0]) + D(espera[1]))


@pytest.mark.parametrize("web", [False, True])
def test_por_la_api_sin_elegir_son_cargos_del_banco(db: Session, web):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "100000")
    editar(caso, pago, web, monto="105000")
    assert partes(caso, pago) == (D("100000"), D("5000"))
    assert diferencias(caso, pago)[0].descripcion.startswith("Cargos del resumen")
    assert pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id).diferencia_tipo == "cargos_banco"


def test_la_diferencia_va_con_la_cuenta_y_la_fecha_del_pago(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000", fecha=caso.vencs[0] - timedelta(days=30))
    otra = Billetera(
        id=uuid4(), usuario_id=caso.u.id, nombre="Otra", moneda=ARS, saldo_inicial=D("500000"),
        saldo_actual=D("500000"), es_efectivo=False, es_inversion=False, fecha_saldo=date(2020, 1, 1),
    )
    db.add(otra)
    db.commit()
    pago = caso.pagar(0, "105000")
    fecha = caso.vencs[0] - timedelta(days=3)
    total(caso, pago, "105000", billetera_id=otra.id, fecha=fecha)
    assert (salio(caso), D(otra.saldo_actual)) == (0, D("395000"))
    dif = diferencias(caso, pago)[0]
    assert (dif.billetera_id, dif.fecha, pago.fecha) == (otra.id, fecha, fecha)
    assert fechas_compras(caso) == [fecha]
    total(caso, pago, "107000", billetera_id=caso.cuentas[ARS].id, fecha=caso.vencs[0], diferencia_tipo="intereses")
    assert (salio(caso), D(otra.saldo_actual)) == (D("107000"), D("500000"))
    assert (caso.deuda(), partes(caso, pago)) == (0, (D("100000"), D("7000")))


def test_pago_con_fecha_que_no_llego(db: Session):
    """Todavía no salió de la cuenta: ni el pago ni la diferencia mueven el saldo."""
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "100000")
    futuro = date(2030, 6, 20)
    total(caso, pago, "105000", fecha=futuro)
    assert (salio(caso), caso.deuda()) == (0, 0)
    assert [d.fecha for d in diferencias(caso, pago)] == [futuro]
    total(caso, pago, "105000", fecha=caso.vencs[0])
    assert salio(caso) == D("105000")


def test_compras_que_faltaban_pide_la_categoria(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "100000")
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        total(caso, pago, "105000", diferencia_tipo="compras_no_cargadas")
    assert (error.value.status_code, error.value.detail) == (400, "Elegí la categoría de las compras que no cargaste.")
    assert caso.foto() == antes and not diferencias(caso, pago)
    with pytest.raises(HTTPException):  # categoría que no existe
        total(caso, pago, "105000", diferencia_tipo="compras_no_cargadas", diferencia_categoria_id=uuid4())
    db.rollback()
    assert caso.foto() == antes and not diferencias(caso, pago)
    sub = Subcategoria(id=uuid4(), categoria_id=caso.cat.id, nombre="Súper", orden=1)
    db.add(sub)
    db.commit()
    total(caso, pago, "105000", diferencia_tipo="compras_no_cargadas", diferencia_categoria_id=caso.cat.id,
          diferencia_subcategoria_id=sub.id)
    dif = diferencias(caso, pago)[0]
    assert (dif.categoria_id, dif.subcategoria_id) == (caso.cat.id, sub.id)
    visto = pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id)
    assert (visto.monto_total, visto.diferencia_monto, visto.diferencia_tipo) == (
        D("105000"), D("5000"), "compras_no_cargadas")
    assert (visto.diferencia_categoria_id, visto.diferencia_subcategoria_id) == (caso.cat.id, sub.id)
    # Si no sobra nada no hace falta la categoría
    total(caso, pago, "90000", diferencia_tipo="compras_no_cargadas")
    assert partes(caso, pago) == (D("90000"), 0)


def test_la_devolucion_cuenta_para_saber_cuanto_se_debe(db: Session):
    """Compra de 100.000 y devolución de 25.000: se deben 75.000."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(0, "-25000")
    pago = caso.pagar(0, "40000")
    total(caso, pago, "80000")
    assert (partes(caso, pago), caso.deuda(), salio(caso)) == ((D("75000"), D("5000")), 0, D("80000"))
    total(caso, pago, "75000")
    assert (partes(caso, pago), caso.deuda(), salio(caso)) == ((D("75000"), 0), 0, D("75000"))


@pytest.mark.parametrize("cual", [0, 1])
def test_lo_que_ya_estaba_a_favor_no_cuenta(db: Session, cual):
    """Con todo pagado llegó una devolución de 25.000. Lo que se suma a un pago es diferencia, entero."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    pagos = [caso.pagar(0, "100000"), caso.pagar(1, "100000")]
    caso.compra(0, "-25000")
    total(caso, pagos[cual], "150000")
    assert partes(caso, pagos[cual]) == (D("100000"), D("50000"))
    assert (caso.deuda(), salio(caso)) == (D("-25000"), D("250000"))


@pytest.mark.parametrize("cuando", ["antes", "despues"])
@pytest.mark.parametrize("de_octubre, de_noviembre", itertools.product((0, 5, 25), (0, 10, 30)))
@pytest.mark.parametrize("pagado", [40, 100])
def test_subir_un_pago_viejo_con_el_siguiente_ya_pagado(db: Session, pagado, de_octubre, de_noviembre, cuando):
    """No se debe nada y hay devoluciones, antes o después del primer pago. Lo que se suma es diferencia, entero."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    if de_octubre:
        caso.compra(0, f"-{de_octubre}000")
    if de_noviembre and cuando == "antes":
        caso.compra(1, f"-{de_noviembre}000")
    primero = min(pagado, 100 - de_octubre) * 1000
    viejo = caso.pagar(0, str(primero))
    if de_noviembre and cuando == "despues":
        caso.compra(1, f"-{de_noviembre}000")
    caso.pagar(1, str(caso.deuda()))
    assert caso.deuda() == 0
    visto = pago_resumen_editar_service.ver_pago(db, caso.u.id, viejo.id, monto_total=D(primero + 20000))
    assert visto.diferencia_monto == D("20000")
    total(caso, viejo, str(primero + 20000))
    assert (partes(caso, viejo), caso.deuda()) == ((D(primero), D("20000")), 0)
    total(caso, viejo, str(primero))
    assert (partes(caso, viejo), caso.deuda(), caso.saldos()) == ((D(primero), 0), 0, [])


def test_el_siguiente_habia_cubierto_deuda_mas_vieja(db: Session):
    """Se deben 60.000: al subir noviembre de 40.000 a 140.000 entran esos 60.000 y 40.000 son diferencia."""
    caso = Caso(db)
    for n, devuelto in enumerate(("0", "90000", "10000")):
        caso.compra(n, "100000")
        if devuelto != "0":
            caso.compra(n, f"-{devuelto}")
    noviembre = caso.pagar(1, "40000")
    caso.pagar(2, "100000")
    assert caso.deuda() == D("60000")
    total(caso, noviembre, "90000")
    assert (partes(caso, noviembre), caso.deuda()) == ((D("90000"), 0), D("10000"))
    total(caso, noviembre, "140000")
    assert (partes(caso, noviembre), caso.deuda(), salio(caso)) == ((D("100000"), D("40000")), 0, D("240000"))
    total(caso, noviembre, "40000")
    assert (partes(caso, noviembre), caso.deuda()) == ((D("40000"), 0), D("60000"))


@pytest.mark.parametrize("semilla", range(12))
def test_subir_un_pago_entre_devoluciones_grandes(db: Session, semilla):
    """Tres resúmenes de 100.000 con devoluciones de hasta 90.000: nunca es diferencia si todavía se debe."""
    azar = random.Random(semilla)
    for _ in range(12):
        caso, compras, pagos = Caso(db), [], []

        def comprar(n, miles):
            caso.compra(n, miles * 1000)
            compras.append((n, miles * 1000))

        for n in range(3):
            comprar(n, 100)
            if azar.random() < 0.6:
                comprar(n, -azar.choice([10, 30, 60, 90]))
            monto = azar.choice([20, 40, 70, 100, 130, 160]) * 1000
            if azar.random() < 0.8 and monto <= caso.deuda(ARS, n):
                pagos.append((caso.pagar(n, monto), n, monto))
            if azar.random() < 0.25:
                comprar(azar.randint(0, n), -azar.choice([10, 30]))
        if not pagos:
            continue
        pago, resumen, monto = azar.choice(pagos)
        ultimo = max(n for _p, n, _m in pagos)
        entra = min(
            sum(m for n, m in compras if n <= r and (r == ultimo or m > 0)) - sum(m for _p, n, m in pagos if n <= r)
            for r in {resumen} | {n for _p, n, _m in pagos if n > resumen}
        )
        sube = azar.choice([10, 20, 50, 100]) * 1000
        entra = min(max(entra, 0), sube)
        antes = caso.deuda()
        total(caso, pago, monto + sube)
        assert partes(caso, pago) == (monto + entra, sube - entra), (compras, pagos, sube)
        assert caso.deuda() == antes - entra


@pytest.mark.parametrize("moneda, otra", [(ARS, USD), (USD, ARS)])
def test_cambiar_la_moneda_con_el_siguiente_ya_pagado(db: Session, moneda, otra):
    """En la otra moneda se deben 60.000 que el pago de noviembre no cubrió: el pago entra y lo demás es diferencia."""
    caso = Caso(db)
    for n, devuelto in enumerate(("0", "90000", "10000")):
        caso.compra(n, "100000", otra)
        if devuelto != "0":
            caso.compra(n, f"-{devuelto}", otra)
    caso.compra(1, "100000", moneda)
    caso.pagar(2, "140000", otra)
    pago = caso.pagar(1, "100000", moneda)
    editar(caso, pago, True, monto_total_pago=D("100000"), moneda=otra, billetera_id=caso.cuentas[otra].id)
    assert partes(caso, pago) == (D("60000"), D("40000"))
    assert (caso.deuda(otra), caso.deuda(moneda)) == (0, D("100000"))


def test_lo_que_ya_estaba_de_mas_no_se_corrige_solo(db: Session):
    """Editado antes de este arreglo: 105.000 para 100.000. Solo cuenta como diferencia lo que se suma ahora."""
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    viejo, otro = caso.pagar(0, "100000"), caso.pagar(1, "40000")
    viejo.monto = D("105000")
    db.commit()
    total(caso, viejo, "105000", fecha=caso.vencs[0] - timedelta(days=1))
    assert partes(caso, viejo) == (D("105000"), 0)
    total(caso, viejo, "107000")
    assert partes(caso, viejo) == (D("105000"), D("2000"))
    total(caso, viejo, "102000")
    assert partes(caso, viejo) == (D("102000"), 0)
    # Y no ensucia la edición de otro pago
    total(caso, otro, "60000")
    assert (partes(caso, otro), caso.deuda()) == ((D("60000"), 0), D("40000"))


def test_pago_en_pesos_de_dolares_no_tiene_diferencia(db: Session):
    caso = Caso(db)
    caso.compra(0, "100", USD)
    pago = caso.pagar(0, "40", USD, pesificar=True, cotizacion_personalizada=D("1000"))
    percepcion = [(d.id, D(d.monto)) for d in diferencias(caso, pago)]
    antes, pesos = caso.foto()[:6], salio(caso)
    visto = pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id, monto_total=D(pago.monto) + 500)
    assert (visto.monto_total, visto.diferencia_monto, visto.diferencia_tipo) == (D(pago.monto) + 500, 0, None)
    total(caso, pago, D(pago.monto) + 500, diferencia_tipo="intereses")
    assert caso.foto()[:6] == antes
    assert [(d.id, D(d.monto)) for d in diferencias(caso, pago)] == percepcion
    assert salio(caso) == pesos + 500


def test_solo_un_pago_tiene_total_del_pago(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "105000")
    dif = diferencias(caso, pago)[0]
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        editar(caso, dif, monto_total_pago=D("8000"))
    assert error.value.status_code == 400 and caso.foto() == antes
    with pytest.raises(HTTPException) as error:
        pago_resumen_editar_service.ver_pago(db, caso.u.id, dif.id)
    assert error.value.status_code == 400
    # La diferencia se puede cambiar o borrar como cualquier gasto, y el pago lo sabe
    editar(caso, dif, monto="3000")
    assert pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id).monto_total == D("103000")
    transaccion_service.eliminar_transaccion(db, caso.u.id, dif.id)
    assert pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id).monto_total == D("100000")
    assert salio(caso) == D("100000")


# ---------------------------------------------------------------- cambiar la moneda del pago

def test_cambiar_la_moneda_mueve_tambien_la_diferencia(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(0, "80", USD)
    pago = caso.pagar(0, "105000")
    total(caso, pago, "100", moneda=USD, billetera_id=caso.cuentas[USD].id)
    assert partes(caso, pago) == (D("80"), D("20"))
    assert [(d.moneda, d.billetera_id) for d in diferencias(caso, pago)] == [(USD, caso.cuentas[USD].id)]
    assert (caso.deuda(ARS), caso.deuda(USD), salio(caso, ARS), salio(caso, USD)) == (D("100000"), 0, 0, D("100"))


def test_cambiar_a_una_moneda_en_la_que_no_se_debe_nada(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    pago = caso.pagar(0, "40000")
    antes = caso.foto()
    with pytest.raises(HTTPException) as error:
        total(caso, pago, "100", moneda=USD, billetera_id=caso.cuentas[USD].id)
    assert (error.value.status_code, error.value.detail) == (400, "No hay nada por pagar en dólares.")
    assert caso.foto() == antes


# ---------------------------------------------------------------- lo que pide la pantalla

def test_ver_no_cambia_nada(db: Session):
    caso = Caso(db)
    caso.compra(0, "100000")
    caso.compra(1, "100000")
    pago = caso.pagar(0, "40000")
    caso.pagar(1, "160000")
    antes = caso.foto()
    for nuevo, sobra in (("30000", 0), ("40000", 0), ("40000.01", D("0.01")), ("50000", D("10000"))):
        visto = pago_resumen_editar_service.ver_pago(db, caso.u.id, pago.id, monto_total=D(nuevo))
        assert (visto.monto_total, visto.diferencia_monto) == (D(nuevo), sobra)
        assert visto.diferencia_tipo == ("cargos_banco" if sobra else None)
        db.commit()  # lo que quede sin deshacer se guardaría acá
        assert caso.foto() == antes and not diferencias(caso, pago)


@pytest.fixture(name="web")
def web_fixture(db: Session):
    """Un cliente que entra como la persona del caso."""
    caso = Caso(db)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: caso.u
    try:
        yield caso, TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_de_punta_a_punta_por_la_api(web):
    caso, cliente = web
    caso.compra(0, "100000")
    pago = caso.pagar(0, "100000")
    url = f"/transacciones/{pago.id}"
    nada = {"monto_total": 100000.0, "moneda": "ARS", "diferencia_monto": 0.0, "diferencia_tipo": None,
            "diferencia_categoria_id": None, "diferencia_subcategoria_id": None}
    assert cliente.get(f"{url}/pago").json() == nada
    visto = cliente.get(f"{url}/pago", params={"monto_total": "105000"}).json()
    assert (visto["diferencia_monto"], visto["diferencia_tipo"]) == (5000.0, "cargos_banco")
    assert cliente.get(f"{url}/pago").json() == nada
    resp = cliente.patch(url, json={"monto_total_pago": 105000, "tarjeta_id": None, "diferencia_tipo": "intereses"})
    assert (resp.status_code, resp.json()["monto"], resp.json()["tarjeta_id"]) == (200, 100000.0, str(caso.t.id))
    visto = cliente.get(f"{url}/pago").json()
    assert (visto["monto_total"], visto["diferencia_monto"], visto["diferencia_tipo"]) == (105000.0, 5000.0, "intereses")
    assert cliente.patch(url, json={"monto_total_pago": 0}).status_code == 422
    assert cliente.patch(url, json={"diferencia_tipo": "otra cosa"}).status_code == 422
    assert cliente.patch(url, json={"monto_total_pago": 100000}).status_code == 200
    assert cliente.get(f"{url}/pago").json() == nada
    assert (caso.deuda(), salio(caso)) == (0, D("100000"))


def test_un_pago_de_otra_persona_no_se_ve(web):
    caso, cliente = web
    ajeno = Caso(caso.db)
    ajeno.compra(0, "100000")
    pago = ajeno.pagar(0, "100000")
    assert cliente.get(f"/transacciones/{pago.id}/pago").status_code == 404
    assert cliente.patch(f"/transacciones/{pago.id}", json={"monto_total_pago": 105000}).status_code == 404


# ---------------------------------------------------------------- todo mezclado

def mezclar_con_diferencias(db: Session, semilla: int, con_devoluciones=0.0):
    """Se suben y se bajan totales sin mirar si entran. La plata que sale es la suma de los totales."""
    azar = random.Random(semilla)
    caso = Caso(db, azar.choice([5, 15, 20, 29, 31]), azar.choice([1, 10, 11, 28, 31]),
                date(azar.choice([2026, 2027, 2028]), azar.randint(1, 12), 1))
    comprado, vivos = {ARS: D(0), USD: D(0)}, []  # vivos: [pago, moneda, total, resumen]
    compras = []  # (moneda, resumen, monto), una por cuota

    def lugar(moneda, resumen):
        """
        Lo más que se puede sumar a un pago de ese resumen sin pagar más que la deuda: lo comprado menos lo pagado
        hasta el último resumen con un pago. En los del medio las devoluciones no achican el lugar: pasan al siguiente.
        """
        vencs = {resumen} | {v[3] for v in vivos if v[1] == moneda and v[3] > resumen}

        def falta(r, con_devoluciones):
            return (sum((m for x, n, m in compras if x == moneda and n <= r and (con_devoluciones or m > 0)), D(0))
                    - sum((D(v[0].monto) for v in vivos if v[1] == moneda and v[3] <= r), D(0)))

        return max(D(0), min(falta(r, r == max(vencs)) for r in vencs))

    def controlar():
        for moneda, cuenta in caso.cuentas.items():
            los = [v for v in vivos if v[1] == moneda]
            for v in los:
                assert sum(partes(caso, v[0])) == v[2]
            assert caso.deuda(moneda) == comprado[moneda] - sum((D(v[0].monto) for v in los), D(0))
            assert all(m > 0 for _r, m in caso.saldos(moneda))
            assert salio(caso, moneda) == sum((v[2] for v in los), D(0))

    for _paso in range(azar.randint(10, 22)):
        accion, moneda, resumen = azar.choice("CCPPPEEEEB"), azar.choice([ARS, ARS, USD]), azar.randrange(5)
        if accion == "C":
            monto, cuotas = D(azar.randint(1, 1_000_000)) / 100, azar.choice([1, 1, 3])
            if con_devoluciones and azar.random() < con_devoluciones:
                monto = -(monto / azar.choice([1, 10])).quantize(D("0.01")) or D("-0.01")
            caso.compra(resumen, monto, moneda, cuotas)
            comprado[moneda] += monto * cuotas
            compras.extend((moneda, resumen + n, monto) for n in range(cuotas))
        elif accion == "P":
            debe = caso.deuda(moneda, resumen)
            if debe <= 0 or any(r > resumen for r, _m in caso.saldos(moneda)):
                continue
            monto = (debe * D(azar.choice([5, 20, 40, 60, 100, 120])) / 100).quantize(D("0.01")) or D("0.01")
            vivos.append([caso.pagar(resumen, monto, moneda), moneda, monto, resumen])
        elif accion == "E" and vivos:
            v = azar.choice(vivos)
            (pago_antes, dif_antes), entra = partes(caso, v[0]), lugar(v[1], v[3])
            nuevo = ((pago_antes + entra) * D(azar.choice([1, 25, 50, 80, 100, 101, 130])) / 100).quantize(D("0.01"))
            nuevo = nuevo or D("0.01")
            que = azar.choice([{}, eleccion(caso, azar.choice(["cargos_banco", "intereses", "compras_no_cargadas"]))])
            visto = pago_resumen_editar_service.ver_pago(db, caso.u.id, v[0].id, monto_total=nuevo)
            total(caso, v[0], nuevo, fecha=caso.vencs[v[3]] - timedelta(days=azar.choice([0, 0, 3])), **que)
            v[2] = nuevo
            quedo = partes(caso, v[0])
            assert (visto.monto_total, visto.diferencia_monto) == (nuevo, quedo[1])
            if nuevo == pago_antes + dif_antes:
                assert quedo == (pago_antes, dif_antes)
            elif nuevo <= pago_antes:
                assert quedo == (nuevo, 0)
            else:
                assert quedo[0] == min(nuevo, pago_antes + entra)
        elif accion == "B" and vivos:
            caso.borrar(vivos.pop(azar.randrange(len(vivos)))[0])
        controlar()
    while vivos:
        caso.borrar(vivos.pop(azar.randrange(len(vivos)))[0])
        controlar()
    assert fechas_compras(caso) == [c.fecha_vencimiento for c in cuotas_de(caso)]
    assert not db.query(Transaccion).filter(
        Transaccion.usuario_id == caso.u.id, Transaccion.pago_origen_id.is_not(None)).count()


@pytest.mark.parametrize("semilla", range(40))
def test_en_cualquier_orden(db: Session, semilla):
    mezclar_con_diferencias(db, semilla)


@pytest.mark.parametrize("semilla", range(40))
def test_en_cualquier_orden_con_devoluciones(db: Session, semilla):
    mezclar_con_diferencias(db, semilla, con_devoluciones=0.3 if semilla % 2 else 0.6)
