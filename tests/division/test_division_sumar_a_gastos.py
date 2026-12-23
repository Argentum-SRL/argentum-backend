"""
7.14 D3 (parte 2) — Sumar a una persona a gastos anteriores (TA1-TA4 y GET gastos-anteriores).
"""
from __future__ import annotations

from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    crear_usuario_con_banco,
    foto,
    numeros_usuario,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import ids_personas, mensaje_error, usar_usuario
from app.services.division import errores


def _unir_dani(api, sdb, monkeypatch, gid: str, peso: str | None = None):
    """Suma a Dani con cuenta por link (y opcionalmente le cambia el peso como dueño)."""
    link = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7}).json()
    token = link["url"].split("/g#", 1)[1]
    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])
    r = api.post("/division/unirse", json={"token": token, "nombre": "Dani"})
    assert r.status_code == 200, r.text
    det = r.json()
    dani_pid = ids_personas(det)["Dani"]
    if peso is not None:
        return dani_d, dani_pid, det["version"]
    return dani_d, dani_pid, det["version"]


def test_ta1_sumar_dani_a_cena_9000_actualiza_saldos_y_cuentas(sdb, monkeypatch):
    """TA1: Cena 9000 entre Ana/Beto/Caro; sumar a Dani -> 2250 c/u y cuentas de los 3 al centavo."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()

    dani_d, dani_pid, _ver = _unir_dani(api, sdb, monkeypatch, gid)

    # Sin agregarlo, todo sigue igual (Ana -9000/3000/6000, Beto 0/3000/3000, Dani 0).
    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == (
        D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO
    )
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (CERO,) * 5

    # GET gastos-anteriores muestra Cena con se_puede=True y motivo=None.
    usar_usuario(monkeypatch, esc["ana"])
    ant = api.get(f"/division/grupos/{gid}/personas/{dani_pid}/gastos-anteriores").json()
    assert ant["total"] == 1
    assert ant["gastos"][0]["id"] == cena["id"]
    assert ant["gastos"][0]["se_puede"] is True and ant["gastos"][0]["motivo"] is None

    # POST sumar-a-gastos -> 2250 cada uno.
    r_sum = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": cena["id"], "version": 1}]},
    )
    assert r_sum.status_code == 200, r_sum.text

    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == (
        D("-9000.00"), D("2250.00"), CERO, D("6750.00"), CERO
    )
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("2250.00"), CERO, CERO, D("2250.00")
    )
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (
        CERO, D("2250.00"), CERO, CERO, D("2250.00")
    )
    for u in (esc["ana"], esc["beto"], dani_d["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid)

    # Ya no aparece en gastos-anteriores y reintentar da YA_ESTA_EN_GASTO.
    assert api.get(f"/division/grupos/{gid}/personas/{dani_pid}/gastos-anteriores").json()["total"] == 0
    r_dup = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": cena["id"], "version": 2}]},
    )
    assert (r_dup.status_code, mensaje_error(r_dup)) == (400, errores.YA_ESTA_EN_GASTO)


def test_ta2_dani_con_peso_dos_y_modo_partes_y_no_paga(sdb, monkeypatch):
    """TA2: Dani peso 2 -> 1800, 1800, 1800 y 3600; también anda en modo partes y saca no_paga."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    ).json()
    g_partes = post_gasto(
        api, gid,
        {
            "descripcion": "Asado", "total": "10000", "modo": "partes",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"], "valor": "1"},
                {"participante_id": pids["Beto"], "valor": "2"},
            ],
        },
    ).json()

    dani_d, dani_pid, ver = _unir_dani(api, sdb, monkeypatch, gid)
    usar_usuario(monkeypatch, esc["ana"])
    assert api.patch(
        f"/division/grupos/{gid}/personas/{dani_pid}",
        json={"version": ver, "peso": "2"},
    ).status_code == 200

    # Gasto donde Dani estaba como no_paga: al sumarlo se le saca no_paga.
    g_np = post_gasto(
        api, gid,
        {
            "descripcion": "Cumple", "total": "5000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"]},
                {"participante_id": dani_pid, "no_paga": True},
            ],
        },
    ).json()

    r = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={
            "gastos": [
                {"gasto_id": cena["id"], "version": 1},
                {"gasto_id": g_partes["id"], "version": 1},
                {"gasto_id": g_np["id"], "version": 1},
            ]
        },
    )
    assert r.status_code == 200, r.text

    det_c = api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()
    assert {p["nombre"]: p["monto"] for p in det_c["partes"]} == {
        "Ana": "1800.00", "Beto": "1800.00", "Caro": "1800.00", "Dani": "3600.00"
    }
    # En modo partes: Ana 1, Beto 2, Dani peso 2 -> total 5 partes -> 2000, 4000, 4000.
    det_p = api.get(f"/division/grupos/{gid}/gastos/{g_partes['id']}").json()
    assert {p["nombre"]: p["monto"] for p in det_p["partes"]} == {
        "Ana": "2000.00", "Beto": "4000.00", "Dani": "4000.00"
    }
    # Cumple: se sacó no_paga a Dani (peso 2) -> Ana 1000, Beto 1000, Caro 1000, Dani 2000.
    det_np = api.get(f"/division/grupos/{gid}/gastos/{g_np['id']}").json()
    assert {p["nombre"]: (p["no_paga"], p["monto"]) for p in det_np["partes"]} == {
        "Ana": (False, "1000.00"), "Beto": (False, "1000.00"),
        "Caro": (False, "1000.00"), "Dani": (False, "2000.00"),
    }
    for u in (esc["ana"], esc["beto"], dani_d["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid)


def test_ta3_todo_o_nada_dividido_a_mano_version_en_duda_y_editan_propios(sdb, monkeypatch):
    """TA3: dos gastos, el 2do por porcentaje -> DIVIDIDO_A_MANO y el 1ro no cambia ni de versión."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    g1 = post_gasto(
        api, gid,
        {"descripcion": "Cena", "total": "9000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    g2_pct = post_gasto(
        api, gid,
        {
            "descripcion": "Hotel", "total": "10000", "modo": "porcentaje",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"], "valor": "50"},
                {"participante_id": pids["Beto"], "valor": "50"},
            ],
        },
    ).json()
    g3_aj = post_gasto(
        api, gid,
        {
            "descripcion": "Bar", "total": "6000", "modo": "iguales",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"], "valor": "1000"},
                {"participante_id": pids["Beto"]},
            ],
        },
    ).json()
    g4_duda = post_gasto(
        api, gid,
        {"descripcion": "Taxi", "total": "3000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g4_duda['id']}/objetar", json={"version": 1}
    ).status_code == 200

    _dani_d, dani_pid, ver = _unir_dani(api, sdb, monkeypatch, gid)
    usar_usuario(monkeypatch, esc["ana"])

    # GET gastos-anteriores informa se_puede y motivo en cada uno.
    ant = api.get(f"/division/grupos/{gid}/personas/{dani_pid}/gastos-anteriores").json()
    por_id = {g["id"]: (g["se_puede"], g["motivo"]) for g in ant["gastos"]}
    assert por_id[g1["id"]] == (True, None)
    assert por_id[g2_pct["id"]] == (False, errores.DIVIDIDO_A_MANO)
    assert por_id[g3_aj["id"]] == (False, errores.DIVIDIDO_A_MANO)
    assert por_id[g4_duda["id"]] == (False, errores.GASTO_NO_CUENTA)

    # Todo o nada: g1 + g2_pct -> DIVIDIDO_A_MANO y g1 queda sin cambios (versión 1).
    antes = foto(sdb)
    r_fail = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={
            "gastos": [
                {"gasto_id": g1["id"], "version": 1},
                {"gasto_id": g2_pct["id"], "version": 1},
            ]
        },
    )
    assert (r_fail.status_code, mensaje_error(r_fail)) == (400, errores.DIVIDIDO_A_MANO)
    assert foto(sdb) == antes
    assert api.get(f"/division/grupos/{gid}/gastos/{g1['id']}").json()["version"] == 1

    # Gasto en duda -> GASTO_NO_CUENTA 409; versión vieja -> GASTO_CAMBIO 409.
    r_duda = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": g4_duda["id"], "version": 2}]},
    )
    assert (r_duda.status_code, mensaje_error(r_duda)) == (409, errores.GASTO_NO_CUENTA)
    r_ver = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": g1["id"], "version": 99}]},
    )
    assert (r_ver.status_code, mensaje_error(r_ver)) == (409, errores.GASTO_CAMBIO)

    # Con editan='propios', Beto no puede sumar a Dani en un gasto que cargó Ana (y GET lo marca).
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": ver, "editan": "propios"}
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    ant_b = api.get(f"/division/grupos/{gid}/personas/{dani_pid}/gastos-anteriores").json()
    g1_b = next(g for g in ant_b["gastos"] if g["id"] == g1["id"])
    assert (g1_b["se_puede"], g1_b["motivo"]) == (False, errores.EDITA_QUIEN_CARGO)
    r_prop = api.post(
        f"/division/grupos/{gid}/personas/{dani_pid}/sumar-a-gastos",
        json={"gastos": [{"gasto_id": g1["id"], "version": 1}]},
    )
    assert (r_prop.status_code, mensaje_error(r_prop)) == (403, errores.EDITA_QUIEN_CARGO)


def test_ta4_descuento_compartido_y_reintegro_repartido_igual_que_editar_a_mano(sdb, monkeypatch):
    """TA4: sumar a Dani en gasto con descuento compartido y en otro con reintegro repartido == PUT a mano."""
    # Grupo 1: vía sumar-a-gastos.
    esc1 = armar_escenario_compartido(sdb, monkeypatch)
    api1, gid1, pids1 = esc1["api"], esc1["gid"], esc1["pids"]
    g_desc1 = post_gasto(
        api1, gid1,
        {
            "descripcion": "Súper", "total": "10000",
            "pagadores": [{"participante_id": pids1["Ana"]}],
            "ajuste": {"tipo": "descuento", "monto": "2000", "compartir": True},
            "mi_pago": {"cuenta_id": str(esc1["banco"].id)},
        },
    ).json()
    g_reint1 = post_gasto(
        api1, gid1,
        {
            "descripcion": "Cena", "total": "8000",
            "pagadores": [{"participante_id": pids1["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc1["banco"].id)},
        },
    ).json()
    assert api1.post(
        f"/division/grupos/{gid1}/gastos/{g_reint1['id']}/reintegro",
        json={"version": 1, "monto": "1600", "repartir": True},
    ).status_code == 200

    dani1, dani1_pid, _ = _unir_dani(api1, sdb, monkeypatch, gid1)
    usar_usuario(monkeypatch, esc1["ana"])
    r_s = api1.post(
        f"/division/grupos/{gid1}/personas/{dani1_pid}/sumar-a-gastos",
        json={
            "gastos": [
                {"gasto_id": g_desc1["id"], "version": 1},
                {"gasto_id": g_reint1["id"], "version": 2},
            ]
        },
    )
    assert r_s.status_code == 200, r_s.text

    # Grupo 2: exactamente lo mismo pero editando a mano con PUT con las cuatro personas.
    esc2 = armar_escenario_compartido(sdb, monkeypatch)
    api2, gid2, pids2 = esc2["api"], esc2["gid"], esc2["pids"]
    g_desc2 = post_gasto(
        api2, gid2,
        {
            "descripcion": "Súper", "total": "10000",
            "pagadores": [{"participante_id": pids2["Ana"]}],
            "ajuste": {"tipo": "descuento", "monto": "2000", "compartir": True},
            "mi_pago": {"cuenta_id": str(esc2["banco"].id)},
        },
    ).json()
    g_reint2 = post_gasto(
        api2, gid2,
        {
            "descripcion": "Cena", "total": "8000",
            "pagadores": [{"participante_id": pids2["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc2["banco"].id)},
        },
    ).json()
    assert api2.post(
        f"/division/grupos/{gid2}/gastos/{g_reint2['id']}/reintegro",
        json={"version": 1, "monto": "1600", "repartir": True},
    ).status_code == 200

    dani2, dani2_pid, _ = _unir_dani(api2, sdb, monkeypatch, gid2)
    usar_usuario(monkeypatch, esc2["ana"])
    cuatro = [
        {"participante_id": pids2["Ana"]}, {"participante_id": pids2["Beto"]},
        {"participante_id": pids2["Caro"]}, {"participante_id": dani2_pid},
    ]
    assert api2.put(
        f"/division/grupos/{gid2}/gastos/{g_desc2['id']}",
        json={
            "version": 1, "descripcion": "Súper", "total": "10000",
            "pagadores": [{"participante_id": pids2["Ana"]}], "partes": cuatro,
        },
    ).status_code == 200
    assert api2.put(
        f"/division/grupos/{gid2}/gastos/{g_reint2['id']}",
        json={
            "version": 2, "descripcion": "Cena", "total": "8000",
            "pagadores": [{"participante_id": pids2["Ana"]}], "partes": cuatro,
        },
    ).status_code == 200

    # Comparar los números exactos de los tres usuarios en ambos grupos.
    assert numeros_usuario(sdb, esc1["ana"].id, esc1["banco"].id) == numeros_usuario(
        sdb, esc2["ana"].id, esc2["banco"].id
    )
    assert numeros_usuario(sdb, esc1["beto"].id, esc1["banco_beto"].id) == numeros_usuario(
        sdb, esc2["beto"].id, esc2["banco_beto"].id
    )
    assert numeros_usuario(sdb, dani1["usuario"].id, dani1["banco"].id) == numeros_usuario(
        sdb, dani2["usuario"].id, dani2["banco"].id
    )
    for u in (esc1["ana"], esc1["beto"], dani1["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid1)
