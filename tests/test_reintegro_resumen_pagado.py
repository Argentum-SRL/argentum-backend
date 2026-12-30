"""
tests/test_reintegro_resumen_pagado.py — Reintegro de una compra con tarjeta que ya entró en un
resumen PAGADO (23/12/2026).

Caso base: compra de 100.000 con tarjeta el 05/10, reintegro de 25.000 y resumen del 04/11 pagado
con 75.000. Quitar el reintegro y volver a cargarlo, o cambiarlo, no lo descuenta otra vez en el
resumen del 04/12: queda en el que ya se pagó, salvo que la persona elija pasarlo al siguiente.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import Billetera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate
from app.services import reintegro_service, transaccion_service
from app.services.conciliacion_service import calcular_saldo_teorico
from app.services.pago_resumen_service import pagar_resumen_tarjeta
from tests.test_reintegros import (  # noqa: F401  (fixtures compartidas)
    billetera_ars_fixture,
    categoria_fixture,
    db_fixture,
    setup_sqlite_compat,
    tarjeta_fixture,
    usuario_fixture,
)

NOV = date(2026, 11, 4)
DIC = date(2026, 12, 4)
ENE = date(2027, 1, 4)
DIA_COMPRA = date(2026, 10, 5)
DIA_PAGO = date(2026, 11, 2)
NO_ESTABA = "Ese reintegro no estaba en un resumen pagado."


class Caso:
    """La compra, su tarjeta y las consultas que usan todos los tests."""

    def __init__(self, db, usuario, billetera, tarjeta, categoria):
        self.db, self.usuario, self.billetera = db, usuario, billetera
        self.tarjeta, self.categoria = tarjeta, categoria

    def comprar(self, monto="100000", fecha=DIA_COMPRA, cuotas=1, billetera=None, moneda=Moneda.ARS):
        return transaccion_service.crear_transaccion(self.db, self.usuario.id, TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal(monto),
            moneda=moneda,
            fecha=fecha,
            descripcion="Supermercado Jumbo",
            categoria_id=self.categoria.id,
            metodo_pago=MetodoPago.CREDITO,
            tarjeta_id=self.tarjeta.id,
            billetera_id=(billetera or self.billetera).id,
            info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=Decimal(monto)),
        ))

    def cargar(self, compra, monto="25000", fecha=DIA_COMPRA, recibido=True, **kw):
        return reintegro_service.registrar_o_actualizar_reintegro(
            self.db, self.usuario.id, compra.id, Decimal(monto), recibido=recibido,
            fecha_recibido=fecha if recibido else None, **kw,
        )

    def quitar(self, compra):
        return reintegro_service.eliminar_reintegro(self.db, self.usuario.id, compra.id)

    def pagar(self, vencimiento=NOV, fecha=DIA_PAGO, **kw):
        return pagar_resumen_tarjeta(
            self.db, self.usuario.id, self.tarjeta.id, fecha_pago=fecha, fecha_resumen=vencimiento, **kw
        )

    def cuotas_reintegro(self, compra) -> list[Cuota]:
        self.db.expire_all()
        return list(self.db.scalars(
            select(Cuota).join(Transaccion, Cuota.transaccion_id == Transaccion.id)
            .where(Transaccion.reintegro_de_id == compra.id)
        ).all())

    def donde(self, compra) -> tuple[date, Decimal, bool, object]:
        """(vencimiento, monto, pagada, pago) de la única cuota del reintegro."""
        cuotas = self.cuotas_reintegro(compra)
        assert len(cuotas) == 1
        filas = self.db.scalars(
            select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)
        ).all()
        assert len(filas) == 2 and {f.monto for f in filas} == {cuotas[0].monto_proyectado}
        assert sorted(f.es_cuota_hija for f in filas) == [False, True]
        c = cuotas[0]
        return c.fecha_vencimiento, c.monto_proyectado, c.pagada, c.transaccion_pago_id

    def total(self, vencimiento) -> Decimal:
        """Suma de todo lo que figura en ese resumen."""
        self.db.expire_all()
        return sum((c.monto_proyectado for c in self.db.scalars(
            select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
                GrupoCuotas.tarjeta_id == self.tarjeta.id, Cuota.fecha_vencimiento == vencimiento)
        ).all()), Decimal("0"))

    def sin_pagar(self) -> Decimal:
        """Lo que todavía se debe en todos los resúmenes de la tarjeta."""
        self.db.expire_all()
        return sum((c.monto_proyectado for c in self.db.scalars(
            select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
                GrupoCuotas.tarjeta_id == self.tarjeta.id, Cuota.pagada.is_(False))
        ).all()), Decimal("0"))

    def saldo(self) -> Decimal:
        self.db.expire_all()
        saldo = self.db.get(Billetera, self.billetera.id).saldo_actual
        assert calcular_saldo_teorico(self.db, self.billetera.id) == saldo
        return saldo


@pytest.fixture(name="caso")
def caso_fixture(db: Session, usuario, billetera_ars, tarjeta_credito, categoria_supermercado) -> Caso:
    db.add(Categoria(id=uuid4(), nombre="Banco", tipo=TipoCategoria.EGRESO))  # la del pago
    db.commit()
    return Caso(db, usuario, billetera_ars, tarjeta_credito, categoria_supermercado)


@pytest.fixture(name="pagado")
def pagado_fixture(caso: Caso):
    """Caso base: 100.000 menos 25.000, pagado con 75.000."""
    compra = caso.comprar()
    caso.cargar(compra)
    pago = caso.pagar()
    assert pago.monto == Decimal("75000.00")
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago.id)
    assert caso.saldo() == Decimal("925000.00")
    return compra, pago.id


# ── Lo que pasaba: se descontaba otra vez ─────────────────────────────────────

@pytest.mark.parametrize("fecha", [DIA_COMPRA, date(2026, 12, 20)])
def test_rp1_quitar_y_volver_a_cargar_queda_en_el_pagado(caso: Caso, pagado, fecha):
    """RP1: aunque se cargue con la fecha de hoy (la que propone la web), no baja otro resumen."""
    compra, pago_id = pagado
    caso.quitar(compra)
    assert caso.cuotas_reintegro(compra) == []
    caso.cargar(compra, fecha=fecha)
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert (caso.total(NOV), caso.total(DIC), caso.sin_pagar()) == (Decimal("75000"), 0, 0)
    assert caso.saldo() == Decimal("925000.00")


@pytest.mark.parametrize("monto", ["10000", "25000", "40000", "100000"])
@pytest.mark.parametrize("quitando", [False, True])
def test_rp2_cambiar_el_monto_queda_en_el_pagado(caso: Caso, pagado, monto, quitando):
    """RP2: con otro monto queda entero en el pagado; ni el siguiente ni la billetera se mueven."""
    compra, pago_id = pagado
    if quitando:
        caso.quitar(compra)
    caso.cargar(compra, monto)
    assert caso.donde(compra) == (NOV, -Decimal(monto), True, pago_id)
    assert (caso.total(DIC), caso.sin_pagar()) == (0, 0)
    assert caso.saldo() == Decimal("925000.00")


def test_rp3_pasar_a_pendiente_y_a_recibido(caso: Caso, pagado):
    """RP3: pendiente no figura en ningún resumen; al volver a recibido queda en el pagado."""
    compra, pago_id = pagado
    caso.cargar(compra, recibido=False)
    assert caso.cuotas_reintegro(compra) == []
    caso.cargar(compra, fecha=date(2026, 12, 20))
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert caso.sin_pagar() == 0


def test_rp4_muchas_vueltas(caso: Caso, pagado):
    """RP4: diez vueltas seguidas dejan todo como al principio."""
    compra, pago_id = pagado
    for _ in range(10):
        caso.quitar(compra)
        caso.cargar(compra, "31000")
        caso.cargar(compra, "25000")
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert (caso.total(NOV), caso.sin_pagar()) == (Decimal("75000"), 0)
    assert caso.saldo() == Decimal("925000.00")


@pytest.mark.parametrize("hija", [False, True])
def test_rp5_eliminar_la_fila_del_reintegro(caso: Caso, pagado, hija):
    """RP5: borrarlo desde su propia fila del historial también lo recuerda."""
    compra, pago_id = pagado
    fila = caso.db.scalars(select(Transaccion).where(
        Transaccion.reintegro_de_id == compra.id, Transaccion.es_cuota_hija.is_(hija))).one()
    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, fila.id)
    assert caso.cuotas_reintegro(compra) == []
    caso.cargar(compra, fecha=date(2026, 12, 20))
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)


@pytest.mark.parametrize("modo", ["quitar", "pendiente", "fila", "siguiente"])
def test_rp6_sigue_en_el_vencimiento_original(caso: Caso, modo):
    """RP6: si un pago posterior cubrió un resumen atrasado, el reintegro recuerda su vencimiento original."""
    compra = caso.comprar()
    caso.cargar(compra)
    pago = caso.pagar(DIC, date(2026, 12, 1))
    assert pago.monto == Decimal("75000.00")

    if modo == "quitar":
        caso.quitar(compra)
        caso.cargar(compra)
    elif modo == "pendiente":
        caso.cargar(compra, recibido=False)
        caso.cargar(compra)
    elif modo == "fila":
        fila = caso.db.scalars(
            select(Transaccion).where(
                Transaccion.reintegro_de_id == compra.id,
                Transaccion.es_cuota_hija.is_(False),
            )
        ).one()
        transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, fila.id)
        caso.cargar(compra)
    else:
        caso.cargar(compra, resumen="siguiente")
        assert caso.donde(compra) == (ENE, Decimal("-25000.00"), False, None)
        caso.cargar(compra, resumen="pagado")

    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago.id)
    assert (caso.total(NOV), caso.total(DIC), caso.sin_pagar()) == (Decimal("75000"), 0, 0)
    assert reintegro_service.opciones_resumen_reintegro(caso.db, caso.usuario.id, compra.id) == {
        "donde": "pagado",
        "vencimiento_pagado": NOV,
        "vencimiento_siguiente": ENE,
        "destino": "resumen",
        "billetera_id": None,
    }

    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, pago.id)
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), False, None)
    assert (caso.total(NOV), caso.total(DIC)) == (Decimal("75000"), 0)
    caso.db.expire_all()
    compra_bd = caso.db.get(Transaccion, compra.id)
    assert (
        compra_bd.reintegro_pago_id,
        compra_bd.reintegro_resumen,
        compra_bd.reintegro_vencimiento,
    ) == (None, None, None)


# ── La persona elige ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("quitando", [False, True])
def test_rp7_pasarlo_al_siguiente_y_volver(caso: Caso, pagado, quitando):
    """RP7: se puede pasar al siguiente, cambiarlo ahí y volverlo al pagado."""
    compra, pago_id = pagado
    if quitando:
        caso.quitar(compra)
    caso.cargar(compra, resumen="siguiente")
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
    assert (caso.total(NOV), caso.sin_pagar()) == (Decimal("100000"), Decimal("-25000"))
    # Sin elegir de nuevo, sigue donde la persona lo puso.
    caso.cargar(compra, "20000")
    assert caso.donde(compra) == (DIC, Decimal("-20000.00"), False, None)
    caso.quitar(compra)
    caso.cargar(compra, "25000")
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
    caso.cargar(compra, resumen="pagado")
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert (caso.total(DIC), caso.sin_pagar()) == (0, 0)
    assert caso.saldo() == Decimal("925000.00")


def test_rp8_volver_al_pagado_despues_de_quitarlo_del_siguiente(caso: Caso, pagado):
    """RP8: quitarlo del siguiente no pierde la opción de volverlo al pagado."""
    compra, pago_id = pagado
    caso.cargar(compra, resumen="siguiente")
    caso.quitar(compra)
    caso.cargar(compra, resumen="pagado")
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)


def test_rp9_el_siguiente_tambien_se_paga(caso: Caso, pagado):
    """RP9: si el siguiente se paga, desde ahí vale el último pago que lo descontó."""
    compra, _ = pagado
    caso.comprar("60000", date(2026, 11, 1))
    caso.cargar(compra, resumen="siguiente")
    pago2 = caso.pagar(DIC, date(2026, 12, 1))
    assert pago2.monto == Decimal("35000.00")
    caso.quitar(compra)
    caso.cargar(compra)
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), True, pago2.id)
    assert (caso.sin_pagar(), caso.saldo()) == (0, Decimal("890000.00"))
    caso.cargar(compra, resumen="siguiente")
    assert caso.donde(compra) == (ENE, Decimal("-25000.00"), False, None)


def test_rp10_elegir_pagado_sin_haber_estado(caso: Caso):
    """RP10: un reintegro que nunca estuvo en un resumen pagado no puede ir ahí, y nada cambia."""
    compra = caso.comprar()
    pago = caso.pagar()
    assert pago.monto == Decimal("100000.00")
    with pytest.raises(HTTPException) as exc:
        caso.cargar(compra, resumen="pagado")
    assert (exc.value.status_code, exc.value.detail) == (400, NO_ESTABA)
    caso.db.rollback()
    assert caso.cuotas_reintegro(compra) == []
    # Sin elegir, el primero de todos sigue yendo al siguiente: el pagado no lo descontó.
    caso.cargar(compra)
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
    # Tampoco si está en un resumen sin pagar, y el que ya estaba queda igual.
    with pytest.raises(HTTPException):
        caso.cargar(compra, "10000", resumen="pagado")
    caso.db.rollback()
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)


# ── Si se borra el pago, todo vuelve a la cuenta normal ───────────────────────

def test_rp11_borrar_el_pago_con_el_reintegro_quitado(caso: Caso, pagado):
    """RP11: sin el pago ya no hay nada descontado: va al resumen que le toca y se paga bien."""
    compra, pago_id = pagado
    caso.quitar(compra)
    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, pago_id)
    caso.db.expire_all()
    fila = caso.db.get(Transaccion, compra.id)
    assert (fila.reintegro_pago_id, fila.reintegro_resumen, fila.reintegro_vencimiento) == (None, None, None)
    # Pagado de nuevo sin el reintegro: ese pago nunca lo descontó.
    assert caso.pagar().monto == Decimal("100000.00")
    caso.cargar(compra)
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
    assert caso.saldo() == Decimal("900000.00")


def test_rp12_borrar_el_pago_con_el_reintegro_corregido(caso: Caso, pagado):
    """RP12: borrar el pago, con el reintegro ya corregido, y volver a pagar da el total nuevo."""
    compra, pago_id = pagado
    caso.cargar(compra, "40000")
    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, pago_id)
    assert caso.donde(compra) == (NOV, Decimal("-40000.00"), False, None)
    hija = caso.db.get(Transaccion, caso.cuotas_reintegro(compra)[0].transaccion_id)
    assert hija.fecha == NOV
    assert caso.saldo() == Decimal("1000000.00")
    pago = caso.pagar()
    assert pago.monto == Decimal("60000.00")
    assert caso.donde(compra) == (NOV, Decimal("-40000.00"), True, pago.id)


def test_rp13_la_fecha_de_la_fila_del_resumen(caso: Caso, pagado):
    """RP13: la fila del resumen queda con la fecha del pago, igual que las que saldó el pago."""
    compra, _ = pagado
    caso.quitar(compra)
    caso.cargar(compra)
    hija = caso.db.get(Transaccion, caso.cuotas_reintegro(compra)[0].transaccion_id)
    assert hija.fecha == DIA_PAGO


# ── Otras formas de pagar y otras compras ─────────────────────────────────────

def test_rp14_pago_parcial_no_toca_lo_que_quedo(caso: Caso):
    """RP14: si se pagó una parte, lo que quedó debiendo no cambia al corregir el reintegro."""
    compra = caso.comprar()
    caso.cargar(compra)
    pago = caso.pagar(monto=Decimal("50000"))
    for monto in ("40000", "10000", "25000"):
        caso.quitar(compra)
        caso.cargar(compra, monto)
        saldo = caso.db.scalars(select(SaldoArrastradoTarjeta)).one()
        assert (saldo.monto_restante, saldo.estado) == (Decimal("25000.00"), EstadoSaldoArrastrado.ACTIVO)
        assert caso.donde(compra) == (NOV, -Decimal(monto), True, pago.id)
        assert (caso.sin_pagar(), caso.saldo()) == (0, Decimal("950000.00"))


def test_rp15_compra_en_cuotas(caso: Caso):
    """RP15: en 3 cuotas, las que faltan no cambian."""
    compra = caso.comprar("90000", cuotas=3)
    caso.cargar(compra, "9000")
    pago = caso.pagar()
    assert pago.monto == Decimal("21000.00")
    caso.quitar(compra)
    caso.cargar(compra, "9000", fecha=date(2026, 12, 20))
    assert caso.donde(compra) == (NOV, Decimal("-9000.00"), True, pago.id)
    assert (caso.total(DIC), caso.total(ENE)) == (Decimal("30000"), Decimal("30000"))


def test_rp16_otra_compra_del_mismo_resumen(caso: Caso, pagado):
    """RP16: lo que recuerda una compra no vale para otra."""
    compra, pago_id = pagado
    otra = caso.comprar("50000", date(2026, 11, 1))
    caso.quitar(compra)
    caso.cargar(otra, "5000", fecha=date(2026, 11, 1))
    assert caso.donde(otra) == (DIC, Decimal("-5000.00"), False, None)
    caso.cargar(compra)
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert caso.sin_pagar() == Decimal("45000")


def test_rp17_en_dolares(caso: Caso):
    """RP17: en dólares, con el mismo resumen también pagado en pesos."""
    usd = Billetera(
        id=uuid4(), usuario_id=caso.usuario.id, nombre="Caja USD", moneda=Moneda.USD,
        saldo_inicial=Decimal("1000"), saldo_actual=Decimal("1000"), fecha_saldo=date(2026, 9, 1),
        es_inversion=False,
    )
    caso.db.add(usd)
    caso.db.commit()
    caso.comprar("80000")
    compra = caso.comprar("100", billetera=usd, moneda=Moneda.USD)
    caso.cargar(compra, "25")
    pago_ars = caso.pagar(moneda=Moneda.ARS)
    pago_usd = caso.pagar(moneda=Moneda.USD, billetera_id=usd.id)
    assert (pago_ars.monto, pago_usd.monto) == (Decimal("80000.00"), Decimal("75.00"))
    caso.quitar(compra)
    caso.cargar(compra, "25")
    assert caso.donde(compra) == (NOV, Decimal("-25.00"), True, pago_usd.id)
    assert caso.sin_pagar() == 0
    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, pago_ars.id)
    assert caso.donde(compra) == (NOV, Decimal("-25.00"), True, pago_usd.id)


def test_rp18_sin_pagar_todo_sigue_como_antes(caso: Caso):
    """RP18: mientras el resumen no se pagó, cambiar la fecha lo mueve de resumen como siempre."""
    compra = caso.comprar()
    caso.cargar(compra)
    caso.cargar(compra, "30000", fecha=date(2026, 10, 28))
    assert caso.donde(compra) == (DIC, Decimal("-30000.00"), False, None)
    caso.quitar(compra)
    caso.cargar(compra)
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), False, None)
    assert caso.db.get(Transaccion, compra.id).reintegro_pago_id is None


def test_rp19_con_debito_no_cambia_nada(caso: Caso):
    """RP19: sin tarjeta no hay resumen: elegir no tiene efecto y el saldo va y vuelve."""
    compra = transaccion_service.crear_transaccion(caso.db, caso.usuario.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=Decimal("100000"), moneda=Moneda.ARS, fecha=DIA_COMPRA,
        descripcion="Súper", categoria_id=caso.categoria.id, metodo_pago=MetodoPago.DEBITO,
        billetera_id=caso.billetera.id,
    ))
    caso.cargar(compra, resumen="siguiente")
    assert caso.saldo() == Decimal("925000.00")
    caso.quitar(compra)
    assert caso.saldo() == Decimal("900000.00")
    fila = caso.db.get(Transaccion, compra.id)
    assert (fila.reintegro_pago_id, fila.reintegro_resumen) == (None, None)


def test_rp20_borrar_la_compra(caso: Caso, pagado):
    """RP20: borrar la compra se lleva el reintegro, con y sin haberlo quitado antes."""
    compra, pago_id = pagado
    transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, compra.id)
    caso.db.expire_all()
    assert [t.id for t in caso.db.scalars(select(Transaccion)).all()] == [pago_id]
    assert caso.saldo() == Decimal("925000.00")


# ── Por la web ────────────────────────────────────────────────────────────────

@pytest.fixture(name="client")
def client_fixture(caso: Caso):
    def _db():
        yield caso.db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: caso.usuario
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_rp21_api(caso: Caso, pagado, client):
    """RP21: la web pregunta dónde está, quita, carga y elige."""
    compra, pago_id = pagado
    ruta = f"/transacciones/{compra.id}/reintegro"
    en_pagado = {"donde": "pagado", "vencimiento_pagado": "2026-11-04", "vencimiento_siguiente": "2026-12-04",
                 "destino": "resumen", "billetera_id": None}
    assert client.get(f"{ruta}/resumen").json() == en_pagado
    assert client.delete(ruta).status_code == 200
    quitado = client.get(f"{ruta}/resumen").json()
    assert (quitado["donde"], quitado["vencimiento_pagado"]) == ("pagado", "2026-11-04")
    cuerpo = {"monto": 25000, "recibido": True, "fecha_recibido": "2026-10-05"}
    assert client.put(ruta, json=cuerpo).status_code == 200
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert client.put(ruta, json={**cuerpo, "resumen": "siguiente"}).status_code == 200
    assert caso.donde(compra) == (DIC, Decimal("-25000.00"), False, None)
    assert client.get(f"{ruta}/resumen").json() == {**en_pagado, "donde": "siguiente"}
    assert client.put(ruta, json={**cuerpo, "resumen": "otro"}).status_code == 422


def test_rp22_api_sin_nada_para_elegir(caso: Caso, client):
    """RP22: si no estuvo en un resumen pagado, la web no tiene nada que preguntar."""
    compra = caso.comprar()
    ruta = f"/transacciones/{compra.id}/reintegro"
    nada = {"donde": None, "vencimiento_pagado": None, "vencimiento_siguiente": None,
            "destino": "resumen", "billetera_id": None}
    assert client.get(f"{ruta}/resumen").json() == nada
    caso.cargar(compra)
    assert client.get(f"{ruta}/resumen").json() == nada
    r = client.put(ruta, json={"monto": 1000, "recibido": True, "resumen": "pagado"})
    assert (r.status_code, NO_ESTABA in r.text) == (400, True)
    assert client.get(f"/transacciones/{uuid4()}/reintegro/resumen").status_code == 404


def test_rp24_por_whatsapp(caso: Caso, pagado):
    """RP24: cargado por WhatsApp (siempre con la fecha de hoy) también queda en el pagado."""
    from app.routers.whatsapp.reintegro_wpp import registrar_reintegro_wpp

    compra, pago_id = pagado
    caso.quitar(compra)
    texto = registrar_reintegro_wpp(
        caso.db, caso.usuario, caso.db.get(Transaccion, compra.id), Decimal("25000"),
        "me llegó el reintegro del súper",
    )
    assert texto.startswith("Listo, anoté el reintegro de $25.000")
    assert caso.donde(compra) == (NOV, Decimal("-25000.00"), True, pago_id)
    assert (caso.sin_pagar(), caso.saldo()) == (0, Decimal("925000.00"))


# ── Al azar ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("semilla", range(40))
def test_rp23_al_azar(caso: Caso, pagado, semilla):
    """
    RP23: 25 pasos al azar. El modelo es una sola frase: el reintegro está en el pagado hasta que
    la persona lo pasa al siguiente, y ahí se queda hasta que lo vuelve.
    """
    compra, pago_id = pagado
    azar = random.Random(semilla)
    lugar, monto = "pagado", Decimal("25000")
    for _ in range(25):
        paso = azar.choice(["quitar", "pendiente", "cargar", "cargar", "cargar", "pagado", "siguiente", "fila"])
        if paso in ("quitar", "fila"):
            fila = caso.db.scalars(
                select(Transaccion.id).where(Transaccion.reintegro_de_id == compra.id)).first()
            if paso == "fila" and fila is not None:
                transaccion_service.eliminar_transaccion(caso.db, caso.usuario.id, fila)
            else:
                caso.quitar(compra)
            monto = None
        elif paso == "pendiente":
            caso.cargar(compra, "25000", recibido=False)
            monto = None
        else:
            monto = Decimal(azar.randint(1, 10_000_000)) / 100
            fecha = date(2026, azar.choice([10, 11]), azar.randint(5, 20))
            if paso == "cargar":
                caso.cargar(compra, str(monto), fecha=fecha)
            else:
                caso.cargar(compra, str(monto), fecha=fecha, resumen=paso)
                lugar = paso
        assert caso.saldo() == Decimal("925000.00")
        if monto is None:
            assert caso.cuotas_reintegro(compra) == [] and caso.sin_pagar() == 0
        elif lugar == "pagado":
            assert caso.donde(compra) == (NOV, -monto, True, pago_id)
            assert caso.sin_pagar() == 0
        else:
            assert caso.donde(compra) == (DIC, -monto, False, None)
            assert caso.sin_pagar() == -monto
