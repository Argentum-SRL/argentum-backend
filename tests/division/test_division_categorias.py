"""
7.14 D2 (E6) — La categoría que cada persona elige a mano en lo suyo no se pierde (CA1-CA6).
"""
from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.division import AnotacionDivision
from app.models.subcategoria import EstadoSubcategoria
from app.models.transaccion import Transaccion
from app.schemas.transaccion import TransaccionUpdate
from app.services import transaccion_service
from tests.division.ayuda_anotar import (
    VENCE,
    CERO,
    D,
    armar_escenario,
    numeros,
    post_gasto,
    verificar_invariantes_grupo,
)


def _pago(esc: dict, cual: str, monto: str) -> dict:
    clave = "tarjeta_id" if cual == "visa" else "cuenta_id"
    return {clave: str(esc[cual].id), "monto": monto}


def _gasto(esc: dict, quien: str = "Ana", **extra) -> dict:
    r = post_gasto(esc["api"], esc["gid"], {
        "descripcion": "Cena", "total": "9000", "categoria": "Gastronomía",
        "pagadores": [{"participante_id": esc["pids"][quien]}], **extra,
    })
    assert r.status_code == 201, r.text
    return r.json()


def _ruta(esc: dict, g: dict) -> str:
    return f"/division/grupos/{esc['gid']}/gastos/{g['id']}"


def _elegir_nafta(sdb, esc: dict, tx_id) -> None:
    nafta = esc["cats"]["transporte"]["Nafta"]
    transaccion_service.actualizar_transaccion(
        sdb, esc["ana"].id, UUID(str(tx_id)),
        TransaccionUpdate(categoria_id=nafta.categoria_id, subcategoria_id=nafta.id),
    )


def _fila(sdb, empieza: str) -> Transaccion:
    sdb.expire_all()
    return sdb.scalars(
        select(Transaccion).where(Transaccion.descripcion.startswith(empieza))
    ).one()


def _nombres(sdb, esc: dict) -> dict[str, str]:
    """Categoría de cada compra (por monto) y de "Pagó otro"."""
    sdb.expire_all()
    nombre = {v["categoria"].id: k for k, v in esc["cats"].items()}
    salida = {}
    for tx in sdb.scalars(select(Transaccion)).all():
        if tx.descripcion.startswith("Pagó otro"):
            salida["otro"] = nombre[tx.categoria_id]
        elif tx.descripcion == "Cena (Viaje)" and tx.reintegro_de_id is None and tx.monto > 0:
            salida[str(tx.monto)] = nombre[tx.categoria_id]
    return salida


def _ir_y_volver(esc: dict, g: dict, como: str) -> None:
    api = esc["api"]
    if como == "eliminar":
        version = api.get(_ruta(esc, g)).json()["version"]
        assert api.delete(f"{_ruta(esc, g)}?version={version}").status_code == 200
        r = api.post(f"{_ruta(esc, g)}/restaurar", json={"version": version + 1})
        assert r.status_code == 200, r.text
    elif como == "no_anotar":
        for v in (False, True):
            r = api.put(f"{_ruta(esc, g)}/mi-anotacion", json={"anotar": v})
            assert r.status_code == 200, r.text
    else:
        for v in ("nunca", "siempre"):
            r = api.patch(
                f"/division/grupos/{esc['gid']}/mi-anotacion",
                json={"anotar": v, "anotado": "sacar"},
            )
            assert r.status_code == 200, r.text


VUELTAS = ["eliminar", "no_anotar", "nunca"]


@pytest.mark.parametrize("como", VUELTAS)
def test_ca1_vuelve_en_la_compra_que_la_tenia(sdb, monkeypatch, como):
    """CA1: con Banco 3000 y Visa 6000 (Nafta), al volver sigue en la Visa y no en el Banco."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _gasto(esc, mis_pagos=[_pago(esc, "banco", "3000"), _pago(esc, "visa", "6000")])
    _elegir_nafta(sdb, esc, g["mi_anotacion"]["pagos"][1]["transaccion_id"])
    esperado = {"3000.00": "comida", "6000.00": "transporte"}
    for _ in range(2):
        _ir_y_volver(esc, g, como)
        assert _nombres(sdb, esc) == esperado
    guardados = sdb.scalars(select(AnotacionDivision.datos_pago)).all()
    assert all("categorias" not in (d or {}) for d in guardados)


@pytest.mark.parametrize("como", VUELTAS)
@pytest.mark.parametrize("cual", ["compra", "otro"])
def test_ca2_compra_y_pago_otro_no_se_mezclan(sdb, monkeypatch, como, cual):
    """CA2: puse 1000 de los 3000 que me tocan; la compra y "Pagó otro" llevan cada una la suya."""
    esc = armar_escenario(sdb, monkeypatch)
    ana, beto = esc["pids"]["Ana"], esc["pids"]["Beto"]
    g = _gasto(
        esc, mi_pago={"cuenta_id": str(esc["banco"].id)},
        pagadores=[
            {"participante_id": ana, "monto": "1000"}, {"participante_id": beto, "monto": "8000"},
        ],
    )
    compra = g["mi_anotacion"]["pagos"][0]["transaccion_id"]
    _elegir_nafta(sdb, esc, compra if cual == "compra" else _fila(sdb, "Pagó otro").id)
    esperado = _nombres(sdb, esc)
    assert sorted(esperado.values()) == ["comida", "transporte"]
    _ir_y_volver(esc, g, como)
    assert _nombres(sdb, esc) == esperado


def test_ca3_al_cambiar_el_orden_la_compra_sigue_siendo_la_misma(sdb, monkeypatch):
    """CA3: al dar vuelta los medios no se rehace nada: ni categoría, ni compra, ni reintegro."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _gasto(esc, mis_pagos=[_pago(esc, "banco", "3000"), _pago(esc, "visa", "6000")])
    banco_tx, visa_tx = (p["transaccion_id"] for p in g["mi_anotacion"]["pagos"])
    _elegir_nafta(sdb, esc, visa_tx)
    r = esc["api"].post(f"{_ruta(esc, g)}/reintegro", json={
        "version": 1, "monto": "5000", "transaccion_id": visa_tx,
    })
    assert r.status_code == 200, r.text
    antes = numeros(sdb, esc, hoy=VENCE)
    assert antes[1:3] == (CERO, D("2000.00"))
    r = esc["api"].put(f"{_ruta(esc, g)}/mi-anotacion", json={
        "anotar": True, "mis_pagos": [_pago(esc, "visa", "6000"), _pago(esc, "banco", "3000")],
    })
    assert r.status_code == 200, r.text
    pagos = r.json()["mi_anotacion"]["pagos"]
    assert [p["transaccion_id"] for p in pagos] == [visa_tx, banco_tx]
    assert numeros(sdb, esc, hoy=VENCE) == antes
    assert _nombres(sdb, esc) == {"3000.00": "comida", "6000.00": "transporte"}
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ca4_medio_nuevo_adelante_y_montos_distintos(sdb, monkeypatch):
    """CA4: de Visa 9000 (Nafta) a Banco 2000 y Visa 7000: Nafta sigue en la Visa."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _gasto(esc, mi_pago={"tarjeta_id": str(esc["visa"].id)})
    _elegir_nafta(sdb, esc, g["mi_anotacion"]["pagos"][0]["transaccion_id"])
    ruta = f"{_ruta(esc, g)}/mi-anotacion"
    r = esc["api"].put(ruta, json={
        "anotar": True, "mis_pagos": [_pago(esc, "banco", "2000"), _pago(esc, "visa", "7000")],
    })
    assert r.status_code == 200, r.text
    assert _nombres(sdb, esc) == {"2000.00": "comida", "7000.00": "transporte"}
    # Al volver a un solo medio queda la suya.
    r = esc["api"].put(ruta, json={"anotar": True, "mis_pagos": [_pago(esc, "visa", "9000")]})
    assert r.status_code == 200, r.text
    assert _nombres(sdb, esc) == {"9000.00": "transporte"}
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ca5_el_grupo_cambia_la_suya_mientras_no_la_anoto(sdb, monkeypatch):
    """CA5: sin anotar, el grupo pasa el gasto a Otros: la elegida a mano sigue; la que no, cambia."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _gasto(esc, mis_pagos=[_pago(esc, "banco", "3000"), _pago(esc, "visa", "6000")])
    _elegir_nafta(sdb, esc, g["mi_anotacion"]["pagos"][1]["transaccion_id"])
    api, ruta = esc["api"], _ruta(esc, g)
    assert api.put(f"{ruta}/mi-anotacion", json={"anotar": False}).status_code == 200
    r = api.put(ruta, json={
        "version": 1, "descripcion": "Cena", "total": "9000", "fecha": g["fecha"],
        "categoria": "Otros", "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
    })
    assert r.status_code == 200, r.text
    assert api.put(f"{ruta}/mi-anotacion", json={"anotar": True}).status_code == 200
    assert _nombres(sdb, esc) == {"3000.00": "otros_gasto", "6000.00": "transporte"}


def test_ca6_subcategoria_archivada_mientras_no_la_anoto(sdb, monkeypatch):
    """CA6: si la subcategoría elegida ya no está activa, vuelve solo la categoría."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _gasto(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    tx_id = g["mi_anotacion"]["pagos"][0]["transaccion_id"]
    _elegir_nafta(sdb, esc, tx_id)
    ruta = f"{_ruta(esc, g)}/mi-anotacion"
    assert esc["api"].put(ruta, json={"anotar": False}).status_code == 200
    nafta = esc["cats"]["transporte"]["Nafta"]
    nafta.estado = EstadoSubcategoria.ARCHIVADA
    sdb.commit()
    assert esc["api"].put(ruta, json={"anotar": True}).status_code == 200
    compra = _fila(sdb, "Cena (Viaje)")
    assert (compra.categoria_id, compra.subcategoria_id) == (nafta.categoria_id, None)
