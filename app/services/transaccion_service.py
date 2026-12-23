import logging
from uuid import UUID
from datetime import date, timedelta
from decimal import Decimal
from typing import NoReturn, Optional
from fastapi import HTTPException
from sqlalchemy import select, desc, or_, delete, not_, and_, func, cast, String
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.attributes import set_committed_value
from dateutil.relativedelta import relativedelta

from app.models.transaccion import Transaccion, TipoTransaccion, OrigenTransaccion, EstadoVerificacionTransaccion, MetodoPago
from app.models.usuario import Moneda
from app.models.billetera import Billetera
from app.models.deuda import ROL_PRESTADO
from app.models.division import GRUPO_BORRADO, AnotacionDivision, GastoDivision, GrupoDivision
from app.models.grupo_cuotas import GrupoCuotas
from app.models.cuota import Cuota
from app.models.tarjeta_credito import TarjetaCredito
from app.models.saldo_arrastrado import SaldoArrastradoTarjeta, PagoSaldoArrastrado, EstadoSaldoArrastrado
from app.schemas.transaccion import TransaccionCreate, TransaccionUpdate
from app.services.resumen_tarjeta_service import (
    _tabla_saldo_arrastrado_existe,
    filtrar_por_resumen_hasta,
)
from app.services import calendario_tarjeta_service, cuotas_service, presupuesto_service
from app.services.saldo_billetera_service import aplicar_impacto_saldo, bloquear_billeteras
from app.services.textos_avisos_web import texto_billetera_sin_saldo
from app.utils.fecha import hoy_argentina

from app.utils.tasas import tna_a_mensual
from app.utils.cuotas import calcular_plan_cuotas

logger = logging.getLogger(__name__)

# Deudas (7.1 T1): un movimiento de una deuda se cambia o se borra desde Deudas, para que la
# deuda y la cuenta no queden distintas. Acá solo se cambian la descripción y la categoría.
TEXTO_DEUDA_EDITAR = "Este movimiento es de una deuda. El monto, la fecha y la billetera se cambian en Deudas."
TEXTO_DEUDA_ELIMINAR = "Este movimiento es de una deuda. Se elimina desde Deudas."
# División de gastos (7.14 D2): un movimiento de un grupo se cambia o elimina desde el grupo.
TEXTO_GRUPO_EDITAR = "Este movimiento es de un grupo. El monto y la fecha se cambian en el grupo."
TEXTO_GRUPO_ELIMINAR = "Este movimiento es de un grupo. Se elimina desde el grupo."
TEXTO_GRUPO_BORRADO = "Este movimiento viene de un grupo borrado. Eliminalo y cargalo de nuevo."
TEXTO_GRUPO_SALIDO = "Este movimiento viene de un grupo del que saliste. Eliminalo y cargalo de nuevo."
TEXTO_GRUPO_BORRADO_PARTE = "Es de un grupo borrado. Eliminalo y cargá solo tu parte. El resto sigue en Deudas."
TEXTO_GRUPO_SALIDO_PARTE = (
    "Es de un grupo del que saliste. Eliminalo y cargá solo tu parte. El resto sigue en Deudas."
)
TEXTO_MENOS_QUE_LO_DE_OTROS = (
    "El monto no puede ser menor que la parte de los otros más el reintegro."
)
TEXTO_DE_UN_REINTEGRO = "Este movimiento viene de un reintegro. Cambialo desde la compra."
TEXTO_REINTEGRO_DE_GRUPO = "Ese reintegro está repartido en un grupo. Se cambia desde el grupo."
CAMPOS_DE_PLATA = (
    "monto", "moneda", "tipo", "billetera_id", "tarjeta_id", "metodo_pago", "fecha", "estado_verificacion",
)


def _anotacion_de_grupo(db: Session, tx: Transaccion) -> Optional[AnotacionDivision]:
    """La anotación de grupo de la fila o, si es una cuota, la de su compra."""
    anot_id = tx.anotacion_division_id
    if anot_id is None and tx.es_cuota_hija and tx.grupo_cuotas_id is not None:
        anot_id = db.execute(
            select(Transaccion.anotacion_division_id)
            .join(GrupoCuotas, GrupoCuotas.transaccion_padre_id == Transaccion.id)
            .where(GrupoCuotas.id == tx.grupo_cuotas_id)
        ).scalar_one_or_none()
    return db.get(AnotacionDivision, anot_id) if anot_id is not None else None


def de_grupo_borrado(db: Session, anot: AnotacionDivision) -> bool:
    """True si el grupo se borró o la anotación quedó congelada al salir."""
    return bool(anot.congelada) or (
        (g := db.get(GrupoDivision, anot.grupo_id)) is not None and g.estado == GRUPO_BORRADO
    )


def _partes_pase_grupo(db: Session, tx: Transaccion) -> list[AnotacionDivision]:
    """Anotaciones de pases de grupo que tomaron una parte de esta transacción."""
    stmt = (
        select(AnotacionDivision)
        .join(Transaccion, Transaccion.anotacion_division_id == AnotacionDivision.id)
        .where(
            Transaccion.reintegro_de_id == tx.id,
            Transaccion.tipo_espejo == "parte",
            AnotacionDivision.pase_id.is_not(None),
        )
    )
    return list(db.scalars(stmt).all())


def frenar_compra_suelta(db: Session, anot: AnotacionDivision) -> NoReturn:
    """
    400 que dice qué hacer con una compra de un grupo borrado o del que salí. Si presté parte, al eliminarla ese
    préstamo sigue en Deudas: hay que cargar solo mi parte para no contarlo dos veces.
    """
    presto = db.scalars(
        select(Transaccion.id).where(
            Transaccion.anotacion_division_id == anot.id, Transaccion.rol_deuda == ROL_PRESTADO
        ).limit(1)
    ).first() is not None
    if anot.congelada:
        raise HTTPException(
            status_code=400, detail=TEXTO_GRUPO_SALIDO_PARTE if presto else TEXTO_GRUPO_SALIDO
        )
    raise HTTPException(
        status_code=400, detail=TEXTO_GRUPO_BORRADO_PARTE if presto else TEXTO_GRUPO_BORRADO
    )


def _compra_corregible(db: Session, tx: Transaccion, cambian: dict) -> bool:
    """
    True si es una compra de un grupo ya borrado, pagada desde una cuenta, y solo cambian el monto,
    la fecha, la cuenta o el método. Los pares de lo prestado suman cero, así que la diferencia de
    monto es toda mía. Con tarjeta, con sobrantes de reintegro o descuento o con partes de un pase
    sigue el camino de eliminarla y cargarla de nuevo.
    """
    anot = _anotacion_de_grupo(db, tx)
    if (
        anot is None
        or anot.gasto_id is None
        or anot.congelada
        or tx.id != anot.transaccion_id
        or tx.tarjeta_id is not None
        or tx.grupo_cuotas_id is not None
        or not de_grupo_borrado(db, anot)
        or not set(cambian) <= {"monto", "fecha", "billetera_id", "metodo_pago"}
        or cambian.get("metodo_pago") == MetodoPago.CREDITO
        or any(valor is None for valor in cambian.values())
        or _partes_pase_grupo(db, tx)
    ):
        return False
    datos_medios = db.scalars(
        select(AnotacionDivision.datos_pago).where(
            AnotacionDivision.gasto_id == anot.gasto_id,
            AnotacionDivision.participante_id == anot.participante_id,
            AnotacionDivision.usuario_id == anot.usuario_id,
        )
    ).all()
    if any((d or {}).get("reintegro_de_mas") or (d or {}).get("descuento_de_mas") for d in datos_medios):
        return False
    if "monto" in cambian:
        espejos = db.scalars(select(Transaccion).where(Transaccion.reintegro_de_id == tx.id)).all()
        minimo = sum((abs(Decimal(str(e.monto))) for e in espejos), Decimal("0"))
        if Decimal(str(cambian["monto"])) < minimo:
            raise HTTPException(status_code=400, detail=TEXTO_MENOS_QUE_LO_DE_OTROS)
    return True


def mover_fila_de_par(
    db: Session, tx: Transaccion, nueva_fecha: date, hoy: date, es_gasto: bool
) -> None:
    """Pasa de fecha una fila de un par de grupo, con su saldo y su presupuesto. Sin commit."""
    debe_aplicar = nueva_fecha <= hoy
    if tx.fecha == nueva_fecha and tx.saldo_aplicado == debe_aplicar:
        return

    def _impactar(signo: int) -> None:
        bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
        cuenta = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
        if cuenta is not None:
            monto = Decimal(str(tx.monto))
            impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
            aplicar_impacto_saldo(cuenta, signo * impacto, tx.fecha)

    if tx.saldo_aplicado:
        if es_gasto:
            presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=True, commit=False)
        _impactar(-1)
        tx.saldo_aplicado = False
    tx.fecha = nueva_fecha
    if debe_aplicar:
        _impactar(1)
        tx.saldo_aplicado = True
        if es_gasto:
            presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=False, commit=False)


def _seguir_la_fecha_de_la_compra(db: Session, compra: Transaccion) -> None:
    """La parte de otros y lo prestado de esa compra pasan a su nueva fecha."""
    for fila in db.scalars(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.id != compra.id,
        )
    ).all():
        es_parte = fila.reintegro_de_id == compra.id and fila.tipo_espejo == "parte"
        if es_parte or fila.rol_deuda == ROL_PRESTADO:
            mover_fila_de_par(db, fila, compra.fecha, _hoy_argentina(), es_gasto=es_parte)


def frenar_si_es_de_grupo(db: Session, tx: Transaccion, eliminar: bool) -> None:
    """Frena cambiarle la plata o eliminar una fila de grupo (o con partes de un grupo)."""
    anot = _anotacion_de_grupo(db, tx)
    es_compra = anot is not None and anot.gasto_id is not None and (
        tx.id == anot.transaccion_id or tx.es_cuota_hija
    )
    # La compra de un grupo borrado se puede eliminar, salvo que una parte sea de un pase.
    if anot is None or (es_compra and eliminar and de_grupo_borrado(db, anot)):
        partes = _partes_pase_grupo(db, tx)
        if not partes:
            return
        anot = next((a for a in partes if not de_grupo_borrado(db, a)), partes[0])
        es_compra = False
    if str(tx.id) in (anot.datos_pago or {}).get("reintegro_de_mas", []):
        raise HTTPException(status_code=400, detail=TEXTO_DE_UN_REINTEGRO)
    if not de_grupo_borrado(db, anot):
        raise HTTPException(status_code=400, detail=TEXTO_GRUPO_ELIMINAR if eliminar else TEXTO_GRUPO_EDITAR)
    if es_compra:
        frenar_compra_suelta(db, anot)
    raise HTTPException(status_code=400, detail=TEXTO_DEUDA_ELIMINAR if eliminar else TEXTO_DEUDA_EDITAR)


def reintegro_repartido(db: Session, compra: Transaccion) -> bool:
    """True si el reintegro de esa compra está repartido en un grupo que sigue."""
    if compra.anotacion_division_id is None:
        return False
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    if anot is None or anot.gasto_id is None or de_grupo_borrado(db, anot):
        return False
    gasto = db.get(GastoDivision, anot.gasto_id)
    return gasto is not None and gasto.reintegro_participante_id == anot.participante_id


def _compra_de_grupo_de(db: Session, espejo: Transaccion) -> Optional[Transaccion]:
    """La compra de ese espejo si la anotó un grupo; None si no."""
    if espejo.reintegro_de_id is None:
        return None
    compra = db.get(Transaccion, espejo.reintegro_de_id)
    return compra if compra is not None and compra.anotacion_division_id is not None else None


def es_de_un_grupo(db: Session, tx: Transaccion) -> bool:
    """True si la anotó un grupo, tiene partes de un grupo o es un reintegro repartido."""
    compra = _compra_de_grupo_de(db, tx)
    return bool(tx.anotacion_division_id or _partes_pase_grupo(db, tx) or (compra and reintegro_repartido(db, compra)))


def _frenar_reintegro_de_grupo(db: Session, tx: Transaccion) -> None:
    """El monto y la fecha del reintegro de un gasto de un grupo no se cambian en su fila."""
    compra = _compra_de_grupo_de(db, tx) if tx.tipo_espejo != "parte" else None
    if compra is None:
        return
    if reintegro_repartido(db, compra):
        raise HTTPException(status_code=400, detail=TEXTO_REINTEGRO_DE_GRUPO)
    raise HTTPException(status_code=400, detail=TEXTO_DE_UN_REINTEGRO)


def quitar_fila_marcada(db: Session, tx: Transaccion) -> None:
    """Elimina una fila que creó un grupo, devolviendo saldo y presupuesto si corresponde."""
    if tx.rol_deuda is None:
        presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=True, commit=False)
    if tx.saldo_aplicado:
        bloqueadas = bloquear_billeteras(db, [tx.billetera_id], tx.usuario_id)
        cuenta = bloqueadas.get(tx.billetera_id) or db.get(Billetera, tx.billetera_id)
        if cuenta is not None:
            monto = Decimal(str(tx.monto))
            impacto = monto if tx.tipo == TipoTransaccion.INGRESO else -monto
            aplicar_impacto_saldo(cuenta, -impacto, tx.fecha)
    padre = db.get(Transaccion, tx.reintegro_de_id) if tx.reintegro_de_id is not None else None
    if padre is not None and tx in padre.__dict__.get("espejos_reintegro", ()):
        padre.espejos_reintegro.remove(tx)
    db.delete(tx)
    db.flush()


def _soltar_compra_de_grupo(db: Session, compra: Transaccion) -> None:
    """
    Antes de eliminar la compra de un grupo ya borrado: sus partes de otros y lo que sobró de su
    reintegro se van con ella y lo prestado queda como un movimiento más de la deuda (sin marca, a la vista). Si además otro me
    cubrió, "Pagó otro" y "Te cubrieron" siguen marcados: se van juntos con la deuda.
    """
    anot = db.get(AnotacionDivision, compra.anotacion_division_id)
    filas = db.execute(
        select(Transaccion).where(
            Transaccion.anotacion_division_id == compra.anotacion_division_id,
            Transaccion.id != compra.id,
        )
    ).scalars().all()
    dp = anot.datos_pago or {} if anot is not None else {}
    de_mas, desc_mas = dp.get("reintegro_de_mas", []), dp.get("descuento_de_mas", [])
    for fila in filas:
        if fila.reintegro_de_id == compra.id or str(fila.id) in de_mas:
            quitar_fila_marcada(db, fila)
        elif fila.rol_deuda == ROL_PRESTADO or str(fila.id) in desc_mas:
            fila.anotacion_division_id = None
    compra.anotacion_division_id = None
    if anot is not None:
        anot.transaccion_id = None
        anot.transaccion_creada = False
    db.flush()
    from app.services import reintegro_service
    reintegro_service.reajustar_otras_compras(db, anot)

# Helper de normalización a nivel módulo para búsqueda insensible a mayúsculas/acentos y escape de LIKE
_normalizar_texto_busqueda = lambda texto: (
    texto.lower()
    .translate(str.maketrans("áéíóúü", "aeiouu"))
    .replace("\\", "\\\\")
    .replace("%", "\\%")
    .replace("_", "\\_")
)


def precargar_espejos_reintegro(
    db: Session,
    usuario_id: UUID,
    transacciones: list[Transaccion],
    todos_usuario: bool = False,
) -> None:
    """Precarga espejos_reintegro en 1 consulta para evitar lazy-load N+1."""
    if not transacciones:
        return
    if todos_usuario:
        filtro = Transaccion.reintegro_de_id.is_not(None)
    else:
        filtro = Transaccion.reintegro_de_id.in_([t.id for t in transacciones])
    espejos_rows = db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == usuario_id,
            filtro,
        )
    ).scalars().all()
    espejos_map: dict[UUID, list[Transaccion]] = {}
    for esp in espejos_rows:
        set_committed_value(esp, "espejos_reintegro", [])
        if esp.reintegro_de_id is not None:
            espejos_map.setdefault(esp.reintegro_de_id, []).append(esp)
    for tx_item in transacciones:
        set_committed_value(
            tx_item,
            "espejos_reintegro",
            espejos_map.get(tx_item.id, []),
        )


def obtener_transacciones(
    db: Session, 
    usuario_id: UUID, 
    skip: int = 0, 
    limit: int = 500,
    billetera_id: Optional[UUID] = None,
    tipo: Optional[TipoTransaccion] = None,
    fecha_desde: Optional[date] = None,
    fecha_hasta: Optional[date] = None,
    categoria_id: Optional[UUID] = None,
    categoria_ids: Optional[list] = None,
    subcategoria_id: Optional[UUID] = None,
    moneda: Optional[str] = None,
    estado_verificacion: Optional[str] = None,
    busqueda: Optional[str] = None,
    es_cuota_hija: Optional[bool] = None
):
    # Se consultan transacciones directas que no sean padres de cuotas y se excluyen cuotas hijas
    # de tarjeta de crédito (las operaciones y cobros con tarjeta se gestionan en su respectivo módulo).
    query = select(Transaccion).where(
        Transaccion.usuario_id == usuario_id,
        Transaccion.es_padre_cuotas == False,
        not_(and_(Transaccion.es_cuota_hija == True, Transaccion.metodo_pago == MetodoPago.CREDITO))
    )
    
    if billetera_id:
        query = query.where(Transaccion.billetera_id == billetera_id)
    if tipo:
        query = query.where(Transaccion.tipo == tipo)
    if fecha_desde:
        query = query.where(Transaccion.fecha >= fecha_desde)
    if fecha_hasta:
        query = query.where(Transaccion.fecha <= fecha_hasta)
    if categoria_ids and len(categoria_ids) > 0:
        query = query.where(Transaccion.categoria_id.in_(categoria_ids))
    elif categoria_id:
        query = query.where(Transaccion.categoria_id == categoria_id)
    if subcategoria_id:
        query = query.where(Transaccion.subcategoria_id == subcategoria_id)
    if moneda:
        query = query.where(Transaccion.moneda == moneda)
    if estado_verificacion:
        query = query.where(Transaccion.estado_verificacion == estado_verificacion)
    if busqueda and busqueda.strip():
        from app.models.categoria import Categoria
        from app.models.subcategoria import Subcategoria
        from app.models.billetera import Billetera
        
        term = _normalizar_texto_busqueda(busqueda.strip())
        patron = f"%{term}%"
        query = (
            query
            .outerjoin(Transaccion.categoria)
            .outerjoin(Transaccion.subcategoria)
            .outerjoin(Transaccion.billetera)
            .where(
                or_(
                    func.translate(func.lower(Transaccion.descripcion), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                    func.translate(func.lower(Categoria.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                    func.translate(func.lower(Subcategoria.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                    func.translate(func.lower(Billetera.nombre), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                    func.translate(func.lower(cast(Transaccion.metodo_pago, String)), 'áéíóúü', 'aeiouu').like(patron, escape="\\"),
                )
            )
        )
    if es_cuota_hija is not None:
        query = query.where(Transaccion.es_cuota_hija == es_cuota_hija)
        
    query = query.order_by(desc(Transaccion.fecha), desc(Transaccion.fecha_creacion))
    
    query = query.options(joinedload(Transaccion.subcategoria))
    
    transacciones = db.execute(query.offset(skip).limit(limit)).scalars().all()
    precargar_espejos_reintegro(db, usuario_id, list(transacciones))
    return transacciones


def obtener_transaccion(db: Session, usuario_id: UUID, transaccion_id: UUID) -> Transaccion:
    transaccion = db.execute(
        select(Transaccion).where(
            Transaccion.id == transaccion_id, 
            Transaccion.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    
    if not transaccion:
        raise HTTPException(status_code=404, detail="No se encontró esa transacción.")
    return transaccion


def _hoy_argentina() -> date:
    """Retorna la fecha actual en hora Argentina (America/Argentina/Buenos_Aires)."""
    return hoy_argentina()


def _afecta_saldo(transaccion) -> bool:
    """True si la transacción debe/debió impactar el saldo de la billetera."""
    return (
        transaccion.estado_verificacion != EstadoVerificacionTransaccion.PENDIENTE
        and transaccion.fecha <= _hoy_argentina()
        and transaccion.metodo_pago != MetodoPago.CREDITO
    )


def _queda_pendiente_por_fecha(transaccion) -> bool:
    """Decide si un movimiento no debe impactar saldo aún por tener fecha futura."""
    return (
        transaccion.estado_verificacion != EstadoVerificacionTransaccion.PENDIENTE
        and transaccion.metodo_pago != MetodoPago.CREDITO
        and transaccion.fecha > _hoy_argentina()
    )


def _validar_moneda_coincide(moneda_operacion, billetera: Billetera) -> None:
    """Valida que la moneda de la transacción coincida con la de la billetera."""
    op_val = moneda_operacion.value if hasattr(moneda_operacion, "value") else str(moneda_operacion)
    bill_val = billetera.moneda.value if hasattr(billetera.moneda, "value") else str(billetera.moneda)
    if op_val != bill_val:
        op_nom = "dólares" if op_val == "USD" else "pesos"
        bill_nom = "dólares" if bill_val == "USD" else "pesos"
        raise HTTPException(
            status_code=400,
            detail=(
                f"La transacción es en {op_nom} y la billetera en {bill_nom}. "
                "Elegí otra billetera."
            ),
        )


def deducir_metodo_pago(
    billetera: Optional[Billetera], 
    tarjeta_id: Optional[UUID] = None,
    tipo: Optional[TipoTransaccion | str] = None,
) -> MetodoPago:
    """
    Deduce el método de pago de una transacción según las siguientes reglas en orden de prioridad:
    1. Si es INGRESO:
       - Si la billetera tiene es_efectivo == True -> MetodoPago.EFECTIVO.
       - En cualquier otro caso -> MetodoPago.TRANSFERENCIA.
       (Nunca MetodoPago.DEBITO ni MetodoPago.CREDITO para ingresos).
    2. Si es EGRESO (o no especificado):
       - Si la transacción tiene tarjeta_id asignado (no nulo) -> MetodoPago.CREDITO.
       - Si la billetera tiene es_efectivo == True -> MetodoPago.EFECTIVO.
       - En cualquier otro caso -> MetodoPago.DEBITO.

    Si billetera es None (y tarjeta_id es None), se emite un log de nivel WARNING
    y se devuelve MetodoPago.TRANSFERENCIA si es ingreso o MetodoPago.DEBITO si es egreso.
    """
    es_ingreso = False
    if tipo is not None:
        if isinstance(tipo, TipoTransaccion):
            es_ingreso = (tipo == TipoTransaccion.INGRESO)
        elif isinstance(tipo, str):
            es_ingreso = (tipo.lower() == "ingreso")

    if es_ingreso:
        if getattr(billetera, "es_efectivo", False):
            return MetodoPago.EFECTIVO
        if billetera is None:
            logger.warning("Billetera no provista al deducir método de pago para ingreso; usando TRANSFERENCIA por defecto.")
        return MetodoPago.TRANSFERENCIA

    if tarjeta_id is not None:
        return MetodoPago.CREDITO
    if billetera is None:
        logger.warning("Billetera no provista al deducir método de pago; usando DEBITO por defecto.")
        return MetodoPago.DEBITO
    if getattr(billetera, "es_efectivo", False):
        return MetodoPago.EFECTIVO
    return MetodoPago.DEBITO


def _validar_tarjeta(db: Session, tarjeta_id: UUID, usuario_id: UUID) -> TarjetaCredito:
    """Valida que la tarjeta pertenezca al usuario."""
    tarjeta = db.query(TarjetaCredito).filter(
        TarjetaCredito.id == tarjeta_id,
        TarjetaCredito.usuario_id == usuario_id
    ).first()
    if not tarjeta:
        raise HTTPException(status_code=404, detail="No se encontró esa tarjeta.")
    return tarjeta


def crear_transaccion(
    db: Session,
    usuario_id: UUID,
    data: TransaccionCreate,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> Transaccion:
    # 0. Validar factura_id si se especificó (Decisión 3)
    factura_a_marcar = None
    if getattr(data, "factura_id", None) is not None:
        from app.models.factura import Factura
        factura_a_marcar = db.get(Factura, data.factura_id)
        if not factura_a_marcar or factura_a_marcar.usuario_id != usuario_id:
            raise HTTPException(status_code=404, detail="No encontré esa factura.")
        if factura_a_marcar.estado != "pendiente":
            raise HTTPException(status_code=400, detail="Esa factura ya no está pendiente.")

    # 1. Validar billetera
    billeteras = bloquear_billeteras(db, [data.billetera_id], usuario_id)
    billetera = billeteras.get(data.billetera_id)

    if not billetera:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    from app.services.plazo_fijo_service import controlar_plazo_fijo
    controlar_plazo_fijo(billetera)

    # Coherencia semántica: un ingreso nunca puede ser débito ni crédito
    if data.tipo == TipoTransaccion.INGRESO and data.metodo_pago in (MetodoPago.DEBITO, MetodoPago.CREDITO):
        data.metodo_pago = MetodoPago.EFECTIVO if getattr(billetera, "es_efectivo", False) else MetodoPago.TRANSFERENCIA

    # Tarea 1.4: La validación de moneda contra la billetera sigue vigente para todo lo que
    # NO sea un consumo con tarjeta de crédito (en crédito la plata no sale de la billetera en el momento).
    es_consumo_credito = bool(data.tarjeta_id is not None and (data.metodo_pago == MetodoPago.CREDITO or data.metodo_pago is None))
    if not es_consumo_credito:
        _validar_moneda_coincide(data.moneda, billetera)

    # Validación y cálculo para transacciones con moneda original USD (débito/consumo exterior)
    es_moneda_original_usd = False
    if getattr(data, "moneda_original", None) is not None:
        es_moneda_original_usd = (
            data.moneda_original == Moneda.USD
            or str(getattr(data.moneda_original, "value", data.moneda_original)).upper() == "USD"
        )

    if es_moneda_original_usd:
        if not data.monto_original or Decimal(str(data.monto_original)) <= Decimal("0"):
            raise HTTPException(status_code=400, detail="Falta el monto en dólares.")

        if data.moneda == Moneda.ARS and data.tipo == TipoTransaccion.EGRESO:
            cotizacion_calculada = round(Decimal(str(data.monto)) / Decimal(str(data.monto_original)), 4)
            data.cotizacion_aplicada = cotizacion_calculada
            data.tipo_dolar_usado = "tarjeta"

    # 2. Validar categoría obligatoria
    if not data.categoria_id:
        raise HTTPException(status_code=400, detail="Elegí una categoría.")

    from app.models.categoria import Categoria, EstadoCategoria
    categoria = db.execute(
        select(Categoria).where(
            Categoria.id == data.categoria_id,
            Categoria.estado == EstadoCategoria.ACTIVA
        )
    ).scalar_one_or_none()

    if not categoria:
        raise HTTPException(status_code=404, detail="No se encontró esa categoría.")

    # 3. Validar subcategoría si se proporcionó
    if data.subcategoria_id:
        from app.models.subcategoria import Subcategoria
        subcategoria = db.execute(
            select(Subcategoria).where(
                Subcategoria.id == data.subcategoria_id,
                Subcategoria.categoria_id == data.categoria_id
            )
        ).scalar_one_or_none()
        if not subcategoria:
            raise HTTPException(status_code=400, detail="La subcategoría no pertenece a la categoría seleccionada.")
    
    # 4. Manejo de Cuotas
    # DECISIÓN DE PRODUCTO: Todo consumo con tarjeta de crédito genera siempre un grupo de cuotas,
    # aunque sea de un solo pago. Se unifica el modelo de datos.
    if data.metodo_pago == MetodoPago.CREDITO and data.tarjeta_id and not data.es_cuota_hija and not data.es_padre_cuotas:
        from app.schemas.transaccion import InfoCuotas
        data.es_padre_cuotas = True
        if not data.info_cuotas:
            data.info_cuotas = InfoCuotas(
                cantidad_cuotas=1,
                cuota_inicial=1,
                tiene_interes=False,
                tasa_interes=None,
                monto_total=data.monto,
                proximo_resumen=False
            )

    if data.es_padre_cuotas:
        if not data.info_cuotas:
            raise HTTPException(status_code=400, detail="Para registrar una compra en cuotas, completá los datos de las cuotas.")
        from app.services import cuotas_sin_tarjeta_service as cst
        sin_tarjeta = cst.es_sin_tarjeta(data.tarjeta_id, data.metodo_pago)
        if sin_tarjeta:
            cst.validar_cuenta(billetera, data.tipo)
            # VD: la cuota elegida no sale antes de la compra ni más de un año después de hoy
            if data.primer_vencimiento_manual is not None:
                cst.validar_primera_cuota(data.primer_vencimiento_manual, data.fecha)

        # Crear transaccion padre (no impacta saldo)
        nueva_transaccion = Transaccion(
            **data.model_dump(exclude={"usuario_id", "info_cuotas", "monto", "factura_id"}),
            usuario_id=usuario_id,
            monto=data.info_cuotas.monto_total # Guardamos el total en el padre para registro
        )
        # VG: el padre sin tarjeta nunca mueve el saldo (lo mueven sus cuotas)
        nueva_transaccion.saldo_aplicado = sin_tarjeta or not _queda_pendiente_por_fecha(nueva_transaccion)
        db.add(nueva_transaccion)
        db.flush()

        # Calculo unificado de plan de cuotas (fase_ec1_cuotas_tna)
        monto_total = data.info_cuotas.monto_total
        cant = max(1, data.info_cuotas.cantidad_cuotas)
        tasa_mensual = (
            tna_a_mensual(data.info_cuotas.tasa_interes)
            if data.info_cuotas.tiene_interes and data.info_cuotas.tasa_interes and data.info_cuotas.tasa_interes > 0
            else None
        )
        plan_cuotas = calcular_plan_cuotas(monto_total, cant, tasa_mensual)
        monto_cuota = plan_cuotas["monto_cuota"]
        total_financiado = plan_cuotas["total_financiado"]

        if data.metodo_pago == MetodoPago.CREDITO and not data.tarjeta_id:
            raise HTTPException(
                status_code=422,
                detail="Tenés que seleccionar una tarjeta para registrar una compra en cuotas con crédito."
            )

        # Determinar primer vencimiento
        primer_vencimiento = None
        if data.metodo_pago == MetodoPago.CREDITO and data.tarjeta_id:
            tarjeta = _validar_tarjeta(db, data.tarjeta_id, usuario_id)
            proximo_resumen = data.info_cuotas.proximo_resumen if data.info_cuotas else False
            if data.info_cuotas and data.info_cuotas.cuota_inicial > 1:
                # Decisión 1: con cuota_inicial > 1 y tarjeta, el vencimiento de la cuota N es el resumen vigente al momento de cargar
                primer_vencimiento = calendario_tarjeta_service.vencimiento_proximo(tarjeta, hoy_argentina())
            else:
                _, primer_vencimiento = calendario_tarjeta_service.resumen_de_compra(
                    tarjeta, data.fecha, proximo_resumen
                )
        elif data.primer_vencimiento_manual:
            primer_vencimiento = data.primer_vencimiento_manual
        else:
            # Comportamiento anterior: mes siguiente
            primer_vencimiento = data.fecha + relativedelta(months=1)

        grupo = GrupoCuotas(
            usuario_id=usuario_id,
            transaccion_padre_id=nueva_transaccion.id,
            tarjeta_id=data.tarjeta_id,
            descripcion=data.descripcion,
            monto_total=monto_total,
            cantidad_cuotas=cant,
            tiene_interes=data.info_cuotas.tiene_interes,
            tasa_interes=data.info_cuotas.tasa_interes,
            total_financiado=total_financiado,
            precio_contado=data.info_cuotas.precio_contado,
            moneda=data.moneda,
            primer_vencimiento=primer_vencimiento
        )
        db.add(grupo)
        db.flush()

        # Generar cuotas usando el nuevo servicio
        cuotas_service.crear_cuotas(
            db=db,
            transaccion_padre=nueva_transaccion,
            grupo=grupo,
            cantidad_cuotas=cant,
            primer_vencimiento=primer_vencimiento,
            monto_cuota=monto_cuota,
            usuario_id=str(usuario_id),
            cuota_inicial=data.info_cuotas.cuota_inicial
        )
        
        # Actualizar la transaccion padre con el link al grupo (opcional pero util)
        nueva_transaccion.grupo_cuotas_id = grupo.id

        # Aviso de presupuesto también para compras con crédito o en cuotas (fase_ea_presupuestos, decisión 3)
        presupuesto_service.registrar_impacto_presupuesto(db, nueva_transaccion, revertir=False, commit=False)

        # Marcar factura específica si vino en cuotas
        if factura_a_marcar:
            from app.services import factura_service
            factura_service.marcar_pagada(
                db=db,
                factura_id=factura_a_marcar.id,
                usuario_id=usuario_id,
                transaccion_id=nueva_transaccion.id,
                pagada_automaticamente=False,
                commit=False
            )
        else:
            from app.services import factura_service
            factura_service.marcar_pagada_por_coincidencia(
                db=db,
                transaccion=nueva_transaccion,
                commit=False
            )

        if commit:
            db.commit()
            db.refresh(nueva_transaccion)
        else:
            db.flush()
        return nueva_transaccion

    # 3. Transacción normal
    if data.tarjeta_id:
        _validar_tarjeta(db, data.tarjeta_id, usuario_id)

    nueva_transaccion = Transaccion(
        **data.model_dump(exclude={"usuario_id", "info_cuotas", "factura_id"}),
        usuario_id=usuario_id
    )
    if es_moneda_original_usd and data.moneda == Moneda.ARS and data.tipo == TipoTransaccion.EGRESO:
        nueva_transaccion.cotizacion_aplicada = data.cotizacion_aplicada
        nueva_transaccion.tipo_dolar_usado = data.tipo_dolar_usado
    nueva_transaccion.saldo_aplicado = not _queda_pendiente_por_fecha(nueva_transaccion)
    
    # 4. Actualizar saldo solo si es confirmada, es hoy o pasada, y NO es crédito
    # (El crédito impacta vía el pago del resumen consolidado)
    if _afecta_saldo(nueva_transaccion):
        impacto = nueva_transaccion.monto if nueva_transaccion.tipo == TipoTransaccion.INGRESO else -nueva_transaccion.monto
        aplicar_impacto_saldo(billetera, impacto, nueva_transaccion.fecha)
        if nueva_transaccion.tipo != TipoTransaccion.INGRESO and billetera.saldo_actual <= 0:
            try:
                from app.services.notificacion_service import obtener_configuracion, resolver_canales_notificacion, crear_notificacion
                from app.models.notificacion import TipoNotificacion, NivelNotificacion
                config = obtener_configuracion(db, usuario_id, commit=False)
                canales = resolver_canales_notificacion(config, TipoNotificacion.SALDO_CERO)
                if canales is not None:
                    canal_web, canal_whatsapp = canales
                    if nueva_transaccion.origen == OrigenTransaccion.IA_WPP:
                        canal_whatsapp = False
                    crear_notificacion(
                        db=db,
                        usuario_id=usuario_id,
                        tipo=TipoNotificacion.SALDO_CERO,
                        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                        mensaje=texto_billetera_sin_saldo(billetera.nombre_visible),
                        entidad_tipo="billetera",
                        entidad_id=billetera.id,
                        deep_link="/app/billeteras",
                        canal_web=canal_web,
                        canal_whatsapp=canal_whatsapp,
                        commit=False,
                        datos_template={"billetera_nombre": billetera.nombre_visible},
                    )
            except Exception:
                logger.warning("No se pudo crear la notificación de saldo en cero al crear la transacción", exc_info=True)

    # Impacto en presupuestos
    presupuesto_service.registrar_impacto_presupuesto(db, nueva_transaccion, revertir=False, commit=False)

    db.add(nueva_transaccion)
    db.flush()

    # Marcado de facturas (Decisión 2 y 3)
    if factura_a_marcar:
        from app.services import factura_service
        factura_service.marcar_pagada(
            db=db,
            factura_id=factura_a_marcar.id,
            usuario_id=usuario_id,
            transaccion_id=nueva_transaccion.id,
            pagada_automaticamente=False,
            commit=False
        )
    elif nueva_transaccion.tipo == TipoTransaccion.EGRESO and not getattr(data, "es_cuota_hija", False) and not getattr(data, "es_padre_cuotas", False):
        from app.services import factura_service
        factura_service.marcar_pagada_por_coincidencia(
            db=db,
            transaccion=nueva_transaccion,
            commit=False
        )

    if commit:
        db.commit()
        db.refresh(nueva_transaccion)
    else:
        db.flush()
    
    return nueva_transaccion


def actualizar_transaccion(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    data: TransaccionUpdate,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> Transaccion:
    transaccion = obtener_transaccion(db, usuario_id, transaccion_id)
    datos_grupo = data.model_dump(exclude_unset=True)
    cambian = {
        c: datos_grupo[c] for c in CAMPOS_DE_PLATA
        if c in datos_grupo and str(datos_grupo[c]) != str(getattr(transaccion, c, None))
        and datos_grupo[c] != getattr(transaccion, c, None)
    }
    corrige_compra = bool(cambian) and _compra_corregible(db, transaccion, cambian)
    if cambian and not corrige_compra:
        frenar_si_es_de_grupo(db, transaccion, eliminar=False)
        _frenar_reintegro_de_grupo(db, transaccion)
    if transaccion.movimiento_deuda_id is not None:
        datos_deuda = data.model_dump(exclude_unset=True)
        if any(
            c in datos_deuda and str(datos_deuda[c]) != str(getattr(transaccion, c, None))
            and datos_deuda[c] != getattr(transaccion, c, None)
            for c in ("monto", "moneda", "tipo", "billetera_id", "tarjeta_id", "metodo_pago", "fecha", "estado_verificacion")
        ):
            raise HTTPException(status_code=400, detail=TEXTO_DEUDA_EDITAR)
    
    # D6: si la compra tiene espejo reintegro y cambia billetera_id, tarjeta_id, metodo_pago o moneda:
    # 400 "Primero quitá el reintegro para cambiar el medio de pago o la billetera."
    tiene_espejo = db.execute(
        select(Transaccion.id).where(
            Transaccion.reintegro_de_id == transaccion.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
        )
    ).first() is not None
    if tiene_espejo:
        cambia_billetera = data.billetera_id is not None and data.billetera_id != transaccion.billetera_id
        cambia_tarjeta = data.tarjeta_id is not None and data.tarjeta_id != transaccion.tarjeta_id
        cambia_metodo = data.metodo_pago is not None and data.metodo_pago != transaccion.metodo_pago
        cambia_moneda = data.moneda is not None and data.moneda != transaccion.moneda
        if cambia_billetera or cambia_tarjeta or cambia_metodo or cambia_moneda:
            raise HTTPException(
                status_code=400,
                detail="Primero quitá el reintegro para cambiar el medio de pago o la billetera.",
            )

    # Validar que la nueva moneda (o la actual) coincida con la nueva billetera (o la actual)
    billetera_id = data.billetera_id if data.billetera_id is not None else transaccion.billetera_id
    billetera = db.get(Billetera, billetera_id)
    if not billetera or billetera.usuario_id != usuario_id:
        raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
    from app.services.plazo_fijo_service import controlar_plazo_fijo
    controlar_plazo_fijo(billetera)
    
    _validar_moneda_coincide(data.moneda if data.moneda is not None else transaccion.moneda, billetera)

    # Validar tarjeta si se actualiza tarjeta_id
    if data.tarjeta_id is not None:
        _validar_tarjeta(db, data.tarjeta_id, usuario_id)

    # Impacto en presupuestos (Revertir con datos viejos)
    presupuesto_service.registrar_impacto_presupuesto(db, transaccion, revertir=True, commit=False)

    CAMPOS_FINANCIEROS_CUOTA = {
        'monto', 'moneda', 'tipo', 'billetera_id',
        'tarjeta_id', 'metodo_pago', 'fecha', 'estado_verificacion'
    }

    # Si es una transacción de cuotas, verificar que solo se editen campos permitidos
    if transaccion.es_cuota_hija or transaccion.es_padre_cuotas:
        datos_update = data.model_dump(exclude_unset=True)
        campos_financieros_modificados = []

        for campo in CAMPOS_FINANCIEROS_CUOTA:
            if campo in datos_update:
                valor_actual = getattr(transaccion, campo, None)
                valor_nuevo = datos_update[campo]
                # Comparar con conversión de tipos para evitar falsos positivos
                if str(valor_actual) != str(valor_nuevo) and valor_actual != valor_nuevo:
                    campos_financieros_modificados.append(campo)

        if campos_financieros_modificados:
            raise HTTPException(
                status_code=400,
                detail=(
                    "En una compra en cuotas solo se pueden cambiar "
                    "la descripción y la categoría."
                ),
            )

    tipo_final = data.tipo if data.tipo is not None else transaccion.tipo
    if tipo_final == TipoTransaccion.INGRESO:
        metodo_final = data.metodo_pago if data.metodo_pago is not None else transaccion.metodo_pago
        if metodo_final in (MetodoPago.DEBITO, MetodoPago.CREDITO):
            b_id = data.billetera_id or transaccion.billetera_id
            b_obj = db.get(Billetera, b_id) if b_id else None
            data.metodo_pago = MetodoPago.EFECTIVO if (b_obj and getattr(b_obj, "es_efectivo", False)) else MetodoPago.TRANSFERENCIA

    impacto_saldo_cambia = any([
        data.monto is not None,
        data.tipo is not None,
        data.billetera_id is not None and data.billetera_id != transaccion.billetera_id,
        data.fecha is not None,
        data.estado_verificacion is not None,
        data.metodo_pago is not None and data.metodo_pago != transaccion.metodo_pago
    ])
    
    if impacto_saldo_cambia:
        # Bloquear juntas la billetera vieja y la nueva antes de revertir
        b_ids = [transaccion.billetera_id]
        if data.billetera_id is not None:
            b_ids.append(data.billetera_id)
        bloqueadas = bloquear_billeteras(db, b_ids, usuario_id)

        # Revertir impacto anterior si existia
        if _afecta_saldo(transaccion) and transaccion.saldo_aplicado:
            billetera_vieja = bloqueadas.get(transaccion.billetera_id) or db.get(Billetera, transaccion.billetera_id)
            if billetera_vieja:
                try:
                    _validar_moneda_coincide(transaccion.moneda, billetera_vieja)
                    impacto_viejo = transaccion.monto if transaccion.tipo == TipoTransaccion.INGRESO else -transaccion.monto
                    aplicar_impacto_saldo(billetera_vieja, -impacto_viejo, transaccion.fecha)
                except Exception as e:
                    logger.error(f"Inconsistencia al revertir saldo de billetera vieja {billetera_vieja.id} para tx {transaccion.id}: {e}")

        update_data = data.model_dump(exclude_unset=True)
        if "descripcion" in update_data and update_data["descripcion"] is None:
            update_data["descripcion"] = ""
        for key, value in update_data.items():
            setattr(transaccion, key, value)

        # Aplicar nuevo impacto
        if _afecta_saldo(transaccion):
            billetera_nueva = bloqueadas.get(transaccion.billetera_id) or db.get(Billetera, transaccion.billetera_id)
            if not billetera_nueva or billetera_nueva.usuario_id != usuario_id:
                raise HTTPException(status_code=404, detail="No se encontró esa billetera.")

            _validar_moneda_coincide(transaccion.moneda, billetera_nueva)
            impacto_nuevo = transaccion.monto if transaccion.tipo == TipoTransaccion.INGRESO else -transaccion.monto
            aplicar_impacto_saldo(billetera_nueva, impacto_nuevo, transaccion.fecha)
            if transaccion.tipo != TipoTransaccion.INGRESO and billetera_nueva.saldo_actual <= 0:
                try:
                    from app.services.notificacion_service import obtener_configuracion, resolver_canales_notificacion, crear_notificacion
                    from app.models.notificacion import TipoNotificacion, NivelNotificacion
                    config = obtener_configuracion(db, usuario_id, commit=False)
                    canales = resolver_canales_notificacion(config, TipoNotificacion.SALDO_CERO)
                    if canales is not None:
                        canal_web, canal_whatsapp = canales
                        crear_notificacion(
                            db=db,
                            usuario_id=usuario_id,
                            tipo=TipoNotificacion.SALDO_CERO,
                            nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                            mensaje=texto_billetera_sin_saldo(billetera_nueva.nombre_visible),
                            entidad_tipo="billetera",
                            entidad_id=billetera_nueva.id,
                            deep_link="/app/billeteras",
                            canal_web=canal_web,
                            canal_whatsapp=canal_whatsapp,
                            commit=False,
                            datos_template={"billetera_nombre": billetera_nueva.nombre_visible},
                        )
                except Exception:
                    logger.warning("No se pudo crear la notificación de saldo en cero al actualizar la transacción", exc_info=True)

        # Actualizar estado de saldo_aplicado con los datos nuevos tras aplicar cambios de saldo
        transaccion.saldo_aplicado = not _queda_pendiente_por_fecha(transaccion)
    else:
        update_data = data.model_dump(exclude_unset=True)
        if "descripcion" in update_data and update_data["descripcion"] is None:
            update_data["descripcion"] = ""
        for key, value in update_data.items():
            setattr(transaccion, key, value)
            
    # Impacto en presupuestos (Aplicar con datos nuevos)
    presupuesto_service.registrar_impacto_presupuesto(db, transaccion, revertir=False, commit=False)

    if corrige_compra and "fecha" in cambian:
        _seguir_la_fecha_de_la_compra(db, transaccion)

    # División de gastos (7.14 D2): si cambia categoría o subcategoría, sus espejos "parte" marcados la siguen.
    if "categoria_id" in update_data or "subcategoria_id" in update_data:
        espejos_grupo = db.execute(
            select(Transaccion).where(
                Transaccion.reintegro_de_id == transaccion.id,
                Transaccion.tipo_espejo == "parte",
                Transaccion.anotacion_division_id.is_not(None),
            )
        ).scalars().all()
        for esp in espejos_grupo:
            if esp.tipo == TipoTransaccion.EGRESO:
                presupuesto_service.registrar_impacto_presupuesto(db, esp, revertir=True, commit=False)
            esp.categoria_id, esp.subcategoria_id = transaccion.categoria_id, transaccion.subcategoria_id
            if esp.tipo == TipoTransaccion.EGRESO:
                presupuesto_service.registrar_impacto_presupuesto(db, esp, revertir=False, commit=False)

    if commit:
        db.commit()
        db.refresh(transaccion)
    else:
        db.flush()

    return transaccion


def eliminar_transaccion(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
    desde_reintegro: bool = False,  # lo pasa reintegro_service, que ya hizo su control
):
    from app.services import factura_service
    transaccion = obtener_transaccion(db, usuario_id, transaccion_id)
    frenar_si_es_de_grupo(db, transaccion, eliminar=True)
    compra_de_grupo = None if desde_reintegro else _compra_de_grupo_de(db, transaccion)
    if compra_de_grupo is not None:
        if reintegro_repartido(db, compra_de_grupo):
            raise HTTPException(status_code=400, detail=TEXTO_REINTEGRO_DE_GRUPO)
        from app.services import reintegro_service
        resultado = eliminar_transaccion(
            db, usuario_id, transaccion_id, commit=False, desde_reintegro=True
        )
        reintegro_service.ajustar_reintegro_de_mas(db, compra_de_grupo)
        if commit:
            db.commit()
        return resultado
    if _anotacion_de_grupo(db, transaccion) is not None:
        # Compra de un grupo borrado (una cuota lleva a su compra entera, como siempre).
        if transaccion.es_cuota_hija:
            transaccion = db.execute(
                select(Transaccion)
                .join(GrupoCuotas, GrupoCuotas.transaccion_padre_id == Transaccion.id)
                .where(GrupoCuotas.id == transaccion.grupo_cuotas_id)
            ).scalar_one()
        _soltar_compra_de_grupo(db, transaccion)
    if transaccion.movimiento_deuda_id is not None:
        raise HTTPException(status_code=400, detail=TEXTO_DEUDA_ELIMINAR)
    
    # Bloquear al principio la billetera de la transacción y las de sus percepciones (pago_origen_id)
    percepciones_billeteras = db.execute(
        select(Transaccion.billetera_id).where(Transaccion.pago_origen_id == transaccion.id)
    ).scalars().all()
    billeteras_a_bloquear = [transaccion.billetera_id] + list(percepciones_billeteras)
    bloquear_billeteras(db, billeteras_a_bloquear, usuario_id)

    # D6: Si se borra la compra, antes se borran sus espejos reintegro, y los espejos parte revierten a ingreso.
    espejos_ids = db.execute(
        select(Transaccion.id).where(
            Transaccion.reintegro_de_id == transaccion.id,
            or_(Transaccion.tipo_espejo == "reintegro", Transaccion.tipo_espejo.is_(None)),
        )
    ).scalars().all()
    for esp_id in espejos_ids:
        if db.get(Transaccion, esp_id) is not None:
            eliminar_transaccion(db, usuario_id, esp_id, commit=False, desde_reintegro=True)

    from app.services import que_es_plata_service
    espejos_parte = db.execute(
        select(Transaccion).where(
            Transaccion.reintegro_de_id == transaccion.id,
            Transaccion.tipo_espejo == "parte",
        )
    ).scalars().all()
    for esp_parte in espejos_parte:
        que_es_plata_service.revertir_parte(db, esp_parte)
    if hasattr(transaccion, "espejos_reintegro"):
        transaccion.espejos_reintegro.clear()

    # Manejo de cascada para cuotas
    if transaccion.es_padre_cuotas or transaccion.es_cuota_hija:
        # 1. Identificar el grupo
        if transaccion.es_padre_cuotas:
            grupo = db.execute(select(GrupoCuotas).where(GrupoCuotas.transaccion_padre_id == transaccion.id)).scalar_one_or_none()
        else:
            grupo = db.get(GrupoCuotas, transaccion.grupo_cuotas_id)
        
        if grupo:
            # 2. Revertir saldo: solo las hijas que movieron el saldo (_afecta_saldo y saldo_aplicado)
            cuotas = db.execute(
                select(Cuota).options(joinedload(Cuota.transaccion)).where(Cuota.grupo_id == grupo.id)
            ).scalars().all()
            for c in cuotas:
                tx_hija = c.transaccion
                if tx_hija and _afecta_saldo(tx_hija) and tx_hija.saldo_aplicado:
                    b = db.get(Billetera, tx_hija.billetera_id)
                    if b:
                        try:
                            _validar_moneda_coincide(tx_hija.moneda, b)
                            impacto_hija = tx_hija.monto if tx_hija.tipo == TipoTransaccion.INGRESO else -tx_hija.monto
                            aplicar_impacto_saldo(b, -impacto_hija, tx_hija.fecha)
                        except Exception as e:
                            logger.critical(f"Error crítico de inconsistencia de moneda al eliminar cuota hija {tx_hija.id}: {e}")
            
            # 3. Romper dependencias circulares antes de borrar
            id_hijas = [c.transaccion_id for c in cuotas]
            id_padre = grupo.transaccion_padre_id
            
            # Nullify references in all transactions involved
            db.execute(
                delete(Cuota).where(Cuota.grupo_id == grupo.id)
            )
            
            # Update involved transactions to remove FK to the group
            from sqlalchemy import update
            where_clause = Transaccion.id == id_padre
            if id_hijas:
                where_clause = or_(where_clause, Transaccion.id.in_(id_hijas))
                
            db.execute(
                update(Transaccion)
                .where(where_clause)
                .values(grupo_cuotas_id=None)
            )
            db.flush()

            # 4. Eliminar en orden
            if id_hijas:
                for h_id in id_hijas:
                    factura_service.al_eliminar_transaccion(db, h_id, commit=False)
            factura_service.al_eliminar_transaccion(db, id_padre, commit=False)
            db.execute(delete(GrupoCuotas).where(GrupoCuotas.id == grupo.id))
            if id_hijas:
                db.execute(delete(Transaccion).where(Transaccion.id.in_(id_hijas)))
            db.execute(delete(Transaccion).where(Transaccion.id == id_padre))
            
            if commit:
                db.commit()
            else:
                db.flush()
            return {"detail": "Grupo de cuotas eliminado."}

    # Revertir impacto en metas si es una transacción vinculada a una meta
    movimiento = None
    if transaccion.movimiento_meta_id is not None:
        from app.models.movimiento_meta import MovimientoMeta
        movimiento = db.get(MovimientoMeta, transaccion.movimiento_meta_id)

    if not movimiento and (transaccion.descripcion.startswith("Aporte a la meta:") or transaccion.descripcion.startswith("Retiro de la meta:")):
        from app.models.meta import Meta
        from app.models.movimiento_meta import MovimientoMeta, TipoMovimientoMeta
        
        prefix_aporte = "Aporte a la meta: "
        prefix_retiro = "Retiro de la meta: "
        
        if transaccion.descripcion.startswith(prefix_aporte):
            meta_nombre = transaccion.descripcion[len(prefix_aporte):]
            tipo_mov = TipoMovimientoMeta.APORTE
        else:
            meta_nombre = transaccion.descripcion[len(prefix_retiro):]
            tipo_mov = TipoMovimientoMeta.RETIRO
            
        meta_hist = db.query(Meta).filter(Meta.usuario_id == usuario_id, Meta.nombre == meta_nombre).first()
        if meta_hist:
            movimiento = db.query(MovimientoMeta).filter(
                MovimientoMeta.meta_id == meta_hist.id,
                MovimientoMeta.billetera_id == transaccion.billetera_id,
                MovimientoMeta.monto == transaccion.monto,
                MovimientoMeta.fecha == transaccion.fecha,
                MovimientoMeta.tipo == tipo_mov
            ).first()

    if movimiento:
        from app.models.meta import Meta
        from app.services import meta_service
        meta = db.get(Meta, movimiento.meta_id)
        db.delete(movimiento)
        db.flush()
        if meta:
            try:
                meta_service.recalcular_acumulado(db, meta)
            except HTTPException:
                if commit:
                    db.rollback()
                raise

    # Reversión de pago de resumen de tarjeta (Etapa 3A y 3B):
    if _tabla_saldo_arrastrado_existe(db):
        # 1. Si esta transacción redujo un saldo arrastrado, se devuelve el saldo a su monto anterior
        #    y si estaba saldado, vuelve a estado activo (Tarea 5.4)
        reducciones_saldo = (
            db.query(PagoSaldoArrastrado)
            .filter(PagoSaldoArrastrado.transaccion_pago_id == transaccion.id)
            .all()
        )
        for red in reducciones_saldo:
            saldo = db.get(SaldoArrastradoTarjeta, red.saldo_arrastrado_id)
            if saldo:
                saldo.monto_restante += red.monto_aplicado
                if saldo.monto_restante > Decimal("0") and saldo.estado == EstadoSaldoArrastrado.SALDADO:
                    saldo.estado = EstadoSaldoArrastrado.ACTIVO
            db.delete(red)

        # 2. Si se elimina el pago que generó un saldo arrastrado, ese saldo desaparece (Tarea 5.3)
        saldos_originados = (
            db.query(SaldoArrastradoTarjeta)
            .filter(SaldoArrastradoTarjeta.transaccion_origen_id == transaccion.id)
            .all()
        )
        for s_orig in saldos_originados:
            db.delete(s_orig)

    # 3. Revertir ÚNICAMENTE las cuotas saldadas por esta transacción (Etapa 3A)
    cuotas_revertir = (
        db.query(Cuota)
        .options(joinedload(Cuota.transaccion))
        .filter(Cuota.transaccion_pago_id == transaccion.id)
        .all()
    )
    for c in cuotas_revertir:
        c.pagada = False
        c.transaccion_pago_id = None
        tx_hija = getattr(c, "transaccion", None)
        if tx_hija is not None and isinstance(c.fecha_vencimiento, date) and getattr(tx_hija, "fecha", None) != c.fecha_vencimiento:
            tx_hija.fecha = c.fecha_vencimiento

    # 4. Reversión de percepción impositiva vinculada a este pago (Etapa 3C - Tarea 4.2 y 4.3)
    percepciones_vinculadas = (
        db.query(Transaccion)
        .filter(Transaccion.pago_origen_id == transaccion.id)
        .all()
    )
    for p in percepciones_vinculadas:
        if _afecta_saldo(p):
            b_p = db.get(Billetera, p.billetera_id)
            if b_p:
                impacto_p = p.monto if p.tipo == TipoTransaccion.INGRESO else -p.monto
                aplicar_impacto_saldo(b_p, -impacto_p, p.fecha)
        presupuesto_service.registrar_impacto_presupuesto(db, p, revertir=True, commit=False)
        db.delete(p)

    # Transaccion normal
    if _afecta_saldo(transaccion) and transaccion.saldo_aplicado:
        billetera = db.get(Billetera, transaccion.billetera_id)
        if billetera:
            try:
                _validar_moneda_coincide(transaccion.moneda, billetera)
                impacto = transaccion.monto if transaccion.tipo == TipoTransaccion.INGRESO else -transaccion.monto
                aplicar_impacto_saldo(billetera, -impacto, transaccion.fecha)
            except Exception as e:
                logger.critical(f"Error crítico de inconsistencia de moneda al eliminar transacción {transaccion.id}: {e}")
            
    # Impacto en presupuestos
    presupuesto_service.registrar_impacto_presupuesto(db, transaccion, revertir=True, commit=False)

    # Reversión de facturas pagadas por esta transacción (Decisión 4)
    factura_service.al_eliminar_transaccion(db, transaccion.id, commit=False)

    db.delete(transaccion)
    if commit:
        db.commit()
    else:
        db.flush()

    return {"detail": "Transacción eliminada."}


def confirmar_transaccion_ia(
    db: Session,
    usuario_id: UUID,
    transaccion_id: UUID,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
) -> Transaccion:
    transaccion = obtener_transaccion(db, usuario_id, transaccion_id)
    
    if transaccion.estado_verificacion != EstadoVerificacionTransaccion.PENDIENTE:
        raise HTTPException(status_code=400, detail="La transacción ya está confirmada o no requiere verificación.")
        
    transaccion.estado_verificacion = EstadoVerificacionTransaccion.CONFIRMADA
    
    # Al confirmar, impacta el saldo si ya confirmada _afecta_saldo da True (Decisión 7)
    if _afecta_saldo(transaccion):
        billetera = db.get(Billetera, transaccion.billetera_id)
        if not billetera:
            raise HTTPException(status_code=404, detail="No se encontró esa billetera.")
        from app.services.plazo_fijo_service import controlar_plazo_fijo
        controlar_plazo_fijo(billetera)
            
        _validar_moneda_coincide(transaccion.moneda, billetera)

        impacto = transaccion.monto if transaccion.tipo == TipoTransaccion.INGRESO else -transaccion.monto
        aplicar_impacto_saldo(billetera, impacto, transaccion.fecha)
        if transaccion.tipo != TipoTransaccion.INGRESO and billetera.saldo_actual <= 0:
            try:
                from app.services.notificacion_service import obtener_configuracion, resolver_canales_notificacion, crear_notificacion
                from app.models.notificacion import TipoNotificacion, NivelNotificacion
                config = obtener_configuracion(db, usuario_id, commit=False)
                canales = resolver_canales_notificacion(config, TipoNotificacion.SALDO_CERO)
                if canales is not None:
                    canal_web, canal_whatsapp = canales
                    crear_notificacion(
                        db=db,
                        usuario_id=usuario_id,
                        tipo=TipoNotificacion.SALDO_CERO,
                        nivel=NivelNotificacion.FINANCIERA_IMPORTANTE,
                        mensaje=texto_billetera_sin_saldo(billetera.nombre_visible),
                        entidad_tipo="billetera",
                        entidad_id=billetera.id,
                        deep_link="/app/billeteras",
                        canal_web=canal_web,
                        canal_whatsapp=canal_whatsapp,
                        commit=False,
                        datos_template={"billetera_nombre": billetera.nombre_visible},
                    )
            except Exception:
                logger.warning("No se pudo crear la notificación de saldo en cero al confirmar la transacción", exc_info=True)

    # Al confirmar, después de aplicar los cambios de saldo, lo mismo con los datos nuevos
    transaccion.saldo_aplicado = not _queda_pendiente_por_fecha(transaccion)

    # Si esta transacción es un pago de resumen de tarjeta (creada por job o manual):
    # 1. Marcar como pagadas las cuotas de dicho resumen (incluye atrasadas que arrastre el resumen) y vincularlas
    if transaccion.pago_resumen_vencimiento and transaccion.tarjeta_id:
        tarjeta_pago = db.get(TarjetaCredito, transaccion.tarjeta_id)
        cota_sql = transaccion.pago_resumen_vencimiento + timedelta(days=28)
        cuotas_candidatas = (
            db.query(Cuota)
            .join(GrupoCuotas, Cuota.grupo_id == GrupoCuotas.id)
            .options(joinedload(Cuota.transaccion), joinedload(Cuota.grupo))
            .filter(
                GrupoCuotas.tarjeta_id == transaccion.tarjeta_id,
                Cuota.pagada == False,
                Cuota.fecha_vencimiento <= cota_sql
            )
            .all()
        )
        cuotas_a_pagar = (
            filtrar_por_resumen_hasta(
                tarjeta_pago,
                transaccion.pago_resumen_vencimiento,
                cuotas_candidatas,
                lambda c: c.fecha_vencimiento,
            )
            if tarjeta_pago is not None
            else [c for c in cuotas_candidatas if c.fecha_vencimiento <= transaccion.pago_resumen_vencimiento]
        )
        for c in cuotas_a_pagar:
            c.pagada = True
            c.transaccion_pago_id = transaccion.id
            tx_hija = getattr(c, "transaccion", None)
            fecha_hija = getattr(tx_hija, "fecha", None)
            if isinstance(fecha_hija, date) and isinstance(transaccion.fecha, date) and fecha_hija > transaccion.fecha:
                tx_hija.fecha = transaccion.fecha
                cant_cuotas = c.grupo.cantidad_cuotas if c.grupo else 1
                if isinstance(cant_cuotas, int) and cant_cuotas > 1:
                    presupuesto_service.registrar_impacto_presupuesto(
                        db, tx_hija, revertir=False, commit=False
                    )

        # 2. Cancelar cualquier saldo arrastrado activo para esta tarjeta hasta este vencimiento (Tarea 6.2)
        if _tabla_saldo_arrastrado_existe(db):
            saldos_activos = (
                db.query(SaldoArrastradoTarjeta)
                .filter(
                    SaldoArrastradoTarjeta.tarjeta_id == transaccion.tarjeta_id,
                    SaldoArrastradoTarjeta.estado == EstadoSaldoArrastrado.ACTIVO,
                    SaldoArrastradoTarjeta.fecha_vencimiento_resumen <= transaccion.pago_resumen_vencimiento
                )
                .all()
            )
            for s in saldos_activos:
                if s.monto_restante > Decimal("0"):
                    monto_ap = s.monto_restante
                    s.monto_restante = Decimal("0")
                    s.estado = EstadoSaldoArrastrado.SALDADO
                    db.add(PagoSaldoArrastrado(
                        saldo_arrastrado_id=s.id,
                        transaccion_pago_id=transaccion.id,
                        monto_aplicado=monto_ap
                    ))
            
    # Impacto en presupuestos
    presupuesto_service.registrar_impacto_presupuesto(db, transaccion, revertir=False, commit=False)

    if commit:
        db.commit()
        db.refresh(transaccion)
    else:
        db.flush()

    return transaccion



def obtener_pendientes_ia(db: Session, usuario_id: UUID, skip: int = 0, limit: int = 100):
    return db.execute(
        select(Transaccion).where(
            Transaccion.usuario_id == usuario_id,
            Transaccion.estado_verificacion == EstadoVerificacionTransaccion.PENDIENTE,
            Transaccion.origen.in_([
                OrigenTransaccion.IA_WPP,
                OrigenTransaccion.IA_PDF,
            ]),
            Transaccion.es_padre_cuotas == False,
        )
        .options(joinedload(Transaccion.subcategoria))
        .order_by(desc(Transaccion.fecha), desc(Transaccion.fecha_creacion))
        .offset(skip)
        .limit(limit)
    ).scalars().all()
