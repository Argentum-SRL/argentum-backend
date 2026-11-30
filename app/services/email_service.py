"""
app/services/email_service.py — Envío de emails y códigos de verificación.

Dos caches independientes:
  - _verificacion_cache: códigos para verificar email de usuarios nuevos (15 min, 3 intentos)
  - _recuperacion_cache: códigos para recuperar contraseña (15 min, uso único)
"""

import hashlib
import hmac
import httpx
import logging
import secrets
from dataclasses import dataclass, field

from urllib.parse import urlencode

from app.core.claves import clave_hmac, claves_hmac_verificacion
from app.core.config import settings
from app.services.email_templates import (
    template_verificacion_email,
    template_recupero_contrasena,
    template_reset_password_email,
    template_bienvenida,
    template_cuenta_existente,
    template_confirmar_cambio_email,
    template_intento_uso_email,
)
from app.utils.privacidad import enmascarar_email

logger = logging.getLogger(__name__)

CODIGO_EXPIRACION_SEGUNDOS = 15 * 60  # 15 minutos
MAX_INTENTOS = 3


from datetime import datetime, timezone, timedelta
from uuid import uuid4
from sqlalchemy import select, update
from app.core.database import SessionLocal
from app.models.codigo_verificacion import CodigoVerificacion


@dataclass
class EntradaCodigo:
    codigo: str
    expiracion: float
    intentos_fallidos: int = field(default=0)



def _generar_codigo() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _hash_codigo(tipo: str, identificador: str, codigo: str, clave: bytes | None = None) -> str:
    msg = f"{tipo}:{identificador}:{codigo}".encode("utf-8")
    key = clave or clave_hmac()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _obtener_nombre_usuario(email: str) -> str:
    try:
        from app.core.database import SessionLocal
        from app.models.usuario import Usuario
        from sqlalchemy import select
        with SessionLocal() as db:
            user = db.execute(select(Usuario).where(Usuario.email == email)).scalar_one_or_none()
            if user and user.nombre:
                return user.nombre
    except Exception as e:
        logger.warning("No se pudo obtener el nombre del usuario desde la base de datos: %s", e)
    return "Usuario"


def _enviar_email(destinatario: str, asunto: str, cuerpo: str, cuerpo_html: str = None) -> bool:
    if not settings.RESEND_API_KEY:
        logger.warning("⚠️ RESEND_API_KEY no configurada — email simulado para %s con asunto: '%s'", enmascarar_email(destinatario), asunto)
        logger.debug("EMAIL (modo desarrollo) para=%s asunto=%s", enmascarar_email(destinatario), asunto)
        return True

    payload = {
        "from": "Argentum <no-responder@miargentum.com>",
        "to": [destinatario],
        "subject": asunto,
        "text": cuerpo,
        "reply_to": "srlargentum@gmail.com",
    }
    if cuerpo_html:
        payload["html"] = cuerpo_html

    try:
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=10.0,
        )
        if response.status_code >= 400:
            logger.error(
                "Error en API de Resend al enviar email a %s (status %s): %s",
                enmascarar_email(destinatario),
                response.status_code,
                response.text,
            )
            return False

        logger.info("Email enviado exitosamente a %s vía Resend", enmascarar_email(destinatario))
        return True
    except httpx.TimeoutException:
        logger.error("Timeout enviando email a %s vía Resend", enmascarar_email(destinatario))
        return False
    except Exception as e:
        logger.exception("Error crítico al enviar email a %s vía Resend: %s", enmascarar_email(destinatario), e)
        return False


# ---------------------------------------------------------------------------
# Verificación de email (usuarios nuevos)
# ---------------------------------------------------------------------------

def guardar_codigo_verificacion_email(email: str, codigo: str) -> None:
    identificador = email.strip().lower()
    codigo_hash = _hash_codigo("verificacion_email", identificador, codigo)
    ahora = datetime.now(timezone.utc)
    expiracion = ahora + timedelta(seconds=CODIGO_EXPIRACION_SEGUNDOS)
    with SessionLocal() as db:
        db.execute(
            update(CodigoVerificacion)
            .where(
                CodigoVerificacion.tipo == "verificacion_email",
                CodigoVerificacion.identificador == identificador,
                CodigoVerificacion.consumido == False,
            )
            .values(consumido=True, consumido_en=ahora)
        )
        nuevo = CodigoVerificacion(
            id=uuid4(),
            tipo="verificacion_email",
            identificador=identificador,
            codigo=codigo_hash,
            expiracion=expiracion,
            intentos_fallidos=0,
            max_intentos=MAX_INTENTOS,
            creado_en=ahora,
            consumido=False,
        )
        db.add(nuevo)
        db.commit()


def verificar_codigo_email(email: str, codigo: str) -> tuple[bool, str | None]:
    """
    Verifica el código de email en Postgres. Devuelve (ok, mensaje_error).
    Si ok=True el código se invalida (uso único).
    """
    identificador = email.strip().lower()
    ahora = datetime.now(timezone.utc)
    with SessionLocal() as db:
        entrada = db.execute(
            select(CodigoVerificacion)
            .where(
                CodigoVerificacion.tipo == "verificacion_email",
                CodigoVerificacion.identificador == identificador,
                CodigoVerificacion.consumido == False,
            )
            .order_by(CodigoVerificacion.creado_en.desc())
        ).scalar_one_or_none()

        if not entrada:
            return False, "El código ya expiró. Pedí uno nuevo."

        expiracion = entrada.expiracion.replace(tzinfo=timezone.utc) if entrada.expiracion.tzinfo is None else entrada.expiracion
        if ahora > expiracion:
            entrada.consumido = True
            entrada.consumido_en = ahora
            db.commit()
            return False, "El código ya expiró. Pedí uno nuevo."

        codigo_valido = any(
            hmac.compare_digest(entrada.codigo, _hash_codigo("verificacion_email", identificador, codigo, c))
            for c in claves_hmac_verificacion()
        )
        if not codigo_valido:
            entrada.intentos_fallidos += 1
            restantes = entrada.max_intentos - entrada.intentos_fallidos
            if restantes <= 0:
                entrada.consumido = True
                entrada.consumido_en = ahora
                db.commit()
                return False, "Demasiados intentos fallidos. Pedí un código nuevo."
            db.commit()
            return False, f"Código incorrecto. Te quedan {restantes} intento{'s' if restantes != 1 else ''}."

        # Éxito: marcar consumido y devolver OK
        entrada.consumido = True
        entrada.consumido_en = ahora
        db.commit()
        return True, None


def enviar_email_verificacion(destinatario: str, codigo: str, nombre: str | None = None) -> bool:
    codigo_nuevo = _generar_codigo() if not codigo else codigo
    guardar_codigo_verificacion_email(destinatario, codigo_nuevo)
    asunto = "Verificá tu email para entrar a Argentum"
    params = urlencode({"email": destinatario, "codigo": codigo_nuevo})
    link = f"{settings.BACKEND_URL}/auth/email/verificar-link?{params}"
    cuerpo = (
        f"Tu código de verificación es: {codigo_nuevo}\n\n"
        f"O haz clic en el siguiente enlace para verificar tu cuenta directamente:\n"
        f"{link}\n\n"
        f"Este código expira en 15 minutos.\n"
        f"Si no creaste una cuenta en Argentum, ignorá este mensaje."
    )
    nombre_final = nombre or _obtener_nombre_usuario(destinatario)
    cuerpo_html = template_verificacion_email(nombre=nombre_final, codigo=codigo_nuevo)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def generar_y_enviar_verificacion_email(destinatario: str, nombre: str | None = None) -> str:
    """Genera código, lo guarda y lo envía. Devuelve el código (para logs en dev)."""
    codigo = _generar_codigo()
    guardar_codigo_verificacion_email(destinatario, codigo)
    asunto = "Verificá tu email para entrar a Argentum"
    params = urlencode({"email": destinatario, "codigo": codigo})
    link = f"{settings.BACKEND_URL}/auth/email/verificar-link?{params}"
    cuerpo = (
        f"Tu código de verificación es: {codigo}\n\n"
        f"O haz clic en el siguiente enlace para verificar tu cuenta directamente:\n"
        f"{link}\n\n"
        f"Este código expira en 15 minutos.\n"
        f"Si no creaste una cuenta en Argentum, ignorá este mensaje."
    )
    nombre_final = nombre or _obtener_nombre_usuario(destinatario)
    cuerpo_html = template_verificacion_email(nombre=nombre_final, codigo=codigo)
    enviado = _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)
    if not enviado:
        logger.warning(
            "Email de verificación no enviado a %s. La cuenta se creó igual y el código quedó guardado en memoria.",
            enmascarar_email(destinatario),
        )
    return codigo



# ---------------------------------------------------------------------------
# Recuperación de contraseña
# ---------------------------------------------------------------------------

def generar_codigo_recuperacion() -> str:
    return _generar_codigo()


def guardar_codigo_recuperacion(email: str, codigo: str) -> None:
    identificador = email.strip().lower()
    codigo_hash = _hash_codigo("recuperacion_password", identificador, codigo)
    ahora = datetime.now(timezone.utc)
    expiracion = ahora + timedelta(seconds=CODIGO_EXPIRACION_SEGUNDOS)
    with SessionLocal() as db:
        db.execute(
            update(CodigoVerificacion)
            .where(
                CodigoVerificacion.tipo == "recuperacion_password",
                CodigoVerificacion.identificador == identificador,
                CodigoVerificacion.consumido == False,
            )
            .values(consumido=True, consumido_en=ahora)
        )
        nuevo = CodigoVerificacion(
            id=uuid4(),
            tipo="recuperacion_password",
            identificador=identificador,
            codigo=codigo_hash,
            expiracion=expiracion,
            intentos_fallidos=0,
            max_intentos=MAX_INTENTOS,
            creado_en=ahora,
            consumido=False,
        )
        db.add(nuevo)
        db.commit()


def verificar_codigo_recuperacion(email: str, codigo: str) -> bool:
    """
    Verifica el código de recuperación en Postgres.
    Uso único: si es correcto, se marca como consumido.
    """
    from fastapi import HTTPException

    identificador = email.strip().lower()
    ahora = datetime.now(timezone.utc)
    with SessionLocal() as db:
        entrada = db.execute(
            select(CodigoVerificacion)
            .where(
                CodigoVerificacion.tipo == "recuperacion_password",
                CodigoVerificacion.identificador == identificador,
                CodigoVerificacion.consumido == False,
            )
            .order_by(CodigoVerificacion.creado_en.desc())
        ).scalar_one_or_none()

        if not entrada:
            return False

        expiracion = entrada.expiracion.replace(tzinfo=timezone.utc) if entrada.expiracion.tzinfo is None else entrada.expiracion
        if ahora > expiracion:
            entrada.consumido = True
            entrada.consumido_en = ahora
            db.commit()
            return False

        codigo_valido = any(
            hmac.compare_digest(entrada.codigo, _hash_codigo("recuperacion_password", identificador, codigo, c))
            for c in claves_hmac_verificacion()
        )
        if not codigo_valido:
            entrada.intentos_fallidos += 1
            if entrada.intentos_fallidos >= entrada.max_intentos:
                entrada.consumido = True
                entrada.consumido_en = ahora
                db.commit()
                raise HTTPException(
                    status_code=400,
                    detail="El código venció. Pedí uno nuevo."
                )
            db.commit()
            return False

        # Éxito: marcar consumido y devolver OK
        entrada.consumido = True
        entrada.consumido_en = ahora
        db.commit()
        return True


def enviar_email_recuperacion(destinatario: str, codigo: str) -> bool:
    asunto = "Tu código de recuperación de Argentum"
    cuerpo = (
        f"Tu código de recuperación es: {codigo}\n\n"
        f"Este código expira en 15 minutos.\n"
        f"Si no pediste recuperar tu contraseña, ignorá este mensaje."
    )
    nombre = _obtener_nombre_usuario(destinatario)
    params = urlencode({"email": destinatario, "codigo": codigo})
    link_recupero = f"{settings.FRONTEND_URL}/auth/recuperar-password?{params}"
    cuerpo_html = template_recupero_contrasena(nombre=nombre, link=link_recupero)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_reset_password_email(email: str, nombre: str, reset_url: str) -> bool:
    asunto = "Restablecé tu contraseña en Argentum"
    cuerpo = (
        f"Hola {nombre},\n\n"
        f"Un administrador ha solicitado el restablecimiento de tu contraseña en Argentum.\n\n"
        f"Podés restablecer tu contraseña haciendo clic en el siguiente enlace:\n"
        f"{reset_url}\n\n"
        f"Este enlace expira en 1 hora.\n"
        f"Si vos no solicitaste esto, podés ignorar este correo de forma segura."
    )
    cuerpo_html = template_reset_password_email(nombre=nombre, reset_url=reset_url)
    return _enviar_email(email, asunto, cuerpo, cuerpo_html)


def enviar_email_aviso_google(destinatario: str, codigo: str) -> bool:
    asunto = "Recuperación de acceso a tu cuenta de Argentum"
    nombre = _obtener_nombre_usuario(destinatario)
    login_url = f"{settings.FRONTEND_URL}/login"
    params = urlencode({"email": destinatario, "codigo": codigo})
    link_recupero = f"{settings.FRONTEND_URL}/auth/recuperar-password?{params}"
    cuerpo = (
        f"Hola {nombre},\n\n"
        f"Recibimos una solicitud para restablecer el acceso a tu cuenta en Argentum.\n\n"
        f"Tu cuenta fue registrada originalmente con Google. Si el servicio de Google está funcionando con normalidad en tu dispositivo, podés iniciar sesión directamente desde:\n"
        f"{login_url}\n\n"
        f"Si el inicio de sesión con Google no te funciona o preferís acceder mediante contraseña, podés establecer una contraseña para tu cuenta con el siguiente código de recuperación:\n\n"
        f"Tu código de recuperación es: {codigo}\n\n"
        f"O podés hacer clic directamente en el siguiente enlace para crear tu contraseña:\n"
        f"{link_recupero}\n\n"
        f"Este código y enlace expiran en 15 minutos y son de un solo uso. Una vez establecida tu contraseña, vas a poder entrar tanto con Google como con tu email y contraseña.\n\n"
        f"Si vos no solicitaste esto, podés ignorar este correo de forma segura. Tu cuenta permanece protegida."
    )
    cuerpo_html = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 32px 24px; background-color: #ffffff; border: 1px solid #e2e8f0; border-radius: 16px;">
        <h2 style="color: #0D2045; margin-top: 0; font-size: 22px; font-weight: 700;">Acceso a tu cuenta de Argentum</h2>
        <p style="color: #475569; font-size: 15px; line-height: 1.6;">Hola <strong>{nombre}</strong>,</p>
        <p style="color: #475569; font-size: 15px; line-height: 1.6;">Recibimos una solicitud para restablecer el acceso a tu cuenta.</p>
        
        <!-- BLOQUE 1: GOOGLE -->
        <div style="background-color: #f8fafc; border-left: 4px solid #4285f4; padding: 16px 20px; border-radius: 8px; margin: 20px 0;">
            <p style="color: #1e293b; font-size: 14px; margin: 0 0 12px 0; font-weight: 500;">
                Tu cuenta fue creada con <strong>Google</strong>. Si podés usar Google normalmente, ingresá desde la pantalla principal:
            </p>
            <div style="text-align: left; margin: 8px 0;">
                <a href="{login_url}" style="background-color: #ffffff; color: #1e293b; border: 1px solid #cbd5e1; text-decoration: none; padding: 10px 20px; border-radius: 8px; font-weight: 600; font-size: 14px; display: inline-block;">Iniciar sesión con Google</a>
            </div>
        </div>

        <!-- BLOQUE 2: RECUPERACIÓN / CONTRASEÑA ALTERNATIVA -->
        <div style="background-color: #F5F4F0; border-left: 4px solid #0D2045; padding: 20px; border-radius: 8px; margin: 24px 0;">
            <h3 style="color: #0D2045; margin-top: 0; margin-bottom: 8px; font-size: 16px; font-weight: 700;">¿Tuviste problemas con Google o preferís usar contraseña?</h3>
            <p style="color: #52565F; font-size: 14px; line-height: 1.5; margin: 0 0 16px 0;">
                Podés configurar una contraseña propia para ingresar siempre con tu email, sin depender de Google.
            </p>
            <p style="color: #0A0D12; font-size: 13px; font-weight: 600; margin: 0 0 8px 0; text-transform: uppercase; letter-spacing: 0.5px;">Tu código de recuperación:</p>
            <div style="background-color: #ffffff; border: 1px dashed #0D2045; border-radius: 8px; padding: 12px 24px; display: inline-block; font-family: monospace; font-size: 26px; font-weight: 700; letter-spacing: 6px; color: #0D2045; margin-bottom: 16px;">
                {codigo}
            </div>
            <div style="margin-top: 8px;">
                <a href="{link_recupero}" style="background-color: #0D2045; color: #ffffff; text-decoration: none; padding: 12px 24px; border-radius: 8px; font-weight: 600; font-size: 14px; display: inline-block;">Crear mi contraseña</a>
            </div>
            <p style="color: #8E9198; font-size: 12px; margin: 12px 0 0 0;">
                El código y el enlace expiran en 15 minutos y son de un solo uso.
            </p>
        </div>

        <p style="color: #94a3b8; font-size: 13px; line-height: 1.5; margin-top: 24px; border-top: 1px solid #f1f5f9; padding-top: 16px;">
            Si no realizaste esta solicitud, podés ignorar este correo con total tranquilidad. Tu cuenta continúa segura.
        </p>
    </div>
    """
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_email_cuenta_existente(destinatario: str, nombre: str | None = None, con_google: bool = False) -> bool:
    link_login = f"{settings.FRONTEND_URL}/login"
    link_recupero = f"{settings.FRONTEND_URL}/auth/recuperar-password"
    saludo = f"Hola {nombre}:" if nombre and nombre.strip() else "Hola:"
    linea_entrar = f"Entrá con el botón de Google acá: {link_login}" if con_google else f"Entrá acá: {link_login}"
    linea_clave = f"Si preferís entrar con contraseña, creala acá: {link_recupero}" if con_google else f"Si no te acordás la contraseña, recuperala acá: {link_recupero}"
    asunto = "Ya tenés una cuenta en Argentum"
    cuerpo = f"{saludo}\n\nAlguien quiso crear una cuenta en Argentum con este mail, pero ya tenés una.\n\n{linea_entrar}\n{linea_clave}\n\nSi no fuiste vos, no tenés que hacer nada: tu cuenta sigue igual."
    cuerpo_html = template_cuenta_existente(nombre=nombre, link_login=link_login, link_recupero=link_recupero, con_google=con_google)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_email_bienvenida(destinatario: str, nombre: str, sexo: object = None) -> bool:
    from app.utils.genero import get_asunto_bienvenida
    asunto = get_asunto_bienvenida(sexo)
    dashboard_url = f"{settings.FRONTEND_URL}/app/dashboard"
    cuerpo = (
        f"Hola {nombre},\n\n"
        f"Tu cuenta de Argentum ya está lista para usar.\n\n"
        f"Podés ingresar a tu panel de control desde el siguiente enlace:\n"
        f"{dashboard_url}\n\n"
        f"A partir de ahora podés empezar a registrar tus gastos e ingresos por WhatsApp o desde la aplicación web."
    )
    cuerpo_html = template_bienvenida(nombre=nombre, sexo=sexo)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_email_telefono_vinculado(destinatario: str, telefono: str, nombre: str | None = None) -> bool:
    """Envía un correo avisando que se vinculó un número de WhatsApp a la cuenta."""
    nombre_display = nombre or _obtener_nombre_usuario(destinatario)
    asunto = "Tu cuenta de Argentum fue vinculada a WhatsApp"
    cuerpo = (
        f"Hola {nombre_display},\n\n"
        f"Te informamos que tu cuenta de Argentum fue vinculada exitosamente al número de WhatsApp {telefono}.\n\n"
        f"Si no realizaste esta acción, por favor cambiá tu contraseña inmediatamente y escribinos a srlargentum@gmail.com.\n\n"
        f"Saludos,\nEl equipo de Argentum"
    )
    cuerpo_html = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 32px 24px; background-color: #ffffff; border: 1px solid #e2e8f0; border-radius: 16px;">
        <h2 style="color: #0D2045; margin-top: 0; font-size: 22px; font-weight: 700;">WhatsApp vinculado a tu cuenta</h2>
        <p style="color: #475569; font-size: 15px; line-height: 1.6;">Hola <strong>{nombre_display}</strong>,</p>
        <p style="color: #475569; font-size: 15px; line-height: 1.6;">Te confirmamos que tu cuenta de Argentum fue vinculada exitosamente al número de WhatsApp <strong>{telefono}</strong>.</p>
        <p style="color: #475569; font-size: 15px; line-height: 1.6;">A partir de ahora podés registrar tus gastos e ingresos escribiéndole directamente a nuestro bot de WhatsApp.</p>
        <div style="background-color: #f8fafc; border-left: 4px solid #0D2045; padding: 16px 20px; border-radius: 8px; margin: 20px 0; font-size: 14px; color: #475569;">
            <strong>¿No fuiste vos?</strong> Si no realizaste esta vinculación, protegé tu cuenta cambiando tu contraseña y contactanos a <a href="mailto:srlargentum@gmail.com" style="color: #2563eb;">srlargentum@gmail.com</a>.
        </div>
        <p style="font-size: 12px; color: #94a3b8; margin-top: 24px;">Argentum — Gestión de finanzas personales</p>
    </div>
    """
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_email_confirmar_cambio(
    destinatario: str,
    link: str,
    nombre: str | None = None,
) -> bool:
    """Envía el link de confirmación al email nuevo solicitado desde Perfil."""
    saludo = f"Hola {nombre}:" if nombre and nombre.strip() else "Hola:"
    asunto = "Confirmá tu nuevo email en Argentum"
    cuerpo = (
        f"{saludo}\n\n"
        "Pediste usar este mail en tu cuenta de Argentum. "
        "Para terminar el cambio, tocá este link:\n"
        f"{link}\n\n"
        "El link vence en 60 minutos. Hasta que lo toques, "
        "seguís entrando con tu mail de siempre.\n\n"
        "Si no fuiste vos, no tenés que hacer nada."
    )
    cuerpo_html = template_confirmar_cambio_email(nombre=nombre, link=link)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)


def enviar_email_intento_uso(
    destinatario: str,
    nombre: str | None = None,
) -> bool:
    """Avisa al titular de una cuenta que alguien intentó usar su email en otra."""
    saludo = f"Hola {nombre}:" if nombre and nombre.strip() else "Hola:"
    asunto = "Alguien quiso usar tu mail en Argentum"
    cuerpo = (
        f"{saludo}\n\n"
        "Alguien quiso poner este mail en otra cuenta de Argentum. "
        "No cambiamos nada: tu cuenta sigue igual.\n\n"
        "Si no fuiste vos, no tenés que hacer nada."
    )
    cuerpo_html = template_intento_uso_email(nombre=nombre)
    return _enviar_email(destinatario, asunto, cuerpo, cuerpo_html)

