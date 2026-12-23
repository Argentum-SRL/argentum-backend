"""
7.14 D3 (parte 4) — Volver a un grupo después de salir con 'dejar', ser sacado o liberado (VU1-VU12).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.billetera import Billetera, EstadoBilletera
from app.models.deuda import Deuda, EstadoDeuda, MovimientoDeuda, SentidoDeuda, TipoMovimientoDeuda
from app.models.division import AnotacionDivision
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario_compartido,
    crear_usuario_con_banco,
    numeros_usuario,
    post_gasto,
    saldo_cuenta,
    saldo_deuda_grupo_en_movimientos,
    verificar_ambos,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import usar_usuario
from tests.division.ayuda_invitado import crear_link


def _gasto_3000(esc, pagador: str = "Ana", **extra) -> dict:
    cuerpo = {
        "descripcion": extra.pop("descripcion", "Cena"),
        "total": extra.pop("total", "3000"),
        "pagadores": [{"participante_id": esc["pids"][pagador]}],
        **extra,
    }
    if pagador == "Ana" and "mi_pago" not in cuerpo:
        cuerpo["mi_pago"] = {"cuenta_id": str(esc["banco"].id)}
    elif pagador == "Beto" and "mi_pago" not in cuerpo:
        cuerpo["mi_pago"] = {"cuenta_id": str(esc["banco_beto"].id)}
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def test_vu1_y_vu2_debe_o_le_deben_sale_con_dejar_vuelve_y_salda(sdb, monkeypatch):
    """VU1 y VU2: volver reconvierte la misma deuda en deuda del grupo (conservando nota/fecha/cuenta) y saldar da 0."""
    # VU1: Beto debe 1000, sale con dejar, vuelve -> 1 sola deuda del grupo; paga 1000 y Ana confirma -> 0 y 0.
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)
    _gasto_3000(esc, "Ana")

    # Poner nota, fecha_acordada y billetera_id en la deuda de Beto antes de salir.
    deuda_b = sdb.scalar(
        select(Deuda).where(Deuda.usuario_id == esc["beto"].id, Deuda.grupo_division_id == UUID(gid))
    )
    deuda_id_orig = deuda_b.id
    deuda_b.nota = "Anotación propia"
    deuda_b.fecha_acordada = date(2027, 1, 15)
    deuda_b.billetera_id = esc["banco_beto"].id
    sdb.commit()

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    assert api.post("/division/unirse", json={"token": tok}).status_code == 200

    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("1000.00"), CERO, CERO, D("1000.00")
    )
    deudas_b = sdb.scalars(select(Deuda).where(Deuda.usuario_id == esc["beto"].id)).all()
    assert len(deudas_b) == 1
    assert deudas_b[0].id == deuda_id_orig
    assert deudas_b[0].grupo_division_id == UUID(gid)
    assert deudas_b[0].nota == "Anotación propia"
    assert deudas_b[0].fecha_acordada == date(2027, 1, 15)
    assert deudas_b[0].billetera_id == esc["banco_beto"].id

    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={
            "de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "1000",
            "cuenta_id": str(esc["banco_beto"].id),
        },
    ).json()
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/pases/{pase['id']}/confirmar",
        json={"cuenta_id": str(esc["banco"].id)},
    ).status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)[3:] == (CERO, CERO)
    verificar_ambos(sdb, esc)

    # VU2: le deben 2000, sale con dejar, vuelve, le pagan 1000 -> te deben 1000.
    esc2 = armar_escenario_compartido(sdb, monkeypatch)
    api2, gid2, pids2 = esc2["api"], esc2["gid"], esc2["pids"]
    _lid2, tok2 = crear_link(api2, gid2)
    usar_usuario(monkeypatch, esc2["beto"])
    _gasto_3000(esc2, "Beto")
    assert api2.post(f"/division/grupos/{gid2}/salir", json={"anotado": "dejar"}).status_code == 204
    assert api2.post("/division/unirse", json={"token": tok2}).status_code == 200
    assert numeros_usuario(sdb, esc2["beto"].id, esc2["banco_beto"].id)[3:] == (D("2000.00"), CERO)
    assert api2.post(
        f"/division/grupos/{gid2}/pases",
        json={"de_id": pids2["Ana"], "a_id": pids2["Beto"], "monto": "1000"},
    ).status_code == 201
    assert numeros_usuario(sdb, esc2["beto"].id, esc2["banco_beto"].id)[3:] == (D("1000.00"), CERO)
    verificar_ambos(sdb, esc2)


def test_vu3_y_vu4_pagos_en_deudas_o_borrada_en_deudas(sdb, monkeypatch):
    """VU3: paga 400 desde Deudas y vuelve -> debés 1000, te deben 400, banco igual. VU4: borra en Deudas y vuelve -> debés 1000."""
    # VU3
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    _lid, tok = crear_link(api, gid)
    _gasto_3000(esc, "Ana")

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    deuda_comun = sdb.scalar(select(Deuda).where(Deuda.usuario_id == esc["beto"].id))
    assert deuda_comun is not None and deuda_comun.sentido == SentidoDeuda.DEBES
    r_p = api.post(
        f"/deudas/{deuda_comun.id}/pagos",
        json={"monto": "400", "billetera_id": str(esc["banco_beto"].id)},
    )
    assert r_p.status_code == 201, r_p.text
    banco_antes = saldo_cuenta(sdb, esc["banco_beto"].id)
    assert banco_antes == D("-400.00")

    assert api.post("/division/unirse", json={"token": tok}).status_code == 200
    assert saldo_cuenta(sdb, esc["banco_beto"].id) == banco_antes
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)[3:] == (D("400.00"), D("1000.00"))
    verificar_ambos(sdb, esc)

    # Caso borde: si un movimiento agregado tiene monto_costo != 0, la deuda común no se da vuelta.
    esc_c = armar_escenario_compartido(sdb, monkeypatch)
    api_c, gid_c = esc_c["api"], esc_c["gid"]
    _lid_c, tok_c = crear_link(api_c, gid_c)
    _gasto_3000(esc_c, "Ana")
    usar_usuario(monkeypatch, esc_c["beto"])
    assert api_c.post(f"/division/grupos/{gid_c}/salir", json={"anotado": "dejar"}).status_code == 204
    d_c = sdb.scalar(select(Deuda).where(Deuda.usuario_id == esc_c["beto"].id))
    sdb.add(
        MovimientoDeuda(
            deuda_id=d_c.id, usuario_id=esc_c["beto"].id,
            tipo=TipoMovimientoDeuda.PAGO, monto_capital=D("200.00"),
            monto_costo=D("10.00"), fecha=HOY,
        )
    )
    sdb.commit()
    assert api_c.post("/division/unirse", json={"token": tok_c}).status_code == 200
    sdb.expire_all()
    assert sdb.get(Deuda, d_c.id).sentido == SentidoDeuda.DEBES

    # VU4: borra la deuda en Deudas y vuelve -> debés 1000.
    esc4 = armar_escenario_compartido(sdb, monkeypatch)
    api4, gid4 = esc4["api"], esc4["gid"]
    _lid4, tok4 = crear_link(api4, gid4)
    _gasto_3000(esc4, "Ana")
    usar_usuario(monkeypatch, esc4["beto"])
    assert api4.post(f"/division/grupos/{gid4}/salir", json={"anotado": "dejar"}).status_code == 204
    d4 = sdb.scalar(select(Deuda).where(Deuda.usuario_id == esc4["beto"].id))
    assert api4.delete(f"/deudas/{d4.id}").status_code == 204
    assert api4.post("/division/unirse", json={"token": tok4}).status_code == 200
    assert numeros_usuario(sdb, esc4["beto"].id, esc4["banco_beto"].id)[3:] == (CERO, D("1000.00"))
    verificar_ambos(sdb, esc4)


def test_vu5_vu6_vu7_vu8_cambios_mientras_no_esta_nunca_sacado_liberado(sdb, monkeypatch):
    """VU5-VU8: cambios/eliminado/duda al volver; volver con nunca; sacado+sumado; liberado+vuelta vs Dani."""
    # VU5: gasto pasa de 3000 a 6000 -> 2000; otro gasto eliminado y otro en duda -> 0.
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)
    g1 = _gasto_3000(esc, "Ana", descripcion="G1")
    g2 = _gasto_3000(esc, "Ana", descripcion="G2")
    g3 = _gasto_3000(esc, "Ana", descripcion="G3")

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204

    usar_usuario(monkeypatch, esc["ana"])
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={
            "version": 1, "descripcion": "G1", "total": "6000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    ).status_code == 200
    assert api.delete(f"/division/grupos/{gid}/gastos/{g2['id']}?version=1").status_code == 200
    assert api.post(f"/division/grupos/{gid}/gastos/{g3['id']}/objetar", json={"version": 1}).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json={"token": tok}).status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("2000.00"), CERO, CERO, D("2000.00")
    )
    verificar_ambos(sdb, esc)

    # VU6: vuelve con "nunca" -> todo sigue congelado; pasa a "siempre" -> descongela como VU1.
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    assert api.post("/division/unirse", json={"token": tok, "anotar": "nunca"}).status_code == 200
    sdb.expire_all()
    assert any(
        a.congelada
        for a in sdb.scalars(
            select(AnotacionDivision).where(
                AnotacionDivision.grupo_id == UUID(gid),
                AnotacionDivision.usuario_id == esc["beto"].id,
            )
        ).all()
    )
    assert api.patch(f"/division/grupos/{gid}/mi-anotacion", json={"anotar": "siempre"}).status_code == 200
    sdb.expire_all()
    assert not any(
        a.congelada
        for a in sdb.scalars(
            select(AnotacionDivision).where(
                AnotacionDivision.grupo_id == UUID(gid),
                AnotacionDivision.usuario_id == esc["beto"].id,
            )
        ).all()
    )
    assert saldo_deuda_grupo_en_movimientos(sdb, esc["beto"].id, UUID(gid), Moneda.ARS) == D("-2000.00")
    verificar_ambos(sdb, esc)

    # VU7: dueño saca y vuelve a sumar -> descongela como VU1.
    usar_usuario(monkeypatch, esc["ana"])
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.delete(f"/division/grupos/{gid}/personas/{pids['Beto']}?version={v}").status_code == 200
    assert api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"}).status_code == 201
    assert saldo_deuda_grupo_en_movimientos(sdb, esc["beto"].id, UUID(gid), Moneda.ARS) == D("-2000.00")
    verificar_ambos(sdb, esc)

    # VU8: libera -> si lo toma Dani, Beto sigue congelado igual; luego libera a Dani y Beto vuelve a tomarlo -> descongela.
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(f"/division/grupos/{gid}/personas/{pids['Beto']}/liberar", json={"version": v}).status_code == 200
    dani = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani["usuario"])
    assert api.post("/division/unirse", json={"token": tok, "participante_id": pids["Beto"]}).status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)[3:] == (CERO, D("2000.00"))
    assert saldo_deuda_grupo_en_movimientos(sdb, esc["beto"].id, UUID(gid), Moneda.ARS) == CERO
    sdb.expire_all()
    anots_beto_lib = sdb.scalars(
        select(AnotacionDivision).where(
            AnotacionDivision.grupo_id == UUID(gid),
            AnotacionDivision.usuario_id == esc["beto"].id,
        )
    ).all()
    assert anots_beto_lib and all(a.congelada for a in anots_beto_lib)

    usar_usuario(monkeypatch, esc["ana"])
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(f"/division/grupos/{gid}/personas/{pids['Beto']}/liberar", json={"version": v}).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json={"token": tok, "participante_id": pids["Beto"]}).status_code == 200
    assert saldo_deuda_grupo_en_movimientos(sdb, esc["beto"].id, UUID(gid), Moneda.ARS) == D("-2000.00")
    verificar_ambos(sdb, esc)


def test_vu9_vu10_vu11_vu12_dos_monedas_archivada_reintegro_y_tres_vueltas(sdb, monkeypatch):
    """VU9-VU12: ARS+USD; cuenta archivada en pase no mueve saldo; reintegro+cambio no frena; 3 vueltas."""
    esc = armar_escenario_compartido(sdb, monkeypatch, con_cuenta_usd=True)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)

    # VU9: ARS y USD a la vez.
    _gasto_3000(esc, "Ana", descripcion="ARS")
    _gasto_3000(
        esc, "Ana", descripcion="USD", total="300", moneda="USD",
        mi_pago={"cuenta_id": str(esc["banco_usd"].id)},
    )
    # VU10: Beto paga un pase desde su banco, sale, archiva banco, vuelve -> saldo igual.
    usar_usuario(monkeypatch, esc["beto"])
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={
            "de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500",
            "cuenta_id": str(esc["banco_beto"].id),
        },
    ).json()
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/pases/{pase['id']}/confirmar", json={}).status_code == 200

    # VU11: Beto paga un gasto con reintegro propio; mientras no está, Ana cambia el total -> vuelve sin error.
    usar_usuario(monkeypatch, esc["beto"])
    g_reint = _gasto_3000(esc, "Beto", descripcion="Hotel", total="6000")
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g_reint['id']}/reintegro",
        json={"version": 1, "monto": "600", "repartir": False},
    ).status_code == 200

    # Sale con dejar.
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    saldo_antes = saldo_cuenta(sdb, esc["banco_beto"].id)
    banco_b = sdb.get(Billetera, esc["banco_beto"].id)
    banco_b.estado = EstadoBilletera.ARCHIVADA
    sdb.commit()

    # Ana renombra el grupo y edita g_reint mientras Beto no está.
    usar_usuario(monkeypatch, esc["ana"])
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}", json={"version": v, "nombre": "Viaje Nuevo"}).status_code == 200
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g_reint['id']}",
        json={"version": 1, "descripcion": "Hotel", "total": "9000", "pagadores": [{"participante_id": pids["Beto"]}]},
    ).status_code == 200

    # Beto vuelve sin error aunque su cuenta esté archivada y g_reint tuviera reintegro.
    usar_usuario(monkeypatch, esc["beto"])
    r_v = api.post("/division/unirse", json={"token": tok})
    assert r_v.status_code == 200, r_v.text
    # El pase no se rehízo (cuenta archivada intacta en el pase); g_reint quedó en falta_pago sin frenar.
    assert saldo_cuenta(sdb, esc["banco_beto"].id) == saldo_antes + D("6000.00") - D("600.00")
    assert saldo_deuda_grupo_en_movimientos(sdb, esc["beto"].id, UUID(gid), Moneda.USD) == D("-100.00")
    verificar_invariantes_grupo(sdb, esc["beto"].id, gid)

    # VU12: Tres salidas y vueltas seguidas -> saldo y una sola deuda por moneda.
    banco_b = sdb.get(Billetera, esc["banco_beto"].id)
    banco_b.estado = EstadoBilletera.ACTIVA
    sdb.commit()
    for _ in range(3):
        assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
        assert api.post("/division/unirse", json={"token": tok}).status_code == 200
    verificar_ambos(sdb, esc)
    deudas_ars = sdb.scalars(
        select(Deuda).where(
            Deuda.usuario_id == esc["beto"].id,
            Deuda.moneda == Moneda.ARS,
            Deuda.estado == EstadoDeuda.ACTIVA,
        )
    ).all()
    assert len(deudas_ars) == 1 and deudas_ars[0].grupo_division_id == UUID(gid)
    # También verificar que si Beto tiene compra creada y el grupo se renombró, la descripción se actualiza,
    # y si cambió la fecha del gasto (mismo total/delta) mientras no estaba, al volver se resincroniza.
    g_desc = _gasto_3000(esc, "Beto", descripcion="Café")
    g_fecha = _gasto_3000(esc, "Beto", descripcion="Almuerzo", fecha="2026-12-20")
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    usar_usuario(monkeypatch, esc["ana"])
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}", json={"version": v, "nombre": "Patagonia"}).status_code == 200
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g_fecha['id']}",
        json={
            "version": 1, "descripcion": "Almuerzo", "total": "3000", "fecha": "2026-12-18",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json={"token": tok}).status_code == 200
    det_c = api.get(f"/division/grupos/{gid}/gastos/{g_desc['id']}").json()
    tx_c = sdb.get(Transaccion, UUID(det_c["mi_anotacion"]["transaccion_id"]))
    assert tx_c.descripcion == "Café (Patagonia)"
    det_f = api.get(f"/division/grupos/{gid}/gastos/{g_fecha['id']}").json()
    tx_f = sdb.get(Transaccion, UUID(det_f["mi_anotacion"]["transaccion_id"]))
    assert tx_f.fecha == date(2026, 12, 18)


def _cambiar_a_4000_entre_dos(esc, gasto) -> None:
    """Beto pone 4000 y se divide con Ana: le siguen debiendo 2000, pero su compra es otra."""
    pids = esc["pids"]
    r = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}",
        json={
            "version": gasto["version"], "descripcion": "Cena", "total": "4000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
        },
    )
    assert r.status_code == 200, r.text


def _liberar_beto(esc, monkeypatch) -> None:
    usar_usuario(monkeypatch, esc["ana"])
    v = esc["api"].get(f"/division/grupos/{esc['gid']}").json()["version"]
    r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/personas/{esc['pids']['Beto']}/liberar", json={"version": v}
    )
    assert r.status_code == 200, r.text


def test_vu13_cambio_mientras_otra_cuenta_usaba_el_nombre(sdb, monkeypatch):
    """VU13: el gasto cambia con Beto afuera, Dani usa y deja el nombre, y Beto vuelve -> banco -4000."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)
    usar_usuario(monkeypatch, esc["beto"])
    g = _gasto_3000(esc, "Beto")
    _liberar_beto(esc, monkeypatch)
    _cambiar_a_4000_entre_dos(esc, g)
    dani = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani["usuario"])
    cuerpo = {"token": tok, "participante_id": pids["Beto"]}
    assert api.post("/division/unirse", json=cuerpo).status_code == 200
    _liberar_beto(esc, monkeypatch)
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json=cuerpo).status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        D("-4000.00"), D("2000.00"), CERO, D("2000.00"), CERO
    )
    verificar_ambos(sdb, esc)


@pytest.mark.parametrize("segunda", ["sale", "lo_sacan"])
def test_vu14_cambio_y_dos_salidas_con_una_vuelta_sin_anotar(sdb, monkeypatch, segunda):
    """VU14: sale, el gasto cambia, vuelve con nunca, queda afuera otra vez y vuelve con siempre -> banco -4000."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    _lid, tok = crear_link(api, gid)
    usar_usuario(monkeypatch, esc["beto"])
    g = _gasto_3000(esc, "Beto")
    salir = f"/division/grupos/{gid}/salir"
    assert api.post(salir, json={"anotado": "dejar"}).status_code == 204
    usar_usuario(monkeypatch, esc["ana"])
    _cambiar_a_4000_entre_dos(esc, g)
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json={"token": tok, "anotar": "nunca"}).status_code == 200
    assert saldo_cuenta(sdb, esc["banco_beto"].id) == D("-3000.00")
    if segunda == "sale":
        assert api.post(salir, json={"anotado": "dejar"}).status_code == 204
        assert api.post("/division/unirse", json={"token": tok, "anotar": "siempre"}).status_code == 200
    else:
        usar_usuario(monkeypatch, esc["ana"])
        v = api.get(f"/division/grupos/{gid}").json()["version"]
        url = f"/division/grupos/{gid}/personas"
        assert api.delete(f"{url}/{esc['pids']['Beto']}?version={v}").status_code == 200
        assert api.post(url, json={"nombre": "Beto"}).status_code == 201
        usar_usuario(monkeypatch, esc["beto"])
        r = api.patch(f"/division/grupos/{gid}/mi-anotacion", json={"anotar": "siempre"})
        assert r.status_code == 200, r.text
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        D("-4000.00"), D("2000.00"), CERO, D("2000.00"), CERO
    )
    sdb.expire_all()
    for a in sdb.scalars(
        select(AnotacionDivision).where(AnotacionDivision.usuario_id == esc["beto"].id)
    ).all():
        assert not a.congelada and "congelada_hasta" not in (a.datos_pago or {})
    verificar_ambos(sdb, esc)
