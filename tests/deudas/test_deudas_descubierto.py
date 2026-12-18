"""
7.1 T3 — Descubierto y saldos negativos (app/services/deudas/descubierto.py y resumen.py):
qué billetera puede tener descubierto, la pregunta única Sí / No / No sé, lo usado y su costo
estimado en Debés, el aviso de que falta anotar algo y que nada se frena por quedar en negativo.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.models.billetera import EstadoBilletera, PropositoApartado, TipoCuenta
from app.models.deuda import Deuda, TipoDeuda
from app.models.usuario import Moneda
from app.services.deudas import errores, resumen_deudas
from app.services.deudas.calculo import costo_descubierto_mensual
from app.services.deudas.descubierto import (
    AL_DIA,
    DESCUBIERTO,
    FALTA_ANOTAR,
    PREGUNTA,
    TEXTO_PREGUNTA,
    estado_de_cuenta,
    frenar_si_es_descubierto,
    puede_tener_descubierto,
    responder,
    saldos_negativos,
)
from app.services.deudas.edicion import borrar_deuda, editar_deuda
from app.services.deudas.errores import ErrorDeuda
from app.services.deudas.pagos import (
    borrar_movimiento_de_deuda,
    cancelar_antes,
    marcar_no_pagada,
    registrar_pago,
)
from tests.deudas.ayuda_debes import cuenta_libre, tasa_bcra
from tests.deudas.ayuda_deudas import crear_usuario
from tests.deudas.ayuda_te_deben import categorias, gasto, ingreso

HOY = date(2026, 12, 17)
D = Decimal


def _descubiertos(db, usuario) -> list[Deuda]:
    return db.query(Deuda).filter(
        Deuda.usuario_id == usuario.id, Deuda.tipo == TipoDeuda.DESCUBIERTO
    ).all()


def test_ds1_que_billetera_puede_tener_descubierto(sdb):
    """DS1: solo una cuenta de banco en pesos, de uso diario, activa y que no es efectivo."""
    u = crear_usuario(sdb)
    assert puede_tener_descubierto(cuenta_libre(sdb, u, "Galicia"))
    assert puede_tener_descubierto(cuenta_libre(sdb, u, "Banco Patagonia"))
    assert puede_tener_descubierto(cuenta_libre(sdb, u, "Cuenta", entidad_id="brubank"))
    assert not puede_tener_descubierto(cuenta_libre(sdb, u, "Efectivo", es_efectivo=True))
    assert not puede_tener_descubierto(cuenta_libre(sdb, u, "Mercado Pago"))
    assert not puede_tener_descubierto(cuenta_libre(sdb, u, "Cuenta", entidad_id="uala"))
    assert not puede_tener_descubierto(cuenta_libre(sdb, u, "Galicia", moneda=Moneda.USD))
    apartado = cuenta_libre(sdb, u, "Galicia")
    apartado.tipo_cuenta, apartado.proposito_apartado = TipoCuenta.APARTADO, PropositoApartado.AHORRO
    assert not puede_tener_descubierto(apartado)
    assert not puede_tener_descubierto(
        cuenta_libre(sdb, u, "Galicia", estado=EstadoBilletera.ARCHIVADA)
    )


def test_ds2_un_gasto_deja_la_cuenta_en_negativo_sin_frenar_y_pregunta(sdb):
    """DS2: el gasto se anota igual (P1); la cuenta de banco queda en pregunta."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="20000")
    cats = categorias(sdb)
    gasto(sdb, u, cuenta, cats, "50000", HOY)
    sdb.commit()
    assert cuenta.saldo_actual == D("-30000")
    [neg] = saldos_negativos(sdb, u.id)
    assert (neg.estado, neg.respuesta, neg.puede_tener_descubierto) == (PREGUNTA, None, True)
    assert neg.texto == f"Galicia quedó en -$30.000.\n{TEXTO_PREGUNTA}"
    assert (neg.usado, neg.deuda_id, neg.es_estimado) == (D("0.00"), None, False)
    assert resumen_deudas(sdb, u.id, HOY).debes == []


def test_ds3_si_anota_el_descubierto_en_debes_con_su_costo(sdb):
    """DS3: Sí anota el descubierto con la tasa de préstamos personales; lo usado es el negativo."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-100000")
    tasa_bcra(sdb, "60", HOY)
    sdb.commit()
    cuenta_res = responder(sdb, u.id, cuenta.id, "si", HOY)
    sdb.commit()
    assert (cuenta_res.estado, cuenta_res.respuesta, cuenta.descubierto) == (DESCUBIERTO, "si", "si")
    assert (cuenta_res.usado, cuenta_res.tna) == (D("100000.00"), D("60.0000"))
    assert cuenta_res.costo_mensual == D("5967.13")
    assert cuenta_res.texto == (
        "Estás usando $100.000 del descubierto de Galicia.\n"
        "Te cuesta unos $5.967 por mes (estimado)."
    )
    [deuda] = _descubiertos(sdb, u)
    assert (deuda.billetera_id, deuda.nombre, deuda.movimientos) == (cuenta.id, "Galicia", [])
    res = resumen_deudas(sdb, u.id, HOY)
    [item] = res.debes
    assert (item.tipo, item.saldo, item.costo_mensual) == ("descubierto", D("100000.00"), D("5967.13"))
    assert (item.es_estimado, item.situacion_bcra, item.proximo) == (True, 1, None)
    assert res.total_debes == {"ARS": D("100000.00")}
    assert res.pagos_proximos == []
    # Contestar Sí otra vez no anota dos descubiertos.
    responder(sdb, u.id, cuenta.id, "si", HOY)
    sdb.commit()
    assert len(_descubiertos(sdb, u)) == 1


def test_ds4_lo_usado_sigue_al_saldo_de_la_cuenta(sdb):
    """DS4: si entra plata y la cuenta vuelve a positivo, no aparece; si baja, vuelve."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-10000")
    cats = categorias(sdb)
    tasa_bcra(sdb, "60", HOY)
    responder(sdb, u.id, cuenta.id, "si", HOY)
    [deuda] = _descubiertos(sdb, u)
    ingreso(sdb, u, cuenta, cats, "4000", HOY)
    sdb.commit()
    assert resumen_deudas(sdb, u.id, HOY).debes[0].saldo == D("6000.00")
    ingreso(sdb, u, cuenta, cats, "8000", HOY)
    sdb.commit()
    assert resumen_deudas(sdb, u.id, HOY).debes == []
    assert saldos_negativos(sdb, u.id) == []
    al_dia = estado_de_cuenta(sdb, cuenta)
    assert (al_dia.estado, al_dia.usado, al_dia.costo_mensual) == (DESCUBIERTO, D("0.00"), D("0.00"))
    assert al_dia.texto == "Galicia tiene descubierto y hoy no lo estás usando."
    gasto(sdb, u, cuenta, cats, "5000", HOY)
    sdb.commit()
    [item] = resumen_deudas(sdb, u.id, HOY).debes
    assert (item.id, item.saldo) == (deuda.id, D("3000.00"))


def test_ds5_no_y_no_se_avisan_que_falta_anotar(sdb):
    """DS5: No o No sé sacan el descubierto y queda el aviso suave; se puede volver a Sí."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-2500")
    sdb.commit()
    responder(sdb, u.id, cuenta.id, "si", HOY)
    sdb.commit()
    for respuesta in ("no", "no_se"):
        res = responder(sdb, u.id, cuenta.id, respuesta, HOY)
        sdb.commit()
        assert (res.estado, res.respuesta, res.deuda_id) == (FALTA_ANOTAR, respuesta, None)
        assert res.texto == "Galicia quedó en -$2.500: seguramente falta anotar algo."
        assert _descubiertos(sdb, u) == []
        assert resumen_deudas(sdb, u.id, HOY).debes == []
    assert responder(sdb, u.id, cuenta.id, "si", HOY).estado == DESCUBIERTO
    sdb.commit()
    assert len(_descubiertos(sdb, u)) == 1
    assert cuenta.saldo_actual == D("-2500")


def test_ds6_efectivo_billetera_virtual_y_dolares_solo_avisan(sdb):
    """DS6: sin pregunta ni descubierto; la respuesta se rechaza con su texto."""
    u = crear_usuario(sdb)
    efectivo = cuenta_libre(sdb, u, "Efectivo", saldo="-300", es_efectivo=True)
    mp = cuenta_libre(sdb, u, "Mercado Pago", saldo="-1000")
    usd = cuenta_libre(sdb, u, "Galicia", moneda=Moneda.USD, saldo="-20")
    positiva = cuenta_libre(sdb, u, "Nación", saldo="5000")
    sdb.commit()
    estados = {c.nombre: (c.estado, c.puede_tener_descubierto) for c in saldos_negativos(sdb, u.id)}
    assert estados == {
        "Efectivo": (FALTA_ANOTAR, False),
        "Galicia": (FALTA_ANOTAR, False),
        "Mercado Pago": (FALTA_ANOTAR, False),
    }
    assert estado_de_cuenta(sdb, usd).texto == "Galicia quedó en -US$20: seguramente falta anotar algo."
    assert estado_de_cuenta(sdb, positiva).estado == AL_DIA
    for cuenta in (efectivo, mp, usd):
        with pytest.raises(ErrorDeuda) as e:
            responder(sdb, u.id, cuenta.id, "si", HOY)
        assert e.value.mensaje == errores.SOLO_BANCO_DESCUBIERTO
    assert _descubiertos(sdb, u) == []


def test_ds7_sin_dato_del_bcra_no_se_inventa_el_costo(sdb):
    """DS7: sin tasa, el descubierto se anota igual, sin costo y con el aviso de que falta el dato."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-1000")
    sdb.commit()
    res = responder(sdb, u.id, cuenta.id, "si", HOY)
    assert (res.tna, res.costo_mensual) == (None, None)
    assert res.texto == (
        "Estás usando $1.000 del descubierto de Galicia.\n"
        "Todavía no hay datos para estimar cuánto cuesta."
    )
    [item] = resumen_deudas(sdb, u.id, HOY).debes
    assert (item.costo_mensual, item.tna, item.es_estimado) == (None, None, True)


def test_ds8_el_descubierto_no_se_toca_desde_deudas(sdb):
    """DS8: no se paga, cancela, borra ni cambia de cuenta; nombre y nota sí."""
    u = crear_usuario(sdb)
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-1000")
    responder(sdb, u.id, cuenta.id, "si", HOY)
    [deuda] = _descubiertos(sdb, u)
    intentos = [
        lambda: registrar_pago(sdb, deuda, monto=D("500"), hoy=HOY),
        lambda: cancelar_antes(sdb, deuda, hoy=HOY),
        lambda: marcar_no_pagada(sdb, deuda, 1, hoy=HOY),
        lambda: borrar_movimiento_de_deuda(sdb, deuda, deuda.id, hoy=HOY),
        lambda: editar_deuda(sdb, deuda, {"billetera_id": None}, hoy=HOY),
        lambda: borrar_deuda(sdb, deuda),
        lambda: frenar_si_es_descubierto(deuda),
    ]
    for intento in intentos:
        with pytest.raises(ErrorDeuda) as e:
            intento()
        assert e.value.mensaje == errores.DESCUBIERTO_SOLO_CUENTA
    editar_deuda(sdb, deuda, {"nombre": "Galicia cuenta corriente", "nota": "Con acuerdo"}, hoy=HOY)
    sdb.commit()
    assert (deuda.nombre, deuda.nota) == ("Galicia cuenta corriente", "Con acuerdo")
    assert cuenta.saldo_actual == D("-1000")


def test_ds9_errores_de_la_respuesta(sdb):
    """DS9: respuesta que no es Sí, No ni No sé; billetera archivada o de otra persona."""
    u = crear_usuario(sdb)
    otro = crear_usuario(sdb, "otro@argentum.com")
    cuenta = cuenta_libre(sdb, u, "Galicia", saldo="-1")
    archivada = cuenta_libre(sdb, u, "Nación", saldo="-1", estado=EstadoBilletera.ARCHIVADA)
    ajena = cuenta_libre(sdb, otro, "Galicia", saldo="-1")
    casos = [
        (cuenta.id, "tal vez", errores.FALTA_RESPUESTA, 400),
        (archivada.id, "si", errores.CUENTA_ARCHIVADA, 400),
        (ajena.id, "si", errores.NO_EXISTE_CUENTA, 404),
    ]
    for billetera_id, respuesta, texto, codigo in casos:
        with pytest.raises(ErrorDeuda) as e:
            responder(sdb, u.id, billetera_id, respuesta, HOY)
        assert (e.value.mensaje, e.value.codigo) == (texto, codigo)
    assert cuenta.descubierto is None


def test_ds10_cuenta_archivada_o_que_deja_de_ser_banco_no_suma(sdb):
    """DS10: un descubierto cuya billetera se archiva o pasa a billetera virtual no aparece."""
    u = crear_usuario(sdb)
    a = cuenta_libre(sdb, u, "Galicia", saldo="-1000")
    b = cuenta_libre(sdb, u, "Nación", saldo="-2000")
    responder(sdb, u.id, a.id, "si", HOY)
    responder(sdb, u.id, b.id, "si", HOY)
    sdb.commit()
    assert resumen_deudas(sdb, u.id, HOY).total_debes == {"ARS": D("3000.00")}
    a.estado = EstadoBilletera.ARCHIVADA
    b.entidad_id = "mercadopago"
    sdb.commit()
    res = resumen_deudas(sdb, u.id, HOY)
    assert (res.debes, res.total_debes) == ([], {})


def test_ds11_costo_de_un_mes(sdb):
    """DS11: interés simple de 30 días más 21% de IVA; sin tasa, None; sin usar, 0."""
    assert costo_descubierto_mensual("100000", "60") == D("5967.13")
    assert costo_descubierto_mensual("365000", "50") == D("18150.00")
    assert costo_descubierto_mensual("0", "60") == D("0.00")
    assert costo_descubierto_mensual("-5", "60") == D("0.00")
    assert costo_descubierto_mensual("1000", None) is None
