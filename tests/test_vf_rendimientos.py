"""
tests/test_vf_rendimientos.py — VF: rendimientos corregidos (decisión D-REN, 09/12/2026).

- Capitalización diaria: el interés de cada día se suma a la plata que rinde al día siguiente
  (las cuentas remuneradas y los fondos acreditan todos los días).
- Tasa de cada día: con tasa automática se usa la que publicó la fuente cada día (historial de
  tasas_entidades), no la de hoy para todo el período.
- Tope de cada cuenta: sobre toda la plata (saldo + interés todavía sin confirmar).
- Sigue siendo un estimado: nada se guarda hasta que la persona lo confirma.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from sqlalchemy import func, select

from app.models.billetera import Billetera
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import Moneda
from app.services import rendimiento_billetera_service
from app.services.rendimiento_billetera_service import calcular_rendimiento_estimado
from app.services.tasas_service import rendimiento_por_saldos, tasas_por_dia
from app.utils.fecha import TZ_ARGENTINA
from tests.test_ve_tasas import _usuario, sdb_fixture

_ = sdb_fixture

HOY = date(2026, 12, 10)
UNO = Decimal("1")
CENTAVO = Decimal("0.01")


def _q(valor: Decimal) -> Decimal:
    return valor.quantize(CENTAVO, rounding=ROUND_HALF_UP)


def _diaria(tna: str) -> Decimal:
    return Decimal(tna) / Decimal("100") / Decimal("365")


def _dias(desde: date, cantidad: int) -> list[date]:
    return [desde + timedelta(days=i) for i in range(cantidad)]


def _fila(db, clave: str, tna: str, fecha: date, tope: str | None = None, hora: int = 10,
          fuente: str = "argentinadatos_cuentas"):
    db.add(TasaEntidad(
        fuente=fuente, clave=clave, tna=Decimal(tna),
        tope=Decimal(tope) if tope is not None else None, fecha_dato=fecha,
        fecha_consulta=datetime.combine(fecha, time(hora, 0), tzinfo=TZ_ARGENTINA),
    ))
    db.commit()


# -----------------------------------------------------------------------------
# Cálculo puro
# -----------------------------------------------------------------------------
def test_vf1_capitalizacion_diaria():
    """VF.1: $1.000.000 al 30% por 30 días da 24.953,66 (con interés simple daba 24.657,53)."""
    saldos = {d: Decimal("1000000") for d in _dias(HOY - timedelta(days=30), 30)}
    r = rendimiento_por_saldos(saldos, Decimal("30"))
    esperado = _q(Decimal("1000000") * ((UNO + _diaria("30")) ** 30 - UNO))
    assert r == esperado
    assert r == Decimal("24953.66")
    assert r > Decimal("24657.53")


def test_vf2_tope_sobre_toda_la_plata():
    """VF.2: el tope corta también el interés ya ganado; sin tope rinde más."""
    saldos = {d: Decimal("1500000") for d in _dias(HOY - timedelta(days=10), 10)}
    r = rendimiento_por_saldos(saldos, Decimal("36.5"), Decimal("1000000"))
    assert r == Decimal("10000.00")
    cerca = {d: Decimal("995000") for d in _dias(HOY - timedelta(days=10), 10)}
    con_tope = rendimiento_por_saldos(cerca, Decimal("36.5"), Decimal("1000000"))
    sin_tope = rendimiento_por_saldos(cerca, Decimal("36.5"))
    assert sin_tope == _q(Decimal("995000") * (Decimal("1.001") ** 10 - UNO))
    assert con_tope < sin_tope
    # 6 días crecen sin tocar el tope; desde el séptimo pasa el millón y rinde 1.000 por día
    assert con_tope == _q(Decimal("995000") * (Decimal("1.001") ** 6 - UNO) + Decimal("4000"))


def test_vf3_tasa_de_cada_dia_y_dias_sin_tasa():
    """VF.3: 10 días al 36,5% y 10 al 18,25%; un día sin tasa no rinde; saldo negativo no rinde."""
    dias = _dias(HOY - timedelta(days=20), 20)
    saldos = {d: Decimal("100000") for d in dias}
    tasas = {d: (Decimal("36.5") if i < 10 else Decimal("18.25")) for i, d in enumerate(dias)}
    r = rendimiento_por_saldos(saldos, tasas)
    assert r == _q(Decimal("100000") * (Decimal("1.001") ** 10 * Decimal("1.0005") ** 10 - UNO))
    sin_un_dia = dict(tasas)
    del sin_un_dia[dias[0]]
    r2 = rendimiento_por_saldos(saldos, sin_un_dia)
    assert r2 == _q(Decimal("100000") * (Decimal("1.001") ** 9 * Decimal("1.0005") ** 10 - UNO))
    negativos = {d: Decimal("-5000") for d in dias}
    assert rendimiento_por_saldos(negativos, Decimal("36.5")) == Decimal("0.00")
    assert rendimiento_por_saldos({}, Decimal("36.5")) == Decimal("0.00")
    assert rendimiento_por_saldos(saldos, Decimal("0")) == Decimal("0.00")


# -----------------------------------------------------------------------------
# Historial de tasas
# -----------------------------------------------------------------------------
def test_vf4_tasas_por_dia(sdb):
    """VF.4: cada día usa el último dato publicado; antes del primero, el primero; sin datos, {}."""
    assert tasas_por_dia(sdb, "BRUBANK", HOY - timedelta(days=5), HOY) == {}
    _fila(sdb, "BRUBANK", "30", HOY - timedelta(days=8))
    _fila(sdb, "BRUBANK", "25", HOY - timedelta(days=4), hora=10)
    _fila(sdb, "BRUBANK", "26", HOY - timedelta(days=4), hora=19, fuente="argentinadatos_fci")
    _fila(sdb, "BRUBANK", "40", HOY + timedelta(days=1))
    _fila(sdb, "OTRA", "99", HOY - timedelta(days=6))
    res = tasas_por_dia(sdb, "BRUBANK", HOY - timedelta(days=10), HOY)
    assert len(res) == 11
    tnas = {d: f.tna for d, f in res.items()}
    assert tnas[HOY - timedelta(days=10)] == Decimal("30")
    assert tnas[HOY - timedelta(days=5)] == Decimal("30")
    assert tnas[HOY - timedelta(days=4)] == Decimal("26")
    assert tnas[HOY] == Decimal("26")
    res2 = tasas_por_dia(sdb, "BRUBANK", HOY - timedelta(days=6), HOY - timedelta(days=5))
    assert [f.tna for f in res2.values()] == [Decimal("30"), Decimal("30")]
    assert tasas_por_dia(sdb, "BRUBANK", HOY, HOY - timedelta(days=1)) == {}


# -----------------------------------------------------------------------------
# Rendimiento estimado de una cuenta
# -----------------------------------------------------------------------------
def _cuenta(db, usuario, dias_atras: int, **extra) -> Billetera:
    creada = datetime.combine(HOY - timedelta(days=dias_atras), time(15, 0), tzinfo=timezone.utc)
    b = Billetera(
        id=uuid4(), usuario_id=usuario.id, nombre="Brubank", moneda=Moneda.ARS,
        saldo_inicial=Decimal("100000"), saldo_actual=Decimal("100000"), entidad_id="brubank",
        fecha_creacion=creada, **extra,
    )
    db.add(b)
    db.commit()
    return b


def test_vf5_automatica_usa_la_tasa_de_cada_dia(sdb, monkeypatch):
    """VF.5: 10 días al 36,5% y 10 al 18,25% (la de hoy sola daba otro número)."""
    monkeypatch.setattr(rendimiento_billetera_service, "hoy_argentina", lambda: HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u, 20)
    _fila(sdb, "BRUBANK", "36.5", HOY - timedelta(days=25))
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=10))
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=2))
    r = calcular_rendimiento_estimado(sdb, u.id, b.id)
    assert r.origen_tasa == "automatica" and r.tna == Decimal("18.25")
    assert r.dias_transcurridos == 20
    esperado = _q(Decimal("100000") * (Decimal("1.001") ** 10 * Decimal("1.0005") ** 10 - UNO))
    assert r.rendimiento_estimado == esperado
    solo_hoy = _q(Decimal("100000") * (Decimal("1.0005") ** 20 - UNO))
    assert r.rendimiento_estimado != solo_hoy
    # Sigue siendo un estimado: no se guarda nada ni cambia el saldo
    assert sdb.execute(select(func.count(RendimientoBilletera.id))).scalar_one() == 0
    sdb.refresh(b)
    assert b.saldo_actual == Decimal("100000")


def test_vf6_tope_de_cada_dia(sdb, monkeypatch):
    """VF.6: el tope publicado cada día; el tope propio de la cuenta manda sobre el de la fila."""
    monkeypatch.setattr(rendimiento_billetera_service, "hoy_argentina", lambda: HOY)
    u = _usuario(sdb)
    _fila(sdb, "BRUBANK", "36.5", HOY - timedelta(days=25), tope="50000")
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=10))
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=2))
    b = _cuenta(sdb, u, 20)
    r = calcular_rendimiento_estimado(sdb, u.id, b.id)
    primeros = Decimal("50000") * Decimal("0.001") * 10
    esperado = _q((Decimal("100000") + primeros) * Decimal("1.0005") ** 10 - Decimal("100000"))
    assert r.rendimiento_estimado == esperado
    propio = _cuenta(sdb, u, 20, tope_tasa=Decimal("60000"))
    r2 = calcular_rendimiento_estimado(sdb, u.id, propio.id)
    assert r2.tope == Decimal("60000")
    assert r2.rendimiento_estimado == Decimal("900.00")


def test_vf7_manual_capitaliza_con_su_tasa(sdb, monkeypatch):
    """VF.7: la tasa manual vale todos los días y también capitaliza; sin tasa no hay estimado."""
    monkeypatch.setattr(rendimiento_billetera_service, "hoy_argentina", lambda: HOY)
    u = _usuario(sdb)
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=25))
    b = _cuenta(sdb, u, 20, tna=Decimal("36.5"), fecha_tna=HOY - timedelta(days=20))
    r = calcular_rendimiento_estimado(sdb, u.id, b.id)
    assert r.origen_tasa == "manual"
    assert r.rendimiento_estimado == _q(Decimal("100000") * (Decimal("1.001") ** 20 - UNO))
    vieja = _cuenta(sdb, u, 20)
    sdb.execute(TasaEntidad.__table__.delete())
    sdb.commit()
    _fila(sdb, "BRUBANK", "18.25", HOY - timedelta(days=8))
    r2 = calcular_rendimiento_estimado(sdb, u.id, vieja.id)
    assert r2.tasa_vieja is True and r2.rendimiento_estimado is None
