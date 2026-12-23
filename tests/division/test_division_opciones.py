"""
7.14 D3 (parte 2) — Opciones del grupo (editan, resuelven: OP1-OP2), puedo_editar y PATCH /yo.
"""
from __future__ import annotations

from sqlalchemy import event

from app.core.reglas_texto_web import problemas_texto_web
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    foto,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario


def test_op1_editan_propios_en_gastos_reintegro_pases_y_puedo_editar(sdb, monkeypatch):
    """OP1: editan='propios'; Beto no edita/elimina/restaura/reintegra Cena de Ana, pero objeta y edita la suya."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    r_opt = api.patch(f"/division/grupos/{gid}", json={"version": 1, "editan": "propios"})
    assert r_opt.status_code == 200 and r_opt.json()["editan"] == "propios"
    assert r_opt.json()["version"] == 2
    ev = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev["antes"] == {"editan": "todos"} and ev["despues"] == {"editan": "propios"}

    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()
    assert cena["puedo_editar"] is True

    pase_ana = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "500"},
    ).json()
    assert pase_ana["puedo_editar"] is True

    # Beto ve puedo_editar=False en Cena y pase de Ana, y toda edición/borrado/reintegro rebota sin cambiar nada.
    usar_usuario(monkeypatch, esc["beto"])
    assert api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()["puedo_editar"] is False
    assert api.get(f"/division/grupos/{gid}/gastos").json()["gastos"][0]["puedo_editar"] is False
    assert api.get(f"/division/grupos/{gid}/pases").json()[0]["puedo_editar"] is False

    antes = foto(sdb)
    for metodo, url, body in (
        (
            "put", f"/division/grupos/{gid}/gastos/{cena['id']}",
            {"version": 1, "descripcion": "X", "total": "9000", "pagadores": [{"participante_id": pids["Ana"]}]},
        ),
        ("delete", f"/division/grupos/{gid}/gastos/{cena['id']}?version=1", None),
        ("post", f"/division/grupos/{gid}/gastos/{cena['id']}/restaurar", {"version": 1}),
        (
            "post", f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
            {"version": 1, "monto": "500", "repartir": True, "participante_id": pids["Ana"]},
        ),
        ("delete", f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro?version=1", None),
        ("delete", f"/division/grupos/{gid}/pases/{pase_ana['id']}", None),
        ("post", f"/division/grupos/{gid}/pases/{pase_ana['id']}/restaurar", None),
    ):
        r = getattr(api, metodo)(url, json=body) if body is not None else getattr(api, metodo)(url)
        assert (r.status_code, mensaje_error(r)) == (403, errores.EDITA_QUIEN_CARGO), (metodo, url, r.text)
    assert foto(sdb) == antes

    # Beto sí puede objetar y cambiar su mi-anotacion.
    assert api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}/mi-anotacion", json={"anotar": False}
    ).status_code == 200
    assert api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}/mi-anotacion", json={"anotar": True}
    ).status_code == 200
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "queda"},
    ).status_code == 200

    # Beto carga su propio gasto y sí lo edita.
    nafta = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    ).json()
    assert nafta["puedo_editar"] is True
    r_ed_b = api.put(
        f"/division/grupos/{gid}/gastos/{nafta['id']}",
        json={
            "version": 1, "descripcion": "Nafta super", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
        },
    )
    assert r_ed_b.status_code == 200

    # Ana (dueña) también puede editar el de Beto.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.get(f"/division/grupos/{gid}/gastos/{nafta['id']}").json()["puedo_editar"] is True
    r_ed_a = api.put(
        f"/division/grupos/{gid}/gastos/{nafta['id']}",
        json={
            "version": 2, "descripcion": "Nafta premium", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
        },
    )
    assert r_ed_a.status_code == 200

    # Archivado -> puedo_editar pasa a False incluso para el dueño.
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": 2}).status_code == 200
    assert api.get(f"/division/grupos/{gid}/gastos").json()["gastos"][0]["puedo_editar"] is False
    assert api.get(f"/division/grupos/{gid}/pases").json()[0]["puedo_editar"] is False
    assert api.post(f"/division/grupos/{gid}/reabrir", json={"version": 3}).status_code == 200

    # Cantidad de consultas constante en listar_pases (no por fila).
    def _contar_pases():
        sdb.expire_all()
        qs: list[str] = []
        fn = lambda _c, _cur, s, *_r: qs.append(s)
        event.listen(sdb.get_bind(), "before_cursor_execute", fn)
        try:
            assert api.get(f"/division/grupos/{gid}/pases").status_code == 200
        finally:
            event.remove(sdb.get_bind(), "before_cursor_execute", fn)
        return len(qs)

    q1 = _contar_pases()
    for _ in range(5):
        assert api.post(
            f"/division/grupos/{gid}/pases",
            json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "100"},
        ).status_code == 201
    assert _contar_pases() == q1
    verificar_ambos(sdb, esc)


def test_op2_resuelven_partes_creador_puede_queda_y_eliminar(sdb, monkeypatch):
    """OP2: resuelven='partes'; Beto carga Nafta, Ana objeta, Beto 'queda' y luego 'eliminar'."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    r_opt = api.patch(f"/division/grupos/{gid}", json={"version": 1, "resuelven": "partes"})
    assert r_opt.status_code == 200 and r_opt.json()["resuelven"] == "partes"

    usar_usuario(monkeypatch, esc["beto"])
    nafta = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    ).json()

    # Ana objeta -> Beto (quien lo cargó) resuelve 'queda' -> firme.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/objetar", json={"version": 1}
    ).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    rq = api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/resolver",
        json={"version": 2, "como": "queda"},
    )
    assert rq.status_code == 200 and rq.json()["estado"] == "firme"

    # Ana objeta otra vez -> Beto resuelve 'eliminar' -> eliminada.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/objetar", json={"version": 3}
    ).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    re = api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/resolver",
        json={"version": 4, "como": "eliminar"},
    )
    assert re.status_code == 200 and re.json()["eliminado_en"] is not None

    # Quien objetó un gasto de otro sigue pudiendo solo 'queda', no 'eliminar'.
    usar_usuario(monkeypatch, esc["ana"])
    cena = post_gasto(
        api, gid,
        {"descripcion": "Cena", "total": "3000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200
    r_no = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "eliminar"},
    )
    assert (r_no.status_code, mensaje_error(r_no)) == (403, errores.SOLO_DUENO)
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "queda"},
    ).status_code == 200
    verificar_ambos(sdb, esc)


def test_patch_yo_nombre_alias_y_avisos(sdb, monkeypatch):
    """PATCH /yo cambia nombre (deja evento), alias_cobro (vacío borra) y avisos (sin evento)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]

    usar_usuario(monkeypatch, esc["beto"])
    evs_antes = api.get(f"/division/grupos/{gid}/historial").json()["total"]

    # Alias y avisos no suben versión ni dejan evento.
    r1 = api.patch(
        f"/division/grupos/{gid}/yo",
        json={"alias_cobro": "beto.mp", "avisos": "mios"},
    )
    assert r1.status_code == 200
    det1 = r1.json()
    assert det1["version"] == 1
    assert det1["mi_alias_cobro"] == "beto.mp"
    assert det1["mis_avisos"] == "mios"
    assert api.get(f"/division/grupos/{gid}/historial").json()["total"] == evs_antes

    # Alias vacío lo borra.
    r2 = api.patch(f"/division/grupos/{gid}/yo", json={"alias_cobro": "   "})
    assert r2.status_code == 200 and r2.json()["mi_alias_cobro"] is None

    # Nombre repetido frena; nombre nuevo deja persona_cambiada y sube versión.
    r_rep = api.patch(f"/division/grupos/{gid}/yo", json={"nombre": "Ana"})
    assert (r_rep.status_code, mensaje_error(r_rep)) == (400, errores.PERSONA_REPETIDA)

    r3 = api.patch(f"/division/grupos/{gid}/yo", json={"nombre": "Roberto"})
    assert r3.status_code == 200 and r3.json()["version"] == 2
    ev = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev["tipo"] == "persona_cambiada"
    assert ev["texto"] == "Roberto cambió los datos de Roberto."
    assert problemas_texto_web(ev["texto"]) == []
