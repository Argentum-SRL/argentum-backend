"""
7.14 D2 parte 1 — Guardas de deudas, transacciones, cuotas, WhatsApp, borrado y renombre (AG1-AG6).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
import pytest
from sqlalchemy import delete, func, select, text

from app.core.reglas_texto_web import problemas_texto_web
from app.models.billetera import Billetera
from app.models.conversacion_wpp import ConversacionWpp
from app.models.cuota import Cuota
from app.models.deuda import ROL_COBRADO, ROL_PEDIDO, ROL_PRESTADO, Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision, GastoDivision, GrupoDivision
from app.models.transaccion import Transaccion
from app.models.usuario import Usuario
from app.routers.whatsapp import deudas_acciones_wpp, deudas_cobro_wpp, deudas_wpp
from app.routers.whatsapp.contexto import ContextoMensaje
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.transaccion import TransaccionUpdate
from app.services import (
    cuotas_service,
    que_es_plata_service,
    transaccion_de_grupo,
    transaccion_service,
    usuario_service,
    whatsapp_service,
)
from app.services.deudas import errores as err_deuda
from app.services.deudas.altas import crear_deuda_persona
from app.services.deudas.cobros import cobrar_con_transaccion, deshacer_cobro
from app.services.deudas.edicion import borrar_deuda, editar_deuda, informar_cuota_real
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import (
    borrar_movimiento_de_deuda,
    cancelar_antes,
    marcar_no_pagada,
    registrar_pago,
)
from app.services.deudas.perdon import perdonar
from app.services.deudas.te_deben import ParteGasto, prestar, repartir_gasto
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    crear_cuenta,
    crear_ingreso_suelto,
    gasto_total,
    post_gasto,
    resumen,
    saldo_cuenta,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error


def _crear_an1(esc: dict) -> dict:
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_ag1_escrituras_de_deudas_frenan_en_deuda_de_grupo(sdb, monkeypatch):
    """AG1: toda escritura de deudas prohibida da DE_GRUPO y no cambia nada; nota/fecha/cuenta sí."""
    esc = armar_escenario(sdb, monkeypatch)
    _crear_an1(esc)
    # También un pase recibido para tener tx cobrado y probar deshacer_cobro.
    esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "cuenta_id": str(esc["banco"].id),
        },
    )

    deuda = sdb.execute(
        select(Deuda).where(Deuda.grupo_division_id == UUID(esc["gid"]))
    ).scalar_one()
    mov = sdb.scalars(select(MovimientoDeuda).where(MovimientoDeuda.deuda_id == deuda.id)).first()
    tx_cobro = sdb.execute(
        select(Transaccion).where(Transaccion.rol_deuda == ROL_COBRADO)
    ).scalar_one()
    ing_libre = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "500", HOY)
    saldo_antes = saldo_cuenta(sdb, esc["banco"].id)
    movs_antes = sdb.scalar(select(func.count(MovimientoDeuda.id)))

    # API de deudas: POST pagos -> 400 DE_GRUPO
    r_api = esc["api"].post(f"/deudas/{deuda.id}/pagos", json={"monto": "500"})
    assert r_api.status_code == 400 and mensaje_error(r_api) == err_deuda.DE_GRUPO

    operaciones = [
        lambda: registrar_pago(sdb, deuda, monto=D("500"), hoy=HOY),
        lambda: borrar_movimiento_de_deuda(sdb, deuda, mov.id, hoy=HOY),
        lambda: marcar_no_pagada(sdb, deuda, 1, hoy=HOY),
        lambda: cancelar_antes(sdb, deuda, hoy=HOY),
        lambda: perdonar(sdb, deuda, hoy=HOY),
        lambda: borrar_deuda(sdb, deuda),
        lambda: cobrar_con_transaccion(sdb, esc["ana"], ing_libre.id, deuda_id=deuda.id, hoy=HOY),
        lambda: deshacer_cobro(sdb, esc["ana"], tx_cobro.id, hoy=HOY),
        lambda: informar_cuota_real(sdb, deuda, D("1000"), hoy=HOY),
        lambda: editar_deuda(sdb, deuda, {"nombre": "Otro nombre"}, hoy=HOY),
        lambda: editar_deuda(sdb, deuda, {"fecha_cobro": date(2027, 1, 5)}, hoy=HOY),
    ]
    for op in operaciones:
        with pytest.raises(ErrorDeuda) as exc:
            op()
        assert exc.value.mensaje == err_deuda.DE_GRUPO
        assert exc.value.codigo == 400

    assert saldo_cuenta(sdb, esc["banco"].id) == saldo_antes
    assert sdb.scalar(select(func.count(MovimientoDeuda.id))) == movs_antes

    # nota, fecha_acordada y billetera_id sí se pueden editar y billetera_id no mueve filas.
    banco2 = crear_cuenta(sdb, esc["ana"], "Banco 2")
    sdb.commit()
    r_patch = esc["api"].patch(
        f"/deudas/{deuda.id}",
        json={
            "nota": "Arreglamos a la vuelta",
            "fecha_acordada": "2026-12-30",
            "billetera_id": str(banco2.id),
        },
    )
    assert r_patch.status_code == 200, r_patch.text
    sdb.expire_all()
    d_act = sdb.get(Deuda, deuda.id)
    assert (d_act.nota, d_act.fecha_acordada, d_act.billetera_id) == (
        "Arreglamos a la vuelta",
        date(2026, 12, 30),
        banco2.id,
    )
    assert saldo_cuenta(sdb, esc["banco"].id) == saldo_antes
    assert saldo_cuenta(sdb, banco2.id) == CERO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ag2_guardas_transacciones_cuotas_que_es_plata_y_reparto(sdb, monkeypatch):
    """AG2: cada guarda del punto 7 con su texto sobre compra, espejo, prestado, mi gasto y cuota hija."""
    # Reglas de texto web sobre las constantes nuevas de transacciones.
    for txt in (transaccion_de_grupo.TEXTO_GRUPO_EDITAR, transaccion_de_grupo.TEXTO_GRUPO_ELIMINAR):
        assert problemas_texto_web(txt) == []

    esc = armar_escenario(sdb, monkeypatch)
    g1 = _crear_an1(esc)
    compra_id = UUID(g1["mi_anotacion"]["transaccion_id"])
    espejo = sdb.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra_id, Transaccion.tipo_espejo == "parte"
        )
    ).scalar_one()
    prestado = sdb.execute(
        select(Transaccion).where(Transaccion.rol_deuda == ROL_PRESTADO)
    ).scalar_one()

    # Gasto donde pagó Beto -> mi gasto y pedido.
    post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    mi_gasto = sdb.execute(
        select(Transaccion).where(Transaccion.descripcion == "Pagó otro: Nafta")
    ).scalar_one()
    pedido = sdb.execute(
        select(Transaccion).where(Transaccion.rol_deuda == ROL_PEDIDO)
    ).scalar_one()

    # Compra en 3 cuotas con Visa -> cuota hija.
    r_cuotas = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Tele",
            "total": "30000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
        },
    )
    compra_cuotas = sdb.get(Transaccion, UUID(r_cuotas.json()["mi_anotacion"]["transaccion_id"]))
    cuota_hija = sdb.scalars(
        select(Transaccion).where(
            Transaccion.grupo_cuotas_id == compra_cuotas.grupo_cuotas_id,
            Transaccion.es_cuota_hija.is_(True),
        )
    ).first()

    # Guardas de transaccion_service sobre compra, espejo, prestado, mi gasto y cuota hija.
    for tx_id in (compra_id, espejo.id, prestado.id, mi_gasto.id, cuota_hija.id):
        with pytest.raises(HTTPException) as exc_ed:
            transaccion_service.actualizar_transaccion(
                sdb, esc["ana"].id, tx_id, TransaccionUpdate(monto=D("1234.00")), commit=False
            )
        assert exc_ed.value.status_code == 400
        assert exc_ed.value.detail == transaccion_de_grupo.TEXTO_GRUPO_EDITAR

        with pytest.raises(HTTPException) as exc_el:
            transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, tx_id, commit=False)
        assert exc_el.value.status_code == 400
        assert exc_el.value.detail == transaccion_de_grupo.TEXTO_GRUPO_ELIMINAR

    # Guardas de cuotas_service.
    gc_id = compra_cuotas.grupo_cuotas_id
    with pytest.raises(HTTPException) as exc_can:
        cuotas_service.cancelar_grupo(sdb, gc_id, esc["ana"].id, commit=False)
    assert (exc_can.value.status_code, exc_can.value.detail) == (
        400, transaccion_de_grupo.TEXTO_GRUPO_ELIMINAR
    )
    with pytest.raises(HTTPException) as exc_ind:
        cuotas_service.eliminar_cuota_individual(sdb, esc["ana"].id, cuota_hija.id, commit=False)
    assert (exc_ind.value.status_code, exc_ind.value.detail) == (
        400, transaccion_de_grupo.TEXTO_GRUPO_ELIMINAR
    )
    from app.models.grupo_cuotas import GrupoCuotas
    gc = sdb.get(GrupoCuotas, gc_id)
    for upd in (
        GrupoCuotasUpdate(monto_total_nuevo=D("35000")),
        GrupoCuotasUpdate(tarjeta_id=esc["visa"].id),
        GrupoCuotasUpdate(billetera_id=esc["banco"].id),
        GrupoCuotasUpdate(fecha_referencia=HOY),
    ):
        with pytest.raises(HTTPException) as exc_g:
            cuotas_service.actualizar_grupo(sdb, gc, upd, commit=False)
        assert (exc_g.value.status_code, exc_g.value.detail) == (
            400, transaccion_de_grupo.TEXTO_GRUPO_EDITAR
        )

    # Guardas de que_es_plata_service: responder y gastos_para_vincular.
    ing_suelto = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "1000", HOY)
    candidatos_ids = {
        c["id"]
        for c in que_es_plata_service.gastos_para_vincular(
            sdb, esc["ana"].id, "ARS", HOY, D("100")
        )
    }
    assert compra_id not in candidatos_ids
    assert mi_gasto.id not in candidatos_ids
    with pytest.raises(HTTPException) as exc_qp1:
        que_es_plata_service.responder(sdb, esc["ana"].id, pedido.id, "me_pagaron", commit=False)
    assert (exc_qp1.value.status_code, exc_qp1.value.detail) == (
        400, transaccion_de_grupo.TEXTO_GRUPO_EDITAR
    )
    with pytest.raises(HTTPException) as exc_qp2:
        que_es_plata_service.responder(
            sdb, esc["ana"].id, ing_suelto.id, "parte_de_gasto", gasto_id=compra_id, commit=False
        )
    assert exc_qp2.value.status_code == 400

    # Guarda de te_deben.repartir_gasto -> NO_SE_REPARTE.
    with pytest.raises(ErrorDeuda) as exc_rep:
        repartir_gasto(sdb, esc["ana"], compra_id, [ParteGasto("Beto")], hoy=HOY)
    assert exc_rep.value.mensaje == err_deuda.NO_SE_REPARTE
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ag3_adelantar_y_prepagar_compra_en_cuotas(sdb, monkeypatch):
    """AG3: adelantar y prepagar la compra de AN4 realinea pares, saldo neto cero y D exacto."""
    esc = armar_escenario(sdb, monkeypatch)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Tele",
            "total": "30000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
        },
    )
    assert r.status_code == 201, r.text
    gasto_id = r.json()["id"]
    compra = sdb.get(Transaccion, UUID(r.json()["mi_anotacion"]["transaccion_id"]))
    gc_id = compra.grupo_cuotas_id

    # 1. Adelantar: las cuotas 2 y 3 pasan al vencimiento de la 1 y sus pares la siguen.
    cuotas_service.adelantar_grupo(sdb, gc_id, esc["ana"].id, commit=True)
    sdb.expire_all()
    cuotas = sdb.scalars(
        select(Cuota).where(Cuota.grupo_id == gc_id).order_by(Cuota.numero_cuota)
    ).all()
    espejos = sdb.scalars(
        select(Transaccion)
        .where(Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "parte")
        .order_by(Transaccion.fecha_creacion, Transaccion.id)
    ).all()
    prestados = sdb.scalars(
        select(Transaccion)
        .where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.rol_deuda == ROL_PRESTADO,
        )
        .order_by(Transaccion.fecha_creacion, Transaccion.id)
    ).all()
    assert [e.fecha for e in espejos] == [c.fecha_vencimiento for c in cuotas]
    assert [p.fecha for p in prestados] == [c.fecha_vencimiento for c in cuotas]
    assert len({e.fecha for e in espejos}) == 1
    assert sum((Decimal(str(e.monto)) for e in espejos), CERO) == D("-20000.00")
    assert sum((Decimal(str(p.monto)) for p in prestados), CERO) == D("20000.00")
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # 2. Prepagar: los pares pasan a hoy, mueven saldo con neto cero y el gasto de hoy da 10000.
    cuotas_service.prepagar_grupo(sdb, gc_id, esc["ana"].id, esc["banco"].id, commit=True)
    sdb.expire_all()
    espejos2 = sdb.scalars(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "parte"
        )
    ).all()
    prestados2 = sdb.scalars(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.rol_deuda == ROL_PRESTADO,
        )
    ).all()
    assert all(e.fecha == HOY and e.saldo_aplicado is True for e in espejos2)
    assert all(p.fecha == HOY and p.saldo_aplicado is True for p in prestados2)
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-30000.00")
    assert gasto_total(sdb, esc["ana"].id, hoy=HOY) == D("10000.00")
    assert resumen(sdb, esc["ana"].id, hoy=HOY).te_deben[0].saldo == D("20000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Un cambio posterior de descripción no pierde la fecha de prepago guardada en datos_pago.
    r_ed = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{gasto_id}",
        json={
            "version": 1,
            "descripcion": "Tele 55 pulgadas",
            "total": "30000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_ed.status_code == 200, r_ed.text
    sdb.expire_all()
    espejos3 = sdb.scalars(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "parte"
        )
    ).all()
    assert all(e.fecha == HOY for e in espejos3)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ag4_whatsapp_excluye_deuda_de_grupo_en_acciones_y_la_muestra_en_consultas(
    sdb, monkeypatch
):
    """AG4: WhatsApp deja afuera la deuda de grupo al cobrar/pagar/perdonar, y la muestra en consultas."""
    esc = armar_escenario(sdb, monkeypatch)
    _crear_an1(esc)
    deuda_grupo_td = sdb.execute(
        select(Deuda).where(Deuda.grupo_division_id == UUID(esc["gid"]))
    ).scalar_one()
    deuda_grupo_td.fecha_acordada = date(2026, 12, 25)

    # Segundo grupo donde Ana debe (Debés).
    g_casa = crear_grupo_base(esc["api"], nombre="Casa")
    pids_c = ids_personas(g_casa)
    post_gasto(
        esc["api"],
        g_casa["id"],
        {
            "descripcion": "Expensas",
            "total": "6000",
            "pagadores": [{"participante_id": pids_c["Beto"]}],
        },
    )
    deuda_grupo_db = sdb.execute(
        select(Deuda).where(Deuda.grupo_division_id == UUID(g_casa["id"]))
    ).scalar_one()
    deuda_grupo_db.fecha_acordada = date(2026, 12, 25)

    # Deudas con personas (una de cada lado, más otra para probar lista de opciones en cobro).
    prestar(
        sdb, esc["ana"], nombre="Juan", monto=D("20000"), billetera_id=esc["banco"].id,
        fecha=HOY, fecha_acordada=date(2026, 12, 25), hoy=HOY,
    )
    crear_deuda_persona(
        sdb, esc["ana"], nombre="Pedro", monto=D("15000"), billetera_id=esc["banco"].id,
        fecha=HOY, fecha_acordada=date(2026, 12, 25), hoy=HOY,
    )
    sdb.commit()

    enviados: list[str] = []
    monkeypatch.setattr(whatsapp_service, "enviar_whatsapp", lambda _to, txt: enviados.append(txt))

    def _ctx(texto: str, wamid: str) -> ContextoMensaje:
        return ContextoMensaje(
            datos_mensaje={}, msg={}, wamid=wamid, from_number="5491100000001",
            msg_type="text", t_inicio=0.0, db=sdb, usuario=esc["ana"], mensaje_texto=texto,
        )

    # 1. "ya me devolvió" -> ofrece solo a Juan (no lista con Grupo Viaje).
    assert deudas_acciones_wpp.manejar_accion(_ctx("ya me devolvió", "w1")) is True
    assert "Juan" in enviados[-1]
    assert "Grupo Viaje" not in enviados[-1]

    # Se cierra la pregunta anterior para que la segunda arranque de cero.
    sdb.execute(delete(ConversacionWpp).where(ConversacionWpp.usuario_id == esc["ana"].id))
    sdb.commit()

    # 2. "ya se lo devolví" -> ofrece solo a Pedro (no lista con Grupo Casa).
    assert deudas_acciones_wpp.manejar_accion(_ctx("ya se lo devolví", "w2")) is True
    assert "Pedro" in enviados[-1]
    assert "Grupo Casa" not in enviados[-1]

    # 3. Cobro desde "¿Qué era?" con 2 personas + 1 grupo -> solo las 2 personas.
    prestar(
        sdb, esc["ana"], nombre="Lucas", monto=D("8000"), billetera_id=esc["banco"].id,
        fecha=HOY, hoy=HOY,
    )
    ing = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", HOY)
    sdb.commit()
    assert deudas_cobro_wpp._elegir(_ctx("4", "w3"), ing, None, HOY) is True
    assert "Juan" in enviados[-1] and "Lucas" in enviados[-1]
    assert "Grupo Viaje" not in enviados[-1]

    # 4. Consultas informativas sí muestran los grupos.
    txt_td = deudas_wpp.texto_te_deben(sdb, esc["ana"].id, HOY)
    txt_db = deudas_wpp.texto_debes(sdb, esc["ana"].id, HOY)
    assert "Grupo Viaje" in txt_td
    assert "Grupo Casa" in txt_db
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_ag5_borrar_cuenta_de_usuario_con_fk_activas(sdb, monkeypatch):
    """AG5: borrar la cuenta tras usar gastos, cuotas y pases no deja filas ni falla con FK ON."""
    esc = armar_escenario(sdb, monkeypatch)
    _crear_an1(esc)
    post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Tele",
            "total": "30000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 3},
        },
    )
    esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    uid = esc["ana"].id

    sdb.execute(text("PRAGMA foreign_keys = ON"))
    usuario_service.eliminar_usuario(sdb, esc["ana"], commit=True)

    assert sdb.get(Usuario, uid) is None
    assert sdb.scalar(select(func.count(GrupoDivision.id))) == 0
    assert sdb.scalar(select(func.count(AnotacionDivision.id))) == 0
    assert sdb.scalar(select(func.count(GastoDivision.id))) == 0
    assert sdb.scalar(select(func.count(Deuda.id)).where(Deuda.usuario_id == uid)) == 0
    assert sdb.scalar(select(func.count(Transaccion.id)).where(Transaccion.usuario_id == uid)) == 0
    assert sdb.scalar(select(func.count(Billetera.id)).where(Billetera.usuario_id == uid)) == 0


def test_ag6_renombrar_grupo_renombra_deuda_y_descripciones_sin_mover_plata(sdb, monkeypatch):
    """AG6: renombrar el grupo actualiza deuda y descripciones creadas, sin mover ningún saldo."""
    esc = armar_escenario(sdb, monkeypatch)
    g1 = _crear_an1(esc)
    compra_id = UUID(g1["mi_anotacion"]["transaccion_id"])
    rp = esc["api"].post(
        f"/division/grupos/{esc['gid']}/pases",
        json={
            "de_id": esc["pids"]["Caro"],
            "a_id": esc["pids"]["Ana"],
            "monto": "1000",
            "cuenta_id": str(esc["banco"].id),
        },
    )
    pase_tx_id = UUID(rp.json()["mi_anotacion"]["transaccion_id"])
    saldo_antes = saldo_cuenta(sdb, esc["banco"].id)

    r_ren = esc["api"].patch(
        f"/division/grupos/{esc['gid']}",
        json={"version": 1, "nombre": "Bariloche"},
    )
    assert r_ren.status_code == 200, r_ren.text
    sdb.expire_all()

    deuda = sdb.execute(
        select(Deuda).where(Deuda.grupo_division_id == UUID(esc["gid"]))
    ).scalar_one()
    assert deuda.nombre == "Grupo Bariloche"
    assert sdb.get(Transaccion, compra_id).descripcion == "Cena (Bariloche)"
    assert sdb.get(Transaccion, pase_tx_id).descripcion == "Te pasó Caro (Bariloche)"
    assert saldo_cuenta(sdb, esc["banco"].id) == saldo_antes
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
