"""
7.14 D1 — API de gastos, pases hechos, liquidación e idempotencia (GA1-GA12).
"""
from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import event, func, select

from app.models.deuda import Deuda
from app.models.division import (
    GASTO_EN_DUDA,
    GASTO_PENDIENTE,
    PASE_AVISADO,
    PASE_RECHAZADO,
    EventoDivision,
    GastoDivision,
    PaseDivision,
)
from app.models.notificacion import Notificacion
from app.models.transaccion import Transaccion
from app.services.division import errores
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import (
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
)


def _detalle_moneda(grupo_json: dict, moneda: str) -> dict:
    return next(m for m in grupo_json["monedas"] if m["moneda"] == moneda)


def _saldos_por_nombre(moneda_json: dict) -> dict[str, str]:
    return {s["nombre"]: s["saldo"] for s in moneda_json["saldos"]}


def _partes_por_nombre(gasto_json: dict) -> dict[str, str]:
    return {p["nombre"]: p["monto"] for p in gasto_json["partes"]}


def _cargar_g1_g2(api, gid: str, pids: dict[str, str]) -> tuple[dict, dict]:
    r1 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r1.status_code == 201, r1.text
    r2 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": pids["Beto"]}],
        },
    )
    assert r2.status_code == 201, r2.text
    return r1.json(), r2.json()


def test_ga1_cuentas_de_punta_a_punta(sdb, monkeypatch):
    """GA1: G1, G2 en ARS y G3 en USD, saldos y pases sin mezclar monedas."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    g1, g2 = _cargar_g1_g2(api, gid, pids)
    assert g1["turno"] == 0
    assert _partes_por_nombre(g1) == {"Ana": "3333.34", "Beto": "3333.33", "Caro": "3333.33"}
    assert g2["turno"] == 1
    assert _partes_por_nombre(g2) == {"Ana": "1666.66", "Beto": "1666.67", "Caro": "1666.67"}

    det = api.get(f"/division/grupos/{gid}").json()
    ars = _detalle_moneda(det, "ARS")
    assert ars["gastado"] == "15000.00"
    assert _saldos_por_nombre(ars) == {"Ana": "5000.00", "Beto": "0.00", "Caro": "-5000.00"}
    assert ars["pases"] == [
        {
            "de_id": pids["Caro"],
            "de": "Caro",
            "a_id": pids["Ana"],
            "a": "Ana",
            "monto": "5000.00",
        }
    ]

    r3 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Entrada",
            "total": "100",
            "moneda": "USD",
            "pagadores": [{"participante_id": pids["Caro"]}],
            "partes": [
                {"participante_id": pids["Caro"]},
                {"participante_id": pids["Beto"]},
            ],
        },
    )
    assert r3.status_code == 201, r3.text
    assert _partes_por_nombre(r3.json()) == {"Beto": "50.00", "Caro": "50.00"}

    det2 = api.get(f"/division/grupos/{gid}").json()
    assert [m["moneda"] for m in det2["monedas"]] == ["ARS", "USD"]
    assert _detalle_moneda(det2, "ARS") == ars
    usd = _detalle_moneda(det2, "USD")
    assert usd["gastado"] == "100.00"
    assert _saldos_por_nombre(usd) == {"Ana": "0.00", "Beto": "-50.00", "Caro": "50.00"}
    assert usd["pases"] == [
        {
            "de_id": pids["Beto"],
            "de": "Beto",
            "a_id": pids["Caro"],
            "a": "Caro",
            "monto": "50.00",
        }
    ]


def test_ga1_orden_del_grupo_en_partes_enviadas_al_reves(sdb, monkeypatch):
    """El motor recibe las personas en el orden del grupo, aunque partes venga al revés."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    r = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena al revés",
            "total": "10000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Caro"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Ana"]},
            ],
        },
    )
    assert r.status_code == 201, r.text
    assert _partes_por_nombre(r.json()) == {"Ana": "3333.34", "Beto": "3333.33", "Caro": "3333.33"}


def test_ga2_pase_hecho_eliminar_y_restaurar(sdb, monkeypatch):
    """GA2: pase parcial baja saldos; eliminarlo los devuelve; restaurarlo vuelve a bajarlos."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    _cargar_g1_g2(api, gid, pids)

    rp = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "2000"},
    )
    assert rp.status_code == 201, rp.text
    pase = rp.json()
    assert pase["estado"] == "confirmado"
    assert pase["monto"] == "2000.00"

    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars) == {"Ana": "3000.00", "Beto": "0.00", "Caro": "-3000.00"}

    rd = api.delete(f"/division/grupos/{gid}/pases/{pase['id']}")
    assert rd.status_code == 200
    assert rd.json()["eliminado_por"] == "Ana"
    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars) == {"Ana": "5000.00", "Beto": "0.00", "Caro": "-5000.00"}

    rr = api.post(f"/division/grupos/{gid}/pases/{pase['id']}/restaurar")
    assert rr.status_code == 200
    assert rr.json()["eliminado_en"] is None
    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars) == {"Ana": "3000.00", "Beto": "0.00", "Caro": "-3000.00"}


def test_ga3_editar_gasto_versiones_y_sin_cambios(sdb, monkeypatch):
    """GA3: PUT conserva turno, sube versión, no duplica evento sin cambios y frena versión vieja."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    g1, _g2 = _cargar_g1_g2(api, gid, pids)

    cuerpo_edit = {
        "version": 1,
        "descripcion": "Cena",
        "total": "4000",
        "pagadores": [{"participante_id": pids["Ana"]}],
        "partes": [
            {"participante_id": pids["Ana"]},
            {"participante_id": pids["Caro"]},
        ],
    }
    re = api.put(f"/division/grupos/{gid}/gastos/{g1['id']}", json=cuerpo_edit)
    assert re.status_code == 200, re.text
    editado = re.json()
    assert editado["turno"] == 0
    assert editado["version"] == 2
    assert _partes_por_nombre(editado) == {"Ana": "2000.00", "Caro": "2000.00"}

    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars) == {"Ana": "333.34", "Beto": "3333.33", "Caro": "-3666.67"}
    assert [(p["de"], p["a"], p["monto"]) for p in ars["pases"]] == [
        ("Caro", "Beto", "3333.33"),
        ("Caro", "Ana", "333.34"),
    ]

    eventos_antes = api.get(f"/division/grupos/{gid}/historial").json()["total"]
    re_igual = api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={**cuerpo_edit, "version": 2},
    )
    assert re_igual.status_code == 200
    assert re_igual.json()["version"] == 2
    assert api.get(f"/division/grupos/{gid}/historial").json()["total"] == eventos_antes

    re_vieja = api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={**cuerpo_edit, "version": 1, "total": "9000"},
    )
    assert re_vieja.status_code == 409
    assert mensaje_error(re_vieja) == errores.GASTO_CAMBIO
    assert api.get(f"/division/grupos/{gid}/gastos/{g1['id']}").json()["total"] == "4000.00"


def test_ga4_eliminar_restaurar_y_turno_nuevo(sdb, monkeypatch):
    """GA4: eliminar excluye de saldos y lista, bloquea PUT, restaura y cuenta en el turno."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    g1, _g2 = _cargar_g1_g2(api, gid, pids)

    api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "4000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    )

    rd = api.delete(f"/division/grupos/{gid}/gastos/{g1['id']}?version=2")
    assert rd.status_code == 200, rd.text
    assert rd.json()["version"] == 3
    assert rd.json()["eliminado_por"] == "Ana"

    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars) == {"Ana": "-1666.66", "Beto": "3333.33", "Caro": "-1666.67"}

    lista = api.get(f"/division/grupos/{gid}/gastos").json()
    assert lista["total"] == 1
    assert [g["id"] for g in lista["gastos"]] != [g1["id"]]

    lista_con_elim = api.get(f"/division/grupos/{gid}/gastos?eliminados=true").json()
    assert lista_con_elim["total"] == 2
    g1_en_lista = next(g for g in lista_con_elim["gastos"] if g["id"] == g1["id"])
    assert g1_en_lista["eliminado_por"] == "Ana"

    r_put = api.put(
        f"/division/grupos/{gid}/gastos/{g1['id']}",
        json={
            "version": 3,
            "descripcion": "Cena",
            "total": "4000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_put.status_code == 409
    assert mensaje_error(r_put) == errores.GASTO_ELIMINADO

    # Un gasto nuevo creado mientras G1 está eliminado cuenta al eliminado para su turno (turno 2).
    r_nuevo = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Postre",
            "total": "300",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_nuevo.status_code == 201
    assert r_nuevo.json()["turno"] == 2
    # Eliminamos Postre para comparar saldos al restaurar G1 contra GA3 exacto.
    api.delete(f"/division/grupos/{gid}/gastos/{r_nuevo.json()['id']}?version=1")

    rr = api.post(f"/division/grupos/{gid}/gastos/{g1['id']}/restaurar", json={"version": 3})
    assert rr.status_code == 200, rr.text
    ars_rest = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert _saldos_por_nombre(ars_rest) == {"Ana": "333.34", "Beto": "3333.33", "Caro": "-3666.67"}


def test_ga5_por_consumo_con_propina(sdb, monkeypatch):
    """GA5: items con consumo compartido, consumo de todos y propina proporcional."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    r = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Parrilla",
            "total": "12000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "consumos": [
                {
                    "descripcion": "Bife",
                    "monto": "6000",
                    "consumen": [
                        {"participante_id": pids["Ana"]},
                        {"participante_id": pids["Beto"]},
                    ],
                },
                {"descripcion": "Ensalada", "monto": "4000", "consumen": []},
            ],
            "extras": [{"tipo": "propina", "monto": "2000"}],
        },
    )
    assert r.status_code == 201, r.text
    gasto = r.json()
    assert _partes_por_nombre(gasto) == {"Ana": "5200.00", "Beto": "5200.00", "Caro": "1600.00"}
    assert gasto["diferencia"] == "0.00"
    assert [(it["orden"], it["tipo"], it["forma"]) for it in gasto["items"]] == [
        (0, "consumo", "consumo"),
        (1, "consumo", "consumo"),
        (2, "propina", "proporcional"),
    ]


def test_ga6_invitada(sdb, monkeypatch):
    """GA6: invitada (no_paga) queda en 0.00 y su parte la ponen los demás."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    r = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cumple Caro",
            "total": "9000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"], "no_paga": True},
            ],
        },
    )
    assert r.status_code == 201, r.text
    assert _partes_por_nombre(r.json()) == {"Ana": "4500.00", "Beto": "4500.00", "Caro": "0.00"}


def test_ga7_dos_pagadores(sdb, monkeypatch):
    """GA7: dos pagadores con suma exacta anda; mal sumados o sin monto dan PAGOS_NO_SUMAN."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    r_ok = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Super",
            "total": "10000",
            "pagadores": [
                {"participante_id": pids["Ana"], "monto": "7000"},
                {"participante_id": pids["Beto"], "monto": "3000"},
            ],
        },
    )
    assert r_ok.status_code == 201, r_ok.text
    assert [(p["nombre"], p["monto"]) for p in r_ok.json()["pagadores"]] == [
        ("Ana", "7000.00"),
        ("Beto", "3000.00"),
    ]

    for pagadores in (
        [
            {"participante_id": pids["Ana"], "monto": "7000"},
            {"participante_id": pids["Beto"], "monto": "2000"},
        ],
        [
            {"participante_id": pids["Ana"]},
            {"participante_id": pids["Beto"]},
        ],
    ):
        r_err = api.post(
            f"/division/grupos/{gid}/gastos",
            json={"descripcion": "Super", "total": "10000", "pagadores": pagadores},
        )
        assert r_err.status_code == 400
        assert mensaje_error(r_err) == errores.PAGOS_NO_SUMAN


@pytest.mark.parametrize(
    "caso,ruta_tpl,armar_cuerpo,codigo,mensaje",
    [
        (
            "falta_pagador",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {"descripcion": "Cena", "total": "1000", "pagadores": []},
            400,
            errores.FALTA_PAGADOR,
        ),
        (
            "falta_descripcion",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "   ",
                "total": "1000",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            400,
            errores.FALTA_DESCRIPCION,
        ),
        (
            "fecha_futura_gasto",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "fecha": "2026-12-23",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            400,
            errores.FECHA_FUTURA,
        ),
        (
            "categoria_inexistente",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "categoria": "Inventada",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            400,
            errores.CATEGORIA_NO_ESTA,
        ),
        (
            "subcategoria_sistema",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Resumen",
                "total": "1000",
                "categoria": "Banco",
                "subcategoria": "Tarjeta de crédito",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            400,
            errores.CATEGORIA_NO_ESTA,
        ),
        (
            "subcategoria_sin_categoria",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "subcategoria": "Restaurantes",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            400,
            errores.CATEGORIA_NO_ESTA,
        ),
        (
            "persona_dos_veces_partes",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "pagadores": [{"participante_id": p["Ana"]}],
                "partes": [
                    {"participante_id": p["Ana"]},
                    {"participante_id": p["Ana"]},
                ],
            },
            400,
            errores.PERSONA_DOS_VECES,
        ),
        (
            "persona_dos_veces_pagadores",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "pagadores": [
                    {"participante_id": p["Ana"], "monto": "500"},
                    {"participante_id": p["Ana"], "monto": "500"},
                ],
            },
            400,
            errores.PERSONA_DOS_VECES,
        ),
        (
            "persona_dos_veces_consumo",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "modo": "items",
                "pagadores": [{"participante_id": p["Ana"]}],
                "consumos": [
                    {
                        "monto": "1000",
                        "consumen": [
                            {"participante_id": p["Ana"]},
                            {"participante_id": p["Ana"]},
                        ],
                    }
                ],
            },
            400,
            errores.PERSONA_DOS_VECES,
        ),
        (
            "no_existe_persona_otro_grupo",
            "/division/grupos/{gid}/gastos",
            lambda p, otro: {
                "descripcion": "Cena",
                "total": "1000",
                "pagadores": [{"participante_id": otro}],
            },
            404,
            errores.NO_EXISTE_PERSONA,
        ),
        (
            "persona_no_esta_en_partes",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "modo": "items",
                "pagadores": [{"participante_id": p["Ana"]}],
                "partes": [
                    {"participante_id": p["Ana"]},
                    {"participante_id": p["Beto"]},
                ],
                "consumos": [
                    {"monto": "1000", "consumen": [{"participante_id": p["Caro"]}]}
                ],
            },
            400,
            errores.PERSONA_NO_ESTA,
        ),
        (
            "montos_no_suman",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "modo": "montos",
                "pagadores": [{"participante_id": p["Ana"]}],
                "partes": [
                    {"participante_id": p["Ana"], "valor": "400"},
                    {"participante_id": p["Beto"], "valor": "400"},
                ],
            },
            400,
            errores.MONTOS_NO_SUMAN,
        ),
        (
            "porcentaje_no_suma",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "modo": "porcentaje",
                "pagadores": [{"participante_id": p["Ana"]}],
                "partes": [
                    {"participante_id": p["Ana"], "valor": "60"},
                    {"participante_id": p["Beto"], "valor": "20"},
                ],
            },
            400,
            errores.PORCENTAJE_NO_SUMA,
        ),
        (
            "pase_misma_persona",
            "/division/grupos/{gid}/pases",
            lambda p, _o: {"de_id": p["Ana"], "a_id": p["Ana"], "monto": "500"},
            400,
            errores.PASE_MISMA_PERSONA,
        ),
        (
            "fecha_futura_pase",
            "/division/grupos/{gid}/pases",
            lambda p, _o: {
                "de_id": p["Beto"],
                "a_id": p["Ana"],
                "monto": "500",
                "fecha": "2026-12-23",
            },
            400,
            errores.FECHA_FUTURA,
        ),
        (
            "consumos_en_modo_iguales_422",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "modo": "iguales",
                "pagadores": [{"participante_id": p["Ana"]}],
                "consumos": [{"monto": "1000"}],
            },
            422,
            None,
        ),
        (
            "total_cero_422",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "0",
                "pagadores": [{"participante_id": p["Ana"]}],
            },
            422,
            None,
        ),
        (
            "campo_desconocido_422",
            "/division/grupos/{gid}/gastos",
            lambda p, _o: {
                "descripcion": "Cena",
                "total": "1000",
                "pagadores": [{"participante_id": p["Ana"]}],
                "inventado": True,
            },
            422,
            None,
        ),
    ],
)
def test_ga8_errores_y_sin_filas_sueltas(
    sdb, monkeypatch, caso, ruta_tpl, armar_cuerpo, codigo, mensaje
):
    """GA8: cada error responde su código y texto exacto y no deja filas nuevas."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    otro_grupo = crear_grupo_base(api, nombre="Otro", personas=[{"nombre": "Dani"}])
    gid = grupo["id"]
    pids = ids_personas(grupo)
    otro_pid = ids_personas(otro_grupo)["Dani"]

    antes = filas_por_tabla(sdb)
    r = api.post(ruta_tpl.format(gid=gid), json=armar_cuerpo(pids, otro_pid))
    assert r.status_code == codigo, (caso, r.status_code, r.text)
    if mensaje is not None:
        assert mensaje_error(r) == mensaje
    assert filas_por_tabla(sdb) == antes


def test_ga9_idempotencia_en_altas(sdb, monkeypatch):
    """GA9: misma Idempotency-Key repite respuesta sin duplicar; distinto cuerpo da 422."""
    api, _ = crear_cliente(sdb, monkeypatch)

    # Alta de grupo
    cuerpo_g = {"nombre": "Casa", "mi_nombre": "Ana", "personas": [{"nombre": "Beto"}]}
    h_g = {"Idempotency-Key": "idem-grupo-0001"}
    rg1 = api.post("/division/grupos", json=cuerpo_g, headers=h_g)
    rg2 = api.post("/division/grupos", json=cuerpo_g, headers=h_g)
    assert rg1.status_code == rg2.status_code == 201
    assert rg1.json() == rg2.json()
    assert api.post("/division/grupos", json={**cuerpo_g, "nombre": "Otra"}, headers=h_g).status_code == 422

    gid = rg1.json()["id"]
    pids = ids_personas(rg1.json())

    # Alta de gasto
    cuerpo_ga = {
        "descripcion": "Luz",
        "total": "2000",
        "pagadores": [{"participante_id": pids["Ana"]}],
    }
    h_ga = {"Idempotency-Key": "idem-gasto-0001"}
    rga1 = api.post(f"/division/grupos/{gid}/gastos", json=cuerpo_ga, headers=h_ga)
    rga2 = api.post(f"/division/grupos/{gid}/gastos", json=cuerpo_ga, headers=h_ga)
    assert rga1.status_code == rga2.status_code == 201
    assert rga1.json() == rga2.json()
    assert sdb.scalar(select(func.count(GastoDivision.id)).where(GastoDivision.grupo_id == UUID(gid))) == 1
    assert (
        sdb.scalar(
            select(func.count(EventoDivision.id)).where(
                EventoDivision.grupo_id == UUID(gid),
                EventoDivision.tipo == "gasto_cargado",
            )
        )
        == 1
    )
    assert (
        api.post(
            f"/division/grupos/{gid}/gastos",
            json={**cuerpo_ga, "total": "3000"},
            headers=h_ga,
        ).status_code
        == 422
    )

    # Alta de pase
    cuerpo_p = {"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "1000"}
    h_p = {"Idempotency-Key": "idem-pase-0001"}
    rp1 = api.post(f"/division/grupos/{gid}/pases", json=cuerpo_p, headers=h_p)
    rp2 = api.post(f"/division/grupos/{gid}/pases", json=cuerpo_p, headers=h_p)
    assert rp1.status_code == rp2.status_code == 201
    assert rp1.json() == rp2.json()
    assert (
        api.post(
            f"/division/grupos/{gid}/pases",
            json={**cuerpo_p, "monto": "500"},
            headers=h_p,
        ).status_code
        == 422
    )


def test_ga10_estados_gastos_y_pases_en_saldos(sdb, monkeypatch):
    """GA10: en_duda, pendiente y pase rechazado no cuentan; pase avisado sí cuenta."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    g_firme = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Firme", "total": "3000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    g_duda = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Duda", "total": "6000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    g_pend = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Pend", "total": "9000", "pagadores": [{"participante_id": pids["Ana"]}]},
    ).json()
    p_rech = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Beto"], "a_id": pids["Ana"], "monto": "500"},
    ).json()
    p_avis = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "400"},
    ).json()

    gd = sdb.get(GastoDivision, UUID(g_duda["id"]))
    gd.estado = GASTO_EN_DUDA
    gd.duda_por_id = UUID(pids["Ana"])
    sdb.get(GastoDivision, UUID(g_pend["id"])).estado = GASTO_PENDIENTE
    sdb.get(PaseDivision, UUID(p_rech["id"])).estado = PASE_RECHAZADO
    sdb.get(PaseDivision, UUID(p_avis["id"])).estado = PASE_AVISADO
    sdb.commit()

    assert g_firme["total"] == "3000.00"
    ars = _detalle_moneda(api.get(f"/division/grupos/{gid}").json(), "ARS")
    assert ars["gastado"] == "3000.00"
    # Firme: Ana +2000, Beto -1000, Caro -1000. Pase avisado Caro->Ana 400: Ana +1600, Caro -600.
    assert _saldos_por_nombre(ars) == {"Ana": "1600.00", "Beto": "-1000.00", "Caro": "-600.00"}


def test_ga11_no_crea_transacciones_deudas_ni_notificaciones(sdb, monkeypatch):
    """GA11: sin pagos ni cuentas no crea transacciones ni notificaciones (la deuda del grupo sí)."""
    api, _ = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)
    _cargar_g1_g2(api, gid, pids)
    api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Caro"], "a_id": pids["Ana"], "monto": "1000"},
    )
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert sdb.scalar(select(func.count(Deuda.id)).where(Deuda.grupo_division_id == UUID(gid))) == 1
    assert sdb.scalar(select(func.count(Notificacion.id))) == 0


def test_ga12_cantidad_constante_de_consultas(sdb, monkeypatch):
    """GA12: listar gastos (2 vs 12) y listar grupos (1 vs 6) hacen la misma cantidad de queries."""
    api, _ = crear_cliente(sdb, monkeypatch)

    def _contar(fn):
        sdb.expire_all()
        consultas: list[str] = []

        def _oír(_con, _cur, sentencia, *_resto):
            consultas.append(sentencia)

        event.listen(sdb.get_bind(), "before_cursor_execute", _oír)
        try:
            r = fn()
        finally:
            event.remove(sdb.get_bind(), "before_cursor_execute", _oír)
        assert r.status_code == 200, r.text
        return len(consultas)

    grupo = crear_grupo_base(api, nombre="G1")
    gid = grupo["id"]
    pids = ids_personas(grupo)

    for i in range(2):
        api.post(
            f"/division/grupos/{gid}/gastos",
            json={"descripcion": f"Gasto {i}", "total": "100", "pagadores": [{"participante_id": pids["Ana"]}]},
        )
    q_gastos_2 = _contar(lambda: api.get(f"/division/grupos/{gid}/gastos"))

    for i in range(2, 12):
        api.post(
            f"/division/grupos/{gid}/gastos",
            json={"descripcion": f"Gasto {i}", "total": "100", "pagadores": [{"participante_id": pids["Ana"]}]},
        )
    q_gastos_12 = _contar(lambda: api.get(f"/division/grupos/{gid}/gastos"))
    assert q_gastos_2 == q_gastos_12

    q_grupos_1 = _contar(lambda: api.get("/division/grupos"))
    for i in range(2, 7):
        g_extra = crear_grupo_base(api, nombre=f"G{i}")
        p_extra = ids_personas(g_extra)
        api.post(
            f"/division/grupos/{g_extra['id']}/gastos",
            json={"descripcion": "Algo", "total": "300", "pagadores": [{"participante_id": p_extra["Ana"]}]},
        )
    q_grupos_6 = _contar(lambda: api.get("/division/grupos"))
    assert q_grupos_1 == q_grupos_6
