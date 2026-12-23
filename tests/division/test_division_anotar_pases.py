"""
7.14 D2 parte 1 — Anotación de pases hechos en mis cuentas y fecha acordada (AP1-AP6).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.models.division import ANOTACION_ANOTADO, ANOTACION_SOLO_DEUDA
from app.models.transaccion import Transaccion
from app.services.deudas.cerradas import deudas_cerradas
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    crear_cuenta,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    gasto_total,
    ingreso_total,
    post_gasto,
    resumen,
    saldo_cuenta,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error


def _cargar_an2(esc: dict) -> None:
    r1 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r1.status_code == 201, r1.text
    r2 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r2.status_code == 201, r2.text


def _cargar_an3(esc: dict) -> None:
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r.status_code == 201, r.text


def test_ap1_caro_pasa_5000_a_ana_a_banco(sdb, monkeypatch):
    """AP1: desde AN2, Caro pasa 5000 a Ana a Banco: saldo -5000, gasto 5000, ingreso 0, sin deudas."""
    esc = armar_escenario(sdb, monkeypatch)
    _cargar_an2(esc)

    rp = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "5000",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    assert rp.status_code == 201, rp.text
    assert rp.json()["mi_anotacion"]["estado"] == ANOTACION_ANOTADO
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-5000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("5000.00")
    assert ingreso_total(sdb, esc["ana"].id) == CERO

    res = resumen(sdb, esc["ana"].id)
    assert res.te_deben == [] and res.debes == []
    assert deudas_cerradas(sdb, esc["ana"].id, hoy=HOY) == []
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ap2_ana_pasa_1666_67_a_beto_desde_banco(sdb, monkeypatch):
    """AP2: desde AN3, Ana pasa 1666.67 a Beto desde Banco: saldo -1666.67, gasto 1666.67, sin deudas."""
    esc = armar_escenario(sdb, monkeypatch)
    _cargar_an3(esc)

    rp = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Ana"],
            "a_id": esc["pids"]["Beto"],
            "monto": "1666.67",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    assert rp.status_code == 201, rp.text
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-1666.67")
    assert gasto_total(sdb, esc["ana"].id) == D("1666.67")
    assert ingreso_total(sdb, esc["ana"].id) == CERO
    res = resumen(sdb, esc["ana"].id)
    assert res.te_deben == [] and res.debes == []
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ap3_pasar_de_mas(sdb, monkeypatch):
    """AP3: desde AN3, Ana pasa 2000 -> Te deben 333.33."""
    esc = armar_escenario(sdb, monkeypatch)
    _cargar_an3(esc)

    rp = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Ana"],
            "a_id": esc["pids"]["Beto"],
            "monto": "2000",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    assert rp.status_code == 201, rp.text
    res = resumen(sdb, esc["ana"].id)
    assert res.debes == []
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("333.33")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ap4_enganchar_ingreso_y_egreso_y_eliminar(sdb, monkeypatch):
    """AP4: enganchar ingreso de 5000 (y egreso de 1666.67); eliminar deja la fila igual que antes."""
    esc = armar_escenario(sdb, monkeypatch)
    _cargar_an2(esc)

    # 1. Ingreso de 5000 con fecha anterior -> si no viene fecha en el pase, toma la de la tx.
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", date(2026, 12, 20))
    cols_ing = {c.name: getattr(ing, c.name) for c in Transaccion.__table__.columns}
    assert ingreso_total(sdb, esc["ana"].id) == D("5000.00")

    rp1 = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "5000",
            "transaccion_id": str(ing.id),
        },
    )
    assert rp1.status_code == 201, rp1.text
    assert rp1.json()["fecha"] == "2026-12-20"
    assert ingreso_total(sdb, esc["ana"].id) == CERO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    rd1 = esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{rp1.json()['id']}")
    assert rd1.status_code == 200, rd1.text
    sdb.expire_all()
    ing_despues = sdb.get(Transaccion, ing.id)
    assert {c.name: getattr(ing_despues, c.name) for c in Transaccion.__table__.columns} == cols_ing
    assert ingreso_total(sdb, esc["ana"].id) == D("5000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # 2. Egreso de 1666.67 en otro escenario desde AN3.
    esc2 = armar_escenario(sdb, monkeypatch)
    _cargar_an3(esc2)
    eg = crear_gasto_suelto(sdb, esc2["ana"], esc2["banco"], esc2["cats"], "1666.67", HOY, "Pago a Beto")
    cols_eg = {c.name: getattr(eg, c.name) for c in Transaccion.__table__.columns}
    assert gasto_total(sdb, esc2["ana"].id) == D("3333.34")  # 1666.67 + 1666.67

    rp2 = esc2["api"].post(
        f"/division/grupos/{esc2['gid']}/pases",
        json={
            "de_id": esc2["pids"]["Ana"],
            "a_id": esc2["pids"]["Beto"],
            "monto": "1666.67",
            "transaccion_id": str(eg.id),
        },
    )
    assert rp2.status_code == 201, rp2.text
    assert gasto_total(sdb, esc2["ana"].id) == D("1666.67")
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])

    rd2 = esc2["api"].delete(f"/division/grupos/{esc2['gid']}/pases/{rp2.json()['id']}")
    assert rd2.status_code == 200, rd2.text
    sdb.expire_all()
    eg_despues = sdb.get(Transaccion, eg.id)
    assert {c.name: getattr(eg_despues, c.name) for c in Transaccion.__table__.columns} == cols_eg
    assert gasto_total(sdb, esc2["ana"].id) == D("3333.34")
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])


def test_ap5_pase_ajeno_solo_deuda_y_errores(sdb, monkeypatch):
    """AP5: pase entre Beto y Caro no anota nada; con cuenta da PASE_AJENO; sin cuenta da solo_deuda."""
    esc = armar_escenario(sdb, monkeypatch)

    # Pase entre otros dos sin cuenta -> OK y sin anotación.
    r_ok = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={"de_id": esc["pids"]["Beto"], "a_id": esc["pids"]["Caro"], "monto": "500"},
    )
    assert r_ok.status_code == 201, r_ok.text
    assert r_ok.json()["mi_anotacion"] is None
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0

    # Pase entre otros dos con cuenta_id -> PASE_AJENO.
    r_aj = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Beto"],
            "a_id": esc["pids"]["Caro"],
            "monto": "500",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    assert r_aj.status_code == 400
    assert mensaje_error(r_aj) == errores.PASE_AJENO

    # Pase mío sin cuenta ni transaccion -> solo_deuda.
    r_sd = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={"de_id": esc["pids"]["Caro"], "a_id": esc["pids"]["Ana"], "monto": "1000"},
    )
    assert r_sd.status_code == 201, r_sd.text
    assert r_sd.json()["mi_anotacion"]["estado"] == ANOTACION_SOLO_DEUDA
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0

    # cuenta_id y transaccion_id juntas -> 422.
    r_422 = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "cuenta_id": str(esc["banco"].id),
            "transaccion_id": str(uuid4()),
        },
    )
    assert r_422.status_code == 422

    # Transacción ajena -> PAGO_NO_EXISTE 404; monto distinto o tipo equivocado -> PLATA_NO_SIRVE.
    otro = crear_usuario(sdb, f"pase_aj_{uuid4().hex[:6]}@argentum.com")
    b_otro = crear_cuenta(sdb, otro, "Otro")
    tx_otro = crear_ingreso_suelto(sdb, otro, b_otro, esc["cats"], "1000", HOY)
    r_404 = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "transaccion_id": str(tx_otro.id),
        },
    )
    assert r_404.status_code == 404 and mensaje_error(r_404) == errores.PAGO_NO_EXISTE

    tx_mal = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "999", HOY)
    r_mal = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "transaccion_id": str(tx_mal.id),
        },
    )
    assert r_mal.status_code == 400 and mensaje_error(r_mal) == errores.PLATA_NO_SIRVE
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ap6_fecha_acordada_por_patch_en_te_deben_y_debes(sdb, monkeypatch):
    """AP6: PATCH /deudas/{id} con fecha_acordada -> PagoPendiente del lado correcto y con grupo_id."""
    # Lado Te deben (AN1)
    esc1 = armar_escenario(sdb, monkeypatch)
    post_gasto(
        esc1["api"],
        esc1["gid"],
        {
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": esc1["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc1["banco"].id)},
        },
    )
    deuda1_id = resumen(sdb, esc1["ana"].id).te_deben[0].id
    r1 = esc1["api"].patch(f"/deudas/{deuda1_id}", json={"fecha_acordada": "2026-12-30"})
    assert r1.status_code == 200, r1.text
    res1 = resumen(sdb, esc1["ana"].id)
    assert len(res1.pagos_proximos) == 1
    p1 = res1.pagos_proximos[0]
    assert (p1.sentido, p1.monto, p1.grupo_id) == ("te_deben", D("6666.66"), UUID(esc1["gid"]))
    verificar_invariantes_grupo(sdb, esc1["ana"].id, esc1["gid"])

    # Lado Debés (AN3)
    esc2 = armar_escenario(sdb, monkeypatch)
    _cargar_an3(esc2)
    deuda2_id = resumen(sdb, esc2["ana"].id).debes[0].id
    r2 = esc2["api"].patch(f"/deudas/{deuda2_id}", json={"fecha_acordada": "2026-12-30"})
    assert r2.status_code == 200, r2.text
    res2 = resumen(sdb, esc2["ana"].id)
    assert len(res2.pagos_proximos) == 1
    p2 = res2.pagos_proximos[0]
    assert (p2.sentido, p2.monto, p2.grupo_id) == ("debes", D("1666.67"), UUID(esc2["gid"]))
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])
