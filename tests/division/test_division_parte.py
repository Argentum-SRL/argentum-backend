"""
7.14 D2 (elige p2, E4) — Enganchar una parte de una transferencia o gasto como pase (PA1-PA9).
"""
from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.models.deuda import ROL_COBRADO, Deuda
from app.models.division import ANOTACION_SOLO_DEUDA
from app.models.transaccion import TipoTransaccion, Transaccion
from app.schemas.transaccion import TransaccionUpdate
from app.services import (
    analisis_excel_service,
    analisis_resumen_service,
    historial_service,
    ingreso_habitual_service,
    que_es_plata_service,
    transaccion_service,
)
from app.services.definiciones_service import cargar_contexto, visible_en_historial
from app.services.deudas import cobros, errores as err_deudas, te_deben
from app.services.deudas.te_deben import ParteGasto
from app.services.division import errores
from app.services.division.anotar_reintegro import disponible_de
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    cargar_pase,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    numeros,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error


def _cena_9000(esc: dict) -> dict:
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_pa1_parte_de_ingreso_y_sin_opcion_da_plata_no_sirve(sdb, monkeypatch):
    """PA1: Cena Banco + ingreso 10000; pase 3000 como parte -> (1000, 3000, 7000, 3000, 0)."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transferencia")

    # Sin parte_de_transaccion -> PLATA_NO_SIRVE con el texto nuevo.
    r_no = cargar_pase(esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id))
    assert (r_no.status_code, mensaje_error(r_no)) == (400, errores.PLATA_NO_SIRVE)
    assert errores.PLATA_NO_SIRVE == (
        "Ese movimiento no coincide. Elegí otro o decí qué parte es del grupo."
    )

    # parte_de_transaccion sin transaccion_id -> 422.
    r_422 = cargar_pase(esc, "Beto", "Ana", "3000", parte_de_transaccion=True)
    assert r_422.status_code == 422

    r_ok = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r_ok.status_code == 201, r_ok.text
    assert numeros(sdb, esc) == (D("1000.00"), D("3000.00"), D("7000.00"), D("3000.00"), CERO)

    # La transacción original no se toca ni se marca; se crean dos filas marcadas visibles.
    sdb.expire_all()
    ing_desp = sdb.get(Transaccion, ing.id)
    assert ing_desp.anotacion_division_id is None and ing_desp.rol_deuda is None
    anot_id = sdb.get(Transaccion, UUID(r_ok.json()["mi_anotacion"]["transaccion_id"])).anotacion_division_id
    creadas = sdb.scalars(
        select(Transaccion).where(Transaccion.anotacion_division_id == anot_id)
    ).all()
    assert len(creadas) == 2
    ctx = cargar_contexto(sdb, esc["ana"].id, hoy=HOY)
    assert all(visible_en_historial(tx, ctx) for tx in creadas)
    espejo = next(tx for tx in creadas if tx.tipo_espejo == "parte")
    cobro = next(tx for tx in creadas if tx.rol_deuda == ROL_COBRADO)
    assert (espejo.tipo, espejo.monto, espejo.reintegro_de_id) == (TipoTransaccion.INGRESO, D("-3000.00"), ing.id)
    assert espejo.descripcion == "Parte del grupo: Transferencia"
    assert cobro.monto == D("3000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pa2_dos_partes_misma_plata_y_parte_grande(sdb, monkeypatch):
    """PA2: dos pases de 3000 sobre el ingreso de 10000 -> ingreso 4000; un tercero de 4001 -> PARTE_GRANDE."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transferencia")

    r1 = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r1.status_code == 201, r1.text
    r2 = cargar_pase(
        esc, "Caro", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r2.status_code == 201, r2.text
    assert numeros(sdb, esc) == (D("1000.00"), D("3000.00"), D("4000.00"), CERO, CERO)

    r3 = cargar_pase(
        esc, "Beto", "Ana", "4001", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert (r3.status_code, mensaje_error(r3)) == (400, errores.PARTE_GRANDE)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pa3_eliminar_restaurar_y_monto_justo(sdb, monkeypatch):
    """PA3: eliminar devuelve PA1 a 10000 e intacta; restaurar vuelve a PA1; monto justo engancha directo."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transf")
    cols_antes = {c.name: getattr(ing, c.name) for c in Transaccion.__table__.columns}

    rp = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert rp.status_code == 201, rp.text
    pid = rp.json()["id"]

    rd = esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{pid}")
    assert rd.status_code == 200, rd.text
    assert numeros(sdb, esc) == (D("1000.00"), D("3000.00"), D("10000.00"), D("6000.00"), CERO)
    sdb.expire_all()
    assert {c.name: getattr(sdb.get(Transaccion, ing.id), c.name) for c in Transaccion.__table__.columns} == cols_antes

    rr = esc["api"].post(f"/division/grupos/{esc['gid']}/pases/{pid}/restaurar")
    assert rr.status_code == 200, rr.text
    assert numeros(sdb, esc) == (D("1000.00"), D("3000.00"), D("7000.00"), D("3000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Si al restaurar ya no está la transacción, queda solo_deuda.
    assert esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{pid}").status_code == 200
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, ing.id, commit=True)
    rr2 = esc["api"].post(f"/division/grupos/{esc['gid']}/pases/{pid}/restaurar")
    assert rr2.status_code == 200 and rr2.json()["mi_anotacion"]["estado"] == ANOTACION_SOLO_DEUDA

    # Monto justo sin otras partes: engancha como hoy (transaccion_id == ing_justo.id).
    ing_justo = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "2000", HOY, "Justo")
    r_j = cargar_pase(
        esc, "Caro", "Ana", "2000", transaccion_id=str(ing_justo.id), parte_de_transaccion=True
    )
    assert r_j.status_code == 201, r_j.text
    assert r_j.json()["mi_anotacion"]["transaccion_id"] == str(ing_justo.id)
    sdb.expire_all()
    assert sdb.get(Transaccion, ing_justo.id).anotacion_division_id is not None
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pa4_parte_de_egreso_y_disponible_de(sdb, monkeypatch):
    """PA4: Nafta 6000 Beto + gasto suelto 10000; pase Ana->Beto 2000 como parte -> gasto 10000, Debés 0."""
    esc = armar_escenario(sdb, monkeypatch)
    r_n = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "6000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r_n.status_code == 201, r_n.text
    gasto_suelto = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Súper + Beto")

    r_p = cargar_pase(
        esc, "Ana", "Beto", "2000", transaccion_id=str(gasto_suelto.id), parte_de_transaccion=True
    )
    assert r_p.status_code == 201, r_p.text
    # Gasto: 2000 (Nafta) + (10000 - 2000) = 10000; Debés 0; Banco -10000.
    assert numeros(sdb, esc) == (D("-10000.00"), D("10000.00"), CERO, CERO, CERO)
    sdb.expire_all()
    assert disponible_de(sdb, sdb.get(Transaccion, gasto_suelto.id)) == D("8000.00")

    # te_deben.repartir_gasto rechaza tanto el gasto original como su fila de parte.
    parte_tx = sdb.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == gasto_suelto.id, Transaccion.tipo_espejo == "parte"
        )
    ).scalar_one()
    for tx_id in (gasto_suelto.id, parte_tx.id):
        with pytest.raises(err_deudas.ErrorDeuda):
            te_deben.repartir_gasto(sdb, esc["ana"], tx_id, [ParteGasto("Luis")], hoy=HOY)
    # Tampoco aparece en gastos_para_vincular de ¿Qué es esta plata?
    cands = que_es_plata_service.gastos_para_vincular(sdb, esc["ana"].id, "ARS", HOY, D("1000"))
    assert all(c["id"] != gasto_suelto.id for c in cands)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pa5_guardas_categoria_que_es_plata_cobros_y_whatsapp(sdb, monkeypatch):
    """PA5: editar monto/eliminar frena; categoría propaga; ¿Qué es esta plata?, cobros y WPP la rechazan."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transf")
    r_p = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r_p.status_code == 201, r_p.text
    sdb.expire_all()
    ing_db = sdb.get(Transaccion, ing.id)
    parte_tx = sdb.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == ing.id, Transaccion.tipo_espejo == "parte"
        )
    ).scalar_one()

    # Cambiar monto o eliminar frena con TEXTO_GRUPO_EDITAR / TEXTO_GRUPO_ELIMINAR.
    with pytest.raises(HTTPException) as exc_ed:
        transaccion_service.actualizar_transaccion(
            sdb, esc["ana"].id, ing.id, TransaccionUpdate(monto=D("12000")), commit=False
        )
    assert exc_ed.value.detail == transaccion_service.TEXTO_GRUPO_EDITAR
    with pytest.raises(HTTPException) as exc_el:
        transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, ing.id, commit=False)
    assert exc_el.value.detail == transaccion_service.TEXTO_GRUPO_ELIMINAR

    # Cambiar categoría/subcategoría cambia la de sus partes.
    sub_regalos = esc["cats"]["otros_ingreso"]["Regalos"].id
    transaccion_service.actualizar_transaccion(
        sdb, esc["ana"].id, ing.id, TransaccionUpdate(subcategoria_id=sub_regalos), commit=True
    )
    sdb.expire_all()
    assert sdb.get(Transaccion, parte_tx.id).subcategoria_id == sub_regalos

    # ¿Qué es esta plata? rechaza tanto la transacción como su fila de parte.
    for tx_id in (ing.id, parte_tx.id):
        with pytest.raises(HTTPException) as exc_q:
            que_es_plata_service.responder(sdb, esc["ana"].id, tx_id, "paso_por_mi_cuenta", commit=False)
        assert exc_q.value.detail == transaccion_service.TEXTO_GRUPO_EDITAR

    # Cobro de deuda común rechaza ambas.
    for tx_id in (ing.id, parte_tx.id):
        with pytest.raises(err_deudas.ErrorDeuda) as exc_c:
            cobros.cobrar_con_transaccion(sdb, esc["ana"], tx_id, nombre="Luis", hoy=HOY)
        assert exc_c.value.mensaje == err_deudas.DE_GRUPO

    # WhatsApp: es_de_un_grupo da True.
    assert transaccion_service.es_de_un_grupo(sdb, ing_db) is True
    assert transaccion_service.es_de_un_grupo(sdb, sdb.get(Transaccion, parte_tx.id)) is True

    # Al borrar el grupo con dejar, las guardas pasan a TEXTO_DEUDA_*.
    assert esc["api"].delete(f"/division/grupos/{esc['gid']}?version=1&anotado=dejar").status_code == 204
    with pytest.raises(HTTPException) as exc_de:
        transaccion_service.actualizar_transaccion(
            sdb, esc["ana"].id, ing.id, TransaccionUpdate(monto=D("12000")), commit=False
        )
    assert exc_de.value.detail == transaccion_service.TEXTO_DEUDA_EDITAR
    with pytest.raises(HTTPException) as exc_dl:
        transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, ing.id, commit=False)
    assert exc_dl.value.detail == transaccion_service.TEXTO_DEUDA_ELIMINAR


def test_pa6_la_parte_de_un_ingreso_resta_en_historial_analisis_y_excel(sdb, monkeypatch):
    """PA6: de 10000 con 3000 del grupo quedan 7000 de ingreso en todos lados, también fila por fila."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transf")
    r_p = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r_p.status_code == 201, r_p.text

    res_an = analisis_resumen_service.obtener_resumen_analisis(
        sdb, esc["ana"], moneda_modo="solo_ars", cantidad_ciclos=1, hoy=HOY
    )
    assert res_an["kpis"]["ingresos_totales"] == 7000.0
    assert res_an["kpis"]["gastos_totales"] == 3000.0

    hist = historial_service.listar_movimientos(sdb, esc["ana"].id, modo="general", hoy=HOY)
    parte = next(it for it in hist.items if it.descripcion == "Parte del grupo: Transf")
    assert (parte.sentido, parte.cuenta_como, parte.etiqueta) == (
        "sale", "ingreso", "Parte de un grupo"
    )
    assert parte.monto == D("3000.00")
    tot = hist.totales["ARS"]
    assert (tot.gastos, tot.ingresos, tot.balance) == (D("3000.00"), D("7000.00"), D("4000.00"))

    # En la cuenta, el saldo después del último movimiento es el saldo de verdad.
    cuenta = historial_service.listar_movimientos(
        sdb, esc["ana"].id, modo="billetera", billetera_id=esc["banco"].id, hoy=HOY
    )
    assert cuenta.items[0].saldo_despues == numeros(sdb, esc)[0] == D("1000.00")

    xlsx = analisis_excel_service.generar_excel_analisis(
        sdb, esc["ana"], moneda_modo="solo_ars", cantidad_ciclos=1, hoy=HOY
    )
    assert isinstance(xlsx, bytes) and len(xlsx) > 0


def test_pa7_ingreso_habitual_usa_el_ingreso_sin_la_parte_del_grupo(sdb, monkeypatch):
    """PA7: dos meses de 10000 con 3000 del grupo dan lo mismo que dos meses de 7000."""
    fechas = [date(2026, 10, 10), date(2026, 11, 10)]

    def _habitual(con_partes: bool):
        esc = armar_escenario(sdb, monkeypatch)
        for f in fechas:
            tx = crear_ingreso_suelto(
                sdb, esc["ana"], esc["banco"], esc["cats"],
                "10000" if con_partes else "7000", f, "Transf",
            )
            tx.subcategoria_id = esc["cats"]["otros_ingreso"]["Regalos"].id
            sdb.commit()
            if con_partes:
                r = cargar_pase(
                    esc, "Beto", "Ana", "3000", fecha=f.isoformat(),
                    transaccion_id=str(tx.id), parte_de_transaccion=True,
                )
                assert r.status_code == 201, r.text
        res = ingreso_habitual_service.obtener_ingreso_habitual(
            sdb, esc["ana"], hoy=HOY, moneda="ARS", incluir_temprano=True
        )
        return res.tipo, res.monto, [(f.monto, f.es_desdoblada) for f in res.fuentes]

    con, sin = _habitual(True), _habitual(False)
    assert con == sin
    assert con[1] is not None


def test_pa8_eliminar_la_deuda_de_un_grupo_borrado_se_lleva_la_parte(sdb, monkeypatch):
    """PA8: borrado el grupo con dejar, eliminar la deuda deja el ingreso entero de 10000."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Transf")
    r_p = cargar_pase(
        esc, "Beto", "Ana", "3000", transaccion_id=str(ing.id), parte_de_transaccion=True
    )
    assert r_p.status_code == 201, r_p.text
    antes = numeros(sdb, esc)
    api, gid = esc["api"], esc["gid"]
    assert api.delete(f"/division/grupos/{gid}?version=1&anotado=dejar").status_code == 204
    assert numeros(sdb, esc) == antes
    deuda_id = sdb.scalar(select(Deuda.id).where(Deuda.usuario_id == esc["ana"].id))
    assert api.delete(f"/deudas/{deuda_id}").status_code in (200, 204)
    assert numeros(sdb, esc) == (D("1000.00"), D("9000.00"), D("10000.00"), CERO, CERO)
    assert transaccion_service.es_de_un_grupo(sdb, sdb.get(Transaccion, ing.id)) is False


@pytest.mark.parametrize("mismo_grupo", [True, False])
def test_pa9_pago_de_un_grupo_borrado_con_una_parte_de_un_pase(sdb, monkeypatch, mismo_grupo):
    """PA9: pago de 11000 con 9000 de la Cena y 2000 de un pase: no se elimina con el pase vivo."""
    esc = armar_escenario(sdb, monkeypatch)
    api, uid, gid, pids = esc["api"], esc["ana"].id, esc["gid"], esc["pids"]
    if not mismo_grupo:
        otro = crear_grupo_base(api, nombre="Casa")
        gid, pids = otro["id"], ids_personas(otro)
    pago = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "11000")
    r_pase = api.post(f"/division/grupos/{gid}/pases", json={
        "de_id": pids["Ana"], "a_id": pids["Beto"], "monto": "2000",
        "transaccion_id": str(pago.id), "parte_de_transaccion": True,
    })
    assert r_pase.status_code == 201, r_pase.text
    r_cena = post_gasto(api, esc["gid"], {
        "descripcion": "Cena", "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"transaccion_id": str(pago.id)},
    })
    assert r_cena.status_code == 201, r_cena.text
    version = api.get(f"/division/grupos/{esc['gid']}").json()["version"]
    url = f"/division/grupos/{esc['gid']}?version={version}&anotado=dejar"
    assert api.delete(url).status_code == 204
    antes = numeros(sdb, esc)

    with pytest.raises(HTTPException) as exc:
        transaccion_service.eliminar_transaccion(sdb, uid, pago.id, commit=False)
    assert exc.value.detail == (
        transaccion_service.TEXTO_DEUDA_ELIMINAR if mismo_grupo
        else transaccion_service.TEXTO_GRUPO_ELIMINAR
    )
    sdb.rollback()
    assert numeros(sdb, esc) == antes

    # Sin el pase, el pago se elimina y no queda ningún ingreso. Si la deuda sigue, sigue lo prestado.
    if mismo_grupo:
        deuda_id = sdb.scalar(select(Deuda.id).where(Deuda.usuario_id == uid))
        assert api.delete(f"/deudas/{deuda_id}").status_code in (200, 204)
    else:
        ruta = f"/division/grupos/{gid}/pases/{r_pase.json()['id']}"
        assert api.delete(ruta).status_code == 200
    assert api.delete(f"/transacciones/{pago.id}").status_code in (200, 204)
    prestado = CERO if mismo_grupo else D("6000.00")
    assert numeros(sdb, esc) == (-prestado, CERO, CERO, prestado, CERO)
