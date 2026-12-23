"""
7.14 D1 y D2 — Pruebas sobre PostgreSQL real (PG1-PG7): concurrencia con FOR UPDATE y Numeric real.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import threading
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.core.division import ModoReparto
from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.categoria import Categoria, TipoCategoria
from app.models.deuda import Deuda
from app.models.division import AnotacionDivision, EventoDivision, GastoDivision
from app.models.transaccion import Transaccion
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.services import usuario_service
from app.services.definiciones_service import condicion_gasto, condicion_ingreso
from app.services.deudas import resumen_deudas
from app.services.division import desvincular_usuario, errores
from app.services.division.acceso import grupo_para_cambiar, grupo_para_ver
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.anotar_pases import sincronizar_pase
from app.services.division.borrar import borrar_grupo
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto, cambiar_gasto, crear_gasto
from app.services.division.grupos import crear_grupo
from app.services.division.lectura import detalle_grupo
from app.services.division.pases_hechos import crear_pase
from app.services.division.reintegros import cargar_reintegro, quitar_reintegro
from app.services.division.reparto_gasto import PagadorEntrada, ParteEntrada
from tests.pg.conftest import crear_categoria, fijar_hoy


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
        u = s.get(Usuario, usuario_id)
        if u is not None:
            usuario_service.eliminar_usuario(s, u, commit=True)
        else:
            desvincular_usuario(s, usuario_id)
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


def _crear_banco_pg(SessionTesting, uid: UUID) -> UUID:
    """La cuenta de Ana y la categoría Otros del catálogo, donde va un gasto sin categoría."""
    s = SessionTesting()
    try:
        otros = select(Categoria.id).where(
            Categoria.nombre == "Otros", Categoria.tipo == TipoCategoria.EGRESO
        )
        if s.scalars(otros).first() is None:
            crear_categoria(s, "Otros")
        b = Billetera(
            id=uuid4(),
            usuario_id=uid,
            nombre="Banco PG",
            moneda=Moneda.ARS,
            saldo_inicial=Decimal("0.00"),
            saldo_actual=Decimal("0.00"),
            tipo_cuenta=TipoCuenta.DIA_A_DIA,
            estado=EstadoBilletera.ACTIVA,
            fecha_saldo=date(2026, 12, 1),
        )
        s.add(b)
        s.commit()
        return b.id
    finally:
        s.close()


def test_pg4_an1_an2_y_ap1_en_postgresql(SessionTesting, monkeypatch):
    """PG4: AN1, AN2 y AP1 sobre PostgreSQL real (Numeric, RLS, índices parciales y deudas)."""
    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        banco_id = _crear_banco_pg(SessionTesting, uid)
        s = SessionTesting()
        try:
            # AN1: Cena 10000 paga Ana desde Banco
            g, y = grupo_para_cambiar(s, uid, gid)
            g1 = crear_gasto(
                s,
                g,
                y,
                DatosGasto(
                    descripcion="Cena",
                    total=Decimal("10000"),
                    pagadores=(PagadorEntrada(pids["Ana"]),),
                ),
            )
            sincronizar_gasto(
                s, g, g1, mi_pago={"cuenta_id": str(banco_id)}, usuario_pago_id=uid, hoy=hoy
            )
            s.commit()

            b = s.get(Billetera, banco_id)
            assert Decimal(str(b.saldo_actual)) == Decimal("-10000.00")
            gasto_1 = Decimal(
                str(
                    s.scalar(
                        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
                            condicion_gasto(uid, moneda=Moneda.ARS, hoy=hoy)
                        )
                    )
                )
            )
            assert gasto_1 == Decimal("3333.34")
            res1 = resumen_deudas(s, uid, hoy=hoy)
            assert len(res1.te_deben) == 1 and res1.te_deben[0].saldo == Decimal("6666.66")

            # AN2: Nafta 5000 paga Beto
            g, y = grupo_para_cambiar(s, uid, gid)
            g2 = crear_gasto(
                s,
                g,
                y,
                DatosGasto(
                    descripcion="Nafta",
                    total=Decimal("5000"),
                    pagadores=(PagadorEntrada(pids["Beto"]),),
                ),
            )
            sincronizar_gasto(s, g, g2, usuario_pago_id=uid, hoy=hoy)
            s.commit()

            s.expire_all()
            assert Decimal(str(s.get(Billetera, banco_id).saldo_actual)) == Decimal("-10000.00")
            gasto_2 = Decimal(
                str(
                    s.scalar(
                        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
                            condicion_gasto(uid, moneda=Moneda.ARS, hoy=hoy)
                        )
                    )
                )
            )
            assert gasto_2 == Decimal("5000.00")
            res2 = resumen_deudas(s, uid, hoy=hoy)
            assert len(res2.te_deben) == 1 and res2.te_deben[0].saldo == Decimal("5000.00")

            # AP1: Caro le pasa 5000 a Ana a Banco
            g, y = grupo_para_cambiar(s, uid, gid)
            p1 = crear_pase(s, g, y, pids["Caro"], pids["Ana"], Decimal("5000"), Moneda.ARS, hoy)
            sincronizar_pase(s, g, p1, cuenta_id=banco_id, usuario_pago_id=uid, hoy=hoy)
            s.commit()

            s.expire_all()
            assert Decimal(str(s.get(Billetera, banco_id).saldo_actual)) == Decimal("-5000.00")
            gasto_3 = Decimal(
                str(
                    s.scalar(
                        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
                            condicion_gasto(uid, moneda=Moneda.ARS, hoy=hoy)
                        )
                    )
                )
            )
            ing_3 = Decimal(
                str(
                    s.scalar(
                        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
                            condicion_ingreso(uid, moneda=Moneda.ARS, hoy=hoy)
                        )
                    )
                )
            )
            assert gasto_3 == Decimal("5000.00") and ing_3 == Decimal("0.00")
            res3 = resumen_deudas(s, uid, hoy=hoy)
            assert res3.te_deben == [] and res3.debes == []
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)


def test_pg5_cuatro_altas_concurrentes_saldo_y_deuda_unica(SessionTesting, monkeypatch):
    """PG5: 4 altas concurrentes sobre la misma cuenta dejan saldo exacto y una sola deuda de grupo."""
    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        banco_id = _crear_banco_pg(SessionTesting, uid)
        barrera = threading.Barrier(4)

        def _cargar(i: int) -> None:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, y = grupo_para_cambiar(ses, uid, gid)
                gasto = crear_gasto(
                    ses,
                    g,
                    y,
                    DatosGasto(
                        descripcion=f"Concurrente {i}",
                        total=Decimal("3000"),
                        pagadores=(PagadorEntrada(pids["Ana"]),),
                    ),
                )
                sincronizar_gasto(
                    ses, g, gasto, mi_pago={"cuenta_id": str(banco_id)}, usuario_pago_id=uid, hoy=hoy
                )
                ses.commit()
            finally:
                ses.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_cargar, range(4)))

        s = SessionTesting()
        try:
            b = s.get(Billetera, banco_id)
            assert Decimal(str(b.saldo_actual)) == Decimal("-12000.00")
            deudas = s.scalars(
                select(Deuda).where(Deuda.usuario_id == uid, Deuda.grupo_division_id == gid)
            ).all()
            assert len(deudas) == 1
            res = resumen_deudas(s, uid, hoy=hoy)
            assert len(res.te_deben) == 1 and res.te_deben[0].saldo == Decimal("8000.00")
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)


def _numeros_pg(s, uid: UUID, banco_id: UUID, hoy: date) -> tuple[Decimal, Decimal, Decimal]:
    """(saldo del banco, gasto, Te deben) en pesos."""
    s.expire_all()
    gasto = s.scalar(
        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
            condicion_gasto(uid, moneda=Moneda.ARS, hoy=hoy)
        )
    )
    te_deben = sum((d.saldo for d in resumen_deudas(s, uid, hoy=hoy).te_deben), Decimal("0"))
    return Decimal(str(s.get(Billetera, banco_id).saldo_actual)), Decimal(str(gasto)), te_deben


def test_pg6_reintegro_repartido_y_borrar_dejando_en_postgresql(SessionTesting, monkeypatch):
    """PG6: RE2 y borrar el grupo dejando lo anotado (BG2) sobre PostgreSQL real."""
    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        banco_id = _crear_banco_pg(SessionTesting, uid)
        s = SessionTesting()
        try:
            g, y = grupo_para_cambiar(s, uid, gid)
            cena = crear_gasto(s, g, y, DatosGasto(
                descripcion="Cena", total=Decimal("10000"),
                pagadores=(PagadorEntrada(pids["Ana"]),),
            ))
            sincronizar_gasto(
                s, g, cena, mi_pago={"cuenta_id": str(banco_id)}, usuario_pago_id=uid, hoy=hoy
            )
            cargar_reintegro(s, g, y, cena.id, 1, Decimal("3000"), repartido=True, fecha=hoy)
            s.commit()
            re2 = (Decimal("-7000.00"), Decimal("2333.34"), Decimal("4666.66"))
            assert _numeros_pg(s, uid, banco_id, hoy) == re2
            ars = detalle_grupo(s, g, y)["monedas"][0]
            assert ars["gastado"] == Decimal("7000.00")

            g, y = grupo_para_cambiar(s, uid, gid)
            quitar_reintegro(s, g, y, cena.id, 2)
            nafta = crear_gasto(s, g, y, DatosGasto(
                descripcion="Nafta", total=Decimal("5000"),
                pagadores=(PagadorEntrada(pids["Beto"]),),
            ))
            sincronizar_gasto(s, g, nafta, usuario_pago_id=uid, hoy=hoy)
            s.commit()
            an2 = (Decimal("-10000.00"), Decimal("5000.00"), Decimal("5000.00"))
            assert _numeros_pg(s, uid, banco_id, hoy) == an2

            g, y = grupo_para_cambiar(s, uid, gid)
            borrar_grupo(s, g, y, 1)
            s.commit()
            assert _numeros_pg(s, uid, banco_id, hoy) == an2
            deuda = resumen_deudas(s, uid, hoy=hoy).te_deben[0]
            assert (deuda.nombre, deuda.grupo_id) == ("Grupo Viaje PG", None)
            with pytest.raises(ErrorDivision) as exc:
                grupo_para_ver(s, uid, gid)
            assert (exc.value.codigo, exc.value.mensaje) == (404, errores.NO_EXISTE_GRUPO)
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)


@pytest.mark.parametrize("vuelta", range(4))
def test_pg7_borrar_y_cargar_un_gasto_a_la_vez(SessionTesting, monkeypatch, vuelta):
    """PG7: el gasto entra antes de borrar (y queda guardado) o da 404 y no se anota nada."""
    hoy = date(2026, 12, 22)
    fijar_hoy(monkeypatch, hoy)
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    try:
        banco_id = _crear_banco_pg(SessionTesting, uid)
        barrera = threading.Barrier(2)

        def _cargar() -> str:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, y = grupo_para_cambiar(ses, uid, gid)
                gasto = crear_gasto(ses, g, y, DatosGasto(
                    descripcion="A la vez", total=Decimal("3000"),
                    pagadores=(PagadorEntrada(pids["Ana"]),),
                ))
                sincronizar_gasto(
                    ses, g, gasto, mi_pago={"cuenta_id": str(banco_id)}, usuario_pago_id=uid, hoy=hoy
                )
                ses.commit()
                return "cargado"
            except ErrorDivision as exc:
                ses.rollback()
                return f"{exc.codigo}:{exc.mensaje}"
            finally:
                ses.close()

        def _borrar() -> str:
            ses = SessionTesting()
            try:
                barrera.wait(timeout=5)
                g, y = grupo_para_cambiar(ses, uid, gid, archivado_ok=True)
                borrar_grupo(ses, g, y, 1)
                ses.commit()
                return "borrado"
            finally:
                ses.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            carga, borrado = pool.submit(_cargar), pool.submit(_borrar)
            assert borrado.result() == "borrado"
            assert carga.result() in ("cargado", f"404:{errores.NO_EXISTE_GRUPO}")

        s = SessionTesting()
        try:
            cero = Decimal("0.00")
            if carga.result() == "cargado":
                # Son tres: 1000 míos y 2000 que me deben.
                quedo = (Decimal("-3000.00"), Decimal("1000.00"), Decimal("2000.00"))
                assert _numeros_pg(s, uid, banco_id, hoy) == quedo
                assert s.scalars(select(Deuda.grupo_division_id).where(Deuda.usuario_id == uid)).all() == [None]
            else:
                assert _numeros_pg(s, uid, banco_id, hoy) == (cero, cero, cero)
                for modelo in (Transaccion, Deuda, AnotacionDivision):
                    assert s.scalar(
                        select(func.count(modelo.id)).where(modelo.usuario_id == uid)
                    ) == 0
        finally:
            s.close()
    finally:
        _limpiar_usuario(SessionTesting, uid)
