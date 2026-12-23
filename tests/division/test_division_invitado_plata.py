"""
7.14 D3 (parte 3) — Operaciones con plata, idempotencia, purga, campos prohibidos, opciones del
grupo y avisos para invitados sin cuenta (IP1-IP7).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app import main as app_main
from app.models.division import (
    ANOTACION_FALTA_PAGO,
    AnotacionDivision,
    ClaveInvitadoDivision,
    GastoDivision,
)
from app.models.notificacion import Notificacion, TipoNotificacion
from app.services.division import errores
from app.services.division.invitado_claves import (
    TEXTO_CLAVE_CONFLICTO,
    TEXTO_CLAVE_INVALIDA,
    purgar_claves_invitado,
)
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    numeros_usuario,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import mensaje_error, usar_usuario
from tests.division.ayuda_invitado import (
    cliente_invitado,
    crear_link,
    entrar_invitado,
)


def _entrar_caro(esc):
    _lid, tok = crear_link(esc["api"], esc["gid"], rol="carga")
    cli = cliente_invitado()
    r = entrar_invitado(cli, tok, participante_id=esc["pids"]["Caro"])
    assert r.status_code == 200, r.text
    return cli, tok


def _nums_ab(sdb, esc):
    return (
        numeros_usuario(sdb, esc["ana"].id, esc["banco"].id),
        numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id),
    )


def _notifs(sdb, usuario_id: UUID) -> list[str]:
    sdb.expire_all()
    return list(
        sdb.scalars(
            select(Notificacion.mensaje).where(
                Notificacion.usuario_id == usuario_id,
                Notificacion.tipo == TipoNotificacion.GRUPO_DIVISION,
            )
        ).all()
    )


def test_ip1_caro_carga_nafta_impacta_ana_y_beto(sdb, monkeypatch):
    """IP1: Caro carga Nafta 6000 entre los tres pagada por ella -> Ana y Beto (0, 2000, 0, 0, 2000)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    gid, pids = esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    r = cli.post(
        f"/division/invitado/grupos/{gid}/gastos",
        json={
            "descripcion": "Nafta",
            "total": "6000",
            "pagadores": [{"participante_id": pids["Caro"]}],
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["mi_parte"] == "2000.00"
    assert _nums_ab(sdb, esc) == (
        (CERO, D("2000.00"), CERO, CERO, D("2000.00")),
        (CERO, D("2000.00"), CERO, CERO, D("2000.00")),
    )
    verificar_ambos(sdb, esc)
    # Ana y Beto reciben aviso de novedad; nadie sin cuenta recibe notificaciones.
    assert any("novedad" in m for m in _notifs(sdb, esc["ana"].id))
    assert any("novedad" in m for m in _notifs(sdb, esc["beto"].id))


def test_ip2_caro_edita_cena_un_medio_y_dos_medios_tolerante(sdb, monkeypatch):
    """IP2: Cena 9000 Ana Banco -> Caro cambia a 12000 -> Ana (-12000, 4000, 0, 8000, 0); dos medios -> falta_pago y Caro 200."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    # Caso A: un solo medio (Banco).
    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()
    r_ed = cli.put(
        f"/division/invitado/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_ed.status_code == 200, r_ed.text
    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == (
        D("-12000.00"), D("4000.00"), CERO, D("8000.00"), CERO
    )
    verificar_ambos(sdb, esc)

    # Caso B: dos medios (Banco 6000 + Visa 3000) -> Ana pasa a falta_pago + N21, Caro recibe 200.
    g2 = post_gasto(
        api, gid,
        {
            "descripcion": "Asado", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mis_pagos": [
                {"cuenta_id": str(esc["banco"].id), "monto": "6000"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "3000"},
            ],
        },
    ).json()
    r_ed2 = cli.put(
        f"/division/invitado/grupos/{gid}/gastos/{g2['id']}",
        json={
            "version": 1, "descripcion": "Asado", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_ed2.status_code == 200, r_ed2.text
    sdb.expire_all()
    anot_ana = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == UUID(g2["id"]),
            AnotacionDivision.usuario_id == esc["ana"].id,
            AnotacionDivision.medio == 0,
        )
    )
    assert anot_ana is not None and anot_ana.estado == ANOTACION_FALTA_PAGO
    assert any("Elegí de nuevo con qué pagaste." in m for m in _notifs(sdb, esc["ana"].id))
    verificar_ambos(sdb, esc)


def test_ip3_pases_desde_y_hacia_caro_avisado_confirmar_rechazar(sdb, monkeypatch):
    """IP3: Caro -> Ana avisado y Ana confirma (PE1); Beto -> Caro avisado y Caro confirma/rechaza."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )

    # Caro carga que le pasó 3000 a Ana -> avisado; Ana recibe N22 y confirma con Banco.
    rp1 = cli.post(
        f"/division/invitado/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "3000"},
    )
    assert rp1.status_code == 201 and rp1.json()["estado"] == "avisado"
    assert any("Caro anotó que te pasó $3.000" in m for m in _notifs(sdb, esc["ana"].id))

    rc1 = api.post(
        f"/division/grupos/{gid}/pases/{rp1.json()['id']}/confirmar",
        json={"cuenta_id": str(esc["banco"].id)},
    )
    assert rc1.status_code == 200 and rc1.json()["estado"] == "confirmado"
    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == (
        D("-6000.00"), D("3000.00"), CERO, D("3000.00"), CERO
    )
    verificar_ambos(sdb, esc)

    # Beto carga que le pasó plata a Caro -> avisado porque Caro tiene acceso; Caro confirma.
    usar_usuario(monkeypatch, esc["beto"])
    rp2 = api.post(
        f"/division/grupos/{gid}/pases",
        json={
            "de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "1000",
            "cuenta_id": str(esc["banco_beto"].id),
        },
    )
    assert rp2.status_code == 201 and rp2.json()["estado"] == "avisado"
    p2_id = rp2.json()["id"]

    pases_caro = cli.get(f"/division/invitado/grupos/{gid}/pases").json()
    p2_visto = next(p for p in pases_caro if p["id"] == p2_id)
    assert p2_visto["puedo_confirmar"] is True

    rc2 = cli.post(f"/division/invitado/grupos/{gid}/pases/{p2_id}/confirmar")
    assert rc2.status_code == 200 and rc2.json()["estado"] == "confirmado"
    verificar_ambos(sdb, esc)

    # Caro también puede rechazar y volver a confirmar (y Beto recibe N23 al rechazar).
    rr2 = cli.post(f"/division/invitado/grupos/{gid}/pases/{p2_id}/rechazar")
    assert rr2.status_code == 200 and rr2.json()["estado"] == "rechazado"
    assert any("Caro dijo que no le llegó tu pase" in m for m in _notifs(sdb, esc["beto"].id))
    assert cli.post(f"/division/invitado/grupos/{gid}/pases/{p2_id}/confirmar", json={}).status_code == 200
    verificar_ambos(sdb, esc)


def test_ip4_y_ip5_objetar_resolver_y_aprueba_dueno(sdb, monkeypatch):
    """IP4: Caro objeta Cena -> 0, se arrepiente -> vuelve; IP5: aprueba_dueno -> pendiente hasta Ana."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    cena = post_gasto(
        api, gid,
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    ).json()
    nums_antes = _nums_ab(sdb, esc)

    # IP4: Caro objeta Cena -> fuera de cuentas de todos; Ana recibe N24.
    ro = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{cena['id']}/objetar",
        json={"version": 1, "motivo": "Era otro monto"},
    )
    assert ro.status_code == 200 and ro.json()["estado"] == "en_duda"
    assert _nums_ab(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    assert any("Caro dijo que Cena no fue así" in m for m in _notifs(sdb, esc["ana"].id))

    # Caro no puede resolver 'eliminar' (SOLO_DUENO), sí 'queda' (arrepentirse).
    r_elim = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "eliminar"},
    )
    assert (r_elim.status_code, mensaje_error(r_elim)) == (403, errores.SOLO_DUENO)

    r_ok = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "queda"},
    )
    assert r_ok.status_code == 200 and r_ok.json()["estado"] == "firme"
    assert _nums_ab(sdb, esc) == nums_antes
    verificar_ambos(sdb, esc)

    # IP5: aprueba_dueno -> Nafta de Caro nace pendiente y nadie cambia hasta que Ana aprueba.
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": ver, "aprueba_dueno": True}
    ).status_code == 200

    rn = cli.post(
        f"/division/invitado/grupos/{gid}/gastos",
        json={"descripcion": "Nafta", "total": "6000", "pagadores": [{"participante_id": pids["Caro"]}]},
    )
    assert rn.status_code == 201 and rn.json()["estado"] == "pendiente"
    assert _nums_ab(sdb, esc) == nums_antes
    assert any("Falta que lo apruebes." in m for m in _notifs(sdb, esc["ana"].id))

    assert api.post(
        f"/division/grupos/{gid}/gastos/{rn.json()['id']}/aprobar", json={"version": 1}
    ).status_code == 200
    assert _nums_ab(sdb, esc) == (
        (D("-9000.00"), D("5000.00"), CERO, D("4000.00"), CERO),
        (CERO, D("5000.00"), CERO, CERO, D("5000.00")),
    )
    verificar_ambos(sdb, esc)


def test_ip6_idempotencia_dos_sesiones_y_purga(sdb, monkeypatch):
    """IP6: misma clave dos veces -> 1 gasto y misma respuesta; otro cuerpo 422; otra sesión -> 2 gastos; purga >24h."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    gid, pids = esc["gid"], esc["pids"]
    cli1, tok = _entrar_caro(esc)

    # Clave mal formada -> 400 con el mismo texto que idempotencia_service.
    cuerpo = {"descripcion": "Hielo", "total": "3000", "pagadores": [{"participante_id": pids["Caro"]}]}
    r_bad = cli1.post(
        f"/division/invitado/grupos/{gid}/gastos",
        json=cuerpo,
        headers={"Idempotency-Key": "corta"},
    )
    assert (r_bad.status_code, mensaje_error(r_bad)) == (400, TEXTO_CLAVE_INVALIDA)

    # Misma clave dos veces -> un solo gasto y misma respuesta.
    hdr = {"Idempotency-Key": "clave-inv-0001"}
    r1 = cli1.post(f"/division/invitado/grupos/{gid}/gastos", json=cuerpo, headers=hdr)
    r2 = cli1.post(f"/division/invitado/grupos/{gid}/gastos", json=cuerpo, headers=hdr)
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    assert sdb.scalar(select(func.count(GastoDivision.id)).where(GastoDivision.grupo_id == UUID(gid))) == 1

    # Misma clave con otro cuerpo -> 422 con texto exacto de idempotencia_service.
    r_conf = cli1.post(
        f"/division/invitado/grupos/{gid}/gastos",
        json={**cuerpo, "total": "4000"},
        headers=hdr,
    )
    assert (r_conf.status_code, mensaje_error(r_conf)) == (422, TEXTO_CLAVE_CONFLICTO)

    # Misma clave en otra sesión (Ema) -> crea segundo gasto.
    cli2 = cliente_invitado()
    assert entrar_invitado(cli2, tok, nombre="Ema").status_code == 200
    r3 = cli2.post(f"/division/invitado/grupos/{gid}/gastos", json=cuerpo, headers=hdr)
    assert r3.status_code == 201 and r3.json()["id"] != r1.json()["id"]
    assert sdb.scalar(select(func.count(GastoDivision.id)).where(GastoDivision.grupo_id == UUID(gid))) == 2

    # Idempotencia en personas, pases y perdones también.
    rp_a = cli1.post(
        f"/division/invitado/grupos/{gid}/personas",
        json={"nombre": "Fede"},
        headers={"Idempotency-Key": "clave-pers-0001"},
    )
    rp_b = cli1.post(
        f"/division/invitado/grupos/{gid}/personas",
        json={"nombre": "Fede"},
        headers={"Idempotency-Key": "clave-pers-0001"},
    )
    assert rp_a.status_code == rp_b.status_code == 201 and rp_a.json() == rp_b.json()

    # purgar_claves_invitado borra las de más de 24 horas y deja las nuevas.
    claves = list(sdb.scalars(select(ClaveInvitadoDivision)).all())
    assert len(claves) >= 3
    vieja = claves[0]
    vieja_id = vieja.id
    vieja.fecha_creacion = datetime.now(timezone.utc) - timedelta(hours=25)
    sdb.commit()

    borradas = purgar_claves_invitado(sdb, commit=True)
    assert borradas == 1
    sdb.expire_all()
    assert sdb.get(ClaveInvitadoDivision, vieja_id) is None
    assert sdb.scalar(select(func.count(ClaveInvitadoDivision.id))) == len(claves) - 1

    # _job_limpiar_tokens en app/main.py llama a purgar_claves_invitado.
    llamado = []
    monkeypatch.setattr(app_main, "SessionLocal", lambda: sdb)
    monkeypatch.setattr(app_main, "intentar_tomar_lock_job", lambda *_a: True)
    monkeypatch.setattr(app_main, "liberar_lock_job", lambda *_a: None)
    monkeypatch.setattr(app_main, "limpiar_tokens_expirados", lambda *_a: 0)
    monkeypatch.setattr(
        app_main,
        "limpiar_codigos_y_rate_limits_expirados",
        lambda *_a: {"codigos_verificacion_eliminados": 0, "rate_limits_eliminados": 0},
    )
    monkeypatch.setattr(app_main, "purgar_conversaciones_wpp_antiguas", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_mensajes_whatsapp_procesados_antiguos", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_uso_ia_antiguo", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_salientes_antiguos", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_claves_idempotencia", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_eventos_actualizacion", lambda *_a: 0)
    monkeypatch.setattr(app_main, "purgar_acciones_admin", lambda *_a, **_kw: 0)
    monkeypatch.setattr(sdb, "close", lambda: None)
    monkeypatch.setattr(
        app_main.division_invitado,
        "purgar_claves_invitado",
        lambda db: llamado.append(db) or 0,
    )
    app_main._job_limpiar_tokens()
    assert len(llamado) == 1


def test_ip7_campos_prohibidos_en_cada_entrada_dan_422_y_no_escriben(sdb, monkeypatch):
    """IP7: cada campo prohibido en cada entrada de /division/invitado -> 422 y ninguna fila cambia."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    cena = post_gasto(
        api, gid,
        {"descripcion": "Cena", "total": "9000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "500"},
    ).json()

    uid = str(uuid4())
    gasto_base = {"descripcion": "X", "total": "100", "pagadores": [{"participante_id": pids["Caro"]}]}
    pase_base = {"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "100"}
    perdon_base = {"de_id": pids["Beto"], "a_id": pids["Caro"]}
    reint_base = {"version": 1, "monto": "100", "repartir": True}

    pruebas = [
        ("post", f"/division/invitado/grupos/{gid}/gastos", {**gasto_base, "mi_pago": {"cuenta_id": uid}}),
        ("post", f"/division/invitado/grupos/{gid}/gastos", {**gasto_base, "mis_pagos": [{"cuenta_id": uid, "monto": "100"}]}),
        ("post", f"/division/invitado/grupos/{gid}/gastos", {**gasto_base, "resto_sin_anotar": True}),
        ("post", f"/division/invitado/grupos/{gid}/gastos", {**gasto_base, "anotar": False}),
        ("put", f"/division/invitado/grupos/{gid}/gastos/{cena['id']}", {**gasto_base, "version": 1, "mi_pago": {"cuenta_id": uid}}),
        ("put", f"/division/invitado/grupos/{gid}/gastos/{cena['id']}", {**gasto_base, "version": 1, "mis_pagos": [{"cuenta_id": uid, "monto": "100"}]}),
        ("put", f"/division/invitado/grupos/{gid}/gastos/{cena['id']}", {**gasto_base, "version": 1, "resto_sin_anotar": True}),
        ("put", f"/division/invitado/grupos/{gid}/gastos/{cena['id']}", {**gasto_base, "version": 1, "anotar": True}),
        ("post", f"/division/invitado/grupos/{gid}/gastos/{cena['id']}/reintegro", {**reint_base, "transaccion_id": uid}),
        ("post", f"/division/invitado/grupos/{gid}/pases", {**pase_base, "cuenta_id": uid}),
        ("post", f"/division/invitado/grupos/{gid}/pases", {**pase_base, "transaccion_id": uid}),
        ("post", f"/division/invitado/grupos/{gid}/pases", {**pase_base, "parte_de_transaccion": True}),
        ("post", f"/division/invitado/grupos/{gid}/pases/{pase['id']}/confirmar", {"cuenta_id": uid}),
        ("post", f"/division/invitado/grupos/{gid}/pases/{pase['id']}/confirmar", {"transaccion_id": uid}),
        ("post", f"/division/invitado/grupos/{gid}/pases/{pase['id']}/confirmar", {"parte_de_transaccion": True}),
        ("post", f"/division/invitado/grupos/{gid}/perdones", {**perdon_base, "familiar": True}),
        ("patch", f"/division/invitado/grupos/{gid}/yo", {"avisos": "nunca"}),
    ]
    antes = filas_por_tabla(sdb)
    for metodo, url, cuerpo in pruebas:
        r = getattr(cli, metodo)(url, json=cuerpo)
        assert r.status_code == 422, (metodo, url, cuerpo, r.status_code, r.text)
    assert filas_por_tabla(sdb) == antes


def test_opciones_grupo_reintegro_en_nombre_de_otro_y_yo_como_invitado(sdb, monkeypatch):
    """editan='propios', resuelven='partes', EN_NOMBRE_DE_OTRO, reintegro repartido vs sin repartir y PATCH /yo."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cli, _tok = _entrar_caro(esc)

    # Caro carga su gasto de 9000 y Ana carga el suyo de 6000.
    g_caro = cli.post(
        f"/division/invitado/grupos/{gid}/gastos",
        json={"descripcion": "Hielo", "total": "9000", "pagadores": [{"participante_id": pids["Caro"]}]},
    ).json()
    g_ana = post_gasto(
        api, gid,
        {"descripcion": "Cena", "total": "6000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()

    # Reintegro sin repartir -> REINTEGRO_SIN_PAGO; repartido -> 200 y DELETE -> 200.
    r_sin = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}/reintegro",
        json={"version": 1, "monto": "900", "repartir": False},
    )
    assert (r_sin.status_code, mensaje_error(r_sin)) == (400, errores.REINTEGRO_SIN_PAGO)
    r_rep = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}/reintegro",
        json={"version": 1, "monto": "900", "repartir": True},
    )
    assert r_rep.status_code == 200 and r_rep.json()["reintegro"]["repartido"] is True
    assert cli.delete(
        f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}/reintegro?version=2"
    ).status_code == 200

    # EN_NOMBRE_DE_OTRO: Caro no puede perdonar ni repartir reintegro en nombre de Ana.
    r_eno1 = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{g_ana['id']}/reintegro",
        json={"version": 1, "monto": "600", "repartir": True, "participante_id": pids["Ana"]},
    )
    assert (r_eno1.status_code, mensaje_error(r_eno1)) == (403, errores.EN_NOMBRE_DE_OTRO)
    r_eno2 = cli.post(
        f"/division/invitado/grupos/{gid}/perdones",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    )
    assert (r_eno2.status_code, mensaje_error(r_eno2)) == (403, errores.EN_NOMBRE_DE_OTRO)

    # Caro sí puede perdonar lo suyo (a_id=Caro) y eliminar/restaurar su gasto.
    assert cli.post(
        f"/division/invitado/grupos/{gid}/perdones",
        json={"de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "500"},
    ).status_code == 201
    assert cli.delete(f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}?version=3").status_code == 200
    assert cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}/restaurar", json={"version": 4}
    ).status_code == 200

    # editan='propios' y resuelven='partes' valen igual para invitados.
    ver = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(
        f"/division/grupos/{gid}",
        json={"version": ver, "editan": "propios", "resuelven": "partes"},
    ).status_code == 200
    r_ed_aj = cli.delete(f"/division/invitado/grupos/{gid}/gastos/{g_ana['id']}?version=1")
    assert (r_ed_aj.status_code, mensaje_error(r_ed_aj)) == (403, errores.EDITA_QUIEN_CARGO)

    # Ana objeta el gasto de Caro y Caro (creadora con resuelven='partes') lo resuelve 'eliminar'.
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g_caro['id']}/objetar", json={"version": 5}
    ).status_code == 200
    r_res = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/{g_caro['id']}/resolver",
        json={"version": 6, "como": "eliminar"},
    )
    assert r_res.status_code == 200 and r_res.json()["eliminado_en"] is not None

    # PATCH /yo cambia nombre y alias_cobro.
    r_yo = cli.patch(
        f"/division/invitado/grupos/{gid}/yo",
        json={"nombre": "Carolina", "alias_cobro": "caro.mp"},
    )
    assert r_yo.status_code == 200 and r_yo.json()["mi_alias_cobro"] == "caro.mp"
    assert any(p["nombre"] == "Carolina" for p in r_yo.json()["personas"])
    verificar_ambos(sdb, esc)
