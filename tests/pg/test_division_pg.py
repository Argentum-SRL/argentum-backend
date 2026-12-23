"""
7.14 D1 — Pruebas sobre PostgreSQL real (PG1-PG3): concurrencia con FOR UPDATE y Numeric real.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import threading
from uuid import UUID, uuid4

from sqlalchemy import select

from app.core.division import ModoReparto
from app.models.division import EventoDivision, GastoDivision
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services.division import desvincular_usuario, errores
from app.services.division.acceso import grupo_para_cambiar, grupo_para_ver
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto, cambiar_gasto, crear_gasto
from app.services.division.grupos import crear_grupo
from app.services.division.lectura import detalle_grupo
from app.services.division.reparto_gasto import PagadorEntrada, ParteEntrada
from tests.pg.conftest import fijar_hoy


def _crear_dueno_y_grupo(SessionTesting) -> tuple[UUID, UUID, dict[str, UUID]]:
    s = SessionTesting()
    try:
        u = Usuario(
            id=uuid4(),
            email=f"divpg_{uuid4().hex[:8]}@argentum.com",
            nombre="Ana",
            password_hash="x",
            rol=RolUsuario.USUARIO,
            is_admin=False,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
            auth_provider=AuthProvider.EMAIL,
            onboarding_completo=True,
        )
        s.add(u)
        s.flush()
        grupo, ana = crear_grupo(
            s,
            u,
            "Viaje PG",
            Moneda.ARS,
            "Ana",
            [("Beto", Decimal("1")), ("Caro", Decimal("1"))],
        )
        s.commit()
        det = detalle_grupo(s, grupo, ana)
        pids = {p["nombre"]: p["id"] for p in det["personas"]}
        return u.id, grupo.id, pids
    finally:
        s.close()


def _limpiar_usuario(SessionTesting, usuario_id: UUID) -> None:
    s = SessionTesting()
    try:
        desvincular_usuario(s, usuario_id)
        u = s.get(Usuario, usuario_id)
        if u is not None:
            s.delete(u)
        s.commit()
    finally:
        s.close()


def test_pg1_dos_ediciones_concurrentes_del_mismo_gasto(SessionTesting, monkeypatch):
    """PG1: dos ediciones simultáneas con versión 1 → una gana (versión 2), la otra da GASTO_CAMBIO."""
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        s = SessionTesting()
        try:
            grupo, yo = grupo_para_cambiar(s, uid, gid)
            gasto = crear_gasto(
                s,
                grupo,
                yo,
                DatosGasto(
                    descripcion="Cena",
                    total=Decimal("10000"),
                    pagadores=(PagadorEntrada(pids["Ana"]),),
                ),
            )
            gasto_id = gasto.id
            s.commit()
        finally:
            s.close()

        barrera = threading.Barrier(2)

        def _editar(total: str) -> str:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, y = grupo_para_cambiar(ses, uid, gid)
                cambiar_gasto(
                    ses,
                    g,
                    y,
                    gasto_id,
                    version=1,
                    datos=DatosGasto(
                        descripcion=f"Cena {total}",
                        total=Decimal(total),
                        pagadores=(PagadorEntrada(pids["Ana"]),),
                    ),
                )
                ses.commit()
                return "ok"
            except ErrorDivision as exc:
                ses.rollback()
                return f"error:{exc.codigo}:{exc.mensaje}"
            finally:
                ses.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_editar, "4000")
            f2 = pool.submit(_editar, "6000")
            resultados = sorted([f1.result(), f2.result()])

        assert resultados == sorted(["ok", f"error:409:{errores.GASTO_CAMBIO}"])

        s = SessionTesting()
        try:
            gasto_final = s.get(GastoDivision, gasto_id)
            assert gasto_final is not None
            assert gasto_final.version == 2
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)


def test_pg2_ocho_altas_concurrentes_turnos_y_eventos_unicos(SessionTesting, monkeypatch):
    """PG2: 8 altas concurrentes en el mismo grupo → turnos 0..7 sin repetir y 8 fechas distintas."""
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        barrera = threading.Barrier(8)

        def _cargar(i: int) -> int:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, y = grupo_para_cambiar(ses, uid, gid)
                gasto = crear_gasto(
                    ses,
                    g,
                    y,
                    DatosGasto(
                        descripcion=f"Gasto {i}",
                        total=Decimal("1000"),
                        pagadores=(PagadorEntrada(pids["Ana"]),),
                    ),
                )
                turno = gasto.turno
                ses.commit()
                return turno
            finally:
                ses.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            turnos = list(pool.map(_cargar, range(8)))

        assert sorted(turnos) == list(range(8))

        s = SessionTesting()
        try:
            fechas = list(
                s.scalars(
                    select(EventoDivision.fecha_creacion).where(
                        EventoDivision.grupo_id == gid,
                        EventoDivision.tipo == "gasto_cargado",
                    )
                ).all()
            )
            assert len(fechas) == 8
            assert len(set(fechas)) == 8
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)


def test_pg3_numeros_ga1_en_postgresql(SessionTesting, monkeypatch):
    """PG3: mismos números exactos de GA1 sobre PostgreSQL real (SUM con Numeric)."""
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        s = SessionTesting()
        try:
            g, y = grupo_para_cambiar(s, uid, gid)
            crear_gasto(
                s,
                g,
                y,
                DatosGasto(
                    descripcion="Cena",
                    total=Decimal("10000"),
                    modo=ModoReparto.IGUALES,
                    pagadores=(PagadorEntrada(pids["Ana"]),),
                ),
            )
            crear_gasto(
                s,
                g,
                y,
                DatosGasto(
                    descripcion="Nafta",
                    total=Decimal("5000"),
                    modo=ModoReparto.IGUALES,
                    pagadores=(PagadorEntrada(pids["Beto"]),),
                ),
            )
            crear_gasto(
                s,
                g,
                y,
                DatosGasto(
                    descripcion="Entrada",
                    total=Decimal("100"),
                    moneda=Moneda.USD,
                    modo=ModoReparto.IGUALES,
                    pagadores=(PagadorEntrada(pids["Caro"]),),
                    partes=(ParteEntrada(pids["Beto"]), ParteEntrada(pids["Caro"])),
                ),
            )
            s.commit()

            gv, yv = grupo_para_ver(s, uid, gid)
            det = detalle_grupo(s, gv, yv)
            assert [m["moneda"] for m in det["monedas"]] == [Moneda.ARS, Moneda.USD]

            ars = det["monedas"][0]
            assert ars["gastado"] == Decimal("15000.00")
            assert {x["nombre"]: x["saldo"] for x in ars["saldos"]} == {
                "Ana": Decimal("5000.00"),
                "Beto": Decimal("0.00"),
                "Caro": Decimal("-5000.00"),
            }
            assert [(p["de"], p["a"], p["monto"]) for p in ars["pases"]] == [
                ("Caro", "Ana", Decimal("5000.00"))
            ]

            usd = det["monedas"][1]
            assert usd["gastado"] == Decimal("100.00")
            assert {x["nombre"]: x["saldo"] for x in usd["saldos"]} == {
                "Ana": Decimal("0.00"),
                "Beto": Decimal("-50.00"),
                "Caro": Decimal("50.00"),
            }
            assert [(p["de"], p["a"], p["monto"]) for p in usd["pases"]] == [
                ("Beto", "Caro", Decimal("50.00"))
            ]
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)
