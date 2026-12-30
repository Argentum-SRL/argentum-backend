# -*- coding: utf-8 -*-
"""
Pruebas de lectura ampliada de deudas por WhatsApp (montos, frases nuevas, colas,
negados, comercios, nombres prohibidos y frases que no deben cambiar).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.core import jerga
from app.routers.whatsapp import deudas_wpp
from app.routers.whatsapp.deudas_texto_acciones_wpp import leer_accion
from app.routers.whatsapp.deudas_texto_salida_wpp import leer_salida
from app.routers.whatsapp.deudas_texto_wpp import (
    _persona_aceptable,
    leer_pedido,
    separar_cuenta,
)
from app.routers.whatsapp.montos_palabras import buscar_monto, monto_en_palabras
from tests.deudas.test_deudas_whatsapp import (
    TEL,
    _FIXTURES,
    _entorno_seguro,
    _enviar,
    bot_fixture,
    db_fixture,
)

_ = (_FIXTURES, _entorno_seguro, bot_fixture, db_fixture)

HOY = date(2026, 12, 23)
D = Decimal


# ---------------------------------------------------------------- montos: jerga y buscar_monto


@pytest.mark.parametrize("palabra", ["millon", "millón", "millones"])
def test_jerga_millones(palabra):
    """multiplicador_de y el sufijo entienden millon, millón y millones (1.000.000)."""
    assert jerga.multiplicador_de(palabra) == 1000000
    assert jerga.multiplicador_de(palabra) == 1000000


@pytest.mark.parametrize(
    "texto, esperado, resto",
    [
        ("2 millones", "2000000", ""),
        ("1,5 millones", "1500000", ""),
        ("1 millón", "1000000", ""),
        ("2 lucas y media", "2500", ""),
        ("2 palos y medio", "2500000", ""),
        ("20 lucas y media", "20500", ""),
        ("le presté 2 lucas y media a Sofi", "2500", "le presté a Sofi"),
        ("2 y media", "2", "y media"),
    ],
)
def test_buscar_monto_multiplicadores_y_medio(texto, esperado, resto):
    """buscar_monto suma medio multiplicador con 'y medio/media' y sin multiplicador no cambia."""
    val, sin_monto = buscar_monto(texto)
    assert val == D(esperado)
    assert sin_monto == resto


@pytest.mark.parametrize(
    "texto, esperado",
    [
        ("veinte mil", "20000"),
        ("cien lucas", "100000"),
        ("un millon y medio", "1500000"),
        ("medio millon", "500000"),
    ],
)
def test_monto_en_palabras_con_multiplicador(texto, esperado):
    """monto_en_palabras interpreta montos en palabras con multiplicador, incluido medio millon."""
    assert monto_en_palabras(texto) == D(esperado)


# ---------------------------------------------------------------- leer_pedido: frases válidas


@pytest.mark.parametrize(
    "texto, accion, monto, moneda, persona, lugar, fecha, cuotas",
    [
        # Montos con millones, "y media", "de pesos/dólares" y en palabras
        ("saqué un préstamo de 1,5 millones en 12 cuotas", "prestamo", "1500000", None, None, None, None, 12),
        ("saqué un préstamo de 2 millones de pesos en 12 cuotas", "prestamo", "2000000", "ARS", None, None, None, 12),
        ("saqué un préstamo de 1,5 millones de dólares en 6 cuotas", "prestamo", "1500000", "USD", None, None, None, 6),
        ("le presté 2 lucas y media a Sofi", "te_deben", "2500", None, "Sofi", None, None, None),
        ("le presté veinte mil a Juan", "te_deben", "20000", None, "Juan", None, None, None),
        ("me prestó cien lucas mi viejo", "debes_persona", "100000", None, "mi viejo", None, None, None),
        ("saqué un préstamo de un millón y medio en 12 cuotas", "prestamo", "1500000", None, None, None, None, 12),
        ("saqué un préstamo de medio millón de pesos en 6 cuotas", "prestamo", "500000", "ARS", None, None, None, 6),
        # Fecha al principio
        ("el 10/12 le presté 8000 a Sofi", "te_deben", "8000", None, "Sofi", None, date(2026, 12, 10), None),
        # Colas tapadas antes de buscar fecha y persona
        ("le presté 2 lucas y media a Sofi hasta el 15", "te_deben", "2500", None, "Sofi", None, None, None),
        ("le presté 20 mil a Juan que me lo devuelve el 15/1", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan que me la devuelve el viernes", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan que me los devuelve el lunes", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan que me las devuelve el 28/12", "te_deben", "20000", None, "Juan", None, None, None),
        ("me prestó 30 mil mi viejo que se lo devuelvo el 10/1", "debes_persona", "30000", None, "mi viejo", None, None, None),
        ("me prestó 30 mil mi viejo que se la devuelvo el viernes", "debes_persona", "30000", None, "mi viejo", None, None, None),
        ("le presté 15 mil a Ana y me lo devuelve el viernes", "te_deben", "15000", None, "Ana", None, None, None),
        ("le presté 15 mil a Ana y me los devuelve el 28/12", "te_deben", "15000", None, "Ana", None, None, None),
        ("le presté 20 mil a Juan para el alquiler del 10/1", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por el asado del viernes", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por la cena", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por los pasajes", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por las entradas", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por un viaje", "te_deben", "20000", None, "Juan", None, None, None),
        ("le presté 20 mil a Juan por una entrada", "te_deben", "20000", None, "Juan", None, None, None),
        ("saqué un préstamo de 500 mil para pagar en 12 cuotas", "prestamo", "500000", None, None, None, None, 12),
        ("saqué un préstamo de 500 mil a pagar en 12 cuotas", "prestamo", "500000", None, None, None, None, 12),
        # Determinantes pegados al monto
        ("Juan me pagó los 20 mil que me debía", "cobrar", "20000", None, "Juan", None, None, None),
        ("me devolvió las 10 lucas Sofi", "cobrar", "10000", None, "Sofi", None, None, None),
        ("le devolví esos 20 mil a Juan", "devolver", "20000", None, "Juan", None, None, None),
        ("le devolví esas 5 lucas a Ana", "devolver", "5000", None, "Ana", None, None, None),
        ("le presté unos 10 mil a Pedro", "te_deben", "10000", None, "Pedro", None, None, None),
        ("le presté unas 5 lucas a Sofi", "te_deben", "5000", None, "Sofi", None, None, None),
        # "ya no" no cuenta como negado
        ("Juan me devolvió 20 mil, ya no me debe nada", "cobrar", "20000", None, "Juan", None, None, None),
        ("le devolví 20 mil a Juan, ya no le debo", "devolver", "20000", None, "Juan", None, None, None),
        # Banco / financiera -> prestamo
        ("el banco me prestó 500 mil", "prestamo", "500000", None, None, None, None, None),
        ("banco me prestó 500 mil", "prestamo", "500000", None, None, None, None, None),
        ("la financiera me prestó 500 mil", "prestamo", "500000", None, None, "financiera", None, None),
        # Frases nuevas
        ("pedí prestado 20 mil a Juan", "debes_persona", "20000", None, "Juan", None, None, None),
        ("pedí prestados 20 mil a Juan", "debes_persona", "20000", None, "Juan", None, None, None),
        ("pedí prestada 20 lucas a Ana", "debes_persona", "20000", None, "Ana", None, None, None),
        ("pedí prestadas 20 lucas a Ana", "debes_persona", "20000", None, "Ana", None, None, None),
        ("le pedí prestado 50 mil a mi viejo", "debes_persona", "50000", None, "mi viejo", None, None, None),
        ("le pedí prestados 50 mil a mi viejo", "debes_persona", "50000", None, "mi viejo", None, None, None),
        ("le dejé 20 mil a Juan prestado", "te_deben", "20000", None, "Juan", None, None, None),
        ("le dejé 20 mil a Juan prestados", "te_deben", "20000", None, "Juan", None, None, None),
        ("le pagué 20 mil de la deuda a Juan", "devolver", "20000", None, "Juan", None, None, None),
        ("le pagué a Juan 20 mil de la deuda", "devolver", "20000", None, "Juan", None, None, None),
        ("Juan me dio 10 mil de lo que me debe", "cobrar", "10000", None, "Juan", None, None, None),
        ("Juan me pasó 10 mil de lo que me debía", "cobrar", "10000", None, "Juan", None, None, None),
        ("Juan me transfirió 10 mil de lo que me debe", "cobrar", "10000", None, "Juan", None, None, None),
        ("Juan me pagó 10 mil de lo que me debía", "cobrar", "10000", None, "Juan", None, None, None),
        ("Juan me transfirió 10 mil de los 30 mil que me debe", "cobrar", "10000", None, "Juan", None, None, None),
        ("Sofi me pasó 5 lucas de los 20 mil que me debía", "cobrar", "5000", None, "Sofi", None, None, None),
        ("me adelantaron 200 mil del sueldo", "adelanto", "200000", None, None, None, None, None),
        # Cuotas del préstamo en veces/pagos/meses y lugar sin preposición final
        ("saqué un préstamo de 500 mil en 6 veces", "prestamo", "500000", None, None, None, None, 6),
        ("saqué un préstamo de 500 mil en 6 pagos", "prestamo", "500000", None, None, None, None, 6),
        ("saqué un préstamo de 500 mil en 6 meses", "prestamo", "500000", None, None, None, None, 6),
        ("saqué un préstamo en Mercado Pago de 500000 en 12 cuotas", "prestamo", "500000", None, None, "Mercado Pago", None, 12),
    ],
)
def test_leer_pedido_frases_nuevas(texto, accion, monto, moneda, persona, lugar, fecha, cuotas):
    """leer_pedido extrae acción, monto, moneda, persona, lugar, fecha y cuotas."""
    p = leer_pedido(texto, HOY)
    assert p is not None, texto
    assert (p.accion, p.monto, p.moneda, p.persona, p.lugar, p.fecha, p.cuotas) == (
        accion,
        D(monto),
        moneda,
        persona,
        lugar,
        fecha,
        cuotas,
    )


def test_por_sin_articulo_no_pierde_cuenta():
    """Una cuenta después de 'por' sin artículo se conserva para separar_cuenta."""
    p = leer_pedido("le presté 20 mil a Juan por Mercado Pago", HOY)
    assert p is not None and p.accion == "te_deben" and p.monto == D("20000")
    persona, cuenta = separar_cuenta(p.palabras_resto, lambda t: t.lower() == "mercado pago")
    assert (persona, cuenta) == ("Juan", "Mercado Pago")


# ---------------------------------------------------------------- leer_pedido: rechazos


@pytest.mark.parametrize(
    "texto",
    [
        # Negados
        "no me devolvió 20 mil Juan",
        "no le presté 20 mil a Juan",
        "todavía no me pagó los 20 mil que me debía Juan",
        "nunca me devolvió 10 mil Juan",
        # Palabra suelta sin multiplicador nunca es un monto
        "le presté una a Juan",
        "le presté un a Juan",
        "le presté dos a Juan",
        # Comercios en cobrar (reintegros)
        "el súper me devolvió 5000",
        "supermercado me devolvió 5000",
        "me devolvió 3000 el kiosco",
        "la farmacia me devolvió 4000",
        "una tienda me devolvió 5000",
        "el negocio me devolvió 5000",
        "el local me devolvió 5000",
        "el banco me devolvió 15 mil",
        "la tarjeta me devolvió 8000",
        "la obra social me devolvió 20 mil",
        "prepaga me devolvió 12 mil",
        "Mercado Pago me devolvió 5000",
        "Mercado Libre me devolvió 10 mil",
        "AFIP me devolvió 50 mil",
        "ARCA me devolvió 50 mil",
    ],
)
def test_leer_pedido_rechaza_negados_comercios_y_sin_monto(texto):
    """Negados, montos en palabras sin multiplicador y comercios en cobrar devuelven None."""
    assert leer_pedido(texto, HOY) is None


@pytest.mark.parametrize(
    "palabra",
    [
        "te", "me", "se", "no", "si", "lo", "los", "la", "las", "ya",
        "un", "una", "y", "media", "medio", "millones", "todo", "nada", "eso",
    ],
)
def test_nombre_no_puede_ser_palabra_prohibida(palabra):
    """El nombre nunca puede ser solo una de las palabras prohibidas."""
    assert _persona_aceptable(palabra) is False
    assert leer_pedido(f"me prestó 5000 {palabra}", HOY) is None


# ---------------------------------------------------------------- deudas_texto_acciones_wpp


@pytest.mark.parametrize(
    "texto, accion, monto, persona, lugar",
    [
        ("le quedé debiendo 20 mil a Juan", "le_debo", "20000", "Juan", None),
        ("quedé debiendo 15 lucas a Sofi", "le_debo", "15000", "Sofi", None),
        ("me fió 5000 el almacenero", "le_debo", "5000", "almacenero", None),
        ("me fio 5000 el almacenero", "le_debo", "5000", "almacenero", None),
        ("los chicos del fútbol me deben 20 mil", "me_debe", "20000", "los chicos del fútbol", None),
        ("me deben 20 mil los chicos del fútbol", "me_debe", "20000", "los chicos", None),
        ("este mes no pude pagar la cuota del préstamo", "no_pague_cuota", None, None, None),
        ("el mes pasado no pude pagar la cuota del préstamo", "no_pague_cuota", None, None, None),
        ("hoy pagué la cuota del préstamo", "pague_cuota", None, None, None),
        ("ayer pagué la cuota del préstamo", "pague_cuota", None, None, None),
        ("todavía no pagué la cuota del préstamo", "no_pague_cuota", None, None, None),
        ("este mes no pude pagar la cuota del préstamo de Galicia", "no_pague_cuota", None, None, "Galicia"),
    ],
)
def test_leer_accion_frases_nuevas(texto, accion, monto, persona, lugar):
    """leer_accion cubre quedé debiendo, me fió, colectivos y fechas que no son lugar."""
    p = leer_accion(texto, HOY)
    assert p is not None, texto
    assert (p.accion, p.monto, p.persona, p.lugar) == (
        accion,
        D(monto) if monto is not None else None,
        persona,
        lugar,
    )


def test_leer_debe_rechaza_numero_pelado_con_plural():
    """Un número sin multiplicador, signo ni moneda seguido de plural no moneda no es plata."""
    assert leer_accion("me debe 3 birras Juan", HOY) is None


# ---------------------------------------------------------------- NO CAMBIA (los tres lectores)


@pytest.mark.parametrize(
    "texto",
    [
        "gasté 15000 en el kiosco",
        "le compré un regalo a mi vieja por 20 mil",
        "le pagué 20 mil al plomero",
        "le di 10 mil a Juan",
        "le pasé 10 mil a Juan",
        "me pasó 10 mil Juan",
        "Juan me transfirió 10 mil",
        "me pagaron el sueldo 900 mil",
        "me devolvieron 5000 de una compra",
        "le debo un asado a Juan",
        "me debe una explicación",
        "me prestó el auto mi viejo",
        "debo ir al banco mañana",
        "le presté 20 mil a Juan y 10 mil a Carla",
        "me prestó 20 mil Juan y ya le devolví 5 mil",
        "me prestaron 100 dólares",
        "me prestás 20 mil?",
        "le pedí 40 lucas a mi cuñado",
    ],
)
def test_no_cambia_en_los_tres_lectores(texto):
    """Todas las frases de NO CAMBIA siguen dando None en los tres lectores."""
    assert leer_pedido(texto, HOY) is None
    assert leer_accion(texto, HOY) is None
    assert leer_salida(texto) is None


# ---------------------------------------------------------------- punta a punta con fixture bot


def test_punta_a_punta_lucas_y_media_hasta_el_15(db, bot):
    """'le presté 2 lucas y media a Sofi hasta el 15' propone $2.500 a Sofi (sin fecha 15)."""
    env = bot["enviados"]
    _enviar(TEL, "le presté 2 lucas y media a Sofi hasta el 15")
    pendiente = deudas_wpp.buscar_deuda_pendiente(db, bot["usuario"].id)
    assert pendiente is not None
    estado = pendiente.slot_filling_estado
    assert (estado["accion"], estado["monto"], estado["persona"], estado["fecha"]) == (
        "te_deben",
        "2500",
        "Sofi",
        None,
    )
    _enviar(TEL, "Santander")
    assert env[-1] == "Listo, anoté que le prestaste $2.500 a Sofi."

    _enviar(TEL, "le presté 2 lucas y media a Sofi desde Santander hasta el 15")
    assert env[-1] == "¿Anoto que le prestaste $2.500 a Sofi desde Santander?"


def test_nombres_con_de_y_lo_que_no_se_saldo():
    """El nombre no se corta en "de"; lo negado no salda nada; bancos y comercios no son personas."""
    assert leer_accion("Juan de la Cruz me debe 20 mil", HOY).persona == "Juan de la Cruz"
    assert leer_accion("me debe 20 mil Juan de la cena", HOY).persona == "Juan"
    for frase in ("no le devolví nada a Juan", "todavía no me pagó Juan", "Juan nunca me devolvió la plata"):
        assert leer_accion(frase, HOY) is None, frase
    assert leer_accion("Juan ya me pagó todo", HOY).persona == "Juan"
    p = leer_pedido("me prestó 100 mil el Banco Galicia en 12 cuotas", HOY)
    assert (p.accion, p.lugar, p.cuotas) == ("prestamo", "Banco Galicia", 12)
    assert leer_pedido("me devolvió 5000 el local de ropa", HOY) is None


def _resumen(frase):
    p = leer_pedido(frase, HOY)
    return p and (p.accion, int(p.monto), p.persona)


def test_para_y_por_en_el_medio_no_borran_el_monto():
    """"para ..." o "por ..." antes del monto se tapa solo hasta el monto."""
    assert _resumen("le presté a Juan para la nafta 5000") == ("te_deben", 5000, "Juan")
    assert _resumen("le presté para 2 pizzas 5000 a Ana") == ("te_deben", 5000, "Ana")
    assert _resumen("le presté a Ana hasta el 15/1 20 mil") == ("te_deben", 20000, "Ana")
    assert leer_pedido("le presté a Ana hasta el 15/1 20 mil", HOY).fecha is None
    p = leer_pedido("saqué un préstamo para el auto de 100 mil en 12 cuotas en el Galicia", HOY)
    assert (p.accion, int(p.monto), p.cuotas, p.lugar) == ("prestamo", 100000, 12, "Galicia")
    p = leer_pedido("saqué un préstamo para 2 motos de 3 millones en 24 cuotas", HOY)
    assert (int(p.monto), p.cuotas) == (3000000, 24)


def test_cuenta_escrita_con_por_o_desde_el():
    """"por el Galicia" queda aparte para buscar la cuenta; "desde el" no se pega al nombre."""
    p = leer_pedido("le devolví 5000 a Ana por el Galicia", HOY)
    assert (p.persona, p.palabras_cola) == ("Ana", ["por", "el", "Galicia"])
    p = leer_pedido("saqué un préstamo de 500000 por el Galicia en 6 cuotas", HOY)
    assert p.palabras_cola == ["por", "el", "Galicia"]
    es_galicia = lambda t: t == "Galicia"  # noqa: E731
    assert separar_cuenta(["a", "Ana", "desde", "el", "Galicia"], es_galicia) == ("Ana", "Galicia")
    assert separar_cuenta(["por", "la", "nafta"], es_galicia)[1] is None


def test_devolver_no_se_da_vuelta_ni_toma_al_banco_como_persona():
    """Pagarle a quien me había prestado es devolver; un banco no es una persona; nombre limpio."""
    assert _resumen("le dejé 5000 al mozo que me había prestado") == ("devolver", 5000, "mozo")
    assert _resumen("le di a Juan los 5000 que me había prestado") == ("devolver", 5000, "Juan")
    assert _resumen("le dejé a Juan 5000 que me pidió prestados") == ("te_deben", 5000, "Juan")
    assert _resumen("le devolví 5000 a mi amigo del banco") == ("devolver", 5000, "mi amigo del banco")
    for frase in ("le pagué 50 mil al banco de la deuda", "le pagué 5000 de la deuda de la tarjeta",
                  "le devolví 5000 a la financiera"):
        assert leer_pedido(frase, HOY) is None, frase
    assert _resumen("mi jefe me dio 50000 de lo que me debe del sueldo") == ("cobrar", 50000, "mi jefe")
    assert leer_accion("me fió 2 mil y pico el chino", HOY).persona == "chino"


def test_me_habia_prestado_una_cosa_y_monto_con_anio():
    """Si lo prestado es una cosa no se devuelve plata; un año no es el monto si después viene uno claro."""
    for frase in ("le pagué 5000 al mecánico que me había prestado el auto",
                  "le di 5000 a Juan que me había prestado herramientas"):
        assert leer_pedido(frase, HOY) is None, frase
    for cola in ("", " la plata", " guita", " ayer", " el mes pasado", " para el alquiler"):
        frase = f"le di 5000 a Juan que me había prestado{cola}"
        assert _resumen(frase) == ("devolver", 5000, "Juan"), frase
    assert _resumen("le di los 5000 que me había prestado mi hermana") == ("devolver", 5000, "mi hermana")
    p = leer_pedido("saqué un préstamo para un Gol 2015 de 3 millones en 24 cuotas", HOY)
    assert (int(p.monto), p.cuotas) == (3000000, 24)
