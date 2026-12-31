"""
7.14 D3 (parte 3) — Control de acceso, aislamiento, cabeceras, cookies y no-fugas en
/division/invitado (IA1-IA6, esquemas propios, novedades con 1 consulta).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import inspect
import logging
import re
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import event, select

from app.core.auth import get_current_user
from app.core.config import settings
from app.core.database import Base
from app.main import app
from app.models.billetera import Billetera
from app.models.deuda import Deuda
from app.models.division import (
    InvitacionDivision,
    SesionInvitadoDivision,
)
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.schemas import division_compartir, division_grupos, division_invitado
from app.services.division import errores
from app.services.division.invitado_acceso import nombre_cookie_grupo
from tests.division.ayuda_anotar import (
    armar_escenario_compartido,
    crear_usuario_con_banco,
    post_gasto,
)
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error, usar_usuario
from tests.division.ayuda_invitado import (
    TURNSTILE_OK,
    afirmar_cabeceras_invitado,
    afirmar_sin_fugas_json,
    cliente_invitado,
    cookie_grupo_de,
    crear_link,
    entrar_invitado,
    headers_bearer,
    reiniciar_limiter,
    rutas_invitado,
)


def _casos_invitado_con_grupo(
    pid: str, gasto_id: str, pase_id: str
) -> dict[tuple[str, str], tuple[str, dict | None, str]]:
    """
    Mapa de TODAS las rutas de /division/invitado con {grupo_id}:
    (metodo, path) -> (url_template, cuerpo_json, clase: 'ver'|'escribir'|'salir'|'pasar').
    """
    return {
        ("GET", "/division/invitado/grupos/{grupo_id}"): (
            "/division/invitado/grupos/{gid}", None, "ver",
        ),
        ("GET", "/division/invitado/grupos/{grupo_id}/novedades"): (
            "/division/invitado/grupos/{gid}/novedades", None, "ver",
        ),
        ("GET", "/division/invitado/grupos/{grupo_id}/gastos"): (
            "/division/invitado/grupos/{gid}/gastos", None, "ver",
        ),
        ("GET", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}", None, "ver",
        ),
        ("GET", "/division/invitado/grupos/{grupo_id}/pases"): (
            "/division/invitado/grupos/{gid}/pases", None, "ver",
        ),
        ("GET", "/division/invitado/grupos/{grupo_id}/historial"): (
            "/division/invitado/grupos/{gid}/historial", None, "ver",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/personas"): (
            "/division/invitado/grupos/{gid}/personas", {"nombre": "Nuevo"}, "escribir",
        ),
        ("PATCH", "/division/invitado/grupos/{grupo_id}/yo"): (
            "/division/invitado/grupos/{gid}/yo", {"alias_cobro": "caro.mp"}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos/calcular"): (
            "/division/invitado/grupos/{gid}/gastos/calcular",
            {"total": "100", "pagadores": [{"participante_id": pid}]},
            "ver",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos"): (
            "/division/invitado/grupos/{gid}/gastos",
            {"descripcion": "Cafe", "total": "100", "pagadores": [{"participante_id": pid}]},
            "escribir",
        ),
        ("PUT", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}",
            {
                "version": 1, "descripcion": "Edit", "total": "100",
                "pagadores": [{"participante_id": pid}],
            },
            "escribir",
        ),
        ("PUT", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/mis-consumos"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/mis-consumos",
            {"marcas": []},
            "escribir",
        ),
        ("DELETE", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}?version=1", None, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/restaurar"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/restaurar",
            {"version": 1}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/objetar"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/objetar",
            {"version": 1, "motivo": "Duda"}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/resolver"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/resolver",
            {"version": 1, "como": "queda"}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/reintegro",
            {"version": 1, "monto": "10", "repartir": True}, "escribir",
        ),
        ("DELETE", "/division/invitado/grupos/{grupo_id}/gastos/{gasto_id}/reintegro"): (
            f"/division/invitado/grupos/{{gid}}/gastos/{gasto_id}/reintegro?version=1",
            None, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/pases"): (
            "/division/invitado/grupos/{gid}/pases",
            {"de_id": pid, "a_id": str(uuid4()), "monto": "100"}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/perdones"): (
            "/division/invitado/grupos/{gid}/perdones",
            {"de_id": pid, "a_id": str(uuid4())}, "escribir",
        ),
        ("DELETE", "/division/invitado/grupos/{grupo_id}/pases/{pase_id}"): (
            f"/division/invitado/grupos/{{gid}}/pases/{pase_id}", None, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/pases/{pase_id}/restaurar"): (
            f"/division/invitado/grupos/{{gid}}/pases/{pase_id}/restaurar", None, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/pases/{pase_id}/confirmar"): (
            f"/division/invitado/grupos/{{gid}}/pases/{pase_id}/confirmar", {}, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/pases/{pase_id}/rechazar"): (
            f"/division/invitado/grupos/{{gid}}/pases/{pase_id}/rechazar", None, "escribir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/salir"): (
            "/division/invitado/grupos/{gid}/salir", None, "salir",
        ),
        ("POST", "/division/invitado/grupos/{grupo_id}/pasar-a-mi-cuenta"): (
            "/division/invitado/grupos/{gid}/pasar-a-mi-cuenta", {}, "pasar",
        ),
    }


def _pedir(cli: TestClient, metodo: str, url: str, cuerpo: dict | None, headers=None):
    kw = {"headers": headers} if headers else {}
    if cuerpo is not None:
        return getattr(cli, metodo.lower())(url, json=cuerpo, **kw)
    return getattr(cli, metodo.lower())(url, **kw)


def test_ia1_tabla_completa_todos_los_invalidos_misma_respuesta_byte_a_byte(sdb, monkeypatch):
    """IA1: todas las rutas de /division/invitado contra los 12 actores inválidos -> mismo 404."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid_viaje, pids = esc["api"], esc["gid"], esc["pids"]
    cena = post_gasto(
        api, gid_viaje,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()
    pase = api.post(
        f"/division/grupos/{gid_viaje}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    ).json()

    # Grupo Casa (otro grupo) con invitada válida.
    casa = crear_grupo_base(api, nombre="Casa", personas=[{"nombre": "Ema"}])
    gid_casa = casa["id"]
    pids_casa = ids_personas(casa)
    _lid_casa, tok_casa = crear_link(api, gid_casa, rol="carga")
    cli_casa = cliente_invitado()
    assert entrar_invitado(cli_casa, tok_casa, participante_id=pids_casa["Ema"]).status_code == 200
    cookie_casa = cookie_grupo_de(cli_casa, gid_casa)
    assert cookie_casa

    # Preparar sesiones inválidas en Viaje:
    # - vencida
    lid_v, tok_v = crear_link(api, gid_viaje, rol="mira")
    cli_venc = cliente_invitado()
    assert entrar_invitado(cli_venc, tok_v).status_code == 200
    tok_ses_venc = cookie_grupo_de(cli_venc, gid_viaje)
    ses_venc = sdb.scalar(
        select(SesionInvitadoDivision).where(SesionInvitadoDivision.invitacion_id == UUID(lid_v))
    )
    ses_venc.vence_en = datetime.now(timezone.utc) - timedelta(seconds=10)
    sdb.commit()

    # - cerrada
    cli_cerr = cliente_invitado()
    assert entrar_invitado(cli_cerr, tok_v).status_code == 200
    tok_ses_cerr = cookie_grupo_de(cli_cerr, gid_viaje)
    assert cli_cerr.post(f"/division/invitado/grupos/{gid_viaje}/salir").status_code == 204

    # - link apagado con cerrar_entradas=True
    lid_apag, tok_apag = crear_link(api, gid_viaje, rol="mira")
    cli_apag = cliente_invitado()
    assert entrar_invitado(cli_apag, tok_apag).status_code == 200
    tok_ses_apag = cookie_grupo_de(cli_apag, gid_viaje)
    assert api.delete(f"/division/grupos/{gid_viaje}/links/{lid_apag}").status_code == 200

    # - persona sacada
    lid_carga, tok_carga = crear_link(api, gid_viaje, rol="carga")
    cli_sac = cliente_invitado()
    assert entrar_invitado(cli_sac, tok_carga, nombre="Sacada").status_code == 200
    tok_ses_sac = cookie_grupo_de(cli_sac, gid_viaje)
    det_v = api.get(f"/division/grupos/{gid_viaje}").json()
    pid_sac = ids_personas(det_v)["Sacada"]
    assert api.delete(
        f"/division/grupos/{gid_viaje}/personas/{pid_sac}?version={det_v['version']}"
    ).status_code == 200

    # - persona liberada
    cli_lib = cliente_invitado()
    assert entrar_invitado(cli_lib, tok_carga, nombre="Liberada").status_code == 200
    tok_ses_lib = cookie_grupo_de(cli_lib, gid_viaje)
    det_v = api.get(f"/division/grupos/{gid_viaje}").json()
    pid_lib = ids_personas(det_v)["Liberada"]
    assert api.post(
        f"/division/grupos/{gid_viaje}/personas/{pid_lib}/liberar",
        json={"version": det_v["version"]},
    ).status_code == 200

    # - persona que pasó a cuenta (y defensa en profundidad: sesión abierta cuyo participante ya tiene usuario_id)
    dani = crear_usuario_con_banco(sdb, "Dani")["usuario"]
    cli_paso = cliente_invitado()
    assert entrar_invitado(cli_paso, tok_carga, nombre="PasoCuenta").status_code == 200
    tok_ses_paso = cookie_grupo_de(cli_paso, gid_viaje)
    usar_usuario(monkeypatch, dani)
    assert cli_paso.post(
        f"/division/invitado/grupos/{gid_viaje}/pasar-a-mi-cuenta", json={}
    ).status_code == 200
    usar_usuario(monkeypatch, esc["ana"])
    from app.services.division.invitado_acceso import hash_token_sesion
    tok_ses_con_uid = "sesion_abierta_con_usuario_id_en_participante"
    sdb.add(
        SesionInvitadoDivision(
            grupo_id=UUID(gid_viaje),
            invitacion_id=UUID(lid_carga),
            participante_id=UUID(pids["Beto"]),
            token_hmac=hash_token_sesion(tok_ses_con_uid),
            rol="carga",
            vence_en=datetime.now(timezone.utc) + timedelta(days=10),
        )
    )
    sdb.commit()

    # - grupo borrado
    g_borr = crear_grupo_base(api, nombre="Borrado", personas=[{"nombre": "Borr"}])
    gid_borr = g_borr["id"]
    _lid_b, tok_b = crear_link(api, gid_borr, rol="mira")
    cli_borr = cliente_invitado()
    assert entrar_invitado(cli_borr, tok_b).status_code == 200
    tok_ses_borr = cookie_grupo_de(cli_borr, gid_borr)
    assert api.delete(f"/division/grupos/{gid_borr}?version=1").status_code == 204

    casos = _casos_invitado_con_grupo(pids["Caro"], cena["id"], pase["id"])
    rutas_con_grupo = [r for r in rutas_invitado() if "{grupo_id}" in r[1]]
    assert set(rutas_con_grupo) == set(casos), (
        f"Rutas faltantes en tabla IA1: {set(rutas_con_grupo) - set(casos)}"
    )

    # Quitar override de get_current_user para probar sesión real de Ana sin cookie y sin sesión.
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    nombre_ck_viaje = nombre_cookie_grupo(UUID(gid_viaje))
    nombre_ck_casa = nombre_cookie_grupo(UUID(gid_casa))
    nombre_ck_borr = nombre_cookie_grupo(UUID(gid_borr))

    escenarios = [
        ("sin_cookie", gid_viaje, {}, None),
        ("cookie_inventada", gid_viaje, {nombre_ck_viaje: "tok_inventado_no_existe"}, None),
        ("cookie_casa_en_viaje", gid_viaje, {nombre_ck_casa: cookie_casa}, None),
        ("cookie_casa_renombrada", gid_viaje, {nombre_ck_viaje: cookie_casa}, None),
        ("sesion_vencida", gid_viaje, {nombre_ck_viaje: tok_ses_venc}, None),
        ("sesion_cerrada", gid_viaje, {nombre_ck_viaje: tok_ses_cerr}, None),
        ("link_apagado", gid_viaje, {nombre_ck_viaje: tok_ses_apag}, None),
        ("persona_sacada", gid_viaje, {nombre_ck_viaje: tok_ses_sac}, None),
        ("persona_liberada", gid_viaje, {nombre_ck_viaje: tok_ses_lib}, None),
        ("paso_a_cuenta", gid_viaje, {nombre_ck_viaje: tok_ses_paso}, None),
        ("sesion_abierta_con_uid", gid_viaje, {nombre_ck_viaje: tok_ses_con_uid}, None),
        ("grupo_borrado", gid_borr, {nombre_ck_borr: tok_ses_borr}, None),
        ("sesion_ana_sin_cookie", gid_viaje, {}, headers_bearer(esc["ana"])),
    ]

    antes = filas_por_tabla(sdb)
    base_bytes = None
    for etiqueta, gid_obj, cookies, hdrs in escenarios:
        reiniciar_limiter(monkeypatch)
        cli = cliente_invitado()
        for k, v in cookies.items():
            cli.cookies.set(k, v)
        for (metodo, _path), (url_tpl, cuerpo, _clase) in casos.items():
            url = url_tpl.format(gid=gid_obj)
            r = _pedir(cli, metodo, url, cuerpo, headers=hdrs)
            assert r.status_code == 404, (etiqueta, metodo, url, r.status_code, r.text)
            assert mensaje_error(r) == errores.LINK_NO_SIRVE
            afirmar_cabeceras_invitado(r)
            if base_bytes is None:
                base_bytes = r.content
            else:
                assert r.content == base_bytes, (etiqueta, metodo, url, r.content)
    assert filas_por_tabla(sdb) == antes

    # Extra: un link vencido o apagado con cerrar_entradas=False NO cierra sesiones ya abiertas.
    usar_usuario(monkeypatch, esc["ana"])
    reiniciar_limiter(monkeypatch)
    lid_ok, tok_ok = crear_link(api, gid_viaje, rol="mira")
    cli_ok = cliente_invitado()
    assert entrar_invitado(cli_ok, tok_ok).status_code == 200
    sdb.get(InvitacionDivision, UUID(lid_ok)).vence_en = datetime.now(timezone.utc) - timedelta(days=1)
    sdb.commit()
    assert cli_ok.get(f"/division/invitado/grupos/{gid_viaje}").status_code == 200

    lid_off, tok_off = crear_link(api, gid_viaje, rol="mira")
    cli_off = cliente_invitado()
    assert entrar_invitado(cli_off, tok_off).status_code == 200
    assert api.request(
        "DELETE", f"/division/grupos/{gid_viaje}/links/{lid_off}", json={"cerrar_entradas": False}
    ).status_code == 200
    assert cli_off.get(f"/division/invitado/grupos/{gid_viaje}").status_code == 200

    # Extra: si el pedido trae sesión de Ana Y cookie de Caro, usa Caro (ignora sesión de Ana).
    cli_caro = cliente_invitado()
    assert entrar_invitado(cli_caro, tok_carga, participante_id=pids["Caro"]).status_code == 200
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    r_mix = cli_caro.get(
        f"/division/invitado/grupos/{gid_viaje}", headers=headers_bearer(esc["ana"])
    )
    assert r_mix.status_code == 200
    assert r_mix.json()["mi_participante_id"] == pids["Caro"]
    assert r_mix.json()["mi_rol"] == "carga"


def test_ia2_link_de_mirar_y_rol_mas_cerrado(sdb, monkeypatch):
    """IA2: con link de mirar lecturas 200 (yo=None -> mi_participante_id/mi_parte null); escrituras 403 SOLO_MIRA."""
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
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    ).json()

    _lid, tok_mira = crear_link(api, gid, rol="mira")
    cli_m = cliente_invitado()
    r_ent = entrar_invitado(cli_m, tok_mira)
    assert r_ent.status_code == 200, r_ent.text
    det = r_ent.json()
    assert det["mi_participante_id"] is None and det["mi_rol"] == "mira"

    casos = _casos_invitado_con_grupo(pids["Caro"], cena["id"], pase["id"])
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)

    # Todas las lecturas -> 200 y sin mi_parte / mi_participante_id.
    for (metodo, _path), (url_tpl, cuerpo, clase) in casos.items():
        if clase == "ver":
            r = _pedir(cli_m, metodo, url_tpl.format(gid=gid), cuerpo)
            assert r.status_code == 200, (metodo, url_tpl, r.text)
    gastos_m = cli_m.get(f"/division/invitado/grupos/{gid}/gastos").json()
    assert gastos_m["gastos"][0]["mi_parte"] is None
    assert gastos_m["gastos"][0]["puedo_editar"] is False
    g_det_m = cli_m.get(f"/division/invitado/grupos/{gid}/gastos/{cena['id']}").json()
    assert g_det_m["mi_parte"] is None and g_det_m["puedo_editar"] is False
    pases_m = cli_m.get(f"/division/invitado/grupos/{gid}/pases").json()
    assert pases_m[0]["puedo_editar"] is False and pases_m[0]["puedo_confirmar"] is False

    # Cada escritura (incluye PATCH /yo y pasar-a-mi-cuenta) -> 403 SOLO_MIRA y 0 cambios.
    antes = filas_por_tabla(sdb)
    for (metodo, _path), (url_tpl, cuerpo, clase) in casos.items():
        if clase in ("escribir", "pasar"):
            r = _pedir(cli_m, metodo, url_tpl.format(gid=gid), cuerpo)
            assert (r.status_code, mensaje_error(r)) == (403, errores.SOLO_MIRA), (
                metodo, url_tpl, r.status_code, r.text
            )
    assert filas_por_tabla(sdb) == antes

    # Salir sí funciona con link de mirar, incluso en grupo archivado.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": 1}).status_code == 200
    assert cli_m.post(f"/division/invitado/grupos/{gid}/salir").status_code == 204
    assert cli_m.get(f"/division/invitado/grupos/{gid}").status_code == 404

    # Rol más cerrado: Caro entra con link de carga y el dueño la pasa a 'mira' -> escrituras SOLO_MIRA.
    assert api.post(f"/division/grupos/{gid}/reabrir", json={"version": 2}).status_code == 200
    _lid_c, tok_c = crear_link(api, gid, rol="carga")
    cli_c = cliente_invitado()
    assert entrar_invitado(cli_c, tok_c, participante_id=pids["Caro"]).status_code == 200
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(
        f"/division/grupos/{gid}/personas/{pids['Caro']}", json={"version": ver, "rol": "mira"}
    ).status_code == 200
    assert cli_c.get(f"/division/invitado/grupos/{gid}").json()["mi_rol"] == "mira"
    r_esc = cli_c.post(f"/division/invitado/grupos/{gid}/personas", json={"nombre": "NoPuede"})
    assert (r_esc.status_code, mensaje_error(r_esc)) == (403, errores.SOLO_MIRA)


def test_ia3_entidades_de_casa_pedidas_por_viaje_dan_su_404(sdb, monkeypatch):
    """IA3: gasto, pase o persona de Casa pedidos por Viaje -> su 404 en cada ruta que lleva uno."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid_v, pids_v = esc["api"], esc["gid"], esc["pids"]
    casa = crear_grupo_base(api, nombre="Casa", personas=[{"nombre": "Ema"}])
    gid_c = casa["id"]
    pids_c = ids_personas(casa)
    gasto_c = post_gasto(
        api, gid_c,
        {"descripcion": "Luz", "total": "1000", "pagadores": [{"participante_id": pids_c["Ana"]}]},
    ).json()["id"]
    pase_c = api.post(
        f"/division/grupos/{gid_c}/pases",
        json={"de_id": pids_c["Ema"], "a_id": pids_c["Ana"], "monto": "200"},
    ).json()["id"]

    _lid, tok = crear_link(api, gid_v, rol="carga")
    cli = cliente_invitado()
    assert entrar_invitado(cli, tok, participante_id=pids_v["Caro"]).status_code == 200

    pruebas = [
        ("get", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}", None, errores.NO_EXISTE_GASTO),
        (
            "put", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}",
            {"version": 1, "descripcion": "X", "total": "100", "pagadores": [{"participante_id": pids_v["Caro"]}]},
            errores.NO_EXISTE_GASTO,
        ),
        ("delete", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}?version=1", None, errores.NO_EXISTE_GASTO),
        ("post", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}/restaurar", {"version": 1}, errores.NO_EXISTE_GASTO),
        ("post", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}/objetar", {"version": 1}, errores.NO_EXISTE_GASTO),
        (
            "post", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}/resolver",
            {"version": 1, "como": "queda"}, errores.NO_EXISTE_GASTO,
        ),
        (
            "post", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}/reintegro",
            {"version": 1, "monto": "10", "repartir": True}, errores.NO_EXISTE_GASTO,
        ),
        (
            "delete", f"/division/invitado/grupos/{gid_v}/gastos/{gasto_c}/reintegro?version=1",
            None, errores.NO_EXISTE_GASTO,
        ),
        ("delete", f"/division/invitado/grupos/{gid_v}/pases/{pase_c}", None, errores.NO_EXISTE_PASE),
        ("post", f"/division/invitado/grupos/{gid_v}/pases/{pase_c}/restaurar", None, errores.NO_EXISTE_PASE),
        ("post", f"/division/invitado/grupos/{gid_v}/pases/{pase_c}/confirmar", {}, errores.NO_EXISTE_PASE),
        ("post", f"/division/invitado/grupos/{gid_v}/pases/{pase_c}/rechazar", None, errores.NO_EXISTE_PASE),
        (
            "post", f"/division/invitado/grupos/{gid_v}/pases",
            {"de_id": pids_c["Ema"], "a_id": pids_v["Caro"], "monto": "100"},
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "post", f"/division/invitado/grupos/{gid_v}/perdones",
            {"de_id": pids_c["Ema"], "a_id": pids_v["Caro"]},
            errores.NO_EXISTE_PERSONA,
        ),
    ]
    for metodo, url, cuerpo, esperado in pruebas:
        r = _pedir(cli, metodo, url, cuerpo)
        assert (r.status_code, mensaje_error(r)) == (404, esperado), (metodo, url, r.text)

    # Una persona de Casa metida en cualquier lugar del cuerpo de un gasto de Viaje -> su error, 0 filas.
    propio = post_gasto(
        api, gid_v,
        {"descripcion": "Pan", "total": "300", "pagadores": [{"participante_id": pids_v["Ana"]}]},
    ).json()["id"]
    caro, ema = pids_v["Caro"], pids_c["Ema"]
    pagador = [{"participante_id": caro}]
    cuerpos = [
        {"pagadores": [{"participante_id": ema}]},
        {"pagadores": pagador, "partes": [{"participante_id": caro}, {"participante_id": ema}]},
        {
            "pagadores": pagador, "modo": "items",
            "consumos": [{"monto": "100", "consumen": [{"participante_id": ema}]}],
        },
        {
            "pagadores": pagador,
            "ajuste": {"tipo": "descuento", "monto": "10", "participante_id": ema},
        },
    ]
    antes = filas_por_tabla(sdb)
    url_gastos = f"/division/invitado/grupos/{gid_v}/gastos"
    for extra in cuerpos:
        cuerpo = {"descripcion": "X", "total": "100", **extra}
        for r in (
            cli.post(url_gastos, json=cuerpo),
            cli.put(f"{url_gastos}/{propio}", json={**cuerpo, "version": 1}),
        ):
            assert (r.status_code, mensaje_error(r)) == (404, errores.NO_EXISTE_PERSONA), (extra, r.text)
    r = cli.post(
        f"{url_gastos}/{propio}/reintegro",
        json={"version": 1, "monto": "10", "repartir": True, "participante_id": ema},
    )
    assert (r.status_code, mensaje_error(r)) == (404, errores.NO_EXISTE_PERSONA), r.text
    assert filas_por_tabla(sdb) == antes


def test_ia4_ninguna_ruta_con_cuenta_acepta_cookie_de_invitado(sdb, monkeypatch):
    """IA4: ninguna ruta de /division con cuenta acepta la cookie de invitado -> 401."""
    from tests.division.test_division_acceso import _rutas_division

    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid, rol="carga")

    cli = cliente_invitado()
    assert entrar_invitado(cli, tok, participante_id=pids["Caro"]).status_code == 200
    tok_ck = cookie_grupo_de(cli, gid)
    assert tok_ck

    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    ficticio = str(uuid4())
    for metodo, path in _rutas_division():
        url = (
            path.replace("{grupo_id}", gid)
            .replace("{persona_id}", ficticio)
            .replace("{gasto_id}", ficticio)
            .replace("{pase_id}", ficticio)
            .replace("{link_id}", ficticio)
            .replace("{transaccion_id}", ficticio)
        )
        r = cli.request(
            metodo,
            url,
            json={} if metodo in ("POST", "PUT", "PATCH") else None,
            headers={"Cookie": f"{nombre_cookie_grupo(UUID(gid))}={tok_ck}"},
        )
        assert r.status_code == 401, (metodo, path, r.status_code)


def test_ia5_tokens_sin_rastro_y_atributos_de_cookie_en_produccion(sdb, monkeypatch, caplog):
    """IA5: tokens fuera de DB, logs y cuerpo; cookie HttpOnly, SameSite=lax, path y Secure en prod."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    with caplog.at_level(logging.DEBUG):
        _lid, tok_link = crear_link(api, gid, rol="carga")
        cli = cliente_invitado()
        r = entrar_invitado(cli, tok_link, participante_id=pids["Caro"])
    assert r.status_code == 200, r.text
    set_cookie = r.headers.get("set-cookie", "")
    tok_ses = cookie_grupo_de(cli, gid)
    assert tok_ses and tok_ses != tok_link and len(tok_ses) >= 32

    # Atributos de la cookie en development.
    low = set_cookie.lower()
    assert f"{nombre_cookie_grupo(UUID(gid))}=" in set_cookie
    assert "httponly" in low
    assert "samesite=lax" in low
    assert "path=/division/invitado" in low
    assert "max-age=7776000" in low
    assert "; secure" not in low

    # En producción lleva Secure.
    cli_prod = cliente_invitado()
    _lid_m, tok_m = crear_link(api, gid, rol="mira")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(
        "app.services.turnstile_service.verificar_turnstile_token", lambda *_a, **_kw: True
    )
    r_prod = entrar_invitado(cli_prod, tok_m)
    assert r_prod.status_code == 200, r_prod.text
    assert "secure" in r_prod.headers.get("set-cookie", "").lower()
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")

    # HMAC de 64 hex en DB; ni token de sesión ni token del link aparecen en ninguna tabla, log ni cuerpo.
    ses = sdb.scalar(
        select(SesionInvitadoDivision).where(
            SesionInvitadoDivision.participante_id == UUID(pids["Caro"])
        )
    )
    assert ses is not None and re.fullmatch(r"[0-9a-f]{64}", ses.token_hmac)
    for secreto in (tok_link, tok_ses):
        assert secreto not in r.text
        assert secreto not in caplog.text
        for tabla in Base.metadata.sorted_tables:
            for fila in sdb.execute(select(tabla)).all():
                for valor in fila:
                    if valor is not None:
                        assert secreto not in str(valor), f"Secreto en {tabla.name}"


def test_ia6_cabeceras_en_200_404_422_429_y_otras_rutas_iguales(sdb, monkeypatch):
    """IA6: X-Robots-Tag, Referrer-Policy y Cache-Control en 200, 404, 422 y 429; otras rutas igual."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid, rol="carga")
    cli = cliente_invitado()

    # 200
    r200 = entrar_invitado(cli, tok, participante_id=pids["Caro"])
    assert r200.status_code == 200
    afirmar_cabeceras_invitado(r200)

    # 404
    r404 = cli.get(f"/division/invitado/grupos/{uuid4()}")
    assert r404.status_code == 404
    afirmar_cabeceras_invitado(r404)

    # 422
    r422 = cli.post("/division/invitado/link/ver", json={"campo_invalido": 1})
    assert r422.status_code == 422
    afirmar_cabeceras_invitado(r422)

    # 429 (superando 20/hour en /entrar)
    reiniciar_limiter(monkeypatch)
    r429 = None
    for _ in range(25):
        r429 = cli.post(
            "/division/invitado/entrar",
            json={"token": "invalido", "turnstile_token": TURNSTILE_OK},
        )
        if r429.status_code == 429:
            break
    assert r429 is not None and r429.status_code == 429
    afirmar_cabeceras_invitado(r429)

    # Las demás rutas quedan igual.
    r_otra = api.get(f"/division/grupos/{gid}")
    assert r_otra.status_code == 200
    assert r_otra.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert r_otra.headers.get("x-robots-tag") is None
    assert r_otra.headers.get("cache-control") is None


def test_sin_fugas_json_esquemas_propios_y_novedades_una_consulta(sdb, monkeypatch):
    """Recorre todas las respuestas de /division/invitado sin fugas; esquemas independientes; novedades=1 query extra."""
    # 1. Ningún esquema de salida de division_invitado hereda de division_grupos o division_compartir.
    clases_cuenta = tuple(
        cls
        for mod in (division_grupos, division_compartir)
        for _nom, cls in inspect.getmembers(mod, inspect.isclass)
        if issubclass(cls, BaseModel) and cls is not BaseModel
    )
    for nom, cls in inspect.getmembers(division_invitado, inspect.isclass):
        if issubclass(cls, BaseModel) and nom.endswith("Read"):
            assert not issubclass(cls, clases_cuenta), f"{nom} hereda de esquema con cuenta"

    # 2. Escenario con datos reales de cuentas, transacciones y reintegro propio de Ana.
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
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "1000", "repartir": False},
    ).status_code == 200
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "1000"},
    ).json()
    _lid, tok = crear_link(api, gid, rol="carga")

    cli = cliente_invitado()
    resps = [
        cli.post("/division/invitado/link/ver", json={"token": tok}),
        entrar_invitado(cli, tok, participante_id=pids["Caro"]),
    ]
    tok_ses = cookie_grupo_de(cli, gid)
    resps.extend([
        cli.get(f"/division/invitado/grupos/{gid}"),
        cli.get(f"/division/invitado/grupos/{gid}/novedades"),
        cli.get(f"/division/invitado/grupos/{gid}/gastos"),
        cli.get(f"/division/invitado/grupos/{gid}/gastos/{cena['id']}"),
        cli.get(f"/division/invitado/grupos/{gid}/pases"),
        cli.get(f"/division/invitado/grupos/{gid}/historial"),
        cli.post(
            f"/division/invitado/grupos/{gid}/gastos",
            json={"descripcion": "Hielo", "total": "600", "pagadores": [{"participante_id": pids["Caro"]}]},
        ),
        cli.patch(f"/division/invitado/grupos/{gid}/yo", json={"alias_cobro": "caro.alias"}),
    ])

    emails = list(sdb.scalars(select(Usuario.email)).all())
    ids_privados = [
        *sdb.scalars(select(Usuario.id)).all(),
        *sdb.scalars(select(Billetera.id)).all(),
        *sdb.scalars(select(Transaccion.id)).all(),
        *sdb.scalars(select(Deuda.id)).all(),
    ]
    for r in resps:
        assert r.status_code in (200, 201), r.text
        afirmar_cabeceras_invitado(r)
        afirmar_sin_fugas_json(
            r.json(),
            emails=emails,
            ids_prohibidos=ids_privados,
            tokens_prohibidos=[tok, tok_ses],
        )

    # 3. /novedades devuelve exactamente {ultimo_cambio, version} y hace 1 consulta a eventos_division.
    sdb.expire_all()
    sqls: list[str] = []

    def _oir(_con, _cur, sentencia, *_resto):
        sqls.append(sentencia)

    event.listen(sdb.get_bind(), "before_cursor_execute", _oir)
    r_nov = cli.get(f"/division/invitado/grupos/{gid}/novedades")
    event.remove(sdb.get_bind(), "before_cursor_execute", _oir)
    assert r_nov.status_code == 200
    assert set(r_nov.json()) == {"ultimo_cambio", "version"}
    consultas_eventos = [s for s in sqls if "eventos_division" in s.lower()]
    assert len(consultas_eventos) == 1 and "limit" in consultas_eventos[0].lower()
    # Solo acceso (sesión+grupo+participante) + 1 consulta de novedades.
    assert len(sqls) <= 3, sqls
    assert pase["id"]
