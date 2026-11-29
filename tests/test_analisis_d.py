# -*- coding: utf-8 -*-
"""
tests/test_analisis_d.py
Pruebas TD1 a TD11 para fase_d_agregados_analisis.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import json
import re
from uuid import uuid4

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.auth import crear_access_token
from app.core.database import get_db
from app.main import app
from app.models.cuota import Cuota
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import CicloTipo, Moneda
from app.services.analisis_ciclos_service import convertir_movimiento
from app.services.analisis_comercios_service import (
    clave_y_nombre,
    limpiar_descripcion,
    texto_detalle_comercio,
)
from app.services.analisis_comparativa_service import obtener_comparativa_ciclos
from app.services.analisis_excel_service import generar_excel_analisis
from app.services.analisis_inflacion_textos import frase_inflacion_comparativa
from app.services.analisis_proyeccion_service import obtener_proyeccion_compromisos
from app.services.analisis_resumen_service import obtener_resumen_analisis
from tests.analisis_d_helpers import (
    HOY_PD1,
    activar_sqlite_compat,
    cargar_pd1,
    crear_billetera,
    crear_sesion_sqlite,
    crear_tx,
    crear_usuario,
    desactivar_sqlite_compat,
)


@pytest.fixture(autouse=True)
def setup_sqlite_compat(monkeypatch):
    had_sqlite = activar_sqlite_compat(monkeypatch)
    yield
    desactivar_sqlite_compat(had_sqlite)


@pytest.fixture(name="db", scope="function")
def db_fixture():
    session = crear_sesion_sqlite()
    try:
        yield session
    finally:
        session.close()


def test_td1_resumen_pesos_de_hoy(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)

    res_hoy = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        hoy=HOY_PD1,
        pesos_de_hoy=True,
    )
    serie_hoy = res_hoy["serie_ciclos"]
    assert [c["gastos"] for c in serie_hoy] == [520000.0, 670000.0, 260000.0]
    assert [c["ingresos"] for c in serie_hoy] == [1040000.0, 1000000.0, 1000000.0]
    assert [c["balance"] for c in serie_hoy] == [520000.0, 330000.0, 740000.0]
    assert res_hoy["kpis"]["promedio_gasto_ciclo"] == 595000.0
    assert res_hoy["pesos_de_hoy"] == {
        "disponible": True,
        "aplicado": True,
        "texto": "Montos en pesos de hoy. Con datos del INDEC hasta octubre.",
    }

    res_nom = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        hoy=HOY_PD1,
        pesos_de_hoy=False,
    )
    serie_nom = res_nom["serie_ciclos"]
    assert [c["gastos"] for c in serie_nom] == [500000.0, 670000.0, 260000.0]
    assert res_nom["kpis"]["promedio_gasto_ciclo"] == 585000.0
    assert res_nom["pesos_de_hoy"] == {
        "disponible": True,
        "aplicado": False,
        "texto": None,
    }
    print("\n=== PD1_TD1_PESOS_DE_HOY_TRUE ===")
    print(json.dumps(res_hoy, ensure_ascii=False, indent=2, default=str))
    print("\n=== PD1_TD1_PESOS_DE_HOY_FALSE ===")
    print(json.dumps(res_nom, ensure_ascii=False, indent=2, default=str))


def test_td2_resumen_usd_y_sin_ipc(db: Session):
    user, _, cat_gasto, sub_comun = cargar_pd1(db, con_ipc=True)
    bil_usd = crear_billetera(db, user.id, "Galicia USD", Moneda.USD)
    crear_tx(
        db,
        user.id,
        bil_usd.id,
        TipoTransaccion.EGRESO,
        Decimal("100"),
        date(2026, 9, 5),
        moneda=Moneda.USD,
        categoria_id=cat_gasto.id,
        subcategoria_id=sub_comun.id,
        descripcion="Amazon",
    )
    db.commit()

    res_usd_hoy = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_usd",
        cantidad_ciclos=3,
        hoy=HOY_PD1,
        pesos_de_hoy=True,
    )
    assert res_usd_hoy["pesos_de_hoy"] == {
        "disponible": False,
        "aplicado": False,
        "texto": None,
    }
    assert res_usd_hoy["serie_ciclos"][0]["gastos"] == 100.0

    # También comprobar convertir_movimiento directo en solo_usd y consolidado_usd
    ipc_map = {"2026-09": Decimal("125"), "2026-10": Decimal("130")}
    m_usd, _ = convertir_movimiento(
        Decimal("100"),
        "USD",
        date(2026, 9, 5),
        "solo_usd",
        {},
        ipc_hoy=ipc_map,
        ref_hoy=HOY_PD1,
    )
    assert m_usd == Decimal("100")

    m_cons_usd, _ = convertir_movimiento(
        Decimal("100"),
        "USD",
        date(2026, 9, 5),
        "consolidado_usd",
        {},
        ipc_hoy=ipc_map,
        ref_hoy=HOY_PD1,
    )
    assert m_cons_usd == Decimal("100")

    # PD1 sin filas en ipc_cache
    db_sin_ipc = crear_sesion_sqlite()
    try:
        user_sin, _, _, _ = cargar_pd1(db_sin_ipc, con_ipc=False)
        res_sin_true = obtener_resumen_analisis(
            db_sin_ipc,
            user_sin,
            moneda_modo="solo_ars",
            cantidad_ciclos=3,
            hoy=HOY_PD1,
            pesos_de_hoy=True,
        )
        res_sin_false = obtener_resumen_analisis(
            db_sin_ipc,
            user_sin,
            moneda_modo="solo_ars",
            cantidad_ciclos=3,
            hoy=HOY_PD1,
            pesos_de_hoy=False,
        )
        assert res_sin_true["pesos_de_hoy"] == {
            "disponible": False,
            "aplicado": False,
            "texto": None,
        }
        assert res_sin_true["serie_ciclos"] == res_sin_false["serie_ciclos"]
    finally:
        db_sin_ipc.close()


def test_td3_comparativa_oct_vs_sep(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    clave_oct = "2026-10-2026-10-01"
    clave_sep = "2026-09-2026-09-01"
    infl_esperada = {
        "frase": "Descontando la inflación, gastaste un 29% más.",
        "nota": "Con datos del INDEC hasta octubre.",
    }

    comp_nom = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave=clave_oct,
        ciclo_b_clave=clave_sep,
        hoy=HOY_PD1,
        pesos_de_hoy=False,
    )
    assert comp_nom["resumen"]["gasto_a"] == 670000.0
    assert comp_nom["resumen"]["gasto_b"] == 500000.0
    assert comp_nom["inflacion"] == infl_esperada

    comp_hoy = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave=clave_oct,
        ciclo_b_clave=clave_sep,
        hoy=HOY_PD1,
        pesos_de_hoy=True,
    )
    assert comp_hoy["resumen"]["gasto_a"] == 670000.0
    assert comp_hoy["resumen"]["gasto_b"] == 520000.0
    assert comp_hoy["inflacion"] == infl_esperada
    print("\n=== PD1_TD3_PESOS_DE_HOY_FALSE ===")
    print(json.dumps(comp_nom, ensure_ascii=False, indent=2, default=str))
    print("\n=== PD1_TD3_PESOS_DE_HOY_TRUE ===")
    print(json.dumps(comp_hoy, ensure_ascii=False, indent=2, default=str))


def test_td4_comparativa_sin_dato_que_separe(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    comp = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-11-2026-11-01",
        ciclo_b_clave="2026-10-2026-10-01",
        hoy=HOY_PD1,
    )
    assert comp["inflacion"] is None


def test_td5_comparativa_nov_vs_anio_pasado(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    comp = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-11-2026-11-01",
        ciclo_b_clave="2025-11-2025-11-01",
        hoy=HOY_PD1,
    )
    assert comp["inflacion"] == {
        "frase": (
            "A esta altura del ciclo, descontando la inflación, "
            "gastaste un 20% menos."
        ),
        "nota": "Con datos del INDEC hasta octubre.",
    }
    assert comp["ciclo_anio_pasado"] == "2025-11-2025-11-01"
    print("\n=== PD1_TD5_COMPARATIVA_ANIO_PASADO ===")
    print(json.dumps(comp, ensure_ascii=False, indent=2, default=str))


def test_td6_catalogo_24_y_anio_pasado(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    comp_oct = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-10-2026-10-01",
        hoy=HOY_PD1,
    )
    assert comp_oct["ciclo_anio_pasado"] is None
    disp = comp_oct["ciclos_disponibles"]
    assert len(disp) == 24
    assert disp[0]["clave"] == "2026-11-2026-11-01"
    assert disp[-1]["clave"] == "2024-12-2024-12-01"

    comp_usd = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_usd",
        ciclo_a_clave="2026-11-2026-11-01",
        hoy=HOY_PD1,
    )
    assert comp_usd["ciclo_anio_pasado"] is None
    assert comp_usd["inflacion"] is None
    assert comp_usd["pesos_de_hoy"]["disponible"] is False


def test_td7_desglose_comercios_pd1(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    res = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        hoy=HOY_PD1,
    )
    assert res["desglose_comercios"] == [
        {
            "clave": "dia",
            "nombre": "Día",
            "monto": 1170000.0,
            "porcentaje_del_total": 81.8,
            "ancho_barra_pct": 100.0,
            "cantidad_movimientos": 3,
            "detalle": "Este ciclo: $370.000 menos que a esta altura del anterior.",
        },
        {
            "clave": "farmacia",
            "nombre": "farmacia",
            "monto": 160000.0,
            "porcentaje_del_total": 11.2,
            "ancho_barra_pct": 13.7,
            "cantidad_movimientos": 2,
            "detalle": "Este ciclo: $60.000. A esta altura del anterior, nada.",
        },
        {
            "clave": "heladera",
            "nombre": "Heladera",
            "monto": 100000.0,
            "porcentaje_del_total": 7.0,
            "ancho_barra_pct": 8.5,
            "cantidad_movimientos": 2,
            "detalle": "Este ciclo: lo mismo que a esta altura del anterior.",
        },
    ]
    print("\n=== PD1_TD7_DESGLOSE_COMERCIOS ===")
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


def test_td8_funciones_puras(db: Session):
    assert limpiar_descripcion("Heladera (Cuota 2/6)") == "Heladera"
    assert limpiar_descripcion("Heladera (cuota 12/12) ") == "Heladera"
    assert limpiar_descripcion("Prepago de 3 cuotas restantes: Heladera") == "Heladera"
    assert limpiar_descripcion("Cuota 3/12") is None
    assert limpiar_descripcion(None) is None
    assert limpiar_descripcion("") is None
    assert limpiar_descripcion("   ") is None
    assert clave_y_nombre("123") == (None, None)

    # Verificar que "123" cae en el grupo "Sin descripción" con clave None
    user = cargar_pd1(db, con_ipc=False)[0]
    bil = crear_billetera(db, user.id, "Otra", Moneda.ARS)
    crear_tx(
        db,
        user.id,
        bil.id,
        TipoTransaccion.EGRESO,
        Decimal("500"),
        date(2026, 11, 10),
        descripcion="123",
    )
    db.commit()
    res = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=1,
        billetera_id=bil.id,
        hoy=HOY_PD1,
    )
    assert len(res["desglose_comercios"]) == 1
    assert res["desglose_comercios"][0]["clave"] is None
    assert res["desglose_comercios"][0]["nombre"] == "Sin descripción"

    # texto_detalle_comercio
    assert texto_detalle_comercio(0, 0, "ARS") is None
    assert (
        texto_detalle_comercio(60000, 0, "ARS")
        == "Este ciclo: $60.000. A esta altura del anterior, nada."
    )
    assert (
        texto_detalle_comercio(0, 45000, "ARS")
        == "Este ciclo, nada. A esta altura del anterior: $45.000."
    )
    assert (
        texto_detalle_comercio(50000, Decimal("50000.4"), "ARS")
        == "Este ciclo: lo mismo que a esta altura del anterior."
    )
    assert (
        texto_detalle_comercio(150000, 520000, "ARS")
        == "Este ciclo: $370.000 menos que a esta altura del anterior."
    )
    assert (
        texto_detalle_comercio(90000, 30000, "ARS")
        == "Este ciclo: $60.000 más que a esta altura del anterior."
    )
    assert (
        texto_detalle_comercio(Decimal("12.5"), 0, "USD")
        == "Este ciclo: US$12,50. A esta altura del anterior, nada."
    )

    # frase_inflacion_comparativa
    assert (
        frase_inflacion_comparativa(Decimal("670000"), Decimal("520000"), False)
        == "Descontando la inflación, gastaste un 29% más."
    )
    assert (
        frase_inflacion_comparativa(Decimal("100"), Decimal("100"), True)
        == "A esta altura del ciclo, descontando la inflación, gastaste lo mismo."
    )
    assert (
        frase_inflacion_comparativa(Decimal("995"), Decimal("1000"), False)
        == "Descontando la inflación, gastaste un 1% menos."
    )


def _crear_n_comercios(db: Session, cantidad: int):
    user = crear_usuario(db)
    bil = crear_billetera(db, user.id, "Galicia", Moneda.ARS)
    nombres = [
        "Alfa",
        "Beta",
        "Gamma",
        "Delta",
        "Epsilon",
        "Zeta",
        "Eta",
        "Theta",
        "Iota",
        "Kappa",
        "Lambda",
        "Omega",
    ]
    for idx in range(cantidad):
        monto = Decimal((cantidad - idx) * 100)
        crear_tx(
            db,
            user.id,
            bil.id,
            TipoTransaccion.EGRESO,
            monto,
            date(2026, 11, 5),
            descripcion=nombres[idx],
        )
    db.commit()
    res = obtener_resumen_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=1,
        hoy=HOY_PD1,
    )
    return res["desglose_comercios"]


def test_td9_tope_de_10_comercios(db: Session):
    lista_12 = _crear_n_comercios(db, 12)
    assert len(lista_12) == 10
    ultimo_12 = lista_12[-1]
    assert ultimo_12["clave"] is None
    assert ultimo_12["nombre"] == "Otros 3 comercios"
    assert ultimo_12["monto"] == 600.0
    assert ultimo_12["detalle"] is None

    lista_10 = _crear_n_comercios(db, 10)
    assert len(lista_10) == 10
    assert all(not item["nombre"].startswith("Otros ") for item in lista_10)

    lista_11 = _crear_n_comercios(db, 11)
    assert len(lista_11) == 10
    assert lista_11[-1]["nombre"] == "Otros 2 comercios"


def test_td10_excel_pesos_de_hoy_y_comercios(db: Session, monkeypatch):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)

    xl_hoy = generar_excel_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        bloques="kpis,evolucion_ciclos",
        hoy=HOY_PD1,
        pesos_de_hoy=True,
    )
    wb_hoy = openpyxl.load_workbook(BytesIO(xl_hoy), data_only=False)
    ws_evo = wb_hoy["Evolución"]
    assert ws_evo["E5"].value == 520000.0
    assert (
        "Montos en pesos de hoy (con datos del INDEC hasta octubre)."
        in str(ws_evo["A2"].value)
    )

    ws_mov = wb_hoy["Movimientos"]
    assert "Montos en pesos." in str(ws_mov["A2"].value)
    assert "pesos de hoy" not in str(ws_mov["A2"].value)
    encontrado_sep = False
    for row in ws_mov.iter_rows(min_row=5, values_only=True):
        fecha_celda = row[0].date() if isinstance(row[0], datetime) else row[0]
        if fecha_celda == date(2026, 9, 5) and row[3] is not None:
            if abs(float(row[3])) == 500000.0:
                encontrado_sep = True
    assert encontrado_sep is True

    xl_com = generar_excel_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        bloques="desglose_comercios",
        hoy=HOY_PD1,
    )
    wb_com = openpyxl.load_workbook(BytesIO(xl_com), data_only=False)
    assert "Comercios" in wb_com.sheetnames
    ws_com = wb_com["Comercios"]
    headers = [ws_com.cell(row=4, column=c).value for c in range(1, 6)]
    assert headers == [
        "Comercio",
        "Gastos",
        "% de todo lo que gastaste",
        "Cantidad",
        "Este ciclo",
    ]
    assert [ws_com.cell(row=r, column=1).value for r in (5, 6, 7)] == [
        "Día",
        "farmacia",
        "Heladera",
    ]
    assert ws_com.cell(row=8, column=1).value == "Total"
    assert str(ws_com.cell(row=8, column=2).value) == "=SUM(B5:B7)"

    xl_nom = generar_excel_analisis(
        db,
        user,
        moneda_modo="solo_ars",
        cantidad_ciclos=3,
        bloques="kpis,evolucion_ciclos",
        hoy=HOY_PD1,
        pesos_de_hoy=False,
    )
    wb_nom = openpyxl.load_workbook(BytesIO(xl_nom), data_only=False)
    a2_nom = str(wb_nom["Evolución"]["A2"].value)
    assert "Montos en pesos." in a2_nom
    assert "pesos de hoy" not in a2_nom

    # Ruta GET exportar-excel
    token = crear_access_token(user.id)
    headers_auth = {"Authorization": f"Bearer {token}"}
    app.dependency_overrides[get_db] = lambda: db
    try:
        monkeypatch.setattr("app.routers.analisis.hoy_argentina", lambda: HOY_PD1)
        client = TestClient(app)
        r_ok = client.get(
            "/analisis/exportar-excel?bloques=desglose_comercios",
            headers=headers_auth,
        )
        assert r_ok.status_code == 200
        r_bad = client.get(
            "/analisis/exportar-excel?bloques=bloque_inventado",
            headers=headers_auth,
        )
        assert r_bad.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_td11_rutas_con_token_pd1(db: Session, monkeypatch):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)
    token = crear_access_token(user.id)
    headers_auth = {"Authorization": f"Bearer {token}"}

    app.dependency_overrides[get_db] = lambda: db
    try:
        monkeypatch.setattr(
            "app.services.analisis_resumen_service.hoy_argentina",
            lambda: HOY_PD1,
        )
        monkeypatch.setattr(
            "app.services.analisis_comparativa_service.hoy_argentina",
            lambda: HOY_PD1,
        )
        client = TestClient(app)

        r_res_true = client.get(
            "/analisis/resumen?ciclos=3&pesos_de_hoy=true",
            headers=headers_auth,
        )
        assert r_res_true.status_code == 200
        body_res_true = r_res_true.json()
        assert body_res_true["pesos_de_hoy"]["aplicado"] is True
        assert "desglose_comercios" in body_res_true
        assert len(body_res_true["desglose_comercios"]) == 3

        r_res_false = client.get(
            "/analisis/resumen?ciclos=3",
            headers=headers_auth,
        )
        assert r_res_false.status_code == 200
        assert r_res_false.json()["pesos_de_hoy"]["aplicado"] is False

        r_comp_true = client.get(
            "/analisis/comparativa-ciclos?pesos_de_hoy=true",
            headers=headers_auth,
        )
        assert r_comp_true.status_code == 200
        body_comp_true = r_comp_true.json()
        assert body_comp_true["pesos_de_hoy"]["aplicado"] is True
        assert "inflacion" in body_comp_true
        assert body_comp_true["ciclo_anio_pasado"] == "2025-11-2025-11-01"

        r_comp_false = client.get(
            "/analisis/comparativa-ciclos",
            headers=headers_auth,
        )
        assert r_comp_false.status_code == 200
        assert r_comp_false.json()["pesos_de_hoy"]["aplicado"] is False
    finally:
        app.dependency_overrides.clear()


def _armar_persona_proyeccion_heladera(db: Session):
    """Crea una persona nueva con una compra en 3 cuotas de Heladera en pesos."""
    user = crear_usuario(db, CicloTipo.DIA_FIJO, "1", Moneda.ARS)
    bil = crear_billetera(db, user.id, "Galicia", Moneda.ARS)
    tarjeta = TarjetaCredito(
        id=uuid4(),
        usuario_id=user.id,
        billetera_id=bil.id,
        nombre="Visa Galicia",
        red=RedTarjeta.VISA,
        dia_cierre=25,
        dia_vencimiento=10,
        moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
    )
    db.add(tarjeta)
    db.flush()

    tx_padre = Transaccion(
        id=uuid4(),
        usuario_id=user.id,
        billetera_id=bil.id,
        tarjeta_id=tarjeta.id,
        tipo=TipoTransaccion.EGRESO,
        monto=Decimal("30000"),
        moneda=Moneda.ARS,
        fecha=date(2026, 11, 15),
        descripcion="Heladera",
        metodo_pago=MetodoPago.CREDITO,
        origen=OrigenTransaccion.MANUAL,
        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
        es_padre_cuotas=True,
        es_cuota_hija=False,
    )
    db.add(tx_padre)
    db.flush()

    grupo = GrupoCuotas(
        id=uuid4(),
        usuario_id=user.id,
        transaccion_padre_id=tx_padre.id,
        tarjeta_id=tarjeta.id,
        descripcion="Heladera",
        monto_total=Decimal("30000"),
        cantidad_cuotas=3,
        tiene_interes=False,
        total_financiado=Decimal("30000"),
        moneda=Moneda.ARS,
        estado=EstadoGrupoCuotas.ACTIVO,
        primer_vencimiento=date(2026, 12, 10),
    )
    db.add(grupo)
    db.flush()

    vencimientos = [date(2026, 12, 10), date(2027, 1, 10), date(2027, 2, 10)]
    for idx, venc in enumerate(vencimientos, start=1):
        tx_hija = Transaccion(
            id=uuid4(),
            usuario_id=user.id,
            billetera_id=bil.id,
            tarjeta_id=tarjeta.id,
            tipo=TipoTransaccion.EGRESO,
            monto=Decimal("10000"),
            moneda=Moneda.ARS,
            fecha=venc,
            descripcion=f"Heladera (Cuota {idx}/3)",
            metodo_pago=MetodoPago.CREDITO,
            origen=OrigenTransaccion.MANUAL,
            estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
            es_padre_cuotas=False,
            es_cuota_hija=True,
        )
        db.add(tx_hija)
        db.flush()
        db.add(
            Cuota(
                id=uuid4(),
                grupo_id=grupo.id,
                transaccion_id=tx_hija.id,
                numero_cuota=idx,
                monto_proyectado=Decimal("10000"),
                fecha_vencimiento=venc,
                pagada=False,
            )
        )
    db.commit()
    return user


def _recolectar_textos_mes(nodo, acum: list[str]) -> None:
    """Recorre una respuesta y junta todos los valores de mes_texto y ultimo_mes_texto."""
    if isinstance(nodo, dict):
        for k, v in nodo.items():
            if k in ("mes_texto", "ultimo_mes_texto") and v is not None:
                acum.append(v)
            else:
                _recolectar_textos_mes(v, acum)
    elif isinstance(nodo, list):
        for item in nodo:
            _recolectar_textos_mes(item, acum)


def test_td12_comparativa_mes_texto(db: Session):
    user, _, _, _ = cargar_pd1(db, con_ipc=True)

    comp_anio = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-11-2026-11-01",
        ciclo_b_clave="2025-11-2025-11-01",
        hoy=HOY_PD1,
    )
    assert comp_anio["ciclo_a"]["mes_texto"] == "noviembre"
    assert comp_anio["ciclo_b"]["mes_texto"] == "noviembre de 2025"

    comp_mismo = obtener_comparativa_ciclos(
        db,
        user,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-10-2026-10-01",
        ciclo_b_clave="2026-09-2026-09-01",
        hoy=HOY_PD1,
    )
    assert comp_mismo["ciclo_a"]["mes_texto"] == "octubre"
    assert comp_mismo["ciclo_b"]["mes_texto"] == "septiembre"


def test_td13_proyeccion_mes_texto(db: Session):
    user = _armar_persona_proyeccion_heladera(db)
    res = obtener_proyeccion_compromisos(
        db,
        user,
        moneda_modo="solo_ars",
        meses=6,
        hoy=HOY_PD1,
    )

    heladera = next(p for p in res["planes_activos"] if p["nombre"] == "Heladera")
    assert heladera["ultimo_mes_texto"] == "febrero de 2027"

    por_etiqueta = {p["etiqueta"]: p for p in res["serie_mensual"]}
    assert por_etiqueta["Dic 26"]["mes_texto"] == "diciembre"
    assert por_etiqueta["Ene 27"]["mes_texto"] == "enero de 2027"

    alivio = res["kpis"]["mes_mayor_alivio"]
    if alivio is not None:
        assert alivio["mes_texto"] == por_etiqueta[alivio["etiqueta"]]["mes_texto"]


def test_td14_regla_general_mes_texto(db: Session):
    user_pd1, _, _, _ = cargar_pd1(db, con_ipc=True)
    comp_anio = obtener_comparativa_ciclos(
        db,
        user_pd1,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-11-2026-11-01",
        ciclo_b_clave="2025-11-2025-11-01",
        hoy=HOY_PD1,
    )
    comp_mismo = obtener_comparativa_ciclos(
        db,
        user_pd1,
        moneda_modo="solo_ars",
        ciclo_a_clave="2026-10-2026-10-01",
        ciclo_b_clave="2026-09-2026-09-01",
        hoy=HOY_PD1,
    )
    user_proy = _armar_persona_proyeccion_heladera(db)
    proy = obtener_proyeccion_compromisos(
        db,
        user_proy,
        moneda_modo="solo_ars",
        meses=6,
        hoy=HOY_PD1,
    )

    textos: list[str] = []
    for resp in (comp_anio, comp_mismo, proy):
        _recolectar_textos_mes(resp, textos)

    assert len(textos) > 0
    for txt in textos:
        assert isinstance(txt, str) and len(txt) > 0
        assert not txt[0].isupper(), f"Empieza con mayúscula: {txt!r}"
        sin_anio = re.sub(r" de 20\d{2}$", "", txt)
        assert not any(ch.isdigit() for ch in sin_anio), (
            f"Contiene dígitos fuera de ' de 20AA': {txt!r}"
        )
