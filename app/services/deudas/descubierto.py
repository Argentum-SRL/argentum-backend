"""
Descubierto y saldos negativos (7.1 T3).

Regla de producto (base de conocimiento, sección F, y P1): ninguna billetera se frena por
quedar en negativo. Cuando una billetera queda en negativo:
- Si es una cuenta de banco en pesos de uso diario, se hace una sola pregunta: "¿Tu banco te
  deja quedar en negativo?" (Sí / No / No sé). La respuesta queda en billeteras.descubierto.
- Sí: es descubierto. Lo usado (el saldo negativo) va a Debés como una deuda de tipo
  descubierto atada a esa billetera, con el costo estimado de un mes (tasa de préstamos
  personales del BCRA, decisión A del 17/12; calculo.costo_descubierto_mensual), marcado
  "estimado". La deuda no tiene movimientos: lo usado sigue al saldo de la billetera y baja solo
  cuando entra plata (resumen.py lo calcula; se cambia solo desde la billetera).
- No o No sé: aviso suave de que seguramente falta anotar algo.
- Efectivo, billeteras virtuales, cuentas en dólares, apartados e inversiones nunca tienen
  descubierto (el BCRA no permite saldo deudor en caja de ahorro, cuenta sueldo ni cuentas de
  pago; los bancos no prestan dólares a quien cobra en pesos): solo el aviso.
La persona nunca carga una tasa ni un límite (P2). Este módulo no mueve plata.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import entidad_de_billetera
from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.deuda import (
    Deuda,
    EstadoDeuda,
    OrigenTasaDeuda,
    SentidoDeuda,
    TipoDeuda,
)
from app.models.usuario import Moneda
from app.services.deudas import errores
from app.services.deudas.calculo import costo_descubierto_mensual
from app.services.deudas.tasas import tasa_estimada
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

CERO = Decimal("0.00")

SI, NO, NO_SE = "si", "no", "no_se"
RESPUESTAS = (SI, NO, NO_SE)

# Qué le pasa a una billetera con su saldo (estado de CuentaDescubierto).
PREGUNTA = "pregunta"  # en negativo, puede ser descubierto y no contestó
DESCUBIERTO = "descubierto"  # contestó Sí (en negativo o no)
FALTA_ANOTAR = "falta_anotar"  # en negativo y no es descubierto
AL_DIA = "al_dia"  # sin negativo y sin descubierto

TEXTO_PREGUNTA = "¿Tu banco te deja quedar en negativo?"

# Billeteras virtuales, cuentas de pago y de inversión del catálogo (app/core/entidades.py): no
# dan descubierto. Un banco del catálogo o una cuenta sin entidad conocida sí puede tenerlo.
ENTIDADES_SIN_DESCUBIERTO = frozenset({
    "mercadopago", "uala", "naranjax", "personalpay", "prex", "paypal", "cocos", "arq",
    "astropay", "lemon", "cuentadni", "balanz", "iol",
})


@dataclass(frozen=True)
class CuentaDescubierto:
    """Cómo está una billetera con respecto al negativo y al descubierto."""

    billetera_id: UUID
    nombre: str
    moneda: str
    saldo: Decimal
    estado: str
    respuesta: Optional[str]
    puede_tener_descubierto: bool
    deuda_id: Optional[UUID]
    usado: Decimal
    tna: Optional[Decimal]
    costo_mensual: Optional[Decimal]
    es_estimado: bool
    texto: str


def _valor(enum_o_texto) -> str:
    return enum_o_texto.value if hasattr(enum_o_texto, "value") else str(enum_o_texto)


def puede_tener_descubierto(billetera: Billetera) -> bool:
    """Cuenta de banco en pesos, de uso diario, activa y que no es efectivo."""
    return (
        _valor(billetera.estado) == EstadoBilletera.ACTIVA.value
        and not billetera.es_efectivo
        and _valor(billetera.tipo_cuenta) == TipoCuenta.DIA_A_DIA.value
        and _valor(billetera.moneda) == Moneda.ARS.value
        and entidad_de_billetera(billetera) not in ENTIDADES_SIN_DESCUBIERTO
    )


def usado_de(billetera: Optional[Billetera]) -> Decimal:
    """Lo usado del descubierto: el saldo negativo de una billetera que puede tenerlo."""
    if billetera is None or not puede_tener_descubierto(billetera):
        return CERO
    saldo = Decimal(str(billetera.saldo_actual or 0))
    return -saldo if saldo < 0 else CERO


def _nombre(billetera: Billetera) -> str:
    return (billetera.nombre_visible or billetera.nombre or "").strip()[:120]


def _plata(valor: Decimal, moneda) -> str:
    return formatear_monto(valor, moneda, con_decimales=False)


def _texto(estado: str, nombre: str, saldo: Decimal, moneda, usado: Decimal, costo) -> str:
    if estado == PREGUNTA:
        return f"{nombre} quedó en {_plata(saldo, moneda)}.\n{TEXTO_PREGUNTA}"
    if estado == FALTA_ANOTAR:
        return f"{nombre} quedó en {_plata(saldo, moneda)}: seguramente falta anotar algo."
    if estado == DESCUBIERTO:
        if usado <= CERO:
            return f"{nombre} tiene descubierto y hoy no lo estás usando."
        linea = f"Estás usando {_plata(usado, moneda)} del descubierto de {nombre}."
        if costo is None:
            return f"{linea}\nTodavía no hay datos para estimar cuánto cuesta."
        return f"{linea}\nTe cuesta unos {_plata(costo, moneda)} por mes (estimado)."
    return f"{nombre} no está en negativo."


def _descubierto_activo(db: Session, billetera: Billetera) -> Optional[Deuda]:
    return db.execute(
        select(Deuda).where(
            Deuda.usuario_id == billetera.usuario_id,
            Deuda.billetera_id == billetera.id,
            Deuda.tipo == TipoDeuda.DESCUBIERTO,
            Deuda.estado == EstadoDeuda.ACTIVA,
        )
    ).scalar_one_or_none()


def estado_de_cuenta(db: Session, billetera: Billetera) -> CuentaDescubierto:
    """Cómo está la billetera hoy: pregunta, descubierto, falta anotar o al día."""
    saldo = Decimal(str(billetera.saldo_actual or 0))
    puede = puede_tener_descubierto(billetera)
    deuda = _descubierto_activo(db, billetera) if puede else None
    respuesta = billetera.descubierto
    if deuda is not None:
        estado = DESCUBIERTO
    elif saldo >= 0:
        estado = AL_DIA
    elif puede and respuesta is None:
        estado = PREGUNTA
    else:
        estado = FALTA_ANOTAR
    usado = usado_de(billetera) if deuda is not None else CERO
    tna = deuda.tna if deuda is not None else None
    costo = costo_descubierto_mensual(usado, tna) if deuda is not None else None
    nombre = _nombre(billetera)
    return CuentaDescubierto(
        billetera_id=billetera.id,
        nombre=nombre,
        moneda=_valor(billetera.moneda),
        saldo=saldo,
        estado=estado,
        respuesta=respuesta,
        puede_tener_descubierto=puede,
        deuda_id=deuda.id if deuda is not None else None,
        usado=usado,
        tna=tna,
        costo_mensual=costo,
        es_estimado=deuda is not None,
        texto=_texto(estado, nombre, saldo, billetera.moneda, usado, costo),
    )


def obtener_billetera(db: Session, usuario_id: UUID, billetera_id: UUID) -> Billetera:
    """La billetera de la persona; 404 si no existe o es de otra persona."""
    billetera = db.execute(
        select(Billetera).where(Billetera.id == billetera_id, Billetera.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if billetera is None:
        raise errores.ErrorDeuda(errores.NO_EXISTE_CUENTA, 404)
    return billetera


def saldos_negativos(db: Session, usuario_id: UUID) -> list[CuentaDescubierto]:
    """Las billeteras activas en negativo, con lo que corresponde a cada una. Solo lee."""
    billeteras = db.execute(
        select(Billetera)
        .where(
            Billetera.usuario_id == usuario_id,
            Billetera.estado == EstadoBilletera.ACTIVA,
            Billetera.saldo_actual < 0,
        )
        .order_by(Billetera.nombre, Billetera.id)
    ).scalars().all()
    return [estado_de_cuenta(db, b) for b in billeteras]


def responder(
    db: Session,
    usuario_id: UUID,
    billetera_id: UUID,
    respuesta: str,
    hoy: Optional[date] = None,
) -> CuentaDescubierto:
    """
    Guarda la respuesta a "¿Tu banco te deja quedar en negativo?". Sí anota el descubierto en
    Debés (si no estaba); No o No sé lo saca (no tiene movimientos: no mueve plata). Se puede
    contestar o cambiar en cualquier momento, aunque la billetera no esté en negativo.
    """
    hoy = hoy or hoy_argentina()
    if respuesta not in RESPUESTAS:
        raise errores.ErrorDeuda(errores.FALTA_RESPUESTA)
    billetera = obtener_billetera(db, usuario_id, billetera_id)
    if _valor(billetera.estado) == EstadoBilletera.ARCHIVADA.value:
        raise errores.ErrorDeuda(errores.CUENTA_ARCHIVADA)
    if not puede_tener_descubierto(billetera):
        raise errores.ErrorDeuda(errores.SOLO_BANCO_DESCUBIERTO)
    billetera.descubierto = respuesta
    deuda = _descubierto_activo(db, billetera)
    if respuesta == SI and deuda is None:
        tna = tasa_estimada(db, TipoDeuda.DESCUBIERTO, hoy)
        db.add(Deuda(
            usuario_id=usuario_id,
            sentido=SentidoDeuda.DEBES,
            tipo=TipoDeuda.DESCUBIERTO,
            estado=EstadoDeuda.ACTIVA,
            nombre=_nombre(billetera),
            entidad_id=entidad_de_billetera(billetera),
            moneda=Moneda.ARS,
            billetera_id=billetera.id,
            tna=tna,
            origen_tasa=OrigenTasaDeuda.ESTIMADA if tna is not None else None,
            fecha_inicio=hoy,
        ))
    elif respuesta != SI and deuda is not None:
        db.delete(deuda)
    db.flush()
    return estado_de_cuenta(db, billetera)


def frenar_si_es_descubierto(deuda: Deuda) -> None:
    """El descubierto sigue al saldo de la billetera: no se paga, cancela ni borra desde Deudas."""
    if deuda.tipo == TipoDeuda.DESCUBIERTO:
        raise errores.ErrorDeuda(errores.DESCUBIERTO_SOLO_CUENTA)
