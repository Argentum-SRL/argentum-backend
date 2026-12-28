# -*- coding: utf-8 -*-
"""
Tarjetas como en las otras apps (28/12/2026): cancelar con devolución, archivar con deuda y borrar lo ya pagado.
El pago en parte está en test_pago_parcial_un_pago.py.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
import random

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.core.database import get_db
from app.core.auth import get_current_user
from app.main import app
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.tarjeta_credito import EstadoTarjeta
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import EliminarCompraPayload, PagoReal
from app.services import (
    compra_pagada_service,
    cuotas_service,
    pago_resumen_service,
    pagos_proximos_service,
    tarjeta_archivada_service,
    tarjeta_service,
)
from app.utils.cuotas import monto_efectivo_cuota
from tests.reloj import fijar_hoy
from tests.test_pago_parcial_un_pago import DICIEMBRE, LEJOS, MONEDAS, NOVIEMBRE, OCTUBRE, Vida
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    ANIO,
    _sqlite_compat,
    db,
    e,
    entorno,
)


@pytest.fixture(autouse=True)
def _varios_saldos(_sqlite_compat, db):  # noqa: F811
    """SQLite arma completo un índice que en Postgres solo mira los saldos activos."""
    db.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    db.commit()


# ---------------------------------------------------------------- 1. Cancelar con devolución mayor que lo pagado

def reintegro_de(v, compra):
    v.db.expire_all()
    return v.db.scalars(select(Transaccion).where(
        Transaccion.reintegro_de_id == compra.id, Transaccion.es_padre_cuotas.is_(True))).one()


def cuota_del_reintegro(v, compra):
    return v.db.scalars(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
        GrupoCuotas.transaccion_padre_id == reintegro_de(v, compra).id)).one()


@MONEDAS
@pytest.mark.parametrize("devuelto, pagos, cuenta", [
    ("60000", 1, "10000"),      # devolvieron todo y había pagado una cuota
    ("60000", 3, "30000"),
    ("45000.50", 2, "20000"),
    ("20000", 2, "20000"),      # justo lo pagado
    ("5000", 2, "5000"),        # menos que lo pagado: no cambia
])
def test_cancelar_con_devolucion_cuenta_por_lo_pagado(db, e, monkeypatch, usd, devuelto, pagos, cuenta):  # noqa: F811
    """Compra de 60.000 en 6 cuotas: la devolución nunca deja un gasto negativo."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "60000", cuotas=6)
    for n in range(pagos):
        v.pagar(n)
    v.reintegro(compra, devuelto, dia=v.vencs[pagos - 1] + timedelta(days=1))
    assert not cuota_del_reintegro(v, compra).pagada
    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, v.uid)
    pagado = D(10000 * pagos)
    assert (v.gasto(*ANIO), v.deuda(), v.salio()) == (pagado - D(cuenta), -D(cuenta), pagado)
    espejo, cuota = reintegro_de(v, compra), cuota_del_reintegro(v, compra)
    db.refresh(compra)
    assert (espejo.monto, monto_efectivo_cuota(cuota), cuota.grupo.monto_total, cuota.grupo.total_financiado,
            cuota.transaccion.monto) == (-D(cuenta),) * 5
    assert compra.reintegro_esperado == D(cuenta)


@MONEDAS
def test_cancelar_no_toca_la_devolucion_que_ya_entro_en_un_resumen_pagado(db, e, monkeypatch, usd):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "60000", cuotas=6)
    v.comprar(OCTUBRE, "100000", dias=1)
    v.reintegro(compra, "60000")
    v.pagar(OCTUBRE)
    assert v.salio() == 50000
    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, v.uid)
    assert reintegro_de(v, compra).monto == -60000
    assert (v.gasto(*ANIO), v.salio(), v.deuda()) == (D(50000), D(50000), 0)


@MONEDAS
def test_devolucion_cargada_despues_de_cancelar(db, e, monkeypatch, usd):  # noqa: F811
    """En el otro orden da lo mismo: no se puede devolver más que lo pagado."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    compra = v.comprar(OCTUBRE, "60000", cuotas=6)
    v.pagar(OCTUBRE)
    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, v.uid)
    with pytest.raises(HTTPException) as error:
        v.reintegro(compra, "60000", dia=v.vencs[OCTUBRE] + timedelta(days=2))
    assert error.value.status_code == 400 and "lo que pagaste" in error.value.detail
    db.rollback()
    v.reintegro(compra, "10000", dia=v.vencs[OCTUBRE] + timedelta(days=2))
    assert (v.gasto(*ANIO), v.deuda()) == (0, D(-10000))


# ---------------------------------------------------------------- 2. Archivar una tarjeta con deuda

def _proximos(v, tarjeta):
    fin = v.vencs[OCTUBRE] + timedelta(days=3)
    lista = pagos_proximos_service.listar_pagos_proximos(v.db, v.e["usuario"], fin)
    return [(p["monto"], p["moneda"]) for p in lista if str(p["id"]).startswith(str(tarjeta.id))]


@MONEDAS
def test_archivada_con_deuda_sigue_contando_y_se_paga(db, e, monkeypatch, usd):  # noqa: F811
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "30000", cuotas=3)
    fijar_hoy(monkeypatch, v.vencs[OCTUBRE] - timedelta(days=3))
    clave = "USD" if usd else "ARS"
    antes = _proximos(v, v.tarjeta)
    presion = tarjeta_service.calcular_presion_futura(db, e["usuario"], 6)
    assert antes == [(10000.0, clave)]
    tarjeta_service.archivar_tarjeta(db, v.uid, v.tarjeta.id)

    assert tarjeta_archivada_service.deuda_pendiente(db, v.tarjeta)[clave] == 30000
    assert _proximos(v, v.tarjeta) == antes
    assert tarjeta_service.calcular_presion_futura(db, e["usuario"], 6) == presion
    # No se ofrece para comprar; en su billetera se ve para pagarla
    assert v.tarjeta.id not in {t.id for t in tarjeta_service.obtener_tarjetas(db, v.uid)}
    en_cuenta = lambda **k: [t.id for t in tarjeta_service.obtener_tarjetas_por_billetera(  # noqa: E731
        db, v.uid, v.tarjeta.billetera_id, **k)]
    assert v.tarjeta.id not in en_cuenta()
    assert en_cuenta(con_deuda=True)[-1] == v.tarjeta.id

    # Pagada en parte sigue debiendo; pagada entera deja de aparecer
    v.pagar(OCTUBRE, "4000", antes=3)
    assert tarjeta_archivada_service.deuda_pendiente(db, v.tarjeta)[clave] == 26000
    assert _proximos(v, v.tarjeta) == [(6000.0, clave)]
    for n in (OCTUBRE, NOVIEMBRE, DICIEMBRE):
        v.pagar(n)
    assert tarjeta_archivada_service.deuda_pendiente(db, v.tarjeta) == {"ARS": 0, "USD": 0}
    assert v.tarjeta.id not in en_cuenta(con_deuda=True)
    assert _proximos(v, v.tarjeta) == []


def test_archivada_sin_deuda_no_aparece(db, e, monkeypatch):  # noqa: F811
    """Tampoco con cuotas canceladas, que quedan en cero."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    compra = v.comprar(OCTUBRE, "30000", cuotas=3)
    cuotas_service.cancelar_grupo(db, compra.grupo_cuotas_id, v.uid)
    tarjeta_service.archivar_tarjeta(db, v.uid, v.tarjeta.id)
    ids = [t.id for t in tarjeta_service.obtener_tarjetas_por_billetera(
        db, v.uid, v.tarjeta.billetera_id, con_deuda=True)]
    assert v.tarjeta.id not in ids and v.tarjeta.estado == EstadoTarjeta.ARCHIVADA


# ---------------------------------------------------------------- 3. Borrar una compra que ya se pagó

def ver(v, compra):
    foto = v.foto()
    pagos = compra_pagada_service.pagos_que_sobran(v.db, v.uid, compra.id).pagos
    assert v.foto() == foto  # mirar no cambia nada
    return pagos


def borrar(v, compra, *reales, **tipo):
    data = EliminarCompraPayload(
        pagos=[PagoReal(pago_id=p.id, monto_total=D(monto)) for p, monto in reales], **tipo)
    return compra_pagada_service.eliminar_compra(v.db, v.uid, compra.id, data)


@MONEDAS
@pytest.mark.parametrize("real, sale, dif, debe", [
    ("160000", 160000, 60000, 0),   # pagó todo: lo de más es otro gasto
    ("130000", 130000, 30000, 0),
    ("100000", 100000, 0, 0),       # pagó justo sin esa compra: la plata vuelve
    ("90000", 90000, 0, 10000),     # había pagado menos: queda debiendo
    ("0", 0, 0, 100000),            # no había pagado nada
])
def test_borrar_una_compra_pagada_pregunta_cuanto_se_pago(  # noqa: F811
    db, e, monkeypatch, usd, real, sale, dif, debe,
):
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    pago = v.pagar(OCTUBRE)
    (sobra,) = ver(v, mala)
    assert (sobra.pago_id, sobra.monto_total, sobra.monto_necesario, sobra.moneda, sobra.vencimiento) == (
        pago.id, 160000, 100000, v.moneda, v.vencs[OCTUBRE])
    borrar(v, mala, (pago, real))
    assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (sale, debe, 100000 + dif)
    assert v.diferencia(pago) == dif


@MONEDAS
@pytest.mark.parametrize("real", ["60000", "25000", "0"])
def test_borrar_la_unica_compra_del_resumen(db, e, monkeypatch, usd, real):  # noqa: F811
    """Sin la compra no queda nada que pagar: el pago se va y lo pagado queda como un gasto suelto."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    mala = v.comprar(OCTUBRE, "60000")
    pago = v.pagar(OCTUBRE)
    assert ver(v, mala)[0].monto_necesario == 0
    pago_id = pago.id
    borrar(v, mala, (pago, real), diferencia_tipo="intereses")
    assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (D(real), 0, D(real))
    assert db.get(Transaccion, pago_id) is None


@MONEDAS
def test_borrar_con_diferencia_anterior(db, e, monkeypatch, usd):  # noqa: F811
    """El pago ya tenía 5.000 de cargos: se pregunta por el total y todo queda en una sola diferencia."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    pago = v.pagar(OCTUBRE, "165000")
    (sobra,) = ver(v, mala)
    assert (sobra.monto_total, sobra.monto_necesario, sobra.diferencia_tipo) == (165000, 100000, "cargos_banco")
    borrar(v, mala, (pago, "165000"))
    assert (v.salio(), v.diferencia(pago), v.gasto(*ANIO), v.deuda()) == (165000, 65000, 165000, 0)


@MONEDAS
def test_compras_que_no_cargue_lleva_categoria(db, e, monkeypatch, usd):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    pago = v.pagar(OCTUBRE)
    foto = v.foto()
    for reales, tipo in (
        ([(pago, "160000")], {"diferencia_tipo": "compras_no_cargadas"}),  # sin categoría
        ([], {}),                                                          # sin decir cuánto pagó
        ([(pago, "160000.01")], {}),                                       # más que lo que figura
    ):
        with pytest.raises(HTTPException) as error:
            borrar(v, mala, *reales, **tipo)
        assert error.value.status_code == 400
        db.rollback()
        assert v.foto() == foto
    borrar(v, mala, (pago, "160000"), diferencia_tipo="compras_no_cargadas", diferencia_categoria_id=e["salud"].id)
    dif = db.scalars(select(Transaccion).where(Transaccion.pago_origen_id == pago.id)).one()
    assert (dif.monto, dif.categoria_id) == (60000, e["salud"].id)


@MONEDAS
def test_resumen_pagado_en_dos_veces(db, e, monkeypatch, usd):  # noqa: F811
    """50.000 y 110.000 por 160.000: sin la compra de 60.000 sobra del segundo pago."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    una = v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    v.pagar(OCTUBRE, "50000", antes=6)
    segundo = v.pagar(OCTUBRE, antes=2)
    (sobra,) = ver(v, mala)
    assert (sobra.pago_id, sobra.monto_total, sobra.monto_necesario) == (segundo.id, 110000, 50000)
    borrar(v, mala, (segundo, "50000"))
    assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (100000, 0, 100000)
    assert v.cuenta_el(una) == v.vencs[OCTUBRE] - timedelta(days=2)


@MONEDAS
def test_compra_en_cuotas_pagada_en_varios_resumenes(db, e, monkeypatch, usd):  # noqa: F811
    """Tres cuotas, dos pagadas: se corrige un pago por resumen."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "10000")
    v.comprar(NOVIEMBRE, "20000")
    mala = v.comprar(OCTUBRE, "90000", cuotas=3)
    pagos = [v.pagar(OCTUBRE), v.pagar(NOVIEMBRE)]
    vistos = ver(v, mala)
    assert [(p.pago_id, p.monto_total, p.monto_necesario) for p in vistos] == [
        (pagos[0].id, 40000, 10000), (pagos[1].id, 50000, 20000)]
    assert borrar(v, mala, (pagos[0], "10000"), (pagos[1], "50000")) == 2
    assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (60000, 0, 60000)


@MONEDAS
def test_sin_nada_que_corregir_no_pregunta(db, e, monkeypatch, usd):  # noqa: F811
    """Sin pagar, o pagada en parte con deuda que absorbe la baja."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd)
    v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    assert ver(v, mala) == []
    v.pagar(OCTUBRE, "70000")
    assert ver(v, mala) == []
    assert borrar(v, mala) == 0
    assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (70000, 30000, 100000)


@pytest.mark.parametrize("real, pesos, debe", [("60", 78000, 0), ("40", 52000, 0), ("50", 65000, 0), ("30", 39000, 10), ("0", 0, 40)])
def test_deuda_en_dolares_pagada_en_pesos(db, e, monkeypatch, real, pesos, debe):  # noqa: F811
    """US$ 60 a $1.000 más 30% de percepción. Sin la compra de US$ 20 hacían falta US$ 40."""
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e, usd=True)
    cuenta = e["billetera"]
    antes = D(cuenta.saldo_actual)
    v.comprar(OCTUBRE, "40")
    mala = v.comprar(OCTUBRE, "20", dias=1)
    venc = v.vencs[OCTUBRE]
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        db, v.uid, v.tarjeta.id, fecha_pago=venc, fecha_resumen=venc, billetera_id=cuenta.id, moneda=Moneda.USD,
        pesificar=True, cotizacion_personalizada=D(1000), monto_pesos_personalizado=D(60000), monto_percepcion_personalizado=D(18000))
    (sobra,) = ver(v, mala)
    assert (sobra.moneda, sobra.monto_total, sobra.monto_necesario, sobra.en_pesos) == (Moneda.USD, 60, 40, 78000)
    borrar(v, mala, (pago, real))
    db.expire_all()
    assert (antes - D(cuenta.saldo_actual), v.deuda()) == (pesos, debe)


@pytest.mark.parametrize("semilla", range(25))
def test_borrar_compras_pagadas_al_azar(db, e, monkeypatch, semilla):  # noqa: F811
    """Diga lo que diga que pagó, la cuenta baja eso, la deuda es lo comprado menos lo pagado y nada se repite."""
    fijar_hoy(monkeypatch, LEJOS)
    azar = random.Random(semilla)
    v = Vida(db, e, usd=semilla % 3 == 0)
    compras, pagos = [], []

    def controlar():
        comprado = sum((D(c.monto) for c in compras), D(0))
        vivos = [p for p in pagos if db.get(Transaccion, p) is not None]
        pagado = sum((D(db.get(Transaccion, p).monto) for p in vivos), D(0))
        assert v.deuda() == comprado - pagado
        assert v.gasto(*ANIO) == comprado + v.salio() - pagado

    for _paso in range(14):
        accion, resumen = azar.choice("CCCPPXX"), azar.randrange(3)
        if accion == "C":
            compras.append(v.comprar(resumen, azar.randint(1, 90) * 300, dias=azar.randrange(12),
                                     cuotas=azar.choice([1, 1, 3])))
        elif accion == "P":
            pendiente = pago_resumen_service._pendiente_hasta(db, v.tarjeta, v.moneda, v.vencs[resumen]).total
            if pendiente > 0:
                parte = (pendiente * azar.choice([30, 100, 100, 110]) / 100).quantize(D("0.01"))
                pagos.append(v.pagar(resumen, parte, antes=azar.choice([0, 4])).id)
        elif compras:
            compra = compras.pop(azar.randrange(len(compras)))
            sobran = ver(v, compra)
            salio, baja = v.salio(), D(0)
            reales = []
            for p in sobran:
                assert 0 <= p.monto_necesario < p.monto_total
                real = (D(p.monto_total) * azar.choice([100, 100, 80, 50, 0]) / 100).quantize(D("0.01"))
                if azar.random() < 0.3:
                    real = D(p.monto_necesario)
                reales.append(PagoReal(pago_id=p.pago_id, monto_total=real))
                baja += D(p.monto_total) - real
            compra_pagada_service.eliminar_compra(db, v.uid, compra.id, EliminarCompraPayload(pagos=reales))
            assert v.salio() == salio - baja
        controlar()


# ---------------------------------------------------------------- 4. Las rutas nuevas

@pytest.fixture
def cliente(db, e):  # noqa: F811
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: e["usuario"]
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def test_rutas_borrar_compra_pagada(db, e, monkeypatch, cliente):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    v.comprar(OCTUBRE, "100000")
    mala = v.comprar(OCTUBRE, "60000", dias=1)
    pago = v.pagar(OCTUBRE)
    ruta, pago_id = f"/transacciones/{mala.id}", str(pago.id)

    (sobra,) = cliente.get(f"{ruta}/pagos-que-sobran").json()["pagos"]
    assert (sobra["pago_id"], sobra["monto_total"], sobra["monto_necesario"], sobra["moneda"]) == (
        pago_id, 160000, 100000, "ARS")
    foto = v.foto()
    for cuerpo, texto in (
        ({"pagos": []}, "Decinos cuánto pagaste en realidad."),
        ({"pagos": [{"pago_id": pago_id, "monto_total": 170000}]}, "No puede ser más que lo que figura pagado."),
        ({"pagos": [{"pago_id": pago_id, "monto_total": 160000}], "diferencia_tipo": "compras_no_cargadas"},
         "Elegí la categoría de las compras que no cargaste."),
    ):
        mal = cliente.post(f"{ruta}/eliminar-compra", json=cuerpo)
        assert (mal.status_code, mal.json()["error"]["message"]) == (400, texto)
        assert v.foto() == foto
    # Dos veces el mismo toque: se hace una sola vez
    cuerpo = {"pagos": [{"pago_id": pago_id, "monto_total": 130000}], "diferencia_tipo": "intereses"}
    for _ in range(2):
        bien = cliente.post(f"{ruta}/eliminar-compra", json=cuerpo, headers={"Idempotency-Key": "clave-prueba-borrar-01"})
        assert (bien.status_code, bien.json()) == (200, {"pagos_corregidos": 1})
        assert (v.salio(), v.deuda(), v.gasto(*ANIO)) == (130000, 0, 130000)
    assert cliente.get(f"{ruta}/pagos-que-sobran").status_code == 404


def test_rutas_tarjeta_archivada(db, e, monkeypatch, cliente):  # noqa: F811
    fijar_hoy(monkeypatch, LEJOS)
    v = Vida(db, e)
    v.comprar(OCTUBRE, "60000", cuotas=3)
    v.pagar(OCTUBRE)
    ruta = f"/tarjetas/{v.tarjeta.id}/deuda-pendiente"
    assert cliente.get(ruta).json() == {"ars": 40000, "usd": 0, "suscripciones": []}
    tarjeta_service.archivar_tarjeta(db, v.uid, v.tarjeta.id)
    lista = f"/tarjetas/billetera/{v.tarjeta.billetera_id}"

    def ids(url):
        return [t["id"] for t in cliente.get(url).json()]

    assert str(v.tarjeta.id) not in ids(lista)
    assert ids(f"{lista}?con_deuda=true")[-1] == str(v.tarjeta.id)
    assert cliente.get("/tarjetas/00000000-0000-0000-0000-000000000001/deuda-pendiente").status_code == 404
