"""
tests/test_v8_renombrar_repetidas.py — V8 (decisión 2A): cuentas con el mismo nombre dentro de
una billetera, de antes de VD. A la repetida se le suma la moneda si es de otra moneda, o un
número si es de la misma; la primera conserva su nombre y ningún saldo cambia.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from app.models.billetera import EstadoBilletera
from app.models.usuario import Moneda
from app.services import contenedores_service
from scripts.datos import renombrar_cuentas_repetidas as rcr
from tests.test_vd_validaciones import _contenedor, _cuenta_en
from tests.test_ve_tasas import _usuario, sdb_fixture

_ = sdb_fixture


def _c(nombre, moneda="ARS", cont="A", estado="activa", principal=False, dia=1, id_=None):
    """Cuenta de mentira para probar la regla sin base."""
    return SimpleNamespace(
        id=id_ or uuid4(), contenedor_id=cont, nombre=nombre, moneda=moneda, estado=estado,
        es_principal=principal, fecha_creacion=datetime(2026, 1, dia, 12, tzinfo=timezone.utc),
    )


def test_r1_otra_moneda_suma_la_moneda():
    a, b = _c("Galicia", "ARS", dia=1), _c("Galicia", "USD", dia=2)
    assert [(c is b, n, m) for c, n, m in rcr.propuestas([a, b])] == [(True, "Galicia dólares", "moneda")]
    a, b = _c("Caja", "USD", dia=1), _c("caja", "ARS", dia=2)
    assert [(n, m) for _, n, m in rcr.propuestas([a, b])] == [("caja pesos", "moneda")]


def test_r2_misma_moneda_suma_un_numero_libre():
    cuentas = [_c("Ahorro", dia=1), _c("ahorro", dia=2), _c("AHORRO", dia=3), _c("Ahorro 2", dia=4)]
    assert sorted(n for _, n, _ in rcr.propuestas(cuentas)) == ["AHORRO 4", "ahorro 3"]
    assert all(m == "numero" for _, _, m in rcr.propuestas(cuentas))


def test_r3_conserva_el_nombre_la_activa_la_principal_y_la_mas_vieja():
    vieja = _c("Pesos", dia=1)
    principal = _c("Pesos", dia=5, principal=True)
    archivada = _c("Pesos", dia=1, estado="archivada")
    cambiadas = {id(c) for c, _, _ in rcr.propuestas([archivada, vieja, principal])}
    assert id(principal) not in cambiadas
    assert cambiadas == {id(vieja), id(archivada)}


def test_r4_nombre_que_ya_dice_moneda_o_tomado_va_con_numero():
    a, b = _c("Dólares", "ARS", dia=1), _c("dolares", "USD", dia=2)
    assert [(n, m) for _, n, m in rcr.propuestas([a, b])] == [("dolares 2", "numero")]
    a, b, c = _c("Galicia", "ARS", dia=1), _c("Galicia", "USD", dia=2), _c("Galicia dólares", "USD", dia=3)
    assert [(n, m) for _, n, m in rcr.propuestas([a, b, c])] == [("Galicia 2", "numero")]


def test_r5_billeteras_distintas_y_sin_contenedor_no_se_tocan():
    cuentas = [_c("Pesos", cont="A"), _c("Pesos", cont="B"), _c("Pesos", cont=None), _c("Pesos", cont=None)]
    assert rcr.propuestas(cuentas) == []
    assert rcr.contar_repetidos(cuentas) == 0


def test_r6_nombre_largo_entra_en_100():
    base = "x" * 100
    a, b = _c(base, dia=1), _c(base, dia=2)
    (_, nuevo, _), = rcr.propuestas([a, b])
    assert len(nuevo) == 100 and nuevo.endswith(" 2")


def test_r7_aplicar_en_base_cambia_solo_nombres_y_deja_respaldo(sdb, tmp_path):
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    a = _cuenta_en(sdb, u, cont, "Galicia", saldo="1000")
    b = _cuenta_en(sdb, u, cont, "Galicia", saldo="250")
    b.moneda = Moneda.USD
    b.fecha_creacion = datetime(2026, 10, 1, tzinfo=timezone.utc)  # sin empate con a (desempate por id = azar)
    c = _cuenta_en(sdb, u, cont, "galicia", saldo="70")
    c.fecha_creacion = datetime(2027, 1, 1, tzinfo=timezone.utc)
    sdb.commit()
    saldos = {x.id: (x.saldo_actual, x.saldo_inicial) for x in (a, b, c)}

    sim = rcr.simular(sdb)
    assert (sim["repetidos"], sim["cambios"], sim["con_moneda"], sim["con_numero"]) == (1, 2, 1, 1)
    assert (a.nombre, b.nombre, c.nombre) == ("Galicia", "Galicia", "galicia")

    res, archivo = rcr.aplicar(sdb, tmp_path)
    assert res == {"cambios": 2, "con_moneda": 1, "con_numero": 1, "repetidos_despues": 0}
    sdb.expire_all()
    assert {x.nombre for x in (a, b, c)} == {"Galicia", "Galicia dólares", "galicia 2"}
    assert a.nombre == "Galicia"
    assert {x.id: (x.saldo_actual, x.saldo_inicial) for x in (a, b, c)} == saldos
    assert contenedores_service.cuenta_con_nombre(sdb, cont.id, "GALICIA DOLARES").id == b.id
    filas = json.loads(archivo.read_text(encoding="utf-8"))
    assert sorted((f["antes"], f["despues"]) for f in filas) == [("Galicia", "Galicia dólares"), ("galicia", "galicia 2")]

    res2, archivo2 = rcr.aplicar(sdb, tmp_path)
    assert res2["cambios"] == 0 and archivo2 is None

    assert rcr.revertir(sdb, archivo) == 2
    sdb.expire_all()
    assert (a.nombre, b.nombre, c.nombre) == ("Galicia", "Galicia", "galicia")
    assert {x.id: (x.saldo_actual, x.saldo_inicial) for x in (a, b, c)} == saldos
    assert Decimal(str(a.saldo_actual)) == Decimal("1000")
    assert b.estado == EstadoBilletera.ACTIVA
