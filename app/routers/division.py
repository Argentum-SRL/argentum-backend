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
from app.core.limiter import limiter
from app.models.usuario import Usuario
from app.schemas.division import CuentaDivisionIn, CuentaDivisionRead
from app.schemas.division_compartir import (
    GastosAnterioresRead,
    LinkApagarIn,
    LinkCreadoRead,
    LinkCreateIn,
    LinkRead,
    PasarGrupoIn,
    SalirGrupoIn,
    SumarAGastosIn,
    UnirseIn,
    VerLinkIn,
    VerLinkRead,
    YoUpdateIn,
)
from app.schemas.division_grupos import (
    GastoCalculadoRead,
    GastoCalcularIn,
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
    MiAnotacionPaseIn,
    MisConsumosIn,
    ObjetarGastoIn,
    PaseCreateIn,
    PaseRead,
    PerdonCreateIn,
    PersonaNuevaIn,
    PersonaUpdateIn,
    ReintegroIn,
    ResolverGastoIn,
    SugerenciaCobroRead,
    VersionIn,
)
from app.services import idempotencia_service
from app.services.division import acciones, consumos, invitaciones, salir, sumar_a_gastos, unirse
from app.services.division.acceso import (
    PERMISO_CARGAR,
    PERMISO_DUENO,
    PERMISO_LO_MIO,
    controlar_permiso,
    gasto_del_grupo,
    grupo_para_cambiar,
    grupo_para_ver,
    puede_editar_item,
)
from app.services.division.ajustes import SIN_CAMBIO_AJUSTE, AjusteEntrada
from app.services.division.anotar_eleccion import (
    cambiar_preferencia_grupo,
    elegir_anotacion_gasto,
)
from app.services.division.anotar_gastos import SIN_CAMBIO
from app.services.division.calculadora import (
    ConsumoIn,
    CuentaIn,
    ExtraIn,
    PersonaIn,
    dividir_cuenta,
)
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto
from app.services.division.grupos import crear_grupo
from app.services.division.lectura import (
    detalle_gasto,
    detalle_grupo,
    listar_gastos,
    listar_grupos,
    listar_historial,
)
from app.services.division.lectura_pases import detalle_pase, listar_pases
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


def _pase_resp(db: Session, grupo, pase, yo) -> dict[str, Any]:
    item = detalle_pase(db, grupo, pase, yo)
    item["puedo_editar"] = puede_editar_item(grupo, yo, item["cargado_por_id"])
    return item


def _json_pase(db: Session, terna: tuple) -> dict[str, Any]:
    grupo, yo, pase = terna
    return PaseRead.model_validate(_pase_resp(db, grupo, pase, yo)).model_dump(mode="json")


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
        descripcion=data.descripcion or "",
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
                c.unidades,
            )
            for c in data.consumos
        ),
        extras=tuple(ExtraEntrada(e.tipo, e.monto, e.forma, e.descripcion) for e in data.extras),
        ajuste=ajuste,
        sin_marcar=tuple(data.sin_marcar),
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


@router.post("/unirse/ver", response_model=VerLinkRead)
@limiter.limit("30/minute")
def post_ver_link(
    request: Request,
    data: VerLinkIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Muestra nombre del grupo, rol del link, si ya estoy y personas libres."""
    return _hacer(lambda: unirse.ver_link(db, usuario, data.token))


@router.post("/unirse", response_model=GrupoDetalleRead)
@limiter.limit("10/minute")
def post_unirse(
    request: Request,
    data: UnirseIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Suma la cuenta actual a un grupo vigente usando un link de carga."""

    def _op():
        return unirse.unirse_por_link(
            db, usuario, data.token, participante_id=data.participante_id,
            nombre=data.nombre, anotar=data.anotar,
        )

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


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
    """Edita nombre, moneda u opciones del grupo controlando versión."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        acciones.accion_editar_grupo(
            db, grupo, yo, data.version, nombre=data.nombre, moneda=data.moneda,
            aprueba_dueno=data.aprueba_dueno, editan=data.editan, resuelven=data.resuelven,
        )
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.patch("/grupos/{grupo_id}/yo", response_model=GrupoDetalleRead)
def editar_yo_en_grupo(
    grupo_id: UUID,
    data: YoUpdateIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia mi nombre, alias de cobro y/o preferencia de avisos en el grupo."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_LO_MIO)
        salir.actualizar_yo(
            db, grupo, yo, nombre=data.nombre, alias_cobro=data.alias_cobro,
            alias_vino="alias_cobro" in data.model_fields_set, avisos_pref=data.avisos,
        )
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.post("/grupos/{grupo_id}/salir", status_code=status.HTTP_204_NO_CONTENT)
def post_salir_grupo(
    grupo_id: UUID,
    data: Optional[SalirGrupoIn] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
) -> None:
    """Saca al usuario actual del grupo (nunca al dueño), dejando o sacando lo anotado."""

    def _op():
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_LO_MIO
        )
        salir.salir_del_grupo(db, grupo, yo, anotado=data.anotado if data else None)

    _correr(db, _op)


@router.post("/grupos/{grupo_id}/pasar", response_model=GrupoDetalleRead)
def post_pasar_grupo(
    grupo_id: UUID,
    data: PasarGrupoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Pasa el grupo a otra persona activa con cuenta; el dueño anterior queda con rol carga."""

    def _op():
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_DUENO
        )
        salir.pasar_grupo(db, grupo, yo, data.persona_id, data.version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


# ---- Links de invitación ----


@router.post(
    "/grupos/{grupo_id}/links",
    response_model=LinkCreadoRead,
    status_code=status.HTTP_201_CREATED,
)
def alta_link(
    grupo_id: UUID,
    data: LinkCreateIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Crea un link para sumarse o mirar (sin idempotencia: el token no se guarda nunca)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        return invitaciones.crear_link(db, grupo, yo, data.rol, data.dias)

    return _correr(db, _op)


@router.get("/grupos/{grupo_id}/links", response_model=list[LinkRead])
def ver_links(
    grupo_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lista los links del grupo sin token ni URL (solo dueño)."""

    def _op():
        grupo, yo = grupo_para_ver(db, usuario.id, grupo_id)
        controlar_permiso(yo, PERMISO_DUENO)
        return invitaciones.listar_links(db, grupo)

    return _hacer(_op)


@router.delete("/grupos/{grupo_id}/links/{link_id}", response_model=LinkRead)
def borrar_link(
    grupo_id: UUID,
    link_id: UUID,
    cerrar_entradas: Optional[bool] = Query(None),
    data: Optional[LinkApagarIn] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Apaga un link y opcionalmente cierra las sesiones de invitado que entraron por él."""
    cerrar = (
        data.cerrar_entradas
        if data is not None
        else (cerrar_entradas if cerrar_entradas is not None else True)
    )

    def _op():
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_DUENO
        )
        return invitaciones.apagar_link(db, grupo, yo, link_id, cerrar_entradas=cerrar)

    return _correr(db, _op)


@router.patch("/grupos/{grupo_id}/mi-anotacion", response_model=GrupoDetalleRead)
def editar_mi_anotacion_grupo(
    grupo_id: UUID,
    data: MiAnotacionGrupoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Cambia si los gastos de este grupo se anotan siempre, preguntando o nunca."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_LO_MIO)
        cambiar_preferencia_grupo(db, grupo, yo, data.anotar, anotado=data.anotado)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.delete("/grupos/{grupo_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_grupo(
    grupo_id: UUID,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
) -> None:
    """Borra un grupo. Lo anotado en las cuentas de cada persona queda."""

    def _op():
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_DUENO
        )
        acciones.accion_borrar_grupo(db, grupo, yo, version)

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
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_DUENO
        )
        acciones.accion_archivar_grupo(db, grupo, yo, data.version)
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
        grupo, yo = grupo_para_cambiar(
            db, usuario.id, grupo_id, archivado_ok=True, permiso=PERMISO_DUENO
        )
        acciones.accion_reabrir_grupo(db, grupo, yo, data.version)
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        acciones.accion_sumar_persona(db, grupo, yo, data.nombre, data.peso)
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
    """Cambia nombre, peso y/o rol de una persona del grupo."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        acciones.accion_editar_persona(
            db, grupo, yo, persona_id, data.version, nombre=data.nombre, peso=data.peso,
            rol=data.rol,
        )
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        acciones.accion_sacar_persona(db, grupo, yo, persona_id, version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.post(
    "/grupos/{grupo_id}/personas/{persona_id}/liberar", response_model=GrupoDetalleRead
)
def post_liberar_persona(
    grupo_id: UUID,
    persona_id: UUID,
    data: VersionIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Libera un nombre ocupado por otra cuenta o sesión de invitado congelando lo anotado."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        salir.liberar_persona(db, grupo, yo, persona_id, data.version)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


@router.get(
    "/grupos/{grupo_id}/personas/{persona_id}/gastos-anteriores",
    response_model=GastosAnterioresRead,
)
def ver_gastos_anteriores(
    grupo_id: UUID,
    persona_id: UUID,
    limite: int = Query(50, ge=1, le=100),
    desde: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Gastos sin eliminar donde esa persona no tiene parte, indicando cuáles admiten sumarla."""

    def _op():
        grupo, yo = grupo_para_ver(db, usuario.id, grupo_id)
        return sumar_a_gastos.listar_gastos_anteriores(
            db, grupo, yo, persona_id, limite=limite, desde=desde
        )

    return _hacer(_op)


@router.post(
    "/grupos/{grupo_id}/personas/{persona_id}/sumar-a-gastos",
    response_model=GrupoDetalleRead,
)
def post_sumar_a_gastos(
    grupo_id: UUID,
    persona_id: UUID,
    data: SumarAGastosIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Suma a una persona activa a los gastos anteriores elegidos (todo o nada)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        sumar_a_gastos.sumar_persona_a_gastos(
            db, grupo, yo, persona_id, [(g.gasto_id, g.version) for g in data.gastos]
        )
        return grupo, yo

    grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo)


# ---- Gastos ----


@router.post("/grupos/{grupo_id}/gastos/calcular", response_model=GastoCalculadoRead)
def calcular_gasto_grupo(
    grupo_id: UUID,
    data: GastoCalcularIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Vista previa de cuánto le toca a cada persona y qué quedó sin marcar, sin guardar nada."""

    def _op():
        grupo, yo = grupo_para_ver(db, usuario.id, grupo_id)
        return consumos.calcular_gasto(
            db, grupo, yo, _datos_gasto(data), gasto_id=data.gasto_id
        )

    return _hacer(_op)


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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_crear_gasto(
            db, grupo, yo, _datos_gasto(data), mi_pago=data.mi_pago, mis_pagos=data.mis_pagos,
            resto_sin_anotar=data.resto_sin_anotar, anotar=data.anotar,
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        mi_pago_vino = "mi_pago" in data.model_fields_set or "mis_pagos" in data.model_fields_set
        anotar_vino = "anotar" in data.model_fields_set and data.anotar is not None
        mi_pago = data.mi_pago if "mi_pago" in data.model_fields_set else SIN_CAMBIO
        mis_pagos = data.mis_pagos if "mis_pagos" in data.model_fields_set else SIN_CAMBIO
        anotar_val = data.anotar if anotar_vino else SIN_CAMBIO
        gasto = acciones.accion_editar_gasto(
            db, grupo, yo, gasto_id, data.version, _datos_gasto(data, en_put=True),
            mi_pago=mi_pago, mis_pagos=mis_pagos, resto_sin_anotar=data.resto_sin_anotar,
            anotar=anotar_val, mi_pago_vino=mi_pago_vino, anotar_vino=anotar_vino,
        )
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.put(
    "/grupos/{grupo_id}/gastos/{gasto_id}/mis-consumos", response_model=GastoDetalleRead
)
def editar_mis_consumos_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: MisConsumosIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Reemplaza lo que yo tenía marcado en un gasto por consumo sin tocar lo de los demás."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        marcas = [(m.item_id, m.cantidad) for m in data.marcas]
        gasto = consumos.marcar_lo_mio(db, grupo, yo, gasto_id, marcas)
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_LO_MIO)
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_eliminar_gasto(db, grupo, yo, gasto_id, version)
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_restaurar_gasto(db, grupo, yo, gasto_id, data.version)
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.post("/grupos/{grupo_id}/gastos/{gasto_id}/objetar", response_model=GastoDetalleRead)
def post_objetar_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ObjetarGastoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Marca un gasto firme como en duda ("esto no fue así")."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_objetar_gasto(db, grupo, yo, gasto_id, data.version, data.motivo)
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.post("/grupos/{grupo_id}/gastos/{gasto_id}/resolver", response_model=GastoDetalleRead)
def post_resolver_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ResolverGastoIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Resuelve un gasto en duda: 'queda' (dueño o quien objetó) o 'eliminar' (solo dueño)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_resolver_gasto(db, grupo, yo, gasto_id, data.version, data.como)
        return grupo, yo, gasto

    grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto)


@router.post("/grupos/{grupo_id}/gastos/{gasto_id}/aprobar", response_model=GastoDetalleRead)
def post_aprobar_gasto(
    grupo_id: UUID,
    gasto_id: UUID,
    data: VersionIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Aprueba un gasto pendiente (solo dueño)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_DUENO)
        gasto = acciones.accion_aprobar_gasto(db, grupo, yo, gasto_id, data.version)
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_cargar_reintegro(
            db, grupo, yo, gasto_id, data.version, data.monto, repartido=data.repartir,
            fecha=data.fecha, participante_id=data.participante_id,
            transaccion_id=data.transaccion_id, donde=data.a_donde(),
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        return grupo, yo, acciones.accion_quitar_reintegro(db, grupo, yo, gasto_id, version)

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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_crear_pase(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, data.fecha,
            cuenta_id=data.cuenta_id, transaccion_id=data.transaccion_id,
            parte_de_transaccion=data.parte_de_transaccion,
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
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_crear_perdon(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, data.fecha,
            familiar=data.familiar,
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
    items = listar_pases(db, grupo, yo, eliminados=eliminados)
    for it in items:
        it["puedo_editar"] = puede_editar_item(grupo, yo, it["cargado_por_id"])
    return items


@router.delete("/grupos/{grupo_id}/pases/{pase_id}", response_model=PaseRead)
def borrar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elimina un pase hecho (se puede restaurar)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_eliminar_pase(db, grupo, yo, pase_id)
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo)


@router.post("/grupos/{grupo_id}/pases/{pase_id}/restaurar", response_model=PaseRead)
def post_restaurar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Restaura un pase eliminado."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_restaurar_pase(db, grupo, yo, pase_id)
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo)


@router.post("/grupos/{grupo_id}/pases/{pase_id}/confirmar", response_model=PaseRead)
def post_confirmar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    data: Optional[MiAnotacionPaseIn] = None,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Confirma un pase avisado o rechazado y opcionalmente anota la cuenta de quien recibe."""
    entrada = data or MiAnotacionPaseIn()

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_confirmar_pase(
            db, grupo, yo, pase_id, cuenta_id=entrada.cuenta_id,
            transaccion_id=entrada.transaccion_id,
            parte_de_transaccion=entrada.parte_de_transaccion,
        )
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo)


@router.post("/grupos/{grupo_id}/pases/{pase_id}/rechazar", response_model=PaseRead)
def post_rechazar_pase(
    grupo_id: UUID,
    pase_id: UUID,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Rechaza un pase (sale de saldos y cuentas, guardando datos para volver a confirmar)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_rechazar_pase(db, grupo, yo, pase_id)
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo)


@router.put("/grupos/{grupo_id}/pases/{pase_id}/mi-anotacion", response_model=PaseRead)
def editar_mi_anotacion_pase(
    grupo_id: UUID,
    pase_id: UUID,
    data: MiAnotacionPaseIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Elige con qué cuenta o movimiento se anota un pase propio (solo lo mío)."""

    def _op():
        grupo, yo = grupo_para_cambiar(db, usuario.id, grupo_id, permiso=PERMISO_LO_MIO)
        pase = acciones.accion_mi_anotacion_pase(
            db, grupo, yo, pase_id, cuenta_id=data.cuenta_id,
            transaccion_id=data.transaccion_id, parte_de_transaccion=data.parte_de_transaccion,
        )
        return grupo, yo, pase

    grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo)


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
