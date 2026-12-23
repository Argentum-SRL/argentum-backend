"""
7.14 D1 — Control de acceso y aislamiento por objeto en todas las rutas de /division (AC1-AC4).
"""
from __future__ import annotations

from uuid import UUID, uuid4

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.division import ParticipanteDivision
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import (
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
    usar_usuario,
)


def _rutas_division() -> list[tuple[str, str]]:
    """Todas las (metodo, path) registradas bajo /division."""
    salida = []
    for ruta in app.routes:
        if isinstance(ruta, APIRoute) and ruta.path.startswith("/division"):
            for metodo in sorted(ruta.methods - {"HEAD", "OPTIONS"}):
                salida.append((metodo, ruta.path))
    return sorted(salida)


def _casos_con_grupo(pid: str, gasto_id: str, pase_id: str) -> dict[tuple[str, str], tuple[str, dict | None]]:
    """Cada ruta de /division con {grupo_id} y un pedido válido (parámetros + cuerpo)."""
    return {
        ("GET", "/division/grupos/{grupo_id}"): ("/division/grupos/{gid}", None),
        ("PATCH", "/division/grupos/{grupo_id}"): (
            "/division/grupos/{gid}",
            {"version": 1, "nombre": "Intruso"},
        ),
        ("PATCH", "/division/grupos/{grupo_id}/mi-anotacion"): (
            "/division/grupos/{gid}/mi-anotacion",
            {"anotar": "preguntar"},
        ),
        ("DELETE", "/division/grupos/{grupo_id}"): (
            "/division/grupos/{gid}?version=1&anotado=sacar",
            None,
        ),
        ("POST", "/division/grupos/{grupo_id}/archivar"): (
            "/division/grupos/{gid}/archivar",
            {"version": 1},
        ),
        ("POST", "/division/grupos/{grupo_id}/reabrir"): (
            "/division/grupos/{gid}/reabrir",
            {"version": 1},
        ),
        ("POST", "/division/grupos/{grupo_id}/personas"): (
            "/division/grupos/{gid}/personas",
            {"nombre": "Intruso"},
        ),
        ("PATCH", "/division/grupos/{grupo_id}/personas/{persona_id}"): (
            f"/division/grupos/{{gid}}/personas/{pid}",
            {"version": 1, "nombre": "Intruso"},
        ),
        ("DELETE", "/division/grupos/{grupo_id}/personas/{persona_id}"): (
            f"/division/grupos/{{gid}}/personas/{pid}?version=1",
            None,
        ),
        ("POST", "/division/grupos/{grupo_id}/gastos"): (
            "/division/grupos/{gid}/gastos",
            {"descripcion": "Intruso", "total": "100", "pagadores": [{"participante_id": pid}]},
        ),
        ("GET", "/division/grupos/{grupo_id}/gastos"): ("/division/grupos/{gid}/gastos", None),
        ("GET", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}",
            None,
        ),
        ("PUT", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}",
            {
                "version": 1,
                "descripcion": "Intruso",
                "total": "100",
                "pagadores": [{"participante_id": pid}],
            },
        ),
        ("PUT", "/division/grupos/{grupo_id}/gastos/{gasto_id}/mi-anotacion"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/mi-anotacion",
            {"anotar": False},
        ),
        ("DELETE", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}?version=1",
            None,
        ),
        ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/restaurar"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/restaurar",
            {"version": 1},
        ),
        ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/reintegro",
            {"version": 1, "monto": "10", "repartir": True},
        ),
        ("DELETE", "/division/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/reintegro?version=1",
            None,
        ),
        ("POST", "/division/grupos/{grupo_id}/pases"): (
            "/division/grupos/{gid}/pases",
            {"de_id": pid, "a_id": str(uuid4()), "monto": "100"},
        ),
        ("POST", "/division/grupos/{grupo_id}/perdones"): (
            "/division/grupos/{gid}/perdones",
            {"de_id": pid, "a_id": str(uuid4())},
        ),
        ("GET", "/division/grupos/{grupo_id}/pases"): ("/division/grupos/{gid}/pases", None),
        ("DELETE", "/division/grupos/{grupo_id}/pases/{pase_id}"): (
            f"/division/grupos/{{gid}}/pases/{pase_id}",
            None,
        ),
        ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/restaurar"): (
            f"/division/grupos/{{gid}}/pases/{pase_id}/restaurar",
            None,
        ),
        ("GET", "/division/grupos/{grupo_id}/historial"): (
            "/division/grupos/{gid}/historial",
            None,
        ),
    }


def _armar_escenario_ana(api):
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    gasto = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Cena", "total": "3000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    ).json()
    return gid, pids, gasto["id"], pase["id"]


def test_ac1_toda_ruta_con_grupo_id_da_mismo_404_ajeno_o_inventado(sdb, monkeypatch):
    """AC1: toda ruta con {grupo_id} da el mismo 404 (NO_EXISTE_GRUPO) ajeno o inventado y no escribe."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    gid_ana, pids_ana, gasto_id, pase_id = _armar_escenario_ana(api)

    casos = _casos_con_grupo(pids_ana["Beto"], gasto_id, pase_id)
    rutas_con_grupo = [r for r in _rutas_division() if "{grupo_id}" in r[1]]
    assert set(rutas_con_grupo) == set(casos), (
        f"Faltan casos para rutas nuevas: {set(rutas_con_grupo) - set(casos)}"
    )

    otro = crear_usuario(sdb, f"intruso_{uuid4().hex[:6]}@argentum.com")
    otro.nombre = "Intruso"
    sdb.commit()
    usar_usuario(monkeypatch, otro)

    antes = filas_por_tabla(sdb)
    gid_inventado = str(uuid4())
    for clave, (url_tpl, cuerpo) in casos.items():
        metodo = clave[0].lower()
        r_ajeno = (
            getattr(api, metodo)(url_tpl.format(gid=gid_ana), json=cuerpo)
            if cuerpo is not None
            else getattr(api, metodo)(url_tpl.format(gid=gid_ana))
        )
        r_inventado = (
            getattr(api, metodo)(url_tpl.format(gid=gid_inventado), json=cuerpo)
            if cuerpo is not None
            else getattr(api, metodo)(url_tpl.format(gid=gid_inventado))
        )
        assert r_ajeno.status_code == 404, (clave, r_ajeno.status_code, r_ajeno.text)
        assert r_inventado.status_code == 404, (clave, r_inventado.status_code, r_inventado.text)
        assert r_ajeno.json() == r_inventado.json()
        assert mensaje_error(r_ajeno) == errores.NO_EXISTE_GRUPO

    assert filas_por_tabla(sdb) == antes


def test_ac2_entidades_de_otro_grupo_del_mismo_dueno(sdb, monkeypatch):
    """AC2: persona, gasto y pase de otro grupo del mismo dueño dan 404 con su texto exacto."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    gid_a, pids_a, _ga, _pa = _armar_escenario_ana(api)
    _gid_b, pids_b, gasto_b, pase_b = _armar_escenario_ana(api)
    persona_b = pids_b["Beto"]

    pruebas = [
        (
            "patch",
            f"/division/grupos/{gid_a}/personas/{persona_b}",
            {"version": 1, "nombre": "X"},
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "delete",
            f"/division/grupos/{gid_a}/personas/{persona_b}?version=1",
            None,
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "post",
            f"/division/grupos/{gid_a}/pases",
            {"de_id": persona_b, "a_id": pids_a["Ana"], "monto": "100"},
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "post",
            f"/division/grupos/{gid_a}/perdones",
            {"de_id": persona_b, "a_id": pids_a["Ana"]},
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "get",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}",
            None,
            errores.NO_EXISTE_GASTO,
        ),
        (
            "put",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}/mi-anotacion",
            {"anotar": False},
            errores.NO_EXISTE_GASTO,
        ),
        (
            "put",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}",
            {
                "version": 1,
                "descripcion": "X",
                "total": "100",
                "pagadores": [{"participante_id": pids_a["Ana"]}],
            },
            errores.NO_EXISTE_GASTO,
        ),
        (
            "delete",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}?version=1",
            None,
            errores.NO_EXISTE_GASTO,
        ),
        (
            "post",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}/restaurar",
            {"version": 1},
            errores.NO_EXISTE_GASTO,
        ),
        (
            "post",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}/reintegro",
            {"version": 1, "monto": "10", "repartir": True},
            errores.NO_EXISTE_GASTO,
        ),
        (
            "delete",
            f"/division/grupos/{gid_a}/gastos/{gasto_b}/reintegro?version=1",
            None,
            errores.NO_EXISTE_GASTO,
        ),
        (
            "delete",
            f"/division/grupos/{gid_a}/pases/{pase_b}",
            None,
            errores.NO_EXISTE_PASE,
        ),
        (
            "post",
            f"/division/grupos/{gid_a}/pases/{pase_b}/restaurar",
            None,
            errores.NO_EXISTE_PASE,
        ),
    ]
    for metodo, url, cuerpo, esperado in pruebas:
        r = getattr(api, metodo)(url, json=cuerpo) if cuerpo is not None else getattr(api, metodo)(url)
        assert r.status_code == 404, (metodo, url, r.status_code, r.text)
        assert mensaje_error(r) == esperado


def test_ac3_sin_sesion_da_401_en_todas_las_rutas(sdb, monkeypatch):
    """AC3: sin sesión ninguna ruta de /division responde distinto de 401."""
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    cliente = TestClient(app)

    ficticio = str(uuid4())
    for metodo, path in _rutas_division():
        url = (
            path.replace("{grupo_id}", ficticio)
            .replace("{persona_id}", ficticio)
            .replace("{gasto_id}", ficticio)
            .replace("{pase_id}", ficticio)
            .replace("{transaccion_id}", ficticio)
        )
        r = cliente.request(metodo, url, json={} if metodo in ("POST", "PUT", "PATCH") else None)
        assert r.status_code == 401, (metodo, path, r.status_code)


def test_ac4_participante_con_cuenta_no_dueno_tampoco_entra_en_d1(sdb, monkeypatch):
    """AC4: en D1, un participante con usuario_id que no es el dueño también recibe 404."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    gid, pids, gasto_id, _pase_id = _armar_escenario_ana(api)

    beto_usuario = crear_usuario(sdb, f"beto_{uuid4().hex[:6]}@argentum.com")
    beto_usuario.nombre = "Beto"
    sdb.flush()
    beto_part = sdb.get(ParticipanteDivision, UUID(pids["Beto"]))
    beto_part.usuario_id = beto_usuario.id
    sdb.commit()

    usar_usuario(monkeypatch, beto_usuario)
    for url in (
        f"/division/grupos/{gid}",
        f"/division/grupos/{gid}/gastos",
        f"/division/grupos/{gid}/gastos/{gasto_id}",
        f"/division/grupos/{gid}/pases",
        f"/division/grupos/{gid}/historial",
    ):
        r = api.get(url)
        assert r.status_code == 404, (url, r.status_code)
        assert mensaje_error(r) == errores.NO_EXISTE_GRUPO
