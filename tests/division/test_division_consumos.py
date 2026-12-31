"""
7.14 D4 (parte 1) — Consumos por unidades, regla de lo que nadie marcó, marcar lo mío y
vista previa sin guardar (motor, textos, API con cuenta e invitado).
"""
from __future__ import annotations

from decimal import Decimal as D
import random
from uuid import uuid4

import pytest

from app.core.division import FormaExtra, ModoReparto
from app.core.reglas_texto_web import problemas_texto_web
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.calculo import Consumo, Extra, Persona, lo_sin_marcar, repartir
from app.services.division.errores import ErrorDivision
from app.services.division.textos import texto_sin_marcar
from tests.division.ayuda_anotar import armar_escenario_compartido, post_gasto
from tests.division.ayuda_division import filas_por_tabla
from tests.division.ayuda_grupos import (
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
    usar_usuario,
)
from tests.division.ayuda_invitado import (
    afirmar_cabeceras_invitado,
    afirmar_sin_fugas_json,
    cliente_invitado,
    crear_link,
    entrar_invitado,
)

ABC = [Persona("A"), Persona("B"), Persona("C")]


def _partes(*args, **kw) -> list[D]:
    return list(repartir(*args, **kw).partes.values())


# ---- Motor puro ----


def test_motor_consumos_unidades_y_sin_marcar():
    """Casos a-f del motor con A, B, C de peso 1 y turno 0."""
    # a. un consumo 1000 sin marcar: 333.34 / 333.33 / 333.33.
    c_a = [Consumo(D("1000"))]
    assert _partes(D("1000"), ABC, ModoReparto.ITEMS, consumos=c_a) == [
        D("333.34"), D("333.33"), D("333.33")
    ]
    assert lo_sin_marcar(c_a) == (1, D("1000.00"))

    # b. 600 de B y 400 sin marcar con sin_marcar=[A]: 400 / 600 / 0.
    c_b = [Consumo(D("600"), {"B": D("1")}), Consumo(D("400"))]
    assert _partes(D("1000"), ABC, ModoReparto.ITEMS, consumos=c_b, sin_marcar=["A"]) == [
        D("400.00"), D("600.00"), D("0.00")
    ]
    assert lo_sin_marcar(c_b) == (1, D("400.00"))

    # c. 3000 con unidades=3, A marcó 1: 1666.67 / 666.67 / 666.66; lo_sin_marcar (1, 2000.00).
    c_c = [Consumo(D("3000"), {"A": D("1")}, unidades=3)]
    assert _partes(D("3000"), ABC, ModoReparto.ITEMS, consumos=c_c) == [
        D("1666.67"), D("666.67"), D("666.66")
    ]
    assert lo_sin_marcar(c_c) == (1, D("2000.00"))

    # d. 3000 con unidades=3, A 2 y B 1: 2000 / 1000 / 0 y lo_sin_marcar (0, 0.00).
    c_d = [Consumo(D("3000"), {"A": D("2"), "B": D("1")}, unidades=3)]
    assert _partes(D("3000"), ABC, ModoReparto.ITEMS, consumos=c_d) == [
        D("2000.00"), D("1000.00"), D("0.00")
    ]
    assert lo_sin_marcar(c_d) == (0, D("0.00"))

    # e. 3000 con unidades=3, A 0,5, B 0,5, C 2: 500 / 500 / 2000.
    c_e = [Consumo(D("3000"), {"A": D("0.5"), "B": D("0.5"), "C": D("2")}, unidades=3)]
    assert _partes(D("3000"), ABC, ModoReparto.ITEMS, consumos=c_e) == [
        D("500.00"), D("500.00"), D("2000.00")
    ]
    assert lo_sin_marcar(c_e) == (0, D("0.00"))

    # f. unidades=2 con A 2 y B 1: UNIDADES_DE_MAS.
    c_f = [Consumo(D("2000"), {"A": D("2"), "B": D("1")}, unidades=2)]
    with pytest.raises(ErrorDivision) as exc:
        repartir(D("2000"), ABC, ModoReparto.ITEMS, consumos=c_f)
    assert (exc.value.mensaje, exc.value.codigo) == (errores.UNIDADES_DE_MAS, 400)

    # Clave de sin_marcar que no está en personas -> PERSONA_NO_ESTA.
    with pytest.raises(ErrorDivision) as exc2:
        repartir(D("1000"), ABC, ModoReparto.ITEMS, consumos=c_a, sin_marcar=["Z"])
    assert exc2.value.mensaje == errores.PERSONA_NO_ESTA


def test_motor_azar_300_casos_unidades_y_sin_marcar():
    """g. 300 casos al azar con semilla fija: suma exacta al total y nadie queda negativo."""
    rng = random.Random(20261231)
    pesos_posibles = [D("0.5"), D("1"), D("1.5"), D("2")]
    cantidades = [D("0.5"), D("1"), D("1.5"), D("2")]

    for _ in range(300):
        n_personas = rng.randint(2, 8)
        personas = [
            Persona(f"p{i}", peso=rng.choice(pesos_posibles)) for i in range(n_personas)
        ]
        claves = [p.clave for p in personas]
        consumos: list[Consumo] = []
        suma_consumos = D("0")
        for _ in range(rng.randint(1, 6)):
            monto = D(rng.randint(100, 50000)) / D("100")
            suma_consumos += monto
            con_unidades = rng.choice([True, False])
            if con_unidades:
                unidades = rng.randint(1, 8)
                consumen: dict[str, D] = {}
                disponible = D(unidades)
                muestra = rng.sample(claves, k=rng.randint(0, n_personas))
                for c in muestra:
                    posibles = [q for q in cantidades if q <= disponible]
                    if not posibles:
                        break
                    q = rng.choice(posibles)
                    consumen[c] = q
                    disponible -= q
                consumos.append(Consumo(monto, consumen, unidades=unidades))
            else:
                muestra = rng.sample(claves, k=rng.randint(0, n_personas))
                consumen = {c: rng.choice(pesos_posibles) for c in muestra}
                consumos.append(Consumo(monto, consumen))

        extras: list[Extra] = []
        suma_extras = D("0")
        if rng.random() < 0.4:
            monto_e = D(rng.randint(50, 5000)) / D("100")
            suma_extras += monto_e
            extras.append(Extra(monto_e, rng.choice([FormaExtra.IGUALES, FormaExtra.PROPORCIONAL])))

        # Total igual a consumos + extras, o con diferencia positiva/negativa que deja base > 0.
        delta = D(rng.randint(-50, 500)) / D("100")
        total = max(D("1.00") + suma_extras, (suma_consumos + suma_extras + delta).quantize(D("0.01")))
        sin_marcar = rng.sample(claves, k=rng.randint(0, n_personas))
        turno = rng.randint(0, n_personas - 1)

        res = repartir(
            total,
            personas,
            ModoReparto.ITEMS,
            consumos=consumos,
            extras=extras,
            turno=turno,
            sin_marcar=sin_marcar,
        )
        assert sum(res.partes.values(), D("0")) == total
        assert all(v >= D("0") for v in res.partes.values())


def test_texto_sin_marcar_variantes_y_tope_90():
    """Variantes 0, 1, 2, 3 y >3 nombres y recorte <= 90 cumpliendo reglas web."""
    assert texto_sin_marcar(D("2000"), Moneda.ARS, []) == (
        "Nadie marcó $2.000. Se divide entre todos."
    )
    assert texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana"]) == (
        "Nadie marcó $2.000. Lo paga Ana."
    )
    assert texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto"]) == (
        "Nadie marcó $2.000. Se divide entre Ana y Beto."
    )
    assert texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto", "Caro"]) == (
        "Nadie marcó $2.000. Se divide entre Ana, Beto y Caro."
    )
    assert texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto", "Caro", "Dani"]) == (
        "Nadie marcó $2.000. Se divide entre 4 personas."
    )
    largo = texto_sin_marcar(D("2000"), Moneda.ARS, ["A" * 40, "B" * 40, "C" * 40])
    assert len(largo) <= 90 and "…" in largo
    for txt in (
        texto_sin_marcar(D("2000"), Moneda.ARS, []),
        texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana"]),
        texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto"]),
        texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto", "Caro"]),
        texto_sin_marcar(D("2000"), Moneda.ARS, ["Ana", "Beto", "Caro", "Dani"]),
        largo,
    ):
        assert problemas_texto_web(txt) == [], txt


# ---- API con cuenta ----


def test_api_crear_sin_marcar_unidades_y_marcar_lo_mio(sdb, monkeypatch):
    """Crear con unidades y sin_marcar, marcar lo mío, ids estables, idempotencia e historial."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    # Crear gasto con 3 cervezas (Ana marcó 1) -> quedan $2.000 sin marcar entre todos.
    r = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Cena",
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [{"participante_id": pids["Ana"], "peso": "1"}],
                }
            ],
        },
    )
    assert r.status_code == 201, r.text
    gasto = r.json()
    item_id = gasto["items"][0]["id"]
    assert gasto["items"][0]["unidades"] == 3
    assert gasto["sin_marcar"] == {
        "renglones": 1,
        "monto": "2000.00",
        "entre": [],
        "texto": "Nadie marcó $2.000. Se divide entre todos.",
    }
    assert {p["nombre"]: p["monto"] for p in gasto["partes"]} == {
        "Ana": "1666.67",
        "Beto": "666.67",
        "Caro": "666.66",
    }
    assert all(p["sin_marcar"] is False for p in gasto["partes"])

    # También crear otro gasto con sin_marcar explícito=[Ana] y verificar parte.sin_marcar.
    r_sm = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Picada",
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "sin_marcar": [pids["Ana"]],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [{"participante_id": pids["Beto"], "peso": "1"}],
                }
            ],
        },
    )
    assert r_sm.status_code == 201, r_sm.text
    g_sm = r_sm.json()
    assert g_sm["sin_marcar"] == {
        "renglones": 1,
        "monto": "2000.00",
        "entre": [pids["Ana"]],
        "texto": "Nadie marcó $2.000. Lo paga Ana.",
    }
    assert {p["nombre"]: p["sin_marcar"] for p in g_sm["partes"]} == {
        "Ana": True,
        "Beto": False,
        "Caro": False,
    }
    assert {p["nombre"]: p["monto"] for p in g_sm["partes"]} == {
        "Ana": "2000.00",
        "Beto": "1000.00",
        "Caro": "0.00",
    }

    # Ana marca 2 cervezas en Cena vía PUT mis-consumos -> sube versión, conserva item_id.
    rm1 = api.put(
        f"/division/grupos/{gid}/gastos/{gasto['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "2"}]},
    )
    assert rm1.status_code == 200, rm1.text
    det1 = rm1.json()
    assert det1["version"] == 2
    assert det1["items"][0]["id"] == item_id
    assert det1["sin_marcar"] == {
        "renglones": 1,
        "monto": "1000.00",
        "entre": [],
        "texto": "Nadie marcó $1.000. Se divide entre todos.",
    }
    assert {p["nombre"]: p["monto"] for p in det1["partes"]} == {
        "Ana": "2333.34",
        "Beto": "333.33",
        "Caro": "333.33",
    }

    # Evento en el historial dice exactamente "Ana marcó lo suyo en Cena.".
    ev = det1["historial"][0]
    assert ev["tipo"] == "consumos_marcados"
    assert ev["texto"] == "Ana marcó lo suyo en Cena."
    assert problemas_texto_web(ev["texto"]) == []

    # Marcar dos veces lo mismo no sube la versión ni cambia el item_id.
    rm2 = api.put(
        f"/division/grupos/{gid}/gastos/{gasto['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "2"}]},
    )
    assert rm2.status_code == 200, rm2.text
    assert rm2.json()["version"] == 2
    assert rm2.json()["items"][0]["id"] == item_id

    # Volver a marcar otro valor conserva el mismo item_id.
    rm3 = api.put(
        f"/division/grupos/{gid}/gastos/{gasto['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "3"}]},
    )
    assert rm3.status_code == 200, rm3.text
    assert rm3.json()["version"] == 3
    assert rm3.json()["items"][0]["id"] == item_id
    assert rm3.json()["sin_marcar"] is None

    # Detalle leído por GET coincide con lo último marcado.
    det_get = api.get(f"/division/grupos/{gid}/gastos/{gasto['id']}").json()
    assert det_get["items"][0]["id"] == item_id
    assert det_get["sin_marcar"] is None


def test_api_errores_marcar_lo_mio_y_esquemas(sdb, monkeypatch):
    """Item ajeno -> 409, gasto iguales -> 400, unidades de más -> 400, validaciones 422."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    g_items = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Birras",
            "total": "2000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [
                {
                    "descripcion": "Pinta",
                    "monto": "2000",
                    "unidades": 2,
                    "consumen": [{"participante_id": pids["Beto"], "peso": "2"}],
                }
            ],
        },
    ).json()
    item_id = g_items["items"][0]["id"]

    g_iguales = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Taxi",
            "total": "1000",
            "pagadores": [{"participante_id": pids["Ana"]}],
        },
    ).json()

    # Item ajeno o inexistente -> 409 GASTO_CAMBIO.
    r_ajeno = api.put(
        f"/division/grupos/{gid}/gastos/{g_items['id']}/mis-consumos",
        json={"marcas": [{"item_id": str(uuid4()), "cantidad": "1"}]},
    )
    assert (r_ajeno.status_code, mensaje_error(r_ajeno)) == (409, errores.GASTO_CAMBIO)

    # Gasto en partes iguales -> 400 GASTO_SIN_CONSUMOS.
    r_ig = api.put(
        f"/division/grupos/{gid}/gastos/{g_iguales['id']}/mis-consumos",
        json={"marcas": []},
    )
    assert (r_ig.status_code, mensaje_error(r_ig)) == (400, errores.GASTO_SIN_CONSUMOS)

    # Más unidades que las que hay (Beto ya tiene 2 de 2, Ana marca 1) -> 400 UNIDADES_DE_MAS.
    r_mas = api.put(
        f"/division/grupos/{gid}/gastos/{g_items['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "1"}]},
    )
    assert (r_mas.status_code, mensaje_error(r_mas)) == (400, errores.UNIDADES_DE_MAS)

    # Validaciones 422: sin_marcar fuera de items, item repetido en marcas, unidades fuera de rango.
    r_sm_422 = api.post(
        f"/division/grupos/{gid}/gastos",
        json={
            "descripcion": "Mal",
            "total": "1000",
            "modo": "iguales",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "sin_marcar": [pids["Ana"]],
        },
    )
    assert r_sm_422.status_code == 422

    r_rep = api.put(
        f"/division/grupos/{gid}/gastos/{g_items['id']}/mis-consumos",
        json={
            "marcas": [
                {"item_id": item_id, "cantidad": "1"},
                {"item_id": item_id, "cantidad": "1"},
            ]
        },
    )
    assert r_rep.status_code == 422


def test_api_quien_no_estaba_en_el_gasto_queda_sumado_al_marcar(sdb, monkeypatch):
    """Si Beto no estaba en las partes y marca un consumo, entra con su peso del grupo."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    # Subir el peso de Beto a 2 en el grupo.
    r_p = api.patch(
        f"/division/grupos/{gid}/personas/{pids['Beto']}",
        json={"version": 1, "peso": "2"},
    )
    assert r_p.status_code == 200, r_p.text

    # Ana crea un gasto solo entre Ana y Caro (Beto no está en partes).
    g = post_gasto(
        api,
        gid,
        {
            "descripcion": "Cena",
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "partes": [
                {"participante_id": pids["Ana"]},
                {"participante_id": pids["Caro"]},
            ],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [{"participante_id": pids["Ana"], "peso": "1"}],
                }
            ],
        },
    ).json()
    item_id = g["items"][0]["id"]
    assert [p["nombre"] for p in g["partes"]] == ["Ana", "Caro"]

    # Beto marca 1 cerveza (cantidad=None con unidades vale 1, no su peso del grupo).
    usar_usuario(monkeypatch, esc["beto"])
    r_m = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id}]},
    )
    assert r_m.status_code == 200, r_m.text
    det = r_m.json()
    partes_por_nom = {p["nombre"]: p for p in det["partes"]}
    assert "Beto" in partes_por_nom
    assert partes_por_nom["Beto"]["peso"] == "2.00"
    # Ana marcó 1 ($1000) + Beto marcó 1 ($1000); quedan $1000 sin marcar entre Ana(1), Beto(2), Caro(1):
    # Ana +250 = 1250, Beto +500 = 1500, Caro +250 = 250.
    assert {n: p["monto"] for n, p in partes_por_nom.items()} == {
        "Ana": "1250.00",
        "Beto": "1500.00",
        "Caro": "250.00",
    }


def test_api_calcular_no_escribe_y_coincide_con_post_gastos(sdb, monkeypatch):
    """calcular no crea filas y da exactamente las mismas partes y sin_marcar que POST /gastos."""
    api, _ana = crear_cliente(sdb, monkeypatch, nombre="Ana")
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    cuerpo_base = {
        "total": "3000",
        "modo": "items",
        "pagadores": [{"participante_id": pids["Ana"]}],
        "consumos": [
            {
                "descripcion": "Cerveza",
                "monto": "3000",
                "unidades": 3,
                "consumen": [{"participante_id": pids["Ana"], "peso": "1"}],
            }
        ],
        "ajuste": {"tipo": "descuento", "monto": "300", "compartir": True},
    }
    antes = filas_por_tabla(sdb)
    # No exige descripción.
    rc = api.post(f"/division/grupos/{gid}/gastos/calcular", json=cuerpo_base)
    assert rc.status_code == 200, rc.text
    assert filas_por_tabla(sdb) == antes
    calc = rc.json()
    assert calc["total"] == "3000.00"
    assert calc["moneda"] == "ARS"
    assert calc["diferencia"] == "0.00"
    assert calc["sin_marcar"] == {
        "renglones": 1,
        "monto": "2000.00",
        "entre": [],
        "texto": "Nadie marcó $2.000. Se divide entre todos.",
    }

    # Guardar exactamente ese gasto con POST /gastos y comprobar coincidencia exacta.
    rg = api.post(
        f"/division/grupos/{gid}/gastos",
        json={"descripcion": "Cena", **cuerpo_base},
    )
    assert rg.status_code == 201, rg.text
    guardado = rg.json()
    aj_por_id = {p["participante_id"]: D(p["monto"]) for p in guardado["ajuste"]["partes"]}
    esperadas = [
        {
            "participante_id": p["participante_id"],
            "nombre": p["nombre"],
            "monto": p["monto"],
            "ajuste": str(aj_por_id[p["participante_id"]].quantize(D("0.01"))),
            "queda": str((D(p["monto"]) + aj_por_id[p["participante_id"]]).quantize(D("0.01"))),
        }
        for p in guardado["partes"]
    ]
    assert calc["partes"] == esperadas
    assert calc["sin_marcar"] == guardado["sin_marcar"]


def test_api_editan_propios_y_aprueba_dueno_al_marcar(sdb, monkeypatch):
    """editan='propios' frena con 403; aprueba_dueno deja pendiente el gasto al marcar."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    g = post_gasto(
        api,
        gid,
        {
            "descripcion": "Cena",
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [],
                }
            ],
        },
    ).json()
    item_id = g["items"][0]["id"]

    # Con editan='propios', Beto no puede marcar en un gasto cargado por Ana (403).
    assert api.patch(
        f"/division/grupos/{gid}", json={"version": 1, "editan": "propios"}
    ).status_code == 200
    usar_usuario(monkeypatch, esc["beto"])
    r_403 = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "1"}]},
    )
    assert (r_403.status_code, mensaje_error(r_403)) == (403, errores.EDITA_QUIEN_CARGO)

    # Volver a editan='todos' y prender aprueba_dueno -> Beto marca y el gasto queda pendiente.
    usar_usuario(monkeypatch, esc["ana"])
    assert api.patch(
        f"/division/grupos/{gid}",
        json={"version": 2, "editan": "todos", "aprueba_dueno": True},
    ).status_code == 200

    usar_usuario(monkeypatch, esc["beto"])
    r_pend = api.put(
        f"/division/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "1"}]},
    )
    assert r_pend.status_code == 200, r_pend.text
    assert r_pend.json()["estado"] == "pendiente"


def test_invitado_marca_lo_suyo_y_calcula(sdb, monkeypatch):
    """Un invitado sin cuenta puede calcular sin guardar y marcar lo suyo en un gasto."""
    esc = armar_escenario_compartido(sdb, monkeypatch)
    api, gid, pids = esc["api"], esc["gid"], esc["pids"]

    g = post_gasto(
        api,
        gid,
        {
            "descripcion": "Cena",
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [{"participante_id": pids["Ana"], "peso": "1"}],
                }
            ],
        },
    ).json()
    item_id = g["items"][0]["id"]

    _lid, tok = crear_link(api, gid, rol="carga")
    cli = cliente_invitado()
    assert entrar_invitado(cli, tok, participante_id=pids["Caro"]).status_code == 200

    # Calcular como invitado no crea filas y no filtra datos privados.
    antes = filas_por_tabla(sdb)
    rc = cli.post(
        f"/division/invitado/grupos/{gid}/gastos/calcular",
        json={
            "total": "3000",
            "modo": "items",
            "pagadores": [{"participante_id": pids["Ana"]}],
            "consumos": [
                {
                    "descripcion": "Cerveza",
                    "monto": "3000",
                    "unidades": 3,
                    "consumen": [
                        {"participante_id": pids["Ana"], "peso": "1"},
                        {"participante_id": pids["Caro"], "peso": "2"},
                    ],
                }
            ],
        },
    )
    assert rc.status_code == 200, rc.text
    assert filas_por_tabla(sdb) == antes
    afirmar_cabeceras_invitado(rc)
    afirmar_sin_fugas_json(rc.json())
    assert {p["nombre"]: p["queda"] for p in rc.json()["partes"]} == {
        "Ana": "1000.00",
        "Beto": "0.00",
        "Caro": "2000.00",
    }
    assert rc.json()["sin_marcar"] is None

    # Marcar lo suyo como invitado actualiza solo lo de Caro y deja intacto lo de Ana.
    rm = cli.put(
        f"/division/invitado/grupos/{gid}/gastos/{g['id']}/mis-consumos",
        json={"marcas": [{"item_id": item_id, "cantidad": "2"}]},
    )
    assert rm.status_code == 200, rm.text
    afirmar_cabeceras_invitado(rm)
    afirmar_sin_fugas_json(rm.json())
    det = rm.json()
    assert det["items"][0]["id"] == item_id
    assert {c["nombre"]: c["peso"] for c in det["items"][0]["consumen"]} == {
        "Ana": "1.00",
        "Caro": "2.00",
    }
    assert {p["nombre"]: p["monto"] for p in det["partes"]} == {
        "Ana": "1000.00",
        "Beto": "0.00",
        "Caro": "2000.00",
    }
    assert det["sin_marcar"] is None
    assert det["historial"][0]["texto"] == "Caro marcó lo suyo en Cena."
