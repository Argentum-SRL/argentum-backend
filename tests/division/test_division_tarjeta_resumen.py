"""
7.14 D3 — Compras de un grupo con tarjeta y las reglas del resumen (TR1-TR20): cuentan cuando vence
o cuando se paga, con mi parte y nada más; pagos en parte, borrados y editados; dólares pagados con
pesos; reintegros al resumen o a una cuenta; presupuesto elegido y el mes de cada persona.
"""
from __future__ import annotations

import os
import random
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.models.billetera import Billetera
from app.models.categoria import TipoCategoria
from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.inicio_mes import InicioMes
from app.models.presupuesto import (
    EstadoPresupuesto, PeriodoPresupuestoTipo, Presupuesto, RenovacionPresupuesto,
)
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    calendario_tarjeta_service, cuotas_service, fechas_resumen_service, fin_de_mes_service,
    pago_resumen_service, transaccion_service,
)
from app.services.cuotas_de_grupo import pares_por_cuota
from app.services.dashboard_service import get_ciclo_fechas
from app.services.definiciones_service import condicion_gasto
from app.utils.cuotas import monto_efectivo_cuota
from tests.division.ayuda_anotar import (
    CERO, D, _crear_cat, armar_escenario, armar_escenario_compartido, crear_cuenta, crear_tarjeta,
    crear_usuario_con_banco, ingreso_total, post_gasto, resumen, saldo_cuenta,
    verificar_ambos, verificar_invariantes_grupo,
)
from tests.reloj import fijar_hoy

LEJOS = date(2027, 12, 31)
COMPRA = date(2026, 11, 10)  # La Visa cierra el 20 y vence el 5.
VENCE = date(2026, 12, 7)  # El 5 es sábado.
DESDE = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
# Para probar más: REV_SEMILLA, REV_CORRIDAS y REV_OPS.
SEMILLA = int(os.environ.get("REV_SEMILLA", 1000))
CORRIDAS = int(os.environ.get("REV_CORRIDAS", 8))
PASOS = int(os.environ.get("REV_OPS", 18))
ARS, USD = Moneda.ARS, Moneda.USD


@pytest.fixture
def esc(sdb, monkeypatch):
    e = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
    return _preparar(sdb, monkeypatch, e)


def _preparar(sdb, monkeypatch, e):
    _crear_cat(sdb, "Banco", TipoCategoria.EGRESO, ["Tarjeta", "Impuestos", "Intereses"])
    if sdb.get_bind().dialect.name == "sqlite":  # Arma completo un índice que es solo de los activos.
        sdb.execute(text("DROP INDEX uq_saldos_arrastrados_tarjeta_resumen_moneda_activo"))
    for cuenta in sdb.scalars(select(Billetera)).all():
        cuenta.fecha_creacion = DESDE
    sdb.commit()
    fijar_hoy(monkeypatch, LEJOS)
    return e


def _gasto(esc, total="9000", cuotas=1, moneda="ARS", fecha=COMPRA, **cambios):
    r = post_gasto(esc["api"], esc["gid"], {
        "descripcion": "Súper", "total": total, "moneda": moneda, "fecha": fecha.isoformat(),
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": cuotas},
    } | cambios)
    assert r.status_code == 201, r.text
    return r.json()


def _ruta(esc, g, fin=""):
    return f"/division/grupos/{esc['gid']}/gastos/{g['id']}{fin}"


def _ok(r, codigo=200):
    assert r.status_code == codigo, r.text
    return r.json() if r.content else None


def _compra(sdb, esc, usuario=None):
    """La última compra anotada por un grupo."""
    sdb.expire_all()
    uid = (usuario or esc["ana"]).id
    return sdb.scalars(
        select(Transaccion)
        .join(AnotacionDivision, AnotacionDivision.transaccion_id == Transaccion.id)
        .where(Transaccion.usuario_id == uid).order_by(Transaccion.fecha_creacion.desc())
    ).first()


def _pagar(sdb, usuario, visa, monto=None, dia=VENCE, venc=VENCE, moneda=ARS, **extra):
    return pago_resumen_service.pagar_resumen_tarjeta(
        sdb, usuario.id, visa.id, fecha_pago=dia, fecha_resumen=venc, moneda=moneda,
        monto=None if monto is None else D(monto), **extra,
    )


def _borrar(sdb, usuario, tx):
    transaccion_service.eliminar_transaccion(sdb, usuario.id, tx.id)


def _dias(sdb, uid, moneda=ARS, hoy=LEJOS):
    """Cuánto se gastó cada día."""
    sdb.expire_all()
    dias = defaultdict(lambda: CERO)
    for fecha, monto in sdb.execute(
        select(Transaccion.fecha, Transaccion.monto).where(condicion_gasto(uid, moneda=moneda, hoy=hoy))
    ).all():
        dias[fecha] += D(str(monto))
    return {f: m for f, m in dias.items() if m}


def _deuda_visa(sdb, visa, moneda=ARS):
    sdb.expire_all()
    cuotas = sdb.scalars(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
        GrupoCuotas.tarjeta_id == visa.id, GrupoCuotas.moneda == moneda, Cuota.pagada.is_(False))).all()
    saldos = sdb.scalars(select(SaldoArrastradoTarjeta).where(
        SaldoArrastradoTarjeta.tarjeta_id == visa.id, SaldoArrastradoTarjeta.moneda == moneda,
        SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO)).all()
    return sum((D(monto_efectivo_cuota(c)) for c in cuotas), CERO) + sum(
        (D(s.monto_restante) for s in saldos), CERO)


def _controlar_pares(sdb, uid):
    """Cada par cuenta el día, en la moneda y en el presupuesto de su cuota, y se compensa solo."""
    sdb.expire_all()
    for compra in sdb.scalars(select(Transaccion).where(
        Transaccion.usuario_id == uid, Transaccion.anotacion_division_id.is_not(None),
        Transaccion.es_padre_cuotas.is_(True), Transaccion.reintegro_de_id.is_(None),
    )).all():
        pares = pares_por_cuota(sdb, compra)
        partes = sdb.scalars(select(Transaccion.id).where(
            Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "parte")).all()
        assert len(pares) == len(partes)
        for cuota, espejo, prestado in pares:
            hija = cuota.transaccion
            assert {hija.fecha} == {espejo.fecha, prestado.fecha}, (hija.fecha, espejo.fecha)
            assert {hija.moneda} == {espejo.moneda, prestado.moneda}
            assert espejo.monto == -prestado.monto and prestado.rol_deuda == ROL_PRESTADO
            assert 0 <= hija.monto + espejo.monto <= hija.monto
            assert espejo.saldo_aplicado == prestado.saldo_aplicado
            assert espejo.billetera_id == prestado.billetera_id
            assert (espejo.presupuesto_id, espejo.excluir_presupuestos) == (
                hija.presupuesto_id, hija.excluir_presupuestos)


def _controlar_lo_de_mas(sdb):
    """Lo que sobró de un reintegro cuenta el día y en la moneda en que cuenta el reintegro."""
    for anot in sdb.scalars(select(AnotacionDivision)).all():
        ids = (anot.datos_pago or {}).get("reintegro_de_mas") or ()
        if not ids or anot.transaccion_id is None:
            continue
        gasto, ingreso = (sdb.get(Transaccion, UUID(i)) for i in ids)
        cuentan = [r for r in sdb.scalars(select(Transaccion).where(
            Transaccion.reintegro_de_id == anot.transaccion_id, Transaccion.tipo_espejo == "reintegro",
            Transaccion.es_padre_cuotas.is_(False))).all()]
        assert gasto.fecha == ingreso.fecha == min(r.fecha for r in cuentan)
        assert (gasto.monto, gasto.moneda, gasto.billetera_id, gasto.saldo_aplicado) == (
            ingreso.monto, ingreso.moneda, ingreso.billetera_id, ingreso.saldo_aplicado)
        assert sdb.get(Billetera, gasto.billetera_id).moneda == gasto.moneda
        if len(cuentan) == 1 and cuentan[0].es_cuota_hija:
            assert gasto.moneda == cuentan[0].moneda


def _controlar(sdb, esc):
    _controlar_pares(sdb, esc["ana"].id)
    _controlar_lo_de_mas(sdb)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"], hoy=LEJOS)


def _todo(sdb, esc):
    """Todos los números de Ana: por día, deuda de la tarjeta, cuentas y lo que le deben."""
    uid = esc["ana"].id
    return (
        _dias(sdb, uid), _dias(sdb, uid, USD), ingreso_total(sdb, uid, hoy=LEJOS),
        ingreso_total(sdb, uid, USD, hoy=LEJOS), _deuda_visa(sdb, esc["visa"]),
        _deuda_visa(sdb, esc["visa"], USD), saldo_cuenta(sdb, esc["banco"].id),
        saldo_cuenta(sdb, esc["banco_usd"].id),
        sorted((x.moneda, x.saldo) for x in resumen(sdb, uid, hoy=LEJOS).te_deben),
    )


# --- Cuándo cuenta


@pytest.mark.parametrize("dia, cuenta", [(-10, -10), (0, 0), (9, 0)])
def test_tr1_un_pago_cuenta_al_vencer_o_al_pagarlo(sdb, esc, dia, cuenta):
    """9000 de a tres: 3000 al vencer, o el día que se paga si es antes. Borrar el pago lo vuelve."""
    uid = esc["ana"].id
    _gasto(esc)
    assert _dias(sdb, uid) == {VENCE: D("3000")}
    assert _dias(sdb, uid, hoy=VENCE - timedelta(days=1)) == {}
    _controlar(sdb, esc)
    antes = _todo(sdb, esc)
    pago = _pagar(sdb, esc["ana"], esc["visa"], dia=VENCE + timedelta(days=dia))
    assert _dias(sdb, uid) == {VENCE + timedelta(days=cuenta): D("3000")}
    assert (saldo_cuenta(sdb, esc["banco"].id), _deuda_visa(sdb, esc["visa"])) == (D("-9000"), 0)
    _controlar(sdb, esc)
    # Se corrige el día del pago: la compra y la parte de otros lo siguen.
    transaccion_service.actualizar_transaccion(
        sdb, uid, pago.id, TransaccionUpdate(fecha=VENCE - timedelta(days=3)))
    assert _dias(sdb, uid) == {VENCE - timedelta(days=3): D("3000")}
    _controlar(sdb, esc)
    _borrar(sdb, esc["ana"], pago)
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


def test_tr2_pago_en_parte_no_adelanta(sdb, esc):
    """Pagar una parte no adelanta nada; el que termina de pagar, sí."""
    uid = esc["ana"].id
    _gasto(esc)
    _pagar(sdb, esc["ana"], esc["visa"], "4000", VENCE - timedelta(days=9))
    assert _dias(sdb, uid) == {VENCE: D("3000")}
    assert _deuda_visa(sdb, esc["visa"]) == D("5000")
    _controlar(sdb, esc)
    resto = _pagar(sdb, esc["ana"], esc["visa"], "5000", VENCE - timedelta(days=2))
    assert _dias(sdb, uid) == {VENCE - timedelta(days=2): D("3000")}
    _controlar(sdb, esc)
    transaccion_service.actualizar_transaccion(
        sdb, uid, resto.id, TransaccionUpdate(monto_total_pago=D("1000")))
    assert _dias(sdb, uid) == {VENCE: D("3000")} and _deuda_visa(sdb, esc["visa"]) == D("4000")
    _controlar(sdb, esc)


def test_tr3_cambiar_las_fechas_del_resumen_y_adelantar(sdb, esc, monkeypatch):
    """Mover el vencimiento o adelantar cuotas mueve también la parte de otros."""
    uid = esc["ana"].id
    _gasto(esc, cuotas=3)
    assert _dias(sdb, uid) == {VENCE: D(1000), date(2027, 1, 5): D(1000), date(2027, 2, 5): D(1000)}
    fechas_resumen_service.actualizar_fechas_resumen(
        sdb, uid, esc["visa"].id, VENCE, date(2026, 11, 20), date(2026, 12, 9), hoy=COMPRA)
    assert _dias(sdb, uid)[date(2026, 12, 9)] == D(1000)
    _controlar(sdb, esc)
    fijar_hoy(monkeypatch, COMPRA)
    cuotas_service.adelantar_grupo(sdb, _compra(sdb, esc).grupo_cuotas_id, uid)
    assert sum(_dias(sdb, uid).values()) == D(3000)
    _controlar(sdb, esc)


# --- Igual que una compra propia de mi parte


@pytest.mark.parametrize("semilla", range(SEMILLA, SEMILLA + CORRIDAS))
def test_tr4_igual_que_una_compra_propia_de_mi_parte(sdb, esc, semilla):
    """Gemela compra sola un tercio y hace lo mismo con su tarjeta: gastan igual cada día."""
    rng = random.Random(semilla)
    otra = crear_usuario_con_banco(sdb, "Gemela")
    ana, gem = (esc["ana"], esc["visa"]), (otra["usuario"], otra["visa"])
    vencs = [v for _c, v in calendario_tarjeta_service.resumenes(
        esc["visa"], date(2026, 11, 1), date(2027, 8, 1))]
    pagos: list = []
    pagados = 0
    for _paso in range(16):
        op = rng.choice(["comprar", "comprar", "pagar", "parte", "borrar", "nombre", "categoria"])
        if op == "comprar":
            cuotas, n = rng.choice([1, 1, 3, 6]), rng.randint(1, 9)
            dia = date(2026, 11, 1) + timedelta(days=rng.randint(0, 50))
            if pagados:
                dia = max(dia, vencs[pagados - 1])  # No entra en un resumen que ya se pagó.
            _gasto(esc, str(1800 * n), cuotas, fecha=dia)
            transaccion_service.crear_transaccion(sdb, gem[0].id, TransaccionCreate(
                tipo=TipoTransaccion.EGRESO, monto=D(600 * n), moneda=ARS, fecha=dia, descripcion="Súper",
                categoria_id=esc["cats"]["comida"]["categoria"].id, metodo_pago=MetodoPago.CREDITO,
                billetera_id=otra["banco"].id, tarjeta_id=gem[1].id, es_padre_cuotas=True,
                info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=D(600 * n), tiene_interes=False)))
        elif op in ("pagar", "parte") and pagados < len(vencs):
            venc = vencs[pagados]
            total = _del_resumen(sdb, gem[1], venc)
            if total > 0:
                dia = venc - timedelta(days=rng.randint(0, 4))
                monto = (total / 2).quantize(D("0.01")) if op == "parte" else total
                pagos.append((
                    _pagar(sdb, *ana, 3 * monto, dia, venc), _pagar(sdb, *gem, monto, dia, venc)))
                pagados += 1
        elif op == "borrar" and pagos:
            de_ana, de_gem = pagos.pop()
            _borrar(sdb, ana[0], de_ana)
            _borrar(sdb, gem[0], de_gem)
            pagados -= 1
        elif op in ("nombre", "categoria") and _compra(sdb, esc) is not None:
            cambio = {"descripcion": f"Compra {_paso}"} if op == "nombre" else {
                "categoria_id": esc["cats"]["transporte"]["categoria"].id, "subcategoria_id": None}
            transaccion_service.actualizar_transaccion(
                sdb, ana[0].id, _compra(sdb, esc).id, TransaccionUpdate(**cambio))
        assert _dias(sdb, ana[0].id) == _dias(sdb, gem[0].id), (semilla, _paso, op)
        assert _deuda_visa(sdb, ana[1]) == 3 * _deuda_visa(sdb, gem[1]), (semilla, _paso, op)
        assert saldo_cuenta(sdb, esc["banco"].id) == 3 * saldo_cuenta(sdb, otra["banco"].id)
        _controlar(sdb, esc)


def _del_resumen(sdb, visa, venc):
    """Lo que falta pagar hasta ese vencimiento, con lo que quedó de antes."""
    sdb.expire_all()
    despues = sdb.scalars(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
        GrupoCuotas.tarjeta_id == visa.id, Cuota.pagada.is_(False), Cuota.fecha_vencimiento > venc)).all()
    return _deuda_visa(sdb, visa) - sum((D(monto_efectivo_cuota(c)) for c in despues), CERO)


# --- Editar, eliminar y restaurar con el resumen pagado


@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize("parte", [False, True])
def test_tr5_eliminar_y_restaurar_deja_todo_igual(sdb, esc, cuotas, parte):
    """Con el resumen pagado entero o en parte, restaurar vuelve a los mismos números."""
    g = _gasto(esc, cuotas=cuotas)
    _pagar(sdb, esc["ana"], esc["visa"], "1000" if parte else None, VENCE - timedelta(days=4))
    antes = _todo(sdb, esc)
    _ok(esc["api"].delete(_ruta(esc, g, "?version=1")), 200)
    assert _dias(sdb, esc["ana"].id) == {} or not parte
    _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": 2}))
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


def test_tr6_editar_el_monto_no_pide_la_diferencia(sdb, esc):
    """Resumen de 10000 pagado en parte (4000): si el gasto pasa a 12000, se siguen debiendo 6000."""
    g = _gasto(esc)
    transaccion_service.crear_transaccion(sdb, esc["ana"].id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(1000), moneda=ARS, fecha=COMPRA, descripcion="Mía",
        categoria_id=esc["cats"]["comida"]["categoria"].id, metodo_pago=MetodoPago.CREDITO,
        billetera_id=esc["banco"].id, tarjeta_id=esc["visa"].id, es_padre_cuotas=True,
        info_cuotas=InfoCuotas(cantidad_cuotas=1, monto_total=D(1000), tiene_interes=False)))
    _pagar(sdb, esc["ana"], esc["visa"], "4000")
    assert _deuda_visa(sdb, esc["visa"]) == D(6000)
    r = esc["api"].put(_ruta(esc, g), json={
        "version": 1, "descripcion": "Súper", "total": "12000", "fecha": COMPRA.isoformat(),
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}]})
    _ok(r)
    assert _deuda_visa(sdb, esc["visa"]) == D(6000)
    assert _dias(sdb, esc["ana"].id) == {VENCE: D(5000)}  # 4000 de mi parte y 1000 de la mía.
    assert saldo_cuenta(sdb, esc["banco"].id) == D(-4000)
    _controlar(sdb, esc)


# --- Dólares


@pytest.mark.parametrize("cuotas", [1, 3])
def test_tr7_dolares_pagados_con_pesos(sdb, esc, cuotas):
    """USD 90 de a tres pagados con pesos: mi parte cuenta en pesos y me siguen debiendo dólares."""
    uid = esc["ana"].id
    _gasto(esc, "90", cuotas, "USD")
    antes = _todo(sdb, esc)
    assert sum(_dias(sdb, uid, USD).values()) == D(30) and _dias(sdb, uid) == {}
    pago = _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco"].id,
                  pesificar=True, total_pesos=D(150000))
    assert _dias(sdb, uid) == {VENCE: D(50000)}
    assert sum(_dias(sdb, uid, USD).values()) == D(30) - D(30) / cuotas
    assert saldo_cuenta(sdb, esc["banco"].id) == D(-150000)
    assert saldo_cuenta(sdb, esc["banco_usd"].id) == CERO
    te_deben = resumen(sdb, uid, hoy=LEJOS).te_deben
    assert [(x.moneda, x.saldo) for x in te_deben] == [("USD", D(60))]
    _controlar(sdb, esc)
    _borrar(sdb, esc["ana"], pago)
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


def test_tr8_dolares_con_pesos_editar_eliminar_y_restaurar(sdb, esc):
    """Con el resumen en dólares pagado con pesos, cambiar el gasto no pierde los pesos."""
    uid = esc["ana"].id
    g = _gasto(esc, "90", 1, "USD")
    _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco"].id,
           pesificar=True, total_pesos=D(150000))
    antes = _todo(sdb, esc)
    _ok(esc["api"].put(_ruta(esc, g), json={
        "version": 1, "descripcion": "Hotel", "total": "90", "moneda": "USD", "fecha": COMPRA.isoformat(),
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}]}))
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)
    _ok(esc["api"].delete(_ruta(esc, g, "?version=2")))
    assert _dias(sdb, uid) == {} and _dias(sdb, uid, USD) == {}
    _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": 3}))
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


def test_tr9_dolares_con_dolares_y_centavos(sdb, esc):
    """Pagado con dólares sigue en dólares; con centavos que no dan justo, el par se compensa igual."""
    _gasto(esc, "100.01", 3, "USD")
    _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco_usd"].id)
    assert _dias(sdb, esc["ana"].id) == {}
    _controlar(sdb, esc)
    _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco"].id, pesificar=True,
           total_pesos=D("49999.99"), dia=date(2027, 1, 5), venc=date(2027, 1, 5))
    _controlar(sdb, esc)
    (pesos,) = _dias(sdb, esc["ana"].id).values()
    assert D("16600") < pesos < D("16700")


# --- Reintegros


@pytest.mark.parametrize("repartir", [False, True])
@pytest.mark.parametrize("donde", ["resumen", "cuenta"])
def test_tr10_reintegro_al_resumen_o_a_una_cuenta(sdb, esc, repartir, donde):
    """900 al resumen bajan la tarjeta; a una cuenta, entran ahí. Eliminar y restaurar lo respeta."""
    uid = esc["ana"].id
    caja = crear_cuenta(sdb, esc["ana"], "Caja", fecha_creacion=DESDE)
    sdb.commit()
    g = _gasto(esc)
    a_donde = {"destino": "cuenta", "billetera_id": str(caja.id)} if donde == "cuenta" else {
        "destino": "resumen"}
    det = _ok(esc["api"].post(_ruta(esc, g, "/reintegro"), json={
        "version": 1, "monto": "900", "repartir": repartir, "fecha": COMPRA.isoformat(), **a_donde}))
    assert det["reintegro"]["repartido"] is repartir
    assert sum(_dias(sdb, uid).values()) == D(2700 if repartir else 2100)
    esperado = (D(900), D(9000)) if donde == "cuenta" else (CERO, D(8100))
    assert (saldo_cuenta(sdb, caja.id), _deuda_visa(sdb, esc["visa"])) == esperado
    _controlar(sdb, esc)
    antes = _todo(sdb, esc)
    _ok(esc["api"].delete(_ruta(esc, g, f"?version={det['version']}")))
    assert saldo_cuenta(sdb, caja.id) == CERO
    _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": det["version"] + 1}))
    assert (saldo_cuenta(sdb, caja.id), _deuda_visa(sdb, esc["visa"])) == esperado
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


@pytest.mark.parametrize("repartir", [False, True])
def test_tr11_reintegro_en_pesos_de_una_compra_en_dolares(sdb, esc, repartir):
    """USD 90 pagados con 90000 pesos y vuelven 9000 pesos a la cuenta: son USD 9."""
    g = _gasto(esc, "90", 1, "USD")
    _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco"].id,
           pesificar=True, total_pesos=D(90000))
    det = _ok(esc["api"].post(_ruta(esc, g, "/reintegro"), json={
        "version": 1, "repartir": repartir, "fecha": VENCE.isoformat(), "destino": "cuenta",
        "billetera_id": str(esc["banco"].id), "monto_pesos": "9000"}))
    assert D(det["reintegro"]["monto"]) == D(9) and D(det["reintegro"]["de_mas"]) == 0
    assert saldo_cuenta(sdb, esc["banco"].id) == D(-81000)
    assert _dias(sdb, esc["ana"].id) == {VENCE: D(27000 if repartir else 21000)}
    assert ingreso_total(sdb, esc["ana"].id, hoy=LEJOS) == ingreso_total(sdb, esc["ana"].id, USD, LEJOS) == 0
    _controlar(sdb, esc)
    antes = _todo(sdb, esc)
    _ok(esc["api"].delete(_ruta(esc, g, f"?version={det['version']}")))
    _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": det["version"] + 1}))
    assert _todo(sdb, esc) == antes


def _ingresos(sdb, uid, moneda=ARS, hoy=LEJOS):
    return ingreso_total(sdb, uid, moneda, hoy)


@pytest.mark.parametrize("cuotas", [1, 3])
def test_tr18_lo_que_sobra_del_reintegro_cuenta_con_el_resumen(sdb, esc, cuotas):
    """Me toca 3000 y vuelven 5000 al resumen: los 2000 que me quedan cuentan con él, o al pagarlo."""
    uid, antes_de = esc["ana"].id, VENCE - timedelta(days=1)
    g = _gasto(esc, cuotas=cuotas)
    det = _ok(esc["api"].post(_ruta(esc, g, "/reintegro"), json={
        "version": 1, "monto": "5000", "fecha": COMPRA.isoformat(), "destino": "resumen"}))
    assert D(det["reintegro"]["de_mas"]) == 2000
    assert _ingresos(sdb, uid, hoy=antes_de) == 0 and _dias(sdb, uid, hoy=antes_de) == {}
    assert _ingresos(sdb, uid, hoy=VENCE) == 2000 and sum(_dias(sdb, uid).values()) == 0
    _controlar(sdb, esc)
    antes = _todo(sdb, esc)
    if cuotas == 1:  # Con 3 cuotas, el primer resumen queda a favor y no hay nada que pagar.
        dia = VENCE - timedelta(days=10)
        pago = _pagar(sdb, esc["ana"], esc["visa"], dia=dia)
        assert _ingresos(sdb, uid, hoy=dia - timedelta(days=1)) == 0
        assert _ingresos(sdb, uid, hoy=dia) == 2000 and _dias(sdb, uid) == {}
        assert saldo_cuenta(sdb, esc["banco"].id) == -4000
        _controlar(sdb, esc)
        _borrar(sdb, esc["ana"], pago)
        assert _todo(sdb, esc) == antes
    _ok(esc["api"].delete(_ruta(esc, g, f"?version={det['version']}")))
    assert _ingresos(sdb, uid) == 0
    _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": det["version"] + 1}))
    assert _todo(sdb, esc) == antes
    _controlar(sdb, esc)


def test_tr18_a_una_cuenta_sobra_el_dia_que_llega(sdb, esc):
    """Si la plata vuelve a una cuenta, lo que sobra cuenta ese día, se pague cuando se pague."""
    uid, llega = esc["ana"].id, date(2026, 11, 25)
    _ok(esc["api"].post(_ruta(esc, _gasto(esc), "/reintegro"), json={
        "version": 1, "monto": "5000", "fecha": llega.isoformat(), "destino": "cuenta",
        "billetera_id": str(esc["banco"].id)}))
    for _ in range(2):
        assert _ingresos(sdb, uid, hoy=llega - timedelta(days=1)) == 0
        assert _ingresos(sdb, uid, hoy=llega) == 2000
        assert sum(_dias(sdb, uid).values()) == 0
        _controlar(sdb, esc)
        if not sdb.scalars(select(Cuota).where(Cuota.pagada.is_(True))).all():
            _pagar(sdb, esc["ana"], esc["visa"])


@pytest.mark.parametrize("primero", ["reintegro", "pago"])
def test_tr19_lo_que_sobra_en_dolares_pagados_con_pesos(sdb, esc, primero):
    """
    USD 90, me tocan 30 y vuelven 50: los 20 que sobran pasan a pesos con el resumen. Si el reintegro
    llega con ese resumen ya pagado, va al siguiente y sigue en dólares.
    """
    uid, g = esc["ana"].id, _gasto(esc, "90", 1, "USD")

    def reintegrar():
        return _ok(esc["api"].post(_ruta(esc, g, "/reintegro"), json={
            "version": 1, "monto": "50", "fecha": COMPRA.isoformat(), "destino": "resumen"}))

    def pagar(pesos):
        return _pagar(sdb, esc["ana"], esc["visa"], moneda=USD, billetera_id=esc["banco"].id,
                      pesificar=True, total_pesos=D(pesos))

    if primero == "pago":
        pagar(90000)
        reintegrar()
        _controlar(sdb, esc)
        assert _dias(sdb, uid) == {VENCE: 30000} and sum(_dias(sdb, uid, USD).values()) == -30
        assert (_ingresos(sdb, uid), _ingresos(sdb, uid, USD)) == (0, 20)
        return
    reintegrar()
    antes = _todo(sdb, esc)
    pago = pagar(40000)
    _controlar(sdb, esc)
    assert _dias(sdb, uid) == {} and _dias(sdb, uid, USD) == {}
    assert (_ingresos(sdb, uid), _ingresos(sdb, uid, USD)) == (20000, 0)
    _borrar(sdb, esc["ana"], pago)
    assert _todo(sdb, esc) == antes and _ingresos(sdb, uid, USD) == 20
    _controlar(sdb, esc)


def test_tr20_lo_que_sobra_del_descuento_cuenta_con_la_compra(sdb, esc):
    """Me toca 3000 y el descuento es de 4000: los 1000 que me quedan cuentan con el resumen."""
    uid, dia = esc["ana"].id, VENCE - timedelta(days=10)
    _gasto(esc, ajuste={"tipo": "descuento", "monto": "4000", "compartir": False})
    assert _ingresos(sdb, uid, hoy=VENCE - timedelta(days=1)) == 0
    assert _ingresos(sdb, uid, hoy=VENCE) == 1000 and _dias(sdb, uid) == {}
    antes = _todo(sdb, esc)
    pago = _pagar(sdb, esc["ana"], esc["visa"], dia=dia)
    assert _ingresos(sdb, uid, hoy=dia) == 1000 and _dias(sdb, uid) == {}
    _controlar(sdb, esc)
    _borrar(sdb, esc["ana"], pago)
    assert _todo(sdb, esc) == antes


@pytest.mark.parametrize("datos", [
    {"monto": "900", "destino": "cuenta"},
    {"monto": "900", "destino": "resumen", "resumen": "pagado"},
    {"monto": "900", "destino": "cuenta", "billetera_id": str(uuid4())},
    {"destino": "resumen"},
    {"monto_pesos": "900"},
])
def test_tr12_reintegro_mal_cargado_no_cambia_nada(sdb, esc, datos):
    g = _gasto(esc)
    antes = _todo(sdb, esc)
    r = esc["api"].post(_ruta(esc, g, "/reintegro"), json={"version": 1, **datos})
    assert r.status_code in (400, 422), r.text
    assert _todo(sdb, esc) == antes


# --- Presupuesto elegido


def _presupuesto(sdb, usuario):
    p = Presupuesto(
        usuario_id=usuario.id, nombre="Viaje", monto=D(50000), moneda=ARS,
        periodo=PeriodoPresupuestoTipo.MENSUAL, renovacion=RenovacionPresupuesto.AUTOMATICA,
        estado=EstadoPresupuesto.ACTIVO)
    sdb.add(p)
    sdb.commit()
    return p.id


@pytest.mark.parametrize("cuotas", [1, 3])
def test_tr13_el_presupuesto_elegido_se_conserva(sdb, esc, cuotas):
    """La parte de otros va al presupuesto de la compra; editar, eliminar y restaurar no lo pierden."""
    uid, pid = esc["ana"].id, _presupuesto(sdb, esc["ana"])
    g = _gasto(esc, cuotas=cuotas)

    def elegido():
        return set(sdb.execute(select(Transaccion.presupuesto_id, Transaccion.excluir_presupuestos).where(
            Transaccion.usuario_id == uid, Transaccion.tipo == TipoTransaccion.EGRESO,
            Transaccion.rol_deuda.is_(None))).all())

    for datos, esperado in (
        ({"presupuesto_id": pid}, {(pid, False)}),
        ({"excluir_presupuestos": True, "presupuesto_id": None}, {(None, True)}),
    ):
        transaccion_service.actualizar_transaccion(sdb, uid, _compra(sdb, esc).id, TransaccionUpdate(**datos))
        assert elegido() == esperado
        v = _ok(esc["api"].get(_ruta(esc, g)))["version"]
        _ok(esc["api"].put(_ruta(esc, g), json={
            "version": v, "descripcion": "Súper", "total": "12000", "fecha": COMPRA.isoformat(),
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}]}))
        assert elegido() == esperado
        _ok(esc["api"].delete(_ruta(esc, g, f"?version={v + 1}")))
        _ok(esc["api"].post(_ruta(esc, g, "/restaurar"), json={"version": v + 2}))
        assert elegido() == esperado
        _controlar(sdb, esc)
        _ok(esc["api"].put(_ruta(esc, g), json={
            "version": v + 3, "descripcion": "Súper", "total": "9000", "fecha": COMPRA.isoformat(),
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}]}))


def test_tr14_cambiar_una_sola_cuota_lleva_su_parte(sdb, esc):
    """Cambiar la categoría y el presupuesto de una cuota cambia la parte de otros de esa cuota."""
    uid, pid = esc["ana"].id, _presupuesto(sdb, esc["ana"])
    _gasto(esc, cuotas=3)
    cuota, espejo, _ = pares_por_cuota(sdb, _compra(sdb, esc))[1]
    nueva = esc["cats"]["transporte"]["categoria"].id
    transaccion_service.actualizar_transaccion(sdb, uid, cuota.transaccion_id, TransaccionUpdate(
        categoria_id=nueva, subcategoria_id=None, presupuesto_id=pid))
    sdb.expire_all()
    assert [e.categoria_id == nueva for _c, e, _p in pares_por_cuota(sdb, _compra(sdb, esc))] == [
        False, True, False]
    assert sdb.get(Transaccion, espejo.id).presupuesto_id == pid
    _controlar(sdb, esc)


# --- El mes de cada persona


def test_tr15_cada_persona_en_su_mes(sdb, monkeypatch):
    """El mismo gasto cae en el mes de cada una: Ana cobra el 1 y Beto, que cobra el 9, lo ve antes."""
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", True)
    esc = _preparar(sdb, monkeypatch, armar_escenario_compartido(sdb, monkeypatch))
    ana, beto = esc["ana"], esc["beto"]
    _gasto(esc, "9000")  # Ana, con tarjeta: cuenta el 7/12.
    r = post_gasto(esc["api"], esc["gid"], {
        "descripcion": "Nafta", "total": "3000", "fecha": "2026-12-07",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"cuenta_id": str(esc["banco"].id)}})
    _ok(r, 201)
    for f in (date(2026, 10, 9), date(2026, 11, 9), date(2026, 12, 9), date(2027, 1, 9)):
        sdb.add(InicioMes(usuario_id=beto.id, fecha=f, origen="cobro"))
    sdb.commit()

    def del_mes(usuario, dia):
        sdb.expire_all()
        desde, hasta = get_ciclo_fechas(usuario, dia)
        return sum((m for f, m in _dias(sdb, usuario.id).items() if desde <= f <= hasta), CERO)

    assert get_ciclo_fechas(ana, VENCE)[0] == date(2026, 12, 1)
    assert get_ciclo_fechas(beto, VENCE)[0] == date(2026, 11, 9)
    assert del_mes(ana, date(2026, 12, 20)) == D(4000) and del_mes(ana, date(2026, 11, 20)) == 0
    # A Beto le toca 3000 el día de la compra (10/11) y 1000 el 7/12: los dos en su mes del 9/11.
    assert del_mes(beto, date(2026, 11, 20)) == D(4000) and del_mes(beto, date(2026, 12, 20)) == 0
    verificar_ambos(sdb, esc, hoy=LEJOS)


@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize("hoy", [date(2026, 11, 25), date(2026, 12, 3), date(2026, 12, 20)])
def test_tr17_fin_de_mes_ve_salir_el_resumen_entero(sdb, esc, monkeypatch, cuotas, hoy):
    """De la cuenta van a salir los 9000: fin de mes da igual que si la compra fuera toda mía."""
    otra = crear_usuario_con_banco(sdb, "Gemela")
    fijar_hoy(monkeypatch, hoy)
    _gasto(esc, cuotas=cuotas)
    transaccion_service.crear_transaccion(sdb, otra["usuario"].id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=D(9000), moneda=ARS, fecha=COMPRA, descripcion="Súper",
        categoria_id=esc["cats"]["comida"]["categoria"].id, metodo_pago=MetodoPago.CREDITO,
        billetera_id=otra["banco"].id, tarjeta_id=otra["visa"].id, es_padre_cuotas=True,
        info_cuotas=InfoCuotas(cantidad_cuotas=cuotas, monto_total=D(9000), tiene_interes=False)))
    sdb.expire_all()
    ana, gemela = (
        vars(fin_de_mes_service.calcular_fin_de_mes(sdb, u, hoy=hoy))
        for u in (esc["ana"], otra["usuario"]))
    de_ana, de_gemela = ana.pop("compromisos_ars"), gemela.pop("compromisos_ars")
    assert ana == gemela
    assert [(c["monto"], c["fecha_cobro"]) for c in de_ana] == [
        (c["monto"], c["fecha_cobro"]) for c in de_gemela]


# --- Todo mezclado


@pytest.mark.parametrize("semilla", range(SEMILLA, SEMILLA + CORRIDAS))
def test_tr16_al_azar(sdb, esc, semilla):
    """Pesos y dólares, cuotas, pagos con pesos o dólares, reintegros, editar y eliminar al azar."""
    rng = random.Random(semilla)
    uid, visa, api = esc["ana"].id, esc["visa"], esc["api"]
    master = crear_tarjeta(sdb, esc["ana"], esc["banco"], "Master", dia_cierre=28, dia_vencimiento=10)
    sdb.commit()
    vivos: dict[str, dict] = {}
    pagos: list = []
    en_parte = cargo_despues = dolares_con_pesos = corrigio = False
    for _paso in range(PASOS):
        op = rng.choice(["gasto", "gasto", "pagar", "parte", "borrar", "editar", "eliminar", "reintegro"])
        if op == "gasto":
            moneda = rng.choice(["ARS", "USD"])
            g = _gasto(esc, f"{rng.randint(100, 90000)}.{rng.randint(0, 99):02d}", rng.choice([1, 2, 3]),
                       moneda, date(2026, 11, 1) + timedelta(days=rng.randint(0, 40)),
                       mi_pago={"tarjeta_id": str(rng.choice([visa, master]).id),
                                "cuotas": rng.choice([1, 1, 2, 3])})
            vivos[g["id"]] = g
            cargo_despues = cargo_despues or en_parte
        elif op in ("pagar", "parte"):
            tarjeta, moneda = rng.choice([visa, master]), rng.choice([ARS, USD])
            sdb.expire_all()
            venc = sdb.scalars(select(Cuota.fecha_vencimiento).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
                               .where(GrupoCuotas.tarjeta_id == tarjeta.id, GrupoCuotas.moneda == moneda,
                                      Cuota.pagada.is_(False)).order_by(Cuota.fecha_vencimiento)).first()
            if venc is None or _del_resumen_de(sdb, tarjeta, venc, moneda) <= 1:
                continue
            en_parte = en_parte or op == "parte"
            con_pesos = moneda == USD and rng.random() < 0.6
            debe = _del_resumen_de(sdb, tarjeta, venc, moneda)
            extra = {"billetera_id": (esc["banco"] if con_pesos or moneda == ARS else esc["banco_usd"]).id}
            if con_pesos:
                dolares_con_pesos = True
                extra |= {"pesificar": True, "cotizacion_personalizada": D(rng.randint(900, 1600))}
            pagos.append(_pagar(
                sdb, esc["ana"], tarjeta, (debe / 2).quantize(D("0.01")) if op == "parte" else None,
                venc - timedelta(days=rng.randint(0, 12)), venc, moneda, **extra).id)
        elif op == "borrar" and pagos:
            pago = sdb.get(Transaccion, pagos.pop())
            if pago is not None:
                _borrar(sdb, esc["ana"], pago)
        elif vivos:
            g = vivos[rng.choice(list(vivos))]
            v = _ok(api.get(_ruta(esc, g)))
            if op == "eliminar":
                antes = _todo(sdb, esc)
                _ok(api.delete(_ruta(esc, g, f"?version={v['version']}")))
                _controlar(sdb, esc)
                _ok(api.post(_ruta(esc, g, "/restaurar"), json={"version": v["version"] + 1}))
                # Si se corrigió un monto después de un pago en parte, la diferencia no se había pedido;
                # al volver a aplicar ese pago, la tarjeta debe lo comprado menos lo pagado.
                if not corrigio:
                    # Una compra cargada después del pago en parte entra en él al volver a aplicarlo,
                    # como fuera de los grupos: cambia qué día cuenta, no lo que se debe.
                    desde = 4 if cargo_despues else 0
                    assert _todo(sdb, esc)[desde:] == antes[desde:], (semilla, _paso)
            elif op == "reintegro":
                parte = rng.choice([rng.randint(1, 9), rng.randint(1, 9), rng.randint(35, 60)])
                monto = (D(v["total"]) * parte / 100).quantize(D("0.01"))
                cuenta = esc["banco"] if v["moneda"] == "ARS" else esc["banco_usd"]
                donde = rng.choice([{}, {"destino": "resumen"},
                                    {"destino": "cuenta", "billetera_id": str(cuenta.id)}])
                _ok(api.post(_ruta(esc, g, "/reintegro"), json={
                    "version": v["version"], "monto": str(monto), "repartir": rng.random() < 0.5, **donde}))
            elif op == "editar":
                r = api.put(_ruta(esc, g), json={
                    "version": v["version"], "descripcion": f"Otro {_paso}",
                    "total": str((D(v["total"]) * rng.randint(100, 140) / 100).quantize(D("0.01"))),
                    "moneda": v["moneda"], "fecha": v["fecha"],
                    "pagadores": [{"participante_id": esc["pids"]["Ana"]}]})
                assert r.status_code in (200, 400), r.text  # Con reintegro la compra no se rehace.
                corrigio = corrigio or en_parte
        _controlar(sdb, esc)
        neto = [sum(_dias(sdb, uid, m).values()) for m in (ARS, USD)]
        # Un reintegro en dólares de algo que se pagó con pesos resta en dólares, como siempre.
        assert neto[0] >= 0 and (neto[1] >= 0 or dolares_con_pesos), (semilla, _paso, op, neto)


def _del_resumen_de(sdb, tarjeta, venc, moneda):
    sdb.expire_all()
    despues = sdb.scalars(select(Cuota).join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id).where(
        GrupoCuotas.tarjeta_id == tarjeta.id, GrupoCuotas.moneda == moneda,
        Cuota.pagada.is_(False), Cuota.fecha_vencimiento > venc)).all()
    return _deuda_visa(sdb, tarjeta, moneda) - sum((D(monto_efectivo_cuota(c)) for c in despues), CERO)


@pytest.mark.parametrize("cuotas", [1, 3])
@pytest.mark.parametrize("via", ["transaccion", "grupo_cuotas"])
def test_tr21_corregir_monto_dolares_pagado_con_pesos_grupo_borrado(sdb, esc, cuotas, via):
    """USD 90 en 1 o 3 cuotas pagado el 1er resumen con pesos y grupo borrado: corregir a USD 96."""
    uid = esc["ana"].id
    _gasto(esc, "90", cuotas, "USD")
    pesos_pagados = D(117000) if cuotas == 1 else D(39000)
    _pagar(
        sdb,
        esc["ana"],
        esc["visa"],
        moneda=USD,
        billetera_id=esc["banco"].id,
        pesificar=True,
        total_pesos=pesos_pagados,
    )
    compra = _compra(sdb, esc)
    assert compra is not None and compra.grupo_cuotas_id is not None
    compra_id, grupo_cuotas_id = compra.id, compra.grupo_cuotas_id

    _ok(esc["api"].delete(f"/division/grupos/{esc['gid']}?version=1"), 204)

    if via == "transaccion":
        _ok(esc["api"].patch(f"/transacciones/{compra_id}", json={"monto": "96"}))
    else:
        _ok(
            esc["api"].patch(
                f"/grupos-cuotas/{grupo_cuotas_id}",
                json={"monto_total_nuevo": "96"},
            )
        )

    assert saldo_cuenta(sdb, esc["banco"].id) == -pesos_pagados
    assert saldo_cuenta(sdb, esc["banco_usd"].id) == CERO
    te_deben = resumen(sdb, uid, hoy=LEJOS).te_deben
    assert [(x.moneda, x.saldo) for x in te_deben] == [("USD", D(60))]

    gasto_ars = sum(_dias(sdb, uid, ARS).values(), CERO)
    esperado_ars = D(43875) if cuotas == 1 else D(14625)
    assert abs(gasto_ars - esperado_ars) <= D(1)

    gasto_usd = sum(_dias(sdb, uid, USD).values(), CERO)
    esperado_usd = CERO if cuotas == 1 else D(24)
    assert gasto_usd == esperado_usd

    _controlar_pares(sdb, uid)
