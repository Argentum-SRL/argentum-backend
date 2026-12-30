# -*- coding: utf-8 -*-
"""
Compra con tarjeta en un pago y presupuesto elegido a mano: la compra, su cuota y sus reintegros van
siempre al mismo presupuesto, y suma cuando la compra cuenta (al vencer el resumen o al pagarlo antes).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.models.notificacion import Notificacion
from app.models.presupuesto import PeriodoPresupuestoTipo, RenovacionPresupuesto
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.routers.presupuestos import obtener_transacciones_presupuesto
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.presupuesto import PresupuestoCategoriaInput, PresupuestoCreate
from app.schemas.transaccion import TransaccionUpdate
from app.services import (
    cuotas_service,
    pago_resumen_service,
    presupuesto_service,
    presupuestos_excel_datos,
    reintegro_service,
    transaccion_service,
)
from tests.reloj import fijar_hoy
from tests.test_tarjeta_un_pago_modulos import (  # noqa: F401  (fixtures compartidas)
    _sqlite_compat,
    comprar,
    db,
    e,
    entorno,
    hijas,
)

COMPRA = date(2026, 11, 10)
VENCE = date(2026, 12, 10)
ANTES = date(2026, 12, 5)
PAGO_ANTES = date(2026, 12, 3)
MOMENTOS = ["antes de vencer", "al vencer", "pagada antes"]


def crear(db, e, nombre, categorias=(), monto="100000"):
    return presupuesto_service.crear_presupuesto(db, e["usuario"].id, PresupuestoCreate(
        nombre=nombre, monto=D(monto), moneda=Moneda.ARS, periodo=PeriodoPresupuestoTipo.MENSUAL,
        renovacion=RenovacionPresupuesto.AUTOMATICA,
        categorias=[PresupuestoCategoriaInput(categoria_id=c.id) for c in categorias]))


def pagar(db, e, dia, vence=VENCE):
    return pago_resumen_service.pagar_resumen_tarjeta(
        db, e["usuario"].id, e["tarjeta"].id, fecha_pago=dia, billetera_id=e["billetera"].id, fecha_resumen=vence)


def llegar_a(db, e, monkeypatch, momento):
    """Deja el reloj y el resumen en el momento pedido. Devuelve (hoy, si la compra ya cuenta)."""
    hoy = {"antes de vencer": ANTES, "al vencer": VENCE, "pagada antes": PAGO_ANTES}[momento]
    fijar_hoy(monkeypatch, hoy)
    if momento == "pagada antes":
        pagar(db, e, hoy)
    return hoy, momento != "antes de vencer"


def usado(db, presupuesto, hoy):
    """Lo usado del período de hoy; exige que el detalle que se ve sume lo mismo."""
    db.expire_all()
    presupuesto_service.asegurar_periodo(db, presupuesto, hoy)  # lo abre todas las noches el job
    _, uso = presupuesto_service.uso_actual(db, presupuesto, hoy=hoy)
    detalle = presupuesto_service.listar_transacciones_presupuesto(db, presupuesto.usuario_id, presupuesto.id, hoy=hoy)
    assert sum((t.monto for t in detalle), D(0)) == uso.calculado
    return uso.calculado


def elecciones(db, compra):
    """Las elecciones distintas entre la compra, sus cuotas y sus reintegros: tiene que haber una sola."""
    db.expire_all()
    espejos = db.execute(select(Transaccion).where(Transaccion.reintegro_de_id == compra.id)).scalars().all()
    return {(t.presupuesto_id, t.excluir_presupuestos) for t in [compra, *hijas(db, compra), *espejos]}


def editar(db, e, tx, **datos):
    return transaccion_service.actualizar_transaccion(db, e["usuario"].id, tx.id, TransaccionUpdate(**datos))


@pytest.fixture
def dos(db, e, monkeypatch):
    """Súper (por categoría) y Viaje (solo a mano), con el reloj en el día de la compra."""
    fijar_hoy(monkeypatch, COMPRA)
    return crear(db, e, "Súper", [e["cat_alim"]]), crear(db, e, "Viaje")


# --- Los presupuestos cuentan la compra cuando cuenta ------------------------------------------------

@pytest.mark.parametrize("momento", MOMENTOS)
@pytest.mark.parametrize("a_mano", [False, True])
def test_suma_cuando_la_compra_cuenta(db, e, dos, monkeypatch, momento, a_mano):
    super_, viaje = dos
    comprar(db, e, COMPRA, "30000", presupuesto_id=viaje.id if a_mano else None)
    assert usado(db, super_, COMPRA) == usado(db, viaje, COMPRA) == 0
    hoy, cuenta = llegar_a(db, e, monkeypatch, momento)
    esperado = D(30000) if cuenta else D(0)
    assert usado(db, viaje if a_mano else super_, hoy) == esperado
    assert usado(db, super_ if a_mano else viaje, hoy) == 0
    resumen = presupuesto_service.obtener_resumen_presupuestos(db, e["usuario"].id, hoy=hoy)
    assert sum((g["monto"] for g in resumen["gastado"]), D(0)) == esperado
    libro = presupuestos_excel_datos.armar_datos_excel(db, e["usuario"], "12", hoy)
    por_nombre = {p.nombre: p.gastado for p in libro.ciclos[-1].presupuestos} if libro else {}
    assert por_nombre.get("Viaje" if a_mano else "Súper", D(0)) == esperado


@pytest.mark.parametrize("momento", MOMENTOS)
def test_excluida_no_suma_en_ninguno(db, e, dos, monkeypatch, momento):
    super_, viaje = dos
    comprar(db, e, COMPRA, "30000", excluir_presupuestos=True)
    hoy, _ = llegar_a(db, e, monkeypatch, momento)
    assert usado(db, super_, hoy) == usado(db, viaje, hoy) == 0


def test_cuenta_en_el_mes_que_vence_o_en_el_que_se_paga(db, e, dos, monkeypatch):
    """La de noviembre que vence en diciembre suma en diciembre; si se paga en noviembre, en noviembre."""
    _, viaje = dos
    comprar(db, e, COMPRA, "30000", presupuesto_id=viaje.id)
    fin_nov = date(2026, 11, 30)
    fijar_hoy(monkeypatch, fin_nov)
    assert usado(db, viaje, fin_nov) == 0
    pago = pagar(db, e, fin_nov)
    assert usado(db, viaje, fin_nov) == D(30000)
    transaccion_service.eliminar_transaccion(db, e["usuario"].id, pago.id)
    assert usado(db, viaje, fin_nov) == 0
    fijar_hoy(monkeypatch, VENCE)
    assert usado(db, viaje, VENCE) == D(30000)


# --- Cambiar el presupuesto: la compra, su cuota y sus reintegros quedan iguales -----------------------

@pytest.mark.parametrize("momento", MOMENTOS)
@pytest.mark.parametrize("desde", ["compra", "cuota"])
@pytest.mark.parametrize("con_reintegro", [False, True])
def test_cambiar_el_presupuesto(db, e, dos, monkeypatch, momento, desde, con_reintegro):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000")
    if con_reintegro:
        reintegro_service.registrar_o_actualizar_reintegro(
            db=db, usuario_id=e["usuario"].id, transaccion_id=compra.id, monto=D(5000), recibido=True,
            fecha_recibido=date(2026, 11, 12))
    hoy, cuenta = llegar_a(db, e, monkeypatch, momento)
    neto = D(25000 if con_reintegro else 30000) if cuenta else D(0)

    def tx():
        return compra if desde == "compra" else hijas(db, compra)[0]

    assert (usado(db, super_, hoy), usado(db, viaje, hoy)) == (neto, 0)

    editar(db, e, tx(), presupuesto_id=viaje.id, excluir_presupuestos=False)
    assert elecciones(db, compra) == {(viaje.id, False)}
    assert (usado(db, super_, hoy), usado(db, viaje, hoy)) == (0, neto)

    editar(db, e, tx(), presupuesto_id=None, excluir_presupuestos=True)
    assert elecciones(db, compra) == {(None, True)}
    assert (usado(db, super_, hoy), usado(db, viaje, hoy)) == (0, 0)

    editar(db, e, tx(), presupuesto_id=None, excluir_presupuestos=False)
    assert elecciones(db, compra) == {(None, False)}
    assert (usado(db, super_, hoy), usado(db, viaje, hoy)) == (neto, 0)


@pytest.mark.parametrize("desde", ["compra", "cuota"])
def test_excluir_sola_junto_con_el_nombre(db, e, dos, desde):
    """Nombre y exclusión en el mismo pedido, sin mandar el presupuesto: nunca quedan los dos puestos."""
    _, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", presupuesto_id=viaje.id)
    tx = compra if desde == "compra" else hijas(db, compra)[0]
    editar(db, e, tx, descripcion="Hotel", excluir_presupuestos=True)
    assert elecciones(db, compra) == {(None, True)}
    assert compra.descripcion == "Hotel"


@pytest.mark.parametrize("desde", ["compra", "cuota"])
def test_cambiar_solo_nombre_o_categoria_no_toca_el_presupuesto(db, e, dos, monkeypatch, desde):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", presupuesto_id=viaje.id)
    tx = compra if desde == "compra" else hijas(db, compra)[0]
    editar(db, e, tx, descripcion="Hotel", categoria_id=e["otros"].id, subcategoria_id=None)
    assert elecciones(db, compra) == {(viaje.id, False)}
    fijar_hoy(monkeypatch, VENCE)
    assert (usado(db, super_, VENCE), usado(db, viaje, VENCE)) == (0, D(30000))


def test_cambiar_la_fecha_conserva_el_presupuesto_elegido_en_la_cuota(db, e, dos, monkeypatch):
    """Al cambiar la fecha la cuota se arma de nuevo desde la compra."""
    _, viaje = dos
    compra = comprar(db, e, COMPRA, "30000")
    editar(db, e, hijas(db, compra)[0], presupuesto_id=viaje.id, excluir_presupuestos=False)
    grupo = db.get(cuotas_service.GrupoCuotas, compra.grupo_cuotas_id)
    cuotas_service.actualizar_grupo(db, grupo, GrupoCuotasUpdate(fecha_referencia=date(2026, 11, 12)))
    assert elecciones(db, compra) == {(viaje.id, False)}
    fijar_hoy(monkeypatch, VENCE)
    assert usado(db, viaje, VENCE) == D(30000)


def test_eliminar_el_presupuesto_devuelve_la_compra_al_automatico(db, e, dos, monkeypatch):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", presupuesto_id=viaje.id)
    presupuesto_service.eliminar_presupuesto(db, e["usuario"].id, viaje.id)
    assert elecciones(db, compra) == {(None, False)}
    fijar_hoy(monkeypatch, VENCE)
    assert usado(db, super_, VENCE) == D(30000)


@pytest.mark.parametrize("descripcion, se_ve", [("Coto", "Coto"), ("", "")])
def test_el_detalle_no_dice_cuota_en_un_pago(db, e, dos, monkeypatch, descripcion, se_ve):
    """Sin nombre queda vacío y la web muestra la categoría. En varias cuotas sí dice cuál es."""
    super_, _ = dos
    comprar(db, e, COMPRA, "30000", desc=descripcion)
    comprar(db, e, COMPRA, "9000", desc="Tele", cuotas=3)
    fijar_hoy(monkeypatch, VENCE)
    usado(db, super_, VENCE)
    filas = obtener_transacciones_presupuesto(super_.id, db, e["usuario"])
    assert sorted(f.descripcion for f in filas) == sorted([se_ve, "Tele (Cuota 1/3)"])
    db.expire_all()
    assert sum(1 for t in db.execute(select(Transaccion)).scalars() if "1/1" in t.descripcion) == 1  # solo cambia lo que se ve


# --- Varias cuotas: la misma regla que el nombre y la categoría ----------------------------------------

def test_varias_cuotas_desde_la_compra_cambian_las_que_faltan(db, e, dos, monkeypatch):
    super_, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    fijar_hoy(monkeypatch, VENCE)
    pagar(db, e, VENCE)
    editar(db, e, compra, presupuesto_id=viaje.id, excluir_presupuestos=False)
    db.expire_all()
    assert [c.presupuesto_id for c in hijas(db, compra)] == [None, viaje.id, viaje.id]
    assert (usado(db, super_, VENCE), usado(db, viaje, VENCE)) == (D(10000), 0)


def test_varias_cuotas_desde_una_cuota_cambia_solo_esa(db, e, dos):
    _, viaje = dos
    compra = comprar(db, e, COMPRA, "30000", cuotas=3)
    editar(db, e, hijas(db, compra)[1], presupuesto_id=viaje.id, excluir_presupuestos=False)
    db.expire_all()
    assert compra.presupuesto_id is None
    assert [c.presupuesto_id for c in hijas(db, compra)] == [None, viaje.id, None]


# --- El aviso sale cuando cuenta y una sola vez --------------------------------------------------------

@pytest.mark.parametrize("desde", ["compra", "cuota"])
def test_el_aviso_sale_cuando_cuenta(db, e, dos, monkeypatch, desde):
    _, viaje = dos

    def avisos():
        db.flush()
        return db.execute(select(Notificacion).where(Notificacion.entidad_id == viaje.id)).scalars().all()

    compra = comprar(db, e, COMPRA, "90000")
    tx = compra if desde == "compra" else hijas(db, compra)[0]
    editar(db, e, tx, presupuesto_id=viaje.id, excluir_presupuestos=False)
    assert avisos() == []
    fijar_hoy(monkeypatch, VENCE)
    editar(db, e, tx, presupuesto_id=viaje.id, excluir_presupuestos=False)
    assert len(avisos()) == 1
    editar(db, e, tx, descripcion="Hotel", presupuesto_id=viaje.id, excluir_presupuestos=False)
    assert len(avisos()) == 1
