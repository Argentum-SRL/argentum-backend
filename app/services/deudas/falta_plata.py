"""
"¿Qué me conviene si me falta plata?" (7.1 T8a). Solo lee: compara, no pide ni anota nada.

Para un monto en pesos y un plazo, cuánto cuesta cada salida con lo que la app ya sabe (P2):
- Lo que tenés guardado: apartados de ahorro y billeteras de inversión en pesos. Sin interés; se
  dice lo que dejaría de rendir con la mejor tasa de plazo fijo de los últimos 30 días.
- Pedirle a alguien: sin interés; con fecha y anotado.
- Adelanto de sueldo: solo hasta el próximo cobro (calculo.plan_adelanto). Los bancos suelen dar
  hasta la mitad del sueldo (BBVA, Provincia, Nación: 30 a 50%).
- Descubierto: interés por los días (igual que costo_descubierto_mensual), si la persona tiene un
  banco que puede dejarla en negativo y no contestó que no. Solo hasta 3 meses.
- Préstamo: cuotas del plan (calculo.plan_prestamo), con el aviso del 35% (consejos_deudas).
- Tarjeta (pagar menos del total): no hay una tasa oficial por persona, así que no se inventa un
  número: se dice que suele costar más que un préstamo (iProfesional 08/2026: 70% a 110% por año)
  y va última.
Primero lo que no tiene interés, después de la más barata a la más cara, y al final lo que no
alcanza. Los prestamistas informales no aparecen.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera, EstadoBilletera
from app.models.deuda import TipoDeuda
from app.models.tarjeta_credito import TarjetaCredito
from app.models.tasa_entidad import TasaEntidad
from app.models.usuario import Moneda, Usuario
from app.services.compromisos_service import calcular_compromisos_mensuales
from app.services.consejos_deudas import TOPE_PESO_CUOTAS, peso_cuotas_pct
from app.services.definiciones_service import cond_apartado_de_ahorro, cond_billetera_inversion
from app.services.deudas import errores
from app.services.deudas.altas import proximo_cobro
from app.services.deudas.calculo import IVA_INTERES, plan_adelanto, plan_prestamo
from app.services.deudas.descubierto import NO, NO_SE, puede_tener_descubierto
from app.services.deudas.tasas import tasa_estimada
from app.services.ingreso_habitual_service import obtener_ingreso_habitual
from app.services.tarjeta_archivada_service import cond_tarjeta_que_cuenta
from app.services.tasas_service import (
    DIAS_VIGENCIA_PF,
    FUENTE_PF_ARGENTINADATOS,
    FUENTE_PF_BCRA,
)
from app.utils.fecha import hoy_argentina
from app.utils.formato import formatear_monto

CERO = Decimal("0.00")
# 0 = hasta el próximo cobro; el resto, meses.
PLAZOS = (0, 3, 6, 12)
# El descubierto es para salir del paso: con plazos más largos no se ofrece.
MESES_DESCUBIERTO = 3
PARTE_DEL_SUELDO = Decimal("0.5")
SIN_DATO = "Todavía no hay datos para estimar cuánto cuesta."


@dataclass(frozen=True)
class Salida:
    """Una forma de conseguir la plata: cuánto cuesta y qué hay que saber."""

    clave: str
    titulo: str
    texto: str
    costo: Optional[Decimal]
    cuota: Optional[Decimal]
    cuotas: Optional[int]
    alcanza: bool
    aviso: Optional[str] = None


@dataclass(frozen=True)
class Comparacion:
    monto: Decimal
    plazo: int
    hasta: date
    salidas: list[Salida]
    hay_dato: bool


def _plata(valor: Decimal) -> str:
    return formatear_monto(valor, Moneda.ARS, con_decimales=False)


def _interes(monto: Decimal, tna: Decimal, dias: int) -> Decimal:
    """Interés simple por los días, sin IVA."""
    return (monto * tna / 100 * dias / 365).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _guardado(db: Session, usuario: Usuario) -> Decimal:
    """Pesos en apartados de ahorro y billeteras de inversión activas."""
    total = db.execute(
        select(func.coalesce(func.sum(Billetera.saldo_actual), 0)).where(
            Billetera.usuario_id == usuario.id,
            Billetera.moneda == Moneda.ARS,
            Billetera.estado == EstadoBilletera.ACTIVA,
            Billetera.saldo_actual > 0,
            or_(cond_apartado_de_ahorro(), cond_billetera_inversion()),
        )
    ).scalar_one()
    return Decimal(str(total))


def _mejor_plazo_fijo(db: Session, hoy: date) -> Optional[Decimal]:
    tna = db.execute(
        select(func.max(TasaEntidad.tna)).where(
            TasaEntidad.fuente.in_([FUENTE_PF_ARGENTINADATOS, FUENTE_PF_BCRA]),
            TasaEntidad.fecha_dato >= hoy - timedelta(days=DIAS_VIGENCIA_PF),
            TasaEntidad.fecha_dato <= hoy,
        )
    ).scalar_one_or_none()
    return Decimal(str(tna)) if tna is not None else None


def _salida_guardado(db: Session, usuario: Usuario, monto: Decimal, dias: int, hoy: date) -> Optional[Salida]:
    guardado = _guardado(db, usuario)
    if guardado <= CERO:
        return None
    titulo = "Usar lo que tenés guardado"
    if guardado < monto:
        return Salida(
            "guardado", titulo,
            f"Tenés {_plata(guardado)}: no alcanza, pero usándolo te faltaría menos.",
            None, None, None, False,
        )
    texto = f"Tenés {_plata(guardado)}."
    tna = _mejor_plazo_fijo(db, hoy)
    if tna is not None:
        texto += f" Dejarías de ganar hasta {_plata(_interes(monto, tna, dias))}."
    return Salida("guardado", titulo, texto, CERO, None, None, True)


def _salida_adelanto(monto: Decimal, tna, ingreso: Optional[Decimal], hoy: date, cobro: date) -> Salida:
    titulo = "Adelanto de sueldo"
    if ingreso is not None and monto > ingreso * PARTE_DEL_SUELDO:
        tope = _plata(ingreso * PARTE_DEL_SUELDO)
        return Salida(
            "adelanto", titulo, f"Suelen dar hasta la mitad del sueldo: unos {tope}.",
            None, None, None, False,
        )
    texto = "Te lo descuentan entero del próximo sueldo. Lo da el banco donde cobrás."
    if tna is None:
        return Salida("adelanto", titulo, f"{texto} {SIN_DATO}", None, None, None, True)
    return Salida("adelanto", titulo, texto, plan_adelanto(monto, tna, hoy, cobro)[0].costo, None, None, True)


def _salida_descubierto(db: Session, usuario: Usuario, monto: Decimal, tna, dias: int) -> Optional[Salida]:
    cuentas = db.execute(
        select(Billetera).where(
            Billetera.usuario_id == usuario.id, Billetera.estado == EstadoBilletera.ACTIVA
        )
    ).scalars().all()
    if not any(puede_tener_descubierto(c) and c.descubierto not in (NO, NO_SE) for c in cuentas):
        return None
    titulo = "Quedar en negativo en el banco"
    texto = "Solo si tu banco te lo permite. Pagás por cada día que estés en negativo."
    if tna is None:
        return Salida("descubierto", titulo, f"{texto} {SIN_DATO}", None, None, None, True)
    interes = _interes(monto, tna, dias)
    costo = interes + (interes * IVA_INTERES).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Salida("descubierto", titulo, texto, costo, None, None, True)


def _salida_prestamo(monto: Decimal, tna, cuotas: int, ingreso, ya_paga: Decimal) -> Salida:
    titulo = "Préstamo de un banco o billetera"
    if tna is None:
        return Salida("prestamo", titulo, SIN_DATO, None, None, cuotas, True)
    plan = plan_prestamo(monto, cuotas, tna)
    cuota = plan[0].total
    texto = (
        f"Un solo pago de unos {_plata(cuota)}." if cuotas == 1
        else f"{cuotas} cuotas de unos {_plata(cuota)}."
    )
    pct = peso_cuotas_pct(ya_paga + cuota, ingreso)
    aviso = None
    if pct is not None and Decimal(pct) >= TOPE_PESO_CUOTAS:
        aviso = f"Las cuotas serían el {pct}% de lo que te entra. Lo recomendable es no pasar del 35%."
    return Salida(
        "prestamo", titulo, texto, sum((c.costo for c in plan), CERO), cuota, cuotas, True, aviso
    )


def me_falta_plata(
    db: Session, usuario: Usuario, monto: Decimal, plazo: int = 0, hoy: Optional[date] = None
) -> Comparacion:
    """Las salidas para ese monto y plazo, de la que menos cuesta a la que más."""
    hoy = hoy or hoy_argentina()
    if monto <= CERO:
        raise errores.ErrorDeuda(errores.MONTO_CERO)
    if plazo not in PLAZOS:
        raise errores.ErrorDeuda(errores.PLAZO_FUERA)
    cobro = proximo_cobro(db, usuario, hoy)
    dias = max((cobro - hoy).days, 1) if plazo == 0 else plazo * 30
    tna = tasa_estimada(db, TipoDeuda.PRESTAMO, hoy)
    ingreso = obtener_ingreso_habitual(db, usuario, hoy=hoy, moneda=Moneda.ARS).monto
    ingreso = Decimal(str(ingreso)) if ingreso is not None and ingreso > 0 else None
    compromisos = calcular_compromisos_mensuales(db, usuario, hoy=hoy, moneda=Moneda.ARS)

    salidas = [
        _salida_guardado(db, usuario, monto, dias, hoy),
        Salida(
            "persona", "Pedirle a alguien de confianza",
            "Acuerden una fecha para devolverla y anotalo: Argentum te avisa antes.",
            CERO, None, None, True,
        ),
        _salida_adelanto(monto, tna, ingreso, hoy, cobro) if plazo == 0 else None,
        _salida_descubierto(db, usuario, monto, tna, dias) if plazo <= MESES_DESCUBIERTO else None,
        _salida_prestamo(monto, tna, max(plazo, 1), ingreso, compromisos.cuotas + compromisos.prestamos),
    ]
    con_tarjeta = db.execute(
        select(func.count(TarjetaCredito.id)).where(
            TarjetaCredito.usuario_id == usuario.id, cond_tarjeta_que_cuenta()
        )
    ).scalar_one()
    if con_tarjeta:
        salidas.append(Salida(
            "tarjeta", "Pagar menos del total de la tarjeta",
            "Suele costar más que un préstamo: dejalo para lo último.", None, None, None, True,
        ))
    # Orden estable: lo que alcanza primero; sin costo conocido, al final de las que alcanzan.
    lista = [s for s in salidas if s is not None]
    lista.sort(key=lambda s: (not s.alcanza, s.costo is None, s.costo or CERO))
    return Comparacion(
        monto=monto, plazo=plazo, hasta=cobro if plazo == 0 else hoy + timedelta(days=dias),
        salidas=lista, hay_dato=tna is not None,
    )
