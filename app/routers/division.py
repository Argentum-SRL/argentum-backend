# -*- coding: utf-8 -*-
"""
División de gastos (7.14). D0: calculadora rápida. D1: grupos, gastos, pases e historial.

Los servicios frenan con ErrorDivision (textos en app/services/division/errores.py) y acá se pasa
a la respuesta en un único lugar (_hacer). Los servicios hacen flush y nunca commit; el commit lo
hace este router. Las altas aceptan Idempotency-Key con idempotencia_service.ejecutar.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Callable, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models.usuario import Usuario
from app.schemas.division import CuentaDivisionIn, CuentaDivisionRead
from app.schemas.division_grupos import (
    GastoCreateIn,
    GastoDetalleRead,
    GastosListaRead,
    GastoUpdateIn,
    GrupoCreateIn,
    GrupoDetalleRead,
    GrupoListaRead,
    GrupoUpdateIn,
    HistorialRead,
    MiAnotacionGastoIn,
    MiAnotacionGrupoIn,
    PaseCreateIn,
    PaseRead,
    PerdonCreateIn,
    PersonaNuevaIn,
    PersonaUpdateIn,
    ReintegroIn,
    SugerenciaCobroRead,
    VersionIn,
)
from app.services import idempotencia_service
from app.services.division.acceso import (
    gasto_del_grupo,
    grupo_para_cambiar,
    grupo_para_ver,
)
from app.services.division.ajustes import SIN_CAMBIO_AJUSTE, AjusteEntrada
from app.services.division.anotar_eleccion import (
    cambiar_preferencia_grupo,
    elegir_anotacion_gasto,
)
from app.services.division.anotar_gastos import SIN_CAMBIO, sincronizar_gasto
from app.services.division.anotar_pases import fecha_de_transaccion_pase, sincronizar_pase
from app.services.division.borrar import borrar_grupo
from app.services.division.calculadora import (
    ConsumoIn,
    CuentaIn,
    ExtraIn,
    PersonaIn,
    dividir_cuenta,
)
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import (
    DatosGasto,
    cambiar_gasto,
    categoria_del_gasto,
    crear_gasto,
    eliminar_gasto,
    restaurar_gasto,
)
from app.services.division.grupos import (
    archivar_grupo,
    cambiar_grupo,
    crear_grupo,
    reabrir_grupo,
)
from app.services.division.lectura import (
    detalle_gasto,
    detalle_grupo,
    detalle_pase,
    listar_gastos,
    listar_grupos,
    listar_historial,
    listar_pases,
)
from app.services.division.participantes import (
    cambiar_persona,
    sacar_persona,
    sumar_persona,
)
from app.services.division.pases_hechos import (
    crear_pase,
    eliminar_pase,
    restaurar_pase,
)
from app.services.division.perdones import crear_perdon
from app.services.division.reintegros import cargar_reintegro, quitar_reintegro
from app.services.division.reparto_gasto import (
    ConsumoEntrada,
    ConsumoPersonaEntrada,
    ExtraEntrada,
    PagadorEntrada,
    ParteEntrada,
)
from app.services.division.sugerencias import sugerencias_de_cobro

router = APIRouter(prefix="/division", tags=["division"])


def _hacer(operar: Callable[[], Any]) -> Any:
    """Corre una operación de división y pasa ErrorDivision a la respuesta."""
    try:
        return operar()
    except ErrorDivision as e:
        raise HTTPException(status_code=e.codigo, detail=e.mensaje)


def _correr(db: Session, operar: Callable[[], Any], commit: bool = True) -> Any:
    """Corre una escritura con rollback si falla; commit=False deja el commit a quien llama."""
    try:
        resultado = _hacer(operar)
    except Exception:
        db.rollback()
        raise
    if commit:
        db.commit()
    return resultado


def _alta(
    db: Session,
    request: Request,
    usuario: Usuario,
    cuerpo: dict[str, Any],
    operar: Callable[[], Any],
    serializar: Callable[[Any], dict[str, Any]],
):
    """Alta idempotente con un solo commit y respuesta 201."""
    return idempotencia_service.ejecutar(
        db=db,
        request=request,
        usuario_id=usuario.id,
        cuerpo=cuerpo,
        operar=lambda: _correr(db, operar, commit=False),
        serializar=serializar,
        codigo=status.HTTP_201_CREATED,
    )


def _json_grupo(db: Session, par: tuple) -> dict[str, Any]:
    grupo, yo = par
    return GrupoDetalleRead.model_validate(detalle_grupo(db, grupo, yo)).model_dump(mode="json")


def _json_gasto(db: Session, terna: tuple) -> dict[str, Any]:
    grupo, yo, gasto = terna
    return GastoDetalleRead.model_validate(detalle_gasto(db, grupo, yo, gasto)).model_dump(
        mode="json"
    )


def _json_pase(db: Session, terna: tuple) -> dict[str, Any]:
    grupo, yo, pase = terna
    return PaseRead.model_validate(detalle_pase(db, grupo, pase, yo)).model_dump(mode="json")


def _datos_gasto(data: GastoCreateIn, *, en_put: bool = False) -> DatosGasto:
    if en_put and "ajuste" not in data.model_fields_set:
        ajuste: Any = SIN_CAMBIO_AJUSTE
    elif data.ajuste is None:
        ajuste = None
    else:
        ajuste = AjusteEntrada(
            data.ajuste.tipo, data.ajuste.monto, data.ajuste.compartir, data.ajuste.participante_id
        )
    return DatosGasto(
        descripcion=data.descripcion,
        categoria=data.categoria,
        subcategoria=data.subcategoria,
        fecha=data.fecha,
        moneda=data.moneda,
        total=data.total,
        modo=data.modo,
        pagadores=tuple(PagadorEntrada(p.participante_id, p.monto) for p in data.pagadores),
        partes=tuple(
            ParteEntrada(p.participante_id, p.peso, p.valor, p.no_paga) for p in data.partes
        ),
        consumos=tuple(
            ConsumoEntrada(
                c.monto,
                c.descripcion,
                tuple(ConsumoPersonaEntrada(cp.participante_id, cp.peso) for cp in c.consumen),
            )
            for c in data.consumos
        ),
        extras=tuple(ExtraEntrada(e.tipo, e.monto, e.forma, e.descripcion) for e in data.extras),
        ajuste=ajuste,
    )


# ---- Rutas fijas ----


@router.post("/calcular", response_model=CuentaDivisionRead)
def calcular_division(
    data: CuentaDivisionIn, _usuario: Usuario = Depends(get_current_user)
) -> dict[str, Any]:
    """Divide una cuenta sin guardar nada."""
    cuenta = CuentaIn(
        personas=[PersonaIn(**p.model_dump()) for p in data.personas],
        modo=data.modo,
        total=data.total,
        cuenta=data.cuenta,
        propina_porcentaje=data.propina_porcentaje,
        consumos=[ConsumoIn(c.monto, tuple(c.consumen)) for c in data.consumos],
        extras=[ExtraIn(e.tipo, e.monto, e.forma) for e in data.extras],
    )
    resultado = _hacer(lambda: dividir_cuenta(cuenta))
    return {"moneda": data.moneda, **asdict(resultado)}


@router.post("/grupos", response_model=GrupoDetalleRead, status_code=status.HTTP_201_CREATED)
def alta_grupo(
    data: GrupoCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Crea un grupo con el dueño y las personas recibidas."""
    personas = [(p.nombre, p.peso) for p in data.personas]
    return _alta(
        db,
        request,
        usuario,
        data.model_dump(mode="json"),
        lambda: crear_grupo(db, usuario, data.nombre, data.moneda, data.mi_nombre, personas),
        lambda par: _json_grupo(db, par),
    )


@router.get("/grupos", response_model=list[GrupoListaRead])
def ver_grupos(
    estado: Literal["activo", "archivado"] = Query("activo"),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lista los grupos del usuario por estado, lo más nuevo primero."""
    return listar_grupos(db, usuario.id, estado=estado)


@router.get("/cobros/{transaccion_id}/sugerencias", response_model=list[SugerenciaCobroRead])
def ver_sugerencias_de_cobro(
    transaccion_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """De qué pase pendiente puede ser una plata que entró o salió. No anota nada."""
    return _hacer(lambda: sugerencias_de_cobro(db, usuario.id, transaccion_id))


# ---- Rutas de un grupo ----


@router.get("/grupos/{grupo_id}", response_model=GrupoDetalleRead)
def ver_grupo(
    grupo_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Detalle del grupo con personas, saldos por moneda y pases pendientes."""
    grupo, yo = _hacer(lambda: grupo_para_ver(db, usuario.id, grupo_id))
    return detalle_grupo(db, grupo, yo)


@router.patch("/grupos/{grupo_id}", response_model=GrupoDetalleRead)
def editar_grupo(
    grupo_id: UUID,
    data: GrupoUpdateIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Edita nombre y/o moneda del grupo controlando versión."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        cambiar_grupo(db, grupo, yo, data.version, nombre=data.nombre, moneda=data.moneda)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.patch("/grupos/{grupo_id}/mi-anotacion", response_model=GrupoDetalleRead)
def editar_mi_anotacion_grupo(
    grupo_id: UUID,
    data: MiAnotacionGrupoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia si los gastos de este grupo se anotan siempre, preguntando o nunca."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        cambiar_preferencia_grupo(db, grupo, yo, data.anotar, anotado=data.anotado)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.delete("/grupos/{grupo_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_grupo(
    grupo_id: UUID,
    version: int = Query(..., ge=1),
    anotado: Optional[Literal["dejar", "sacar"]] = Query(None),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
) -> None:
    """Borra un grupo, dejando o sacando lo que ya está anotado en mis cuentas."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, archivado_ok=True)
        borrar_grupo(db, grupo, yo, version, anotado)

    _correr(db, _op)


@router.post("/grupos/{grupo_id}/archivar", response_model=GrupoDetalleRead)
def post_archivar_grupo(
    grupo_id: UUID,
    data: VersionIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Archiva un grupo (también si tiene saldos pendientes)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, archivado_ok=True)
        archivar_grupo(db, grupo, yo, data.version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.post("/grupos/{grupo_id}/reabrir", response_model=GrupoDetalleRead)
def post_reabrir_grupo(
    grupo_id: UUID,
    data: VersionIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Reabre un grupo archivado."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, archivado_ok=True)
        reabrir_grupo(db, grupo, yo, data.version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


# ---- Personas ----


@router.post(
    "/grupos/{grupo_id}/personas",
    response_model=GrupoDetalleRead,
    status_code=status.HTTP_201_CREATED,
)
def alta_persona(
    grupo_id: UUID,
    data: PersonaNuevaIn,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Suma una persona al grupo o reactiva una que se había ido."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        sumar_persona(db, grupo, yo, data.nombre, data.peso)
        return grupo, yo

    return _alta(
        db,
        request,
        usuario,
        data.model_dump(mode="json"),
        _op,
        lambda par: _json_grupo(db, par),
    )


@router.patch("/grupos/{grupo_id}/personas/{persona_id}", response_model=GrupoDetalleRead)
def editar_persona(
    grupo_id: UUID,
    persona_id: UUID,
    data: PersonaUpdateIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia nombre y/o peso de una persona del grupo."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        cambiar_persona(db, grupo, yo, persona_id, data.version, data.nombre, data.peso)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.delete("/grupos/{grupo_id}/personas/{persona_id}", response_model=GrupoDetalleRead)
def borrar_persona(
    grupo_id: UUID,
    persona_id: UUID,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Saca a una persona del grupo (la borra si no tiene historia; si no, queda inactiva)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        sacar_persona(db, grupo, yo, persona_id, version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


# ---- Gastos ----


@router.post(
    "/grupos/{grupo_id}/gastos",
    response_model=GastoDetalleRead,
    status_code=status.HTTP_201_CREATED,
)
def alta_gasto(
    grupo_id: UUID,
    data: GastoCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Carga un gasto en el grupo y calcula el reparto con el motor."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        gasto = crear_gasto(db, grupo, yo, _datos_gasto(data))
        mi_pago = data.mi_pago if data.mi_pago is not None else (
            SIN_CAMBIO if data.mis_pagos is not None else None
        )
        mis_pagos = data.mis_pagos if data.mis_pagos is not None else SIN_CAMBIO
        anotar_val = data.anotar if data.anotar is not None else SIN_CAMBIO
        sincronizar_gasto(
            db, grupo, gasto, mi_pago=mi_pago, mis_pagos=mis_pagos,
            resto_sin_anotar=data.resto_sin_anotar, usuario_pago_id=usuario.id,
            anotar=anotar_val,
        )
        return grupo, yo, gasto

    return _alta(
        db,
        request,
        usuario,
        data.model_dump(mode="json"),
        _op,
        lambda terna: _json_gasto(db, terna),
    )


@router.get("/grupos/{grupo_id}/gastos", response_model=GastosListaRead)
def ver_gastos(
    grupo_id: UUID,
    limite: int = Query(50, ge=1, le=100),
    desde: int = Query(0, ge=0),
    eliminados: bool = Query(False),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lista los gastos del grupo, lo más nuevo primero."""
    grupo, yo = _hacer(lambda: grupo_para_ver(db, usuario.id, grupo_id))
    return listar_gastos(db, grupo, yo, limite=limite, desde=desde, eliminados=eliminados)


@router.get("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleRead)
def ver_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Detalle completo de un gasto del grupo."""

    def _op():
        grupo, yo = grupo_para_ver(db, usuario.id, grupo_id)
        gasto = gasto_del_grupo(db, grupo.id, gasto_id)
        return grupo, yo, gasto

    grupo, yo, gasto = _hacer(_op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.put("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleRead)
def editar_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: GastoUpdateIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Reemplaza un gasto controlando su versión y recalcula el reparto."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        version_antes = data.version
        categoria_antes = categoria_del_gasto(db, grupo, gasto_id)
        gasto = cambiar_gasto(
            db, grupo, yo, gasto_id, data.version, _datos_gasto(data, en_put=True)
        )
        mi_pago_vino = "mi_pago" in data.model_fields_set or "mis_pagos" in data.model_fields_set
        anotar_vino = "anotar" in data.model_fields_set and data.anotar is not None
        if gasto.version != version_antes or mi_pago_vino or anotar_vino:
            mi_pago = data.mi_pago if "mi_pago" in data.model_fields_set else SIN_CAMBIO
            mis_pagos = data.mis_pagos if "mis_pagos" in data.model_fields_set else SIN_CAMBIO
            anotar_val = data.anotar if anotar_vino else SIN_CAMBIO
            sincronizar_gasto(
                db, grupo, gasto, mi_pago=mi_pago, mis_pagos=mis_pagos,
                resto_sin_anotar=data.resto_sin_anotar, usuario_pago_id=usuario.id,
                categoria_antes=categoria_antes, anotar=anotar_val,
            )
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.put(
    "/grupos/{grupo_id}/gastos/{gasto_id}/mi-anotacion", response_model=GastoDetalleRead
)
def editar_mi_anotacion_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: MiAnotacionGastoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elige si anotar o no un gasto en mis cuentas (personal: no sube versión ni deja evento)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        gasto = elegir_anotacion_gasto(
            db, grupo, yo, gasto_id, data.anotar, mi_pago=data.mi_pago,
            mis_pagos=data.mis_pagos, resto_sin_anotar=data.resto_sin_anotar,
        )
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.delete("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleRead)
def borrar_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elimina un gasto (se puede restaurar)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        gasto = eliminar_gasto(db, grupo, yo, gasto_id, version)
        sincronizar_gasto(db, grupo, gasto, usuario_pago_id=usuario.id)
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.post("/grupos/{grupo_id}/gastos/{gasto_id}/restaurar", response_model=GastoDetalleRead)
def post_restaurar_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: VersionIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Restaura un gasto eliminado."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        gasto = restaurar_gasto(db, grupo, yo, gasto_id, data.version)
        sincronizar_gasto(db, grupo, gasto, usuario_pago_id=usuario.id, al_restaurar=True)
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.post("/grupos/{grupo_id}/gastos/{gasto_id}/reintegro", response_model=GastoDetalleRead)
def post_reintegro(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ReintegroIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Carga el reintegro de un gasto (reemplaza el anterior), repartido o de quien pagó."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        gasto = cargar_reintegro(
            db, grupo, yo, gasto_id, data.version, data.monto, repartido=data.repartir,
            fecha=data.fecha, participante_id=data.participante_id,
            transaccion_id=data.transaccion_id,
        )
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.delete("/grupos/{grupo_id}/gastos/{gasto_id}/reintegro", response_model=GastoDetalleRead)
def borrar_reintegro(
    grupo_id: UUID,
    gasto_id: UUID,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Quita el reintegro de un gasto."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        return grupo, yo, quitar_reintegro(db, grupo, yo, gasto_id, version)

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


# ---- Pases hechos ----


@router.post(
    "/grupos/{grupo_id}/pases",
    response_model=PaseRead,
    status_code=status.HTTP_201_CREATED,
)
def alta_pase(
    grupo_id: UUID,
    data: PaseCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Registra plata que una persona del grupo ya le pasó a otra."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        fecha_pase = data.fecha
        if fecha_pase is None and data.transaccion_id is not None:
            fecha_pase = fecha_de_transaccion_pase(db, usuario.id, data.transaccion_id)
        pase = crear_pase(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, fecha_pase
        )
        sincronizar_pase(
            db,
            grupo,
            pase,
            cuenta_id=data.cuenta_id,
            transaccion_id=data.transaccion_id,
            parte_de_transaccion=data.parte_de_transaccion,
            usuario_pago_id=usuario.id,
        )
        return grupo, yo, pase

    return _alta(
        db,
        request,
        usuario,
        data.model_dump(mode="json"),
        _op,
        lambda terna: _json_pase(db, terna),
    )


@router.post(
    "/grupos/{grupo_id}/perdones",
    response_model=PaseRead,
    status_code=status.HTTP_201_CREATED,
)
def alta_perdon(
    grupo_id: UUID,
    data: PerdonCreateIn,
    request: Request,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Perdona toda o parte de la deuda entre dos personas del grupo."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        pase = crear_perdon(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, data.fecha
        )
        sincronizar_pase(
            db, grupo, pase, usuario_pago_id=usuario.id, familiar=data.familiar
        )
        return grupo, yo, pase

    return _alta(
        db,
        request,
        usuario,
        data.model_dump(mode="json"),
        _op,
        lambda terna: _json_pase(db, terna),
    )


@router.get("/grupos/{grupo_id}/pases", response_model=list[PaseRead])
def ver_pases(
    grupo_id: UUID,
    eliminados: bool = Query(False),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lista los pases hechos del grupo, lo más nuevo primero."""
    grupo, yo = _hacer(lambda: grupo_para_ver(db, usuario.id, grupo_id))
    return listar_pases(db, grupo, yo, eliminados=eliminados)


@router.delete("/grupos/{grupo_id}/pases/{pase_id}", response_model=PaseRead)
def borrar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elimina un pase hecho (se puede restaurar)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        pase = eliminar_pase(db, grupo, yo, pase_id)
        sincronizar_pase(db, grupo, pase, usuario_pago_id=usuario.id, conservar_datos=True)
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return detalle_pase(db, grupo, pase, yo)


@router.post("/grupos/{grupo_id}/pases/{pase_id}/restaurar", response_model=PaseRead)
def post_restaurar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Restaura un pase eliminado."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id)
        pase = restaurar_pase(db, grupo, yo, pase_id)
        sincronizar_pase(
            db, grupo, pase, usuario_pago_id=usuario.id, conservar_datos=True, al_restaurar=True
        )
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return detalle_pase(db, grupo, pase, yo)


# ---- Historial ----


@router.get("/grupos/{grupo_id}/historial", response_model=HistorialRead)
def ver_historial(
    grupo_id: UUID,
    limite: int = Query(50, ge=1, le=100),
    desde: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Historial paginado de todo lo que cambió en el grupo, lo más nuevo primero."""
    grupo, _yo = _hacer(lambda: grupo_para_ver(db, usuario.id, grupo_id))
    return listar_historial(db, grupo, limite=limite, desde=desde)
