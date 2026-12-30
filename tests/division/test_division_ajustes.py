"""
7.14 D2 (elige p2, E5) — Descuentos y recargos en un gasto (AJ1-AJ7).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select

from app.models.division import AnotacionDivision, EventoDivision
from app.models.transaccion import TipoTransaccion, Transaccion
from app.services import cuotas_service
from app.services.division import errores
from tests.division.ayuda_anotar import (
    VENCE,
    CERO,
    D,
    HOY,
    armar_escenario,
    gasto_total,
    numeros,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error

FUTURO = date(2027, 6, 1)


def _cena_ajuste(esc: dict, ajuste: dict | None, **extra) -> dict:
    cuerpo = {
        "descripcion": "Cena",
        "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        **extra,
    }
    if ajuste is not None:
        cuerpo["ajuste"] = ajuste
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def test_aj1_descuento_sin_compartir(sdb, monkeypatch):
    """AJ1: Cena 9000 con descuento 1500 sin compartir -> (-7500, 1500, 0, 6000, 0) y saldos iguales."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ajuste(esc, {"tipo": "descuento", "monto": "1500", "compartir": False})

    assert g["total"] == "9000.00"
    assert g["mi_parte"] == "3000.00"
    assert g["ajuste"] == {
        "tipo": "descuento",
        "monto": "1500.00",
        "compartido": False,
        "participante_id": esc["pids"]["Ana"],
        "nombre": "Ana",
        "partes": [],
    }
    assert numeros(sdb, esc) == (D("-7500.00"), D("1500.00"), CERO, D("6000.00"), CERO)
    det = esc["api"].get(f"/division/grupos/{esc['gid']}").json()
    saldos = {s["nombre"]: s["saldo"] for s in det["monedas"][0]["saldos"]}
    assert saldos == {"Ana": "6000.00", "Beto": "-3000.00", "Caro": "-3000.00"}
    # Foto del evento trae "ajuste".
    ev = sdb.execute(
        select(EventoDivision).where(EventoDivision.entidad_id == UUID(g["id"]))
    ).scalar_one()
    assert ev.despues["ajuste"]["tipo"] == "descuento" and ev.despues["ajuste"]["monto"] == "1500.00"
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_aj2_descuento_compartido(sdb, monkeypatch):
    """AJ2: descuento 1500 compartido -> (-7500, 2500, 0, 5000, 0) y partes de -500."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ajuste(esc, {"tipo": "descuento", "monto": "1500", "compartir": True})

    assert g["mi_parte"] == "2500.00"
    assert g["ajuste"]["compartido"] is True
    assert [p["monto"] for p in g["ajuste"]["partes"]] == ["-500.00", "-500.00", "-500.00"]
    assert numeros(sdb, esc) == (D("-7500.00"), D("2500.00"), CERO, D("5000.00"), CERO)
    det = esc["api"].get(f"/division/grupos/{esc['gid']}").json()
    saldos = {s["nombre"]: s["saldo"] for s in det["monedas"][0]["saldos"]}
    assert saldos == {"Ana": "5000.00", "Beto": "-2500.00", "Caro": "-2500.00"}
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_aj3_recargo_sin_compartir_y_compartido(sdb, monkeypatch):
    """AJ3: recargo 900 sin compartir -> (-9900, 3900, 0, 6000, 0); compartido -> (-9900, 3300, 0, 6600, 0)."""
    esc1 = armar_escenario(sdb, monkeypatch)
    _cena_ajuste(esc1, {"tipo": "recargo", "monto": "900", "compartir": False})
    assert numeros(sdb, esc1) == (D("-9900.00"), D("3900.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc1["ana"].id, esc1["gid"])

    esc2 = armar_escenario(sdb, monkeypatch)
    g2 = _cena_ajuste(esc2, {"tipo": "recargo", "monto": "900", "compartir": True})
    assert g2["mi_parte"] == "3300.00"
    assert [p["monto"] for p in g2["ajuste"]["partes"]] == ["300.00", "300.00", "300.00"]
    assert numeros(sdb, esc2) == (D("-9900.00"), D("3300.00"), CERO, D("6600.00"), CERO)
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])


def test_aj4_descuento_pasa_mi_parte_reintegro_validaciones_y_borrado(sdb, monkeypatch):
    """AJ4: descuento 4000 sin compartir -> (-5000, 0, 1000, 6000, 0); + reintegro 500 -> 0 y 1500."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ajuste(esc, {"tipo": "descuento", "monto": "4000", "compartir": False})
    assert numeros(sdb, esc) == (D("-5000.00"), CERO, D("1000.00"), D("6000.00"), CERO)
    anot0 = sdb.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == UUID(g["id"]), AnotacionDivision.medio == 0
        )
    ).scalar_one()
    desc_ids = (anot0.datos_pago or {}).get("descuento_de_mas", [])
    assert len(desc_ids) == 2
    ing_desc = next(
        tx
        for tx in (sdb.get(Transaccion, UUID(i)) for i in desc_ids)
        if tx.tipo == TipoTransaccion.INGRESO
    )
    assert ing_desc.descripcion == "Te quedó del descuento: Cena"
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Con reintegro propio de 500 -> gasto 0, ingreso 1500 y Banco -4500.
    r_r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "500", "repartir": False},
    )
    assert r_r.status_code == 200, r_r.text
    assert numeros(sdb, esc) == (D("-4500.00"), CERO, D("1500.00"), D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Validaciones: descuento 9000 -> DESCUENTO_GRANDE; de Beto -> AJUSTE_DE_OTRO.
    r_gr = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Malo",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "ajuste": {"tipo": "descuento", "monto": "9000"},
        },
    )
    assert (r_gr.status_code, mensaje_error(r_gr)) == (400, errores.DESCUENTO_GRANDE)

    r_ot = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Malo",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "ajuste": {
                "tipo": "descuento",
                "monto": "1000",
                "participante_id": esc["pids"]["Beto"],
            },
        },
    )
    assert (r_ot.status_code, mensaje_error(r_ot)) == (400, errores.AJUSTE_DE_OTRO)

    # Grupo borrado con dejar y eliminar compra: las dos filas de descuento_de_mas quedan sin marca.
    esc2 = armar_escenario(sdb, monkeypatch)
    g2 = _cena_ajuste(esc2, {"tipo": "descuento", "monto": "4000", "compartir": False})
    anot2 = sdb.execute(
        select(AnotacionDivision).where(AnotacionDivision.gasto_id == UUID(g2["id"]))
    ).scalar_one()
    desc_ids2 = [UUID(i) for i in anot2.datos_pago["descuento_de_mas"]]
    compra_id2 = g2["mi_anotacion"]["transaccion_id"]
    assert esc2["api"].delete(f"/division/grupos/{esc2['gid']}?version=1").status_code == 204
    assert esc2["api"].delete(f"/transacciones/{compra_id2}").status_code in (200, 204)
    sdb.expire_all()
    for tx_id in desc_ids2:
        tx = sdb.get(Transaccion, tx_id)
        assert tx is not None and tx.anotacion_division_id is None

    # En 3 cuotas con descuento_de_mas: prepagar realinea los 3 pares sin contar el prestado extra.
    esc3 = armar_escenario(sdb, monkeypatch)
    g3 = _cena_ajuste(
        esc3,
        {"tipo": "descuento", "monto": "4000", "compartir": False},
        mi_pago={"tarjeta_id": str(esc3["visa"].id), "cuotas": 3},
    )
    compra3 = sdb.get(Transaccion, UUID(g3["mi_anotacion"]["transaccion_id"]))
    cuotas_service.prepagar_grupo(
        sdb, compra3.grupo_cuotas_id, esc3["ana"].id, esc3["banco"].id, commit=True
    )
    sdb.expire_all()
    espejos3 = sdb.scalars(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra3.id, Transaccion.tipo_espejo == "parte"
        )
    ).all()
    assert len(espejos3) == 3 and all(e.fecha == HOY for e in espejos3)
    assert gasto_total(sdb, esc3["ana"].id, hoy=FUTURO) == CERO
    verificar_invariantes_grupo(sdb, esc3["ana"].id, esc3["gid"])


def test_aj5_editar_sin_mandar_null_eliminar_y_restaurar(sdb, monkeypatch):
    """AJ5: PUT sin ajuste lo conserva y recalcula; null lo saca; eliminar y restaurar igual."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ajuste(esc, {"tipo": "descuento", "monto": "1500", "compartir": True})

    # Editar partes a solo Ana y Beto SIN mandar ajuste -> conserva descuento 1500 y recalcula (-750 c/u).
    r1 = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "partes": [
                {"participante_id": esc["pids"]["Ana"]},
                {"participante_id": esc["pids"]["Beto"]},
            ],
        },
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["version"] == 2
    assert [p["monto"] for p in r1.json()["ajuste"]["partes"]] == ["-750.00", "-750.00"]
    assert numeros(sdb, esc) == (D("-7500.00"), D("3750.00"), CERO, D("3750.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Eliminar y restaurar conserva el ajuste.
    assert esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{g['id']}?version=2").status_code == 200
    assert numeros(sdb, esc) == (CERO,) * 5
    rr = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/restaurar", json={"version": 3}
    )
    assert rr.status_code == 200 and rr.json()["ajuste"]["monto"] == "1500.00"
    assert numeros(sdb, esc) == (D("-7500.00"), D("3750.00"), CERO, D("3750.00"), CERO)

    # PUT con ajuste: null lo saca y vuelve a la Cena normal entre 3.
    r2 = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={
            "version": 4,
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "ajuste": None,
        },
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["version"] == 5 and r2.json()["ajuste"] is None
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_aj6_descuento_compartido_con_reintegro_repartido(sdb, monkeypatch):
    """AJ6: AJ2 con reintegro repartido de 750 -> mi_parte 2250, Te deben 4500."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ajuste(esc, {"tipo": "descuento", "monto": "1500", "compartir": True})
    r_r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "750", "repartir": True},
    )
    assert r_r.status_code == 200, r_r.text
    assert r_r.json()["mi_parte"] == "2250.00"
    assert numeros(sdb, esc) == (D("-6750.00"), D("2250.00"), CERO, D("4500.00"), CERO)

    # Reintegro mayor a lo que puso de verdad (7500) -> REINTEGRO_GRANDE.
    r_gr = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 2, "monto": "7501", "repartir": True},
    )
    assert (r_gr.status_code, mensaje_error(r_gr)) == (400, errores.REINTEGRO_GRANDE)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_aj7_descuento_sin_compartir_con_varios_medios(sdb, monkeypatch):
    """AJ7: descuento 1500 sin compartir con Banco 4500 y Visa 3000 -> gasto 1500 entre las dos."""
    esc = armar_escenario(sdb, monkeypatch)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "ajuste": {"tipo": "descuento", "monto": "1500", "compartir": False},
            "mis_pagos": [
                {"cuenta_id": str(esc["banco"].id), "monto": "4500"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "3000"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    # Hoy cuenta lo del Banco; lo de la Visa, al vencer el resumen.
    assert numeros(sdb, esc) == (D("-4500.00"), D("900.00"), CERO, D("6000.00"), CERO)
    assert numeros(sdb, esc, hoy=VENCE) == (D("-4500.00"), D("1500.00"), CERO, D("6000.00"), CERO)
    assert [p["monto"] for p in r.json()["mi_anotacion"]["pagos"]] == ["4500.00", "3000.00"]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
