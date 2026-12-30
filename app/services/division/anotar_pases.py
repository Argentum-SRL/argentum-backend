"""
Anotación de pases hechos de un grupo en las finanzas propias de cada participante (7.14 D2).

Solo sincroniza si el pase involucra al participante con cuenta (de o a) y cuenta (sin borrar y
no rechazado). Si yo pasé la plata: ALTA en la deuda del grupo (+monto) y transacción devuelto;
si me la pasaron: PAGO (-monto) y transacción cobrado.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billetera import Billetera
from app.models.deuda import ROL_COBRADO, ROL_DEVUELTO, ROL_PERDON
from app.models.division import (
    ANOTACION_ANOTADO,
    ANOTACION_NO_ANOTADO,
    ANOTACION_SOLO_DEUDA,
    ANOTAR_NUNCA,
    PASE_PERDON,
    PASE_RECHAZADO,
    AnotacionDivision,
    GrupoDivision,
    ParticipanteDivision,
    PaseDivision,
)
from app.models.transaccion import (
    EstadoVerificacionTransaccion,
    MetodoPago,
    TipoTransaccion,
    Transaccion,
)
from app.services import presupuesto_service
from app.services.definiciones_service import (
    Naturaleza,
    cargar_contexto,
    cond_espejo_de,
    es_billetera_de_inversion,
    es_gasto,
    naturaleza,
)
from app.services.deudas import deudas_de_grupo
from app.services.division import anotar_cuentas as ac, errores
from app.services.division.anotar_parte import anotar_parte_pase, validar_para_parte
from app.services.division.anotar_perdon import sincronizar_perdon
from app.services.division.calculo import CENTAVO, CERO
from app.services.division.errores import ErrorDivision
from app.services.transaccion_de_grupo import quitar_fila_marcada
from app.utils.fecha import hoy_argentina

SIN_CAMBIO = object()


def _buscar_anotacion(
    db: Session, pase_id: UUID, participante_id: UUID, usuario_id: UUID
) -> Optional[AnotacionDivision]:
    return db.execute(
        select(AnotacionDivision).where(
            AnotacionDivision.pase_id == pase_id,
            AnotacionDivision.participante_id == participante_id,
            AnotacionDivision.usuario_id == usuario_id,
        )
    ).scalar_one_or_none()


def fecha_de_transaccion_pase(
    db: Session, usuario_id: UUID, transaccion_id: UUID
) -> Optional[date]:
    """Devuelve la fecha de una transacción propia para usarla en el pase si no vino fecha."""
    tx = db.execute(
        select(Transaccion).where(
            Transaccion.id == transaccion_id, Transaccion.usuario_id == usuario_id
        )
    ).scalar_one_or_none()
    return tx.fecha if tx is not None else None


def _deshacer_anotacion(db: Session, anot: AnotacionDivision) -> None:
    """Quita la fila creada o suelta la enganchada (dejándola igual) y quita el movimiento."""
    marcadas = db.execute(
        select(Transaccion).where(Transaccion.anotacion_division_id == anot.id)
    ).scalars().all()
    era_gasto = bool((anot.datos_pago or {}).get("era_gasto"))
    for tx in marcadas:
        if not anot.transaccion_creada and tx.id == anot.transaccion_id:
            tx.movimiento_deuda_id = None
            tx.rol_deuda = None
            tx.anotacion_division_id = None
            db.flush()
            if era_gasto:
                presupuesto_service.registrar_impacto_presupuesto(
                    db, tx, revertir=False, commit=False
                )
        else:
            if (
                tx.rol_deuda == ROL_PERDON
                and tx.tipo == TipoTransaccion.EGRESO
                and tx.saldo_aplicado
            ):
                presupuesto_service.registrar_impacto_presupuesto(
                    db, tx, revertir=True, commit=False
                )
            quitar_fila_marcada(db, tx)

    anot.transaccion_id = None
    anot.transaccion_creada = False
    anot.cuenta_id = None
    db.flush()
    ac.quitar_movimiento_de_anotacion(db, anot)


def quitar_anotacion(
    db: Session, anot: AnotacionDivision, *, borrar: bool = True
) -> None:
    """Deshace lo anotado por un pase; borra la anotación o la deja como no_anotado."""
    _deshacer_anotacion(db, anot)
    if borrar:
        db.delete(anot)
    else:
        anot.estado = ANOTACION_NO_ANOTADO
    db.flush()


def sirve_para_pase(db: Session, tx: Transaccion, sale: bool) -> bool:
    """True si esa transacción puede ser la plata de un pase, sin mirar el monto ni la moneda."""
    b = db.get(Billetera, tx.billetera_id)
    return not (
        tx.tipo != (TipoTransaccion.EGRESO if sale else TipoTransaccion.INGRESO)
        or tx.estado_verificacion not in (None, EstadoVerificacionTransaccion.CONFIRMADA)
        or tx.rol_deuda is not None
        or tx.movimiento_deuda_id is not None
        or tx.anotacion_division_id is not None
        or naturaleza(tx) not in (Naturaleza.EGRESO, Naturaleza.INGRESO)
        or tx.grupo_cuotas_id is not None
        or tx.tarjeta_id is not None
        or tx.metodo_pago == MetodoPago.CREDITO
        or db.execute(select(Transaccion.id).where(cond_espejo_de(tx.id))).first() is not None
        or b is None
        or es_billetera_de_inversion(b)
    )


def _validar_enganchada_pase(
    db: Session, usuario_id: UUID, tx_id: UUID, pase: PaseDivision, soy_de: bool
) -> Transaccion:
    tx = db.execute(
        select(Transaccion).where(Transaccion.id == tx_id, Transaccion.usuario_id == usuario_id)
    ).scalar_one_or_none()
    if tx is None:
        raise ErrorDivision(errores.PAGO_NO_EXISTE, 404)

    if (
        not sirve_para_pase(db, tx, sale=soy_de)
        or Decimal(str(tx.monto)).quantize(CENTAVO) != Decimal(str(pase.monto)).quantize(CENTAVO)
        or ac.valor_enum(tx.moneda) != ac.valor_enum(pase.moneda)
    ):
        raise ErrorDivision(errores.PLATA_NO_SIRVE, 400)
    return tx


def _sincronizar_participante(
    db: Session,
    grupo: GrupoDivision,
    pase: PaseDivision,
    p: ParticipanteDivision,
    nombres: dict[UUID, str],
    datos_entrada: Any,
    hoy: date,
    *,
    al_restaurar: bool,
) -> None:
    usuario_id = p.usuario_id
    anot = _buscar_anotacion(db, pase.id, p.id, usuario_id)
    if anot is not None and anot.congelada:
        return
    cuenta = pase.borrado_en is None and pase.estado != PASE_RECHAZADO

    if not cuenta:
        if anot is not None:
            _deshacer_anotacion(db, anot)
            if pase.borrado_en is None:
                if anot.datos_pago is None:
                    db.delete(anot)
                else:
                    anot.estado = ANOTACION_NO_ANOTADO
                db.flush()
        return

    if datos_entrada is SIN_CAMBIO:
        datos_pago = dict(anot.datos_pago) if (anot and anot.datos_pago) else None
    else:
        datos_pago = datos_entrada

    if anot is None:
        anot = AnotacionDivision(
            grupo_id=grupo.id,
            participante_id=p.id,
            usuario_id=usuario_id,
            pase_id=pase.id,
            estado=ANOTACION_SOLO_DEUDA,
            anotar=True,
            datos_pago=datos_pago,
        )
        db.add(anot)
        db.flush()
    else:
        _deshacer_anotacion(db, anot)
        anot.datos_pago = datos_pago
        anot.anotar = True

    soy_de = p.id == pase.de_id
    monto = Decimal(str(pase.monto)).quantize(CENTAVO)
    delta = monto if soy_de else -monto
    otro = nombres[pase.a_id] if soy_de else nombres[pase.de_id]
    desc = (
        f"Le pasaste a {otro} ({grupo.nombre})"
        if soy_de
        else f"Te pasó {otro} ({grupo.nombre})"
    )
    rol = ROL_DEVUELTO if soy_de else ROL_COBRADO

    deuda = deudas_de_grupo.deuda_de_grupo(
        db, usuario_id, grupo.id, grupo.nombre, pase.moneda, pase.fecha
    )
    mov = deudas_de_grupo.mover(db, deuda, delta, pase.fecha, nota=desc)
    anot.movimiento_deuda_id = mov.id if mov else None

    if datos_pago and datos_pago.get("cuenta_id"):
        try:
            billetera = ac.obtener_cuenta(
                db, usuario_id, UUID(datos_pago["cuenta_id"]), pase.moneda
            )
        except ErrorDivision:
            if not al_restaurar:
                raise
            anot.estado = ANOTACION_SOLO_DEUDA
            db.flush()
            return
        tx = deudas_de_grupo.agregar_fila(
            db, deuda, mov, billetera, rol, monto, pase.fecha, desc, hoy
        )
        if tx is not None:
            tx.anotacion_division_id = anot.id
            anot.transaccion_id = tx.id
            anot.transaccion_creada = True
            anot.cuenta_id = billetera.id
        anot.estado = ANOTACION_ANOTADO
    elif datos_pago and datos_pago.get("transaccion_id") and datos_pago.get("parte"):
        try:
            tx, usado = validar_para_parte(
                db, usuario_id, UUID(datos_pago["transaccion_id"]), pase, soy_de
            )
        except ErrorDivision:
            if not al_restaurar:
                raise
            anot.estado = ANOTACION_SOLO_DEUDA
            db.flush()
            return
        if usado == CERO and monto == Decimal(str(tx.monto)).quantize(CENTAVO):
            _enganchar_pase(db, usuario_id, tx, anot, mov, rol, {"transaccion_id": str(tx.id)}, hoy)
        else:
            anotar_parte_pase(db, pase, anot, deuda, mov, tx, rol, monto, desc, hoy)
    elif datos_pago and datos_pago.get("transaccion_id"):
        try:
            tx = _validar_enganchada_pase(
                db, usuario_id, UUID(datos_pago["transaccion_id"]), pase, soy_de
            )
        except ErrorDivision:
            if not al_restaurar:
                raise
            anot.estado = ANOTACION_SOLO_DEUDA
            db.flush()
            return
        _enganchar_pase(db, usuario_id, tx, anot, mov, rol, datos_pago, hoy)
    else:
        anot.estado = ANOTACION_SOLO_DEUDA
    db.flush()


def _enganchar_pase(
    db: Session, usuario_id: UUID, tx: Transaccion, anot: AnotacionDivision,
    mov, rol: str, datos_pago: dict[str, Any], hoy: date,
) -> None:
    era_gasto = tx.tipo == TipoTransaccion.EGRESO and es_gasto(
        tx, cargar_contexto(db, usuario_id, hoy=hoy)
    )
    if era_gasto:
        presupuesto_service.registrar_impacto_presupuesto(db, tx, revertir=True, commit=False)
    anot.datos_pago = {**datos_pago, "era_gasto": era_gasto}
    tx.movimiento_deuda_id = mov.id
    tx.rol_deuda = rol
    tx.anotacion_division_id = anot.id
    anot.transaccion_id = tx.id
    anot.transaccion_creada = False
    anot.cuenta_id = tx.billetera_id
    anot.estado = ANOTACION_ANOTADO


def sincronizar_pase(
    db: Session,
    grupo: GrupoDivision,
    pase: PaseDivision,
    *,
    cuenta_id: Optional[UUID] = None,
    transaccion_id: Optional[UUID] = None,
    parte_de_transaccion: bool = False,
    usuario_pago_id: Optional[UUID] = None,
    conservar_datos: bool = False,
    al_restaurar: bool = False,
    familiar: Optional[bool] = None,
    solo_usuario_id: Optional[UUID] = None,
    hoy: Optional[date] = None,
) -> None:
    """Sincroniza el pase o perdón en las finanzas de quienes participan y tienen cuenta."""
    ref_hoy = hoy or hoy_argentina()
    quien_pago = usuario_pago_id
    involucrados = db.execute(
        select(ParticipanteDivision).where(
            ParticipanteDivision.grupo_id == grupo.id,
            ParticipanteDivision.id.in_((pase.de_id, pase.a_id)),
        ).order_by(ParticipanteDivision.usuario_id)  # mismo orden de bloqueo en todo grupo
    ).scalars().all()
    nombres = {p.id: p.nombre for p in involucrados}

    if pase.tipo == PASE_PERDON:
        for p in involucrados:
            if p.usuario_id is None or not p.activo or p.anotar == ANOTAR_NUNCA:
                continue
            if solo_usuario_id is not None and p.usuario_id != solo_usuario_id:
                continue
            fam_p = None if conservar_datos else familiar
            sincronizar_perdon(
                db, grupo, pase, p, nombres, fam_p, ref_hoy, _deshacer_anotacion
            )
        return

    if cuenta_id is not None or transaccion_id is not None:
        quien_p = next(
            (p for p in involucrados if quien_pago is not None and p.usuario_id == quien_pago),
            None,
        )
        if quien_p is None and quien_pago is not None:
            quien_p = db.execute(
                select(ParticipanteDivision).where(
                    ParticipanteDivision.grupo_id == grupo.id,
                    ParticipanteDivision.usuario_id == quien_pago,
                )
            ).scalar_one_or_none()
        if quien_p is not None and quien_p.anotar == ANOTAR_NUNCA:
            raise ErrorDivision(errores.GRUPO_SIN_ANOTAR, 400)
        if quien_pago is None or not any(p.usuario_id == quien_pago for p in involucrados):
            raise ErrorDivision(errores.PASE_AJENO, 400)

    datos_quien: Any = SIN_CAMBIO
    if not conservar_datos:
        if cuenta_id is not None:
            datos_quien = {"cuenta_id": str(cuenta_id)}
        elif transaccion_id is not None:
            datos_quien = (
                {"transaccion_id": str(transaccion_id), "parte": True}
                if parte_de_transaccion
                else {"transaccion_id": str(transaccion_id)}
            )
        else:
            datos_quien = None

    for p in involucrados:
        if p.usuario_id is None or not p.activo or p.anotar == ANOTAR_NUNCA:
            continue
        if solo_usuario_id is not None and p.usuario_id != solo_usuario_id:
            continue
        es_otro = quien_pago is None or p.usuario_id != quien_pago
        datos_p = SIN_CAMBIO if es_otro else datos_quien
        _sincronizar_participante(
            db, grupo, pase, p, nombres, datos_p, ref_hoy, al_restaurar=al_restaurar or es_otro
        )
