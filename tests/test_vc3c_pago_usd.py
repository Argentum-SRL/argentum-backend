"""Pruebas de V3c: texto del pago en dólares cuando no hay cuenta día a día en dólares."""
from __future__ import annotations

from decimal import Decimal
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy.orm import Session

from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    PropositoApartado,
    TipoCuenta,
)
from app.models.usuario import (
    AuthProvider,
    CicloTipo,
    EstadoUsuario,
    Moneda,
    RolUsuario,
    Usuario,
)
from app.services import pago_resumen_service
from tests import test_vc2a_cuentas as base_vc2a
from tests.test_vc2a_cuentas import (
    CREACION_BASE,
    ERR_ELEGI_USD,
    ERR_SIN_USD,
    FECHA_SALDO_BASE,
    HOY_TEST,
    VENCIMIENTO_RESUMEN,
    _crear_tarjeta_con_cuota,
)

# Fixtures de V2a: base SQLite en memoria, compatibilidad y fecha fija (autouse)
db = base_vc2a.db
_sqlite_compat = base_vc2a._sqlite_compat


def _cuenta(db: Session, usuario_id, nombre: str, moneda: Moneda, **extra) -> Billetera:
    """Crea una cuenta activa con saldo para el usuario."""
    saldo = extra.pop("saldo", Decimal("150.00"))
    b = Billetera(
        id=uuid.uuid4(),
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=moneda,
        saldo_inicial=saldo,
        saldo_actual=saldo,
        fecha_saldo=FECHA_SALDO_BASE,
        tiene_punto_partida=True,
        estado=EstadoBilletera.ACTIVA,
        fecha_creacion=CREACION_BASE,
        **extra,
    )
    db.add(b)
    db.commit()
    return b


def test_pu1_texto_segun_las_cuentas_en_dolares(db: Session):
    """PU.1: sin cuenta en dólares, o solo con inversión, sigue el texto de siempre;
    con un apartado en dólares se pide elegir la cuenta."""
    usuario = Usuario(
        id=uuid.uuid4(),
        email=f"vc3c_pu1_{uuid.uuid4().hex[:8]}@test.com",
        nombre="Usuario PU1",
        auth_provider=AuthProvider.EMAIL,
        rol=RolUsuario.USUARIO,
        estado=EstadoUsuario.ACTIVO,
        moneda_principal=Moneda.ARS,
        moneda_secundaria_activa=True,
        ciclo_tipo=CicloTipo.DIA_FIJO,
        ciclo_valor="1",
        fecha_registro=CREACION_BASE,
    )
    db.add(usuario)
    db.flush()
    cta_ars = _cuenta(
        db,
        usuario.id,
        "Galicia",
        Moneda.ARS,
        saldo=Decimal("100000.00"),
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.DIA_A_DIA,
        es_principal=True,
    )
    tarjeta, _grupo = _crear_tarjeta_con_cuota(
        db, usuario.id, cta_ars.id, Moneda.USD, Decimal("50.00")
    )

    def _pagar():
        with pytest.raises(HTTPException) as exc:
            pago_resumen_service.pagar_resumen_tarjeta(
                db=db,
                usuario_id=usuario.id,
                tarjeta_id=tarjeta.id,
                fecha_pago=HOY_TEST,
                fecha_resumen=VENCIMIENTO_RESUMEN,
                moneda=Moneda.USD,
                billetera_id=None,
                pesificar=False,
            )
        assert exc.value.status_code == 400
        db.rollback()
        return exc.value.detail

    assert _pagar() == ERR_SIN_USD

    _cuenta(
        db,
        usuario.id,
        "IOL USD",
        Moneda.USD,
        entidad_id="iol",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
    )
    assert _pagar() == ERR_SIN_USD

    _cuenta(
        db,
        usuario.id,
        "Ahorro USD",
        Moneda.USD,
        entidad_id="galicia",
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    assert _pagar() == ERR_ELEGI_USD
