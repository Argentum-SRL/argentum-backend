"""Lectura, guardado y traducción a reglas de respuestas_cobro (módulo hoja, S4)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Sequence
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.respuesta_cobro import RespuestaCobro
from app.services.cobros_aprender_service import ParFuente, a_utc, id_texto
from app.utils.fecha import TZ_ARGENTINA

DIAS_ESPERA_TODAVIA_NO = 45
DIAS_VOLVER_A_PREGUNTAR = 3
DIAS_MISMO_TURNO = 3

_DIAS_ATRAS_RESPUESTAS = 200
_DIAS_ADELANTE_RESPUESTAS = 45
_MONEDAS_VALIDAS = frozenset({"ARS", "USD"})
_RESPUESTAS_ESPERAR = frozenset({"todavia_no", "una_parte", "no_entro"})
_RESPUESTAS_JUSTIFICADAS = frozenset(
    {"no_este_mes", "todavia_no", "una_parte", "no_entro", "entro"}
)
_DIAS_POR_JUSTIFICADO = 31
_MAX_DIAS_EXTRA = 93


@dataclass(frozen=True)
class RespuestaLeida:
    """Respuesta contestada de tipo 'cobro' o 'cambio_monto' lista para el motor."""

    par: ParFuente
    fecha: date
    respuesta: str
    respondida: date
    tipo: str


@dataclass(frozen=True)
class ReglasTurno:
    """Ajustes por fuente que el motor aplica según respuestas de la persona."""

    atras: int = 0
    esperar: tuple[date, ...] = ()
    justificados: tuple[date, ...] = ()
    monto_desde: date | None = None
    sin_monto: tuple[date, ...] = ()
    dias_extra: int = 0


def clave_de_cobro(moneda: str, par: ParFuente | None, fecha: date) -> str:
    """Construye la clave canónica '{moneda}|{cat}|{sub}|{AAAA-MM-DD}' de un turno."""
    mon = moneda.value if hasattr(moneda, "value") else str(moneda).upper()
    cat = (par[0] or "") if par is not None else ""
    sub = (par[1] or "") if par is not None else ""
    return f"{mon}|{cat}|{sub}|{fecha.isoformat()}"


def leer_clave(clave: str) -> tuple[str, ParFuente, date] | None:
    """Decodifica una clave de cobro en (moneda, par, fecha), o None si no se entiende."""
    if not clave or clave.startswith("saldo|"):
        return None
    partes = clave.split("|")
    if len(partes) != 4:
        return None
    moneda, cat_raw, sub_raw, fecha_raw = partes
    mon = moneda.upper()
    if mon not in _MONEDAS_VALIDAS:
        return None
    try:
        fecha = date.fromisoformat(fecha_raw)
    except ValueError:
        return None
    cat = id_texto(cat_raw) if cat_raw else None
    sub = id_texto(sub_raw) if sub_raw else None
    return mon, (cat, sub), fecha


def corresponde(fecha_turno: date, fechas: Sequence[date]) -> bool:
    """True si alguna fecha está a DIAS_MISMO_TURNO días o menos de `fecha_turno`."""
    return any(abs((fecha_turno - f).days) <= DIAS_MISMO_TURNO for f in fechas)


def cargar_respuestas(
    db: Session,
    usuario_id: UUID,
    moneda: str,
    hoy: date,
) -> list[RespuestaLeida]:
    """Lee en una consulta las respuestas contestadas de 'cobro' y 'cambio_monto' vigentes."""
    mon_buscada = moneda.value if hasattr(moneda, "value") else str(moneda).upper()
    desde = hoy - timedelta(days=_DIAS_ATRAS_RESPUESTAS)
    hasta = hoy + timedelta(days=_DIAS_ADELANTE_RESPUESTAS)

    filas = (
        db.execute(
            select(RespuestaCobro).where(
                RespuestaCobro.usuario_id == usuario_id,
                RespuestaCobro.tipo.in_(("cobro", "cambio_monto")),
                RespuestaCobro.respuesta.is_not(None),
            )
        )
        .scalars()
        .all()
    )

    salida: list[RespuestaLeida] = []
    for fila in filas:
        if not fila.clave or fila.clave.startswith("saldo|"):
            continue
        leida = leer_clave(fila.clave)
        if leida is None:
            continue
        mon, par, fecha = leida
        if mon != mon_buscada or not (desde <= fecha <= hasta):
            continue
        dt_ref = fila.respondida_en or fila.preguntada_en
        respondida = a_utc(dt_ref).astimezone(TZ_ARGENTINA).date()
        salida.append(
            RespuestaLeida(
                par=par,
                fecha=fecha,
                respuesta=str(fila.respuesta),
                respondida=respondida,
                tipo=fila.tipo,
            )
        )

    salida.sort(key=lambda r: (r.fecha, r.respondida, r.tipo, r.respuesta))
    return salida


def reglas_por_par(
    respuestas: Sequence[RespuestaLeida],
    atras: int = 0,
) -> dict[ParFuente, ReglasTurno]:
    """Traduce respuestas contestadas a un ReglasTurno por cada fuente con respuestas."""
    por_par: dict[ParFuente, list[RespuestaLeida]] = {}
    for resp in respuestas:
        por_par.setdefault(resp.par, []).append(resp)

    resultado: dict[ParFuente, ReglasTurno] = {}
    for par, lista in por_par.items():
        esperar = sorted(
            {
                r.fecha
                for r in lista
                if r.tipo == "cobro" and r.respuesta in _RESPUESTAS_ESPERAR
            }
        )
        justificados = sorted(
            {
                r.fecha
                for r in lista
                if r.tipo == "cobro" and r.respuesta in _RESPUESTAS_JUSTIFICADAS
            }
        )
        nuevos = [
            r.fecha
            for r in lista
            if r.tipo == "cambio_monto" and r.respuesta == "nuevo"
        ]
        sin_monto = sorted(
            {
                r.fecha
                for r in lista
                if r.tipo == "cambio_monto" and r.respuesta == "extra"
            }
        )
        dias_extra = min(_MAX_DIAS_EXTRA, _DIAS_POR_JUSTIFICADO * len(justificados))
        resultado[par] = ReglasTurno(
            atras=atras,
            esperar=tuple(esperar),
            justificados=tuple(justificados),
            monto_desde=max(nuevos) if nuevos else None,
            sin_monto=tuple(sin_monto),
            dias_extra=dias_extra,
        )

    return resultado


def cargar_filas_usuario(db: Session, usuario_id: UUID) -> list[RespuestaCobro]:
    """Lee todas las filas de respuestas_cobro del usuario refrescando el estado en sesión."""
    return (
        db.execute(
            select(RespuestaCobro)
            .where(RespuestaCobro.usuario_id == usuario_id)
            .order_by(RespuestaCobro.preguntada_en.asc(), RespuestaCobro.id.asc())
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )


def buscar_o_crear_pregunta(
    db: Session,
    usuario_id: UUID,
    tipo: str,
    clave: str,
    ahora: datetime,
    commit: bool = False,
) -> RespuestaCobro:
    """Devuelve la fila existente o la inserta con ON CONFLICT DO NOTHING en savepoint."""
    dialect_name = db.bind.dialect.name if db.bind is not None else "postgresql"
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        from sqlalchemy.dialects.postgresql import insert as dialect_insert

    stmt = (
        dialect_insert(RespuestaCobro)
        .values(
            id=uuid4(),
            usuario_id=usuario_id,
            tipo=tipo,
            clave=clave,
            respuesta=None,
            preguntada_en=ahora,
            respondida_en=None,
            volver_a_preguntar=None,
        )
        .on_conflict_do_nothing(index_elements=["usuario_id", "tipo", "clave"])
    )
    with db.begin_nested():
        db.execute(stmt)
        db.flush()

    fila = db.execute(
        select(RespuestaCobro)
        .where(
            RespuestaCobro.usuario_id == usuario_id,
            RespuestaCobro.tipo == tipo,
            RespuestaCobro.clave == clave,
        )
        .execution_options(populate_existing=True)
    ).scalar_one()

    if commit:
        db.commit()
        db.refresh(fila)
    return fila


def guardar_respuesta_clave(
    db: Session,
    usuario_id: UUID,
    tipo: str,
    clave: str,
    respuesta: str,
    ahora: datetime,
    volver_a_preguntar: date | None = None,
) -> RespuestaCobro:
    """Crea o actualiza una fila de respuestas_cobro con la respuesta indicada sin commit."""
    fila = buscar_o_crear_pregunta(db, usuario_id, tipo, clave, ahora, commit=False)
    fila.respuesta = respuesta
    fila.respondida_en = ahora
    fila.volver_a_preguntar = volver_a_preguntar
    db.flush()
    return fila
