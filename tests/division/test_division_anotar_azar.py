"""
7.14 D2 parte 1 — Propiedades al azar con semilla fija (AZ1): 40 corridas de 30 operaciones.

Mezcla alta, edición, eliminar y restaurar gastos y pases, con y sin mi_pago, ARS y USD,
1 a 6 cuotas, dos pagadores e invitado (no_paga). Verifica invariantes tras cada operación y,
al final, que el gasto total (devengado + futuro) iguala la suma de Q de gastos activos y que
eliminando todo no quedan transacciones creadas ni deudas del grupo y los saldos vuelven a 0.
La parte 2 suma reintegros (repartidos y sin repartir) y AZ2: 40 grupos al azar borrados dejando
lo anotado (ningún número cambia, y después se puede eliminar todo) y otros 40 sacándolo.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from app.models.deuda import Deuda
from app.models.division import AnotacionDivision, GastoDivision, ParteGastoDivision
from app.models.transaccion import Transaccion
from app.models.usuario import Moneda
from app.services.definiciones_service import condicion_gasto
from app.services.division import errores
from tests.division.ayuda_anotar import (
    CENTAVO,
    CERO,
    HOY,
    armar_escenario,
    gasto_total,
    ingreso_total,
    post_gasto,
    resumen,
    saldo_cuenta,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import mensaje_error

SEMILLA = 20261223
SEMILLA_BORRAR = 20261224
SEMILLA_ELIGE = 20261225
FRENOS_AL_EDITAR = {
    errores.REINTEGRO_DE_OTRO, errores.REINTEGRO_GRANDE, errores.PAGO_CON_REINTEGRO,
    errores.REINTEGRO_YA_USADO, errores.GRUPO_SIN_ANOTAR,
}
FRENOS_SIN_REPARTIR = {errores.REINTEGRO_SIN_PAGO}
FRENOS_PERDON = {errores.SIN_DEUDA, errores.PERDON_GRANDE}
CORRIDAS = 40
OPS_POR_CORRIDA = 30
HOY_FUTURO = date(2028, 12, 31)


def _monto_azar(rng: random.Random) -> str:
    return str((Decimal(rng.randint(10000, 300000)) / Decimal("100")).quantize(CENTAVO))


def _partes_azar(rng: random.Random, pids: dict[str, str]) -> list[dict]:
    todos = [pids["Ana"], pids["Beto"], pids["Caro"]]
    elegidos = rng.sample(todos, rng.choice([2, 3]))
    if rng.random() < 0.2 and len(elegidos) == 3:
        inv = rng.choice(elegidos)
        return [{"participante_id": pid, "no_paga": pid == inv} for pid in elegidos]
    return [{"participante_id": pid} for pid in elegidos]


def _pagadores_azar(
    rng: random.Random, pids: dict[str, str], total: Decimal
) -> tuple[list[dict], bool]:
    if rng.random() < 0.25:
        mitad = (total * Decimal(rng.randint(15, 85)) / Decimal("100")).quantize(CENTAVO)
        resto = (total - mitad).quantize(CENTAVO)
        otro = rng.choice([pids["Beto"], pids["Caro"]])
        return (
            [
                {"participante_id": pids["Ana"], "monto": str(mitad)},
                {"participante_id": otro, "monto": str(resto)},
            ],
            True,
        )
    quien = rng.choice(["Ana", "Beto", "Caro"])
    return [{"participante_id": pids[quien]}], (quien == "Ana")


def _mi_pago_azar(rng: random.Random, esc: dict, moneda: str, con_pago: bool) -> dict | None:
    if not con_pago:
        return None
    if moneda == "USD":
        return {"cuenta_id": str(esc["banco_usd"].id)}
    if rng.random() < 0.4:
        return {"tarjeta_id": str(esc["visa"].id), "cuotas": rng.randint(1, 6)}
    return {"cuenta_id": str(esc["banco"].id)}


def _suma_q_activos(db, grupo_id: UUID, ana_pid: UUID, moneda: Moneda) -> Decimal:
    val = db.scalar(
        select(func.coalesce(func.sum(ParteGastoDivision.monto - ParteGastoDivision.reintegro), 0))
        .join(GastoDivision, ParteGastoDivision.gasto_id == GastoDivision.id)
        .where(
            GastoDivision.grupo_id == grupo_id,
            GastoDivision.borrado_en.is_(None),
            GastoDivision.estado == "firme",
            GastoDivision.moneda == moneda,
            ParteGastoDivision.participante_id == ana_pid,
        )
    )
    return Decimal(str(val or 0)).quantize(CENTAVO)


def _reintegros_mios(
    db, grupo_id: UUID, ana_pid: UUID, moneda: Moneda
) -> tuple[Decimal, Decimal]:
    """Lo que me quedé de reintegros: (baja mi gasto, hasta mi parte; lo de más es ingreso)."""
    compra = aliased(Transaccion)
    filas = db.execute(
        select(Transaccion.monto, func.coalesce(ParteGastoDivision.monto - ParteGastoDivision.reintegro, 0))
        .join(compra, Transaccion.reintegro_de_id == compra.id)
        .join(AnotacionDivision, compra.anotacion_division_id == AnotacionDivision.id)
        .join(GastoDivision, AnotacionDivision.gasto_id == GastoDivision.id)
        .outerjoin(ParteGastoDivision, and_(
            ParteGastoDivision.gasto_id == GastoDivision.id,
            ParteGastoDivision.participante_id == ana_pid,
        ))
        .where(
            AnotacionDivision.grupo_id == grupo_id,
            Transaccion.tipo_espejo == "reintegro",
            Transaccion.es_cuota_hija.is_(False),
            Transaccion.moneda == moneda,
            GastoDivision.reintegro_participante_id.is_distinct_from(ana_pid),
        )
    ).all()
    pares = [(-Decimal(str(m)), Decimal(str(q))) for m, q in filas]
    baja = sum((min(m, q) for m, q in pares), CERO)
    de_mas = sum((max(m - q, CERO) for m, q in pares), CERO)
    return baja.quantize(CENTAVO), de_mas.quantize(CENTAVO)


def _operar_al_azar(
    db, esc: dict, rng: random.Random, corrida: int, cantidad: int
) -> tuple[dict[str, dict], list[str]]:
    """Hace operaciones al azar en el grupo; verifica los invariantes después de cada una."""
    api, ana, gid, pids = esc["api"], esc["ana"], esc["gid"], esc["pids"]
    gastos_vivos: dict[str, dict] = {}
    gastos_borrados: dict[str, dict] = {}
    pases_vivos: list[str] = []
    pases_borrados: list[str] = []

    for op_idx in range(cantidad):
        acciones = ["alta_gasto", "alta_gasto", "alta_pase"]
        if gastos_vivos:
            acciones.extend(["editar_gasto", "eliminar_gasto", "reintegro", "sin_reintegro"])
        if gastos_borrados:
            acciones.append("restaurar_gasto")
        if pases_vivos:
            acciones.append("eliminar_pase")
        if pases_borrados:
            acciones.append("restaurar_pase")
        accion = rng.choice(acciones)

        if accion == "alta_gasto":
            moneda = rng.choice(["ARS", "ARS", "USD"])
            total_str = _monto_azar(rng)
            total = Decimal(total_str)
            pagadores, ana_paga = _pagadores_azar(rng, pids, total)
            fecha = (HOY - timedelta(days=rng.randint(0, 15))).isoformat()
            con_pago = ana_paga and rng.random() < 0.8
            cuerpo = {
                "descripcion": f"G{corrida}_{op_idx}",
                "total": total_str,
                "moneda": moneda,
                "fecha": fecha,
                "pagadores": pagadores,
                "partes": _partes_azar(rng, pids),
            }
            if con_pago:
                cuerpo["mi_pago"] = _mi_pago_azar(rng, esc, moneda, True)
            r = post_gasto(api, gid, cuerpo)
            assert r.status_code == 201, (corrida, op_idx, r.text)
            gd = r.json()
            gastos_vivos[gd["id"]] = {
                "version": gd["version"],
                "moneda": moneda,
                "cuerpo": cuerpo,
                "ana_paga": ana_paga,
                "reintegro": False,
            }

        elif accion == "editar_gasto":
            gasto_id = rng.choice(list(gastos_vivos))
            info = gastos_vivos[gasto_id]
            moneda = info["moneda"]
            total_str = _monto_azar(rng)
            total = Decimal(total_str)
            pagadores, ana_paga = _pagadores_azar(rng, pids, total)
            cuerpo = {
                "version": info["version"],
                "descripcion": f"E{corrida}_{op_idx}",
                "total": total_str,
                "moneda": moneda,
                "fecha": info["cuerpo"]["fecha"],
                "pagadores": pagadores,
                "partes": _partes_azar(rng, pids),
            }
            if ana_paga and rng.random() < 0.7:
                cuerpo["mi_pago"] = _mi_pago_azar(rng, esc, moneda, True)
            elif not ana_paga:
                pass
            r = api.put(f"/division/grupos/{gid}/gastos/{gasto_id}", json=cuerpo)
            if info["reintegro"] and r.status_code == 400:
                assert mensaje_error(r) in FRENOS_AL_EDITAR, (corrida, op_idx, r.text)
                db.rollback()
                verificar_invariantes_grupo(db, ana.id, gid)
                continue
            assert r.status_code == 200, (corrida, op_idx, r.text)
            gd = r.json()
            gastos_vivos[gasto_id] = {
                "version": gd["version"],
                "moneda": moneda,
                "cuerpo": cuerpo,
                "ana_paga": ana_paga,
                "reintegro": info["reintegro"],
            }

        elif accion == "reintegro":
            gasto_id = rng.choice(list(gastos_vivos))
            info = gastos_vivos[gasto_id]
            detalle = api.get(f"/division/grupos/{gid}/gastos/{gasto_id}").json()
            quien = rng.choice(detalle["pagadores"])
            repartir = rng.random() < 0.6
            tope = int(Decimal(quien["monto"]) * 100)
            r = api.post(f"/division/grupos/{gid}/gastos/{gasto_id}/reintegro", json={
                "version": info["version"],
                "monto": str(Decimal(rng.randint(1, tope)) / 100),
                "repartir": repartir,
                "participante_id": quien["participante_id"],
                "fecha": (HOY - timedelta(days=rng.randint(0, 10))).isoformat(),
            })
            if not repartir and r.status_code == 400:
                assert mensaje_error(r) in FRENOS_SIN_REPARTIR, (corrida, op_idx, r.text)
                db.rollback()
            else:
                assert r.status_code == 200, (corrida, op_idx, r.text)
                info["version"], info["reintegro"] = r.json()["version"], True

        elif accion == "sin_reintegro":
            gasto_id = rng.choice(list(gastos_vivos))
            info = gastos_vivos[gasto_id]
            r = api.delete(
                f"/division/grupos/{gid}/gastos/{gasto_id}/reintegro?version={info['version']}"
            )
            assert r.status_code == 200 and r.json()["reintegro"] is None, (corrida, op_idx, r.text)
            info["version"], info["reintegro"] = r.json()["version"], False

        elif accion == "eliminar_gasto":
            gasto_id = rng.choice(list(gastos_vivos))
            info = gastos_vivos.pop(gasto_id)
            r = api.delete(f"/division/grupos/{gid}/gastos/{gasto_id}?version={info['version']}")
            assert r.status_code == 200, (corrida, op_idx, r.text)
            info["version"] = r.json()["version"]
            gastos_borrados[gasto_id] = info

        elif accion == "restaurar_gasto":
            gasto_id = rng.choice(list(gastos_borrados))
            info = gastos_borrados.pop(gasto_id)
            r = api.post(
                f"/division/grupos/{gid}/gastos/{gasto_id}/restaurar",
                json={"version": info["version"]},
            )
            assert r.status_code == 200, (corrida, op_idx, r.text)
            info["version"] = r.json()["version"]
            gastos_vivos[gasto_id] = info

        elif accion == "alta_pase":
            moneda = rng.choice(["ARS", "ARS", "USD"])
            de_nom, a_nom = rng.sample(["Ana", "Beto", "Caro"], 2)
            cuerpo = {
                "de_id": pids[de_nom],
                "a_id": pids[a_nom],
                "monto": _monto_azar(rng),
                "moneda": moneda,
                "fecha": (HOY - timedelta(days=rng.randint(0, 10))).isoformat(),
            }
            if "Ana" in (de_nom, a_nom) and rng.random() < 0.7:
                cuerpo["cuenta_id"] = str(
                    esc["banco"].id if moneda == "ARS" else esc["banco_usd"].id
                )
            r = api.post(f"/division/grupos/{gid}/pases", json=cuerpo)
            assert r.status_code == 201, (corrida, op_idx, r.text)
            pases_vivos.append(r.json()["id"])

        elif accion == "eliminar_pase":
            pid_pase = rng.choice(pases_vivos)
            pases_vivos.remove(pid_pase)
            r = api.delete(f"/division/grupos/{gid}/pases/{pid_pase}")
            assert r.status_code == 200, (corrida, op_idx, r.text)
            pases_borrados.append(pid_pase)

        elif accion == "restaurar_pase":
            pid_pase = rng.choice(pases_borrados)
            pases_borrados.remove(pid_pase)
            r = api.post(f"/division/grupos/{gid}/pases/{pid_pase}/restaurar")
            assert r.status_code == 200, (corrida, op_idx, r.text)
            pases_vivos.append(pid_pase)

        verificar_invariantes_grupo(db, ana.id, gid)
    return gastos_vivos, pases_vivos


def test_az1_cuarenta_corridas_de_treinta_operaciones(sdb, monkeypatch):
    """AZ1: 40 corridas x 30 operaciones aleatorias con semilla fija cumplen todos los invariantes."""
    rng = random.Random(SEMILLA)

    for corrida in range(CORRIDAS):
        esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
        api, ana, gid, pids = esc["api"], esc["ana"], esc["gid"], esc["pids"]
        ana_pid = UUID(pids["Ana"])
        gastos_vivos, pases_vivos = _operar_al_azar(sdb, esc, rng, corrida, OPS_POR_CORRIDA)

        # Completamos los pagos faltantes de los gastos vivos donde pagó Ana para comprobar gasto == suma(Q).
        for gasto_id, info in list(gastos_vivos.items()):
            if info["ana_paga"] and "mi_pago" not in info["cuerpo"]:
                moneda = info["moneda"]
                cuerpo = {
                    **info["cuerpo"],
                    "version": info["version"],
                    "mi_pago": {
                        "cuenta_id": str(esc["banco"].id if moneda == "ARS" else esc["banco_usd"].id)
                    },
                }
                r = api.put(f"/division/grupos/{gid}/gastos/{gasto_id}", json=cuerpo)
                assert r.status_code == 200, r.text
                info["version"] = r.json()["version"]
                info["cuerpo"] = cuerpo

        verificar_invariantes_grupo(sdb, ana.id, gid)
        for moneda in (Moneda.ARS, Moneda.USD):
            gasto_hoy_mas_futuro = gasto_total(sdb, ana.id, moneda=moneda, hoy=HOY_FUTURO)
            baja, de_mas = _reintegros_mios(sdb, UUID(gid), ana_pid, moneda)
            suma_q = _suma_q_activos(sdb, UUID(gid), ana_pid, moneda) - baja
            assert ingreso_total(sdb, ana.id, moneda=moneda, hoy=HOY_FUTURO) == de_mas, corrida
            assert gasto_hoy_mas_futuro == suma_q, (
                f"Corrida {corrida} {moneda.value}: gasto={gasto_hoy_mas_futuro} != Q={suma_q}"
            )
            # Confirmamos consistencia entre devengado + futuro y gasto total futuro.
            devengado = gasto_total(sdb, ana.id, moneda=moneda, hoy=HOY)
            futuro = Decimal(
                str(
                    sdb.scalar(
                        select(func.coalesce(func.sum(Transaccion.monto), 0)).where(
                            condicion_gasto(ana.id, moneda=moneda, hoy=HOY_FUTURO),
                            Transaccion.fecha > HOY,
                        )
                    )
                    or 0
                )
            ).quantize(CENTAVO)
            assert (devengado + futuro).quantize(CENTAVO) == suma_q

        # Eliminando todos los gastos y pases vivos, no queda ninguna tx ni deuda y los saldos vuelven a 0.
        for gasto_id, info in list(gastos_vivos.items()):
            r = api.delete(f"/division/grupos/{gid}/gastos/{gasto_id}?version={info['version']}")
            assert r.status_code == 200, r.text
        for pid_pase in list(pases_vivos):
            r = api.delete(f"/division/grupos/{gid}/pases/{pid_pase}")
            assert r.status_code == 200, r.text

        verificar_invariantes_grupo(sdb, ana.id, gid)
        assert sdb.scalar(select(func.count(Transaccion.id)).where(Transaccion.usuario_id == ana.id)) == 0
        assert sdb.scalar(select(func.count(Deuda.id)).where(Deuda.usuario_id == ana.id)) == 0
        assert saldo_cuenta(sdb, esc["banco"].id) == CERO
        assert saldo_cuenta(sdb, esc["banco_usd"].id) == CERO


def _todos_los_numeros(db, esc: dict) -> dict:
    """Saldos, gasto e ingreso (a hoy y a futuro), Te deben y Debés en las dos monedas."""
    uid = esc["ana"].id
    res = resumen(db, uid)
    salida = {c: saldo_cuenta(db, esc[c].id) for c in ("banco", "banco_usd")}
    for moneda in (Moneda.ARS, Moneda.USD):
        for hoy in (HOY, HOY_FUTURO):
            salida["gasto", moneda.value, hoy] = gasto_total(db, uid, moneda=moneda, hoy=hoy)
            salida["ingreso", moneda.value, hoy] = ingreso_total(db, uid, moneda=moneda, hoy=hoy)
        for lado in ("te_deben", "debes"):
            salida[lado, moneda.value] = sum(
                (d.saldo for d in getattr(res, lado) if d.moneda == moneda.value), CERO
            )
    return salida


def test_az2_borrar_grupos_al_azar(sdb, monkeypatch):
    """AZ2: dejar no cambia ningún número y después todo se puede eliminar; sacar deja todo en 0."""
    rng = random.Random(SEMILLA_BORRAR)
    for corrida in range(CORRIDAS * 2):
        esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
        api, uid = esc["api"], esc["ana"].id
        en_cero = {clave: CERO for clave in _todos_los_numeros(sdb, esc)}
        _operar_al_azar(sdb, esc, rng, corrida, 12)
        antes = _todos_los_numeros(sdb, esc)
        detalle = api.get(f"/division/grupos/{esc['gid']}").json()
        dejar = corrida % 2 == 0
        r = api.delete(
            f"/division/grupos/{esc['gid']}?version={detalle['version']}"
            f"&anotado={'dejar' if dejar else 'sacar'}"
        )
        assert r.status_code == 204, (corrida, r.text)
        if dejar:
            assert _todos_los_numeros(sdb, esc) == antes, corrida
            deudas = sdb.scalars(select(Deuda.id).where(Deuda.usuario_id == uid)).all()
            anots = select(AnotacionDivision.transaccion_id).where(
                AnotacionDivision.usuario_id == uid, AnotacionDivision.gasto_id.is_not(None)
            )
            compras = [c for c in sdb.scalars(anots).all() if c is not None]
            pasos = [f"/deudas/{d}" for d in deudas] + [f"/transacciones/{c}" for c in compras]
            rng.shuffle(pasos)
            for paso in pasos:
                r = api.delete(paso)
                assert r.status_code in (200, 204), (corrida, paso, r.text)
        assert _todos_los_numeros(sdb, esc) == en_cero, corrida
        for modelo in (Transaccion, Deuda):
            assert sdb.scalar(
                select(func.count(modelo.id)).where(modelo.usuario_id == uid)
            ) == 0, (corrida, dejar)


def _verificar_gasto_no_negativo(db, usuario_id: UUID) -> None:
    """
    El gasto con todas las cuotas nunca queda por debajo de 0. No se mira mes por mes: el reintegro
    de una compra en cuotas baja el mes en que llega, como en cualquier compra (D2).
    """
    for moneda in (Moneda.ARS, Moneda.USD):
        assert gasto_total(db, usuario_id, moneda=moneda, hoy=HOY_FUTURO) >= CERO, moneda


def test_az3_eleccion_y_perdones_al_azar(sdb, monkeypatch):
    """AZ3: 40 corridas de 30 operaciones sumando perdones, mi-anotacion y cambios de preferencia."""
    rng = random.Random(SEMILLA_ELIGE)

    for corrida in range(CORRIDAS):
        esc = armar_escenario(sdb, monkeypatch, con_cuenta_usd=True)
        api, ana, gid, pids = esc["api"], esc["ana"], esc["gid"], esc["pids"]
        pref = "siempre"
        gastos_vivos: dict[str, dict] = {}
        gastos_borrados: dict[str, dict] = {}
        pases_vivos: list[str] = []
        pases_borrados: list[str] = []

        for op_idx in range(OPS_POR_CORRIDA):
            acciones = [
                "alta_gasto", "alta_gasto", "alta_pase", "alta_perdon", "cambiar_preferencia",
            ]
            if gastos_vivos:
                acciones.extend([
                    "editar_gasto", "eliminar_gasto", "reintegro", "sin_reintegro", "mi_anotacion",
                ])
            if gastos_borrados:
                acciones.append("restaurar_gasto")
            if pases_vivos:
                acciones.append("eliminar_pase")
            if pases_borrados:
                acciones.append("restaurar_pase")
            accion = rng.choice(acciones)

            if accion == "alta_gasto":
                moneda = rng.choice(["ARS", "ARS", "USD"])
                total_str = _monto_azar(rng)
                pagadores, ana_paga = _pagadores_azar(rng, pids, Decimal(total_str))
                fecha = (HOY - timedelta(days=rng.randint(0, 15))).isoformat()
                cuerpo: dict = {
                    "descripcion": f"G{corrida}_{op_idx}",
                    "total": total_str,
                    "moneda": moneda,
                    "fecha": fecha,
                    "pagadores": pagadores,
                    "partes": _partes_azar(rng, pids),
                }
                if pref != "nunca" and ana_paga and rng.random() < 0.7:
                    cuerpo["mi_pago"] = _mi_pago_azar(rng, esc, moneda, True)
                elif pref != "nunca" and rng.random() < 0.3:
                    cuerpo["anotar"] = rng.choice([True, False])
                r = post_gasto(api, gid, cuerpo)
                assert r.status_code == 201, (corrida, op_idx, r.text)
                gd = r.json()
                gastos_vivos[gd["id"]] = {
                    "version": gd["version"], "moneda": moneda, "cuerpo": cuerpo,
                    "ana_paga": ana_paga, "reintegro": False,
                }

            elif accion == "editar_gasto":
                gasto_id = rng.choice(list(gastos_vivos))
                info = gastos_vivos[gasto_id]
                moneda = info["moneda"]
                total_str = _monto_azar(rng)
                pagadores, ana_paga = _pagadores_azar(rng, pids, Decimal(total_str))
                cuerpo = {
                    "version": info["version"],
                    "descripcion": f"E{corrida}_{op_idx}",
                    "total": total_str,
                    "moneda": moneda,
                    "fecha": info["cuerpo"]["fecha"],
                    "pagadores": pagadores,
                    "partes": _partes_azar(rng, pids),
                }
                if pref != "nunca" and ana_paga and rng.random() < 0.6:
                    cuerpo["mi_pago"] = _mi_pago_azar(rng, esc, moneda, True)
                r = api.put(f"/division/grupos/{gid}/gastos/{gasto_id}", json=cuerpo)
                if r.status_code == 400 and mensaje_error(r) in FRENOS_AL_EDITAR:
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)
                    gd = r.json()
                    gastos_vivos[gasto_id] = {
                        "version": gd["version"], "moneda": moneda, "cuerpo": cuerpo,
                        "ana_paga": ana_paga, "reintegro": info["reintegro"],
                    }

            elif accion == "mi_anotacion":
                gasto_id = rng.choice(list(gastos_vivos))
                info = gastos_vivos[gasto_id]
                elegir = rng.choice([True, False])
                cuerpo = {"anotar": elegir}
                if elegir and info["ana_paga"] and rng.random() < 0.6:
                    cuerpo["mi_pago"] = _mi_pago_azar(rng, esc, info["moneda"], True)
                r = api.put(f"/division/grupos/{gid}/gastos/{gasto_id}/mi-anotacion", json=cuerpo)
                if r.status_code == 400 and mensaje_error(r) in (
                    errores.GRUPO_SIN_ANOTAR, errores.PAGO_CON_REINTEGRO, errores.REINTEGRO_YA_USADO
                ):
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)

            elif accion == "cambiar_preferencia":
                nuevo = rng.choice(["siempre", "preguntar", "nunca"])
                cuerpo = {"anotar": nuevo}
                if nuevo == "nunca":
                    cuerpo["anotado"] = "sacar"
                r = api.patch(f"/division/grupos/{gid}/mi-anotacion", json=cuerpo)
                assert r.status_code == 200, (corrida, op_idx, r.text)
                pref = nuevo

            elif accion == "alta_perdon":
                moneda = rng.choice(["ARS", "ARS", "USD"])
                de_nom, a_nom = rng.sample(["Ana", "Beto", "Caro"], 2)
                cuerpo = {
                    "de_id": pids[de_nom],
                    "a_id": pids[a_nom],
                    "moneda": moneda,
                    "fecha": (HOY - timedelta(days=rng.randint(0, 10))).isoformat(),
                    "familiar": rng.choice([True, False]),
                }
                if rng.random() < 0.5:
                    cuerpo["monto"] = _monto_azar(rng)
                r = api.post(f"/division/grupos/{gid}/perdones", json=cuerpo)
                if r.status_code == 400 and mensaje_error(r) in FRENOS_PERDON:
                    sdb.rollback()
                else:
                    assert r.status_code == 201, (corrida, op_idx, r.text)
                    pases_vivos.append(r.json()["id"])

            elif accion == "reintegro":
                gasto_id = rng.choice(list(gastos_vivos))
                info = gastos_vivos[gasto_id]
                detalle = api.get(f"/division/grupos/{gid}/gastos/{gasto_id}").json()
                quien = rng.choice(detalle["pagadores"])
                repartir = rng.random() < 0.6
                tope = int(Decimal(quien["monto"]) * 100)
                r = api.post(f"/division/grupos/{gid}/gastos/{gasto_id}/reintegro", json={
                    "version": info["version"],
                    "monto": str(Decimal(rng.randint(1, tope)) / 100),
                    "repartir": repartir,
                    "participante_id": quien["participante_id"],
                    "fecha": (HOY - timedelta(days=rng.randint(0, 10))).isoformat(),
                })
                if not repartir and r.status_code == 400:
                    assert mensaje_error(r) in FRENOS_SIN_REPARTIR, (corrida, op_idx, r.text)
                    sdb.rollback()
                else:
                    assert r.status_code == 200, (corrida, op_idx, r.text)
                    info["version"], info["reintegro"] = r.json()["version"], True

            elif accion == "sin_reintegro":
                gasto_id = rng.choice(list(gastos_vivos))
                info = gastos_vivos[gasto_id]
                r = api.delete(
                    f"/division/grupos/{gid}/gastos/{gasto_id}/reintegro?version={info['version']}"
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                info["version"], info["reintegro"] = r.json()["version"], False

            elif accion == "eliminar_gasto":
                gasto_id = rng.choice(list(gastos_vivos))
                info = gastos_vivos.pop(gasto_id)
                r = api.delete(f"/division/grupos/{gid}/gastos/{gasto_id}?version={info['version']}")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                info["version"] = r.json()["version"]
                gastos_borrados[gasto_id] = info

            elif accion == "restaurar_gasto":
                gasto_id = rng.choice(list(gastos_borrados))
                info = gastos_borrados.pop(gasto_id)
                r = api.post(
                    f"/division/grupos/{gid}/gastos/{gasto_id}/restaurar",
                    json={"version": info["version"]},
                )
                assert r.status_code == 200, (corrida, op_idx, r.text)
                info["version"] = r.json()["version"]
                gastos_vivos[gasto_id] = info

            elif accion == "alta_pase":
                moneda = rng.choice(["ARS", "ARS", "USD"])
                de_nom, a_nom = rng.sample(["Ana", "Beto", "Caro"], 2)
                cuerpo = {
                    "de_id": pids[de_nom], "a_id": pids[a_nom], "monto": _monto_azar(rng),
                    "moneda": moneda,
                    "fecha": (HOY - timedelta(days=rng.randint(0, 10))).isoformat(),
                }
                if pref != "nunca" and "Ana" in (de_nom, a_nom) and rng.random() < 0.7:
                    cuerpo["cuenta_id"] = str(
                        esc["banco"].id if moneda == "ARS" else esc["banco_usd"].id
                    )
                r = api.post(f"/division/grupos/{gid}/pases", json=cuerpo)
                assert r.status_code == 201, (corrida, op_idx, r.text)
                pases_vivos.append(r.json()["id"])

            elif accion == "eliminar_pase":
                pid_pase = rng.choice(pases_vivos)
                pases_vivos.remove(pid_pase)
                r = api.delete(f"/division/grupos/{gid}/pases/{pid_pase}")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                pases_borrados.append(pid_pase)

            elif accion == "restaurar_pase":
                pid_pase = rng.choice(pases_borrados)
                pases_borrados.remove(pid_pase)
                r = api.post(f"/division/grupos/{gid}/pases/{pid_pase}/restaurar")
                assert r.status_code == 200, (corrida, op_idx, r.text)
                pases_vivos.append(pid_pase)

            verificar_invariantes_grupo(sdb, ana.id, gid)
            _verificar_gasto_no_negativo(sdb, ana.id)
            if pref == "nunca":
                assert sdb.scalar(
                    select(func.count(Transaccion.id)).where(
                        Transaccion.usuario_id == ana.id,
                        Transaccion.anotacion_division_id.is_not(None),
                    )
                ) == 0
                assert sdb.scalar(
                    select(func.count(Deuda.id)).where(
                        Deuda.usuario_id == ana.id, Deuda.grupo_division_id == UUID(gid)
                    )
                ) == 0
