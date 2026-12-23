"""
7.14 D3 (parte 3) — AZ7: 30 corridas de 30 operaciones al azar con Ana (dueña), Beto (con cuenta)
y Caro (invitada sin cuenta), sumando entrar, salir, liberar y apagar el link.

Después de cada operación: invariantes de Ana y Beto y deuda de cada uno igual al saldo del motor.
"""
from __future__ import annotations

import random

from tests.division.ayuda_anotar import (
    armar_escenario_compartido,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_grupos import usar_usuario
from tests.division.ayuda_invitado import (
    cliente_invitado,
    crear_link,
    entrar_invitado,
    reiniciar_limiter,
)

SEMILLA_AZ7 = 20261224
CORRIDAS_AZ7 = 30
OPS_AZ7 = 30


def _gastos_del_grupo(api, gid: str) -> list[dict]:
    return api.get(f"/division/grupos/{gid}/gastos?eliminados=true&limite=100").json()["gastos"]


def _pases_del_grupo(api, gid: str) -> list[dict]:
    return api.get(f"/division/grupos/{gid}/pases?eliminados=true").json()


def test_az7_treinta_corridas_de_treinta_operaciones_con_invitado(sdb, monkeypatch):
    """AZ7: 30x30 operaciones al azar con Ana, Beto y Caro invitada; invariantes siempre OK."""
    rng = random.Random(SEMILLA_AZ7)

    for corrida in range(CORRIDAS_AZ7):
        esc = armar_escenario_compartido(sdb, monkeypatch)
        api, gid, pids = esc["api"], esc["gid"], esc["pids"]
        ana, beto = esc["ana"], esc["beto"]
        bancos = {"Ana": str(esc["banco"].id), "Beto": str(esc["banco_beto"].id)}

        lid, tok = crear_link(api, gid, rol="carga")
        cli_caro = cliente_invitado()
        r_in = entrar_invitado(cli_caro, tok, participante_id=pids["Caro"])
        assert r_in.status_code == 200, (corrida, r_in.text)
        caro_adentro = True
        caro_lid = lid

        for paso in range(OPS_AZ7):
            reiniciar_limiter(monkeypatch)
            op = rng.choice((
                "gasto_ana", "gasto_beto", "gasto_caro", "editar_gasto",
                "eliminar_restaurar_gasto", "objetar_resolver", "pase",
                "confirmar_rechazar_pase", "salir_caro", "entrar_caro",
                "liberar_caro", "apagar_y_renovar_link", "toggle_aprobar",
            ))

            if op == "gasto_ana":
                usar_usuario(monkeypatch, ana)
                monto = str(rng.choice((1500, 3000, 4500, 6000)))
                cuerpo = {
                    "descripcion": f"A{corrida}_{paso}", "total": monto,
                    "pagadores": [{"participante_id": pids["Ana"]}],
                }
                if rng.random() < 0.7:
                    cuerpo["mi_pago"] = {"cuenta_id": bancos["Ana"]}
                assert post_gasto(api, gid, cuerpo).status_code == 201

            elif op == "gasto_beto":
                usar_usuario(monkeypatch, beto)
                monto = str(rng.choice((1200, 3000, 5100)))
                cuerpo = {
                    "descripcion": f"B{corrida}_{paso}", "total": monto,
                    "pagadores": [{"participante_id": pids["Beto"]}],
                }
                if rng.random() < 0.7:
                    cuerpo["mi_pago"] = {"cuenta_id": bancos["Beto"]}
                assert post_gasto(api, gid, cuerpo).status_code == 201

            elif op == "gasto_caro" and caro_adentro:
                monto = str(rng.choice((900, 2400, 6000)))
                pagador = pids[rng.choice(("Ana", "Beto", "Caro"))]
                r = cli_caro.post(
                    f"/division/invitado/grupos/{gid}/gastos",
                    json={
                        "descripcion": f"C{corrida}_{paso}", "total": monto,
                        "pagadores": [{"participante_id": pagador}],
                    },
                )
                assert r.status_code == 201, (corrida, paso, r.text)

            elif op == "editar_gasto":
                usar_usuario(monkeypatch, ana)
                vivos = [g for g in _gastos_del_grupo(api, gid) if g["eliminado_en"] is None]
                if vivos:
                    g = rng.choice(vivos)
                    nuevo_total = str(rng.choice((1800, 3600, 7200)))
                    pag = g["pagadores"][0]["participante_id"]
                    cuerpo = {
                        "version": g["version"], "descripcion": g["descripcion"],
                        "total": nuevo_total, "pagadores": [{"participante_id": pag}],
                    }
                    if caro_adentro and rng.random() < 0.5:
                        r = cli_caro.put(f"/division/invitado/grupos/{gid}/gastos/{g['id']}", json=cuerpo)
                        assert r.status_code == 200, (corrida, paso, r.text)
                    else:
                        actor = rng.choice((ana, beto))
                        usar_usuario(monkeypatch, actor)
                        r = api.put(f"/division/grupos/{gid}/gastos/{g['id']}", json=cuerpo)
                        assert r.status_code in (200, 400), (corrida, paso, r.text)

            elif op == "eliminar_restaurar_gasto":
                usar_usuario(monkeypatch, ana)
                todos = _gastos_del_grupo(api, gid)
                if todos:
                    g = rng.choice(todos)
                    es_caro = caro_adentro and rng.random() < 0.5
                    if g["eliminado_en"] is None:
                        if es_caro:
                            r = cli_caro.delete(
                                f"/division/invitado/grupos/{gid}/gastos/{g['id']}?version={g['version']}"
                            )
                        else:
                            r = api.delete(
                                f"/division/grupos/{gid}/gastos/{g['id']}?version={g['version']}"
                            )
                        assert r.status_code == 200, (corrida, paso, r.text)
                    else:
                        if es_caro:
                            r = cli_caro.post(
                                f"/division/invitado/grupos/{gid}/gastos/{g['id']}/restaurar",
                                json={"version": g["version"]},
                            )
                        else:
                            r = api.post(
                                f"/division/grupos/{gid}/gastos/{g['id']}/restaurar",
                                json={"version": g["version"]},
                            )
                        assert r.status_code == 200, (corrida, paso, r.text)

            elif op == "objetar_resolver":
                usar_usuario(monkeypatch, ana)
                vivos = [g for g in _gastos_del_grupo(api, gid) if g["eliminado_en"] is None]
                firmes = [g for g in vivos if g["estado"] == "firme"]
                dudas = [g for g in vivos if g["estado"] == "en_duda"]
                pends = [g for g in vivos if g["estado"] == "pendiente"]
                if pends and rng.random() < 0.5:
                    g = rng.choice(pends)
                    assert api.post(
                        f"/division/grupos/{gid}/gastos/{g['id']}/aprobar",
                        json={"version": g["version"]},
                    ).status_code == 200
                elif dudas and rng.random() < 0.5:
                    g = rng.choice(dudas)
                    como = rng.choice(("queda", "eliminar"))
                    assert api.post(
                        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
                        json={"version": g["version"], "como": como},
                    ).status_code == 200
                elif firmes:
                    g = rng.choice(firmes)
                    if caro_adentro and rng.random() < 0.5:
                        r = cli_caro.post(
                            f"/division/invitado/grupos/{gid}/gastos/{g['id']}/objetar",
                            json={"version": g["version"]},
                        )
                    else:
                        usar_usuario(monkeypatch, rng.choice((ana, beto)))
                        r = api.post(
                            f"/division/grupos/{gid}/gastos/{g['id']}/objetar",
                            json={"version": g["version"]},
                        )
                    assert r.status_code == 200, (corrida, paso, r.text)

            elif op == "pase":
                de_n, a_n = rng.sample(("Ana", "Beto", "Caro"), 2)
                monto = str(rng.choice((500, 1000, 1500)))
                if caro_adentro and rng.random() < 0.4:
                    r = cli_caro.post(
                        f"/division/invitado/grupos/{gid}/pases",
                        json={"de_id": pids[de_n], "a_id": pids[a_n], "monto": monto},
                    )
                    assert r.status_code == 201, (corrida, paso, r.text)
                else:
                    actor_n = rng.choice(("Ana", "Beto"))
                    usar_usuario(monkeypatch, ana if actor_n == "Ana" else beto)
                    cuerpo = {"de_id": pids[de_n], "a_id": pids[a_n], "monto": monto}
                    if actor_n in (de_n, a_n) and rng.random() < 0.6:
                        cuerpo["cuenta_id"] = bancos[actor_n]
                    r = api.post(f"/division/grupos/{gid}/pases", json=cuerpo)
                    assert r.status_code == 201, (corrida, paso, r.text)

            elif op == "confirmar_rechazar_pase":
                usar_usuario(monkeypatch, ana)
                pases = [p for p in _pases_del_grupo(api, gid) if p["eliminado_en"] is None]
                if pases:
                    ps = rng.choice(pases)
                    accion = rng.choice(("confirmar", "rechazar"))
                    if ps["a"] == "Caro" and caro_adentro:
                        r = cli_caro.post(
                            f"/division/invitado/grupos/{gid}/pases/{ps['id']}/{accion}"
                        )
                        assert r.status_code == 200, (corrida, paso, r.text)
                    elif ps["a"] in ("Ana", "Beto"):
                        usar_usuario(monkeypatch, ana if ps["a"] == "Ana" else beto)
                        if accion == "confirmar":
                            r = api.post(
                                f"/division/grupos/{gid}/pases/{ps['id']}/confirmar",
                                json={"cuenta_id": bancos[ps["a"]]},
                            )
                        else:
                            r = api.post(f"/division/grupos/{gid}/pases/{ps['id']}/rechazar")
                        assert r.status_code == 200, (corrida, paso, r.text)

            elif op == "salir_caro" and caro_adentro:
                assert cli_caro.post(f"/division/invitado/grupos/{gid}/salir").status_code == 204
                caro_adentro = False
                caro_lid = None

            elif op == "entrar_caro" and not caro_adentro:
                cli_caro = cliente_invitado()
                r = entrar_invitado(cli_caro, tok, participante_id=pids["Caro"])
                assert r.status_code == 200, (corrida, paso, r.text)
                caro_adentro = True
                caro_lid = lid

            elif op == "liberar_caro" and caro_adentro:
                usar_usuario(monkeypatch, ana)
                ver = api.get(f"/division/grupos/{gid}").json()["version"]
                assert api.post(
                    f"/division/grupos/{gid}/personas/{pids['Caro']}/liberar",
                    json={"version": ver},
                ).status_code == 200
                assert cli_caro.get(f"/division/invitado/grupos/{gid}").status_code == 404
                caro_adentro = False
                caro_lid = None

            elif op == "apagar_y_renovar_link":
                usar_usuario(monkeypatch, ana)
                cerrar = rng.choice((True, False))
                r = api.request(
                    "DELETE",
                    f"/division/grupos/{gid}/links/{lid}",
                    json={"cerrar_entradas": cerrar},
                )
                assert r.status_code == 200
                if cerrar and lid == caro_lid:
                    caro_adentro = False
                    caro_lid = None
                lid, tok = crear_link(api, gid, rol="carga")

            elif op == "toggle_aprobar":
                usar_usuario(monkeypatch, ana)
                det = api.get(f"/division/grupos/{gid}").json()
                assert api.patch(
                    f"/division/grupos/{gid}",
                    json={"version": det["version"], "aprueba_dueno": not det["aprueba_dueno"]},
                ).status_code == 200

            verificar_ambos(sdb, esc)
