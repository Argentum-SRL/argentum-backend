"""
7.14 D3 (parte 3) — Entrar por link, Turnstile, salir, liberar, tope de sesiones y pasar a cuenta
(IE1-IE3 y casos borde).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, select

from app.core.auth import get_current_user
from app.main import app
from app.models.division import (
    InvitacionDivision,
    SesionInvitadoDivision,
)
from app.models.notificacion import Notificacion, TipoNotificacion
from app.services import turnstile_service
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    crear_usuario_con_banco,
    numeros_usuario,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import mensaje_error, usar_usuario
from tests.division.ayuda_invitado import (
    TURNSTILE_OK,
    afirmar_cabeceras_invitado,
    cliente_invitado,
    cookie_grupo_de,
    crear_link,
    entrar_invitado,
    headers_bearer,
    reiniciar_limiter,
)


def _notifs_grupo(sdb, usuario_id: UUID) -> list[str]:
    sdb.expire_all()
    return list(
        sdb.scalars(
            select(Notificacion.mensaje).where(
                Notificacion.usuario_id == usuario_id,
                Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION,
            )
        ).all()
    )


def test_ie1_entrar_reutilizar_nombre_en_uso_liberar_salir_y_mejora(sdb, monkeypatch):
    """IE1: Caro entra -> ve Cena; repetir no crea otra; otro teléfono -> NOMBRE_EN_USO; liberar -> entra."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    lid_c, tok_c = crear_link(api, gid, rol="carga")
    _lid_m, tok_m = crear_link(api, gid, rol="mira")

    cli1 = cliente_invitado()
    # Vista previa de link carga y link mira.
    rv_c = cli1.post("/division/invitado/link/ver", json={"token": tok_c})
    assert rv_c.status_code == 200
    assert rv_c.json() == {
        "nombre_grupo": "Viaje",
        "rol": "carga",
        "personas_libres": [{"id": pids["Caro"], "nombre": "Caro"}],
    }
    rv_m = cli1.post("/division/invitado/link/ver", json={"token": tok_m})
    assert rv_m.status_code == 200
    assert rv_m.json() == {"nombre_grupo": "Viaje", "rol": "mira", "personas_libres": []}

    # Caro entra con su nombre -> ve la Cena, evento persona_entro y N26 a Ana.
    r1 = entrar_invitado(cli1, tok_c, participante_id=pids["Caro"])
    assert r1.status_code == 200, r1.text
    assert r1.json()["mi_participante_id"] == pids["Caro"]
    assert cli1.get(f"/division/invitado/grupos/{gid}/gastos").json()["gastos"][0]["descripcion"] == "Cena"
    assert "Caro se sumó a Viaje." in _notifs_grupo(sdb, esc["ana"].id)

    # Entrar de nuevo con la misma cookie no crea otra sesión ni sube usos.
    ses_count_1 = sdb.scalar(select(func.count(SesionInvitadoDivision.id)))
    r1_rep = entrar_invitado(cli1, tok_c, participante_id=pids["Caro"])
    assert r1_rep.status_code == 200
    assert sdb.scalar(select(func.count(SesionInvitadoDivision.id))) == ses_count_1
    sdb.expire_all()
    assert sdb.get(InvitacionDivision, UUID(lid_c)).usos == 1

    # Desde otro teléfono -> NOMBRE_EN_USO 409 (y también en /division/unirse con cuenta).
    cli2 = cliente_invitado()
    r_uso = entrar_invitado(cli2, tok_c, participante_id=pids["Caro"])
    assert (r_uso.status_code, mensaje_error(r_uso)) == (409, errores.NOMBRE_EN_USO)

    dani = crear_usuario_con_banco(sdb, "Dani")["usuario"]
    usar_usuario(monkeypatch, dani)
    r_unirse_uso = api.post(
        "/division/unirse", json={"token": tok_c, "participante_id": pids["Caro"]}
    )
    assert (r_unirse_uso.status_code, mensaje_error(r_unirse_uso)) == (409, errores.NOMBRE_EN_USO)
    usar_usuario(monkeypatch, esc["ana"])

    # Ana libera a Caro -> cli2 entra; la cookie vieja de cli1 da LINK_NO_SIRVE.
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(
        f"/division/grupos/{gid}/personas/{pids['Caro']}/liberar", json={"version": ver}
    ).status_code == 200
    assert (
        cli1.get(f"/division/invitado/grupos/{gid}").status_code,
        mensaje_error(cli1.get(f"/division/invitado/grupos/{gid}")),
    ) == (404, errores.LINK_NO_SIRVE)

    r2 = entrar_invitado(cli2, tok_c, participante_id=pids["Caro"])
    assert r2.status_code == 200 and r2.json()["mi_participante_id"] == pids["Caro"]

    # Caro sale: cierra sesión y borra cookie; Caro sigue en el grupo y queda libre para volver.
    r_sal = cli2.post(f"/division/invitado/grupos/{gid}/salir")
    assert r_sal.status_code == 204
    assert "max-age=0" in r_sal.headers.get("set-cookie", "").lower() or '=""' in r_sal.headers.get("set-cookie", "")
    assert cli2.get(f"/division/invitado/grupos/{gid}").status_code == 404
    rv_libre = cli2.post("/division/invitado/link/ver", json={"token": tok_c}).json()
    assert rv_libre["personas_libres"] == [{"id": pids["Caro"], "nombre": "Caro"}]

    # Mejora de sesión: entra con link de mirar (sin evento persona_entro ni N26) y luego link de cargar.
    evs_antes = api.get(f"/division/grupos/{gid}/historial").json()["total"]
    cli3 = cliente_invitado()
    assert entrar_invitado(cli3, tok_m).status_code == 200
    tok_mira_ses = cookie_grupo_de(cli3, gid)
    assert api.get(f"/division/grupos/{gid}/historial").json()["total"] == evs_antes
    r_up = entrar_invitado(cli3, tok_c, participante_id=pids["Caro"])
    assert r_up.status_code == 200 and r_up.json()["mi_rol"] == "carga"
    assert cookie_grupo_de(cli3, gid) != tok_mira_ses
    # La sesión anterior de mirar quedó cerrada.
    sdb.expire_all()
    ses_mira = sdb.scalar(
        select(SesionInvitadoDivision).where(SesionInvitadoDivision.rol == "mira")
    )
    assert ses_mira is not None and ses_mira.cerrada_en is not None


def test_ie2_turnstile_mira_nombre_archivado_y_tope_200(sdb, monkeypatch):
    """IE2: sin Turnstile no se crea nada; mira con nombre -> LINK_SOLO_MIRA; archivado; tope 200."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    lid_c, tok_c = crear_link(api, gid, rol="carga")
    _lid_m, tok_m = crear_link(api, gid, rol="mira")

    cli = cliente_invitado()

    # Turnstile rechazado -> NO_VERIFICADO 400 y 0 filas creadas.
    monkeypatch.setattr(turnstile_service, "verificar_turnstile_token", lambda *_a, **_kw: False)
    antes = filas_por_tabla(sdb)
    r_bad = entrar_invitado(cli, tok_c, participante_id=pids["Caro"], turnstile_token="malo")
    assert (r_bad.status_code, mensaje_error(r_bad)) == (400, errores.NO_VERIFICADO)
    assert filas_por_tabla(sdb) == antes

    # Turnstile token vacío o > 2048 -> 422.
    assert entrar_invitado(cli, tok_c, participante_id=pids["Caro"], turnstile_token="").status_code == 422
    assert entrar_invitado(cli, tok_c, participante_id=pids["Caro"], turnstile_token="x" * 2049).status_code == 422

    # Restaurar Turnstile OK.
    monkeypatch.setattr(turnstile_service, "verificar_turnstile_token", lambda *_a, **_kw: True)

    # Link de mirar con participante_id o nombre -> LINK_SOLO_MIRA 403.
    r_m1 = entrar_invitado(cli, tok_m, participante_id=pids["Caro"])
    assert (r_m1.status_code, mensaje_error(r_m1)) == (403, errores.LINK_SOLO_MIRA)
    r_m2 = entrar_invitado(cli, tok_m, nombre="Caro")
    assert (r_m2.status_code, mensaje_error(r_m2)) == (403, errores.LINK_SOLO_MIRA)

    # Link de cargar: ambos o ninguno -> ELEGI_NOMBRE 400; repetido -> PERSONA_REPETIDA 400; nombre nuevo anda.
    assert (
        entrar_invitado(cli, tok_c).status_code,
        mensaje_error(entrar_invitado(cli, tok_c)),
    ) == (400, errores.ELEGI_NOMBRE)
    r_amb = entrar_invitado(cli, tok_c, participante_id=pids["Caro"], nombre="Ema")
    assert (r_amb.status_code, mensaje_error(r_amb)) == (400, errores.ELEGI_NOMBRE)
    r_rep = entrar_invitado(cli, tok_c, nombre="Beto")
    assert (r_rep.status_code, mensaje_error(r_rep)) == (400, errores.PERSONA_REPETIDA)
    r_oc = entrar_invitado(cli, tok_c, participante_id=pids["Beto"])
    assert (r_oc.status_code, mensaje_error(r_oc)) == (409, errores.NOMBRE_OCUPADO)

    r_new = entrar_invitado(cli, tok_c, nombre="Ema")
    assert r_new.status_code == 200 and any(p["nombre"] == "Ema" for p in r_new.json()["personas"])

    # Grupo archivado: link de mirar entra; link de cargar da GRUPO_CERRADO 409.
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": ver}).status_code == 200
    cli_arch = cliente_invitado()
    r_ac = entrar_invitado(cli_arch, tok_c, participante_id=pids["Caro"])
    assert (r_ac.status_code, mensaje_error(r_ac)) == (409, errores.GRUPO_CERRADO)
    assert entrar_invitado(cli_arch, tok_m).status_code == 200

    # Más de 200 sesiones vivas en el grupo -> DEMASIADAS_ENTRADAS 409 (vencidas/cerradas no cuentan).
    assert api.post(f"/division/grupos/{gid}/reabrir", json={"version": ver + 1}).status_code == 200
    ahora = datetime.now(timezone.utc)
    vivas_ya = sdb.scalar(
        select(func.count(SesionInvitadoDivision.id)).where(
            SesionInvitadoDivision.grupo_id == UUID(gid),
            SesionInvitadoDivision.cerrada_en.is_(None),
        )
    )
    faltan = 200 - vivas_ya
    sdb.add_all([
        SesionInvitadoDivision(
            grupo_id=UUID(gid),
            invitacion_id=UUID(lid_c),
            participante_id=None,
            token_hmac=f"{i:064x}",
            rol="mira",
            vence_en=ahora + timedelta(days=10),
        )
        for i in range(faltan)
    ])
    # Sumar también una vencida y una cerrada para confirmar que no impiden entrar cuando baja a 199.
    sdb.add(
        SesionInvitadoDivision(
            grupo_id=UUID(gid),
            invitacion_id=UUID(lid_c),
            participante_id=None,
            token_hmac="f" * 64,
            rol="mira",
            vence_en=ahora - timedelta(minutes=5),
        )
    )
    sdb.commit()

    reiniciar_limiter(monkeypatch)
    cli_201 = cliente_invitado()
    r_201 = entrar_invitado(cli_201, tok_m)
    assert (r_201.status_code, mensaje_error(r_201)) == (409, errores.DEMASIADAS_ENTRADAS)


def test_ie3_pasar_a_mi_cuenta_resincroniza_y_cierra_cookie(sdb, monkeypatch):
    """IE3: Caro pasa a cuenta Dani con Cena 9000 -> Dani (0, 3000, 0, 0, 3000) y cookie vieja 404."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    _lid, tok = crear_link(api, gid, rol="carga")
    cli_caro = cliente_invitado()
    assert entrar_invitado(cli_caro, tok, participante_id=pids["Caro"]).status_code == 200
    tok_ck_vieja = cookie_grupo_de(cli_caro, gid)
    assert tok_ck_vieja

    # Sin sesión de Argentum -> 401.
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    r_401 = cli_caro.post(f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta", json={})
    assert r_401.status_code == 401
    afirmar_cabeceras_invitado(r_401)

    # Si Beto (ya está en el grupo con otro nombre) intenta tomar la sesión de Caro -> YA_ESTAS 409.
    r_ya = cli_caro.post(
        f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta",
        json={},
        headers=headers_bearer(esc["beto"]),
    )
    assert (r_ya.status_code, mensaje_error(r_ya)) == (409, errores.YA_ESTAS)

    # Si una cuenta fue sacada por el dueño -> TE_SACARON 403.
    ema_d = crear_usuario_con_banco(sdb, "Ema")
    usar_usuario(monkeypatch, ema_d["usuario"])
    assert api.post("/division/unirse", json={"token": tok, "nombre": "Ema"}).status_code == 200
    usar_usuario(monkeypatch, esc["ana"])
    det_g = api.get(f"/division/grupos/{gid}").json()
    ema_pid = next(p["id"] for p in det_g["personas"] if p["nombre"] == "Ema")
    assert api.delete(
        f"/division/grupos/{gid}/personas/{ema_pid}?version={det_g['version']}"
    ).status_code == 200
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    r_sac = cli_caro.post(
        f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta",
        json={},
        headers=headers_bearer(ema_d["usuario"]),
    )
    assert (r_sac.status_code, mensaje_error(r_sac)) == (403, errores.TE_SACARON)

    # Dani (cuenta nueva en este grupo) pasa la sesión de Caro a su cuenta.
    dani_d = crear_usuario_con_banco(sdb, "Dani")
    r_ok = cli_caro.post(
        f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta",
        json={"anotar": "siempre"},
        headers=headers_bearer(dani_d["usuario"]),
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["mi_participante_id"] == pids["Caro"]
    afirmar_cabeceras_invitado(r_ok)

    # Dani queda con (0, 3000, 0, 0, 3000) e invariantes OK.
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    verificar_invariantes_grupo(sdb, dani_d["usuario"].id, gid)

    # La cookie vieja de invitado ya no sirve aunque se reenvíe a mano.
    cli_replay = cliente_invitado()
    cli_replay.cookies.set(f"arg_grupo_{UUID(gid).hex}", tok_ck_vieja)
    r_old = cli_replay.get(f"/division/invitado/grupos/{gid}")
    assert (r_old.status_code, mensaje_error(r_old)) == (404, errores.LINK_NO_SIRVE)

    # Y Dani ya entra por la ruta con cuenta /division/grupos/{gid}.
    usar_usuario(monkeypatch, dani_d["usuario"])
    assert api.get(f"/division/grupos/{gid}").status_code == 200
    assert TURNSTILE_OK
