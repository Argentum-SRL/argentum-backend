"""
7.14 D3 (parte 2) — Sumarse a un grupo con cuenta de Argentum mediante link (UN1-UN4 y bordes).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import (
    ANOTACION_FALTA_PAGO,
    AnotacionDivision,
    InvitacionDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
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
from tests.division.ayuda_grupos import mensaje_error, usar_usuario


def _crear_link(api, gid: str, rol: str = "carga", dias: int = 7) -> tuple[str, str]:
    r = api.post(f"/division/grupos/{gid}/links", json={"rol": rol, "dias": dias})
    assert r.status_code == 201, r.text
    return r.json()["id"], r.json()["url"].split("/g#", 1)[1]


def test_un1_entrar_como_caro_siempre_sincroniza_solo_a_dani(sdb, monkeypatch):
    """UN1: Cena 9000 paga Ana; Dani entra como Caro ('siempre') -> (0, 3000, 0, 0, 3000); Ana y Beto intactos."""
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
    ana_antes = numeros_usuario(sdb, esc["ana"].id, esc["banco"].id)
    beto_antes = numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)
    anots_antes = {
        a.participante_id: (a.id, a.transaccion_id, a.movimiento_deuda_id)
        for a in sdb.scalars(
            select(AnotacionDivision).where(AnotacionDivision.gasto_id == UUID(cena["id"]))
        ).all()
    }

    _lid, token = _crear_link(api, gid)
    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])

    # Vista previa: no muestra plata ni personas ya ocupadas.
    rv = api.post("/division/unirse/ver", json={"token": token})
    assert rv.status_code == 200, rv.text
    assert rv.json() == {
        "nombre_grupo": "Viaje",
        "rol": "carga",
        "ya_estoy": False,
        "grupo_id": None,
        "personas_libres": [{"id": pids["Caro"], "nombre": "Caro"}],
    }

    # Unirse como Caro con 'siempre'.
    ru = api.post(
        "/division/unirse",
        json={"token": token, "participante_id": pids["Caro"], "anotar": "siempre"},
    )
    assert ru.status_code == 200, ru.text
    det = ru.json()
    assert det["id"] == gid and det["mi_participante_id"] == pids["Caro"]
    assert det["mi_rol"] == "carga" and det["version"] == 2

    # Dani queda en (0, 3000, 0, 0, 3000).
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    # Ana y Beto sin cambios y con exactamente las mismas filas.
    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == ana_antes
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == beto_antes
    sdb.expire_all()
    for pid, tupla in anots_antes.items():
        a_desp = sdb.scalar(
            select(AnotacionDivision).where(
                AnotacionDivision.gasto_id == UUID(cena["id"]),
                AnotacionDivision.participante_id == pid,
            )
        )
        assert (a_desp.id, a_desp.transaccion_id, a_desp.movimiento_deuda_id) == tupla

    for u in (esc["ana"], esc["beto"], dani_d["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid)

    # Historial: texto exacto persona_entro.
    ev = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev["tipo"] == "persona_entro" and ev["texto"] == "Caro se sumó al grupo."
    assert problemas_texto_web(ev["texto"]) == []

    # Ver link ya adentro devuelve ya_estoy=True y grupo_id.
    rv2 = api.post("/division/unirse/ver", json={"token": token}).json()
    assert rv2["ya_estoy"] is True and rv2["grupo_id"] == gid and rv2["personas_libres"] == []


def test_un2_caro_pago_cena_tres_preferencias_anotar(sdb, monkeypatch):
    """UN2: Cena 9000 que pagó Caro; Dani entra como Caro con 'siempre', 'nunca' y 'preguntar'."""
    for pref, esperado_nums, esperado_pd, esperado_estado in (
        ("siempre", (CERO, CERO, CERO, D("6000.00"), CERO), 0, ANOTACION_FALTA_PAGO),
        ("nunca", (CERO, CERO, CERO, CERO, CERO), 0, None),
        ("preguntar", (CERO, CERO, CERO, D("6000.00"), CERO), 1, "por_decidir"),
    ):
        esc = armar_escenario_compartido(sdb, monkeypatch)
        api, gid, pids = esc["api"], esc["gid"], esc["pids"]
        cena = post_gasto(
            api, gid,
            {
                "descripcion": "Cena", "total": "9000",
                "pagadores": [{"participante_id": pids["Caro"]}],
            },
        ).json()
        _lid, token = _crear_link(api, gid)
        dani_d = crear_usuario_con_banco(sdb, "Dani")
        usar_usuario(monkeypatch, dani_d["usuario"])

        r = api.post(
            "/division/unirse",
            json={"token": token, "participante_id": pids["Caro"], "anotar": pref},
        )
        assert r.status_code == 200, (pref, r.text)
        assert r.json()["por_decidir"] == esperado_pd
        assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == esperado_nums
        det_g = api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()
        if esperado_estado is None:
            assert det_g["mi_anotacion"] is None
        else:
            assert det_g["mi_anotacion"]["estado"] == esperado_estado
        verificar_invariantes_grupo(sdb, dani_d["usuario"].id, gid)


def test_un3_entrar_con_nombre_nuevo_no_toca_gastos_viejos(sdb, monkeypatch):
    """UN3: Dani entra con nombre nuevo -> ningún gasto viejo ni saldo cambia."""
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
    monedas_antes = api.get(f"/division/grupos/{gid}").json()["monedas"]
    _lid, token = _crear_link(api, gid)

    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])
    r = api.post("/division/unirse", json={"token": token, "nombre": "Dani"})
    assert r.status_code == 200, r.text
    det = r.json()
    assert len(det["personas"]) == 4
    ars_antes = monedas_antes[0]
    ars_desp = det["monedas"][0]
    assert ars_desp["gastado"] == ars_antes["gastado"]
    assert ars_desp["pases"] == ars_antes["pases"]
    assert {s["nombre"]: s["saldo"] for s in ars_desp["saldos"]} == {
        "Ana": "6000.00", "Beto": "-3000.00", "Caro": "-3000.00", "Dani": "0.00"
    }
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (CERO,) * 5
    for u in (esc["ana"], esc["beto"], dani_d["usuario"]):
        verificar_invariantes_grupo(sdb, u.id, gid)


def test_un4_repetido_ocupado_mira_y_validaciones(sdb, monkeypatch):
    """UN4: dos veces -> 1 participante, usos 1; Beto ocupado -> 409; mira -> 403; ambos/ninguno -> 400."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    lid_c, tok_c = _crear_link(api, gid, rol="carga")
    _lid_m, tok_m = _crear_link(api, gid, rol="mira")

    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])

    # Link de mirar -> LINK_SOLO_MIRA 403.
    r_m = api.post("/division/unirse", json={"token": tok_m, "nombre": "Dani"})
    assert (r_m.status_code, mensaje_error(r_m)) == (403, errores.LINK_SOLO_MIRA)

    # Ambos o ninguno -> ELEGI_NOMBRE 400.
    r_ning = api.post("/division/unirse", json={"token": tok_c})
    assert (r_ning.status_code, mensaje_error(r_ning)) == (400, errores.ELEGI_NOMBRE)
    r_amb = api.post(
        "/division/unirse",
        json={"token": tok_c, "participante_id": pids["Caro"], "nombre": "Dani"},
    )
    assert (r_amb.status_code, mensaje_error(r_amb)) == (400, errores.ELEGI_NOMBRE)

    # Persona inventada -> NO_EXISTE_PERSONA 404.
    r_404 = api.post("/division/unirse", json={"token": tok_c, "participante_id": str(uuid4())})
    assert (r_404.status_code, mensaje_error(r_404)) == (404, errores.NO_EXISTE_PERSONA)

    # Beto ya tiene cuenta -> NOMBRE_OCUPADO 409.
    r_oc = api.post("/division/unirse", json={"token": tok_c, "participante_id": pids["Beto"]})
    assert (r_oc.status_code, mensaje_error(r_oc)) == (409, errores.NOMBRE_OCUPADO)

    # Caro con sesión de invitado viva -> NOMBRE_OCUPADO 409 y no sale en personas_libres.
    ses = SesionInvitadoDivision(
        grupo_id=UUID(gid),
        invitacion_id=UUID(lid_c),
        participante_id=UUID(pids["Caro"]),
        token_hmac="c" * 64,
        rol="carga",
        vence_en=datetime.now(timezone.utc) + timedelta(days=2),
    )
    sdb.add(ses)
    sdb.commit()
    assert api.post("/division/unirse/ver", json={"token": tok_c}).json()["personas_libres"] == []
    r_ses = api.post("/division/unirse", json={"token": tok_c, "participante_id": pids["Caro"]})
    assert (r_ses.status_code, mensaje_error(r_ses)) == (409, errores.NOMBRE_OCUPADO)

    # Nombre repetido con una activa -> PERSONA_REPETIDA 400.
    r_rep = api.post("/division/unirse", json={"token": tok_c, "nombre": "Beto"})
    assert (r_rep.status_code, mensaje_error(r_rep)) == (400, errores.PERSONA_REPETIDA)

    # Unirse bien y repetir -> un solo participante, usos 1.
    r1 = api.post("/division/unirse", json={"token": tok_c, "nombre": "Dani"})
    assert r1.status_code == 200
    ver_1 = r1.json()["version"]
    r2 = api.post("/division/unirse", json={"token": tok_c, "nombre": "OtroNombre"})
    assert r2.status_code == 200 and r2.json()["version"] == ver_1
    sdb.expire_all()
    assert sdb.get(InvitacionDivision, UUID(lid_c)).usos == 1
    assert (
        sdb.scalar(
            select(func.count(ParticipanteDivision.id)).where(
                ParticipanteDivision.grupo_id == UUID(gid),
                ParticipanteDivision.usuario_id == dani_d["usuario"].id,
            )
        )
        == 1
    )

    # Grupo archivado -> 200 para quien ya está; 429 al superar el límite de 10/min; y 409 para nuevo.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/archivar", json={"version": ver_1}).status_code == 200
    usar_usuario(monkeypatch, dani_d["usuario"])
    assert api.post("/division/unirse", json={"token": tok_c}).status_code == 200

    ema = crear_usuario_con_banco(sdb, "Ema")["usuario"]
    usar_usuario(monkeypatch, ema)
    # 11° intento en el minuto dispara el limiter 10/minute.
    assert api.post("/division/unirse", json={"token": tok_c, "nombre": "Ema"}).status_code == 429

    # Con contador limpio, un usuario nuevo en grupo archivado recibe GRUPO_CERRADO 409.
    from limits.storage import MemoryStorage
    from app.core.limiter import limiter

    mem = MemoryStorage()
    monkeypatch.setattr(limiter, "_storage", mem)
    monkeypatch.setattr(limiter._limiter, "storage", mem)
    r_arch = api.post("/division/unirse", json={"token": tok_c, "nombre": "Ema"})
    assert (r_arch.status_code, mensaje_error(r_arch)) == (409, errores.GRUPO_CERRADO)


def test_un5_link_de_cargar_no_saca_el_rol_de_mirar(sdb, monkeypatch):
    """UN5: con rol 'mira' puesto por el dueño, tomar el nombre o irse y volver no lo cambia."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    r = api.patch(
        f"/division/grupos/{gid}/personas/{pids['Caro']}", json={"version": ver, "rol": "mira"}
    )
    assert r.status_code == 200, r.text
    _lid, token = _crear_link(api, gid)

    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])
    r1 = api.post("/division/unirse", json={"token": token, "participante_id": pids["Caro"]})
    assert r1.status_code == 200 and r1.json()["mi_rol"] == "mira"
    assert api.post(f"/division/grupos/{gid}/salir").status_code == 204
    r2 = api.post("/division/unirse", json={"token": token})
    assert r2.status_code == 200 and r2.json()["mi_rol"] == "mira"
    assert r2.json()["mi_participante_id"] == pids["Caro"]


def test_un6_link_apagado_mientras_alguien_entra(sdb, monkeypatch):
    """UN6: si el link se apaga entre leerlo y bloquear el grupo, no entra nadie."""
    from sqlalchemy import update

    from app.services.division import unirse

    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    lid, token = _crear_link(api, gid)
    original = unirse.invitacion_por_token

    def _leer_y_apagar(db, tok):
        par = original(db, tok)
        db.execute(
            update(InvitacionDivision)
            .where(InvitacionDivision.id == UUID(lid))
            .values(revocada_en=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        return par

    monkeypatch.setattr(unirse, "invitacion_por_token", _leer_y_apagar)
    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])
    r = api.post("/division/unirse", json={"token": token, "nombre": "Dani"})
    assert (r.status_code, mensaje_error(r)) == (404, errores.LINK_NO_SIRVE)
