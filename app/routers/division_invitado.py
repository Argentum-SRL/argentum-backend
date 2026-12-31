# -*- coding: utf-8 -*-
"""
Router de invitados sin cuenta en división de gastos (7.14 D3 parte 3).

Toda ruta pasa por sesion_para_ver o sesion_para_cambiar (excepto /link/ver y /entrar).
Ninguna ruta usa get_current_user, salvo /pasar-a-mi-cuenta que pide ambas sesiones.
Reutiliza _hacer de app/routers/division.py para convertir ErrorDivision a respuesta HTTP.
"""
from __future__ import annotations

from typing import Any, Callable, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.ip_cliente import ip_cliente
from app.core.limiter import limiter
from app.models.usuario import Usuario
from app.routers.division import _hacer
from app.schemas.division_invitado import (
    ConfirmarPaseInvitadoIn,
    EntrarInvitadoIn,
    GastoCalculadoInvitadoRead,
    GastoCalcularInvitadoIn,
    GastoCreateInvitadoIn,
    GastoDetalleInvitadoRead,
    GastosListaInvitadoRead,
    GastoUpdateInvitadoIn,
    GrupoDetalleInvitadoRead,
    HistorialInvitadoRead,
    MisConsumosInvitadoIn,
    NovedadesInvitadoRead,
    ObjetarGastoInvitadoIn,
    PasarAMiCuentaIn,
    PaseCreateInvitadoIn,
    PaseInvitadoRead,
    PerdonCreateInvitadoIn,
    PersonaNuevaInvitadoIn,
    ReintegroInvitadoIn,
    ResolverGastoInvitadoIn,
    VerLinkInvitadoIn,
    VerLinkInvitadoRead,
    VersionInvitadoIn,
    YoUpdateInvitadoIn,
)
from app.services.division import (
    acciones,
    consumos,
    errores,
    invitado_claves,
    invitado_entrar,
    salir,
)
from app.services.division.acceso import (
    PERMISO_CARGAR,
    PERMISO_LO_MIO,
    gasto_del_grupo,
    puede_editar_item,
)
from app.services.division.ajustes import SIN_CAMBIO_AJUSTE, AjusteEntrada
from app.services.division.errores import ErrorDivision
from app.services.division.gastos import DatosGasto
from app.services.division.invitado_acceso import (
    MAX_AGE_COOKIE_INVITADO,
    PATH_COOKIE_INVITADO,
    PERMISO_CON_PARTICIPANTE,
    cookie_secure,
    leer_cookie_grupo,
    nombre_cookie_grupo,
    rol_efectivo,
    sesion_para_cambiar,
    sesion_para_ver,
)
from app.services.division.invitado_claves import purgar_claves_invitado
from app.services.division.lectura import (
    detalle_gasto,
    detalle_grupo,
    listar_gastos,
    listar_historial,
)
from app.services.division.lectura_pases import detalle_pase, listar_pases, novedades_grupo
from app.services.division.reparto_gasto import (
    ConsumoEntrada,
    ConsumoPersonaEntrada,
    ExtraEntrada,
    PagadorEntrada,
    ParteEntrada,
)

router = APIRouter(prefix="/division/invitado", tags=["division-invitado"])


def _correr(db: Session, operar: Callable[[], Any], commit: bool = True) -> Any:
    """Corre una escritura con rollback si falla."""
    try:
        resultado = _hacer(operar)
    except Exception:
        db.rollback()
        raise
    if commit:
        db.commit()
    return resultado


def _setear_cookie_invitado(response: Response, grupo_id: UUID, token: str) -> None:
    response.set_cookie(
        key=nombre_cookie_grupo(grupo_id),
        value=token,
        httponly=True,
        secure=cookie_secure(),
        samesite="lax",
        max_age=MAX_AGE_COOKIE_INVITADO,
        path=PATH_COOKIE_INVITADO,
    )


def _borrar_cookie_invitado(response: Response, grupo_id: UUID) -> None:
    response.delete_cookie(
        key=nombre_cookie_grupo(grupo_id),
        path=PATH_COOKIE_INVITADO,
        secure=cookie_secure(),
        samesite="lax",
        httponly=True,
    )


def _datos_gasto_inv(data: GastoCreateInvitadoIn, *, en_put: bool = False) -> DatosGasto:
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


def _json_grupo(db: Session, grupo, yo, rol_ef: str) -> dict[str, Any]:
    return GrupoDetalleInvitadoRead.model_validate(
        detalle_grupo(db, grupo, yo, rol_efectivo=rol_ef)
    ).model_dump(mode="json")


def _json_gasto(db: Session, grupo, yo, gasto, rol_ef: str) -> dict[str, Any]:
    return GastoDetalleInvitadoRead.model_validate(
        detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_ef)
    ).model_dump(mode="json")


def _pase_resp(db: Session, grupo, pase, yo, rol_ef: str) -> dict[str, Any]:
    item = detalle_pase(db, grupo, pase, yo, rol_efectivo=rol_ef)
    item["puedo_editar"] = puede_editar_item(grupo, yo, item["cargado_por_id"], rol=rol_ef)
    return item


def _json_pase(db: Session, grupo, yo, pase, rol_ef: str) -> dict[str, Any]:
    return PaseInvitadoRead.model_validate(_pase_resp(db, grupo, pase, yo, rol_ef)).model_dump(
        mode="json"
    )


def _alta_invitado(
    db: Session,
    request: Request,
    grupo_id: UUID,
    cuerpo: dict[str, Any],
    operar: Callable[[Any, Any], Any],
    serializar: Callable[[Any, Any, Any, str], dict[str, Any]],
) -> JSONResponse:
    """Alta idempotente por sesión con el grupo ya bloqueado con FOR UPDATE."""
    clave_bruta = request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")

    def _op() -> tuple[int, dict[str, Any]]:
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        clave = invitado_claves.validar_clave_invitado(clave_bruta)
        h = ""
        if clave is not None:
            h = invitado_claves.hash_pedido(request.method, request.url.path, cuerpo)
            previa = invitado_claves.buscar_respuesta_guardada(db, sesion.id, clave, h)
            if previa is not None:
                return previa
        res = operar(grupo, yo)
        db.flush()
        datos = serializar(grupo, yo, res, rol_efectivo(sesion, yo))
        if clave is not None:
            invitado_claves.guardar_respuesta_clave(
                db, sesion.id, clave, h, status.HTTP_201_CREATED, datos
            )
        return status.HTTP_201_CREATED, datos

    codigo, datos = _correr(db, _op)
    return JSONResponse(status_code=codigo, content=datos)


def _prevalidar_invitado_para_pasar(
    grupo_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> None:
    """Verifica sesión de invitado con participante antes de pedir sesión de Argentum."""

    def _check():
        _sesion, _grupo, yo = sesion_para_ver(db, request, grupo_id)
        if yo is None:
            raise ErrorDivision(errores.SOLO_MIRA, 403)

    _hacer(_check)


# ---- Link y entrada ----


@router.post("/link/ver", response_model=VerLinkInvitadoRead)
@limiter.limit("30/minute")
def post_ver_link_invitado(
    request: Request,
    data: VerLinkInvitadoIn,
    db: Session = Depends(get_db),
):
    """Muestra nombre del grupo, rol del link y, si es de cargar, personas libres."""
    return _hacer(lambda: invitado_entrar.ver_link_invitado(db, data.token))


@router.post("/entrar", response_model=GrupoDetalleInvitadoRead)
@limiter.limit("20/hour")
def post_entrar_invitado(
    request: Request,
    response: Response,
    data: EntrarInvitadoIn,
    db: Session = Depends(get_db),
):
    """Verifica Turnstile, valida el link y abre (o reutiliza) la sesión en cookie HttpOnly."""
    ip = ip_cliente(request)

    def _op():
        return invitado_entrar.entrar_invitado(
            db,
            data.token,
            data.turnstile_token,
            ip,
            cookie_de_grupo=lambda gid: leer_cookie_grupo(request, gid),
            participante_id=data.participante_id,
            nombre=data.nombre,
        )

    grupo, sesion, yo, token_nuevo = _correr(db, _op)
    if token_nuevo is not None:
        _setear_cookie_invitado(response, grupo.id, token_nuevo)
    return detalle_grupo(db, grupo, yo, rol_efectivo=rol_efectivo(sesion, yo))


@router.post("/grupos/{grupo_id}/salir", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("60/minute")
def post_salir_invitado(
    grupo_id: UUID,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> None:
    """Cierra la sesión de invitado y borra la cookie; la persona queda libre en el grupo."""

    def _op():
        sesion, _grupo, _yo = sesion_para_cambiar(
            db, request, grupo_id, archivado_ok=True, permiso=PERMISO_LO_MIO
        )
        invitado_entrar.salir_invitado(db, sesion)

    _correr(db, _op)
    _borrar_cookie_invitado(response, grupo_id)


@router.post("/grupos/{grupo_id}/pasar-a-mi-cuenta", response_model=GrupoDetalleInvitadoRead)
@limiter.limit("60/minute")
def post_pasar_a_mi_cuenta(
    grupo_id: UUID,
    request: Request,
    response: Response,
    data: Optional[PasarAMiCuentaIn] = None,
    db: Session = Depends(get_db),
    _inv_ok: None = Depends(_prevalidar_invitado_para_pasar),
    usuario: Usuario = Depends(get_current_user),
):
    """Pasa la persona del invitado a la cuenta de Argentum autenticada y cierra la cookie."""
    anotar = data.anotar if data is not None else None

    def _op():
        _sesion, grupo, yo = sesion_para_cambiar(
            db, request, grupo_id, archivado_ok=False, permiso=PERMISO_CON_PARTICIPANTE
        )
        invitado_entrar.pasar_a_mi_cuenta(db, grupo, yo, usuario, anotar=anotar)
        return grupo, yo

    grupo, yo = _correr(db, _op)
    _borrar_cookie_invitado(response, grupo.id)
    return detalle_grupo(db, grupo, yo)


# ---- Lecturas (240/minute) ----


@router.get("/grupos/{grupo_id}", response_model=GrupoDetalleInvitadoRead)
@limiter.limit("240/minute")
def ver_grupo_invitado(
    grupo_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Detalle del grupo para un invitado, sin datos de cuentas de nadie."""
    sesion, grupo, yo = _hacer(lambda: sesion_para_ver(db, request, grupo_id))
    return detalle_grupo(db, grupo, yo, rol_efectivo=rol_efectivo(sesion, yo))


@router.get("/grupos/{grupo_id}/novedades", response_model=NovedadesInvitadoRead)
@limiter.limit("240/minute")
def ver_novedades_invitado(
    grupo_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Devuelve solo {ultimo_cambio, version} con una consulta indexada de una fila."""
    _sesion, grupo, _yo = _hacer(lambda: sesion_para_ver(db, request, grupo_id))
    return novedades_grupo(db, grupo)


@router.get("/grupos/{grupo_id}/gastos", response_model=GastosListaInvitadoRead)
@limiter.limit("240/minute")
def ver_gastos_invitado(
    grupo_id: UUID,
    request: Request,
    limite: int = Query(50, ge=1, le=100),
    desde: int = Query(0, ge=0),
    eliminados: bool = Query(False),
    db: Session = Depends(get_db),
):
    """Lista los gastos del grupo para un invitado."""
    sesion, grupo, yo = _hacer(lambda: sesion_para_ver(db, request, grupo_id))
    return listar_gastos(
        db, grupo, yo, limite=limite, desde=desde, eliminados=eliminados,
        rol_efectivo=rol_efectivo(sesion, yo),
    )


@router.get("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleInvitadoRead)
@limiter.limit("240/minute")
def ver_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Detalle completo de un gasto del grupo para un invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_ver(db, request, grupo_id)
        gasto = gasto_del_grupo(db, grupo.id, gasto_id)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _hacer(_op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.get("/grupos/{grupo_id}/pases", response_model=list[PaseInvitadoRead])
@limiter.limit("240/minute")
def ver_pases_invitado(
    grupo_id: UUID,
    request: Request,
    eliminados: bool = Query(False),
    db: Session = Depends(get_db),
):
    """Lista los pases hechos del grupo para un invitado."""
    sesion, grupo, yo = _hacer(lambda: sesion_para_ver(db, request, grupo_id))
    rol_ef = rol_efectivo(sesion, yo)
    items = listar_pases(db, grupo, yo, eliminados=eliminados, rol_efectivo=rol_ef)
    for it in items:
        it["puedo_editar"] = puede_editar_item(grupo, yo, it["cargado_por_id"], rol=rol_ef)
    return items


@router.get("/grupos/{grupo_id}/historial", response_model=HistorialInvitadoRead)
@limiter.limit("240/minute")
def ver_historial_invitado(
    grupo_id: UUID,
    request: Request,
    limite: int = Query(50, ge=1, le=100),
    desde: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """Historial paginado del grupo para un invitado."""
    _sesion, grupo, _yo = _hacer(lambda: sesion_para_ver(db, request, grupo_id))
    return listar_historial(db, grupo, limite=limite, desde=desde)


# ---- Escrituras: personas y yo (60/minute) ----


@router.post(
    "/grupos/{grupo_id}/personas",
    response_model=GrupoDetalleInvitadoRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
def alta_persona_invitado(
    grupo_id: UUID,
    data: PersonaNuevaInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Suma una persona al grupo como invitado (alta idempotente)."""
    return _alta_invitado(
        db,
        request,
        grupo_id,
        data.model_dump(mode="json"),
        lambda grupo, yo: acciones.accion_sumar_persona(db, grupo, yo, data.nombre, data.peso),
        lambda grupo, yo, _res, rol_ef: _json_grupo(db, grupo, yo, rol_ef),
    )


@router.patch("/grupos/{grupo_id}/yo", response_model=GrupoDetalleInvitadoRead)
@limiter.limit("60/minute")
def editar_yo_invitado(
    grupo_id: UUID,
    data: YoUpdateInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Cambia mi nombre y/o alias de cobro como invitado con rol de carga."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        salir.actualizar_yo(
            db,
            grupo,
            yo,
            nombre=data.nombre,
            alias_cobro=data.alias_cobro,
            alias_vino="alias_cobro" in data.model_fields_set,
        )
        return sesion, grupo, yo

    sesion, grupo, yo = _correr(db, _op)
    return detalle_grupo(db, grupo, yo, rol_efectivo=rol_efectivo(sesion, yo))


# ---- Escrituras: gastos (60/minute) ----


@router.post("/grupos/{grupo_id}/gastos/calcular", response_model=GastoCalculadoInvitadoRead)
@limiter.limit("60/minute")
def calcular_gasto_invitado(
    grupo_id: UUID,
    data: GastoCalcularInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Vista previa del reparto de un gasto para un invitado, sin guardar nada."""

    def _op():
        _sesion, grupo, yo = sesion_para_ver(db, request, grupo_id)
        return consumos.calcular_gasto(
            db, grupo, yo, _datos_gasto_inv(data), gasto_id=data.gasto_id
        )

    return _hacer(_op)


@router.post(
    "/grupos/{grupo_id}/gastos",
    response_model=GastoDetalleInvitadoRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
def alta_gasto_invitado(
    grupo_id: UUID,
    data: GastoCreateInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Carga un gasto en el grupo como invitado (alta idempotente)."""
    return _alta_invitado(
        db,
        request,
        grupo_id,
        data.model_dump(mode="json"),
        lambda grupo, yo: acciones.accion_crear_gasto(db, grupo, yo, _datos_gasto_inv(data)),
        lambda grupo, yo, gasto, rol_ef: _json_gasto(db, grupo, yo, gasto, rol_ef),
    )


@router.put("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleInvitadoRead)
@limiter.limit("60/minute")
def editar_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: GastoUpdateInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Edita un gasto del grupo como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_editar_gasto(
            db, grupo, yo, gasto_id, data.version, _datos_gasto_inv(data, en_put=True)
        )
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.put(
    "/grupos/{grupo_id}/gastos/{gasto_id}/mis-consumos",
    response_model=GastoDetalleInvitadoRead,
)
@limiter.limit("60/minute")
def editar_mis_consumos_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: MisConsumosInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Reemplaza lo que yo tenía marcado en un gasto por consumo como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        marcas = [(m.item_id, m.cantidad) for m in data.marcas]
        gasto = consumos.marcar_lo_mio(db, grupo, yo, gasto_id, marcas)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.delete("/grupos/{grupo_id}/gastos/{gasto_id}", response_model=GastoDetalleInvitadoRead)
@limiter.limit("60/minute")
def borrar_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    request: Request,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
):
    """Elimina un gasto del grupo como invitado (se puede restaurar)."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_eliminar_gasto(db, grupo, yo, gasto_id, version)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.post(
    "/grupos/{grupo_id}/gastos/{gasto_id}/restaurar", response_model=GastoDetalleInvitadoRead
)
@limiter.limit("60/minute")
def post_restaurar_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: VersionInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Restaura un gasto eliminado como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_restaurar_gasto(db, grupo, yo, gasto_id, data.version)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.post(
    "/grupos/{grupo_id}/gastos/{gasto_id}/objetar", response_model=GastoDetalleInvitadoRead
)
@limiter.limit("60/minute")
def post_objetar_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ObjetarGastoInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Objeta un gasto firme ("esto no fue así") como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_objetar_gasto(db, grupo, yo, gasto_id, data.version, data.motivo)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.post(
    "/grupos/{grupo_id}/gastos/{gasto_id}/resolver", response_model=GastoDetalleInvitadoRead
)
@limiter.limit("60/minute")
def post_resolver_gasto_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ResolverGastoInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Resuelve un gasto en duda como invitado (arrepentimiento o creador con resuelven='partes')."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_resolver_gasto(db, grupo, yo, gasto_id, data.version, data.como)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.post(
    "/grupos/{grupo_id}/gastos/{gasto_id}/reintegro", response_model=GastoDetalleInvitadoRead
)
@limiter.limit("60/minute")
def post_reintegro_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    data: ReintegroInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Carga un reintegro repartido como invitado; sin repartir responde REINTEGRO_SIN_PAGO."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        if not data.repartir:
            raise ErrorDivision(errores.REINTEGRO_SIN_PAGO)
        gasto = acciones.accion_cargar_reintegro(
            db,
            grupo,
            yo,
            gasto_id,
            data.version,
            data.monto,
            repartido=True,
            fecha=data.fecha,
            participante_id=data.participante_id,
        )
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


@router.delete(
    "/grupos/{grupo_id}/gastos/{gasto_id}/reintegro", response_model=GastoDetalleInvitadoRead
)
@limiter.limit("60/minute")
def borrar_reintegro_invitado(
    grupo_id: UUID,
    gasto_id: UUID,
    request: Request,
    version: int = Query(..., ge=1),
    db: Session = Depends(get_db),
):
    """Quita el reintegro repartido de un gasto como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        gasto = acciones.accion_quitar_reintegro(db, grupo, yo, gasto_id, version)
        return sesion, grupo, yo, gasto

    sesion, grupo, yo, gasto = _correr(db, _op)
    return detalle_gasto(db, grupo, yo, gasto, rol_efectivo=rol_efectivo(sesion, yo))


# ---- Escrituras: pases y perdones (60/minute) ----


@router.post(
    "/grupos/{grupo_id}/pases",
    response_model=PaseInvitadoRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
def alta_pase_invitado(
    grupo_id: UUID,
    data: PaseCreateInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Registra un pase de plata como invitado (alta idempotente)."""
    return _alta_invitado(
        db,
        request,
        grupo_id,
        data.model_dump(mode="json"),
        lambda grupo, yo: acciones.accion_crear_pase(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, data.fecha
        ),
        lambda grupo, yo, pase, rol_ef: _json_pase(db, grupo, yo, pase, rol_ef),
    )


@router.post(
    "/grupos/{grupo_id}/perdones",
    response_model=PaseInvitadoRead,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
def alta_perdon_invitado(
    grupo_id: UUID,
    data: PerdonCreateInvitadoIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """Perdona una deuda dentro del grupo como invitado (alta idempotente)."""
    return _alta_invitado(
        db,
        request,
        grupo_id,
        data.model_dump(mode="json"),
        lambda grupo, yo: acciones.accion_crear_perdon(
            db, grupo, yo, data.de_id, data.a_id, data.monto, data.moneda, data.fecha
        ),
        lambda grupo, yo, pase, rol_ef: _json_pase(db, grupo, yo, pase, rol_ef),
    )


@router.delete("/grupos/{grupo_id}/pases/{pase_id}", response_model=PaseInvitadoRead)
@limiter.limit("60/minute")
def borrar_pase_invitado(
    grupo_id: UUID,
    pase_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Elimina un pase o perdón como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_eliminar_pase(db, grupo, yo, pase_id)
        return sesion, grupo, yo, pase

    sesion, grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo, rol_efectivo(sesion, yo))


@router.post("/grupos/{grupo_id}/pases/{pase_id}/restaurar", response_model=PaseInvitadoRead)
@limiter.limit("60/minute")
def post_restaurar_pase_invitado(
    grupo_id: UUID,
    pase_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Restaura un pase o perdón eliminado como invitado."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_restaurar_pase(db, grupo, yo, pase_id)
        return sesion, grupo, yo, pase

    sesion, grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo, rol_efectivo(sesion, yo))


@router.post("/grupos/{grupo_id}/pases/{pase_id}/confirmar", response_model=PaseInvitadoRead)
@limiter.limit("60/minute")
def post_confirmar_pase_invitado(
    grupo_id: UUID,
    pase_id: UUID,
    request: Request,
    _data: Optional[ConfirmarPaseInvitadoIn] = None,
    db: Session = Depends(get_db),
):
    """Confirma un pase avisado o rechazado como invitado receptor."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_confirmar_pase(db, grupo, yo, pase_id)
        return sesion, grupo, yo, pase

    sesion, grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo, rol_efectivo(sesion, yo))


@router.post("/grupos/{grupo_id}/pases/{pase_id}/rechazar", response_model=PaseInvitadoRead)
@limiter.limit("60/minute")
def post_rechazar_pase_invitado(
    grupo_id: UUID,
    pase_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
):
    """Rechaza un pase como invitado receptor."""

    def _op():
        sesion, grupo, yo = sesion_para_cambiar(db, request, grupo_id, permiso=PERMISO_CARGAR)
        pase = acciones.accion_rechazar_pase(db, grupo, yo, pase_id)
        return sesion, grupo, yo, pase

    sesion, grupo, yo, pase = _correr(db, _op)
    return _pase_resp(db, grupo, pase, yo, rol_efectivo(sesion, yo))


__all__ = ["purgar_claves_invitado", "router"]
