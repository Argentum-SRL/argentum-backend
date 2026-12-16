"""Servicios de gestión e invariantes de contenedores y cuentas (fase_vc1_modelo)."""
from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.entidades import entidad_de_billetera
from app.core.union_cuentas import elegir_principales
from app.models.billetera import Billetera, EstadoBilletera, TipoCuenta
from app.models.contenedor import Contenedor, OrigenContenedor
from app.models.usuario import Moneda
from app.services.definiciones_service import (
    cond_cuenta_automatica,
    es_billetera_de_inversion,
)


def _val(x) -> str:
    """Devuelve el valor de texto de un enum o cadena."""
    return x.value if hasattr(x, "value") else str(x)


def verificar_invariantes(
    db: Session, usuario_id: UUID | None = None
) -> list[str]:
    """Verifica todas las invariantes de contenedores y cuentas sobre la base.

    Retorna lista vacía si todo es consistente, o mensajes descriptivos por cada
    violación encontrada.
    """
    errores: list[str] = []

    q_cont = select(Contenedor)
    q_bill = select(Billetera)
    if usuario_id is not None:
        q_cont = q_cont.where(Contenedor.usuario_id == usuario_id)
        q_bill = q_bill.where(Billetera.usuario_id == usuario_id)

    contenedores = list(db.execute(q_cont).scalars().all())
    billeteras = list(db.execute(q_bill).scalars().all())

    cont_por_id: dict[UUID, Contenedor] = {c.id: c for c in contenedores}
    cuentas_por_cont: dict[UUID, list[Billetera]] = defaultdict(list)
    conts_por_usr: dict[UUID, list[Contenedor]] = defaultdict(list)

    for c in contenedores:
        conts_por_usr[c.usuario_id].append(c)

    for b in billeteras:
        if b.contenedor_id is None or b.contenedor_id not in cont_por_id:
            errores.append(f"Cuenta {b.id} sin contenedor válido.")
            continue
        cont = cont_por_id[b.contenedor_id]
        if cont.usuario_id != b.usuario_id:
            errores.append(
                f"Cuenta {b.id} pertenece a usuario distinto al de su contenedor {cont.id}."
            )
        cuentas_por_cont[cont.id].append(b)

    for c in contenedores:
        cuentas = cuentas_por_cont.get(c.id, [])
        if not cuentas:
            errores.append(f"Contenedor {c.id} no tiene cuentas.")
            continue

        if c.aviso_union_pendiente and (
            _val(c.origen) != OrigenContenedor.UNION_AUTOMATICA.value
            or bool(c.es_efectivo)
        ):
            errores.append(
                f"Contenedor {c.id} tiene aviso_union_pendiente fuera de union_automatica."
            )

        ordenes = sorted(int(b.orden_en_contenedor) for b in cuentas)
        if ordenes != list(range(len(cuentas))):
            errores.append(
                f"Contenedor {c.id} tiene orden_en_contenedor con huecos: {ordenes}."
            )

        if bool(c.es_efectivo):
            if c.entidad_id is not None:
                errores.append(
                    f"Contenedor de efectivo {c.id} tiene entidad_id={c.entidad_id!r}."
                )
            for b in cuentas:
                if not bool(b.es_efectivo):
                    errores.append(
                        f"Contenedor de efectivo {c.id} contiene cuenta no efectivo {b.id}."
                    )
        else:
            for b in cuentas:
                if bool(b.es_efectivo):
                    errores.append(
                        f"Cuenta de efectivo {b.id} en contenedor no efectivo {c.id}."
                    )
            if c.entidad_id is None and len(cuentas) != 1:
                errores.append(
                    f"Contenedor sin entidad {c.id} tiene {len(cuentas)} cuentas (esperado 1)."
                )

        por_moneda: dict[str, list[Billetera]] = defaultdict(list)
        for b in cuentas:
            es_inv = es_billetera_de_inversion(b)
            es_tipo_inv = _val(b.tipo_cuenta) == TipoCuenta.INVERSION.value
            if es_inv != es_tipo_inv:
                errores.append(
                    f"Cuenta {b.id} desincronizada: es_inversion={es_inv}, "
                    f"tipo_cuenta={_val(b.tipo_cuenta)}."
                )
            por_moneda[_val(b.moneda).upper()].append(b)

        for mon, grupo in por_moneda.items():
            ppales = [b for b in grupo if bool(b.principal_de_moneda)]
            cands = [
                b
                for b in grupo
                if _val(b.estado) == EstadoBilletera.ACTIVA.value
                and _val(b.tipo_cuenta) == TipoCuenta.DIA_A_DIA.value
            ]
            if len(ppales) > 1:
                errores.append(
                    f"Contenedor {c.id} tiene {len(ppales)} cuentas principales en {mon}."
                )
            for p in ppales:
                if (
                    _val(p.estado) != EstadoBilletera.ACTIVA.value
                    or _val(p.tipo_cuenta) != TipoCuenta.DIA_A_DIA.value
                ):
                    errores.append(
                        f"Cuenta {p.id} es principal_de_moneda pero no es activa dia_a_dia."
                    )
            if cands and len(ppales) != 1:
                errores.append(
                    f"Contenedor {c.id} tiene candidatas en {mon} pero {len(ppales)} principales."
                )
            if not cands and ppales:
                errores.append(
                    f"Contenedor {c.id} no tiene candidatas en {mon} pero tiene principal."
                )

    for uid, conts in conts_por_usr.items():
        ordenes_u = sorted(int(c.orden) for c in conts)
        if ordenes_u != list(range(len(conts))):
            errores.append(
                f"Usuario {uid} tiene orden de contenedores con huecos: {ordenes_u}."
            )
        cant_ef = sum(1 for c in conts if bool(c.es_efectivo))
        if cant_ef > 1:
            errores.append(
                f"Usuario {uid} tiene {cant_ef} contenedores de efectivo (máximo 1)."
            )
        ents_no_sep: dict[str, list[Contenedor]] = defaultdict(list)
        for c in conts:
            if (
                not bool(c.es_efectivo)
                and c.entidad_id is not None
                and _val(c.origen) != OrigenContenedor.SEPARADA.value
            ):
                ents_no_sep[c.entidad_id].append(c)
        for ent_id, lista_c in ents_no_sep.items():
            if len(lista_c) > 1:
                errores.append(
                    f"Usuario {uid} tiene {len(lista_c)} contenedores no separados "
                    f"para entidad {ent_id}."
                )
        for c in conts:
            if not bool(c.es_efectivo) and c.entidad_id is None:
                for b in cuentas_por_cont.get(c.id, []):
                    ent_ef = entidad_de_billetera(b)
                    if ent_ef is not None:
                        errores.append(
                            f"Cuenta {b.id} con entidad {ent_ef} en contenedor "
                            f"sin entidad {c.id}."
                        )

    return errores


def _aplicar_principales(cuentas: list[Billetera]) -> None:
    """Recalcula y aplica principal_de_moneda sobre las cuentas de un contenedor."""
    datos = [
        {
            "id": b.id,
            "moneda": b.moneda,
            "estado": b.estado,
            "tipo_cuenta": b.tipo_cuenta,
            "es_principal": bool(b.es_principal),
            "principal_de_moneda": bool(b.principal_de_moneda),
            "fecha_creacion": b.fecha_creacion,
        }
        for b in cuentas
    ]
    principales = elegir_principales(datos)
    for b in cuentas:
        esperado = principales[b.id]
        if bool(b.principal_de_moneda) != esperado:
            b.principal_de_moneda = esperado


def limpiar_contenedor(
    db: Session, contenedor_id: UUID, commit: bool = True
) -> None:
    """Limpia un contenedor tras borrar una cuenta: lo borra si quedó vacío o recalcula ppal."""
    cont = db.get(Contenedor, contenedor_id)
    if cont is None:
        return

    cuentas = list(
        db.execute(
            select(Billetera)
            .where(Billetera.contenedor_id == contenedor_id)
            .order_by(
                Billetera.orden_en_contenedor,
                Billetera.fecha_creacion,
                Billetera.id,
            )
        )
        .scalars()
        .all()
    )

    if not cuentas:
        usuario_id = cont.usuario_id
        db.delete(cont)
        db.flush()
        restantes = list(
            db.execute(
                select(Contenedor)
                .where(Contenedor.usuario_id == usuario_id)
                .order_by(Contenedor.orden, Contenedor.fecha_creacion, Contenedor.id)
            )
            .scalars()
            .all()
        )
        for idx, c in enumerate(restantes):
            if c.orden != idx:
                c.orden = idx
    else:
        for idx, b in enumerate(cuentas):
            if b.orden_en_contenedor != idx:
                b.orden_en_contenedor = idx
        _aplicar_principales(cuentas)

    if commit:
        db.commit()
    else:
        db.flush()


def separar_contenedor(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    commit: bool = True,
) -> list[Contenedor]:
    """Separa un contenedor unido automáticamente en contenedores individuales (8A)."""
    cont = db.execute(
        select(Contenedor).where(
            Contenedor.id == contenedor_id,
            Contenedor.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    if cont is None:
        raise LookupError("No se encontró esa billetera.")

    cuentas = list(
        db.execute(
            select(Billetera)
            .where(Billetera.contenedor_id == cont.id)
            .order_by(
                Billetera.orden_en_contenedor,
                Billetera.fecha_creacion,
                Billetera.id,
            )
        )
        .scalars()
        .all()
    )

    if (
        bool(cont.es_efectivo)
        or _val(cont.origen) != OrigenContenedor.UNION_AUTOMATICA.value
        or len(cuentas) < 2
    ):
        raise ValueError("Esta billetera no se puede separar.")

    ordenes = list(
        db.execute(
            select(Contenedor.orden).where(Contenedor.usuario_id == usuario_id)
        )
        .scalars()
        .all()
    )
    sig_orden = (max(ordenes) + 1) if ordenes else 0

    cont.aviso_union_pendiente = False
    cuentas[0].orden_en_contenedor = 0

    resultado: list[Contenedor] = [cont]
    for cta in cuentas[1:]:
        nuevo = Contenedor(
            usuario_id=usuario_id,
            nombre=cta.nombre,
            entidad_id=cont.entidad_id,
            es_efectivo=False,
            orden=sig_orden,
            origen=OrigenContenedor.SEPARADA,
            aviso_union_pendiente=False,
            fecha_creacion=cta.fecha_creacion,
        )
        sig_orden += 1
        db.add(nuevo)
        db.flush()
        cta.contenedor = nuevo
        cta.orden_en_contenedor = 0
        resultado.append(nuevo)

    _aplicar_principales([cuentas[0]])
    for cta in cuentas[1:]:
        _aplicar_principales([cta])

    if commit:
        db.commit()
        for c in resultado:
            db.refresh(c)
    else:
        db.flush()

    return resultado


def marcar_aviso_union_visto(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    commit: bool = True,
) -> Contenedor:
    """Marca como visto el aviso de unión automática (idempotente)."""
    cont = db.execute(
        select(Contenedor).where(
            Contenedor.id == contenedor_id,
            Contenedor.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    if cont is None:
        raise LookupError("No se encontró esa billetera.")

    cont.aviso_union_pendiente = False
    if commit:
        db.commit()
        db.refresh(cont)
    else:
        db.flush()
    return cont


def cuenta_para_movimiento(
    db: Session,
    usuario_id: UUID,
    contenedor_id: UUID,
    moneda: Moneda | str,
) -> Billetera | None:
    """Devuelve la cuenta automática principal del contenedor para esa moneda, o None (5A)."""
    cont = db.execute(
        select(Contenedor).where(
            Contenedor.id == contenedor_id,
            Contenedor.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()
    if cont is None:
        raise LookupError("No se encontró esa billetera.")

    mon_str = _val(moneda).upper()
    mon_enum = Moneda(mon_str) if mon_str in ("ARS", "USD") else moneda

    return db.execute(
        select(Billetera).where(
            Billetera.usuario_id == usuario_id,
            Billetera.contenedor_id == cont.id,
            Billetera.moneda == mon_enum,
            Billetera.estado == EstadoBilletera.ACTIVA,
            Billetera.principal_de_moneda.is_(True),
            cond_cuenta_automatica(),
        )
    ).scalar_one_or_none()
