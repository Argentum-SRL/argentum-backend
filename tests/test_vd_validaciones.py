"""
tests/test_vd_validaciones.py — VD: validaciones completas del bloque de varias cuentas.

- Tasa por año de una cuenta o un plazo fijo: entre 0% y 1.000% (el tope que ya usaba la web).
- Tope de la tasa: mayor a 0.
- Plazo fijo: inicio no futuro, de 30 días (mínimo del BCRA a tasa fija) a 10 años; al editar
  sin cambiar las fechas no se controlan (no se traban los que ya estaban cargados).
- Nombres de cuenta únicos dentro de cada billetera también al mover una cuenta y en todas las
  altas por WhatsApp (un solo lugar: contenedores_service.nombre_libre con cuenta_con_nombre).
- Cuotas sin tarjeta: la cuota elegida al cargar no sale antes de la compra ni más de un año
  después de hoy; la fecha de la próxima cuota se puede cambiar (solo sin tarjeta).
"""
from __future__ import annotations

import inspect
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.billetera import Billetera, ModalidadPlazoFijo, TipoCuenta
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.usuario import Moneda
from app.routers import billeteras as router_billeteras
from app.routers.billeteras import CrearBilleteraRequest
from app.routers.whatsapp import apartado_wpp
from app.schemas.billetera import BilleteraUpdate
from app.schemas.grupos_cuotas import GrupoCuotasUpdate
from app.services import (
    billetera_alta_service,
    contenedores_service,
    cuotas_service,
    cuotas_sin_tarjeta_service as cst,
    plazo_fijo_service,
    reglas_cuenta_service,
)
from app.services.cuotas_service import fecha_de_cuota
from app.services.plazo_fijo_service import validar_plazo_fijo
from tests.test_ve_tasas import _usuario, sdb_fixture
from tests.test_vg_cuotas_sin_tarjeta import (
    HOY,
    _categoria,
    _compra,
    _cuenta,
    _cuotas,
    _fijar_hoy,
    _job,
    _tarjeta,
)
from tests.test_vg2_cuotas_sin_tarjeta_web import _grupo

_ = sdb_fixture


def _detalle(exc_info) -> tuple[int, str]:
    return exc_info.value.status_code, exc_info.value.detail


def _contenedor(db, u, nombre: str = "Galicia") -> Contenedor:
    c = Contenedor(
        id=uuid4(), usuario_id=u.id, nombre=nombre, entidad_id="galicia", es_efectivo=False,
        orden=0, origen=OrigenContenedor.ALTA, aviso_union_pendiente=False,
    )
    db.add(c)
    db.commit()
    return c


def _cuenta_en(db, u, cont: Contenedor, nombre: str, **extra) -> Billetera:
    b = _cuenta(db, u, nombre=nombre, **extra)
    b.contenedor_id = cont.id
    db.commit()
    return b


# -----------------------------------------------------------------------------
# Tasa y tope de una cuenta
# -----------------------------------------------------------------------------

def test_vd1_tasa_entre_0_y_1000():
    """VD.1: 0%, 1.000% y sin tasa pasan; 1.000,01% da 400 con su texto."""
    for ok in (None, Decimal("0"), Decimal("1000"), "35.5"):
        reglas_cuenta_service.validar_tasa(ok)
    with pytest.raises(HTTPException) as e:
        reglas_cuenta_service.validar_tasa(Decimal("1000.01"))
    assert _detalle(e) == (400, reglas_cuenta_service.TEXTO_TASA_FUERA_DE_RANGO)
    with pytest.raises(HTTPException):
        reglas_cuenta_service.validar_tasa(Decimal("-1"))


def test_vd2_tope_mayor_a_cero():
    """VD.2: sin tope o con tope de 0,01 pasa; tope 0 da 400."""
    reglas_cuenta_service.validar_tope(None)
    reglas_cuenta_service.validar_tope(Decimal("0.01"))
    with pytest.raises(HTTPException) as e:
        reglas_cuenta_service.validar_tope(Decimal("0"))
    assert _detalle(e) == (400, reglas_cuenta_service.TEXTO_TOPE_CERO)


def test_vd3_alta_y_edicion_de_cuenta_controlan_tasa_y_tope(sdb):
    """VD.3: alta con tasa 1.500% o tope 0 da 400; editar con tasa 1.500% o tope 0, también."""
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    for extra, texto in (
        ({"tna": Decimal("1500")}, reglas_cuenta_service.TEXTO_TASA_FUERA_DE_RANGO),
        ({"tope_tasa": Decimal("0")}, reglas_cuenta_service.TEXTO_TOPE_CERO),
    ):
        body = CrearBilleteraRequest(
            nombre="Caja", moneda=Moneda.ARS, contenedor_id=cont.id, **extra
        )
        with pytest.raises(HTTPException) as e:
            router_billeteras.create_billetera(body, sdb, u)
        assert _detalle(e) == (400, texto)
    b = _cuenta_en(sdb, u, cont, "Pesos")
    for extra, texto in (
        ({"tna": Decimal("1500")}, reglas_cuenta_service.TEXTO_TASA_FUERA_DE_RANGO),
        ({"tope_tasa": Decimal("0")}, reglas_cuenta_service.TEXTO_TOPE_CERO),
    ):
        with pytest.raises(HTTPException) as e:
            router_billeteras.update_billetera(str(b.id), BilleteraUpdate(**extra), sdb, u)
        assert _detalle(e) == (400, texto)
    creada = router_billeteras.create_billetera(
        CrearBilleteraRequest(nombre="Caja", moneda=Moneda.ARS, contenedor_id=cont.id,
                              tna=Decimal("1000")),
        sdb, u,
    )
    assert creada.tna == Decimal("1000")


# -----------------------------------------------------------------------------
# Plazo fijo
# -----------------------------------------------------------------------------

def _pf(inicio: date, vence: date, tna: str = "30", hoy: date = HOY, controlar: bool = True):
    validar_plazo_fijo(
        TipoCuenta.INVERSION, Moneda.ARS, Decimal("500000"), Decimal(tna), inicio, vence,
        ModalidadPlazoFijo.TRADICIONAL, hoy=hoy, controlar_fechas=controlar,
    )


def test_vd4_plazo_fijo_fechas_y_tasa():
    """VD.4: 30 días y 10 años justos pasan; 29 días, 10 años y 1 día, inicio futuro y tasa de más, no."""
    _pf(HOY, HOY + timedelta(days=30))
    _pf(HOY, date(2036, 12, 10))
    casos = (
        ((HOY, HOY + timedelta(days=29), "30"), plazo_fijo_service.TEXTO_PLAZO_MINIMO),
        ((HOY, date(2036, 12, 11), "30"), plazo_fijo_service.TEXTO_PLAZO_MAXIMO),
        ((HOY + timedelta(days=1), HOY + timedelta(days=60), "30"),
         plazo_fijo_service.TEXTO_INICIO_FUTURO),
        ((HOY, HOY + timedelta(days=30), "1000.01"), reglas_cuenta_service.TEXTO_TASA_FUERA_DE_RANGO),
    )
    for (inicio, vence, tna), texto in casos:
        with pytest.raises(HTTPException) as e:
            _pf(inicio, vence, tna)
        assert _detalle(e) == (400, texto)
    # Sin controlar las fechas (edición que no las cambia) un plazo corto ya cargado pasa
    _pf(HOY, HOY + timedelta(days=20), controlar=False)


def test_vd5_editar_un_plazo_fijo_viejo_sin_cambiar_fechas(sdb, monkeypatch):
    """VD.5: un plazo fijo de 20 días ya cargado se renombra; si se cambian sus fechas, rige la regla."""
    monkeypatch.setattr(router_billeteras, "hoy_argentina", lambda: HOY)
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    pf = _cuenta_en(
        sdb, u, cont, "Plazo fijo", es_inversion=True, tipo_cuenta=TipoCuenta.INVERSION,
        tna=Decimal("30"), pf_monto=Decimal("500000"), pf_fecha_constitucion=HOY - timedelta(days=5),
        pf_fecha_vencimiento=HOY + timedelta(days=15), pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    datos = {
        "pf_monto": pf.pf_monto, "pf_fecha_constitucion": pf.pf_fecha_constitucion,
        "pf_fecha_vencimiento": pf.pf_fecha_vencimiento, "pf_modalidad": pf.pf_modalidad,
    }
    r = router_billeteras.update_billetera(
        str(pf.id), BilleteraUpdate(nombre="PF corto", **datos), sdb, u
    )
    assert r.nombre == "PF corto"
    datos["pf_fecha_vencimiento"] = HOY + timedelta(days=16)
    with pytest.raises(HTTPException) as e:
        router_billeteras.update_billetera(str(pf.id), BilleteraUpdate(**datos), sdb, u)
    assert _detalle(e) == (400, plazo_fijo_service.TEXTO_PLAZO_MINIMO)


def test_vd6_alta_de_plazo_fijo_con_inicio_futuro(sdb, monkeypatch):
    """VD.6: el alta web de un plazo fijo con inicio futuro da 400 con el texto de siempre."""
    monkeypatch.setattr(router_billeteras, "hoy_argentina", lambda: HOY)
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    body = CrearBilleteraRequest(
        nombre="Plazo fijo", moneda=Moneda.ARS, contenedor_id=cont.id, es_inversion=True,
        tna=Decimal("30"), pf_monto=Decimal("500000"), pf_fecha_constitucion=HOY + timedelta(days=1),
        pf_fecha_vencimiento=HOY + timedelta(days=40), pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )
    with pytest.raises(HTTPException) as e:
        router_billeteras.create_billetera(body, sdb, u)
    assert _detalle(e) == (400, "La fecha de inicio no puede ser futura.")


# -----------------------------------------------------------------------------
# Nombres únicos dentro de cada billetera
# -----------------------------------------------------------------------------

def test_vd7_nombre_libre_una_sola_regla(sdb):
    """VD.7: Apartado y Apartado 2 tomados (sin mirar tildes ni mayúsculas): el siguiente es Apartado 3."""
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    _cuenta_en(sdb, u, cont, "apartádo")
    _cuenta_en(sdb, u, cont, "Apartado 2")
    assert contenedores_service.nombre_libre(sdb, cont.id, "Apartado") == "Apartado 3"
    assert contenedores_service.nombre_libre(sdb, cont.id, "Viaje") == "Viaje"
    assert contenedores_service.nombre_libre(sdb, None, "Apartado") == "Apartado"
    assert apartado_wpp.nombre_libre(sdb, cont.id, "Apartado") == "Apartado 3"
    fuente = inspect.getsource(apartado_wpp.nombre_libre)
    assert "contenedores_service.nombre_libre" in fuente and "normalizar_texto" not in fuente


def test_vd8_altas_por_whatsapp_no_repiten_nombre(sdb):
    """VD.8: cuenta, apartado y plazo fijo creados por WhatsApp suman un número si el nombre está tomado."""
    u = _usuario(sdb)
    cont = _contenedor(sdb, u)
    for nombre in ("Pesos", "Apartado", "Plazo fijo"):
        _cuenta_en(sdb, u, cont, nombre)
    c = billetera_alta_service.crear_cuenta_wpp(
        sdb, u.id, "pesos", Moneda.ARS, "galicia", contenedor_id=cont.id
    )
    a = billetera_alta_service.crear_apartado_wpp(
        sdb, u.id, cont, "Apartado", Moneda.ARS, Decimal("1000")
    )
    p = billetera_alta_service.crear_plazo_fijo_wpp(
        sdb, u.id, cont, "Plazo fijo", Moneda.ARS, Decimal("1000"), Decimal("30"),
        HOY + timedelta(days=30), ModalidadPlazoFijo.TRADICIONAL,
    )
    assert (c.nombre, a.nombre, p.nombre) == ("pesos 2", "Apartado 2", "Plazo fijo 2")
    sola = billetera_alta_service.crear_cuenta_wpp(
        sdb, u.id, "Dólares", Moneda.USD, "galicia", contenedor_id=cont.id
    )
    assert sola.nombre == "Dólares"


def test_vd9_mover_una_cuenta_a_una_billetera_con_ese_nombre(sdb):
    """VD.9: mover Reserva a una billetera que ya tiene una Reserva da 400 y no mueve nada."""
    u = _usuario(sdb)
    galicia = _contenedor(sdb, u, "Galicia")
    iol = _contenedor(sdb, u, "IOL")
    _cuenta_en(sdb, u, galicia, "Pesos")
    reserva = _cuenta_en(sdb, u, galicia, "Reserva")
    _cuenta_en(sdb, u, iol, "RESERVA")
    with pytest.raises(HTTPException) as e:
        contenedores_service.mover_cuenta(sdb, u.id, reserva.id, iol.id, None)
    assert _detalle(e) == (400, "Ya tenés una cuenta Reserva en IOL. Usá otro nombre.")
    sdb.rollback()
    sdb.refresh(reserva)
    assert reserva.contenedor_id == galicia.id


# -----------------------------------------------------------------------------
# Cuotas sin tarjeta: fecha de la primera cuota al cargar
# -----------------------------------------------------------------------------

def test_vd10_primera_cuota_entre_la_compra_y_un_anio(sdb, monkeypatch):
    """VD.10: antes de la compra o a más de un año de hoy da 400; el día de la compra y el año justo pasan."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    b = _cuenta(sdb, u)
    cat = _categoria(sdb)
    for primer_v, texto in (
        (HOY - timedelta(days=1), cst.TEXTO_CUOTA_ANTES_DE_LA_COMPRA),
        (date(2027, 12, 11), cst.TEXTO_CUOTA_MUY_LEJOS),
    ):
        with pytest.raises(HTTPException) as e:
            _compra(sdb, u, b, cat, HOY, primer_v=primer_v)
        assert _detalle(e) == (400, texto)
        sdb.rollback()
    padre = _compra(sdb, u, b, cat, HOY, primer_v=date(2027, 12, 10))
    assert _cuotas(sdb, padre)[0].fecha_vencimiento == date(2027, 12, 10)
    otra = _compra(sdb, u, b, cat, HOY, cant=1, total="1000", primer_v=HOY)
    sdb.refresh(b)
    assert _cuotas(sdb, otra)[0].pagada is True


# -----------------------------------------------------------------------------
# Cuotas sin tarjeta: fecha de la próxima cuota al editar
# -----------------------------------------------------------------------------

def test_vd11_cambiar_la_fecha_de_la_proxima_cuota(sdb, monkeypatch):
    """VD.11: salió la 1; la próxima pasa al 20/02 y las siguientes, una por mes; montos y saldo iguales."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    sdb.refresh(mp)
    saldo = mp.saldo_actual
    nueva = date(2027, 2, 20)
    cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(proxima_cuota=nueva))
    cuotas = _cuotas(sdb, padre)
    esperadas = [date(2027, 1, 10)] + [fecha_de_cuota(nueva, k, 20) for k in range(3)]
    assert [c.fecha_vencimiento for c in cuotas] == esperadas
    assert [c.transaccion.fecha for c in cuotas] == esperadas
    # La elegida va tal cual aunque sea sábado; las siguientes, en marzo y abril
    assert cuotas[1].fecha_vencimiento == date(2027, 2, 20)
    assert [c.fecha_vencimiento.month for c in cuotas[1:]] == [2, 3, 4]
    assert all(c.fecha_vencimiento.day >= 20 for c in cuotas[1:])
    assert [c.monto_proyectado for c in cuotas] == [Decimal("40000.00")] * 4
    sdb.refresh(mp)
    assert mp.saldo_actual == saldo
    assert _job(sdb, monkeypatch, date(2027, 2, 10)) == 0
    assert _job(sdb, monkeypatch, nueva) == 1
    sdb.refresh(mp)
    assert mp.saldo_actual == saldo - Decimal("40000.00")


def test_vd12_proxima_cuota_hoy_sale_ahora(sdb, monkeypatch):
    """VD.12: si la próxima cuota pasa a hoy, sale de la cuenta en ese momento y queda pagada."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(proxima_cuota=HOY))
    cuotas = _cuotas(sdb, padre)
    assert cuotas[0].fecha_vencimiento == HOY and cuotas[0].pagada is True
    assert _grupo(sdb, padre).primer_vencimiento == HOY
    sdb.refresh(mp)
    assert mp.saldo_actual == Decimal("460000.00")


def test_vd13_fechas_que_no_se_aceptan(sdb, monkeypatch):
    """VD.13: pasada, no posterior a la última que salió, a más de un año, o la compra ya pagada: 400."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    _job(sdb, monkeypatch, date(2027, 1, 10))
    for fecha, texto in (
        (date(2027, 1, 9), cst.TEXTO_PROXIMA_PASADA),
        (date(2027, 1, 10), cst.TEXTO_PROXIMA_ANTES_DE_PAGADA),
        (date(2028, 1, 11), cst.TEXTO_CUOTA_MUY_LEJOS),
    ):
        with pytest.raises(HTTPException) as e:
            cuotas_service.actualizar_grupo(sdb, _grupo(sdb, padre), GrupoCuotasUpdate(proxima_cuota=fecha))
        assert _detalle(e) == (400, texto)
        sdb.rollback()
    una = _compra(sdb, u, mp, _categoria(sdb, "Hogar"), date(2027, 1, 10), cant=1, total="1000",
                  primer_v=date(2027, 1, 10))
    with pytest.raises(HTTPException) as e:
        cuotas_service.actualizar_grupo(sdb, _grupo(sdb, una), GrupoCuotasUpdate(proxima_cuota=date(2027, 2, 1)))
    assert _detalle(e) == (400, cst.TEXTO_YA_PAGADA_FECHA)


def test_vd14_con_tarjeta_no_y_sin_tarjeta_no_cambia_la_fecha_de_compra(sdb, monkeypatch):
    """VD.14: con tarjeta, la próxima cuota no se elige; sin tarjeta, la fecha de compra no se edita."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    with pytest.raises(HTTPException) as e:
        cuotas_service.actualizar_grupo(
            sdb, _grupo(sdb, padre), GrupoCuotasUpdate(fecha_referencia=date(2026, 12, 1))
        )
    assert _detalle(e) == (400, cst.TEXTO_FECHA_DE_COMPRA)
    sdb.rollback()
    galicia = _cuenta(sdb, u, nombre="Galicia")
    t = _tarjeta(sdb, u, galicia)
    from app.models.transaccion import MetodoPago, OrigenTransaccion, TipoTransaccion
    from app.schemas.transaccion import InfoCuotas, TransaccionCreate
    from app.services import transaccion_service

    con_tarjeta = transaccion_service.crear_transaccion(sdb, u.id, TransaccionCreate(
        tipo=TipoTransaccion.EGRESO, monto=Decimal("90000"), moneda=Moneda.ARS, fecha=HOY,
        descripcion="Heladera", metodo_pago=MetodoPago.CREDITO, billetera_id=galicia.id,
        tarjeta_id=t.id, categoria_id=_categoria(sdb, "Hogar").id, origen=OrigenTransaccion.MANUAL,
        es_padre_cuotas=True, info_cuotas=InfoCuotas(cantidad_cuotas=3, monto_total=Decimal("90000")),
    ))
    with pytest.raises(HTTPException) as e:
        cuotas_service.actualizar_grupo(
            sdb, _grupo(sdb, con_tarjeta), GrupoCuotasUpdate(proxima_cuota=date(2027, 2, 1))
        )
    assert _detalle(e) == (400, cst.TEXTO_FECHA_SOLO_SIN_TARJETA)


def test_vd15_cuenta_y_fecha_juntas(sdb, monkeypatch):
    """VD.15: cambiar la cuenta y la fecha de la próxima cuota en la misma edición hace las dos cosas."""
    _fijar_hoy(monkeypatch, HOY)
    u = _usuario(sdb)
    mp = _cuenta(sdb, u)
    uala = _cuenta(sdb, u, nombre="Ualá", saldo="300000")
    padre = _compra(sdb, u, mp, _categoria(sdb), HOY)
    cuotas_service.actualizar_grupo(
        sdb, _grupo(sdb, padre), GrupoCuotasUpdate(billetera_id=uala.id, proxima_cuota=date(2027, 1, 15))
    )
    cuotas = _cuotas(sdb, padre)
    assert cuotas[0].fecha_vencimiento == date(2027, 1, 15)
    assert {c.transaccion.billetera_id for c in cuotas} == {uala.id}
