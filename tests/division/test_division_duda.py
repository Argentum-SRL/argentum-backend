"""
7.14 D3 (parte 1) — "Esto no fue así" (objetar y resolver gastos en duda, DU1-DU5).
"""
from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.division import AnotacionDivision, EventoDivision, ParticipanteDivision
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario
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


def _cena_9000(esc, **extra) -> dict:
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
            **extra,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_du1_objetar_y_resolver_queda(sdb, monkeypatch):
    """DU1: Beto objeta con motivo -> todo en 0, sin pases; Ana resuelve 'queda' -> igual al principio."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = _cena_9000(esc)
    inicial = _nums(sdb, esc)
    assert inicial == (
        (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO),
        (CERO, D("3000.00"), CERO, CERO, D("3000.00")),
    )

    usar_usuario(monkeypatch, esc["beto"])
    r_obj = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar",
        json={"version": 1, "motivo": "  Fue otro monto  "},
    )
    assert r_obj.status_code == 200, r_obj.text
    gd = r_obj.json()
    assert gd["estado"] == "en_duda" and gd["version"] == 2
    assert gd["mi_anotacion"] is None
    assert gd["duda"] == {
        "participante_id": pids["Beto"], "nombre": "Beto", "motivo": "Fue otro monto"
    }
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    det = api.get(f"/division/grupos/{gid}").json()
    assert det["en_duda"] == 1 and det["monedas"] == []
    verificar_ambos(sdb, esc)

    # Editar y eliminar/restaurar un gasto en duda lo deja en duda.
    r_ed = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 2, "descripcion": "Cena centro", "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_ed.status_code == 200 and r_ed.json()["estado"] == "en_duda"
    assert api.delete(f"/division/grupos/{gid}/gastos/{cena['id']}?version=3").status_code == 200
    r_res = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/restaurar", json={"version": 4}
    )
    assert r_res.status_code == 200 and r_res.json()["estado"] == "en_duda"

    # Ana resuelve 'queda' -> ambos vuelven a los números iniciales.
    usar_usuario(monkeypatch, esc["ana"])
    r_q = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 5, "como": "queda"},
    )
    assert r_q.status_code == 200, r_q.text
    assert r_q.json()["estado"] == "firme" and r_q.json()["duda"] is None and r_q.json()["version"] == 6
    assert _nums(sdb, esc) == inicial
    assert api.get(f"/division/grupos/{gid}").json()["en_duda"] == 0
    verificar_ambos(sdb, esc)

    # Textos exactos del historial.
    evs = {
        e["tipo"]: e["texto"]
        for e in api.get(f"/division/grupos/{gid}/historial").json()["eventos"]
    }
    assert evs["gasto_en_duda"] == "Beto dijo que Cena no fue así."
    assert evs["gasto_resuelto"] == "Ana dejó Cena centro como estaba."
    for k in ("gasto_en_duda", "gasto_resuelto"):
        assert problemas_texto_web(evs[k]) == []


def test_du2_resolver_eliminar_una_sola_version_y_restaurar_cuenta(sdb, monkeypatch):
    """DU2: Ana resuelve 'eliminar' -> todo en 0, 1 suba de versión y 1 evento; restaurar -> cuenta."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    cena = _cena_9000(esc)
    inicial = _nums(sdb, esc)

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200

    usar_usuario(monkeypatch, esc["ana"])
    evs_antes = sdb.scalar(
        select(func.count(EventoDivision.id)).where(EventoDivision.grupo_id == UUID(gid))
    )
    r_el = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "eliminar"},
    )
    assert r_el.status_code == 200, r_el.text
    gd = r_el.json()
    assert gd["estado"] == "firme" and gd["duda"] is None
    assert gd["eliminado_en"] is not None and gd["version"] == 3
    evs_desp = sdb.scalar(
        select(func.count(EventoDivision.id)).where(EventoDivision.grupo_id == UUID(gid))
    )
    assert evs_desp == evs_antes + 1
    ultimo_ev = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ultimo_ev["tipo"] == "gasto_eliminado"
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    verificar_ambos(sdb, esc)

    # Restaurar -> vuelve a contar igual que al principio.
    r_res = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/restaurar", json={"version": 3}
    )
    assert r_res.status_code == 200 and r_res.json()["estado"] == "firme"
    assert _nums(sdb, esc) == inicial
    verificar_ambos(sdb, esc)


def test_du3_arrepentirse_solo_queda_y_tercero_frena(sdb, monkeypatch):
    """DU3: Beto se arrepiente ('queda') -> ok; Beto 'eliminar' -> 403; otro carga -> RESUELVE_DUENO."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = _cena_9000(esc)
    inicial = _nums(sdb, esc)

    # Otro usuario con cuenta y rol carga (Caro).
    caro_u = crear_usuario(sdb, f"caro_du3_{uuid4().hex[:6]}@argentum.com")
    caro_u.nombre = "Caro"
    sdb.flush()
    sdb.get(ParticipanteDivision, UUID(pids["Caro"])).usuario_id = caro_u.id
    sdb.commit()

    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200

    # Beto con 'eliminar' -> 403 SOLO_DUENO.
    r_elim = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "eliminar"},
    )
    assert (r_elim.status_code, mensaje_error(r_elim)) == (403, errores.SOLO_DUENO)

    # Caro (otro carga) -> 403 RESUELVE_DUENO.
    usar_usuario(monkeypatch, caro_u)
    for como in ("queda", "eliminar"):
        r_otro = api.post(
            f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
            json={"version": 2, "como": como},
        )
        assert (r_otro.status_code, mensaje_error(r_otro)) == (403, errores.RESUELVE_DUENO)

    # Beto se arrepiente con 'queda' -> vuelve al principio.
    usar_usuario(monkeypatch, esc["beto"])
    r_q = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "queda"},
    )
    assert r_q.status_code == 200, r_q.text
    assert _nums(sdb, esc) == inicial
    verificar_ambos(sdb, esc)


def test_du4_los_409_de_objetar_resolver_reintegro_y_mi_anotacion(sdb, monkeypatch):
    """DU4: todos los 409 de objetar, resolver, reintegro y mi-anotacion."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    cena = _cena_9000(esc)

    # Resolver sobre firme -> NO_ESTA_EN_DUDA.
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 1, "como": "queda"},
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.NO_ESTA_EN_DUDA)

    # Objetar con versión vieja -> GASTO_CAMBIO.
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 99}
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_CAMBIO)

    # Objetar bien -> ahora en_duda.
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200

    # Ya en duda -> YA_EN_DUDA.
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 2}
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.YA_EN_DUDA)

    # Reintegro POST/DELETE y mi-anotacion sobre no firme -> GASTO_NO_CUENTA.
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro",
        json={"version": 2, "monto": "500", "repartir": True},
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_NO_CUENTA)
    r = api.delete(f"/division/grupos/{gid}/gastos/{cena['id']}/reintegro?version=2")
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_NO_CUENTA)
    r = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}/mi-anotacion", json={"anotar": False}
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_NO_CUENTA)

    # Pendiente -> objetar da GASTO_NO_CUENTA.
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": 1, "aprueba_dueno": True}
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    pend = post_gasto(
        api, gid,
        {
            "descripcion": "Café", "total": "3000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    ).json()
    r = api.post(
        f"/division/grupos/{gid}/gastos/{pend['id']}/objetar", json={"version": 1}
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_NO_CUENTA)

    # Eliminado -> objetar y resolver dan GASTO_ELIMINADO.
    assert api.delete(f"/division/grupos/{gid}/gastos/{cena['id']}?version=2").status_code == 200
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 3}
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_ELIMINADO)
    r = api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 3, "como": "queda"},
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.GASTO_ELIMINADO)
    verificar_ambos(sdb, esc)


def test_du5_anotar_false_se_conserva_y_por_decidir_solo_cuenta_firmes(sdb, monkeypatch):
    """DU5: Beto con anotar=false en Cena; objetar y resolver -> sigue solo_deuda (Debés 3000, gasto 0)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    cena = _cena_9000(esc)

    usar_usuario(monkeypatch, esc["beto"])
    r_off = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}/mi-anotacion", json={"anotar": False}
    )
    assert r_off.status_code == 200 and r_off.json()["mi_anotacion"]["estado"] == "solo_deuda"
    assert _nums(sdb, esc)[1] == (CERO, CERO, CERO, CERO, D("3000.00"))

    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": 1}
    ).status_code == 200
    assert _nums(sdb, esc)[1] == (CERO,) * 5

    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{cena['id']}/resolver",
        json={"version": 2, "como": "queda"},
    ).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    det = api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()
    assert det["mi_anotacion"]["estado"] == "solo_deuda"
    assert _nums(sdb, esc)[1] == (CERO, CERO, CERO, CERO, D("3000.00"))

    # contar_por_decidir solo cuenta gastos firmes (incluso si la anotación quedó congelada).
    assert api.patch(
        f"/division/grupos/{gid}/mi-anotacion", json={"anotar": "preguntar"}
    ).status_code == 200
    usar_usuario(monkeypatch, esc["ana"])
    g2 = _cena_9000(esc, descripcion="Almuerzo")
    usar_usuario(monkeypatch, esc["beto"])
    assert api.get(f"/division/grupos/{gid}").json()["por_decidir"] == 1
    anot_pd = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == UUID(g2["id"]),
            AnotacionDivision.participante_id == UUID(esc["pids"]["Beto"]),
        )
    )
    anot_pd.congelada = True
    sdb.commit()
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g2['id']}/objetar", json={"version": 1}
    ).status_code == 200
    assert api.get(f"/division/grupos/{gid}").json()["por_decidir"] == 0
    anot_pd.congelada = False
    sdb.commit()
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g2['id']}/resolver",
        json={"version": 2, "como": "queda"},
    ).status_code == 200
    verificar_ambos(sdb, esc)
