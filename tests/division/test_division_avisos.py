"""
7.14 D3 (parte 2) — Avisos de la campanita N21-N30 (AV1-AV3), recorte <=90, reglas web,
eventos de actualización en tiempo real y tolerancia a fallos.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.evento_actualizacion import EventoActualizacion
from app.models.notificacion import Notificacion, TipoNotificacion
from app.services.division import avisos
from app.services.notificacion_service import obtener_configuracion
from app.services.textos_avisos_web import (
    texto_division_falta_pago,
    texto_division_gasto_en_duda,
    texto_division_gasto_pendiente,
    texto_division_grupo_borrado,
    texto_division_grupo_pasado,
    texto_division_novedades,
    texto_division_pase_avisado,
    texto_division_pase_rechazado,
    texto_division_persona_entro,
    texto_division_persona_sacada,
)
from tests.division.ayuda_anotar import (
    armar_escenario_compartido,
    crear_usuario_con_banco,
    post_gasto,
)
from tests.division.ayuda_grupos import usar_usuario


def _notifs(sdb, usuario_id: UUID) -> list[Notificacion]:
    sdb.expire_all()
    return list(
        sdb.scalars(
            select(Notificacion)
            .where(
                Notificacion.usuario_id == usuario_id,
                Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION,
            )
            .order_by(Notificacion.created_at.asc(), Notificacion.id.asc())
        ).all()
    )


def _limpiar_notifs(sdb) -> None:
    for n in sdb.scalars(select(Notificacion)).all():
        sdb.delete(n)
    for ev in sdb.scalars(select(EventoActualizacion)).all():
        sdb.delete(ev)
    sdb.commit()


def _unir_caro(api, sdb, monkeypatch, gid: str, caro_pid: str):
    link = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7}).json()
    tok = link["url"].split("/g#", 1)[1]
    caro_d = crear_usuario_con_banco(sdb, "Caro")
    usar_usuario(monkeypatch, caro_d["usuario"])
    assert api.post(
        "/division/unirse", json={"token": tok, "participante_id": caro_pid}
    ).status_code == 200
    return caro_d


def test_textos_n21_a_n30_exactos_reglas_y_recorte_90():
    """Todos los textos N21-N30 exactos, pasan problemas_texto_web y recortan gasto luego grupo <=90."""
    textos = [
        (texto_division_falta_pago("Cena", "Viaje"), "Cambió Cena en Viaje. Elegí de nuevo con qué pagaste."),
        (texto_division_pase_avisado("Beto", 3000, "ARS", "Viaje"), "Beto anotó que te pasó $3.000 en Viaje. ¿Te llegó?"),
        (texto_division_pase_rechazado("Ana", 3000, "ARS", "Viaje"), "Ana dijo que no le llegó tu pase de $3.000 en Viaje."),
        (texto_division_gasto_en_duda("Beto", "Cena", "Viaje"), "Beto dijo que Cena no fue así en Viaje."),
        (texto_division_gasto_pendiente("Beto", "Nafta", "Viaje"), "Beto cargó Nafta en Viaje. Falta que lo apruebes."),
        (texto_division_persona_entro("Dani", "Viaje"), "Dani se sumó a Viaje."),
        (texto_division_persona_sacada("Viaje"), "Ya no estás en Viaje. Lo que tenías anotado en tus cuentas queda igual."),
        (texto_division_novedades("Viaje", 1), "Hay 1 novedad en Viaje."),
        (texto_division_novedades("Viaje", 5), "Hay 5 novedades en Viaje."),
        (texto_division_grupo_pasado("Ana", "Viaje"), "Ana te pasó el grupo Viaje. Ahora lo manejás vos."),
        (texto_division_grupo_borrado("Ana", "Viaje"), "Ana borró Viaje. Lo que tenías anotado en tus cuentas queda igual."),
    ]
    for real, esperado in textos:
        assert real == esperado
        assert problemas_texto_web(real) == []

    # Recorte: primero el nombre del gasto, luego el del grupo; nunca pasa de 90.
    gasto_largo = "Cena con todos los amigos en la parrilla del centro histórico"
    t1 = texto_division_falta_pago(gasto_largo, "Viaje")
    assert len(t1) <= 90 and "Viaje" in t1 and "…" in t1 and problemas_texto_web(t1) == []
    grupo_largo = "Viaje de fin de año con toda la banda al sur argentino 2026"
    t2 = texto_division_falta_pago(gasto_largo, grupo_largo)
    assert len(t2) <= 90 and problemas_texto_web(t2) == []


def test_av1_y_av3_cada_aviso_n21_a_n30_destinatarios_preferencias_y_canales(sdb, monkeypatch):
    """AV1 y AV3: N21-N30 exactos, a quién llegan y a quién no (todos/mios/nunca), sin wpp ni email."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    ana, beto = esc["ana"], esc["beto"]

    # N26: Caro entra con cuenta -> Ana (dueña) recibe N26; Caro (actor) no; Beto recibe N28.
    caro_d = _unir_caro(api, sdb, monkeypatch, gid, pids["Caro"])
    caro = caro_d["usuario"]
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == ["Caro se sumó a Viaje."]
    assert _notifs(sdb, caro.id) == []
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == ["Hay 1 novedad en Viaje."]
    assert _notifs(sdb, ana.id)[0].deep_link == f"/grupos/{gid}"
    assert _notifs(sdb, ana.id)[0].entidad_tipo == "grupo_division"
    assert _notifs(sdb, ana.id)[0].entidad_id == UUID(gid)
    _limpiar_notifs(sdb)

    # N21: Ana carga Cena con dos medios; Beto cambia total -> Ana pasa a falta_pago y recibe N21.
    usar_usuario(monkeypatch, ana)
    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mis_pagos": [
                {"cuenta_id": str(esc["banco"].id), "monto": "6000"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "3000"},
            ],
        },
    ).json()
    _limpiar_notifs(sdb)
    usar_usuario(monkeypatch, beto)
    assert api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    ).status_code == 200
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == [
        "Cambió Cena en Viaje. Elegí de nuevo con qué pagaste."
    ]
    assert _notifs(sdb, beto.id) == []
    assert [n.mensaje for n in _notifs(sdb, caro.id)] == ["Hay 1 novedad en Viaje."]
    _limpiar_notifs(sdb)

    # N22 y N23: Beto avisa pase a Ana -> Ana recibe N22; Ana rechaza -> Beto recibe N23.
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "3000"},
    ).json()
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == [
        "Beto anotó que te pasó $3.000 en Viaje. ¿Te llegó?"
    ]
    assert _notifs(sdb, beto.id) == []
    _limpiar_notifs(sdb)

    usar_usuario(monkeypatch, ana)
    assert api.post(f"/division/grupos/{gid}/pases/{pase['id']}/rechazar").status_code == 200
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == [
        "Ana dijo que no le llegó tu pase de $3.000 en Viaje."
    ]
    assert _notifs(sdb, ana.id) == []
    _limpiar_notifs(sdb)

    # N24: Beto carga Nafta, Caro objeta -> Beto (cargó) y Ana (dueña) reciben N24; Caro no.
    usar_usuario(monkeypatch, beto)
    nafta = post_gasto(
        api, gid,
        {"descripcion": "Nafta", "total": "6000", "pagadores": [{"participante_id": pids["Beto"]}]},
    ).json()
    _limpiar_notifs(sdb)
    usar_usuario(monkeypatch, caro)
    assert api.post(
        f"/division/grupos/{gid}/gastos/{nafta['id']}/objetar", json={"version": 1}
    ).status_code == 200
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == [
        "Caro dijo que Nafta no fue así en Viaje."
    ]
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == [
        "Caro dijo que Nafta no fue así en Viaje."
    ]
    assert _notifs(sdb, caro.id) == []
    _limpiar_notifs(sdb)

    # N25: aprueba_dueno prendido; Beto carga Peaje -> Ana (dueña) recibe N25.
    usar_usuario(monkeypatch, ana)
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": ver, "aprueba_dueno": True}
    ).status_code == 200
    _limpiar_notifs(sdb)
    usar_usuario(monkeypatch, beto)
    post_gasto(
        api, gid,
        {"descripcion": "Peaje", "total": "1500", "pagadores": [{"participante_id": pids["Beto"]}]},
    )
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == [
        "Beto cargó Peaje en Viaje. Falta que lo apruebes."
    ]
    assert _notifs(sdb, beto.id) == []
    _limpiar_notifs(sdb)

    # N27: Ana saca a Caro -> Caro recibe N27 aunque quedó inactiva; luego inactiva no recibe más.
    usar_usuario(monkeypatch, ana)
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.delete(f"/division/grupos/{gid}/personas/{pids['Caro']}?version={ver}").status_code == 200
    assert [n.mensaje for n in _notifs(sdb, caro.id)] == [
        "Ya no estás en Viaje. Lo que tenías anotado en tus cuentas queda igual."
    ]
    _limpiar_notifs(sdb)
    # Nuevo gasto: Caro (inactiva) no recibe nada.
    post_gasto(
        api, gid,
        {"descripcion": "Agua", "total": "1000", "pagadores": [{"participante_id": pids["Ana"]}]},
    )
    assert _notifs(sdb, caro.id) == []
    _limpiar_notifs(sdb)

    # Con avisos='nunca', Beto no recibe avisos propios ni N28, pero sí eventos de actualización.
    usar_usuario(monkeypatch, beto)
    assert api.patch(f"/division/grupos/{gid}/yo", json={"avisos": "nunca"}).status_code == 200
    _limpiar_notifs(sdb)
    usar_usuario(monkeypatch, ana)
    post_gasto(
        api, gid,
        {"descripcion": "Café", "total": "2000", "pagadores": [{"participante_id": pids["Ana"]}]},
    )
    assert _notifs(sdb, beto.id) == []
    evs_rt = list(
        sdb.scalars(
            select(EventoActualizacion.entidad).where(EventoActualizacion.usuario_id == beto.id)
        ).all()
    )
    assert {"division", "transacciones", "billeteras"} <= set(evs_rt)

    # Volver avisos de Beto a 'mios' para probar N29 y N30 (son propios -> llegan en 'mios').
    usar_usuario(monkeypatch, beto)
    assert api.patch(f"/division/grupos/{gid}/yo", json={"avisos": "mios"}).status_code == 200
    _limpiar_notifs(sdb)

    # N29: Ana pasa el grupo a Beto -> Beto recibe N29.
    usar_usuario(monkeypatch, ana)
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(
        f"/division/grupos/{gid}/pasar", json={"persona_id": pids["Beto"], "version": ver}
    ).status_code == 200
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == [
        "Ana te pasó el grupo Viaje. Ahora lo manejás vos."
    ]
    _limpiar_notifs(sdb)

    # N30: Beto (nuevo dueño) borra el grupo -> Ana recibe N30; Caro (inactiva) no.
    usar_usuario(monkeypatch, beto)
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.delete(f"/division/grupos/{gid}?version={ver}&anotado=sacar").status_code == 204
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == [
        "Beto borró Viaje. Lo que tenías anotado en tus cuentas queda igual."
    ]
    assert _notifs(sdb, caro.id) == []

    # AV3: ningún aviso de división tiene canal_whatsapp ni canal_email.
    todas = sdb.scalars(
        select(Notificacion).where(Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION)
    ).all()
    assert todas
    for n in todas:
        assert n.canal_whatsapp is False and n.canal_email is False
        assert problemas_texto_web(n.mensaje) == []


def test_av2_novedades_agrupadas_leer_mios_y_fallo_aislado(sdb, monkeypatch):
    """AV2: 5 gastos que no me tocan -> 1 aviso 'Hay 5 novedades'; leer + 1 -> 'Hay 1 novedad'; 'mios' -> 0."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    ana, beto = esc["ana"], esc["beto"]

    # Cinco gastos solo entre Ana y Caro (no tocan a Beto).
    for i in range(5):
        post_gasto(
            api, gid,
            {
                "descripcion": f"Gasto {i}", "total": "2000",
                "pagadores": [{"participante_id": pids["Ana"]}],
                "partes": [
                    {"participante_id": pids["Ana"]},
                    {"participante_id": pids["Caro"]},
                ],
            },
        )
    ns = _notifs(sdb, beto.id)
    assert len(ns) == 1
    assert ns[0].mensaje == "Hay 5 novedades en Viaje."
    assert ns[0].datos_template["n"] == 5

    # Lo leo; uno más -> crea otro con "Hay 1 novedad".
    ns[0].leida = True
    sdb.commit()
    post_gasto(
        api, gid,
        {
            "descripcion": "Gasto 6", "total": "2000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    )
    ns2 = _notifs(sdb, beto.id)
    assert len(ns2) == 2
    assert ns2[-1].mensaje == "Hay 1 novedad en Viaje."
    assert ns2[-1].datos_template["n"] == 1

    # Con 'mios': un gasto que no toca a Beto -> ninguno; uno que sí lo toca -> "Hay 1 novedad".
    usar_usuario(monkeypatch, beto)
    assert api.patch(f"/division/grupos/{gid}/yo", json={"avisos": "mios"}).status_code == 200
    _limpiar_notifs(sdb)

    usar_usuario(monkeypatch, ana)
    post_gasto(
        api, gid,
        {
            "descripcion": "Ajeno", "total": "2000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    )
    assert _notifs(sdb, beto.id) == []

    post_gasto(
        api, gid,
        {
            "descripcion": "Mio", "total": "3000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == ["Hay 1 novedad en Viaje."]

    # Un aviso que falla nunca frena la acción de otro.
    def _boom(*_a, **_kw):
        raise RuntimeError("Fallo simulado en aviso")

    monkeypatch.setattr(avisos, "_avisar_interno", _boom)
    r_ok = post_gasto(
        api, gid,
        {"descripcion": "Sigue andando", "total": "1000", "pagadores": [{"participante_id": pids["Ana"]}]},
    )
    assert r_ok.status_code == 201


def test_av4_interruptor_general_apaga_todos_los_grupos_menos_el_tiempo_real(sdb, monkeypatch):
    """AV4: grupos_activo apagado: Ana no recibe N26 ni N28, sí los eventos; Beto recibe igual."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    ana, beto = esc["ana"], esc["beto"]
    cfg = obtener_configuracion(sdb, ana.id)
    assert cfg.grupos_activo is True
    cfg.grupos_activo = False
    sdb.commit()

    _unir_caro(api, sdb, monkeypatch, gid, pids["Caro"])
    assert _notifs(sdb, ana.id) == []
    assert [n.mensaje for n in _notifs(sdb, beto.id)] == ["Hay 1 novedad en Viaje."]

    usar_usuario(monkeypatch, beto)
    assert post_gasto(
        api, gid,
        {"descripcion": "Agua", "total": "900", "pagadores": [{"participante_id": pids["Beto"]}]},
    ).status_code == 201
    assert _notifs(sdb, ana.id) == []
    evs = sdb.scalars(
        select(EventoActualizacion.entidad).where(EventoActualizacion.usuario_id == ana.id)
    ).all()
    assert {"division", "transacciones", "billeteras"} <= set(evs)

    # Al prenderlo de nuevo, vuelven los avisos.
    obtener_configuracion(sdb, ana.id).grupos_activo = True
    sdb.commit()
    post_gasto(
        api, gid,
        {"descripcion": "Pan", "total": "600", "pagadores": [{"participante_id": pids["Beto"]}]},
    )
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == ["Hay 1 novedad en Viaje."]

    # Apagado con un aviso sin leer: ese aviso queda como estaba, no sigue contando.
    obtener_configuracion(sdb, ana.id).grupos_activo = False
    sdb.commit()
    post_gasto(
        api, gid,
        {"descripcion": "Sal", "total": "300", "pagadores": [{"participante_id": pids["Beto"]}]},
    )
    assert [n.mensaje for n in _notifs(sdb, ana.id)] == ["Hay 1 novedad en Viaje."]
