"""
7.14 D3 (parte 1) — Aprobación del dueño (aprueba_dueno, AP1-AP3).
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import ANOTACION_NO_ANOTADO, AnotacionDivision
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    numeros_usuario,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario


def _nums(sdb, esc):
    return (
        numeros_usuario(sdb, esc["ana"].id, esc["banco"].id),
        numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id),
    )


def test_ap1_pendiente_y_aprobar_con_pago_guardado(sdb, monkeypatch):
    """AP1: aprueba_dueno activo; Beto carga Nafta 6000 desde Banco -> pendiente (0); Ana aprueba."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    r_on = api.patch(f"/division/grupos/{gid}", json={"version": 1, "aprueba_dueno": True})
    assert r_on.status_code == 200
    assert r_on.json()["aprueba_dueno"] is True and r_on.json()["version"] == 2
    ev_g = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev_g["antes"] == {"aprueba_dueno": False} and ev_g["despues"] == {"aprueba_dueno": True}

    usar_usuario(monkeypatch, esc["beto"])
    r_n = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    )
    assert r_n.status_code == 201, r_n.text
    nafta = r_n.json()
    assert nafta["estado"] == "pendiente" and nafta["mi_anotacion"] is None
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    assert api.get(f"/division/grupos/{gid}").json()["por_aprobar"] == 1
    anot = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == UUID(nafta["id"]),
            AnotacionDivision.participante_id == UUID(pids["Beto"]),
        )
    )
    assert anot is not None and anot.estado == ANOTACION_NO_ANOTADO and anot.transaccion_id is None
    verificar_ambos(sdb, esc)

    usar_usuario(monkeypatch, esc["ana"])
    r_ap = api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/aprobar", json={"version": 1}
    )
    assert r_ap.status_code == 200, r_ap.text
    assert r_ap.json()["estado"] == "firme" and r_ap.json()["version"] == 2
    ana_n, beto_n = _nums(sdb, esc)
    assert beto_n == (D("-6000.00"), D("2000.00"), CERO, D("4000.00"), CERO)
    assert ana_n == (CERO, D("2000.00"), CERO, CERO, D("2000.00"))
    assert api.get(f"/division/grupos/{gid}").json()["por_aprobar"] == 0
    verificar_ambos(sdb, esc)

    ev_ap = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev_ap["tipo"] == "gasto_aprobado" and ev_ap["texto"] == "Ana aprobó Nafta."
    assert problemas_texto_web(ev_ap["texto"]) == []


def test_ap2_dueno_nace_firme_cambio_nombre_vs_plata_y_permisos(sdb, monkeypatch):
    """AP2: Ana nace firme; Beto cambia nombre -> firme; cambia total -> pendiente; Beto aprueba -> 403."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": 1, "aprueba_dueno": True}
    ).status_code == 200

    # Lo de Ana siempre nace firme.
    r_c = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r_c.status_code == 201 and r_c.json()["estado"] == "firme"
    cena = r_c.json()

    # Beto cambia solo nombre/fecha/categoría -> sigue firme.
    usar_usuario(monkeypatch, esc["beto"])
    r_nom = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena rica", "categoria": "Gastronomía",
            "fecha": "2026-12-21", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_nom.status_code == 200 and r_nom.json()["estado"] == "firme"

    # Beto cambia total -> pasa a pendiente y ambos en 0.
    r_tot = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 2, "descripcion": "Cena rica", "categoria": "Gastronomía",
            "fecha": "2026-12-21", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_tot.status_code == 200 and r_tot.json()["estado"] == "pendiente"
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)

    # Beto intenta aprobar -> 403 SOLO_DUENO.
    r_403 = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/aprobar", json={"version": 3}
    )
    assert (r_403.status_code, mensaje_error(r_403)) == (403, errores.SOLO_DUENO)

    # Apagar aprueba_dueno no aprueba lo que estaba pendiente.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": 2, "aprueba_dueno": False}
    ).status_code == 200
    assert api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()["estado"] == "pendiente"

    # Ana aprueba -> vuelve con total 12000 y compra de Ana actualizada a 12000.
    r_ap = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/aprobar", json={"version": 3}
    )
    assert r_ap.status_code == 200 and r_ap.json()["estado"] == "firme"
    assert _nums(sdb, esc) == (
        (D("-12000.00"), D("4000.00"), CERO, D("8000.00"), CERO),
        (CERO, D("4000.00"), CERO, CERO, D("4000.00")),
    )
    # Aprobar uno ya firme no hace nada.
    v_antes = r_ap.json()["version"]
    r_noop = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/aprobar", json={"version": v_antes}
    )
    assert r_noop.status_code == 200 and r_noop.json()["version"] == v_antes

    # Aprobar uno en duda -> GASTO_NO_CUENTA; eliminado -> GASTO_ELIMINADO.
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": v_antes}
    ).status_code == 200
    r_d = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/aprobar", json={"version": v_antes + 1}
    )
    assert (r_d.status_code, mensaje_error(r_d)) == (409, errores.GASTO_NO_CUENTA)
    assert api.delete(
        f"/division/grupos/{gid}/gastos/{cena['id']}?version={v_antes + 1}"
    ).status_code == 200
    r_el = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/aprobar", json={"version": v_antes + 2}
    )
    assert (r_el.status_code, mensaje_error(r_el)) == (409, errores.GASTO_ELIMINADO)
    verificar_ambos(sdb, esc)


def test_ap3_validaciones_de_pago_al_cargar_o_editar_pendiente(sdb, monkeypatch):
    """AP3: dos medios que no suman -> MEDIOS_NO_SUMAN; cuenta de otra moneda -> CUENTA_OTRA_MONEDA."""
    esc = armar_escenario_compartido(sdb, monkeypatch, con_cuenta_usd=True)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": 1, "aprueba_dueno": True}
    ).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    r_sum = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mis_pagos": [
                {"cuenta_id": str(esc["banco_beto"].id), "monto": "2000"},
                {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 1, "monto": "2000"},
            ],
        },
    )
    assert (r_sum.status_code, mensaje_error(r_sum)) == (400, errores.MEDIOS_NO_SUMAN)

    r_mon = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto_usd"].id)},
        },
    )
    assert (r_mon.status_code, mensaje_error(r_mon)) == (400, errores.CUENTA_OTRA_MONEDA)

    # Con varios medios válidos: se guardan y se aplican al aprobar.
    r_ok = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mis_pagos": [
                {"cuenta_id": str(esc["banco_beto"].id), "monto": "4000"},
                {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 1, "monto": "2000"},
            ],
        },
    )
    assert r_ok.status_code == 201, r_ok.text
    nafta_id = r_ok.json()["id"]

    # En PUT también valida la cuenta/medios.
    r_put_err = api.put(
        f"/division/grupos/{gid}/gastos/{nafta_id}",
        json={
            "version": 1, "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto_usd"].id)},
        },
    )
    assert (r_put_err.status_code, mensaje_error(r_put_err)) == (400, errores.CUENTA_OTRA_MONEDA)

    usar_usuario(monkeypatch, esc["ana"])
    r_ap = api.post(f"/division/grupos/{gid}/gastos/{nafta_id}/aprobar", json={"version": 1})
    assert r_ap.status_code == 200, r_ap.text
    usar_usuario(monkeypatch, esc["beto"])
    det = api.get(f"/division/grupos/{gid}/gastos/{nafta_id}").json()
    assert det["mi_anotacion"]["estado"] == "anotado" and len(det["mi_anotacion"]["pagos"]) == 2
    verificar_ambos(sdb, esc)
