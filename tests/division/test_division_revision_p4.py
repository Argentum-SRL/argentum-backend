"""
7.14 D3 (parte 4) — Alias para cobrar (G3), cuotas en resumen pagado (RP1-RP6), menores (ME2-ME5)
y corridas al azar AZ8 (salir/volver + pagar resumen).
"""
from __future__ import annotations

from datetime import date, timedelta
import random
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.core.auth import get_current_user
from app.main import app
from app.models.categoria import TipoCategoria
from app.models.cuota import Cuota
from app.models.division import AnotacionDivision, SesionInvitadoDivision
from app.models.transaccion import Transaccion
from app.services import pago_resumen_service, transaccion_service
from app.services.division import errores
from app.utils.cuotas import monto_efectivo_cuota
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    _crear_cat,
    armar_escenario_compartido,
    crear_cuenta,
    crear_gasto_suelto,
    crear_tarjeta,
    crear_usuario_con_banco,
    foto,
    post_gasto,
    saldo_cuenta,
    verificar_ambos,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario
from tests.division.ayuda_invitado import (
    cliente_invitado,
    crear_link,
    entrar_invitado,
    headers_bearer,
    reiniciar_limiter,
)

SEMILLA_AZ8 = 20261225
CORRIDAS_AZ8 = 20
OPS_AZ8 = 25


def _esc_resumen(sdb, monkeypatch):
    esc = armar_escenario_compartido(sdb, monkeypatch)
    _crear_cat(sdb, "Banco", TipoCategoria.EGRESO, ["Tarjeta", "Impuestos", "Intereses"])
    sdb.commit()
    _lid, tok = crear_link(esc["api"], esc["gid"], dias=30)
    caro = cliente_invitado()
    assert entrar_invitado(caro, tok, participante_id=esc["pids"]["Caro"]).status_code == 200
    esc["caro"] = caro
    esc["tok"] = tok
    return esc


def _cuotas_gasto(sdb, tx_padre_id: UUID) -> list[Cuota]:
    sdb.expire_all()
    padre = sdb.get(Transaccion, tx_padre_id)
    assert padre is not None and padre.grupo_cuotas_id is not None
    return list(
        sdb.scalars(
            select(Cuota).where(Cuota.grupo_id == padre.grupo_cuotas_id).order_by(Cuota.numero_cuota)
        ).all()
    )


# ---- G3: Alias para cobrar ----


def test_g3_alias_se_borra_al_salir_y_al_tomar_nombre_libre(sdb, monkeypatch):
    """G3: salir_invitado borra alias; tomar nombre libre borra alias; misma cuenta y pasar_a_mi_cuenta lo conservan."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)

    # Caro invitada pone alias y sale -> se borra.
    caro = cliente_invitado()
    assert entrar_invitado(caro, tok, participante_id=pids["Caro"]).status_code == 200
    assert caro.patch(f"/division/invitado/grupos/{gid}/yo", json={"alias_cobro": "caro.mp"}).status_code == 200
    assert caro.post(f"/division/invitado/grupos/{gid}/salir").status_code == 204
    caro_info = next(p for p in api.get(f"/division/grupos/{gid}").json()["personas"] if p["id"] == pids["Caro"])
    assert caro_info["alias_cobro"] is None

    # Si una sesión venció (sin salir), el alias quedó; quien toma ese nombre (invitado o cuenta) arranca sin alias.
    caro2 = cliente_invitado()
    assert entrar_invitado(caro2, tok, participante_id=pids["Caro"]).status_code == 200
    assert caro2.patch(f"/division/invitado/grupos/{gid}/yo", json={"alias_cobro": "viejo.alias"}).status_code == 200
    ses = sdb.scalar(
        select(SesionInvitadoDivision).where(
            SesionInvitadoDivision.participante_id == UUID(pids["Caro"]),
            SesionInvitadoDivision.cerrada_en.is_(None),
        )
    )
    ses.vence_en = ses.fecha_creacion - timedelta(seconds=10)
    sdb.commit()

    caro3 = cliente_invitado()
    r3 = entrar_invitado(caro3, tok, participante_id=pids["Caro"])
    assert r3.status_code == 200 and r3.json()["mi_alias_cobro"] is None

    # pasar_a_mi_cuenta conserva el alias de la misma persona.
    assert caro3.patch(f"/division/invitado/grupos/{gid}/yo", json={"alias_cobro": "caro.propio"}).status_code == 200
    dani = crear_usuario_con_banco(sdb, "Dani")
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)
    r_p = caro3.post(
        f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta",
        json={},
        headers=headers_bearer(dani["usuario"]),
    )
    assert r_p.status_code == 200
    usar_usuario(monkeypatch, dani["usuario"])
    assert api.get(f"/division/grupos/{gid}").json()["mi_alias_cobro"] == "caro.propio"

    # Salir y volver con su misma cuenta conserva alias_cobro.
    assert api.post(f"/division/grupos/{gid}/salir").status_code == 204
    r_v = api.post("/division/unirse", json={"token": tok})
    assert r_v.status_code == 200 and r_v.json()["mi_alias_cobro"] == "caro.propio"

    # Unirse con cuenta tomando un nombre libre que tenía alias viejo -> arranca sin alias.
    usar_usuario(monkeypatch, esc["ana"])
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.post(f"/division/grupos/{gid}/personas/{pids['Caro']}/liberar", json={"version": v}).status_code == 200
    # Simular alias residual antes de que Ema tome el nombre libre.
    from app.models.division import ParticipanteDivision
    p_caro = sdb.get(ParticipanteDivision, UUID(pids["Caro"]))
    p_caro.alias_cobro = "residual.alias"
    sdb.commit()
    ema = crear_usuario_con_banco(sdb, "Ema")
    usar_usuario(monkeypatch, ema["usuario"])
    r_e = api.post("/division/unirse", json={"token": tok, "participante_id": pids["Caro"]})
    assert r_e.status_code == 200 and r_e.json()["mi_alias_cobro"] is None


# ---- G4: Cuotas en resumen pagado (RP1-RP6) ----


@pytest.mark.parametrize(
    "quien",
    ["duda_invitado", "solo_invitado", "edita_duena", "borrar_restaurar", "aprobacion"],
)
@pytest.mark.parametrize("cuotas", [1, 3])
def test_rp1_resumen_pagado_no_se_vuelve_a_cobrar(sdb, monkeypatch, quien, cuotas):
    """RP1: los 10 casos de test_rev_d3_resumen.py."""
    esc = _esc_resumen(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    g = post_gasto(
        api, gid,
        {
            "descripcion": "Vuelo", "total": "12000", "fecha": "2026-12-05",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": cuotas},
        },
    ).json()
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["ana"].id, esc["visa"].id,
        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
    )
    saldo0 = saldo_cuenta(sdb, esc["banco"].id)
    inv, mio = f"/division/invitado/grupos/{gid}/gastos/{g['id']}", f"/division/grupos/{gid}/gastos/{g['id']}"

    if quien == "duda_invitado":
        r = esc["caro"].post(inv + "/objetar", json={"version": g["version"]}).json()
        assert api.post(mio + "/resolver", json={"version": r["version"], "como": "queda"}).status_code == 200
    elif quien == "solo_invitado":
        r = esc["caro"].post(inv + "/objetar", json={"version": g["version"]}).json()
        assert esc["caro"].post(inv + "/resolver", json={"version": r["version"], "como": "queda"}).status_code == 200
    elif quien == "edita_duena":
        assert api.put(
            mio,
            json={
                "version": g["version"], "descripcion": "Vuelo", "total": "12001",
                "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Ana"]}],
            },
        ).status_code == 200
    elif quien == "borrar_restaurar":
        r = api.delete(f"{mio}?version={g['version']}").json()
        assert api.post(mio + "/restaurar", json={"version": r["version"]}).status_code == 200
    else:
        v = api.get(f"/division/grupos/{gid}").json()["version"]
        assert api.patch(f"/division/grupos/{gid}", json={"version": v, "aprueba_dueno": True}).status_code == 200
        usar_usuario(monkeypatch, esc["beto"])
        r = api.put(
            mio,
            json={
                "version": g["version"], "descripcion": "Vuelo", "total": "12000",
                "fecha": "2026-12-05", "modo": "partes",
                "partes": [
                    {"participante_id": pids["Ana"], "valor": "2"},
                    {"participante_id": pids["Beto"], "valor": "1"},
                ],
                "pagadores": [{"participante_id": pids["Ana"]}],
            },
        ).json()
        assert r["estado"] == "pendiente"
        usar_usuario(monkeypatch, esc["ana"])
        assert api.post(mio + "/aprobar", json={"version": r["version"]}).status_code == 200

    det = api.get(mio).json()
    cs = _cuotas_gasto(sdb, UUID(det["mi_anotacion"]["transaccion_id"]))
    assert cs[0].pagada is True and cs[0].transaccion_pago_id == pago.id
    with pytest.raises(Exception):
        pago_resumen_service.pagar_resumen_tarjeta(
            sdb, esc["ana"].id, esc["visa"].id,
            fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
        )
    assert saldo_cuenta(sdb, esc["banco"].id) == saldo0


def test_rp2_y_rp3_monto_cambia_y_eliminar_pago_en_duda(sdb, monkeypatch):
    """RP2: 12000->15000 en 3 cuotas, cuota 1 pagada y al eliminar pago vuelven las 3 y banco +4000. RP3: pago eliminado en duda."""
    esc = _esc_resumen(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    g = post_gasto(
        api, gid,
        {
            "descripcion": "Hotel", "total": "12000", "fecha": "2026-12-05",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
        },
    ).json()
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["ana"].id, esc["visa"].id,
        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
    )
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-4000.00")

    # RP2: Caro lo pasa a 15000 -> cuotas de 5000, cuota 1 pagada con el mismo pago y fecha adelantada.
    r_ed = esc["caro"].put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": g["version"], "descripcion": "Hotel", "total": "15000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_ed.status_code == 200
    det = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    cs = _cuotas_gasto(sdb, UUID(det["mi_anotacion"]["transaccion_id"]))
    assert [monto_efectivo_cuota(c) for c in cs] == [D("5000.00")] * 3
    assert [(c.pagada, c.transaccion_pago_id) for c in cs] == [
        (True, pago.id), (False, None), (False, None),
    ]
    assert cs[0].transaccion.fecha == HOY

    # Ana elimina el pago -> las 3 sin pagar y Banco recupera 4000.
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, pago.id, commit=True)
    cs2 = _cuotas_gasto(sdb, UUID(det["mi_anotacion"]["transaccion_id"]))
    assert [c.pagada for c in cs2] == [False, False, False]
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO

    # RP3: se paga resumen, gasto entra en duda, se elimina el pago, se resuelve -> sin pagar.
    pago2 = pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["ana"].id, esc["visa"].id,
        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
    )
    v = det["version"]
    r_ob = esc["caro"].post(f"/division/invitado/grupos/{gid}/gastos/{g['id']}/objetar", json={"version": v}).json()
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, pago2.id, commit=True)
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
        json={"version": r_ob["version"], "como": "queda"},
    ).status_code == 200
    det3 = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    cs3 = _cuotas_gasto(sdb, UUID(det3["mi_anotacion"]["transaccion_id"]))
    assert [c.pagada for c in cs3] == [False, False, False]

    # También comprobar directamente aplicar_cuotas_pagadas con un pago inexistente -> queda sin pagar.
    from app.services.division.anotar_pagadas import aplicar_cuotas_pagadas
    compra_rp3 = sdb.get(Transaccion, UUID(det3["mi_anotacion"]["transaccion_id"]))
    aplicar_cuotas_pagadas(
        sdb, compra_rp3,
        {"tarjeta_id": str(esc["visa"].id), "cuotas": 3, "pagadas": {"1": str(uuid4())}},
    )
    cs4 = _cuotas_gasto(sdb, compra_rp3.id)
    assert [c.pagada for c in cs4] == [False, False, False]


def test_rp4_rp5_rp6_dos_medios_freno_cambio_y_dejar_de_ser_pagador(sdb, monkeypatch):
    """RP4: dos medios + falta_pago; RP5: PAGO_EN_RESUMEN y excepciones; RP6: dejar de pagar y volver + pendiente."""
    esc = _esc_resumen(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    efvo = crear_cuenta(sdb, esc["ana"], "Efectivo", es_efectivo=True)
    visa2 = crear_tarjeta(sdb, esc["ana"], esc["banco"], "Master", dia_cierre=20, dia_vencimiento=5)
    sdb.commit()

    # RP4: Efectivo 4000 (medio 0) y Visa 5000 (medio 1, probando también traspaso al medio 0).
    g = post_gasto(
        api, gid,
        {
            "descripcion": "Excursión", "total": "9000", "fecha": "2026-12-05",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "mis_pagos": [
                {"cuenta_id": str(efvo.id), "monto": "4000"},
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "5000"},
            ],
        },
    ).json()
    pago = pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["ana"].id, esc["visa"].id,
        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
    )
    # Caro cambia el total -> Ana en falta_pago; datos de Visa pasan al medio 0.
    r_c = esc["caro"].put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": g["version"], "descripcion": "Excursión", "total": "10000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_c.status_code == 200
    assert api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()["mi_anotacion"]["estado"] == "falta_pago"

    # RP5 desde falta_pago: cambiar a solo Banco (o Master u otra cant cuotas) -> PAGO_EN_RESUMEN 400 y nada cambia.
    f0 = foto(sdb)
    for cuerpo_err in (
        {"anotar": True, "mi_pago": {"cuenta_id": str(esc["banco"].id)}},
        {"anotar": True, "mi_pago": {"tarjeta_id": str(visa2.id), "cuotas": 1}},
        {"anotar": True, "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 3}},
    ):
        r_err = api.put(f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion", json=cuerpo_err)
        assert (r_err.status_code, mensaje_error(r_err)) == (400, errores.PAGO_EN_RESUMEN)
        assert foto(sdb) == f0

    # Ana elige Visa 5000 y Efectivo 5000 -> la de Visa sigue pagada con el mismo pago.
    r_ok = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion",
        json={
            "anotar": True,
            "mis_pagos": [
                {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "5000"},
                {"cuenta_id": str(efvo.id), "monto": "5000"},
            ],
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    visa_tx_id = UUID(r_ok.json()["mi_anotacion"]["pagos"][0]["transaccion_id"])
    cs = _cuotas_gasto(sdb, visa_tx_id)
    assert cs[0].pagada is True and cs[0].transaccion_pago_id == pago.id

    # RP5 excepciones que NO frenan: solo la deuda, dejar sin pago, transaccion_id existente.
    assert api.put(f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion", json={"anotar": False}).status_code == 200
    assert api.put(f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion", json={"anotar": True}).status_code == 200
    det_v = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    cs_v = _cuotas_gasto(sdb, UUID(det_v["mi_anotacion"]["pagos"][0]["transaccion_id"]))
    assert cs_v[0].pagada is True and cs_v[0].transaccion_pago_id == pago.id

    tx_ex = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000")
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion",
        json={"anotar": True, "mi_pago": {"transaccion_id": str(tx_ex.id)}},
    ).status_code == 200
    # Volver a Visa -> sigue pagada.
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion",
        json={"anotar": True, "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 1}},
    ).status_code == 200
    det_v2 = api.get(f"/division/grupos/{gid}/gastos/{g['id']}").json()
    cs_v2 = _cuotas_gasto(sdb, UUID(det_v2["mi_anotacion"]["transaccion_id"]))
    assert cs_v2[0].pagada is True and cs_v2[0].transaccion_pago_id == pago.id

    # RP6: Caro cambia quién pagó a Beto y después otra vez a Ana, y Ana elige Visa -> pagada.
    ver = det_v2["version"]
    r_b = esc["caro"].put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": ver, "descripcion": "Excursión", "total": "10000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Beto"]}],
        },
    )
    assert r_b.status_code == 200
    # También probar sacando a Ana del todo (ni pagadora ni parte: monto_p=0, monto_q=0).
    r_sin = esc["caro"].put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": r_b.json()["version"], "descripcion": "Excursión", "total": "10000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Beto"]}],
            "partes": [{"participante_id": pids["Beto"]}, {"participante_id": pids["Caro"]}],
        },
    )
    assert r_sin.status_code == 200
    r_a = esc["caro"].put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}",
        json={
            "version": r_sin.json()["version"], "descripcion": "Excursión", "total": "10000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    )
    assert r_a.status_code == 200
    r_re = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mi-anotacion",
        json={"anotar": True, "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 1}},
    )
    assert r_re.status_code == 200
    cs_rp6 = _cuotas_gasto(sdb, UUID(r_re.json()["mi_anotacion"]["transaccion_id"]))
    assert cs_rp6[0].pagada is True and cs_rp6[0].transaccion_pago_id == pago.id

    # También en guardar_eleccion_pendiente cuando viene mi_pago (Beto con aprueba_dueno).
    v_g = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}", json={"version": v_g, "aprueba_dueno": True}).status_code == 200
    g_b = post_gasto(
        api, gid,
        {
            "descripcion": "BetoVisa", "total": "6000", "fecha": "2026-12-05",
            "pagadores": [{"participante_id": pids["Beto"]}],
        },
    ).json()
    usar_usuario(monkeypatch, esc["beto"])
    assert api.put(
        f"/division/grupos/{gid}/gastos/{g_b['id']}/mi-anotacion",
        json={"anotar": True, "mi_pago": {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 1}},
    ).status_code == 200
    pago_b = pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["beto"].id, esc["visa_beto"].id,
        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
    )
    # Beto edita total + manda mi_pago=visa_beto -> pasa a pendiente guardando cuotas_pagadas.
    r_p = api.put(
        f"/division/grupos/{gid}/gastos/{g_b['id']}",
        json={
            "version": g_b["version"], "descripcion": "BetoVisa", "total": "9000",
            "fecha": "2026-12-05", "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 1},
        },
    )
    assert r_p.status_code == 200 and r_p.json()["estado"] == "pendiente"
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(
        f"/division/grupos/{gid}/gastos/{g_b['id']}/aprobar",
        json={"version": r_p.json()["version"]},
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    det_gb = api.get(f"/division/grupos/{gid}/gastos/{g_b['id']}").json()
    cs_gb = _cuotas_gasto(sdb, UUID(det_gb["mi_anotacion"]["transaccion_id"]))
    assert cs_gb[0].pagada is True and cs_gb[0].transaccion_pago_id == pago_b.id
    verificar_ambos(sdb, esc)


# ---- Menores ME2 a ME5 ----


def test_me2_apagar_link_ya_apagado_cierra_entradas_sin_otro_evento(sdb, monkeypatch):
    """ME2: apagar_link con cerrar_entradas sobre un link ya apagado cierra entradas sin otro evento."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    lid, tok = crear_link(api, gid)
    caro = cliente_invitado()
    assert entrar_invitado(caro, tok, participante_id=pids["Caro"]).status_code == 200

    assert api.request(
        "DELETE", f"/division/grupos/{gid}/links/{lid}", json={"cerrar_entradas": False}
    ).status_code == 200
    assert caro.get(f"/division/invitado/grupos/{gid}").status_code == 200
    evs_antes = api.get(f"/division/grupos/{gid}/historial").json()["total"]

    assert api.request(
        "DELETE", f"/division/grupos/{gid}/links/{lid}", json={"cerrar_entradas": True}
    ).status_code == 200
    assert caro.get(f"/division/invitado/grupos/{gid}").status_code == 404
    assert api.get(f"/division/grupos/{gid}/historial").json()["total"] == evs_antes


def test_me3_ver_link_solo_muestra_personas_libres_en_link_de_cargar(sdb, monkeypatch):
    """ME3: /division/unirse/ver oculta personas_libres cuando el link es de mirar."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lc, tok_c = crear_link(api, gid, rol="carga")
    _lm, tok_m = crear_link(api, gid, rol="mira")

    dani = crear_usuario_con_banco(sdb, "Dani")["usuario"]
    usar_usuario(monkeypatch, dani)
    r_m = api.post("/division/unirse/ver", json={"token": tok_m}).json()
    assert r_m["rol"] == "mira" and r_m["personas_libres"] == []
    r_c = api.post("/division/unirse/ver", json={"token": tok_c}).json()
    assert r_c["rol"] == "carga" and r_c["personas_libres"] == [{"id": pids["Caro"], "nombre": "Caro"}]


def test_me4_pasar_a_mi_cuenta_cuando_se_fue_sola_da_ya_estuviste(sdb, monkeypatch):
    """ME4: cuenta inactiva porque se fue sola -> YA_ESTUVISTE 409 en pasar-a-mi-cuenta."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)
    caro = cliente_invitado()
    assert entrar_invitado(caro, tok, participante_id=pids["Caro"]).status_code == 200

    # Beto se va solo -> inactivo.
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post(f"/division/grupos/{gid}/salir").status_code == 204
    monkeypatch.delitem(app.dependency_overrides, get_current_user, raising=False)

    r = caro.post(
        f"/division/invitado/grupos/{gid}/pasar-a-mi-cuenta",
        json={},
        headers=headers_bearer(esc["beto"]),
    )
    assert (r.status_code, mensaje_error(r)) == (409, errores.YA_ESTUVISTE)


def test_me5_pase_a_quien_mira_nace_confirmado_y_dueno_confirma_avisado(sdb, monkeypatch):
    """ME5: puede_confirmar -> pase a mira nace/restaura confirmado; avisado pasado a mira lo confirma/rechaza el dueño."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    # Beto con rol 'carga': pase de Ana a Beto nace avisado.
    p1 = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Ana"], "a_id": pids["Beto"], "monto": "500"},
    ).json()
    assert p1["estado"] == "avisado" and p1["puedo_confirmar"] is False

    # Ana pasa a Beto a 'mira': ahora Ana ve puedo_confirmar=True y Beto ve False.
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}/personas/{pids['Beto']}", json={"version": v, "rol": "mira"}).status_code == 200
    assert api.get(f"/division/grupos/{gid}/pases").json()[0]["puedo_confirmar"] is True

    usar_usuario(monkeypatch, esc["beto"])
    assert api.get(f"/division/grupos/{gid}/pases").json()[0]["puedo_confirmar"] is False
    r_b = api.post(f"/division/grupos/{gid}/pases/{p1['id']}/confirmar", json={})
    assert (r_b.status_code, mensaje_error(r_b)) == (403, errores.SOLO_MIRA)

    # Ana (dueña) puede rechazarlo y confirmarlo.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.post(f"/division/grupos/{gid}/pases/{p1['id']}/rechazar").status_code == 200
    assert api.post(f"/division/grupos/{gid}/pases/{p1['id']}/confirmar", json={}).status_code == 200

    # Nuevo pase a Beto (ya 'mira') nace confirmado; al eliminar y restaurar también vuelve confirmado.
    p2 = api.post(
        f"/division/grupos/{gid}/pases",
        json={"de_id": pids["Ana"], "a_id": pids["Beto"], "monto": "200"},
    ).json()
    assert p2["estado"] == "confirmado"
    assert api.delete(f"/division/grupos/{gid}/pases/{p2['id']}").status_code == 200
    p2_r = api.post(f"/division/grupos/{gid}/pases/{p2['id']}/restaurar").json()
    assert p2_r["estado"] == "confirmado"


# ---- AZ8: Corridas al azar con salir/volver y pago de resumen ----


def test_az8_corridas_al_azar_salir_volver_y_pagar_resumen(sdb, monkeypatch):
    """AZ8: salir con dejar/sacar y volver + pagar resumen; deuda==motor y ninguna cuota pagada se pierde."""
    rng = random.Random(SEMILLA_AZ8)
    for corrida in range(CORRIDAS_AZ8):
        esc = _esc_resumen(sdb, monkeypatch)
        api, gid, pids = esc["api"], esc["gid"], esc["pids"]
        beto_adentro = True
        beto_sacado = False
        cuotas_vigiladas: dict[UUID, set[tuple[int, UUID]]] = {}  # gasto_id -> {(num_cuota, pago_id)}

        def _registrar_pagadas_activas():
            sdb.expire_all()
            for anot in sdb.scalars(
                select(AnotacionDivision).where(
                    AnotacionDivision.grupo_id == UUID(gid),
                    AnotacionDivision.gasto_id.is_not(None),
                    AnotacionDivision.transaccion_creada.is_(True),
                    AnotacionDivision.transaccion_id.is_not(None),
                    AnotacionDivision.usuario_id == esc["ana"].id,
                )
            ).all():
                tx = sdb.get(Transaccion, anot.transaccion_id)
                if tx is None or tx.grupo_cuotas_id is None:
                    continue
                for c in sdb.scalars(select(Cuota).where(Cuota.grupo_id == tx.grupo_cuotas_id)).all():
                    if c.pagada and c.transaccion_pago_id is not None:
                        cuotas_vigiladas.setdefault(anot.gasto_id, set()).add(
                            (c.numero_cuota, c.transaccion_pago_id)
                        )

        def _chequear():
            verificar_invariantes_grupo(sdb, esc["ana"].id, gid)
            if beto_adentro:
                verificar_invariantes_grupo(sdb, esc["beto"].id, gid)
            sdb.expire_all()
            for gasto_id, pares in cuotas_vigiladas.items():
                anots = sdb.scalars(
                    select(AnotacionDivision).where(
                        AnotacionDivision.gasto_id == gasto_id,
                        AnotacionDivision.usuario_id == esc["ana"].id,
                        AnotacionDivision.transaccion_creada.is_(True),
                        AnotacionDivision.transaccion_id.is_not(None),
                    )
                ).all()
                if not anots:
                    continue
                tx = sdb.get(Transaccion, anots[0].transaccion_id)
                if tx is None or tx.grupo_cuotas_id is None:
                    continue
                por_num = {
                    c.numero_cuota: c
                    for c in sdb.scalars(select(Cuota).where(Cuota.grupo_id == tx.grupo_cuotas_id)).all()
                }
                for num, pago_id in pares:
                    if sdb.get(Transaccion, pago_id) is None:
                        continue
                    assert num in por_num and por_num[num].pagada is True, (corrida, gasto_id, num)
                    assert por_num[num].transaccion_pago_id == pago_id

        for paso in range(OPS_AZ8):
            reiniciar_limiter(monkeypatch)
            ops = ["gasto_visa", "gasto_banco", "editar", "objetar_resolver", "pagar_resumen"]
            if beto_adentro:
                ops.extend(["beto_sale_dejar", "beto_sale_sacar", "ana_saca_beto"])
            else:
                ops.append("beto_vuelve")
            op = rng.choice(ops)

            if op == "gasto_visa":
                usar_usuario(monkeypatch, esc["ana"])
                total = str(rng.choice((3000, 6000, 9000, 12000)))
                cuotas = rng.choice((1, 3))
                r = post_gasto(
                    api, gid,
                    {
                        "descripcion": f"V{corrida}_{paso}", "total": total, "fecha": "2026-12-05",
                        "pagadores": [{"participante_id": pids["Ana"]}],
                        "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": cuotas},
                    },
                )
                assert r.status_code == 201, r.text

            elif op == "gasto_banco":
                quien = "Ana" if (not beto_adentro or rng.random() < 0.5) else "Beto"
                usar_usuario(monkeypatch, esc["ana"] if quien == "Ana" else esc["beto"])
                banco_id = str(esc["banco"].id if quien == "Ana" else esc["banco_beto"].id)
                r = post_gasto(
                    api, gid,
                    {
                        "descripcion": f"B{corrida}_{paso}", "total": str(rng.choice((1500, 3000, 4500))),
                        "fecha": (HOY - timedelta(days=rng.randint(0, 5))).isoformat(),
                        "pagadores": [{"participante_id": pids[quien]}],
                        "mi_pago": {"cuenta_id": banco_id},
                    },
                )
                assert r.status_code == 201, r.text

            elif op == "editar":
                usar_usuario(monkeypatch, esc["ana"])
                vivos = api.get(f"/division/grupos/{gid}/gastos?limite=100").json()["gastos"]
                if vivos:
                    g = rng.choice(vivos)
                    cuerpo = {
                        "version": g["version"], "descripcion": g["descripcion"],
                        "total": str(rng.choice((3000, 6000, 9000, 15000))),
                        "fecha": g["fecha"],
                        "pagadores": [{"participante_id": g["pagadores"][0]["participante_id"]}],
                    }
                    r = esc["caro"].put(f"/division/invitado/grupos/{gid}/gastos/{g['id']}", json=cuerpo)
                    assert r.status_code == 200, r.text

            elif op == "objetar_resolver":
                usar_usuario(monkeypatch, esc["ana"])
                vivos = api.get(f"/division/grupos/{gid}/gastos?limite=100").json()["gastos"]
                dudas = [g for g in vivos if g["estado"] == "en_duda"]
                firmes = [g for g in vivos if g["estado"] == "firme"]
                if dudas and rng.random() < 0.6:
                    g = rng.choice(dudas)
                    assert api.post(
                        f"/division/grupos/{gid}/gastos/{g['id']}/resolver",
                        json={"version": g["version"], "como": "queda"},
                    ).status_code == 200
                elif firmes:
                    g = rng.choice(firmes)
                    assert esc["caro"].post(
                        f"/division/invitado/grupos/{gid}/gastos/{g['id']}/objetar",
                        json={"version": g["version"]},
                    ).status_code == 200

            elif op == "pagar_resumen":
                try:
                    pago_resumen_service.pagar_resumen_tarjeta(
                        sdb, esc["ana"].id, esc["visa"].id,
                        fecha_pago=HOY, fecha_resumen=date(2027, 1, 5), commit=True,
                    )
                    _registrar_pagadas_activas()
                except Exception:
                    sdb.rollback()

            elif op in ("beto_sale_dejar", "beto_sale_sacar"):
                usar_usuario(monkeypatch, esc["beto"])
                modo = "dejar" if op.endswith("dejar") else "sacar"
                assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": modo}).status_code == 204
                beto_adentro, beto_sacado = False, False

            elif op == "ana_saca_beto":
                usar_usuario(monkeypatch, esc["ana"])
                v = api.get(f"/division/grupos/{gid}").json()["version"]
                assert api.delete(f"/division/grupos/{gid}/personas/{pids['Beto']}?version={v}").status_code == 200
                beto_adentro, beto_sacado = False, True

            elif op == "beto_vuelve":
                if beto_sacado:
                    usar_usuario(monkeypatch, esc["ana"])
                    assert api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"}).status_code == 201
                else:
                    usar_usuario(monkeypatch, esc["beto"])
                    assert api.post("/division/unirse", json={"token": esc["tok"]}).status_code == 200
                beto_adentro, beto_sacado = True, False

            _chequear()
