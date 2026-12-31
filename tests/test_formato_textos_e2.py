"""
tests/test_formato_textos_e2.py

Verifica el formato exacto de los textos modificados en la Fase 3 E2:
1. Detalle de error de cotización en meta_service.registrar_movimiento.
2. Descripción de pago en pesificación en pago_resumen_service.pagar_resumen_tarjeta.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.billetera import Billetera, EstadoBilletera
from app.models.cotizacion_dolar import CotizacionDolar
from app.models.meta import EstadoMeta, Meta
from app.models.tarjeta_credito import EstadoTarjeta, TarjetaCredito
from app.models.transaccion import TipoTransaccion, Transaccion
from app.models.usuario import Moneda
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.services import meta_service, pago_resumen_service


def test_meta_service_error_cotizacion_formato():
    """Verifica el texto exacto del error de cotización en registrar_movimiento."""
    usuario_id = uuid4()
    meta_id = uuid4()
    billetera_id = uuid4()

    meta = Meta(
        id=meta_id,
        usuario_id=usuario_id,
        nombre="Fondo de Emergencia",
        moneda=Moneda.USD,
        monto_objetivo=Decimal("1000"),
        estado=EstadoMeta.ACTIVA,
    )

    billetera = Billetera(
        id=billetera_id,
        usuario_id=usuario_id,
        nombre="Galicia ARS",
        moneda=Moneda.ARS,
        saldo_actual=Decimal("100000"),
        estado=EstadoBilletera.ACTIVA,
    )

    db = MagicMock()
    db.get.side_effect = lambda model, oid: meta if model == Meta else (billetera if model == Billetera else None)

    cot_mock_data = {
        "cotizaciones": {
            "blue": {"promedio": 1000.0, "compra": 990.0, "venta": 1010.0}
        }
    }

    with patch("app.services.dolar_service.get_cotizaciones_dolar", return_value=cot_mock_data):
        # Movimiento en ARS con cotización de $500 (difiere 50% de $1.000, supera tolerancia del 30%)
        data = MovimientoMetaCreate(
            tipo="aporte",
            monto=Decimal("50000"),
            moneda_movimiento=Moneda.ARS,
            cotizacion_usada=Decimal("500.00"),
            billetera_id=billetera_id,
            fecha=date.today(),
        )

        with pytest.raises(HTTPException) as exc_info:
            meta_service.registrar_movimiento(db, usuario_id, meta_id, data)

        assert exc_info.value.status_code == 400
        esperado = (
            "Esa cotización está muy lejos de la de hoy ($1.000). "
            "Ingresá un valor entre $700 y $1.300."
        )
        assert exc_info.value.detail == esperado


def test_pago_resumen_descripcion_pesificacion_formato():
    """Verifica el texto exacto de la descripción de pago en pesificación."""
    usuario_id = uuid4()
    tarjeta_id = uuid4()
    billetera_id = uuid4()

    tarjeta = TarjetaCredito(
        id=tarjeta_id,
        usuario_id=usuario_id,
        nombre="Visa Santander 1234",
        dia_cierre=20,
        dia_vencimiento=5,
        estado=EstadoTarjeta.ACTIVA,
        percepcion_moneda_extranjera=Decimal("30.00"),
    )

    billetera = Billetera(
        id=billetera_id,
        usuario_id=usuario_id,
        nombre="Galicia ARS",
        moneda=Moneda.ARS,
        saldo_actual=Decimal("500000"),
        estado=EstadoBilletera.ACTIVA,
    )

    cuota_mock = MagicMock()
    cuota_mock.monto_real = None
    cuota_mock.monto_proyectado = Decimal("150.00")
    cuota_mock.monto_restante = Decimal("150.00")
    cuota_mock.grupo.moneda = Moneda.USD
    cuota_mock.fecha_vencimiento = date(2026, 10, 5)
    cuota_mock.pagada = False

    cat_id = uuid4()
    subcat_id = uuid4()
    categoria_mock = MagicMock(id=cat_id)
    subcategoria_mock = MagicMock(id=subcat_id)

    def mock_query(model):
        q = MagicMock()
        q.join.return_value = q
        q.filter.return_value = q
        q.options.return_value = q
        q.order_by.return_value = q
        q.populate_existing.return_value = q
        q.with_for_update.return_value = q
        name = getattr(model, "__name__", "")
        if model == TarjetaCredito:
            q.first.return_value = tarjeta
        elif model == Billetera:
            q.first.return_value = billetera
        elif name == "Cuota":
            q.all.return_value = [cuota_mock]
            q.first.return_value = None
        elif name == "Categoria":
            q.first.return_value = categoria_mock
        elif name == "Subcategoria":
            q.first.return_value = subcategoria_mock
        else:
            q.all.return_value = []
            q.first.return_value = None
        return q

    db = MagicMock()
    db.query.side_effect = mock_query
    db.get.side_effect = lambda model, oid: tarjeta if model == TarjetaCredito else (billetera if model == Billetera else None)

    cot_oficial = CotizacionDolar(
        fecha=date(2026, 9, 20),
        tipo="oficial",
        promedio=Decimal("1400.00"),
        compra=Decimal("1380.00"),
        venta=Decimal("1420.00"),
    )

    # La base es de mentira: el día en que cuentan las compras se prueba en test_pago_parcial_un_pago.py
    with patch("app.services.dolar_service.obtener_cotizacion_por_fecha", return_value=cot_oficial), \
         patch("app.services.fecha_pago_tarjeta_service.fechar_lo_pagado"), \
         patch("app.services.fecha_pago_tarjeta_service.avisar_compras_adelantadas"), \
         patch("app.services.transaccion_service.crear_transaccion") as mock_crear_tx:

        tx_creada = Transaccion(
            id=uuid4(),
            usuario_id=usuario_id,
            billetera_id=billetera_id,
            monto=Decimal("210000.00"),
            moneda=Moneda.ARS,
            tipo=TipoTransaccion.EGRESO,
        )
        mock_crear_tx.return_value = tx_creada

        pago_resumen_service.pagar_resumen_tarjeta(
            db=db,
            usuario_id=usuario_id,
            tarjeta_id=tarjeta_id,
            fecha_resumen=date(2026, 10, 5),
            moneda=Moneda.USD,
            pesificar=True,
            billetera_id=billetera_id,
            cotizacion_personalizada=Decimal("1400.00"),
            commit=False,
        )

        assert mock_crear_tx.call_count >= 1
        primera_llamada = mock_crear_tx.call_args_list[0]
        args, kwargs = primera_llamada
        tx_data = kwargs.get("data") or args[2]
        assert tx_data.descripcion == "Pago resumen 1234 (US$150)"
