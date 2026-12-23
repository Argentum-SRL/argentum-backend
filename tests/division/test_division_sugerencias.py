"""
7.14 D2 parte 2 — De quién puede ser una plata, según los grupos (SU1-SU6).
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import event

from app.core.reglas_texto_web import problemas_texto_web
from app.models.usuario import Moneda
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_anotar import (
    CERO,
    D,
    armar_escenario,
    cargar_cena,
    cargar_nafta,
    cargar_pase,
    crear_cuenta,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    foto,
    ingreso_total,
    resumen,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import (
    crear_grupo_base,
    ids_personas,
    mensaje_error,
    usar_usuario,
)


def _ingreso(sdb, esc: dict, monto: str, descripcion: str = "Transferencia", cuenta=None):
    return crear_ingreso_suelto(
        sdb, esc["ana"], cuenta or esc["banco"], esc["cats"], monto, descripcion=descripcion
    )


def _pedir(esc: dict, tx) -> list[dict]:
    r = esc["api"].get(f"/division/cobros/{tx.id}/sugerencias")
    assert r.status_code == 200, r.text
    return r.json()


def _corto(sugerencias: list[dict]) -> list[tuple]:
    return [(s["persona"], s["monto_igual"], s["texto"]) for s in sugerencias]


def test_su1_por_monto_y_con_el_nombre_primero(sdb, monkeypatch):
    """SU1: mismo monto que lo pendiente: Beto y Caro; si la nombra, Caro va primero."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    sug = _pedir(esc, _ingreso(sdb, esc, "3333.33"))
    beto, caro = ("Beto", True, "¿Es lo de Beto por Viaje?"), ("Caro", True, "¿Es lo de Caro por Viaje?")
    assert _corto(sug) == [beto, caro]
    assert sug[0] == {
        "grupo_id": esc["gid"], "grupo": "Viaje",
        "persona_id": esc["pids"]["Beto"], "persona": "Beto",
        "de_id": esc["pids"]["Beto"], "a_id": esc["pids"]["Ana"],
        "pendiente": "3333.33", "monto_igual": True, "texto": "¿Es lo de Beto por Viaje?",
    }
    assert all(problemas_texto_web(s["texto"]) == [] for s in sug)
    assert _corto(_pedir(esc, _ingreso(sdb, esc, "3333.33", "Transf de CÁRO"))) == [caro, beto]


def test_su2_sin_monto_solo_con_el_nombre_entero(sdb, monkeypatch):
    """SU2: otro monto solo se sugiere si nombra a la persona, como palabra entera."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    assert _pedir(esc, _ingreso(sdb, esc, "100")) == []
    assert _corto(_pedir(esc, _ingreso(sdb, esc, "100", "de Beto Gómez"))) == [
        ("Beto", False, "¿Es lo de Beto por Viaje?")
    ]
    assert _pedir(esc, _ingreso(sdb, esc, "100", "Betología")) == []


def test_su3_lo_que_sale_es_para_alguien(sdb, monkeypatch):
    """SU3: un egreso por lo que tengo que pasar sugiere a Beto; un ingreso igual, no."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_nafta(esc)
    egreso = crear_gasto_suelto(
        sdb, esc["ana"], esc["banco"], esc["cats"], "1666.67", descripcion="Transferencia"
    )
    sug = _pedir(esc, egreso)
    assert _corto(sug) == [("Beto", True, "¿Es para Beto por Viaje?")]
    assert (sug[0]["de_id"], sug[0]["a_id"]) == (esc["pids"]["Ana"], esc["pids"]["Beto"])
    assert _pedir(esc, _ingreso(sdb, esc, "1666.67")) == []


def test_su4_lo_que_no_se_sugiere_y_no_escribe(sdb, monkeypatch):
    """SU4: archivado, borrado, otra moneda o ya enganchada: nada. De otra persona: 404."""
    esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
    api, gid = esc["api"], esc["gid"]
    cargar_cena(esc)
    plata = _ingreso(sdb, esc, "3333.33")
    dolares = _ingreso(sdb, esc, "3333.33", cuenta=esc["banco_usd"])
    antes = foto(sdb)
    assert len(_pedir(esc, plata)) == 2 and _pedir(esc, dolares) == []
    assert foto(sdb) == antes

    otra = crear_usuario(sdb, f"otra_{uuid4().hex[:6]}@argentum.com")
    sdb.commit()
    usar_usuario(monkeypatch, otra)
    r = api.get(f"/division/cobros/{plata.id}/sugerencias")
    assert (r.status_code, mensaje_error(r)) == (404, errores.PAGO_NO_EXISTE)
    usar_usuario(monkeypatch, esc["ana"])
    assert api.get(f"/division/cobros/{uuid4()}/sugerencias").status_code == 404

    enganchada = _ingreso(sdb, esc, "3333.33", "de Beto")
    r = cargar_pase(esc, "Beto", "Ana", "3333.33", transaccion_id=str(enganchada.id))
    assert r.status_code == 201, r.text
    assert _pedir(esc, enganchada) == []
    assert _corto(_pedir(esc, plata)) == [("Caro", True, "¿Es lo de Caro por Viaje?")]

    api.post(f"/division/grupos/{gid}/archivar", json={"version": 1})
    assert _pedir(esc, plata) == []
    api.post(f"/division/grupos/{gid}/reabrir", json={"version": 2})
    assert len(_pedir(esc, plata)) == 1
    assert api.delete(f"/division/grupos/{gid}?version=3&anotado=dejar").status_code == 204
    assert _pedir(esc, plata) == []


def test_su5_confirmar_baja_lo_pendiente(sdb, monkeypatch):
    """SU5: confirmarla con el pase: baja lo pendiente y la plata deja de ser ingreso."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    plata = _ingreso(sdb, esc, "3000", "de Beto")
    assert ingreso_total(sdb, esc["ana"].id) == D("3000.00")
    sug = _pedir(esc, plata)[0]
    r = esc["api"].post(f"/division/grupos/{esc['gid']}/pases", json={
        "de_id": sug["de_id"], "a_id": sug["a_id"], "monto": "3000",
        "transaccion_id": str(plata.id),
    })
    assert r.status_code == 201, r.text
    assert ingreso_total(sdb, esc["ana"].id) == CERO
    assert [d.saldo for d in resumen(sdb, esc["ana"].id).te_deben] == [D("3666.66")]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_su6_consultas_fijas_orden_y_tope(sdb, monkeypatch):
    """SU6: mismas consultas con 1 y con 6 grupos; primero el del cambio más nuevo, cinco a lo sumo."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    plata = _ingreso(sdb, esc, "100", "de Beto")

    def _contar() -> tuple[int, list[dict]]:
        cuenta = []

        def _anotar(*_args):
            cuenta.append(1)

        sdb.expire_all()
        event.listen(sdb.get_bind(), "before_cursor_execute", _anotar)
        try:
            salida = _pedir(esc, plata)
        finally:
            event.remove(sdb.get_bind(), "before_cursor_execute", _anotar)
        return len(cuenta), salida

    con_uno, sug = _contar()
    assert [s["grupo"] for s in sug] == ["Viaje"]
    for i in range(2, 7):
        grupo = crear_grupo_base(esc["api"], nombre=f"Grupo {i}")
        cargar_cena(
            esc | {"gid": grupo["id"], "pids": ids_personas(grupo)},
            pagadores=[{"participante_id": ids_personas(grupo)["Ana"]}],
        )
    con_seis, sug = _contar()
    assert con_seis == con_uno
    assert [s["grupo"] for s in sug] == [f"Grupo {i}" for i in range(6, 1, -1)]


def test_su7_una_cuenta_de_inversion_no_sirve(sdb, monkeypatch):
    """Lo que no se podría enganchar en un pase tampoco se sugiere."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    broker = crear_cuenta(sdb, esc["ana"], "Broker", es_inversion=True, moneda=Moneda.ARS)
    sdb.commit()
    assert _pedir(esc, _ingreso(sdb, esc, "3333.33", "de Beto", cuenta=broker)) == []
