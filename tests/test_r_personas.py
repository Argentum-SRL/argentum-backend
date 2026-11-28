# -*- coding: utf-8 -*-
"""
tests/test_r_personas.py — Pruebas de punta a punta (RP1 a RP6) contra el JSON esperado.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.core.auth import crear_access_token
from app.core.database import Base, get_db
from app.main import app
from app.services.ai_service import _construir_contexto_financiero_uncached
from app.services.frescura_service import calcular_frescura
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.services.perfil_financiero_service import tarjeta_perfil
from app.services.perfil_financiero_textos import texto_baja
from app.services.permitirse_dolares import datos_dolares
from tests.personas_r import (
    HOY_R,
    armar_pa,
    armar_pb,
    armar_pc,
    armar_pd,
    armar_pe,
    armar_pg,
    armar_ph,
    armar_pm,
    configurar_sqlite_compat,
    crear_sesion_sqlite,
    limpiar_sqlite_compat,
    parchear_hoy,
)

JSON_PATH = Path(__file__).resolve().parent / "fixtures" / "personas_esperadas_r.json"
ESPERADAS = json.loads(JSON_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _entorno_r(monkeypatch):
    had_sqlite = configurar_sqlite_compat(monkeypatch)
    parchear_hoy(monkeypatch, HOY_R)
    yield
    limpiar_sqlite_compat(had_sqlite)


@pytest.fixture(name="db")
def db_fixture():
    engine, db = crear_sesion_sqlite()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _get_perfil_http(db, usuario) -> dict:
    token = crear_access_token(usuario.id)
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/perfil-financiero",
                headers={"Authorization": f"Bearer {token}"},
            )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    return resp.json()


def _normalizar_montos(data: dict) -> dict:
    copia = json.loads(json.dumps(data))
    copia.pop("valores", None)
    for fila in copia.get("filas", []):
        if fila.get("accion") and "monto" in fila["accion"]:
            fila["accion"]["monto"] = float(fila["accion"]["monto"])
    return copia


def test_rp1_personas_contra_json(db, monkeypatch):
    pa = armar_pa(db)
    assert obtener_ingreso_habitual(db, pa, hoy=HOY_R, moneda="ARS").monto == Decimal("1200000")
    assert datos_dolares(db, pa, HOY_R).usa is False
    assert calcular_frescura(db, pa.id, HOY_R).datos_viejos is False

    pm = armar_pm(db)
    assert datos_dolares(db, pm, HOY_R).usa is True

    casos = [
        ("PA", pa),
        ("PG", armar_pg(db)),
        ("PB", armar_pb(db)),
        ("PC", armar_pc(db)),
        ("PD", armar_pd(db)),
        ("PM", pm),
        ("PH", armar_ph(db, con_aguinaldo=False)),
    ]
    for clave, usuario in casos:
        resp_bruta = _get_perfil_http(db, usuario)
        print(f"[PERSONA_R_COMPLETA:{clave}] " + json.dumps(resp_bruta, ensure_ascii=False))
        resp = _normalizar_montos(resp_bruta)
        assert resp == ESPERADAS[clave], f"Diferencia en {clave}"

    # PA80: PA con cobertura_usuario = 80
    monkeypatch.setattr(
        "app.services.perfil_financiero_service.cobertura_usuario",
        lambda _db, _uid, _hoy: 80,
    )
    resp_80_bruta = _get_perfil_http(db, pa)
    print("[PERSONA_R_COMPLETA:PA80] " + json.dumps(resp_80_bruta, ensure_ascii=False))
    resp_80 = _normalizar_montos(resp_80_bruta)
    assert resp_80 == ESPERADAS["PA80"], "Diferencia en PA80"


def test_rp2_pe_datos_viejos(db):
    pe = armar_pe(db)
    frescura = calcular_frescura(db, pe.id, HOY_R)
    assert frescura.datos_viejos is True
    assert frescura.dias_sin_cargar == 46

    resp = _get_perfil_http(db, pe)
    print("[PERSONA_R_COMPLETA:PE] " + json.dumps(resp, ensure_ascii=False))
    parcial = ESPERADAS["PE_parcial"]
    assert resp["aviso"] == parcial["aviso"]
    por_id = {f["id"]: f for f in resp["filas"]}
    assert por_id["sobra"]["estado"] == parcial["estado_sobra"]
    assert por_id["bancas"]["estado"] == parcial["estado_bancas"]


def test_rp3_ph2_excluye_aguinaldo_de_inflacion(db):
    ph2 = armar_ph(db, con_aguinaldo=True)
    resp = _get_perfil_http(db, ph2)
    print("[PERSONA_R_COMPLETA:PH2] " + json.dumps(resp, ensure_ascii=False))
    por_id = {f["id"]: f for f in resp["filas"]}
    assert por_id["inflacion"] == ESPERADAS["PH2_parcial"]["fila_inflacion"]


def test_rp4_contexto_ia(db):
    pa = armar_pa(db)
    ctx_pa = _construir_contexto_financiero_uncached(pa, db)
    assert ctx_pa["perfil_financiero"] == ESPERADAS["PA_texto_ia"]

    pd = armar_pd(db)
    ctx_pd = _construir_contexto_financiero_uncached(pd, db)
    assert "perfil_financiero" not in ctx_pd


def test_rp5_solo_lectura(db, monkeypatch):
    pa = armar_pa(db)

    def contar_tablas() -> dict[str, int]:
        conteos: dict[str, int] = {}
        for tabla in Base.metadata.sorted_tables:
            conteos[tabla.name] = db.execute(
                select(func.count()).select_from(tabla)
            ).scalar_one()
        return conteos

    antes = contar_tablas()

    commits = {"n": 0}
    orig_commit = db.commit

    def _contar_commit():
        commits["n"] += 1
        return orig_commit()

    monkeypatch.setattr(db, "commit", _contar_commit)
    tarjeta_perfil(db, pa, hoy=HOY_R)
    assert commits["n"] == 0

    resp = _get_perfil_http(db, pa)
    assert resp["mostrar"] is True
    assert commits["n"] == 0

    despues = contar_tablas()
    assert despues == antes


def test_rp6_modal_bienvenida_visto(db):
    pa_visto = armar_pa(db, email="pa_visto_r@argentum.com", modal_visto=True)
    resp = _get_perfil_http(db, pa_visto)
    assert resp["mostrar"] is True
    assert resp["mostrar_modal_bienvenida"] is False


def test_rp7_texto_baja_sin_descripcion():
    esperado = "En febrero de 2027 terminás de pagar una compra y baja a $63.133."
    hoy_ref = date(2026, 11, 28)
    for term in ([""], ["   "]):
        baja = {
            "mes": "2027-02",
            "terminados": term,
            "nuevo": Decimal("63133"),
        }
        assert texto_baja(baja, "ARS", hoy_ref) == esperado

