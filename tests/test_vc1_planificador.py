"""Pruebas unitarias y por propiedades del planificador puro (Parte P — fase_vc1_modelo)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import random
from types import SimpleNamespace
from uuid import uuid4

from app.core.entidades import ALIAS_ENTIDADES, ENTIDADES, entidad_de_billetera
from app.core.union_cuentas import elegir_principales, planificar_contenedores

BASE_DT = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)


def _cuenta(
    usuario_id,
    nombre: str,
    moneda: str = "ARS",
    estado: str = "activa",
    es_efectivo: bool = False,
    es_inversion: bool = False,
    es_principal: bool = False,
    entidad_id: str | None = None,
    dias: int = 0,
    cid=None,
) -> dict:
    """Construye un diccionario de cuenta para el planificador puro."""
    return {
        "id": cid if cid is not None else uuid4(),
        "usuario_id": usuario_id,
        "nombre": nombre,
        "moneda": moneda,
        "estado": estado,
        "es_efectivo": es_efectivo,
        "es_inversion": es_inversion,
        "es_principal": es_principal,
        "entidad_id": entidad_id,
        "fecha_creacion": BASE_DT + timedelta(days=dias),
    }


def _mapa_cuentas(cont: dict) -> dict:
    """Indexa la salida de cuentas de un contenedor por id."""
    return {c["id"]: c for c in cont["cuentas"]}


def test_up1_galicia_pesos_y_dolares():
    """UP.1: Galicia pesos + Galicia USD con entidad_id galicia se unen con aviso."""
    u = uuid4()
    c_ars = _cuenta(u, "Galicia", "ARS", entidad_id="galicia", dias=1)
    c_usd = _cuenta(u, "Galicia USD", "USD", entidad_id="galicia", dias=0)

    res = planificar_contenedores([c_usd, c_ars])
    assert len(res) == 1
    cont = res[0]
    assert cont["nombre"] == "Galicia"
    assert cont["entidad_id"] == "galicia"
    assert cont["es_efectivo"] is False
    assert cont["origen"] == "union_automatica"
    assert cont["aviso_union_pendiente"] is True
    assert cont["orden"] == 0

    m = _mapa_cuentas(cont)
    assert m[c_ars["id"]]["orden_en_contenedor"] == 0
    assert m[c_ars["id"]]["principal_de_moneda"] is True
    assert m[c_ars["id"]]["tipo_cuenta"] == "dia_a_dia"
    assert m[c_usd["id"]]["orden_en_contenedor"] == 1
    assert m[c_usd["id"]]["principal_de_moneda"] is True
    assert m[c_usd["id"]]["tipo_cuenta"] == "dia_a_dia"


def test_up2_efectivo_pesos_y_dolares():
    """UP.2: Efectivo Pesos + Efectivo Dólares en un contenedor sin aviso; archivada no ppal."""
    u = uuid4()
    ef_ars = _cuenta(u, "Efectivo Pesos", "ARS", es_efectivo=True, dias=0)
    ef_usd = _cuenta(u, "Efectivo Dólares", "USD", es_efectivo=True, dias=1)

    res = planificar_contenedores([ef_ars, ef_usd])
    assert len(res) == 1
    cont = res[0]
    assert cont["nombre"] == "Efectivo"
    assert cont["es_efectivo"] is True
    assert cont["entidad_id"] is None
    assert cont["origen"] == "union_automatica"
    assert cont["aviso_union_pendiente"] is False
    m = _mapa_cuentas(cont)
    assert m[ef_ars["id"]]["principal_de_moneda"] is True
    assert m[ef_usd["id"]]["principal_de_moneda"] is True

    ef_usd_arch = _cuenta(
        u, "Efectivo Dólares", "USD", estado="archivada", es_efectivo=True, dias=1
    )
    res_arch = planificar_contenedores([ef_ars, ef_usd_arch])
    assert len(res_arch) == 1
    m_arch = _mapa_cuentas(res_arch[0])
    assert m_arch[ef_ars["id"]]["principal_de_moneda"] is True
    assert m_arch[ef_usd_arch["id"]]["principal_de_moneda"] is False


def test_up3_entidad_inferida_del_nombre():
    """UP.3: Santander pesos y Santander dólares sin entidad_id se unen por entidad inferida."""
    u = uuid4()
    s_ars = _cuenta(u, "Santander", "ARS", entidad_id=None, dias=0)
    s_usd = _cuenta(u, "Santander", "USD", entidad_id=None, dias=2)

    res = planificar_contenedores([s_ars, s_usd])
    assert len(res) == 1
    cont = res[0]
    assert cont["nombre"] == ENTIDADES["santander"]["nombre"]
    assert cont["entidad_id"] == "santander"
    assert cont["origen"] == "union_automatica"
    assert cont["aviso_union_pendiente"] is True


def test_up4_iol_dia_a_dia_e_inversion():
    """UP.4: IOL pesos día a día + IOL dólares inversión quedan juntas; inversión no es ppal."""
    u = uuid4()
    c_ars = _cuenta(u, "IOL Pesos", "ARS", entidad_id="iol", es_inversion=False, dias=0)
    c_usd = _cuenta(u, "IOL Dólares", "USD", entidad_id="iol", es_inversion=True, dias=1)

    res = planificar_contenedores([c_ars, c_usd])
    assert len(res) == 1
    cont = res[0]
    assert cont["entidad_id"] == "iol"
    assert cont["nombre"] == ENTIDADES["iol"]["nombre"]
    m = _mapa_cuentas(cont)
    assert m[c_ars["id"]]["tipo_cuenta"] == "dia_a_dia"
    assert m[c_ars["id"]]["principal_de_moneda"] is True
    assert m[c_usd["id"]]["tipo_cuenta"] == "inversion"
    assert m[c_usd["id"]]["principal_de_moneda"] is False


def test_up5_desempate_misma_moneda():
    """UP.5: Dos Galicia en pesos: gana es_principal; sin es_principal gana la más vieja."""
    u = uuid4()
    g1 = _cuenta(u, "Galicia 1", "ARS", entidad_id="galicia", es_principal=False, dias=0)
    g2 = _cuenta(u, "Galicia 2", "ARS", entidad_id="galicia", es_principal=True, dias=5)

    res = planificar_contenedores([g1, g2])
    m = _mapa_cuentas(res[0])
    assert m[g1["id"]]["principal_de_moneda"] is False
    assert m[g2["id"]]["principal_de_moneda"] is True

    g3 = _cuenta(u, "Galicia A", "ARS", entidad_id="galicia", es_principal=False, dias=1)
    g4 = _cuenta(u, "Galicia B", "ARS", entidad_id="galicia", es_principal=False, dias=4)
    res2 = planificar_contenedores([g4, g3])
    m2 = _mapa_cuentas(res2[0])
    assert m2[g3["id"]]["principal_de_moneda"] is True
    assert m2[g4["id"]]["principal_de_moneda"] is False


def test_up6_archivadas_nunca_principales():
    """UP.6: Archivada entra al contenedor pero nunca es principal."""
    u = uuid4()
    g_arch = _cuenta(
        u, "Galicia vieja", "ARS", estado="archivada", entidad_id="galicia",
        es_principal=True, dias=0,
    )
    g_act = _cuenta(u, "Galicia nueva", "ARS", estado="activa", entidad_id="galicia", dias=3)

    res = planificar_contenedores([g_arch, g_act])
    assert len(res) == 1
    m = _mapa_cuentas(res[0])
    assert m[g_arch["id"]]["principal_de_moneda"] is False
    assert m[g_act["id"]]["principal_de_moneda"] is True

    solo_arch = _cuenta(
        u, "Galicia", "ARS", estado="archivada", entidad_id="galicia", dias=0
    )
    res_solo = planificar_contenedores([solo_arch])
    m_solo = _mapa_cuentas(res_solo[0])
    assert m_solo[solo_arch["id"]]["principal_de_moneda"] is False

    # También validamos elegir_principales directo con solo archivadas
    eleg = elegir_principales(
        [
            {
                "id": "a",
                "moneda": "ARS",
                "estado": "archivada",
                "tipo_cuenta": "dia_a_dia",
                "es_principal": True,
                "principal_de_moneda": True,
                "fecha_creacion": BASE_DT,
            }
        ]
    )
    assert eleg["a"] is False


def test_up7_sin_entidad_separadas():
    """UP.7: Cuentas sin entidad van a contenedores separados con su nombre."""
    u = uuid4()
    c1 = _cuenta(u, "Cuenta sueldo", "ARS", dias=0)
    c2 = _cuenta(u, "Ahorros", "ARS", dias=1)

    res = planificar_contenedores([c1, c2])
    assert len(res) == 2
    assert [c["nombre"] for c in res] == ["Cuenta sueldo", "Ahorros"]
    for c in res:
        assert c["entidad_id"] is None
        assert c["origen"] == "migracion"
        assert c["aviso_union_pendiente"] is False


def test_up8_entidad_guardada_mas_inferida():
    """UP.8: Una con entidad_id galicia y otra 'Galicia' sin entidad_id van juntas."""
    u = uuid4()
    c1 = _cuenta(u, "Mi banco", "ARS", entidad_id="galicia", dias=0)
    c2 = _cuenta(u, "Galicia", "USD", entidad_id=None, dias=1)

    res = planificar_contenedores([c1, c2])
    assert len(res) == 1
    assert res[0]["entidad_id"] == "galicia"
    assert res[0]["nombre"] == ENTIDADES["galicia"]["nombre"]
    assert res[0]["origen"] == "union_automatica"
    assert res[0]["aviso_union_pendiente"] is True


def test_up9_personas_distintas_no_se_mezclan():
    """UP.9: Dos personas con Galicia nunca comparten contenedor."""
    u1 = uuid4()
    u2 = uuid4()
    c1 = _cuenta(u1, "Galicia", "ARS", entidad_id="galicia", dias=0)
    c2 = _cuenta(u2, "Galicia", "ARS", entidad_id="galicia", dias=1)

    res = planificar_contenedores([c1, c2])
    assert len(res) == 2
    assert {c["usuario_id"] for c in res} == {u1, u2}
    for c in res:
        assert len(c["cuentas"]) == 1
        assert c["origen"] == "migracion"


def test_up10_orden_y_determinismo():
    """UP.10: Orden de contenedores por fecha más vieja; pesos antes que USD; determinístico."""
    u = uuid4()
    c_vieja_usd = _cuenta(u, "Galicia USD", "USD", entidad_id="galicia", dias=1)
    c_nueva_ars = _cuenta(u, "Galicia ARS", "ARS", entidad_id="galicia", dias=10)
    c_medio = _cuenta(u, "Cuenta sueldo", "ARS", dias=5)
    c_mas_vieja = _cuenta(u, "Ahorros", "ARS", dias=0)

    entrada = [c_nueva_ars, c_medio, c_vieja_usd, c_mas_vieja]
    r1 = planificar_contenedores(entrada)
    r2 = planificar_contenedores(list(reversed(entrada)))

    assert r1 == r2
    assert [c["nombre"] for c in r1] == ["Ahorros", "Galicia", "Cuenta sueldo"]
    assert [c["orden"] for c in r1] == [0, 1, 2]
    galicia = r1[1]
    assert [x["id"] for x in galicia["cuentas"]] == [c_nueva_ars["id"], c_vieja_usd["id"]]
    assert [x["orden_en_contenedor"] for x in galicia["cuentas"]] == [0, 1]


def test_up11_balanz_sola_inversion():
    """UP.11: Balanz sola con es_inversion queda con su nombre, migracion, sin principal."""
    u = uuid4()
    c = _cuenta(u, "Balanz", "ARS", entidad_id="balanz", es_inversion=True, dias=0)

    res = planificar_contenedores([c])
    assert len(res) == 1
    cont = res[0]
    assert cont["nombre"] == "Balanz"
    assert cont["origen"] == "migracion"
    assert cont["aviso_union_pendiente"] is False
    cta = cont["cuentas"][0]
    assert cta["tipo_cuenta"] == "inversion"
    assert cta["principal_de_moneda"] is False


def test_upp_propiedades_3000_personas():
    """UP.P: 3.000 personas al azar (semilla 2026) cumplen todas las invariantes."""
    rng = random.Random(2026)
    ent_ids = sorted(ENTIDADES.keys())
    ent_nombres = [ENTIDADES[k]["nombre"] for k in ent_ids]
    aliases = sorted(ALIAS_ENTIDADES.keys())
    sin_ent_nombres = [
        "Cuenta sueldo",
        "Ahorros",
        "Caja chica",
        "Billetera personal",
        "Fondo viajes",
        "Plata casa",
    ]
    efec_nombres = ["Efectivo Pesos", "Efectivo Dólares"]

    cuentas: list[dict] = []
    for p_idx in range(3000):
        uid = f"user-{p_idx:04d}"
        cant = rng.randint(1, 9)
        for c_idx in range(cant):
            modo = rng.choice(["entidad", "alias", "sin_entidad", "efectivo"])
            es_ef = modo == "efectivo"
            if es_ef:
                nombre = rng.choice(efec_nombres)
                ent_id = None
            elif modo == "entidad":
                eid = rng.choice(ent_ids)
                nombre = rng.choice([ENTIDADES[eid]["nombre"], f"{ENTIDADES[eid]['nombre']} USD"])
                ent_id = eid if rng.random() < 0.6 else None
            elif modo == "alias":
                nombre = rng.choice(aliases)
                ent_id = rng.choice(ent_ids) if rng.random() < 0.3 else None
            else:
                nombre = rng.choice(sin_ent_nombres)
                ent_id = rng.choice(ent_ids) if rng.random() < 0.15 else None

            moneda = "ARS" if rng.random() < 0.7 else "USD"
            estado = "activa" if rng.random() < 0.85 else "archivada"
            es_inv = (not es_ef) and (rng.random() < 0.2)
            es_ppal = rng.random() < 0.15
            fecha = BASE_DT + timedelta(seconds=rng.randint(0, 86400 * 365))
            cuentas.append(
                {
                    "id": f"c-{p_idx:04d}-{c_idx:02d}",
                    "usuario_id": uid,
                    "nombre": nombre,
                    "moneda": moneda,
                    "estado": estado,
                    "es_efectivo": es_ef,
                    "es_inversion": es_inv,
                    "es_principal": es_ppal,
                    "entidad_id": ent_id,
                    "fecha_creacion": fecha,
                }
            )

    salida = planificar_contenedores(cuentas)
    entrada_por_id = {c["id"]: c for c in cuentas}
    violaciones: list[str] = []

    vistas: dict[str, int] = defaultdict(int)
    cont_por_cuenta: dict[str, int] = {}
    conts_por_usuario: dict[str, list[dict]] = defaultdict(list)

    for idx_cont, cont in enumerate(salida):
        uid = cont["usuario_id"]
        conts_por_usuario[uid].append(cont)
        ordenes_cta = [x["orden_en_contenedor"] for x in cont["cuentas"]]
        if ordenes_cta != list(range(len(cont["cuentas"]))):
            violaciones.append(f"orden_en_contenedor con huecos en {uid}")

        por_mon: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
        for cta_out in cont["cuentas"]:
            cid = cta_out["id"]
            vistas[cid] += 1
            cont_por_cuenta[cid] = idx_cont
            orig = entrada_por_id[cid]
            if orig["usuario_id"] != uid:
                violaciones.append(f"cuenta {cid} en usuario ajeno")
            if bool(orig["es_efectivo"]) != bool(cont["es_efectivo"]):
                violaciones.append(f"efectivo mezclado en {cid}")
            esp_tipo = "inversion" if orig["es_inversion"] else "dia_a_dia"
            if cta_out["tipo_cuenta"] != esp_tipo:
                violaciones.append(f"tipo_cuenta erróneo en {cid}")
            por_mon[orig["moneda"]].append((orig, cta_out))

        for mon, pares in por_mon.items():
            ppales = [o for o, out in pares if out["principal_de_moneda"]]
            cands = [
                o
                for o, out in pares
                if o["estado"] == "activa" and out["tipo_cuenta"] == "dia_a_dia"
            ]
            if len(ppales) > 1:
                violaciones.append(f"más de una principal en {uid}/{mon}")
            for p in ppales:
                if p["estado"] != "activa" or p["es_inversion"]:
                    violaciones.append(f"principal inválida en {p['id']}")
            if cands and len(ppales) != 1:
                violaciones.append(f"sin principal única teniendo candidatas en {uid}/{mon}")
            if not cands and ppales:
                violaciones.append(f"principal sin candidatas en {uid}/{mon}")

    if set(vistas.keys()) != set(entrada_por_id.keys()) or any(v != 1 for v in vistas.values()):
        violaciones.append("cuentas faltantes o duplicadas")

    for uid, conts in conts_por_usuario.items():
        if [c["orden"] for c in conts] != list(range(len(conts))):
            violaciones.append(f"orden contenedor con huecos en {uid}")
        if sum(1 for c in conts if c["es_efectivo"]) > 1:
            violaciones.append(f"más de un contenedor efectivo en {uid}")

    por_usr_entrada: dict[str, list[dict]] = defaultdict(list)
    for c in cuentas:
        por_usr_entrada[c["usuario_id"]].append(c)

    for uid, lst in por_usr_entrada.items():
        no_ef = [c for c in lst if not c["es_efectivo"]]
        ents = {
            c["id"]: entidad_de_billetera(
                SimpleNamespace(entidad_id=c["entidad_id"], nombre=c["nombre"])
            )
            for c in no_ef
        }
        for c in no_ef:
            e = ents[c["id"]]
            cont_c = salida[cont_por_cuenta[c["id"]]]
            if e is None and len(cont_c["cuentas"]) != 1:
                violaciones.append(f"cuenta sin entidad {c['id']} no quedó sola")
        for i in range(len(no_ef)):
            for j in range(i + 1, len(no_ef)):
                a, b = no_ef[i], no_ef[j]
                ea, eb = ents[a["id"]], ents[b["id"]]
                mismo = cont_por_cuenta[a["id"]] == cont_por_cuenta[b["id"]]
                if ea is not None and ea == eb and not mismo:
                    violaciones.append(f"misma entidad separada: {a['id']} y {b['id']}")
                if ea != eb and mismo:
                    violaciones.append(f"distinta entidad junta: {a['id']} y {b['id']}")

    assert violaciones == [], f"Violaciones ({len(violaciones)}): {violaciones[:10]}"
    assert len(ent_nombres) == len(ENTIDADES)
