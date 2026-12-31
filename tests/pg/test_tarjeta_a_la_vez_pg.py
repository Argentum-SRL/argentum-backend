# -*- coding: utf-8 -*-
"""Pruebas de concurrencia por tarjeta en PostgreSQL con hilos y threading.Barrier."""
from __future__ import annotations

import contextlib
from datetime import date, datetime, timezone
from decimal import Decimal as D
import io
import threading
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.division import ParticipanteDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.schemas.transaccion import TransaccionCreate, TransaccionUpdate
from app.services import dias_habiles_service, pago_resumen_service, transaccion_service
from app.services.division.acceso import PERMISO_CARGAR, grupo_para_cambiar
from app.services.division.acciones import accion_editar_gasto
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.gastos import DatosGasto, crear_gasto
from app.services.division.grupos import crear_grupo
from app.services.division.lectura import detalle_grupo
from app.services.division.reparto_gasto import PagadorEntrada
from app.utils.cuotas import monto_efectivo_cuota
from scripts.seed_categorias import seed_categorias
from tests.division.ayuda_anotar import (
    CERO,
    crear_cuenta,
    crear_tarjeta,
    gasto_total,
    saldo_cuenta,
)
from tests.reloj import fijar_hoy

COMPRA = date(2026, 11, 10)  # La Visa cierra el 20 y vence el 5.
VENCE = date(2026, 12, 7)  # El 5 es sábado.
HOY = date(2026, 12, 7)
DESDE = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
REPETICIONES = 5


@pytest.fixture(scope="module")
def _categorias_pg(SessionTesting) -> dict[str, uuid.UUID]:
    """Seedea el catálogo en argentum_pruebas_saldo y devuelve ids de categorías usadas."""
    s = SessionTesting()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            seed_categorias(s)
        comida = s.scalar(
            select(Categoria).where(
                Categoria.nombre == "Gastronomía",
                Categoria.tipo == TipoCategoria.EGRESO,
            )
        )
        transporte = s.scalar(
            select(Categoria).where(
                Categoria.nombre == "Transporte",
                Categoria.tipo == TipoCategoria.EGRESO,
            )
        )
        assert comida is not None and transporte is not None
        return {"comida": comida.id, "transporte": transporte.id}
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _feriados_y_hoy(monkeypatch):
    cache_ant = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2025, 2029):
        dias_habiles_service._feriados_cache[anio] = []
    monkeypatch.setattr(dias_habiles_service, "_obtener_feriados_db_sync", lambda _anio: [])
    fijar_hoy(monkeypatch, HOY)
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_ant)


def _correr_a_la_vez(SessionTesting, *tareas) -> list[str]:
    barrera = threading.Barrier(len(tareas))
    resultados: list[str] = [""] * len(tareas)

    def _trabajar(idx: int, fn) -> None:
        s = SessionTesting()
        try:
            barrera.wait(timeout=15)
            fn(s)
            resultados[idx] = "ok"
        except HTTPException as exc:
            s.rollback()
            resultados[idx] = f"HTTP:{exc.status_code}:{exc.detail}"
        except Exception as exc:
            s.rollback()
            resultados[idx] = f"{type(exc).__name__}:{exc}"
        finally:
            s.close()

    hilos = [
        threading.Thread(target=_trabajar, args=(i, fn))
        for i, fn in enumerate(tareas)
    ]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=30)
        assert not h.is_alive()
    return resultados


def _correr_uno_detras_del_otro(SessionTesting, *tareas) -> list[str]:
    resultados: list[str] = []
    for fn in tareas:
        s = SessionTesting()
        try:
            fn(s)
            resultados.append("ok")
        except HTTPException as exc:
            s.rollback()
            resultados.append(f"HTTP:{exc.status_code}:{exc.detail}")
        finally:
            s.close()
    return resultados


def _deuda_tarjeta(s, visa_id: uuid.UUID) -> D:
    s.expire_all()
    cuotas = s.scalars(
        select(Cuota)
        .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
        .where(
            GrupoCuotas.tarjeta_id == visa_id,
            GrupoCuotas.moneda == Moneda.ARS,
            Cuota.pagada.is_(False),
        )
    ).all()
    saldos = s.scalars(
        select(SaldoArrastradoTarjeta).where(
            SaldoArrastradoTarjeta.tarjeta_id == visa_id,
            SaldoArrastradoTarjeta.moneda == Moneda.ARS,
            SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
        )
    ).all()
    total = sum((D(str(monto_efectivo_cuota(c))) for c in cuotas), CERO) + sum(
        (D(str(s_arr.monto_restante)) for s_arr in saldos), CERO
    )
    return total.quantize(D("0.01"))


def _crear_usuario_con_compra_comun(
    SessionTesting, cat_comida_id: uuid.UUID, monto: str = "12000.00"
) -> dict[str, uuid.UUID]:
    s = SessionTesting()
    try:
        u = Usuario(
            id=uuid.uuid4(),
            email=f"tarj_{uuid.uuid4().hex[:10]}@test.com",
            nombre="Ana",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
        )
        s.add(u)
        s.flush()
        banco = crear_cuenta(s, u, "Banco", moneda=Moneda.ARS, saldo=CERO, fecha_creacion=DESDE)
        banco.fecha_saldo = DESDE.date()
        visa = crear_tarjeta(s, u, banco, "Visa", dia_cierre=20, dia_vencimiento=5)
        s.flush()
        compra = transaccion_service.crear_transaccion(
            s,
            u.id,
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO,
                monto=D(monto),
                moneda=Moneda.ARS,
                fecha=COMPRA,
                descripcion="Súper",
                categoria_id=cat_comida_id,
                metodo_pago=MetodoPago.CREDITO,
                billetera_id=banco.id,
                tarjeta_id=visa.id,
            ),
            commit=False,
        )
        s.commit()
        return {
            "uid": u.id,
            "banco_id": banco.id,
            "visa_id": visa.id,
            "compra_id": compra.id,
        }
    finally:
        s.close()


def _crear_escenario_grupo(SessionTesting) -> dict[str, uuid.UUID]:
    """Grupo Viaje (Ana dueña con Visa, Beto con cuenta y Caro) con gasto de $9.000 de Ana."""
    s = SessionTesting()
    try:
        ana = Usuario(
            id=uuid.uuid4(),
            email=f"tdiv_ana_{uuid.uuid4().hex[:10]}@test.com",
            nombre="Ana",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
        )
        beto = Usuario(
            id=uuid.uuid4(),
            email=f"tdiv_beto_{uuid.uuid4().hex[:10]}@test.com",
            nombre="Beto",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
        )
        s.add_all([ana, beto])
        s.flush()
        banco_ana = crear_cuenta(s, ana, "Banco Ana", moneda=Moneda.ARS, saldo=CERO, fecha_creacion=DESDE)
        banco_ana.fecha_saldo = DESDE.date()
        visa_ana = crear_tarjeta(s, ana, banco_ana, "Visa Ana", dia_cierre=20, dia_vencimiento=5)
        banco_beto = crear_cuenta(s, beto, "Banco Beto", moneda=Moneda.ARS, saldo=CERO, fecha_creacion=DESDE)
        banco_beto.fecha_saldo = DESDE.date()
        grupo, ana_p = crear_grupo(
            s,
            ana,
            "Viaje PG",
            Moneda.ARS,
            "Ana",
            [("Beto", D("1")), ("Caro", D("1"))],
        )
        det = detalle_grupo(s, grupo, ana_p)
        pids = {p["nombre"]: p["id"] for p in det["personas"]}
        beto_p = s.get(ParticipanteDivision, pids["Beto"])
        assert beto_p is not None
        beto_p.usuario_id = beto.id
        s.flush()
        gasto = crear_gasto(
            s,
            grupo,
            ana_p,
            DatosGasto(
                descripcion="Súper",
                total=D("9000.00"),
                moneda=Moneda.ARS,
                fecha=COMPRA,
                categoria="Gastronomía",
                pagadores=(PagadorEntrada(pids["Ana"]),),
            ),
        )
        sincronizar_gasto(
            s,
            grupo,
            gasto,
            mi_pago={"tarjeta_id": str(visa_ana.id), "cuotas": 1},
            usuario_pago_id=ana.id,
            hoy=HOY,
        )
        s.commit()
        return {
            "ana_id": ana.id,
            "beto_id": beto.id,
            "banco_ana_id": banco_ana.id,
            "visa_ana_id": visa_ana.id,
            "grupo_id": grupo.id,
            "gasto_id": gasto.id,
            "pid_ana": pids["Ana"],
        }
    finally:
        s.close()


def _estado_compra_comun(
    SessionTesting, d: dict[str, uuid.UUID]
) -> tuple[D, D, D, str | None, uuid.UUID | None]:
    s = SessionTesting()
    try:
        tx = s.get(Transaccion, d["compra_id"])
        return (
            gasto_total(s, d["uid"], hoy=HOY),
            saldo_cuenta(s, d["banco_id"]),
            _deuda_tarjeta(s, d["visa_id"]),
            tx.descripcion if tx is not None else None,
            tx.categoria_id if tx is not None else None,
        )
    finally:
        s.close()


def _estado_ana_grupo(SessionTesting, d: dict[str, uuid.UUID]) -> tuple[D, D, D]:
    s = SessionTesting()
    try:
        return (
            gasto_total(s, d["ana_id"], hoy=HOY),
            saldo_cuenta(s, d["banco_ana_id"]),
            _deuda_tarjeta(s, d["visa_ana_id"]),
        )
    finally:
        s.close()


def test_grupo_corregir_y_pagar_a_la_vez_pg(SessionTesting, _categorias_pg):
    """Beto corrige el gasto de $9.000 a $9.600 mientras Ana paga: igual a uno de los dos órdenes."""
    def _beto_corrige(s, d: dict[str, uuid.UUID]) -> None:
        g, yo = grupo_para_cambiar(s, d["beto_id"], d["grupo_id"], permiso=PERMISO_CARGAR)
        accion_editar_gasto(
            s,
            g,
            yo,
            d["gasto_id"],
            version=1,
            datos=DatosGasto(
                descripcion="Súper",
                total=D("9600.00"),
                moneda=Moneda.ARS,
                fecha=COMPRA,
                categoria="Gastronomía",
                pagadores=(PagadorEntrada(d["pid_ana"]),),
            ),
        )
        s.commit()

    def _ana_paga(s, d: dict[str, uuid.UUID]) -> None:
        pago_resumen_service.pagar_resumen_tarjeta(
            s, d["ana_id"], d["visa_ana_id"], fecha_pago=VENCE, fecha_resumen=VENCE, commit=True
        )

    ref_ed_pag = _crear_escenario_grupo(SessionTesting)
    assert _correr_uno_detras_del_otro(
        SessionTesting,
        lambda s: _beto_corrige(s, ref_ed_pag),
        lambda s: _ana_paga(s, ref_ed_pag),
    ) == ["ok", "ok"]
    est_ed_pag = _estado_ana_grupo(SessionTesting, ref_ed_pag)

    ref_pag_ed = _crear_escenario_grupo(SessionTesting)
    assert _correr_uno_detras_del_otro(
        SessionTesting,
        lambda s: _ana_paga(s, ref_pag_ed),
        lambda s: _beto_corrige(s, ref_pag_ed),
    ) == ["ok", "ok"]
    est_pag_ed = _estado_ana_grupo(SessionTesting, ref_pag_ed)

    assert est_ed_pag != est_pag_ed

    for _ in range(REPETICIONES):
        d = _crear_escenario_grupo(SessionTesting)
        res = _correr_a_la_vez(
            SessionTesting,
            lambda s: _beto_corrige(s, d),
            lambda s: _ana_paga(s, d),
        )
        assert res == ["ok", "ok"], res
        assert _estado_ana_grupo(SessionTesting, d) in {est_ed_pag, est_pag_ed}


def test_compra_comun_corregir_y_pagar_a_la_vez_pg(SessionTesting, _categorias_pg):
    """Corregir una compra común con actualizar_transaccion mientras se paga: igual a un orden."""
    cat_comida_id = _categorias_pg["comida"]
    cat_transporte_id = _categorias_pg["transporte"]

    def _corregir(s, d: dict[str, uuid.UUID]) -> None:
        transaccion_service.actualizar_transaccion(
            s,
            d["uid"],
            d["compra_id"],
            TransaccionUpdate(
                descripcion="Súper corregido",
                categoria_id=cat_transporte_id,
                subcategoria_id=None,
            ),
            commit=True,
        )

    def _pagar(s, d: dict[str, uuid.UUID]) -> None:
        pago_resumen_service.pagar_resumen_tarjeta(
            s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE, commit=True
        )

    ref_1 = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
    assert _correr_uno_detras_del_otro(
        SessionTesting, lambda s: _corregir(s, ref_1), lambda s: _pagar(s, ref_1)
    ) == ["ok", "ok"]
    est_1 = _estado_compra_comun(SessionTesting, ref_1)

    ref_2 = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
    assert _correr_uno_detras_del_otro(
        SessionTesting, lambda s: _pagar(s, ref_2), lambda s: _corregir(s, ref_2)
    ) == ["ok", "ok"]
    est_2 = _estado_compra_comun(SessionTesting, ref_2)

    for _ in range(REPETICIONES):
        d = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
        res = _correr_a_la_vez(
            SessionTesting, lambda s: _corregir(s, d), lambda s: _pagar(s, d)
        )
        assert res == ["ok", "ok"], res
        assert _estado_compra_comun(SessionTesting, d) in {est_1, est_2}


def test_compra_comun_eliminar_y_pagar_a_la_vez_pg(SessionTesting, _categorias_pg):
    """Eliminar una compra común con eliminar_transaccion mientras se paga: igual a uno de los dos órdenes."""
    cat_comida_id = _categorias_pg["comida"]

    def _eliminar(s, d: dict[str, uuid.UUID]) -> None:
        transaccion_service.eliminar_transaccion(s, d["uid"], d["compra_id"], commit=True)

    def _pagar(s, d: dict[str, uuid.UUID]) -> None:
        pago_resumen_service.pagar_resumen_tarjeta(
            s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE, commit=True
        )

    ref_elim_pag = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
    res_elim_pag = _correr_uno_detras_del_otro(
        SessionTesting,
        lambda s: _eliminar(s, ref_elim_pag),
        lambda s: _pagar(s, ref_elim_pag),
    )
    esp_elim_pag = (tuple(res_elim_pag), _estado_compra_comun(SessionTesting, ref_elim_pag))

    ref_pag_elim = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
    res_pag_elim = _correr_uno_detras_del_otro(
        SessionTesting,
        lambda s: _pagar(s, ref_pag_elim),
        lambda s: _eliminar(s, ref_pag_elim),
    )
    esp_pag_elim = (
        (res_pag_elim[1], res_pag_elim[0]),
        _estado_compra_comun(SessionTesting, ref_pag_elim),
    )

    assert esp_elim_pag != esp_pag_elim

    for _ in range(REPETICIONES):
        d = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
        res = _correr_a_la_vez(
            SessionTesting, lambda s: _eliminar(s, d), lambda s: _pagar(s, d)
        )
        assert (tuple(res), _estado_compra_comun(SessionTesting, d)) in {
            esp_elim_pag,
            esp_pag_elim,
        }, res
