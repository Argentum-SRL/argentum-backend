"""
7.14 D2 parte 2 — Reintegro del banco: de quien pagó o repartido en el grupo (RE1-RE7).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import EventoDivision
from app.models.transaccion import Transaccion
from app.services import que_es_plata_service, reintegro_service, transaccion_service
from app.services.definiciones_service import cond_reintegro_de
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    cargar_cena,
    cargar_nafta,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    foto,
    gasto_total,
    numeros,
    post_gasto,
    resumen,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error

AN1 = (D("-10000.00"), D("3333.34"), CERO, D("6666.66"), CERO)
RE1 = (D("-7000.00"), D("333.34"), CERO, D("6666.66"), CERO)
RE2 = (D("-7000.00"), D("2333.34"), CERO, D("4666.66"), CERO)


def _ruta(esc: dict, gasto: dict) -> str:
    return f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}/reintegro"


def _reintegro(esc: dict, gasto: dict, monto: str, version: int = 1, **datos):
    return esc["api"].post(_ruta(esc, gasto), json={"version": version, "monto": monto, **datos})


def _partes_reintegro(detalle: dict) -> list:
    return [D(p["monto"]) for p in detalle["reintegro"]["partes"]]


def _reintegros_en(sdb, compra_id: str) -> list:
    sdb.expire_all()
    return sdb.scalars(select(Transaccion.monto).where(cond_reintegro_de(UUID(compra_id)))).all()


def _eventos(sdb) -> int:
    return sdb.scalar(select(func.count(EventoDivision.id)))


def test_re1_sin_repartir_es_de_quien_pago(sdb, monkeypatch):
    """RE1: 3000 sin repartir: saldo -7000, gasto 333.34, Te deben igual y el grupo no cambia."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    assert gasto["reintegro"] is None
    assert numeros(sdb, esc) == AN1
    eventos = _eventos(sdb)

    r = _reintegro(esc, gasto, "3000")
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    assert r.json()["reintegro"] == {
        "monto": "3000.00", "participante_id": esc["pids"]["Ana"], "nombre": "Ana",
        "repartido": False, "de_mas": "0.00", "partes": [],
    }
    assert numeros(sdb, esc) == RE1
    assert _eventos(sdb) == eventos
    det = esc["api"].get(f"/division/grupos/{esc['gid']}").json()
    assert D(det["monedas"][0]["gastado"]) == D("10000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r = esc["api"].delete(_ruta(esc, gasto) + "?version=1")
    assert r.status_code == 200 and r.json()["reintegro"] is None
    assert numeros(sdb, esc) == AN1 and _eventos(sdb) == eventos
    # Sin reintegro no hace nada.
    antes = foto(sdb)
    assert esc["api"].delete(_ruta(esc, gasto) + "?version=1").status_code == 200
    assert foto(sdb) == antes


def test_re2_repartido_baja_lo_de_cada_uno(sdb, monkeypatch):
    """RE2: 3000 repartido: 1000 a cada parte, saldos, gastado, versión y textos exactos."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    r = _reintegro(esc, gasto, "3000", repartir=True)
    assert r.status_code == 200, r.text
    det = r.json()
    assert det["version"] == 2
    assert det["reintegro"]["repartido"] is True and det["reintegro"]["nombre"] == "Ana"
    assert _partes_reintegro(det) == [D("1000.00")] * 3
    assert [D(p["monto"]) for p in det["partes"]] == [D("3333.34"), D("3333.33"), D("3333.33")]
    assert D(det["mi_parte"]) == D("2333.34")
    lista = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos").json()["gastos"]
    assert D(lista[0]["mi_parte"]) == D("2333.34")
    assert numeros(sdb, esc) == RE2

    ars = esc["api"].get(f"/division/grupos/{esc['gid']}").json()["monedas"][0]
    assert {s["nombre"]: D(s["saldo"]) for s in ars["saldos"]} == {
        "Ana": D("4666.66"), "Beto": D("-2333.33"), "Caro": D("-2333.33"),
    }
    assert D(ars["gastado"]) == D("7000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    assert esc["api"].delete(_ruta(esc, gasto) + "?version=2").status_code == 200
    eventos = esc["api"].get(f"/division/grupos/{esc['gid']}/historial?limite=2").json()["eventos"]
    assert [(e["tipo"], e["texto"]) for e in eventos] == [
        ("reintegro_quitado", "Ana quitó el reintegro repartido de Cena."),
        ("reintegro_repartido", "Ana repartió un reintegro de $3.000 por Cena."),
    ]
    assert all(problemas_texto_web(e["texto"]) == [] for e in eventos)


def test_re2b_se_reparte_segun_lo_que_le_toco_a_cada_uno(sdb, monkeypatch):
    """RE2 con partes distintas (1, 1 y 2): 750, 750 y 1500; con lo mío sin cuenta también."""
    esc = armar_escenario(sdb, monkeypatch)
    partes = [
        {"participante_id": esc["pids"][n], "valor": v}
        for n, v in (("Ana", "1"), ("Beto", "1"), ("Caro", "2"))
    ]
    gasto = cargar_cena(esc, modo="partes", partes=partes)
    r = _reintegro(esc, gasto, "3000", repartir=True)
    assert r.status_code == 200, r.text
    assert _partes_reintegro(r.json()) == [D("750.00"), D("750.00"), D("1500.00")]
    # Gasto 2500 - 750; Te deben 7500 - 2250.
    assert numeros(sdb, esc) == (D("-7000.00"), D("1750.00"), CERO, D("5250.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re3_quitar_y_reemplazar(sdb, monkeypatch):
    """RE3: quitarlo vuelve a AN1; otro POST reemplaza y queda un solo reintegro en la compra."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    compra_id = gasto["mi_anotacion"]["transaccion_id"]
    assert _reintegro(esc, gasto, "3000", repartir=True).status_code == 200
    r = esc["api"].delete(_ruta(esc, gasto) + "?version=2")
    assert r.status_code == 200 and r.json()["reintegro"] is None and r.json()["version"] == 3
    assert numeros(sdb, esc) == AN1 and _reintegros_en(sdb, compra_id) == []

    assert _reintegro(esc, gasto, "3000", 3, repartir=True).status_code == 200
    r = _reintegro(esc, gasto, "1500", 4, repartir=True)
    assert r.status_code == 200 and _partes_reintegro(r.json()) == [D("500.00")] * 3
    assert [D(str(m)) for m in _reintegros_en(sdb, compra_id)] == [D("-1500.00")]
    assert numeros(sdb, esc) == (D("-8500.00"), D("2833.34"), CERO, D("5666.66"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # De repartido a solo mío: vuelve el reparto original y el reintegro queda en la compra.
    r = _reintegro(esc, gasto, "3000", 5)
    assert r.status_code == 200 and r.json()["reintegro"]["repartido"] is False
    assert numeros(sdb, esc) == RE1
    # Y de solo mío a repartido.
    assert _reintegro(esc, gasto, "3000", 6, repartir=True).status_code == 200
    assert numeros(sdb, esc) == RE2
    assert [D(str(m)) for m in _reintegros_en(sdb, compra_id)] == [D("-3000.00")]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re4_lo_recibio_otra_persona(sdb, monkeypatch):
    """RE4: Nafta de Beto con 500 repartido: baja mi gasto y lo que le debo, sin mover mi saldo."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_nafta(esc)
    r = _reintegro(esc, gasto, "500", repartir=True, participante_id=esc["pids"]["Beto"])
    assert r.status_code == 200, r.text
    assert _partes_reintegro(r.json()) == [D("166.67"), D("166.67"), D("166.66")]
    assert numeros(sdb, esc) == (CERO, D("1500.00"), CERO, CERO, D("1500.00"))
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re5_compra_en_cuotas(sdb, monkeypatch):
    """RE5: con Visa en 3 cuotas y 3000 repartido, el gasto final es 9000 y Te deben 18000."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(
        esc, descripcion="Tele", total="30000",
        mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
    )
    r = _reintegro(esc, gasto, "3000", repartir=True)
    assert r.status_code == 200, r.text
    assert gasto_total(sdb, esc["ana"].id, hoy=date(2027, 6, 1)) == D("9000.00")
    assert [d.saldo for d in resumen(sdb, esc["ana"].id).te_deben] == [D("18000.00")]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
    # Eliminar y restaurar lo deja igual.
    url = f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}"
    assert esc["api"].delete(url + "?version=2").status_code == 200
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert esc["api"].post(url + "/restaurar", json={"version": 3}).status_code == 200
    assert gasto_total(sdb, esc["ana"].id, hoy=date(2027, 6, 1)) == D("9000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re6_errores_sin_cambiar_nada(sdb, monkeypatch):
    """RE6: cada error con su código y texto, y la base queda igual."""
    esc = armar_escenario(sdb, monkeypatch)
    api, pids = esc["api"], esc["pids"]
    cena, nafta = cargar_cena(esc), cargar_nafta(esc)
    sin_pago = cargar_cena(esc, descripcion="Taxi", mi_pago=None)
    borrado = cargar_cena(esc, descripcion="Café")
    api.delete(f"/division/grupos/{esc['gid']}/gastos/{borrado['id']}?version=1")

    casos = [
        (cena, "3000", 7, {}, 409, errores.GASTO_CAMBIO),
        (cena, "3000", 1, {"fecha": "2026-12-23"}, 400, errores.FECHA_FUTURA),
        (cena, "3000", 1, {"participante_id": pids["Beto"]}, 400, errores.REINTEGRO_SIN_PAGO),
        (nafta, "500", 1, {"participante_id": pids["Beto"]}, 400, errores.REINTEGRO_SIN_PAGO),
        (sin_pago, "500", 1, {}, 400, errores.REINTEGRO_SIN_PAGO),
        (cena, "3000", 1, {"repartir": True, "participante_id": pids["Beto"]}, 400,
         errores.REINTEGRO_DE_OTRO),
        (nafta, "500", 1, {"repartir": True}, 400, errores.REINTEGRO_DE_OTRO),
        (cena, "10000.01", 1, {}, 400, errores.REINTEGRO_GRANDE),
        (cena, "10000.01", 1, {"repartir": True}, 400, errores.REINTEGRO_GRANDE),
        (borrado, "500", 2, {"repartir": True}, 409, errores.REINTEGRO_ELIMINADO),
    ]
    antes = foto(sdb)
    for gasto, monto, version, datos, codigo, texto in casos:
        r = _reintegro(esc, gasto, monto, version, **datos)
        assert (r.status_code, mensaje_error(r)) == (codigo, texto), (monto, datos)
        sdb.rollback()
        assert foto(sdb) == antes, texto

    # Con una compra enganchada que ya tiene otra parte devuelta.
    suelta = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "9000")
    plata = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "3000")
    que_es_plata_service.responder(
        sdb, esc["ana"].id, plata.id, "parte_de_gasto", gasto_id=suelta.id, commit=True
    )
    engan = cargar_cena(
        esc, descripcion="Asado", total="6000", mi_pago={"transaccion_id": str(suelta.id)}
    )
    antes = foto(sdb)
    r = _reintegro(esc, engan, "6000.01")
    assert (r.status_code, mensaje_error(r)) == (400, errores.REINTEGRO_YA_USADO)
    sdb.rollback()
    assert foto(sdb) == antes
    assert _reintegro(esc, engan, "2000").status_code == 200
    assert _reintegro(esc, engan, "6000").json()["reintegro"]["de_mas"] == "4000.00"

    # Repartido, desde Transacciones no se toca; editar el gasto controla que siga entrando.
    assert _reintegro(esc, cena, "3000", repartir=True).status_code == 200
    compra_id = UUID(cena["mi_anotacion"]["transaccion_id"])
    fila = sdb.scalars(select(Transaccion.id).where(cond_reintegro_de(compra_id))).one()
    uid = esc["ana"].id
    antes = foto(sdb)
    for operar in (
        lambda: reintegro_service.registrar_o_actualizar_reintegro(
            sdb, uid, compra_id, D("100"), recibido=True, fecha_recibido=HOY),
        lambda: reintegro_service.eliminar_reintegro(sdb, uid, compra_id),
        lambda: transaccion_service.eliminar_transaccion(sdb, uid, fila),
    ):
        with pytest.raises(HTTPException) as exc:
            operar()
        assert (exc.value.status_code, exc.value.detail) == (
            400, "Ese reintegro está repartido en un grupo. Se cambia desde el grupo."
        )
        sdb.rollback()
        assert foto(sdb) == antes
    assert problemas_texto_web(transaccion_service.TEXTO_REINTEGRO_DE_GRUPO) == []

    url = f"/division/grupos/{esc['gid']}/gastos/{cena['id']}"
    cuerpo = {
        "version": 2, "descripcion": "Cena", "total": "2000",
        "pagadores": [{"participante_id": pids["Ana"]}],
    }
    r = api.put(url, json=cuerpo)
    assert (r.status_code, mensaje_error(r)) == (400, errores.REINTEGRO_GRANDE)
    sdb.rollback()
    assert foto(sdb) == antes
    r = api.put(url, json=cuerpo | {
        "total": "10000", "pagadores": [{"participante_id": pids["Beto"]}]})
    assert (r.status_code, mensaje_error(r)) == (400, errores.REINTEGRO_DE_OTRO)
    sdb.rollback()
    assert foto(sdb) == antes
    api.post(f"/division/grupos/{esc['gid']}/archivar", json={"version": 1})
    r = _reintegro(esc, cena, "100", 2, repartir=True)
    assert (r.status_code, mensaje_error(r)) == (409, errores.GRUPO_CERRADO)
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def test_re6b_editar_con_reintegro_de_otro_lo_recalcula(sdb, monkeypatch):
    """Editar quiénes participan con un reintegro de Beto: se reparte de nuevo entre los que quedan."""
    esc = armar_escenario(sdb, monkeypatch)
    pids, gasto = esc["pids"], cargar_nafta(esc)
    _reintegro(esc, gasto, "500", repartir=True, participante_id=pids["Beto"])
    r = esc["api"].put(f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}", json={
        "version": 2, "descripcion": "Nafta", "total": "5000",
        "pagadores": [{"participante_id": pids["Beto"]}],
        "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
    })
    assert r.status_code == 200, r.text
    assert _partes_reintegro(r.json()) == [D("250.00"), D("250.00")]
    assert numeros(sdb, esc) == (CERO, D("2250.00"), CERO, CERO, D("2250.00"))
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re6c_todo_el_gasto_reintegrado(sdb, monkeypatch):
    """Un reintegro del total, repartido: nadie debe nada y mi gasto es cero."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    assert _reintegro(esc, gasto, "10000", repartir=True).status_code == 200
    assert numeros(sdb, esc) == (CERO, CERO, CERO, CERO, CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


@pytest.mark.parametrize("repartir, esperado", [(True, RE2), (False, RE1)])
def test_re7_eliminar_y_restaurar(sdb, monkeypatch, repartir, esperado):
    """RE7: eliminar saca todo y restaurar lo rehace con su reintegro y su fecha."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc, fecha="2026-12-18")
    version = _reintegro(
        esc, gasto, "3000", repartir=repartir, fecha="2026-12-20"
    ).json()["version"]
    assert numeros(sdb, esc) == esperado

    url = f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}"
    r = esc["api"].delete(f"{url}?version={version}")
    assert r.status_code == 200, r.text
    assert numeros(sdb, esc) == (CERO,) * 5
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r = esc["api"].post(f"{url}/restaurar", json={"version": version + 1})
    assert r.status_code == 200, r.text
    assert numeros(sdb, esc) == esperado
    assert r.json()["reintegro"]["repartido"] is repartir
    compra_id = UUID(r.json()["mi_anotacion"]["transaccion_id"])
    fechas = sdb.scalars(select(Transaccion.fecha).where(cond_reintegro_de(compra_id))).all()
    assert fechas == [date(2026, 12, 20)]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_re8_repartido_sin_mi_compra_y_despues_elijo_con_que_pague(sdb, monkeypatch):
    """Sin mi pago anotado solo baja el reparto; al elegirlo, el reintegro entra en la compra."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc, mi_pago=None)
    assert _reintegro(esc, gasto, "3000", repartir=True).status_code == 200
    assert numeros(sdb, esc)[0] == CERO and numeros(sdb, esc)[3] == D("4666.66")
    r = esc["api"].put(f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}", json={
        "version": 2, "descripcion": "Cena", "total": "10000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"cuenta_id": str(esc["banco"].id)},
    })
    assert r.status_code == 200, r.text
    assert numeros(sdb, esc) == RE2
    r = post_gasto(esc["api"], esc["gid"], {
        "descripcion": "Otro", "total": "300", "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
    })
    assert r.status_code == 201
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
