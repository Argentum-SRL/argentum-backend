"""
7.14 D3 — Invitados sin cuenta sobre PostgreSQL real (PG8-PG10): dos pedidos a la vez.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import threading
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.models.billetera import Billetera, TipoCuenta
from app.models.deuda import Deuda, MovimientoDeuda
from app.models.division import (
    AnotacionDivision,
    ClaveInvitadoDivision,
    GastoDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.models.transaccion import Transaccion
from app.models.usuario import AuthProvider, Moneda, Usuario
from app.services import turnstile_service, usuario_service
from app.services.division import acciones, errores
from app.services.division.acceso import PERMISO_CARGAR, grupo_para_cambiar
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto, crear_gasto
from app.services.division.invitaciones import crear_link
from app.services.division.invitado_acceso import nombre_cookie_grupo, sesion_para_cambiar
from app.services.division.invitado_claves import buscar_respuesta_guardada, guardar_respuesta_clave
from app.services.division.invitado_entrar import entrar_invitado
from app.services.division.reparto_gasto import PagadorEntrada
from app.services.division.salir import liberar_persona
from tests.pg.conftest import fijar_hoy
from tests.pg.test_division_pg import _crear_dueno_y_grupo, _limpiar_usuario


@pytest.fixture
def grupo_pg(SessionTesting, monkeypatch):
    """Grupo con Ana (dueña), Beto y Caro sin cuenta, y un link de cargar vigente."""
    fijar_hoy(monkeypatch, date(2026, 12, 22))
    monkeypatch.setattr(turnstile_service, "verificar_turnstile_token", lambda *_a, **_kw: True)
    uid, gid, pids = _crear_dueno_y_grupo(SessionTesting)
    s = SessionTesting()
    try:
        grupo, yo = grupo_para_cambiar(s, uid, gid)
        token = crear_link(s, grupo, yo, "carga", 30)["url"].split("#")[1]
        s.commit()
    finally:
        s.close()
    yield SimpleNamespace(uid=uid, gid=gid, pids=pids, token=token)
    _limpiar_usuario(SessionTesting, uid)


def _entrar(ses, g, pid: UUID) -> str:
    """Entra como invitado y devuelve el token de la cookie."""
    *_resto, token = entrar_invitado(
        ses, g.token, "x", None, cookie_de_grupo=lambda _gid: None, participante_id=pid
    )
    ses.commit()
    return token


def _pedido(g, token: str) -> SimpleNamespace:
    return SimpleNamespace(cookies={nombre_cookie_grupo(g.gid): token})


def _a_la_vez(SessionTesting, *tareas) -> list[str]:
    """Corre las tareas arrancando todas juntas; cada una con su propia sesión de base."""
    barrera = threading.Barrier(len(tareas))

    def _una(tarea) -> str:
        ses = SessionTesting()
        try:
            barrera.wait(timeout=5)
            return tarea(ses)
        except ErrorDivision as exc:
            ses.rollback()
            return f"{exc.codigo}:{exc.mensaje}"
        finally:
            ses.close()

    with ThreadPoolExecutor(max_workers=len(tareas)) as pool:
        return list(pool.map(_una, tareas))


def _contar(SessionTesting, columna, *cond) -> int:
    s = SessionTesting()
    try:
        return int(s.scalar(select(func.count(columna)).where(*cond)) or 0)
    finally:
        s.close()


@pytest.mark.parametrize("vuelta", range(3))
def test_pg8_dos_telefonos_eligen_el_mismo_nombre(SessionTesting, grupo_pg, vuelta):
    """PG8: entra uno solo; al otro le da NOMBRE_EN_USO y queda una sola sesión."""
    g = grupo_pg

    def _tarea(ses) -> str:
        assert _entrar(ses, g, g.pids["Caro"])
        return "ok"

    res = _a_la_vez(SessionTesting, _tarea, _tarea)
    assert sorted(res) == sorted(["ok", f"409:{errores.NOMBRE_EN_USO}"])
    assert _contar(
        SessionTesting, SesionInvitadoDivision.id, SesionInvitadoDivision.grupo_id == g.gid
    ) == 1


@pytest.mark.parametrize("vuelta", range(3))
def test_pg9_la_misma_clave_dos_veces_a_la_vez(SessionTesting, grupo_pg, vuelta):
    """PG9: doble toque con la misma clave: un solo gasto y las dos respuestas iguales."""
    g = grupo_pg
    s = SessionTesting()
    try:
        cookie = _entrar(s, g, g.pids["Caro"])
    finally:
        s.close()

    def _cargar(ses) -> str:
        sesion, grupo, yo = sesion_para_cambiar(ses, _pedido(g, cookie), g.gid)
        previa = buscar_respuesta_guardada(ses, sesion.id, "clave-repetida", "h")
        if previa is not None:
            return previa[1]["id"]
        gasto = crear_gasto(ses, grupo, yo, DatosGasto(
            descripcion="Nafta", total=Decimal("6000"), pagadores=(PagadorEntrada(yo.id),),
        ))
        guardar_respuesta_clave(ses, sesion.id, "clave-repetida", "h", 201, {"id": str(gasto.id)})
        gasto_id = str(gasto.id)
        ses.commit()
        return gasto_id

    uno, otro = _a_la_vez(SessionTesting, _cargar, _cargar)
    assert uno == otro and UUID(uno)
    assert _contar(SessionTesting, GastoDivision.id, GastoDivision.grupo_id == g.gid) == 1
    assert _contar(
        SessionTesting, ClaveInvitadoDivision.sesion_id,
        ClaveInvitadoDivision.clave == "clave-repetida",
    ) == 1


@pytest.mark.parametrize("vuelta", range(4))
def test_pg10_liberar_mientras_carga(SessionTesting, grupo_pg, vuelta):
    """PG10: si el dueño libera el nombre primero, el gasto que venía en camino no entra."""
    g = grupo_pg
    s = SessionTesting()
    try:
        cookie = _entrar(s, g, g.pids["Caro"])
        version = grupo_para_cambiar(s, g.uid, g.gid)[0].version
    finally:
        s.close()

    orden: list[str] = []

    def _cargar(ses) -> str:
        _sesion, grupo, yo = sesion_para_cambiar(ses, _pedido(g, cookie), g.gid)
        orden.append("carga")
        crear_gasto(ses, grupo, yo, DatosGasto(
            descripcion="Nafta", total=Decimal("6000"), pagadores=(PagadorEntrada(yo.id),),
        ))
        ses.commit()
        return "cargado"

    def _liberar(ses) -> str:
        grupo, yo = grupo_para_cambiar(ses, g.uid, g.gid)
        orden.append("libera")
        liberar_persona(ses, grupo, yo, g.pids["Caro"], version)
        ses.commit()
        return "liberado"

    carga, libera = _a_la_vez(SessionTesting, _cargar, _liberar)
    assert libera == "liberado"
    primero_carga = orden[0] == "carga"
    assert carga == ("cargado" if primero_carga else f"404:{errores.LINK_NO_SIRVE}")
    assert _contar(
        SessionTesting, GastoDivision.id, GastoDivision.grupo_id == g.gid
    ) == (1 if primero_carga else 0)

    # Después de liberar, la cookie vieja no sirve nunca más.
    s = SessionTesting()
    try:
        with pytest.raises(ErrorDivision) as exc:
            sesion_para_cambiar(s, _pedido(g, cookie), g.gid)
        assert (exc.value.codigo, exc.value.mensaje) == (404, errores.LINK_NO_SIRVE)
    finally:
        s.close()


@pytest.mark.parametrize("vuelta", range(4))
def test_me1_borrar_cuenta_mientras_otro_carga(SessionTesting, grupo_pg, vuelta):
    """ME1: borrar la cuenta de Beto mientras Ana carga un gasto -> 201 y ninguna fila de Beto."""
    g = grupo_pg
    beto_id = uuid4()
    s = SessionTesting()
    try:
        beto = Usuario(
            id=beto_id,
            email=f"beto_me1_{beto_id.hex[:8]}@argentum.com",
            nombre="Beto",
            apellido="Test",
            auth_provider=AuthProvider.EMAIL,
            moneda_principal=Moneda.ARS,
        )
        s.add(beto)
        s.flush()
        s.add(
            Billetera(
                id=uuid4(),
                usuario_id=beto_id,
                nombre="Banco Beto",
                moneda=Moneda.ARS,
                saldo_inicial=Decimal("0"),
                saldo_actual=Decimal("0"),
                tipo_cuenta=TipoCuenta.DIA_A_DIA,
            )
        )
        p_beto = s.get(ParticipanteDivision, g.pids["Beto"])
        assert p_beto is not None
        p_beto.usuario_id = beto_id
        s.commit()
    finally:
        s.close()

    def _cargar_ana(ses) -> str:
        grupo, yo = grupo_para_cambiar(ses, g.uid, g.gid, permiso=PERMISO_CARGAR)
        acciones.accion_crear_gasto(
            ses,
            grupo,
            yo,
            DatosGasto(
                descripcion=f"Cena_{vuelta}",
                total=Decimal("3000"),
                pagadores=(PagadorEntrada(yo.id),),
            ),
        )
        ses.commit()
        return "201"

    def _borrar_beto(ses) -> str:
        u = ses.get(Usuario, beto_id)
        assert u is not None
        usuario_service.eliminar_usuario(ses, u, commit=True)
        return "borrado"

    res_ana, res_beto = _a_la_vez(SessionTesting, _cargar_ana, _borrar_beto)
    assert res_ana == "201" and res_beto == "borrado"
    assert _contar(SessionTesting, GastoDivision.id, GastoDivision.grupo_id == g.gid) == 1
    assert _contar(SessionTesting, Usuario.id, Usuario.id == beto_id) == 0
    assert _contar(SessionTesting, Billetera.id, Billetera.usuario_id == beto_id) == 0
    assert _contar(SessionTesting, Transaccion.id, Transaccion.usuario_id == beto_id) == 0
    assert _contar(SessionTesting, Deuda.id, Deuda.usuario_id == beto_id) == 0
    assert _contar(SessionTesting, MovimientoDeuda.id, MovimientoDeuda.usuario_id == beto_id) == 0
    assert _contar(
        SessionTesting, AnotacionDivision.id, AnotacionDivision.usuario_id == beto_id
    ) == 0
    assert _contar(
        SessionTesting, ParticipanteDivision.id, ParticipanteDivision.usuario_id == beto_id
    ) == 0
