"""Pruebas de V3c: plazo fijo en la carga y nombre visible de las cuentas."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy.orm import Session

from app.models.billetera import (
    Billetera,
    ModalidadPlazoFijo,
    PropositoApartado,
    TipoCuenta,
)
from app.models.transaccion import MetodoPago, TipoTransaccion
from app.models.usuario import Moneda
from app.schemas.movimiento_meta import MovimientoMetaCreate
from app.schemas.suscripcion import SuscripcionCreate, SuscripcionUpdate
from app.schemas.tarjeta_credito import TarjetaCreditoCreate
from app.schemas.transaccion import TransaccionCreate
from app.schemas.transferencia_interna import TransferenciaInternaCreate
from app.services import (
    meta_service,
    plazo_fijo_service,
    rendimiento_billetera_service,
    suscripcion_service,
    tarjeta_service,
    transaccion_service,
    transferencia_service,
)
from app.models.movimiento_meta import TipoMovimientoMeta
from app.models.tarjeta_credito import RedTarjeta
from app.schemas.meta import MetaCreate
from app.utils.fecha import TZ_ARGENTINA, hoy_argentina
from tests import test_vc3b_pases_meta as base_vc3b
from tests.test_vc3b_pases_meta import (
    _cliente_con_usuario,
    _crear_usuario,
    _mensaje_error,
    _snapshot,
)

# Fixtures de V3b: base SQLite en memoria y prohibición de internet (autouse)
db_sqlite = base_vc3b.db_sqlite
_prohibir_red_dolar = base_vc3b._prohibir_red_dolar

TXT_PF = "Un plazo fijo no recibe ni manda plata hasta que vence."
TXT_INTERES = "El interés de un plazo fijo se cobra cuando vence."


def _cuenta(db: Session, usuario_id, nombre: str, minuto: int, **extra) -> Billetera:
    """Crea una cuenta de prueba con saldo y la deja guardada."""
    hoy = hoy_argentina()
    saldo = extra.pop("saldo", Decimal("100000.00"))
    b = Billetera(
        usuario_id=usuario_id,
        nombre=nombre,
        moneda=extra.pop("moneda", Moneda.ARS),
        saldo_inicial=saldo,
        saldo_actual=saldo,
        entidad_id=extra.pop("entidad_id", "galicia"),
        tipo_cuenta=extra.pop("tipo_cuenta", TipoCuenta.DIA_A_DIA),
        fecha_creacion=datetime.combine(hoy, time(10, minuto), tzinfo=TZ_ARGENTINA),
        **extra,
    )
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def _plazo_fijo(db: Session, usuario_id, nombre: str, minuto: int, vencido: bool) -> Billetera:
    """Crea un plazo fijo de 100.000 al 30 %; vencido=True lo hace vencer ayer."""
    hoy = hoy_argentina()
    if vencido:
        constitucion, vencimiento = hoy - timedelta(days=31), hoy - timedelta(days=1)
    else:
        constitucion, vencimiento = hoy - timedelta(days=10), hoy + timedelta(days=20)
    return _cuenta(
        db,
        usuario_id,
        nombre,
        minuto,
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
        tna=Decimal("30.00"),
        pf_monto=Decimal("100000.00"),
        pf_fecha_constitucion=constitucion,
        pf_fecha_vencimiento=vencimiento,
        pf_modalidad=ModalidadPlazoFijo.TRADICIONAL,
    )


@pytest.fixture
def esc(db_sqlite: Session) -> dict:
    """P1 con Galicia, Reserva (apartado), un plazo fijo vigente y uno vencido."""
    p1 = _crear_usuario(db_sqlite, "vc3c")
    galicia = _cuenta(db_sqlite, p1.id, "Galicia", 0)
    reserva = _cuenta(
        db_sqlite,
        p1.id,
        "Reserva",
        1,
        saldo=Decimal("30000.00"),
        tipo_cuenta=TipoCuenta.APARTADO,
        proposito_apartado=PropositoApartado.AHORRO,
    )
    pf = _plazo_fijo(db_sqlite, p1.id, "Plazo fijo", 2, vencido=False)
    pf_vencido = _plazo_fijo(db_sqlite, p1.id, "PF vencido", 3, vencido=True)
    return {
        "db": db_sqlite,
        "p1": p1,
        "galicia": galicia,
        "reserva": reserva,
        "pf": pf,
        "pf_vencido": pf_vencido,
    }


def _rechaza_sin_guardar(db: Session, funcion, texto: str) -> None:
    """Corre la función, espera 400 con el texto exacto y que no se guarde nada."""
    antes = _snapshot(db)
    with pytest.raises(HTTPException) as exc:
        funcion()
    assert exc.value.status_code == 400
    assert exc.value.detail == texto
    db.rollback()
    assert _snapshot(db) == antes


def test_pc1_control_puro_de_plazo_fijo(esc):
    """PC.1: plazo_fijo_vencido y controlar_plazo_fijo según la fecha y el sentido."""
    hoy = hoy_argentina()
    pf, pf_v, galicia = esc["pf"], esc["pf_vencido"], esc["galicia"]
    assert plazo_fijo_service.plazo_fijo_vencido(pf, hoy) is False
    assert plazo_fijo_service.plazo_fijo_vencido(pf_v, hoy) is True
    assert plazo_fijo_service.plazo_fijo_vencido(galicia, hoy) is False
    # El día del vencimiento ya cuenta como vencido
    assert plazo_fijo_service.plazo_fijo_vencido(pf, pf.pf_fecha_vencimiento) is True

    plazo_fijo_service.controlar_plazo_fijo(galicia)
    plazo_fijo_service.controlar_plazo_fijo(pf_v, puede_salir_vencido=True, hoy=hoy)
    for args in (
        (pf, {}),
        (pf_v, {}),
        (pf, {"puede_salir_vencido": True, "hoy": hoy}),
        (pf_v, {"puede_salir_vencido": True}),
    ):
        with pytest.raises(HTTPException) as exc:
            plazo_fijo_service.controlar_plazo_fijo(args[0], **args[1])
        assert exc.value.status_code == 400
        assert exc.value.detail == TXT_PF


def test_pc2_transferencias_con_plazo_fijo(esc):
    """PC.2: un plazo fijo no recibe pases; solo manda plata si ya venció."""
    db, p1 = esc["db"], esc["p1"]
    hoy = hoy_argentina()
    galicia, pf, pf_v = esc["galicia"], esc["pf"], esc["pf_vencido"]

    def _tr(origen, destino):
        return lambda: transferencia_service.crear_transferencia(
            db,
            p1.id,
            TransferenciaInternaCreate(
                billetera_origen_id=origen.id,
                billetera_destino_id=destino.id,
                monto=Decimal("1000.00"),
                moneda=Moneda.ARS,
                fecha=hoy,
            ),
        )

    _rechaza_sin_guardar(db, _tr(galicia, pf), TXT_PF)
    _rechaza_sin_guardar(db, _tr(pf, galicia), TXT_PF)
    _rechaza_sin_guardar(db, _tr(galicia, pf_v), TXT_PF)

    # Vencido: la plata puede salir a otra cuenta
    _tr(pf_v, galicia)()
    db.refresh(pf_v)
    db.refresh(galicia)
    assert Decimal(str(pf_v.saldo_actual)) == Decimal("99000.00")
    assert Decimal(str(galicia.saldo_actual)) == Decimal("101000.00")

    # La misma regla por la API: 400 con el texto en el formato estándar
    client = _cliente_con_usuario(db, p1)
    resp = client.post(
        "/transferencias",
        json={
            "billetera_origen_id": str(galicia.id),
            "billetera_destino_id": str(pf.id),
            "monto": "500.00",
            "moneda": "ARS",
            "fecha": hoy.isoformat(),
        },
    )
    assert resp.status_code == 400, resp.text
    assert _mensaje_error(resp) == TXT_PF


def test_pc3_gastos_e_ingresos_en_plazo_fijo(esc):
    """PC.3: no se carga un gasto ni un ingreso en un plazo fijo, vigente o vencido."""
    db, p1 = esc["db"], esc["p1"]
    hoy = hoy_argentina()
    for cuenta in (esc["pf"], esc["pf_vencido"]):
        for tipo, metodo in (
            (TipoTransaccion.EGRESO, MetodoPago.TRANSFERENCIA),
            (TipoTransaccion.INGRESO, MetodoPago.TRANSFERENCIA),
        ):
            data = TransaccionCreate(
                tipo=tipo,
                monto=Decimal("1000.00"),
                moneda=Moneda.ARS,
                fecha=hoy,
                descripcion="Prueba",
                categoria_id=uuid.uuid4(),
                metodo_pago=metodo,
                billetera_id=cuenta.id,
            )
            _rechaza_sin_guardar(
                db,
                lambda d=data: transaccion_service.crear_transaccion(db, p1.id, d),
                TXT_PF,
            )


def test_pc4_suscripcion_tarjeta_y_meta_con_plazo_fijo(esc):
    """PC.4: suscripción, tarjeta y aporte a meta no pueden usar un plazo fijo."""
    db, p1, pf = esc["db"], esc["p1"], esc["pf"]
    hoy = hoy_argentina()

    sus = SuscripcionCreate(
        nombre="Música",
        frecuencia="mensual",
        proximo_cobro=hoy + timedelta(days=5),
        billetera_id=pf.id,
        monto=Decimal("5000.00"),
        moneda="ARS",
    )
    _rechaza_sin_guardar(
        db, lambda: suscripcion_service.crear_suscripcion(db, p1.id, sus), TXT_PF
    )

    # Una suscripción en Galicia no se puede pasar al plazo fijo
    sus_ok = suscripcion_service.crear_suscripcion(
        db,
        p1.id,
        SuscripcionCreate(
            nombre="Video",
            frecuencia="mensual",
            proximo_cobro=hoy + timedelta(days=5),
            billetera_id=esc["galicia"].id,
            monto=Decimal("4000.00"),
            moneda="ARS",
        ),
    )
    _rechaza_sin_guardar(
        db,
        lambda: suscripcion_service.actualizar_suscripcion(
            db, p1.id, sus_ok.id, SuscripcionUpdate(billetera_id=pf.id)
        ),
        TXT_PF,
    )

    tarjeta = TarjetaCreditoCreate(
        nombre="Visa",
        red=RedTarjeta.VISA,
        billetera_id=pf.id,
        proximo_cierre=hoy + timedelta(days=10),
        proximo_vencimiento=hoy + timedelta(days=20),
    )
    _rechaza_sin_guardar(
        db, lambda: tarjeta_service.crear_tarjeta(db, p1.id, tarjeta), TXT_PF
    )

    meta = meta_service.crear_meta(
        db,
        p1.id,
        MetaCreate(nombre="Moto", monto_objetivo=Decimal("50000.00"), moneda=Moneda.ARS),
    )
    aporte = MovimientoMetaCreate(
        tipo=TipoMovimientoMeta.APORTE,
        monto=Decimal("1000.00"),
        moneda_movimiento=Moneda.ARS,
        billetera_id=pf.id,
        fecha=hoy,
    )
    _rechaza_sin_guardar(
        db,
        lambda: meta_service.registrar_movimiento(db, p1.id, meta.id, aporte),
        TXT_PF,
    )


def test_pc5_rendimiento_de_plazo_fijo_solo_al_vencer(esc):
    """PC.5: el interés de un plazo fijo se confirma recién cuando vence."""
    db, p1 = esc["db"], esc["p1"]
    pf, pf_v = esc["pf"], esc["pf_vencido"]

    antes = _snapshot(db)
    with pytest.raises(HTTPException) as exc:
        rendimiento_billetera_service.confirmar_rendimiento(
            db, p1.id, pf.id, monto=Decimal("2000.00")
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == TXT_INTERES
    db.rollback()
    assert _snapshot(db) == antes

    b = rendimiento_billetera_service.confirmar_rendimiento(
        db, p1.id, pf_v.id, monto=Decimal("2465.75")
    )
    assert Decimal(str(b.saldo_actual)) == Decimal("102465.75")

    # Una inversión que no es plazo fijo sigue igual que siempre
    iol = _cuenta(
        db,
        p1.id,
        "IOL",
        4,
        entidad_id="iol",
        es_inversion=True,
        tipo_cuenta=TipoCuenta.INVERSION,
    )
    b = rendimiento_billetera_service.confirmar_rendimiento(
        db, p1.id, iol.id, monto=Decimal("100.00")
    )
    assert Decimal(str(b.saldo_actual)) == Decimal("100100.00")


def test_pc6_nombre_visible_en_movimientos(esc):
    """PC.6: la lista de movimientos muestra el nombre visible de cada cuenta."""
    db, p1 = esc["db"], esc["p1"]
    galicia, reserva = esc["galicia"], esc["reserva"]
    assert reserva.nombre_visible == "Galicia · Reserva"
    transferencia_service.crear_transferencia(
        db,
        p1.id,
        TransferenciaInternaCreate(
            billetera_origen_id=galicia.id,
            billetera_destino_id=reserva.id,
            monto=Decimal("1000.00"),
            moneda=Moneda.ARS,
            fecha=hoy_argentina(),
        ),
    )
    client = _cliente_con_usuario(db, p1)

    resp = client.get("/movimientos", params={"modo": "general"})
    assert resp.status_code == 200, resp.text
    items = [
        m for m in resp.json()["items"]
        if m.get("billetera_destino_nombre") is not None
    ]
    assert len(items) == 1
    assert items[0]["billetera_nombre"] == "Galicia"
    assert items[0]["billetera_destino_nombre"] == "Galicia · Reserva"

    resp = client.get(
        "/movimientos", params={"modo": "billetera", "billetera_id": str(reserva.id)}
    )
    assert resp.status_code == 200, resp.text
    nombres = {m["billetera_nombre"] for m in resp.json()["items"]}
    assert nombres == {"Galicia · Reserva"}

