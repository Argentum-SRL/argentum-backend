"""
7.14 D3 (parte 1) — Confirmación, rechazo y mi-anotacion de pases (PE1-PE5) y control
"en nombre de otro" (NO1).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import (
    ANOTACION_SOLO_DEUDA,
    AnotacionDivision,
    InvitacionDivision,
    SesionInvitadoDivision,
)
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario_compartido,
    numeros_usuario,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario


def _nums(sdb, esc):
    return (
        numeros_usuario(sdb, esc["ana"].id, esc["banco"].id),
        numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id),
    )


def _cena_9000(esc) -> dict:
    r = post_gasto(
        esc["api"], esc["gid"],
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_pe1_y_pe2_avisado_confirmar_preserva_ids_rechazar_y_reconfirmar(sdb, monkeypatch):
    """PE1 y PE2: Beto avisa pase 3000 a Ana -> Ana confirma (ids de Beto iguales), rechaza y reconfirma."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)

    usar_usuario(monkeypatch, esc["beto"])
    rp = api.post(
        f"/division/grupos/{gid}/pases",
        json={
            "de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "3000",
            "cuenta_id": str(esc["banco_beto"].id),
        },
    )
    assert rp.status_code == 201, rp.text
    pase = rp.json()
    assert pase["estado"] == "avisado" and pase["puedo_confirmar"] is False
    assert pase["cargado_por_id"] == pids["Beto"] and pase["cargado_por"] == "Beto"
    assert _nums(sdb, esc) == (
        (D("-9000.00"), D("3000.00"), CERO, D("3000.00"), CERO),
        (D("-3000.00"), D("3000.00"), CERO, CERO, CERO),
    )
    anot_beto = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.pase_id == UUID(pase["id"]),
            AnotacionDivision.participante_id == UUID(pids["Beto"]),
        )
    )
    beto_ids_antes = (anot_beto.transaccion_id, anot_beto.movimiento_deuda_id)
    verificar_ambos(sdb, esc)

    # Ana ve puedo_confirmar=True y confirma con su Banco: filas de Beto no cambian de id.
    usar_usuario(monkeypatch, esc["ana"])
    lista_ana = api.get(f"/division/grupos/{gid}/pases").json()
    assert lista_ana[0]["puedo_confirmar"] is True

    rc = api.post(
        f"/division/grupos/{gid}/pases/{pase['id']}/confirmar",
        json={"cuenta_id": str(esc["banco"].id)},
    )
    assert rc.status_code == 200, rc.text
    assert rc.json()["estado"] == "confirmado" and rc.json()["puedo_confirmar"] is False
    assert _nums(sdb, esc) == (
        (D("-6000.00"), D("3000.00"), CERO, D("3000.00"), CERO),
        (D("-3000.00"), D("3000.00"), CERO, CERO, CERO),
    )
    sdb.expire_all()
    anot_beto2 = sdb.get(AnotacionDivision, anot_beto.id)
    assert (anot_beto2.transaccion_id, anot_beto2.movimiento_deuda_id) == beto_ids_antes
    verificar_ambos(sdb, esc)

    # PE2: Ana rechaza -> vuelve a saldos de Cena; Beto en (0, 3000, 0, 0, 3000).
    rr = api.post(f"/division/grupos/{gid}/pases/{pase['id']}/rechazar")
    assert rr.status_code == 200, rr.text
    assert rr.json()["estado"] == "rechazado" and rr.json()["mi_anotacion"] is None
    assert _nums(sdb, esc) == (
        (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO),
        (CERO, D("3000.00"), CERO, CERO, D("3000.00")),
    )
    # Rechazar otra vez no hace nada.
    assert api.post(f"/division/grupos/{gid}/pases/{pase['id']}/rechazar").status_code == 200
    verificar_ambos(sdb, esc)

    # Confirmar desde rechazado (sin pasar cuenta: conserva las de los dos) -> vuelve a PE1.
    rc2 = api.post(f"/division/grupos/{gid}/pases/{pase['id']}/confirmar", json={})
    assert rc2.status_code == 200 and rc2.json()["estado"] == "confirmado"
    assert _nums(sdb, esc) == (
        (D("-6000.00"), D("3000.00"), CERO, D("3000.00"), CERO),
        (D("-3000.00"), D("3000.00"), CERO, CERO, CERO),
    )
    verificar_ambos(sdb, esc)

    evs = {
        e["tipo"]: e["texto"]
        for e in api.get(f"/division/grupos/{gid}/historial").json()["eventos"]
    }
    assert evs["pase_confirmado"] == "Ana confirmó el pase de Beto a Ana."
    assert evs["pase_rechazado"] == "Ana dijo que no le llegó el pase de Beto."
    for k in ("pase_confirmado", "pase_rechazado"):
        assert problemas_texto_web(evs[k]) == []


def test_pe3_frenos_confirmar_rechazar_caro_eliminado_y_perdon(sdb, monkeypatch):
    """PE3: Beto confirma/rechaza el suyo -> PASE_LO_CONFIRMA; pase a Caro nace confirmado; eliminado 404; perdón 400."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)

    usar_usuario(monkeypatch, esc["beto"])
    pase = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "3000"},
    ).json()
    for ruta in ("confirmar", "rechazar"):
        r = api.post(f"/division/grupos/{gid}/pases/{pase['id']}/{ruta}")
        assert (r.status_code, mensaje_error(r)) == (403, errores.PASE_LO_CONFIRMA)

    # Pase a Caro (sin acceso) nace confirmado y el dueño también puede rechazar/confirmar.
    p_caro = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "500"},
    ).json()
    assert p_caro["estado"] == "confirmado"
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/pases/{p_caro['id']}/rechazar").status_code == 200
    assert api.post(f"/division/grupos/{gid}/pases/{p_caro['id']}/confirmar", json={}).status_code == 200

    # Pase eliminado -> NO_EXISTE_PASE 404 en las tres rutas.
    assert api.delete(f"/division/grupos/{gid}/pases/{pase['id']}").status_code == 200
    for metodo, suf, body in (
        ("post", "confirmar", {}),
        ("post", "rechazar", None),
        ("put", "mi-anotacion", {}),
    ):
        url = f"/division/grupos/{gid}/pases/{pase['id']}/{suf}"
        r = getattr(api, metodo)(url, json=body) if body is not None else getattr(api, metodo)(url)
        assert (r.status_code, mensaje_error(r)) == (404, errores.NO_EXISTE_PASE)

    # Perdón -> ES_PERDON 400 en las tres rutas.
    perdon = api.post(
        f"/division/grupos/{gid}/perdones",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "1000"},
    ).json()
    for metodo, suf, body in (
        ("post", "confirmar", {}),
        ("post", "rechazar", None),
        ("put", "mi-anotacion", {}),
    ):
        url = f"/division/grupos/{gid}/pases/{perdon['id']}/{suf}"
        r = getattr(api, metodo)(url, json=body) if body is not None else getattr(api, metodo)(url)
        assert (r.status_code, mensaje_error(r)) == (400, errores.ES_PERDON)
    verificar_ambos(sdb, esc)


def test_pe4_y_pe5_mi_anotacion_pase_y_restaurar_como_avisado(sdb, monkeypatch):
    """PE4 y PE5: Ana carga pase -> confirmado; Beto elige su Banco con mi-anotacion; restaurar vuelve avisado."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)

    rp = api.post(
        f"/division/grupos/{gid}/pases",
        json={
            "de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "3000",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    assert rp.status_code == 201 and rp.json()["estado"] == "confirmado"
    pase = rp.json()
    assert _nums(sdb, esc) == (
        (D("-6000.00"), D("3000.00"), CERO, D("3000.00"), CERO),
        (CERO, D("3000.00"), CERO, CERO, CERO),
    )
    anot_ana = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.pase_id == UUID(pase["id"]),
            AnotacionDivision.participante_id == UUID(pids["Ana"]),
        )
    )
    ana_tx_antes = anot_ana.transaccion_id

    # PE4: Beto elige su Banco con PUT .../mi-anotacion; lo de Ana no cambia.
    usar_usuario(monkeypatch, esc["beto"])
    rm = api.put(
        f"/division/grupos/{gid}/pases/{pase['id']}/mi-anotacion",
        json={"cuenta_id": str(esc["banco_beto"].id)},
    )
    assert rm.status_code == 200, rm.text
    assert _nums(sdb, esc) == (
        (D("-6000.00"), D("3000.00"), CERO, D("3000.00"), CERO),
        (D("-3000.00"), D("3000.00"), CERO, CERO, CERO),
    )
    sdb.expire_all()
    assert sdb.get(AnotacionDivision, anot_ana.id).transaccion_id == ana_tx_antes

    # Sin campos -> vuelve a solo_deuda.
    rm_v = api.put(f"/division/grupos/{gid}/pases/{pase['id']}/mi-anotacion", json={})
    assert rm_v.status_code == 200 and rm_v.json()["mi_anotacion"]["estado"] == ANOTACION_SOLO_DEUDA
    assert _nums(sdb, esc)[1] == (CERO, D("3000.00"), CERO, CERO, CERO)

    # Pase ajeno -> PASE_AJENO; rechazado -> GASTO_NO_CUENTA.
    p_aj = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "500"},
    ).json()
    r_aj = api.put(f"/division/grupos/{gid}/pases/{p_aj['id']}/mi-anotacion", json={})
    assert (r_aj.status_code, mensaje_error(r_aj)) == (400, errores.PASE_AJENO)

    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/pases/{pase['id']}/rechazar").status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    r_rej = api.put(f"/division/grupos/{gid}/pases/{pase['id']}/mi-anotacion", json={})
    assert (r_rej.status_code, mensaje_error(r_rej)) == (409, errores.GASTO_NO_CUENTA)

    # PE5: confirmado, Ana lo elimina y Beto lo restaura -> avisado.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/pases/{pase['id']}/confirmar", json={}).status_code == 200
    assert api.delete(f"/division/grupos/{gid}/pases/{pase['id']}").status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    r_rest = api.post(f"/division/grupos/{gid}/pases/{pase['id']}/restaurar")
    assert r_rest.status_code == 200 and r_rest.json()["estado"] == "avisado"
    verificar_ambos(sdb, esc)


def test_no1_en_nombre_de_otro_y_sesion_de_invitado(sdb, monkeypatch):
    """NO1: Beto no perdona ni reparte reintegro en nombre de Ana; Ana en nombre de Caro sí (salvo sesión viva)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = _cena_9000(esc)

    # Beto perdona en nombre de Ana -> 403 EN_NOMBRE_DE_OTRO.
    usar_usuario(monkeypatch, esc["beto"])
    r_p = api.post(
        f"/division/grupos/{gid}/perdones",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "1000"},
    )
    assert (r_p.status_code, mensaje_error(r_p)) == (403, errores.EN_NOMBRE_DE_OTRO)

    # Beto carga reintegro repartido con participante_id=Ana -> 403 EN_NOMBRE_DE_OTRO.
    r_r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "900", "repartir": True, "participante_id": pids["Ana"]},
    )
    assert (r_r.status_code, mensaje_error(r_r)) == (403, errores.EN_NOMBRE_DE_OTRO)

    # Ana perdona a Beto -> anda; Beto no puede eliminar ese perdón -> 403 EN_NOMBRE_DE_OTRO.
    usar_usuario(monkeypatch, esc["ana"])
    perdon = api.post(
        f"/division/grupos/{gid}/perdones",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "1000"},
    )
    assert perdon.status_code == 201, perdon.text
    perdon_id = perdon.json()["id"]

    usar_usuario(monkeypatch, esc["beto"])
    r_del_p = api.delete(f"/division/grupos/{gid}/pases/{perdon_id}")
    assert (r_del_p.status_code, mensaje_error(r_del_p)) == (403, errores.EN_NOMBRE_DE_OTRO)

    # Ana elimina su perdón -> anda; Beto no puede restaurarlo -> 403 EN_NOMBRE_DE_OTRO.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.delete(f"/division/grupos/{gid}/pases/{perdon_id}").status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    r_res_p = api.post(f"/division/grupos/{gid}/pases/{perdon_id}/restaurar")
    assert (r_res_p.status_code, mensaje_error(r_res_p)) == (403, errores.EN_NOMBRE_DE_OTRO)

    # Ana carga reintegro repartido propio y Beto sí puede quitarlo.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "900", "repartir": True},
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    assert api.delete(f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro?version=2").status_code == 200

    # Gasto que pagó Caro (sin acceso) para que quede acreedora: Ana perdona en nombre de Caro -> anda.
    usar_usuario(monkeypatch, esc["ana"])
    post_gasto(
        api, gid,
        {
            "descripcion": "Hielo", "total": "12000",
            "pagadores": [{"participante_id": pids["Caro"]}],
        },
    )
    r_caro = api.post(
        f"/division/grupos/{gid}/perdones",
        json={"de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "500"},
    )
    assert r_caro.status_code == 201, r_caro.text

    # Si Caro tiene una sesión de invitado viva (incluso con invitación vencida), con_acceso=True
    # y Ana no puede perdonar en nombre de Caro.
    inv = InvitacionDivision(
        grupo_id=UUID(gid), token_hmac="x" * 64, rol="carga",
        vence_en=datetime.now(timezone.utc) - timedelta(days=1),
        creada_por_id=UUID(pids["Ana"]),
    )
    sdb.add(inv)
    sdb.flush()
    ses = SesionInvitadoDivision(
        grupo_id=UUID(gid), invitacion_id=inv.id, participante_id=UUID(pids["Caro"]),
        token_hmac="y" * 64, rol="carga",
        vence_en=datetime.now(timezone.utc) + timedelta(days=5),
    )
    sdb.add(ses)
    sdb.commit()

    det = api.get(f"/division/grupos/{gid}").json()
    caro_info = next(p for p in det["personas"] if p["nombre"] == "Caro")
    assert caro_info["con_acceso"] is True
    r_bloq = api.post(
        f"/division/grupos/{gid}/perdones",
        json={"de_id": pids["Beto"], "a_id": pids["Caro"], "monto": "500"},
    )
    assert (r_bloq.status_code, mensaje_error(r_bloq)) == (403, errores.EN_NOMBRE_DE_OTRO)
    verificar_ambos(sdb, esc)
