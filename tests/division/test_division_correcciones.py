"""
7.14 D2 — Correcciones de la revisión: compra prepagada (CO1), reintegro mayor que mi parte (CO2),
filas de un reintegro (CO3), categoría propia (CO4), cuenta archivada (CO5), "borrá eso" por
WhatsApp (CO6) y aviso de sin saldo (CO7).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from app.core.reglas_texto_web import problemas_texto_web
from app.core.reglas_texto_wpp import problemas_texto_wpp
from app.models.billetera import EstadoBilletera
from app.models.categoria import Categoria
from app.models.conversacion_wpp import ConversacionWpp
from app.models.division import AnotacionDivision
from app.models.notificacion import Notificacion, TipoNotificacion
from app.models.transaccion import OrigenTransaccion, Transaccion
from app.routers.whatsapp import enriquecedores, handlers_deshacer
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    cuotas_service,
    que_es_plata_service,
    reintegro_service,
    saldo_programado_service,
    transaccion_de_grupo,
    transaccion_service,
    whatsapp_service,
)
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    cargar_cena,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    foto,
    gasto_total,
    ingreso_total,
    numeros,
    resumen,
    saldo_cuenta,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error

FIN = date(2027, 12, 31)
# Cena de 10000 entre tres con 5000 de reintegro que me quedo: mi parte es 3333.34.
ME_LO_QUEDO = (D("-5000.00"), CERO, D("1666.66"), D("6666.66"), CERO)
AN1 = (D("-10000.00"), D("3333.34"), CERO, D("6666.66"), CERO)


def _ruta(esc: dict, gasto: dict, resto: str = "") -> str:
    return f"/division/grupos/{esc['gid']}/gastos/{gasto['id']}{resto}"


def _put(esc: dict, gasto: dict, version: int, **cambios):
    return esc["api"].put(_ruta(esc, gasto), json={
        "version": version, "descripcion": gasto["descripcion"], "total": gasto["total"],
        "categoria": gasto.get("categoria"), "subcategoria": gasto.get("subcategoria"),
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
    } | cambios)


def _reintegro(esc: dict, gasto: dict, monto: str, version: int = 1, **datos):
    r = esc["api"].post(
        _ruta(esc, gasto, "/reintegro"), json={"version": version, "monto": monto, **datos}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _tele(esc: dict) -> dict:
    return cargar_cena(
        esc, descripcion="Tele", total="30000",
        mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
    )


def _compra(sdb, gasto: dict) -> Transaccion:
    sdb.expire_all()
    return sdb.get(Transaccion, UUID(gasto["mi_anotacion"]["transaccion_id"]))


def _prepagar(sdb, esc: dict, gasto: dict) -> None:
    cuotas_service.prepagar_grupo(
        sdb, _compra(sdb, gasto).grupo_cuotas_id, esc["ana"].id, esc["banco"].id, commit=True
    )


def _que_empieza(sdb, inicio: str) -> Transaccion:
    sdb.expire_all()
    return sdb.scalars(select(Transaccion).where(Transaccion.descripcion.startswith(inicio))).one()


def _frena(operar, texto: str) -> None:
    with pytest.raises(HTTPException) as exc:
        operar()
    assert (exc.value.status_code, exc.value.detail) == (400, texto)


# --- CO1


def test_co1_prepagada_no_se_rehace_pero_se_puede_editar(sdb, monkeypatch):
    """Cambiar monto, fecha, pago o sacarme de quienes pagaron frena; nombre, categoría y reparto no."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = _tele(esc)
    _prepagar(sdb, esc, gasto)
    uid, pids = esc["ana"].id, esc["pids"]
    antes = foto(sdb)
    for cambios in (
        {"total": "33000"}, {"fecha": "2026-12-20"}, {"mi_pago": {"cuenta_id": str(esc["banco"].id)}},
        {"pagadores": [{"participante_id": pids["Beto"]}]},
    ):
        r = _put(esc, gasto, 1, **cambios)
        assert (r.status_code, mensaje_error(r)) == (400, errores.PAGO_PREPAGADO), cambios
        sdb.rollback()
        assert foto(sdb) == antes, cambios

    r = _put(
        esc, gasto, 1, descripcion="Tele nueva", categoria="Transporte",
        partes=[{"participante_id": pids[n]} for n in ("Ana", "Beto")],
    )
    assert r.status_code == 200, r.text
    assert gasto_total(sdb, uid, hoy=FIN) == D("15000.00")
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-30000.00")
    # Con el nombre cambiado se sigue sabiendo que está prepagada.
    assert mensaje_error(_put(esc, gasto, 2, total="33000")) == errores.PAGO_PREPAGADO
    sdb.rollback()
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def test_co1_eliminar_restaurar_y_elegir_el_prepago(sdb, monkeypatch):
    """Al restaurar falta elegir el pago; con el movimiento del prepago queda mi parte sola."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = _tele(esc)
    _prepagar(sdb, esc, gasto)
    uid = esc["ana"].id
    assert esc["api"].delete(_ruta(esc, gasto) + "?version=1").status_code == 200
    assert gasto_total(sdb, uid, hoy=FIN) == D("30000.00")
    r = esc["api"].post(_ruta(esc, gasto, "/restaurar"), json={"version": 2})
    assert r.status_code == 200 and r.json()["mi_anotacion"]["estado"] == "falta_pago", r.text
    assert gasto_total(sdb, uid, hoy=FIN) == D("30000.00")
    prepago = _que_empieza(sdb, "Prepago de 3")
    r = _put(esc, gasto, 3, mi_pago={"transaccion_id": str(prepago.id)})
    assert r.status_code == 200, r.text
    assert gasto_total(sdb, uid, hoy=FIN) == D("10000.00")
    assert [d.saldo for d in resumen(sdb, uid).te_deben] == [D("20000.00")]
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def _restaurar_prepagada(sdb, esc: dict) -> tuple[dict, Transaccion]:
    gasto = _tele(esc)
    _prepagar(sdb, esc, gasto)
    assert esc["api"].delete(_ruta(esc, gasto) + "?version=1").status_code == 200
    assert esc["api"].post(_ruta(esc, gasto, "/restaurar"), json={"version": 2}).status_code == 200
    return gasto, _que_empieza(sdb, "Prepago de 3")


@pytest.mark.parametrize("pago", ["tarjeta", "cuenta"])
def test_co1_restaurada_no_se_paga_de_nuevo_mientras_exista_el_prepago(sdb, monkeypatch, pago):
    """Tarjeta o cuenta frenan, también después de elegir el prepago; si se lo elimina, se puede."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto, prepago = _restaurar_prepagada(sdb, esc)
    uid, prepago_id = esc["ana"].id, prepago.id
    mi_pago = (
        {"tarjeta_id": str(esc["visa"].id), "cuotas": 3} if pago == "tarjeta"
        else {"cuenta_id": str(esc["banco"].id)}
    )

    def _no_deja(version: int) -> None:
        antes = foto(sdb)
        r = _put(esc, gasto, version, mi_pago=mi_pago)
        assert (r.status_code, mensaje_error(r)) == (400, errores.PAGO_YA_PREPAGADO)
        sdb.rollback()
        assert foto(sdb) == antes

    def _version(r) -> int:
        assert r.status_code == 200, r.text
        return r.json()["version"]

    _no_deja(3)
    # Cambiar el nombre, o eliminar y restaurar otra vez, no hace olvidar el prepago.
    v = _version(_put(esc, gasto, 3, descripcion="Tele nueva"))
    _no_deja(v)
    v = _version(esc["api"].delete(_ruta(esc, gasto) + f"?version={v}"))
    v = _version(esc["api"].post(_ruta(esc, gasto, "/restaurar"), json={"version": v}))
    _no_deja(v)
    v = _version(_put(esc, gasto, v, mi_pago={"transaccion_id": str(prepago_id)}))
    assert gasto_total(sdb, uid, hoy=FIN) == D("10000.00")
    _no_deja(v)
    v = _version(_put(esc, gasto, v, mi_pago=None))
    transaccion_service.eliminar_transaccion(sdb, uid, prepago_id)
    _version(_put(esc, gasto, v, mi_pago=mi_pago))
    assert gasto_total(sdb, uid, hoy=FIN) == D("10000.00")
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def test_co1_salir_y_volver_a_entrar_no_olvida_el_prepago(sdb, monkeypatch):
    """Si dejo de estar en el gasto y después vuelvo como quien pagó, sigue frenando."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto, _ = _restaurar_prepagada(sdb, esc)
    pids = esc["pids"]
    r = _put(
        esc, gasto, 3, pagadores=[{"participante_id": pids["Beto"]}],
        partes=[{"participante_id": pids[n]} for n in ("Beto", "Caro")],
    )
    assert r.status_code == 200, r.text
    assert gasto_total(sdb, esc["ana"].id, hoy=FIN) == D("30000.00")
    r = _put(esc, gasto, 4, mi_pago={"cuenta_id": str(esc["banco"].id)})
    assert (r.status_code, mensaje_error(r)) == (400, errores.PAGO_YA_PREPAGADO)
    sdb.rollback()
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_co1_una_compra_enganchada_y_prepagada_se_puede_cambiar(sdb, monkeypatch):
    """La compra ya era mía: al soltarla queda como estaba y el gasto se paga con otra cosa."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    tx = transaccion_service.crear_transaccion(sdb, uid, TransaccionCreate(
        tipo="egreso", monto=D("30000"), moneda="ARS", fecha=HOY, descripcion="Tele",
        metodo_pago="credito", categoria_id=esc["cats"]["comida"]["categoria"].id,
        billetera_id=esc["banco"].id, tarjeta_id=esc["visa"].id, es_padre_cuotas=True,
        info_cuotas=InfoCuotas(
            cantidad_cuotas=3, cuota_inicial=1, tiene_interes=False, tasa_interes=None,
            monto_total=D("30000"), proximo_resumen=False,
        ),
    ))
    gasto = cargar_cena(esc, total="30000", mi_pago={"transaccion_id": str(tx.id)})
    _prepagar(sdb, esc, gasto)
    r = _put(esc, gasto, 1, mi_pago={"cuenta_id": str(esc["banco"].id)})
    assert r.status_code == 200, r.text
    # Son dos compras distintas: la mía entera y mi parte de la del grupo.
    assert gasto_total(sdb, uid, hoy=FIN) == D("40000.00")
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


# --- CO2


def test_co2_me_lo_quedo_o_lo_reparto(sdb, monkeypatch):
    """5000 que me quedo: gasto 0 e ingreso 1666.66. Se cambia a repartido, se vuelve y se quita."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    det = _reintegro(esc, gasto, "5000")
    assert (det["reintegro"]["repartido"], det["reintegro"]["de_mas"]) == (False, "1666.66")
    assert numeros(sdb, esc) == ME_LO_QUEDO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    det = _reintegro(esc, gasto, "5000", repartir=True)
    assert (det["reintegro"]["repartido"], det["reintegro"]["de_mas"]) == (True, "0.00")
    assert numeros(sdb, esc) == (D("-5000.00"), D("1666.67"), CERO, D("3333.33"), CERO)
    det = _reintegro(esc, gasto, "5000", det["version"])
    assert det["reintegro"]["de_mas"] == "1666.66" and numeros(sdb, esc) == ME_LO_QUEDO

    # Hasta el total de la compra; más chico que mi parte no deja ingreso.
    assert _reintegro(esc, gasto, "10000", det["version"])["reintegro"]["de_mas"] == "6666.66"
    assert numeros(sdb, esc) == (CERO, CERO, D("6666.66"), D("6666.66"), CERO)
    assert _reintegro(esc, gasto, "3333.34", det["version"])["reintegro"]["de_mas"] == "0.00"
    r = esc["api"].delete(_ruta(esc, gasto, f"/reintegro?version={det['version']}"))
    assert r.status_code == 200 and numeros(sdb, esc) == AN1
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_co2_cambia_el_reparto(sdb, monkeypatch):
    """Sacarme del reparto deja todo el reintegro como ingreso; volver a entrar lo baja."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    _reintegro(esc, gasto, "3000")
    pids = esc["pids"]
    r = _put(esc, gasto, 1, partes=[{"participante_id": pids[n]} for n in ("Beto", "Caro")])
    assert r.status_code == 200, r.text
    assert numeros(sdb, esc) == (D("-7000.00"), CERO, D("3000.00"), D("10000.00"), CERO)
    r = _put(esc, gasto, 2, partes=[{"participante_id": pids[n]} for n in ("Ana", "Beto")])
    assert numeros(sdb, esc) == (D("-7000.00"), D("2000.00"), CERO, D("5000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_co2_enganchada_con_reintegro_y_otra_parte_devuelta(sdb, monkeypatch):
    """Enganchar una compra con reintegro cuenta lo de más; al soltarla vuelve a como estaba."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    tx = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000")
    plata = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "1000")
    que_es_plata_service.responder(
        sdb, uid, plata.id, "parte_de_gasto", gasto_id=tx.id, commit=True
    )
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, tx.id, D("5000"), True, HOY)
    suelto = numeros(sdb, esc)
    assert suelto == (D("-4000.00"), D("4000.00"), CERO, CERO, CERO)

    gasto = cargar_cena(esc, total="9000", mi_pago={"transaccion_id": str(tx.id)})
    # De los 10000: 6000 de otros, 1000 ya devueltos y 5000 del banco. Sobran 2000.
    assert numeros(sdb, esc) == (D("-4000.00"), CERO, D("2000.00"), D("6000.00"), CERO)
    # La parte que habían devuelto resulta ser otra cosa: sobra 1000 menos.
    que_es_plata_service.responder(sdb, uid, plata.id, "me_pagaron", commit=True)
    assert numeros(sdb, esc) == (D("-4000.00"), CERO, D("2000.00"), D("6000.00"), CERO)
    assert _que_empieza(sdb, "Te quedó del reintegro").monto == D("1000.00")
    verificar_invariantes_grupo(sdb, uid, esc["gid"])

    assert esc["api"].delete(_ruta(esc, gasto) + "?version=1").status_code == 200
    assert numeros(sdb, esc) == (D("-4000.00"), D("5000.00"), D("1000.00"), CERO, CERO)


@pytest.mark.parametrize("cuotas", [1, 3])
def test_co2_con_tarjeta(sdb, monkeypatch, cuotas):
    """Con tarjeta, lo de más va el día del reintegro y no en el resumen, que es solo cuándo se cobra."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    gasto = cargar_cena(esc, mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": cuotas})
    _reintegro(esc, gasto, "5000")
    for _ in range(2):  # La segunda vez, el mismo reintegro cargado de nuevo.
        assert gasto_total(sdb, uid, hoy=FIN) == CERO
        assert ingreso_total(sdb, uid, hoy=FIN) == D("1666.66")
        assert _que_empieza(sdb, "Reintegro de más").fecha == HOY
        assert _que_empieza(sdb, "Te quedó del reintegro").fecha == HOY
        assert ingreso_total(sdb, uid, hoy=HOY) == D("1666.66")
        if cuotas == 1:  # Compra y reintegro cuentan el mismo día: ningún mes queda en negativo.
            assert gasto_total(sdb, uid, hoy=HOY) == CERO
        assert saldo_cuenta(sdb, esc["banco"].id) == CERO
        verificar_invariantes_grupo(sdb, uid, esc["gid"])
        _reintegro(esc, gasto, "4999")
        _reintegro(esc, gasto, "5000")


def test_co2_desde_transacciones(sdb, monkeypatch):
    """El reintegro que me quedo también se carga, cambia y quita desde la compra."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    compra_id = _compra(sdb, cargar_cena(esc)).id
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, compra_id, D("5000"), True, HOY)
    assert numeros(sdb, esc) == ME_LO_QUEDO
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, compra_id, D("3000"), True, HOY)
    assert numeros(sdb, esc) == (D("-7000.00"), D("333.34"), CERO, D("6666.66"), CERO)
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, compra_id, D("5000"), True, HOY)
    transaccion_service.eliminar_transaccion(sdb, uid, _que_empieza(sdb, "Reintegro: ").id)
    assert numeros(sdb, esc) == AN1
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, compra_id, D("5000"), True, HOY)
    # Todavía no llegó: no baja el gasto ni deja ingreso.
    reintegro_service.registrar_o_actualizar_reintegro(sdb, uid, compra_id, D("5000"), False)
    assert numeros(sdb, esc) == AN1
    reintegro_service.eliminar_reintegro(sdb, uid, compra_id)
    assert numeros(sdb, esc) == AN1
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def test_co2_eliminar_restaurar_y_borrar_el_grupo(sdb, monkeypatch):
    """Eliminar y restaurar lo rehace; borrar el grupo dejando no cambia nada y después se elimina."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    _reintegro(esc, gasto, "5000")
    assert esc["api"].delete(_ruta(esc, gasto) + "?version=1").status_code == 200
    assert numeros(sdb, esc) == (CERO,) * 5
    r = esc["api"].post(_ruta(esc, gasto, "/restaurar"), json={"version": 2})
    assert r.status_code == 200 and numeros(sdb, esc) == ME_LO_QUEDO
    compra = _compra(sdb, r.json())
    r = esc["api"].delete(f"/division/grupos/{esc['gid']}?version=1")
    assert r.status_code == 204 and numeros(sdb, esc) == ME_LO_QUEDO
    # Quitar el reintegro con el grupo borrado se lleva también lo de más.
    fila = _que_empieza(sdb, "Te quedó del reintegro")
    _frena(
        lambda: transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, fila.id),
        transaccion_de_grupo.TEXTO_DE_UN_REINTEGRO,
    )
    reintegro_service.eliminar_reintegro(sdb, esc["ana"].id, compra.id)
    assert numeros(sdb, esc) == AN1
    reintegro_service.registrar_o_actualizar_reintegro(
        sdb, esc["ana"].id, compra.id, D("5000"), True, HOY
    )
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, compra.id)
    assert numeros(sdb, esc) == (D("-6666.66"), CERO, CERO, D("6666.66"), CERO)


# --- CO3


@pytest.mark.parametrize("repartir, texto", [
    (True, transaccion_service.TEXTO_REINTEGRO_DE_GRUPO),
    (False, transaccion_de_grupo.TEXTO_DE_UN_REINTEGRO),
])
def test_co3_las_filas_del_reintegro_no_cambian_de_plata(sdb, monkeypatch, repartir, texto):
    """Monto, fecha o cuenta frenan en el reintegro y en lo de más; el nombre se puede cambiar."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    _reintegro(esc, gasto, "5000", repartir=repartir)
    uid = esc["ana"].id
    filas = [("Reintegro: ", texto)]
    if not repartir:
        filas += [("Reintegro de más", texto), ("Te quedó del reintegro", texto)]
    for inicio, esperado in filas:
        fila_id = _que_empieza(sdb, inicio).id
        antes = foto(sdb)
        for cambio in ({"monto": D("1000")}, {"fecha": date(2026, 12, 1)}):
            _frena(
                lambda: transaccion_service.actualizar_transaccion(
                    sdb, uid, fila_id, TransaccionUpdate(**cambio)
                ),
                esperado,
            )
            sdb.rollback()
            assert foto(sdb) == antes
        transaccion_service.actualizar_transaccion(
            sdb, uid, fila_id, TransaccionUpdate(descripcion=f"{inicio}del banco")
        )
    assert problemas_texto_web(texto) == []


# --- CO4


@pytest.mark.parametrize("pago", ["cuenta", "tarjeta"])
def test_co4_la_categoria_que_elegi_no_se_pisa(sdb, monkeypatch, pago):
    """Sin tocarla sigue a la del gasto; si la cambié a mano queda, también al rehacer la compra."""
    esc = armar_escenario(sdb, monkeypatch)
    uid, comida, transporte = (
        esc["ana"].id, esc["cats"]["comida"]["categoria"].id, esc["cats"]["transporte"]["categoria"].id
    )
    mi_pago = (
        {"cuenta_id": str(esc["banco"].id)} if pago == "cuenta"
        else {"tarjeta_id": str(esc["visa"].id), "cuotas": 3}
    )
    gasto = cargar_cena(esc, categoria="Gastronomía", mi_pago=mi_pago)
    compra_id = _compra(sdb, gasto).id

    def _categorias() -> set:
        sdb.expire_all()
        return set(sdb.scalars(select(Transaccion.categoria_id).where(
            Transaccion.tipo == "egreso", Transaccion.rol_deuda.is_(None)
        )).all())

    # La del gasto cambia: la compra la sigue sin rehacerse, con sus cuotas y sus partes.
    r = _put(esc, gasto, 1, categoria="Transporte")
    assert r.status_code == 200 and UUID(r.json()["mi_anotacion"]["transaccion_id"]) == compra_id
    assert _categorias() == {transporte}

    otra = Categoria(nombre="Salud", tipo="egreso")
    sdb.add(otra)
    sdb.commit()
    transaccion_service.actualizar_transaccion(sdb, uid, compra_id, TransaccionUpdate(categoria_id=otra.id))
    r = _put(esc, gasto, 2, categoria="Gastronomía")
    assert r.status_code == 200 and _compra(sdb, gasto).categoria_id == otra.id
    r = _put(esc, gasto, 3, categoria="Gastronomía", total="12000")
    assert r.status_code == 200, r.text
    assert r.json()["categoria"] == "Gastronomía"
    assert _categorias() == {otra.id} and comida not in _categorias()
    verificar_invariantes_grupo(sdb, uid, esc["gid"])


def test_co4_la_de_un_gasto_que_pago_otro(sdb, monkeypatch):
    """"Pagó otro" también conserva la categoría que le puse."""
    esc = armar_escenario(sdb, monkeypatch)
    beto = [{"participante_id": esc["pids"]["Beto"]}]
    gasto = cargar_cena(esc, categoria="Gastronomía", pagadores=beto, mi_pago=None)
    transporte = esc["cats"]["transporte"]["categoria"].id
    transaccion_service.actualizar_transaccion(
        sdb, esc["ana"].id, _que_empieza(sdb, "Pagó otro").id, TransaccionUpdate(categoria_id=transporte)
    )
    assert _put(esc, gasto, 1, total="12000", pagadores=beto).status_code == 200
    fila = _que_empieza(sdb, "Pagó otro")
    assert (fila.monto, fila.categoria_id) == (D("4000.00"), transporte)


# --- CO5


@pytest.mark.parametrize("con_mi_pago", [False, True])
def test_co5_con_la_cuenta_archivada(sdb, monkeypatch, con_mi_pago):
    """Nombre y reparto se cambian igual; cambiar el monto pide otra cuenta."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    esc["banco"].estado = EstadoBilletera.ARCHIVADA
    sdb.commit()
    pago = {"mi_pago": {"cuenta_id": str(esc["banco"].id)}} if con_mi_pago else {}
    r = _put(
        esc, gasto, 1, descripcion="Cena rica",
        partes=[{"participante_id": esc["pids"][n]} for n in ("Ana", "Beto")], **pago,
    )
    assert r.status_code == 200, r.text
    assert r.json()["mi_anotacion"]["transaccion_id"] == gasto["mi_anotacion"]["transaccion_id"]
    assert numeros(sdb, esc) == (D("-10000.00"), D("5000.00"), CERO, D("5000.00"), CERO)
    r = _put(esc, gasto, 2, total="12000", **pago)
    assert (r.status_code, mensaje_error(r)) == (400, errores.CUENTA_NO_MUEVE)
    sdb.rollback()
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


# --- CO6


@pytest.mark.parametrize("que", ["compra", "reintegro", "suelto"])
@pytest.mark.parametrize("pedido", ["borrá eso", "no, eran 8000"])
def test_co6_lo_de_un_grupo_no_se_toca_por_whatsapp(sdb, monkeypatch, que, pedido):
    """Contesta dónde hacerlo, sin proponer nada; un gasto sin grupo sigue como siempre."""
    esc = armar_escenario(sdb, monkeypatch)
    dicho: list[str] = []
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda *a, **k: dicho.append(a[1]))
    tx = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000")
    if que != "suelto":
        gasto = cargar_cena(esc, mi_pago={"transaccion_id": str(tx.id)})
        if que == "reintegro":
            _reintegro(esc, gasto, "3000", repartir=True)
            tx = _que_empieza(sdb, "Reintegro: ")
    tx.origen = OrigenTransaccion.IA_WPP
    sdb.commit()
    sdb.refresh(tx)
    # SQLite guarda la fecha sin zona: se le agrega para que corra el buscador real.
    set_committed_value(tx, "fecha_creacion", datetime.now(timezone.utc))
    monkeypatch.setattr(sdb, "expire_all", lambda: None)

    borrar = pedido.startswith("borrá")
    manejar = handlers_deshacer.manejar_deshacer if borrar else handlers_deshacer.manejar_corregir
    assert manejar(pedido, esc["ana"], sdb, "549") is True
    esperado = (
        f"Lo de un grupo no se {'borra' if borrar else 'cambia'} por acá. Hacelo en miargentum.com"
    )
    conv = sdb.scalars(select(ConversacionWpp).order_by(ConversacionWpp.fecha.desc())).first()
    if que == "suelto":
        assert dicho != [esperado] and conv.accion_ejecutada is None
    else:
        assert dicho == [esperado] and conv.accion_ejecutada == "sin_efecto"
        assert problemas_texto_wpp(esperado) == []
        fuente = open(enriquecedores.__file__, encoding="utf-8").read()
        assert esperado in fuente  # Cuando lo entiende la IA contesta lo mismo.


# --- CO7


def test_co7_el_aviso_de_sin_saldo_es_solo_por_plata_que_se_mueve(sdb, monkeypatch):
    """Un par de un grupo no avisa; un gasto programado de verdad sí."""
    esc = armar_escenario(sdb, monkeypatch)
    esc["banco"].saldo_actual = esc["banco"].saldo_inicial = D("-500")
    sdb.commit()
    _tele(esc)

    def _avisos() -> int:
        return len(sdb.scalars(
            select(Notificacion).where(Notificacion.tipo == TipoNotificacion.SALDO_CERO)
        ).all())

    al_principio = _avisos()
    monkeypatch.setattr(transaccion_service, "_hoy_argentina", lambda: date(2027, 2, 10))
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(sdb)
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-500.00") and _avisos() == al_principio

    suelto = crear_gasto_suelto(
        sdb, esc["ana"], esc["banco"], esc["cats"], "100", fecha=date(2027, 2, 20)
    )
    assert suelto.saldo_aplicado is False
    monkeypatch.setattr(transaccion_service, "_hoy_argentina", lambda: date(2027, 2, 21))
    saldo_programado_service.aplicar_movimientos_con_fecha_llegada(sdb)
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-600.00") and _avisos() == al_principio + 1


def test_co_las_anotaciones_no_guardan_filas_que_ya_no_estan(sdb, monkeypatch):
    """datos_pago solo nombra las dos filas vivas de lo de más."""
    esc = armar_escenario(sdb, monkeypatch)
    gasto = cargar_cena(esc)
    _reintegro(esc, gasto, "5000")
    assert _put(esc, gasto, 1, descripcion="Cena rica").status_code == 200
    sdb.expire_all()
    ids = sdb.scalars(select(AnotacionDivision)).one().datos_pago["reintegro_de_mas"]
    assert len(ids) == 2 and all(sdb.get(Transaccion, UUID(i)) is not None for i in ids)
    assert numeros(sdb, esc) == ME_LO_QUEDO
