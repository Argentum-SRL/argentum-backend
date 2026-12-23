"""
7.14 D0 — Tablas de la división de gastos: lo que la base no deja guardar, valores por defecto y
qué pasa cuando alguien borra su cuenta (app/services/division/cuenta.py).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.division import (
    ClaveInvitadoDivision,
    GastoDivision,
    GrupoDivision,
    InvitacionDivision,
    ItemGastoDivision,
    PagadorGastoDivision,
    ParteGastoDivision,
    ParticipanteDivision,
    PaseDivision,
    SesionInvitadoDivision,
)
from app.models.usuario import Moneda
from app.services.division import desvincular_usuario
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_division import (
    TABLAS,
    crear_gasto_completo,
    crear_grupo,
    crear_participante,
    filas_por_tabla,
)


@pytest.fixture(name="grupo")
def grupo_fixture(sdb):
    """Un grupo de Ana (dueña, con cuenta) y Beto (sin cuenta) con un gasto completo."""
    ana = crear_usuario(sdb, "ana@argentum.com")
    grupo = crear_grupo(sdb, ana.id)
    personas = (
        crear_participante(sdb, grupo, "Ana", ana.id), crear_participante(sdb, grupo, "Beto")
    )
    gasto = crear_gasto_completo(sdb, grupo, *personas)
    sdb.commit()
    return grupo, personas, gasto


def test_md1_valores_por_defecto(sdb, grupo):
    """MD1: grupo activo sin aprobación del dueño, gasto firme, pase avisado, versión 1."""
    g, (ana, beto), gasto = grupo
    sdb.expire_all()
    assert (g.estado, g.aprueba_dueno, g.version) == ("activo", False, 1)
    assert (ana.rol, beto.rol, beto.peso, beto.es_pozo, beto.activo) == (
        "dueno", "carga", D("1"), False, True
    )
    assert (gasto.estado, gasto.version, gasto.turno, gasto.borrado_en) == ("firme", 1, 0, None)
    assert sdb.scalar(select(PaseDivision.estado)) == "avisado"
    filas = filas_por_tabla(sdb)
    assert filas.pop("anotaciones_division") == 0  # la escribe D2 al anotar en mis cuentas
    assert set(filas.values()) == {1, 2}
    assert len(TABLAS) == 13
    assert (ana.avisos, beto.avisos) == ("todos", "todos")


def _malas(g, ana, beto, gasto):
    base_gasto = dict(
        grupo_id=g.id, descripcion="x", fecha=date(2026, 12, 20), moneda=Moneda.ARS,
        total=D("10"), modo="iguales", cargado_por_id=ana.id,
    )
    base_pase = dict(
        grupo_id=g.id, de_id=ana.id, a_id=beto.id, monto=D("1"), moneda=Moneda.ARS,
        fecha=date(2026, 12, 20), cargado_por_id=ana.id,
    )
    base_item = dict(gasto_id=gasto.id, tipo="propina", monto=D("1"), forma="iguales")

    def _persona(nombre="Caro", clave="caro", **kw):
        return ParticipanteDivision(grupo_id=g.id, nombre=nombre, clave_persona=clave, **kw)

    return {
        "misma persona dos veces": [_persona("BETO", "beto")],
        "misma cuenta dos veces": [_persona(usuario_id=ana.usuario_id)],
        "dos pozos": [_persona(es_pozo=True), _persona("Dani", "dani", es_pozo=True)],
        "peso 0": [_persona(peso=D("0"))],
        "rol que no existe": [_persona(rol="jefe")],
        "estado de grupo": [
            GrupoDivision(dueno_id=g.dueno_id, nombre="x", moneda=Moneda.ARS, estado="roto")
        ],
        "gasto en 0": [GastoDivision(**{**base_gasto, "total": D("0")})],
        "modo que no existe": [GastoDivision(**{**base_gasto, "modo": "ojo"})],
        "estado de gasto": [GastoDivision(**base_gasto, estado="dudoso")],
        "pagador en 0": [
            PagadorGastoDivision(gasto_id=gasto.id, participante_id=beto.id, monto=D("0"))
        ],
        "pase a sí mismo": [PaseDivision(**{**base_pase, "a_id": ana.id})],
        "pase en 0": [PaseDivision(**{**base_pase, "monto": D("0")})],
        "estado de pase": [PaseDivision(**base_pase, estado="quizás")],
        "propina como consumo": [ItemGastoDivision(**{**base_item, "forma": "consumo"})],
        "consumo entre todos": [ItemGastoDivision(**{**base_item, "tipo": "consumo"})],
    }


def test_md2_lo_que_la_base_no_deja_guardar(sdb, grupo):
    """MD2: cada fila rota la frena la base, aunque el código falle."""
    g, (ana, beto), gasto = grupo
    casos = _malas(g, ana, beto, gasto)
    assert len(casos) == 15
    pasaron = []
    for nombre in casos:
        filas = _malas(g, ana, beto, gasto)[nombre]
        try:
            with sdb.begin_nested():
                sdb.add_all(filas)
                sdb.flush()
            pasaron.append(nombre)
        except IntegrityError:
            pass
    assert pasaron == []


def test_md3_un_pozo_y_una_parte_en_cero_si_se_pueden(sdb, grupo):
    """MD3: un pozo por grupo, la misma persona en otro grupo y una parte en 0 (invitado)."""
    g, (ana, _beto), gasto = grupo
    pozo = crear_participante(sdb, g, "Pozo", es_pozo=True)
    sdb.add(ParteGastoDivision(
        gasto_id=gasto.id, participante_id=pozo.id, monto=D("0"), no_paga=True
    ))
    otro = crear_grupo(sdb, g.dueno_id, "Casa")
    crear_participante(sdb, otro, "Ana", ana.usuario_id)
    crear_participante(sdb, otro, "Pozo", es_pozo=True)
    sdb.commit()


def test_md4_borrar_la_cuenta_borra_su_grupo_sin_nadie_mas_con_cuenta(sdb, grupo):
    """MD4: sin nadie más con cuenta, el grupo se borra entero y el de otra persona no se toca."""
    g, (ana, _beto), _gasto = grupo
    zoe = crear_usuario(sdb, "zoe@argentum.com")
    de_zoe = crear_grupo(sdb, zoe.id, "Casa")
    personas = (
        crear_participante(sdb, de_zoe, "Zoe", zoe.id),
        crear_participante(sdb, de_zoe, "Ana", ana.usuario_id, alias_cobro="ana.mp"),
    )
    crear_gasto_completo(sdb, de_zoe, *personas)
    sdb.commit()
    antes = filas_por_tabla(sdb)

    desvincular_usuario(sdb, ana.usuario_id)
    sdb.commit()
    sdb.expire_all()
    assert filas_por_tabla(sdb) == {tabla: n // 2 for tabla, n in antes.items()}
    assert sdb.scalars(select(GrupoDivision.nombre)).all() == ["Casa"]
    ana_en_casa = sdb.scalar(select(ParticipanteDivision).where(
        ParticipanteDivision.clave_persona == "ana"
    ))
    assert (ana_en_casa.usuario_id, ana_en_casa.alias_cobro, ana_en_casa.nombre) == (
        None, None, "Ana"
    )


def test_md5_el_grupo_pasa_a_quien_esta_hace_mas_tiempo(sdb, grupo):
    """MD5: con otras personas con cuenta, el grupo sigue y pasa a la que está hace más."""
    g, (ana, _beto), _gasto = grupo
    se_fue, nueva, vieja = (
        crear_usuario(sdb, f"{n}@argentum.com") for n in ("sefue", "nueva", "vieja")
    )
    crear_participante(sdb, g, "Seba", se_fue.id, dia=2, activo=False)
    crear_participante(sdb, g, "Nuria", nueva.id, dia=9)
    crear_participante(sdb, g, "Vera", vieja.id, dia=5)
    sdb.commit()
    antes = filas_por_tabla(sdb)

    desvincular_usuario(sdb, ana.usuario_id)
    sdb.commit()
    sdb.expire_all()
    assert filas_por_tabla(sdb) == antes
    assert g.dueno_id == vieja.id
    roles = dict(sdb.execute(
        select(ParticipanteDivision.nombre, ParticipanteDivision.rol)
    ).tuples().all())
    assert roles == {
        "Ana": "carga", "Beto": "carga", "Seba": "carga", "Nuria": "carga", "Vera": "dueno"
    }


def test_md6_restricciones_d3_y_desvincular_conserva_rol_mira(sdb, grupo):
    """MD6: CHECKs de duda, avisos y sesiones; desvincular conserva rol 'mira' y duda_por_id."""
    g, (ana, beto), _gasto = grupo
    inv = sdb.scalar(select(InvitacionDivision).where(InvitacionDivision.grupo_id == g.id))
    sesion = sdb.scalar(
        select(SesionInvitadoDivision).where(SesionInvitadoDivision.grupo_id == g.id)
    )
    base_gasto = dict(
        grupo_id=g.id, descripcion="x", fecha=date(2026, 12, 20), moneda=Moneda.ARS,
        total=D("10"), modo="iguales", cargado_por_id=ana.id,
    )
    malas = [
        GastoDivision(**{**base_gasto, "estado": "en_duda", "duda_por_id": None}),
        GastoDivision(**{**base_gasto, "estado": "firme", "duda_por_id": ana.id}),
        GastoDivision(**{**base_gasto, "estado": "firme", "duda_motivo": "raro"}),
        ParticipanteDivision(
            grupo_id=g.id, nombre="Caro", clave_persona="caro", avisos="siempre"
        ),
        SesionInvitadoDivision(
            grupo_id=g.id, invitacion_id=inv.id, participante_id=None,
            token_hmac="a" * 64, rol="carga",
            vence_en=datetime(2027, 1, 1, tzinfo=timezone.utc),
        ),
        SesionInvitadoDivision(
            grupo_id=g.id, invitacion_id=inv.id, participante_id=beto.id,
            token_hmac="b" * 64, rol="dueno",
            vence_en=datetime(2027, 1, 1, tzinfo=timezone.utc),
        ),
        ClaveInvitadoDivision(
            sesion_id=sesion.id, clave="k1", hash_pedido="1" * 64,
            codigo_http=201, respuesta={"ok": True},
        ),
    ]
    for fila in malas:
        with pytest.raises(IntegrityError):
            with sdb.begin_nested():
                sdb.add(fila)
                sdb.flush()

    mira_u = crear_usuario(sdb, "mira@argentum.com")
    mira_p = crear_participante(sdb, g, "Mira", mira_u.id, dia=3, rol="mira")
    g_duda = GastoDivision(
        **{**base_gasto, "estado": "en_duda", "duda_por_id": mira_p.id, "duda_motivo": "mal"}
    )
    sdb.add(g_duda)
    sdb.commit()

    desvincular_usuario(sdb, mira_u.id)
    sdb.commit()
    sdb.expire_all()
    assert sdb.get(ParticipanteDivision, mira_p.id).rol == "mira"
    assert sdb.get(ParticipanteDivision, mira_p.id).usuario_id is None
    assert sdb.get(GastoDivision, g_duda.id).duda_por_id == mira_p.id
