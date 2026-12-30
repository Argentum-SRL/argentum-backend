"""
7.14 D2 (elige p2, E3) — Varios medios de pago en un gasto (planear_medios y ME1-ME12).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select

from app.models.cuota import Cuota
from app.models.deuda import Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision
from app.models.transaccion import Transaccion
from app.schemas.transaccion import TransaccionUpdate
from app.services import cuotas_service, transaccion_service
from app.services.division import errores
from app.services.division.anotar_medios import planear_medios
from tests.division.ayuda_anotar import (
    VENCE,
    CERO,
    D,
    HOY,
    armar_escenario,
    crear_gasto_suelto,
    gasto_total,
    numeros,
    post_gasto,
    saldo_cuenta,
    verificar_invariantes_grupo,
    sacar_todo,
)
from tests.division.ayuda_grupos import mensaje_error

FUTURO = date(2027, 6, 1)


def _cena_me1(esc: dict, **extra) -> dict:
    cuerpo = {
        "descripcion": "Cena",
        "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mis_pagos": [
            {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "6000"},
            {"cuenta_id": str(esc["banco"].id), "monto": "3000"},
        ],
        **extra,
    }
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def test_planear_medios_funcion_pura():
    """Función pura planear_medios: 1 medio, varios, sin anotar, D < 0, reintegro y descuento."""
    # Un solo medio da exactamente el D de hoy.
    p1 = planear_medios([D("10000")], D("10000"), D("6666.66"))
    assert (p1.costos, p1.pares, p1.descuento_de_mas) == ((D("3333.34"),), (D("6666.66"),), CERO)

    # Puso menos que su parte (D < 0): todo lo que puso es costo suyo, también con resto sin anotar.
    p_neg = planear_medios([D("1500")], D("2000"), D("-1000"))
    assert (p_neg.costos, p_neg.pares, p_neg.descuento_de_mas) == ((D("1500.00"),), (CERO,), CERO)

    # Reintegro de 6000 en un medio de 5000: ese queda en 0 y los 1000 de más bajan el otro.
    p_rei = planear_medios([D("5000"), D("4000")], D("9000"), D("2000"), D("6000"), 0)
    assert (p_rei.costos, p_rei.pares) == ((CERO, D("1000.00")), (CERO, D("2000.00")))
    # Si los otros medios no alcanzan, nada queda en negativo.
    p_res = planear_medios([D("5000")], D("9000"), D("2000"), D("6000"), 0)
    assert (p_res.costos, p_res.pares) == ((CERO,), (CERO,))
    p_dos = planear_medios([D("5000"), D("500")], D("9000"), D("2000"), D("6000"), 0)
    assert (p_dos.costos, p_dos.pares) == ((CERO, CERO), (CERO, CERO))

    # ME1: 6000 y 3000 -> costos 2000 y 1000, pares 4000 y 2000.
    p2 = planear_medios([D("6000"), D("3000")], D("9000"), D("6000"))
    assert p2.costos == (D("2000.00"), D("1000.00"))
    assert p2.pares == (D("4000.00"), D("2000.00"))

    # ME2: resto sin anotar se toma primero de lo prestado.
    p3 = planear_medios([D("6000")], D("9000"), D("6000"))
    assert (p3.costos, p3.pares) == ((D("3000.00"),), (D("3000.00"),))
    p4 = planear_medios([D("2000")], D("9000"), D("6000"))
    assert (p4.costos, p4.pares) == ((D("2000.00"),), (D("0.00"),))

    # ME6: D < 0 -> todo lo puesto es costo mío, pares en 0.
    p5 = planear_medios([D("1500"), D("500")], D("2000"), D("-1000"))
    assert (p5.costos, p5.pares) == ((D("1500.00"), D("500.00")), (CERO, CERO))

    # ME7 repartido: 900 en compra 0 -> N = [5100, 3000], C = 2700 -> costos [1700, 1000].
    p6 = planear_medios([D("6000"), D("3000")], D("9000"), D("5400"), D("900"), 0)
    assert (p6.costos, p6.pares) == ((D("1700.00"), D("1000.00")), (D("3400.00"), D("2000.00")))

    # AJ4: descuento sin compartir pasa mi parte -> costo 0, par = 5000, de_mas = 1000.
    p7 = planear_medios([D("5000")], D("5000"), D("6000"))
    assert (p7.costos, p7.pares, p7.descuento_de_mas) == ((CERO,), (D("5000.00"),), D("1000.00"))

    # Sin compras o suma N == 0 no falla.
    assert planear_medios([], D("9000"), D("6000")).pares == ()
    p8 = planear_medios([D("1000")], D("1000"), CERO, D("1000"), 0)
    assert (p8.costos, p8.pares) == ((CERO,), (CERO,))


def test_me1_visa_y_banco_un_solo_movimiento_deuda(sdb, monkeypatch):
    """ME1: Cena 9000 con Visa 1 pago 6000 y Banco 3000 -> gasto 3000, Te deben 6000, Banco -3000."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_me1(esc)

    ma = g["mi_anotacion"]
    assert ma["estado"] == "anotado"
    assert ma["sin_anotar"] == "0.00"
    assert len(ma["pagos"]) == 2
    assert [p["monto"] for p in ma["pagos"]] == ["6000.00", "3000.00"]
    assert ma["transaccion_id"] == ma["pagos"][0]["transaccion_id"]
    assert ma["cuenta_id"] == ma["pagos"][0]["cuenta_id"]

    # Hoy cuenta lo del Banco; lo de la Visa, al vencer el resumen.
    assert numeros(sdb, esc) == (D("-3000.00"), D("1000.00"), CERO, D("6000.00"), CERO)
    assert numeros(sdb, esc, hoy=VENCE) == (D("-3000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    # Un solo movimiento de deuda de 6000 en medio 0.
    movs = sdb.scalars(select(MovimientoDeuda)).all()
    assert len(movs) == 1 and Decimal(str(movs[0].monto_capital)).quantize(D("0.01")) == D("6000.00")

    # Gasto por compra: Visa 6000 - 4000 = 2000; Banco 3000 - 2000 = 1000.
    tx0 = sdb.get(Transaccion, UUID(ma["pagos"][0]["transaccion_id"]))
    tx1 = sdb.get(Transaccion, UUID(ma["pagos"][1]["transaccion_id"]))
    esp0 = sdb.scalar(
        select(func.sum(Transaccion.monto)).where(Transaccion.reintegro_de_id == tx0.id)
    )
    esp1 = sdb.scalar(
        select(func.sum(Transaccion.monto)).where(Transaccion.reintegro_de_id == tx1.id)
    )
    assert Decimal(str(tx0.monto + esp0)).quantize(D("0.01")) == D("2000.00")
    assert Decimal(str(tx1.monto + esp1)).quantize(D("0.01")) == D("1000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_me2_resto_sin_anotar(sdb, monkeypatch):
    """ME2: Banco 6000 + resto -> (-6000, 3000, 0, 6000, 0); Banco 2000 + resto -> (-2000, 2000, 0, 6000, 0)."""
    esc1 = armar_escenario(sdb, monkeypatch)
    r1 = post_gasto(
        esc1["api"],
        esc1["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc1["pids"]["Ana"]}],
            "mis_pagos": [{"cuenta_id": str(esc1["banco"].id), "monto": "6000"}],
            "resto_sin_anotar": True,
        },
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["mi_anotacion"]["sin_anotar"] == "3000.00"
    assert numeros(sdb, esc1) == (D("-6000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc1["ana"].id, esc1["gid"])

    esc2 = armar_escenario(sdb, monkeypatch)
    r2 = post_gasto(
        esc2["api"],
        esc2["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc2["pids"]["Ana"]}],
            "mis_pagos": [{"cuenta_id": str(esc2["banco"].id), "monto": "2000"}],
            "resto_sin_anotar": True,
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["mi_anotacion"]["sin_anotar"] == "7000.00"
    assert numeros(sdb, esc2) == (D("-2000.00"), D("2000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])


def test_me3_medios_no_suman_y_validaciones_422(sdb, monkeypatch):
    """ME3: 6000 sin resto o 6000+4000 -> MEDIOS_NO_SUMAN; combinaciones inválidas -> 422."""
    esc = armar_escenario(sdb, monkeypatch)
    base = {
        "descripcion": "Cena",
        "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
    }
    r1 = post_gasto(
        esc["api"],
        esc["gid"],
        {**base, "mis_pagos": [{"cuenta_id": str(esc["banco"].id), "monto": "6000"}]},
    )
    assert (r1.status_code, mensaje_error(r1)) == (400, errores.MEDIOS_NO_SUMAN)

    r2 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            **base,
            "mis_pagos": [
                {"cuenta_id": str(esc["banco"].id), "monto": "6000"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "4000"},
            ],
        },
    )
    assert (r2.status_code, mensaje_error(r2)) == (400, errores.MEDIOS_NO_SUMAN)

    tx = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "4500")
    for malo in (
        {
            **base,
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
            "mis_pagos": [{"cuenta_id": str(esc["banco"].id), "monto": "9000"}],
        },
        {
            **base,
            "mis_pagos": [
                {"transaccion_id": str(tx.id), "monto": "4500"},
                {"transaccion_id": str(tx.id), "monto": "4500"},
            ],
        },
        {
            **base,
            "anotar": False,
            "mis_pagos": [{"cuenta_id": str(esc["banco"].id), "monto": "9000"}],
        },
        {**base, "mis_pagos": []},
    ):
        assert post_gasto(esc["api"], esc["gid"], malo).status_code == 422, malo


def test_me4_dos_gastos_sueltos_y_pago_chico(sdb, monkeypatch):
    """ME4: enganchar 5000 + 4000 -> (-9000, 3000, 0, 6000, 0) y eliminar los deja igual; 5000 solo -> PAGO_CHICO."""
    esc = armar_escenario(sdb, monkeypatch)
    tx5 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", HOY, "Parte 1")
    tx4 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "4000", HOY, "Parte 2")
    cols5 = {c.name: getattr(tx5, c.name) for c in Transaccion.__table__.columns}
    cols4 = {c.name: getattr(tx4, c.name) for c in Transaccion.__table__.columns}

    r_chico = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"transaccion_id": str(tx5.id)},
        },
    )
    assert (r_chico.status_code, mensaje_error(r_chico)) == (400, errores.PAGO_CHICO)
    assert errores.PAGO_CHICO == (
        "Ese movimiento es por menos de lo que pusiste. Sumá otro o dejá el resto sin anotar."
    )

    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mis_pagos": [
                {"transaccion_id": str(tx5.id), "monto": "5000"},
                {"transaccion_id": str(tx4.id), "monto": "4000"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    rd = esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{r.json()['id']}?version=1")
    assert rd.status_code == 200, rd.text
    sdb.expire_all()
    assert {c.name: getattr(sdb.get(Transaccion, tx5.id), c.name) for c in Transaccion.__table__.columns} == cols5
    assert {c.name: getattr(sdb.get(Transaccion, tx4.id), c.name) for c in Transaccion.__table__.columns} == cols4
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_me5_editar_total_descripcion_orden_y_categoria(sdb, monkeypatch):
    """ME5: editar total -> MEDIOS_NO_SUMAN; solo descripción conserva ids; cambiar orden anda."""
    esc = armar_escenario(sdb, monkeypatch)
    tx5 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", HOY, "P1")
    tx4 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "4000", HOY, "P2")

    g = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mis_pagos": [
                {"transaccion_id": str(tx5.id), "monto": "5000"},
                {"transaccion_id": str(tx4.id), "monto": "4000"},
            ],
        },
    ).json()

    # Editar total a 12000 sin mandar pagos -> MEDIOS_NO_SUMAN.
    r_err = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert (r_err.status_code, mensaje_error(r_err)) == (400, errores.MEDIOS_NO_SUMAN)

    # Cambiar solo descripción conserva las compras (mismos ids).
    r_desc = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={
            "version": 1,
            "descripcion": "Cena grande",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_desc.status_code == 200, r_desc.text
    assert [p["transaccion_id"] for p in r_desc.json()["mi_anotacion"]["pagos"]] == [
        str(tx5.id),
        str(tx4.id),
    ]

    # Cambiar el orden de los dos enganchados anda sin subir versión.
    r_ord = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={
            "version": 2,
            "descripcion": "Cena grande",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mis_pagos": [
                {"transaccion_id": str(tx4.id), "monto": "4000"},
                {"transaccion_id": str(tx5.id), "monto": "5000"},
            ],
        },
    )
    assert r_ord.status_code == 200, r_ord.text
    assert r_ord.json()["version"] == 2
    assert [p["transaccion_id"] for p in r_ord.json()["mi_anotacion"]["pagos"]] == [
        str(tx4.id),
        str(tx5.id),
    ]
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # En compras creadas, cambiar la descripción conserva los ids y cambiar categoría de una no pisa la otra.
    esc2 = armar_escenario(sdb, monkeypatch)
    g2 = _cena_me1(esc2, categoria="Gastronomía")
    ids_antes = [p["transaccion_id"] for p in g2["mi_anotacion"]["pagos"]]
    cat_banco_antes = sdb.get(Transaccion, UUID(ids_antes[1])).categoria_id
    cat_transp = esc2["cats"]["transporte"]["categoria"].id
    transaccion_service.actualizar_transaccion(
        sdb, esc2["ana"].id, UUID(ids_antes[0]), TransaccionUpdate(categoria_id=cat_transp), commit=True
    )
    r_cat = esc2["api"].put(
        f"/division/grupos/{esc2['gid']}/gastos/{g2['id']}",
        json={
            "version": 1,
            "descripcion": "Cena editada",
            "categoria": "Gastronomía",
            "total": "9000",
            "pagadores": [{"participante_id": esc2["pids"]["Ana"]}],
        },
    )
    assert r_cat.status_code == 200, r_cat.text
    assert [p["transaccion_id"] for p in r_cat.json()["mi_anotacion"]["pagos"]] == ids_antes
    sdb.expire_all()
    assert sdb.get(Transaccion, UUID(ids_antes[0])).categoria_id == cat_transp
    assert sdb.get(Transaccion, UUID(ids_antes[1])).categoria_id == cat_banco_antes


def test_me6_dos_pagadores_con_varios_medios_delta_negativo(sdb, monkeypatch):
    """ME6: Ana puso 2000 (Banco 1500 + Visa 500) y Beto 7000 -> D=-1000: gasto 3000, Debés 1000."""
    esc = armar_escenario(sdb, monkeypatch)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [
                {"participante_id": esc["pids"]["Ana"], "monto": "2000"},
                {"participante_id": esc["pids"]["Beto"], "monto": "7000"},
            ],
            "mis_pagos": [
                {"cuenta_id": str(esc["banco"].id), "monto": "1500"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "500"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    assert numeros(sdb, esc, hoy=VENCE) == (D("-1500.00"), D("3000.00"), CERO, CERO, D("1000.00"))
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_me7_reintegro_propio_y_repartido_en_varios_medios(sdb, monkeypatch):
    """ME7: ME1 + reintegro propio 4000 en Visa -> gasto 0, ingreso 1000; repartido 900 -> 2700 y 5400."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_me1(esc)
    visa_tx_id = g["mi_anotacion"]["pagos"][0]["transaccion_id"]

    # transaccion_id ajena al gasto -> REINTEGRO_SIN_PAGO.
    otra = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000")
    r_mal = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "1000", "repartir": False, "transaccion_id": str(otra.id)},
    )
    assert (r_mal.status_code, mensaje_error(r_mal)) == (400, errores.REINTEGRO_SIN_PAGO)
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, otra.id, commit=True)

    # Monto que no entra en ninguna compra -> REINTEGRO_YA_USADO.
    r_grande = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "7000", "repartir": False},
    )
    assert (r_grande.status_code, mensaje_error(r_grande)) == (400, errores.REINTEGRO_YA_USADO)

    # Reintegro propio de 4000 en Visa -> gasto 0, ingreso 1000.
    r_prop = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "4000", "repartir": False, "transaccion_id": visa_tx_id},
    )
    assert r_prop.status_code == 200, r_prop.text
    assert r_prop.json()["reintegro"]["de_mas"] == "1000.00"
    assert numeros(sdb, esc, hoy=VENCE) == (D("-3000.00"), CERO, D("1000.00"), D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Pasar a repartido de 900 (sin transaccion_id elige Visa) -> mi_parte 2700, Te deben 5400, gasto 2700.
    r_rep = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro",
        json={"version": 1, "monto": "900", "repartir": True},
    )
    assert r_rep.status_code == 200, r_rep.text
    assert r_rep.json()["mi_parte"] == "2700.00"
    assert numeros(sdb, esc, hoy=VENCE) == (D("-3000.00"), D("2700.00"), CERO, D("5400.00"), CERO)
    anot0 = sdb.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == UUID(g["id"]), AnotacionDivision.medio == 0
        )
    ).scalar_one()
    assert (anot0.datos_pago or {}).get("recibe_reintegro") is True
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_me8_ciclo_vida_borrado_y_cuotas_con_varios_medios(sdb, monkeypatch):
    """ME8: eliminar/restaurar, anotar false/true, borrar sacar/dejar y prepagar/adelantar en 3 cuotas."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_me1(esc)
    esperado = numeros(sdb, esc)

    # Eliminar y restaurar.
    assert esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{g['id']}?version=1").status_code == 200
    assert numeros(sdb, esc) == (CERO,) * 5
    assert esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/restaurar", json={"version": 2}
    ).status_code == 200
    assert numeros(sdb, esc) == esperado
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # anotar false y true.
    assert esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/mi-anotacion", json={"anotar": False}
    ).status_code == 200
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("6000.00"), CERO)
    assert esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}/mi-anotacion", json={"anotar": True}
    ).status_code == 200
    assert numeros(sdb, esc) == esperado
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Sacar todo -> 0.
    sacar_todo(sdb, esc)
    assert numeros(sdb, esc) == (CERO,) * 5
    assert sdb.scalar(select(func.count(Transaccion.id)).where(Transaccion.usuario_id == esc["ana"].id)) == 0
    assert sdb.scalar(select(func.count(Deuda.id)).where(Deuda.usuario_id == esc["ana"].id)) == 0

    # Borrar con dejar -> números intactos y todo se puede eliminar después.
    esc2 = armar_escenario(sdb, monkeypatch)
    g2 = _cena_me1(esc2)
    antes2 = numeros(sdb, esc2)
    assert esc2["api"].delete(f"/division/grupos/{esc2['gid']}?version=1").status_code == 204
    assert numeros(sdb, esc2) == antes2
    for pago in g2["mi_anotacion"]["pagos"]:
        assert esc2["api"].delete(f"/transacciones/{pago['transaccion_id']}").status_code in (200, 204)
    deuda_id = sdb.scalar(select(Deuda.id).where(Deuda.usuario_id == esc2["ana"].id))
    assert esc2["api"].delete(f"/deudas/{deuda_id}").status_code in (200, 204)
    assert numeros(sdb, esc2) == (CERO,) * 5

    # Con Visa en 3 cuotas + Banco 3000: adelantar y prepagar realinean solo los pares de Visa.
    esc3 = armar_escenario(sdb, monkeypatch)
    r3 = post_gasto(
        esc3["api"],
        esc3["gid"],
        {
            "descripcion": "Hotel",
            "total": "9000",
            "pagadores": [{"participante_id": esc3["pids"]["Ana"]}],
            "mis_pagos": [
                {"tarjeta_id": str(esc3["visa"].id), "cuotas": 3, "monto": "6000"},
                {"cuenta_id": str(esc3["banco"].id), "monto": "3000"},
            ],
        },
    )
    assert r3.status_code == 201, r3.text
    visa_id = UUID(r3.json()["mi_anotacion"]["pagos"][0]["transaccion_id"])
    banco_id = UUID(r3.json()["mi_anotacion"]["pagos"][1]["transaccion_id"])
    compra_visa = sdb.get(Transaccion, visa_id)
    espejo_banco_antes = sdb.scalar(
        select(Transaccion.fecha).where(
            Transaccion.reintegro_de_id == banco_id, Transaccion.tipo_espejo == "parte"
        )
    )
    cuotas_service.adelantar_grupo(
        sdb, compra_visa.grupo_cuotas_id, esc3["ana"].id, commit=True
    )
    sdb.expire_all()
    primer_venc = sdb.scalar(
        select(Cuota.fecha_vencimiento)
        .where(Cuota.grupo_id == compra_visa.grupo_cuotas_id)
        .order_by(Cuota.numero_cuota)
    )
    espejos_adel = sdb.scalars(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == visa_id, Transaccion.tipo_espejo == "parte"
        )
    ).all()
    assert len(espejos_adel) == 3 and all(e.fecha == primer_venc for e in espejos_adel)
    assert (
        sdb.scalar(
            select(Transaccion.fecha).where(
                Transaccion.reintegro_de_id == banco_id, Transaccion.tipo_espejo == "parte"
            )
        )
        == espejo_banco_antes
    )
    cuotas_service.prepagar_grupo(
        sdb, compra_visa.grupo_cuotas_id, esc3["ana"].id, esc3["banco"].id, commit=True
    )
    sdb.expire_all()
    espejos_visa = sdb.scalars(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == visa_id, Transaccion.tipo_espejo == "parte"
        )
    ).all()
    assert len(espejos_visa) == 3 and all(e.fecha == HOY for e in espejos_visa)
    espejo_banco_despues = sdb.scalar(
        select(Transaccion.fecha).where(
            Transaccion.reintegro_de_id == banco_id, Transaccion.tipo_espejo == "parte"
        )
    )
    assert espejo_banco_despues == espejo_banco_antes
    assert gasto_total(sdb, esc3["ana"].id, hoy=FUTURO) == D("3000.00")
    assert saldo_cuenta(sdb, esc3["banco"].id) == D("-9000.00")
    verificar_invariantes_grupo(sdb, esc3["ana"].id, esc3["gid"])


def test_me9_prepagada_con_varios_medios_no_cuenta_dos_veces(sdb, monkeypatch):
    """ME9: Banco 3000 y Visa 6000 en 3 cuotas, prepagada; eliminar y restaurar no duplica nada."""
    esc = armar_escenario(sdb, monkeypatch)
    ruta = f"/division/grupos/{esc['gid']}/gastos"
    g = _cena_me1(esc, mis_pagos=[
        {"cuenta_id": str(esc["banco"].id), "monto": "3000"},
        {"tarjeta_id": str(esc["visa"].id), "cuotas": 3, "monto": "6000"},
    ])
    visa = sdb.get(Transaccion, UUID(g["mi_anotacion"]["pagos"][1]["transaccion_id"]))
    cuotas_service.prepagar_grupo(
        sdb, visa.grupo_cuotas_id, esc["ana"].id, esc["banco"].id, commit=True
    )
    assert esc["api"].delete(f"{ruta}/{g['id']}?version=1").status_code == 200
    r = esc["api"].post(f"{ruta}/{g['id']}/restaurar", json={"version": 2})
    assert r.status_code == 200, r.text
    assert r.json()["mi_anotacion"]["estado"] == "falta_pago"
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Crear otra compra contaría dos veces lo prepagado, también si se pide como un solo pago.
    banco = str(esc["banco"].id)
    for pago in (
        {"mi_pago": {"cuenta_id": banco}},
        {"mis_pagos": [{"cuenta_id": banco, "monto": "3000"}, {"cuenta_id": banco, "monto": "6000"}]},
    ):
        r_dup = esc["api"].put(f"{ruta}/{g['id']}/mi-anotacion", json={"anotar": True, **pago})
        assert (r_dup.status_code, mensaje_error(r_dup)) == (400, errores.PAGO_YA_PREPAGADO)
        sdb.rollback()

    # Con el movimiento que la prepagó como uno de los medios, queda todo anotado.
    prepago_id = sdb.scalars(
        select(AnotacionDivision.datos_pago).where(
            AnotacionDivision.gasto_id == UUID(g["id"]), AnotacionDivision.medio == 1
        )
    ).one()["prepago_id"]
    r_ok = esc["api"].put(f"{ruta}/{g['id']}/mi-anotacion", json={"anotar": True, "mis_pagos": [
        {"cuenta_id": banco, "monto": "3000"}, {"transaccion_id": prepago_id, "monto": "6000"},
    ]})
    assert r_ok.status_code == 200, r_ok.text
    assert gasto_total(sdb, esc["ana"].id, hoy=FUTURO) == D("3000.00")
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-9000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_me10_grupo_borrado_eliminar_una_compra_rehace_lo_que_sobro(sdb, monkeypatch):
    """ME10: ME1 con reintegro de 4000 en Visa y el grupo borrado: cada compra se va con lo suyo."""
    for primero, gasto, ingreso in ((0, "1000.00", CERO), (1, CERO, D("2000.00"))):
        esc = armar_escenario(sdb, monkeypatch)
        g = _cena_me1(esc)
        pagos = g["mi_anotacion"]["pagos"]
        r = esc["api"].post(f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro", json={
            "version": 1, "monto": "4000", "transaccion_id": pagos[0]["transaccion_id"],
        })
        assert r.status_code == 200, r.text
        assert numeros(sdb, esc, hoy=VENCE)[1:3] == (CERO, D("1000.00"))
        url = f"/division/grupos/{esc['gid']}?version=1"
        assert esc["api"].delete(url).status_code == 204
        tx_id = pagos[primero]["transaccion_id"]
        assert esc["api"].delete(f"/transacciones/{tx_id}").status_code in (200, 204)
        assert numeros(sdb, esc, hoy=VENCE)[1:3] == (D(str(gasto)), ingreso), primero


def test_me11_eliminar_la_deuda_se_lleva_lo_que_sobro_de_otro_medio(sdb, monkeypatch):
    """ME11: sin la compra del medio 0, eliminar la deuda no deja suelto lo que sobró."""
    esc = armar_escenario(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    g = _cena_me1(esc, mis_pagos=[
        {"cuenta_id": str(esc["banco"].id), "monto": "3000"},
        {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "6000"},
    ])
    banco_tx, visa_tx = (p["transaccion_id"] for p in g["mi_anotacion"]["pagos"])
    r = api.post(f"/division/grupos/{gid}/gastos/{g['id']}/reintegro", json={
        "version": 1, "monto": "4000", "transaccion_id": visa_tx,
    })
    assert r.status_code == 200, r.text
    assert api.delete(f"/division/grupos/{gid}?version=1").status_code == 204
    assert api.delete(f"/transacciones/{banco_tx}").status_code in (200, 204)
    assert numeros(sdb, esc, hoy=VENCE)[1:3] == (CERO, D("2000.00"))
    deuda_id = sdb.scalar(select(Deuda.id).where(Deuda.usuario_id == esc["ana"].id))
    assert api.delete(f"/deudas/{deuda_id}").status_code in (200, 204)
    # Queda la compra de 6000 con su reintegro de 4000.
    assert numeros(sdb, esc, hoy=VENCE)[1:] == (D("2000.00"), CERO, CERO, CERO)


def test_me12_reintegro_repartido_mayor_que_lo_puesto_con_ese_medio(sdb, monkeypatch):
    """ME12: Cena con 5000 de un pago de 8000 y 4000 del Banco; al pago le entran 6000 repartidos."""
    esc = armar_escenario(sdb, monkeypatch)
    pago = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "8000")
    g = _cena_me1(esc, mis_pagos=[
        {"transaccion_id": str(pago.id), "monto": "5000"},
        {"cuenta_id": str(esc["banco"].id), "monto": "4000"},
    ])
    r = esc["api"].post(f"/division/grupos/{esc['gid']}/gastos/{g['id']}/reintegro", json={
        "version": 1, "monto": "6000", "repartir": True, "transaccion_id": str(pago.id),
    })
    assert r.status_code == 200, r.text
    # Mi parte (1000) y los 3000 del pago que no eran de la Cena.
    assert numeros(sdb, esc) == (D("-6000.00"), D("4000.00"), CERO, D("2000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
