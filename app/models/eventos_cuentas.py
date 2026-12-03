"""Puerta única de las cuentas (D-5): mantiene contenedores, tipos y principales en orden.

Se registra sobre sqlalchemy.orm.Session (before_flush) al importarse desde
app/models/__init__.py. Nunca modifica saldo_actual, saldo_inicial ni otras
columnas históricas de billeteras salvo la sincronización es_inversion/tipo_cuenta.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import event, inspect as sa_inspect, insert as sa_insert, select
from sqlalchemy.orm import Session

from app.core.entidades import entidad_de_billetera
from app.core.union_cuentas import elegir_principales


def _valor_str(valor: Any) -> str:
    """Normaliza un valor string o enum a texto plano."""
    if hasattr(valor, "value"):
        return str(valor.value)
    return str(valor)


def _clave_fecha(fecha: Any) -> datetime:
    """Devuelve un datetime en UTC para ordenar contenedores de forma determinística."""
    if isinstance(fecha, datetime):
        if fecha.tzinfo is None:
            return fecha.replace(tzinfo=timezone.utc)
        return fecha.astimezone(timezone.utc)
    return datetime.max.replace(tzinfo=timezone.utc)


def _clave_persona(billetera: Any) -> tuple[str, Any] | None:
    """Identifica a la persona de una billetera aunque todavía no tenga id en BD."""
    if billetera.usuario_id is not None:
        return ("id", billetera.usuario_id)
    usr = getattr(billetera, "usuario", None)
    if usr is not None:
        if usr.id is not None:
            return ("id", usr.id)
        return ("obj", id(usr))
    return None


def _contenedores_de_persona(
    session: Session,
    billetera: Any,
    contenedores_nuevos_sesion: list[Any],
    Contenedor: type,
) -> list[Any]:
    """Devuelve los contenedores existentes (BD + nuevos en sesión) de la persona."""
    clave = _clave_persona(billetera)
    if clave is None:
        return []

    vistos: set[int] = set()
    resultado: list[Any] = []

    if clave[0] == "id":
        uid = clave[1]
        en_bd = (
            session.execute(
                select(Contenedor).where(Contenedor.usuario_id == uid)
            )
            .scalars()
            .all()
        )
        for c in en_bd:
            if c in session.deleted:
                continue
            vistos.add(id(c))
            resultado.append(c)

    for c in contenedores_nuevos_sesion:
        if id(c) in vistos or c in session.deleted:
            continue
        c_clave = _clave_persona(c)
        if c_clave == clave:
            vistos.add(id(c))
            resultado.append(c)

    return resultado


def _cuentas_en_contenedor(
    session: Session,
    contenedor: Any,
    contenedor_id: UUID | None,
    nuevas_billeteras: list[Any],
    Billetera: type,
) -> list[Any]:
    """Devuelve las cuentas actuales (BD + sesión) que pertenecen a un contenedor."""
    vistos: set[int] = set()
    cuentas: list[Any] = []

    cid = contenedor_id or (contenedor.id if contenedor is not None else None)
    if cid is not None and (contenedor is None or contenedor not in session.new):
        en_bd = (
            session.execute(
                select(Billetera).where(Billetera.contenedor_id == cid)
            )
            .scalars()
            .all()
        )
        for b in en_bd:
            if b in session.deleted:
                continue
            # Verificar que no haya sido movida a otro contenedor en este flush
            if (
                b.contenedor is not None
                and contenedor is not None
                and b.contenedor is not contenedor
            ):
                continue
            if b.contenedor_id is not None and cid is not None and b.contenedor_id != cid:
                continue
            vistos.add(id(b))
            cuentas.append(b)

    for b in list(nuevas_billeteras) + [
        obj for obj in session.dirty if isinstance(obj, Billetera)
    ]:
        if id(b) in vistos or b in session.deleted:
            continue
        pertenece = False
        if contenedor is not None and b.contenedor is contenedor:
            pertenece = True
        elif cid is not None and b.contenedor_id == cid:
            pertenece = True
        if pertenece:
            vistos.add(id(b))
            cuentas.append(b)

    return cuentas


def _max_orden_en_contenedor(
    session: Session,
    contenedor: Any,
    nuevas_billeteras: list[Any],
    Billetera: type,
    excluir: Any,
) -> int:
    """Devuelve el mayor orden_en_contenedor actual del contenedor, o -1 si está vacío."""
    cuentas = _cuentas_en_contenedor(
        session, contenedor, contenedor.id, nuevas_billeteras, Billetera
    )
    ordenes = [
        int(c.orden_en_contenedor)
        for c in cuentas
        if c is not excluir and c.orden_en_contenedor is not None
    ]
    return max(ordenes) if ordenes else -1


def _elegir_contenedor_para_nueva(
    billetera: Any,
    contenedores_persona: list[Any],
    OrigenContenedor: type,
) -> Any | None:
    """Busca el contenedor existente donde corresponde ubicar una cuenta nueva."""
    if bool(billetera.es_efectivo):
        for c in contenedores_persona:
            if bool(c.es_efectivo):
                return c
        return None

    ent = entidad_de_billetera(billetera)
    if ent is None:
        return None

    candidatos = [
        c
        for c in contenedores_persona
        if not bool(c.es_efectivo) and c.entidad_id == ent
    ]
    if not candidatos:
        return None

    no_separadas = [
        c
        for c in candidatos
        if _valor_str(c.origen) != OrigenContenedor.SEPARADA.value
    ]
    pool = no_separadas if no_separadas else candidatos
    return min(
        pool,
        key=lambda c: (
            _clave_fecha(c.fecha_creacion),
            int(c.orden) if c.orden is not None else 0,
            str(c.id or ""),
        ),
    )


def _on_before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    """Mantiene sincronizados tipo_cuenta, contenedores y principal_de_moneda."""
    from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
    from app.models.contenedor import Contenedor, OrigenContenedor

    nuevas = [obj for obj in session.new if isinstance(obj, Billetera)]
    modificadas = [obj for obj in session.dirty if isinstance(obj, Billetera)]
    if not nuevas and not modificadas:
        return

    with session.no_autoflush:
        # 1) Tipo: sincronizar es_inversion y tipo_cuenta
        for b in nuevas:
            if b.id is None:
                b.id = uuid4()
            if b.estado is None:
                b.estado = EstadoBilletera.ACTIVA
            if b.es_efectivo is None:
                b.es_efectivo = False
            if b.es_inversion is None:
                b.es_inversion = False
            if b.es_principal is None:
                b.es_principal = False
            if b.principal_de_moneda is None:
                b.principal_de_moneda = False
            if b.fecha_creacion is None:
                b.fecha_creacion = datetime.now(timezone.utc)

            tipo_actual = (
                _valor_str(b.tipo_cuenta) if b.tipo_cuenta is not None else None
            )
            if bool(b.es_inversion) or tipo_actual == TipoCuenta.INVERSION.value:
                b.es_inversion = True
                b.tipo_cuenta = TipoCuenta.INVERSION
            else:
                b.es_inversion = False
                if b.tipo_cuenta is None:
                    b.tipo_cuenta = TipoCuenta.DIA_A_DIA

        for b in modificadas:
            estado_attr = sa_inspect(b)
            cambio_inv = estado_attr.attrs.es_inversion.history.has_changes()
            cambio_tipo = estado_attr.attrs.tipo_cuenta.history.has_changes()
            if cambio_inv:
                if bool(b.es_inversion):
                    b.tipo_cuenta = TipoCuenta.INVERSION
                elif (
                    b.tipo_cuenta is not None
                    and _valor_str(b.tipo_cuenta) == TipoCuenta.INVERSION.value
                ):
                    b.tipo_cuenta = TipoCuenta.DIA_A_DIA
            elif cambio_tipo:
                b.es_inversion = (
                    b.tipo_cuenta is not None
                    and _valor_str(b.tipo_cuenta) == TipoCuenta.INVERSION.value
                )

        # 2) Contenedor de una Billetera nueva sin contenedor_id ni contenedor
        conts_nuevos_sesion = [
            obj for obj in session.new if isinstance(obj, Contenedor)
        ]
        contenedores_tocados: dict[UUID, Any] = {}

        for b in nuevas:
            if b.contenedor is None and b.contenedor_id is None:
                conts_persona = _contenedores_de_persona(
                    session, b, conts_nuevos_sesion, Contenedor
                )
                destino = _elegir_contenedor_para_nueva(
                    b, conts_persona, OrigenContenedor
                )
                if destino is None:
                    es_ef = bool(b.es_efectivo)
                    ent = None if es_ef else entidad_de_billetera(b)
                    ordenes_p = [
                        int(c.orden) for c in conts_persona if c.orden is not None
                    ]
                    nuevo_orden = (max(ordenes_p) + 1) if ordenes_p else 0
                    destino = Contenedor(
                        id=uuid4(),
                        nombre="Efectivo" if es_ef else b.nombre,
                        entidad_id=ent,
                        es_efectivo=es_ef,
                        orden=nuevo_orden,
                        origen=OrigenContenedor.ALTA,
                        aviso_union_pendiente=False,
                        fecha_creacion=b.fecha_creacion or datetime.now(timezone.utc),
                    )
                    if b.usuario_id is not None:
                        destino.usuario_id = b.usuario_id
                    elif b.usuario is not None:
                        destino.usuario = b.usuario
                    session.add(destino)
                    conts_nuevos_sesion.append(destino)

                if destino.id is None:
                    destino.id = uuid4()
                max_ord_cta = _max_orden_en_contenedor(
                    session, destino, nuevas, Billetera, excluir=b
                )
                b.orden_en_contenedor = max_ord_cta + 1
                b.contenedor = destino
                contenedores_tocados[destino.id] = destino
            else:
                if b.orden_en_contenedor is None:
                    b.orden_en_contenedor = 0
                if b.contenedor is not None:
                    if b.contenedor.id is None:
                        b.contenedor.id = uuid4()
                    contenedores_tocados[b.contenedor.id] = b.contenedor
                elif b.contenedor_id is not None:
                    contenedores_tocados.setdefault(b.contenedor_id, None)

        # 3) Contenedor de una sola cuenta: sincronizar nombre y entidad_id
        for b in modificadas:
            estado_attr = sa_inspect(b)
            cambio_nombre = estado_attr.attrs.nombre.history.has_changes()
            cambio_entidad = estado_attr.attrs.entidad_id.history.has_changes()
            if cambio_nombre or cambio_entidad:
                cont = b.contenedor
                if cont is None and b.contenedor_id is not None:
                    cont = session.get(Contenedor, b.contenedor_id)
                if cont is not None and not bool(cont.es_efectivo):
                    cuentas_cont = _cuentas_en_contenedor(
                        session, cont, cont.id, nuevas, Billetera
                    )
                    if len(cuentas_cont) == 1:
                        cont.nombre = b.nombre
                        cont.entidad_id = entidad_de_billetera(b)

        # 4) Principales: recalcular elegir_principales en cada contenedor tocado
        campos_ppal = (
            "estado",
            "moneda",
            "es_inversion",
            "tipo_cuenta",
            "contenedor_id",
            "contenedor",
        )
        for b in modificadas:
            estado_attr = sa_inspect(b)
            tocado = False
            for campo in campos_ppal:
                hist = getattr(estado_attr.attrs, campo).history
                if hist.has_changes():
                    tocado = True
                    if campo == "contenedor_id":
                        for viejo_cid in hist.deleted:
                            if viejo_cid is not None:
                                contenedores_tocados.setdefault(viejo_cid, None)
                    elif campo == "contenedor":
                        for viejo_c in hist.deleted:
                            if viejo_c is not None and viejo_c.id is not None:
                                contenedores_tocados.setdefault(viejo_c.id, viejo_c)
            if tocado:
                if b.contenedor is not None:
                    if b.contenedor.id is None:
                        b.contenedor.id = uuid4()
                    contenedores_tocados[b.contenedor.id] = b.contenedor
                elif b.contenedor_id is not None:
                    contenedores_tocados.setdefault(b.contenedor_id, None)

        for cid, cont_obj in contenedores_tocados.items():
            if cont_obj is None:
                cont_obj = session.get(Contenedor, cid)
            cuentas_cont = _cuentas_en_contenedor(
                session, cont_obj, cid, nuevas, Billetera
            )
            if not cuentas_cont:
                continue
            datos = [
                {
                    "id": obj.id if obj.id is not None else id(obj),
                    "moneda": obj.moneda,
                    "estado": (
                        obj.estado
                        if obj.estado is not None
                        else EstadoBilletera.ACTIVA
                    ),
                    "tipo_cuenta": (
                        obj.tipo_cuenta
                        if obj.tipo_cuenta is not None
                        else TipoCuenta.DIA_A_DIA
                    ),
                    "es_principal": bool(obj.es_principal),
                    "principal_de_moneda": bool(obj.principal_de_moneda),
                    "fecha_creacion": obj.fecha_creacion,
                }
                for obj in cuentas_cont
            ]
            nuevas_ppales = elegir_principales(datos)
            for obj, d in zip(cuentas_cont, datos):
                esperado = nuevas_ppales[d["id"]]
                if bool(obj.principal_de_moneda) != esperado:
                    obj.principal_de_moneda = esperado


def resolver_contenedor_core(context: Any) -> UUID | None:
    """Default de columna para INSERT Core de billeteras sin contenedor_id explícito."""
    from app.models.contenedor import Contenedor, OrigenContenedor

    params = context.get_current_parameters()
    usuario_id = params.get("usuario_id")
    if usuario_id is None:
        return None

    conn = context.connection
    es_ef = bool(params.get("es_efectivo"))
    nombre = params.get("nombre") or "Billetera"
    ent = (
        None
        if es_ef
        else entidad_de_billetera(
            SimpleNamespace(entidad_id=params.get("entidad_id"), nombre=nombre)
        )
    )

    tabla_c = Contenedor.__table__
    filas = conn.execute(
        select(
            tabla_c.c.id,
            tabla_c.c.es_efectivo,
            tabla_c.c.entidad_id,
            tabla_c.c.origen,
            tabla_c.c.orden,
            tabla_c.c.fecha_creacion,
        ).where(tabla_c.c.usuario_id == usuario_id)
    ).mappings().all()

    if es_ef:
        for f in filas:
            if bool(f["es_efectivo"]):
                return f["id"]
    elif ent is not None:
        cands = [
            f
            for f in filas
            if not bool(f["es_efectivo"]) and f["entidad_id"] == ent
        ]
        if cands:
            no_sep = [
                f
                for f in cands
                if _valor_str(f["origen"]) != OrigenContenedor.SEPARADA.value
            ]
            pool = no_sep if no_sep else cands
            elegido = min(
                pool,
                key=lambda f: (
                    _clave_fecha(f["fecha_creacion"]),
                    int(f["orden"] or 0),
                    str(f["id"]),
                ),
            )
            return elegido["id"]

    ordenes = [int(f["orden"]) for f in filas if f["orden"] is not None]
    nuevo_orden = (max(ordenes) + 1) if ordenes else 0
    nuevo_id = uuid4()
    fecha_c = params.get("fecha_creacion") or datetime.now(timezone.utc)
    conn.execute(
        sa_insert(tabla_c).values(
            id=nuevo_id,
            usuario_id=usuario_id,
            nombre="Efectivo" if es_ef else nombre,
            entidad_id=ent,
            es_efectivo=es_ef,
            orden=nuevo_orden,
            origen=OrigenContenedor.ALTA,
            aviso_union_pendiente=False,
            fecha_creacion=fecha_c,
        )
    )
    return nuevo_id


event.listen(Session, "before_flush", _on_before_flush)
