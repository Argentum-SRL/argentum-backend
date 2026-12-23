"""
7.14 D1 — API de grupos, personas, versiones, archivo, pesos, historial y borrado de cuenta (GR1-GR9).
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import ParticipanteDivision
from app.services.division import desvincular_usuario, errores
from tests.division.ayuda_division import filas_por_tabla
from app.services.division.textos import texto_evento
from tests.division.ayuda_grupos import (
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
)


def test_gr1_crear_ver_y_listar(sdb, monkeypatch):
    """GR1: respuesta completa campo por campo, orden Ana/Beto/Caro y mis_saldos vacío sin gastos."""
    api, _ = crear_cliente(sdb, monkeypatch)
    creado = crear_grupo_base(api)
    gid = creado["id"]
    pids = ids_personas(creado)

    esperado = {
        "id": gid,
        "nombre": "Viaje",
        "moneda": "ARS",
        "estado": "activo",
        "version": 1,
        "mi_participante_id": pids["Ana"],
        "mi_rol": "dueno",
        "aprueba_dueno": False,
        "editan": "todos",
        "resuelven": "dueno",
        "por_aprobar": 0,
        "en_duda": 0,
        "ultimo_cambio": creado["ultimo_cambio"],
        "mis_avisos": "todos",
        "mi_alias_cobro": None,
        "tiene_anotado": False,
        "mi_anotar": "siempre",
        "por_decidir": 0,
        "personas": [
            {
                "id": pids["Ana"], "nombre": "Ana", "peso": "1.00", "rol": "dueno",
                "activo": True, "alias_cobro": None, "con_acceso": True,
            },
            {
                "id": pids["Beto"], "nombre": "Beto", "peso": "1.00", "rol": "carga",
                "activo": True, "alias_cobro": None, "con_acceso": False,
            },
            {
                "id": pids["Caro"], "nombre": "Caro", "peso": "1.00", "rol": "carga",
                "activo": True, "alias_cobro": None, "con_acceso": False,
            },
        ],
        "monedas": [],
    }
    assert creado["ultimo_cambio"] is not None
    assert creado == esperado
    assert api.get(f"/division/grupos/{gid}").json() == esperado

    lista = api.get("/division/grupos").json()
    assert len(lista) == 1
    assert lista[0]["id"] == gid
    assert lista[0]["nombre"] == "Viaje"
    assert lista[0]["moneda"] == "ARS"
    assert lista[0]["estado"] == "activo"
    assert lista[0]["mi_rol"] == "dueno"
    assert lista[0]["personas"] == 3
    assert lista[0]["mis_saldos"] == []
    assert lista[0]["ultimo_cambio"] is not None


def test_gr2_nombres_repetidos_y_vacios(sdb, monkeypatch):
    """GR2: clave normalizada sin tilde ni mayúsculas frena repetidos; vacíos frenan con su texto."""
    api, _ = crear_cliente(sdb, monkeypatch)

    r_sin_nom = api.post("/division/grupos", json={"nombre": "   ", "mi_nombre": "Ana"})
    assert r_sin_nom.status_code == 400
    assert mensaje_error(r_sin_nom) == errores.FALTA_NOMBRE_GRUPO

    r_sin_per = api.post(
        "/division/grupos",
        json={"nombre": "Viaje", "mi_nombre": "Ana", "personas": [{"nombre": "  "}]},
    )
    assert r_sin_per.status_code == 400
    assert mensaje_error(r_sin_per) == errores.FALTA_NOMBRE

    for dup in ("BETO", "Béto"):
        r_dup = api.post(
            "/division/grupos",
            json={
                "nombre": "Viaje",
                "mi_nombre": "Ana",
                "personas": [{"nombre": "Beto"}, {"nombre": dup}],
            },
        )
        assert r_dup.status_code == 400
        assert mensaje_error(r_dup) == errores.PERSONA_REPETIDA

    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    for dup in ("BETO", "Béto"):
        r_sum = api.post(f"/division/grupos/{gid}/personas", json={"nombre": dup})
        assert r_sum.status_code == 400
        assert mensaje_error(r_sum) == errores.PERSONA_REPETIDA

        r_ren = api.patch(
            f"/division/grupos/{gid}/personas/{pids['Caro']}",
            json={"version": 1, "nombre": dup},
        )
        assert r_ren.status_code == 400
        assert mensaje_error(r_ren) == errores.PERSONA_REPETIDA


def test_gr3_versiones_del_grupo(sdb, monkeypatch):
    """GR3: sumar persona sube versión, PATCH viejo da 409, sin cambios no sube y gasto no sube."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    assert grupo["version"] == 1

    r_sum = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Dani"})
    assert r_sum.status_code == 201
    assert r_sum.json()["version"] == 2

    r_vieja = api.patch(f"/division/grupos/{gid}", json={"version": 1, "nombre": "Nuevo"})
    assert r_vieja.status_code == 409
    assert mensaje_error(r_vieja) == errores.GRUPO_CAMBIO

    r_ok = api.patch(f"/division/grupos/{gid}", json={"version": 2, "nombre": "Nuevo"})
    assert r_ok.status_code == 200
    assert r_ok.json()["version"] == 3
    assert r_ok.json()["nombre"] == "Nuevo"

    r_igual = api.patch(f"/division/grupos/{gid}", json={"version": 3, "nombre": "Nuevo"})
    assert r_igual.status_code == 200
    assert r_igual.json()["version"] == 3

    r_gasto = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Café", "total": "1000", "pagadores": [{"participante_id": pids["Ana"]}]},
    )
    assert r_gasto.status_code == 201
    assert api.get(f"/division/grupos/{gid}").json()["version"] == 3


def test_gr4_sacar_persona_y_volver(sdb, monkeypatch):
    """GR4: sin historia se borra; con gastos (aun eliminados) queda inactiva y puede volver."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(
        api, personas=[{"nombre": "Beto"}, {"nombre": "Caro"}, {"nombre": "Dani"}, {"nombre": "Ema"}]
    )
    gid = grupo["id"]
    pids = ids_personas(grupo)

    # Al dueño: DUENO_SIGUE
    r_dueno = api.delete(f"/division/grupos/{gid}/personas/{pids['Ana']}?version=1")
    assert r_dueno.status_code == 400
    assert mensaje_error(r_dueno) == errores.DUENO_SIGUE

    # Dani sin gastos: se borra la fila
    r_dani = api.delete(f"/division/grupos/{gid}/personas/{pids['Dani']}?version=1")
    assert r_dani.status_code == 200
    assert sdb.get(ParticipanteDivision, UUID(pids["Dani"])) is None

    # Gasto con Ana y Beto (queda firme)
    g1 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena",
            "total": "2000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
        },
    ).json()

    # Gasto con Ema que luego se elimina
    g_ema = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Helado",
            "total": "1000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Ema"]}],
        },
    ).json()
    api.delete(f"/division/grupos/{gid}/gastos/{g_ema['id']}?version=1")

    # Sacar a Ema (solo en gasto eliminado): NO se borra la fila, queda inactiva
    r_ema = api.delete(f"/division/grupos/{gid}/personas/{pids['Ema']}?version=2")
    assert r_ema.status_code == 200
    ema_db = sdb.get(ParticipanteDivision, UUID(pids["Ema"]))
    assert ema_db is not None and ema_db.activo is False

    # Sacar a Beto (con gasto firme): queda inactivo y su saldo sigue
    r_beto = api.delete(f"/division/grupos/{gid}/personas/{pids['Beto']}?version=3")
    assert r_beto.status_code == 200
    det = r_beto.json()
    beto_det = next(p for p in det["personas"] if p["id"] == pids["Beto"])
    assert beto_det["activo"] is False
    saldos = {s["nombre"]: s["saldo"] for s in det["monedas"][0]["saldos"]}
    assert saldos["Beto"] == "-1000.00"

    # Gasto nuevo sin partes no incluye a Beto
    g2 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Agua", "total": "200", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    assert [p["nombre"] for p in g2["partes"]] == ["Ana", "Caro"]

    # Nombrar a Beto en un gasto nuevo da PERSONA_SE_FUE
    r_fue = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Taxi",
            "total": "500",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
        },
    )
    assert r_fue.status_code == 400
    assert mensaje_error(r_fue) == errores.PERSONA_SE_FUE

    # Editar G1 (donde Beto ya estaba) sí anda
    r_edit = api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={
            "version": 1,
            "descripcion": "Cena grande",
            "total": "2400",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
        },
    )
    assert r_edit.status_code == 200, r_edit.text

    # Volver a sumar a Beto devuelve el mismo id
    r_vuelta = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"})
    assert r_vuelta.status_code == 201
    beto_vuelta = next(p for p in r_vuelta.json()["personas"] if p["nombre"] == "Beto")
    assert beto_vuelta["id"] == pids["Beto"]
    assert beto_vuelta["activo"] is True


def test_gr5_archivar_y_reabrir(sdb, monkeypatch):
    """GR5: archivar con saldos bloquea escrituras con 409, permite lecturas y reabrir devuelve."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    g1 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Cena", "total": "3000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    p1 = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    ).json()

    r_arch = api.post(f"/division/grupos/{gid}/archivar", json={"version": 1})
    assert r_arch.status_code == 200
    assert r_arch.json()["estado"] == "archivado"
    assert r_arch.json()["version"] == 2

    # Sale de activos, entra en archivados
    assert api.get("/division/grupos?estado=activo").json() == []
    assert [g["id"] for g in api.get("/division/grupos?estado=archivado").json()] == [gid]

    # Lecturas andan
    for ruta in (
        f"/division/grupos/{gid}",
        f"/division/grupos/{gid}/gastos",
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        f"/division/grupos/{gid}/pases",
        f"/division/grupos/{gid}/historial",
    ):
        assert api.get(ruta).status_code == 200, ruta

    # Escrituras dan 409 GRUPO_CERRADO
    escrituras = [
        ("patch", f"/division/grupos/{gid}", {"version": 2, "nombre": "X"}),
        ("post", f"/division/grupos/{gid}/personas", {"nombre": "Dani"}),
        ("patch", f"/division/grupos/{gid}/personas/{pids['Beto']}", {"version": 2, "nombre": "B"}),
        ("delete", f"/division/grupos/{gid}/personas/{pids['Beto']}?version=2", None),
        (
            "post",
            f"/division/grupos/{gid}/gastos",
            {"descripcion": "Otro", "total": "100", "pagadores": [{"participante_id": pids["Ana"]}]},
        ),
        (
            "put",
            f"/division/grupos/{gid}/gastos/{g1['id']}",
            {"version": 1, "descripcion": "X", "total": "100", "pagadores": [{"participante_id": pids["Ana"]}]},
        ),
        ("delete", f"/division/grupos/{gid}/gastos/{g1['id']}?version=1", None),
        ("post", f"/division/grupos/{gid}/gastos/{g1['id']}/restaurar", {"version": 1}),
        (
            "post",
            f"/division/grupos/{gid}/pases",
            {"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "100"},
        ),
        ("delete", f"/division/grupos/{gid}/pases/{p1['id']}", None),
        ("post", f"/division/grupos/{gid}/pases/{p1['id']}/restaurar", None),
    ]
    for metodo, ruta, cuerpo in escrituras:
        r = getattr(api, metodo)(ruta, json=cuerpo) if cuerpo is not None else getattr(api, metodo)(ruta)
        assert r.status_code == 409, (metodo, ruta, r.status_code, r.text)
        assert mensaje_error(r) == errores.GRUPO_CERRADO

    r_re = api.post(f"/division/grupos/{gid}/reabrir", json={"version": 2})
    assert r_re.status_code == 200
    assert r_re.json()["estado"] == "activo"
    assert [g["id"] for g in api.get("/division/grupos").json()] == [gid]


def test_gr6_peso_dos_y_cambio_posterior(sdb, monkeypatch):
    """GR6: Beto peso 2 recibe 4000 en gasto de 8000; bajar su peso después no cambia ese gasto."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api, personas=[{"nombre": "Beto", "peso": "2"}, {"nombre": "Caro"}])
    gid = grupo["id"]
    pids = ids_personas(grupo)

    g1 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Cabaña", "total": "8000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    assert {p["nombre"]: p["monto"] for p in g1["partes"]} == {
        "Ana": "2000.00",
        "Beto": "4000.00",
        "Caro": "2000.00",
    }

    r_cam = api.patch(
        f"/division/grupos/{gid}/personas/{pids['Beto']}",
        json={"version": 1, "peso": "1"},
    )
    assert r_cam.status_code == 200
    g1_despues = api.get(f"/division/grupos/{gid}/gastos/{g1['id']}").json()
    assert {p["nombre"]: p["monto"] for p in g1_despues["partes"]} == {
        "Ana": "2000.00",
        "Beto": "4000.00",
        "Caro": "2000.00",
    }


def test_gr7_historial_18_eventos_paginado_y_recorte(sdb, monkeypatch):
    """GR7: los 18 tipos de evento con texto exacto, orden, paginado, recorte <=90 y reglas web."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    # 1. grupo_creado (ya hecho)
    # 2. grupo_cambiado
    api.patch(f"/division/grupos/{gid}", json={"version": 1, "nombre": "Bariloche"})
    # 3. persona_sumada
    g_sum = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Dani"}).json()
    dani_id = ids_personas(g_sum)["Dani"]
    # 4. persona_cambiada
    api.patch(
        f"/division/grupos/{gid}/personas/{dani_id}",
        json={"version": 3, "nombre": "Daniel"},
    )
    # 5. gasto_cargado (incluye a Daniel para que al sacarlo quede inactivo y pueda volver)
    g1 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    ).json()
    # 6. gasto_cambiado
    api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={
            "version": 1,
            "descripcion": "Cena centro",
            "total": "10000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    # 7. gasto_eliminado
    api.delete(f"/division/grupos/{gid}/gastos/{g1['id']}?version=2")
    # 8. gasto_restaurado
    api.post(f"/division/grupos/{gid}/gastos/{g1['id']}/restaurar", json={"version": 3})
    # 9. persona_sacada
    api.delete(f"/division/grupos/{gid}/personas/{dani_id}?version=4")
    # 10. persona_vuelta
    api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Daniel"})
    # 11. pase_cargado
    p1 = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "2500"},
    ).json()
    # 12. pase_eliminado
    api.delete(f"/division/grupos/{gid}/pases/{p1['id']}")
    # 13. pase_restaurado
    api.post(f"/division/grupos/{gid}/pases/{p1['id']}/restaurar")
    # 14. grupo_archivado
    api.post(f"/division/grupos/{gid}/archivar", json={"version": 6})
    # 15. grupo_reabierto
    api.post(f"/division/grupos/{gid}/reabrir", json={"version": 7})
    # 16. reintegro_repartido
    ruta = f"/division/grupos/{gid}/gastos/{g1['id']}/reintegro"
    api.post(ruta, json={"version": 4, "monto": "3000", "repartir": True})
    # 17. reintegro_quitado
    api.delete(ruta + "?version=5")
    # 18. grupo_borrado no se ve por la API (el grupo ya no existe): lo prueba BG2.
    assert texto_evento("grupo_borrado", "Ana", {"nombre": "Viaje"}, None) == (
        "Ana borró el grupo Viaje."
    )

    hist = api.get(f"/division/grupos/{gid}/historial").json()
    assert hist["total"] == 17
    eventos = hist["eventos"]
    assert len(eventos) == 17

    esperados_en_orden_inverso = [
        ("reintegro_quitado", "Ana quitó el reintegro repartido de Cena centro."),
        ("reintegro_repartido", "Ana repartió un reintegro de $3.000 por Cena centro."),
        ("grupo_reabierto", "Ana reabrió el grupo."),
        ("grupo_archivado", "Ana archivó el grupo."),
        ("pase_restaurado", "Ana restauró el pase de Beto a Ana."),
        ("pase_eliminado", "Ana eliminó el pase de Beto a Ana."),
        ("pase_cargado", "Ana anotó que Beto le pasó $2.500 a Ana."),
        ("persona_vuelta", "Ana sumó a Daniel."),
        ("persona_sacada", "Ana sacó a Daniel."),
        ("gasto_restaurado", "Ana restauró Cena centro."),
        ("gasto_eliminado", "Ana eliminó Cena centro."),
        ("gasto_cambiado", "Ana cambió Cena centro."),
        ("gasto_cargado", "Ana anotó Cena por $10.000."),
        ("persona_cambiada", "Ana cambió los datos de Daniel."),
        ("persona_sumada", "Ana sumó a Dani."),
        ("grupo_cambiado", "Ana cambió el grupo."),
        ("grupo_creado", "Ana creó el grupo Viaje."),
    ]
    assert [(e["tipo"], e["texto"]) for e in eventos] == esperados_en_orden_inverso

    # Verificar que todos pasan problemas_texto_web y que antes/despues guardan los datos del momento
    for ev in eventos:
        assert problemas_texto_web(ev["texto"]) == [], ev["texto"]
    ev_cambio = next(e for e in eventos if e["tipo"] == "persona_cambiada")
    assert ev_cambio["antes"]["nombre"] == "Dani"
    assert ev_cambio["despues"]["nombre"] == "Daniel"

    # Paginado sin repetir ni saltear
    pag1 = api.get(f"/division/grupos/{gid}/historial?limite=6&desde=0").json()["eventos"]
    pag2 = api.get(f"/division/grupos/{gid}/historial?limite=6&desde=6").json()["eventos"]
    pag3 = api.get(f"/division/grupos/{gid}/historial?limite=6&desde=12").json()["eventos"]
    ids_paginados = [e["id"] for e in pag1 + pag2 + pag3]
    assert ids_paginados == [e["id"] for e in eventos]

    # Nombre de 120 letras: el texto no pasa de 90 caracteres y cumple reglas web
    nombre_largo = "L" * 120
    api.post(f"/division/grupos/{gid}/personas", json={"nombre": nombre_largo})
    ev_largo = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert len(ev_largo["texto"]) <= 90
    assert "…" in ev_largo["texto"]
    assert problemas_texto_web(ev_largo["texto"]) == []


def test_gr8_cincuenta_personas_y_tope(sdb, monkeypatch):
    """GR8: hasta 50 personas activas entra; la 51 da GRUPO_LLENO."""
    api, _ = crear_cliente(sdb, monkeypatch)
    personas = [{"nombre": f"Persona {i}"} for i in range(1, 50)]
    grupo = crear_grupo_base(api, personas=personas)
    assert len(grupo["personas"]) == 50

    r_51 = api.post(f"/division/grupos/{grupo['id']}/personas", json={"nombre": "Persona 50"})
    assert r_51.status_code == 400
    assert mensaje_error(r_51) == errores.GRUPO_LLENO


def test_gr9_borrar_cuenta_deja_las_10_tablas_vacias(sdb, monkeypatch):
    """GR9: después de usar todo por la API, desvincular_usuario borra las 10 tablas."""
    api, ana = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena",
            "total": "1000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [{"monto": "1000", "consumen": [{"participante_id": pids["Beto"]}]}],
        },
    )
    api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    )

    desvincular_usuario(sdb, ana.id)
    sdb.commit()
    sdb.expire_all()
    assert all(n == 0 for n in filas_por_tabla(sdb).values()), filas_por_tabla(sdb)
    assert sdb.scalars(select(ParticipanteDivision)).all() == []
