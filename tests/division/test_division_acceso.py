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
        ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/objetar"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/objetar",
            {"version": 1, "motivo": "No fue"},
        ),
        ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/resolver"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/resolver",
            {"version": 1, "como": "queda"},
        ),
        ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/aprobar"): (
            f"/division/grupos/{{gid}}/gastos/{gasto_id}/aprobar",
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
        ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/confirmar"): (
            f"/division/grupos/{{gid}}/pases/{pase_id}/confirmar",
            {},
        ),
        ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/rechazar"): (
            f"/division/grupos/{{gid}}/pases/{pase_id}/rechazar",
            None,
        ),
        ("PUT", "/division/grupos/{grupo_id}/pases/{pase_id}/mi-anotacion"): (
            f"/division/grupos/{{gid}}/pases/{pase_id}/mi-anotacion",
            {},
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


def test_ro1_participante_con_cuenta_entra_y_no_ve_cuentas_ajenas(sdb, monkeypatch):
    """RO1: Beto ve el grupo, gastos, pases e historial con mi_rol 'carga' y nunca ve cuentas de Ana."""
    from tests.division.ayuda_anotar import (
        armar_escenario_compartido,
        crear_ingreso_suelto,
        HOY,
    )

    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()
    # Ana carga un reintegro propio (sin repartir) de 1000 en su compra.
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "1000", "repartir": False},
    ).status_code == 200
    assert api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "500"},
    ).status_code == 201

    usar_usuario(monkeypatch, esc["beto"])
    lista = api.get("/division/grupos").json()
    assert len(lista) == 1 and lista[0]["id"] == gid and lista[0]["mi_rol"] == "carga"

    det = api.get(f"/division/grupos/{gid}").json()
    assert det["mi_rol"] == "carga"
    assert det["mi_participante_id"] == pids["Beto"]
    assert det["tiene_anotado"] is True  # Beto tiene su propio gasto/deuda por Cena
    con_acc = {p["nombre"]: p["con_acceso"] for p in det["personas"]}
    assert con_acc == {"Ana": True, "Beto": True, "Caro": False}

    gastos = api.get(f"/division/grupos/{gid}/gastos").json()
    assert gastos["total"] == 1
    assert gastos["gastos"][0]["mi_anotacion"]["cuenta_id"] == str(esc["banco_beto"].id)
    assert gastos["gastos"][0]["mi_anotacion"]["transaccion_id"] is None

    det_g = api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()
    # Beto nunca ve el reintegro propio (sin repartir) ni las cuentas de Ana.
    assert det_g["reintegro"] is None
    assert det_g["mi_anotacion"]["cuenta_id"] == str(esc["banco_beto"].id)
    assert det_g["mi_anotacion"]["transaccion_id"] != cena["mi_anotacion"]["transaccion_id"]

    assert api.get(f"/division/grupos/{gid}/pases").status_code == 200
    assert api.get(f"/division/grupos/{gid}/historial").status_code == 200

    # Sugerencias de cobro funcionan también para Beto (no solo dueño).
    g_beto = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Nafta", "total": "9000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    ).json()
    assert g_beto["id"]
    ing = crear_ingreso_suelto(
        sdb, esc["beto"], esc["banco_beto"], esc["cats"], "3000", HOY, "Pago de Caro"
    )
    sugs = api.get(f"/division/cobros/{ing.id}/sugerencias").json()
    assert len(sugs) == 1 and sugs[0]["grupo_id"] == gid


# Tabla de permisos para TODAS las rutas con {grupo_id}: (permiso_esperado)
# 'ver' = lectura; 'lo_mio' = cuentas propias; 'cargar' = dueno|carga; 'dueno' = solo dueno.
_PERMISOS_RUTAS_CON_GRUPO: dict[tuple[str, str], str] = {
    ("GET", "/division/grupos/{grupo_id}"): "ver",
    ("PATCH", "/division/grupos/{grupo_id}"): "dueno",
    ("PATCH", "/division/grupos/{grupo_id}/mi-anotacion"): "lo_mio",
    ("DELETE", "/division/grupos/{grupo_id}"): "dueno",
    ("POST", "/division/grupos/{grupo_id}/archivar"): "dueno",
    ("POST", "/division/grupos/{grupo_id}/reabrir"): "dueno",
    ("POST", "/division/grupos/{grupo_id}/personas"): "cargar",
    ("PATCH", "/division/grupos/{grupo_id}/personas/{persona_id}"): "dueno",
    ("DELETE", "/division/grupos/{grupo_id}/personas/{persona_id}"): "dueno",
    ("POST", "/division/grupos/{grupo_id}/gastos"): "cargar",
    ("GET", "/division/grupos/{grupo_id}/gastos"): "ver",
    ("GET", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): "ver",
    ("PUT", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): "cargar",
    ("PUT", "/division/grupos/{grupo_id}/gastos/{gasto_id}/mi-anotacion"): "lo_mio",
    ("DELETE", "/division/grupos/{grupo_id}/gastos/{gasto_id}"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/restaurar"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/objetar"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/resolver"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/aprobar"): "dueno",
    ("POST", "/division/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): "cargar",
    ("DELETE", "/division/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/pases"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/perdones"): "cargar",
    ("GET", "/division/grupos/{grupo_id}/pases"): "ver",
    ("DELETE", "/division/grupos/{grupo_id}/pases/{pase_id}"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/restaurar"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/confirmar"): "cargar",
    ("POST", "/division/grupos/{grupo_id}/pases/{pase_id}/rechazar"): "cargar",
    ("PUT", "/division/grupos/{grupo_id}/pases/{pase_id}/mi-anotacion"): "lo_mio",
    ("GET", "/division/grupos/{grupo_id}/historial"): "ver",
}


def test_ro2_matriz_completa_de_roles_y_sin_escrituras_al_rebotar(sdb, monkeypatch):
    """RO2: toda ruta con {grupo_id} contra dueño, carga, mira, inactivo, ajeno y sin sesión."""
    rutas_con_grupo = [r for r in _rutas_division() if "{grupo_id}" in r[1]]
    assert set(rutas_con_grupo) == set(_PERMISOS_RUTAS_CON_GRUPO), (
        f"Rutas faltantes en tabla RO2: {set(rutas_con_grupo) - set(_PERMISOS_RUTAS_CON_GRUPO)}"
    )

    api, ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(
        api,
        personas=[
            {"nombre": "Beto"}, {"nombre": "Mira"}, {"nombre": "Ex"}, {"nombre": "Caro"},
        ],
    )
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

    beto_u = crear_usuario(sdb, f"beto_ro2_{uuid4().hex[:6]}@argentum.com")
    mira_u = crear_usuario(sdb, f"mira_ro2_{uuid4().hex[:6]}@argentum.com")
    ex_u = crear_usuario(sdb, f"ex_ro2_{uuid4().hex[:6]}@argentum.com")
    ajeno_u = crear_usuario(sdb, f"ajeno_ro2_{uuid4().hex[:6]}@argentum.com")
    sdb.flush()
    sdb.get(ParticipanteDivision, UUID(pids["Beto"])).usuario_id = beto_u.id
    mira_p = sdb.get(ParticipanteDivision, UUID(pids["Mira"]))
    mira_p.usuario_id = mira_u.id
    ex_p = sdb.get(ParticipanteDivision, UUID(pids["Ex"]))
    ex_p.usuario_id = ex_u.id
    ex_p.activo = False
    sdb.commit()

    # Dueño cambia rol de Mira por la API y no puede cambiar su propio rol.
    r_rol = api.patch(
        f"/division/grupos/{gid}/personas/{pids['Mira']}",
        json={"version": 1, "rol": "mira"},
    )
    assert r_rol.status_code == 200 and r_rol.json()["version"] == 2
    r_dueno_rol = api.patch(
        f"/division/grupos/{gid}/personas/{pids['Ana']}",
        json={"version": 2, "rol": "carga"},
    )
    assert r_dueno_rol.status_code == 400 and mensaje_error(r_dueno_rol) == errores.DUENO_SIGUE

    casos = _casos_con_grupo(pids["Caro"], gasto["id"], pase["id"])

    def _pedir(cliente, clave, gid_usar):
        url_tpl, cuerpo = casos[clave]
        metodo = clave[0].lower()
        url = url_tpl.format(gid=gid_usar)
        return getattr(cliente, metodo)(url, json=cuerpo) if cuerpo is not None else getattr(cliente, metodo)(url)

    # 1. Sin sesión -> 401 en todas.
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    sin_ses = TestClient(app)
    for clave in _PERMISOS_RUTAS_CON_GRUPO:
        assert _pedir(sin_ses, clave, gid).status_code == 401, clave

    # 2. Inactivo y ajeno -> mismo 404 que inventado, sin escribir filas.
    gid_inv = str(uuid4())
    for actor in (ex_u, ajeno_u):
        usar_usuario(monkeypatch, actor)
        antes = filas_por_tabla(sdb)
        for clave in _PERMISOS_RUTAS_CON_GRUPO:
            r = _pedir(api, clave, gid)
            r_inv = _pedir(api, clave, gid_inv)
            assert r.status_code == 404, (actor.email, clave, r.status_code, r.text)
            assert r.json() == r_inv.json()
            assert mensaje_error(r) == errores.NO_EXISTE_GRUPO
        assert filas_por_tabla(sdb) == antes

    # 3. Mira -> 403 SOLO_MIRA en cargar, 403 SOLO_DUENO en dueno; lecturas y lo_mio pasan (no 403).
    usar_usuario(monkeypatch, mira_u)
    antes = filas_por_tabla(sdb)
    for clave, perm in _PERMISOS_RUTAS_CON_GRUPO.items():
        if perm in ("cargar", "dueno"):
            r = _pedir(api, clave, gid)
            esperado_msg = errores.SOLO_MIRA if perm == "cargar" else errores.SOLO_DUENO
            assert (r.status_code, mensaje_error(r)) == (403, esperado_msg), (clave, r.text)
    assert filas_por_tabla(sdb) == antes
    for clave, perm in _PERMISOS_RUTAS_CON_GRUPO.items():
        if perm == "ver":
            assert _pedir(api, clave, gid).status_code == 200, clave
    assert api.patch(
        f"/division/grupos/{gid}/mi-anotacion", json={"anotar": "preguntar"}
    ).status_code == 200

    # 4. Carga (Beto) -> 403 SOLO_DUENO en dueno, sin escribir filas; lecturas pasan.
    usar_usuario(monkeypatch, beto_u)
    antes = filas_por_tabla(sdb)
    for clave, perm in _PERMISOS_RUTAS_CON_GRUPO.items():
        if perm == "dueno":
            r = _pedir(api, clave, gid)
            assert (r.status_code, mensaje_error(r)) == (403, errores.SOLO_DUENO), (clave, r.text)
    assert filas_por_tabla(sdb) == antes
    for clave, perm in _PERMISOS_RUTAS_CON_GRUPO.items():
        if perm == "ver":
            assert _pedir(api, clave, gid).status_code == 200, clave
    # Orden: permiso (403) se controla antes que archivado (409).
    usar_usuario(monkeypatch, ana)
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": 2}).status_code == 200
    usar_usuario(monkeypatch, beto_u)
    r_arch_perm = api.patch(f"/division/grupos/{gid}", json={"version": 3, "nombre": "X"})
    assert (r_arch_perm.status_code, mensaje_error(r_arch_perm)) == (403, errores.SOLO_DUENO)
    usar_usuario(monkeypatch, mira_u)
    r_arch_mira = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Z"})
    assert (r_arch_mira.status_code, mensaje_error(r_arch_mira)) == (403, errores.SOLO_MIRA)


def test_ro3_entidades_de_otro_grupo_donde_tambien_soy_participante(sdb, monkeypatch):
    """RO3: gasto, persona o pase de otro grupo donde Beto también participa -> su 404."""
    api, ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    gid_a, pids_a, _ga, _pa = _armar_escenario_ana(api)
    gid_b, pids_b, gasto_b, pase_b = _armar_escenario_ana(api)

    beto_u = crear_usuario(sdb, f"beto_ro3_{uuid4().hex[:6]}@argentum.com")
    beto_u.nombre = "Beto"
    sdb.flush()
    sdb.get(ParticipanteDivision, UUID(pids_a["Beto"])).usuario_id = beto_u.id
    sdb.get(ParticipanteDivision, UUID(pids_b["Beto"])).usuario_id = beto_u.id
    sdb.commit()

    usar_usuario(monkeypatch, beto_u)
    pruebas = [
        ("get", f"/division/grupos/{gid_a}/gastos/{gasto_b}", None, errores.NO_EXISTE_GASTO),
        (
            "post", f"/division/grupos/{gid_a}/gastos/{gasto_b}/objetar",
            {"version": 1}, errores.NO_EXISTE_GASTO,
        ),
        (
            "post", f"/division/grupos/{gid_a}/gastos/{gasto_b}/resolver",
            {"version": 1, "como": "queda"}, errores.NO_EXISTE_GASTO,
        ),
        (
            "post", f"/division/grupos/{gid_a}/pases",
            {"de_id": pids_b["Caro"], "a_id": pids_a["Ana"], "monto": "100"},
            errores.NO_EXISTE_PERSONA,
        ),
        ("post", f"/division/grupos/{gid_a}/pases/{pase_b}/confirmar", {}, errores.NO_EXISTE_PASE),
        ("post", f"/division/grupos/{gid_a}/pases/{pase_b}/rechazar", None, errores.NO_EXISTE_PASE),
        ("put", f"/division/grupos/{gid_a}/pases/{pase_b}/mi-anotacion", {}, errores.NO_EXISTE_PASE),
    ]
    for metodo, url, cuerpo, esperado in pruebas:
        r = getattr(api, metodo)(url, json=cuerpo) if cuerpo is not None else getattr(api, metodo)(url)
        assert (r.status_code, mensaje_error(r)) == (404, esperado), (metodo, url, r.text)
