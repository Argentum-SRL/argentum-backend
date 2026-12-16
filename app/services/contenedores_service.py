"""Servicios de lectura y gestión de billeteras (contenedores) y cuentas (fase V3a)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import exists, select
from sqlalchemy.orm import Session, selectinload

from app.core.entidades import entidad_de_billetera
from app.models.ajuste_saldo import AjusteSaldo
from app.models.billetera import (
    Billetera,
    EstadoBilletera,
    TipoCuenta,
)
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.meta_cuenta import MetaCuenta
from app.models.rendimiento_billetera import RendimientoBilletera
from app.models.transaccion import Transaccion
from app.models.transferencia_interna import TransferenciaInterna
from app.models.usuario import Moneda
from app.schemas.billetera import BilleteraRead
from app.schemas.contenedor import ContenedorRead
from app.services import cuentas_service, metas_cuentas_service
from app.utils.texto import normalizar_texto

CERO = Decimal("0.00")
CENTAVO = Decimal("0.01")


def _val(x: Any) -> str:
    """Devuelve el valor textual de un enum o cadena."""
    return x.value if hasattr(x, "value") else str(x)


def _clave_fecha(fecha: Any) -> datetime:
    """Normaliza una fecha para ordenamiento determinístico entre SQLite y PostgreSQL."""
    if isinstance(fecha, datetime):
        if fecha.tzinfo is None:
            return fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(timezone.utc)
    return datetime.max.replace(tzinfo=timezone.utc)


def nombre_visible(
    nombre_cuenta: str,
    nombre_contenedor: str | None,
    cantidad_cuentas: int,
) -> str:
    """Calcula el nombre visible jerárquico de una cuenta (D-1)."""
    if not nombre_contenedor or cantidad_cuentas <= 1:
        return nombre_cuenta
    if nombre_cuenta.strip().lower().startswith(nombre_contenedor.lower()):
        return nombre_cuenta
    return f"{nombre_contenedor} · {nombre_cuenta}"


def cuenta_con_nombre(
    db: Session,
    contenedor_id: UUID,
    nombre: str,
    excluir_id: UUID | None = None,
) -> Billetera | None:
    """
    Cuenta de la billetera que ya usa ese nombre (sin mirar mayúsculas ni tildes), o
    None. Los nombres de las cuentas son únicos dentro de cada billetera (09/12/2026),
    para que un pase o un cambio de nombre por WhatsApp no quede ambiguo.
    """
    buscado = normalizar_texto(nombre)
    cuentas = db.execute(
        select(Billetera).where(Billetera.contenedor_id == contenedor_id)
    ).scalars().all()
    for c in cuentas:
        if excluir_id is not None and c.id == excluir_id:
            continue
        if normalizar_texto(c.nombre) == buscado:
            return c
    return None


def texto_nombre_tomado(nombre: str, nombre_billetera: str) -> str:
    """Texto del error cuando la billetera ya tiene una cuenta con ese nombre."""
    return f"Ya tenés una cuenta {nombre.strip()} en {nombre_billetera}. Usá otro nombre."


def validar_nombre_libre(
    db: Session,
    contenedor_id: UUID,
    nombre: str,
    excluir_id: UUID | None = None,
) -> None:
    """400 si la billetera ya tiene otra cuenta con ese nombre."""
    if cuenta_con_nombre(db, contenedor_id, nombre, excluir_id) is None:
        return
    cont = db.get(Contenedor, contenedor_id)
    nombre_billetera = cont.nombre if cont is not None else ""
    raise HTTPException(
        status_code=400,
        detail=f"Ya tenés una cuenta {nombre.strip()} en {nombre_billetera}. Usá otro nombre.",
    )


def nombre_libre(db: Session, contenedor_id: UUID | None, base: str) -> str:
    """
    El nombre pedido o, si la billetera ya tiene una cuenta así, el siguiente libre
    ("Apartado", "Apartado 2", ...). Lo usan las altas por WhatsApp (VD), con la misma
    comparación que cuenta_con_nombre.
    """
    if contenedor_id is None:
        return base
    nombre = base
    n = 2
    while cuenta_con_nombre(db, contenedor_id, nombre) is not None:
        nombre = f"{base} {n}"
        n += 1
    return nombre


def puede_separar(contenedor: Contenedor, cantidad_cuentas: int) -> bool:
    """Indica si el contenedor puede separarse en billeteras individuales (8A)."""
    return (
        not bool(contenedor.es_efectivo)
        and _val(contenedor.origen) == OrigenContenedor.UNION_AUTOMATICA.value
        and cantidad_cuentas >= 2
    )


def totales(cuentas: Iterable[Billetera]) -> tuple[Decimal, Decimal]:
    """Suma saldo_actual de cuentas activas por moneda sin convertir (9A)."""
    total_ars = Decimal("0")
    total_usd = Decimal("0")
    for cuenta in cuentas:
        if _val(cuenta.estado) != EstadoBilletera.ACTIVA.value:
            continue
        saldo = Decimal(str(cuenta.saldo_actual or 0))
        if _val(cuenta.moneda).upper() == Moneda.USD.value:
            total_usd += saldo
        else:
            total_ars += saldo
    return (
        total_ars.quantize(CENTAVO, rounding=ROUND_HALF_UP),
        total_usd.quantize(CENTAVO, rounding=ROUND_HALF_UP),
    )


def movimientos_por_cuenta(db: Session, usuario_id: UUID) -> dict[UUID, bool]:
    """Indica por cada cuenta del usuario si tiene movimientos, rendimientos o ajustes."""
    exists_tx = exists().where(Transaccion.billetera_id == Billetera.id)
    exists_tr = exists().where(
        (TransferenciaInterna.billetera_origen_id == Billetera.id)
        | (TransferenciaInterna.billetera_destino_id == Billetera.id)
    )
    exists_rend = exists().where(RendimientoBilletera.billetera_id == Billetera.id)
    exists_ajuste = exists().where(AjusteSaldo.billetera_id == Billetera.id)

    stmt = select(
        Billetera.id,
        (exists_tx | exists_tr | exists_rend | exists_ajuste).label("has_tx"),
    ).where(Billetera.usuario_id == usuario_id)
    rows = db.execute(stmt).all()
    return {bid: bool(has_tx) for bid, has_tx in rows}


def listar_contenedores(db: Session, usuario_id: UUID) -> list[ContenedorRead]:
    """Lista las billeteras de la persona con sus cuentas y totales (solo lectura)."""
    conts = list(
        db.execute(
            select(Contenedor)
            .options(selectinload(Contenedor.cuentas))
            .where(Contenedor.usuario_id == usuario_id)
            .order_by(Contenedor.orden, Contenedor.fecha_creacion, Contenedor.id)
        )
        .scalars()
        .all()
    )
    movs = movimientos_por_cuenta(db, usuario_id)
    resultado: list[ContenedorRead] = []
    for cont in conts:
        cuentas_ord = sorted(
            cont.cuentas,
            key=lambda b: (
                int(b.orden_en_contenedor),
                _clave_fecha(b.fecha_creacion),
                str(b.id),
            ),
        )
        cuentas_read: list[BilleteraRead] = []
        for cuenta in cuentas_ord:
            b_read = BilleteraRead.model_validate(cuenta)
            b_read.tiene_transacciones = movs.get(cuenta.id, False)
            cuentas_read.append(b_read)
        total_ars, total_usd = totales(cuentas_ord)
        resultado.append(
            ContenedorRead(
                id=cont.id,
                nombre=cont.nombre,
                entidad_id=cont.entidad_id,
                es_efectivo=bool(cont.es_efectivo),
                orden=int(cont.orden),
                origen=_val(cont.origen),
                aviso_union_pendiente=bool(cont.aviso_union_pendiente),
                estado=cont.estado,
                puede_separar=puede_separar(cont, len(cuentas_ord)),
                total_ars=total_ars,
                total_usd=total_usd,
                cuentas=cuentas_read,
            )
        )
    return resultado


def _contenedor_de(
    db: Session, usuario_id: UUID, contenedor_id: UUID
) -> Contenedor:
    """Devuelve el contenedor si pertenece al usuario; si no, lanza 404."""
    cont = db.execute(
        select(Contenedor).where(
            Contenedor.id == contenedor_id,
            Contenedor.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    if cont is None:
        raise HTTPException(
            status_code=404, detail="No se encontró esa billetera."
        )
    return cont


def validar_tipo_cuenta(tipo_cuenta: TipoCuenta | str, es_efectivo: bool) -> None:
    """Valida el tipo de cuenta del efectivo (para qué es un apartado lo deduce la app, D-AP)."""
    if es_efectivo and _val(tipo_cuenta) != TipoCuenta.DIA_A_DIA.value:
        raise HTTPException(
            status_code=400,
            detail="El efectivo solo puede ser una cuenta del día a día.",
        )


def _cuenta_de(
    db: Session, usuario_id: UUID, billetera_id: UUID
) -> Billetera:
    """Devuelve la cuenta si pertenece al usuario; si no, lanza 404."""
    cuenta = db.execute(
        select(Billetera).where(
            Billetera.id == billetera_id,
            Billetera.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    if cuenta is None:
        raise HTTPException(
            status_code=404, detail="No se encontró esa cuenta."
        )
    return cuenta


def separar_meta_si_corresponde(
    db: Session, usuario_id: UUID, billetera_id: UUID
) -> None:
    """Si la cuenta respalda una meta, la separa manteniendo la transacción."""
    mc = db.execute(
        select(MetaCuenta).where(MetaCuenta.billetera_id == billetera_id)
    ).scalar_one_or_none()
    if mc is not None:
        metas_cuentas_service.separar_cuenta(
            db, usuario_id, mc.meta_id, billetera_id, commit=False
        )


def renombrar_contenedor(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    nombre: str,
    commit: bool = True,
) -> Contenedor:
    """Renombra una billetera y sincroniza la cuenta única si corresponde."""
    cont = _contenedor_de(db, usuario_id, contenedor_id)
    nombre_limpio = nombre.strip()
    cont.nombre = nombre_limpio

    cuentas = list(
        db.execute(
            select(Billetera).where(Billetera.contenedor_id == cont.id)
        )
        .scalars()
        .all()
    )
    if len(cuentas) == 1:
        cuentas[0].nombre = nombre_limpio

    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont


def ordenar_contenedores(
    db: Session,
    usuario_id: UUID,
    ids: list[UUID],
    commit: bool = True,
) -> None:
    """Reordena todas las billeteras del usuario según la lista completa de ids."""
    conts = list(
        db.execute(
            select(Contenedor).where(Contenedor.usuario_id == usuario_id)
        )
        .scalars()
        .all()
    )
    mapa = {c.id: c for c in conts}
    if len(ids) != len(set(ids)) or set(ids) != set(mapa.keys()):
        raise HTTPException(
            status_code=400,
            detail="La lista no coincide con tus billeteras.",
        )

    for idx, cid in enumerate(ids):
        mapa[cid].orden = idx

    if commit:
        db.commit()
    else:
        db.flush()


def ordenar_cuentas(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    ids: list[UUID],
    commit: bool = True,
) -> Contenedor:
    """Reordena todas las cuentas (activas y archivadas) dentro de una billetera."""
    cont = _contenedor_de(db, usuario_id, contenedor_id)
    cuentas = list(
        db.execute(
            select(Billetera).where(Billetera.contenedor_id == cont.id)
        )
        .scalars()
        .all()
    )
    mapa = {b.id: b for b in cuentas}
    if len(ids) != len(set(ids)) or set(ids) != set(mapa.keys()):
        raise HTTPException(
            status_code=400,
            detail="La lista no coincide con las cuentas de esa billetera.",
        )

    for idx, bid in enumerate(ids):
        mapa[bid].orden_en_contenedor = idx

    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont


def elegir_principal(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    billetera_id: UUID,
    commit: bool = True,
) -> Contenedor:
    """Elige la cuenta principal de su moneda dentro de la billetera (5A)."""
    cont = _contenedor_de(db, usuario_id, contenedor_id)
    cuenta = db.execute(
        select(Billetera).where(
            Billetera.id == billetera_id,
            Billetera.usuario_id == usuario_id,
            Billetera.contenedor_id == cont.id,
        )
    ).scalar_one_or_none()
    if cuenta is None:
        raise HTTPException(
            status_code=404, detail="No se encontró esa cuenta."
        )
    if _val(cuenta.estado) != EstadoBilletera.ACTIVA.value:
        raise HTTPException(
            status_code=400, detail="Esa cuenta está archivada."
        )
    if _val(cuenta.tipo_cuenta) != TipoCuenta.DIA_A_DIA.value:
        raise HTTPException(
            status_code=400,
            detail="Solo una cuenta del día a día puede ser la principal.",
        )

    misma_moneda = list(
        db.execute(
            select(Billetera).where(
                Billetera.contenedor_id == cont.id,
                Billetera.moneda == cuenta.moneda,
            )
        )
        .scalars()
        .all()
    )
    for b in misma_moneda:
        b.principal_de_moneda = b.id == cuenta.id

    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont


def mover_cuenta(
    db: Session,
    usuario_id: UUID,
    billetera_id: UUID,
    contenedor_id: UUID | None,
    nombre: str | None,
    commit: bool = True,
) -> Contenedor:
    """Mueve una cuenta a otra billetera existente o a una billetera nueva."""
    cuenta = _cuenta_de(db, usuario_id, billetera_id)
    if bool(cuenta.es_efectivo):
        raise HTTPException(
            status_code=400,
            detail="Las cuentas de efectivo no se pueden mover.",
        )

    viejo_contenedor_id = cuenta.contenedor_id

    if contenedor_id is not None:
        destino = _contenedor_de(db, usuario_id, contenedor_id)
        if bool(destino.es_efectivo):
            raise HTTPException(
                status_code=400,
                detail="No se puede mover una cuenta a Efectivo.",
            )
        if destino.id == viejo_contenedor_id:
            raise HTTPException(
                status_code=400,
                detail="Esa cuenta ya está en esa billetera.",
            )
        # VD: nombres únicos dentro de cada billetera también al mover una cuenta
        validar_nombre_libre(db, destino.id, cuenta.nombre)
        ordenes_dest = list(
            db.execute(
                select(Billetera.orden_en_contenedor).where(
                    Billetera.contenedor_id == destino.id
                )
            )
            .scalars()
            .all()
        )
        nuevo_orden_cta = (max(ordenes_dest) + 1) if ordenes_dest else 0
    else:
        nombre_limpio = (nombre or "").strip()
        if not nombre_limpio:
            raise HTTPException(
                status_code=400,
                detail="Poné un nombre para la billetera nueva.",
            )
        cuentas_origen = list(
            db.execute(
                select(Billetera.id).where(
                    Billetera.contenedor_id == viejo_contenedor_id
                )
            )
            .scalars()
            .all()
        )
        if len(cuentas_origen) <= 1:
            raise HTTPException(
                status_code=400,
                detail="Esa cuenta ya está sola en su billetera.",
            )
        ordenes_cont = list(
            db.execute(
                select(Contenedor.orden).where(
                    Contenedor.usuario_id == usuario_id
                )
            )
            .scalars()
            .all()
        )
        sig_orden = (max(ordenes_cont) + 1) if ordenes_cont else 0
        destino = Contenedor(
            usuario_id=usuario_id,
            nombre=nombre_limpio,
            entidad_id=entidad_de_billetera(cuenta),
            es_efectivo=False,
            orden=sig_orden,
            origen=OrigenContenedor.ALTA,
            aviso_union_pendiente=False,
        )
        db.add(destino)
        db.flush()
        nuevo_orden_cta = 0

    cuenta.contenedor = destino
    cuenta.orden_en_contenedor = nuevo_orden_cta
    db.flush()
    cuentas_service.limpiar_contenedor(db, viejo_contenedor_id, commit=False)

    if commit:
        db.commit()
        db.refresh(destino)
    else:
        db.flush()
    return destino


def archivar_contenedor(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    commit: bool = True,
) -> Contenedor:
    """Archiva todas las cuentas activas de una billetera y las separa de metas."""
    cont = _contenedor_de(db, usuario_id, contenedor_id)
    if bool(cont.es_efectivo):
        raise HTTPException(
            status_code=400,
            detail="La billetera de efectivo no se puede archivar.",
        )

    cuentas = list(
        db.execute(
            select(Billetera).where(Billetera.contenedor_id == cont.id)
        )
        .scalars()
        .all()
    )
    for cuenta in cuentas:
        if _val(cuenta.estado) == EstadoBilletera.ACTIVA.value:
            separar_meta_si_corresponde(db, usuario_id, cuenta.id)
            cuenta.estado = EstadoBilletera.ARCHIVADA

    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont


def desarchivar_contenedor(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    commit: bool = True,
) -> Contenedor:
    """Desarchiva todas las cuentas de una billetera (incluido efectivo)."""
    cont = _contenedor_de(db, usuario_id, contenedor_id)
    cuentas = list(
        db.execute(
            select(Billetera).where(Billetera.contenedor_id == cont.id)
        )
        .scalars()
        .all()
    )
    for cuenta in cuentas:
        cuenta.estado = EstadoBilletera.ACTIVA

    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont
