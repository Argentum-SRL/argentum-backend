import logging
import os
import time
from uuid import UUID, uuid4
from fastapi import HTTPException, UploadFile
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.models.usuario import Usuario, AuthProvider, CicloTipo, Moneda
from app.models.billetera import Billetera
from app.models.transaccion import Transaccion
from app.models.cuota import Cuota
from app.models.meta import Meta
from app.models.presupuesto import Presupuesto
from app.models.suscripcion import Suscripcion
from app.models.notificacion import Notificacion
from app.models.conversacion_wpp import ConversacionWpp
from app.models.refresh_token import RefreshToken
from app.models.grupo_cuotas import GrupoCuotas
from app.models.transferencia_interna import TransferenciaInterna
from app.models.categoria_excluida import CategoriaExcluida
from app.models.configuracion_notificacion import ConfiguracionNotificacion
from app.models.historial_suscripcion import HistorialSuscripcion
from app.models.movimiento_meta import MovimientoMeta
from app.models.periodo_presupuesto import PeriodoPresupuesto
from app.models.presupuesto_categoria import PresupuestoCategoria
from app.models.tarjeta_credito import TarjetaCredito
from app.models.importacion import ImportacionResumen, CorreccionImportacion
from app.core.security import get_password_hash, verify_password, normalizar_email
from app.services.cambio_email_service import solicitar_cambio_email
from app.services.storage_service import storage_service
from app.services.auth_service import verify_google_token
from app.schemas.usuario import (
    EditarDatosPersonales,
    EditarEmail,
    EditarPassword,
    EditarTelefono,
    EditarCicloFinanciero,
    EditarMoneda,
    EliminarCuentaRequest,
)

FOTOS_DIR = "media/fotos"
logger = logging.getLogger(__name__)

_TRADUCCION_PASSWORD_ERROR = {
    "La contraseña debe tener al menos 8 caracteres.": (
        "La contraseña tiene que tener al menos 8 caracteres."
    ),
    "La contraseña debe incluir al menos una letra mayúscula.": (
        "La contraseña tiene que tener una letra mayúscula."
    ),
    "La contraseña debe incluir al menos una letra minúscula.": (
        "La contraseña tiene que tener una letra minúscula."
    ),
    "La contraseña debe incluir al menos un número.": (
        "La contraseña tiene que tener un número."
    ),
}

def obtener_usuario_me(db: Session, usuario_id: UUID) -> Usuario:
    usuario = db.execute(select(Usuario).where(Usuario.id == usuario_id)).scalar_one_or_none()
    if not usuario:
        raise HTTPException(status_code=404, detail="No se encontró la cuenta.")
    return usuario

def actualizar_datos_personales(
    db: Session, usuario: Usuario, datos: EditarDatosPersonales
) -> Usuario:
    if not datos.nombre.strip() or not datos.apellido.strip():
        raise HTTPException(status_code=400, detail="Completá el nombre y el apellido.")
    
    if datos.fecha_nacimiento:
        from app.utils.fecha import hoy_argentina
        hoy = hoy_argentina()
        if datos.fecha_nacimiento > hoy:
            raise HTTPException(status_code=400, detail="La fecha de nacimiento no puede ser futura.")
        
        # Decisión de diseño: fecha_nacimiento es obligatoria en el flujo de onboarding (datos personales),
        # por lo que se valida siempre allí. En la actualización del perfil, es opcional en el esquema para permitir
        # actualizaciones parciales, pero si se provee una fecha, se aplica la validación de manera estricta.
        # Esto garantiza el cumplimiento legal sin romper la flexibilidad de la API.
        edad = hoy.year - datos.fecha_nacimiento.year - ((hoy.month, hoy.day) < (datos.fecha_nacimiento.month, datos.fecha_nacimiento.day))
        if edad < 18:
            raise HTTPException(
                status_code=400,
                detail="Tenés que ser mayor de 18 años para crear una cuenta.",
            )
    
    usuario.nombre = datos.nombre.strip()
    usuario.apellido = datos.apellido.strip()
    usuario.fecha_nacimiento = datos.fecha_nacimiento
    usuario.sexo = datos.sexo
    db.commit()
    db.refresh(usuario)
    return usuario

def actualizar_email(
    db: Session, usuario: Usuario, datos: EditarEmail
) -> dict:
    return solicitar_cambio_email(db, usuario, datos)

def actualizar_password(
    db: Session, usuario: Usuario, datos: EditarPassword
) -> dict:
    if usuario.password_configurada and usuario.password_hash:
        if not datos.password_actual:
            raise HTTPException(status_code=400, detail="La contraseña actual es obligatoria.")
        if not verify_password(datos.password_actual, usuario.password_hash):
            raise HTTPException(status_code=400, detail="La contraseña actual no es correcta.")
        if datos.password_actual == datos.password_nueva:
            raise HTTPException(status_code=400, detail="La nueva contraseña no puede ser igual a la actual.")
    
    if datos.password_nueva != datos.password_nueva_confirmacion:
        raise HTTPException(status_code=400, detail="Las contraseñas no coinciden.")
    
    from app.core.security import validar_reglas_password
    try:
        validar_reglas_password(datos.password_nueva)
    except ValueError as e:
        msg = _TRADUCCION_PASSWORD_ERROR.get(str(e), str(e))
        raise HTTPException(status_code=400, detail=msg)
    
    usuario.password_hash = get_password_hash(datos.password_nueva)
    usuario.password_configurada = True
    db.commit()


    notif = None
    try:
        from app.services.notificacion_service import crear_notificacion
        from app.models.notificacion import TipoNotificacion, NivelNotificacion, MENSAJE_CAMBIO_CONTRASENA
        notif = crear_notificacion(
            db=db,
            usuario_id=usuario.id,
            tipo=TipoNotificacion.CAMBIO_CONTRASENA,
            nivel=NivelNotificacion.CRITICA,
            mensaje=MENSAJE_CAMBIO_CONTRASENA,
            canal_web=True,
            canal_whatsapp=True,
            canal_email=False,
            deep_link="/app/perfil",
            grupo_agrupacion_override=f"{TipoNotificacion.CAMBIO_CONTRASENA.value}_{uuid4()}",
        )
    except Exception:
        pass

    if notif:
        from app.services.notificacion_despacho_service import despachar_inmediata
        despachar_inmediata(db, notif.id)
    
    try:
        from app.services.notificacion_email_service import (
            enviar_email_notificacion,
            generar_email_cambio_contrasena,
        )
        if usuario.email:
            asunto, html, texto = generar_email_cambio_contrasena(
                usuario_nombre=usuario.nombre or "Usuario",
                dispositivo="Web browser"
            )
            enviar_email_notificacion(usuario.email, asunto, html, texto)
    except Exception as e:
        logger.error("Error al enviar email de cambio de contraseña: %s", e)
    
    return {"confirmacion": "Contraseña actualizada exitosamente"}

def actualizar_telefono(
    db: Session, usuario: Usuario, datos: EditarTelefono
) -> dict:
    raise HTTPException(
        status_code=400,
        detail=(
            "El teléfono se vincula desde WhatsApp, "
            "con el botón Vincular de tu perfil."
        ),
    )


def desvincular_telefono(db: Session, usuario: Usuario) -> Usuario:
    """
    Desvincula el número de WhatsApp del usuario autenticado en una sola transacción
    y emite el evento de actualización en tiempo real.
    """
    from app.services.evento_service import emitir_evento_actualizacion
    usuario.telefono = None
    usuario.telefono_normalizado = None
    usuario.telefono_verificado = False
    emitir_evento_actualizacion(db, usuario.id, "usuario")
    db.commit()
    db.refresh(usuario)
    return usuario


def actualizar_ciclo_financiero(
    db: Session, usuario: Usuario, datos: EditarCicloFinanciero, commit: bool = True
) -> Usuario:
    if datos.ciclo_tipo == CicloTipo.DIA_FIJO:
        try:
            dia = int(datos.ciclo_valor)
            if not (1 <= dia <= 31):
                raise ValueError()
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="El día tiene que ser del 1 al 31.",
            )
    elif datos.ciclo_tipo == CicloTipo.REGLA:
        from app.models.usuario import CicloRegla
        reglas_validas = {e.value for e in CicloRegla}
        if datos.ciclo_valor not in reglas_validas:
            raise HTTPException(status_code=400, detail="Elegí cómo empieza tu mes.")
    
    modo_antes: str | None = None
    arrancaba_antes: tuple | None = None
    dia_antes: str | None = None
    cambia_a_siempre = datos.mes == "siempre"
    if cambia_a_siempre:
        from app.services.cobros_persona_datos_service import (
            arranque_elegido,
            bloquear_usuario,
            cargar_filas_usuario,
        )
        from app.services.mes_persona_service import dia_guardado

        bloquear_usuario(db, usuario)
        db.refresh(usuario, attribute_names=["mes_modo"])
        dia_antes = dia_guardado(usuario)
        modo_antes = usuario.mes_modo
        arrancaba_antes = arranque_elegido(cargar_filas_usuario(db, usuario.id))

    usuario.ciclo_tipo = datos.ciclo_tipo
    usuario.ciclo_valor = datos.ciclo_valor
    if datos.ciclo_tipo == CicloTipo.REGLA:
        val = datos.ciclo_valor.lower()
        if val in ("ultimo_dia_habil", "primer_dia_habil") or val.startswith("dia_habil_"):
            usuario.ciclo_ajuste_direccion = None
        else:
            from app.models.usuario import CicloAjusteDireccion
            usuario.ciclo_ajuste_direccion = datos.ciclo_ajuste_direccion or CicloAjusteDireccion.ANTERIOR
    else:
        usuario.ciclo_ajuste_direccion = datos.ciclo_ajuste_direccion

    if cambia_a_siempre:
        from app.models.cobro_persona import CobroPersona
        from app.services import mes_persona_service

        usuario.mes_modo = "fijo"
        db.execute(
            update(CobroPersona)
            .where(
                CobroPersona.usuario_id == usuario.id,
                CobroPersona.arranca_mes == True,
            )
            .values(arranca_mes=False)
            .execution_options(synchronize_session="fetch")
        )
        db.flush()
        mes_persona_service.cambio_de_modo(
            db, usuario, modo_antes, arrancaba_antes, commit=False, dia_antes=dia_antes
        )
    else:
        # Revisar comienzos de mes si sigue al cobro antes de reajustar presupuestos
        from app.services.dashboard_service import sigue_al_cobro
        if sigue_al_cobro(usuario):
            from app.services import mes_persona_service
            mes_persona_service.revisar(db, usuario, commit=False)

    # Reajustar períodos de presupuestos mensuales activos al nuevo ciclo financiero
    from app.services import presupuesto_service
    presupuesto_service.reajustar_periodos_por_cambio_de_ciclo(db, usuario, commit=False)

    if commit:
        db.commit()
        db.refresh(usuario)
    else:
        db.flush()
    return usuario

def actualizar_moneda(
    db: Session, usuario: Usuario, datos: EditarMoneda
) -> Usuario:
    usuario.moneda_principal = datos.moneda_principal
    usuario.moneda_secundaria_activa = datos.moneda_secundaria_activa
    if datos.tipo_dolar:
        tipo = datos.tipo_dolar.lower().strip()
        if tipo == "bolsa":
            tipo = "mep"
        valid_dolares = {"oficial", "blue", "tarjeta", "mep"}
        if tipo not in valid_dolares:
            raise HTTPException(status_code=400, detail="Elegí qué dólar usar.")
        usuario.tipo_dolar = tipo
    
    db.commit()
    db.refresh(usuario)
    return usuario

def actualizar_foto(
    db: Session, usuario: Usuario, archivo: UploadFile
) -> str:
    if usuario.auth_provider == AuthProvider.GOOGLE:
        raise HTTPException(
            status_code=400,
            detail="Tu cuenta utiliza Google OAuth. La foto de perfil se sincroniza desde tu cuenta de Google."
        )

    extension = archivo.filename.split(".")[-1].lower()
    if extension not in ["jpg", "jpeg", "png", "webp"]:
        raise HTTPException(
            status_code=400,
            detail="La foto tiene que ser jpg, png o webp.",
        )
    
    archivo.file.seek(0, os.SEEK_END)
    size = archivo.file.tell()
    archivo.file.seek(0)
    if size > 5 * 1024 * 1024:
        raise HTTPException(
            status_code=400,
            detail=(
                "La foto es muy pesada (máximo 5 MB). "
                "Elegí una más liviana."
            ),
        )
    
    content_type_map = {
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp"
    }
    content_type = content_type_map.get(extension, "image/jpeg")

    file_bytes = archivo.file.read()
    filename = f"{usuario.id}.{extension}"
    nueva_url = None

    # 1. Intentar subir a Supabase Storage (persistente en la nube / CDN)
    if storage_service.esta_disponible():
        try:
            url_supabase = storage_service.subir_archivo(file_bytes, filename, content_type=content_type)
            nueva_url = f"{url_supabase}?v={int(time.time())}"
        except Exception as e:
            logger.warning(f"Error al subir a Supabase Storage, aplicando fallback local: {e}")

    # 2. Fallback a almacenamiento local en disco
    if not nueva_url:
        if not os.path.exists(FOTOS_DIR):
            os.makedirs(FOTOS_DIR, exist_ok=True)
        filepath = os.path.join(FOTOS_DIR, filename)
        with open(filepath, "wb") as buffer:
            buffer.write(file_bytes)
        nueva_url = f"/{FOTOS_DIR}/{filename}?v={int(time.time())}"

    # 3. Limpiar foto anterior
    if usuario.foto_url:
        if "supabase.co" in usuario.foto_url:
            old_name = usuario.foto_url.split("/")[-1].split("?")[0]
            if old_name != filename:
                storage_service.eliminar_archivo(old_name)
        elif not usuario.foto_url.startswith("http"):
            clean_url = usuario.foto_url.split("?")[0]
            old_path = os.path.join(os.getcwd(), clean_url.lstrip("/"))
            if os.path.exists(old_path):
                try:
                    os.remove(old_path)
                except Exception:
                    logger.warning("Error al eliminar archivo de foto anterior", exc_info=True)

    usuario.foto_url = nueva_url
    db.commit()
    db.refresh(usuario)
    
    return usuario.foto_url

def eliminar_foto(db: Session, usuario: Usuario) -> dict:
    if usuario.auth_provider == AuthProvider.GOOGLE:
        raise HTTPException(
            status_code=400,
            detail="Tu cuenta utiliza Google OAuth. La foto de perfil se sincroniza desde tu cuenta de Google."
        )

    if usuario.foto_url:
        if "supabase.co" in usuario.foto_url:
            storage_service.eliminar_archivo(usuario.foto_url)
        elif not usuario.foto_url.startswith("http"):
            clean_url = usuario.foto_url.split("?")[0]
            path = os.path.join(os.getcwd(), clean_url.lstrip("/"))
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    logger.warning("Error al eliminar archivo de foto", exc_info=True)
    
    usuario.foto_url = None
    db.commit()
    return {"confirmacion": "Foto eliminada correctamente"}

def verificar_identidad_para_eliminar(usuario: Usuario, body: EliminarCuentaRequest) -> None:
    """
    Verifica la identidad del usuario antes de proceder con el borrado definitivo de su cuenta.
    Si el usuario tiene contraseña configurada, valida la contraseña.
    Si no tiene contraseña (cuenta Google pura), valida el token de Google y la coincidencia de email.
    No realiza modificaciones ni consultas en la base de datos.
    """
    tiene_password = bool(usuario.password_configurada and usuario.password_hash)
    if tiene_password:
        if not body.password:
            raise HTTPException(
                status_code=400,
                detail="Ingresá tu contraseña para eliminar la cuenta."
            )
        if not verify_password(body.password, usuario.password_hash):
            raise HTTPException(
                status_code=400,
                detail="La contraseña no es correcta."
            )
    else:
        if not body.google_token:
            raise HTTPException(
                status_code=400,
                detail="Elegí tu cuenta de Google para eliminar la cuenta."
            )
        try:
            google_data = verify_google_token(body.google_token)
        except Exception:
            raise HTTPException(
                status_code=400,
                detail="La cuenta de Google no coincide con la tuya."
            )

        if not google_data:
            raise HTTPException(
                status_code=400,
                detail="La cuenta de Google no coincide con la tuya."
            )

        email = google_data.get("email")
        email_verified = google_data.get("email_verified", False)

        if not email or not email_verified or normalizar_email(email) != normalizar_email(usuario.email):
            raise HTTPException(
                status_code=400,
                detail="La cuenta de Google no coincide con la tuya."
            )


def eliminar_usuario(db: Session, usuario: Usuario, commit: bool = True) -> dict:
    usuario_id = usuario.id
    
    if usuario.foto_url:
        if "supabase.co" in usuario.foto_url:
            storage_service.eliminar_archivo(usuario.foto_url)
        elif not usuario.foto_url.startswith("http"):
            clean_url = usuario.foto_url.split("?")[0]
            path = os.path.join(os.getcwd(), clean_url.lstrip("/"))
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    logger.warning("Error al eliminar archivo de foto del usuario", exc_info=True)

    try:
        # Bloquear primero los grupos de división donde participa o es dueño para que quien esté
        # cargando un gasto espere o termine antes de borrar filas de este usuario.
        from app.services.division import desvincular_usuario
        desvincular_usuario(db, usuario_id, solo_bloquear=True)

        # Reasignar admin_id de importaciones de otros usuarios donde este usuario sea admin para evitar violación de FK
        db.execute(
            update(ImportacionResumen)
            .where(ImportacionResumen.admin_id == usuario_id)
            .where(ImportacionResumen.usuario_id != usuario_id)
            .values(admin_id=ImportacionResumen.usuario_id)
        )

        # 0. Romper referencias circulares y FKs opcionales en transacciones para permitir el borrado limpio
        db.execute(
            update(Transaccion)
            .where(Transaccion.usuario_id == usuario_id)
            .values(
                grupo_cuotas_id=None,
                suscripcion_id=None,
                movimiento_meta_id=None,
                pago_origen_id=None,
                reintegro_de_id=None,
                tipo_espejo=None,
                reintegro_pago_id=None,
                reintegro_resumen=None,
                reintegro_vencimiento=None,
                movimiento_deuda_id=None,
                rol_deuda=None,
                anotacion_division_id=None,
            )
        )
        db.flush()

        # 1. Eliminar hijos sin usuario_id directo (dependencias de segundo nivel)
        user_tx_ids = select(Transaccion.id).where(Transaccion.usuario_id == usuario_id)
        user_tarjeta_ids = select(TarjetaCredito.id).where(TarjetaCredito.usuario_id == usuario_id)
        user_billetera_ids = select(Billetera.id).where(Billetera.usuario_id == usuario_id)

        # Saldos arrastrados y sus pagos (vía TarjetaCredito y Transaccion)
        from app.models.saldo_arrastrado import PagoSaldoArrastrado, SaldoArrastradoTarjeta
        user_saldo_arr_ids = select(SaldoArrastradoTarjeta.id).where(
            (SaldoArrastradoTarjeta.tarjeta_id.in_(user_tarjeta_ids))
            | (SaldoArrastradoTarjeta.transaccion_origen_id.in_(user_tx_ids))
        )
        db.execute(
            delete(PagoSaldoArrastrado).where(
                (PagoSaldoArrastrado.saldo_arrastrado_id.in_(user_saldo_arr_ids))
                | (PagoSaldoArrastrado.transaccion_pago_id.in_(user_tx_ids))
            )
        )
        db.execute(
            delete(SaldoArrastradoTarjeta).where(
                (SaldoArrastradoTarjeta.tarjeta_id.in_(user_tarjeta_ids))
                | (SaldoArrastradoTarjeta.transaccion_origen_id.in_(user_tx_ids))
            )
        )

        # Fechas de resumen de tarjeta (vía TarjetaCredito)
        from app.models.fecha_resumen_tarjeta import FechaResumenTarjeta
        db.execute(
            delete(FechaResumenTarjeta).where(
                FechaResumenTarjeta.tarjeta_id.in_(user_tarjeta_ids)
            )
        )

        # Cuotas (vía GrupoCuotas)
        db.execute(delete(Cuota).where(
            Cuota.grupo_id.in_(select(GrupoCuotas.id).where(GrupoCuotas.usuario_id == usuario_id))
        ))

        # Movimientos de Meta (vía Meta)
        db.execute(delete(MovimientoMeta).where(
            MovimientoMeta.meta_id.in_(select(Meta.id).where(Meta.usuario_id == usuario_id))
        ))

        # Vínculos de metas con cuentas (antes de borrar Meta y Billetera)
        from app.models.meta_cuenta import MetaCuenta
        user_meta_ids = select(Meta.id).where(Meta.usuario_id == usuario_id)
        db.execute(
            delete(MetaCuenta).where(
                (MetaCuenta.meta_id.in_(user_meta_ids))
                | (MetaCuenta.billetera_id.in_(user_billetera_ids))
            )
        )

        # Periodos de Presupuesto (vía Presupuesto)
        db.execute(delete(PeriodoPresupuesto).where(
            PeriodoPresupuesto.presupuesto_id.in_(select(Presupuesto.id).where(Presupuesto.usuario_id == usuario_id))
        ))

        # Categorías de Presupuesto (vía Presupuesto)
        db.execute(delete(PresupuestoCategoria).where(
            PresupuestoCategoria.presupuesto_id.in_(select(Presupuesto.id).where(Presupuesto.usuario_id == usuario_id))
        ))

        # Historial de Suscripciones (vía Suscripcion)
        db.execute(delete(HistorialSuscripcion).where(
            HistorialSuscripcion.suscripcion_id.in_(select(Suscripcion.id).where(Suscripcion.usuario_id == usuario_id))
        ))

        # Correcciones de Importación (vía ImportacionResumen)
        db.execute(delete(CorreccionImportacion).where(
            CorreccionImportacion.importacion_id.in_(select(ImportacionResumen.id).where(ImportacionResumen.usuario_id == usuario_id))
        ))

        # Ajustes de saldo (vía Billetera)
        from app.models.ajuste_saldo import AjusteSaldo
        db.execute(delete(AjusteSaldo).where(
            AjusteSaldo.billetera_id.in_(user_billetera_ids)
        ))

        # Rendimientos de billetera (vía Billetera)
        from app.models.rendimiento_billetera import RendimientoBilletera
        db.execute(delete(RendimientoBilletera).where(
            RendimientoBilletera.billetera_id.in_(user_billetera_ids)
        ))

        # Códigos de verificación asociados al email o teléfono del usuario
        from app.models.codigo_verificacion import CodigoVerificacion
        identificadores_usuario = {
            ident
            for ident in (
                usuario.email,
                normalizar_email(usuario.email) if usuario.email else None,
                usuario.telefono,
                usuario.telefono_normalizado,
            )
            if ident
        }
        if identificadores_usuario:
            db.execute(
                delete(CodigoVerificacion).where(
                    CodigoVerificacion.identificador.in_(identificadores_usuario)
                )
            )

        # 2. Desvincular filas de auditoría / métricas conservando registros anonimizados
        from app.models.uso_ia import UsoIA
        db.execute(
            update(UsoIA)
            .where(UsoIA.usuario_id == usuario_id)
            .values(usuario_id=None)
        )

        from app.models.mensaje_saliente_wpp import MensajeSalienteWpp
        db.execute(
            update(MensajeSalienteWpp)
            .where(MensajeSalienteWpp.usuario_id == usuario_id)
            .values(usuario_id=None, telefono_hash=None)
        )

        from app.models.evento_uso import EventoUso
        db.execute(
            update(EventoUso)
            .where(EventoUso.usuario_id == usuario_id)
            .values(usuario_id=None)
        )

        from app.models.accion_admin import AccionAdmin
        db.execute(
            update(AccionAdmin)
            .where(AccionAdmin.usuario_id == usuario_id)
            .values(usuario_id=None)
        )
        db.execute(
            update(AccionAdmin)
            .where(AccionAdmin.admin_id == usuario_id)
            .values(admin_id=None)
        )

        # 2b. División de gastos (7.14): los grupos de otros quedan con su nombre; los propios
        # pasan a otra persona con cuenta o se borran.
        from app.services.division import desvincular_usuario
        desvincular_usuario(db, usuario_id)

        # 3. Modelos con usuario_id directo (respetando orden de FKs: hijos antes que padres)
        from app.models.memoria_comercio import MemoriaComercio
        from app.models.factura import Factura
        from app.models.decision_patron import DecisionPatron
        from app.models.consejo import ConsejoEmitido, ConsejoSilenciado
        from app.models.informe_personalizado import InformePersonalizado
        from app.models.clave_idempotencia import ClaveIdempotencia
        from app.models.evento_actualizacion import EventoActualizacion
        from app.models.contenedor import Contenedor
        from app.models.deuda import Deuda, MovimientoDeuda
        from app.models.cobro_persona import CobroPersona
        from app.models.patron_persona import PatronPersona
        from app.models.inicio_mes import InicioMes
        from app.models.respuesta_cobro import RespuestaCobro

        db.execute(
            update(CobroPersona)
            .where(CobroPersona.usuario_id == usuario_id)
            .values(junto_con_id=None)
        )
        db.flush()

        modelos_usuario = [
            ConversacionWpp,
            Notificacion,
            RefreshToken,
            ClaveIdempotencia,
            EventoActualizacion,
            InformePersonalizado,
            ConsejoEmitido,
            ConsejoSilenciado,
            DecisionPatron,
            MemoriaComercio,
            Factura,
            Suscripcion,
            Presupuesto,
            Meta,
            MovimientoDeuda,
            Deuda,
            GrupoCuotas,
            TransferenciaInterna,
            CategoriaExcluida,
            ConfiguracionNotificacion,
            CobroPersona,
            PatronPersona,
            InicioMes,
            RespuestaCobro,
            Transaccion,
            ImportacionResumen,
            TarjetaCredito,
            Billetera,
            Contenedor,
        ]

        for modelo in modelos_usuario:
            db.execute(delete(modelo).where(modelo.usuario_id == usuario_id))

        # 4. Finalmente el usuario
        db.delete(usuario)
        if commit:
            db.commit()
        else:
            db.flush()
    except Exception:
        db.rollback()
        logger.exception("Error al eliminar usuario %s", usuario_id)
        raise
    
    return {"confirmacion": "Usuario y todos sus datos eliminados correctamente"}

def crear_billeteras_efectivo_default(db: Session, usuario_id: UUID) -> None:
    """
    Crea las 2 billeteras de efectivo default (ARS y USD) para un usuario si no existen.
    """
    # Verificar si ya existen para no duplicar
    existentes = db.execute(
        select(Billetera.moneda).where(
            Billetera.usuario_id == usuario_id, 
            Billetera.es_efectivo == True
        )
    ).scalars().all()

    if Moneda.ARS not in existentes:
        b_ars = Billetera(
            usuario_id=usuario_id,
            nombre="Efectivo Pesos",
            moneda=Moneda.ARS,
            saldo_inicial=0,
            saldo_actual=0,
            es_principal=False,
            es_efectivo=True,
            tiene_punto_partida=False,
        )
        db.add(b_ars)

    if Moneda.USD not in existentes:
        b_usd = Billetera(
            usuario_id=usuario_id,
            nombre="Efectivo Dólares",
            moneda=Moneda.USD,
            saldo_inicial=0,
            saldo_actual=0,
            es_principal=False,
            es_efectivo=True,
            tiene_punto_partida=False,
        )
        db.add(b_usd)
    
    db.commit()


def actualizar_permiso_mensajes(
    db: Session,
    usuario: Usuario,
    permitido: bool,
    commit: bool = True,
) -> Usuario:
    """
    Actualiza el permiso de lectura de mensajes del asistente de WhatsApp.
    Si permitido es True, asigna la fecha y hora actual en UTC.
    Si es False, lo setea en None.
    """
    from datetime import datetime, timezone
    usuario.permiso_lectura_mensajes_en = datetime.now(timezone.utc) if permitido else None
    if commit:
        db.commit()
        db.refresh(usuario)
    else:
        db.flush()
    return usuario
