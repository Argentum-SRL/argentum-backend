# -*- coding: utf-8 -*-
"""
Router de lectura y conversión de tickets para división de gastos (7.14 D4).
No guarda fotos ni gastos: devuelve un borrador editable que luego se guarda por POST /gastos.
"""
from __future__ import annotations

import io
from uuid import UUID

from fastapi import APIRouter, Depends, File, Request, UploadFile
from PIL import Image
from sqlalchemy.orm import Session

from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.limiter import limiter
from app.models.division import GRUPO_ARCHIVADO
from app.models.usuario import Usuario
from app.routers.division import _hacer
from app.routers.whatsapp.extraccion_renglones import leer_ticket
from app.routers.whatsapp.imagen_documento import MAX_PIXELES_IMAGEN
from app.schemas.division_ticket import (
    ConvertirTicketIn,
    TicketBorradorRead,
    TicketConvertidoRead,
)
from app.services.ai_service import obtener_categorias_permitidas
from app.services.division import errores
from app.services.division.acceso import (
    PERMISO_CARGAR,
    controlar_permiso,
    grupo_para_ver,
)
from app.services.division.errores import ErrorDivision
from app.services.division.ticket import armar_borrador, convertir
from app.services.division.ticket_parecido import gasto_parecido
from app.services.uso_ia_service import verificar_cupo_ia
from app.utils.fecha import hoy_argentina

MAX_BYTES_ARCHIVO = 10 * 1024 * 1024

router = APIRouter(prefix="/division", tags=["division"])


def _validar_archivo(datos: bytes) -> None:
    """Exige PDF (por cabecera) o imagen válida con Pillow dentro del tope de píxeles."""
    if datos.startswith(b"%PDF"):
        return
    try:
        with Image.open(io.BytesIO(datos)) as img:
            ancho, alto = img.size
            if ancho * alto > MAX_PIXELES_IMAGEN:
                raise ErrorDivision(errores.ARCHIVO_NO_SIRVE, 400)
            img.verify()
    except ErrorDivision:
        raise
    except Exception:
        raise ErrorDivision(errores.ARCHIVO_NO_SIRVE, 400)


def _error_lectura(codigo: str | None) -> ErrorDivision:
    """Traduce el código interno de lectura de documento al error y código HTTP del endpoint."""
    if codigo == "NO_ES":
        return ErrorDivision(errores.TICKET_NO_ES, 400)
    if codigo == "DEMASIADAS_PAGINAS":
        return ErrorDivision(errores.PDF_LARGO, 400)
    if codigo == "PDF_CON_CLAVE":
        return ErrorDivision(errores.PDF_CON_CLAVE, 400)
    if codigo == "TAMANO_EXCEDIDO":
        return ErrorDivision(errores.ARCHIVO_PESADO, 413)
    if codigo in ("ERROR_VISION", "ERROR_EXTRACCION_PDF"):
        return ErrorDivision(errores.TICKET_NO_SE_LEE, 503)
    return ErrorDivision(errores.TICKET_NO_SE_LEE, 400)


@router.post("/grupos/{grupo_id}/ticket", response_model=TicketBorradorRead)
@limiter.limit("10/minute")
def post_leer_ticket(
    request: Request,
    grupo_id: UUID,
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Lee un ticket por foto o PDF y devuelve un borrador editable sin guardar nada."""

    def _op():
        grupo, yo = grupo_para_ver(db, usuario.id, grupo_id)
        controlar_permiso(yo, PERMISO_CARGAR)
        if grupo.estado == GRUPO_ARCHIVADO:
            raise ErrorDivision(errores.GRUPO_CERRADO, 409)

        datos = archivo.file.read(MAX_BYTES_ARCHIVO + 1)
        if len(datos) > MAX_BYTES_ARCHIVO:
            raise ErrorDivision(errores.ARCHIVO_PESADO, 413)
        if not datos:
            raise ErrorDivision(errores.ARCHIVO_NO_SIRVE, 400)

        _validar_archivo(datos)

        permitido, _texto_wpp = verificar_cupo_ia(db, usuario, "archivo")
        if not permitido:
            raise ErrorDivision(errores.SIN_LECTURA_HOY, 429)

        moneda_grupo = grupo.moneda
        usuario_id = usuario.id
        mime = archivo.content_type or "image/jpeg"
        categorias = obtener_categorias_permitidas(db)
        # Soltar la transacción antes de llamar a la IA para no retener la conexión.
        db.rollback()

        leido, err_lectura = leer_ticket(datos, mime, categorias, usuario_id)
        if err_lectura is not None or leido is None:
            raise _error_lectura(err_lectura)

        borrador = armar_borrador(leido, moneda_grupo)
        parecido = None
        if borrador["total"] is not None and borrador["moneda"] is not None:
            fecha_busqueda = borrador["fecha"] or hoy_argentina()
            parecido = gasto_parecido(
                db, grupo_id, borrador["total"], borrador["moneda"], fecha_busqueda
            )
        borrador["parecido"] = parecido
        return borrador

    return _hacer(_op)


@router.post("/grupos/{grupo_id}/ticket/convertir", response_model=TicketConvertidoRead)
def post_convertir_ticket(
    grupo_id: UUID,
    data: ConvertirTicketIn,
    db: Session = Depends(get_db),
    usuario: Usuario = Depends(get_current_user),
):
    """Convierte los montos de un ticket en otra moneda al monto pagado."""

    def _op():
        grupo_para_ver(db, usuario.id, grupo_id)
        return convertir(
            data.total, data.total_pagado, data.pagado, data.consumos, data.extras
        )

    return _hacer(_op)
