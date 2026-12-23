"""
7.14 D3 (parte 4) — Aprobación del dueño con falta_aprobar (AD1-AD10) y N25 en todos los caminos.
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import select

from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.transaccion import Transaccion
from app.services.division.anotar_reintegro import reintegro_de_compra
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    crear_gasto_suelto,
    crear_usuario_con_banco,
    numeros_usuario,
    post_gasto,
    verificar_ambos,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import usar_usuario
from tests.division.ayuda_invitado import cliente_invitado, crear_link, entrar_invitado


def _nums(sdb, esc):
    return (
        numeros_usuario(sdb, esc["ana"].id, esc["banco"].id),
        numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id),
    )


def _n25_ana(sdb, ana_id: UUID) -> list[str]:
    sdb.expire_all()
    return list(
        sdb.scalars(
            select(Notificacion.mensaje).where(
                Notificacion.usuario_id == ana_id,
                Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION,
                Notificacion.grupo_agrupacion.like("GRUPO_DIVISION_N25_%"),
            )
        ).all()
    )


def _activar_aprueba(esc, **extra) -> int:
    usar_usuario(esc["mp"], esc["ana"])
    ver = esc["api"].get(f"/division/grupos/{esc['gid']}").json()["version"]
    r = esc["api"].patch(
        f"/division/grupos/{esc['gid']}",
        json={"version": ver, "aprueba_dueno": True, **extra},
    )
    assert r.status_code == 200, r.text
    return r.json()["version"]


def _gasto_3000_aprobado(esc, pagador: str = "Ana", banco_key: str = "banco") -> dict:
    usar_usuario(esc["mp"], esc["ana"])
    cuerpo = {
        "descripcion": "Cena",
        "total": "3000",
        "pagadores": [{"participante_id": esc["pids"][pagador]}],
    }
    if pagador == "Ana":
        cuerpo["mi_pago"] = {"cuenta_id": str(esc[banco_key].id)}
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    g = r.json()
    if pagador == "Beto":
        usar_usuario(esc["mp"], esc["beto"])
        rm = esc["api"].put(
            f"/division/grupos/{esc['gid']}/gastos/{g['id']}/mi-anotacion",
            json={"anotar": True, "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)}},
        )
        assert rm.status_code == 200, rm.text
    return g


def test_ad1_ad2_ad3_duda_y_cambios_con_aprueba_dueno(sdb, monkeypatch):
    """AD1, AD2 y AD3: objetar/dejar igual -> firme; cambiar en duda y dejar -> pendiente + N25; Ana deja -> firme."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    esc["mp"] = monkeypatch
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _activar_aprueba(esc)
    g = _gasto_3000_aprobado(esc)

    # AD1: Beto objeta y lo deja igual -> firme (falta_aprobar era False).
    usar_usuario(monkeypatch, esc["beto"])
    r1 = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/objetar", json={"version": g["version"]})
    assert r1.status_code == 200
    r2 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r1.json()["version"], "como": "queda"},
    )
    assert r2.status_code == 200 and r2.json()["estado"] == "firme"
    assert _n25_ana(sdb, esc["ana"].id) == []
    verificar_ambos(sdb, esc)

    # AD2: Beto objeta, lo pasa a 90000 en duda y lo deja -> pendiente, N25 a Ana y ambos en 0.
    r3 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/objetar",
        json={"version": r2.json()["version"]},
    )
    r4 = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": r3.json()["version"],
            "descripcion": "Cena",
            "total": "90000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r4.status_code == 200 and r4.json()["estado"] == "en_duda"
    r5 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r4.json()["version"], "como": "queda"},
    )
    assert r5.status_code == 200 and r5.json()["estado"] == "pendiente"
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    assert len(_n25_ana(sdb, esc["ana"].id)) == 1
    verificar_ambos(sdb, esc)

    # Ana aprueba -> firme en 90000.
    usar_usuario(monkeypatch, esc["ana"])
    r6 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r5.json()["version"]},
    )
    assert r6.status_code == 200 and r6.json()["estado"] == "firme"
    assert _nums(sdb, esc) == (
        (D("-90000.00"), D("30000.00"), CERO, D("60000.00"), CERO),
        (CERO, D("30000.00"), CERO, CERO, D("30000.00")),
    )
    verificar_ambos(sdb, esc)

    # AD3: Beto objeta y cambia a 6000 en duda; Ana resuelve 'queda' -> firme en 6000.
    usar_usuario(monkeypatch, esc["beto"])
    r7 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/objetar",
        json={"version": r6.json()["version"]},
    )
    r8 = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": r7.json()["version"],
            "descripcion": "Cena",
            "total": "6000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    usar_usuario(monkeypatch, esc["ana"])
    r9 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r8.json()["version"], "como": "queda"},
    )
    assert r9.status_code == 200 and r9.json()["estado"] == "firme"
    assert _nums(sdb, esc) == (
        (D("-6000.00"), D("2000.00"), CERO, D("4000.00"), CERO),
        (CERO, D("2000.00"), CERO, CERO, D("2000.00")),
    )
    verificar_ambos(sdb, esc)


def test_ad4_y_ad5_dueno_objeta_o_elimina_y_otro_resuelve_o_restaura(sdb, monkeypatch):
    """AD4 y AD5: Ana objeta y Beto deja -> pendiente; Ana elimina y Caro restaura -> pendiente; Beto/Beto -> firme."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    esc["mp"] = monkeypatch
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _activar_aprueba(esc, resuelven="partes")

    # Gasto cargado por Beto y aprobado por Ana.
    usar_usuario(monkeypatch, esc["beto"])
    r_g = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "3000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    )
    g = r_g.json()
    assert g["estado"] == "pendiente"
    usar_usuario(monkeypatch, esc["ana"])
    g = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/aprobar", json={"version": g["version"]}).json()
    assert g["estado"] == "firme"
    n25_0 = len(_n25_ana(sdb, esc["ana"].id))

    # AD4: Ana objeta -> Beto (creador con resuelven=partes) lo deja -> pendiente + N25.
    r_ob = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/objetar", json={"version": g["version"]})
    assert r_ob.status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    r_res = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r_ob.json()["version"], "como": "queda"},
    )
    assert r_res.status_code == 200 and r_res.json()["estado"] == "pendiente"
    assert len(_n25_ana(sdb, esc["ana"].id)) == n25_0 + 1

    # Ana aprueba de nuevo -> firme.
    usar_usuario(monkeypatch, esc["ana"])
    g = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r_res.json()["version"]},
    ).json()
    assert g["estado"] == "firme"

    # AD5a: Ana elimina y Caro (invitada) restaura -> pendiente + N25.
    _lid, tok = crear_link(api, gid)
    caro = cliente_invitado()
    assert entrar_invitado(caro, tok, participante_id=pids["Caro"]).status_code == 200

    n25_1 = len(_n25_ana(sdb, esc["ana"].id))
    r_del_a = api.delete(f"/division/grupos/{gid}/gastos/{g['id']}?version={g['version']}")
    assert r_del_a.status_code == 200
    r_rest_c = caro.post(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}/restaurar",
        json={"version": r_del_a.json()["version"]},
    )
    assert r_rest_c.status_code == 200 and r_rest_c.json()["estado"] == "pendiente"
    assert len(_n25_ana(sdb, esc["ana"].id)) == n25_1 + 1

    # Ana aprueba -> firme; luego Beto elimina y Beto restaura -> firme (sin N25 nuevo).
    g = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r_rest_c.json()["version"]},
    ).json()
    n25_2 = len(_n25_ana(sdb, esc["ana"].id))
    usar_usuario(monkeypatch, esc["beto"])
    r_del_b = api.delete(f"/division/grupos/{gid}/gastos/{g['id']}?version={g['version']}")
    r_rest_b = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/restaurar",
        json={"version": r_del_b.json()["version"]},
    )
    assert r_rest_b.status_code == 200 and r_rest_b.json()["estado"] == "firme"
    assert len(_n25_ana(sdb, esc["ana"].id)) == n25_2

    # Ana resuelve con 'eliminar' -> Caro restaura -> pendiente.
    usar_usuario(monkeypatch, esc["ana"])
    r_ob2 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/objetar",
        json={"version": r_rest_b.json()["version"]},
    )
    r_el2 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r_ob2.json()["version"], "como": "eliminar"},
    )
    r_res2 = caro.post(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}/restaurar",
        json={"version": r_el2.json()["version"]},
    )
    assert r_res2.status_code == 200 and r_res2.json()["estado"] == "pendiente"
    verificar_ambos(sdb, esc)


def test_ad6_ad7_ad8_reintegros_con_aprueba_dueno(sdb, monkeypatch):
    """AD6, AD7 y AD8: reintegro repartido, solo suyo y pasar de repartido a solo suyo."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    esc["mp"] = monkeypatch
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _activar_aprueba(esc)
    g = _gasto_3000_aprobado(esc, pagador="Beto")
    fecha_reint = date(2026, 12, 20)

    # AD6: Beto reparte reintegro de 900 -> pendiente, N25 a Ana y Ana debe 0.
    usar_usuario(monkeypatch, esc["beto"])
    r1 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/reintegro",
        json={"version": g["version"], "monto": "900", "repartir": True, "fecha": fecha_reint.isoformat()},
    )
    assert r1.status_code == 200 and r1.json()["estado"] == "pendiente"
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    assert len(_n25_ana(sdb, esc["ana"].id)) == 1

    # Ana aprueba -> Ana debe 700, compra de Beto tiene reintegro de 900 con su fecha.
    usar_usuario(monkeypatch, esc["ana"])
    r2 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r1.json()["version"]},
    )
    assert r2.status_code == 200 and r2.json()["estado"] == "firme"
    assert _nums(sdb, esc)[0] == (CERO, D("700.00"), CERO, CERO, D("700.00"))
    usar_usuario(monkeypatch, esc["beto"])
    det_b = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    compra_b = sdb.get(Transaccion, UUID(det_b["mi_anotacion"]["transaccion_id"]))
    assert reintegro_de_compra(sdb, compra_b) == {
        "monto": "900.00", "recibido": True, "fecha": fecha_reint.isoformat(),
    }

    # Beto lo quita -> pendiente + N25 a Ana.
    n25_antes = len(_n25_ana(sdb, esc["ana"].id))
    r3 = api.delete(f"/division/grupos/{gid}/gastos/{g['id']}/reintegro?version={r2.json()['version']}")
    assert r3.status_code == 200 and r3.json()["estado"] == "pendiente"
    assert len(_n25_ana(sdb, esc["ana"].id)) == n25_antes + 1

    # Ana aprueba -> firme sin reintegro.
    usar_usuario(monkeypatch, esc["ana"])
    r4 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r3.json()["version"]},
    )
    assert r4.status_code == 200 and r4.json()["estado"] == "firme"

    # AD7: Beto pone un reintegro solo suyo -> sigue firme, sin N25.
    n25_ad7 = len(_n25_ana(sdb, esc["ana"].id))
    usar_usuario(monkeypatch, esc["beto"])
    r5 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/reintegro",
        json={"version": r4.json()["version"], "monto": "500", "repartir": False, "fecha": fecha_reint.isoformat()},
    )
    assert r5.status_code == 200 and r5.json()["estado"] == "firme"
    assert len(_n25_ana(sdb, esc["ana"].id)) == n25_ad7

    # AD8: Reparto cargado y aprobado; Beto lo pasa a solo suyo -> pendiente; Ana aprueba -> Ana debe 1000 y compra de Beto tiene reintegro.
    r6 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/reintegro",
        json={"version": r5.json()["version"], "monto": "900", "repartir": True, "fecha": fecha_reint.isoformat()},
    )
    usar_usuario(monkeypatch, esc["ana"])
    r7 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r6.json()["version"]},
    )
    assert r7.json()["estado"] == "firme"
    usar_usuario(monkeypatch, esc["beto"])
    r8 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/reintegro",
        json={"version": r7.json()["version"], "monto": "600", "repartir": False, "fecha": fecha_reint.isoformat()},
    )
    assert r8.status_code == 200 and r8.json()["estado"] == "pendiente"
    usar_usuario(monkeypatch, esc["ana"])
    r9 = api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
        json={"version": r8.json()["version"]},
    )
    assert r9.status_code == 200 and r9.json()["estado"] == "firme"
    assert _nums(sdb, esc)[0] == (CERO, D("1000.00"), CERO, CERO, D("1000.00"))
    usar_usuario(monkeypatch, esc["beto"])
    det_b2 = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    compra_b2 = sdb.get(Transaccion, UUID(det_b2["mi_anotacion"]["transaccion_id"]))
    assert reintegro_de_compra(sdb, compra_b2) == {
        "monto": "600.00", "recibido": True, "fecha": fecha_reint.isoformat(),
    }

    # También con compra enganchada (transaccion_id): pasar de repartido a solo suyo pone reintegro en la enganchada.
    tx_suelto = crear_gasto_suelto(sdb, esc["beto"], esc["banco_beto"], esc["cats"], "3000")
    usar_usuario(monkeypatch, esc["ana"])
    g2 = post_gasto(
        api, gid,
        {"descripcion": "Taxi", "total": "3000", "pagadores": [{"participante_id": pids["Beto"]}]},
    ).json()
    usar_usuario(monkeypatch, esc["beto"])
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g2['id']}/mi-anotacion",
        json={"anotar": True, "mi_pago": {"transaccion_id": str(tx_suelto.id)}},
    ).status_code == 200
    rg2 = api.post(
        f"/division/grupos/{gid}/gastos/{g2['id']}/reintegro",
        json={"version": g2["version"], "monto": "300", "repartir": True},
    )
    usar_usuario(monkeypatch, esc["ana"])
    rg2 = api.post(f"/division/grupos/{gid}/gastos/{g2['id']}/aprobar", json={"version": rg2.json()["version"]})
    usar_usuario(monkeypatch, esc["beto"])
    rg3 = api.post(
        f"/division/grupos/{gid}/gastos/{g2['id']}/reintegro",
        json={"version": rg2.json()["version"], "monto": "450", "repartir": False, "fecha": fecha_reint.isoformat()},
    )
    assert rg3.status_code == 200 and rg3.json()["estado"] == "pendiente"
    sdb.expire_all()
    assert reintegro_de_compra(sdb, sdb.get(Transaccion, tx_suelto.id)) == {
        "monto": "450.00", "recibido": True, "fecha": fecha_reint.isoformat(),
    }
    verificar_ambos(sdb, esc)


def test_ad9_y_ad10_apagado_queda_firme_y_sumar_a_gasto_pendiente(sdb, monkeypatch):
    """AD9: con aprueba_dueno apagado todo queda firme. AD10: Beto suma a Dani a gasto firme -> pendiente."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    esc["mp"] = monkeypatch
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}", json={"version": ver, "resuelven": "partes"}).status_code == 200

    # AD9: aprueba_dueno=False: objetar+cambiar+resolver, eliminar+restaurar, repartir/quitar reintegro -> todo firme.
    g = _gasto_3000_aprobado(esc, pagador="Beto")
    usar_usuario(monkeypatch, esc["beto"])
    r = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/objetar", json={"version": g["version"]})
    r = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}",
        json={"version": r.json()["version"], "descripcion": "Cena", "total": "6000", "pagadores": [{"participante_id": pids["Beto"]}]},
    )
    r = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/resolver", json={"version": r.json()["version"], "como": "queda"})
    assert r.json()["estado"] == "firme"
    usar_usuario(monkeypatch, esc["ana"])
    r = api.delete(f"/division/grupos/{gid}/gastos/{g['id']}?version={r.json()['version']}")
    usar_usuario(monkeypatch, esc["beto"])
    r = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/restaurar", json={"version": r.json()["version"]})
    assert r.json()["estado"] == "firme"
    r = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/reintegro", json={"version": r.json()["version"], "monto": "600", "repartir": True})
    assert r.json()["estado"] == "firme"
    r = api.delete(f"/division/grupos/{gid}/gastos/{g['id']}/reintegro?version={r.json()['version']}")
    assert r.json()["estado"] == "firme"

    # AD10: con aprueba_dueno=True, Beto suma a Dani a un gasto firme -> pendiente.
    _activar_aprueba(esc)
    _lid, tok = crear_link(api, gid)
    dani = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani["usuario"])
    r_d = api.post("/division/unirse", json={"token": tok, "nombre": "Dani"})
    assert r_d.status_code == 200
    dani_pid = r_d.json()["mi_participante_id"]

    usar_usuario(monkeypatch, esc["beto"])
    r_sum = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": g["id"], "version": r.json()["version"]}]},
    )
    assert r_sum.status_code == 200
    det = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    assert det["estado"] == "pendiente"
    for u in (esc["ana"], esc["beto"], dani["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid)
