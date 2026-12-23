"""
7.14 D2 (elige, E1) — Perdonar una deuda dentro del grupo, toda o una parte (PE1-PE10).
"""
from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import func, select

from app.core.reglas_texto_web import problemas_texto_web
from app.models.billetera import EstadoBilletera
from app.models.deuda import ROL_COBRADO, ROL_DEVUELTO, ROL_PERDON, Deuda, MovimientoDeuda
from app.models.division import AnotacionDivision, EventoDivision, PaseDivision
from app.models.subcategoria import Subcategoria
from app.models.transaccion import Transaccion
from app.services import analisis_deudas, historial_service
from app.services.deudas.perdon import perdonar as perdonar_deuda_comun
from app.services.deudas.te_deben import prestar
from app.services.division import errores
from app.services.division.textos import texto_evento
from tests.division.ayuda_anotar import (
    CERO,
    D,
    HOY,
    armar_escenario,
    cargar_cena,
    cargar_nafta,
    cargar_pase,
    foto,
    numeros,
    post_gasto,
    verificar_invariantes_grupo,
)
from tests.division.ayuda_grupos import crear_grupo_base, ids_personas, mensaje_error


def _cena_9000(esc: dict) -> dict:
    return cargar_cena(esc, total="9000")


def _nafta_6000(esc: dict) -> dict:
    r = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Nafta",
            "total": "6000",
            "pagadores": [{"participante_id": esc["pids"]["Beto"]}],
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _perdon(
    esc: dict, de: str, a: str, headers: dict | None = None, gid: str | None = None, **extra
):
    cuerpo = {"de_id": esc["pids"][de], "a_id": esc["pids"][a], **extra}
    return esc["api"].post(
        f"/division/grupos/{gid or esc['gid']}/perdones", json=cuerpo, headers=headers or {}
    )


def _subcat_nombre(sdb, subcat_id) -> str | None:
    if subcat_id is None:
        return None
    sub = sdb.get(Subcategoria, subcat_id)
    return sub.nombre if sub is not None else None


def test_pe1_perdonar_todo_lo_que_debe_beto(sdb, monkeypatch):
    """PE1: Cena 9000 -> (-9000, 3000, 0, 6000, 0); Ana perdona a Beto sin monto -> 3000."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r = _perdon(esc, "Beto", "Ana")
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["tipo"], body["estado"], body["monto"]) == ("perdon", "confirmado", "3000.00")
    assert body["mi_anotacion"]["estado"] == "anotado"
    assert numeros(sdb, esc) == (D("-9000.00"), D("6000.00"), CERO, D("3000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    tx_p = sdb.get(Transaccion, UUID(body["mi_anotacion"]["transaccion_id"]))
    assert tx_p is not None and tx_p.rol_deuda == ROL_PERDON
    assert tx_p.descripcion == "Le perdonaste a Beto (Viaje)"
    assert _subcat_nombre(sdb, tx_p.subcategoria_id) == "Regalos"
    tx_c = sdb.execute(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == tx_p.anotacion_division_id,
            Transaccion.rol_deuda == ROL_COBRADO,
        )
    ).scalar_one()
    assert tx_c.descripcion == "Cierre de lo que te debía Beto (Viaje)"
    assert tx_c.categoria_id is None


def test_pe2_perdonar_parcial_y_despues_el_resto(sdb, monkeypatch):
    """PE2: perdona 1000 -> (-9000, 4000, 0, 5000, 0); sin monto -> 2000 y (-9000, 6000, 0, 3000, 0)."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)

    r1 = _perdon(esc, "Beto", "Ana", monto="1000")
    assert r1.status_code == 201 and r1.json()["monto"] == "1000.00"
    assert numeros(sdb, esc) == (D("-9000.00"), D("4000.00"), CERO, D("5000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r2 = _perdon(esc, "Beto", "Ana")
    assert r2.status_code == 201 and r2.json()["monto"] == "2000.00"
    assert numeros(sdb, esc) == (D("-9000.00"), D("6000.00"), CERO, D("3000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe3_frenos_monto_grande_sin_deuda_y_validaciones(sdb, monkeypatch):
    """PE3: 3000.01 -> PERDON_GRANDE; Ana a Beto -> SIN_DEUDA; nada cambió."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    antes = foto(sdb)

    r1 = _perdon(esc, "Beto", "Ana", monto="3000.01")
    assert (r1.status_code, mensaje_error(r1)) == (400, errores.PERDON_GRANDE)
    sdb.rollback()
    assert foto(sdb) == antes

    r2 = _perdon(esc, "Ana", "Beto")
    assert (r2.status_code, mensaje_error(r2)) == (400, errores.SIN_DEUDA)
    sdb.rollback()
    assert foto(sdb) == antes

    r3 = _perdon(esc, "Ana", "Ana")
    assert (r3.status_code, mensaje_error(r3)) == (400, errores.PASE_MISMA_PERSONA)
    r4 = _perdon(esc, "Beto", "Ana", fecha=(HOY + timedelta(days=1)).isoformat())
    assert (r4.status_code, mensaje_error(r4)) == (400, errores.FECHA_FUTURA)
    sdb.rollback()
    assert foto(sdb) == antes
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe4_eliminar_y_restaurar_perdon(sdb, monkeypatch):
    """PE4: eliminar vuelve a (-9000, 3000, 0, 6000, 0); restaurar vuelve a PE1 sin rechequear tope."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    p = _perdon(esc, "Beto", "Ana").json()
    assert numeros(sdb, esc) == (D("-9000.00"), D("6000.00"), CERO, D("3000.00"), CERO)

    r_del = esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{p['id']}")
    assert r_del.status_code == 200 and r_del.json()["eliminado_en"] is not None
    assert numeros(sdb, esc) == (D("-9000.00"), D("3000.00"), CERO, D("6000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r_res = esc["api"].post(f"/division/grupos/{esc['gid']}/pases/{p['id']}/restaurar")
    assert r_res.status_code == 200 and r_res.json()["eliminado_en"] is None
    assert numeros(sdb, esc) == (D("-9000.00"), D("6000.00"), CERO, D("3000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe5_me_perdonan_y_familiar_al_restaurar(sdb, monkeypatch):
    """PE5: Nafta 6000 -> (0, 2000, 0, 0, 2000); Beto perdona a Ana -> (0, 2000, 2000, 0, 0)."""
    esc = armar_escenario(sdb, monkeypatch)
    _nafta_6000(esc)
    assert numeros(sdb, esc) == (CERO, D("2000.00"), CERO, CERO, D("2000.00"))
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    r = _perdon(esc, "Ana", "Beto", familiar=True)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["monto"] == "2000.00" and p["tipo"] == "perdon"
    assert numeros(sdb, esc) == (CERO, D("2000.00"), D("2000.00"), CERO, CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])

    tx_p = sdb.get(Transaccion, UUID(p["mi_anotacion"]["transaccion_id"]))
    assert tx_p.descripcion == "Beto te perdonó lo que le debías (Viaje)"
    assert _subcat_nombre(sdb, tx_p.subcategoria_id) == "Ayuda familiar"
    tx_c = sdb.execute(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == tx_p.anotacion_division_id,
            Transaccion.rol_deuda == ROL_DEVUELTO,
        )
    ).scalar_one()
    assert tx_c.descripcion == "Cierre de lo que le debías a Beto (Viaje)"

    # Eliminar y restaurar mantiene Ayuda familiar.
    assert esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{p['id']}").status_code == 200
    assert numeros(sdb, esc) == (CERO, D("2000.00"), CERO, CERO, D("2000.00"))
    r_res = esc["api"].post(f"/division/grupos/{esc['gid']}/pases/{p['id']}/restaurar")
    assert r_res.status_code == 200, r_res.text
    assert numeros(sdb, esc) == (CERO, D("2000.00"), D("2000.00"), CERO, CERO)
    tx_p2 = sdb.get(Transaccion, UUID(r_res.json()["mi_anotacion"]["transaccion_id"]))
    assert _subcat_nombre(sdb, tx_p2.subcategoria_id) == "Ayuda familiar"
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe6_entre_terceros_sin_deuda_y_sin_tocar_lo_mio(sdb, monkeypatch):
    """PE6: Caro a Beto en Cena -> SIN_DEUDA; en otro grupo Beto perdona a Caro y nada mío cambia."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    r_sin = _perdon(esc, "Caro", "Beto")
    assert (r_sin.status_code, mensaje_error(r_sin)) == (400, errores.SIN_DEUDA)

    g2 = crear_grupo_base(esc["api"], nombre="Asado")
    pids2 = ids_personas(g2)
    r_g = post_gasto(
        esc["api"],
        g2["id"],
        {
            "descripcion": "Carne",
            "total": "6000",
            "pagadores": [{"participante_id": pids2["Beto"]}],
            "partes": [
                {"participante_id": pids2["Beto"]},
                {"participante_id": pids2["Caro"]},
            ],
        },
    )
    assert r_g.status_code == 201, r_g.text
    antes_mio = numeros(sdb, esc)
    r_p = esc["api"].post(
        f"/division/grupos/{g2['id']}/perdones",
        json={"de_id": pids2["Caro"], "a_id": pids2["Beto"], "monto": "3000"},
    )
    assert r_p.status_code == 201, r_p.text
    assert r_p.json()["mi_anotacion"] is None
    assert numeros(sdb, esc) == antes_mio
    assert (
        sdb.scalar(
            select(func.count(AnotacionDivision.id)).where(
                AnotacionDivision.grupo_id == UUID(g2["id"])
            )
        )
        == 0
    )
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
    verificar_invariantes_grupo(sdb, esc["ana"].id, g2["id"])


def test_pe7_sin_cuenta_deja_solo_el_movimiento_y_sin_cuenta(sdb, monkeypatch):
    """PE7: sin ninguna cuenta activa, el perdón deja solo el movimiento y estado sin_cuenta."""
    esc = armar_escenario(sdb, monkeypatch)
    esc["banco"].estado = EstadoBilletera.ARCHIVADA
    sdb.commit()

    r_g = post_gasto(
        esc["api"],
        esc["gid"],
        {
            "descripcion": "Cena",
            "total": "9000",
            "pagadores": [{"participante_id": esc["pids"]["Ana"]}],
        },
    )
    assert r_g.status_code == 201, r_g.text

    r = _perdon(esc, "Beto", "Ana")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["mi_anotacion"] == {
        "estado": "sin_cuenta",
        "transaccion_id": None,
        "cuenta_id": None,
        "pagos": [],
        "sin_anotar": "0.00",
    }
    assert sdb.scalar(select(func.count(Transaccion.id))) == 0
    assert numeros(sdb, esc) == (CERO, CERO, CERO, D("3000.00"), CERO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe8_historial_analisis_y_perdon_de_deuda_comun(sdb, monkeypatch):
    """PE8: historial muestra lo perdonado y no el cierre; Análisis no trae los 3000; deuda común igual."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    _perdon(esc, "Beto", "Ana")

    # También un perdón de deuda común (Juan) para confirmar que sigue andando igual.
    deuda_juan = prestar(
        sdb, esc["ana"], nombre="Juan", monto=D("1500"), billetera_id=esc["banco"].id,
        fecha=HOY, hoy=HOY,
    )
    perdonar_deuda_comun(sdb, deuda_juan, fecha=HOY, hoy=HOY)
    sdb.commit()

    hist = historial_service.listar_movimientos(sdb, esc["ana"].id, modo="general", hoy=HOY)
    descs = [m.descripcion for m in hist.items]
    assert "Le perdonaste a Beto (Viaje)" in descs
    assert "Cierre de lo que te debía Beto (Viaje)" not in descs
    assert "Le perdonaste a Juan lo que te debía" in descs
    assert "Cierre de lo que te debía Juan" not in descs

    lin = analisis_deudas.lineas_deudas(
        sdb, esc["ana"].id, date(2026, 12, 1), HOY, "solo_ars", ref_hoy=HOY
    )
    assert lin is not None
    por_rol = {item["rol"]: item["monto"] for item in lin["lineas"]}
    # Solo Prestaste (6000 de Cena + 1500 de Juan), nada de cobrado por los cierres.
    assert ROL_COBRADO not in por_rol
    assert por_rol["prestado"] == -7500.0
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])


def test_pe9_borrar_grupo_con_perdon_dejar_y_sacar(sdb, monkeypatch):
    """PE9: dejar no cambia números y el cierre sigue oculto; sacar deja (0, 0, 0, 0, 0)."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    _perdon(esc, "Beto", "Ana")
    esperado = (D("-9000.00"), D("6000.00"), CERO, D("3000.00"), CERO)
    assert numeros(sdb, esc) == esperado

    r_dej = esc["api"].delete(f"/division/grupos/{esc['gid']}?version=1&anotado=dejar")
    assert r_dej.status_code == 204, r_dej.text
    assert numeros(sdb, esc) == esperado

    hist = historial_service.listar_movimientos(sdb, esc["ana"].id, modo="general", hoy=HOY)
    descs = [m.descripcion for m in hist.items]
    assert "Le perdonaste a Beto (Viaje)" in descs
    assert "Cierre de lo que te debía Beto (Viaje)" not in descs
    lin = analisis_deudas.lineas_deudas(
        sdb, esc["ana"].id, date(2026, 12, 1), HOY, "solo_ars", ref_hoy=HOY
    )
    assert ROL_COBRADO not in {item["rol"]: item["monto"] for item in lin["lineas"]}

    # Con sacar en un grupo limpio: todo vuelve a 0.
    esc2 = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc2)
    _perdon(esc2, "Beto", "Ana")
    r_sac = esc2["api"].delete(f"/division/grupos/{esc2['gid']}?version=1&anotado=sacar")
    assert r_sac.status_code == 204, r_sac.text
    assert numeros(sdb, esc2) == (CERO,) * 5
    for modelo in (Transaccion, Deuda, MovimientoDeuda, AnotacionDivision):
        assert (
            sdb.scalar(select(func.count(modelo.id)).where(modelo.usuario_id == esc2["ana"].id))
            == 0
        )


def test_pe10_idempotencia_archivado_y_textos_de_eventos(sdb, monkeypatch):
    """PE10: Idempotency-Key deja un perdón; archivado da 409; textos de los 3 eventos <= 90."""
    esc = armar_escenario(sdb, monkeypatch)
    _cena_9000(esc)
    h = {"Idempotency-Key": "perdon-pe10-clave"}
    r1 = _perdon(esc, "Beto", "Ana", headers=h)
    r2 = _perdon(esc, "Beto", "Ana", headers=h)
    assert r1.status_code == r2.status_code == 201 and r1.json() == r2.json()
    assert sdb.scalar(select(func.count(PaseDivision.id))) == 1
    p_id = r1.json()["id"]

    assert esc["api"].delete(f"/division/grupos/{esc['gid']}/pases/{p_id}").status_code == 200
    assert (
        esc["api"].post(f"/division/grupos/{esc['gid']}/pases/{p_id}/restaurar").status_code
        == 200
    )

    # También un pase normal para comprobar que listar_pases distingue tipo.
    cargar_pase(esc, "Caro", "Ana", "1000")
    tipos = {p["id"]: p["tipo"] for p in esc["api"].get(f"/division/grupos/{esc['gid']}/pases").json()}
    assert tipos[p_id] == "perdon" and "pase" in tipos.values()

    evs = {
        e["tipo"]: e["texto"]
        for e in esc["api"].get(f"/division/grupos/{esc['gid']}/historial").json()["eventos"]
    }
    assert evs["perdon_cargado"] == "Ana le perdonó $3.000 a Beto."
    assert evs["perdon_eliminado"] == "Ana eliminó el perdón de Ana a Beto."
    assert evs["perdon_restaurado"] == "Ana restauró el perdón de Ana a Beto."
    for k in ("perdon_cargado", "perdon_eliminado", "perdon_restaurado"):
        assert problemas_texto_web(evs[k]) == []

    # Nombres largos: todos entran en 90 caracteres.
    largo_a = "Maximiliano Alejandro Fernández de la Torre"
    largo_de = "María Guadalupe Constanza Rodríguez Valenzuela"
    foto_larga = {
        "de": {"nombre": largo_de},
        "a": {"nombre": largo_a},
        "monto": "123456.78",
        "moneda": "ARS",
    }
    for tipo, antes, despues in (
        ("perdon_cargado", None, foto_larga),
        ("perdon_eliminado", foto_larga, None),
        ("perdon_restaurado", None, foto_larga),
    ):
        txt = texto_evento(tipo, largo_a, antes, despues)
        assert len(txt) <= 90, (tipo, len(txt), txt)
        assert problemas_texto_web(txt) == [], (tipo, txt)

    # Grupo archivado -> 409 GRUPO_CERRADO.
    assert (
        esc["api"].post(f"/division/grupos/{esc['gid']}/archivar", json={"version": 1}).status_code
        == 200
    )
    r_arch = _perdon(esc, "Caro", "Ana")
    assert (r_arch.status_code, mensaje_error(r_arch)) == (409, errores.GRUPO_CERRADO)
    verificar_invariantes_grupo(sdb, esc["ana"].id, esc["gid"])
