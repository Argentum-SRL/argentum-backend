"""
7.14 D4 — Muchos tickets distintos de punta a punta con la respuesta de la IA grabada: se sube la
foto, se corrige lo que hace falta, se guarda el gasto y se controla cuánto le toca a cada persona.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.core.reglas_texto_web import problemas_texto_web
from app.routers import division_ticket
from app.routers.whatsapp import extraccion_renglones
from tests.division.ayuda_anotar import (
    armar_escenario_compartido,
    gasto_total,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_invitado import cliente_invitado, crear_link, entrar_invitado
from tests.division.test_division_ticket_api import _jpeg_bytes, _subir
from tests.division.test_division_ticket_lectura import _data_base, _mov_base

HOY_FUTURO = date(2028, 12, 31)
TODOS = ("Ana", "Beto", "Caro")
EUR = {"pais": "ES", "moneda_escrita": "€"}


def _r(descripcion, importe, cantidad=None, precio=None, tipo="consumo", de=None, banco=False):
    return {
        "descripcion": descripcion, "cantidad": cantidad, "precio_unitario": precio,
        "importe": importe, "tipo": tipo, "descuento_de": de, "de_banco": banco,
    }


def _doc(total, *renglones, moneda="ARS", **campos):
    return _data_base(
        movimientos=[_mov_base(monto=total, moneda=moneda)], renglones=list(renglones), **campos
    )


def _leer(api, gid, monkeypatch, data) -> dict:
    monkeypatch.setattr(division_ticket, "verificar_cupo_ia", lambda _db, _u, _t: (True, None))
    monkeypatch.setattr(extraccion_renglones, "consultar_imagen", lambda *_a, **_k: (data, None))
    r = _subir(api, gid, _jpeg_bytes())
    assert r.status_code == 200, r.text
    for aviso in r.json()["avisos"]:
        assert len(aviso["texto"]) <= 90 and not problemas_texto_web(aviso["texto"]), aviso
    return r.json()


def _cuerpo(borrador, pids, marcas=(), **cambios) -> dict:
    """Lo que manda la pantalla: el borrador tal cual, con lo que marcó cada persona."""
    consumos = []
    for i, c in enumerate(borrador["consumos"]):
        quienes = marcas[i] if i < len(marcas) else ()
        pesos = quienes if isinstance(quienes, dict) else {n: None for n in quienes}
        consumos.append({
            "descripcion": c["descripcion"], "monto": c["monto"] or c["monto_sugerido"],
            "unidades": c["unidades"],
            "consumen": [
                {"participante_id": pids[n]} | ({"peso": p} if p else {}) for n, p in pesos.items()
            ],
        })
    cuerpo = {
        "descripcion": borrador["descripcion"], "fecha": borrador["fecha"],
        "moneda": borrador["moneda"], "total": borrador["total"] or borrador["total_sugerido"],
        "modo": borrador["modo"], "pagadores": [{"participante_id": pids["Ana"]}],
        "consumos": consumos, "extras": borrador["extras"], "ajuste": borrador["ajuste"],
    }
    return cuerpo | cambios


def _partes(detalle) -> list[D]:
    por_nombre = {p["nombre"]: D(p["monto"]) for p in detalle["partes"]}
    return [por_nombre[n] for n in TODOS]


# nombre: (respuesta de la IA, marcas por consumo, avisos esperados, cuánto le toca a cada persona)
EJEMPLOS = {
    "propina incluida y una cerveza que nadie marcó": (
        _doc(23100, _r("Pizza", 12000), _r("Cerveza", 9000, 3, 3000), _r("Propina", 2100, tipo="propina")),
        [("Ana", "Beto"), ("Ana", "Caro")], set(), [11000, 7700, 4400],
    ),
    "cubierto parejo": (
        _doc(23000, _r("Cubiertos", 3000, 3, 1000, "cubierto"), _r("Bife", 10000), _r("Fideos", 5000),
             _r("Ravioles", 5000)),
        [("Ana",), ("Beto",), ("Caro",)], set(), [11000, 6000, 6000],
    ),
    "nadie marcó nada": (
        _doc(30000, _r("Picada", 20000), _r("Vino", 10000)), [], set(), [10000, 10000, 10000],
    ),
    "descuento para toda la mesa": (
        _doc(27000, _r("Bife", 10000), _r("Salmón", 20000), _r("10% off", 3000, tipo="descuento")),
        [("Ana",), ("Beto",)], {"DESCUENTO_GENERAL"}, [9000, 18000, 0],
    ),
    "2x1 sobre un artículo": (
        _doc(8000, _r("Cerveza", 6000, 2, 3000), _r("2x1", 3000, tipo="descuento", de=1), _r("Papas", 5000)),
        [("Ana", "Beto"), ("Caro",)], set(), [1500, 1500, 5000],
    ),
    "descuento escrito en negativo": (
        _doc(8000, _r("Milanesa", 9000), _r("Promo", -1000)), [("Beto",)],
        {"DESCUENTO_GENERAL"}, [0, 8000, 0],
    ),
    "descuento del banco queda para quien pagó": (
        _doc(16000, _r("Bife", 10000), _r("Pollo", 10000),
             _r("20% Banco", 4000, tipo="descuento", banco=True)),
        [("Ana",), ("Beto",)], {"DESCUENTO_BANCO"}, [10000, 10000, 0],
    ),
    "recargo de la tarjeta queda para quien pagó": (
        _doc(22000, _r("Bife", 10000), _r("Pollo", 10000),
             _r("Recargo crédito", 2000, tipo="recargo", banco=True)),
        [("Ana",), ("Beto",)], {"RECARGO_BANCO"}, [10000, 10000, 0],
    ),
    "envío parejo y tarifa de la app": (
        _doc(14000, _r("Burger", 6000), _r("Burger", 6000), _r("Envío", 1500, tipo="envio"),
             _r("Tarifa de servicio", 500, tipo="recargo")),
        [("Ana",), ("Beto",)], set(), None,
    ),
    "IVA contenido que la IA puso como renglón": (
        _doc(12100, _r("Pizza", 12100), _r("IVA 21%", 2100, tipo="impuesto")),
        [("Caro",)], set(), [0, 0, 12100],
    ),
    "propina sugerida que no está en el total": (
        _doc(20000, _r("Bife", 20000), propina_sugerida=2000),
        [("Ana",)], {"PROPINA_APARTE"}, [20000, 0, 0],
    ),
    "un importe que no se lee": (
        _doc(15000, _r("Pizza", None), _r("Cerveza", 5000)), [("Ana",), ("Beto",)],
        {"NO_SE_LEE"}, [10000, 5000, 0],
    ),
    "no se lee el importe pero sí cantidad y precio": (
        _doc(14000, _r("Empanadas", None, 6, 1500), _r("Cerveza", 5000)),
        [{"Ana": "4", "Beto": "2"}, ("Beto",)], {"NO_SE_LEE"}, [6000, 8000, 0],
    ),
    "aclaración sin precio": (
        _doc(9000, _r("Hamburguesa", 9000), _r("sin cebolla", None)), [("Caro",)], set(), [0, 0, 9000],
    ),
    "invitación de la casa": (
        _doc(9000, _r("Pizza", 9000), _r("Limoncello", 0)), [("Ana", "Beto", "Caro")], set(),
        [3000, 3000, 3000],
    ),
    "no cierra: falta un renglón": (
        _doc(20000, _r("Bife", 12000), _r("Agua", 3000)), [("Ana",), ("Beto",)],
        {"NO_CIERRA"}, [16000, 4000, 0],
    ),
    "por peso no pide unidades": (
        _doc(8500, _r("Asado", 6500, 0.65, 10000), _r("Pan", 2000)), [("Ana", "Beto"), ("Ana", "Beto")],
        set(), [4250, 4250, 0],
    ),
    "sin total": (
        _doc(None, _r("Pizza", 9000), _r("Vino", 6000), total_visible=False), [("Ana",), ("Beto",)],
        {"SIN_TOTAL"}, [9000, 6000, 0],
    ),
    "en dólares con impuesto y propina": (
        _doc(26, _r("Burger", 10), _r("Burger", 10), _r("Tax", 2, tipo="impuesto"),
             _r("Tip", 4, tipo="propina"), moneda="USD", pais="US", moneda_escrita="USD"),
        [("Ana",), ("Beto",)], {"MONEDA_DISTINTA"}, [13, 13, 0],
    ),
    "centavos que no dan justo": (
        _doc(100, _r("Chicle", 100, 1, 100)), [("Ana", "Beto", "Caro")], set(), None,
    ),
}


@pytest.mark.parametrize("nombre", EJEMPLOS)
def test_ejemplo_de_la_foto_al_gasto(sdb, monkeypatch, nombre):
    data, marcas, codigos, esperado = EJEMPLOS[nombre]
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    b = _leer(api, gid, monkeypatch, data)
    assert {a["codigo"] for a in b["avisos"]} == codigos, b["avisos"]
    cuerpo = _cuerpo(b, pids, marcas)

    previa = api.post(f"/division/grupos/{gid}/gastos/calcular", json=cuerpo)
    assert previa.status_code == 200, previa.text
    r = post_gasto(api, gid, cuerpo)
    assert r.status_code == 201, r.text
    partes = _partes(r.json())
    assert partes == _partes(previa.json())
    assert sum(partes) == D(r.json()["total"])
    if esperado is not None:
        assert partes == [D(x) for x in esperado]
    sin_marcar = any(i >= len(marcas) or not marcas[i] for i in range(len(b["consumos"])))
    if nombre != "propina incluida y una cerveza que nadie marcó":
        assert (r.json()["sin_marcar"] is not None) == sin_marcar
    else:
        assert r.json()["sin_marcar"]["texto"] == "Nadie marcó $3.000. Se divide entre todos."


@pytest.mark.parametrize("compartir, debe", [(False, "10000.00"), (True, "8000.00")])
def test_descuento_del_banco_se_puede_compartir(sdb, monkeypatch, compartir, debe):
    """Ana paga 16.000 por algo de 20.000: Beto le debe 10.000, u 8.000 si ella comparte."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    data, marcas, _c, _p = EJEMPLOS["descuento del banco queda para quien pagó"]
    b = _leer(api, gid, monkeypatch, data)
    assert (b["total"], b["total_pagado"]) == ("20000.00", "16000.00")
    ajuste = b["ajuste"] | {"compartir": compartir}
    cuerpo = _cuerpo(b, pids, marcas, ajuste=ajuste)
    previa = api.post(f"/division/grupos/{gid}/gastos/calcular", json=cuerpo).json()
    assert {p["nombre"]: p["queda"] for p in previa["partes"]}["Beto"] == debe
    assert post_gasto(api, gid, cuerpo).status_code == 201


def test_ticket_en_euros_se_convierte_a_lo_que_se_pago(sdb, monkeypatch):
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    b = _leer(api, gid, monkeypatch, _doc(
        50, _r("Paella", 20), _r("Gambas", 25), _r("Servicio", 5, tipo="propina"), moneda="OTRA", **EUR
    ))
    assert b["moneda"] is None and b["moneda_leida"] == "€"
    assert "OTRA_MONEDA" in {a["codigo"] for a in b["avisos"]}
    assert not any("$" in a["texto"] for a in b["avisos"])
    conv = api.post(f"/division/grupos/{gid}/ticket/convertir", json={
        "total": b["total"], "total_pagado": b["total_pagado"], "pagado": "75000",
        "consumos": [c["monto"] for c in b["consumos"]], "extras": [e["monto"] for e in b["extras"]],
    })
    assert conv.status_code == 200, conv.text
    c = conv.json()
    assert (c["total"], c["consumos"], c["extras"]) == ("75000.00", ["30000.00", "37500.00"], ["7500.00"])
    cuerpo = _cuerpo(b, pids, [("Ana",), ("Beto",)], moneda="ARS", total=c["total"])
    for fila, monto in zip(cuerpo["consumos"], c["consumos"]):
        fila["monto"] = monto
    cuerpo["extras"] = [e | {"monto": m} for e, m in zip(cuerpo["extras"], c["extras"])]
    assert sum(_partes(post_gasto(api, gid, cuerpo).json())) == D("75000")


def test_ticket_cargado_por_la_duena_y_marcado_por_cuenta_e_invitado(sdb, monkeypatch):
    """Ana sube la foto sin marcar nada; Caro entra por el link y marca, y lo demás queda entre todos."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    b = _leer(api, gid, monkeypatch, _doc(21000, _r("Pizza", 12000), _r("Cerveza", 9000, 3, 3000)))
    g = post_gasto(api, gid, _cuerpo(b, pids)).json()
    assert _partes(g) == [D(7000)] * 3
    pizza, cerveza = (it["id"] for it in g["items"])

    _lid, tok = crear_link(api, gid, rol="carga")
    cli = cliente_invitado()
    assert entrar_invitado(cli, tok, participante_id=pids["Caro"]).status_code == 200
    r = cli.put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": pizza}, {"item_id": cerveza, "cantidad": "1"}]},
    )
    assert r.status_code == 200, r.text
    # Caro: 12.000 de la pizza + 3.000 de su cerveza + 2.000 de las dos que nadie marcó.
    assert _partes(r.json()) == [D(2000), D(2000), D(17000)]
    assert r.json()["sin_marcar"]["monto"] == "6000.00"
    r = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": pizza}, {"item_id": cerveza, "cantidad": "2"}]},
    )
    assert _partes(r.json()) == [D(12000), D(0), D(9000)]
    assert r.json()["sin_marcar"] is None


def test_una_cerveza_entre_tres_cuenta_como_entera(sdb, monkeypatch):
    """0,33 + 0,33 + 0,33 no deja 0,01 sin marcar, y 0,34 x 3 no da error por pasarse."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    b = _leer(api, gid, monkeypatch, _doc(6000, _r("Cerveza", 6000, 2, 3000)))
    for tercio in ("0.33", "0.34"):
        marca = {"Ana": str(1 + D(tercio)), "Beto": tercio, "Caro": tercio}
        r = post_gasto(api, gid, _cuerpo(b, pids, [marca]))
        assert r.status_code == 201, r.text
        assert r.json()["sin_marcar"] is None and sum(_partes(r.json())) == D(6000)
    r = post_gasto(api, gid, _cuerpo(b, pids, [{"Ana": "2", "Beto": "0.5"}]))
    assert r.status_code == 400


def test_ticket_pagado_con_tarjeta_y_marcado_despues(sdb, monkeypatch):
    """Ana paga con Visa en 3 cuotas y tiene un descuento del banco; al marcar Beto, todo sigue cuadrando."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    data = _doc(
        27000, _r("Bife", 18000), _r("Vino", 12000, 2, 6000),
        _r("Promo Visa", 3000, tipo="descuento", banco=True),
    )
    b = _leer(api, gid, monkeypatch, data)
    assert (b["total"], b["total_pagado"], b["ajuste"]["monto"]) == ("30000.00", "27000.00", "3000.00")
    r = post_gasto(api, gid, _cuerpo(
        b, pids, [("Ana",)], mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3}
    ))
    assert r.status_code == 201, r.text
    g = r.json()
    verificar_invariantes_grupo(sdb, esc["ana"].id, gid)
    antes = gasto_total(sdb, esc["ana"].id, hoy=HOY_FUTURO)
    assert antes == D(18000 + 4000 - 3000)
    r = api.put(f"/division/grupos/{gid}/gastos/{g['id']}", json=_cuerpo(
        b, pids, [("Ana",), {"Beto": "2"}], version=g["version"],
        mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
    ))
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [i["id"] for i in g["items"]]
    verificar_invariantes_grupo(sdb, esc["ana"].id, gid)
    assert gasto_total(sdb, esc["ana"].id, hoy=HOY_FUTURO) == D(18000 - 3000)
    r = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": g["items"][0]["id"]}]},
    )
    assert r.status_code == 200, r.text
    verificar_invariantes_grupo(sdb, esc["ana"].id, gid)
