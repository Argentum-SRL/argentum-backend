"""Servicio de cambio de email con confirmación por link (fase_j4b_chicos_y_email)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
import secrets
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.claves import claves_hmac_verificacion
from app.core.config import settings
from app.core.security import normalizar_email, verify_password
from app.models.codigo_verificacion import CodigoVerificacion
from app.models.notificacion import NivelNotificacion, TipoNotificacion
from app.models.usuario import AuthProvider, Usuario
from app.schemas.usuario import EditarEmail
from app.services import email_service, notificacion_despacho_service
from app.services.notificacion_service import crear_notificacion
from app.services.textos_avisos_web import texto_cambio_email

TIPO_CAMBIO_EMAIL = "cambio_email"
VIGENCIA_MINUTOS = 60
ESPERA_SEGUNDOS = 60


def _ahora() -> datetime:
    """Devuelve la fecha y hora actual en UTC (reemplazable en tests)."""
    return datetime.now(timezone.utc)


def solicitar_cambio_email(db: Session, usuario: Usuario, datos: EditarEmail) -> dict:
    """Inicia el cambio de email enviando un link de confirmación a la casilla nueva."""
    if usuario.auth_provider == AuthProvider.GOOGLE:
        raise HTTPException(
            status_code=400,
            detail="Entrás con Google: el email se cambia en tu cuenta de Google.",
        )

    email_limpio = normalizar_email(datos.email_nuevo)
    if (
        not email_limpio
        or "@" not in email_limpio
        or "." not in email_limpio.split("@")[-1]
    ):
        raise HTTPException(status_code=400, detail="Revisá el email.")

    if usuario.email and email_limpio == normalizar_email(usuario.email):
        raise HTTPException(
            status_code=400,
            detail="El email ingresado es igual a tu email actual.",
        )

    if usuario.password_configurada and usuario.password_hash:
        if (
            not datos.password_actual
            or not verify_password(datos.password_actual, usuario.password_hash)
        ):
            raise HTTPException(
                status_code=400,
                detail="La contraseña actual no es correcta.",
            )

    identificador = f"{usuario.id}|{email_limpio}"
    if len(identificador) > 255:
        raise HTTPException(status_code=400, detail="Revisá el email.")

    ahora = _ahora()
    prefijo = f"{usuario.id}|"
    limite_espera = ahora - timedelta(seconds=ESPERA_SEGUNDOS)
    reciente = db.execute(
        select(CodigoVerificacion).where(
            CodigoVerificacion.tipo == TIPO_CAMBIO_EMAIL,
            CodigoVerificacion.identificador.startswith(prefijo),
            CodigoVerificacion.creado_en > limite_espera,
        )
    ).scalars().first()
    if reciente is not None:
        raise HTTPException(
            status_code=429,
            detail="Ya se mandó un mail recién. Esperá un minuto y probá de nuevo.",
        )

    # Un solo cambio pendiente por persona: invalidar los anteriores sin consumir
    pendientes = db.execute(
        select(CodigoVerificacion).where(
            CodigoVerificacion.tipo == TIPO_CAMBIO_EMAIL,
            CodigoVerificacion.identificador.startswith(prefijo),
            CodigoVerificacion.consumido.is_(False),
        )
    ).scalars().all()
    for fila in pendientes:
        fila.consumido = True
        fila.consumido_en = ahora

    otra_cuenta = db.execute(
        select(Usuario).where(
            func.lower(Usuario.email) == email_limpio,
            Usuario.id != usuario.id,
        )
    ).scalar_one_or_none()
    if otra_cuenta is not None:
        email_service.enviar_email_intento_uso(
            email_limpio,
            nombre=otra_cuenta.nombre,
        )
    else:
        token = secrets.token_urlsafe(32)
        fila_nueva = CodigoVerificacion(
            tipo=TIPO_CAMBIO_EMAIL,
            identificador=identificador,
            codigo=email_service._hash_codigo(
                TIPO_CAMBIO_EMAIL,
                identificador,
                token,
            ),
            expiracion=ahora + timedelta(minutes=VIGENCIA_MINUTOS),
            creado_en=ahora,
        )
        db.add(fila_nueva)
        params = urlencode({"u": str(usuario.id), "token": token})
        link = f"{settings.BACKEND_URL}/usuarios/email/confirmar-cambio?{params}"
        email_service.enviar_email_confirmar_cambio(
            email_limpio,
            link,
            nombre=usuario.nombre,
        )

    db.commit()
    return {
        "confirmacion": (
            f"Se mandó un mail a {email_limpio}. "
            "Tocá el link para terminar el cambio."
        ),
        "requiere_verificacion_email": False,
    }


def confirmar_cambio_email(db: Session, usuario_id_texto: str, token: str) -> str:
    """Confirma el cambio de email y devuelve ok, vencido, no_disponible o invalido."""
    if not usuario_id_texto or not token or not token.strip():
        return "invalido"
    try:
        uid = UUID(str(usuario_id_texto))
    except (ValueError, TypeError, AttributeError):
        return "invalido"

    ahora = _ahora()
    prefijo = f"{uid}|"
    candidatas = db.execute(
        select(CodigoVerificacion).where(
            CodigoVerificacion.tipo == TIPO_CAMBIO_EMAIL,
            CodigoVerificacion.identificador.startswith(prefijo),
            CodigoVerificacion.consumido.is_(False),
            CodigoVerificacion.expiracion > ahora,
        )
    ).scalars().all()

    claves = claves_hmac_verificacion()
    fila_ok = None
    for fila in candidatas:
        for clave in claves:
            esperado = email_service._hash_codigo(
                TIPO_CAMBIO_EMAIL,
                fila.identificador,
                token,
                clave,
            )
            if hmac.compare_digest(fila.codigo, esperado):
                fila_ok = fila
                break
        if fila_ok is not None:
            break

    if fila_ok is None:
        return "vencido"

    _, email_nuevo = fila_ok.identificador.split("|", 1)
    usuario = db.execute(
        select(Usuario).where(Usuario.id == uid)
    ).scalar_one_or_none()
    if usuario is None:
        return "vencido"

    otra_cuenta = db.execute(
        select(Usuario).where(
            func.lower(Usuario.email) == email_nuevo,
            Usuario.id != usuario.id,
        )
    ).scalar_one_or_none()
    if otra_cuenta is not None:
        fila_ok.consumido = True
        fila_ok.consumido_en = ahora
        db.commit()
        return "no_disponible"

    usuario.email = email_nuevo
    usuario.email_verificado = True
    fila_ok.consumido = True
    fila_ok.consumido_en = ahora
    db.commit()

    notif = None
    try:
        notif = crear_notificacion(
            db=db,
            usuario_id=usuario.id,
            tipo=TipoNotificacion.CAMBIO_EMAIL,
            nivel=NivelNotificacion.CRITICA,
            mensaje=texto_cambio_email(),
            deep_link="/app/perfil",
            canal_web=True,
            canal_whatsapp=True,
            canal_email=False,
            datos_template={"email": email_nuevo},
            grupo_agrupacion_override=(
                f"{TipoNotificacion.CAMBIO_EMAIL.value}_{uuid4()}"
            ),
        )
    except Exception:
        pass

    if notif:
        notificacion_despacho_service.despachar_inmediata(db, notif.id)

    return "ok"
