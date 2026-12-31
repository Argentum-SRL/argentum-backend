"""
7.14 D4 — API de lectura y conversión de tickets:
POST /division/grupos/{grupo_id}/ticket y POST /division/grupos/{grupo_id}/ticket/convertir.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
from uuid import UUID

from PIL import Image
import pytest

from app.core.ticket import RenglonLeido, TicketLeido
from app.models.division import GRUPO_ARCHIVADO, ROL_MIRA, GrupoDivision
from app.routers import division_ticket
from app.services.division import errores
from tests.deudas.ayuda_deudas import crear_usuario
from tests.division.ayuda_division import crear_participante, filas_por_tabla
from tests.division.ayuda_grupos import (
    HOY_D1,
    crear_cliente,
    crear_grupo_base,
    ids_personas,
    mensaje_error,
    usar_usuario,
)


def _jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), (240, 240, 240)).save(buf, format="JPEG")
    return buf.getvalue()


def _ticket_bar(fecha: date | None = HOY_D1) -> TicketLeido:
    return TicketLeido(
        documento="ticket_compra",
        comercio="La Farola",
        categoria="Alimentación",
        fecha=fecha,
        moneda="ARS",
        moneda_escrita="$",
        total=Decimal("23100"),
        medio_pago="Visa débito",
        propina_sugerida=None,
        renglones=(
            RenglonLeido("Pizza", None, None, Decimal("12000"), "consumo"),
            RenglonLeido("Cerveza", Decimal("3"), Decimal("3000"), Decimal("9000"), "consumo"),
            RenglonLeido("Propina", None, None, Decimal("2100"), "propina"),
        ),
        en_texto=None,
    )


def _subir(api, gid: str, contenido: bytes, nombre: str = "ticket.jpg", mime: str = "image/jpeg"):
    return api.post(
        f"/division/grupos/{gid}/ticket",
        files={"archivo": (nombre, contenido, mime)},
    )


def test_camino_feliz_no_escribe_filas_y_detecta_parecido(sdb, monkeypatch):
    """Lee un ticket sin escribir ninguna fila en la base y detecta gastos parecidos."""
    api, _ana = crear_cliente(sdb, monkeypatch)
    grupo = crear_grupo_base(api)
    gid = grupo["id"]
    pids = ids_personas(grupo)

    monkeypatch.setattr(division_ticket, "verificar_cupo_ia", lambda _db, _u, _t: (True, None))
    monkeypatch.setattr(
        division_ticket, "leer_ticket", lambda _b, _m, _c, _uid: (_ticket_bar(), None)
    )

    antes = filas_por_tabla(sdb)
    r = _subir(api, gid, _jpeg_bytes())
    assert r.status_code == 200, r.text
    assert filas_por_tabla(sdb) == antes

    body = r.json()
    assert body["descripcion"] == "La Farola"
    assert body["total"] == "23100.00"
    assert body["modo"] == "items"
    assert body["cierra"] is True
    assert body["parecido"] is None
    assert len(body["consumos"]) == 2
    assert len(body["extras"]) == 1

    # Recorrido completo: guardar el borrador en modo items y ver el detalle del gasto.
    cuerpo_gasto = {
        "descripcion": body["descripcion"],
        "categoria": body["categoria"],
        "fecha": body["fecha"],
        "moneda": body["moneda"],
        "total": body["total"],
        "modo": body["modo"],
        "pagadores": [{"participante_id": pids["Ana"]}],
        "consumos": [
            {
                "descripcion": body["consumos"][0]["descripcion"],
                "monto": body["consumos"][0]["monto"],
                "consumen": [{"participante_id": pids["Ana"]}, {"participante_id": pids["Beto"]}],
            },
            {
                "descripcion": body["consumos"][1]["descripcion"],
                "monto": body["consumos"][1]["monto"],
                "consumen": [{"participante_id": pids["Caro"]}],
            },
        ],
        "extras": [
            {
                "tipo": e["tipo"],
                "monto": e["monto"],
                "forma": e["forma"],
                "descripcion": e["descripcion"],
            }
            for e in body["extras"]
        ],
    }
    r_gasto = api.post(f"/division/grupos/{gid}/gastos", json=cuerpo_gasto)
    assert r_gasto.status_code == 201, r_gasto.text
    gasto_id = r_gasto.json()["id"]

    r_det = api.get(f"/division/grupos/{gid}/gastos/{gasto_id}")
    assert r_det.status_code == 200, r_det.text
    det = r_det.json()
    assert det["total"] == "23100.00"
    assert det["modo"] == "items"
    assert len(det["items"]) == 3

    # Al volver a leer un ticket igual (mismo total, moneda y fecha a <= 1 día), avisa parecido.
    r_par = _subir(api, gid, _jpeg_bytes())
    assert r_par.status_code == 200, r_par.text
    par = r_par.json()["parecido"]
    assert par is not None
    assert par["id"] == gasto_id
    assert par["descripcion"] == "La Farola"
    assert par["total"] == "23100.00"
    assert len(par["texto"]) <= 90
    assert "$23.100" in par["texto"]


@pytest.mark.parametrize(
    ("codigo_lectura", "http_esperado", "attr_error"),
    [
        ("NO_ES", 400, "TICKET_NO_ES"),
        ("DEMASIADAS_PAGINAS", 400, "PDF_LARGO"),
        ("PDF_CON_CLAVE", 400, "PDF_CON_CLAVE"),
        ("TAMANO_EXCEDIDO", 413, "ARCHIVO_PESADO"),
        ("ILEGIBLE", 400, "TICKET_NO_SE_LEE"),
        ("PDF_ILEGIBLE", 400, "TICKET_NO_SE_LEE"),
        ("ERROR_VISION", 503, "TICKET_NO_SE_LEE"),
        ("ERROR_EXTRACCION_PDF", 503, "TICKET_NO_SE_LEE"),
    ],
)
def test_errores_de_lectura_y_codigos(sdb, monkeypatch, codigo_lectura, http_esperado, attr_error):
    """Cada código de error de leer_ticket se traduce al estado HTTP y mensaje exacto."""
    api, _ = crear_cliente(sdb, monkeypatch)
    gid = crear_grupo_base(api)["id"]

    monkeypatch.setattr(division_ticket, "verificar_cupo_ia", lambda _db, _u, _t: (True, None))
    monkeypatch.setattr(
        division_ticket, "leer_ticket", lambda _b, _m, _c, _uid: (None, codigo_lectura)
    )

    r = _subir(api, gid, _jpeg_bytes())
    assert r.status_code == http_esperado
    assert mensaje_error(r) == getattr(errores, attr_error)


def test_cupo_agotado_archivo_invalido_y_pesado(sdb, monkeypatch):
    """Controla cupo agotado (429), archivo vacío o no imagen (400) y archivo > 10 MB (413)."""
    api, _ = crear_cliente(sdb, monkeypatch)
    gid = crear_grupo_base(api)["id"]

    # Vacío → 400 ARCHIVO_NO_SIRVE
    r_vacio = _subir(api, gid, b"")
    assert r_vacio.status_code == 400
    assert mensaje_error(r_vacio) == errores.ARCHIVO_NO_SIRVE

    # No es PDF ni imagen → 400 ARCHIVO_NO_SIRVE
    r_txt = _subir(api, gid, b"hola esto no es una imagen", nombre="nota.txt", mime="text/plain")
    assert r_txt.status_code == 400
    assert mensaje_error(r_txt) == errores.ARCHIVO_NO_SIRVE

    # Más de 10 MB → 413 ARCHIVO_PESADO
    r_grande = _subir(api, gid, b"%PDF" + b"0" * (10 * 1024 * 1024))
    assert r_grande.status_code == 413
    assert mensaje_error(r_grande) == errores.ARCHIVO_PESADO

    # Cupo agotado → 429 SIN_LECTURA_HOY (no el texto de WhatsApp)
    monkeypatch.setattr(
        division_ticket, "verificar_cupo_ia", lambda _db, _u, _t: (False, "texto whatsapp")
    )
    r_cupo = _subir(api, gid, _jpeg_bytes())
    assert r_cupo.status_code == 429
    assert mensaje_error(r_cupo) == errores.SIN_LECTURA_HOY


def test_permisos_archivado_y_ajeno(sdb, monkeypatch):
    """Quien solo mira da 403, grupo archivado da 409 y grupo ajeno da 404."""
    api, ana = crear_cliente(sdb, monkeypatch)
    gid = crear_grupo_base(api)["id"]

    # Otro usuario ajeno → 404
    ajeno = crear_usuario(sdb, "ajeno_ticket@argentum.com")
    sdb.commit()
    usar_usuario(monkeypatch, ajeno)
    r_ajeno = _subir(api, gid, _jpeg_bytes())
    assert r_ajeno.status_code == 404
    assert mensaje_error(r_ajeno) == errores.NO_EXISTE_GRUPO

    # Usuario con rol 'mira' → 403 SOLO_MIRA
    grupo_db = sdb.get(GrupoDivision, UUID(gid))
    mirador = crear_usuario(sdb, "mirador_ticket@argentum.com")
    crear_participante(sdb, grupo_db, "Mirador", usuario_id=mirador.id, rol=ROL_MIRA, dia=5)
    sdb.commit()
    usar_usuario(monkeypatch, mirador)
    r_mira = _subir(api, gid, _jpeg_bytes())
    assert r_mira.status_code == 403
    assert mensaje_error(r_mira) == errores.SOLO_MIRA

    # Grupo archivado para la dueña → 409 GRUPO_CERRADO
    grupo_db.estado = GRUPO_ARCHIVADO
    sdb.commit()
    usar_usuario(monkeypatch, ana)
    r_arch = _subir(api, gid, _jpeg_bytes())
    assert r_arch.status_code == 409
    assert mensaje_error(r_arch) == errores.GRUPO_CERRADO


def test_endpoint_convertir(sdb, monkeypatch):
    """POST /division/grupos/{gid}/ticket/convertir convierte montos y exige acceso al grupo."""
    api, _ = crear_cliente(sdb, monkeypatch)
    gid = crear_grupo_base(api)["id"]

    r = api.post(
        f"/division/grupos/{gid}/ticket/convertir",
        json={
            "total": "100.00",
            "total_pagado": "100.00",
            "pagado": "25333.33",
            "consumos": ["33.33", "33.33", "33.34"],
            "extras": [],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "total": "25333.33",
        "consumos": ["8443.60", "8443.60", "8446.13"],
        "extras": [],
        "ajuste": "0.00",
    }

    ajeno = crear_usuario(sdb, "ajeno_conv@argentum.com")
    sdb.commit()
    usar_usuario(monkeypatch, ajeno)
    r_404 = api.post(
        f"/division/grupos/{gid}/ticket/convertir",
        json={
            "total": "100.00",
            "total_pagado": "100.00",
            "pagado": "25000.00",
            "consumos": ["100.00"],
            "extras": [],
        },
    )
    assert r_404.status_code == 404
