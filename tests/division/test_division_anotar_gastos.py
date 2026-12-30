"""
7.14 D2 parte 1 — Anotación de gastos de un grupo en mis cuentas (AN1-AN15).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.models.billetera import EstadoBilletera, TipoCuenta
from app.models.cuota import Cuota
from app.models.deuda import ROL_PEDIDO, ROL_PRESTADO, Deuda
from app.models.division import (
    ANOTACION_ANOTADO,
    ANOTACION_FALTA_PAGO,
    ANOTACION_SIN_CUENTA,
    GASTO_EN_DUDA,
    GastoDivision,
    GrupoDivision,
)
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import Moneda
from app.schemas.transaccion import InfoCuotas, TransaccionCreate, TransaccionUpdate
from app.services import (
    analisis_deudas,
    fin_de_mes_service,
    reintegro_service,
    transaccion_service,
)
from app.services.definiciones_service import cargar_contexto, visible_en_historial
from app.services.division import errores
from app.services.division.anotar_gastos import sincronizar_gasto
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_anotar import (
    VENCE,
    CERO,
    D,
    HOY,
    armar_escenario,
    crear_cuenta,
    crear_gasto_suelto,
    crear_ingreso_suelto,
    crear_tarjeta,
    gasto_total,
    ingreso_total,
    post_gasto,
    resumen,
    saldo_cuenta,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error


def _cena_ana_banco(esc: dict) -> dict:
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


def test_an1_cena_paga_ana_desde_banco(sdb, monkeypatch):
    """AN1: Cena 10000 paga Ana desde Banco: saldo -10000, gasto 3333.34, Te deben 6666.66."""
    esc = armar_escenario(sdb, monkeypatch)
    g = _cena_ana_banco(esc)

    assert g["mi_anotacion"]["estado"] == ANOTACION_ANOTADO
    assert g["mi_anotacion"]["cuenta_id"] == str(esc["banco"].id)
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-10000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("3333.34")
    assert ingreso_total(sdb, esc["ana"].id) == CERO

    res = resumen(sdb, esc["ana"].id)
    assert res.debes == []
    assert len(res.te_deben) == 1
    td = res.te_deben[0]
    assert td.saldo == D("6666.66")
    assert td.grupo_id == UUID(esc["gid"])
    assert td.nombre == "Grupo Viaje"

    marcadas = sdb.scalars(
        select(Transaccion).where(Transaccion.anotacion_division_id.is_not(None))
    ).all()
    assert len(marcadas) == 3

    ctx = cargar_contexto(sdb, esc["ana"].id, hoy=HOY)
    visibles = [tx for tx in marcadas if visible_en_historial(tx, ctx)]
    assert len(visibles) == 2
    assert all(tx.rol_deuda != ROL_PRESTADO for tx in visibles)
    assert any(tx.tipo_espejo == "parte" for tx in visibles)
    assert any(tx.id == UUID(g["mi_anotacion"]["transaccion_id"]) for tx in visibles)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an2_despues_nafta_paga_beto(sdb, monkeypatch):
    """AN2: después de AN1, Nafta 5000 paga Beto: saldo -10000, gasto 5000, Te deben 5000."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_ana_banco(esc)

    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r.status_code == 201, r.text
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-10000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("5000.00")
    assert ingreso_total(sdb, esc["ana"].id) == CERO
    res = resumen(sdb, esc["ana"].id)
    assert res.debes == []
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("5000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an3_solo_nafta_paga_beto_turno_0(sdb, monkeypatch):
    """AN3: solo Nafta 5000 paga Beto (turno 0): saldo 0, gasto 1666.67, Debés 1666.67."""
    esc = armar_escenario(sdb, monkeypatch)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r.status_code == 201, r.text
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    assert gasto_total(sdb, esc["ana"].id) == D("1666.67")
    assert ingreso_total(sdb, esc["ana"].id) == CERO

    res = resumen(sdb, esc["ana"].id)
    assert res.te_deben == []
    assert len(res.debes) == 1
    assert res.debes[0].saldo == D("1666.67")
    assert res.debes[0].sentido == "debes"
    assert res.debes[0].grupo_id == UUID(esc["gid"])

    # El pedido ("Te cubrieron") no se ve en el historial general ni entra en Análisis de deudas.
    ctx = cargar_contexto(sdb, esc["ana"].id, hoy=HOY)
    txs = sdb.scalars(select(Transaccion).where(Transaccion.usuario_id == esc["ana"].id)).all()
    pedido = next(t for t in txs if t.rol_deuda == ROL_PEDIDO)
    mi_gasto = next(t for t in txs if t.rol_deuda is None)
    assert visible_en_historial(pedido, ctx) is False
    assert visible_en_historial(mi_gasto, ctx) is True
    assert (
        analisis_deudas.lineas_deudas(sdb, esc["ana"].id, date(2026, 12, 1), HOY, "solo_ars")
        is None
    )
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an4_tele_con_visa_en_3_cuotas(sdb, monkeypatch):
    """AN4: Tele 30000 con Visa en 3 cuotas: hijas 10000, espejos exactos por cuota, sin tarjeta."""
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
    compra_id = UUID(r.json()["mi_anotacion"]["transaccion_id"])
    compra = sdb.get(Transaccion, compra_id)
    assert compra is not None and compra.grupo_cuotas_id is not None

    cuotas = sdb.scalars(
        select(Cuota).where(Cuota.grupo_id == compra.grupo_cuotas_id).order_by(Cuota.numero_cuota)
    ).all()
    assert len(cuotas) == 3
    assert [Decimal(str(c.monto_proyectado)).quantize(D("0.01")) for c in cuotas] == [
        D("10000.00"), D("10000.00"), D("10000.00")
    ]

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
    assert [Decimal(str(e.monto)).quantize(D("0.01")) for e in espejos] == [
        D("-6666.67"), D("-6666.66"), D("-6666.67")
    ]
    assert [e.fecha for e in espejos] == [c.fecha_vencimiento for c in cuotas]
    assert [p.fecha for p in prestados] == [c.fecha_vencimiento for c in cuotas]
    assert all(e.fecha != compra.fecha for e in espejos)
    for fila in (*espejos, *prestados):
        assert fila.tarjeta_id is None
        assert fila.metodo_pago != MetodoPago.CREDITO
        assert fila.saldo_aplicado is False
    for esp in espejos:
        assert esp.grupo_cuotas_id == compra.grupo_cuotas_id
        assert esp.es_cuota_hija is False and esp.es_padre_cuotas is False

    res = resumen(sdb, esc["ana"].id, hoy=HOY)
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("20000.00")

    # Comparación de resumen de tarjeta contra la misma compra sin grupo.
    visa_ref = crear_tarjeta(sdb, esc["ana"], esc["banco"], "Visa Ref", dia_cierre=20, dia_vencimiento=5)
    compra_ref = transaccion_service.crear_transaccion(
        sdb,
        esc["ana"].id,
        TransaccionCreate(
            tipo=TipoTransaccion.EGRESO,
            monto=D("30000.00"),
            moneda=Moneda.ARS,
            fecha=HOY,
            descripcion="Tele sin grupo",
            categoria_id=esc["cats"]["otros_gasto"]["categoria"].id,
            metodo_pago=MetodoPago.CREDITO,
            billetera_id=esc["banco"].id,
            tarjeta_id=visa_ref.id,
            es_padre_cuotas=True,
            info_cuotas=InfoCuotas(
                cantidad_cuotas=3, cuota_inicial=1, tiene_interes=False,
                tasa_interes=None, monto_total=D("30000.00"), proximo_resumen=False,
            ),
        ),
        commit=True,
    )

    def _resumen_por_vencimiento(tarjeta_id: UUID) -> dict[date, Decimal]:
        filas = sdb.scalars(
            select(Transaccion).where(
                Transaccion.tarjeta_id == tarjeta_id,
                Transaccion.es_cuota_hija.is_(True),
            )
        ).all()
        tot: dict[date, Decimal] = {}
        for f in filas:
            tot[f.fecha] = tot.get(f.fecha, CERO) + Decimal(str(f.monto)).quantize(D("0.01"))
        return tot

    assert _resumen_por_vencimiento(esc["visa"].id) == _resumen_por_vencimiento(visa_ref.id)

    # Quitamos la compra de referencia para medir gasto puro del grupo pasado el tercer vencimiento.
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, compra_ref.id, commit=True)
    despues_tercera = date(2027, 6, 1)
    assert gasto_total(sdb, esc["ana"].id, hoy=despues_tercera) == D("10000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an5_super_con_visa_en_1_pago_y_fin_de_mes(sdb, monkeypatch):
    """AN5: Súper 9000 con Visa en 1 pago: gasto 3000 al vencer, Te deben 6000, cotidiano intacto."""
    esc = armar_escenario(sdb, monkeypatch)
    # Gasto previo en ciclo anterior para que fin_de_mes evalúe gasto_cotidiano_actual.
    crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "1000", date(2026, 11, 1), "Base")
    crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "2500", date(2026, 12, 10), "Kiosco")
    fdm_antes = fin_de_mes_service.calcular_fin_de_mes(sdb, esc["ana"], hoy=HOY)
    assert fdm_antes.gasto_cotidiano_actual == D("2500.00")
    saldo_antes = saldo_cuenta(sdb, esc["banco"].id)

    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Súper",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa"].id), "cuotas": 1},
        },
    )
    assert r.status_code == 201, r.text
    assert saldo_cuenta(sdb, esc["banco"].id) == saldo_antes
    # Hoy el súper todavía no cuenta (1000 + 2500); al vencer el resumen suma mi parte, 3000.
    assert gasto_total(sdb, esc["ana"].id) == D("3500.00")
    assert gasto_total(sdb, esc["ana"].id, hoy=VENCE) == D("6500.00")
    res = resumen(sdb, esc["ana"].id)
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("6000.00")

    fdm_despues = fin_de_mes_service.calcular_fin_de_mes(sdb, esc["ana"], hoy=HOY)
    assert fdm_despues.gasto_cotidiano_actual == D("2500.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an6_dos_pagadores(sdb, monkeypatch):
    """AN6: 10000, Ana 1000 desde Banco y Beto 9000: saldo -1000, gasto 3333.34, Debés 2333.34."""
    esc = armar_escenario(sdb, monkeypatch)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Asado",
            "total": "10000",
            "pagadores": [
                {"participante_id": esc["pids"]["Ana"], "monto": "1000"},
                {"participante_id": esc["pids"]["Beto"], "monto": "9000"},
            ],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r.status_code == 201, r.text
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-1000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("3333.34")
    res = resumen(sdb, esc["ana"].id)
    assert res.te_deben == []
    assert len(res.debes) == 1 and res.debes[0].saldo == D("2333.34")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an7_enganchar_gasto_existente_y_eliminar(sdb, monkeypatch):
    """AN7: enganchar gasto de 10000 (y de 12000 con A=10000); al eliminar queda idéntico."""
    esc = armar_escenario(sdb, monkeypatch)
    tx10 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY, "Cena mía")
    cols_antes = {
        c.name: getattr(tx10, c.name) for c in Transaccion.__table__.columns
    }

    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"transaccion_id": str(tx10.id)},
        },
    )
    assert r.status_code == 201, r.text
    gasto_id = r.json()["id"]
    assert r.json()["mi_anotacion"]["transaccion_id"] == str(tx10.id)
    # Solo 1 compra (no creó otra), más espejo y prestado = 3 filas.
    assert sdb.scalar(select(func.count(Transaccion.id))) == 3
    assert gasto_total(sdb, esc["ana"].id) == D("3333.34")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    rd = esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{gasto_id}?version=1")
    assert rd.status_code == 200, rd.text
    sdb.expire_all()
    tx10_despues = sdb.get(Transaccion, tx10.id)
    assert tx10_despues is not None
    assert {c.name: getattr(tx10_despues, c.name) for c in Transaccion.__table__.columns} == cols_antes
    assert gasto_total(sdb, esc["ana"].id) == D("10000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Enganchada de 12000 con A = 10000, primer gasto de otro grupo (turno 0): 12000 - 6666.66.
    casa = crear_grupo_base(esc["api"], nombre="Casa")
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, tx10.id, commit=True)
    tx12 = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "12000", HOY, "Cena + propina")
    r2 = post_gasto(
        esc["api"],
        casa["id"],
        {
            "descripcion": "Cena",
            "total": "10000",
            "pagadores": [{"participante_id": ids_personas(casa)["Ana"]}],
            "mi_pago": {"transaccion_id": str(tx12.id)},
        },
    )
    assert r2.status_code == 201, r2.text
    assert gasto_total(sdb, esc["ana"].id) == D("5333.34")
    verificar_invariantes_grupo(sdb, esc["ana"].id, casa["id"])


def test_an8_editar_total_y_partes_y_put_identico(sdb, monkeypatch):
    """AN8: desde AN1, PUT 4000 (Ana y Caro) sin mi_pago; PUT igual otra vez conserva ids."""
    esc = armar_escenario(sdb, monkeypatch)
    g1 = _cena_ana_banco(esc)

    cuerpo = {
        "version": 1,
        "descripcion": "Cena",
        "total": "4000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "partes": [
            {"participante_id": esc["pids"]["Ana"]},
            {"participante_id": esc["pids"]["Caro"]},
        ],
    }
    r1 = esc["api"].put(f"/division/grupos/{esc['gid']}/gastos/{g1['id']}", json=cuerpo)
    assert r1.status_code == 200, r1.text
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-4000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("2000.00")
    res = resumen(sdb, esc["ana"].id)
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("2000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    ids_antes = sorted(
        sdb.scalars(select(Transaccion.id).where(Transaccion.usuario_id == esc["ana"].id)).all()
    )
    r2 = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g1['id']}",
        json={**cuerpo, "version": 2},
    )
    assert r2.status_code == 200, r2.text
    ids_despues = sorted(
        sdb.scalars(select(Transaccion.id).where(Transaccion.usuario_id == esc["ana"].id)).all()
    )
    assert ids_despues == ids_antes
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an9_eliminar_restaurar_y_en_duda(sdb, monkeypatch):
    """AN9: eliminar deja 0 txs, saldo 0 y sin deudas; restaurar devuelve AN1; en_duda no cuenta."""
    esc = armar_escenario(sdb, monkeypatch)
    g1 = _cena_ana_banco(esc)

    rd = esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{g1['id']}?version=1")
    assert rd.status_code == 200, rd.text
    assert rd.json()["mi_anotacion"] is None
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    assert sdb.scalar(select(func.count(Deuda.id))) == 0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    rr = esc["api"].post(f"/division/grupos/{esc['gid']}/gastos/{g1['id']}/restaurar", json={"version": 2})
    assert rr.status_code == 200, rr.text
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-10000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("3333.34")
    res = resumen(sdb, esc["ana"].id)
    assert len(res.te_deben) == 1 and res.te_deben[0].saldo == D("6666.66")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Si un gasto pasa a en_duda y se sincroniza, no cuenta en transacciones ni en deuda.
    g_obj = sdb.get(GastoDivision, UUID(g1["id"]))
    gr_obj = sdb.get(GrupoDivision, UUID(esc["gid"]))
    g_obj.estado = GASTO_EN_DUDA
    g_obj.duda_por_id = UUID(esc["pids"]["Ana"])
    sincronizar_gasto(sdb, gr_obj, g_obj, usuario_pago_id=esc["ana"].id)
    sdb.commit()
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert sdb.scalar(select(func.count(Deuda.id))) == 0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    # Restaurar con enganchada borrada vuelve a falta_pago sin error.
    tx_e = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", HOY, "Suelta")
    r_eng = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Café",
            "total": "5000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"transaccion_id": str(tx_e.id)},
        },
    )
    assert r_eng.status_code == 201, r_eng.text
    gid_e = r_eng.json()["id"]
    esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{gid_e}?version=1")
    transaccion_service.eliminar_transaccion(sdb, esc["ana"].id, tx_e.id, commit=True)
    r_rest = esc["api"].post(f"/division/grupos/{esc['gid']}/gastos/{gid_e}/restaurar", json={"version": 2})
    assert r_rest.status_code == 200, r_rest.text
    assert r_rest.json()["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an10_falta_pago_agregar_y_sacar_mi_pago(sdb, monkeypatch):
    """AN10: sin mi_pago -> falta_pago; PUT solo mi_pago -> AN1 sin subir versión ni evento; null -> falta_pago."""
    esc = armar_escenario(sdb, monkeypatch)
    base = {
        "descripcion": "Cena",
        "total": "10000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
    }
    r = post_gasto(esc["api"], esc["gid"], base)
    assert r.status_code == 201, r.text
    g = r.json()
    assert g["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert resumen(sdb, esc["ana"].id).te_deben[0].saldo == D("6666.66")
    ev_antes = esc["api"].get(f"/division/grupos/{esc['gid']}/historial").json()["total"]
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r2 = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={**base, "version": 1, "mi_pago": {"cuenta_id": str(esc["banco"].id)}},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["version"] == 1
    assert r2.json()["mi_anotacion"]["estado"] == ANOTACION_ANOTADO
    assert esc["api"].get(f"/division/grupos/{esc['gid']}/historial").json()["total"] == ev_antes
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-10000.00")
    assert gasto_total(sdb, esc["ana"].id) == D("3333.34")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r3 = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g['id']}",
        json={**base, "version": 1, "mi_pago": None},
    )
    assert r3.status_code == 200, r3.text
    assert r3.json()["version"] == 1
    assert r3.json()["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    assert resumen(sdb, esc["ana"].id).te_deben[0].saldo == D("6666.66")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an11_sin_cuenta_en_dolares(sdb, monkeypatch):
    """AN11: US$ 100 paga Caro, Ana sin cuenta USD: Debés USD 33.34, 0 txs, sin_cuenta."""
    esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=False)
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Hotel",
            "total": "100",
            "moneda": "USD",
            "pagadores": [{"participante_id": esc["pids"]["Caro"]}],
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["mi_anotacion"]["estado"] == ANOTACION_SIN_CUENTA
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert saldo_cuenta(sdb, esc["banco"].id) == CERO
    res = resumen(sdb, esc["ana"].id)
    assert res.te_deben == []
    assert len(res.debes) == 1
    assert (res.debes[0].moneda, res.debes[0].saldo) == ("USD", D("33.34"))
    assert res.total_debes.get("ARS", CERO) == CERO
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an12_cada_error_del_punto_10_sin_filas_sueltas(sdb, monkeypatch):
    """AN12: todos los errores de D2 parte 1 con su código y texto exacto, sin dejar filas."""
    esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
    otro = crear_usuario(sdb, f"ajeno_{uuid4().hex[:6]}@argentum.com")
    cuenta_ajena = crear_cuenta(sdb, otro, "Banco Ajeno")
    tarjeta_ajena = crear_tarjeta(sdb, otro, cuenta_ajena, "Visa Ajena")
    tx_ajena = crear_gasto_suelto(sdb, otro, cuenta_ajena, esc["cats"], "5000", HOY, "Ajena")

    cuenta_inv = crear_cuenta(sdb, esc["ana"], "IOL", tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True)
    cuenta_pf = crear_cuenta(
        sdb, esc["ana"], "PF", tipo_cuenta=TipoCuenta.INVERSION, es_inversion=True, plazo_fijo=True
    )
    cuenta_arch = crear_cuenta(sdb, esc["ana"], "Vieja", estado=EstadoBilletera.ARCHIVADA)
    tx_ingreso = crear_ingreso_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "10000", HOY)
    tx_chica = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "5000", HOY, "Chica")
    tx_usd = crear_gasto_suelto(sdb, esc["ana"], esc["banco_usd"], esc["cats"], "100", HOY, "USD")
    tx_pend = Transaccion(
        id=uuid4(),
        usuario_id=esc["ana"].id,
        tipo=TipoTransaccion.EGRESO,
        monto=D("10000"),
        moneda=Moneda.ARS,
        fecha=HOY,
        descripcion="Pend",
        categoria_id=esc["cats"]["comida"]["categoria"].id,
        metodo_pago=MetodoPago.DEBITO,
        billetera_id=esc["banco"].id,
        origen="manual",
        estado_verificacion=EstadoVerificacionTransaccion.PENDIENTE,
        saldo_aplicado=False,
        fecha_creacion=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
    )
    sdb.add(tx_pend)
    sdb.commit()

    def _cuerpo(pagador: str, mi_pago: dict, moneda: str = "ARS", total: str = "10000") -> dict:
        return {
            "descripcion": "Prueba",
            "total": total,
            "moneda": moneda,
            "pagadores": [{"participante_id": esc["pids"][pagador]}],
            "mi_pago": mi_pago,
        }

    casos = [
        ("tx_inexistente", _cuerpo("Ana", {"transaccion_id": str(uuid4())}), 404, errores.PAGO_NO_EXISTE),
        ("tx_ajena", _cuerpo("Ana", {"transaccion_id": str(tx_ajena.id)}), 404, errores.PAGO_NO_EXISTE),
        ("tx_ingreso", _cuerpo("Ana", {"transaccion_id": str(tx_ingreso.id)}), 400, errores.PAGO_NO_SIRVE),
        ("tx_pendiente", _cuerpo("Ana", {"transaccion_id": str(tx_pend.id)}), 400, errores.PAGO_NO_SIRVE),
        ("tx_otra_moneda", _cuerpo("Ana", {"transaccion_id": str(tx_usd.id)}), 400, errores.PAGO_OTRA_MONEDA),
        ("tx_chica", _cuerpo("Ana", {"transaccion_id": str(tx_chica.id)}), 400, errores.PAGO_CHICO),
        ("pago_sin_poner", _cuerpo("Beto", {"cuenta_id": str(esc["banco"].id)}), 400, errores.PAGO_SIN_PONER),
        ("cuenta_inexistente", _cuerpo("Ana", {"cuenta_id": str(uuid4())}), 404, errores.CUENTA_NO_EXISTE),
        ("cuenta_ajena", _cuerpo("Ana", {"cuenta_id": str(cuenta_ajena.id)}), 404, errores.CUENTA_NO_EXISTE),
        ("cuenta_otra_moneda", _cuerpo("Ana", {"cuenta_id": str(esc["banco_usd"].id)}), 400, errores.CUENTA_OTRA_MONEDA),
        ("cuenta_inversion", _cuerpo("Ana", {"cuenta_id": str(cuenta_inv.id)}), 400, errores.CUENTA_NO_MUEVE),
        ("cuenta_plazo_fijo", _cuerpo("Ana", {"cuenta_id": str(cuenta_pf.id)}), 400, errores.CUENTA_NO_MUEVE),
        ("cuenta_archivada", _cuerpo("Ana", {"cuenta_id": str(cuenta_arch.id)}), 400, errores.CUENTA_NO_MUEVE),
        ("tarjeta_ajena", _cuerpo("Ana", {"tarjeta_id": str(tarjeta_ajena.id)}), 404, "No se encontró esa tarjeta."),
    ]
    for nombre, cuerpo, codigo, msg in casos:
        antes_div = filas_por_tabla(sdb)
        antes_tx = sdb.scalar(select(func.count(Transaccion.id)))
        antes_deuda = sdb.scalar(select(func.count(Deuda.id)))
        r = post_gasto(esc["api"], esc["gid"], cuerpo)
        assert r.status_code == codigo, (nombre, r.status_code, r.text)
        assert mensaje_error(r) == msg, (nombre, mensaje_error(r))
        assert filas_por_tabla(sdb) == antes_div, nombre
        assert sdb.scalar(select(func.count(Transaccion.id))) == antes_tx, nombre
        assert sdb.scalar(select(func.count(Deuda.id))) == antes_deuda, nombre

    # Validaciones 422 del esquema MiPagoIn.
    for malo in (
        {"transaccion_id": str(tx_chica.id), "cuenta_id": str(esc["banco"].id)},
        {},
        {"cuenta_id": str(esc["banco"].id), "cuotas": 3},
        {"cuenta_id": str(esc["banco"].id), "metodo_pago": "credito"},
        {"tarjeta_id": str(esc["visa"].id), "metodo_pago": "debito"},
    ):
        assert post_gasto(esc["api"], esc["gid"], _cuerpo("Ana", malo)).status_code == 422, malo
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an13_idempotencia_alta_con_mi_pago(sdb, monkeypatch):
    """AN13: alta con mi_pago dos veces con la misma clave crea una sola compra."""
    esc = armar_escenario(sdb, monkeypatch)
    cuerpo = {
        "descripcion": "Cena",
        "total": "10000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        "mi_pago": {"cuenta_id": str(esc["banco"].id)},
    }
    h = {"Idempotency-Key": "d2-idem-gasto-001"}
    r1 = post_gasto(esc["api"], esc["gid"], cuerpo, headers=h)
    r2 = post_gasto(esc["api"], esc["gid"], cuerpo, headers=h)
    assert r1.status_code == r2.status_code == 201
    assert r1.json() == r2.json()
    assert sdb.scalar(select(func.count(Transaccion.id))) == 3
    assert saldo_cuenta(sdb, esc["banco"].id) == D("-10000.00")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an14_reintegro_en_compra_y_freno_al_cambiar_total(sdb, monkeypatch):
    """AN14: reintegro de 1000 en compra AN1 -> gasto 2333.34, Te deben 6666.66; cambiar total -> PAGO_CON_REINTEGRO."""
    esc = armar_escenario(sdb, monkeypatch)
    g1 = _cena_ana_banco(esc)
    compra_id = UUID(g1["mi_anotacion"]["transaccion_id"])

    reintegro_service.registrar_o_actualizar_reintegro(
        sdb, esc["ana"].id, compra_id, D("1000.00"), recibido=True, fecha_recibido=HOY, commit=True
    )
    assert gasto_total(sdb, esc["ana"].id) == D("2333.34")
    assert resumen(sdb, esc["ana"].id).te_deben[0].saldo == D("6666.66")

    r_put = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{g1['id']}",
        json={
            "version": 1,
            "descripcion": "Cena",
            "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_put.status_code == 400
    assert mensaje_error(r_put) == errores.PAGO_CON_REINTEGRO
    assert gasto_total(sdb, esc["ana"].id) == D("2333.34")
    assert resumen(sdb, esc["ana"].id).te_deben[0].saldo == D("6666.66")
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_an15_categoria_y_propagacion_a_espejo(sdb, monkeypatch):
    """AN15: la compra, el espejo y mi gasto van a la categoría del gasto; editar propaga al espejo."""
    esc = armar_escenario(sdb, monkeypatch)
    r1 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "categoria": "Gastronomía",
            "subcategoria": "Restaurantes",
            "total": "10000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r1.status_code == 201, r1.text
    compra_id = UUID(r1.json()["mi_anotacion"]["transaccion_id"])
    r2 = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Almuerzo",
            "categoria": "Gastronomía",
            "total": "6000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r2.status_code == 201, r2.text

    compra = sdb.get(Transaccion, compra_id)
    espejo = sdb.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == compra.id, Transaccion.tipo_espejo == "parte"
        )
    ).scalar_one()
    mi_gasto = sdb.execute(
        select(Transaccion).where(Transaccion.descripcion == "Pagó otro: Almuerzo")
    ).scalar_one()
    cat_comida_id = esc["cats"]["comida"]["categoria"].id
    assert compra.categoria_id == cat_comida_id
    assert espejo.categoria_id == cat_comida_id
    assert mi_gasto.categoria_id == cat_comida_id

    cat_transp_id = esc["cats"]["transporte"]["categoria"].id
    sub_nafta_id = esc["cats"]["transporte"]["Nafta"].id
    transaccion_service.actualizar_transaccion(
        sdb,
        esc["ana"].id,
        compra.id,
        TransaccionUpdate(categoria_id=cat_transp_id, subcategoria_id=sub_nafta_id),
        commit=True,
    )
    sdb.expire_all()
    assert sdb.get(Transaccion, espejo.id).categoria_id == cat_transp_id
    assert sdb.get(Transaccion, espejo.id).subcategoria_id == sub_nafta_id
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
