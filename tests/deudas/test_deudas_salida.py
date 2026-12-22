"""
7.1 T8a — Plan para salir, "¿Qué me conviene si me falta plata?", atrasos explicados y cuánto vale
hoy una deuda sin interés.

La simulación sin plata de más tiene que dar exactamente el plan de cada préstamo (calculo.py):
mismas cuotas, mismos intereses. Los casos chicos están hechos a mano.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.billetera import PropositoApartado, TipoCuenta
from app.models.tarjeta_credito import TarjetaCredito
from app.models.tools import IPCCache
from app.models.usuario import Moneda
from app.services.deudas import falta_plata, plan_salida
from app.services.deudas.atrasos import PEDIR_PLAN, explicar_atraso
from app.services.deudas.calculo import plan_adelanto, plan_prestamo
from app.services.deudas.plan_salida import redondeo_para_abajo
from app.services.deudas.simulacion import CARA, CHICA, DeudaSim, orden_de_ataque, simular
from app.utils.tasas import tna_a_mensual
from tests.deudas.ayuda_debes import banco_intereses, cantidad_txs, cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias
from tests.reloj import fijar_hoy

HOY = date(2026, 12, 21)
D = Decimal


def _prestamo(id_: str, capital: int, cuotas: int, tna: int, pagas: int = 0) -> tuple[DeudaSim, Decimal]:
    """Un préstamo para simular y los intereses que le faltan según su plan."""
    plan = plan_prestamo(capital, cuotas, tna)
    sim = DeudaSim(
        id_, "prestamo", sum(c.capital for c in plan[pagas:]), tna_a_mensual(D(tna)),
        plan[0].capital + plan[0].interes, tuple(range(cuotas - pagas)),
    )
    return sim, sum(c.costo for c in plan[pagas:])


# --- Simulación --------------------------------------------------------------------------------


def test_sal1_sin_plata_de_mas_es_el_plan_de_cada_prestamo():
    """SAL1: sin extra, cierre e intereses son los del plan; lo que no tiene fecha no baja solo."""
    a, costo_a = _prestamo("a", 1000000, 12, 66)
    b, costo_b = _prestamo("b", 300000, 24, 40, pagas=3)
    base = simular([a, b])
    assert base.cierres == {"a": 11, "b": 20}
    assert (base.costo, base.meses) == (costo_a + costo_b, 20)
    persona = DeudaSim("p", "persona", D("50000"))
    assert simular([a, persona]).cierres == {"a": 11, "p": None}
    assert simular([a, persona]).meses is None


def test_sal2_casos_a_mano():
    """SAL2: cuota sin interés + extra, cuota liberada que pasa a la siguiente y descubierto."""
    # 3 cuotas de 40.000 y 40.000 de más: 80.000 este mes y 40.000 el que viene.
    cuotas = DeudaSim("c", "prestamo", D("120000"), D("0"), D("40000"), (0, 1, 2))
    assert simular([cuotas], D("40000")).cierres == {"c": 1}
    # Al terminar, los 40.000 de la cuota se suman a los 40.000: 120.000 en dos meses más.
    persona = DeudaSim("p", "persona", D("160000"))
    juntas = simular([cuotas, persona], D("40000"), CHICA)
    assert juntas.cierres == {"c": 1, "p": 3}
    # Descubierto 100.000 al 5% por mes: 5.000 + 1.050 de IVA, y la mitad el mes siguiente.
    negativo = DeudaSim("d", "descubierto", D("100000"), D("0.05"))
    res = simular([negativo], D("50000"))
    assert (res.cierres, res.costo) == ({"d": 1}, D("9075.00"))
    # Adelanto: se paga entero en su mes con su costo y nunca recibe lo de más.
    adelanto = DeudaSim("a", "adelanto_sueldo", D("100000"), meses=(1,), costo_fijo=D("3000"))
    assert orden_de_ataque([adelanto], CARA) == []
    res = simular([adelanto], D("200000"))
    assert (res.cierres, res.costo) == ({"a": 1}, D("3000"))
    # Persona con fecha: se devuelve entera ese mes.
    assert simular([DeudaSim("f", "persona", D("9000"), meses=(4,))]).cierres == {"f": 4}


def test_sal3_los_dos_caminos():
    """SAL3: la más cara primero ahorra más; la más chica primero cierra una antes."""
    a, _ = _prestamo("a", 1000000, 12, 66)
    b, _ = _prestamo("b", 300000, 24, 40, pagas=3)
    assert [d.id for d in orden_de_ataque([b, a], CARA)] == ["a", "b"]
    assert [d.id for d in orden_de_ataque([a, b], CHICA)] == ["b", "a"]
    cara, chica = simular([a, b], D("50000"), CARA), simular([a, b], D("50000"), CHICA)
    base = simular([a, b])
    assert (cara.cierres, chica.cierres) == ({"a": 7, "b": 8}, {"a": 8, "b": 4})
    assert (cara.costo, chica.costo) == (D("384108.52"), D("422346.01"))
    assert cara.costo < chica.costo < base.costo
    # Con un monto que no alcanza nunca, no inventa una fecha.
    assert simular([DeudaSim("d", "descubierto", D("500000"), D("0.05"))], D("1")).meses is None


def test_sal4_redondeo_del_monto_sugerido():
    """SAL4: dos cifras y para abajo."""
    casos = {"87450": 87000, "12990": 12000, "999": 990, "57.9": 57, "1234567": 1200000}
    assert {k: int(redondeo_para_abajo(D(k))) for k in casos} == casos


# --- Atrasos explicados ------------------------------------------------------------------------


@pytest.mark.parametrize("dias,situacion,hasta,empieza", [
    (1, 1, date(2027, 1, 20), "Para los bancos seguís al día. Si pagás hasta el 20/01,"),
    (31, 1, HOY, "Para los bancos seguís al día. Si pagás hasta el 21/12,"),
    (32, 2, date(2027, 2, 17), "Para los bancos pasaste a riesgo bajo:"),
    (91, 3, date(2027, 3, 20), "Para los bancos pasaste a riesgo medio:"),
    (181, 4, date(2027, 6, 23), "Para los bancos pasaste a riesgo alto:"),
    (366, 5, None, "Para los bancos es el nivel más alto de atraso. Igual se puede salir."),
])
def test_sal5_atraso_con_un_banco(dias, situacion, hasta, empieza):
    """SAL5: cada nivel con su último día para pagar, siempre con algo para hacer."""
    exp = explicar_atraso(dias, True, HOY)
    assert (exp.situacion, exp.hasta, exp.que_hacer) == (situacion, hasta, PEDIR_PLAN)
    assert exp.texto.startswith(empieza)
    assert exp.titulo == ("1 día de atraso" if dias == 1 else f"{dias} días de atraso")


def test_sal6_atraso_con_una_persona():
    """SAL6: con una persona no hay Banco Central: acordar otra fecha. Al día, nada."""
    debes = explicar_atraso(6, False, HOY)
    assert (debes.situacion, debes.hasta) == (None, None)
    assert debes.texto == "Quedaste en devolver el 15/12."
    assert debes.que_hacer == "Si necesitás más tiempo, acordá otra fecha y cambiala en Editar."
    assert explicar_atraso(6, False, HOY, te_deben=True).texto == "Quedó en devolverte el 15/12."
    assert explicar_atraso(0, True, HOY) is None


# --- API ---------------------------------------------------------------------------------------


@pytest.fixture(name="api")
def api_fixture(sdb, monkeypatch):
    usuario = crear_usuario(sdb, f"sal{uuid4().hex[:6]}@argentum.com")
    cuenta = cuenta_libre(sdb, usuario, saldo="5000000")
    categorias(sdb)
    banco_intereses(sdb)
    tasa_bcra(sdb, "60", HOY)
    sdb.commit()
    fijar_hoy(monkeypatch, HOY)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: sdb)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: usuario)
    yield TestClient(app), usuario, cuenta


def _numeros(monkeypatch, ingreso, total="0", variable="0", cuotas="0", prestamos="0"):
    """Ingreso habitual, compromisos y gasto variable fijos (sus cuentas tienen sus tests)."""
    monto = D(ingreso) if ingreso is not None else None
    for modulo in (plan_salida, falta_plata):
        monkeypatch.setattr(
            modulo, "obtener_ingreso_habitual", lambda *a, **k: SimpleNamespace(monto=monto)
        )
        monkeypatch.setattr(
            modulo, "calcular_compromisos_mensuales",
            lambda *a, **k: SimpleNamespace(
                total=D(total), cuotas=D(cuotas), prestamos=D(prestamos)
            ),
        )
    monkeypatch.setattr(plan_salida, "calcular_gasto_variable_tipico", lambda *a, **k: D(variable))


def _alta(cliente, ruta: str, **datos) -> str:
    r = cliente.post(f"/deudas/{ruta}", json=datos)
    assert r.status_code == 201, r.text
    return r.json()["resumen"]["id"]


def test_sal7_plan_completo_y_no_escribe(api, sdb, monkeypatch):
    """SAL7: atrasado primero (banco antes que persona), dos caminos y el monto sugerido."""
    cliente, usuario, cuenta = api
    vacio = cliente.get("/deudas/plan-salida").json()
    assert (vacio["caminos"], vacio["como_venis"], vacio["al_dia"], vacio["monedas"]) == ([], None, [], [])
    nacion = _alta(cliente, "prestamos", nombre="Banco Nación", monto="600000", cuotas=12,
                   fecha="2026-10-10", billetera_id=str(cuenta.id))
    juan = _alta(cliente, "personas", nombre="Juan", monto="80000", fecha="2026-09-01",
                 fecha_acordada="2026-11-01")
    _alta(cliente, "personas", nombre="Ana", monto="100", moneda="USD", fecha="2026-12-01")
    assert cliente.post(f"/deudas/{nacion}/cuotas/2/no-pagada").status_code == 200
    antes = cantidad_txs(sdb, usuario)

    _numeros(monkeypatch, "1000000", total="600000", variable="225100")
    plan = cliente.get("/deudas/plan-salida").json()
    assert (plan["moneda"], plan["monedas"]) == ("ARS", ["ARS", "USD"])
    assert [(a["nombre"], a["dias_atraso"]) for a in plan["al_dia"]] == [
        ("Banco Nación", 11), ("Juan", 50)
    ]
    assert D(plan["total_al_dia"]) == sum(D(a["monto"]) for a in plan["al_dia"])
    assert D(plan["al_dia"][1]["monto"]) == D("80000")
    assert (D(plan["te_queda"]), D(plan["extra_sugerido"]), D(plan["extra"])) == (
        D("174900"), D("87000"), D("87000")
    )
    assert plan["como_venis"] == "Como venís, terminás en octubre de 2027."
    cara, chica = plan["caminos"]
    assert (cara["modo"], [p["deuda_id"] for p in cara["pasos"]]) == ("cara", [nacion, juan])
    assert (chica["modo"], [p["deuda_id"] for p in chica["pasos"]]) == ("chica", [juan, nacion])
    # Juan venció: se paga este mes, así que lo de más va al préstamo en los dos caminos.
    assert cara["termina"] == chica["termina"] == "2027-04-01"
    assert cara["meses_antes"] == 6 and D(cara["ahorro"]) > 0
    assert cara["texto"].startswith("Terminás en abril de 2027, 6 meses antes, y te ahorrás unos $")
    assert cara["pasos"][1]["motivo"] == "No tiene intereses."
    assert cara["pasos"][0]["motivo"].endswith("de intereses (estimado).")
    assert plan["es_estimado"] is True

    dolares = cliente.get("/deudas/plan-salida", params={"moneda": "USD", "extra": "0"}).json()
    assert (dolares["moneda"], len(dolares["caminos"])) == ("USD", 1)
    assert dolares["como_venis"] == "Como venís, lo de Ana no baja solo."
    assert (dolares["caminos"][0]["texto"], dolares["caminos"][0]["termina"]) == (None, None)
    assert cantidad_txs(sdb, usuario) == antes


def test_sal8_sin_ingreso_habitual_no_propone_monto(api, monkeypatch):
    """SAL8: sin ingreso (o si no queda nada), sin monto sugerido; con un monto, sale la fecha."""
    cliente, _usuario, _cuenta = api
    _alta(cliente, "personas", nombre="Juan", monto="90000", fecha="2026-12-01")
    for ingreso, total in ((None, "0"), ("500000", "600000")):
        _numeros(monkeypatch, ingreso, total=total)
        plan = cliente.get("/deudas/plan-salida").json()
        assert (plan["extra_sugerido"], D(plan["extra"])) == (None, D("0"))
    plan = cliente.get("/deudas/plan-salida", params={"extra": "30000"}).json()
    assert plan["caminos"][0]["texto"] == "Terminás en febrero de 2027."
    assert cliente.get("/deudas/plan-salida", params={"extra": "-1"}).status_code == 422


def _salidas(cliente, monto: str, plazo: int = 0) -> dict:
    r = cliente.get("/deudas/me-falta-plata", params={"monto": monto, "plazo": plazo})
    assert r.status_code == 200, r.text
    return r.json()


def _con_tarjeta(sdb, usuario, cuenta) -> None:
    sdb.add(TarjetaCredito(
        id=uuid4(), usuario_id=usuario.id, billetera_id=cuenta.id, nombre="Visa", moneda=Moneda.ARS,
        dia_cierre=20, dia_vencimiento=5,
    ))
    sdb.commit()


def test_sal9_falta_plata_hasta_el_proximo_cobro(api, sdb, monkeypatch):
    """SAL9: guardado y persona sin interés; adelanto, descubierto y préstamo con su costo."""
    cliente, usuario, cuenta = api
    _numeros(monkeypatch, "1000000")
    cuenta_libre(sdb, usuario, nombre="Ahorros", saldo="500000")
    ahorro = cuenta_libre(sdb, usuario, nombre="Apartado", saldo="150000")
    ahorro.tipo_cuenta = TipoCuenta.APARTADO
    ahorro.proposito_apartado = PropositoApartado.AHORRO
    sdb.commit()
    datos = _salidas(cliente, "100000")
    assert (datos["plazo"], datos["hasta"], datos["hay_dato"]) == (0, "2027-01-01", True)
    por_clave = {s["clave"]: s for s in datos["salidas"]}
    assert [s["clave"] for s in datos["salidas"]] == [
        "guardado", "persona", "adelanto", "descubierto", "prestamo"
    ]
    assert por_clave["guardado"]["texto"] == "Tenés $150.000."
    # 11 días al 60%: 1.808,22 + IVA 379,73
    esperado = plan_adelanto(100000, 60, HOY, date(2027, 1, 1))[0].costo
    assert D(por_clave["adelanto"]["costo"]) == D(por_clave["descubierto"]["costo"]) == esperado == D("2187.95")
    assert D(por_clave["prestamo"]["costo"]) == D("6050.00")
    assert all(s["alcanza"] for s in datos["salidas"])

    # Más de lo guardado y más de medio sueldo: no alcanzan y van al final
    _con_tarjeta(sdb, usuario, cuenta)
    datos = _salidas(cliente, "600000")
    assert [(s["clave"], s["alcanza"]) for s in datos["salidas"]] == [
        ("persona", True), ("descubierto", True), ("prestamo", True), ("tarjeta", True),
        ("guardado", False), ("adelanto", False),
    ]
    assert datos["salidas"][-1]["texto"] == "Suelen dar hasta la mitad del sueldo: unos $500.000."


def test_sal10_falta_plata_en_cuotas(api, sdb, monkeypatch):
    """SAL10: en meses no hay adelanto; aviso del 35%; tarjeta sin número y última."""
    cliente, usuario, cuenta = api
    cuenta.descubierto = "no"
    _con_tarjeta(sdb, usuario, cuenta)
    # Contestó que su banco no lo deja en negativo: el descubierto no se ofrece
    _numeros(monkeypatch, None)
    assert [s["clave"] for s in _salidas(cliente, "400000")["salidas"]] == [
        "persona", "adelanto", "prestamo", "tarjeta"
    ]
    _numeros(monkeypatch, "300000", cuotas="50000", prestamos="10000")
    plan = plan_prestamo(400000, 12, 60)
    datos = _salidas(cliente, "400000", 12)
    assert [s["clave"] for s in datos["salidas"]] == ["persona", "prestamo", "tarjeta"]
    prestamo, tarjeta = datos["salidas"][1:]
    assert (D(prestamo["cuota"]), prestamo["cuotas"]) == (plan[0].total, 12)
    assert D(prestamo["costo"]) == sum(c.costo for c in plan)
    pct = round((60000 + plan[0].total) * 100 / 300000)
    assert prestamo["aviso"] == (
        f"Las cuotas serían el {pct}% de lo que te entra. Lo recomendable es no pasar del 35%."
    )
    assert (tarjeta["costo"], tarjeta["alcanza"]) == (None, True)
    _numeros(monkeypatch, "3000000")
    assert _salidas(cliente, "400000", 12)["salidas"][1]["aviso"] is None
    r = cliente.get("/deudas/me-falta-plata", params={"monto": 1000, "plazo": 5})
    assert r.status_code == 400 and "Elegí en cuánto tiempo la devolvés." in r.text
    assert cliente.get("/deudas/me-falta-plata", params={"monto": 0}).status_code == 422


def test_sal11_sin_dato_del_bcra_no_inventa(api, sdb, monkeypatch):
    """SAL11: sin tasa, los costos quedan vacíos y lo dice."""
    from app.models.tasa_entidad import TasaEntidad

    cliente, _usuario, _cuenta = api
    _numeros(monkeypatch, None)
    sdb.query(TasaEntidad).delete()
    sdb.commit()
    datos = _salidas(cliente, "100000", 3)
    assert datos["hay_dato"] is False
    assert [(s["clave"], s["costo"]) for s in datos["salidas"]] == [
        ("persona", "0.00"), ("descubierto", None), ("prestamo", None)
    ]
    assert datos["salidas"][-1]["texto"] == "Todavía no hay datos para estimar cuánto cuesta."
    # El descubierto es para pocos días: en 6 meses ya no se ofrece
    assert [s["clave"] for s in _salidas(cliente, "100000", 6)["salidas"]] == ["persona", "prestamo"]


def test_sal12_detalle_con_atraso_y_valor_de_hoy(api, sdb):
    """SAL12: el detalle explica el atraso y trae lo que falta en pesos de hoy, sin tocar la deuda."""
    cliente, _usuario, cuenta = api
    for mes, indice in (("2026-06", 100), ("2026-09", 110), ("2026-10", 112), ("2026-11", 120)):
        sdb.add(IPCCache(fecha_dato=mes, indice_acumulado=indice))
    sdb.commit()
    juan = _alta(cliente, "personas", nombre="Juan", monto="100000", fecha="2026-06-10",
                 fecha_acordada="2026-12-15")
    detalle = cliente.get(f"/deudas/{juan}").json()
    assert D(detalle["valor_hoy"]) == D("120000")
    assert detalle["atraso"]["texto"] == "Quedaste en devolver el 15/12."
    # Devolvió 55.000 en septiembre (60.000 de hoy): faltan 45.000, que son 60.000 de hoy
    r = cliente.post(f"/deudas/{juan}/pagos", json={"monto": "55000", "fecha": "2026-09-10"})
    assert D(r.json()["valor_hoy"]) == D("60000")
    assert D(r.json()["resumen"]["saldo"]) == D("45000")
    # Reciente, en dólares, antes de la serie o de un banco: no se muestra
    for datos in (
        {"nombre": "Leo", "monto": "100000", "fecha": "2026-10-25"},
        {"nombre": "Ana", "monto": "100", "moneda": "USD", "fecha": "2026-06-10"},
        {"nombre": "Eva", "monto": "100000", "fecha": "2026-05-10"},
    ):
        otra = _alta(cliente, "personas", **datos)
        assert cliente.get(f"/deudas/{otra}").json()["valor_hoy"] is None
    banco = _alta(cliente, "prestamos", nombre="Nación", monto="90000", cuotas=12,
                  fecha="2026-07-01", billetera_id=str(cuenta.id))
    detalle = cliente.get(f"/deudas/{banco}").json()
    assert (detalle["valor_hoy"], detalle["atraso"]) == (None, None)
    # Saldada: ya no se explica nada
    cliente.post(f"/deudas/{juan}/pagos", json={"monto": "45000"})
    detalle = cliente.get(f"/deudas/{juan}").json()
    assert (detalle["estado"], detalle["valor_hoy"], detalle["atraso"]) == ("saldada", None, None)
