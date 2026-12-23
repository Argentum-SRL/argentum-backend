"""
7.14 D0 — Propiedades del motor con miles de casos al azar (siempre los mismos: semilla fija).

- Las partes suman exactamente el total, ninguna es negativa y ninguna está a un centavo o más
  de la parte exacta.
- Los saldos suman cero; con los pases, todos quedan en cero; nunca hay más de n − 1 pases.
- La cantidad de pases es la mínima posible: se compara con un oráculo que prueba todas las
  formas de partir el grupo en subgrupos que se compensan (n menos la mayor cantidad).
- El mismo caso da siempre el mismo resultado.
"""
from __future__ import annotations

from decimal import Decimal as D
from fractions import Fraction
import random

from app.core.division import FormaExtra, ModoReparto
from app.services.division.calculo import Consumo, Extra, Persona, repartir
from app.services.division.pases import GastoHecho, pases_minimos, saldos

SEMILLA = 20261222


def _monto(azar: random.Random, tope: int = 5_000_000) -> D:
    return D(azar.randint(1, tope)) / 100


def _personas(azar: random.Random, cantidad: int) -> list[Persona]:
    pesos = [D("1"), D("1"), D("1"), D("2"), D("0.5"), D("1.25")]
    return [
        Persona(i, azar.choice(pesos), no_paga=i > 0 and azar.random() < 0.1)
        for i in range(cantidad)
    ]


def _caso(azar: random.Random) -> dict:
    """Un gasto cualquiera, de cualquier modo, que se puede dividir."""
    cantidad = azar.randint(1, 9)
    personas = _personas(azar, cantidad)
    base = _monto(azar)
    extras = [
        Extra(_monto(azar, 200_000), azar.choice(list(FormaExtra)))
        for _ in range(azar.randint(0, 3))
    ]
    modo = azar.choice(list(ModoReparto))
    valores, consumos = {}, []
    if modo == ModoReparto.IGUALES:
        valores = {
            i: _monto(azar, max(1, int(base * 100) // (2 * cantidad)))
            for i in range(cantidad) if azar.random() < 0.3
        }
    elif modo == ModoReparto.PARTES:
        valores = {i: D(azar.randint(0, 5)) for i in range(1, cantidad)}
    elif modo == ModoReparto.PORCENTAJE:
        cortes = sorted(azar.randint(0, 10_000) for _ in range(cantidad - 1))
        limites = [0, *cortes, 10_000]
        valores = {i: D(b - a) / 100 for i, (a, b) in enumerate(zip(limites, limites[1:]))}
    elif modo == ModoReparto.MONTOS:
        tope = int(base * 100) // cantidad
        valores = {i: D(azar.randint(0, tope)) / 100 for i in range(1, cantidad)}
    else:
        consumos = [
            Consumo(_monto(azar), {
                i: azar.choice([D(1), D(2)])
                for i in azar.sample(range(cantidad), azar.randint(0, cantidad))
            })
            for _ in range(azar.randint(1, 6))
        ]
    return dict(
        total=base + sum((e.monto for e in extras), D(0)), personas=personas, modo=modo,
        valores=valores, consumos=consumos, extras=extras, turno=azar.randint(0, 20),
    )


def test_pr1_las_partes_suman_el_total():
    """PR1: 4.000 gastos de todos los modos: suman el total, sin negativos, siempre igual."""
    azar = random.Random(SEMILLA)
    modos = set()
    for _ in range(4000):
        caso = _caso(azar)
        reparto = repartir(**caso)
        partes = reparto.partes
        assert sum(partes.values()) == caso["total"], caso
        assert min(partes.values()) >= 0, caso
        assert all(partes[p.clave] == 0 for p in caso["personas"] if p.no_paga), caso
        assert repartir(**caso) == reparto
        modos.add(caso["modo"])
    assert modos == set(ModoReparto)


def test_pr2_nadie_a_un_centavo_de_su_parte_exacta():
    """PR2: en partes iguales por peso, la diferencia con la cuenta exacta es menor a 1 centavo."""
    azar = random.Random(SEMILLA + 1)
    for _ in range(2000):
        personas = [Persona(i, D(azar.randint(1, 400)) / 100) for i in range(azar.randint(1, 12))]
        total = _monto(azar)
        suma = sum(Fraction(p.peso) for p in personas)
        partes = repartir(total, personas, turno=azar.randint(0, 9)).partes
        for p in personas:
            exacta = Fraction(total) * Fraction(p.peso) / suma
            assert abs(Fraction(partes[p.clave]) - exacta) < Fraction(1, 100)


def test_pr3_formas_distintas_de_decir_lo_mismo():
    """PR3: iguales = un consumo de todos = partes 1 a 1 = montos vacíos."""
    azar = random.Random(SEMILLA + 2)
    for _ in range(500):
        personas = [Persona(i) for i in range(azar.randint(1, 10))]
        total, turno = _monto(azar), azar.randint(0, 9)
        iguales = repartir(total, personas, turno=turno).partes
        assert iguales == repartir(
            total, personas, ModoReparto.ITEMS, consumos=[Consumo(D("7"))], turno=turno
        ).partes
        assert iguales == repartir(
            total, personas, ModoReparto.PARTES, {p.clave: D(3) for p in personas}, turno=turno
        ).partes
        assert iguales == repartir(total, personas, ModoReparto.MONTOS, turno=turno).partes


def _mas_subgrupos(montos: tuple[int, ...]) -> int:
    """
    Oráculo: la mayor cantidad de subgrupos que suman cero, probando todos los subgrupos que
    contienen al primero que queda. Otra forma de calcularlo que la del motor.
    """
    if not montos:
        return 0
    resto = montos[1:]
    mejor = 0
    for mascara in range(1 << len(resto)):
        adentro = [m for i, m in enumerate(resto) if mascara >> i & 1]
        if montos[0] + sum(adentro) == 0:
            afuera = tuple(m for i, m in enumerate(resto) if not mascara >> i & 1)
            mejor = max(mejor, 1 + _mas_subgrupos(afuera))
    return mejor


def _saldar(netos: dict, pases) -> dict:
    quedan = dict(netos)
    for p in pases:
        assert p.monto > 0 and p.de != p.a
        quedan[p.de] += p.monto
        quedan[p.a] -= p.monto
    return quedan


def test_pr4_menor_cantidad_de_pases():
    """PR4: 1.500 grupos de 2 a 8 personas con saldos chicos (muchos se compensan): el mínimo."""
    azar = random.Random(SEMILLA + 3)
    con_ahorro = 0
    for _ in range(1500):
        cantidad = azar.randint(2, 8)
        montos = [azar.randint(-6, 6) for _ in range(cantidad - 1)]
        montos.append(-sum(montos))
        netos = {i: D(m) for i, m in enumerate(montos)}
        distintos = tuple(m for m in montos if m)
        pases = pases_minimos(netos)
        assert len(pases) == len(distintos) - _mas_subgrupos(distintos), montos
        assert not any(_saldar(netos, pases).values())
        con_ahorro += len(distintos) - 1 > len(pases)
    assert con_ahorro > 300


def test_pr5_grupos_con_muchos_gastos():
    """PR5: 300 grupos de 2 a 20 personas con hasta 30 gastos: saldos en cero y tope de pases."""
    azar = random.Random(SEMILLA + 4)
    for _ in range(300):
        cantidad = azar.randint(2, 20)
        gastos = []
        for turno in range(azar.randint(1, 30)):
            quienes = azar.sample(range(cantidad), azar.randint(1, cantidad))
            total = _monto(azar)
            primero = (total * azar.randint(0, 100) / 100).quantize(D("0.01"))
            pagos = {azar.randrange(cantidad): D(0)}
            otro = azar.randrange(cantidad)
            pagos[next(iter(pagos))] += primero
            pagos[otro] = pagos.get(otro, D(0)) + total - primero
            partes = repartir(total, [Persona(q) for q in quienes], turno=turno).partes
            gastos.append(GastoHecho(pagos, partes))
        netos = saldos(range(cantidad), gastos)
        assert sum(netos.values()) == 0
        pases = pases_minimos(netos)
        assert len(pases) <= max(sum(1 for v in netos.values() if v) - 1, 0)
        assert not any(_saldar(netos, pases).values())
        assert pases_minimos(netos) == pases
