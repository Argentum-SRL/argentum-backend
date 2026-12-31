"""
7.14 D4 — Cuentas del borrador de ticket (armar_borrador) y conversión de moneda (convertir).
Todas las pruebas son puras: sin base de datos y sin IA.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import random

import pytest

from app.core.division import FormaExtra, ModoReparto, TipoExtra
from app.core.reglas_texto_web import problemas_texto_web
from app.core.ticket import RenglonLeido, TicketLeido
from app.models.usuario import Moneda
from app.services.division import errores
from app.services.division.calculo import Consumo, Extra, Persona, repartir
from app.services.division.errores import ErrorDivision
from app.services.division.ticket import armar_borrador, convertir

FECHA_BASE = date(2026, 12, 20)


def _ticket(**campos) -> TicketLeido:
    base = {
        "documento": "ticket_compra",
        "comercio": "La Farola",
        "categoria": "Alimentación",
        "fecha": FECHA_BASE,
        "moneda": "ARS",
        "moneda_escrita": "$",
        "total": Decimal("21000"),
        "medio_pago": None,
        "propina_sugerida": None,
        "renglones": (),
        "en_texto": None,
    }
    base.update(campos)
    return TicketLeido(**base)


def _renglon(
    descripcion: str,
    importe: Decimal | None,
    tipo: str = "consumo",
    *,
    cantidad: Decimal | None = None,
    precio_unitario: Decimal | None = None,
    descuento_de: int | None = None,
    de_banco: bool = False,
) -> RenglonLeido:
    return RenglonLeido(
        descripcion=descripcion,
        cantidad=cantidad,
        precio_unitario=precio_unitario,
        importe=importe,
        tipo=tipo,
        descuento_de=descuento_de,
        de_banco=de_banco,
    )


def _codigos_avisos(borrador: dict) -> list[str]:
    for aviso in borrador["avisos"]:
        assert len(aviso["texto"]) <= 90, aviso
        assert problemas_texto_web(aviso["texto"]) == [], aviso
    return [a["codigo"] for a in borrador["avisos"]]


def test_a_bar_basico_con_y_sin_fecha():
    """(a) Bar: pizza 12000, 3 cervezas a 3000 = 9000, total 21000."""
    renglones = (
        _renglon("Pizza muzzarella", Decimal("12000")),
        _renglon("Cerveza", Decimal("9000"), cantidad=Decimal("3"), precio_unitario=Decimal("3000")),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["modo"] == "items"
    assert b["total"] == Decimal("21000.00")
    assert b["total_pagado"] == Decimal("21000.00")
    assert b["suma"] == Decimal("21000.00")
    assert b["diferencia"] == Decimal("0.00")
    assert [c["unidades"] for c in b["consumos"]] == [None, 3]
    assert [c["monto"] for c in b["consumos"]] == [Decimal("12000.00"), Decimal("9000.00")]
    assert [c["revisar"] for c in b["consumos"]] == [None, None]
    assert _codigos_avisos(b) == []

    b_sin_fecha = armar_borrador(
        _ticket(renglones=renglones, total=Decimal("21000"), fecha=None), Moneda.ARS
    )
    assert b_sin_fecha["cierra"] is True
    assert _codigos_avisos(b_sin_fecha) == ["SIN_FECHA"]


def test_b_propina_incluida():
    """(b) Propina 10% incluida en el total: extra propina PROPORCIONAL."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Cerveza", Decimal("9000"), cantidad=Decimal("3"), precio_unitario=Decimal("3000")),
        _renglon("Propina 10%", Decimal("2100"), tipo="propina"),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("23100")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["total"] == Decimal("23100.00")
    assert b["suma"] == Decimal("23100.00")
    assert b["diferencia"] == Decimal("0.00")
    assert b["propina_sugerida"] is None
    assert b["extras"] == [
        {
            "tipo": TipoExtra.PROPINA.value,
            "monto": Decimal("2100.00"),
            "forma": FormaExtra.PROPORCIONAL.value,
            "descripcion": "Propina 10%",
        }
    ]
    assert _codigos_avisos(b) == []


def test_c_propina_en_renglones_no_sumada():
    """(c) Propina leída en renglones pero no sumada al total: propina_sugerida y PROPINA_APARTE."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Cerveza", Decimal("9000")),
        _renglon("Propina sugerida", Decimal("2100"), tipo="propina"),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["extras"] == []
    assert b["propina_sugerida"] == Decimal("2100.00")
    assert _codigos_avisos(b) == ["PROPINA_APARTE"]
    assert "$2.100" in b["avisos"][0]["texto"]


def test_d_cubierto():
    """(d) Cubierto 4 x 500 = 2000 entra como extra cubierto en partes iguales."""
    renglones = (
        _renglon("Milanesas", Decimal("20000")),
        _renglon(
            "Cubierto", Decimal("2000"), tipo="cubierto",
            cantidad=Decimal("4"), precio_unitario=Decimal("500"),
        ),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("22000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["extras"] == [
        {
            "tipo": TipoExtra.CUBIERTO.value,
            "monto": Decimal("2000.00"),
            "forma": FormaExtra.IGUALES.value,
            "descripcion": "Cubierto",
        }
    ]
    assert _codigos_avisos(b) == []


def test_e_promo_2x1_sobre_articulo():
    """(e) 2x1: dos hamburguesas 16000 con descuento 8000 descuento_de=1 → consumo 8000, unidades 2."""
    renglones = (
        _renglon(
            "Hamburguesa", Decimal("16000"),
            cantidad=Decimal("2"), precio_unitario=Decimal("8000"),
        ),
        _renglon("Promo 2x1", Decimal("8000"), tipo="descuento", descuento_de=1),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("8000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["descuentos"] == []
    assert len(b["consumos"]) == 1
    assert b["consumos"][0]["monto"] == Decimal("8000.00")
    assert b["consumos"][0]["unidades"] == 2
    assert b["suma"] == Decimal("8000.00")
    assert b["diferencia"] == Decimal("0.00")
    assert _codigos_avisos(b) == []


def test_f_descuento_general_10_por_ciento():
    """(f) 10% general: consumos 20000, descuento 2000, total 18000 → diferencia -2000."""
    renglones = (
        _renglon("Asado", Decimal("12000")),
        _renglon("Ensalada", Decimal("8000")),
        _renglon("Descuento 10%", Decimal("2000"), tipo="descuento"),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("18000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["descuentos"] == [{"descripcion": "Descuento 10%", "monto": Decimal("2000.00")}]
    assert b["suma"] == Decimal("20000.00")
    assert b["diferencia"] == Decimal("-2000.00")
    assert _codigos_avisos(b) == ["DESCUENTO_GENERAL"]
    assert "$2.000" in b["avisos"][0]["texto"]


def test_g_descuento_de_banco():
    """(g) Banco: consumos 20000, descuento banco 5000, total leído 15000 → total 20000, ajuste 5000."""
    renglones = (
        _renglon("Cena", Decimal("20000")),
        _renglon("Promo Banco", Decimal("5000"), tipo="descuento", de_banco=True),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("15000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["total"] == Decimal("20000.00")
    assert b["total_pagado"] == Decimal("15000.00")
    assert b["ajuste"] == {"tipo": "descuento", "monto": Decimal("5000.00"), "compartir": False}
    assert b["descuentos"] == []
    assert _codigos_avisos(b) == ["DESCUENTO_BANCO"]


def test_h_iva_contenido_se_saca_y_cierra():
    """(h) IVA contenido leído como impuesto se descarta porque ya estaba incluido en los precios."""
    renglones = (
        _renglon("Empanadas", Decimal("21000")),
        _renglon("IVA contenido", Decimal("3644.63"), tipo="impuesto"),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["extras"] == []
    assert b["suma"] == Decimal("21000.00")
    assert _codigos_avisos(b) == []


def test_i_impuesto_sumado_en_dolares():
    """(i) Impuesto sumado aparte (USD 40 + 3.55 = 43.55) queda como extra otro."""
    renglones = (
        _renglon("Burgers", Decimal("40")),
        _renglon("Sales tax", Decimal("3.55"), tipo="impuesto"),
    )
    b = armar_borrador(
        _ticket(renglones=renglones, total=Decimal("43.55"), moneda="USD", moneda_escrita="US$"),
        Moneda.USD,
    )

    assert b["cierra"] is True
    assert b["extras"] == [
        {
            "tipo": TipoExtra.OTRO.value,
            "monto": Decimal("3.55"),
            "forma": FormaExtra.PROPORCIONAL.value,
            "descripcion": "Sales tax",
        }
    ]
    assert _codigos_avisos(b) == []


def test_j_importe_con_precio_unitario():
    """(j) La IA puso el precio de 1 (3000) en 3 x 3000: el borrador usa cantidad * precio = 9000."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Cerveza", Decimal("3000"), cantidad=Decimal("3"), precio_unitario=Decimal("3000")),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["consumos"][1]["monto"] == Decimal("9000.00")
    assert b["consumos"][1]["unidades"] == 3
    assert b["suma"] == Decimal("21000.00")
    assert _codigos_avisos(b) == []


def test_k_renglon_ilegible():
    """(k) Un renglón sin importe: monto None, monto_sugerido = lo que falta, aviso NO_SE_LEE."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Trago borroso", None),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is False
    assert b["modo"] == "items"
    assert b["diferencia"] is None
    assert b["consumos"][1]["monto"] is None
    assert b["consumos"][1]["monto_sugerido"] == Decimal("9000.00")
    assert b["consumos"][1]["revisar"] == "no_se_lee"
    assert _codigos_avisos(b) == ["NO_SE_LEE"]


def test_l_no_cierra():
    """(l) Los renglones no suman el total: NO_CIERRA con ambos montos formateados."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Cerveza", Decimal("3000")),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("21000")), Moneda.ARS)

    assert b["cierra"] is False
    assert b["suma"] == Decimal("15000.00")
    assert b["diferencia"] == Decimal("6000.00")
    assert _codigos_avisos(b) == ["NO_CIERRA"]
    texto = b["avisos"][0]["texto"]
    assert "$15.000" in texto and "$21.000" in texto


def test_m_sin_total():
    """(m) Sin total visible: total None, total_sugerido con la suma y aviso SIN_TOTAL."""
    renglones = (
        _renglon("Pizza", Decimal("12000")),
        _renglon("Cerveza", Decimal("9000")),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=None), Moneda.ARS)

    assert b["total"] is None
    assert b["total_pagado"] is None
    assert b["total_sugerido"] == Decimal("21000.00")
    assert b["diferencia"] is None
    assert b["cierra"] is False
    assert _codigos_avisos(b) == ["SIN_TOTAL"]


def test_n_otra_moneda():
    """(n) Otra moneda: moneda None, moneda_leida 'R$' y aviso OTRA_MONEDA."""
    renglones = (_renglon("Açaí", Decimal("50")),)
    b = armar_borrador(
        _ticket(renglones=renglones, total=Decimal("50"), moneda=None, moneda_escrita="R$"),
        Moneda.ARS,
    )

    assert b["moneda"] is None
    assert b["moneda_leida"] == "R$"
    assert b["cierra"] is True
    assert _codigos_avisos(b) == ["OTRA_MONEDA"]


def test_o_dolares_en_grupo_de_pesos():
    """(o) Ticket en dólares dentro de grupo en pesos: aviso MONEDA_DISTINTA."""
    renglones = (_renglon("Cena", Decimal("40")),)
    b = armar_borrador(
        _ticket(renglones=renglones, total=Decimal("40"), moneda="USD", moneda_escrita="US$"),
        Moneda.ARS,
    )

    assert b["moneda"] == "USD"
    assert b["moneda_leida"] is None
    assert _codigos_avisos(b) == ["MONEDA_DISTINTA"]
    assert "dólares" in b["avisos"][0]["texto"]


def test_p_sin_renglones():
    """(p) Sin renglones: modo iguales y SIN_CONSUMOS (salvo factura o transferencia)."""
    b = armar_borrador(_ticket(renglones=(), total=Decimal("21000")), Moneda.ARS)
    assert b["modo"] == "iguales"
    assert b["consumos"] == []
    assert _codigos_avisos(b) == ["SIN_CONSUMOS"]

    b_fac = armar_borrador(
        _ticket(documento="factura_servicio", renglones=(), total=Decimal("21000")), Moneda.ARS
    )
    assert b_fac["modo"] == "iguales"
    assert _codigos_avisos(b_fac) == []


def test_q_130_consumos_agrupados_a_100():
    """(q) 130 consumos se compactan a 100 con 'Otros consumos' conservando la suma exacta."""
    renglones = tuple(_renglon(f"Item {i}", Decimal("100")) for i in range(1, 131))
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("13000")), Moneda.ARS)

    assert b["cierra"] is True
    assert len(b["consumos"]) == 100
    assert b["consumos"][99]["descripcion"] == "Otros consumos"
    assert b["consumos"][99]["monto"] == Decimal("3100.00")
    assert sum(c["monto"] for c in b["consumos"]) == Decimal("13000.00")


def test_r_por_peso_sin_unidades():
    """(r) Artículo por peso 0.350 x 10000 = 3500: unidades queda None."""
    renglones = (
        _renglon(
            "Jamón crudo", Decimal("3500"),
            cantidad=Decimal("0.350"), precio_unitario=Decimal("10000"),
        ),
    )
    b = armar_borrador(_ticket(renglones=renglones, total=Decimal("3500")), Moneda.ARS)

    assert b["cierra"] is True
    assert b["consumos"][0]["monto"] == Decimal("3500.00")
    assert b["consumos"][0]["unidades"] is None
    assert b["consumos"][0]["precio_unitario"] == Decimal("10000.00")


def test_s_convertir_exacto_y_validacion():
    """(s) convertir escala en fracciones exactas y mantiene suma exacta."""
    res = convertir(
        total=Decimal("100"),
        total_pagado=Decimal("100"),
        pagado=Decimal("25333.33"),
        consumos=[Decimal("33.33"), Decimal("33.33"), Decimal("33.34")],
        extras=[],
    )
    assert res["total"] == Decimal("25333.33")
    assert res["extras"] == []
    assert res["ajuste"] == Decimal("0.00")
    assert sum(res["consumos"]) == Decimal("25333.33")
    assert res["consumos"] == [Decimal("8443.60"), Decimal("8443.60"), Decimal("8446.13")]

    # Con descuento de banco en la moneda original (total 100, total_pagado 80, pagado 20000 → total 25000, ajuste +5000)
    res_desc = convertir(
        total=Decimal("100"),
        total_pagado=Decimal("80"),
        pagado=Decimal("20000"),
        consumos=[Decimal("60"), Decimal("40")],
        extras=[],
    )
    assert res_desc["total"] == Decimal("25000.00")
    assert res_desc["ajuste"] == Decimal("5000.00")
    assert sum(res_desc["consumos"]) == Decimal("25000.00")

    with pytest.raises(ErrorDivision) as exc:
        convertir(Decimal("0"), Decimal("100"), Decimal("1000"), [Decimal("10")], [])
    assert exc.value.mensaje == errores.TOTAL_CERO


def test_azar_500_tickets_cierran_y_reparten_exacto():
    """500 tickets armados al azar con semilla fija: el borrador cierra y repartir() suma total."""
    rng = random.Random(20261231)
    personas = [Persona("Ana"), Persona("Beto"), Persona("Caro"), Persona("Dani")]

    for n in range(500):
        renglones: list[RenglonLeido] = []
        n_cons = rng.randint(1, 8)
        suma_cons = Decimal("0")
        montos_cons: list[Decimal] = []

        for i in range(n_cons):
            if rng.random() < 0.4:
                unid = rng.randint(2, 6)
                pu = Decimal(rng.randint(500, 5000))
                imp = pu * unid
                renglones.append(
                    _renglon(
                        f"Item {i + 1}", imp,
                        cantidad=Decimal(unid), precio_unitario=pu,
                    )
                )
            else:
                imp = Decimal(rng.randint(500, 15000))
                renglones.append(_renglon(f"Item {i + 1}", imp))
            montos_cons.append(imp)
            suma_cons += imp

        # Promo opcional sobre un artículo (siempre menor al importe para que siga > 0).
        suma_promo = Decimal("0")
        if rng.random() < 0.45:
            idx_obj = rng.randint(1, n_cons)
            monto_obj = montos_cons[idx_obj - 1]
            if monto_obj > Decimal("200"):
                promo = Decimal(rng.randint(100, int(monto_obj) - 100))
                renglones.append(
                    _renglon("Promo artículo", promo, tipo="descuento", descuento_de=idx_obj)
                )
                suma_promo += promo

        # Descuento general opcional (menor al saldo de consumos).
        suma_desc_gen = Decimal("0")
        neto_cons = suma_cons - suma_promo
        if rng.random() < 0.35 and neto_cons > Decimal("500"):
            desc_gen = Decimal(rng.randint(100, int(neto_cons // 3)))
            renglones.append(_renglon("Descuento local", desc_gen, tipo="descuento"))
            suma_desc_gen += desc_gen

        # Extras opcionales (propina, cubierto, envío, impuesto sumado).
        suma_extras = Decimal("0")
        for tipo_ex in ("propina", "cubierto", "envio", "impuesto"):
            if rng.random() < 0.35:
                m_ex = Decimal(rng.randint(200, 3000))
                renglones.append(_renglon(tipo_ex.capitalize(), m_ex, tipo=tipo_ex))
                suma_extras += m_ex

        total_gasto = neto_cons - suma_desc_gen + suma_extras

        # Descuento o recargo de banco opcional.
        desc_banco = Decimal("0")
        rec_banco = Decimal("0")
        if rng.random() < 0.30 and total_gasto > Decimal("1000"):
            desc_banco = Decimal(rng.randint(100, int(total_gasto // 3)))
            renglones.append(_renglon("Desc banco", desc_banco, tipo="descuento", de_banco=True))
        elif rng.random() < 0.25:
            rec_banco = Decimal(rng.randint(100, 2000))
            renglones.append(_renglon("Recargo tarjeta", rec_banco, tipo="recargo", de_banco=True))

        total_leido = total_gasto - desc_banco + rec_banco

        leido = _ticket(renglones=tuple(renglones), total=total_leido)
        b = armar_borrador(leido, Moneda.ARS)

        assert b["cierra"] is True, f"Ticket #{n} no cerró: {b}"
        assert b["total"] == total_gasto.quantize(Decimal("0.01")), f"Ticket #{n}"
        assert b["modo"] == "items", f"Ticket #{n}"

        consumos_motor = [Consumo(c["monto"]) for c in b["consumos"]]
        extras_motor = [Extra(e["monto"], FormaExtra(e["forma"])) for e in b["extras"]]
        rep = repartir(
            total=b["total"],
            personas=personas,
            modo=ModoReparto(b["modo"]),
            consumos=consumos_motor,
            extras=extras_motor,
            turno=n,
        )
        assert sum(rep.partes.values()) == b["total"], f"Ticket #{n} no sumó total"
