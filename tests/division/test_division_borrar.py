"""
7.14 D2 parte 2 — Borrar un grupo: lo que ya está en las cuentas queda siempre (BG1-BG16).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text

from app.core.reglas_texto_web import problemas_texto_web
from app.models.deuda import Deuda, EstadoDeuda, MovimientoDeuda
from app.models.division import AnotacionDivision, EventoDivision, GrupoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transaccion import TipoTransaccion, Transaccion
from app.models.usuario import Usuario
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import cuotas_service, transaccion_de_grupo, transaccion_service, usuario_service
from app.services.division import errores
from app.services.division.textos import texto_evento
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
    gasto_total,
    numeros,
    resumen,
    sacar_todo,
    saldo_cuenta,
)
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error


def _borrar(esc: dict, version: int = 1, gid: str | None = None):
    return esc["api"].delete(f"/division/grupos/{gid or esc['gid']}?version={version}")


def _dejar(esc: dict, version: int = 1, gid: str | None = None) -> None:
    r = _borrar(esc, version, gid)
    assert r.status_code == 204, r.text


def _txs(sdb) -> list[Transaccion]:
    sdb.expire_all()
    return list(sdb.scalars(select(Transaccion)).all())


def _una(sdb, inicio: str) -> Transaccion:
    return next(t for t in _txs(sdb) if t.descripcion.startswith(inicio))


def _cuentas_en_orden(sdb, esc: dict) -> None:
    """El saldo de la cuenta es la suma de lo que movió saldo."""
    total = sum(
        (
            D(str(t.monto)) if t.tipo == TipoTransaccion.INGRESO else -D(str(t.monto))
            for t in _txs(sdb) if t.saldo_aplicado and t.billetera_id == esc["banco"].id
        ),
        CERO,
    )
    assert saldo_cuenta(sdb, esc["banco"].id) == total.quantize(D("0.01"))


def test_bg1_borra_sin_preguntar(sdb, monkeypatch):
    """BG1: con algo anotado o sin nada se borra igual, y lo anotado queda aunque pidan sacar."""
    esc = armar_escenario(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    vacio = crear_grupo_base(api, nombre="Vacío")
    assert vacio["tiene_anotado"] is False
    cargar_cena(esc)
    cargar_nafta(esc)
    assert api.get(f"/division/grupos/{gid}").json()["tiene_anotado"] is True

    antes = foto(sdb)
    r = _borrar(esc, version=9)
    assert (r.status_code, mensaje_error(r)) == (409, errores.GRUPO_CAMBIO)
    sdb.rollback()
    assert foto(sdb) == antes

    assert _borrar(esc, gid=vacio["id"]).status_code == 204
    assert api.get(f"/division/grupos/{vacio['id']}").status_code == 404
    # Solo con gastos de otros entre ellos tampoco hay nada mío.
    otros = crear_grupo_base(api, nombre="Otros")
    pids = ids_personas(otros)
    r = api.post(f"/division/grupos/{otros['id']}/gastos", json={
        "descripcion": "Taxi", "total": "500", "pagadores": [{"participante_id": pids["Beto"]}],
        "partes": [{"participante_id": pids["Beto"]}, {"participante_id": pids["Caro"]}],
    })
    assert r.status_code == 201, r.text
    assert _borrar(esc, gid=otros["id"]).status_code == 204

    # Un pedido viejo con anotado=sacar tampoco saca nada.
    con_datos = numeros(sdb, esc)
    assert api.delete(f"/division/grupos/{gid}?version=1&anotado=sacar").status_code == 204
    assert numeros(sdb, esc) == con_datos and con_datos != (CERO,) * 5


def test_bg2_dejar_no_cambia_ningun_numero(sdb, monkeypatch):
    """BG2: queda una deuda común con el mismo saldo; el grupo no existe más y se puede cobrar."""
    esc = armar_escenario(sdb, monkeypatch)
    api, gid = esc["api"], esc["gid"]
    cena = cargar_cena(esc)
    cargar_nafta(esc)
    esperado = (D("-10000.00"), D("5000.00"), CERO, D("5000.00"), CERO)
    assert numeros(sdb, esc) == esperado
    _dejar(esc)
    assert numeros(sdb, esc) == esperado
    deuda = resumen(sdb, esc["ana"].id).te_deben[0]
    assert (deuda.nombre, deuda.grupo_id) == ("Grupo Viaje", None)

    r = api.get(f"/division/grupos/{gid}")
    assert (r.status_code, mensaje_error(r)) == (404, errores.NO_EXISTE_GRUPO)
    for ruta in ("", "/gastos", "/pases", "/historial", f"/gastos/{cena['id']}"):
        assert api.get(f"/division/grupos/{gid}{ruta}").status_code == 404
    assert cargar_pase(esc, "Beto", "Ana", "10").status_code == 404
    assert _borrar(esc, 2).status_code == 404
    assert api.get("/division/grupos").json() == []
    assert api.get("/division/grupos?estado=archivado").json() == []
    assert api.get("/division/grupos?estado=borrado").status_code == 422
    # Es un borrado lógico y queda en el historial.
    grupo = sdb.get(GrupoDivision, UUID(gid))
    assert (grupo.estado, grupo.version) == ("borrado", 2) and grupo.fecha_borrado is not None
    ev = sdb.scalars(select(EventoDivision).where(EventoDivision.tipo == "grupo_borrado")).one()
    frase = texto_evento(ev.tipo, "Ana", ev.antes, ev.despues)
    assert frase == "Ana borró el grupo Viaje." and problemas_texto_web(frase) == []

    r = api.post(f"/deudas/{deuda.id}/pagos", json={
        "monto": "5000", "billetera_id": str(esc["banco"].id)})
    assert r.status_code == 201, r.text
    assert r.json()["estado"] == "saldada"
    assert numeros(sdb, esc) == (D("-5000.00"), D("5000.00"), CERO, CERO, CERO)


def test_bg3_dejar_con_saldo_en_contra(sdb, monkeypatch):
    """BG3: lo que debo pasa a Debés y se paga desde Deudas."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_nafta(esc)
    esperado = (CERO, D("1666.67"), CERO, CERO, D("1666.67"))
    assert numeros(sdb, esc) == esperado
    _dejar(esc)
    assert numeros(sdb, esc) == esperado
    deuda = resumen(sdb, esc["ana"].id).debes[0]
    assert deuda.grupo_id is None and deuda.sentido == "debes"
    r = esc["api"].post(f"/deudas/{deuda.id}/pagos", json={
        "monto": "1666.67", "billetera_id": str(esc["banco"].id)})
    assert r.status_code == 201, r.text
    assert numeros(sdb, esc) == (D("-1666.67"), D("1666.67"), CERO, CERO, CERO)


def test_bg4_sacar_deja_todo_como_estaba(sdb, monkeypatch):
    """BG4: sacar (como al salir) elimina lo creado y suelta lo enganchado con todas sus columnas como antes."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    assert cargar_pase(
        esc, "Caro", "Ana", "5000", cuenta_id=str(esc["banco"].id)).status_code == 201
    sacar_todo(sdb, esc)
    assert _borrar(esc).status_code == 204
    assert numeros(sdb, esc) == (CERO,) * 5
    for modelo in (Transaccion, Deuda, MovimientoDeuda, AnotacionDivision):
        assert sdb.scalar(select(func.count(modelo.id))) == 0

    compra = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "9000")
    plata = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "2000")
    antes = foto(sdb, Transaccion, Deuda, MovimientoDeuda)
    saldo = saldo_cuenta(sdb, esc["banco"].id)
    grupo = crear_grupo_base(esc["api"], nombre="Asado")
    otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
    gasto = cargar_cena(otro, total="9000", mi_pago={"transaccion_id": str(compra.id)})
    r = cargar_pase(otro, "Beto", "Ana", "2000", transaccion_id=str(plata.id))
    assert r.status_code == 201, r.text
    r = esc["api"].post(f"/division/grupos/{grupo['id']}/gastos/{gasto['id']}/reintegro", json={
        "version": 1, "monto": "900", "repartir": True})
    assert r.status_code == 200, r.text
    r = esc["api"].delete(
        f"/division/grupos/{grupo['id']}/gastos/{gasto['id']}/reintegro?version=2")
    assert r.status_code == 200, r.text
    sacar_todo(sdb, esc, grupo["id"])
    assert _borrar(esc, gid=grupo["id"]).status_code == 204
    assert foto(sdb, Transaccion, Deuda, MovimientoDeuda) == antes
    assert saldo_cuenta(sdb, esc["banco"].id) == saldo
    assert sdb.scalar(select(func.count(AnotacionDivision.id))) == 0


def test_bg5_dejar_con_saldo_cero(sdb, monkeypatch):
    """BG5: la deuda en cero queda saldada hoy y sale en las cerradas."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    cargar_nafta(esc)
    cargar_pase(esc, "Caro", "Ana", "5000", cuenta_id=str(esc["banco"].id))
    antes = numeros(sdb, esc)
    assert esc["api"].get("/deudas/cerradas").json() == []
    _dejar(esc)
    assert numeros(sdb, esc) == antes
    cerradas = esc["api"].get("/deudas/cerradas").json()
    assert [(c["nombre"], c["estado"], c["fecha_cierre"]) for c in cerradas] == [
        ("Grupo Viaje", "saldada", "2026-12-22")
    ]


@pytest.mark.parametrize("primero", ["compra", "deuda"])
def test_bg6_despues_se_elimina_la_compra_o_la_deuda(sdb, monkeypatch, primero):
    """BG6: eliminar una de las dos deja bien la cuenta; eliminar también la otra, todo en cero."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc)
    _dejar(esc)
    compra_id = cena["mi_anotacion"]["transaccion_id"]
    deuda_id = resumen(sdb, esc["ana"].id).te_deben[0].id

    def _compra():
        r = esc["api"].delete(f"/transacciones/{compra_id}")
        assert r.status_code in (200, 204), r.text

    def _deuda():
        assert esc["api"].delete(f"/deudas/{deuda_id}").status_code == 204

    if primero == "compra":
        _compra()
        assert numeros(sdb, esc) == (D("-6666.66"), CERO, CERO, D("6666.66"), CERO)
        assert len(_txs(sdb)) == 1
        _cuentas_en_orden(sdb, esc)
        _deuda()
    else:
        _deuda()
        assert numeros(sdb, esc) == (D("-10000.00"), D("10000.00"), CERO, CERO, CERO)
        assert [str(t.id) for t in _txs(sdb)] == [compra_id]
        _cuentas_en_orden(sdb, esc)
        _compra()
    assert numeros(sdb, esc) == (CERO,) * 5 and _txs(sdb) == []


def test_bg7_guardas_con_el_grupo_borrado(sdb, monkeypatch):
    """BG7: cada fila frena con su texto; borrar lo que debía se lleva mi gasto."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    cargar_nafta(esc)
    cargar_cena(esc)
    _dejar(esc)
    compra, mi_gasto = _una(sdb, "Cena"), _una(sdb, "Pagó otro")
    pedido = _una(sdb, "Te cubrieron")
    espejo = next(t for t in _txs(sdb) if t.reintegro_de_id == compra.id)
    prestado = next(t for t in _txs(sdb) if t.rol_deuda == "prestado")
    antes = foto(sdb)
    assert transaccion_de_grupo.TEXTO_GRUPO_BORRADO == (
        "Este movimiento viene de un grupo borrado. Eliminalo y cargalo de nuevo."
    )
    for texto in (
        transaccion_de_grupo.TEXTO_GRUPO_BORRADO, transaccion_de_grupo.TEXTO_GRUPO_BORRADO_PARTE,
        transaccion_de_grupo.TEXTO_GRUPO_SALIDO_PARTE, transaccion_de_grupo.TEXTO_MENOS_QUE_LO_DE_OTROS,
    ):
        assert problemas_texto_web(texto) == []
    casos = [
        ("patch", compra, {"monto": "1"}, transaccion_de_grupo.TEXTO_MENOS_QUE_LO_DE_OTROS),
        ("patch", compra, {"monto": "9000", "tipo": "ingreso"}, transaccion_de_grupo.TEXTO_GRUPO_BORRADO_PARTE),
    ]
    for fila in (espejo, prestado, mi_gasto, pedido):
        casos.append(("patch", fila, {"monto": "1"}, transaccion_de_grupo.TEXTO_DEUDA_EDITAR))
        casos.append(("delete", fila, None, transaccion_service.TEXTO_DEUDA_ELIMINAR))
    for metodo, fila, cuerpo, texto in casos:
        kwargs = {"json": cuerpo} if cuerpo else {}
        r = getattr(esc["api"], metodo)(f"/transacciones/{fila.id}", **kwargs)
        assert (r.status_code, mensaje_error(r)) == (400, texto), (metodo, fila.descripcion)
        sdb.rollback()
        assert foto(sdb) == antes
    r = esc["api"].patch(f"/transacciones/{compra.id}", json={"descripcion": "Cena de fin de año"})
    assert r.status_code == 200, r.text

    # Desde BG3 sin pagar: borrar la deuda deja todo en cero.
    transaccion_service.eliminar_transaccion(sdb, uid, compra.id, commit=True)
    deuda = resumen(sdb, uid).te_deben[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert numeros(sdb, esc) == (CERO,) * 5 and _txs(sdb) == []
    grupo = crear_grupo_base(esc["api"], nombre="Solo nafta")
    otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
    cargar_nafta(otro)
    _dejar(otro)
    deuda = resumen(sdb, uid).debes[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert numeros(sdb, esc) == (CERO,) * 5 and _txs(sdb) == []


def test_bg7b_compra_en_cuotas_con_el_grupo_borrado(sdb, monkeypatch):
    """BG7: las cuotas no se cambian sueltas, prepagar acomoda los pares y la compra se elimina."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    tele = cargar_cena(
        esc, descripcion="Tele", total="30000",
        mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
    )
    _dejar(esc)
    compra_id = UUID(tele["mi_anotacion"]["transaccion_id"])
    grupo_id = sdb.get(Transaccion, compra_id).grupo_cuotas_id
    hija = next(t for t in _txs(sdb) if t.es_cuota_hija)
    grupo = sdb.get(GrupoCuotas, grupo_id)
    antes = foto(sdb)
    for operar in (
        lambda: cuotas_service.cancelar_grupo(sdb, grupo_id, uid, commit=False),
        lambda: cuotas_service.eliminar_cuota_individual(sdb, uid, hija.id, commit=False),
        # El monto solo se corrige (BT8); la fecha no.
        lambda: cuotas_service.actualizar_grupo(
            sdb, grupo, GrupoCuotasUpdate(
                monto_total_nuevo=D("35000"), fecha_referencia=date(2026, 12, 23)), commit=False),
    ):
        with pytest.raises(HTTPException) as exc:
            operar()
        assert (exc.value.status_code, exc.value.detail) == (
            400, transaccion_de_grupo.TEXTO_GRUPO_BORRADO_PARTE
        )
        sdb.rollback()
        assert foto(sdb) == antes

    cuotas_service.prepagar_grupo(sdb, grupo_id, uid, esc["banco"].id, commit=True)
    assert gasto_total(sdb, uid) == D("10000.00")
    pares = [t for t in _txs(sdb) if t.reintegro_de_id == compra_id or t.rol_deuda == "prestado"]
    assert len(pares) == 6 and {t.fecha for t in pares} == {date(2026, 12, 22)}
    assert numeros(sdb, esc)[3] == D("20000.00")


@pytest.mark.parametrize("por_la_cuota", [True, False])
def test_bg7c_eliminar_compra_en_cuotas_con_reintegro(sdb, monkeypatch, por_la_cuota):
    """BG7: eliminar la compra (o una cuota) se lleva cuotas, partes y reintegro; la deuda queda."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    tele = cargar_cena(
        esc, descripcion="Tele", total="30000",
        mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
    )
    r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{tele['id']}/reintegro",
        json={"version": 1, "monto": "3000", "repartir": True},
    )
    assert r.status_code == 200, r.text
    _dejar(esc)
    assert gasto_total(sdb, uid, hoy=date(2027, 6, 1)) == D("9000.00")
    compra_id = UUID(tele["mi_anotacion"]["transaccion_id"])
    hija = next(t for t in _txs(sdb) if t.es_cuota_hija)
    objetivo = hija.id if por_la_cuota else compra_id
    transaccion_service.eliminar_transaccion(sdb, uid, objetivo, commit=True)
    assert {t.rol_deuda for t in _txs(sdb)} == {"prestado"} and len(_txs(sdb)) == 3
    assert gasto_total(sdb, uid, hoy=date(2027, 6, 1)) == CERO
    assert numeros(sdb, esc)[3] == D("18000.00")
    deuda = resumen(sdb, uid).te_deben[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert _txs(sdb) == [] and saldo_cuenta(sdb, esc["banco"].id) == CERO


def test_bg7e_puse_menos_que_mi_parte(sdb, monkeypatch):
    """Puse 1000 de una cena de 9000: eliminar la compra y después la deuda deja todo en cero."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc, total="9000", pagadores=[
        {"participante_id": esc["pids"]["Ana"], "monto": "1000"},
        {"participante_id": esc["pids"]["Beto"], "monto": "8000"},
    ])
    esperado = (D("-1000.00"), D("3000.00"), CERO, CERO, D("2000.00"))
    assert numeros(sdb, esc) == esperado
    _dejar(esc)
    assert numeros(sdb, esc) == esperado
    r = esc["api"].delete(f"/transacciones/{cena['mi_anotacion']['transaccion_id']}")
    assert r.status_code in (200, 204), r.text
    assert numeros(sdb, esc) == (CERO, D("2000.00"), CERO, CERO, D("2000.00"))
    r = esc["api"].delete(f"/transacciones/{_una(sdb, 'Pagó otro').id}")
    assert (r.status_code, mensaje_error(r)) == (400, transaccion_service.TEXTO_DEUDA_ELIMINAR)
    deuda = resumen(sdb, esc["ana"].id).debes[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert numeros(sdb, esc) == (CERO,) * 5 and _txs(sdb) == []


def test_bg7d_el_reintegro_repartido_se_suelta_al_borrar_el_grupo(sdb, monkeypatch):
    """Con el grupo borrado el reintegro de la compra vuelve a manejarse desde Transacciones."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc)
    esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "3000", "repartir": True},
    )
    _dejar(esc)
    from app.services import reintegro_service

    compra_id = UUID(cena["mi_anotacion"]["transaccion_id"])
    reintegro_service.eliminar_reintegro(sdb, esc["ana"].id, compra_id)
    assert numeros(sdb, esc) == (D("-10000.00"), D("5333.34"), CERO, D("4666.66"), CERO)


def test_bg8_nombres_repetidos_y_dos_monedas(sdb, monkeypatch):
    """BG8: el segundo Viaje queda como Grupo Viaje 2; pesos y dólares van cada uno por su lado."""
    esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
    uid = esc["ana"].id
    cargar_cena(esc)
    _dejar(esc)
    grupo = crear_grupo_base(esc["api"], nombre="Viaje")
    otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
    cargar_cena(otro)
    r = esc["api"].post(f"/division/grupos/{otro['gid']}/gastos", json={
        "descripcion": "Hotel", "total": "300", "moneda": "USD",
        "pagadores": [{"participante_id": otro["pids"]["Beto"]}],
    })
    assert r.status_code == 201, r.text
    _dejar(otro)
    res = resumen(sdb, uid)
    assert sorted((d.nombre, d.moneda, d.saldo) for d in res.te_deben) == [
        ("Grupo Viaje", "ARS", D("6666.66")), ("Grupo Viaje 2", "ARS", D("6666.66")),
    ]
    assert [(d.nombre, d.moneda, d.saldo) for d in res.debes] == [("Grupo Viaje", "USD", D("100.00"))]


def test_bg9_borrar_la_cuenta_despues(sdb, monkeypatch):
    """BG9: después de dejar y de sacar, borrar la cuenta no deja filas ni falla por FK."""
    esc = armar_escenario(sdb, monkeypatch)
    uid = esc["ana"].id
    cargar_cena(esc)
    cargar_nafta(esc)
    cargar_pase(esc, "Caro", "Ana", "1000", cuenta_id=str(esc["banco"].id))
    _dejar(esc)
    grupo = crear_grupo_base(esc["api"], nombre="Asado")
    otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
    cargar_cena(otro)
    sacar_todo(sdb, otro)
    assert _borrar(otro).status_code == 204

    sdb.execute(text("PRAGMA foreign_keys = ON"))
    usuario_service.eliminar_usuario(sdb, esc["ana"], commit=True)
    assert sdb.get(Usuario, uid) is None
    for modelo in (Transaccion, Deuda, MovimientoDeuda, AnotacionDivision, GrupoDivision,
                   EventoDivision):
        assert sdb.scalar(select(func.count()).select_from(modelo)) == 0, modelo


def test_bg10_un_grupo_nuevo_con_el_mismo_nombre(sdb, monkeypatch):
    """BG10: el grupo nuevo tiene su propia deuda; la vieja no se mueve."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    _dejar(esc)
    vieja = resumen(sdb, esc["ana"].id).te_deben[0]
    grupo = crear_grupo_base(esc["api"], nombre="Viaje")
    otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
    cargar_cena(otro, total="3000")
    deudas = {d.id: d for d in resumen(sdb, esc["ana"].id).te_deben}
    assert len(deudas) == 2 and deudas[vieja.id].saldo == D("6666.66")
    nueva = next(d for d in deudas.values() if d.id != vieja.id)
    assert (nueva.saldo, str(nueva.grupo_id)) == (D("2000.00"), grupo["id"])
    sacar_todo(sdb, otro)
    assert _borrar(otro).status_code == 204
    assert [d.id for d in resumen(sdb, esc["ana"].id).te_deben] == [vieja.id]


def test_bg11_un_grupo_archivado_tambien_se_borra(sdb, monkeypatch):
    """Archivado y con saldos también se puede borrar (P1)."""
    esc = armar_escenario(sdb, monkeypatch)
    cargar_cena(esc)
    esc["api"].post(f"/division/grupos/{esc['gid']}/archivar", json={"version": 1})
    _dejar(esc, version=2)
    assert esc["api"].get("/division/grupos?estado=archivado").json() == []


def test_bg12_una_nota_en_una_deuda_vacia(sdb, monkeypatch):
    """La deuda que quedó viva solo por una nota: sacar la borra y dejar la da por saldada."""
    esc = armar_escenario(sdb, monkeypatch)
    for nombre, sacar in (("Uno", True), ("Dos", False)):
        grupo = crear_grupo_base(esc["api"], nombre=nombre)
        otro = esc | {"gid": grupo["id"], "pids": ids_personas(grupo)}
        gasto = cargar_cena(otro)
        deuda_id = resumen(sdb, esc["ana"].id).te_deben[0].id
        r = esc["api"].patch(f"/deudas/{deuda_id}", json={"nota": "Arreglamos después"})
        assert r.status_code == 200, r.text
        r = esc["api"].delete(f"/division/grupos/{grupo['id']}/gastos/{gasto['id']}?version=1")
        assert r.status_code == 200, r.text
        if sacar:
            sacar_todo(sdb, otro)
        assert _borrar(otro).status_code == 204
        sdb.expire_all()
        activas = sdb.scalars(select(Deuda).where(Deuda.estado == EstadoDeuda.ACTIVA)).all()
        assert activas == []


def test_bg13_corregir_el_monto_de_una_compra(sdb, monkeypatch):
    """BG13: Cena de 10000 que era 10500: la diferencia es mía y nada queda contado dos veces."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc)
    _dejar(esc)
    url = f"/transacciones/{cena['mi_anotacion']['transaccion_id']}"
    assert numeros(sdb, esc) == (D("-10000.00"), D("3333.34"), CERO, D("6666.66"), CERO)
    assert esc["api"].patch(url, json={"monto": "10500"}).status_code == 200
    assert numeros(sdb, esc) == (D("-10500.00"), D("3833.34"), CERO, D("6666.66"), CERO)
    # Hasta la parte de los otros se puede; menos no.
    r = esc["api"].patch(url, json={"monto": "6666.65"})
    assert (r.status_code, mensaje_error(r)) == (400, transaccion_de_grupo.TEXTO_MENOS_QUE_LO_DE_OTROS)
    sdb.rollback()
    assert esc["api"].patch(url, json={"monto": "6666.66"}).status_code == 200
    assert numeros(sdb, esc) == (D("-6666.66"), CERO, CERO, D("6666.66"), CERO)
    _cuentas_en_orden(sdb, esc)
    # Y después se elimina todo sin que quede nada.
    deuda = resumen(sdb, esc["ana"].id).te_deben[0]
    assert esc["api"].delete(f"/deudas/{deuda.id}").status_code == 204
    assert esc["api"].delete(url).status_code in (200, 204)
    assert numeros(sdb, esc) == (CERO,) * 5 and _txs(sdb) == []


def test_bg14_corregir_la_fecha_y_la_cuenta(sdb, monkeypatch):
    """BG14: la parte de otros va a la fecha nueva; al cambiar de cuenta se mueven los 10000."""
    esc = armar_escenario(sdb, monkeypatch)
    otra = crear_cuenta(sdb, esc["ana"], "Otra")
    sdb.commit()
    cena = cargar_cena(esc)
    _dejar(esc)
    antes = numeros(sdb, esc)
    url = f"/transacciones/{cena['mi_anotacion']['transaccion_id']}"
    assert esc["api"].patch(url, json={"fecha": "2026-12-10"}).status_code == 200
    assert numeros(sdb, esc) == antes
    assert {t.fecha for t in _txs(sdb)} == {date(2026, 12, 10)} and len(_txs(sdb)) == 3
    _cuentas_en_orden(sdb, esc)
    # Con fecha que todavía no llegó, ninguna fila mueve la cuenta; al volver, todas.
    assert esc["api"].patch(url, json={"fecha": "2027-01-10"}).status_code == 200
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    assert not any(t.saldo_aplicado for t in _txs(sdb))
    assert esc["api"].patch(url, json={"fecha": "2026-12-20"}).status_code == 200
    assert numeros(sdb, esc) == antes
    assert esc["api"].patch(url, json={"billetera_id": str(otra.id)}).status_code == 200
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    assert saldo_cuenta(sdb, otra.id) == D("-10000.00")
    assert numeros(sdb, esc)[1:] == antes[1:]


def test_bg15_eliminar_y_cargar_solo_mi_parte(sdb, monkeypatch):
    """BG15: lo que dice el texto de una compra con tarjeta: eliminarla y cargar mi parte da igual."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc)
    _dejar(esc)
    antes = numeros(sdb, esc)
    r = esc["api"].delete(f"/transacciones/{cena['mi_anotacion']['transaccion_id']}")
    assert r.status_code in (200, 204)
    crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "3333.34")
    assert numeros(sdb, esc) == antes


def test_bg16_con_el_grupo_vivo_no_se_corrige_a_mano(sdb, monkeypatch):
    """BG16: mientras el grupo sigue, el monto, la fecha y la cuenta se cambian en el grupo."""
    esc = armar_escenario(sdb, monkeypatch)
    cena = cargar_cena(esc)
    url = f"/transacciones/{cena['mi_anotacion']['transaccion_id']}"
    for cambio in ({"monto": "10500"}, {"fecha": "2026-12-20"}):
        r = esc["api"].patch(url, json=cambio)
        assert (r.status_code, mensaje_error(r)) == (400, transaccion_de_grupo.TEXTO_GRUPO_EDITAR)
        sdb.rollback()
