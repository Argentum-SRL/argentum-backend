"""
7.14 D3 (parte 2) — Irse, sacar, liberar, congelar, pasar el grupo (SA1-SA6, PG1) y AZ6
(30 corridas de 30 operaciones al azar con tres cuentas).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random
from uuid import UUID

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.deuda import Deuda
from app.models.division import (
    ANOTAR_NUNCA,
    AnotacionDivision,
    InvitacionDivision,
    ParticipanteDivision,
    SesionInvitadoDivision,
)
from app.models.transaccion import Transaccion
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.schemas.transaccion import TransaccionUpdate
from app.services import cuotas_service, transaccion_service
from app.services.division import errores
from app.services.division.liquidacion import liquidar_grupos
from tests.division.ayuda_anotar import (
    CENTAVO,
    CERO,
    D,
    HOY,
    armar_escenario_compartido,
    crear_usuario_con_banco,
    foto,
    numeros_usuario,
    post_gasto,
    saldo_deuda_grupo_en_movimientos,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import ids_personas, mensaje_error, usar_usuario

SEMILLA_AZ6 = 20261223
CORRIDAS_AZ6 = 30
OPS_AZ6 = 30


def _cena_9000(esc) -> dict:
    r = post_gasto(
        esc["api"], esc["gid"],
        {
            "descripcion": "Cena", "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
            "mi_pago": {"cuenta_id": str(esc["banco"].id)},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _link_carga(api, gid: str) -> str:
    r = api.post(f"/division/grupos/{gid}/links", json={"rol": "carga", "dias": 7})
    assert r.status_code == 201, r.text
    return r.json()["url"].split("/g#", 1)[1]


def test_sa1_salir_con_dejar_congela_y_grupo_da_404(sdb, monkeypatch):
    """SA1: Beto sale con 'dejar' -> deuda común y congelada; Ana cambia a 12000 -> Beto igual; 404."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = _cena_9000(esc)

    # El dueño no puede salir.
    r_d = api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"})
    assert (r_d.status_code, mensaje_error(r_d)) == (400, errores.DUENO_SIGUE)

    # Beto se va con 'dejar'.
    usar_usuario(monkeypatch, esc["beto"])
    r_s = api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"})
    assert r_s.status_code == 204
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    # La deuda de Beto pasó a común (grupo_division_id=None).
    deuda_b = sdb.scalar(select(Deuda).where(Deuda.usuario_id == esc["beto"].id))
    assert deuda_b is not None and deuda_b.grupo_division_id is None
    anot_b = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.grupo_id == UUID(gid),
            AnotacionDivision.usuario_id == esc["beto"].id,
        )
    )
    assert anot_b is not None and anot_b.congelada is True

    # Beto pide el grupo -> 404 y no sale en su lista.
    r_404 = api.get(f"/division/grupos/{gid}")
    assert (r_404.status_code, mensaje_error(r_404)) == (404, errores.NO_EXISTE_GRUPO)
    assert api.get("/division/grupos").json() == []

    # Ana cambia el total a 12000 -> Beto no cambia nada; Ana (-12000, 4000, 0, 8000, 0).
    usar_usuario(monkeypatch, esc["ana"])
    r_ed = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Beto"]},
                {"participante_id": pids["Caro"]},
            ],
        },
    )
    assert r_ed.status_code == 200, r_ed.text
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    assert numeros_usuario(sdb, esc["ana"].id, esc["banco"].id) == (
        D("-12000.00"), D("4000.00"), CERO, D("8000.00"), CERO
    )
    verificar_invariantes_grupo(sdb, esc["ana"].id, gid)

    # Historial: texto persona_se_fue.
    evs = {
        e["tipo"]: e["texto"]
        for e in api.get(f"/division/grupos/{gid}/historial").json()["eventos"]
    }
    assert evs["persona_se_fue"] == "Beto se fue del grupo."
    assert problemas_texto_web(evs["persona_se_fue"]) == []

    # Borrar el grupo no cambia lo ya congelado de Beto.
    assert api.delete(f"/division/grupos/{gid}?version=2").status_code == 204
    sdb.expire_all()
    assert sdb.get(AnotacionDivision, anot_b.id).congelada is True
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )


def test_sa2_y_sa3_salir_sacar_falta_y_volver_por_link(sdb, monkeypatch):
    """SA2 y SA3: sin elegir -> ANOTADO_FALTA; 'sacar' -> 0 y volver rehace; 'dejar' y volver no duplica."""
    # Parte A: SA2 + SA3 (sacar y volver).
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)
    tok = _link_carga(api, gid)

    usar_usuario(monkeypatch, esc["beto"])
    antes = foto(sdb)
    r_falta = api.post(f"/division/grupos/{gid}/salir", json={})
    assert (r_falta.status_code, mensaje_error(r_falta)) == (409, errores.ANOTADO_FALTA)
    assert foto(sdb) == antes

    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "sacar"}).status_code == 204
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (CERO,) * 5

    # Vuelve por el link -> misma persona, rehace (0, 3000, 0, 0, 3000).
    r_v = api.post("/division/unirse", json={"token": tok})
    assert r_v.status_code == 200 and r_v.json()["mi_participante_id"] == pids["Beto"]
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    verificar_invariantes_grupo(sdb, esc["beto"].id, gid)

    # Parte B: SA3 (dejar y volver -> no duplica Cena).
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    r_v2 = api.post("/division/unirse", json={"token": tok})
    assert r_v2.status_code == 200 and r_v2.json()["mi_participante_id"] == pids["Beto"]
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )


def test_sa4_dueno_saca_a_beto_link_da_te_sacaron_y_solo_dueno_reactiva(sdb, monkeypatch):
    """SA4: Ana saca a Beto -> congelado; Beto con link -> TE_SACARON; otro carga suma -> SOLO_DUENO; Ana suma -> entra."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)
    tok = _link_carga(api, gid)

    # Sumar a Dani (carga) antes de sacar a Beto.
    dani = crear_usuario_con_banco(sdb, "Dani")["usuario"]
    usar_usuario(monkeypatch, dani)
    assert api.post("/division/unirse", json={"token": tok, "nombre": "Dani"}).status_code == 200

    # Ana saca a Beto (versión 2 por la entrada de Dani).
    usar_usuario(monkeypatch, esc["ana"])
    r_sac = api.delete(f"/division/grupos/{gid}/personas/{pids['Beto']}?version=2")
    assert r_sac.status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    # Nunca se borra la fila de una persona con cuenta.
    sdb.expire_all()
    assert sdb.get(ParticipanteDivision, UUID(pids["Beto"])).activo is False

    # Beto intenta volver con el link -> TE_SACARON 403.
    usar_usuario(monkeypatch, esc["beto"])
    r_te = api.post("/division/unirse", json={"token": tok})
    assert (r_te.status_code, mensaje_error(r_te)) == (403, errores.TE_SACARON)

    # Dani (rol carga) intenta reactivar a Beto por nombre -> SOLO_DUENO 403.
    usar_usuario(monkeypatch, dani)
    r_no = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"})
    assert (r_no.status_code, mensaje_error(r_no)) == (403, errores.SOLO_DUENO)

    # Ana (dueña) lo suma de nuevo por nombre -> entra otra vez (mismo id, no duplica lo congelado).
    usar_usuario(monkeypatch, esc["ana"])
    r_ok = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"})
    assert r_ok.status_code == 201
    usar_usuario(monkeypatch, esc["beto"])
    assert api.get(f"/division/grupos/{gid}").status_code == 200
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )


def test_sa5_liberar_persona_congela_dani_y_otra_cuenta_toma_caro(sdb, monkeypatch):
    """SA5: Dani entró como Caro; Ana libera -> Dani congelado, Caro libre y Ema ve todo lo suyo completo."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    _cena_9000(esc)
    tok = _link_carga(api, gid)

    dani_d = crear_usuario_con_banco(sdb, "Dani")
    usar_usuario(monkeypatch, dani_d["usuario"])
    assert api.post(
        "/division/unirse", json={"token": tok, "participante_id": pids["Caro"]}
    ).status_code == 200
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )

    # Ana no puede liberarse a sí misma.
    usar_usuario(monkeypatch, esc["ana"])
    r_self = api.post(
        f"/division/grupos/{gid}/personas/{pids['Ana']}/liberar", json={"version": 2}
    )
    assert (r_self.status_code, mensaje_error(r_self)) == (400, errores.DUENO_SIGUE)

    # Ana libera a Caro (versión 2).
    r_lib = api.post(
        f"/division/grupos/{gid}/personas/{pids['Caro']}/liberar", json={"version": 2}
    )
    assert r_lib.status_code == 200 and r_lib.json()["version"] == 3
    caro_p = next(p for p in r_lib.json()["personas"] if p["id"] == pids["Caro"])
    assert caro_p["activo"] is True and caro_p["con_acceso"] is False and caro_p["alias_cobro"] is None

    # Liberar otra vez cuando ya está libre no hace nada (versión igual).
    r_noop = api.post(
        f"/division/grupos/{gid}/personas/{pids['Caro']}/liberar", json={"version": 3}
    )
    assert r_noop.status_code == 200 and r_noop.json()["version"] == 3

    # Dani conserva lo suyo congelado y ya no entra al grupo.
    assert numeros_usuario(sdb, dani_d["usuario"].id, dani_d["banco"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    usar_usuario(monkeypatch, dani_d["usuario"])
    assert api.get(f"/division/grupos/{gid}").status_code == 404

    # Ema (otra cuenta) entra como Caro -> no la frena lo congelado de Dani y ve todo lo suyo completo.
    ema_d = crear_usuario_con_banco(sdb, "Ema")
    usar_usuario(monkeypatch, ema_d["usuario"])
    r_ema = api.post(
        "/division/unirse", json={"token": tok, "participante_id": pids["Caro"]}
    )
    assert r_ema.status_code == 200 and r_ema.json()["mi_participante_id"] == pids["Caro"]
    assert numeros_usuario(sdb, ema_d["usuario"].id, ema_d["banco"].id) == (
        CERO, D("3000.00"), CERO, CERO, D("3000.00")
    )
    verificar_invariantes_grupo(sdb, ema_d["usuario"].id, gid)

    # Historial: persona_liberada.
    usar_usuario(monkeypatch, esc["ana"])
    evs = {
        e["tipo"]: e["texto"]
        for e in api.get(f"/division/grupos/{gid}/historial").json()["eventos"]
    }
    assert evs["persona_liberada"] == "Ana dejó libre el nombre Caro."
    assert problemas_texto_web(evs["persona_liberada"]) == []


def test_sa6_compra_congelada_se_elimina_y_editar_da_texto_salido(sdb, monkeypatch):
    """SA6: compra congelada (contado y cuotas) se elimina desde Movimientos y editar da TEXTO_GRUPO_SALIDO."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    usar_usuario(monkeypatch, esc["beto"])
    g1 = post_gasto(
        api, gid,
        {
            "descripcion": "Nafta", "total": "6000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"cuenta_id": str(esc["banco_beto"].id)},
        },
    ).json()
    g2 = post_gasto(
        api, gid,
        {
            "descripcion": "Hotel", "total": "9000",
            "pagadores": [{"participante_id": pids["Beto"]}],
            "mi_pago": {"tarjeta_id": str(esc["visa_beto"].id), "cuotas": 3},
        },
    ).json()
    compra_id = UUID(g1["mi_anotacion"]["transaccion_id"])
    compra_cuotas_id = UUID(g2["mi_anotacion"]["transaccion_id"])

    # Beto se va con 'dejar'.
    assert api.post(f"/division/grupos/{gid}/salir", json={"anotado": "dejar"}).status_code == 204
    sdb.expire_all()
    texto_esperado = (
        "Es de un grupo del que saliste. Eliminalo y cargá solo tu parte. El resto sigue en Deudas."
    )

    # Editar monto en Movimientos -> 400 con el texto nuevo.
    with pytest.raises(HTTPException) as exc:
        transaccion_service.actualizar_transaccion(
            sdb, esc["beto"].id, compra_id, TransaccionUpdate(monto=D("7000")), commit=False
        )
    assert exc.value.status_code == 400 and exc.value.detail == texto_esperado

    # Editar monto de compra en cuotas congelada -> 400 con el texto nuevo.
    compra_cuotas = sdb.get(Transaccion, compra_cuotas_id)
    from app.models.grupo_cuotas import GrupoCuotas
    gc = sdb.get(GrupoCuotas, compra_cuotas.grupo_cuotas_id)
    with pytest.raises(HTTPException) as exc_c:
        cuotas_service.actualizar_grupo(
            sdb, gc, GrupoCuotasUpdate(monto_total_nuevo=D("12000")), commit=False
        )
    assert exc_c.value.status_code == 400 and exc_c.value.detail == texto_esperado

    # Eliminar la compra congelada desde Movimientos sí anda: se va la compra y su espejo, y
    # queda en la deuda lo prestado (-4000), exactamente igual que al borrar un grupo con 'dejar'.
    transaccion_service.eliminar_transaccion(sdb, esc["beto"].id, compra_id, commit=True)
    sdb.expire_all()
    assert sdb.get(Transaccion, compra_id) is None
    assert numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)[0] == D("-4000.00")


def test_pg1_pasar_grupo_dueno_se_va_y_nuevo_archiva(sdb, monkeypatch):
    """PG1: Ana pasa el grupo a Beto -> Beto dueño y Ana 'carga'; Ana se va; Beto archiva; a Caro -> error."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    # A Caro (sin cuenta) -> SIN_CUENTA_PARA_GRUPO.
    r_err = api.post(
        f"/division/grupos/{gid}/pasar", json={"persona_id": pids["Caro"], "version": 1}
    )
    assert (r_err.status_code, mensaje_error(r_err)) == (400, errores.SIN_CUENTA_PARA_GRUPO)

    # A sí mismo -> no hace nada (versión igual).
    r_self = api.post(
        f"/division/grupos/{gid}/pasar", json={"persona_id": pids["Ana"], "version": 1}
    )
    assert r_self.status_code == 200 and r_self.json()["version"] == 1

    # Ana pasa el grupo a Beto.
    r_ok = api.post(
        f"/division/grupos/{gid}/pasar", json={"persona_id": pids["Beto"], "version": 1}
    )
    assert r_ok.status_code == 200
    det = r_ok.json()
    assert det["version"] == 2 and det["mi_rol"] == "carga"
    roles = {p["nombre"]: p["rol"] for p in det["personas"]}
    assert roles == {"Ana": "carga", "Beto": "dueno", "Caro": "carga"}

    ev = api.get(f"/division/grupos/{gid}/historial?limite=1").json()["eventos"][0]
    assert ev["tipo"] == "grupo_pasado" and ev["texto"] == "Ana le pasó el grupo a Beto."
    assert problemas_texto_web(ev["texto"]) == []

    # Ahora Ana se puede ir.
    assert api.post(f"/division/grupos/{gid}/salir", json={}).status_code == 204

    # Beto (nuevo dueño) puede archivar (y salir en archivado también funciona para otro).
    usar_usuario(monkeypatch, esc["beto"])
    r_arch = api.post(f"/division/grupos/{gid}/archivar", json={"version": 3})
    assert r_arch.status_code == 200 and r_arch.json()["estado"] == "archivado"


def test_az6_treinta_corridas_tres_cuentas_entrar_salir_sacar_liberar(sdb, monkeypatch):
    """AZ6: 30 corridas x 30 ops al azar con Ana, Beto y Dani; invariantes y congelado intacto."""
    rng = random.Random(SEMILLA_AZ6)
    for corrida in range(CORRIDAS_AZ6):
        esc = armar_escenario_compartido(sdb, monkeypatch)
        api, gid, pids = esc["api"], esc["gid"], esc["pids"]
        dani_d = crear_usuario_con_banco(sdb, "Dani")
        tok = _link_carga(api, gid)

        usuarios = {
            "Ana": (esc["ana"], esc["banco"]),
            "Beto": (esc["beto"], esc["banco_beto"]),
            "Dani": (dani_d["usuario"], dani_d["banco"]),
        }
        # Rastreo de estado de cada cuenta y fotos de filas congeladas mientras estén fuera.
        en_grupo = {"Ana": True, "Beto": True, "Dani": False}
        sacado_por_dueno = {"Ana": False, "Beto": False, "Dani": False}
        fotos_congeladas: dict[UUID, tuple] = {}
        grupo_ver = 1
        gastos_vivos: dict[str, int] = {}

        def _foto_anot_congelada(anot_id: UUID) -> tuple:
            a = sdb.get(AnotacionDivision, anot_id)
            assert a is not None and a.congelada is True
            txs = sorted(
                (t.id, Decimal(str(t.monto)).quantize(CENTAVO), t.fecha, t.saldo_aplicado)
                for t in sdb.scalars(
                    select(Transaccion).where(Transaccion.anotacion_division_id == a.id)
                ).all()
            )
            return (a.estado, a.transaccion_id, a.movimiento_deuda_id, tuple(txs))

        def _capturar_nuevas_congeladas():
            sdb.expire_all()
            for a in sdb.scalars(
                select(AnotacionDivision).where(
                    AnotacionDivision.grupo_id == UUID(gid),
                    AnotacionDivision.congelada.is_(True),
                )
            ).all():
                if a.id not in fotos_congeladas:
                    fotos_congeladas[a.id] = _foto_anot_congelada(a.id)

        def _soltar_descongeladas(uid: UUID, pid: UUID):
            sdb.expire_all()
            for aid in list(fotos_congeladas):
                a = sdb.get(AnotacionDivision, aid)
                if a is None or (a.usuario_id == uid and a.participante_id == pid):
                    fotos_congeladas.pop(aid, None)

        def _chequear_invariantes():
            sdb.expire_all()
            # Lo que sigue congelado no cambia nunca.
            for aid, esp in fotos_congeladas.items():
                assert _foto_anot_congelada(aid) == esp, (corrida, aid)
            # Invariantes de cuentas y deuda de grupo para cada uno de los tres.
            liqs = liquidar_grupos(sdb, [UUID(gid)], con_pases=False).get(UUID(gid), [])
            saldos_motor = {
                liq.moneda: {k: Decimal(str(v)).quantize(CENTAVO) for k, v in liq.saldos.items()}
                for liq in liqs
            }
            for nom, (u, b) in usuarios.items():
                if en_grupo[nom]:
                    p = sdb.scalar(
                        select(ParticipanteDivision).where(
                            ParticipanteDivision.grupo_id == UUID(gid),
                            ParticipanteDivision.usuario_id == u.id,
                            ParticipanteDivision.activo.is_(True),
                        )
                    )
                    assert p is not None
                    if p.anotar != ANOTAR_NUNCA:
                        from app.models.usuario import Moneda
                        esp_ars = saldos_motor.get(Moneda.ARS, {}).get(p.id, CERO)
                        real_ars = saldo_deuda_grupo_en_movimientos(sdb, u.id, UUID(gid), Moneda.ARS)
                        assert real_ars == esp_ars, (corrida, nom, real_ars, esp_ars)
                # Saldo de cuenta siempre coincide con impactos aplicados.
                txs = sdb.scalars(
                    select(Transaccion).where(
                        Transaccion.billetera_id == b.id, Transaccion.saldo_aplicado.is_(True)
                    )
                ).all()
                from app.models.transaccion import MetodoPago, TipoTransaccion
                suma = Decimal(str(b.saldo_inicial)).quantize(CENTAVO)
                for tx in txs:
                    if tx.metodo_pago == MetodoPago.CREDITO or tx.es_padre_cuotas:
                        continue
                    m = Decimal(str(tx.monto)).quantize(CENTAVO)
                    suma += m if tx.tipo == TipoTransaccion.INGRESO else -m
                b_act = sdb.get(type(b), b.id)
                assert Decimal(str(b_act.saldo_actual)).quantize(CENTAVO) == suma, (corrida, nom)

        for op in range(OPS_AZ6):
            ops = ["gasto"]
            if gastos_vivos:
                ops.extend(["editar_gasto", "gasto"])
            if not en_grupo["Dani"]:
                ops.append("dani_entra")
            if en_grupo["Beto"]:
                ops.extend(["beto_sale_dejar", "beto_sale_sacar", "ana_saca_beto"])
            else:
                ops.append("beto_vuelve")
            if en_grupo["Dani"]:
                ops.extend(["dani_sale_dejar", "dani_sale_sacar", "ana_libera_dani"])

            accion = rng.choice(ops)

            if accion == "gasto":
                activos = [n for n, ok in en_grupo.items() if ok]
                quien_n = rng.choice(activos)
                quien_u, quien_b = usuarios[quien_n]
                usar_usuario(monkeypatch, quien_u)
                det_g = api.get(f"/division/grupos/{gid}").json()
                act_p = [p for p in det_g["personas"] if p["activo"]]
                pag = rng.choice(act_p)
                total = (Decimal(rng.randint(3000, 90000)) / Decimal("100")).quantize(CENTAVO)
                cuerpo = {
                    "descripcion": f"G{corrida}_{op}",
                    "total": str(total),
                    "fecha": (HOY - timedelta(days=rng.randint(0, 5))).isoformat(),
                    "pagadores": [{"participante_id": pag["id"]}],
                }
                if pag["id"] == det_g["mi_participante_id"]:
                    cuerpo["mi_pago"] = {"cuenta_id": str(quien_b.id)}
                r = post_gasto(api, gid, cuerpo)
                assert r.status_code == 201, (corrida, op, r.text)
                gastos_vivos[r.json()["id"]] = r.json()["version"]

            elif accion == "editar_gasto":
                gid_g = rng.choice(list(gastos_vivos))
                usar_usuario(monkeypatch, esc["ana"])
                g_det = api.get(f"/division/grupos/{gid}/gastos/{gid_g}").json()
                total = (Decimal(rng.randint(3000, 90000)) / Decimal("100")).quantize(CENTAVO)
                r = api.put(
                    f"/division/grupos/{gid}/gastos/{gid_g}",
                    json={
                        "version": g_det["version"],
                        "descripcion": f"E{corrida}_{op}",
                        "total": str(total),
                        "fecha": g_det["fecha"],
                        "pagadores": [{"participante_id": g_det["pagadores"][0]["participante_id"]}],
                        "partes": [{"participante_id": pt["participante_id"]} for pt in g_det["partes"]],
                    },
                )
                assert r.status_code == 200, (corrida, op, r.text)
                gastos_vivos[gid_g] = r.json()["version"]

            elif accion == "dani_entra":
                usar_usuario(monkeypatch, dani_d["usuario"])
                # Si Caro está libre, a veces la elige; si no, usa su nombre "Dani".
                ver_l = api.post("/division/unirse/ver", json={"token": tok}).json()
                libres = ver_l["personas_libres"]
                if libres and rng.random() < 0.5:
                    body = {"token": tok, "participante_id": libres[0]["id"]}
                else:
                    body = {"token": tok, "nombre": "Dani"}
                r = api.post("/division/unirse", json=body)
                if r.status_code == 200:
                    en_grupo["Dani"] = True
                    grupo_ver = r.json()["version"]
                    _soltar_descongeladas(dani_d["usuario"].id, UUID(r.json()["mi_participante_id"]))
                else:
                    assert r.status_code in (400, 403, 409)
                    sdb.rollback()

            elif accion in ("beto_sale_dejar", "beto_sale_sacar"):
                modo = "dejar" if accion.endswith("dejar") else "sacar"
                usar_usuario(monkeypatch, esc["beto"])
                r = api.post(f"/division/grupos/{gid}/salir", json={"anotado": modo})
                assert r.status_code == 204, (corrida, op, r.text)
                en_grupo["Beto"] = False
                sacado_por_dueno["Beto"] = False
                grupo_ver += 1
                _capturar_nuevas_congeladas()

            elif accion == "ana_saca_beto":
                usar_usuario(monkeypatch, esc["ana"])
                v = api.get(f"/division/grupos/{gid}").json()["version"]
                r = api.delete(f"/division/grupos/{gid}/personas/{pids['Beto']}?version={v}")
                assert r.status_code == 200, (corrida, op, r.text)
                en_grupo["Beto"] = False
                sacado_por_dueno["Beto"] = True
                grupo_ver = r.json()["version"]
                _capturar_nuevas_congeladas()

            elif accion == "beto_vuelve":
                if sacado_por_dueno["Beto"]:
                    usar_usuario(monkeypatch, esc["ana"])
                    r = api.post(f"/division/grupos/{gid}/personas", json={"nombre": "Beto"})
                    assert r.status_code == 201, (corrida, op, r.text)
                    grupo_ver = r.json()["version"]
                else:
                    usar_usuario(monkeypatch, esc["beto"])
                    r = api.post("/division/unirse", json={"token": tok})
                    assert r.status_code == 200, (corrida, op, r.text)
                    grupo_ver = r.json()["version"]
                en_grupo["Beto"] = True
                sacado_por_dueno["Beto"] = False
                _soltar_descongeladas(esc["beto"].id, UUID(pids["Beto"]))

            elif accion in ("dani_sale_dejar", "dani_sale_sacar"):
                modo = "dejar" if accion.endswith("dejar") else "sacar"
                usar_usuario(monkeypatch, dani_d["usuario"])
                r = api.post(f"/division/grupos/{gid}/salir", json={"anotado": modo})
                assert r.status_code == 204, (corrida, op, r.text)
                en_grupo["Dani"] = False
                grupo_ver += 1
                _capturar_nuevas_congeladas()

            elif accion == "ana_libera_dani":
                usar_usuario(monkeypatch, esc["ana"])
                det_a = api.get(f"/division/grupos/{gid}").json()
                dani_p = sdb.scalar(
                    select(ParticipanteDivision).where(
                        ParticipanteDivision.grupo_id == UUID(gid),
                        ParticipanteDivision.usuario_id == dani_d["usuario"].id,
                        ParticipanteDivision.activo.is_(True),
                    )
                )
                if dani_p is not None:
                    r = api.post(
                        f"/division/grupos/{gid}/personas/{dani_p.id}/liberar",
                        json={"version": det_a["version"]},
                    )
                    assert r.status_code == 200, (corrida, op, r.text)
                    en_grupo["Dani"] = False
                    grupo_ver = r.json()["version"]
                    _capturar_nuevas_congeladas()

            _chequear_invariantes()
