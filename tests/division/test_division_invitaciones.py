"""
7.14 D3 (parte 2) — Links de invitación a grupos compartidos (LI1-LI3 y borrado/apagado).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from uuid import UUID, uuid4

from sqlalchemy import select

from app.core.database import Base
from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import InvitacionDivision, SesionInvitadoDivision
from app.services.division import errores
from tests.division.ayuda_anotar import crear_usuario_con_banco
from tests.division.ayuda_grupos import (
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
    usar_usuario,
)


def _token_de_url(url: str) -> str:
    assert "/g#" in url
    return url.split("/g#", 1)[1]


def test_li1_creacion_hmac_sin_rastro_en_base_ni_logs(sdb, monkeypatch, caplog):
    """LI1: url sale una vez; DB tiene 64 hex; el token no aparece en ninguna tabla ni log; GET no lo trae."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]

    with caplog.at_level(logging.DEBUG):
        r = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    assert r.status_code == 201, r.text
    creado = r.json()
    token = _token_de_url(creado["url"])
    assert len(token) >= 32
    assert creado["rol"] == "carga"
    assert creado["vence_en"] is not None

    # La base guarda solo 64 hex en token_hmac y el token crudo no aparece en ninguna columna de ninguna tabla.
    inv = sdb.get(InvitacionDivision, UUID(creado["id"]))
    assert inv is not None
    assert re.fullmatch(r"[0-9a-f]{64}", inv.token_hmac)
    assert token not in inv.token_hmac

    for tabla in Base.metadata.sorted_tables:
        filas = sdb.execute(select(tabla)).all()
        for fila in filas:
            for valor in fila:
                if valor is not None:
                    assert token not in str(valor), f"Token encontrado en {tabla.name}"

    # Tampoco en los logs capturados.
    assert token not in caplog.text

    # GET no devuelve ni token ni url.
    r_get = api.get(f"/division/grupos/{gid}/links")
    assert r_get.status_code == 200
    links = r_get.json()
    assert len(links) == 1
    assert set(links[0]) == {"id", "rol", "vence_en", "usos", "fecha_creacion", "activo"}
    assert links[0]["activo"] is True
    assert links[0]["usos"] == 0
    assert token not in r_get.text

    # Historial: link_creado (carga y mira) y link_apagado.
    r_mira = api.post(f"/division/grupos/{gid}/links", json={"rol": "mira", "dias": 1})
    assert r_mira.status_code == 201
    r_del = api.delete(f"/division/grupos/{gid}/links/{creado['id']}")
    assert r_del.status_code == 200 and r_del.json()["activo"] is False
    # Repetir apagar no hace nada ni duplica evento.
    evs_antes = api.get(f"/division/grupos/{gid}/historial").json()["total"]
    assert api.delete(f"/division/grupos/{gid}/links/{creado['id']}").status_code == 200
    hist = api.get(f"/division/grupos/{gid}/historial").json()
    assert hist["total"] == evs_antes
    textos_ev = [e["texto"] for e in hist["eventos"]]
    assert "Ana creó un link para sumarse." in textos_ev
    assert "Ana creó un link para mirar." in textos_ev
    assert "Ana apagó un link." in textos_ev
    for t in textos_ev:
        assert problemas_texto_web(t) == []


def test_li2_vencido_apagado_inventado_cambiado_y_borrado_misma_respuesta(sdb, monkeypatch):
    """LI2: los 5 casos inválidos devuelven la misma respuesta byte por byte en ver y en unirse."""
    api, ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]

    # 1. Link vencido
    r_venc = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 1})
    tok_venc = _token_de_url(r_venc.json()["url"])
    inv_venc = sdb.get(InvitacionDivision, UUID(r_venc.json()["id"]))
    inv_venc.vence_en = datetime.now(timezone.utc) - timedelta(seconds=5)
    sdb.commit()

    # 2. Link apagado
    r_apag = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    tok_apag = _token_de_url(r_apag.json()["url"])
    assert api.delete(f"/division/grupos/{gid}/links/{r_apag.json()['id']}").status_code == 200

    # 3. Link válido cambiado en una letra
    r_ok = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    tok_ok = _token_de_url(r_ok.json()["url"])
    ch = "A" if tok_ok[0] != "A" else "B"
    tok_mut = ch + tok_ok[1:]

    # 4. Link inventado
    tok_inv = "token_inventado_que_no_existe_1234567890"

    # 5. Link de grupo borrado
    g_borr = crear_grupo_base(api, nombre="Borrado")
    r_gb = api.post(f"/division/grupos/{g_borr['id']}/links", json={"rol": "carga", "dias": 7})
    tok_borr = _token_de_url(r_gb.json()["url"])
    assert api.delete(f"/division/grupos/{g_borr['id']}?version=1").status_code == 204

    dani = crear_usuario_con_banco(sdb, "Dani")["usuario"]
    usar_usuario(monkeypatch, dani)

    tokens = [tok_venc, tok_apag, tok_mut, tok_inv, tok_borr]
    respuestas_ver = [api.post("/division/unirse/ver", json={"token": t}) for t in tokens]
    respuestas_unirse = [
        api.post("/division/unirse", json={"token": t, "nombre": "Dani"}) for t in tokens
    ]
    for r in respuestas_ver + respuestas_unirse:
        assert r.status_code == 404
        assert mensaje_error(r) == errores.LINK_NO_SIRVE
    base_bytes = respuestas_ver[0].content
    for r in respuestas_ver[1:] + respuestas_unirse:
        assert r.content == base_bytes

    # Volver a Ana: link inventado en DELETE da NO_EXISTE_LINK 404.
    usar_usuario(monkeypatch, ana)
    r_404 = api.delete(f"/division/grupos/{gid}/links/{uuid4()}")
    assert (r_404.status_code, mensaje_error(r_404)) == (404, errores.NO_EXISTE_LINK)


def test_li3_tope_diez_activos_archivado_y_cerrar_entradas(sdb, monkeypatch):
    """LI3: el link 11 da DEMASIADOS_LINKS; con uno vencido o apagado entra; archivado 409; cerrar_entradas."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    creados = []
    for _ in range(10):
        r = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
        assert r.status_code == 201, r.text
        creados.append(r.json())

    # El 11 frena.
    r_11 = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    assert (r_11.status_code, mensaje_error(r_11)) == (400, errores.DEMASIADOS_LINKS)

    # Si uno vence, entra otro.
    inv0 = sdb.get(InvitacionDivision, UUID(creados[0]["id"]))
    inv0.vence_en = datetime.now(timezone.utc) - timedelta(minutes=1)
    sdb.commit()
    r_11_ok = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 30})
    assert r_11_ok.status_code == 201

    # Otra vez 10 activos -> frena.
    assert api.post(f"/division/grupos/{gid}/links", json={"rol": "mira", "dias": 90}).status_code == 400

    # Sesiones de invitado de los links 1 y 2: uno se apaga con cerrar_entradas=False y otro con True.
    s1 = SesionInvitadoDivision(
        grupo_id=UUID(gid),
        invitacion_id=UUID(creados[1]["id"]),
        participante_id=UUID(pids["Beto"]),
        token_hmac="a" * 64,
        rol="carga",
        vence_en=datetime.now(timezone.utc) + timedelta(days=7),
    )
    s2 = SesionInvitadoDivision(
        grupo_id=UUID(gid),
        invitacion_id=UUID(creados[2]["id"]),
        participante_id=UUID(pids["Caro"]),
        token_hmac="b" * 64,
        rol="carga",
        vence_en=datetime.now(timezone.utc) + timedelta(days=7),
    )
    sdb.add_all([s1, s2])
    sdb.commit()

    # Apagar link 1 con cerrar_entradas=False deja la sesión abierta y permite crear otro link.
    r_off1 = api.request(
        "DELETE",
        f"/division/grupos/{gid}/links/{creados[1]['id']}",
        json={"cerrar_entradas": False},
    )
    assert r_off1.status_code == 200
    sdb.expire_all()
    assert sdb.get(SesionInvitadoDivision, s1.id).cerrada_en is None
    assert api.post(f"/division/grupos/{gid}/links", json={"rol": "mira", "dias": 7}).status_code == 201

    # Apagar link 2 con cerrar_entradas=True (default) cierra la sesión.
    r_off2 = api.delete(f"/division/grupos/{gid}/links/{creados[2]['id']}")
    assert r_off2.status_code == 200
    sdb.expire_all()
    assert sdb.get(SesionInvitadoDivision, s2.id).cerrada_en is not None

    # Grupo archivado no permite crear links.
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": 1}).status_code == 200
    r_arch = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    assert (r_arch.status_code, mensaje_error(r_arch)) == (409, errores.GRUPO_CERRADO)
