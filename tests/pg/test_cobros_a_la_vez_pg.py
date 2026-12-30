# -*- coding: utf-8 -*-
"""Pruebas de concurrencia de /cobros en PostgreSQL con hilos y threading.Barrier."""
from __future__ import annotations

import contextlib
from datetime import date
from decimal import Decimal as D
import io
import threading
import uuid

import pytest
from sqlalchemy import select

from app.models.billetera import Billetera, EstadoBilletera
from app.models.cobro_persona import CobroPersona
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    OrigenTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.usuario import AuthProvider, EstadoUsuario, Moneda, RolUsuario, Usuario
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.services import cobros_persona_service, dias_habiles_service
from scripts.seed_categorias import seed_categorias
from tests.personas_cobro import FERIADOS
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 2)
REPETICIONES = 5


@pytest.fixture(scope="module")
def _cat_sueldo_pg(SessionTesting):
    """Seedea categorías una vez en argentum_pruebas_saldo y devuelve (cat_id, sub_id) de Sueldo."""
    s = SessionTesting()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            seed_categorias(s)
        sub = s.query(Subcategoria).filter(Subcategoria.nombre == "Sueldo").first()
        assert sub is not None
        return sub.categoria_id, sub.id
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _feriados_y_hoy(monkeypatch):
    cache_ant = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2029):
        dias_habiles_service._feriados_cache[anio] = [
            f for f in FERIADOS if f.year == anio
        ]
    fijar_hoy(monkeypatch, HOY)
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(cache_ant)


def _nuevo_usuario_con_dos_cobros(
    SessionTesting, cat_sueldo: tuple[uuid.UUID, uuid.UUID], dias: tuple[int, ...] = (5, 12)
) -> uuid.UUID:
    cat_id, sub_id = cat_sueldo
    s = SessionTesting()
    try:
        u = Usuario(
            id=uuid.uuid4(),
            email=f"conc_{uuid.uuid4().hex[:10]}@test.com",
            nombre="Lucía",
            auth_provider=AuthProvider.EMAIL,
            rol=RolUsuario.USUARIO,
            estado=EstadoUsuario.ACTIVO,
            moneda_principal=Moneda.ARS,
        )
        s.add(u)
        s.flush()
        b = Billetera(
            id=uuid.uuid4(),
            usuario_id=u.id,
            nombre="Galicia",
            moneda=Moneda.ARS,
            saldo_actual=D("0"),
            saldo_inicial=D("0"),
            estado=EstadoBilletera.ACTIVA,
        )
        s.add(b)
        s.flush()
        for mes in range(6, 12):
            for dia in dias:
                s.add(
                    Transaccion(
                        id=uuid.uuid4(),
                        usuario_id=u.id,
                        billetera_id=b.id,
                        tipo=TipoTransaccion.INGRESO,
                        monto=D(300000 + dia * 1000),
                        moneda=Moneda.ARS,
                        fecha=date(2026, mes, dia),
                        descripcion="Sueldo",
                        categoria_id=cat_id,
                        subcategoria_id=sub_id,
                        metodo_pago=MetodoPago.TRANSFERENCIA,
                        origen=OrigenTransaccion.MANUAL,
                        estado_verificacion=EstadoVerificacionTransaccion.CONFIRMADA,
                    )
                )
        s.commit()
        return u.id
    finally:
        s.close()


def _correr_a_la_vez(SessionTesting, uid: uuid.UUID, *tareas) -> list[str]:
    barrera = threading.Barrier(len(tareas))
    resultados: list[str] = [""] * len(tareas)

    def _trabajar(idx: int, fn) -> None:
        s = SessionTesting()
        try:
            u = s.get(Usuario, uid)
            assert u is not None
            barrera.wait(timeout=15)
            fn(s, u)
            resultados[idx] = "ok"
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
        h.join(timeout=20)
        assert not h.is_alive()
    return resultados


def _filas_de(SessionTesting, uid: uuid.UUID) -> list[CobroPersona]:
    s = SessionTesting()
    try:
        return (
            s.execute(select(CobroPersona).where(CobroPersona.usuario_id == uid))
            .scalars()
            .all()
        )
    finally:
        s.close()


def _get_cobros(SessionTesting, uid: uuid.UUID):
    s = SessionTesting()
    try:
        u = s.get(Usuario, uid)
        assert u is not None
        return cobros_persona_service.obtener_cobros(s, u, hoy=HOY)
    finally:
        s.close()


def test_guardar_forma_dos_veces_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Guardar la forma dos veces a la vez deja 2 filas, 1 arranca_mes y ningún error."""
    body = CobrosFormaRequest(
        cobros=[
            CobroDichoIn(forma="mes", regla="5", arranca_mes=True),
            CobroDichoIn(forma="mes", regla="12"),
        ],
        mes="cuando_cobro",
    )
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.guardar_forma(s, u, body, hoy=HOY),
            lambda s, u: cobros_persona_service.guardar_forma(s, u, body, hoy=HOY),
        )
        assert res == ["ok", "ok"], res
        filas = _filas_de(SessionTesting, uid)
        assert len(filas) == 2
        assert sum(1 for f in filas if f.arranca_mes) == 1


def test_corregir_aprendido_dos_veces_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Corregir el nombre de un cobro aprendido dos veces a la vez crea 1 fila sin error."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        cid = _get_cobros(SessionTesting, uid).cobros[0].id
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(nombre="X"), hoy=HOY
            ),
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(nombre="X"), hoy=HOY
            ),
        )
        assert res == ["ok", "ok"], res
        assert len(_filas_de(SessionTesting, uid)) == 1


def test_terminar_aprendido_dos_veces_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Terminar un cobro aprendido dos veces a la vez no repite filas ni falla."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        cid = _get_cobros(SessionTesting, uid).cobros[0].id
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(estado="terminado"), hoy=HOY
            ),
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(estado="terminado"), hoy=HOY
            ),
        )
        assert res == ["ok", "ok"], res
        # 1 fila terminada + 1 fila del otro turno aprendido de la misma fuente (2.4)
        assert len(_filas_de(SessionTesting, uid)) == 2
        lista = _get_cobros(SessionTesting, uid)
        assert len(lista.cobros) == 1
        assert len(lista.terminados) == 1


def test_arranca_mes_aprendido_dos_veces_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Marcar arranca_mes sobre un aprendido dos veces a la vez deja 1 fila y 1 arranca."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        cid = _get_cobros(SessionTesting, uid).cobros[0].id
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(arranca_mes=True), hoy=HOY
            ),
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, cid, CobroPatchRequest(arranca_mes=True), hoy=HOY
            ),
        )
        assert res == ["ok", "ok"], res
        filas = _filas_de(SessionTesting, uid)
        assert len(filas) == 1
        assert sum(1 for f in filas if f.arranca_mes) == 1


def test_juntar_aprendidos_dos_veces_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Juntar dos cobros aprendidos dos veces a la vez deja 2 filas, 1 visible y 1 parte."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        ids = [c.id for c in _get_cobros(SessionTesting, uid).cobros]
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.juntar_cobros(s, u, ids, hoy=HOY),
            lambda s, u: cobros_persona_service.juntar_cobros(s, u, ids, hoy=HOY),
        )
        assert res == ["ok", "ok"], res
        assert len(_filas_de(SessionTesting, uid)) == 2
        lista = _get_cobros(SessionTesting, uid)
        assert len(lista.cobros) == 1
        assert len(lista.cobros[0].partes) == 1


def test_arranca_a_y_arranca_b_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Marcar arranca_mes en A y en B a la vez deja un solo arranca_mes, sin error."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        ids = [c.id for c in _get_cobros(SessionTesting, uid).cobros]
        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, ids[0], CobroPatchRequest(arranca_mes=True), hoy=HOY
            ),
            lambda s, u: cobros_persona_service.editar_cobro(
                s, u, ids[1], CobroPatchRequest(arranca_mes=True), hoy=HOY
            ),
        )
        assert res == ["ok", "ok"], res
        filas = _filas_de(SessionTesting, uid)
        assert sum(1 for f in filas if f.arranca_mes) == 1


def test_dos_get_a_la_vez_eligen_el_que_mas_paga_pg(SessionTesting, _cat_sueldo_pg):
    """Dos GET a la vez con mes_modo='cobro' responden bien y dejan una sola fila."""
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        s = SessionTesting()
        try:
            u = s.get(Usuario, uid)
            assert u is not None
            u.mes_modo = "cobro"
            s.commit()
        finally:
            s.close()

        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.obtener_cobros(s, u, hoy=HOY),
            lambda s, u: cobros_persona_service.obtener_cobros(s, u, hoy=HOY),
        )
        assert res == ["ok", "ok"], res
        filas = _filas_de(SessionTesting, uid)
        assert len(filas) == 1
        assert sum(1 for f in filas if f.arranca_mes) == 1


def test_juntar_ab_y_ba_a_la_vez_pg(SessionTesting, _cat_sueldo_pg):
    """Juntar A+B y B+A a la vez no falla y deja un cobro con una parte."""
    body = CobrosFormaRequest(
        cobros=[
            CobroDichoIn(forma="mes", regla="5"),
            CobroDichoIn(forma="mes", regla="12"),
        ]
    )
    for _ in range(REPETICIONES):
        uid = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
        s = SessionTesting()
        try:
            u = s.get(Usuario, uid)
            assert u is not None
            r = cobros_persona_service.guardar_forma(s, u, body, hoy=HOY)
            ids = [c.id for c in r.cobros]
        finally:
            s.close()

        res = _correr_a_la_vez(
            SessionTesting,
            uid,
            lambda s, u: cobros_persona_service.juntar_cobros(s, u, ids, hoy=HOY),
            lambda s, u: cobros_persona_service.juntar_cobros(s, u, ids[::-1], hoy=HOY),
        )
        assert res == ["ok", "ok"], res
        lista = _get_cobros(SessionTesting, uid)
        assert len(lista.cobros) == 1
        assert len(lista.cobros[0].partes) == 1
        assert lista.terminados == []


def test_mismo_patch_dos_veces_seguidas_con_mismo_id_pg(SessionTesting, _cat_sueldo_pg):
    """Repetir el mismo PATCH seguido con el mismo id aprendido no duplica filas."""
    # 1. Cambio solo de nombre: crea 1 fila y al repetir sigue en 1
    uid_nom = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
    cid_nom = _get_cobros(SessionTesting, uid_nom).cobros[0].id
    for _ in range(2):
        s = SessionTesting()
        try:
            u = s.get(Usuario, uid_nom)
            assert u is not None
            cobros_persona_service.editar_cobro(
                s, u, cid_nom, CobroPatchRequest(nombre="X"), hoy=HOY
            )
        finally:
            s.close()
    assert len(_filas_de(SessionTesting, uid_nom)) == 1

    # 2. Cambio de fecha: crea la fila corregida + la del otro turno de la misma fuente (2.4)
    uid_fecha = _nuevo_usuario_con_dos_cobros(SessionTesting, _cat_sueldo_pg)
    cid_fecha = _get_cobros(SessionTesting, uid_fecha).cobros[0].id
    for _ in range(2):
        s = SessionTesting()
        try:
            u = s.get(Usuario, uid_fecha)
            assert u is not None
            cobros_persona_service.editar_cobro(
                s, u, cid_fecha, CobroPatchRequest(forma="mes", regla="20"), hoy=HOY
            )
        finally:
            s.close()
    assert len(_filas_de(SessionTesting, uid_fecha)) == 2
