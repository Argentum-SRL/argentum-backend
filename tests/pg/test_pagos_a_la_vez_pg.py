# -*- coding: utf-8 -*-
"""Pagos de un resumen a la vez en PostgreSQL, con hilos y threading.Barrier: nunca salen dos veces ni se traban."""
from __future__ import annotations

import contextlib
from datetime import date, datetime, timezone
from decimal import Decimal as D
import io
import threading
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import func, select

from app.models.billetera import Billetera, EstadoBilletera
from app.models.categoria import Categoria, TipoCategoria
from app.models.cuota import Cuota
from app.models.grupo_cuotas import GrupoCuotas
from app.models.saldo_arrastrado import EstadoSaldoArrastrado, SaldoArrastradoTarjeta
from app.models.tarjeta_credito import EstadoTarjeta, RedTarjeta, TarjetaCredito
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    debito_automatico_service,
    dias_habiles_service,
    pago_resumen_service,
    transaccion_service,
)
from app.utils.cuotas import monto_efectivo_cuota
from scripts.seed_categorias import seed_categorias
from tests.reloj import fijar_hoy

CERO = D("0.00")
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


def crear_cuenta(s, u: Usuario) -> Billetera:
    b = Billetera(
        id=uuid.uuid4(), usuario_id=u.id, nombre="Banco", moneda=Moneda.ARS,
        saldo_actual=CERO, saldo_inicial=CERO, estado=EstadoBilletera.ACTIVA,
        fecha_creacion=DESDE, fecha_saldo=DESDE.date(),
    )
    s.add(b)
    s.flush()
    return b


def crear_tarjeta(s, u: Usuario, banco: Billetera) -> TarjetaCredito:
    t = TarjetaCredito(
        id=uuid.uuid4(), usuario_id=u.id, billetera_id=banco.id, nombre="Visa",
        red=RedTarjeta.VISA, dia_cierre=20, dia_vencimiento=5, moneda=Moneda.ARS,
        estado=EstadoTarjeta.ACTIVA,
    )
    s.add(t)
    s.flush()
    return t


def saldo_cuenta(s, billetera_id: uuid.UUID) -> D:
    return D(str(s.scalar(select(Billetera.saldo_actual).where(Billetera.id == billetera_id))))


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


def _cant_pagos(s, uid: uuid.UUID, visa_id: uuid.UUID) -> int:
    s.expire_all()
    return int(
        s.scalar(
            select(func.count(Transaccion.id)).where(
                Transaccion.usuario_id == uid,
                Transaccion.tarjeta_id == visa_id,
                Transaccion.pago_resumen_vencimiento.is_not(None),
            )
        )
        or 0
    )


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
        banco = crear_cuenta(s, u)
        visa = crear_tarjeta(s, u, banco)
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


def _estado_pago_comun(SessionTesting, d: dict[str, uuid.UUID]) -> tuple[D, D, int]:
    s = SessionTesting()
    try:
        return (
            saldo_cuenta(s, d["banco_id"]),
            _deuda_tarjeta(s, d["visa_id"]),
            _cant_pagos(s, d["uid"], d["visa_id"]),
        )
    finally:
        s.close()


def test_dos_pagos_totales_a_la_vez_pg(SessionTesting, _categorias_pg):
    """Dos pagos por el total a la vez: uno sale y el otro da 400 ya saldado; cuenta en -12.000."""
    cat_comida_id = _categorias_pg["comida"]
    esperado_res = sorted(["ok", "HTTP:400:Este resumen ya está completamente saldado."])

    for _ in range(REPETICIONES):
        d = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
        res = _correr_a_la_vez(
            SessionTesting,
            lambda s: pago_resumen_service.pagar_resumen_tarjeta(
                s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE, commit=True
            ),
            lambda s: pago_resumen_service.pagar_resumen_tarjeta(
                s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE, commit=True
            ),
        )
        assert sorted(res) == esperado_res, res
        assert _estado_pago_comun(SessionTesting, d) == (D("-12000.00"), CERO, 1)


def test_dos_pagos_parciales_a_la_vez_pg(SessionTesting, _categorias_pg):
    """Dos pagos de $1.000 a la vez: salen los dos, cuenta en -2.000 y deuda en 10.000."""
    cat_comida_id = _categorias_pg["comida"]

    ref = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
    res_ref = _correr_uno_detras_del_otro(
        SessionTesting,
        lambda s: pago_resumen_service.pagar_resumen_tarjeta(
            s, ref["uid"], ref["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE,
            monto=D("1000.00"), commit=True,
        ),
        lambda s: pago_resumen_service.pagar_resumen_tarjeta(
            s, ref["uid"], ref["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE,
            monto=D("1000.00"), commit=True,
        ),
    )
    assert res_ref == ["ok", "ok"], res_ref
    esperado = _estado_pago_comun(SessionTesting, ref)
    assert esperado == (D("-2000.00"), D("10000.00"), 2)

    for _ in range(REPETICIONES):
        d = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
        res = _correr_a_la_vez(
            SessionTesting,
            lambda s: pago_resumen_service.pagar_resumen_tarjeta(
                s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE,
                monto=D("1000.00"), commit=True,
            ),
            lambda s: pago_resumen_service.pagar_resumen_tarjeta(
                s, d["uid"], d["visa_id"], fecha_pago=VENCE, fecha_resumen=VENCE,
                monto=D("1000.00"), commit=True,
            ),
        )
        assert res == ["ok", "ok"], res
        assert _estado_pago_comun(SessionTesting, d) == esperado


def test_debito_automatico_y_compra_nueva_a_la_vez_pg(SessionTesting, _categorias_pg):
    """El débito automático paga mientras se carga otra compra de la misma tarjeta: no se traban."""
    cat_comida_id = _categorias_pg["comida"]

    def _comprar(s, d: dict[str, uuid.UUID]) -> None:
        transaccion_service.crear_transaccion(
            s,
            d["uid"],
            TransaccionCreate(
                tipo=TipoTransaccion.EGRESO,
                monto=D("700.00"),
                moneda=Moneda.ARS,
                fecha=HOY,
                descripcion="Kiosco",
                categoria_id=cat_comida_id,
                metodo_pago=MetodoPago.CREDITO,
                billetera_id=d["banco_id"],
                tarjeta_id=d["visa_id"],
            ),
            commit=True,
        )

    def _debitar(s) -> None:
        debito_automatico_service.procesar_debitos_automaticos(s, HOY)

    for _ in range(REPETICIONES):
        d = _crear_usuario_con_compra_comun(SessionTesting, cat_comida_id)
        s = SessionTesting()
        visa = s.get(TarjetaCredito, d["visa_id"])
        visa.debito_automatico = True
        visa.debito_automatico_dolares = "no"
        visa.debito_automatico_ultimo = date(2026, 12, 1)
        s.commit()
        s.close()
        res = _correr_a_la_vez(SessionTesting, lambda s: _comprar(s, d), _debitar)
        assert res == ["ok", "ok"], res
        # La compra nueva es del resumen siguiente: queda debiendo 700.
        assert _estado_pago_comun(SessionTesting, d) == (D("-12000.00"), D("700.00"), 1)
