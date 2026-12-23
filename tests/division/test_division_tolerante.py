"""
7.14 D3 (parte 1) — Sincronización tolerante entre participantes con cuenta (TO1-TO6) y AZ5
(40 corridas de 30 operaciones al azar hechas por Ana o por Beto).
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import random
from uuid import UUID

from sqlalchemy import select

from app.models.division import (
    ANOTACION_FALTA_PAGO,
    AnotacionDivision,
    GastoDivision,
    GrupoDivision,
    PagadorGastoDivision,
    ParticipanteDivision,
)
from app.models.transaccion import Transaccion
from app.services import cuotas_service
from app.services.division import errores
from app.services.division.anotar_gastos import sincronizar_gasto
from app.services.division.anotar_reintegro import reintegro_de_compra
from tests.division.ayuda_anotar import (
    CENTAVO,
    CERO,
    D,
    HOY,
    armar_escenario_compartido,
    crear_gasto_suelto,
    numeros_usuario,
    post_gasto,
    verificar_ambos,
)
from tests.division.ayuda_grupos import mensaje_error, usar_usuario

SEMILLA_AZ5 = 20261231
CORRIDAS_AZ5 = 40
OPS_AZ5 = 30


def _nums(sdb, esc):
    ana = numeros_usuario(sdb, esc["ana"].id, esc["banco"].id)
    beto = numeros_usuario(sdb, esc["beto"].id, esc["banco_beto"].id)
    return ana, beto


def _cena_9000(esc, **extra) -> dict:
    cuerpo = {
        "descripcion": "Cena",
        "total": "9000",
        "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        **extra,
    }
    r = post_gasto(esc["api"], esc["gid"], cuerpo)
    assert r.status_code == 201, r.text
    return r.json()


def test_to1_dos_medios_beto_edita_no_frena_ana_sola_frena(sdb, monkeypatch):
    """TO1: Cena con Banco 6000 + Visa 3000; Beto cambia a 12000 -> 200 y Ana falta_pago; Ana sola -> MEDIOS_NO_SUMAN."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]
    cena = _cena_9000(
        esc,
        mis_pagos=[
            {"cuenta_id": str(esc["banco"].id), "monto": "6000"},
            {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "3000"},
        ],
    )
    verificar_ambos(sdb, esc)

    # Ana sola cambiando a 12000 sin cambiar medios -> MEDIOS_NO_SUMAN.
    r_ana = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert (r_ana.status_code, mensaje_error(r_ana)) == (400, errores.MEDIOS_NO_SUMAN)

    # Beto cambia el total a 12000 -> 200; Ana queda en falta_pago y Beto en (0, 4000, 0, 0, 4000).
    usar_usuario(monkeypatch, esc["beto"])
    r_beto = api.put(
        f"/division/grupos/{gid}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    )
    assert r_beto.status_code == 200, r_beto.text
    ana_n, beto_n = _nums(sdb, esc)
    assert ana_n == (CERO, CERO, CERO, D("8000.00"), CERO)
    assert beto_n == (CERO, D("4000.00"), CERO, CERO, D("4000.00"))
    usar_usuario(monkeypatch, esc["ana"])
    det = api.get(f"/division/grupos/{gid}/gastos/{cena['id']}").json()
    assert det["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    verificar_ambos(sdb, esc)


def test_to2_un_medio_sin_monto_sigue_al_nuevo_total(sdb, monkeypatch):
    """TO2: Cena con Banco (sin monto); Beto cambia a 12000 -> Ana (-12000, 4000, 0, 8000, 0)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    assert _nums(sdb, esc) == (
        (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO),
        (CERO, D("3000.00"), CERO, CERO, D("3000.00")),
    )

    usar_usuario(monkeypatch, esc["beto"])
    r = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r.status_code == 200, r.text
    ana_n, beto_n = _nums(sdb, esc)
    assert ana_n == (D("-12000.00"), D("4000.00"), CERO, D("8000.00"), CERO)
    assert beto_n == (CERO, D("4000.00"), CERO, CERO, D("4000.00"))
    verificar_ambos(sdb, esc)


def test_to3_reintegro_propio_se_conserva_en_la_compra_nueva(sdb, monkeypatch):
    """TO3: Cena con reintegro propio 1000; Beto cambia a 12000 -> Ana (-11000, 3000, 0, 8000, 0)."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    r_r = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}/reintegro",
        json={"version": 1, "monto": "1000", "repartir": False},
    )
    assert r_r.status_code == 200, r_r.text

    usar_usuario(monkeypatch, esc["beto"])
    r = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r.status_code == 200, r.text
    ana_n, beto_n = _nums(sdb, esc)
    assert ana_n == (D("-11000.00"), D("3000.00"), CERO, D("8000.00"), CERO)
    assert beto_n == (CERO, D("4000.00"), CERO, CERO, D("4000.00"))

    usar_usuario(monkeypatch, esc["ana"])
    det = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}").json()
    compra_nueva = sdb.get(Transaccion, UUID(det["mi_anotacion"]["transaccion_id"]))
    assert reintegro_de_compra(sdb, compra_nueva)["monto"] == "1000.00"
    verificar_ambos(sdb, esc)


def test_to4_gasto_suelto_enganchado_queda_intacto_y_falta_pago(sdb, monkeypatch):
    """TO4: Cena enganchada a gasto suelto 9000; Beto cambia a 12000 -> Ana falta_pago y suelto igual."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    suelto = crear_gasto_suelto(sdb, esc["ana"], esc["banco"], esc["cats"], "9000")
    cena = _cena_9000(esc, mi_pago={"transaccion_id": str(suelto.id)})
    assert _nums(sdb, esc)[0] == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)

    usar_usuario(monkeypatch, esc["beto"])
    r = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r.status_code == 200, r.text
    ana_n, beto_n = _nums(sdb, esc)
    assert ana_n == (D("-9000.00"), D("9000.00"), CERO, D("8000.00"), CERO)
    assert beto_n == (CERO, D("4000.00"), CERO, CERO, D("4000.00"))
    sdb.expire_all()
    assert sdb.get(Transaccion, suelto.id).anotacion_division_id is None
    usar_usuario(monkeypatch, esc["ana"])
    det = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}").json()
    assert det["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    verificar_ambos(sdb, esc)


def test_to5_compra_prepagada_no_frena_al_otro(sdb, monkeypatch):
    """TO5: Cena con Visa en 3 cuotas prepagadas; Beto cambia total -> no frena, prepago queda y falta_pago."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"tarjeta_id": str(esc["visa"].id), "cuotas": 3})
    compra = sdb.get(Transaccion, UUID(cena["mi_anotacion"]["transaccion_id"]))
    cuotas_service.prepagar_grupo(
        sdb, compra.grupo_cuotas_id, esc["ana"].id, esc["banco"].id, commit=True
    )

    usar_usuario(monkeypatch, esc["beto"])
    r = esc["api"].put(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}",
        json={
            "version": 1, "descripcion": "Cena", "total": "12000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r.status_code == 200, r.text
    usar_usuario(monkeypatch, esc["ana"])
    det = esc["api"].get(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}").json()
    assert det["mi_anotacion"]["estado"] == ANOTACION_FALTA_PAGO
    # El prepago (-9000) sigue en Banco de Ana.
    ana_n, beto_n = _nums(sdb, esc)
    assert ana_n[0] == D("-9000.00") and ana_n[3] == D("8000.00")
    assert beto_n == (CERO, D("4000.00"), CERO, CERO, D("4000.00"))
    verificar_ambos(sdb, esc)


def test_to6_beto_elimina_y_restaura_cena(sdb, monkeypatch):
    """TO6: Beto elimina y restaura Cena -> los dos vuelven igual que al principio."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    cena = _cena_9000(esc, mi_pago={"cuenta_id": str(esc["banco"].id)})
    inicial = _nums(sdb, esc)
    assert inicial == (
        (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO),
        (CERO, D("3000.00"), CERO, CERO, D("3000.00")),
    )

    usar_usuario(monkeypatch, esc["beto"])
    r_del = esc["api"].delete(f"/division/grupos/{esc['gid']}/gastos/{cena['id']}?version=1")
    assert r_del.status_code == 200, r_del.text
    assert _nums(sdb, esc) == ((CERO,) * 5, (CERO,) * 5)
    verificar_ambos(sdb, esc)

    r_res = esc["api"].post(
        f"/division/grupos/{esc['gid']}/gastos/{cena['id']}/restaurar", json={"version": 2}
    )
    assert r_res.status_code == 200, r_res.text
    assert _nums(sdb, esc) == inicial
    verificar_ambos(sdb, esc)


def test_to7_retorno_falta_pago_congelada_e_inactivo(sdb, monkeypatch):
    """sincronizar_gasto devuelve solo quienes pasan a falta_pago; saltea congeladas e inactivos."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    gid = UUID(esc["gid"])
    cena = _cena_9000(
        esc,
        mis_pagos=[
            {"cuenta_id": str(esc["banco"].id), "monto": "6000"},
            {"tarjeta_id": str(esc["visa"].id), "cuotas": 1, "monto": "3000"},
        ],
    )
    gasto = sdb.get(GastoDivision, UUID(cena["id"]))
    grupo = sdb.get(GrupoDivision, gid)

    # Beto cambia total y pagador a 12000 y llama sincronizar_gasto: Ana pasa a falta_pago (va en lista).
    gasto.total = D("12000.00")
    pag = sdb.scalar(
        select(PagadorGastoDivision).where(
            PagadorGastoDivision.gasto_id == gasto.id,
            PagadorGastoDivision.participante_id == UUID(esc["pids"]["Ana"]),
        )
    )
    pag.monto = D("12000.00")
    sdb.flush()
    pasaron = sincronizar_gasto(sdb, grupo, gasto, usuario_pago_id=esc["beto"].id)
    assert [p.id for p in pasaron] == [UUID(esc["pids"]["Ana"])]

    # Segunda sincronización cuando Ana ya está en falta_pago -> lista vacía.
    pasaron2 = sincronizar_gasto(sdb, grupo, gasto, usuario_pago_id=esc["beto"].id)
    assert pasaron2 == []

    # Congelada: no se toca aunque el gasto se borre o cambie.
    anot_beto = sdb.scalar(
        select(AnotacionDivision).where(
            AnotacionDivision.gasto_id == gasto.id,
            AnotacionDivision.participante_id == UUID(esc["pids"]["Beto"]),
        )
    )
    tx_antes = anot_beto.movimiento_deuda_id
    anot_beto.congelada = True
    sdb.flush()
    gasto.borrado_en = gasto.fecha_creacion
    sincronizar_gasto(sdb, grupo, gasto, usuario_pago_id=esc["ana"].id)
    sdb.refresh(anot_beto)
    assert anot_beto.movimiento_deuda_id == tx_antes

    # Inactivo: no se sincroniza ni siquiera cuando el gasto donde participaba se borra.
    anot_beto.congelada = False
    beto_p = sdb.get(ParticipanteDivision, UUID(esc["pids"]["Beto"]))
    beto_p.activo = False
    sdb.flush()
    sincronizar_gasto(sdb, grupo, gasto, usuario_pago_id=esc["ana"].id)
    sdb.refresh(anot_beto)
    assert anot_beto.movimiento_deuda_id == tx_antes


def test_az5_cuarenta_corridas_entre_ana_y_beto(sdb, monkeypatch):
    """AZ5: 40 corridas de 30 operaciones al azar por Ana o Beto; invariantes y cero frenos ajenos."""
    rng = random.Random(SEMILLA_AZ5)
    for corrida in range(CORRIDAS_AZ5):
        esc = armar_escenario_compartido(sdb, monkeypatch)
        api, gid, pids = esc["api"], esc["gid"], esc["pids"]
        aprueba = False
        grupo_ver = 1
        gastos_vivos: dict[str, dict] = {}
        gastos_borrados: dict[str, dict] = {}
        pases_vivos: dict[str, dict] = {}
        pases_borrados: dict[str, dict] = {}

        for op_idx in range(OPS_AZ5):
            quien_nom = rng.choice(["Ana", "Beto"])
            quien_u = esc["ana"] if quien_nom == "Ana" else esc["beto"]
            banco_u = esc["banco"] if quien_nom == "Ana" else esc["banco_beto"]
            visa_u = esc["visa"] if quien_nom == "Ana" else esc["visa_beto"]
            usar_usuario(monkeypatch, quien_u)

            acciones = ["alta_gasto", "alta_gasto", "alta_pase"]
            if quien_nom == "Ana":
                acciones.append("toggle_aprueba")
            firmes = [k for k, v in gastos_vivos.items() if v["estado"] == "firme"]
            dudas = [k for k, v in gastos_vivos.items() if v["estado"] == "en_duda"]
            pends = [k for k, v in gastos_vivos.items() if v["estado"] == "pendiente"]
            if gastos_vivos:
                acciones.extend(["editar_gasto", "eliminar_gasto"])
            if firmes:
                acciones.append("objetar")
            if dudas:
                acciones.append("resolver")
            if pends and quien_nom == "Ana":
                acciones.append("aprobar")
            if gastos_borrados:
                acciones.append("restaurar_gasto")
            if pases_vivos:
                acciones.extend(["eliminar_pase", "confirmar_pase", "rechazar_pase"])
            if pases_borrados:
                acciones.append("restaurar_pase")

            accion = rng.choice(acciones)
            if accion == "toggle_aprueba":
                aprueba = not aprueba
                r = api.patch(
                    f"/division/grupos/{gid}",
                    json={"version": grupo_ver, "aprueba_dueno": aprueba},
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                grupo_ver = r.json()["version"]

            elif accion == "alta_gasto":
                total = (Decimal(rng.randint(30000, 200000)) / Decimal("100")).quantize(CENTAVO)
                pag_nom = rng.choice(["Ana", "Beto", "Caro"])
                fecha = (HOY - timedelta(days=rng.randint(0, 10))).isoformat()
                cuerpo: dict = {
                    "descripcion": f"G{corrida}_{op_idx}",
                    "total": str(total),
                    "fecha": fecha,
                    "pagadores": [{"participante_id": pids[pag_nom]}],
                }
                if pag_nom == quien_nom:
                    modo_p = rng.choice(["banco", "dos", "nada", "anotar_false"])
                    if modo_p == "banco":
                        cuerpo["mi_pago"] = {"cuenta_id": str(banco_u.id)}
                    elif modo_p == "dos":
                        m1 = (total * D("0.6")).quantize(CENTAVO)
                        m2 = (total - m1).quantize(CENTAVO)
                        cuerpo["mis_pagos"] = [
                            {"cuenta_id": str(banco_u.id), "monto": str(m1)},
                            {"tarjeta_id": str(visa_u.id), "cuotas": 1, "monto": str(m2)},
                        ]
                    elif modo_p == "anotar_false":
                        cuerpo["anotar"] = False
                r = post_gasto(api, gid, cuerpo)
                assert r.status_code == 201, (corrida, op_idx, r.text)
                gd = r.json()
                gastos_vivos[gd["id"]] = {
                    "version": gd["version"], "estado": gd["estado"],
                    "duda_por": gd["duda"]["participante_id"] if gd["duda"] else None,
                    "pag_nom": pag_nom, "fecha": fecha, "dos": "mis_pagos" in cuerpo,
                }

            elif accion == "editar_gasto":
                gid_g = rng.choice(list(gastos_vivos))
                info = gastos_vivos[gid_g]
                total = (Decimal(rng.randint(30000, 200000)) / Decimal("100")).quantize(CENTAVO)
                pag_nom = rng.choice(["Ana", "Beto", "Caro"])
                cuerpo = {
                    "version": info["version"],
                    "descripcion": f"E{corrida}_{op_idx}",
                    "total": str(total),
                    "fecha": info["fecha"],
                    "pagadores": [{"participante_id": pids[pag_nom]}],
                }
                if pag_nom == quien_nom and rng.random() < 0.7:
                    cuerpo["mi_pago"] = {"cuenta_id": str(banco_u.id)}
                r = api.put(f"/division/grupos/{gid}/gastos/{gid_g}", json=cuerpo)
                # Solo se permiten errores propios de quien hace la acción (ej. sus propios mis_pagos).
                if r.status_code == 400:
                    assert info["pag_nom"] == quien_nom and info["dos"], (corrida, op_idx, r.text)
                    assert mensaje_error(r) == errores.MEDIOS_NO_SUMAN
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)
                    gd = r.json()
                    gastos_vivos[gid_g].update({
                        "version": gd["version"], "estado": gd["estado"],
                        "pag_nom": pag_nom, "dos": False if "mi_pago" in cuerpo else info["dos"],
                    })

            elif accion == "objetar":
                gid_g = rng.choice(firmes)
                info = gastos_vivos[gid_g]
                r = api.post(
                    f"/division/grupos/{gid}/gastos/{gid_g}/objetar",
                    json={"version": info["version"], "motivo": "Revisar"},
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                gd = r.json()
                info.update({"version": gd["version"], "estado": gd["estado"], "duda_por": pids[quien_nom]})

            elif accion == "resolver":
                gid_g = rng.choice(dudas)
                info = gastos_vivos[gid_g]
                como = "queda" if quien_nom != "Ana" else rng.choice(["queda", "eliminar"])
                if quien_nom != "Ana" and info["duda_por"] != pids[quien_nom]:
                    r = api.post(
                        f"/division/grupos/{gid}/gastos/{gid_g}/resolver",
                        json={"version": info["version"], "como": como},
                    )
                    assert (r.status_code, mensaje_error(r)) == (403, errores.RESUELVE_DUENO)
                    sdb.rollback()
                else:
                    r = api.post(
                        f"/division/grupos/{gid}/gastos/{gid_g}/resolver",
                        json={"version": info["version"], "como": como},
                    )
                    assert r.status_code == 200, (corrida, op_idx, r.text)
                    gd = r.json()
                    info.update({"version": gd["version"], "estado": gd["estado"], "duda_por": None})
                    if como == "eliminar":
                        gastos_borrados[gid_g] = gastos_vivos.pop(gid_g)

            elif accion == "aprobar":
                gid_g = rng.choice(pends)
                info = gastos_vivos[gid_g]
                r = api.post(
                    f"/division/grupos/{gid}/gastos/{gid_g}/aprobar",
                    json={"version": info["version"]},
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                gd = r.json()
                info.update({"version": gd["version"], "estado": gd["estado"]})

            elif accion == "eliminar_gasto":
                gid_g = rng.choice(list(gastos_vivos))
                info = gastos_vivos.pop(gid_g)
                r = api.delete(f"/division/grupos/{gid}/gastos/{gid_g}?version={info['version']}")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                info["version"] = r.json()["version"]
                gastos_borrados[gid_g] = info

            elif accion == "restaurar_gasto":
                gid_g = rng.choice(list(gastos_borrados))
                info = gastos_borrados.pop(gid_g)
                r = api.post(
                    f"/division/grupos/{gid}/gastos/{gid_g}/restaurar",
                    json={"version": info["version"]},
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                gd = r.json()
                info["version"] = gd["version"]
                info["estado"] = gd["estado"]
                gastos_vivos[gid_g] = info

            elif accion == "alta_pase":
                de_n, a_n = rng.sample(["Ana", "Beto", "Caro"], 2)
                cuerpo = {
                    "de_id": pids[de_n], "a_id": pids[a_n],
                    "monto": str((Decimal(rng.randint(10000, 90000)) / Decimal("100")).quantize(CENTAVO)),
                }
                if quien_nom in (de_n, a_n) and rng.random() < 0.7:
                    cuerpo["cuenta_id"] = str(banco_u.id)
                r = api.post(f"/division/grupos/{gid}/pases", json=cuerpo)
                assert r.status_code == 201, (corrida, op_idx, r.text)
                ps = r.json()
                pases_vivos[ps["id"]] = {"a_nom": a_n}

            elif accion == "confirmar_pase":
                pid_p = rng.choice(list(pases_vivos))
                a_n = pases_vivos[pid_p]["a_nom"]
                puede = (a_n == quien_nom) or (quien_nom == "Ana" and a_n == "Caro")
                cuerpo = {"cuenta_id": str(banco_u.id)} if (a_n == quien_nom and rng.random() < 0.7) else {}
                r = api.post(f"/division/grupos/{gid}/pases/{pid_p}/confirmar", json=cuerpo)
                if not puede:
                    assert (r.status_code, mensaje_error(r)) == (403, errores.PASE_LO_CONFIRMA)
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)

            elif accion == "rechazar_pase":
                pid_p = rng.choice(list(pases_vivos))
                a_n = pases_vivos[pid_p]["a_nom"]
                puede = (a_n == quien_nom) or (quien_nom == "Ana" and a_n == "Caro")
                r = api.post(f"/division/grupos/{gid}/pases/{pid_p}/rechazar")
                if not puede:
                    assert (r.status_code, mensaje_error(r)) == (403, errores.PASE_LO_CONFIRMA)
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)

            elif accion == "eliminar_pase":
                pid_p = rng.choice(list(pases_vivos))
                info_p = pases_vivos.pop(pid_p)
                r = api.delete(f"/division/grupos/{gid}/pases/{pid_p}")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                pases_borrados[pid_p] = info_p

            elif accion == "restaurar_pase":
                pid_p = rng.choice(list(pases_borrados))
                info_p = pases_borrados.pop(pid_p)
                r = api.post(f"/division/grupos/{gid}/pases/{pid_p}/restaurar")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                pases_vivos[pid_p] = info_p

            verificar_ambos(sdb, esc)
