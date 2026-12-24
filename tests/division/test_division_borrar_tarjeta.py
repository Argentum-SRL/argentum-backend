"""
7.14 D3 — Después de borrar un grupo o de salir (BT1-BT12): eliminar o corregir una compra con
tarjeta, también con el resumen pagado, y guardar lo que estaba en duda o sin aprobar.
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.cuota import Cuota
from app.models.deuda import ROL_PRESTADO
from app.models.division import AnotacionDivision, EventoDivision, GastoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import MetodoPago, Transaccion
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import cuotas_service, pago_resumen_service, transaccion_de_grupo as tg
from app.core.reglas_texto_web import problemas_texto_web
from app.services.division import avisos
from tests.division.ayuda_anotar import (
    CERO, D, HOY, cargar_cena, crear_gasto_suelto, numeros, numeros_usuario, post_gasto, resumen,
    saldo_cuenta,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario
from tests.division.test_division_revision_p4 import _esc_resumen

FIN = date(2028, 1, 1)
VENCE = date(2027, 1, 5)


def _cena_visa(esc: dict, cuotas: int = 1, **cambios) -> dict:
    """Cena de 9000 con la Visa de Ana, entre los tres: 3000 mío y 6000 que me deben."""
    pago = {"tarjeta_id": str(esc["visa"].id), "cuotas": cuotas}
    return cargar_cena(esc, total="9000", fecha="2026-12-05", mi_pago=pago, **cambios)


def _pagar(sdb, esc: dict) -> Transaccion:
    return pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["ana"].id, esc["visa"].id, fecha_pago=HOY, fecha_resumen=VENCE, commit=True
    )


def _borrar(esc: dict) -> None:
    v = esc["api"].get(f"/division/grupos/{esc['gid']}").json()["version"]
    r = esc["api"].delete(f"/division/grupos/{esc['gid']}?version={v}")
    assert r.status_code == 204, r.text


def _eliminar(esc: dict, tx_id) -> None:
    r = esc["api"].delete(f"/transacciones/{tx_id}")
    assert r.status_code == 204, r.text


def _prestados(sdb, esc: dict) -> list:
    sdb.expire_all()
    return sorted(
        sdb.execute(
            select(Transaccion.fecha, Transaccion.monto).where(
                Transaccion.usuario_id == esc["ana"].id, Transaccion.rol_deuda == ROL_PRESTADO
            )
        ).all()
    )


def _cuotas(sdb, tx_id) -> list[Cuota]:
    sdb.expire_all()
    compra = sdb.get(Transaccion, UUID(str(tx_id)))
    return list(sdb.scalars(
        select(Cuota).where(Cuota.grupo_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)
    ).all())


# ---- Eliminar una compra ya pagada ----


@pytest.mark.parametrize("cuotas,pagado,quedan", [(1, "9000", []), (3, "3000", ["2000", "2000"])])
def test_bt1_eliminar_una_compra_con_el_resumen_pagado(sdb, monkeypatch, cuotas, pagado, quedan):
    """BT1: lo pagado ya salió: el banco no baja otra vez, y solo queda lo prestado de lo que falta."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, cuotas)["mi_anotacion"]["transaccion_id"]
    _pagar(sdb, esc)
    _borrar(esc)
    assert saldo_cuenta(sdb, esc["banco"].id) == -D(pagado)
    _eliminar(esc, tx_id)
    assert numeros(sdb, esc, hoy=FIN) == (-D(pagado), CERO, CERO, D("6000.00"), CERO)
    assert [m for _f, m in _prestados(sdb, esc)] == [D(q) for q in quedan]
    # La deuda se elimina después sin mover lo que ya se pagó.
    deuda = resumen(sdb, esc["ana"].id).te_deben[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert numeros(sdb, esc, hoy=FIN) == (-D(pagado), CERO, CERO, CERO, CERO)
    assert _prestados(sdb, esc) == []


def test_bt2_sin_pagar_el_resumen_queda_lo_prestado(sdb, monkeypatch):
    """BT2: con la compra sin pagar, la fila de lo prestado sigue ocupando su lugar."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, 3)["mi_anotacion"]["transaccion_id"]
    _borrar(esc)
    _eliminar(esc, tx_id)
    assert [m for _f, m in _prestados(sdb, esc)] == [D("2000")] * 3
    assert numeros(sdb, esc, hoy=FIN)[1:] == (CERO, CERO, D("6000.00"), CERO)


def test_bt3_una_compra_mia_enganchada_y_pagada(sdb, monkeypatch):
    """BT3: también con una compra con tarjeta que ya estaba cargada y se eligió en el gasto."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx = crear_gasto_suelto(
        sdb, esc["ana"], esc["banco"], esc["cats"], "9000", date(2026, 12, 5),
        metodo_pago=MetodoPago.CREDITO, tarjeta_id=esc["visa"].id,
    )
    cargar_cena(esc, total="9000", fecha="2026-12-05", mi_pago={"transaccion_id": str(tx.id)})
    _pagar(sdb, esc)
    _borrar(esc)
    _eliminar(esc, tx.id)
    assert numeros(sdb, esc, hoy=FIN) == (D("-9000.00"), CERO, CERO, D("6000.00"), CERO)


@pytest.mark.parametrize("con_prepago", [True, False])
def test_bt4_eliminar_una_compra_prepagada(sdb, monkeypatch, con_prepago):
    """BT4: con el prepago, la plata salió ahí; si el prepago ya se eliminó, lo prestado queda."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, 3)["mi_anotacion"]["transaccion_id"]
    _borrar(esc)
    grupo_id = sdb.get(Transaccion, UUID(tx_id)).grupo_cuotas_id
    cuotas_service.prepagar_grupo(sdb, grupo_id, esc["ana"].id, esc["banco"].id, commit=True)
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-9000.00")
    if not con_prepago:
        prepago = sdb.scalar(select(Transaccion).where(Transaccion.descripcion.like("Prepago de%")))
        _eliminar(esc, prepago.id)
    _eliminar(esc, tx_id)
    assert saldo_cuenta(sdb, esc["banco"].id) == (D("-9000.00") if con_prepago else D("-6000.00"))
    assert resumen(sdb, esc["ana"].id).te_deben[0].saldo == D("6000.00")


def test_bt5_salir_eliminar_volver_y_que_cambie(sdb, monkeypatch):
    """BT5: si la compra se rehace al volver porque el gasto cambió, lo ya pagado sigue pagado."""
    from tests.division.ayuda_invitado import crear_link

    esc = _esc_resumen(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _lid, tok = crear_link(api, gid)
    usar_usuario(monkeypatch, esc["beto"])
    r = post_gasto(api, gid, {
        "descripcion": "Cena", "total": "9000", "fecha": "2026-12-05",
        "pagadores": [{"participante_id": pids["Beto"]}],
        "mi_pago": {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 1},
    })
    assert r.status_code == 201, r.text
    gasto = r.json()
    pago_resumen_service.pagar_resumen_tarjeta(
        sdb, esc["beto"].id, esc["visa_beto"].id, fecha_pago=HOY, fecha_resumen=VENCE, commit=True
    )
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    _eliminar(esc, gasto["mi_anotacion"]["transaccion_id"])
    de_beto = (esc["beto"].id, esc["banco_beto"].id)
    assert numeros_usuario(sdb, *de_beto, hoy=FIN) == (D("-9000.00"), CERO, CERO, D("6000.00"), CERO)

    usar_usuario(monkeypatch, esc["ana"])
    r = api.put(f"/division/grupos/{gid}/gastos/{gasto['id']}", json={
        "version": gasto["version"], "descripcion": "Cena", "total": "9600", "fecha": "2026-12-05",
        "pagadores": [{"participante_id": pids["Beto"]}],
        "partes": [{"participante_id": pids[n]} for n in ("Ana", "Beto", "Caro")],
    })
    assert r.status_code == 200, r.text
    usar_usuario(monkeypatch, esc["beto"])
    assert api.post("/division/unirse", json={"token": tok}).status_code == 200
    assert numeros_usuario(sdb, *de_beto, hoy=FIN) == (
        D("-9000.00"), D("3200.00"), CERO, D("6400.00"), CERO
    )
    nueva = api.get(f"/division/grupos/{gid}/gastos/{gasto['id']}").json()["mi_anotacion"]["transaccion_id"]
    assert [c.pagada for c in _cuotas(sdb, nueva)] == [True]


def test_bt5b_con_un_descuento_mayor_que_mi_parte(sdb, monkeypatch):
    """BT5b: 9000 con 4000 de descuento que no compartí: pago 5000 y me deben 6000; sobran 1000."""
    esc = _esc_resumen(sdb, monkeypatch)
    gasto = _cena_visa(esc, ajuste={"tipo": "descuento", "monto": "4000", "compartir": False})
    _pagar(sdb, esc)
    _borrar(esc)
    antes = numeros(sdb, esc, hoy=FIN)
    assert antes == (D("-5000.00"), CERO, D("1000.00"), D("6000.00"), CERO)
    _eliminar(esc, gasto["mi_anotacion"]["transaccion_id"])
    assert numeros(sdb, esc, hoy=FIN) == antes
    assert [m for _f, m in _prestados(sdb, esc)] == [D("1000")]


# ---- Lo que estaba sin resolver ----


def test_bt6_lo_que_estaba_en_duda_o_sin_aprobar_queda_guardado(sdb, monkeypatch):
    """BT6: Cena 9000 en duda y Taxi 600 de Caro sin aprobar; lo eliminado no vuelve."""
    esc = _esc_resumen(sdb, monkeypatch)
    api, gid, pids, caro = esc["api"], esc["gid"], esc["pids"], esc["caro"]
    cena = cargar_cena(esc, total="9000")
    otra = cargar_cena(esc, descripcion="Otra", total="300")
    r = caro.post(
        f"/division/invitado/grupos/{gid}/gastos/{otra['id']}/objetar", json={"version": otra["version"]}
    )
    assert r.status_code == 200, r.text
    otra = api.get(f"/division/grupos/{gid}/gastos/{otra['id']}").json()
    r = api.delete(f"/division/grupos/{gid}/gastos/{otra['id']}?version={otra['version']}")
    assert r.status_code in (200, 204), r.text
    r = caro.post(
        f"/division/invitado/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": cena["version"]}
    )
    assert r.status_code == 200, r.text
    v = api.get(f"/division/grupos/{gid}").json()["version"]
    assert api.patch(f"/division/grupos/{gid}", json={"version": v, "aprueba_dueno": True}).status_code == 200
    r = caro.post(f"/division/invitado/grupos/{gid}/gastos", json={
        "descripcion": "Taxi", "total": "600", "pagadores": [{"participante_id": pids["Caro"]}],
    })
    assert r.status_code == 201 and r.json()["estado"] == "pendiente", r.text
    de_beto = (esc["beto"].id, esc["banco_beto"].id)
    assert numeros(sdb, esc) == (CERO,) * 5 and numeros_usuario(sdb, *de_beto) == (CERO,) * 5

    refrescos = []
    monkeypatch.setattr(
        avisos, "emitir_evento_actualizacion", lambda _db, uid, que: refrescos.append((uid, que))
    )
    _borrar(esc)
    assert {(esc["beto"].id, q) for q in ("transacciones", "billeteras")} <= set(refrescos)
    # Ana: puso 9000, le tocan 3000 + 200. Beto: 3000 + 200, no puso nada.
    assert numeros(sdb, esc) == (D("-9000.00"), D("3200.00"), CERO, D("5800.00"), CERO)
    assert numeros_usuario(sdb, *de_beto) == (CERO, D("3200.00"), CERO, CERO, D("3200.00"))
    gastos = {g.descripcion: g for g in sdb.scalars(select(GastoDivision)).all()}
    assert (gastos["Cena"].estado, gastos["Cena"].duda_por_id) == ("firme", None)
    assert gastos["Otra"].borrado_en is not None
    evento = sdb.scalar(select(EventoDivision).where(EventoDivision.tipo == "grupo_borrado"))
    assert set(evento.antes["gastos_sin_resolver"]) == {str(gastos["Cena"].id), str(gastos["Taxi"].id)}


@pytest.mark.parametrize("anotar,gasto", [("nunca", CERO), ("preguntar", CERO)])
def test_bt7_se_respeta_lo_que_eligio_cada_persona(sdb, monkeypatch, anotar, gasto):
    """BT7: con 'nunca' no se anota nada; con 'preguntar', solo la deuda, igual que los demás gastos."""
    esc = _esc_resumen(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    usar_usuario(monkeypatch, esc["beto"])
    assert api.patch(f"/division/grupos/{gid}/mi-anotacion", json={"anotar": anotar}).status_code == 200
    usar_usuario(monkeypatch, esc["ana"])
    cena = cargar_cena(esc, total="9000")
    r = api.post(f"/division/grupos/{gid}/gastos/{cena['id']}/objetar", json={"version": cena["version"]})
    assert r.status_code == 200, r.text
    _borrar(esc)
    debe = CERO if anotar == "nunca" else D("3000.00")
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (CERO, gasto, CERO, CERO, debe)
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)


# ---- Corregir el monto con tarjeta ----


@pytest.mark.parametrize("pagada", [False, True])
@pytest.mark.parametrize("por", ["movimientos", "cuotas"])
def test_bt8_corregir_el_monto_en_tres_cuotas(sdb, monkeypatch, pagada, por):
    """BT8: 9000 que eran 10000: la diferencia es mía; la cuota pagada sigue pagada y no se pide más."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, 3)["mi_anotacion"]["transaccion_id"]
    pago = _pagar(sdb, esc) if pagada else None
    _borrar(esc)
    banco = saldo_cuenta(sdb, esc["banco"].id)
    if por == "movimientos":
        r = esc["api"].patch(f"/transacciones/{tx_id}", json={"monto": "10000", "descripcion": "Asado"})
        assert (r.status_code, r.json()["descripcion"]) == (200, "Asado")
    else:
        grupo = sdb.get(GrupoCuotas, sdb.get(Transaccion, UUID(tx_id)).grupo_cuotas_id)
        cuotas_service.actualizar_grupo(sdb, grupo, GrupoCuotasUpdate(monto_total_nuevo=D("10000")))
    cuotas = _cuotas(sdb, tx_id)
    montos = [D("3333.33"), D("3333.33"), D("3333.34")]
    assert [c.monto_proyectado for c in cuotas] == montos == [c.transaccion.monto for c in cuotas]
    assert [c.pagada for c in cuotas] == [pagada, False, False]
    assert cuotas[0].transaccion_pago_id == (pago.id if pagada else None)
    grupo = sdb.get(GrupoCuotas, cuotas[0].grupo_id)
    assert grupo.monto_total == grupo.total_financiado == D("10000") == sdb.get(Transaccion, UUID(tx_id)).monto
    assert numeros(sdb, esc, hoy=FIN) == (banco, D("4000.00"), CERO, D("6000.00"), CERO)


def test_bt9_el_tope_cuenta_una_vez_el_reintegro_con_tarjeta(sdb, monkeypatch):
    """BT9: 6000 de los otros y 900 de reintegro: baja hasta 6900 y no menos."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc)["mi_anotacion"]["transaccion_id"]
    _borrar(esc)
    url = f"/transacciones/{tx_id}"
    r = esc["api"].put(f"{url}/reintegro", json={"monto": "900", "recibido": True, "fecha": "2026-12-21"})
    assert r.status_code == 200, r.text
    r = esc["api"].patch(url, json={"monto": "6899.99"})
    assert (r.status_code, mensaje_error(r)) == (400, tg.TEXTO_MENOS_QUE_LO_DE_OTROS)
    sdb.rollback()
    assert esc["api"].patch(url, json={"monto": "6900"}).status_code == 200
    assert numeros(sdb, esc, hoy=FIN)[1:] == (CERO, CERO, D("6000.00"), CERO)


@pytest.mark.parametrize("pagada", [False, True])
def test_bt10_con_tarjeta_solo_el_monto(sdb, monkeypatch, pagada):
    """BT10: la fecha no se cambia; con el resumen pagado no se manda a cargarla de nuevo."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc)["mi_anotacion"]["transaccion_id"]
    if pagada:
        _pagar(sdb, esc)
    _borrar(esc)
    texto = tg.TEXTO_COMPRA_EN_RESUMEN if pagada else tg.TEXTO_GRUPO_BORRADO_PARTE
    assert problemas_texto_web(texto) == []
    for cambio in ({"fecha": "2026-12-06"}, {"monto": "9500", "fecha": "2026-12-06"}):
        r = esc["api"].patch(f"/transacciones/{tx_id}", json=cambio)
        assert (r.status_code, mensaje_error(r)) == (400, texto)
        sdb.rollback()


def test_bt11_prepagada_o_con_interes_no_se_corrige(sdb, monkeypatch):
    """BT11: con cuotas prepagadas o con interés el monto no se toca."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, 3)["mi_anotacion"]["transaccion_id"]
    _borrar(esc)
    grupo = sdb.get(GrupoCuotas, sdb.get(Transaccion, UUID(tx_id)).grupo_cuotas_id)
    grupo.tiene_interes = True
    sdb.commit()
    assert esc["api"].patch(f"/transacciones/{tx_id}", json={"monto": "10000"}).status_code == 400
    sdb.rollback()
    grupo.tiene_interes = False
    sdb.commit()
    cuotas_service.prepagar_grupo(sdb, grupo.id, esc["ana"].id, esc["banco"].id, commit=True)
    assert esc["api"].patch(f"/transacciones/{tx_id}", json={"monto": "10000"}).status_code == 400
    sdb.rollback()
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)


def test_bt12_con_el_grupo_vivo_o_habiendo_salido_no_se_corrige(sdb, monkeypatch):
    """BT12: con el grupo vivo se cambia en el grupo, también desde la pantalla de cuotas."""
    esc = _esc_resumen(sdb, monkeypatch)
    tx_id = _cena_visa(esc, 3)["mi_anotacion"]["transaccion_id"]
    r = esc["api"].patch(f"/transacciones/{tx_id}", json={"monto": "10000"})
    assert (r.status_code, mensaje_error(r)) == (400, tg.TEXTO_GRUPO_EDITAR)
    sdb.rollback()
    grupo = sdb.get(GrupoCuotas, sdb.get(Transaccion, UUID(tx_id)).grupo_cuotas_id)
    with pytest.raises(Exception) as exc:
        cuotas_service.actualizar_grupo(sdb, grupo, GrupoCuotasUpdate(monto_total_nuevo=D("10000")))
    assert exc.value.detail == tg.TEXTO_GRUPO_EDITAR
    sdb.rollback()
    for anot in sdb.scalars(select(AnotacionDivision)).all():
        anot.congelada = True
    sdb.commit()
    r = esc["api"].patch(f"/transacciones/{tx_id}", json={"monto": "10000"})
    assert (r.status_code, mensaje_error(r)) == (400, tg.TEXTO_GRUPO_SALIDO_PARTE)
