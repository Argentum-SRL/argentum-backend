"""Pruebas del paso S3: el mes arranca cuando cobrás (fechas, revisión y enganches)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
import uuid

from dateutil.relativedelta import relativedelta
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.categoria import Categoria, TipoCategoria
from app.models.factura import Factura
from app.models.inicio_mes import InicioMes
from app.models.subcategoria import Subcategoria
from app.models.transaccion import MetodoPago, TipoTransaccion, Transaccion
from app.models.usuario import CicloAjusteDireccion, CicloTipo, Moneda
from app.schemas.cobros import CobroDichoIn, CobroPatchRequest, CobrosFormaRequest
from app.schemas.transaccion import TransaccionCreate
from app.services import (
    cobros_persona_service,
    contexto_financiero_service,
    dashboard_service,
    dias_habiles_service,
    fin_de_mes_service,
    mes_persona_service,
    transaccion_service,
)
from app.services.dashboard_service import (
    MIN_DIAS_MES,
    calcular_inicio_ciclo_para_mes_ancla,
    get_ciclo_fechas,
)
from tests.personas_cobro import FERIADOS, P
from tests.personas_cobro3 import P3
from tests.reloj import fijar_hoy
from tests.test_cobros_esperados import Persona
from tests.test_v7_personas_cuentas import _compat, _cuenta, db  # noqa: F401

MILLON = D("1000000")

# Seis meses anteriores de cobros reales con distancias [-4, 0, +2, +5, -1, +3] al 5.
COBROS_MARGEN = (
    date(2026, 5, 1),
    date(2026, 6, 5),
    date(2026, 7, 7),
    date(2026, 8, 10),
    date(2026, 9, 4),
    date(2026, 10, 8),
)


@pytest.fixture(autouse=True)
def feriados_fijos(_compat):  # noqa: F811
    """Carga los feriados fijos de prueba y restaura la caché al terminar."""
    prev = {a: list(fs) for a, fs in dias_habiles_service._feriados_cache.items()}
    dias_habiles_service._feriados_cache.clear()
    for anio in range(2024, 2030):
        dias_habiles_service._feriados_cache[anio] = [f for f in FERIADOS if f.year == anio]
    try:
        yield
    finally:
        dias_habiles_service._feriados_cache.clear()
        dias_habiles_service._feriados_cache.update(prev)


def _cat_sub(
    db, cat_nombre: str, sub_nombre: str | None = None, tipo: TipoCategoria = TipoCategoria.INGRESO  # noqa: F811
):
    cat = db.query(Categoria).filter(Categoria.nombre == cat_nombre, Categoria.tipo == tipo).one()
    if sub_nombre is None:
        return cat.id, None
    sub = (
        db.query(Subcategoria)
        .filter(Subcategoria.categoria_id == cat.id, Subcategoria.nombre == sub_nombre)
        .one()
    )
    return cat.id, sub.id


def _crear_ingreso(
    db, p: Persona, fecha: date, monto: D, sub: str = "Sueldo", cat: str = "Trabajo", cuenta=None
) -> Transaccion:  # noqa: F811
    cta = cuenta or p.cuenta
    cat_id, sub_id = _cat_sub(db, cat, sub)
    return transaccion_service.crear_transaccion(
        db,
        p.u.id,
        TransaccionCreate(
            tipo=TipoTransaccion.INGRESO,
            monto=monto,
            moneda=cta.moneda,
            fecha=fecha,
            descripcion=sub or cat,
            categoria_id=cat_id,
            subcategoria_id=sub_id,
            billetera_id=cta.id,
            metodo_pago=MetodoPago.TRANSFERENCIA,
        ),
    )


def _inicios(db, usuario_id) -> list[tuple[date, str]]:  # noqa: F811
    filas = db.execute(
        select(InicioMes).where(InicioMes.usuario_id == usuario_id).order_by(InicioMes.fecha.asc())
    ).scalars().all()
    return [(f.fecha, f.origen) for f in filas]


def _activar(db, p: Persona, cobros: list[CobroDichoIn], hoy: date):  # noqa: F811
    return cobros_persona_service.guardar_forma(
        db, p.u, CobrosFormaRequest(cobros=cobros, mes="cuando_cobro"), hoy=hoy
    )


def _persona_margen(db, monkeypatch, con_dic: bool = True) -> tuple[Persona, Transaccion | None]:  # noqa: F811
    """Persona día 5 con margen -4 a +5, activada el 10/11 con cobro el 7/11 y opcional 4/12."""
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    p.cobra(*[(f, MILLON) for f in COBROS_MARGEN], (date(2026, 11, 7), MILLON))
    _activar(db, p, [CobroDichoIn(forma="mes", regla="5", arranca_mes=True)], date(2026, 11, 10))
    tx_dic = None
    if con_dic:
        fijar_hoy(monkeypatch, date(2026, 12, 4))
        tx_dic = _crear_ingreso(db, p, date(2026, 12, 4), MILLON)
        db.expire(p.u, ["inicios_mes"])
    return p, tx_dic


def _get_ciclo_fechas_vieja(usuario, hoy: date) -> tuple[date, date]:
    """Copia exacta de get_ciclo_fechas previa a S3 para comparar día por día en modo fijo."""
    if not usuario.ciclo_tipo or not usuario.ciclo_valor:
        inicio = hoy.replace(day=1)
        fin = (inicio + relativedelta(months=1)) - timedelta(days=1)
        return inicio, fin

    candidatos = [
        hoy + relativedelta(months=1),
        hoy,
        hoy - relativedelta(months=1),
        hoy - relativedelta(months=2),
    ]
    for i in range(len(candidatos) - 1):
        m_curr = candidatos[i + 1]
        m_next = candidatos[i]
        ini_curr = calcular_inicio_ciclo_para_mes_ancla(usuario, m_curr.year, m_curr.month)
        ini_next = calcular_inicio_ciclo_para_mes_ancla(usuario, m_next.year, m_next.month)
        if ini_curr <= hoy < ini_next:
            return ini_curr, ini_next - timedelta(days=1)

    m_top = candidatos[0]
    m_top_next = m_top + relativedelta(months=1)
    ini_top = calcular_inicio_ciclo_para_mes_ancla(usuario, m_top.year, m_top.month)
    ini_top_next = calcular_inicio_ciclo_para_mes_ancla(
        usuario, m_top_next.year, m_top_next.month
    )
    if hoy >= ini_top:
        return ini_top, ini_top_next - timedelta(days=1)

    m_bot = candidatos[-1]
    m_bot_next = candidatos[-2]
    ini_bot = calcular_inicio_ciclo_para_mes_ancla(usuario, m_bot.year, m_bot.month)
    ini_bot_next = calcular_inicio_ciclo_para_mes_ancla(
        usuario, m_bot_next.year, m_bot_next.month
    )
    return ini_bot, ini_bot_next - timedelta(days=1)


# ------------------------------------------------------------------------------
# Valores esperados centrales de sueldos_s3.md
# ------------------------------------------------------------------------------


def test_margen_espera_vencimiento_y_correccion_tardia(db, monkeypatch):  # noqa: F811
    """Día 5, margen -4 a +5, cobros 7/11 y 4/12: espera hasta 17/1, 5/1 el 18/1 y 8/1 el 20/1."""
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
    ]

    fijar_hoy(monkeypatch, date(2027, 1, 4))
    assert get_ciclo_fechas(p.u, date(2027, 1, 4)) == (date(2026, 12, 4), date(2027, 1, 4))

    fijar_hoy(monkeypatch, date(2027, 1, 6))
    assert get_ciclo_fechas(p.u, date(2027, 1, 6)) == (date(2026, 12, 4), date(2027, 1, 6))
    # Mutación 1: usa hoy_argentina() real y no el parámetro hoy al esperar
    assert get_ciclo_fechas(p.u, date(2026, 12, 15)) == (date(2026, 12, 4), date(2027, 1, 6))

    fijar_hoy(monkeypatch, date(2027, 1, 7))
    assert get_ciclo_fechas(p.u, date(2027, 1, 7)) == (date(2026, 12, 4), date(2027, 1, 7))

    fijar_hoy(monkeypatch, date(2027, 1, 17))
    mes_persona_service.revisar(db, p.u, hoy=date(2027, 1, 17))
    assert get_ciclo_fechas(p.u, date(2027, 1, 17)) == (date(2026, 12, 4), date(2027, 1, 17))
    assert len(_inicios(db, p.u.id)) == 2

    fijar_hoy(monkeypatch, date(2027, 1, 18))
    mes_persona_service.revisar(db, p.u, hoy=date(2027, 1, 18))
    assert _inicios(db, p.u.id)[-1] == (date(2027, 1, 5), "siempre")
    assert get_ciclo_fechas(p.u, date(2027, 1, 18)) == (date(2027, 1, 5), date(2027, 2, 4))

    fijar_hoy(monkeypatch, date(2027, 1, 20))
    _crear_ingreso(db, p, date(2027, 1, 8), MILLON)
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
        (date(2027, 1, 8), "cobro"),
    ]
    assert get_ciclo_fechas(p.u, date(2027, 1, 20)) == (date(2027, 1, 8), date(2027, 2, 4))
    assert get_ciclo_fechas(p.u, date(2026, 12, 20)) == (date(2026, 12, 4), date(2027, 1, 7))
    assert get_ciclo_fechas(p.u, date(2026, 11, 15)) == (date(2026, 11, 7), date(2026, 12, 3))


def test_activacion_recorta_o_une_mes_anterior_y_dashboard_muestra_ingreso(db, monkeypatch):  # noqa: F811
    """Activa el 10/12 con cobro 4/12 o 7/12; el 4/12 Inicio muestra el ingreso en el mes nuevo."""
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    p1 = Persona(db, ciclo=("dia_fijo", "5"))
    p1.cobra(*[(f, MILLON) for f in COBROS_MARGEN], (date(2026, 12, 4), MILLON))
    _activar(db, p1, [CobroDichoIn(forma="mes", regla="5", arranca_mes=True)], date(2026, 12, 10))
    assert _inicios(db, p1.u.id) == [(date(2026, 12, 4), "cobro")]
    assert get_ciclo_fechas(p1.u, date(2026, 11, 20)) == (date(2026, 11, 5), date(2026, 12, 3))

    fijar_hoy(monkeypatch, date(2026, 12, 4))
    res_inicio = dashboard_service.get_dashboard_resumen(db, p1.u, hoy=date(2026, 12, 4))
    assert res_inicio["balance"]["ars"]["ingresos"] == 1000000.0

    fijar_hoy(monkeypatch, date(2026, 12, 10))
    p2 = Persona(db, ciclo=("dia_fijo", "5"))
    p2.cobra(*[(f, MILLON) for f in COBROS_MARGEN], (date(2026, 12, 7), MILLON))
    _activar(db, p2, [CobroDichoIn(forma="mes", regla="5", arranca_mes=True)], date(2026, 12, 10))
    assert _inicios(db, p2.u.id) == [(date(2026, 12, 7), "cobro")]
    assert get_ciclo_fechas(p2.u, date(2026, 12, 6)) == (date(2026, 11, 5), date(2026, 12, 6))
    assert get_ciclo_fechas(p2.u, date(2026, 11, 20)) == (date(2026, 11, 5), date(2026, 12, 6))


def test_dos_trabajos_arranca_el_del_12_y_un_comienzo_por_mes(db, monkeypatch):  # noqa: F811
    """Dos trabajos (300k el 5 y 400k el 12): el 5 no arranca nada; el 12 sí en 12 meses."""
    fijar_hoy(monkeypatch, date(2026, 1, 15))
    p = Persona(db, ciclo=("dia_fijo", "12"))
    p.cobra(
        (date(2025, 11, 5), D("300000")), (date(2025, 11, 12), D("400000")),
        (date(2025, 12, 5), D("300000")), (date(2025, 12, 12), D("400000")),
        (date(2026, 1, 5), D("300000")), (date(2026, 1, 12), D("400000")),
    )
    _activar(
        db,
        p,
        [
            CobroDichoIn(nombre="A", forma="mes", regla="5"),
            CobroDichoIn(nombre="B", forma="mes", regla="12", arranca_mes=True),
        ],
        date(2026, 1, 15),
    )
    assert _inicios(db, p.u.id) == [(date(2026, 1, 12), "cobro")]

    for mes in range(2, 13):
        f5 = date(2026, mes, 5)
        fijar_hoy(monkeypatch, f5)
        _crear_ingreso(db, p, f5, D("300000"))
        assert all(f != f5 for f, _ in _inicios(db, p.u.id))

        f12 = date(2026, mes, 12)
        fijar_hoy(monkeypatch, f12)
        _crear_ingreso(db, p, f12, D("400000"))
        assert _inicios(db, p.u.id)[-1] == (f12, "cobro")

    assert len(_inicios(db, p.u.id)) == 12


def test_borrar_volver_a_cargar_idempotencia_y_filas_viejas_intactas(db, monkeypatch):  # noqa: F811
    """Borrar 4/12 el 20/12 pasa a 5/12 'siempre'; recargar restaura; filas viejas no cambian."""
    p, tx_dic = _persona_margen(db, monkeypatch, con_dic=True)
    assert tx_dic is not None

    fijar_hoy(monkeypatch, date(2026, 12, 20))
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_dic.id)
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 5), "siempre"),
    ]
    assert mes_persona_service.revisar(db, p.u, hoy=date(2026, 12, 20)) is False

    _crear_ingreso(db, p, date(2026, 12, 4), MILLON)
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
    ]
    assert mes_persona_service.revisar(db, p.u, hoy=date(2026, 12, 20)) is False

    # Mutación 2: 4 filas -> borrar el movimiento de la 1.ª nunca la cambia
    fijar_hoy(monkeypatch, date(2027, 1, 5))
    _crear_ingreso(db, p, date(2027, 1, 5), MILLON)
    fijar_hoy(monkeypatch, date(2027, 2, 5))
    _crear_ingreso(db, p, date(2027, 2, 5), MILLON)
    filas = db.execute(
        select(InicioMes).where(InicioMes.usuario_id == p.u.id).order_by(InicioMes.fecha.asc())
    ).scalars().all()
    assert len(filas) == 4
    tx_vieja_id = filas[0].transaccion_id
    assert tx_vieja_id is not None
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_vieja_id)
    db.expire(p.u, ["inicios_mes"])
    assert _inicios(db, p.u.id)[0] == (date(2026, 11, 7), "cobro")


def test_umbral_mitad_exacta_menos_un_peso_y_mitades_o_transferencias(db, monkeypatch):  # noqa: F811
    """$499.999 no arranca; $500.000 sí; dos mitades el 5 y 7 arrancan el 5; 30%+70% mismo día."""
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)
    fijar_hoy(monkeypatch, date(2027, 1, 5))
    tx_chico = _crear_ingreso(db, p, date(2027, 1, 5), D("499999"))
    assert len(_inicios(db, p.u.id)) == 2
    transaccion_service.eliminar_transaccion(db, p.u.id, tx_chico.id)

    _crear_ingreso(db, p, date(2027, 1, 5), D("500000"))
    assert _inicios(db, p.u.id)[-1] == (date(2027, 1, 5), "cobro")
    fijar_hoy(monkeypatch, date(2027, 1, 7))
    _crear_ingreso(db, p, date(2027, 1, 7), D("500000"))
    assert _inicios(db, p.u.id)[-1] == (date(2027, 1, 5), "cobro")

    # Dos transferencias el mismo día: 30% y 70% -> arranca con transaccion_id de la mayor
    fijar_hoy(monkeypatch, date(2027, 2, 5))
    _crear_ingreso(db, p, date(2027, 2, 5), D("300000"))
    tx_70 = _crear_ingreso(db, p, date(2027, 2, 5), D("700000"))
    ultima = db.execute(
        select(InicioMes).where(InicioMes.usuario_id == p.u.id).order_by(InicioMes.fecha.desc())
    ).scalars().first()
    assert ultima is not None
    assert (ultima.fecha, ultima.origen, ultima.transaccion_id) == (
        date(2027, 2, 5), "cobro", tx_70.id
    )


def test_ingresos_que_no_arrancan_y_fallo_de_revisar_no_frena_alta(db, monkeypatch):  # noqa: F811
    """$8M el 20, aguinaldo 18/12, otra categoría el 5 no arrancan; error en revisar no frena."""
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)

    fijar_hoy(monkeypatch, date(2026, 12, 18))
    _crear_ingreso(db, p, date(2026, 12, 18), D("500000"), sub="Aguinaldo")
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    _crear_ingreso(db, p, date(2026, 12, 20), D("8000000"), sub="Sueldo")
    fijar_hoy(monkeypatch, date(2027, 1, 5))
    _crear_ingreso(db, p, date(2027, 1, 5), MILLON, cat="Otros", sub="Regalos")
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
    ]

    # Si revisar falla en before_commit, el ingreso igual queda guardado
    def _fallar(*args, **kwargs):
        raise RuntimeError("fallo simulado")

    monkeypatch.setattr(mes_persona_service, "revisar", _fallar)
    tx = _crear_ingreso(db, p, date(2027, 1, 5), MILLON)
    assert db.get(Transaccion, tx.id) is not None


def test_modo_fijo_identico_1100_dias_y_flag_apagado(db, monkeypatch):  # noqa: F811
    """1.100 días seguidos idéntico a la función vieja; MES_SIGUE_COBRO=False conserva filas."""
    fijar_hoy(monkeypatch, date(2026, 6, 15))
    combos: list[tuple[CicloTipo, str, CicloAjusteDireccion | None]] = []
    for dia in ("1", "5", "28", "29", "30", "31"):
        for ajuste in (None, CicloAjusteDireccion.ANTERIOR, CicloAjusteDireccion.POSTERIOR):
            combos.append((CicloTipo.DIA_FIJO, dia, ajuste))
    for regla in ("ultimo_dia_habil", "primer_dia_habil", "dia_habil_4", "ultimo_viernes"):
        for ajuste in (None, CicloAjusteDireccion.ANTERIOR, CicloAjusteDireccion.POSTERIOR):
            combos.append((CicloTipo.REGLA, regla, ajuste))

    inicio = date(2025, 1, 1)
    for tipo, valor, ajuste in combos:
        u_fake = SimpleNamespace(
            ciclo_tipo=tipo,
            ciclo_valor=valor,
            ciclo_ajuste_direccion=ajuste,
            mes_modo="fijo",
            inicios_mes=[],
        )
        for offset in range(1100):
            d = inicio + timedelta(days=offset)
            assert get_ciclo_fechas(u_fake, d) == _get_ciclo_fechas_vieja(u_fake, d)

    # MES_SIGUE_COBRO=False vuelve todo a fijo sin borrar ninguna fila
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)
    fijar_hoy(monkeypatch, date(2027, 1, 6))
    monkeypatch.setattr(settings, "MES_SIGUE_COBRO", False)
    assert get_ciclo_fechas(p.u, date(2027, 1, 6)) == (date(2027, 1, 5), date(2027, 2, 4))
    assert len(_inicios(db, p.u.id)) == 2


def test_modo_cobro_36_meses_y_personas_sin_huecos_ni_meses_cortos(monkeypatch):
    """36 meses y las personas sintéticas: sin huecos, sin solapes, ningún mes < 16 días."""
    fijar_hoy(monkeypatch, date(2028, 12, 15))
    filas_36 = [
        SimpleNamespace(fecha=date(2026 + (m // 12), (m % 12) + 1, 3 + (m % 7)))
        for m in range(36)
    ]
    u_36 = SimpleNamespace(
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="5",
        ciclo_ajuste_direccion=None,
        mes_modo="cobro",
        inicios_mes=filas_36,
    )
    cursor = date(2025, 11, 1)
    hasta = date(2029, 3, 1)
    while cursor <= hasta:
        ini, fin = get_ciclo_fechas(u_36, cursor)
        assert ini <= cursor <= fin
        assert (fin - ini).days + 1 >= MIN_DIAS_MES
        cursor = fin + timedelta(days=1)

    todas = {**P(), **P3()[1]}
    assert len(todas) >= 38
    for tipo_c, valor_c, lista in todas.values():
        fechas_unicas: list[date] = []
        for f, _m, _s in lista:
            if not fechas_unicas or (f - fechas_unicas[-1]).days >= MIN_DIAS_MES:
                fechas_unicas.append(f)
        u_p = SimpleNamespace(
            ciclo_tipo=CicloTipo(tipo_c),
            ciclo_valor=valor_c,
            ciclo_ajuste_direccion=None,
            mes_modo="cobro",
            inicios_mes=[SimpleNamespace(fecha=f) for f in fechas_unicas],
        )
        fijar_hoy(monkeypatch, date(2026, 12, 15))
        dia = date(2025, 10, 1)
        while dia <= date(2027, 2, 1):
            ini, fin = get_ciclo_fechas(u_p, dia)
            assert ini <= dia <= fin
            assert (fin - ini).days + 1 >= MIN_DIAS_MES
            dia = fin + timedelta(days=1)


def test_volver_a_fijo_reactivar_cambiar_arranca_y_terminado(db, monkeypatch):  # noqa: F811
    """Volver a fijo y reactivar, cambiar cobro que arranca sin mover cerrado, y terminado."""
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)
    resp = cobros_persona_service.obtener_cobros(db, p.u, hoy=date(2026, 12, 10))
    cid = resp.cobros[0].id

    # Volver a fijo: filas quedan intactas y en enero no espera
    fijar_hoy(monkeypatch, date(2026, 12, 10))
    cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(arranca_mes=False), hoy=date(2026, 12, 10)
    )
    assert p.u.mes_modo == "fijo"
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
    ]
    fijar_hoy(monkeypatch, date(2027, 1, 6))
    assert get_ciclo_fechas(p.u, date(2027, 1, 6)) == (date(2027, 1, 5), date(2027, 2, 4))

    # Reactiva en marzo con cobro el 6/3: enero y febrero quedan 'siempre' el 5
    fijar_hoy(monkeypatch, date(2027, 3, 10))
    p.cobra((date(2027, 1, 8), MILLON), (date(2027, 2, 6), MILLON), (date(2027, 3, 6), MILLON))
    cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(arranca_mes=True), hoy=date(2027, 3, 10)
    )
    assert _inicios(db, p.u.id) == [
        (date(2026, 11, 7), "cobro"),
        (date(2026, 12, 4), "cobro"),
        (date(2027, 1, 5), "siempre"),
        (date(2027, 2, 5), "siempre"),
        (date(2027, 3, 6), "cobro"),
    ]

    # Terminado: rige el día de siempre sin esperar
    fijar_hoy(monkeypatch, date(2027, 4, 5))
    cobros_persona_service.editar_cobro(
        db, p.u, cid, CobroPatchRequest(estado="terminado"), hoy=date(2027, 4, 5)
    )
    assert _inicios(db, p.u.id)[-1] == (date(2027, 4, 5), "siempre")
    assert get_ciclo_fechas(p.u, date(2027, 4, 5)) == (date(2027, 4, 5), date(2027, 5, 4))


def test_cambiar_arranca_no_mueve_cerrado_dolares_y_quincena(db, monkeypatch):  # noqa: F811
    """Cambiar de cobro no mueve el cerrado; cobro en USD arranca; quincena da un mes por vez."""
    fijar_hoy(monkeypatch, date(2026, 11, 15))
    p = Persona(db, ciclo=("dia_fijo", "5"))
    p.cobra(
        (date(2026, 9, 5), D("400000")),
        (date(2026, 10, 5), D("400000")),
        (date(2026, 11, 5), D("400000")),
    )
    p.cobra(
        (date(2026, 9, 12), D("600000")),
        (date(2026, 10, 12), D("600000")),
        (date(2026, 11, 12), D("600000")),
        sub="Bonos y extras",
    )
    r = _activar(
        db,
        p,
        [
            CobroDichoIn(nombre="A", forma="mes", regla="5", arranca_mes=True),
            CobroDichoIn(nombre="B", forma="mes", regla="12"),
        ],
        date(2026, 11, 15),
    )
    fijar_hoy(monkeypatch, date(2026, 12, 15))
    _crear_ingreso(db, p, date(2026, 12, 5), D("400000"))
    _crear_ingreso(db, p, date(2026, 12, 12), D("600000"), sub="Bonos y extras")
    assert _inicios(db, p.u.id) == [(date(2026, 11, 5), "cobro"), (date(2026, 12, 5), "cobro")]

    cobro_b = next(c for c in r.cobros if c.nombre == "B")
    cobros_persona_service.editar_cobro(
        db, p.u, cobro_b.id, CobroPatchRequest(arranca_mes=True), hoy=date(2026, 12, 15)
    )
    assert _inicios(db, p.u.id) == [(date(2026, 11, 5), "cobro"), (date(2026, 12, 12), "cobro")]

    # Cobro en dólares arranca el mes
    fijar_hoy(monkeypatch, date(2026, 11, 10))
    p_usd = Persona(db, ciclo=("dia_fijo", "5"))
    cta_usd = _cuenta(db, p_usd.u, "Banco USD", Moneda.USD, D("0"))
    for f in (date(2026, 9, 5), date(2026, 10, 5), date(2026, 11, 4)):
        _crear_ingreso(db, p_usd, f, D("1500"), cuenta=cta_usd)
    _activar(
        db, p_usd, [CobroDichoIn(forma="mes", regla="5", moneda="USD", arranca_mes=True)],
        date(2026, 11, 10),
    )
    assert _inicios(db, p_usd.u.id) == [(date(2026, 11, 4), "cobro")]
    fijar_hoy(monkeypatch, date(2026, 12, 3))
    _crear_ingreso(db, p_usd, date(2026, 12, 3), D("1500"), cuenta=cta_usd)
    assert _inicios(db, p_usd.u.id) == [(date(2026, 11, 4), "cobro"), (date(2026, 12, 3), "cobro")]

    # Quincena 5 y 20: un mes por vez
    fijar_hoy(monkeypatch, date(2026, 11, 25))
    p_q = Persona(db, ciclo=("dia_fijo", "5"))
    p_q.cobra(
        (date(2026, 10, 5), D("500000")), (date(2026, 10, 20), D("500000")),
        (date(2026, 11, 5), D("500000")), (date(2026, 11, 20), D("500000")),
    )
    _activar(
        db, p_q, [CobroDichoIn(forma="quincena", desde_dia=5, hasta_dia=20, arranca_mes=True)],
        date(2026, 11, 25),
    )
    assert _inicios(db, p_q.u.id) == [(date(2026, 11, 5), "cobro")]
    fijar_hoy(monkeypatch, date(2026, 12, 5))
    _crear_ingreso(db, p_q, date(2026, 12, 5), D("500000"))
    fijar_hoy(monkeypatch, date(2026, 12, 20))
    _crear_ingreso(db, p_q, date(2026, 12, 20), D("500000"))
    assert _inicios(db, p_q.u.id) == [(date(2026, 11, 5), "cobro"), (date(2026, 12, 5), "cobro")]


def test_mientras_espera_fin_de_mes_cuenta_vencimiento_manana_y_iguala_inicio(db, monkeypatch):  # noqa: F811
    """Esperando el 6/1: fin de mes cuenta factura del 7/1 y el cobro del 5/1; libre == Inicio."""
    p, _ = _persona_margen(db, monkeypatch, con_dic=True)
    # Factura que vence mañana (7/1)
    cat_eg, _ = _cat_sub(db, "Hogar", tipo=TipoCategoria.EGRESO)
    db.add(
        Factura(
            id=uuid.uuid4(),
            usuario_id=p.u.id,
            descripcion="Luz",
            monto=D("50000"),
            moneda=Moneda.ARS,
            fecha_vencimiento=date(2027, 1, 7),
            categoria_id=cat_eg,
            estado="pendiente",
            origen="whatsapp_pdf",
        )
    )
    db.commit()

    hoy = date(2027, 1, 6)
    fijar_hoy(monkeypatch, hoy)
    fdm = fin_de_mes_service.calcular_fin_de_mes(db, p.u, hoy=hoy)
    dash = dashboard_service.get_dashboard_resumen(db, p.u, hoy=hoy)
    ctx = contexto_financiero_service._calcular_saldo_disponible_sync(db, p.u.id)

    assert fdm.fin_ciclo == date(2027, 2, 4)
    assert fdm.ingreso_esperado == MILLON
    assert fdm.total_compromisos_ars == D("50000")
    assert fdm.libre_ars == D(str(dash["disponible_real"]["ars"]["disponible"]))
    assert fdm.libre_ars == ctx["ars"]["saldo_disponible"]
