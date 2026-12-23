"""
7.14 D2 (elige, E2) — Elegir por grupo y por gasto si anotar en mis cuentas (EL1-EL9).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy import func, select

from app.models.deuda import Deuda
from app.models.division import AnotacionDivision, EventoDivision
from app.models.transaccion import Transaccion
from app.services import cuotas_service
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    cargar_cena,
    cargar_pase,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    gasto_total,
    numeros,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error

FUTURO = date(2027, 6, 1)


def _cena_9000(esc: dict, **extra) -> dict:
    cuerpo = {
        "descripcion": "Cena",
        "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        **extra,
    }
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def _nafta_6000(esc: dict, **extra) -> dict:
    cuerpo = {
        "descripcion": "Nafta",
        "total": "6000",
        "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        **extra,
    }
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def _preferencia(esc: dict, anotar: str, anotado: str | None = None):
    cuerpo = {"anotar": anotar}
    if anotado is not None:
        cuerpo["anotado"] = anotado
    return esc["api"].patch(f"/division/grupos/{esc['gid']}/mi-anotacion", json=cuerpo)


def _mi_anotacion(esc: dict, gasto_id: str, anotar: bool, mi_pago: dict | None = None):
    cuerpo: dict = {"anotar": anotar}
    if mi_pago is not None:
        cuerpo["mi_pago"] = mi_pago
    return esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{gasto_id}/mi-anotacion", json=cuerpo
    )


def _eventos(sdb, gid: str) -> int:
    return int(
        sdb.scalar(
            select(func.count(EventoDivision.id)).where(EventoDivision.grupo_id == UUID(gid))
        )
        or 0
    )


def test_el1_siempre_por_defecto_no_cambia_nada(sdb, monkeypatch):
    """EL1: sin tocar nada queda 'siempre', por_decidir 0 y los gastos se anotan como hoy."""
    esc = armar_escenario(sdb, monkeypatch)
    det = esc["api"].get(f"/division/grupos/{esc['gid']}").json()
    assert (det["mi_anotar"], det["por_decidir"]) == ("siempre", 0)
    cargar_cena(esc, total="9000")
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el2_preguntar_decidir_soltar_y_volver(sdb, monkeypatch):
    """EL2: preguntar -> por_decidir -> anotar con Banco -> false -> true (vuelve desde Banco)."""
    esc = armar_escenario(sdb, monkeypatch)
    evs_0 = _eventos(sdb, esc["gid"])
    r_p = _preferencia(esc, "preguntar")
    assert r_p.status_code == 200
    assert (r_p.json()["mi_anotar"], r_p.json()["version"]) == ("preguntar", 1)
    assert _eventos(sdb, esc["gid"]) == evs_0

    cena = _cena_9000(esc)
    assert cena["mi_anotacion"]["estado"] == "por_decidir"
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("6000.00"), CERO)
    assert esc["api"].get(f"/division/grupos/{esc['gid']}").json()["por_decidir"] == 1
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    evs_1 = _eventos(sdb, esc["gid"])
    r1 = _mi_anotacion(esc, cena["id"], True, {"cuenta_id": str(esc["banco"].id)})
    assert r1.status_code == 200, r1.text
    assert r1.json()["mi_anotacion"]["estado"] == "anotado"
    assert r1.json()["version"] == cena["version"]
    assert _eventos(sdb, esc["gid"]) == evs_1
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    assert esc["api"].get(f"/division/grupos/{esc['gid']}").json()["por_decidir"] == 0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r2 = _mi_anotacion(esc, cena["id"], False)
    assert r2.status_code == 200 and r2.json()["mi_anotacion"]["estado"] == "solo_deuda"
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r3 = _mi_anotacion(esc, cena["id"], True)
    assert r3.status_code == 200 and r3.json()["mi_anotacion"]["estado"] == "anotado"
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Gasto eliminado -> 409 GASTO_ELIMINADO.
    assert (
        esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}?version=1").status_code
        == 200
    )
    r_el = _mi_anotacion(esc, cena["id"], False)
    assert (r_el.status_code, mensaje_error(r_el)) == (409, errores.GASTO_ELIMINADO)


def test_el3_preguntar_con_mi_pago_y_nafta_que_pago_otro(sdb, monkeypatch):
    """EL3: en preguntar, Cena con mi_pago anota directo; Nafta queda por_decidir y al anotar suma gasto."""
    esc = armar_escenario(sdb, monkeypatch)
    assert _preferencia(esc, "preguntar").status_code == 200

    cena = _cena_9000(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    assert cena["mi_anotacion"]["estado"] == "anotado"
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Grupo limpio en preguntar para ver Debés 2000 sin gasto con Nafta.
    esc2 = armar_escenario(sdb, monkeypatch)
    assert _preferencia(esc2, "preguntar").status_code == 200
    nafta = _nafta_6000(esc2)
    assert nafta["mi_anotacion"]["estado"] == "por_decidir"
    assert numeros(sdb, esc2) == (CERO, CERO, CERO, CERO, D("2000.00"))
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])

    r = _mi_anotacion(esc2, nafta["id"], True)
    assert r.status_code == 200 and r.json()["mi_anotacion"]["estado"] == "anotado"
    assert numeros(sdb, esc2) == (CERO, D("2000.00"), CERO, CERO, D("2000.00"))
    verificar_invariantes_grupo(sdb, esc2["ana"].id, esc2["gid"])


def test_el4_siempre_con_anotar_false_editar_y_422(sdb, monkeypatch):
    """EL4: siempre con anotar false -> solo_deuda; editar conserva solo_deuda; false + mi_pago -> 422."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = _cena_9000(esc, anotar=False)
    assert cena["mi_anotacion"]["estado"] == "solo_deuda"
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("6000.00"), CERO)

    r_ed = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_ed.status_code == 200
    assert r_ed.json()["mi_anotacion"]["estado"] == "solo_deuda"
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("8000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # En PUT sin cambiar versión pero mandando anotar=true sincroniza igual.
    r_sin_v = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 2,
            "descripcion": "Cena",
            "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "anotar": True,
        },
    )
    assert r_sin_v.status_code == 200 and r_sin_v.json()["version"] == 2
    assert r_sin_v.json()["mi_anotacion"]["estado"] == "falta_pago"

    r_422 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Malo",
            "total": "1000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "anotar": False,
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r_422.status_code == 422
    r_422_b = _mi_anotacion(esc, cena["id"], False, {"cuenta_id": str(esc["banco"].id)})
    assert r_422_b.status_code == 422
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el5_pasar_a_nunca_con_sacar_y_volver_a_siempre(sdb, monkeypatch):
    """EL5: Cena + Nafta + pase 1000 -> a nunca pide sacar -> todo 0 -> a siempre vuelven los 5 números."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    _nafta_6000(esc)
    r_pase = cargar_pase(esc, "Beto", "Ana", "1000", cuenta_id=str(esc["banco"].id))
    assert r_pase.status_code == 201, r_pase.text
    antes = numeros(sdb, esc)
    assert antes == (D("-8000.00"), D("5000.00"), CERO, D("3000.00"), CERO)

    r_falta = _preferencia(esc, "nunca")
    assert (r_falta.status_code, mensaje_error(r_falta)) == (409, errores.ANOTADO_FALTA)
    assert numeros(sdb, esc) == antes

    r_sac = _preferencia(esc, "nunca", anotado="sacar")
    assert r_sac.status_code == 200
    assert (r_sac.json()["mi_anotar"], r_sac.json()["tiene_anotado"]) == ("nunca", False)
    assert numeros(sdb, esc) == (CERO,) * 5
    assert sdb.scalar(select(func.count(Deuda.id))) == 0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # En lectura, mi_anotacion de gastos y pases es null cuando está en no_anotado.
    gastos_list = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos").json()["gastos"]
    assert all(g["mi_anotacion"] is None for g in gastos_list)
    pases_list = esc["api"].get(f"/division/grupos/{esc['gid']}/pases").json()
    assert all(p["mi_anotacion"] is None for p in pases_list)

    # Repetir nunca no hace nada.
    assert _preferencia(esc, "nunca").status_code == 200

    r_vuelve = _preferencia(esc, "siempre")
    assert r_vuelve.status_code == 200 and r_vuelve.json()["mi_anotar"] == "siempre"
    assert numeros(sdb, esc) == antes
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el6_en_nunca_frena_cuentas_saltea_sugerencias_y_vuelve_a_preguntar(sdb, monkeypatch):
    """EL6: nunca frena mi_pago y cuenta_id, sin anotación, sugerencias [], a preguntar -> por_decidir."""
    esc = armar_escenario(sdb, monkeypatch)
    assert _preferencia(esc, "nunca").status_code == 200

    r_mp = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert (r_mp.status_code, mensaje_error(r_mp)) == (400, errores.GRUPO_SIN_ANOTAR)

    r_at = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "anotar": True,
        },
    )
    assert (r_at.status_code, mensaje_error(r_at)) == (400, errores.GRUPO_SIN_ANOTAR)

    cena = _cena_9000(esc)
    assert cena["mi_anotacion"] is None
    assert numeros(sdb, esc) == (CERO,) * 5
    assert sdb.scalar(select(func.count(AnotacionDivision.id))) == 0

    r_pase = cargar_pase(esc, "Beto", "Ana", "3000", cuenta_id=str(esc["banco"].id))
    assert (r_pase.status_code, mensaje_error(r_pase)) == (400, errores.GRUPO_SIN_ANOTAR)

    r_ma = _mi_anotacion(esc, cena["id"], True)
    assert (r_ma.status_code, mensaje_error(r_ma)) == (400, errores.GRUPO_SIN_ANOTAR)

    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "3000", HOY, "De Beto")
    r_sug = esc["api"].get(f"/division/cobros/{ing.id}/sugerencias")
    assert r_sug.status_code == 200 and r_sug.json() == []
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r_preg = _preferencia(esc, "preguntar")
    assert r_preg.status_code == 200
    assert (r_preg.json()["mi_anotar"], r_preg.json()["por_decidir"]) == ("preguntar", 1)
    det_g = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}").json()
    assert det_g["mi_anotacion"]["estado"] == "por_decidir"
    # Banco tiene +3000 del ingreso suelto; el grupo aportó solo Te deben 6000.
    assert numeros(sdb, esc) == (D("3000.00"), CERO, D("3000.00"), D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el7_compra_enganchada_suelta_y_vuelve_a_enganchar(sdb, monkeypatch):
    """EL7: gasto suelto 9000 enganchado -> anotar false suelta (gasto 9000) -> true vuelve (3000)."""
    esc = armar_escenario(sdb, monkeypatch)
    compra = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "9000")
    cena = _cena_9000(esc, mi_pago={"transaccion_id": str(compra.id)})
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)

    r_off = _mi_anotacion(esc, cena["id"], False)
    assert r_off.status_code == 200 and r_off.json()["mi_anotacion"]["estado"] == "solo_deuda"
    assert numeros(sdb, esc) == (D("-9000.00"), D("9000.00"), CERO, D("6000.00"), CERO)
    sdb.expire_all()
    assert sdb.get(Transaccion, compra.id).anotacion_division_id is None
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r_on = _mi_anotacion(esc, cena["id"], True)
    assert r_on.status_code == 200 and r_on.json()["mi_anotacion"]["estado"] == "anotado"
    assert r_on.json()["mi_anotacion"]["transaccion_id"] == str(compra.id)
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el8_cuotas_y_reintegro_propio_vuelve_o_se_descarta(sdb, monkeypatch):
    """EL8: 3 cuotas + reintegro 1000 vuelven igual; si el total baja a 900 se descarta sin error."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3})
    r_r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "1000", "repartir": False},
    )
    assert r_r.status_code == 200, r_r.text
    antes_hoy = numeros(sdb, esc, hoy=HOY)
    antes_fut = gasto_total(sdb, esc["ana"].id, hoy=FUTURO)
    assert antes_fut == D("2000.00")

    assert _mi_anotacion(esc, cena["id"], False).status_code == 200
    assert gasto_total(sdb, esc["ana"].id, hoy=FUTURO) == CERO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r_on = _mi_anotacion(esc, cena["id"], True)
    assert r_on.status_code == 200
    assert r_on.json()["reintegro"]["monto"] == "1000.00"
    assert numeros(sdb, esc, hoy=HOY) == antes_hoy
    assert gasto_total(sdb, esc["ana"].id, hoy=FUTURO) == antes_fut
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Si en el medio el total baja a 900, el reintegro de 1000 se descarta sin error.
    assert _mi_anotacion(esc, cena["id"], False).status_code == 200
    r_ed = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "900",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_ed.status_code == 200, r_ed.text
    r_on2 = _mi_anotacion(esc, cena["id"], True)
    assert r_on2.status_code == 200, r_on2.text
    assert r_on2.json()["mi_anotacion"]["estado"] == "anotado"
    assert r_on2.json()["reintegro"] is None
    assert gasto_total(sdb, esc["ana"].id, hoy=FUTURO) == D("300.00")
    assert numeros(sdb, esc)[3] == D("600.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_el9_compra_con_cuotas_prepagadas_queda_falta_pago(sdb, monkeypatch):
    """EL9: compra prepagada + anotar false + anotar true da lo mismo que eliminar y restaurar."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3})
    compra = sdb.get(Transaccion, UUID(cena["mi_anotacion"]["transaccion_id"]))
    cuotas_service.prepagar_grupo(
        sdb, compra.grupo_cuotas_id, esc["ana"].id, esc["banco"].id, commit=True
    )

    r_off = _mi_anotacion(esc, cena["id"], False)
    assert r_off.status_code == 200 and r_off.json()["mi_anotacion"]["estado"] == "solo_deuda"
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r_on = _mi_anotacion(esc, cena["id"], True)
    assert r_on.status_code == 200 and r_on.json()["mi_anotacion"]["estado"] == "falta_pago"
    # Intentar crear otra compra desde cuenta frena con PAGO_YA_PREPAGADO.
    r_dup = _mi_anotacion(esc, cena["id"], True, {"cuenta_id": str(esc["banco"].id)})
    assert (r_dup.status_code, mensaje_error(r_dup)) == (400, errores.PAGO_YA_PREPAGADO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
