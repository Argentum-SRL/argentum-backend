from urllib.parse import urlencode
from fastapi import APIRouter, Depends, File, UploadFile, Request, Response
from fastapi.responses import RedirectResponse
from app.core.config import settings
from app.services import cambio_email_service, exportacion_datos_service
from app.services.uso_service import registrar_evento
from app.utils.fecha import hoy_argentina
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.limiter import limiter
from app.models.usuario import Usuario, AuthProvider
from app.models.suscripcion import Suscripcion
from app.schemas.usuario import (
    UsuarioResponse,
    MetodosLoginResponse,
    EditarDatosPersonales,
    EditarEmail,
    EditarPassword,
    EditarTelefono,
    EditarCicloFinanciero,
    EditarMoneda,
    EliminarCuentaRequest,
    PermisoMensajesRequest,
    PrioridadesConsejosRequest,
)
from app.services import usuario_service

router = APIRouter(prefix="/usuarios", tags=["usuarios"])


@router.get("/email/confirmar-cambio")
@limiter.limit("10/minute")
def confirmar_cambio_email(
    request: Request,
    u: str = "",
    token: str = "",
    db: Session = Depends(get_db),
):
    """Confirma el cambio de email mediante el link enviado a la casilla nueva."""
    resultado = cambio_email_service.confirmar_cambio_email(db, u, token)
    params = urlencode({"email_cambio": resultado})
    destino = f"{settings.FRONTEND_URL}/app/perfil?{params}"
    return RedirectResponse(url=destino)


@router.get("/me", response_model=UsuarioResponse)
def get_me(
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Devuelve el usuario autenticado completo."""
    tiene_subs = (
        db.query(Suscripcion.id)
        .filter(Suscripcion.usuario_id == current_user.id)
        .first()
        is not None
    )
    setattr(current_user, "tiene_suscripciones", bool(tiene_subs))
    return current_user

@router.get("/me/metodos-login", response_model=MetodosLoginResponse)
def get_metodos_login(
    current_user: Usuario = Depends(get_current_user)
):
    """Devuelve los métodos de inicio de sesión disponibles y configurables."""
    return {
        "email_password": current_user.email_verificado and current_user.password_configurada,
        "telefono": current_user.telefono_verificado,
        "google": current_user.auth_provider == AuthProvider.GOOGLE,
        "puede_agregar_password": not current_user.password_configurada and current_user.email_verificado,
        "puede_agregar_email": not current_user.email_verificado,
        "puede_agregar_telefono": not current_user.telefono_verificado
    }


@router.put("/me/datos-personales", response_model=UsuarioResponse)
def update_datos_personales(
    datos: EditarDatosPersonales,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza nombre y apellido del usuario autenticado."""
    return usuario_service.actualizar_datos_personales(db, current_user, datos)

@router.put("/me/email")
def update_email(
    datos: EditarEmail,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza email del usuario autenticado (requiere contraseña y verificación)."""
    return usuario_service.actualizar_email(db, current_user, datos)

@router.put("/me/password")
def update_password(
    datos: EditarPassword,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza contraseña del usuario autenticado."""
    return usuario_service.actualizar_password(db, current_user, datos)

@router.put("/me/telefono")
def update_telefono(
    datos: EditarTelefono,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza teléfono del usuario autenticado (envía código por WhatsApp)."""
    return usuario_service.actualizar_telefono(db, current_user, datos)

@router.delete("/me/telefono", response_model=UsuarioResponse)
def delete_telefono(
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Desvincula el teléfono de WhatsApp del usuario autenticado."""
    return usuario_service.desvincular_telefono(db, current_user)

@router.put("/me/ciclo-financiero", response_model=UsuarioResponse)
def update_ciclo_financiero(
    datos: EditarCicloFinanciero,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza configuración de ciclo financiero."""
    return usuario_service.actualizar_ciclo_financiero(db, current_user, datos)

@router.put("/me/moneda", response_model=UsuarioResponse)
def update_moneda(
    datos: EditarMoneda,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Actualiza configuración de moneda."""
    return usuario_service.actualizar_moneda(db, current_user, datos)


@router.put("/me/prioridades-consejos", response_model=UsuarioResponse)
def actualizar_prioridades_consejos(
    datos: PrioridadesConsejosRequest,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Actualiza las prioridades de consejos del usuario."""
    current_user.prioridades_consejos = datos.prioridades if datos.prioridades else None
    db.commit()
    db.refresh(current_user)
    return current_user

@router.post("/me/foto")
def upload_foto(
    archivo: UploadFile = File(...),
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Sube o actualiza la foto de perfil."""
    foto_url = usuario_service.actualizar_foto(db, current_user, archivo)
    return {"foto_url": foto_url}

@router.delete("/me/foto")
def delete_foto(
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Elimina la foto de perfil."""
    return usuario_service.eliminar_foto(db, current_user)

@router.post("/me/eliminar")
@limiter.limit("5/minute")
def eliminar_me(
    request: Request,
    body: EliminarCuentaRequest,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Elimina el usuario y todos sus datos en cascada previa verificación de identidad."""
    usuario_service.verificar_identidad_para_eliminar(current_user, body)
    return usuario_service.eliminar_usuario(db, current_user)


@router.post("/me/marcar-modal-financiero-visto")
def marcar_modal_financiero_visto(
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Marca como visto el modal explicativo de bienvenida financiera."""
    current_user.modal_bienvenida_financiera_visto = True
    db.commit()
    return {"ok": True, "modal_bienvenida_financiera_visto": True}


@router.put("/me/permiso-mensajes", response_model=UsuarioResponse)
def actualizar_permiso_mensajes(
    body: PermisoMensajesRequest,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Actualiza el permiso de lectura de mensajes del asistente para el equipo de soporte."""
    return usuario_service.actualizar_permiso_mensajes(db, current_user, body.permitido, commit=True)


@router.get("/me/exportar")
@limiter.limit("3/minute")
def exportar_mis_datos(
    request: Request,
    current_user: Usuario = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Descarga un archivo ZIP con planillas CSV de todos los datos financieros y mensajes del usuario.
    Registra el evento de uso 'descargar_datos'.
    """
    registrar_evento(db, current_user.id, "descargar_datos")
    hoy = hoy_argentina()
    contenido_zip = exportacion_datos_service.exportar_zip(db, current_user.id, hoy)
    return Response(
        content=contenido_zip,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="argentum_mis_datos_{hoy:%Y%m%d}.zip"'},
    )

