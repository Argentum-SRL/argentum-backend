"""
Módulo Unificado de Definiciones Financieras de Argentum.
Ubicación: app/services/definiciones_service.py

PROPÓSITO Y RESPALDO CONCEPTUAL:
Establece UN SOLO criterio determinístico y universal para definir qué es gasto,
qué es ingreso y qué períodos temporales rigen en todas las pantallas (Dashboard,
Presupuestos, Análisis Financiero, Notificaciones, Transacciones) y en WhatsApp.

RESPALDO METODOLÓGICO (cuándo sale la plata; regla del 23/12/2026):
1. Lo comprado con tarjeta de crédito, en uno o en varios pagos, cuenta como gasto cuando
   vence su resumen, o el día que ese resumen termina de pagarse entero si es antes. Hasta ese
   día la compra en un pago se ve en Transacciones el día que se hizo, sin sumar.
2. El pago posterior del resumen de tarjeta de crédito es una transferencia patrimonial
   o movimiento entre cuentas (cancelación de pasivo financiero mediante activos líquidos
   a la vista), por lo que NO constituye un nuevo gasto de consumo (evitando doble cómputo).
3. Se elimina cualquier heurística basada en adivinar palabras en la descripción.
   Todo egreso operativo que no esté taxativamente excluido es gasto de consumo
   (por ejemplo, los préstamos bancarios pasan a ser gasto en lugar de ser ignorados).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Iterable, Optional, Set
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

from app.models.billetera import Billetera, PropositoApartado, TipoCuenta
from app.models.categoria import Categoria
from app.models.deuda import (
    ROL_COBRADO,
    ROL_DEVUELTO,
    ROL_PEDIDO,
    ROL_PRESTADO,
    ROLES_CAPITAL,
    ROLES_RESULTADO,
    MovimientoDeuda,
    TipoMovimientoDeuda,
)
from app.models.division import PASE_PERDON, AnotacionDivision, PaseDivision
from app.models.grupo_cuotas import EstadoGrupoCuotas, GrupoCuotas
from app.models.subcategoria import Subcategoria
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    TipoTransaccion,
    Transaccion,
)
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.utils.fecha import hoy_argentina


# ==============================================================================
# 4.0 NATURALEZA DE MOVIMIENTOS Y BILLETERAS DE INVERSIÓN (FUENTE ÚNICA)
# ==============================================================================

class Naturaleza(str, Enum):
    """Clasificación única de qué clase de movimiento es una fila."""

    EGRESO = "egreso"
    INGRESO = "ingreso"
    PADRE_CUOTAS = "padre_cuotas"
    CUOTA_HIJA = "cuota_hija"
    REINTEGRO = "reintegro"
    DEVOLUCION_PARTE = "devolucion_parte"
    CARGO_DE_PAGO = "cargo_de_pago"
    PAGO_RESUMEN = "pago_resumen"
    APORTE_META = "aporte_meta"
    RETIRO_META = "retiro_meta"
    COBRO_SUSCRIPCION = "cobro_suscripcion"
    TRANSFERENCIA = "transferencia"
    # Deudas (7.1 T0): mueven plata pero no son gasto ni ingreso.
    PEDIDO_PRESTADO = "pedido_prestado"  # te prestaron
    DEVOLUCION_DEUDA = "devolucion_deuda"  # devolviste lo que debías
    PRESTADO = "prestado"  # prestaste
    COBRO_DEUDA = "cobro_deuda"  # te devolvieron lo que te debían


# Rol de la transacción en su deuda -> naturaleza (solo la parte de la deuda; el costo y el
# perdón siguen siendo egreso o ingreso y cuentan como gasto o ingreso).
_NATURALEZA_POR_ROL = {
    ROL_PEDIDO: Naturaleza.PEDIDO_PRESTADO,
    ROL_DEVUELTO: Naturaleza.DEVOLUCION_DEUDA,
    ROL_PRESTADO: Naturaleza.PRESTADO,
    ROL_COBRADO: Naturaleza.COBRO_DEUDA,
}


def es_parte_de_deuda(tx: Any) -> bool:
    """Indica si la fila es la parte de una deuda (pedido, devuelto, prestado o cobrado)."""
    return getattr(tx, "rol_deuda", None) in ROLES_CAPITAL


def cond_no_es_parte_de_deuda() -> BooleanClauseList:
    """Condición SQLAlchemy: la fila no es la parte de una deuda (puede ser costo o perdón)."""
    return or_(
        Transaccion.rol_deuda.is_(None),
        Transaccion.rol_deuda.in_(ROLES_RESULTADO),
    )


def _tipo_movimiento_valor(tx: Any) -> str:
    """Devuelve 'ingreso' o 'egreso' en minúsculas según el tipo del movimiento."""
    if not hasattr(tx, "tipo") or tx.tipo is None:
        return ""
    tipo = tx.tipo
    return tipo.value if hasattr(tipo, "value") else str(tipo)


def naturaleza(tx: Any) -> Naturaleza:
    """
    Devuelve la naturaleza única de un movimiento siguiendo el orden de prioridad:
    1. TransferenciaInterna -> TRANSFERENCIA
    2. es_padre_cuotas -> PADRE_CUOTAS
    3. es_cuota_hija -> CUOTA_HIJA
    4. reintegro_de_id no vacío -> DEVOLUCION_PARTE (si tipo_espejo == 'parte') o REINTEGRO
    5. pago_origen_id no vacío -> CARGO_DE_PAGO
    6. pago_resumen_vencimiento no vacío -> PAGO_RESUMEN
    7. movimiento_meta_id no vacío -> APORTE_META (egreso) o RETIRO_META (ingreso)
    8. suscripcion_id no vacío -> COBRO_SUSCRIPCION
    8b. rol_deuda de la parte de una deuda -> PEDIDO_PRESTADO, DEVOLUCION_DEUDA, PRESTADO
        o COBRO_DEUDA (7.1 T0; costo y perdón siguen al punto 9)
    9. tipo egreso -> EGRESO; ingreso -> INGRESO
    """
    if isinstance(tx, TransferenciaInterna):
        return Naturaleza.TRANSFERENCIA
    if hasattr(tx, "es_padre_cuotas") and bool(tx.es_padre_cuotas):
        return Naturaleza.PADRE_CUOTAS
    if hasattr(tx, "es_cuota_hija") and bool(tx.es_cuota_hija):
        return Naturaleza.CUOTA_HIJA
    if hasattr(tx, "reintegro_de_id") and tx.reintegro_de_id is not None:
        if hasattr(tx, "tipo_espejo") and tx.tipo_espejo == "parte":
            return Naturaleza.DEVOLUCION_PARTE
        return Naturaleza.REINTEGRO
    if hasattr(tx, "pago_origen_id") and tx.pago_origen_id is not None:
        return Naturaleza.CARGO_DE_PAGO
    if hasattr(tx, "pago_resumen_vencimiento") and tx.pago_resumen_vencimiento is not None:
        return Naturaleza.PAGO_RESUMEN
    if hasattr(tx, "movimiento_meta_id") and tx.movimiento_meta_id is not None:
        if _tipo_movimiento_valor(tx) == "ingreso":
            return Naturaleza.RETIRO_META
        return Naturaleza.APORTE_META
    if hasattr(tx, "suscripcion_id") and tx.suscripcion_id is not None:
        return Naturaleza.COBRO_SUSCRIPCION
    rol = getattr(tx, "rol_deuda", None)
    if rol in _NATURALEZA_POR_ROL:
        return _NATURALEZA_POR_ROL[rol]
    if _tipo_movimiento_valor(tx) == "ingreso":
        return Naturaleza.INGRESO
    return Naturaleza.EGRESO


def es_espejo(tx: Any) -> bool:
    """Indica si una fila es espejo de reintegro o devolución (reintegro_de_id no vacío)."""
    return hasattr(tx, "reintegro_de_id") and tx.reintegro_de_id is not None


def compra_del_espejo(tx: Any) -> Optional[UUID]:
    """Compra a la que pertenece un reintegro o devolución; None si no es un espejo."""
    return tx.reintegro_de_id if es_espejo(tx) else None


def es_devolucion_parte(tx: Any) -> bool:
    """Indica si una fila es espejo de devolución parcial ('parte')."""
    return es_espejo(tx) and hasattr(tx, "tipo_espejo") and tx.tipo_espejo == "parte"


def es_parte_de_ingreso(tx: Any) -> bool:
    """La parte de un ingreso que era de un grupo (7.14 D2): una fila de ingreso en negativo."""
    tipo = getattr(tx, "tipo", None)
    return es_devolucion_parte(tx) and getattr(tipo, "value", tipo) == "ingreso"


def partes_por_ingreso(txs: Iterable[Any]) -> dict[UUID, Decimal]:
    """Cuánto de cada ingreso era de un grupo, según las partes que hay en `txs`."""
    partes: dict[UUID, Decimal] = {}
    for tx in txs:
        if es_parte_de_ingreso(tx):
            madre = tx.reintegro_de_id
            partes[madre] = partes.get(madre, Decimal("0")) + abs(tx.monto)
    return partes


def cond_espejo_de(transaccion_id: UUID) -> BinaryExpression:
    """Los espejos (reintegros y partes devueltas) de una compra."""
    return Transaccion.reintegro_de_id == transaccion_id


def cond_parte_de(transaccion_id: UUID) -> BooleanClauseList:
    """Las partes devueltas de una compra (sin sus cuotas hijas)."""
    return and_(
        Transaccion.reintegro_de_id == transaccion_id,
        Transaccion.tipo_espejo == "parte",
        Transaccion.es_cuota_hija.is_(False),
    )


def cond_reintegro_de(transaccion_id: UUID) -> BooleanClauseList:
    """El reintegro de una compra (los espejos viejos no tienen tipo)."""
    return and_(
        Transaccion.reintegro_de_id == transaccion_id,
        or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
    )


# ------------------------------------------------------------------------------
# Tabla de reglas de cuentas (fase_vc2a_plata_para_gastar):
#   - MOVIMIENTOS (es gasto o ingreso)       -> operativa
#   - PLATA PARA GASTAR (libre, fin de mes)  -> plata_para_gastar
#   - ELEGIR CUENTA SOLO (automático)        -> cuenta_automatica
#   - AHORROS (¿Me lo puedo permitir?)       -> inversión + apartado_de_ahorro
# ------------------------------------------------------------------------------


def _valor_enum_o_texto(val: Any) -> Optional[str]:
    """Devuelve el valor en texto de un enum o cadena, o None si está vacío."""
    if val is None:
        return None
    return val.value if hasattr(val, "value") else str(val)


def es_billetera_de_inversion(b: Any) -> bool:
    """Puerta única en memoria para saber si una cuenta es de inversión."""
    if b is None:
        return False
    tipo = _valor_enum_o_texto(getattr(b, "tipo_cuenta", None))
    if tipo is not None:
        return tipo == TipoCuenta.INVERSION.value
    return bool(getattr(b, "es_inversion", False))


def cond_billetera_inversion() -> BinaryExpression:
    """Condición SQLAlchemy para cuentas de inversión."""
    return Billetera.tipo_cuenta == TipoCuenta.INVERSION


def cond_billetera_operativa() -> BinaryExpression:
    """Condición SQLAlchemy para cuentas no de inversión (uso en reglas de movimientos)."""
    return Billetera.tipo_cuenta != TipoCuenta.INVERSION


def es_apartado(b: Any) -> bool:
    """Indica en memoria si la cuenta es un apartado (para qué es lo deduce la app, D-AP)."""
    if b is None:
        return False
    return _valor_enum_o_texto(getattr(b, "tipo_cuenta", None)) == TipoCuenta.APARTADO.value


def es_apartado_de_ahorro(b: Any) -> bool:
    """Indica en memoria si la cuenta es un apartado con propósito de ahorro."""
    if b is None:
        return False
    tipo = _valor_enum_o_texto(getattr(b, "tipo_cuenta", None))
    if tipo != TipoCuenta.APARTADO.value:
        return False
    proposito = _valor_enum_o_texto(getattr(b, "proposito_apartado", None))
    return proposito == PropositoApartado.AHORRO.value


def cond_apartado_de_ahorro() -> BooleanClauseList:
    """Condición SQLAlchemy para apartados destinados a ahorro."""
    return and_(
        Billetera.tipo_cuenta == TipoCuenta.APARTADO,
        Billetera.proposito_apartado == PropositoApartado.AHORRO,
    )


def es_plata_para_gastar(b: Any) -> bool:
    """Indica en memoria si la cuenta suma como plata para gastar (día a día o gastos del mes)."""
    if b is None:
        return False
    tipo = _valor_enum_o_texto(getattr(b, "tipo_cuenta", None))
    if tipo is None:
        return not es_billetera_de_inversion(b)
    if tipo == TipoCuenta.DIA_A_DIA.value:
        return True
    if tipo == TipoCuenta.APARTADO.value:
        proposito = _valor_enum_o_texto(getattr(b, "proposito_apartado", None))
        return proposito == PropositoApartado.GASTOS_MES.value
    return False


def cond_plata_para_gastar() -> BooleanClauseList:
    """Condición SQLAlchemy para cuentas cuya plata entra en saldo libre y fin de mes."""
    return or_(
        Billetera.tipo_cuenta == TipoCuenta.DIA_A_DIA,
        and_(
            Billetera.tipo_cuenta == TipoCuenta.APARTADO,
            Billetera.proposito_apartado == PropositoApartado.GASTOS_MES,
        ),
    )


def es_cuenta_automatica(b: Any) -> bool:
    """Indica en memoria si el sistema puede elegir sola esta cuenta (solo día a día)."""
    if b is None:
        return False
    tipo = _valor_enum_o_texto(getattr(b, "tipo_cuenta", None))
    if tipo is None:
        return not es_billetera_de_inversion(b)
    return tipo == TipoCuenta.DIA_A_DIA.value


def cond_cuenta_automatica() -> BinaryExpression:
    """Condición SQLAlchemy para cuentas que el sistema puede elegir solo (día a día)."""
    return Billetera.tipo_cuenta == TipoCuenta.DIA_A_DIA


def cond_sin_cuota_hija() -> BinaryExpression:
    """Condición SQLAlchemy para movimientos que no son una cuota de una compra en cuotas (VG)."""
    return Transaccion.es_cuota_hija.is_(False)


def cond_sin_padre_cuotas() -> BinaryExpression:
    """Condición SQLAlchemy para movimientos que no son el padre de una compra en cuotas (VG)."""
    return Transaccion.es_padre_cuotas.is_(False)


def cond_sin_espejo_de_cuotas() -> BooleanClauseList:
    """Deja afuera la parte de otros de una compra con tarjeta (7.14 D2): la compra tampoco está."""
    return or_(Transaccion.reintegro_de_id.is_(None), Transaccion.grupo_cuotas_id.is_(None))


def es_cuota_o_espejo_de_varias_cuotas(tx: Any, grupos_varias_cuotas: Set[UUID]) -> bool:
    """True si la fila es cuota hija o espejo perteneciente a una compra en 2 o más cuotas."""
    gid = getattr(tx, "grupo_cuotas_id", None)
    if gid not in grupos_varias_cuotas:
        return False
    return naturaleza(tx) is Naturaleza.CUOTA_HIJA or es_espejo(tx)


def _grupos_sin_confirmar_sq(usuario_id: UUID):
    """Subconsulta con los IDs de grupos de cuotas cuya compra (padre) está pendiente."""
    padre_tx = aliased(Transaccion)
    grupo = aliased(GrupoCuotas)
    return (
        select(grupo.id)
        .join(padre_tx, grupo.transaccion_padre_id == padre_tx.id)
        .where(
            grupo.usuario_id == usuario_id,
            padre_tx.estado_verificacion == EstadoVerificacionTransaccion.PENDIENTE,
        )
    )


def _cond_cuotas_cuentan(usuario_id: UUID) -> BooleanClauseList:
    """Regla de cuotas en SQL compartida entre gasto e ingreso: no padre; hija de grupo válido y confirmado."""
    # Alias propio: la consulta de afuera puede traer grupos_cuotas (gasto_filas, consejos).
    grupo = aliased(GrupoCuotas)
    cant_cuotas_sq = (
        select(grupo.cantidad_cuotas)
        .where(grupo.id == Transaccion.grupo_cuotas_id)
        .scalar_subquery()
    )
    return or_(
        and_(
            Transaccion.es_padre_cuotas.is_(False),
            Transaccion.es_cuota_hija.is_(False),
        ),
        and_(
            Transaccion.es_padre_cuotas.is_(False),
            Transaccion.es_cuota_hija.is_(True),
            cant_cuotas_sq >= 1,
            Transaccion.monto != 0,  # en cero quedan las canceladas y las prepagadas
            Transaccion.grupo_cuotas_id.not_in(_grupos_sin_confirmar_sq(usuario_id)),
        ),
    )


def cond_cuota_de_varias() -> BooleanClauseList:
    """Condición SQLAlchemy: la fila es cuota hija de una compra en varias cuotas (> 1)."""
    grupo = aliased(GrupoCuotas)
    grupos_varias_sq = select(grupo.id).where(grupo.cantidad_cuotas > 1)
    return and_(
        Transaccion.es_cuota_hija.is_(True),
        Transaccion.grupo_cuotas_id.is_not(None),
        Transaccion.grupo_cuotas_id.in_(grupos_varias_sq),
    )


def cond_estado_de_la_compra(usuario_id: UUID, estado: str):
    """
    Filtro SQLAlchemy por estado de verificación para el historial.
    Para cuotas hijas vale el estado de su compra (padre); para el resto, el propio.
    """
    est_val = estado.value if hasattr(estado, "value") else str(estado)
    if est_val == EstadoVerificacionTransaccion.PENDIENTE.value:
        return or_(
            and_(
                Transaccion.es_cuota_hija.is_(False),
                Transaccion.estado_verificacion == est_val,
            ),
            and_(
                Transaccion.es_cuota_hija.is_(True),
                Transaccion.grupo_cuotas_id.is_not(None),
                Transaccion.grupo_cuotas_id.in_(_grupos_sin_confirmar_sq(usuario_id)),
            ),
        )
    if est_val == EstadoVerificacionTransaccion.CONFIRMADA.value:
        return or_(
            and_(
                Transaccion.es_cuota_hija.is_(False),
                Transaccion.estado_verificacion == est_val,
            ),
            and_(
                Transaccion.es_cuota_hija.is_(True),
                or_(
                    Transaccion.grupo_cuotas_id.is_(None),
                    Transaccion.grupo_cuotas_id.not_in(_grupos_sin_confirmar_sq(usuario_id)),
                ),
            ),
        )
    return Transaccion.estado_verificacion == est_val


def cond_compra_en_espera(
    usuario_id: UUID,
    hoy: date,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
) -> BooleanClauseList:
    """
    Condición SQLAlchemy: la fila es la cuota de una compra con tarjeta en un pago ya hecha
    que todavía no cuenta (su resumen vence después de hoy). Con desde/hasta mira el día de
    la compra, que es donde la muestra el historial hasta que cuenta.
    """
    grupo = aliased(GrupoCuotas)
    padre_tx = aliased(Transaccion)
    conds = [
        grupo.usuario_id == usuario_id,
        grupo.cantidad_cuotas == 1,
        padre_tx.fecha <= hoy,
    ]
    if desde is not None:
        conds.append(padre_tx.fecha >= desde)
    if hasta is not None:
        conds.append(padre_tx.fecha <= hasta)
    grupos_sq = (
        select(grupo.id)
        .join(padre_tx, grupo.transaccion_padre_id == padre_tx.id)
        .where(*conds)
    )
    return and_(
        Transaccion.es_cuota_hija.is_(True),
        Transaccion.fecha > hoy,
        Transaccion.grupo_cuotas_id.is_not(None),
        Transaccion.grupo_cuotas_id.in_(grupos_sq),
    )


def cond_comprado_en_periodo(
    usuario_id: UUID, desde: date, hasta: date
) -> BooleanClauseList:
    """
    Condición SQLAlchemy: cuotas de compras hechas entre desde y hasta que cuentan como gasto
    después de ese período (todavía no vencieron o vencieron más adelante). Sin reintegros.
    """
    grupo = aliased(GrupoCuotas)
    padre_tx = aliased(Transaccion)
    grupos_sq = (
        select(grupo.id)
        .join(padre_tx, grupo.transaccion_padre_id == padre_tx.id)
        .where(
            grupo.usuario_id == usuario_id,
            padre_tx.fecha >= desde,
            padre_tx.fecha <= hasta,
        )
    )
    return and_(
        condicion_gasto(usuario_id, hoy=date.max),
        Transaccion.es_cuota_hija.is_(True),
        Transaccion.reintegro_de_id.is_(None),
        Transaccion.fecha > hasta,
        Transaccion.grupo_cuotas_id.in_(grupos_sq),
    )


def fecha_compra_un_pago(
    tx: Any, ctx: ContextoDefiniciones, fechas_compra: Dict[UUID, date]
) -> Optional[date]:
    """Día de la compra si la fila es la cuota de una compra con tarjeta en un pago; si no, None."""
    gid = getattr(tx, "grupo_cuotas_id", None)
    if not getattr(tx, "es_cuota_hija", False) or gid is None:
        return None
    if ctx.grupos_cuotas_cantidades.get(gid) != 1:
        return None
    return fechas_compra.get(gid)


def ids_con_su_cuota(
    db: Session,
    usuario_id: UUID,
    ids: Iterable[UUID],
) -> set[UUID]:
    """
    Devuelve los ids recibidos más el id de la cuota hija de cada compra en un pago
    cuyo padre esté entre ellos. Sin ids no consulta la base.
    """
    resultado = set(ids)
    if not resultado:
        return resultado

    filas = db.execute(
        select(GrupoCuotas.transaccion_padre_id, Transaccion.id)
        .join(
            Transaccion,
            and_(
                Transaccion.grupo_cuotas_id == GrupoCuotas.id,
                Transaccion.es_cuota_hija.is_(True),
            ),
        )
        .where(
            GrupoCuotas.usuario_id == usuario_id,
            GrupoCuotas.cantidad_cuotas == 1,
            Transaccion.usuario_id == usuario_id,
        )
    ).all()

    for padre_id, hija_id in filas:
        if padre_id in resultado:
            resultado.add(hija_id)

    return resultado


def ids_billeteras_inversion(db: Session, usuario_id: UUID) -> set[UUID]:
    """Devuelve los IDs de las billeteras de inversión del usuario."""
    filas = db.execute(
        select(Billetera.id).where(
            Billetera.usuario_id == usuario_id,
            cond_billetera_inversion(),
        )
    ).scalars().all()
    return set(filas)


# ==============================================================================
# 4.1 CONDICIONES SQLALCHEMY PARA CONSULTAS EN BASE DE DATOS
# ==============================================================================

def condicion_gasto(
    usuario_id: UUID,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    moneda: Optional[Moneda | str] = None,
    hoy: Optional[date] = None,
) -> BooleanClauseList:
    """
    Construye la expresión SQLAlchemy (.where()) que filtra qué transacciones
    son gastos de consumo válidos. Utiliza subconsultas desacopladas para no
    exigir joins previos a quien invoque la función.

    REGLAS EXACTAS DE GASTO:
    1. tipo == egreso.
    2. Su billetera no es de inversión (billeteras.es_inversion = false).
    3. No es aporte ni retiro de meta (movimiento_meta_id IS NULL).
    4. No es pago de resumen de tarjeta (pago_resumen_vencimiento IS NULL).
       La percepción por moneda extranjera y el prepago de cuotas sí son gasto.
    5. Categoría y Subcategoría:
       - Su categoría no es 'Ahorro' (resuelto dinámicamente por ID del catálogo).
       - Su subcategoría no es 'Tarjeta de crédito' de la categoría 'Banco' ni 'Pasó por mi cuenta'.
    6. Tarjeta y cuotas:
       - Padre de cuotas (es_padre_cuotas): nunca cuenta (ni siquiera en 1 cuota).
       - Cuota hija (es_cuota_hija): cuenta siempre que pertenezca a un grupo válido
         (cantidad_cuotas >= 1) cuya compra (padre) no esté pendiente de confirmar,
         en la fecha de su resumen (o en la fecha del pago adelantado si se pagó antes).
       - Transacciones normales (no padre ni hija): cuentan siempre.
    7. Estado de verificación:
       - Si es cuota hija: vale el estado de su compra (padre no pendiente, chequeado en regla 6).
       - Si no es cuota hija: estado nulo o 'confirmada'.
    8. Fecha:
       - Cuenta en la fecha registrada en la fila (vencimiento de la cuota o fecha de la transacción).
    9. Fecha devengada:
       - Solo cuenta si fecha <= hoy en Argentina (no transacciones futuras).
    10. Deudas (7.1 T0): no es la parte de una deuda (devolver o prestar). El costo de una
        cuota y lo perdonado sí son gasto.
    """
    ref_hoy = hoy or hoy_argentina()

    billeteras_validas_sq = (
        select(Billetera.id).where(cond_billetera_operativa())
    )
    cat_ahorro_sq = (
        select(Categoria.id).where(func.lower(Categoria.nombre) == "ahorro")
    )
    subcat_tc_sq = (
        select(Subcategoria.id)
        .join(Categoria, Subcategoria.categoria_id == Categoria.id)
        .where(
            func.lower(Categoria.nombre) == "banco",
            func.lower(Subcategoria.nombre) == "tarjeta de crédito",
        )
    )
    subcat_paso_sq = (
        select(Subcategoria.id).where(func.lower(Subcategoria.nombre) == "pasó por mi cuenta")
    )

    conds = [
        Transaccion.usuario_id == usuario_id,
        Transaccion.tipo == TipoTransaccion.EGRESO,
        Transaccion.fecha <= ref_hoy,
        Transaccion.billetera_id.in_(billeteras_validas_sq),
        Transaccion.movimiento_meta_id.is_(None),
        Transaccion.pago_resumen_vencimiento.is_(None),
        cond_no_es_parte_de_deuda(),
        or_(
            Transaccion.categoria_id.is_(None),
            Transaccion.categoria_id.not_in(cat_ahorro_sq),
        ),
        or_(
            Transaccion.subcategoria_id.is_(None),
            Transaccion.subcategoria_id.not_in(subcat_tc_sq),
        ),
        or_(
            Transaccion.subcategoria_id.is_(None),
            Transaccion.subcategoria_id.not_in(subcat_paso_sq),
        ),
        _cond_cuotas_cuentan(usuario_id),
        or_(
            Transaccion.es_cuota_hija.is_(True),
            Transaccion.estado_verificacion.is_(None),
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
        ),
    ]

    if desde is not None:
        conds.append(Transaccion.fecha >= desde)
    if hasta is not None:
        conds.append(Transaccion.fecha <= hasta)
    if moneda is not None:
        moneda_val = moneda.value if hasattr(moneda, "value") else moneda
        conds.append(Transaccion.moneda == moneda_val)

    return and_(*conds)


def condicion_ingreso(
    usuario_id: UUID,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    moneda: Optional[Moneda | str] = None,
    hoy: Optional[date] = None,
) -> BooleanClauseList:
    """
    Construye la expresión SQLAlchemy (.where()) que filtra qué transacciones
    son ingresos genuinos válidos.

    REGLAS EXACTAS DE INGRESO:
    1. tipo == ingreso.
    2. Su billetera no es de inversión (billeteras.es_inversion = false).
    3. No es aporte ni retiro de meta (movimiento_meta_id IS NULL).
    5. Categoría no es 'Ahorro'.
    6. Tarjeta y cuotas: misma regla que el gasto (el padre nunca cuenta; la hija cuenta
       si pertenece a un grupo con cantidad_cuotas >= 1 y su compra no está sin confirmar).
    6b. Subcategoría no es 'Reintegros' ni 'Pasó por mi cuenta'.
    7. Estado propio de la fila: estado nulo o 'confirmada'.
    9. Solo cuenta si fecha <= hoy en Argentina.
    10. Deudas (7.1 T0): no es la parte de una deuda (te prestaron o te devolvieron). Lo que
        te perdonan sí es ingreso.
    """
    ref_hoy = hoy or hoy_argentina()
    billeteras_validas_sq = (
        select(Billetera.id).where(cond_billetera_operativa())
    )
    cat_ahorro_sq = (
        select(Categoria.id).where(func.lower(Categoria.nombre) == "ahorro")
    )
    subcat_reintegros_sq = (
        select(Subcategoria.id).where(func.lower(Subcategoria.nombre) == "reintegros")
    )
    subcat_paso_sq = (
        select(Subcategoria.id).where(func.lower(Subcategoria.nombre) == "pasó por mi cuenta")
    )

    conds = [
        Transaccion.usuario_id == usuario_id,
        Transaccion.tipo == TipoTransaccion.INGRESO,
        Transaccion.fecha <= ref_hoy,
        Transaccion.billetera_id.in_(billeteras_validas_sq),
        Transaccion.movimiento_meta_id.is_(None),
        cond_no_es_parte_de_deuda(),
        or_(
            Transaccion.categoria_id.is_(None),
            Transaccion.categoria_id.not_in(cat_ahorro_sq),
        ),
        or_(
            Transaccion.subcategoria_id.is_(None),
            Transaccion.subcategoria_id.not_in(subcat_reintegros_sq),
        ),
        or_(
            Transaccion.subcategoria_id.is_(None),
            Transaccion.subcategoria_id.not_in(subcat_paso_sq),
        ),
        _cond_cuotas_cuentan(usuario_id),
        or_(
            Transaccion.estado_verificacion.is_(None),
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.CONFIRMADA,
        ),
    ]

    if desde is not None:
        conds.append(Transaccion.fecha >= desde)
    if hasta is not None:
        conds.append(Transaccion.fecha <= hasta)
    if moneda is not None:
        moneda_val = moneda.value if hasattr(moneda, "value") else moneda
        conds.append(Transaccion.moneda == moneda_val)

    return and_(*conds)


# ==============================================================================
# 4.2 CONTEXTO Y EVALUACIÓN EN MEMORIA (PYTHON)
# ==============================================================================

@dataclass(frozen=True)
class ContextoDefiniciones:
    """
    Almacena metadatos cacheados para evaluar clasificaciones financieras en memoria.
    Permite desacoplar cálculos en memoria de consultas SQL recurrentes.
    """
    grupos_cuotas_cantidades: Dict[UUID, int]
    billeteras_inversion_ids: Set[UUID]
    categoria_ahorro_ids: Set[UUID]
    subcategoria_tarjeta_id: Optional[UUID]
    subcategoria_tarjeta_ids: Set[UUID]
    hoy: date
    subcategoria_reintegros_ids: Set[UUID] = frozenset()
    subcategoria_paso_ids: Set[UUID] = frozenset()
    # 7.1 T4b: movimientos de perdón de deudas (su cierre no se muestra en el historial).
    # Lo carga con_perdones solo si hace falta (así nadie sin deudas suma una consulta).
    movimientos_perdon_ids: Set[UUID] = frozenset()
    grupos_sin_confirmar: Set[UUID] = frozenset()
    grupos_cancelados: Set[UUID] = frozenset()


def cargar_contexto(
    db: Session,
    usuario_id: UUID,
    hoy: Optional[date] = None,
) -> ContextoDefiniciones:
    """
    Carga el contexto con los metadatos necesarios para evaluar transacciones
    en memoria con idénticas reglas a las de SQL.
    """
    ref_hoy = hoy or hoy_argentina()

    # 1. Cantidades de cuotas por grupo y grupos cuya compra está sin confirmar
    padre_tx = aliased(Transaccion)
    grupos = db.execute(
        select(
            GrupoCuotas.id,
            GrupoCuotas.cantidad_cuotas,
            padre_tx.estado_verificacion,
            GrupoCuotas.estado,
        )
        .outerjoin(padre_tx, GrupoCuotas.transaccion_padre_id == padre_tx.id)
        .where(GrupoCuotas.usuario_id == usuario_id)
    ).all()
    grupos_map = {g[0]: g[1] for g in grupos}
    grupos_sin_confirmar = frozenset(
        g[0]
        for g in grupos
        if g[2] == EstadoVerificacionTransaccion.PENDIENTE
    )

    # 2. Billeteras de inversión
    b_inv_set = ids_billeteras_inversion(db, usuario_id)

    # 3. Categorías excluidas del catálogo
    # Si la base de datos no tiene catálogo cargado (ej. tests unitarios aislados),
    # no se lanza error y se usan conjuntos vacíos, garantizando paridad con SQL donde
    # NOT IN sobre subconsultas vacías no excluye ninguna fila.
    cat_ahorro = db.execute(
        select(Categoria.id).where(func.lower(Categoria.nombre) == "ahorro")
    ).scalars().all()
    cat_ahorro_set = set(cat_ahorro)

    subcat_tc_rows = db.execute(
        select(Subcategoria.id)
        .join(Categoria, Subcategoria.categoria_id == Categoria.id)
        .where(
            func.lower(Categoria.nombre) == "banco",
            func.lower(Subcategoria.nombre) == "tarjeta de crédito",
        )
    ).scalars().all()
    subcat_tc_set = set(subcat_tc_rows)
    subcat_tc = subcat_tc_rows[0] if subcat_tc_rows else None

    subcat_reintegros_rows = db.execute(
        select(Subcategoria.id).where(func.lower(Subcategoria.nombre) == "reintegros")
    ).scalars().all()
    subcat_reintegros_set = set(subcat_reintegros_rows)

    subcat_paso_rows = db.execute(
        select(Subcategoria.id).where(func.lower(Subcategoria.nombre) == "pasó por mi cuenta")
    ).scalars().all()
    subcat_paso_set = set(subcat_paso_rows)

    return ContextoDefiniciones(
        grupos_cuotas_cantidades=grupos_map,
        billeteras_inversion_ids=b_inv_set,
        categoria_ahorro_ids=cat_ahorro_set,
        subcategoria_tarjeta_id=subcat_tc,
        subcategoria_tarjeta_ids=subcat_tc_set,
        hoy=ref_hoy,
        subcategoria_reintegros_ids=subcat_reintegros_set,
        subcategoria_paso_ids=subcat_paso_set,
        grupos_sin_confirmar=grupos_sin_confirmar,
        grupos_cancelados=frozenset(g[0] for g in grupos if g[3] == EstadoGrupoCuotas.CANCELADO),
    )


def con_perdones(db: Session, ctx: ContextoDefiniciones, txs: Any) -> ContextoDefiniciones:
    """
    7.1 T4b y 7.14 D2: el contexto con los movimientos de perdón de las transacciones de deudas
    que se van a mostrar (una consulta solo si hay alguna que puede ser el cierre de un perdón,
    y una segunda solo si hay alguna fila marcada por un grupo).
    """
    ids = {
        getattr(tx, "movimiento_deuda_id", None)
        for tx in txs
        if getattr(tx, "rol_deuda", None) in (ROL_COBRADO, ROL_DEVUELTO)
    } - {None}
    if not ids:
        return ctx
    perdones = set(
        db.execute(
            select(MovimientoDeuda.id).where(
                MovimientoDeuda.id.in_(ids),
                MovimientoDeuda.tipo == TipoMovimientoDeuda.PERDON,
            )
        ).scalars().all()
    )
    anot_ids = {
        getattr(tx, "anotacion_division_id", None)
        for tx in txs
        if getattr(tx, "rol_deuda", None) in (ROL_COBRADO, ROL_DEVUELTO)
        and getattr(tx, "movimiento_deuda_id", None) is not None
        and getattr(tx, "anotacion_division_id", None) is not None
    }
    if anot_ids:
        anots_perdon = set(
            db.execute(
                select(AnotacionDivision.id)
                .join(PaseDivision, AnotacionDivision.pase_id == PaseDivision.id)
                .where(
                    AnotacionDivision.id.in_(anot_ids),
                    PaseDivision.tipo == PASE_PERDON,
                )
            ).scalars().all()
        )
        perdones.update(
            getattr(tx, "movimiento_deuda_id", None)
            for tx in txs
            if getattr(tx, "rol_deuda", None) in (ROL_COBRADO, ROL_DEVUELTO)
            and getattr(tx, "anotacion_division_id", None) in anots_perdon
            and getattr(tx, "movimiento_deuda_id", None) is not None
        )
    return replace(ctx, movimientos_perdon_ids=frozenset(perdones))


def cuota_en_cero(tx: Any) -> bool:
    """La cuota quedó en cero porque la compra se canceló o se prepagó: no cuenta ni se ve."""
    monto = getattr(tx, "monto", None)
    return bool(getattr(tx, "es_cuota_hija", False)) and monto is not None and monto == 0


def _cuota_cuenta_en_memoria(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """Regla de cuotas en memoria compartida entre es_gasto y es_ingreso."""
    es_padre = getattr(tx, "es_padre_cuotas", False)
    es_hija = getattr(tx, "es_cuota_hija", False)
    gid = getattr(tx, "grupo_cuotas_id", None)
    cant_cuotas = ctx.grupos_cuotas_cantidades.get(gid) if gid else None

    if es_padre:
        return False
    if es_hija:
        if cant_cuotas is None or cant_cuotas < 1:
            return False
        if gid in ctx.grupos_sin_confirmar or cuota_en_cero(tx):
            return False
    return True


def _es_gasto_base(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """Reglas comunes de gasto en memoria (1, 2, 3, 4, 5 y 10)."""
    # 1. tipo == egreso
    tipo = getattr(tx, "tipo", None)
    tipo_val = tipo.value if hasattr(tipo, "value") else str(tipo)
    if tipo_val != "egreso":
        return False

    # 2. Billetera no es de inversión
    bid = getattr(tx, "billetera_id", None)
    if bid in ctx.billeteras_inversion_ids:
        return False
    billetera = getattr(tx, "billetera", None)
    if billetera is not None and es_billetera_de_inversion(billetera):
        return False

    # 3. No es aporte ni retiro de meta
    if getattr(tx, "movimiento_meta_id", None) is not None:
        return False

    # 4. No es pago de resumen
    if getattr(tx, "pago_resumen_vencimiento", None) is not None:
        return False

    # 10. No es la parte de una deuda (7.1 T0)
    if es_parte_de_deuda(tx):
        return False

    # 5. Categoría y Subcategoría
    cid = getattr(tx, "categoria_id", None)
    if cid in ctx.categoria_ahorro_ids:
        return False
    scid = getattr(tx, "subcategoria_id", None)
    if scid is not None and (scid in ctx.subcategoria_tarjeta_ids or scid == ctx.subcategoria_tarjeta_id):
        return False
    if scid is not None and scid in ctx.subcategoria_paso_ids:
        return False

    return True


def es_gasto(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """
    Determina si un objeto Transaccion en memoria cumple la regla estricta de gasto
    (excluyendo subcategorías «Pasó por mi cuenta» y compras sin confirmar).
    Garantiza 100% de paridad con condicion_gasto de SQLAlchemy.
    """
    if not _es_gasto_base(tx, ctx):
        return False

    # 6. Tarjeta y cuotas (padre nunca; hija solo si su grupo existe y su compra está confirmada)
    if not _cuota_cuenta_en_memoria(tx, ctx):
        return False

    # 7. Estado de verificación (para cuota hija vale el estado de su compra, chequeado en regla 6)
    es_hija = getattr(tx, "es_cuota_hija", False)
    if not es_hija:
        est = getattr(tx, "estado_verificacion", None)
        est_val = (
            est.value if hasattr(est, "value") else (str(est) if est is not None else None)
        )
        if est_val not in (None, "confirmada"):
            return False

    # 9. Solo cuenta si su fecha ya llegó (fecha <= hoy en Argentina)
    f = getattr(tx, "fecha", None)
    if f is not None and f > ctx.hoy:
        return False

    return True


def es_gasto_por_compra(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """
    Para encontrar lo que se repite: cada compra una sola vez y el día en que se compró.
    Mismas reglas que es_gasto salvo la 6: el padre cuenta si su grupo tiene cantidad 1;
    la hija nunca; las normales sí. Estado propio nulo o confirmada y fecha <= hoy.
    """
    if not _es_gasto_base(tx, ctx):
        return False

    # 6. Por compra: padre cuenta solo en 1 pago; hija nunca; normales sí
    es_padre = getattr(tx, "es_padre_cuotas", False)
    es_hija = getattr(tx, "es_cuota_hija", False)
    if es_hija:
        return False
    if es_padre:
        gid = getattr(tx, "grupo_cuotas_id", None)
        cant_cuotas = ctx.grupos_cuotas_cantidades.get(gid) if gid else None
        if cant_cuotas != 1 or gid in ctx.grupos_cancelados:
            return False

    # 7. Estado propio nulo o confirmada
    est = getattr(tx, "estado_verificacion", None)
    est_val = (
        est.value if hasattr(est, "value") else (str(est) if est is not None else None)
    )
    if est_val not in (None, "confirmada"):
        return False

    # 9. Solo cuenta si su fecha ya llegó (fecha <= hoy en Argentina)
    f = getattr(tx, "fecha", None)
    if f is not None and f > ctx.hoy:
        return False

    return True


def es_ingreso(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """
    Determina si un objeto Transaccion en memoria cumple la regla estricta de ingreso
    (excluyendo subcategorías «Pasó por mi cuenta», padres de cuotas y cuotas de compras
    sin confirmar). Garantiza 100% de paridad con condicion_ingreso de SQLAlchemy.
    """
    # 1. tipo == ingreso
    tipo = getattr(tx, "tipo", None)
    tipo_val = tipo.value if hasattr(tipo, "value") else str(tipo)
    if tipo_val != "ingreso":
        return False

    # 2. Billetera no es de inversión
    bid = getattr(tx, "billetera_id", None)
    if bid in ctx.billeteras_inversion_ids:
        return False
    billetera = getattr(tx, "billetera", None)
    if billetera is not None and es_billetera_de_inversion(billetera):
        return False

    # 3. No es aporte ni retiro de meta
    if getattr(tx, "movimiento_meta_id", None) is not None:
        return False

    # 10. No es la parte de una deuda (7.1 T0)
    if es_parte_de_deuda(tx):
        return False

    # 5. Categoría no es "Ahorro"
    cid = getattr(tx, "categoria_id", None)
    if cid in ctx.categoria_ahorro_ids:
        return False

    # 6. Tarjeta y cuotas (misma regla que el gasto)
    if not _cuota_cuenta_en_memoria(tx, ctx):
        return False

    # 6b. Subcategoría no es "Reintegros" ni "Pasó por mi cuenta"
    scid = getattr(tx, "subcategoria_id", None)
    if scid is not None and (scid in ctx.subcategoria_reintegros_ids or scid in ctx.subcategoria_paso_ids):
        return False

    # 7. Estado propio de verificación
    est = getattr(tx, "estado_verificacion", None)
    est_val = (
        est.value if hasattr(est, "value") else (str(est) if est is not None else None)
    )
    if est_val not in (None, "confirmada"):
        return False

    # 9. Solo cuenta si su fecha ya llegó (fecha <= hoy en Argentina)
    f = getattr(tx, "fecha", None)
    if f is not None and f > ctx.hoy:
        return False

    return True


def estado_de_la_compra(tx: Any, ctx: ContextoDefiniciones) -> Optional[str]:
    """
    Estado de verificación efectivo en memoria: para una cuota hija vale el estado de su
    compra (pendiente si su grupo está en grupos_sin_confirmar, si no confirmada); para el
    resto, su estado propio en texto o None.
    """
    if getattr(tx, "es_cuota_hija", False):
        gid = getattr(tx, "grupo_cuotas_id", None)
        if gid is not None and gid in ctx.grupos_sin_confirmar:
            return EstadoVerificacionTransaccion.PENDIENTE.value
        return EstadoVerificacionTransaccion.CONFIRMADA.value
    est = getattr(tx, "estado_verificacion", None)
    return est.value if hasattr(est, "value") else (str(est) if est is not None else None)


# ==============================================================================
# 4.3 HISTORIAL Y ETIQUETAS UNIFICADAS
# ==============================================================================

def visible_en_historial(tx: Any, ctx: ContextoDefiniciones) -> bool:
    """
    Determina si una transacción es visible en el historial (modo general).
    Aplica exactamente la regla 6 de condicion_gasto:
    - No se ven los padres de cuotas (ni en 1 cuota ni en varias).
    - No se ven las hijas huérfanas sin grupo de cuotas válido.
    - No se ven las cuotas en cero de una compra cancelada o prepagada.
    - Se ve todo lo demás (transacciones normales y cuotas hijas —de 1 o más cuotas— en su
      respectivo vencimiento o fecha de pago adelantado).
    - Deudas (7.1 T4b): el perdón anota dos transacciones del mismo monto que no mueven plata
      (lo perdonado y el cierre de la deuda); se ve solo lo perdonado, para no verlo doble.
    """
    if (
        getattr(tx, "rol_deuda", None) in (ROL_COBRADO, ROL_DEVUELTO)
        and getattr(tx, "movimiento_deuda_id", None) in ctx.movimientos_perdon_ids
    ):
        return False

    # División de gastos (7.14 D2): en el historial general no se ven prestado ni pedido del grupo.
    if (
        getattr(tx, "anotacion_division_id", None) is not None
        and getattr(tx, "rol_deuda", None) in (ROL_PRESTADO, ROL_PEDIDO)
    ):
        return False

    es_padre = getattr(tx, "es_padre_cuotas", False)
    es_hija = getattr(tx, "es_cuota_hija", False)
    gid = getattr(tx, "grupo_cuotas_id", None)
    cant_cuotas = ctx.grupos_cuotas_cantidades.get(gid) if gid else None

    if es_padre:
        return False
    elif es_hija:
        if cant_cuotas is None or cant_cuotas < 1 or cuota_en_cero(tx):
            return False

    return True


# Etiqueta y aclaración de la parte de una deuda en el historial (7.1 T0).
_ETIQUETAS_DEUDA = {
    ROL_PEDIDO: ("Te prestaron", "No es ingreso: es plata prestada"),
    ROL_DEVUELTO: ("Devolviste", "No es gasto: devolviste lo que debías"),
    ROL_PRESTADO: ("Prestaste", "No es gasto: te la tienen que devolver"),
    ROL_COBRADO: ("Te devolvieron", "No es ingreso: era plata tuya"),
}


def etiqueta_movimiento(
    tx: Any,
    ctx: Optional[ContextoDefiniciones] = None,
) -> tuple[str, str, Optional[str]]:
    """
    Determina la etiqueta, cuenta_como ('gasto', 'ingreso', 'nada') y aclaración
    de un movimiento financiero para el historial unificado.
    """
    # Reintegro o devolución (Fase 5C y Fase F1). Con tarjeta cuenta junto con su resumen:
    # hasta ese día no resta en los totales de la lista (igual que condicion_gasto).
    if getattr(tx, "reintegro_de_id", None) is not None and not es_parte_de_ingreso(tx):
        f_esp = getattr(tx, "fecha", None)
        if f_esp is not None and f_esp > (ctx.hoy if ctx else hoy_argentina()):
            nombre = "Devolución" if getattr(tx, "tipo_espejo", None) == "parte" else "Reintegro"
            return (nombre, "nada", "Todavía no pasó")
        if getattr(tx, "tipo_espejo", None) == "parte":
            return ("Devolución", "gasto", None)
        return ("Reintegro", "gasto", None)

    # Evaluación para objetos Transacción
    tipo = getattr(tx, "tipo", None)
    tipo_val = tipo.value if hasattr(tipo, "value") else str(tipo) if tipo else ""

    est = getattr(tx, "estado_verificacion", None)
    est_val = est.value if hasattr(est, "value") else (str(est) if est is not None else None)

    es_hija = getattr(tx, "es_cuota_hija", False)
    f = getattr(tx, "fecha", None)

    ref_hoy = ctx.hoy if ctx else hoy_argentina()

    # 1. no es hija y estado pendiente, o hija cuya compra está sin confirmar:
    #    "Por confirmar", nada, "Falta confirmarlo"
    gid = getattr(tx, "grupo_cuotas_id", None)
    hija_sin_confirmar = bool(
        es_hija and ctx is not None and gid is not None and gid in ctx.grupos_sin_confirmar
    )
    if (not es_hija and est_val == "pendiente") or hija_sin_confirmar:
        return ("Por confirmar", "nada", "Falta confirmarlo")

    # 2. fecha > hoy: "Programado", nada, "Todavía no pasó"
    if f is not None and f > ref_hoy:
        return ("Programado", "nada", "Todavía no pasó")

    # 3. billetera de inversión: "Inversión", nada, "No cuenta: billetera de inversión"
    bid = getattr(tx, "billetera_id", None)
    billetera = getattr(tx, "billetera", None)
    es_inv = False
    if ctx and bid in ctx.billeteras_inversion_ids:
        es_inv = True
    if billetera is not None and es_billetera_de_inversion(billetera):
        es_inv = True
    if es_inv:
        return ("Inversión", "nada", "No cuenta: billetera de inversión")

    # 3b. Parte de una deuda (7.1 T0): mueve plata, no es gasto ni ingreso
    rol = getattr(tx, "rol_deuda", None)
    if rol in _ETIQUETAS_DEUDA:
        etiqueta, aclaracion = _ETIQUETAS_DEUDA[rol]
        return (etiqueta, "nada", aclaracion)

    # 4. movimiento_meta_id con egreso: "Aporte a meta", nada, "No es gasto: va a tu meta"
    meta_id = getattr(tx, "movimiento_meta_id", None)
    if meta_id is not None and tipo_val == "egreso":
        return ("Aporte a meta", "nada", "No es gasto: va a tu meta")

    # 5. movimiento_meta_id con ingreso: "Retiro de meta", nada, "No es ingreso: sale de tu meta"
    if meta_id is not None and tipo_val == "ingreso":
        return ("Retiro de meta", "nada", "No es ingreso: sale de tu meta")

    # 6. egreso con pago_resumen_vencimiento o con subcategoría Banco > Tarjeta de crédito:
    #    "Pago de tarjeta", nada, "No es gasto: las compras ya se contaron"
    pago_resumen = getattr(tx, "pago_resumen_vencimiento", None)
    scid = getattr(tx, "subcategoria_id", None)
    es_sc_tc = False
    if ctx and scid is not None and (scid in ctx.subcategoria_tarjeta_ids or scid == ctx.subcategoria_tarjeta_id):
        es_sc_tc = True
    subcat_obj = getattr(tx, "subcategoria", None)
    if subcat_obj is not None:
        cat_obj = getattr(subcat_obj, "categoria", None)
        c_name = getattr(cat_obj, "nombre", "").lower() if cat_obj else ""
        sc_name = getattr(subcat_obj, "nombre", "").lower()
        if c_name == "banco" and sc_name == "tarjeta de crédito":
            es_sc_tc = True

    if tipo_val == "egreso" and (pago_resumen is not None or es_sc_tc):
        return ("Pago de tarjeta", "nada", "No es gasto: las compras ya se contaron")

    # 7. categoría Ahorro: "Ahorro", nada, "No es gasto"
    cid = getattr(tx, "categoria_id", None)
    es_cat_ahorro = False
    if ctx and cid in ctx.categoria_ahorro_ids:
        es_cat_ahorro = True
    cat_obj = getattr(tx, "categoria", None)
    if cat_obj is not None and getattr(cat_obj, "nombre", "").lower() == "ahorro":
        es_cat_ahorro = True
    if es_cat_ahorro:
        return ("Ahorro", "nada", "No es gasto")

    # 7b. Subcategoría "Pasó por mi cuenta": "Pasó por mi cuenta", "nada", "No cuenta como gasto ni ingreso"
    es_paso = False
    if ctx and scid is not None and scid in ctx.subcategoria_paso_ids:
        es_paso = True
    if subcat_obj is not None and getattr(subcat_obj, "nombre", "").lower() == "pasó por mi cuenta":
        es_paso = True
    if es_paso:
        return ("Pasó por mi cuenta", "nada", "No cuenta como gasto ni ingreso")

    # 8. es_gasto: "Gasto", gasto, None
    if ctx is not None and es_gasto(tx, ctx):
        return ("Gasto", "gasto", None)

    # 9. es_ingreso: "Ingreso", ingreso, None
    if ctx is not None and es_ingreso(tx, ctx):
        return ("Parte de un grupo" if es_parte_de_ingreso(tx) else "Ingreso", "ingreso", None)

    # 10. cualquier otro caso: "Movimiento", nada, None
    return ("Movimiento", "nada", None)


# ==============================================================================
# 4.3 PERÍODOS DE CICLO
