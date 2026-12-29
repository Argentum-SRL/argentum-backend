import logging
from dataclasses import dataclass
from uuid import UUID, uuid4
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import calendar
from typing import Optional, List
from sqlalchemy import select, func, or_, desc, and_, delete as sa_delete, update as sa_update
from sqlalchemy.orm import Session, joinedload, selectinload
from fastapi import HTTPException

from app.models.presupuesto import Presupuesto, PeriodoPresupuestoTipo, RenovacionPresupuesto, EstadoPresupuesto
from app.models.presupuesto_categoria import PresupuestoCategoria
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.transaccion import Transaccion, TipoTransaccion, EstadoVerificacionTransaccion
from app.models.categoria import Categoria, TipoCategoria
from app.models.subcategoria import Subcategoria
from app.models.notificacion import Notificacion, TipoNotificacion, NivelNotificacion
from app.models.usuario import Usuario, Moneda
from app.schemas.presupuesto import PresupuestoCreate, PresupuestoUpdate
from app.core.politica_notificaciones import (
    aviso_activo,
    puede_salir_por_whatsapp,
)
from app.services.definiciones_service import (
    Naturaleza,
    cond_cuota_de_varias,
    condicion_gasto,
    naturaleza,
)
from app.services.notificacion_service import crear_notificacion, obtener_configuracion
from app.services.presupuesto_alertas import (
    alertas_por_defecto,
    extraer_umbrales_avisados,
    grupo_alerta,
    umbral_a_avisar,
    validar_alertas,
)
from app.services.textos_avisos_web import (
    texto_presupuesto_limite,
    texto_presupuesto_superado,
)
from app.services.whatsapp_service import enviar_whatsapp_template, enviar_whatsapp
from app.utils.fecha import hoy_argentina
from app.services.presupuesto_sugerencias_reglas import SUBCATEGORIAS_FIJAS

logger = logging.getLogger(__name__)

def _validar_categorias_presupuesto(db: Session, categorias_input: List, usuario_id: Optional[UUID] = None) -> None:
    if not categorias_input:
        return

    cat_ids = {c.categoria_id for c in categorias_input if c.categoria_id}
    subcat_ids = {c.subcategoria_id for c in categorias_input if getattr(c, 'subcategoria_id', None)}

    if cat_ids:
        query = select(Categoria).where(Categoria.id.in_(cat_ids))
        cats = db.execute(query).scalars().all()
        found_cat_ids = {c.id for c in cats}
        if len(found_cat_ids) != len(cat_ids):
            raise HTTPException(status_code=404, detail="No se encontró esa categoría.")
        for cat in cats:
            if cat.tipo != TipoCategoria.EGRESO:
                raise HTTPException(
                    status_code=400,
                    detail="Un presupuesto solo puede tener categorías de gasto.",
                )

    if subcat_ids:
        query = select(Subcategoria).options(joinedload(Subcategoria.categoria)).where(Subcategoria.id.in_(subcat_ids))
        subs = db.execute(query).scalars().all()
        found_subcat_ids = {s.id for s in subs}
        if len(found_subcat_ids) != len(subcat_ids):
            raise HTTPException(status_code=404, detail="No se encontró esa categoría.")
        for sub in subs:
            if sub.categoria and sub.categoria.tipo != TipoCategoria.EGRESO:
                raise HTTPException(
                    status_code=400,
                    detail="Un presupuesto solo puede tener categorías de gasto.",
                )
        for c in categorias_input:
            if c.categoria_id and getattr(c, 'subcategoria_id', None):
                sub = next((s for s in subs if s.id == c.subcategoria_id), None)
                if sub and sub.categoria_id != c.categoria_id:
                    raise HTTPException(
                        status_code=400,
                        detail="Esa subcategoría no es de la categoría elegida.",
                    )

from app.utils.formato import formatear_monto

def calcular_fechas_periodo(
    periodo: str | PeriodoPresupuestoTipo, 
    fecha_referencia: date, 
    usuario: Optional[Usuario] = None
) -> tuple[date, date]:
    periodo_str = periodo.value if hasattr(periodo, "value") else str(periodo)
    year = fecha_referencia.year
    month = fecha_referencia.month
    
    if periodo_str == PeriodoPresupuestoTipo.MENSUAL.value:
        if usuario is not None:
            from app.services.dashboard_service import get_ciclo_fechas
            return get_ciclo_fechas(usuario, fecha_referencia)
        fecha_inicio = date(year, month, 1)
        fecha_fin = date(year, month, calendar.monthrange(year, month)[1])
        return fecha_inicio, fecha_fin
        
    if periodo_str == PeriodoPresupuestoTipo.QUINCENAL.value:
        if fecha_referencia.day <= 15:
            fecha_inicio = date(year, month, 1)
            fecha_fin = date(year, month, 15)
        else:
            fecha_inicio = date(year, month, 16)
            fecha_fin = date(year, month, calendar.monthrange(year, month)[1])
        return fecha_inicio, fecha_fin
        
    if periodo_str == PeriodoPresupuestoTipo.SEMANAL.value:
        weekday = fecha_referencia.weekday() # 0=Lunes
        fecha_inicio = fecha_referencia - timedelta(days=weekday)
        fecha_fin = fecha_inicio + timedelta(days=6)
        return fecha_inicio, fecha_fin
    
    raise ValueError(f"Periodo no reconocido: {periodo}")

class GastoPresupuesto(Decimal):
    """
    Subclase de Decimal que encapsula el gasto total del presupuesto manteniendo
    total compatibilidad numérica hacia atrás con cualquier consumidor existente
    (comparaciones, float(), sumas, formateos, etc.), y exponiendo además el
    desglose por moneda y montos sin cotización.
    """
    gasto_total: Decimal
    monto_propio: Decimal
    monto_convertido: Decimal
    monto_sin_cotizacion: Decimal
    moneda_sin_cotizacion: Optional[str]

    def __new__(
        cls, 
        total: Decimal | str | float | int, 
        propio: Decimal | str | float | int = Decimal("0"), 
        convertido: Decimal | str | float | int = Decimal("0"), 
        sin_cotizacion: Decimal | str | float | int = Decimal("0"), 
        moneda_sin_cotizacion: Optional[str] = None
    ):
        dec_total = Decimal(str(total)).quantize(Decimal("0.01"))
        instance = super().__new__(cls, dec_total)
        instance.gasto_total = dec_total
        instance.monto_propio = Decimal(str(propio)).quantize(Decimal("0.01"))
        instance.monto_convertido = Decimal(str(convertido)).quantize(Decimal("0.01"))
        instance.monto_sin_cotizacion = Decimal(str(sin_cotizacion)).quantize(Decimal("0.01"))
        instance.moneda_sin_cotizacion = moneda_sin_cotizacion
        return instance


def condiciones_categorias(categorias_input: List) -> list:
    """
    Construye las condiciones SQLAlchemy para filtrar transacciones por categoría o subcategoría.
    Si tiene subcategoria_id especificado, aplica solo a esa subcategoría.
    Si tiene categoria_id pero no subcategoria_id, aplica a toda la categoría padre.
    """
    cat_ids = [c.categoria_id for c in categorias_input if c.categoria_id and not getattr(c, 'subcategoria_id', None)]
    subcat_ids = [c.subcategoria_id for c in categorias_input if getattr(c, 'subcategoria_id', None)]

    conditions = []
    if cat_ids:
        conditions.append(or_(
            Transaccion.categoria_id.in_(cat_ids),
            Transaccion.subcategoria_id.in_(
                select(Subcategoria.id).where(Subcategoria.categoria_id.in_(cat_ids))
            )
        ))
    if subcat_ids:
        conditions.append(Transaccion.subcategoria_id.in_(subcat_ids))
    return conditions


def _sumar_filas_gasto(
    db: Session,
    rows,
    presu_moneda_str: str,
    usuario_id: UUID,
    usuario: Optional[Usuario] = None,
) -> GastoPresupuesto:
    """Suma filas de transacciones aplicando la conversión de moneda única de presupuestos."""
    monto_propio = Decimal("0")
    monto_convertido = Decimal("0")
    monto_sin_cotizacion = Decimal("0")
    moneda_sin_cotizacion = None

    txs_otra_moneda = []
    for r in rows:
        r_moneda_str = r.moneda.value if hasattr(r.moneda, "value") else str(r.moneda)
        if r_moneda_str == presu_moneda_str:
            monto_propio += Decimal(str(r.monto))
        else:
            txs_otra_moneda.append(r)

    if txs_otra_moneda:
        fechas_necesarias = {
            r.fecha
            for r in txs_otra_moneda
            if not (r.cotizacion_aplicada and r.cotizacion_aplicada > 0)
        }
        mapa_cotizaciones = {}
        if fechas_necesarias:
            if usuario is None:
                usuario = db.get(Usuario, usuario_id)
            tipo_dolar = getattr(usuario, "tipo_dolar", "blue") or "blue"
            from app.services.dolar_service import obtener_cotizaciones_por_fechas

            mapa_cotizaciones = obtener_cotizaciones_por_fechas(
                db, tipo_dolar, fechas_necesarias
            )

        for r in txs_otra_moneda:
            tx_monto = Decimal(str(r.monto))
            tx_moneda_str = (
                r.moneda.value if hasattr(r.moneda, "value") else str(r.moneda)
            )

            cotizacion = None
            if r.cotizacion_aplicada and r.cotizacion_aplicada > 0:
                cotizacion = Decimal(str(r.cotizacion_aplicada))
            else:
                cot_obj = mapa_cotizaciones.get(r.fecha)
                if cot_obj is not None:
                    cot_val = cot_obj.promedio or cot_obj.venta or cot_obj.compra
                    if cot_val and cot_val > Decimal("0"):
                        cotizacion = Decimal(str(cot_val))

            if cotizacion is None or cotizacion <= Decimal("0"):
                monto_sin_cotizacion += tx_monto
                moneda_sin_cotizacion = tx_moneda_str
                logger.info(
                    "Gasto de %s %s del %s no contabilizado en presupuesto: "
                    "sin cotización disponible.",
                    tx_monto,
                    tx_moneda_str,
                    r.fecha,
                )
                continue

            if presu_moneda_str == "ARS" and tx_moneda_str == "USD":
                conv = (tx_monto * cotizacion).quantize(Decimal("0.01"))
            elif presu_moneda_str == "USD" and tx_moneda_str == "ARS":
                conv = (tx_monto / cotizacion).quantize(Decimal("0.01"))
            else:
                conv = tx_monto

            monto_convertido += conv

    total = monto_propio + monto_convertido
    return GastoPresupuesto(
        total,
        propio=monto_propio,
        convertido=monto_convertido,
        sin_cotizacion=monto_sin_cotizacion,
        moneda_sin_cotizacion=moneda_sin_cotizacion,
    )


def condicion_presupuesto(
    presupuesto_id: Optional[UUID],
    categorias_input: List,
):
    """
    Regla única de pertenencia de una transacción a un presupuesto (híbrido):
    1. excluir_presupuestos=True -> nunca entra en ningún presupuesto.
    2. tx.presupuesto_id == presupuesto_id -> entra siempre (asignación manual directa,
       aunque no coincida la categoría o el presupuesto no tenga categorías).
    3. tx.presupuesto_id IS NULL y coincide con categorías/subcategorías -> entra automático.
    4. tx.presupuesto_id apunta a otro presupuesto -> no entra por categoría.
    """
    ramas = []
    if presupuesto_id is not None:
        ramas.append(Transaccion.presupuesto_id == presupuesto_id)
    conds_cat = condiciones_categorias(categorias_input)
    if conds_cat:
        ramas.append(
            and_(
                Transaccion.presupuesto_id.is_(None),
                or_(*conds_cat),
            )
        )
    if not ramas:
        return None
    return and_(
        Transaccion.excluir_presupuestos.is_(False),
        or_(*ramas),
    )


def calcular_gasto_en_periodo(
    db: Session,
    usuario_id: UUID,
    categorias_input: List,
    fecha_inicio: date,
    fecha_fin: date,
    moneda: Optional[Moneda | str] = None,
    usuario: Optional[Usuario] = None,
    hoy: Optional[date] = None,
    condicion_extra=None,
    presupuesto_id: Optional[UUID] = None,
) -> GastoPresupuesto:
    cond_presu = condicion_presupuesto(presupuesto_id, categorias_input)
    if cond_presu is None:
        return GastoPresupuesto(Decimal("0"))

    presu_moneda_str = "ARS"
    if moneda is not None:
        moneda_enum = moneda if isinstance(moneda, Moneda) else Moneda(moneda)
        presu_moneda_str = (
            moneda_enum.value if hasattr(moneda_enum, "value") else str(moneda_enum)
        )

    ref_hoy = hoy or hoy_argentina()
    cond = condicion_gasto(usuario_id, desde=fecha_inicio, hasta=fecha_fin, hoy=ref_hoy)
    where_clauses = [cond, cond_presu]
    if condicion_extra is not None:
        where_clauses.append(condicion_extra)

    query = select(
        Transaccion.monto,
        Transaccion.moneda,
        Transaccion.fecha,
        Transaccion.cotizacion_aplicada,
    ).where(*where_clauses)

    rows = db.execute(query).all()
    return _sumar_filas_gasto(db, rows, presu_moneda_str, usuario_id, usuario)


def contar_compras_en_periodo(
    db: Session,
    usuario_id: UUID,
    categorias_input: List,
    fecha_inicio: date,
    fecha_fin: date,
    hoy: Optional[date] = None,
    presupuesto_id: Optional[UUID] = None,
) -> int:
    """
    Cuenta las compras confirmadas de egreso del usuario en el período que pertenecen
    al presupuesto (por asignación manual o categoría), con monto > 0 y reintegro nulo.
    """
    cond_presu = condicion_presupuesto(presupuesto_id, categorias_input)
    if cond_presu is None:
        return 0

    ref_hoy = hoy or hoy_argentina()
    cond = condicion_gasto(usuario_id, desde=fecha_inicio, hasta=fecha_fin, hoy=ref_hoy)
    query = select(func.count(Transaccion.id)).where(
        cond,
        cond_presu,
        Transaccion.monto > Decimal("0"),
        Transaccion.reintegro_de_id.is_(None),
    )
    return db.execute(query).scalar() or 0


def condicion_fijo():
    """Expresión SQLAlchemy que identifica gastos fijos (cuotas > 1, suscripciones, subcategorías fijas)."""
    cond_subcats = or_(*[
        and_(Categoria.nombre == cat, Subcategoria.nombre == sub)
        for cat, sub in SUBCATEGORIAS_FIJAS
    ])
    return or_(
        cond_cuota_de_varias(),
        Transaccion.suscripcion_id.is_not(None),
        Transaccion.subcategoria_id.in_(
            select(Subcategoria.id)
            .join(Categoria, Subcategoria.categoria_id == Categoria.id)
            .where(cond_subcats)
        ),
    )


def gasto_fijo_en_periodo(
    db: Session,
    presupuesto: Presupuesto,
    fecha_inicio: date,
    fecha_fin: date,
    hoy: Optional[date] = None,
    usuario: Optional[Usuario] = None,
) -> GastoPresupuesto:
    """Calcula el gasto fijo del presupuesto en el período especificado."""
    return calcular_gasto_en_periodo(
        db,
        presupuesto.usuario_id,
        presupuesto.categorias,
        fecha_inicio,
        fecha_fin,
        moneda=presupuesto.moneda,
        usuario=usuario,
        hoy=hoy,
        condicion_extra=condicion_fijo(),
        presupuesto_id=presupuesto.id,
    )


@dataclass(frozen=True)
class UsoPeriodo:
    # Resultado inmutable del cálculo de uso de un período de presupuesto (Decisión 1.b).
    calculado: GastoPresupuesto
    mostrado: GastoPresupuesto
    supera_limite: bool
    porcentaje: float


def uso_periodo(
    db: Session,
    presupuesto: Presupuesto,
    periodo: PeriodoPresupuesto,
    hoy: Optional[date] = None,
    usuario: Optional[Usuario] = None,
) -> UsoPeriodo:
    # Calcula el uso de un período específico aplicando la regla única de gasto (Decisión 1.c).
    ref_hoy = hoy or hoy_argentina()
    usr = usuario or getattr(presupuesto, "usuario", None)
    calculado = calcular_gasto_en_periodo(
        db,
        presupuesto.usuario_id,
        presupuesto.categorias,
        periodo.fecha_inicio,
        periodo.fecha_fin,
        moneda=presupuesto.moneda,
        usuario=usr,
        hoy=ref_hoy,
        presupuesto_id=presupuesto.id,
    )
    mostrado = calculado if calculado >= Decimal("0") else GastoPresupuesto(Decimal("0"))
    limite = Decimal(str(periodo.monto_limite))
    supera_limite = bool(calculado > limite)
    porcentaje = float((mostrado / limite) * Decimal("100")) if limite > Decimal("0") else 0.0
    return UsoPeriodo(
        calculado=calculado,
        mostrado=mostrado,
        supera_limite=supera_limite,
        porcentaje=porcentaje,
    )


def obtener_periodo_activo(
    db: Optional[Session],
    presupuesto: Presupuesto,
    hoy: Optional[date] = None,
) -> Optional[PeriodoPresupuesto]:
    ref_hoy = hoy or hoy_argentina()
    if not presupuesto.periodos:
        return None
    return next(
        (p for p in presupuesto.periodos if p.fecha_inicio <= ref_hoy <= p.fecha_fin),
        None,
    )


def uso_actual(
    db: Session,
    presupuesto: Presupuesto,
    hoy: Optional[date] = None,
) -> tuple[Optional[PeriodoPresupuesto], Optional[UsoPeriodo]]:
    # Devuelve el período que contiene hoy (sin crearlo) y su UsoPeriodo (Decisión 1.c).
    ref_hoy = hoy or hoy_argentina()
    periodo = obtener_periodo_activo(db, presupuesto, hoy=ref_hoy)
    if periodo is None:
        return None, None
    return periodo, uso_periodo(db, presupuesto, periodo, hoy=ref_hoy, usuario=getattr(presupuesto, "usuario", None))


def obtener_resumen_presupuestos(
    db: Session,
    usuario_id: UUID,
    hoy: Optional[date] = None,
) -> dict:
    """Delega en presupuesto_resumen_service manteniendo la puerta del servicio."""
    from app.services.presupuesto_resumen_service import (
        obtener_resumen_presupuestos as _obtener_resumen,
    )

    ref_hoy = hoy or hoy_argentina()
    return _obtener_resumen(db, usuario_id, hoy=ref_hoy)


def asegurar_periodo(
    db: Session,
    presupuesto: Presupuesto,
    hoy: date,
    usuario: Optional[Usuario] = None,
    crear_siempre: bool = False,
) -> Optional[PeriodoPresupuesto]:
    # Devuelve el período que contiene hoy; si no existe y corresponde crearlo,
    # inserta con on_conflict_do_nothing sobre (presupuesto_id, fecha_inicio) (Decisión 4.c).
    periodo = obtener_periodo_activo(db, presupuesto, hoy=hoy)
    if periodo is not None:
        return periodo

    from app.services.presupuesto_mes_service import (
        acomodar_si_sigue_cobro, cortar_estirado_si_esta_apagado,
    )
    periodo = acomodar_si_sigue_cobro(db, presupuesto, hoy, usuario=usuario)
    if periodo is not None:
        return periodo

    debe_crear = crear_siempre or (
        presupuesto.estado == EstadoPresupuesto.ACTIVO
        and presupuesto.renovacion == RenovacionPresupuesto.AUTOMATICA
    )
    if not debe_crear:
        return None

    usr = usuario or getattr(presupuesto, "usuario", None) or db.get(Usuario, presupuesto.usuario_id)
    nueva_inicio, nueva_fin = calcular_fechas_periodo(presupuesto.periodo, hoy, usuario=usr)
    if presupuesto.periodo == PeriodoPresupuestoTipo.MENSUAL:
        cortar_estirado_si_esta_apagado(presupuesto, usr, nueva_inicio)

    dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

    valores = {
        "id": uuid4(),
        "presupuesto_id": presupuesto.id,
        "fecha_inicio": nueva_inicio,
        "fecha_fin": nueva_fin,
        "monto_limite": presupuesto.monto,
        "fecha_creacion": datetime.now(timezone.utc),
    }
    stmt = dialect_insert(PeriodoPresupuesto).values(**valores).on_conflict_do_nothing(
        index_elements=["presupuesto_id", "fecha_inicio"]
    )
    db.execute(stmt)
    db.flush()

    fila = db.execute(
        select(PeriodoPresupuesto).where(
            PeriodoPresupuesto.presupuesto_id == presupuesto.id,
            PeriodoPresupuesto.fecha_inicio == nueva_inicio,
        )
    ).scalar_one_or_none()
    db.refresh(presupuesto, attribute_names=["periodos"])
    if fila is not None and fila.fecha_inicio <= hoy <= fila.fecha_fin:
        return fila
    return obtener_periodo_activo(db, presupuesto, hoy=hoy)


def obtener_presupuestos(db: Session, usuario_id: UUID, estado: Optional[str] = None) -> List[Presupuesto]:
    if estado == "finalizado":
        return []

    query = (
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.categorias).joinedload(PresupuestoCategoria.categoria),
            selectinload(Presupuesto.categorias).joinedload(PresupuestoCategoria.subcategoria),
            selectinload(Presupuesto.periodos),
            joinedload(Presupuesto.usuario)
        )
        .where(
            Presupuesto.usuario_id == usuario_id,
            Presupuesto.eliminado_en.is_(None)
        )
    )
    
    if estado:
        query = query.where(Presupuesto.estado == estado)
        
    presupuestos = db.execute(query).scalars().all()
    hubo_cambios = False
    hoy = hoy_argentina()
    for presu in presupuestos:
        if presu.estado != EstadoPresupuesto.ACTIVO:
            continue
        antes = obtener_periodo_activo(db, presu, hoy=hoy)
        if antes is None and presu.renovacion == RenovacionPresupuesto.AUTOMATICA:
            creado = asegurar_periodo(db, presu, hoy, usuario=presu.usuario)
            if creado is not None:
                hubo_cambios = True

    if hubo_cambios:
        db.commit()

    return presupuestos

def alertas_por_defecto_usuario(db: Session, usuario_id: UUID) -> list[int]:
    """Devuelve los porcentajes iniciales de aviso según el perfil del usuario."""
    config = obtener_configuracion(db, usuario_id)
    return alertas_por_defecto(config.presupuesto_umbral_1)


def crear_presupuesto(db: Session, usuario_id: UUID, data: PresupuestoCreate) -> Presupuesto:
    if data.monto <= 0:
        raise HTTPException(
            status_code=400,
            detail="El límite tiene que ser mayor a 0.",
        )

    _validar_categorias_presupuesto(db, data.categorias, usuario_id)

    if data.alertas_porcentajes is not None:
        alertas = validar_alertas(data.alertas_porcentajes)
    else:
        config = obtener_configuracion(db, usuario_id, commit=False)
        alertas = alertas_por_defecto(config.presupuesto_umbral_1)

    nombre_limpio = data.nombre.strip()
    nombre_existente = db.execute(
        select(Presupuesto.id).where(
            Presupuesto.usuario_id == usuario_id,
            func.lower(Presupuesto.nombre) == nombre_limpio.lower(),
            Presupuesto.estado.in_([EstadoPresupuesto.ACTIVO, EstadoPresupuesto.PAUSADO])
        )
    ).scalar_one_or_none()
    if nombre_existente:
        raise HTTPException(
            status_code=400,
            detail="Ya tenés un presupuesto con ese nombre. Elegí otro.",
        )

    try:
        moneda_enum = Moneda(data.moneda)
    except ValueError:
        raise HTTPException(status_code=400, detail="Elegí pesos o dólares.")
    try:
        periodo_enum = PeriodoPresupuestoTipo(data.periodo)
    except ValueError:
        raise HTTPException(status_code=400, detail="Elegí cada cuánto se renueva.")
    try:
        renovacion_enum = RenovacionPresupuesto(data.renovacion)
    except ValueError:
        raise HTTPException(status_code=400, detail="Elegí cómo se renueva.")

    # 1. Crear registro Presupuesto
    nuevo_presupuesto = Presupuesto(
        usuario_id=usuario_id,
        nombre=nombre_limpio,
        monto=data.monto,
        moneda=moneda_enum,
        periodo=periodo_enum,
        renovacion=renovacion_enum,
        estado=EstadoPresupuesto.ACTIVO,
        alertas_porcentajes=alertas,
    )
    db.add(nuevo_presupuesto)
    db.flush()
    
    # 2. Crear registros PresupuestoCategoria
    for cat_data in data.categorias:
        pc = PresupuestoCategoria(
            presupuesto_id=nuevo_presupuesto.id,
            categoria_id=cat_data.categoria_id,
            subcategoria_id=cat_data.subcategoria_id
        )
        db.add(pc)
    
    db.flush()

    # 3. Asegurar primer período con restricción única
    usuario = db.get(Usuario, usuario_id)
    hoy = hoy_argentina()
    asegurar_periodo(db, nuevo_presupuesto, hoy, usuario=usuario, crear_siempre=True)
    db.commit()

    # 4. Cargar presupuesto completo con relaciones
    presupuesto_cargado = obtener_presupuesto(db, usuario_id, nuevo_presupuesto.id)

    # 5. Verificar alertas iniciales con uso_periodo del período actual
    periodo_act = obtener_periodo_activo(db, presupuesto_cargado, hoy=hoy)
    if periodo_act is not None:
        uso = uso_periodo(db, presupuesto_cargado, periodo_act, hoy=hoy, usuario=presupuesto_cargado.usuario)
        if uso.mostrado > Decimal("0"):
            verificar_alertas_presupuesto(db, presupuesto_cargado, periodo_act, uso.mostrado)

    return presupuesto_cargado

def obtener_presupuesto(db: Session, usuario_id: UUID, id: UUID) -> Presupuesto:
    query = (
        select(Presupuesto)
        .options(
            joinedload(Presupuesto.usuario),
            selectinload(Presupuesto.categorias).joinedload(PresupuestoCategoria.categoria),
            selectinload(Presupuesto.categorias).joinedload(PresupuestoCategoria.subcategoria),
            selectinload(Presupuesto.periodos)
        )
        .where(
            Presupuesto.id == id,
            Presupuesto.usuario_id == usuario_id,
            Presupuesto.eliminado_en.is_(None)
        )
    )
    presupuesto = db.execute(query).scalar_one_or_none()
    if not presupuesto:
        raise HTTPException(status_code=404, detail="No se encontró ese presupuesto.")
    hoy = hoy_argentina()
    pa = obtener_periodo_activo(db, presupuesto, hoy=hoy)
    if not pa and presupuesto.estado == EstadoPresupuesto.ACTIVO and presupuesto.renovacion == RenovacionPresupuesto.AUTOMATICA:
        creado = asegurar_periodo(db, presupuesto, hoy, usuario=presupuesto.usuario)
        if creado is not None:
            db.commit()

    return presupuesto

def actualizar_presupuesto(db: Session, usuario_id: UUID, id: UUID, data: PresupuestoUpdate) -> Presupuesto:
    alertas_nuevas = None
    if data.alertas_porcentajes is not None:
        alertas_nuevas = validar_alertas(data.alertas_porcentajes)

    presupuesto = obtener_presupuesto(db, usuario_id, id)
    
    if data.nombre is not None:
        nombre_limpio = data.nombre.strip()
        nombre_existente = db.execute(
            select(Presupuesto.id).where(
                Presupuesto.usuario_id == usuario_id,
                func.lower(Presupuesto.nombre) == nombre_limpio.lower(),
                Presupuesto.estado.in_([EstadoPresupuesto.ACTIVO, EstadoPresupuesto.PAUSADO]),
                Presupuesto.id != id
            )
        ).scalar_one_or_none()
        if nombre_existente:
            raise HTTPException(
                status_code=400,
                detail="Ya tenés un presupuesto con ese nombre. Elegí otro.",
            )
        presupuesto.nombre = nombre_limpio
    if data.moneda is not None:
        try:
            presupuesto.moneda = Moneda(data.moneda)
        except ValueError:
            raise HTTPException(status_code=400, detail="Elegí pesos o dólares.")
    if data.renovacion is not None:
        try:
            presupuesto.renovacion = RenovacionPresupuesto(data.renovacion)
        except ValueError:
            raise HTTPException(status_code=400, detail="Elegí cómo se renueva.")
    if alertas_nuevas is not None:
        presupuesto.alertas_porcentajes = alertas_nuevas
        
    periodo_cambio = False
    if data.periodo is not None and data.periodo != (presupuesto.periodo.value if hasattr(presupuesto.periodo, "value") else str(presupuesto.periodo)):
        try:
            presupuesto.periodo = PeriodoPresupuestoTipo(data.periodo)
            periodo_cambio = True
        except ValueError:
            raise HTTPException(status_code=400, detail="Elegí cada cuánto se renueva.")

    if data.categorias is not None:
        _validar_categorias_presupuesto(db, data.categorias, usuario_id)
        presupuesto.categorias.clear()
        for cat_data in data.categorias:
            pc = PresupuestoCategoria(
                presupuesto_id=id,
                categoria_id=cat_data.categoria_id,
                subcategoria_id=cat_data.subcategoria_id
            )
            presupuesto.categorias.append(pc)

    hoy = hoy_argentina()
    periodo_actual = obtener_periodo_activo(db, presupuesto, hoy=hoy)

    if data.monto is not None:
        if data.monto <= 0:
            raise HTTPException(
                status_code=400,
                detail="El límite tiene que ser mayor a 0.",
            )
        presupuesto.monto = data.monto
        if periodo_actual:
            periodo_actual.monto_limite = data.monto

    if periodo_cambio and periodo_actual:
        fecha_inicio, fecha_fin = calcular_fechas_periodo(presupuesto.periodo, hoy, usuario=presupuesto.usuario)
        existente_mismo_inicio = next(
            (p for p in presupuesto.periodos if p.id != periodo_actual.id and p.fecha_inicio == fecha_inicio),
            None,
        )
        if existente_mismo_inicio is not None:
            # QUÉ HACER SI: si la fecha de inicio nueva ya la tiene otro período del mismo presupuesto,
            # se borra el período activo y queda el existente con la fecha_fin y el límite nuevos.
            db.delete(periodo_actual)
            db.flush()
            existente_mismo_inicio.fecha_fin = fecha_fin
            existente_mismo_inicio.monto_limite = presupuesto.monto
            periodo_actual = existente_mismo_inicio
        else:
            periodo_actual.fecha_inicio = fecha_inicio
            periodo_actual.fecha_fin = fecha_fin

    if not periodo_actual and presupuesto.estado == EstadoPresupuesto.ACTIVO and presupuesto.renovacion == RenovacionPresupuesto.AUTOMATICA:
        periodo_actual = asegurar_periodo(db, presupuesto, hoy, usuario=presupuesto.usuario)

    db.commit()

    presupuesto_cargado = obtener_presupuesto(db, usuario_id, id)
    periodo_act = obtener_periodo_activo(db, presupuesto_cargado, hoy=hoy)
    if periodo_act is not None:
        uso = uso_periodo(db, presupuesto_cargado, periodo_act, hoy=hoy, usuario=presupuesto_cargado.usuario)
        if uso.mostrado > Decimal("0"):
            verificar_alertas_presupuesto(db, presupuesto_cargado, periodo_act, uso.mostrado)

    return presupuesto_cargado

def pausar_presupuesto(db: Session, usuario_id: UUID, id: UUID) -> Presupuesto:
    presupuesto = obtener_presupuesto(db, usuario_id, id)
    presupuesto.estado = EstadoPresupuesto.PAUSADO
    db.commit()
    return obtener_presupuesto(db, usuario_id, id)

def reanudar_presupuesto(db: Session, usuario_id: UUID, id: UUID) -> Presupuesto:
    presupuesto = obtener_presupuesto(db, usuario_id, id)
    presupuesto.estado = EstadoPresupuesto.ACTIVO

    hoy = hoy_argentina()
    periodo_actual = obtener_periodo_activo(db, presupuesto, hoy=hoy)
    if not periodo_actual:
        asegurar_periodo(db, presupuesto, hoy, usuario=presupuesto.usuario, crear_siempre=True)

    db.commit()
    return obtener_presupuesto(db, usuario_id, id)

def eliminar_presupuesto(
    db: Session,
    usuario_id: UUID,
    id: UUID,
    commit: bool = True,
) -> None:
    """Elimina definitivamente un presupuesto con sus períodos y categorías."""
    existe = db.execute(
        select(Presupuesto.id).where(
            Presupuesto.id == id,
            Presupuesto.usuario_id == usuario_id,
            Presupuesto.eliminado_en.is_(None),
        )
    ).scalar_one_or_none()
    if not existe:
        raise HTTPException(
            status_code=404,
            detail="No se encontró ese presupuesto.",
        )

    db.execute(
        sa_update(Transaccion)
        .where(Transaccion.presupuesto_id == id)
        .values(presupuesto_id=None)
    )
    db.execute(
        sa_delete(PeriodoPresupuesto).where(
            PeriodoPresupuesto.presupuesto_id == id
        )
    )
    db.execute(
        sa_delete(PresupuestoCategoria).where(
            PresupuestoCategoria.presupuesto_id == id
        )
    )
    db.execute(
        sa_delete(Presupuesto).where(Presupuesto.id == id)
    )
    if commit:
        db.commit()
    else:
        db.flush()


def listar_transacciones_presupuesto(
    db: Session,
    usuario_id: UUID,
    presupuesto_id: UUID,
    hoy: Optional[date] = None,
) -> List[Transaccion]:
    """
    Devuelve las transacciones exactas que cuentan en el período activo del presupuesto
    (tanto por asignación manual directa como por categoría, respetando exclusiones).
    """
    ref_hoy = hoy or hoy_argentina()
    presupuesto = obtener_presupuesto(db, usuario_id, presupuesto_id)
    periodo = obtener_periodo_activo(db, presupuesto, hoy=ref_hoy)
    if periodo is None:
        return []

    cond_presu = condicion_presupuesto(presupuesto.id, presupuesto.categorias)
    if cond_presu is None:
        return []

    cond = condicion_gasto(
        usuario_id,
        desde=periodo.fecha_inicio,
        hasta=periodo.fecha_fin,
        hoy=ref_hoy,
    )
    stmt = (
        select(Transaccion)
        .options(
            joinedload(Transaccion.categoria),
            joinedload(Transaccion.subcategoria),
            joinedload(Transaccion.billetera),
        )
        .where(cond, cond_presu)
        .order_by(desc(Transaccion.fecha), desc(Transaccion.fecha_creacion))
    )
    return list(db.execute(stmt).scalars().all())


def purgar_presupuestos_eliminados(db: Session) -> int:
    """
    Borra definitivamente de la base los presupuestos con eliminado_en de más de 90 días,
    junto con sus períodos y categorías asociadas.
    """
    ahora = datetime.now(timezone.utc)
    limite = ahora - timedelta(days=90)
    presupuestos = db.execute(
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.periodos),
            selectinload(Presupuesto.categorias)
        )
        .where(
            Presupuesto.eliminado_en.is_not(None),
            Presupuesto.eliminado_en < limite
        )
    ).scalars().all()

    total = len(presupuestos)
    for presu in presupuestos:
        for periodo in list(presu.periodos):
            db.delete(periodo)
        for cat in list(presu.categorias):
            db.delete(cat)
        db.delete(presu)

    db.commit()
    return total

def obtener_historial(db: Session, usuario_id: UUID, presupuesto_id: UUID) -> List[PeriodoPresupuesto]:
    query = (
        select(PeriodoPresupuesto)
        .where(
            PeriodoPresupuesto.presupuesto_id == presupuesto_id,
            Presupuesto.usuario_id == usuario_id
        )
        .join(Presupuesto)
        .order_by(desc(PeriodoPresupuesto.fecha_inicio))
    )
    return db.execute(query).scalars().all()

def registrar_impacto_presupuesto(
    db: Session,
    transaccion: Transaccion,
    revertir: bool = False,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
):
    # Calcula el uso del período activo tras una transacción de egreso y verifica alertas (Decisión 3).
    # No escribe ninguna columna en periodos_presupuesto.
    # La transacción tiene que estar en la base para que el usado derivado la cuente
    # (crear_transaccion y otros llamadores la agregan a la sesión después de esta llamada).
    if not revertir and transaccion not in db:
        db.add(transaccion)
    db.flush()

    if revertir:
        return
    if transaccion.tipo != TipoTransaccion.EGRESO:
        return
    if getattr(transaccion, "excluir_presupuestos", False):
        return
    nat_tx = naturaleza(transaccion)
    if nat_tx in (Naturaleza.APORTE_META, Naturaleza.RETIRO_META):
        return
    hoy = hoy_argentina()
    if transaccion.fecha > hoy:
        return
    if nat_tx is not Naturaleza.CUOTA_HIJA and transaccion.estado_verificacion not in [
        EstadoVerificacionTransaccion.CONFIRMADA,
        None,
    ]:
        return

    presupuestos = db.execute(
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.periodos),
            selectinload(Presupuesto.categorias),
            joinedload(Presupuesto.usuario)
        )
        .where(
            Presupuesto.usuario_id == transaccion.usuario_id,
            Presupuesto.estado == EstadoPresupuesto.ACTIVO,
            Presupuesto.eliminado_en.is_(None),
        )
    ).scalars().all()

    # Resolver categoría si solo tiene subcategoría
    tx_cat_id = transaccion.categoria_id
    if not tx_cat_id and transaccion.subcategoria_id:
        sub = db.get(Subcategoria, transaccion.subcategoria_id)
        if sub:
            tx_cat_id = sub.categoria_id

    tx_presu_id = getattr(transaccion, "presupuesto_id", None)

    for presu in presupuestos:
        aplica = False
        if tx_presu_id is not None:
            aplica = presu.id == tx_presu_id
        else:
            for c in presu.categorias:
                if c.subcategoria_id is not None:
                    if transaccion.subcategoria_id == c.subcategoria_id:
                        aplica = True
                        break
                elif c.categoria_id is not None:
                    if tx_cat_id == c.categoria_id:
                        aplica = True
                        break

        if not aplica:
            continue

        periodo_activo = asegurar_periodo(db, presu, hoy, usuario=presu.usuario)
        if not periodo_activo:
            continue

        if not (periodo_activo.fecha_inicio <= transaccion.fecha <= periodo_activo.fecha_fin):
            continue

        uso = uso_periodo(db, presu, periodo_activo, hoy=hoy, usuario=presu.usuario)
        verificar_alertas_presupuesto(
            db,
            presu,
            periodo_activo,
            uso.mostrado,
            commit=commit,
            enviar_whatsapp_ya=True,
        )


def verificar_alertas_presupuesto(
    db: Session,
    presupuesto: Presupuesto,
    periodo: PeriodoPresupuesto,
    usado: Decimal,
    commit: bool = True,  # commit=False: la operación de afuera hace el único commit
    enviar_whatsapp_ya: bool = True,
):
    # Camino único de aviso de presupuesto (Decisión 2).
    limite = Decimal(str(periodo.monto_limite))
    if limite <= Decimal("0"):
        return

    usado_dec = Decimal(str(usado))
    porcentaje = (usado_dec / limite) * Decimal("100")

    umbrales = sorted(presupuesto.alertas_porcentajes or [80, 100])
    prefijo = f"presupuestos/{presupuesto.id}/{periodo.id}/"
    grupos_existentes = db.execute(
        select(Notificacion.grupo_agrupacion).where(
            Notificacion.usuario_id == presupuesto.usuario_id,
            Notificacion.grupo_agrupacion.startswith(prefijo),
        )
    ).scalars().all()
    ya_avisados = extraer_umbrales_avisados(grupos_existentes, prefijo, umbrales)
    umbral = umbral_a_avisar(porcentaje, umbrales, ya_avisados)
    if umbral is None:
        return

    config = obtener_configuracion(db, presupuesto.usuario_id, commit=commit)
    nombre = presupuesto.nombre
    gastado_fmt = formatear_monto(usado_dec, presupuesto.moneda)
    limite_fmt = formatear_monto(limite, presupuesto.moneda)

    if umbral == 100:
        tipo = TipoNotificacion.PRESUPUESTO_AGOTADO
        nivel = NivelNotificacion.FINANCIERA_IMPORTANTE
        canal_web = config.presupuesto_umbral_2_web
        canal_whatsapp = config.presupuesto_umbral_2_whatsapp
        mensaje = texto_presupuesto_superado(
            nombre, usado_dec, limite, presupuesto.moneda
        )
        datos_template = {
            "nombre_pres": nombre,
            "gastado_fmt": gastado_fmt,
            "limite_fmt": limite_fmt,
        }
    else:
        tipo = TipoNotificacion.PRESUPUESTO_LIMITE
        nivel = NivelNotificacion.FINANCIERA_INFORMATIVA
        canal_web = config.presupuesto_umbral_1_web
        canal_whatsapp = config.presupuesto_umbral_1_whatsapp
        mensaje = texto_presupuesto_limite(
            int(porcentaje), nombre, usado_dec, limite, presupuesto.moneda
        )
        datos_template = {
            "gastado_fmt": gastado_fmt,
            "limite_fmt": limite_fmt,
            "nombre_pres": nombre,
        }

    if not aviso_activo(db, presupuesto.usuario_id, tipo):
        return

    if not canal_web and not canal_whatsapp:
        return

    notif = crear_notificacion(
        db=db,
        usuario_id=presupuesto.usuario_id,
        tipo=tipo,
        nivel=nivel,
        mensaje=mensaje,
        entidad_tipo="presupuesto",
        entidad_id=presupuesto.id,
        deep_link="/app/presupuestos",
        canal_web=canal_web,
        canal_whatsapp=canal_whatsapp,
        canal_email=False,
        grupo_agrupacion_override=grupo_alerta(
            presupuesto.id, periodo.id, umbral
        ),
        commit=commit,
        datos_template=datos_template,
    )
    if enviar_whatsapp_ya and notif and canal_whatsapp and puede_salir_por_whatsapp(notif):
        usuario = db.get(Usuario, presupuesto.usuario_id)
        if usuario and usuario.telefono:
            try:
                if tipo == TipoNotificacion.PRESUPUESTO_AGOTADO:
                    template_name = "alerta_presupuesto_agotado"
                    valores = [datos_template["nombre_pres"], datos_template["gastado_fmt"], datos_template["limite_fmt"]]
                else:
                    template_name = "alerta_presupuesto_limite"
                    valores = [datos_template["gastado_fmt"], datos_template["limite_fmt"], datos_template["nombre_pres"]]

                componentes = [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(v)} for v in valores],
                    }
                ]
                enviado = enviar_whatsapp_template(usuario.telefono, template_name, "es", componentes)
                if not enviado:
                    enviado = enviar_whatsapp(usuario.telefono, mensaje)
                if enviado:
                    notif.enviada_whatsapp = True
                    if commit:
                        db.commit()
                    else:
                        db.flush()
            except Exception:
                logger.warning("Error al enviar notificación de presupuesto por WhatsApp", exc_info=True)

def renovar_presupuestos(db: Session):
    try:
        purgar_presupuestos_eliminados(db)
    except Exception:
        logger.warning("Error al purgar presupuestos eliminados", exc_info=True)
        db.rollback()

    hoy = hoy_argentina()
    presupuestos = db.execute(
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.periodos), 
            selectinload(Presupuesto.categorias),
            joinedload(Presupuesto.usuario)
        )
        .where(
            Presupuesto.estado == EstadoPresupuesto.ACTIVO,
            Presupuesto.renovacion == RenovacionPresupuesto.AUTOMATICA
        )
    ).scalars().all()
    
    for presu in presupuestos:
        periodo_actual = obtener_periodo_activo(db, presu, hoy=hoy)
        if not periodo_actual:
            ultimo_periodo = max(presu.periodos, key=lambda p: p.fecha_fin) if presu.periodos else None
            
            if ultimo_periodo and ultimo_periodo.fecha_fin < hoy:
                asegurar_periodo(db, presu, hoy, usuario=presu.usuario)

    db.commit()


def renovar_presupuesto_manual(db: Session, usuario_id: UUID, id: UUID) -> Presupuesto:
    presupuesto = obtener_presupuesto(db, usuario_id, id)
    if presupuesto.estado != EstadoPresupuesto.ACTIVO:
        raise HTTPException(
            status_code=400,
            detail="Solo se puede empezar un ciclo nuevo en un presupuesto activo.",
        )

    hoy = hoy_argentina()
    periodo_actual = obtener_periodo_activo(db, presupuesto, hoy=hoy)
    if periodo_actual:
        raise HTTPException(
            status_code=400,
            detail="El presupuesto ya tiene un ciclo en curso.",
        )

    asegurar_periodo(db, presupuesto, hoy, usuario=presupuesto.usuario, crear_siempre=True)
    db.commit()
    return obtener_presupuesto(db, usuario_id, id)


def reajustar_periodos_por_cambio_de_ciclo(
    db: Session,
    usuario: Usuario,
    hoy: Optional[date] = None,
    commit: bool = True
) -> None:
    """
    Reajusta el período en curso de los presupuestos 'mensual' del usuario
    cuando cambia su ciclo financiero (día de cobro o regla).
    - nuevo fin: fecha_fin de get_ciclo_fechas(usuario con el nuevo ciclo, hoy).
    - nuevo inicio: (fecha_fin del período anterior) + 1 día; si no tiene período anterior,
      el fecha_inicio del nuevo ciclo que contiene hoy.
    - No crea notificaciones, no toca períodos cerrados ni presupuestos semanales/quincenales.
    """
    if hoy is None:
        hoy = hoy_argentina()

    from app.services.presupuesto_mes_service import reajustar_si_tiene_filas
    if reajustar_si_tiene_filas(db, usuario, hoy, commit=commit):
        return

    from app.services.dashboard_service import get_ciclo_fechas
    ciclo_inicio, ciclo_fin = get_ciclo_fechas(usuario, hoy)

    presupuestos = db.execute(
        select(Presupuesto)
        .options(
            selectinload(Presupuesto.periodos),
            selectinload(Presupuesto.categorias),
        )
        .where(
            Presupuesto.usuario_id == usuario.id,
        )
    ).scalars().all()

    for presu in presupuestos:
        if presu.estado == EstadoPresupuesto.FINALIZADO:
            continue

        p_periodo = presu.periodo.value if hasattr(presu.periodo, "value") else str(presu.periodo)
        if p_periodo != PeriodoPresupuestoTipo.MENSUAL.value:
            continue

        # Período activo que contiene hoy
        periodo_activo = next(
            (p for p in presu.periodos if p.fecha_inicio <= hoy <= p.fecha_fin),
            None
        )
        if not periodo_activo:
            continue

        # Períodos anteriores cerrados de este presupuesto
        periodos_anteriores = [
            p for p in presu.periodos
            if p.id != periodo_activo.id and p.fecha_fin < periodo_activo.fecha_fin
        ]

        if periodos_anteriores:
            periodo_anterior = max(periodos_anteriores, key=lambda p: p.fecha_fin)
            nuevo_inicio = periodo_anterior.fecha_fin + timedelta(days=1)
        else:
            nuevo_inicio = ciclo_inicio

        nuevo_fin = ciclo_fin

        existente_mismo_inicio = next(
            (p for p in presu.periodos if p.id != periodo_activo.id and p.fecha_inicio == nuevo_inicio),
            None,
        )
        if existente_mismo_inicio is not None:
            db.delete(periodo_activo)
            db.flush()
            existente_mismo_inicio.fecha_fin = nuevo_fin
        else:
            periodo_activo.fecha_inicio = nuevo_inicio
            periodo_activo.fecha_fin = nuevo_fin

    if commit:
        db.commit()
    else:
        db.flush()

